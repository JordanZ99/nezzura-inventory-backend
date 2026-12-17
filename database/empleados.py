# ==============================================================================
# backend/database/empleados.py
# Empleados con PIN por tenant (migraciones 091/092): cuentas humanas del POS
# ligadas a un rol del catálogo roles_tenant. La tablet sigue autenticada con
# el JWT del negocio; el empleado entra ENCIMA con su PIN (modelo device code
# + employee passcode de Square).
#
# Guardrails del dueño:
#   - El primer empleado de un negocio debe tener un rol propietario.
#   - No se puede eliminar, desactivar ni cambiar de rol al último empleado
#     activo con rol propietario.
#
# ── Por qué PBKDF2 y no bcrypt ──
# requirements.txt no trae una librería de hashing y agregar una dependencia
# solo para esto no se justifica: hashlib.pbkdf2_hmac es estándar, con sal
# aleatoria por empleado y comparación en tiempo constante (hmac.compare_digest).
# El PIN es corto (4-6 dígitos) por usabilidad en la tablet; el hash lento es
# la única defensa real si alguien obtiene la base.
# ==============================================================================

import hashlib
import hmac
import secrets
import uuid

import psycopg2.extras

from database.conexion import get_conn, release_conn, query
from database import roles as roles_db


_ITERACIONES = 120_000


def _hash_pin(pin: str) -> str:
    """PBKDF2-SHA256 con sal aleatoria: pbkdf2_sha256$iteraciones$sal$hash."""
    sal = secrets.token_hex(16)
    derivado = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(sal), _ITERACIONES)
    return f"pbkdf2_sha256${_ITERACIONES}${sal}${derivado.hex()}"


def _verificar_hash(pin: str, almacenado: str) -> bool:
    """Compara el PIN contra el hash guardado en tiempo constante."""
    try:
        algoritmo, iteraciones, sal, hash_hex = (almacenado or "").split("$")
        if algoritmo != "pbkdf2_sha256":
            return False
        derivado = hashlib.pbkdf2_hmac(
            "sha256", pin.encode("utf-8"), bytes.fromhex(sal), int(iteraciones)
        )
        return hmac.compare_digest(derivado.hex(), hash_hex)
    except (ValueError, AttributeError):
        return False


def _validar_pin(pin: str) -> str | None:
    pin = (pin or "").strip()
    if not pin.isdigit() or not (4 <= len(pin) <= 6):
        return "El PIN debe tener entre 4 y 6 dígitos"
    return None


def _es_uuid(valor: str | None) -> bool:
    if not valor:
        return False
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _permisos_publicos(fila: dict) -> dict:
    permisos, _ = roles_db.normalizar_permisos(fila.get("permisos") or {})
    return permisos or {clave: False for clave in roles_db.PERMISOS}


def _interfaz_publica(fila: dict) -> list[str]:
    interfaz, _ = roles_db.normalizar_interfaz(fila.get("interfaz") or [])
    return interfaz or []


def _inicio_publico(fila: dict) -> str:
    inicio, _ = roles_db.normalizar_inicio(fila.get("inicio"))
    return inicio or "/"


def _fila_publica(fila: dict) -> dict:
    """Empleado sin PIN/hash, con el resumen de su rol."""
    return {
        "id": str(fila["id"]),
        "nombre": fila["nombre"],
        "rol_id": str(fila["rol_id"]) if fila.get("rol_id") else None,
        "rol_clave": fila.get("rol_clave"),
        "rol_nombre": fila.get("rol_nombre"),
        "es_propietario": bool(fila.get("es_propietario")),
        "activo": bool(fila.get("activo")),
        "creado_en": fila["creado_en"].isoformat() if fila.get("creado_en") else None,
    }


def _fila_publica_verificacion(fila: dict) -> dict:
    """Snapshot de sesión que devuelve /empleados/verificar: incluye permisos,
    interfaz e inicio del rol para que el POS aplique la UI configurada."""
    return {
        **_fila_publica(fila),
        "permisos": _permisos_publicos(fila),
        "interfaz": _interfaz_publica(fila),
        "inicio": _inicio_publico(fila),
    }


_SELECT_EMPLEADO = (
    "SELECT e.id, e.nombre, e.rol_id, e.activo, e.creado_en, "
    "       r.clave AS rol_clave, r.nombre AS rol_nombre, "
    "       r.es_propietario, r.permisos, r.interfaz, r.inicio "
    "FROM empleados e "
    "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
)


def listar_empleados(tenant_id: str) -> list[dict]:
    roles_db.asegurar_roles(tenant_id)
    filas = query(
        f"{_SELECT_EMPLEADO} WHERE e.tenant_id = %s "
        "ORDER BY e.activo DESC, LOWER(e.nombre) ASC",
        (tenant_id,),
    )
    return [_fila_publica(f) for f in filas]


def _nombre_duplicado(conn, tenant_id: str, nombre: str, excluir_id: str | None = None) -> bool:
    cur = conn.cursor()
    if excluir_id:
        cur.execute(
            "SELECT 1 FROM empleados WHERE tenant_id = %s AND LOWER(nombre) = LOWER(%s) "
            "AND id != %s::uuid",
            (tenant_id, nombre, excluir_id),
        )
    else:
        cur.execute(
            "SELECT 1 FROM empleados WHERE tenant_id = %s AND LOWER(nombre) = LOWER(%s)",
            (tenant_id, nombre),
        )
    return cur.fetchone() is not None


def _resolver_rol(cur, tenant_id: str, rol_id: str | None = None,
                  rol_clave: str | None = None) -> tuple[dict | None, str | None]:
    """Resuelve el rol destino por id (preferido) o por clave legacy."""
    if rol_id is not None and str(rol_id).strip() != "":
        if not _es_uuid(str(rol_id)):
            return None, "El rol seleccionado no es válido"
        cur.execute(
            "SELECT id, clave, nombre, es_propietario FROM roles_tenant "
            "WHERE id = %s::uuid AND tenant_id = %s",
            (str(rol_id), tenant_id),
        )
        fila = cur.fetchone()
        if not fila:
            return None, "El rol seleccionado no existe en este negocio"
        return fila, None

    clave = (rol_clave or "").strip().lower()
    if clave:
        cur.execute(
            "SELECT id, clave, nombre, es_propietario FROM roles_tenant "
            "WHERE tenant_id = %s AND clave = %s",
            (tenant_id, clave),
        )
        fila = cur.fetchone()
        if not fila:
            return None, f"El rol '{clave}' no existe en este negocio"
        return fila, None

    # Sin rol explícito: primer rol no propietario (mesero/vendedor/cobrador).
    cur.execute(
        "SELECT id, clave, nombre, es_propietario FROM roles_tenant "
        "WHERE tenant_id = %s AND es_propietario = false "
        "ORDER BY es_sistema DESC, creado_en ASC LIMIT 1",
        (tenant_id,),
    )
    fila = cur.fetchone()
    if not fila:
        cur.execute(
            "SELECT id, clave, nombre, es_propietario FROM roles_tenant "
            "WHERE tenant_id = %s ORDER BY es_propietario DESC, creado_en ASC LIMIT 1",
            (tenant_id,),
        )
        fila = cur.fetchone()
    if not fila:
        return None, "El negocio no tiene roles configurados"
    return fila, None


def _contar_otros_duenos_activos(cur, tenant_id: str, excluir_id: str | None = None) -> int:
    if excluir_id:
        cur.execute(
            "SELECT COUNT(*) AS c FROM empleados e "
            "JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
            "WHERE e.tenant_id = %s AND e.id != %s::uuid "
            "AND e.activo = true AND r.es_propietario = true",
            (tenant_id, excluir_id),
        )
    else:
        cur.execute(
            "SELECT COUNT(*) AS c FROM empleados e "
            "JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
            "WHERE e.tenant_id = %s AND e.activo = true AND r.es_propietario = true",
            (tenant_id,),
        )
    return int(cur.fetchone()["c"] or 0)


def crear_empleado(
    tenant_id: str,
    nombre: str,
    pin: str,
    rol: str | None = None,
    rol_id: str | None = None,
) -> dict:
    nombre = (nombre or "").strip()
    if not nombre:
        return {"ok": False, "tipo": "validacion", "mensaje": "El nombre del empleado es obligatorio"}
    if len(nombre) > 60:
        return {"ok": False, "tipo": "validacion",
                "mensaje": "El nombre del empleado no puede pasar de 60 caracteres"}
    error_pin = _validar_pin(pin)
    if error_pin:
        return {"ok": False, "tipo": "validacion", "mensaje": error_pin}

    roles_db.asegurar_roles(tenant_id)

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            rol_elegido, err = _resolver_rol(cur, tenant_id, rol_id=rol_id, rol_clave=rol)
            if err:
                conn.rollback()
                return {"ok": False, "tipo": "validacion", "mensaje": err}

            cur.execute("SELECT COUNT(*) AS c FROM empleados WHERE tenant_id = %s",
                        (tenant_id,))
            total = int(cur.fetchone()["c"] or 0)
            if total == 0 and not rol_elegido["es_propietario"]:
                conn.rollback()
                return {
                    "ok": False, "tipo": "validacion",
                    "mensaje": "El primer empleado debe ser el dueño: así siempre queda alguien que pueda recuperar el acceso.",
                }

            if _nombre_duplicado(conn, tenant_id, nombre):
                conn.rollback()
                return {"ok": False, "tipo": "validacion",
                        "mensaje": f"Ya existe un empleado llamado '{nombre}'"}

            cur.execute(
                "INSERT INTO empleados (tenant_id, nombre, pin_hash, rol, rol_id) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (tenant_id, nombre, _hash_pin(pin.strip()), rol_elegido["clave"], rol_elegido["id"]),
            )
            nuevo_id = str(cur.fetchone()["id"])
            cur.execute(f"{_SELECT_EMPLEADO} WHERE e.id = %s::uuid AND e.tenant_id = %s",
                        (nuevo_id, tenant_id))
            fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "empleado": _fila_publica(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al crear el empleado: {str(e)}"}
    finally:
        release_conn(conn)


def actualizar_empleado(
    empleado_id: str,
    tenant_id: str,
    nombre: str | None = None,
    pin: str | None = None,
    rol: str | None = None,
    rol_id: str | None = None,
    activo: bool | None = None,
) -> dict:
    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            cur.execute(
                "SELECT e.id, e.rol_id, e.activo, e.pin_hash, r.es_propietario "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                (empleado_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}

            campos: list[str] = []
            params: list = []
            if nombre is not None:
                nombre_limpio = nombre.strip()
                if not nombre_limpio:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": "El nombre no puede quedar vacío"}
                if len(nombre_limpio) > 60:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": "El nombre del empleado no puede pasar de 60 caracteres"}
                if _nombre_duplicado(conn, tenant_id, nombre_limpio, excluir_id=empleado_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": f"Ya existe un empleado llamado '{nombre_limpio}'"}
                campos.append("nombre = %s")
                params.append(nombre_limpio)

            if pin is not None and str(pin).strip() != "":
                error_pin = _validar_pin(str(pin))
                if error_pin:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": error_pin}
                campos.append("pin_hash = %s")
                params.append(_hash_pin(str(pin).strip()))

            nuevo_es_propietario = bool(actual.get("es_propietario"))
            if rol_id is not None or (rol is not None and str(rol).strip() != ""):
                rol_elegido, err = _resolver_rol(
                    cur, tenant_id,
                    rol_id=rol_id if rol_id is not None else None,
                    rol_clave=rol if rol_id is None else None,
                )
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                nuevo_es_propietario = bool(rol_elegido["es_propietario"])
                campos.append("rol_id = %s")
                params.append(rol_elegido["id"])
                campos.append("rol = %s")
                params.append(rol_elegido["clave"])

            nuevo_activo = bool(actual["activo"]) if activo is None else bool(activo)
            if activo is not None:
                campos.append("activo = %s")
                params.append(nuevo_activo)

            era_dueno_activo = bool(actual["activo"]) and bool(actual.get("es_propietario"))
            sigue_siendo_dueno_activo = nuevo_activo and nuevo_es_propietario
            if era_dueno_activo and not sigue_siendo_dueno_activo:
                if _contar_otros_duenos_activos(cur, tenant_id, excluir_id=empleado_id) == 0:
                    conn.rollback()
                    return {
                        "ok": False, "tipo": "validacion",
                        "mensaje": "Debe quedar al menos un empleado activo con el rol de dueño.",
                    }

            if campos:
                params.extend([empleado_id, tenant_id])
                cur.execute(
                    f"UPDATE empleados SET {', '.join(campos)} "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    tuple(params),
                )
            cur.execute(f"{_SELECT_EMPLEADO} WHERE e.id = %s::uuid AND e.tenant_id = %s",
                        (empleado_id, tenant_id))
            fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "empleado": _fila_publica(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al actualizar el empleado: {str(e)}"}
    finally:
        release_conn(conn)


def eliminar_empleado(empleado_id: str, tenant_id: str) -> dict:
    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            cur.execute(
                "SELECT e.id, e.activo, r.es_propietario "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                (empleado_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}
            if bool(actual["activo"]) and bool(actual.get("es_propietario")):
                if _contar_otros_duenos_activos(cur, tenant_id, excluir_id=empleado_id) == 0:
                    conn.rollback()
                    return {
                        "ok": False, "tipo": "validacion",
                        "mensaje": "No se puede eliminar al último dueño activo del negocio.",
                    }
            cur.execute(
                "DELETE FROM empleados WHERE id = %s::uuid AND tenant_id = %s",
                (empleado_id, tenant_id),
            )
        conn.commit()
        return {"ok": True, "id": empleado_id}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al eliminar el empleado: {str(e)}"}
    finally:
        release_conn(conn)


def verificar_empleado(empleado_id: str, tenant_id: str, pin: str) -> dict:
    """
    Login de empleado sobre una tablet ya autenticada como el negocio.
    Devuelve el empleado SIN pin_hash + snapshot de su rol (permisos,
    interfaz, inicio) si el PIN es correcto; si está inactivo, se rechaza
    igual que un PIN incorrecto.
    """
    pin = (pin or "").strip()
    if not pin:
        return {"ok": False, "tipo": "validacion", "mensaje": "Captura tu PIN"}

    roles_db.asegurar_roles(tenant_id)
    filas = query(
        f"{_SELECT_EMPLEADO} WHERE e.id = %s::uuid AND e.tenant_id = %s",
        (empleado_id, tenant_id),
    )
    if not filas:
        return {"ok": False, "tipo": "auth", "mensaje": "Empleado no encontrado"}
    fila = filas[0]
    if not fila["activo"]:
        return {"ok": False, "tipo": "auth", "mensaje": "Ese empleado está desactivado"}

    # El pin_hash no vive en la consulta pública: se lee aparte solo aquí.
    hashes = query(
        "SELECT pin_hash FROM empleados WHERE id = %s::uuid AND tenant_id = %s",
        (empleado_id, tenant_id),
    )
    if not hashes or not _verificar_hash(pin, hashes[0]["pin_hash"]):
        return {"ok": False, "tipo": "auth", "mensaje": "PIN incorrecto"}

    return {"ok": True, "empleado": _fila_publica_verificacion(fila)}
