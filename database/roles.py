# ==============================================================================
# backend/database/roles.py
# Catálogo de roles por tenant (migración 092).
#
# Cada negocio tiene su propio catálogo de roles (roles_tenant). Al primer uso
# se siembran los roles base según tenants.giro; a partir de ahí el dueño puede
# crear, editar y borrar roles con permisos, secciones de interfaz y pantalla
# de inicio. El rol propietario (es_propietario) no se puede borrar y siempre
# debe quedar al menos un empleado activo con él (guardrail en empleados.py).
#
# La UI usa la lista ordenada `interfaz` para decidir qué secciones muestra y
# `inicio` para la ruta inicial; `permisos` controla acciones concretas (POS,
# cocina, cancelar, etc.) y desde la fase 4 se exige en el servidor por endpoint
# (dependencies.py). Guardrails anti-escalamiento: un actor no propietario con
# permiso `empleados` solo gestiona roles con permisos que él mismo tiene, y
# nunca edita/borra el rol de dueño ni su propio rol.
# ==============================================================================

import json
import re
import unicodedata

import psycopg2.extras

from database.conexion import get_conn, release_conn, query

# Permisos funcionales reconocidos. Cualquier clave fuera de esta lista se
# rechaza para que un JSON viejo/erróneo no se cuele a la interfaz.
PERMISOS = (
    "pos",
    "mesas",
    # Turnos de caja (096): permiso explícito para abrir/cerrar/corregir el
    # arqueo. Antes bastaba `pos` o `mesas`, así que un mesero podía abrir turno.
    "turnos",
    "cocina",
    "cancelar_ordenes",
    "mesas_gestionar",
    "inventario",
    "estadisticas",
    "gastos",
    "clientes",
    "cobros",
    "ordenes",
    "empleados",
    "ajustes",
)

# Secciones de navegación (ids que entiende AppShell).
SECCIONES = (
    "pos",
    "inventario",
    "estadisticas",
    "gastos",
    "cobros",
    "ordenes",
    "empleados",
    "ajustes",
)

# Pantallas de inicio permitidas (rutas reales del gestor).
INICIOS = (
    "/",
    "/inventario",
    "/estadisticas",
    "/gastos",
    "/cobros",
    "/ordenes",
    "/empleados",
    "/personalizacion",
)

_CLAVE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")


def _permisos(**activos) -> dict:
    """Construye el mapa completo de permisos con False por defecto."""
    return {clave: bool(activos.get(clave, False)) for clave in PERMISOS}


def _todos_los_permisos() -> dict:
    return {clave: True for clave in PERMISOS}


def _plantilla(giro: str) -> list[dict]:
    """Roles base del giro. Son solo el punto de partida: el dueño los edita."""
    dueno = {
        "clave": "dueno",
        "nombre": "Dueño",
        "descripcion": "Acceso completo al negocio. No se puede eliminar y debe quedar al menos un empleado activo con este rol.",
        "permisos": _todos_los_permisos(),
        # Cobros es exclusivo del giro servicios (migración 097) y Empleados ya
        # no es sección de menú: vive en Ajustes → Negocio (migración 099).
        "interfaz": [
            s for s in SECCIONES
            if s != "empleados" and (s != "cobros" or giro == "servicios")
        ],
        "inicio": "/",
        "es_sistema": True,
        "es_propietario": True,
    }
    if giro == "restaurante":
        return [
            {
                "clave": "mesero",
                "nombre": "Mesero",
                "descripcion": "Toma pedidos, envía comandas a cocina, imprime la cuenta y cobra. No ve Cocina ni gestiona empleados.",
                "permisos": _permisos(pos=True, mesas=True),
                "interfaz": ["pos"],
                "inicio": "/",
                "es_sistema": True,
                "es_propietario": False,
            },
            {
                "clave": "gerente",
                "nombre": "Gerente",
                "descripcion": "Todo lo del mesero + Cocina, cancelar órdenes, gestionar mesas, inventario, estadísticas, gastos y empleados.",
                "permisos": _permisos(
                    pos=True, mesas=True, turnos=True, cocina=True,
                    cancelar_ordenes=True, mesas_gestionar=True, inventario=True,
                    estadisticas=True, gastos=True, clientes=True, empleados=True,
                ),
                "interfaz": ["pos", "inventario", "estadisticas", "gastos", "ajustes"],
                "inicio": "/",
                "es_sistema": True,
                "es_propietario": False,
            },
            dueno,
        ]
    if giro == "servicios":
        return [
            {
                "clave": "cobrador",
                "nombre": "Cobrador",
                "descripcion": "Consulta clientes, registra cobros y abonos. No entra al inventario ni a ajustes.",
                "permisos": _permisos(cobros=True, clientes=True),
                "interfaz": ["cobros"],
                "inicio": "/cobros",
                "es_sistema": True,
                "es_propietario": False,
            },
            {
                "clave": "gerente",
                "nombre": "Gerente",
                "descripcion": "Operación completa del negocio: cobros, órdenes, inventario, estadísticas, gastos y empleados.",
                "permisos": _permisos(
                    pos=True, turnos=True, inventario=True, estadisticas=True,
                    gastos=True, clientes=True, cobros=True, ordenes=True,
                    empleados=True,
                ),
                "interfaz": ["pos", "inventario", "estadisticas", "gastos", "cobros", "ordenes", "ajustes"],
                "inicio": "/",
                "es_sistema": True,
                "es_propietario": False,
            },
            dueno,
        ]
    # 'tienda' y cualquier giro desconocido: preset clásico.
    return [
        {
            "clave": "vendedor",
            "nombre": "Vendedor",
            "descripcion": "Solo el Punto de Venta: cobra y registra ventas.",
            "permisos": _permisos(pos=True),
            "interfaz": ["pos"],
            "inicio": "/",
            "es_sistema": True,
            "es_propietario": False,
        },
        {
            "clave": "encargado",
            "nombre": "Encargado",
            "descripcion": "POS, inventario, estadísticas, gastos, clientes y empleados.",
            "permisos": _permisos(
                pos=True, turnos=True, inventario=True, estadisticas=True,
                gastos=True, clientes=True, empleados=True,
            ),
            "interfaz": ["pos", "inventario", "estadisticas", "gastos", "ajustes"],
            "inicio": "/",
            "es_sistema": True,
            "es_propietario": False,
        },
        dueno,
    ]


def normalizar_permisos(permisos) -> tuple[dict | None, str | None]:
    """Mapa completo de permisos booleanos; None si el JSON no es un objeto."""
    if permisos is None:
        return {}, None
    if not isinstance(permisos, dict):
        return None, "permisos debe ser un objeto {permiso: true/false}"
    desconocidos = [k for k in permisos if k not in PERMISOS]
    if desconocidos:
        return None, f"Permisos desconocidos: {', '.join(str(k) for k in desconocidos)}"
    return {clave: bool(permisos.get(clave, False)) for clave in PERMISOS}, None


def normalizar_interfaz(interfaz) -> tuple[list[str] | None, str | None]:
    """Lista ordenada y sin duplicados de secciones visibles."""
    if interfaz is None:
        return [], None
    if not isinstance(interfaz, list):
        return None, "interfaz debe ser una lista de secciones"
    salida: list[str] = []
    for item in interfaz:
        if not isinstance(item, str) or item not in SECCIONES:
            return None, f"Sección de interfaz no reconocida: {item}"
        if item not in salida:
            salida.append(item)
    return salida, None


def normalizar_inicio(inicio) -> tuple[str | None, str | None]:
    if inicio is None:
        return "/", None
    if not isinstance(inicio, str) or inicio not in INICIOS:
        return None, "La pantalla de inicio debe ser una ruta válida del gestor"
    return inicio, None


def actor_es_propietario(actor: dict | None) -> bool:
    """Sin actor (llamadas internas) o con es_propietario = dueño."""
    return actor is None or bool(actor.get("es_propietario"))


def permisos_son_subconjunto(permisos, actor: dict | None) -> bool:
    """¿Los permisos activos de `permisos` están contenidos en los del actor?

    Base del anti-escalamiento: un rol no propietario con permiso `empleados`
    no puede crear ni conceder permisos que él mismo no tiene.
    """
    if actor_es_propietario(actor):
        return True
    norm, _ = normalizar_permisos(permisos or {})
    actor_perm = (actor or {}).get("permisos") or {}
    return all(bool(actor_perm.get(k)) for k, v in (norm or {}).items() if v)


def _rol_publico(fila: dict) -> dict:
    permisos, _ = normalizar_permisos(fila.get("permisos") or {})
    interfaz, _ = normalizar_interfaz(fila.get("interfaz") or [])
    return {
        "id": str(fila["id"]),
        "clave": fila["clave"],
        "nombre": fila["nombre"],
        "descripcion": fila.get("descripcion") or "",
        "permisos": permisos or {clave: False for clave in PERMISOS},
        "interfaz": interfaz or [],
        "inicio": fila.get("inicio") if fila.get("inicio") in INICIOS else "/",
        "es_sistema": bool(fila.get("es_sistema")),
        "es_propietario": bool(fila.get("es_propietario")),
        "creado_en": fila["creado_en"].isoformat() if fila.get("creado_en") else None,
        "actualizado_en": fila["actualizado_en"].isoformat() if fila.get("actualizado_en") else None,
    }


def asegurar_roles(tenant_id: str) -> None:
    """
    Siembra perezosa e idempotente del catálogo base del tenant y enlaza
    empleados legacy (rol_id NULL) por su clave `rol` antigua.

    Usa advisory lock por tenant dentro de la transacción para que dos
    requests concurrentes del primer acceso no inserten roles duplicados.
    """
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT giro FROM tenants WHERE id = %s", (tenant_id,))
            fila_tenant = cur.fetchone()
            if not fila_tenant:
                conn.rollback()
                return
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"roles_tenant:{tenant_id}",))

            cur.execute(
                "SELECT COUNT(*) AS total, "
                "COUNT(*) FILTER (WHERE es_propietario) AS propietarios "
                "FROM roles_tenant WHERE tenant_id = %s",
                (tenant_id,),
            )
            conteo = cur.fetchone()
            total = int(conteo["total"] or 0)
            propietarios = int(conteo["propietarios"] or 0)
            plantilla = _plantilla(fila_tenant.get("giro") or "tienda")

            if total == 0:
                for rol in plantilla:
                    cur.execute(
                        "INSERT INTO roles_tenant "
                        "(tenant_id, clave, nombre, descripcion, permisos, interfaz, inicio, es_sistema, es_propietario) "
                        "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s) "
                        "ON CONFLICT (tenant_id, clave) DO NOTHING",
                        (
                            tenant_id, rol["clave"], rol["nombre"], rol["descripcion"],
                            json.dumps(rol["permisos"]), json.dumps(rol["interfaz"]),
                            rol["inicio"], rol["es_sistema"], rol["es_propietario"],
                        ),
                    )
            elif propietarios == 0:
                # Red de seguridad: si falta el rol de dueño (borrado manual),
                # se recrea para no dejar al negocio sin propietario.
                dueno = next((r for r in plantilla if r["es_propietario"]), plantilla[-1])
                cur.execute(
                    "INSERT INTO roles_tenant "
                    "(tenant_id, clave, nombre, descripcion, permisos, interfaz, inicio, es_sistema, es_propietario) "
                    "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, true, true) "
                    "ON CONFLICT (tenant_id, clave) DO NOTHING",
                    (
                        tenant_id, dueno["clave"], dueno["nombre"], dueno["descripcion"],
                        json.dumps(dueno["permisos"]), json.dumps(dueno["interfaz"]),
                        dueno["inicio"],
                    ),
                )

            # Backfill de empleados creados con el CHECK viejo (091).
            cur.execute(
                "SELECT id, rol FROM empleados "
                "WHERE tenant_id = %s AND rol_id IS NULL FOR UPDATE",
                (tenant_id,),
            )
            pendientes = cur.fetchall()
            if pendientes:
                cur.execute(
                    "SELECT id, clave FROM roles_tenant WHERE tenant_id = %s "
                    "ORDER BY es_propietario DESC, es_sistema DESC, creado_en ASC",
                    (tenant_id,),
                )
                roles = cur.fetchall()
                por_clave = {r["clave"]: r for r in roles}
                # Preferimos un rol no propietario cuando exista; si no, el dueño.
                cur.execute(
                    "SELECT id, clave FROM roles_tenant WHERE tenant_id = %s "
                    "AND es_propietario = false ORDER BY es_sistema DESC, creado_en ASC LIMIT 1",
                    (tenant_id,),
                )
                fila_fallback = cur.fetchone()
                fallback = fila_fallback or (roles[0] if roles else None)
                for emp in pendientes:
                    elegido = por_clave.get(emp.get("rol") or "")
                    if not elegido and (emp.get("rol") or "") == "gerente":
                        # En giros no restaurante el equivalente operativo es
                        # el rol no propietario con más permisos (encargado/gerente).
                        elegido = fila_fallback
                    if not elegido:
                        elegido = fallback
                    if elegido:
                        cur.execute(
                            "UPDATE empleados SET rol_id = %s, rol = %s "
                            "WHERE id = %s AND tenant_id = %s",
                            (elegido["id"], elegido["clave"], emp["id"], tenant_id),
                        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


def listar_roles(tenant_id: str) -> list[dict]:
    asegurar_roles(tenant_id)
    filas = query(
        "SELECT id, clave, nombre, descripcion, permisos, interfaz, inicio, "
        "es_sistema, es_propietario, creado_en, actualizado_en "
        "FROM roles_tenant WHERE tenant_id = %s "
        "ORDER BY es_propietario DESC, es_sistema DESC, creado_en ASC",
        (tenant_id,),
    )
    return [_rol_publico(f) for f in filas]


def _slug(texto: str) -> str:
    normal = unicodedata.normalize("NFKD", texto or "")
    ascii_ = normal.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_).strip("-")
    return slug[:40] or "rol"


def _validar_nombre(nombre) -> tuple[str | None, str | None]:
    if not isinstance(nombre, str) or not nombre.strip():
        return None, "El nombre del rol es obligatorio"
    limpio = nombre.strip()
    if len(limpio) > 60:
        return None, "El nombre del rol no puede pasar de 60 caracteres"
    return limpio, None


def _validar_clave(clave) -> tuple[str | None, str | None]:
    if not isinstance(clave, str) or not _CLAVE_RE.match(clave.strip().lower()):
        return None, "La clave del rol debe tener 2-40 caracteres (minúsculas, números, - o _)"
    return clave.strip().lower(), None


def crear_rol(
    tenant_id: str,
    nombre,
    descripcion: str | None = None,
    clave: str | None = None,
    permisos=None,
    interfaz=None,
    inicio=None,
    actor: dict | None = None,
) -> dict:
    asegurar_roles(tenant_id)
    nombre_limpio, err = _validar_nombre(nombre)
    if err:
        return {"ok": False, "tipo": "validacion", "mensaje": err}
    permisos_norm, err = normalizar_permisos(permisos)
    if err:
        return {"ok": False, "tipo": "validacion", "mensaje": err}
    # Anti-escalamiento: no conceder permisos que el actor no tiene.
    if not permisos_son_subconjunto(permisos_norm, actor):
        return {"ok": False, "tipo": "permiso",
                "mensaje": "No puedes conceder permisos que tú no tienes."}
    interfaz_norm, err = normalizar_interfaz(interfaz)
    if err:
        return {"ok": False, "tipo": "validacion", "mensaje": err}
    inicio_norm, err = normalizar_inicio(inicio)
    if err:
        return {"ok": False, "tipo": "validacion", "mensaje": err}
    if descripcion is not None and len(str(descripcion)) > 240:
        return {"ok": False, "tipo": "validacion", "mensaje": "La descripción no puede pasar de 240 caracteres"}

    clave_explicita = clave is not None and str(clave).strip() != ""
    if clave_explicita:
        clave_limpia, err = _validar_clave(clave)
        if err:
            return {"ok": False, "tipo": "validacion", "mensaje": err}
    else:
        clave_limpia = _slug(nombre_limpio)

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"roles_tenant:{tenant_id}",),
            )
            # Si la clave se derivó del nombre, agregar sufijo ante colisión.
            if not clave_explicita:
                base = clave_limpia
                sufijo = 2
                while True:
                    cur.execute(
                        "SELECT 1 FROM roles_tenant WHERE tenant_id = %s AND clave = %s",
                        (tenant_id, clave_limpia),
                    )
                    if not cur.fetchone():
                        break
                    sufijo_txt = f"-{sufijo}"
                    clave_limpia = base[:40 - len(sufijo_txt)] + sufijo_txt
                    sufijo += 1
            else:
                cur.execute(
                    "SELECT 1 FROM roles_tenant WHERE tenant_id = %s AND clave = %s",
                    (tenant_id, clave_limpia),
                )
                if cur.fetchone():
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": f"Ya existe un rol con la clave '{clave_limpia}'"}

            cur.execute(
                "INSERT INTO roles_tenant "
                "(tenant_id, clave, nombre, descripcion, permisos, interfaz, inicio, es_sistema, es_propietario) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, false, false) "
                "RETURNING id, clave, nombre, descripcion, permisos, interfaz, inicio, "
                "es_sistema, es_propietario, creado_en, actualizado_en",
                (
                    tenant_id, clave_limpia, nombre_limpio,
                    (descripcion or "").strip(),
                    json.dumps(permisos_norm or {}), json.dumps(interfaz_norm or []),
                    inicio_norm or "/",
                ),
            )
            fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "rol": _rol_publico(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al crear el rol: {str(e)}"}
    finally:
        release_conn(conn)


def actualizar_rol(rol_id: str, tenant_id: str, campos: dict,
                   actor: dict | None = None) -> dict:
    asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, clave, es_propietario, permisos FROM roles_tenant "
                "WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (rol_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Rol no encontrado"}

            if not actor_es_propietario(actor):
                if bool(actual.get("es_propietario")):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes modificar el rol de dueño."}
                actor_rol_id = (actor or {}).get("rol_id")
                if actor_rol_id and str(actor_rol_id) == str(rol_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes modificar tu propio rol."}
                if not permisos_son_subconjunto(actual.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes gestionar un rol con más permisos que los tuyos."}

            asignaciones: list[str] = []
            valores: list = []

            if campos.get("nombre") is not None:
                nombre_limpio, err = _validar_nombre(campos["nombre"])
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                asignaciones.append("nombre = %s")
                valores.append(nombre_limpio)
            if campos.get("descripcion") is not None:
                if len(str(campos["descripcion"])) > 240:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": "La descripción no puede pasar de 240 caracteres"}
                asignaciones.append("descripcion = %s")
                valores.append(str(campos["descripcion"]).strip())
            if campos.get("permisos") is not None:
                permisos_norm, err = normalizar_permisos(campos["permisos"])
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                if not permisos_son_subconjunto(permisos_norm, actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes conceder permisos que tú no tienes."}
                asignaciones.append("permisos = %s::jsonb")
                valores.append(json.dumps(permisos_norm or {}))
            if campos.get("interfaz") is not None:
                interfaz_norm, err = normalizar_interfaz(campos["interfaz"])
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                asignaciones.append("interfaz = %s::jsonb")
                valores.append(json.dumps(interfaz_norm or []))
            if campos.get("inicio") is not None:
                inicio_norm, err = normalizar_inicio(campos["inicio"])
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                asignaciones.append("inicio = %s")
                valores.append(inicio_norm or "/")

            if asignaciones:
                asignaciones.append("actualizado_en = now()")
                valores.extend([rol_id, tenant_id])
                cur.execute(
                    f"UPDATE roles_tenant SET {', '.join(asignaciones)} "
                    "WHERE id = %s::uuid AND tenant_id = %s "
                    "RETURNING id, clave, nombre, descripcion, permisos, interfaz, inicio, "
                    "es_sistema, es_propietario, creado_en, actualizado_en",
                    tuple(valores),
                )
                fila = cur.fetchone()
            else:
                cur.execute(
                    "SELECT id, clave, nombre, descripcion, permisos, interfaz, inicio, "
                    "es_sistema, es_propietario, creado_en, actualizado_en "
                    "FROM roles_tenant WHERE id = %s::uuid AND tenant_id = %s",
                    (rol_id, tenant_id),
                )
                fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "rol": _rol_publico(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al actualizar el rol: {str(e)}"}
    finally:
        release_conn(conn)


def eliminar_rol(rol_id: str, tenant_id: str,
                 actor: dict | None = None) -> dict:
    asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, clave, es_propietario, permisos FROM roles_tenant "
                "WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (rol_id, tenant_id),
            )
            rol = cur.fetchone()
            if not rol:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Rol no encontrado"}
            if rol["es_propietario"]:
                conn.rollback()
                return {"ok": False, "tipo": "validacion",
                        "mensaje": "El rol de dueño no se puede eliminar"}
            if not actor_es_propietario(actor):
                actor_rol_id = (actor or {}).get("rol_id")
                if actor_rol_id and str(actor_rol_id) == str(rol_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes eliminar tu propio rol."}
                if not permisos_son_subconjunto(rol.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes gestionar un rol con más permisos que los tuyos."}
            cur.execute(
                "SELECT COUNT(*) AS c FROM empleados WHERE tenant_id = %s AND rol_id = %s::uuid",
                (tenant_id, rol_id),
            )
            asignados = int(cur.fetchone()["c"] or 0)
            if asignados > 0:
                conn.rollback()
                return {"ok": False, "tipo": "validacion",
                        "mensaje": f"No se puede eliminar el rol: hay {asignados} empleado(s) asignado(s). Reasígnalos primero."}
            cur.execute(
                "DELETE FROM roles_tenant WHERE id = %s::uuid AND tenant_id = %s",
                (rol_id, tenant_id),
            )
        conn.commit()
        return {"ok": True, "id": rol_id}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al eliminar el rol: {str(e)}"}
    finally:
        release_conn(conn)


def obtener_rol_propietario(tenant_id: str) -> dict | None:
    filas = query(
        "SELECT id, clave, nombre, descripcion, permisos, interfaz, inicio, "
        "es_sistema, es_propietario, creado_en, actualizado_en "
        "FROM roles_tenant WHERE tenant_id = %s AND es_propietario LIMIT 1",
        (tenant_id,),
    )
    return _rol_publico(filas[0]) if filas else None
