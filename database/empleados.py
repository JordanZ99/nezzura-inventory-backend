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
# El PIN nuevo es corto (exactamente 6 dígitos) por usabilidad en la tablet;
# los PIN legacy de 4–5 dígitos siguen validando hasta que se cambian. El hash
# lento es la única defensa real si alguien obtiene la base; el lockout de
# intentos (migración 094) frena la fuerza bruta en línea.
# ==============================================================================

import hashlib
import hmac
import secrets
import uuid

import psycopg2.extras

from database.conexion import get_conn, release_conn, query
from database import roles as roles_db
from database import sesiones_empleado as sesiones_db


_ITERACIONES = 120_000

# Fuerza bruta de PIN (migración 094): 5 fallos → 1 min, 10 → 5 min,
# 15+ → 15 min. Un login correcto resetea el contador.
def _minutos_bloqueo(intentos: int) -> int | None:
    """Minutos de bloqueo al alcanzar un umbral de intentos fallidos."""
    if intentos >= 15:
        return 15
    if intentos == 10:
        return 5
    if intentos == 5:
        return 1
    return None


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
    """PIN nuevos (alta o cambio): exactamente 6 dígitos (migración 094).
    Los PIN existentes de 4–5 dígitos siguen validando hasta que se cambien."""
    pin = (pin or "").strip()
    if not pin.isdigit() or len(pin) != 6:
        return "El PIN debe tener exactamente 6 dígitos"
    return None


def _actor_es_propietario(actor: dict | None) -> bool:
    """Sin actor (llamadas internas/legacy) o con es_propietario = dueño."""
    return actor is None or bool(actor.get("es_propietario"))


def _subconjunto_permisos(permisos_nuevos, actor: dict | None) -> bool:
    """¿El actor tiene todos los permisos activos de `permisos_nuevos`?"""
    if _actor_es_propietario(actor):
        return True
    try:
        norm, _ = roles_db.normalizar_permisos(permisos_nuevos or {})
    except Exception:
        norm = {}
    actor_perm = (actor or {}).get("permisos") or {}
    return all(bool(actor_perm.get(k)) for k, v in (norm or {}).items() if v)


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


def listar_empleados_login(tenant_id: str) -> dict:
    """Nómina mínima para la pantalla de login (solo JWT, sin sesión aún).

    No expone permisos ni datos sensibles: solo quién puede entrar. Los
    inactivos no aparecen; el dueño se ordena al final para que el personal
    operativo quede primero en la tablet.
    """
    roles_db.asegurar_roles(tenant_id)
    filas = query(
        "SELECT e.id, e.nombre, r.nombre AS rol_nombre, r.es_propietario "
        "FROM empleados e "
        "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
        "WHERE e.tenant_id = %s AND e.activo = true "
        "ORDER BY r.es_propietario ASC NULLS FIRST, LOWER(e.nombre) ASC",
        (tenant_id,),
    )
    return {
        "hay_empleados": len(filas) > 0,
        "empleados": [
            {
                "id": str(f["id"]),
                "nombre": f["nombre"],
                "rol_nombre": f.get("rol_nombre"),
                "es_propietario": bool(f.get("es_propietario")),
            }
            for f in filas
        ],
    }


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
            "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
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
            "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
            "WHERE tenant_id = %s AND clave = %s",
            (tenant_id, clave),
        )
        fila = cur.fetchone()
        if not fila:
            return None, f"El rol '{clave}' no existe en este negocio"
        return fila, None

    # Sin rol explícito: primer rol no propietario (mesero/vendedor/cobrador).
    cur.execute(
        "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
        "WHERE tenant_id = %s AND es_propietario = false "
        "ORDER BY es_sistema DESC, creado_en ASC LIMIT 1",
        (tenant_id,),
    )
    fila = cur.fetchone()
    if not fila:
        cur.execute(
            "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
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
    actor: dict | None = None,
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

            # Anti-escalamiento: un rol no propietario con permiso `empleados`
            # no puede crear cuentas dueño ni con permisos que él no tenga.
            if not _actor_es_propietario(actor):
                if bool(rol_elegido["es_propietario"]):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes asignar el rol de dueño."}
                if not _subconjunto_permisos(rol_elegido.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes crear un empleado con permisos que tú no tienes."}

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
    actor: dict | None = None,
) -> dict:
    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            cur.execute(
                "SELECT e.id, e.rol_id, e.activo, e.pin_hash, r.es_propietario, r.permisos "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                (empleado_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}

            actor_es_dueno = _actor_es_propietario(actor)
            hay_cambio_rol = rol_id is not None or (rol is not None and str(rol).strip() != "")
            if not actor_es_dueno:
                if bool(actual.get("es_propietario")):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes modificar la cuenta del dueño."}
                if not _subconjunto_permisos(actual.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes gestionar un empleado con más permisos que los tuyos."}
                actor_id = (actor or {}).get("empleado_id")
                if hay_cambio_rol and actor_id and str(actor_id) == str(empleado_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes cambiar tu propio rol."}

            revocar_sesiones = False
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
                # Un PIN nuevo limpia el lockout acumulado y revoca sesiones.
                campos.append("pin_intentos = 0")
                campos.append("pin_bloqueado_hasta = NULL")
                revocar_sesiones = True

            nuevo_es_propietario = bool(actual.get("es_propietario"))
            if hay_cambio_rol:
                rol_elegido, err = _resolver_rol(
                    cur, tenant_id,
                    rol_id=rol_id if rol_id is not None else None,
                    rol_clave=rol if rol_id is None else None,
                )
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                if not actor_es_dueno:
                    if bool(rol_elegido["es_propietario"]):
                        conn.rollback()
                        return {"ok": False, "tipo": "permiso",
                                "mensaje": "No puedes asignar el rol de dueño."}
                    if not _subconjunto_permisos(rol_elegido.get("permisos"), actor):
                        conn.rollback()
                        return {"ok": False, "tipo": "permiso",
                                "mensaje": "No puedes asignar un rol con permisos que tú no tienes."}
                nuevo_es_propietario = bool(rol_elegido["es_propietario"])
                campos.append("rol_id = %s")
                params.append(rol_elegido["id"])
                campos.append("rol = %s")
                params.append(rol_elegido["clave"])
                revocar_sesiones = True

            nuevo_activo = bool(actual["activo"]) if activo is None else bool(activo)
            if activo is not None:
                campos.append("activo = %s")
                params.append(nuevo_activo)
                if not nuevo_activo:
                    revocar_sesiones = True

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
            if revocar_sesiones:
                # Cambio de PIN/rol o baja: las sesiones abiertas dejan de valer
                # en el siguiente request (revocación inmediata).
                cur.execute(
                    "UPDATE sesiones_empleado SET revocado_en = now() "
                    "WHERE empleado_id = %s::uuid AND tenant_id = %s AND revocado_en IS NULL",
                    (empleado_id, tenant_id),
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


def eliminar_empleado(empleado_id: str, tenant_id: str,
                      actor: dict | None = None) -> dict:
    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            cur.execute(
                "SELECT e.id, e.activo, r.es_propietario, r.permisos "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                (empleado_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}
            if not _actor_es_propietario(actor):
                if bool(actual.get("es_propietario")):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes eliminar la cuenta del dueño."}
                if not _subconjunto_permisos(actual.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes gestionar un empleado con más permisos que los tuyos."}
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


def _segundos_bloqueo(fila: dict) -> int:
    """Segundos que faltan del bloqueo de PIN de un empleado (0 = no bloqueado)."""
    ahora = fila.get("ahora")
    bloqueado_hasta = fila.get("pin_bloqueado_hasta")
    if not bloqueado_hasta or not ahora or bloqueado_hasta <= ahora:
        return 0
    return max(0, int((bloqueado_hasta - ahora).total_seconds()))


def _respuesta_bloqueo(segundos: int) -> dict:
    minutos = max(1, (segundos + 59) // 60)
    return {
        "ok": False, "tipo": "auth",
        "mensaje": f"Demasiados intentos fallidos. Intenta de nuevo en {minutos} minuto(s).",
        "segundos_restantes": segundos,
    }


def verificar_empleado(empleado_id: str | None, tenant_id: str, pin: str) -> dict:
    """
    Login de empleado sobre una tablet ya autenticada como el negocio.

    Valida el PIN contra el hash PBKDF2 con lockout por intentos fallidos
    (migración 094) y, si es correcto, emite una sesión opaca en
    `sesiones_empleado` (token aleatorio; en BD solo el SHA-256). Devuelve el
    empleado (identificado por su PIN; `empleado_id` queda opcional por
    compatibilidad) SIN pin_hash + snapshot de su rol (permisos, interfaz,
    inicio) + `sesion_token`, `expira_en`, `sesion_horas`. Si está inactivo se
    rechaza igual que un PIN incorrecto.

    Login solo por PIN (pedido del dueño para la demo): se comparan los hashes
    de todos los empleados activos del tenant. Si más de uno comparte el PIN se
    rechaza con un aviso claro en vez de adivinar quién es. Como no hay un
    empleado objetivo antes de verificar, un PIN que no coincide con nadie suma
    el intento fallido a todos los empleados activos (lockout compartido de la
    tablet) y un login correcto limpia todos los contadores.
    """
    pin = (pin or "").strip()
    if not pin:
        return {"ok": False, "tipo": "validacion", "mensaje": "Captura tu PIN"}

    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            campos = (
                "SELECT e.id, e.nombre, e.rol_id, e.activo, e.creado_en, e.pin_hash, "
                "       e.pin_intentos, e.pin_bloqueado_hasta, now() AS ahora, "
                "       r.clave AS rol_clave, r.nombre AS rol_nombre, "
                "       r.es_propietario, r.permisos, r.interfaz, r.inicio "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
            )
            if empleado_id:
                cur.execute(
                    f"{campos} WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                    (empleado_id, tenant_id),
                )
                fila = cur.fetchone()
                if not fila:
                    conn.rollback()
                    return {"ok": False, "tipo": "auth", "mensaje": "Empleado no encontrado"}
                if not fila["activo"]:
                    conn.rollback()
                    return {"ok": False, "tipo": "auth", "mensaje": "Ese empleado está desactivado"}

                segundos = _segundos_bloqueo(fila)
                if segundos:
                    conn.rollback()
                    return _respuesta_bloqueo(segundos)

                if not _verificar_hash(pin, fila.get("pin_hash") or ""):
                    intentos = int(fila.get("pin_intentos") or 0) + 1
                    minutos_bloqueo = _minutos_bloqueo(intentos)
                    campos_upd = ["pin_intentos = %s"]
                    params: list = [intentos]
                    if minutos_bloqueo:
                        campos_upd.append("pin_bloqueado_hasta = now() + make_interval(mins => %s)")
                        params.append(minutos_bloqueo)
                    params.extend([empleado_id, tenant_id])
                    cur.execute(
                        f"UPDATE empleados SET {', '.join(campos_upd)} "
                        "WHERE id = %s::uuid AND tenant_id = %s",
                        tuple(params),
                    )
                    conn.commit()
                    mensaje = "PIN incorrecto"
                    if minutos_bloqueo:
                        mensaje = (f"PIN incorrecto. Demasiados intentos: "
                                   f"espera {minutos_bloqueo} minuto(s).")
                    return {"ok": False, "tipo": "auth", "mensaje": mensaje}

                cur.execute(
                    "UPDATE empleados SET pin_intentos = 0, pin_bloqueado_hasta = NULL "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    (empleado_id, tenant_id),
                )
            else:
                cur.execute(
                    f"{campos} WHERE e.tenant_id = %s AND e.activo = true "
                    "ORDER BY e.creado_en ASC, e.id ASC FOR UPDATE OF e",
                    (tenant_id,),
                )
                filas = cur.fetchall()
                if not filas:
                    conn.rollback()
                    return {"ok": False, "tipo": "auth", "mensaje": "No hay empleados activos en el negocio"}

                coincidencias = [f for f in filas if _verificar_hash(pin, f.get("pin_hash") or "")]
                if len(coincidencias) > 1:
                    conn.rollback()
                    return {
                        "ok": False, "tipo": "auth",
                        "mensaje": "Ese PIN está repetido entre varios empleados. Pide al dueño que lo cambie.",
                    }
                if not coincidencias:
                    actualizados = 0
                    bloqueo_min = None
                    restantes_bloqueados: list[int] = []
                    for f in filas:
                        segundos = _segundos_bloqueo(f)
                        if segundos:
                            restantes_bloqueados.append(segundos)
                            continue
                        actualizados += 1
                        intentos = int(f.get("pin_intentos") or 0) + 1
                        minutos_bloqueo = _minutos_bloqueo(intentos)
                        if minutos_bloqueo:
                            bloqueo_min = minutos_bloqueo if bloqueo_min is None else max(bloqueo_min, minutos_bloqueo)
                        campos_upd = ["pin_intentos = %s"]
                        params: list = [intentos]
                        if minutos_bloqueo:
                            campos_upd.append("pin_bloqueado_hasta = now() + make_interval(mins => %s)")
                            params.append(minutos_bloqueo)
                        params.extend([f["id"], tenant_id])
                        cur.execute(
                            f"UPDATE empleados SET {', '.join(campos_upd)} "
                            "WHERE id = %s::uuid AND tenant_id = %s",
                            tuple(params),
                        )
                    conn.commit()
                    if actualizados == 0 and restantes_bloqueados:
                        return _respuesta_bloqueo(max(restantes_bloqueados))
                    mensaje = "PIN incorrecto"
                    if bloqueo_min:
                        mensaje = (f"PIN incorrecto. Demasiados intentos: "
                                   f"espera {bloqueo_min} minuto(s).")
                    return {"ok": False, "tipo": "auth", "mensaje": mensaje}

                fila = coincidencias[0]
                segundos = _segundos_bloqueo(fila)
                if segundos:
                    conn.rollback()
                    return _respuesta_bloqueo(segundos)

                # Login correcto: limpia el lockout compartido de la tablet.
                cur.execute(
                    "UPDATE empleados SET pin_intentos = 0, pin_bloqueado_hasta = NULL "
                    "WHERE tenant_id = %s AND activo = true",
                    (tenant_id,),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return {"ok": False, "tipo": "error", "mensaje": f"Error al verificar el PIN: {str(e)}"}
    finally:
        release_conn(conn)

    sesion = sesiones_db.crear_sesion(tenant_id, str(fila["id"]))
    return {
        "ok": True,
        "empleado": _fila_publica_verificacion(fila),
        "sesion_token": sesion["sesion_token"],
        "expira_en": sesion["expira_en"],
        "sesion_horas": sesion["sesion_horas"],
    }
