# ==============================================================================
# backend/database/empleados.py
# Empleados del modo restaurante (migración 091): cuentas humanas del POS con
# PIN y rol. La tablet sigue autenticada con el JWT del negocio; el empleado
# entra ENCIMA con su PIN (modelo device code + employee passcode de Square).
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

import psycopg2.extras

from database.conexion import get_conn, release_conn, query


_ITERACIONES = 120_000
_ROLES = ("mesero", "gerente")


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


def _fila_publica(fila: dict) -> dict:
    """Quita pin_hash: el hash no sale nunca de la capa de datos."""
    return {
        "id": str(fila["id"]),
        "nombre": fila["nombre"],
        "rol": fila["rol"],
        "activo": fila["activo"],
        "creado_en": fila["creado_en"].isoformat() if fila.get("creado_en") else None,
    }


def listar_empleados(tenant_id: str) -> list[dict]:
    filas = query(
        "SELECT id, nombre, rol, activo, creado_en FROM empleados "
        "WHERE tenant_id = %s ORDER BY activo DESC, LOWER(nombre) ASC",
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


def crear_empleado(tenant_id: str, nombre: str, pin: str, rol: str = "mesero") -> dict:
    nombre = (nombre or "").strip()
    if not nombre:
        return {"ok": False, "tipo": "validacion", "mensaje": "El nombre del empleado es obligatorio"}
    if rol not in _ROLES:
        return {"ok": False, "tipo": "validacion", "mensaje": "El rol debe ser 'mesero' o 'gerente'"}
    error_pin = _validar_pin(pin)
    if error_pin:
        return {"ok": False, "tipo": "validacion", "mensaje": error_pin}

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if _nombre_duplicado(conn, tenant_id, nombre):
                conn.rollback()
                return {"ok": False, "tipo": "validacion",
                        "mensaje": f"Ya existe un empleado llamado '{nombre}'"}
            cur.execute(
                "INSERT INTO empleados (tenant_id, nombre, pin_hash, rol) "
                "VALUES (%s, %s, %s, %s) "
                "RETURNING id, nombre, rol, activo, creado_en",
                (tenant_id, nombre, _hash_pin(pin.strip()), rol),
            )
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
    activo: bool | None = None,
) -> dict:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id FROM empleados WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (empleado_id, tenant_id),
            )
            if not cur.fetchone():
                conn.rollback()
                return {"ok": False, "mensaje": "Empleado no encontrado"}

            campos: list[str] = []
            params: list = []
            if nombre is not None:
                nombre = nombre.strip()
                if not nombre:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": "El nombre no puede quedar vacío"}
                if _nombre_duplicado(conn, tenant_id, nombre, excluir_id=empleado_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": f"Ya existe un empleado llamado '{nombre}'"}
                campos.append("nombre = %s")
                params.append(nombre)
            if pin is not None and str(pin).strip() != "":
                error_pin = _validar_pin(pin)
                if error_pin:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": error_pin}
                campos.append("pin_hash = %s")
                params.append(_hash_pin(str(pin).strip()))
            if rol is not None:
                if rol not in _ROLES:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": "El rol debe ser 'mesero' o 'gerente'"}
                campos.append("rol = %s")
                params.append(rol)
            if activo is not None:
                campos.append("activo = %s")
                params.append(bool(activo))

            if campos:
                params.extend([empleado_id, tenant_id])
                cur.execute(
                    f"UPDATE empleados SET {', '.join(campos)} "
                    "WHERE id = %s::uuid AND tenant_id = %s "
                    "RETURNING id, nombre, rol, activo, creado_en",
                    tuple(params),
                )
                fila = cur.fetchone()
            else:
                cur.execute(
                    "SELECT id, nombre, rol, activo, creado_en FROM empleados "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    (empleado_id, tenant_id),
                )
                fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "empleado": _fila_publica(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al actualizar el empleado: {str(e)}"}
    finally:
        release_conn(conn)


def eliminar_empleado(empleado_id: str, tenant_id: str) -> dict:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM empleados WHERE id = %s::uuid AND tenant_id = %s",
                (empleado_id, tenant_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return {"ok": False, "mensaje": "Empleado no encontrado"}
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
    Devuelve el empleado SIN pin_hash si el PIN es correcto; si el empleado
    está inactivo, el login se rechaza igual que un PIN incorrecto.
    """
    pin = (pin or "").strip()
    if not pin:
        return {"ok": False, "tipo": "validacion", "mensaje": "Captura tu PIN"}

    filas = query(
        "SELECT id, nombre, rol, activo, pin_hash FROM empleados "
        "WHERE id = %s::uuid AND tenant_id = %s",
        (empleado_id, tenant_id),
    )
    if not filas:
        return {"ok": False, "tipo": "auth", "mensaje": "Empleado no encontrado"}
    fila = filas[0]
    if not fila["activo"]:
        return {"ok": False, "tipo": "auth", "mensaje": "Ese empleado está desactivado"}
    if not _verificar_hash(pin, fila["pin_hash"]):
        return {"ok": False, "tipo": "auth", "mensaje": "PIN incorrecto"}

    return {
        "ok": True,
        "empleado": {"id": str(fila["id"]), "nombre": fila["nombre"], "rol": fila["rol"]},
    }
