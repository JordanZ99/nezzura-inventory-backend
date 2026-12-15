# ==============================================================================
# backend/database/mcp_importaciones.py
# BANDEJA DE IMPORTACIÓN de inventario para el conector MCP.
#
# El agente IA (Muse) recibe listas grandes —un Excel, varios tramos dictados
# por distintas personas, un conteo físico— y NO debe llevarlas en su contexto:
# las pierde, las inventa o las reenvía alteradas. Aquí vive la lista, en la
# base, con alcance por TENANT (varias personas/claves pueden seguir agregando
# renglones) y TTL de 48 h.
#
# Flujo (5 tools):
#   abrir_importacion      → reutiliza la sesión abierta o crea una.
#   agregar_renglones      → tandas de 1-50 filas; upsert por nombre
#                            normalizado (reintentar una tanda actualiza, no
#                            duplica).
#   ver_importacion        → preview acumulado: listos, dudas y errores.
#   confirmar_importacion  → aplica SOLO lo guardado, con reporte por fila.
#   descartar_importacion  → marca la sesión como descartada (la purga el TTL)
#                            sin tocar el inventario.
#
# Acción por renglón:
#   crear    → producto nuevo (stock o compuesto con receta).
#   restock  → producto existente: SUMA stock con el motor de lotes (PEPS).
#   contar   → producto existente: AJUSTA contra el stock vivo con el motor de
#              conteos (merma / entrada no registrada / error del sistema).
#   auto     → si no existe, crear; si existe, queda en DUDA para que el
#              agente pregunte si la cantidad es un conteo o un restock.
#
# Reglas de seguridad:
#   - Confirmar NUNCA acepta la lista otra vez: lee los renglones de la BD.
#   - Un renglón aplicado no se vuelve a tocar (idempotencia ante reintentos).
#   - Los insumos nuevos nacen OCULTOS del catálogo público por defecto; los
#     platillos compuestos nacen visibles (son el menú).
#   - El conteo se crea como un conteo REAL (tabla conteos), visible en el
#     historial del gestor, y solo puede haber uno abierto por tenant.
# ==============================================================================

import json
import unicodedata
import uuid
from datetime import datetime, timezone

from psycopg2.extras import RealDictCursor

from database import conteos
from database import mcp_escritura
from database.actividad import registrar_actividad
from database.conexion import execute, get_conn, query, release_conn
from database.lotes import agregar_lote
from database.mcp_claves import contar_escritura

# Vida de la bandeja: dos días hábiles dan para cargar un inventario completo
# entre varias personas sin que la sesión se cierre a la mitad.
TTL_HORAS = 48

# Límites anti-abuso (el agente manda tandas, nunca la lista entera de golpe).
MAX_RENGLONES_POR_LLAMADA = 50
MAX_RENGLONES_POR_SESION = 2000

_ACCIONES = ("auto", "crear", "restock", "contar")
_TIPOS = ("stock", "compuesto")
_EPSILON = 0.001


# ──────────────────────────────────────────────────────────────────────────────
# Utilidades de normalización
# ──────────────────────────────────────────────────────────────────────────────


def _texto(valor) -> str:
    return str(valor).strip() if valor is not None else ""


def _norm(texto) -> str:
    """Normaliza un nombre para comparar: sin acentos, minúsculas, espacios
    colapsados y sin signos. Así 'Harina  de Trigo' y 'harina de trigo' son la
    misma fila (idempotencia real entre tramos y reintentos)."""
    s = unicodedata.normalize("NFKD", _texto(texto))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    limpio = []
    for c in s:
        limpio.append(c if c.isalnum() else " ")
    return " ".join("".join(limpio).split())


def _json(valor) -> str:
    return json.dumps(valor, ensure_ascii=False, default=str)


def _iso(valor):
    """Convierte fechas de psycopg2 a texto ISO: el resultado de una tool MCP
    se serializa a JSON y un datetime crudo rompería la respuesta."""
    return valor.isoformat() if hasattr(valor, "isoformat") else valor


def _uuid_ok(valor) -> bool:
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _ahora_utc() -> datetime:
    """Ahora con zona: expira_en es timestamptz y comparar contra un datetime
    naive lanzaría TypeError en vez de rechazar la bandeja vencida."""
    return datetime.now(timezone.utc)


def _num_opcional(valor, campo: str, minimo: float | None = 0.0) -> float | None:
    if valor in (None, ""):
        return None
    try:
        n = float(valor)
    except (TypeError, ValueError):
        raise ValueError(f"'{campo}' debe ser un número.")
    if n != n or n in (float("inf"), float("-inf")):
        raise ValueError(f"'{campo}' debe ser un número finito.")
    if minimo is not None and n < minimo:
        raise ValueError(f"'{campo}' no puede ser negativo.")
    return n


def _categorias(valor) -> list[str]:
    if valor in (None, ""):
        return ["General"]
    if isinstance(valor, str):
        partes = [p.strip() for p in valor.split(",") if p.strip()]
    elif isinstance(valor, list):
        partes = [_texto(p) for p in valor if _texto(p)]
    else:
        raise ValueError("'categoria' debe ser texto o una lista de textos.")
    partes = list(dict.fromkeys(partes))[:5]
    return partes or ["General"]


def _recetas(valor) -> list[dict]:
    if valor in (None, ""):
        return []
    if not isinstance(valor, list):
        raise ValueError("'recetas' debe ser una lista de {material, cantidad}.")
    salida: list[dict] = []
    vistos: set[str] = set()
    for i, r in enumerate(valor, start=1):
        if not isinstance(r, dict):
            raise ValueError(f"La receta #{i} debe ser un objeto {{material, cantidad}}.")
        material = _texto(r.get("material"))
        if not material:
            raise ValueError(f"La receta #{i}: falta 'material'.")
        n = _norm(material)
        if n in vistos:
            raise ValueError(f"El material '{material}' aparece dos veces en la receta.")
        vistos.add(n)
        try:
            cantidad = float(r.get("cantidad"))
        except (TypeError, ValueError):
            raise ValueError(f"La receta #{i}: la cantidad de '{material}' debe ser un número.")
        if cantidad <= 0:
            raise ValueError(f"La receta #{i}: la cantidad de '{material}' debe ser mayor a 0.")
        salida.append({"material": material, "cantidad": cantidad})
    return salida


# ──────────────────────────────────────────────────────────────────────────────
# Sesión
# ──────────────────────────────────────────────────────────────────────────────


def limpiar_expiradas() -> None:
    """Borra sesiones viejas y libera un 'aplicando' huérfano (proceso caído).
    Se llama al abrir/confirmar: barato y sin cron."""
    execute(
        "DELETE FROM mcp_importaciones "
        "WHERE expira_en < now() AND estado IN ('abierta', 'descartada')"
    )
    execute(
        "UPDATE mcp_importaciones SET estado = 'abierta', actualizada_en = now() "
        "WHERE estado = 'aplicando' AND actualizada_en < now() - interval '10 minutes'"
    )


def _leer_sesion(tenant_id: str, importacion_id: str) -> dict | None:
    if not _uuid_ok(importacion_id):
        return None
    filas = query(
        "SELECT id, tenant_id, clave_id, estado, nota, resumen, conteo_id, "
        "creada_en, actualizada_en, confirmada_en, expira_en "
        "FROM mcp_importaciones WHERE id = %s::uuid AND tenant_id = %s",
        (importacion_id, tenant_id),
    )
    return filas[0] if filas else None


def _leer_renglones(tenant_id: str, importacion_id: str) -> list[dict]:
    filas = query(
        "SELECT id, nombre, nombre_norm, tipo, accion, estado, cantidad, costo, "
        "precio_venta, categoria, descripcion, unidad, visible_en_catalogo, "
        "variacion, etiqueta, recetas, producto_id, pregunta, error, resultado "
        "FROM mcp_importacion_renglones "
        "WHERE importacion_id = %s::uuid AND tenant_id = %s ORDER BY id",
        (importacion_id, tenant_id),
    )
    for r in filas:
        for col in ("cantidad", "costo", "precio_venta"):
            if r.get(col) is not None:
                r[col] = float(r[col])
    return filas


def _resumen(renglones: list[dict]) -> dict:
    r = {
        "total": len(renglones),
        "listos": 0,
        "dudas": 0,
        "errores": 0,
        "aplicados": 0,
        "por_accion": {"crear": 0, "restock": 0, "contar": 0, "auto": 0},
        "creados": 0,
        "restockeados": 0,
        "contados": 0,
    }
    for x in renglones:
        estado = x.get("estado")
        if estado == "listo":
            r["listos"] += 1
        elif estado == "duda":
            r["dudas"] += 1
        elif estado == "error":
            r["errores"] += 1
        elif estado == "aplicado":
            r["aplicados"] += 1
            aplicado = (x.get("resultado") or {}).get("aplicado_accion")
            if aplicado == "crear":
                r["creados"] += 1
            elif aplicado == "restock":
                r["restockeados"] += 1
            elif aplicado == "contar":
                r["contados"] += 1
        resultado = x.get("resultado") or {}
        accion = resultado.get("accion_efectiva") or x.get("accion") or "auto"
        if accion not in r["por_accion"]:
            r["por_accion"][accion] = 0
        r["por_accion"][accion] += 1
    return r


def abrir_importacion(tenant_id: str, clave_id: int, nota: str = "") -> dict:
    """Devuelve la sesión abierta del tenant (varios tramos/personas) o crea
    una nueva. No toca inventario."""
    limpiar_expiradas()
    nota = _texto(nota)[:500]

    abiertas = query(
        "SELECT id, estado, nota, creada_en, expira_en FROM mcp_importaciones "
        "WHERE tenant_id = %s AND estado IN ('abierta', 'aplicando') "
        "AND expira_en >= now() ORDER BY creada_en DESC LIMIT 1",
        (tenant_id,),
    )
    if abiertas:
        s = abiertas[0]
        renglones = _leer_renglones(tenant_id, str(s["id"]))
        return {
            "ok": True,
            "importacion_id": str(s["id"]),
            "reutilizada": True,
            "estado": s["estado"],
            "nota": s["nota"],
            "expira_en": _iso(s["expira_en"]),
            "resumen": _resumen(renglones),
            "siguiente_paso": (
                "La bandeja ya estaba abierta. Sigue agregando tramos con "
                "agregar_renglones; nada se aplica hasta confirmar_importacion."
            ),
        }

    filas = query(
        "INSERT INTO mcp_importaciones (tenant_id, clave_id, nota, expira_en) "
        "VALUES (%s, %s, %s, now() + %s * interval '1 hour') "
        "RETURNING id, creada_en, expira_en",
        (tenant_id, clave_id, nota, TTL_HORAS),
    )
    s = filas[0]
    return {
        "ok": True,
        "importacion_id": str(s["id"]),
        "reutilizada": False,
        "estado": "abierta",
        "nota": nota,
        "creada_en": _iso(s["creada_en"]),
        "expira_en": _iso(s["expira_en"]),
        "resumen": _resumen([]),
        "siguiente_paso": (
            "Agrega los renglones por tandas con agregar_renglones. Usa "
            "accion='crear' para productos nuevos, 'restock' para sumar stock "
            "a uno existente, 'contar' para fijar lo contado y 'auto' cuando "
            "no estés seguro: el backend te dirá si hay que preguntar."
        ),
    }


# ──────────────────────────────────────────────────────────────────────────────
# Parseo + resolución de renglones
# ──────────────────────────────────────────────────────────────────────────────


def _parsear_renglon(raw: dict) -> tuple[dict | None, str | None]:
    """Normaliza una fila del agente. Devuelve (fila, error_de_entrada).

    Los errores de FORMA (accion/tipo/numero inválidos) se guardan en el
    renglón con estado 'error' para que el agente vea exactamente qué corregir;
    solo la falta de nombre impide guardarlo (es la clave de idempotencia)."""
    if not isinstance(raw, dict):
        return None, "Cada renglón debe ser un objeto."

    nombre = _texto(raw.get("nombre") or raw.get("producto"))
    if not nombre:
        return None, "Cada renglón necesita 'nombre' (el producto o insumo)."
    if len(nombre) > 200:
        return None, "El nombre es demasiado largo (máximo 200 caracteres)."

    fila = {
        "nombre": nombre,
        "nombre_norm": _norm(nombre),
        "tipo": "stock",
        "accion": "auto",
        "cantidad": None,
        "costo": None,
        "precio_venta": None,
        "categoria": ["General"],
        "descripcion": _texto(raw.get("descripcion"))[:2000],
        "unidad": _texto(raw.get("unidad"))[:20],
        "visible_en_catalogo": None,
        "variacion": _texto(raw.get("variacion"))[:100],
        "etiqueta": _texto(raw.get("etiqueta"))[:60],
        "recetas": [],
        "estado": "listo",
        "error": None,
        "pregunta": None,
        "resultado": None,
    }
    errores: list[str] = []

    tipo = _texto(raw.get("tipo") or raw.get("tipo_producto")).lower() or "stock"
    if tipo not in _TIPOS:
        errores.append("Tipo inválido: usa 'stock' (insumo) o 'compuesto' (platillo).")
        tipo = "stock"
    fila["tipo"] = tipo

    accion = _texto(raw.get("accion")).lower() or "auto"
    if accion not in _ACCIONES:
        errores.append("Acción inválida: usa 'auto', 'crear', 'restock' o 'contar'.")
        accion = "auto"
    fila["accion"] = accion

    for campo, limite in (("cantidad", 0.0), ("costo", 0.0), ("precio_venta", 0.0)):
        try:
            fila[campo] = _num_opcional(raw.get(campo), campo, limite)
        except ValueError as e:
            errores.append(str(e))

    try:
        fila["categoria"] = _categorias(raw.get("categoria"))
    except ValueError as e:
        errores.append(str(e))

    try:
        fila["recetas"] = _recetas(raw.get("recetas"))
    except ValueError as e:
        errores.append(str(e))

    if raw.get("visible_en_catalogo") is not None:
        fila["visible_en_catalogo"] = bool(raw.get("visible_en_catalogo"))

    if fila["tipo"] == "stock" and fila["recetas"]:
        errores.append("'recetas' solo aplica a productos compuestos (platillos).")

    if errores:
        fila["estado"] = "error"
        fila["error"] = " ".join(errores)
        fila["resultado"] = {"forma_invalida": True}

    return fila, None


def _mapa_productos(cur, tenant_id: str) -> tuple[dict, set]:
    """norm(nombre) → producto. Detecta nombres ambiguos (dos productos que
    normalizan igual): esos NO se resuelven solos, se marcan como duda."""
    cur.execute(
        "SELECT id, Producto, tipo_producto, Estado FROM productos WHERE tenant_id = %s",
        (tenant_id,),
    )
    mapa: dict[str, dict] = {}
    ambiguos: set[str] = set()
    for f in cur.fetchall():
        n = _norm(f["Producto"])
        if n in mapa:
            ambiguos.add(n)
            continue
        mapa[n] = {
            "id": int(f["id"]),
            "nombre": f["Producto"],
            "tipo": f.get("tipo_producto") or "stock",
            "estado": f.get("Estado") or "Activo",
        }
    return mapa, ambiguos


def _stock_vivo(cur, tenant_id: str) -> tuple[dict, dict]:
    """Stock por producto y por (producto, variación normalizada)."""
    cur.execute(
        "SELECT l.producto_id, COALESCE(v.nombre, '') AS variacion, "
        "COALESCE(SUM(l.Stock_Lote), 0) AS stock "
        "FROM lotes l "
        "LEFT JOIN producto_variaciones v ON v.id = l.variacion_id "
        "WHERE l.tenant_id = %s AND l.Estado = 'Activo' AND l.producto_id IS NOT NULL "
        "GROUP BY l.producto_id, COALESCE(v.nombre, '')",
        (tenant_id,),
    )
    por_producto: dict[int, float] = {}
    por_variacion: dict[tuple[int, str], float] = {}
    for f in cur.fetchall():
        pid = int(f["producto_id"])
        cant = float(f["stock"] or 0)
        por_producto[pid] = round(por_producto.get(pid, 0.0) + cant, 3)
        por_variacion[(pid, _norm(f["variacion"]))] = cant
    return por_producto, por_variacion


def _ultimos_lotes(cur, tenant_id: str) -> dict:
    """producto_id → {costo, precio_venta} del lote activo más reciente."""
    cur.execute(
        "SELECT DISTINCT ON (producto_id) producto_id, Costo, Precio_Venta "
        "FROM lotes WHERE tenant_id = %s AND Estado = 'Activo' AND producto_id IS NOT NULL "
        "ORDER BY producto_id, fecha_entrada_ts DESC NULLS LAST, id DESC",
        (tenant_id,),
    )
    return {
        int(f["producto_id"]): {
            "costo": float(f["Costo"] or 0),
            "precio_venta": float(f["Precio_Venta"] or 0),
        }
        for f in cur.fetchall()
    }


def _variaciones(cur, tenant_id: str) -> dict:
    """producto_id → {norm(nombre): nombre_real}."""
    cur.execute(
        "SELECT producto_id, nombre FROM producto_variaciones WHERE tenant_id = %s",
        (tenant_id,),
    )
    por_producto: dict[int, dict[str, str]] = {}
    for f in cur.fetchall():
        por_producto.setdefault(int(f["producto_id"]), {})[_norm(f["nombre"])] = f["nombre"]
    return por_producto


def _resolver_renglon(
    r: dict,
    mapa: dict,
    ambiguos: set,
    stocks: dict,
    stocks_var: dict,
    ultimos: dict,
    variaciones: dict,
    crear_tipos: dict,
    con_costos: bool,
) -> dict:
    """Resuelve un renglón contra la BD VIVA. Devuelve las columnas a persistir
    y el veredicto: listo, duda (hay que preguntar) o error (dato inválido)."""
    accion = r.get("accion") or "auto"
    tipo = r.get("tipo") or "stock"
    nombre = _texto(r.get("nombre"))
    n = r.get("nombre_norm") or _norm(nombre)

    def salida(estado: str, **kw) -> dict:
        # Los valores CALCULADOS por esta resolución (costo heredado del último
        # lote, visibilidad por defecto, variación real, receta resuelta) deben
        # quedar persistidos en el renglón: confirmar aplica lo guardado, no lo
        # que el agente reenvíe. Por eso kw MANDA sobre la fila cruda; si no
        # viene la llave, se conserva lo que traía el renglón.
        def campo(nombre_campo):
            return kw[nombre_campo] if nombre_campo in kw else r.get(nombre_campo)

        base = {
            "estado": estado,
            "pregunta": kw.get("pregunta"),
            "error": kw.get("error"),
            "tipo": kw.get("tipo", tipo),
            "costo": campo("costo"),
            "precio_venta": campo("precio_venta"),
            "variacion": campo("variacion") or "",
            "visible_en_catalogo": campo("visible_en_catalogo"),
            "categoria": campo("categoria"),
            "recetas": campo("recetas"),
            "producto_id": kw.get("producto_id"),
            "resultado": kw.get("resultado") or {},
        }
        return base

    if n in ambiguos:
        return salida(
            "error",
            error=(
                f"Hay más de un producto que coincide con '{nombre}'. "
                "Renombra uno con proponer_edicion o usa un nombre distinto en la fila."
            ),
            resultado={"accion_efectiva": accion},
        )

    prod = mapa.get(n)
    cantidad = r.get("cantidad")
    costo = r.get("costo")
    precio = r.get("precio_venta")
    variacion = _texto(r.get("variacion"))

    # ── Decidir la acción real ──────────────────────────────────────────────
    if accion == "auto":
        accion_efectiva = "crear" if prod is None else None
    else:
        accion_efectiva = accion

    # ── CREAR ───────────────────────────────────────────────────────────────
    if accion_efectiva == "crear":
        if prod is not None:
            stock = stocks.get(prod["id"], 0.0)
            return salida(
                "duda",
                producto_id=prod["id"],
                pregunta=(
                    f"«{nombre}» ya existe (#{prod['id']}, {prod['tipo']}) con "
                    f"{stock:g} en stock. ¿La cantidad es un CONTEO (quedan) o un "
                    "RESTOCK (+)? Cambia la acción de esta fila a 'contar' o "
                    "'restock' y vuelve a agregarla."
                ),
                resultado={"accion_efectiva": "auto", "stock_actual": stock},
            )

        categoria = _categorias(r.get("categoria"))
        visible = r.get("visible_en_catalogo")
        if visible is None:
            # Insumo (stock) oculto; platillo (compuesto) visible como menú.
            visible = tipo == "compuesto"

        if variacion:
            return salida(
                "error",
                error=(
                    "Una importación no crea variaciones: deja 'variacion' "
                    "vacío para el alta y agrégalas después con proponer_edicion "
                    "(variaciones_nuevas)."
                ),
                categoria=categoria,
                visible_en_catalogo=visible,
                resultado={"accion_efectiva": "crear"},
            )

        if tipo == "compuesto":
            if precio is None or precio <= 0:
                return salida(
                    "error",
                    error=(
                        f"'{nombre}' es un platillo compuesto y necesita "
                        "'precio_venta' mayor a 0."
                    ),
                    categoria=categoria,
                    visible_en_catalogo=visible,
                    resultado={"accion_efectiva": "crear"},
                )
            recetas_resueltas: list[dict] = []
            for rec in _recetas(r.get("recetas")):
                mn = _norm(rec["material"])
                if mn in ambiguos:
                    return salida(
                        "error",
                        error=f"El material '{rec['material']}' es ambiguo: hay más de un producto con ese nombre.",
                        categoria=categoria,
                        visible_en_catalogo=visible,
                        resultado={"accion_efectiva": "crear"},
                    )
                mat = mapa.get(mn)
                if mat is not None:
                    if mat["tipo"] != "stock":
                        return salida(
                            "error",
                            error=(
                                f"El material '{rec['material']}' es {mat['tipo']}: "
                                "una receta solo lleva insumos físicos (stock), no otros platillos."
                            ),
                            categoria=categoria,
                            visible_en_catalogo=visible,
                            resultado={"accion_efectiva": "crear"},
                        )
                    if mat["estado"] != "Activo":
                        return salida(
                            "error",
                            error=f"El material '{mat['nombre']}' está inactivo: actívalo antes de usarlo en una receta.",
                            categoria=categoria,
                            visible_en_catalogo=visible,
                            resultado={"accion_efectiva": "crear"},
                        )
                    recetas_resueltas.append({
                        "material": mat["nombre"],
                        "cantidad": rec["cantidad"],
                    })
                elif mn in crear_tipos:
                    if crear_tipos[mn] != "stock":
                        return salida(
                            "error",
                            error=(
                                f"El material '{rec['material']}' es un platillo "
                                "compuesto de esta misma importación: una receta "
                                "no puede contener otro platillo."
                            ),
                            categoria=categoria,
                            visible_en_catalogo=visible,
                            resultado={"accion_efectiva": "crear"},
                        )
                    recetas_resueltas.append({
                        "material": rec["material"],
                        "cantidad": rec["cantidad"],
                    })
                else:
                    return salida(
                        "error",
                        error=(
                            f"El material '{rec['material']}' no existe. Agrégalo "
                            "como renglón 'crear' (tipo stock) en esta misma "
                            "importación o créalo antes."
                        ),
                        categoria=categoria,
                        visible_en_catalogo=visible,
                        resultado={"accion_efectiva": "crear"},
                    )
            return salida(
                "listo",
                tipo="compuesto",
                costo=costo if costo is not None else 0.0,
                precio_venta=precio,
                visible_en_catalogo=visible,
                categoria=categoria,
                recetas=recetas_resueltas,
                resultado={
                    "accion_efectiva": "crear",
                    "tipo": "compuesto",
                    "categoria": categoria,
                    "visible_en_catalogo": visible,
                    "recetas": len(recetas_resueltas),
                    **(
                        {"aviso": "El platillo se crea SIN receta: no se podrá vender hasta agregarla."}
                        if not recetas_resueltas
                        else {}
                    ),
                },
            )

        # tipo stock
        return salida(
            "listo",
            tipo="stock",
            costo=costo if costo is not None else 0.0,
            precio_venta=precio if precio is not None else 0.0,
            visible_en_catalogo=visible,
            categoria=categoria,
            recetas=[],
            resultado={
                "accion_efectiva": "crear",
                "tipo": "stock",
                "stock_inicial": cantidad if cantidad is not None else 0.0,
                "categoria": categoria,
                "visible_en_catalogo": visible,
            },
        )

    # ── AUTO con producto existente → preguntar ────────────────────────────
    if accion_efectiva is None:
        stock = stocks.get(prod["id"], 0.0)
        extra = ""
        if variacion:
            extra = f" (variación '{variacion}')"
        cant = f"{cantidad:g} " if cantidad is not None else ""
        return salida(
            "duda",
            tipo=prod["tipo"],
            producto_id=prod["id"],
            pregunta=(
                f"«{prod['nombre']}» ya existe (#{prod['id']}) con {stock:g} en "
                f"stock{extra}. ¿La cantidad {cant}es un CONTEO (quedan) o un "
                "RESTOCK (+)? Cambia la acción de esta fila a 'contar' o 'restock'."
            ),
            resultado={"accion_efectiva": "auto", "stock_actual": stock},
        )

    # ── RESTOCK / CONTAR: el producto DEBE existir y ser stock ─────────────
    if prod is None:
        return salida(
            "error",
            error=(
                f"'{nombre}' no existe en el inventario. Para darlo de alta usa "
                "accion='crear' (o 'auto', que lo crea solo)."
            ),
            resultado={"accion_efectiva": accion_efectiva},
        )
    if prod["tipo"] != "stock":
        return salida(
            "error",
            tipo=prod["tipo"],
            producto_id=prod["id"],
            error=(
                f"'{prod['nombre']}' es {prod['tipo']}: no tiene stock propio. "
                "El compuesto se repone por sus ingredientes y el servicio no "
                "lleva inventario."
            ),
            resultado={"accion_efectiva": accion_efectiva},
        )
    if prod["estado"] != "Activo":
        return salida(
            "error",
            tipo=prod["tipo"],
            producto_id=prod["id"],
            error=f"'{prod['nombre']}' está inactivo: actívalo con proponer_edicion (estado 'Activo') antes de tocarlo.",
            resultado={"accion_efectiva": accion_efectiva},
        )

    vars_prod = variaciones.get(prod["id"]) or {}
    variacion_real = ""
    if vars_prod:
        if not variacion:
            return salida(
                "duda",
                tipo=prod["tipo"],
                producto_id=prod["id"],
                pregunta=(
                    f"«{prod['nombre']}» tiene variaciones ({', '.join(sorted(vars_prod.values()))}). "
                    "¿A cuál corresponde esta fila? Escríbela en 'variacion'."
                ),
                resultado={"accion_efectiva": accion_efectiva},
            )
        variacion_real = vars_prod.get(_norm(variacion), "")
        if not variacion_real:
            return salida(
                "error",
                tipo=prod["tipo"],
                producto_id=prod["id"],
                error=(
                    f"La variación '{variacion}' no existe para '{prod['nombre']}'. "
                    f"Opciones: {', '.join(sorted(vars_prod.values()))}."
                ),
                resultado={"accion_efectiva": accion_efectiva},
            )
    elif variacion:
        return salida(
            "error",
            tipo=prod["tipo"],
            producto_id=prod["id"],
            error=f"'{prod['nombre']}' no tiene variaciones: deja 'variacion' vacío.",
            resultado={"accion_efectiva": accion_efectiva},
        )

    if accion_efectiva == "restock":
        if cantidad is None or cantidad <= 0:
            return salida(
                "error",
                tipo=prod["tipo"],
                producto_id=prod["id"],
                variacion=variacion_real,
                error=f"Para restockear '{prod['nombre']}' indica en 'cantidad' cuánto llegó (mayor a 0).",
                resultado={"accion_efectiva": "restock"},
            )
        ultimo = ultimos.get(prod["id"]) or {}
        if costo is not None and float(costo) <= 0:
            return salida(
                "error",
                tipo=prod["tipo"],
                producto_id=prod["id"],
                variacion=variacion_real,
                error=(
                    f"El costo de compra de '{prod['nombre']}' debe ser mayor a 0 "
                    "(alimenta el inventario valorado). Si no lo sabes, deja el "
                    "costo vacío y pregúntale al dueño."
                ),
                resultado={"accion_efectiva": "restock"},
            )
        if costo is None:
            costo_ultimo = float(ultimo.get("costo") or 0)
            if con_costos and costo_ultimo > 0:
                costo = round(costo_ultimo, 2)
            else:
                return salida(
                    "duda",
                    tipo=prod["tipo"],
                    producto_id=prod["id"],
                    variacion=variacion_real,
                    pregunta=(
                        f"¿Cuánto costó cada unidad de '{prod['nombre']}'? El costo "
                        "alimenta el inventario valorado (PEPS); no lo inventes."
                    ),
                    resultado={"accion_efectiva": "restock", "stock_actual": stocks.get(prod["id"], 0.0)},
                )
        if precio is None:
            precio = round(float(ultimo.get("precio_venta") or 0), 2)
        stock_actual = stocks.get(prod["id"], 0.0)
        if variacion_real:
            stock_actual = stocks_var.get((prod["id"], _norm(variacion_real)), 0.0)
        return salida(
            "listo",
            tipo=prod["tipo"],
            costo=round(float(costo), 2),
            precio_venta=round(float(precio), 2),
            variacion=variacion_real,
            producto_id=prod["id"],
            resultado={
                "accion_efectiva": "restock",
                "stock_actual": stock_actual,
                "stock_despues": round(stock_actual + float(cantidad), 3),
                "variacion": variacion_real or None,
            },
        )

    # CONTAR
    if cantidad is None:
        return salida(
            "error",
            tipo=prod["tipo"],
            producto_id=prod["id"],
            variacion=variacion_real,
            error=f"Para contar '{prod['nombre']}' indica en 'cantidad' lo que hay físicamente (0 es válido).",
            resultado={"accion_efectiva": "contar"},
        )
    stock_actual = stocks.get(prod["id"], 0.0)
    if variacion_real:
        stock_actual = stocks_var.get((prod["id"], _norm(variacion_real)), 0.0)
    delta = round(float(cantidad) - stock_actual, 3)
    if abs(delta) <= _EPSILON:
        resolucion = "cuadrado"
    elif delta < 0:
        resolucion = "merma"
    elif costo is not None and float(costo) > 0:
        resolucion = "entrada_no_registrada"
    else:
        resolucion = "error_sistema"
    return salida(
        "listo",
        tipo=prod["tipo"],
        producto_id=prod["id"],
        variacion=variacion_real,
        resultado={
            "accion_efectiva": "contar",
            "stock_actual": stock_actual,
            "delta": delta,
            "resolucion_prevista": resolucion,
            "variacion": variacion_real or None,
        },
    )


def _revalidar(tenant_id: str, importacion_id: str, con_costos: bool) -> None:
    """Re-resuelve TODOS los renglones no aplicados contra la BD viva. Es
    idempotente y barato: una transacción, un executemany. Se corre al agregar,
    al ver y al confirmar (por si el stock cambió entre el preview y el ok)."""
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, nombre, nombre_norm, tipo, accion, estado, cantidad, "
                "costo, precio_venta, categoria, descripcion, unidad, "
                "visible_en_catalogo, variacion, etiqueta, recetas, resultado "
                "FROM mcp_importacion_renglones "
                "WHERE importacion_id = %s::uuid AND tenant_id = %s AND estado <> 'aplicado' "
                "ORDER BY id",
                (importacion_id, tenant_id),
            )
            filas = [dict(f) for f in cur.fetchall()]
            if not filas:
                conn.commit()
                return
            for r in filas:
                for col in ("cantidad", "costo", "precio_venta"):
                    if r.get(col) is not None:
                        r[col] = float(r[col])

            mapa, ambiguos = _mapa_productos(cur, tenant_id)
            stocks, stocks_var = _stock_vivo(cur, tenant_id)
            ultimos = _ultimos_lotes(cur, tenant_id)
            variaciones = _variaciones(cur, tenant_id)

            crear_tipos: dict[str, str] = {}
            for r in filas:
                if (r.get("resultado") or {}).get("forma_invalida"):
                    continue
                if (r.get("accion") or "auto") in ("crear", "auto"):
                    n = r["nombre_norm"]
                    if n not in mapa:
                        crear_tipos[n] = r.get("tipo") or "stock"

            updates = []
            for r in filas:
                if (r.get("resultado") or {}).get("forma_invalida"):
                    # Un error de forma solo se corrige reenviando la fila; no
                    # se pisa con una revalidación que lo "arreglaría" a medias.
                    continue
                res = _resolver_renglon(
                    r, mapa, ambiguos, stocks, stocks_var, ultimos,
                    variaciones, crear_tipos, con_costos,
                )
                updates.append((
                    res["estado"], res["pregunta"], res["error"], res["tipo"],
                    res["costo"], res["precio_venta"], res["variacion"],
                    res["visible_en_catalogo"], _json(res["categoria"]),
                    _json(res["recetas"]), _json(res["resultado"]),
                    res["producto_id"], r["id"], tenant_id,
                ))
            if updates:
                cur.executemany(
                    "UPDATE mcp_importacion_renglones SET estado = %s, pregunta = %s, "
                    "error = %s, tipo = %s, costo = %s, precio_venta = %s, "
                    "variacion = %s, visible_en_catalogo = %s, categoria = %s::jsonb, "
                    "recetas = %s::jsonb, resultado = %s::jsonb, producto_id = %s, "
                    "actualizada_en = now() WHERE id = %s AND tenant_id = %s",
                    updates,
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


# ──────────────────────────────────────────────────────────────────────────────
# Agregar renglones
# ──────────────────────────────────────────────────────────────────────────────


def agregar_renglones(
    tenant_id: str,
    clave_id: int,
    importacion_id: str,
    renglones: list[dict],
    con_costos: bool = False,
) -> dict:
    """Agrega/actualiza una tanda. Es idempotente por nombre normalizado y no
    toca el inventario: solo la bandeja."""
    session = _leer_sesion(tenant_id, importacion_id)
    if not session:
        return {"error": "No existe esa importación (o no pertenece a este negocio)."}
    if session["estado"] == "confirmada":
        return {
            "error": (
                "Esta importación ya se confirmó. Abre otra con "
                "abrir_importacion para agregar productos nuevos."
            )
        }
    if session["estado"] == "aplicando":
        return {"error": "La importación se está aplicando ahora; espera a que termine."}
    if session["estado"] != "abierta":
        return {"error": "La importación no está abierta."}
    if session.get("expira_en") and session["expira_en"] < _ahora_utc():
        # Sin esta guarda el agente podría seguir cargando filas a una bandeja
        # que confirmar ya no acepta: el trabajo se perdería al final.
        return {
            "error": (
                "La importación expiró (48 h). Ábrela de nuevo con "
                "abrir_importacion para seguir cargando renglones."
            )
        }

    if not isinstance(renglones, list) or not renglones:
        return {"error": "Envía 'renglones' como una lista no vacía."}
    if len(renglones) > MAX_RENGLONES_POR_LLAMADA:
        return {
            "error": (
                f"Envía máximo {MAX_RENGLONES_POR_LLAMADA} renglones por llamada; "
                "el resto en otra tanda (la bandeja no se cierra)."
            )
        }

    previas = query(
        "SELECT nombre_norm, estado FROM mcp_importacion_renglones "
        "WHERE importacion_id = %s::uuid AND tenant_id = %s",
        (importacion_id, tenant_id),
    )
    previas_map = {p["nombre_norm"]: p["estado"] for p in previas}

    parseados: list[dict] = []
    errores_entrada: list[dict] = []
    for i, raw in enumerate(renglones, start=1):
        fila, error = _parsear_renglon(raw)
        if error:
            errores_entrada.append({"fila": i, "error": error})
            continue
        fila["_indice"] = i
        parseados.append(fila)

    if not parseados and errores_entrada:
        return {
            "ok": False,
            "importacion_id": importacion_id,
            "errores_entrada": errores_entrada,
            "mensaje": "Ningún renglón tenía nombre: no se guardó nada.",
        }

    # Solo cuentan las filas NUEVAS: reenviar una tanda existente para corregir
    # no debe chocar con el tope (sería un falso "está lleno").
    nuevos = {
        f["nombre_norm"] for f in parseados if f["nombre_norm"] not in previas_map
    }
    if len(previas_map) + len(nuevos) > MAX_RENGLONES_POR_SESION:
        return {
            "error": (
                f"La importación supera el máximo de {MAX_RENGLONES_POR_SESION} "
                "renglones. Sepárala en dos importaciones."
            )
        }

    agregados = 0
    actualizados = 0
    aplicados_omitidos: list[str] = []
    vistos: set[str] = set()

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            for fila in parseados:
                n = fila["nombre_norm"]
                if previas_map.get(n) == "aplicado":
                    aplicados_omitidos.append(fila["nombre"])
                    continue
                cur.execute(
                    "INSERT INTO mcp_importacion_renglones "
                    "(importacion_id, tenant_id, nombre, nombre_norm, tipo, accion, "
                    " estado, cantidad, costo, precio_venta, categoria, descripcion, "
                    " unidad, visible_en_catalogo, variacion, etiqueta, recetas, "
                    " pregunta, error, resultado) "
                    "VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, "
                    "        %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb) "
                    "ON CONFLICT (importacion_id, nombre_norm) DO UPDATE SET "
                    "  nombre = EXCLUDED.nombre, tipo = EXCLUDED.tipo, "
                    "  accion = EXCLUDED.accion, estado = EXCLUDED.estado, "
                    "  cantidad = EXCLUDED.cantidad, costo = EXCLUDED.costo, "
                    "  precio_venta = EXCLUDED.precio_venta, categoria = EXCLUDED.categoria, "
                    "  descripcion = EXCLUDED.descripcion, unidad = EXCLUDED.unidad, "
                    "  visible_en_catalogo = EXCLUDED.visible_en_catalogo, "
                    "  variacion = EXCLUDED.variacion, etiqueta = EXCLUDED.etiqueta, "
                    "  recetas = EXCLUDED.recetas, pregunta = EXCLUDED.pregunta, "
                    "  error = EXCLUDED.error, resultado = EXCLUDED.resultado, "
                    "  actualizada_en = now() "
                    "WHERE mcp_importacion_renglones.estado <> 'aplicado' "
                    "RETURNING id",
                    (
                        importacion_id, tenant_id, fila["nombre"], n, fila["tipo"],
                        fila["accion"], fila["estado"], fila["cantidad"],
                        fila["costo"], fila["precio_venta"],
                        _json(fila["categoria"]), fila["descripcion"],
                        fila["unidad"], fila["visible_en_catalogo"],
                        fila["variacion"], fila["etiqueta"],
                        _json(fila["recetas"]), fila["pregunta"],
                        fila["error"], _json(fila["resultado"] or {}),
                    ),
                )
                if cur.fetchone() is None:
                    aplicados_omitidos.append(fila["nombre"])
                    continue
                if n in previas_map or n in vistos:
                    actualizados += 1
                else:
                    agregados += 1
                vistos.add(n)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)

    _revalidar(tenant_id, importacion_id, con_costos)
    todos = _leer_renglones(tenant_id, importacion_id)
    por_norm = {r["nombre_norm"]: r for r in todos}
    devueltos = []
    for fila in parseados:
        r = por_norm.get(fila["nombre_norm"])
        if r:
            devueltos.append(_compacto(r, con_costos))

    return {
        "ok": True,
        "importacion_id": importacion_id,
        "agregados": agregados,
        "actualizados": actualizados,
        "aplicados_omitidos": aplicados_omitidos,
        "errores_entrada": errores_entrada,
        "renglones": devueltos,
        "resumen": _resumen(todos),
        "siguiente_paso": (
            "Los renglones quedaron guardados (los 'duda' necesitan que le "
            "preguntes al dueño y los 'error' que corrijas esa fila). Cuando "
            "todo esté listo, ver_importacion y luego confirmar_importacion."
        ),
    }


# ──────────────────────────────────────────────────────────────────────────────
# Ver / confirmar / descartar
# ──────────────────────────────────────────────────────────────────────────────


def _compacto(r: dict, con_costos: bool) -> dict:
    """Renglón para el agente: solo lo accionable. Devolver la fila completa
    (con `resultado` y columnas internas) infla el contexto justo cuando más
    filas hay — y el agente termina perdiendo datos en vez de leerlos."""
    res = r.get("resultado") or {}
    fila = {
        "nombre": r["nombre"],
        "accion": res.get("accion_efectiva") or r.get("accion"),
        "estado": r.get("estado"),
        "tipo": r.get("tipo"),
        "cantidad": r.get("cantidad"),
        "precio_venta": r.get("precio_venta"),
    }
    if r.get("visible_en_catalogo") is not None:
        # Solo las altas deciden visibilidad; el gestor puede cambiarla luego.
        fila["visible_en_catalogo"] = r["visible_en_catalogo"]
    if con_costos:
        # El costo es información interna: solo viaja a claves con permiso.
        fila["costo"] = r.get("costo")
    if r.get("variacion"):
        fila["variacion"] = r["variacion"]
    if r.get("unidad"):
        fila["unidad"] = r["unidad"]
    for clave in ("stock_actual", "stock_despues", "delta", "resolucion_prevista",
                  "aplicado_accion", "producto_id"):
        if res.get(clave) is not None:
            fila[clave] = res[clave]
    # Avisos: el resolver usa `aviso` (uno solo) y el alta acumula `avisos`.
    avisos = res.get("avisos") or ([res["aviso"]] if res.get("aviso") else [])
    if avisos:
        fila["avisos"] = avisos
    if r.get("pregunta"):
        fila["pregunta"] = r["pregunta"]
    if r.get("error"):
        fila["error"] = r["error"]
    return fila


def ver_importacion(tenant_id: str, importacion_id: str, con_costos: bool = False) -> dict:
    """Preview acumulado. Re-resuelve contra la BD viva para que el stock y las
    dudas reflejen lo que hay AHORA (no lo que había al agregar la fila)."""
    session = _leer_sesion(tenant_id, importacion_id)
    if not session:
        return {"error": "No existe esa importación (o no pertenece a este negocio)."}
    if session["estado"] in ("abierta", "confirmada"):
        _revalidar(tenant_id, importacion_id, con_costos)

    renglones = _leer_renglones(tenant_id, importacion_id)
    resumen = _resumen(renglones)
    pendientes = [
        r for r in renglones if r.get("estado") in ("duda", "error")
    ]
    listos = [r for r in renglones if r.get("estado") == "listo"]
    aplicados = [r for r in renglones if r.get("estado") == "aplicado"]
    return {
        "ok": True,
        "importacion_id": importacion_id,
        "estado": session["estado"],
        "nota": session.get("nota") or "",
        "expira_en": _iso(session.get("expira_en")),
        "conteo_id": str(session["conteo_id"]) if session.get("conteo_id") else None,
        "resumen": resumen,
        "puede_confirmar": bool(listos) and not pendientes,
        "listos": [_compacto(r, con_costos) for r in listos],
        "pendientes": [_compacto(r, con_costos) for r in pendientes],
        "aplicados": [_compacto(r, con_costos) for r in aplicados],
        "siguiente_paso": (
            "Si hay dudas, pregúntale al dueño y reenvía SOLO esas filas con "
            "agregar_renglones. Si todo está listo, confirmar_importacion."
            if pendientes else
            "Todo listo: llama confirmar_importacion para aplicar."
            if listos else
            "No hay renglones pendientes. Abre otra importación si quieres cargar más."
        ),
    }


def _marcar_renglon(tenant_id: str, renglon_id: int, estado: str,
                    producto_id: int | None = None,
                    resultado: dict | None = None,
                    error: str | None = None,
                    pregunta: str | None = None) -> None:
    execute(
        "UPDATE mcp_importacion_renglones SET estado = %s, producto_id = %s, "
        "resultado = %s::jsonb, error = %s, pregunta = %s, actualizada_en = now() "
        "WHERE id = %s AND tenant_id = %s",
        (
            estado, producto_id, _json(resultado or {}), error, pregunta,
            renglon_id, tenant_id,
        ),
    )


def _producto_para_lote(tenant_id: str, producto_id: int) -> dict | None:
    filas = query(
        "SELECT id, Producto, COALESCE(Descripcion, '') AS descripcion, "
        "COALESCE(Imagen, 'No hay foto') AS imagen, tipo_producto, Estado "
        "FROM productos WHERE id = %s AND tenant_id = %s",
        (producto_id, tenant_id),
    )
    return filas[0] if filas else None


def _stock_producto(tenant_id: str, producto_id: int) -> float:
    filas = query(
        "SELECT COALESCE(SUM(Stock_Lote), 0) AS stock FROM lotes "
        "WHERE producto_id = %s AND tenant_id = %s AND Estado = 'Activo'",
        (producto_id, tenant_id),
    )
    return round(float(filas[0]["stock"] or 0), 3) if filas else 0.0


def _unidad_fraccionable(unidad: str) -> bool:
    """¿La unidad se vende por peso/medida? Misma lista que la migración 023
    usa para marcar producto.fraccionable: sin esto, un insumo cargado en kilos
    nacería como 'solo unidades enteras' y el POS no dejaría vender 0.5 kg."""
    u = _norm(unidad)
    if not u:
        return False
    if u in ("kg", "lt", "mt", "g", "ml", "m", "lb", "oz"):
        return True
    return any(p in u for p in ("kilo", "litro", "metro", "gramo", "mililitro"))


def _aplicar_crear(tenant_id: str, r: dict, nombres_ocupados: set) -> dict:
    """Crea un producto nuevo con el MISMO motor del alta (mcp_escritura)."""
    if r["nombre_norm"] in nombres_ocupados:
        return {
            "ok": False,
            "duda": (
                f"«{r['nombre']}» ya existe en el inventario (apareció entre el "
                "preview y la confirmación). ¿Es un restock o un conteo?"
            ),
        }

    resultado = r.get("resultado") or {}
    # `unidad` (‘kg’, ‘lt’…) es el sufijo de precio del producto: si la lista
    # trae la unidad, el producto nace vendiéndose por kilo/litro. La `etiqueta`
    # NO se aplica al alta (mcp_escritura no la acepta a propósito: es un dato
    # fino fuera del alcance del agente); se avisa para que el dueño lo sepa.
    avisos = list(resultado.get("avisos") or [])
    if _texto(r.get("etiqueta")):
        avisos.append(
            f"La etiqueta «{_texto(r.get('etiqueta'))}» no se aplica al crear el "
            "producto: queda pendiente de configurar aparte."
        )
    if avisos:
        resultado["avisos"] = avisos
    datos = {
        "nombre": r["nombre"],
        "tipo_producto": r.get("tipo") or "stock",
        "precio_venta": r.get("precio_venta") or 0.0,
        "costo": r.get("costo") or 0.0,
        "stock": (r.get("cantidad") or 0.0) if (r.get("tipo") or "stock") == "stock" else 0.0,
        "descripcion": r.get("descripcion") or "",
        "categoria": r.get("categoria") or ["General"],
        "recetas": r.get("recetas") or [],
        "visible_en_catalogo": r.get("visible_en_catalogo"),
        "sufijo_precio": _texto(r.get("unidad")),
        "fraccionable": (
            _unidad_fraccionable(r.get("unidad"))
            if (r.get("tipo") or "stock") == "stock" else False
        ),
    }
    creado = mcp_escritura.confirmar(tenant_id, datos)
    if not isinstance(creado, dict) or creado.get("error") or creado.get("ok") is False:
        return {
            "ok": False,
            "error": (creado or {}).get("error") or "No se pudo crear el producto.",
        }
    nombre_norm = r["nombre_norm"]
    nombres_ocupados.add(nombre_norm)
    return {
        "ok": True,
        "producto_id": creado.get("producto_id"),
        "resultado": {
            **resultado,
            "aplicado_accion": "crear",
            "producto_id": creado.get("producto_id"),
            "tipo": datos["tipo_producto"],
            "stock_inicial": datos["stock"],
        },
    }


def _aplicar_restock(tenant_id: str, r: dict, importacion_id: str) -> dict:
    producto_id = int(r["producto_id"])
    prod = _producto_para_lote(tenant_id, producto_id)
    if not prod:
        return {"ok": False, "error": "El producto ya no existe: vuelve a agregar la fila."}
    if (prod.get("tipo_producto") or "stock") != "stock":
        return {"ok": False, "error": f"'{prod['Producto']}' ya no es un producto físico."}
    if (prod.get("Estado") or "Activo") != "Activo":
        return {"ok": False, "error": f"'{prod['Producto']}' está inactivo."}
    if r.get("costo") is None or float(r["costo"]) <= 0:
        return {"ok": False, "error": "La fila no tiene costo de compra (>0)."}

    # Idempotencia real: el ledger guarda la importación como referencia. Si un
    # reintento llega después de un crash (movimiento escrito, renglón aún no
    # marcado), NO se suma el stock dos veces. La VARIACIÓN entra en la llave:
    # dos renglones del mismo producto (talla M y talla G) comparten
    # producto_id y referencia, y sin variación el segundo se saltaría.
    variacion_ref = _texto(r.get("variacion"))
    ya = query(
        "SELECT 1 FROM inventario_movimientos WHERE tenant_id = %s AND producto_id = %s "
        "AND referencia_id = %s AND origen = 'restock' "
        "AND COALESCE(variacion, '') = %s LIMIT 1",
        (tenant_id, producto_id, importacion_id, variacion_ref),
    )
    if ya:
        return {
            "ok": True,
            "resultado": {
                **(r.get("resultado") or {}),
                "aplicado_accion": "restock",
                "producto_id": producto_id,
                "ya_aplicado": True,
                "stock_despues": _stock_producto(tenant_id, producto_id),
            },
        }

    movido = agregar_lote(
        producto=prod["Producto"],
        descripcion=_texto(prod.get("descripcion")),
        costo=float(r["costo"]),
        precio_venta=float(r.get("precio_venta") or 0),
        stock=float(r["cantidad"]),
        imagen=str(prod.get("imagen") or "No hay foto"),
        categoria=["General"],  # solo aplica si el producto no existiera (aquí no)
        tenant_id=tenant_id,
        variacion=_texto(r.get("variacion")),
        etiqueta=_texto(r.get("etiqueta")),
        referencia_id=importacion_id,
        concepto="Restock desde importación del agente IA",
    )
    if not isinstance(movido, dict) or movido.get("ok") is False:
        return {
            "ok": False,
            "error": (movido or {}).get("mensaje") or "No se pudo aplicar el restock.",
        }

    stock_despues = _stock_producto(tenant_id, producto_id)
    return {
        "ok": True,
        "resultado": {
            **(r.get("resultado") or {}),
            "aplicado_accion": "restock",
            "producto_id": producto_id,
            "accion_lote": movido.get("accion"),
            "cantidad": float(r["cantidad"]),
            "stock_despues": stock_despues,
        },
    }


def _aplicar_conteos(tenant_id: str, filas: list[dict]) -> dict:
    """Aplica los renglones 'contar' con el motor REAL de conteos: abre un
    conteo parcial, captura lo contado y lo cierra con sus resoluciones. Queda
    en el historial del gestor como cualquier conteo hecho a mano."""
    if not filas:
        return {"ok": True, "aplicados": [], "errores": [], "conteo_id": None}

    ids = sorted({int(r["producto_id"]) for r in filas if r.get("producto_id")})
    prods = query(
        "SELECT id, Producto, tipo_producto, Estado FROM productos "
        "WHERE tenant_id = %s AND id = ANY(%s)",
        (tenant_id, ids),
    )
    por_id = {int(p["id"]): p for p in prods}

    validas: list[dict] = []
    errores: list[tuple[dict, str]] = []
    for r in filas:
        p = por_id.get(int(r["producto_id"])) if r.get("producto_id") else None
        if not p:
            errores.append((r, "El producto ya no existe: vuelve a agregar la fila."))
            continue
        if (p.get("tipo_producto") or "stock") != "stock":
            errores.append((r, f"'{p['Producto']}' ya no es un producto físico."))
            continue
        if (p.get("Estado") or "Activo") != "Activo":
            errores.append((r, f"'{p['Producto']}' está inactivo."))
            continue
        validas.append({**r, "_producto_real": p["Producto"]})

    if not validas:
        return {"ok": True, "aplicados": [], "errores": errores, "conteo_id": None}

    # Stock vivo por (producto, variación REAL) ANTES de abrir. Es el mismo
    # agregado que congela el snapshot del conteo (_AGRUPADO_SQL), así que sirve
    # de espejo: si una fila no aparece aquí, el conteo tampoco la va a tener.
    consulta = query(
        "SELECT p.Producto AS producto, COALESCE(v.nombre, '') AS variacion, "
        "COALESCE(SUM(l.Stock_Lote), 0) AS stock "
        "FROM productos p "
        "LEFT JOIN lotes l ON l.producto_id = p.id AND l.tenant_id = p.tenant_id "
        "  AND l.Estado = 'Activo' "
        "LEFT JOIN producto_variaciones v ON v.id = l.variacion_id "
        "WHERE p.tenant_id = %s AND p.id = ANY(%s) "
        "AND p.Estado = 'Activo' AND p.tipo_producto = 'stock' "
        "GROUP BY p.Producto, COALESCE(v.nombre, '')",
        (tenant_id, sorted({int(r["producto_id"]) for r in validas})),
    )
    vivo: dict[tuple[str, str], float] = {
        (f["producto"], _texto(f["variacion"])): float(f["stock"] or 0) for f in consulta
    }

    # El conteo captura por (producto, variación EXACTA). Una variación sin
    # lotes no existe en el snapshot: `guardar_capturas` la ignoraría en
    # silencio y el renglón se marcaría "aplicado" sin haber contado nada.
    # Por eso se valida antes de abrir y esas filas quedan como error.
    en_conteo: list[dict] = []
    claves: dict[int, tuple[str, str]] = {}
    for r in validas:
        nombre_real = r["_producto_real"]
        variacion_real = _texto(r.get("variacion"))
        if variacion_real and (nombre_real, variacion_real) not in vivo:
            # Puede diferir solo en acentos/mayúsculas: se busca por norm.
            for (p_nom, v_nom) in vivo:
                if p_nom == nombre_real and _norm(v_nom) == _norm(variacion_real):
                    variacion_real = v_nom
                    break
        clave = (nombre_real, variacion_real)
        if clave not in vivo:
            errores.append((
                r,
                (
                    f"«{nombre_real}» (variación '{variacion_real or 'base'}') no "
                    "tiene lotes registrados todavía, así que un conteo no puede "
                    "ajustarla. Regístrala primero con accion='restock' y vuelve "
                    "a contarla."
                ),
            ))
            continue
        claves[r["id"]] = clave
        en_conteo.append(r)

    if not en_conteo:
        return {"ok": True, "aplicados": [], "errores": errores, "conteo_id": None}

    abierto = conteos.abrir_conteo(
        tenant_id, {"producto_ids": sorted({int(r["producto_id"]) for r in en_conteo})}
    )
    if not abierto.get("ok"):
        return {
            "ok": False,
            "tipo": abierto.get("tipo"),
            "mensaje": abierto.get("mensaje") or "No se pudo abrir el conteo.",
            "aplicados": [],
            "errores": errores,
            "conteo_id": None,
        }
    conteo_id = str(abierto["conteo"]["id"])

    capturas = []
    for r in en_conteo:
        clave = claves[r["id"]]
        capturas.append({
            "producto": clave[0],
            "variacion": clave[1],
            "contado": float(r["cantidad"]),
        })
    guardado = conteos.guardar_capturas(conteo_id, tenant_id, capturas)
    if not guardado.get("ok"):
        # No dejamos el conteo abierto bloqueando al tenant: se cierra como
        # "sin contar" y las filas quedan listas para reintentar.
        conteos.cerrar_conteo(conteo_id, tenant_id, [])
        return {
            "ok": False,
            "mensaje": guardado.get("mensaje") or "No se pudieron capturar los conteos.",
            "aplicados": [],
            "errores": errores,
            "conteo_id": None,
        }

    # Red de seguridad: si alguna captura no encontró su renglón (carrera con
    # una baja/renombre), NO se marca aplicada: se reporta como error.
    faltantes = {
        (x.get("producto"), _texto(x.get("variacion")))
        for x in (guardado.get("no_encontrados") or [])
    }
    if faltantes:
        restantes = []
        for r in en_conteo:
            if claves[r["id"]] in faltantes:
                errores.append((
                    r,
                    (
                        f"«{claves[r['id']][0]}» cambió mientras se contaba: el "
                        "conteo no pudo registrar esa fila. Revisa el producto y "
                        "vuelve a agregar el renglón."
                    ),
                ))
            else:
                restantes.append(r)
        en_conteo = restantes
        if not en_conteo:
            conteos.cerrar_conteo(conteo_id, tenant_id, [])
            return {"ok": True, "aplicados": [], "errores": errores, "conteo_id": None}

    resoluciones = []
    for r in en_conteo:
        clave = claves[r["id"]]
        actual = vivo.get(clave, 0.0)
        delta = round(float(r["cantidad"]) - actual, 3)
        if abs(delta) <= _EPSILON:
            resolucion = "error_sistema"  # el motor lo marca 'cuadrado' igual
        elif delta < 0:
            resolucion = "merma"
        elif r.get("costo") is not None and float(r["costo"]) > 0:
            resolucion = "entrada_no_registrada"
        else:
            resolucion = "error_sistema"
        resoluciones.append({
            "producto": clave[0],
            "variacion": clave[1],
            "resolucion": resolucion,
            "costo": r.get("costo"),
            "precio_venta": r.get("precio_venta"),
        })

    cierre = conteos.cerrar_conteo(conteo_id, tenant_id, resoluciones)
    if not cierre.get("ok"):
        # Igual que arriba: no bloqueamos al tenant con un conteo abierto.
        conteos.cerrar_conteo(conteo_id, tenant_id, [])
        return {
            "ok": False,
            "mensaje": cierre.get("mensaje") or "No se pudo cerrar el conteo.",
            "aplicados": [],
            "errores": errores,
            "conteo_id": None,
        }

    resumen_conteo = cierre.get("resumen") or {}
    aplicados = [
        {
            "renglon": r,
            "resultado": {
                **(r.get("resultado") or {}),
                "aplicado_accion": "contar",
                "producto_id": int(r["producto_id"]),
                "variacion": claves[r["id"]][1] or None,
                "conteo_id": conteo_id,
                "resumen_conteo": resumen_conteo,
            },
        }
        for r in en_conteo
    ]
    return {
        "ok": True,
        "aplicados": aplicados,
        "errores": errores,
        "conteo_id": conteo_id,
        "resumen_conteo": resumen_conteo,
    }


def confirmar_importacion(
    tenant_id: str,
    clave_id: int,
    importacion_id: str,
    estricto: bool = True,
    con_costos: bool = False,
) -> dict:
    """Aplica lo guardado. En modo estricto (default) no aplica NADA si queda
    una duda o un error. En modo tolerante aplica lo resuelto y reporta lo
    omitido. Un renglón aplicado no se repite: reintentar solo continúa."""
    if not _uuid_ok(importacion_id):
        return {"error": "No existe esa importación (o no pertenece a este negocio)."}
    limpiar_expiradas()

    reclamada = query(
        "UPDATE mcp_importaciones SET estado = 'aplicando', actualizada_en = now() "
        "WHERE id = %s::uuid AND tenant_id = %s AND estado = 'abierta' "
        "AND expira_en >= now() RETURNING id",
        (importacion_id, tenant_id),
    )
    if not reclamada:
        session = _leer_sesion(tenant_id, importacion_id)
        if not session:
            return {"error": "No existe esa importación (o no pertenece a este negocio)."}
        if session["estado"] == "confirmada":
            return {
                "ok": True,
                "ya_confirmada": True,
                "importacion_id": importacion_id,
                "mensaje": "La importación ya estaba confirmada y aplicada.",
            }
        if session["estado"] == "aplicando":
            return {"error": "La importación se está aplicando ahora; espera a que termine."}
        if session["estado"] == "descartada":
            return {"error": "La importación fue descartada."}
        return {"error": "La importación expiró (48 h). Ábrela de nuevo con abrir_importacion."}

    def _liberar() -> None:
        execute(
            "UPDATE mcp_importaciones SET estado = 'abierta', actualizada_en = now() "
            "WHERE id = %s::uuid AND tenant_id = %s AND estado = 'aplicando'",
            (importacion_id, tenant_id),
        )

    try:
        _revalidar(tenant_id, importacion_id, con_costos)
        filas = _leer_renglones(tenant_id, importacion_id)
        if not filas:
            _liberar()
            return {"error": "La importación no tiene renglones: agrega algunos primero."}

        pendientes = [r for r in filas if r.get("estado") in ("duda", "error")]
        listos = [r for r in filas if r.get("estado") == "listo"]

        if estricto and pendientes:
            _liberar()
            return {
                "ok": False,
                "tipo": "pendientes",
                "importacion_id": importacion_id,
                "mensaje": (
                    "No se aplicó nada: hay renglones en duda o con error. "
                    "Resuélvelos (o confirma con estricto=false para aplicar "
                    "solo los listos)."
                ),
                "pendientes": pendientes,
                "resumen": _resumen(filas),
            }

        if not listos:
            resumen = _resumen(filas)
            if pendientes:
                _liberar()
                return {
                    "ok": False,
                    "tipo": "pendientes",
                    "importacion_id": importacion_id,
                    "mensaje": "No hay renglones listos para aplicar; solo dudas o errores.",
                    "pendientes": pendientes,
                    "resumen": resumen,
                }
            # Todo ya estaba aplicado: la sesión se confirma.
            execute(
                "UPDATE mcp_importaciones SET estado = 'confirmada', "
                "confirmada_en = now(), actualizada_en = now(), resumen = %s::jsonb "
                "WHERE id = %s::uuid AND tenant_id = %s",
                (_json(resumen), importacion_id, tenant_id),
            )
            return {
                "ok": True,
                "importacion_id": importacion_id,
                "mensaje": "No había nada pendiente: la importación ya estaba aplicada.",
                "resumen": resumen,
            }

        efectivas: dict[int, str] = {}
        for r in listos:
            efectivas[r["id"]] = (r.get("resultado") or {}).get("accion_efectiva") or r.get("accion")

        # Cuota de escrituras: se consume UNA por importación aplicada (no una
        # por producto). Se comprueba justo antes de tocar el inventario y
        # DESPUÉS de la validación estricta: un intento que no aplica nada
        # (hay dudas/errores) no debe gastar cuota.
        if clave_id and not contar_escritura(clave_id):
            _liberar()
            return {
                "error": (
                    "Límite diario de escrituras alcanzado para esta clave. La "
                    "bandeja quedó intacta: el dueño puede ajustar el límite en "
                    "Ajustes → Negocio → Conectar mi IA y reintentar."
                )
            }

        # ── 1. Altas: insumos primero y platillos después (las recetas
        #       necesitan que sus materiales ya existan). ───────────────────
        errores_aplicacion: list[dict] = []
        mapa_actual = query(
            "SELECT Producto FROM productos WHERE tenant_id = %s", (tenant_id,)
        )
        nombres_ocupados = {_norm(p["Producto"]) for p in mapa_actual}
        crear = [
            r for r in listos
            if efectivas.get(r["id"]) == "crear"
        ]
        crear.sort(key=lambda r: ((r.get("tipo") or "stock") == "compuesto", r["id"]))
        for r in crear:
            res = _aplicar_crear(tenant_id, r, nombres_ocupados)
            if res["ok"]:
                _marcar_renglon(
                    tenant_id, r["id"], "aplicado",
                    producto_id=res.get("producto_id"),
                    resultado=res["resultado"],
                )
            elif res.get("duda"):
                errores_aplicacion.append({
                    "nombre": r["nombre"], "motivo": "duda", "detalle": res["duda"],
                })
                _marcar_renglon(
                    tenant_id, r["id"], "duda",
                    producto_id=r.get("producto_id"),
                    resultado=r.get("resultado") or {},
                    pregunta=res["duda"],
                )
            else:
                errores_aplicacion.append({
                    "nombre": r["nombre"], "motivo": "error", "detalle": res["error"],
                })
                _marcar_renglon(
                    tenant_id, r["id"], "error",
                    producto_id=r.get("producto_id"),
                    resultado=r.get("resultado") or {},
                    error=res["error"],
                )

        # ── 2. Restocks (motor de lotes / PEPS). ────────────────────────────
        restock = [r for r in listos if efectivas.get(r["id"]) == "restock"]
        for r in restock:
            res = _aplicar_restock(tenant_id, r, importacion_id)
            if res["ok"]:
                _marcar_renglon(
                    tenant_id, r["id"], "aplicado",
                    producto_id=int(r["producto_id"]),
                    resultado=res["resultado"],
                )
            else:
                errores_aplicacion.append({
                    "nombre": r["nombre"], "motivo": "error", "detalle": res["error"],
                })
                _marcar_renglon(
                    tenant_id, r["id"], "error",
                    producto_id=r.get("producto_id"),
                    resultado=r.get("resultado") or {},
                    error=res["error"],
                )

        # ── 3. Conteos: un conteo REAL por confirmación (parcial). ──────────
        contar = [r for r in listos if efectivas.get(r["id"]) == "contar"]
        conteo_id = None
        conteo_error = None
        conteo_resumen = None
        if contar:
            resumen_conteo = _aplicar_conteos(tenant_id, contar)
            if resumen_conteo.get("ok"):
                conteo_id = resumen_conteo.get("conteo_id")
                conteo_resumen = resumen_conteo.get("resumen_conteo")
                for item in resumen_conteo.get("aplicados") or []:
                    r = item["renglon"]
                    _marcar_renglon(
                        tenant_id, r["id"], "aplicado",
                        producto_id=int(r["producto_id"]),
                        resultado=item["resultado"],
                    )
                for r, mensaje in resumen_conteo.get("errores") or []:
                    errores_aplicacion.append({
                        "nombre": r["nombre"], "motivo": "error", "detalle": mensaje,
                    })
                    _marcar_renglon(
                        tenant_id, r["id"], "error",
                        producto_id=r.get("producto_id"),
                        resultado=r.get("resultado") or {},
                        error=mensaje,
                    )
            else:
                # Las filas quedan como estaban (listas): se reintenta cuando
                # el obstáculo se resuelva (ej. cerrar el conteo abierto).
                conteo_error = resumen_conteo.get("mensaje")
                for r, mensaje in resumen_conteo.get("errores") or []:
                    errores_aplicacion.append({
                        "nombre": r["nombre"], "motivo": "error", "detalle": mensaje,
                    })
                    _marcar_renglon(
                        tenant_id, r["id"], "error",
                        producto_id=r.get("producto_id"),
                        resultado=r.get("resultado") or {},
                        error=mensaje,
                    )

        # ── 4. Cierre de la sesión ──────────────────────────────────────────
        finales = _leer_renglones(tenant_id, importacion_id)
        resumen = _resumen(finales)
        quedan = [r for r in finales if r.get("estado") in ("listo", "duda", "error")]
        estado_final = "abierta" if quedan else "confirmada"

        execute(
            "UPDATE mcp_importaciones SET estado = %s, resumen = %s::jsonb, "
            "conteo_id = COALESCE(%s::uuid, conteo_id), "
            "confirmada_en = CASE WHEN %s = 'confirmada' THEN now() ELSE confirmada_en END, "
            "actualizada_en = now() WHERE id = %s::uuid AND tenant_id = %s",
            (estado_final, _json(resumen), conteo_id, estado_final, importacion_id, tenant_id),
        )

        try:
            registrar_actividad(
                tenant_id, "producto", "importacion", "crear",
                resumen=(
                    f"El agente IA aplicó una importación: {resumen['creados']} "
                    f"creado(s), {resumen['restockeados']} restock(s), "
                    f"{resumen['contados']} conteo(s)"
                ),
                entidad_id=importacion_id,
                detalle={
                    "origen": "agente_ia",
                    "importacion_id": importacion_id,
                    "clave_id": clave_id,
                    "resumen": resumen,
                    "conteo_id": conteo_id,
                    "aplicada_parcial": bool(quedan),
                },
                clave_id=clave_id,
            )
        except Exception:
            pass

        # El costo de la merma es información interna: solo viaja con permiso.
        if conteo_resumen and not con_costos:
            conteo_resumen = {
                k: v for k, v in conteo_resumen.items() if k != "merma_costo"
            }

        respuesta = {
            "ok": True,
            "importacion_id": importacion_id,
            "estado": estado_final,
            "aplicada_parcial": bool(quedan),
            "resumen": resumen,
            "conteo_id": conteo_id,
            "resumen_conteo": conteo_resumen,
            "errores_aplicacion": errores_aplicacion,
            "siguiente_paso": (
                "Quedan renglones pendientes: revisa ver_importacion, resuelve "
                "las dudas/errores y vuelve a confirmar. Los ya aplicados no se "
                "repiten."
                if quedan else
                "Importación aplicada por completo. El historial del gestor "
                "muestra el alta/restock y, si hubo, el conteo con sus resoluciones."
            ),
        }
        if conteo_error:
            respuesta["aviso_conteo"] = (
                f"Los conteos no se aplicaron: {conteo_error} "
                "Las filas de conteo siguen listas para reintentar."
            )
        return respuesta
    except Exception as e:
        _liberar()
        return {"error": f"No se pudo confirmar la importación: {e}"}


def descartar_importacion(tenant_id: str, importacion_id: str) -> dict:
    """Descarta la bandeja SIN tocar inventario. Una confirmada no se descarta.

    Se marca 'descartada' (no se borra en el acto): así el dueño puede ver qué
    pasó si vuelve a abrir, y la limpieza de TTL termina de borrarla."""
    session = _leer_sesion(tenant_id, importacion_id)
    if not session:
        return {"error": "No existe esa importación (o no pertenece a este negocio)."}
    if session["estado"] == "confirmada":
        return {"error": "La importación ya se confirmó; no se puede descartar."}
    if session["estado"] == "aplicando":
        return {"error": "La importación se está aplicando ahora; espera a que termine."}
    execute(
        "UPDATE mcp_importaciones SET estado = 'descartada', actualizada_en = now() "
        "WHERE id = %s::uuid AND tenant_id = %s",
        (importacion_id, tenant_id),
    )
    return {
        "ok": True,
        "importacion_id": importacion_id,
        "mensaje": "Importación descartada. No se tocó el inventario.",
    }
