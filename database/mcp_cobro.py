# ==============================================================================
# backend/database/mcp_cobro.py
# Registrar VENTAS desde el agente IA (rol Cajero): proponer_venta →
# confirmar_venta.
#
# El humano es el guardián: proponer arma el carrito, corre TODA la validación
# y devuelve el desglose REAL (nombres y precios de la BD) para que el dueño
# lo apruebe en el chat; confirmar lo registra con el MISMO motor del POS
# (cobrar_carrito: PEPS con bloqueo de lotes, pago, orden con n_ticket, turno
# abierto si hay caja). El agente nunca toca lotes ni totales por su cuenta.
#
# Reglas de diseño:
#   - El borrador solo guarda productos RESUELTOS por el backend (id + nombre
#     real): un producto inventado es estructuralmente imposible de registrar.
#   - El agente NUNCA calcula precios: si no envía precio_real se usa el de los
#     lotes con la MISMA expresión del catálogo público (mcp_catalogo).
#   - Venta libre: exige descripcion + precio_real + motivo (el motivo queda
#     en el Historial); aviso (no bloqueo) si la descripcion parece estar en
#     el inventario — contención de tokens normalizados, cero heurística.
#   - Fail-closed: cualquier dato que no resuelva aborta ANTES de crear el
#     borrador. Sin costos ni ganancia en la respuesta (nunca viajan — el
#     motor los captura internamente y esta capa no los expone).
#   - Alcance: productos físicos ('stock') y COMPUESTOS ('compuesto': platillos
#     con receta, que descuentan sus ingredientes vía cobrar_carrito). Los
#     servicios, clientes y canje de puntos quedan fuera (igual que el resto
#     del MCP).
# ==============================================================================

import re
from datetime import date

from database import mcp_borradores
from database.actividad import registrar_actividad
from database.conexion import query
from database.helpers import hoy_negocio
from database.mcp_catalogo import _PRECIO_VENTA_LECTURA, _normalizar
from database.ventas import METODOS_PAGO, actualizar_orden, cobrar_carrito

# Cota anti-abuso: un ticket razonable no tiene más renglones que esto.
MAX_ITEMS = 50

# Métodos de pago que el agente puede declarar: los del POS menos 'puntos'
# (el canje exige cliente y saldo del ledger — fuera del alcance v1).
METODOS_VENTA = ("efectivo", "tarjeta_debito", "tarjeta_credito", "mixto")

# Resolución de UN producto por id (o nombre exacto) con su precio default
# de lotes: MAX(Precio_Venta) entre lotes CON stock; si ninguno tiene stock,
# el MAX histórico de los lotes activos (idéntico al catálogo público).
# El stock disponible viaja en el desglose: es la evidencia que le permite al
# agente mostrar "propones 2 y hay 1" sin inventar números.
_SQL_PRODUCTO = f"""
    SELECT p.id, p.Producto AS producto, p.tipo_producto, p.fraccionable,
           p.Estado AS estado,
           COALESCE(SUM(CASE WHEN l.Stock_Lote > 0 THEN l.Stock_Lote END), 0) AS stock,
           COALESCE(p.precio_servicio, 0) AS precio_servicio,
           {_PRECIO_VENTA_LECTURA} AS precio
    FROM productos p
    LEFT JOIN lotes l ON l.producto_id = p.id AND l.tenant_id = p.tenant_id
                      AND l.Estado = 'Activo'
    WHERE p.id = %s AND p.tenant_id = %s
    GROUP BY p.id, p.Producto, p.tipo_producto, p.fraccionable, p.Estado,
             p.precio_servicio
"""

_SQL_PRODUCTO_POR_NOMBRE = f"""
    SELECT p.id, p.Producto AS producto, p.tipo_producto, p.fraccionable,
           p.Estado AS estado,
           COALESCE(SUM(CASE WHEN l.Stock_Lote > 0 THEN l.Stock_Lote END), 0) AS stock,
           COALESCE(p.precio_servicio, 0) AS precio_servicio,
           {_PRECIO_VENTA_LECTURA} AS precio
    FROM productos p
    LEFT JOIN lotes l ON l.producto_id = p.id AND l.tenant_id = p.tenant_id
                      AND l.Estado = 'Activo'
    WHERE p.Producto = %s AND p.tenant_id = %s
    GROUP BY p.id, p.Producto, p.tipo_producto, p.fraccionable, p.Estado,
             p.precio_servicio
"""

# Lote del producto que el agente pidió explícitamente (id_lote): debe existir,
# pertenecer a ese producto/tenant y estar activo; el costo JAMÁS se selecciona.
_SQL_LOTE = """
    SELECT l.id, l.Stock_Lote AS stock, l.variacion_id
    FROM lotes l
    WHERE l.id = %s AND l.producto_id = %s AND l.tenant_id = %s
      AND l.Estado = 'Activo'
"""

# Variaciones del producto con su precio PROPIO y el stock de SUS lotes. Es la
# fuente de verdad para vender un físico con tamaños/presentaciones: el precio
# agregado (MAX de lotes) y el stock total no sirven para cobrar la grande sin
# cobrar la chica. Si la lista viene vacía, el producto no maneja variaciones.
_SQL_VARIACIONES = """
    SELECT v.id, v.nombre, v.precio,
           COALESCE((SELECT SUM(l.Stock_Lote) FROM lotes l
                     WHERE l.variacion_id = v.id AND l.Estado = 'Activo'
                       AND l.tenant_id = v.tenant_id), 0) AS stock
    FROM producto_variaciones v
    WHERE v.producto_id = %s AND v.tenant_id = %s
    ORDER BY v.nombre ASC
"""

# Nombres del inventario activo (físicos + compuestos) para el aviso
# anti-flojera de la venta libre: si la descripcion contiene TODOS los tokens
# del nombre de un producto, probablemente ese producto sí existía. Solo se
# ejecuta si hay renglones de venta libre; es la única consulta extra y el
# precio sale gratis de la misma expresión del catálogo (para mostrarlo en el
# aviso).
_SQL_NOMBRES = f"""
    SELECT p.id, p.Producto AS producto, {_PRECIO_VENTA_LECTURA} AS precio
    FROM productos p
    LEFT JOIN lotes l ON l.producto_id = p.id AND l.tenant_id = p.tenant_id
                      AND l.Estado = 'Activo'
    WHERE p.tenant_id = %s AND p.Estado = 'Activo'
      AND p.tipo_producto IN ('stock', 'compuesto')
    GROUP BY p.id, p.Producto, p.precio_servicio
"""

# El producto genérico 'Venta libre' del tenant (migración 036): el motor de
# cobro lo resuelve por NOMBRE dentro de su transacción, así que aquí se
# traduce el item de venta libre al nombre real de ese producto en el momento
# del cobro (si el dueño lo borró o lo desactivó → error, no inventario sucio).
_SQL_GENERICO = """
    SELECT p.Producto AS producto
    FROM productos p
    WHERE p.tenant_id = %s AND p.es_generico = true AND p.Estado = 'Activo'
    LIMIT 1
"""


# ── Validación de pago (fail-early: espejo de _procesar_pago de ventas.py) ────

def _validar_terminales_pago(tenant_id: str, pago) -> str | None:
    """Si el pago referencia terminal_id (simple o dentro de pagos), verifica
    que exista en el tenant. Evita que el cobro falle al final o que la
    comisión bancaria quede en 0 por un id inventado."""
    if not isinstance(pago, dict):
        return None
    ids: list[str] = []
    if pago.get("terminal_id"):
        ids.append(str(pago["terminal_id"]).strip())
    for p in pago.get("pagos") or []:
        if isinstance(p, dict) and p.get("terminal_id"):
            ids.append(str(p["terminal_id"]).strip())
    if not ids:
        return None
    import uuid as _uuid
    for tid in dict.fromkeys(ids):
        try:
            _uuid.UUID(tid)
        except ValueError:
            return f"terminal_id inválido: '{tid}' (debe ser un UUID de listar_terminales)."
        existe = query(
            "SELECT 1 FROM terminales WHERE id = %s::uuid AND tenant_id = %s",
            (tid, tenant_id),
        )
        if not existe:
            return f"No existe la terminal {tid} en este negocio. Usa listar_terminales."
    return None


def _validar_pago(pago, total_estimado: float) -> str | None:
    """
    Devuelve el mensaje de error si el pago no pasaría el motor de cobro; None
    si es válido (o si no viene pago: venta sin método, como el papel).
    El motor recalcula el total REAL al cobrar; aquí se valida contra el
    desglose resuelto para que el error salga ANTES de crear el borrador.
    """
    if pago is None:
        return None
    if not isinstance(pago, dict):
        return "El pago debe ser un objeto {metodo, monto_recibido?, propina?, pagos?}."

    metodo = str(pago.get("metodo") or "").strip()
    if metodo not in METODOS_VENTA:
        return (
            f"Método de pago inválido: '{metodo}'. Usa 'efectivo', "
            "'tarjeta_debito', 'tarjeta_credito' o 'mixto' (deja el pago "
            "completo vacío para registrar la venta sin método)."
        )

    propina = pago.get("propina")
    if propina is not None:
        try:
            propina = float(propina)
        except (TypeError, ValueError):
            return "La propina debe ser un número."
        if propina < 0:
            return "La propina no puede ser negativa."
    propina = round(propina or 0, 2)
    total_a_pagar = round(total_estimado + propina, 2)

    if metodo == "efectivo":
        if pago.get("monto_recibido") is None:
            return (
                "El pago en efectivo requiere monto_recibido (cuánto le dio el "
                "cliente): sin eso no se puede calcular el cambio. Si no lo "
                "sabes, no envíes el pago y el ticket queda sin método."
            )
        try:
            recibido = round(float(pago["monto_recibido"]), 2)
        except (TypeError, ValueError):
            return "El monto_recibido debe ser un número."
        if recibido < total_a_pagar:
            return (
                f"El monto recibido (${recibido:.2f}) es menor al total a "
                f"pagar (${total_a_pagar:.2f})."
            )

    elif metodo == "mixto":
        pagos = pago.get("pagos") or []
        if not isinstance(pagos, list) or len(pagos) < 2:
            return "El pago mixto requiere una lista 'pagos' con al menos dos pagos."
        suma = 0.0
        for p in pagos:
            if not isinstance(p, dict):
                return "Cada pago de la lista 'pagos' debe ser un objeto {metodo, monto}."
            m = str(p.get("metodo") or "").strip()
            if m not in METODOS_PAGO:
                return (
                    f"Método de pago inválido dentro de 'pagos': '{m}'. Usa "
                    "'efectivo', 'tarjeta_debito' o 'tarjeta_credito'."
                )
            try:
                monto = round(float(p.get("monto")), 2)
            except (TypeError, ValueError):
                return "El monto de cada pago debe ser un número mayor a 0."
            if monto <= 0:
                return "Los montos de cada pago deben ser mayores a 0."
            suma += monto
        if abs(suma - total_a_pagar) > 0.01:
            return (
                f"La suma de los pagos (${suma:.2f}) no coincide con el total "
                f"a pagar (${total_a_pagar:.2f}): debe cuadrar (±1 centavo)."
            )

    return None


def _validar_fecha(fecha, tenant_id: str) -> str | None:
    """Formato estricto YYYY-MM-DD y nunca futura (el ticket no se paga mañana)."""
    if fecha is None or not str(fecha).strip():
        return None
    fecha = str(fecha).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha):
        return (
            f"Fecha del ticket inválida: '{fecha}'. Usa el formato YYYY-MM-DD "
            "(solo el día: la hora la pone el gestor)."
        )
    try:
        dia = date.fromisoformat(fecha)
    except ValueError:
        return f"Fecha del ticket inválida: '{fecha}' no es un día real del calendario."
    if dia > hoy_negocio(tenant_id):
        return "La fecha del ticket no puede ser futura."
    return None


def _avisos_venta_libre(descripciones: list[str], tenant_id: str) -> list[dict]:
    """
    Anti-flojera (aviso, no bloqueo): por cada descripcion de venta libre,
    ¿algún producto del inventario contiene TODOS sus tokens normalizados?
    Devuelve {descripcion, producto, precio} por coincidencia — el dueño decide
    en el desglose si era venta libre o producto del inventario.
    """
    if not descripciones:
        return []
    filas = query(_SQL_NOMBRES, (tenant_id,))
    if not filas:
        return []
    avisos = []
    for desc in descripciones:
        tokens = _normalizar(desc).split()
        if not tokens:
            continue
        for fila in filas:
            nombre_norm = _normalizar(fila["producto"])
            if all(t in nombre_norm for t in tokens):
                precio = float(fila.get("precio") or 0)
                avisos.append({
                    "descripcion": desc,
                    "producto": fila["producto"],
                    "precio": precio,
                })
                break  # una coincidencia por descripcion basta para el aviso
    return avisos


# ── PROPOSER: valida TODO y guarda el borrador (no toca el inventario) ────────

def proponer_venta(
    tenant_id: str, clave_id: int, items, pago=None, fecha=None, nota="",
    con_costos: bool = False,
) -> dict:
    """
    Valida el carrito completo (fail-early) y guarda el borrador
    tipo 'registrar_venta'. Devuelve el desglose REAL para que el dueño lo
    apruebe: nada se ha registrado en este paso.
    """
    if not isinstance(items, list) or not items:
        return {"error": "Envía la lista 'items' con al menos un renglón de la venta."}
    if len(items) > MAX_ITEMS:
        return {"error": f"Máximo {MAX_ITEMS} renglones por venta. Divide la venta en varias."}

    # ── 1-4: normalizar y resolver cada item contra la BD ──
    resueltos: list[dict] = []
    desglose: list[dict] = []
    avisos: list[str] = []       # sobreventa + anti-flojera (el dueño los ve al aprobar)
    libres_descripcion: list[str] = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            return {"error": f"El renglón {i} debe ser un objeto (dict)."}

        cantidad = item.get("cantidad", 1)
        try:
            cantidad = float(cantidad)
        except (TypeError, ValueError):
            return {"error": f"El renglón {i}: la cantidad debe ser un número."}
        if cantidad <= 0:
            return {"error": f"El renglón {i}: la cantidad debe ser mayor a 0."}

        if item.get("venta_libre"):
            # ── Venta libre: lo vendido NO está en el inventario ──
            if item.get("producto") or item.get("producto_id"):
                return {
                    "error": (
                        f"El renglón {i}: una venta libre no lleva producto_id "
                        "ni producto. Si lo que se vendió SÍ está en el "
                        "inventario, quita venta_libre y envía el id."
                    )
                }
            descripcion = str(item.get("descripcion") or "").strip()
            if not descripcion or len(descripcion) > 120:
                return {
                    "error": (
                        f"El renglón {i}: la venta libre exige 'descripcion' "
                        "(qué se vendió, 1-120 caracteres)."
                    )
                }
            motivo = str(item.get("motivo") or "").strip()
            if not motivo or len(motivo) > 200:
                return {
                    "error": (
                        f"El renglón {i}: la venta libre exige 'motivo' (por qué "
                        "no está en el inventario, 1-200 caracteres). Queda en "
                        "el Historial del gestor."
                    )
                }
            if item.get("precio_real") is None:
                return {
                    "error": (
                        f"El renglón {i}: la venta libre exige 'precio_real' "
                        "(lo que se cobró): la venta libre no tiene precio de lista."
                    )
                }
            try:
                precio_real = round(float(item["precio_real"]), 2)
            except (TypeError, ValueError):
                return {"error": f"El renglón {i}: el precio_real debe ser un número."}
            if precio_real <= 0:
                return {"error": f"El renglón {i}: el precio_real de la venta libre debe ser mayor a 0."}
            categoria = str(item.get("categoria") or "").strip() or None
            if categoria and len(categoria) > 60:
                return {"error": f"El renglón {i}: la categoría no puede pasar de 60 caracteres."}
            costo_unitario = 0.0
            if item.get("costo_unitario") is not None:
                try:
                    costo_unitario = round(float(item["costo_unitario"]), 2)
                except (TypeError, ValueError):
                    return {"error": f"El renglón {i}: el costo_unitario debe ser un número."}
                if costo_unitario < 0:
                    return {"error": f"El renglón {i}: el costo_unitario no puede ser negativo."}

            resueltos.append({
                "tipo_item": "venta_libre",
                "descripcion": descripcion,
                "cantidad": cantidad,
                "precio_real": precio_real,
                "costo_unitario": costo_unitario,
                "categoria": categoria,
                "motivo": motivo,
            })
            renglon_libre = {
                "venta_libre": True,
                "descripcion": descripcion,
                "cantidad": cantidad,
                "precio_unitario": precio_real,
                "subtotal": round(precio_real * cantidad, 2),
                "motivo": motivo,
            }
            if item.get("costo_unitario") is not None and con_costos:
                renglon_libre["costo_unitario"] = costo_unitario
                renglon_libre["ganancia_estimada"] = round(
                    (precio_real - costo_unitario) * cantidad, 2
                )
            desglose.append(renglon_libre)
            libres_descripcion.append(descripcion)
            continue

        # ── Producto del inventario: id o nombre exacto, no ambos ──
        producto_id = item.get("producto_id")
        nombre = str(item.get("producto") or "").strip()
        if producto_id is not None and nombre:
            return {"error": f"El renglón {i}: envía producto_id O producto (nombre exacto), no ambos."}
        if producto_id is not None:
            try:
                producto_id = int(producto_id)
            except (TypeError, ValueError):
                return {"error": f"El renglón {i}: el producto_id debe ser un número."}
            filas = query(_SQL_PRODUCTO, (producto_id, tenant_id))
            referencia = f"id {producto_id}"
        elif nombre:
            filas = query(_SQL_PRODUCTO_POR_NOMBRE, (nombre, tenant_id))
            referencia = f"'{nombre}'"
        else:
            return {
                "error": (
                    f"El renglón {i}: falta el producto — envía producto_id (el "
                    "de buscar_productos) o venta_libre=true con descripcion."
                )
            }

        if not filas:
            return {
                "error": (
                    f"No existe el producto {referencia} en el inventario (o no "
                    "está activo). Usa buscar_productos para encontrar el "
                    "producto_id exacto y vuelve a proponer la venta."
                )
            }
        prod = filas[0]
        nombre_real = prod["producto"]

        tipo = prod.get("tipo_producto") or "stock"
        if tipo not in ("stock", "compuesto"):
            return {
                "error": (
                    f"'{nombre_real}' es {tipo}: el conector no vende servicios. "
                    "Regístralo como venta libre con su motivo."
                )
            }
        if (prod.get("estado") or "Activo") != "Activo":
            return {"error": f"'{nombre_real}' está inactivo en el inventario: no se puede vender."}

        variacion = str(item.get("variacion") or "").strip() or None
        id_lote = item.get("id_lote")

        # ── Compuesto (platillo/producto con receta): se vende contra su
        # disponibilidad real y cobrar_carrito descuenta los ingredientes (BOM),
        # igual que el POS. Sin receta no se puede vender: se cobraría sin
        # consumir nada y con costo 0.
        if tipo == "compuesto":
            if id_lote is not None:
                return {
                    "error": (
                        f"El renglón {i}: '{nombre_real}' es un compuesto y no "
                        "tiene lotes: quita id_lote (el cobro descuenta los "
                        "ingredientes de su receta)."
                    )
                }
            from database import mcp_recetas  # import local: evita ciclo al cargar el MCP

            var_fila, error_var = mcp_recetas.variacion_compuesto(
                tenant_id, prod["id"], variacion
            )
            if error_var:
                return {"error": f"El renglón {i}: {error_var}"}

            disponible = mcp_recetas.disponibilidad_compuesto(
                tenant_id, prod, variacion
            )
            if disponible is None:
                etiqueta = (
                    f"la variación '{variacion}' de '{nombre_real}'"
                    if variacion else f"'{nombre_real}'"
                )
                return {
                    "error": (
                        f"{etiqueta} no tiene materiales en su receta: no se "
                        "puede vender (se cobraría sin descontar ingredientes). "
                        "Agrégale materiales con proponer_receta y vuelve a "
                        "proponer la venta."
                    )
                }

            # Precio: el del item si lo envió; si no, el de la variación (si
            # tiene precio propio) o el precio_servicio del compuesto.
            if item.get("precio_real") is not None:
                try:
                    precio_real = round(float(item["precio_real"]), 2)
                except (TypeError, ValueError):
                    return {"error": f"El renglón {i}: el precio_real debe ser un número."}
                if precio_real < 0:
                    return {"error": f"El renglón {i}: el precio_real no puede ser negativo."}
                precio_default = None
            else:
                precio_default = round(float(prod.get("precio") or 0), 2)
                if var_fila and float(var_fila.get("precio") or 0) > 0:
                    precio_default = round(float(var_fila["precio"]), 2)
                if precio_default <= 0:
                    return {
                        "error": (
                            f"'{nombre_real}' no tiene precio de venta: envía el "
                            "precio_real que se cobró para este renglón."
                        )
                    }
                precio_real = precio_default

            if cantidad != int(cantidad):
                return {
                    "error": (
                        f"'{nombre_real}' se vende por unidades enteras: "
                        "corrige la cantidad."
                    )
                }

            resueltos.append({
                "tipo_item": "producto",
                "producto_id": prod["id"],
                "producto": nombre_real,
                "tipo_producto": "compuesto",
                "cantidad": cantidad,
                "precio_real": precio_real,
                "variacion": variacion,
                "id_lote": None,
            })
            renglon = {
                "producto": nombre_real,
                "tipo": "compuesto",
                "cantidad": cantidad,
                "precio_unitario": precio_real,
                "subtotal": round(precio_real * cantidad, 2),
                "disponibilidad_estimada": disponible,
            }
            if precio_default is not None:
                renglon["precio_de_lista"] = True  # salió de la BD, no del agente
            if variacion:
                renglon["variacion"] = variacion
            desglose.append(renglon)

            if cantidad > disponible:
                avisos.append(
                    f"⚠ '{nombre_real}': propones vender {cantidad:g} y la "
                    f"receta alcanza para {disponible:g} — el cobro descontará "
                    "igual los ingredientes y dejará stock negativo; revisa el "
                    "inventario si no era así."
                )
            continue

        # ── Producto físico: PEPS normal ──
        # VARIACIONES: si el producto tiene tamaños/presentaciones, TODO su
        # stock vive en lotes por variación y cada una trae su precio propio.
        # Se resuelve ANTES de precio/stock: sin esto el agente cobraría el
        # precio agregado y descontaría lotes base (inexistentes), dejando stock
        # negativo en el producto en vez de descontar la talla vendida.
        variaciones = query(_SQL_VARIACIONES, (prod["id"], tenant_id))
        variacion_elegida = None
        if variaciones:
            opciones = ", ".join(f"'{v['nombre']}'" for v in variaciones)
            if not variacion:
                return {
                    "error": (
                        f"El renglón {i}: '{nombre_real}' se vende por "
                        f"variaciones ({opciones}). Elige una en 'variacion': "
                        "cada una tiene su propio precio y stock."
                    )
                }
            buscada = variacion.strip().lower()
            variacion_elegida = next(
                (v for v in variaciones
                 if str(v["nombre"]).strip().lower() == buscada),
                None,
            )
            if variacion_elegida is None:
                return {
                    "error": (
                        f"El renglón {i}: la variación '{variacion}' no existe "
                        f"para '{nombre_real}'. Opciones: {opciones}."
                    )
                }
            # Nombre canónico de la BD: el borrador y la venta guardan SIEMPRE
            # el nombre real, no la variante que escribió el agente.
            variacion = variacion_elegida["nombre"]
        elif variacion:
            return {
                "error": (
                    f"El renglón {i}: '{nombre_real}' no tiene variaciones: "
                    "quita 'variacion' del renglón."
                )
            }

        # Stock disponible de la variación elegida (o del producto sin
        # variaciones): viaja al desglose y dispara el aviso de sobreventa.
        # Vender MÁS del stock está permitido (el motor PEPS deja el lote en
        # negativo, igual que el POS) — el dueño lo ve al aprobar y decide si
        # el conteo del inventario estaba mal.
        if variacion_elegida is not None:
            stock_disponible = float(variacion_elegida.get("stock") or 0)
        else:
            stock_disponible = float(prod.get("stock") or 0)

        # Precio: el del item si lo envió; si no, el de la VARIACIÓN (que es
        # el precio de lista de esa talla) y, sin variaciones, el default de
        # lotes. El agente nunca calcula precios — si la BD no tiene precio, se
        # pide explícito.
        if item.get("precio_real") is not None:
            try:
                precio_real = round(float(item["precio_real"]), 2)
            except (TypeError, ValueError):
                return {"error": f"El renglón {i}: el precio_real debe ser un número."}
            if precio_real < 0:
                return {"error": f"El renglón {i}: el precio_real no puede ser negativo."}
            precio_default = None
        else:
            precio_variacion = (
                round(float(variacion_elegida.get("precio") or 0), 2)
                if variacion_elegida is not None else 0.0
            )
            precio_default = (
                precio_variacion if precio_variacion > 0
                else round(float(prod.get("precio") or 0), 2)
            )
            if precio_default <= 0:
                etiqueta = (
                    f"la variación '{variacion}' de '{nombre_real}'"
                    if variacion else f"'{nombre_real}'"
                )
                return {
                    "error": (
                        f"{etiqueta} no tiene precio de venta: envía el "
                        "precio_real que se cobró para este renglón."
                    )
                }
            precio_real = precio_default

        if not bool(prod.get("fraccionable")) and cantidad != int(cantidad):
            return {
                "error": (
                    f"'{nombre_real}' solo se vende por unidades enteras "
                    "(no está marcado como fraccionable): corrige la cantidad."
                )
            }

        # Lote pedido explícitamente: validar existencia/propiedad/estado.
        if id_lote is not None:
            try:
                id_lote = int(id_lote)
            except (TypeError, ValueError):
                return {"error": f"El renglón {i}: el id_lote debe ser un número."}
            lote = query(_SQL_LOTE, (id_lote, prod["id"], tenant_id))
            if not lote:
                return {
                    "error": (
                        f"El lote {id_lote} no existe para '{nombre_real}' (o no "
                        "está activo). Deja id_lote vacío y el sistema elige el "
                        "lote más viejo automáticamente (PEPS)."
                    )
                }
            if (variacion_elegida is not None
                    and lote[0].get("variacion_id") != variacion_elegida["id"]):
                return {
                    "error": (
                        f"El lote {id_lote} no es de la variación "
                        f"'{variacion}' de '{nombre_real}': elige un lote de "
                        "esa variación o deja id_lote vacío (PEPS)."
                    )
                }
            stock_lote = float(lote[0].get("stock") or 0)

        resueltos.append({
            "tipo_item": "producto",
            "producto_id": prod["id"],
            "producto": nombre_real,
            "tipo_producto": "stock",
            "cantidad": cantidad,
            "precio_real": precio_real,
            "variacion": variacion,
            "id_lote": id_lote,
        })
        renglon = {
            "producto": nombre_real,
            "tipo": "stock",
            "cantidad": cantidad,
            "precio_unitario": precio_real,
            "subtotal": round(precio_real * cantidad, 2),
            "stock": stock_disponible,
        }
        if precio_default is not None:
            renglon["precio_de_lista"] = True  # el agente no lo inventó: salió de la BD
        if variacion:
            renglon["variacion"] = variacion
        if id_lote is not None:
            renglon["lote_elegido"] = {"id": id_lote, "stock": stock_lote}
        desglose.append(renglon)

        if cantidad > stock_disponible:
            etiqueta = f"'{nombre_real}' ({variacion})" if variacion else f"'{nombre_real}'"
            avisos.append(
                f"⚠ {etiqueta}: propones vender {cantidad:g} y el gestor "
                f"registra {stock_disponible:g} — el cobro dejará el stock en "
                "negativo; ajusta el conteo del inventario si no era así."
            )

    # ── 5: anti-flojera de la venta libre (aviso, no bloqueo) ──
    avisos.extend(
        (
            f"⚠ '{a['descripcion']}' parece estar en tu inventario como "
            f"'{a['producto']}' (${a['precio']:.2f}): confirma con el dueño que "
            "realmente es venta libre y no un producto del inventario."
        )
        for a in _avisos_venta_libre(libres_descripcion, tenant_id)
    )
    # Sin duplicados (el mismo renglón repetido no repite el aviso).
    avisos = list(dict.fromkeys(avisos))

    total_estimado = round(sum(d["subtotal"] for d in desglose), 2)

    # ── 6: pago (validado contra el total estimado, antes del borrador) ──
    error_pago = _validar_pago(pago, total_estimado)
    if error_pago:
        return {"error": error_pago}
    error_term = _validar_terminales_pago(tenant_id, pago)
    if error_term:
        return {"error": error_term}

    # ── 7: fecha del ticket (día contable; nunca futura) ──
    error_fecha = _validar_fecha(fecha, tenant_id)
    if error_fecha:
        return {"error": error_fecha}
    fecha = str(fecha).strip() if fecha else None

    nota = str(nota or "").strip()
    if len(nota) > 500:
        return {"error": "La nota no puede pasar de 500 caracteres."}

    # ── 8: borrador (TTL 15 min, token de un solo uso, scoped clave+tenant) ──
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "registrar_venta",
        "items": resueltos,
        "pago": pago if isinstance(pago, dict) else None,
        "fecha": fecha,
        "nota": nota,
    })

    respuesta = {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "desglose": desglose,
        "total_estimado": total_estimado,
        "metodo_pago": pago.get("metodo") if isinstance(pago, dict) else None,
        "avisos": avisos,
        "siguiente_paso": (
            "Nada se ha registrado todavía. Muestra ESTE desglose al dueño tal "
            "cual —con el porqué de cada renglón dudoso si lo hubo— y haz UNA "
            "sola pregunta: '¿lo registro así o corriges algo?'. Solo si "
            "aprueba, llama a confirmar_venta con este borrador_id; si pide "
            "corregir, vuelve a proponer la venta corregida (este borrador "
            "expira solo)."
        ),
    }
    if fecha:
        respuesta["fecha_ticket"] = fecha
    return respuesta


# ── CONFIRMAR: registra DESDE LO GUARDADO con el motor del POS ────────────────

def confirmar_venta(tenant_id: str, datos: dict, clave_id: int | None = None) -> dict:
    """
    Cobra el carrito del borrador con cobrar_carrito (PEPS, pago, orden,
    turno abierto), ajusta la fecha del ticket si era otro día y lo deja en el
    Historial con origen 'agente_ia'. Sin costos ni ganancia en la respuesta.
    """
    if datos.get("tipo") != "registrar_venta":
        tipo = datos.get("tipo") or "crear_producto"
        return {
            "error": (
                f"Este borrador no es una venta (es '{tipo}'): confírmalo con "
                "la herramienta correspondiente (confirmar_producto o "
                "confirmar_edicion), no con confirmar_venta."
            )
        }

    items_borrador = datos.get("items") or []
    if not items_borrador:
        return {"error": "El borrador no tiene renglones: vuelve a proponer la venta."}

    # Venta libre → resolver el producto genérico del tenant EN EL MOMENTO del
    # cobro (si el dueño lo borró/desactivó, el error sale aquí, limpio).
    necesita_generico = any(
        it.get("tipo_item") == "venta_libre" for it in items_borrador
    )
    nombre_generico = None
    if necesita_generico:
        filas = query(_SQL_GENERICO, (tenant_id,))
        if not filas:
            return {
                "error": (
                    "La venta libre no está disponible: este negocio no tiene "
                    "el producto genérico 'Venta libre' activo. Créalo con "
                    "proponer_producto (rol Inventario) o elimina los renglones "
                    "de venta libre."
                )
            }
        nombre_generico = filas[0]["producto"]

    items_cobro: list[dict] = []
    for it in items_borrador:
        if it.get("tipo_item") == "venta_libre":
            items_cobro.append({
                "producto": nombre_generico,
                "cantidad": it["cantidad"],
                "precio_real": it["precio_real"],
                "descripcion": it["descripcion"],
                "categoria": it.get("categoria"),
                # La venta libre no descuenta inventario, pero SÍ guarda el
                # costo declarado para calcular ganancia real (P0).
                "costo": float(it.get("costo_unitario") or 0),
            })
        else:
            item = {
                "producto": it["producto"],
                "cantidad": it["cantidad"],
                "precio_real": it["precio_real"],
            }
            if it.get("id_lote") is not None:
                item["id_lote"] = it["id_lote"]
            if it.get("variacion"):
                item["variacion"] = it["variacion"]
            items_cobro.append(item)

    resultado = cobrar_carrito(items_cobro, tenant_id, pago=datos.get("pago"))
    if not resultado.get("ok"):
        return {"error": resultado.get("mensaje") or "No se pudo registrar la venta."}

    orden_id = resultado.get("orden_id")
    n_ticket = resultado.get("n_ticket")
    total = resultado.get("total_cobrado")
    fecha = datos.get("fecha")

    # ── Fecha del ticket ≠ hoy: mover el DÍA contable (conserva la hora). ──
    # Si falla, aviso y no error: la venta YA está registrada.
    aviso_fecha = None
    if fecha and orden_id and str(fecha) != str(hoy_negocio(tenant_id)):
        res_fecha = actualizar_orden(orden_id, fecha, tenant_id)
        if not res_fecha.get("ok"):
            aviso_fecha = (
                "La venta quedó registrada con la fecha de hoy: no se pudo "
                f"mover al día del ticket ({res_fecha.get('mensaje') or 'error'})."
            )

    # ── Historial: la venta aparece como hecha por el agente IA (062/068) ──
    libre_motivos = [
        f"{it['descripcion']} ({it['motivo']})"
        for it in items_borrador if it.get("tipo_item") == "venta_libre"
    ]
    detalle = {
        "origen": "agente_ia",
        "ticket": n_ticket,
        "orden_id": str(orden_id) if orden_id else None,
    }
    if fecha:
        detalle["fecha_ticket"] = fecha
    if libre_motivos:
        detalle["ventas_libres"] = libre_motivos
    if datos.get("nota"):
        detalle["nota"] = datos["nota"]
    try:
        registrar_actividad(
            tenant_id, "venta", "venta", "crear",
            resumen=(
                f"El agente IA registró la venta (ticket #{n_ticket}): "
                f"{len(items_cobro)} renglones, ${total}"
            ),
            entidad_id=orden_id,
            detalle=detalle,
            clave_id=clave_id,
        )
    except Exception:
        pass

    respuesta = {
        "ok": True,
        "id": str(orden_id) if orden_id else None,
        "orden_id": str(orden_id) if orden_id else None,
        "n_ticket": n_ticket,
        "estado": "Activa",
        "total_cobrado": total,
        "metodo_pago": resultado.get("metodo_pago"),
        "propina": resultado.get("propina"),
        "cambio": resultado.get("cambio"),
        "renglones": len(items_cobro),
        "siguiente_paso": (
            "Venta registrada. Dile al dueño el número de ticket y el total; "
            "queda en su Historial como hecha por el agente IA."
        ),
    }
    if fecha:
        respuesta["fecha_registrada"] = fecha
    if aviso_fecha:
        respuesta["aviso"] = aviso_fecha
    return respuesta
