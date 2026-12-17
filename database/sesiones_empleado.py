# ==============================================================================
# backend/database/sesiones_empleado.py
# Sesiones de empleado emitidas por el backend (migración 094, fase 4).
#
# Un login correcto (/empleados/verificar) crea una fila en sesiones_empleado
# con un token opaco aleatorio; en BD solo queda su SHA-256. La sesión expira a
# las `tenants.empleado_sesion_horas` horas (1–24, default 12) del negocio.
# Cada request valida el token contra empleado activo y rol actual: si cambian
# los permisos del rol, aplica de inmediato; si desactivan/eliminan al empleado
# o le cambian PIN/rol, se revocan sus sesiones.
#
# ¿Por qué sesión opaca en BD y no JWT firmado? Igual habría que consultar
# empleado/rol/revocación en cada request; la fila en BD da revocación
# instantánea sin manejar un secreto nuevo ni tokens imposibles de invalidar.
# ==============================================================================

import hashlib
import secrets

from database.conexion import execute, query
from database import roles as roles_db


def _hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def horas_sesion_tenant(tenant_id: str) -> int:
    """Duración configurada por el negocio (1–24 h; default 12 si no existe)."""
    filas = query(
        "SELECT empleado_sesion_horas FROM tenants WHERE id = %s",
        (tenant_id,),
    )
    if not filas or filas[0].get("empleado_sesion_horas") is None:
        return 12
    try:
        return max(1, min(24, int(filas[0]["empleado_sesion_horas"])))
    except (TypeError, ValueError):
        return 12


def crear_sesion(tenant_id: str, empleado_id: str) -> dict:
    """Emite un token nuevo y devuelve {sesion_token, expira_en, sesion_horas}."""
    token = secrets.token_urlsafe(32)
    horas = horas_sesion_tenant(tenant_id)
    # Limpieza oportunista: sesiones vencidas/revocadas hace más de 7 días.
    try:
        execute(
            "DELETE FROM sesiones_empleado "
            "WHERE expira_en < now() - interval '7 days' "
            "   OR revocado_en < now() - interval '7 days'"
        )
    except Exception:
        # La limpieza nunca debe impedir un login válido.
        pass
    filas = query(
        "INSERT INTO sesiones_empleado (tenant_id, empleado_id, token_hash, expira_en) "
        "VALUES (%s, %s, %s, now() + make_interval(hours => %s)) "
        "RETURNING expira_en",
        (tenant_id, empleado_id, _hash_token(token), horas),
    )
    expira = filas[0]["expira_en"].isoformat() if filas else None
    return {
        "sesion_token": token,
        "expira_en": expira,
        "sesion_horas": horas,
    }


def validar_sesion(tenant_id: str, token: str) -> dict | None:
    """
    Devuelve el contexto del empleado si el token es válido para el tenant:
    sesión no revocada ni expirada, empleado activo y rol actual con sus
    permisos. None en cualquier otro caso (el caller responde 401).
    """
    if not token:
        return None
    filas = query(
        "SELECT s.id AS sesion_id, s.tenant_id, s.empleado_id, s.expira_en, "
        "       e.nombre, e.rol_id, "
        "       r.clave AS rol_clave, r.nombre AS rol_nombre, "
        "       r.es_propietario, r.permisos "
        "FROM sesiones_empleado s "
        "JOIN empleados e ON e.id = s.empleado_id AND e.tenant_id = s.tenant_id "
        "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
        "WHERE s.token_hash = %s AND s.tenant_id = %s "
        "  AND s.revocado_en IS NULL AND s.expira_en > now() "
        "  AND e.activo = true",
        (_hash_token(token), tenant_id),
    )
    if not filas:
        return None
    fila = filas[0]

    es_propietario = bool(fila.get("es_propietario"))
    permisos, _ = roles_db.normalizar_permisos(fila.get("permisos") or {})
    permisos = permisos or {clave: False for clave in roles_db.PERMISOS}
    if es_propietario:
        permisos = {clave: True for clave in roles_db.PERMISOS}

    # ultimo_uso_en informativo; se actualiza como mucho una vez por minuto
    # para no convertir cada GET en una escritura.
    try:
        execute(
            "UPDATE sesiones_empleado SET ultimo_uso_en = now() "
            "WHERE id = %s AND (ultimo_uso_en IS NULL "
            "  OR ultimo_uso_en < now() - interval '1 minute')",
            (str(fila["sesion_id"]),),
        )
    except Exception:
        pass

    return {
        "sesion_id": str(fila["sesion_id"]),
        "tenant_id": str(fila["tenant_id"]),
        "empleado_id": str(fila["empleado_id"]),
        "nombre": fila.get("nombre"),
        "rol_id": str(fila["rol_id"]) if fila.get("rol_id") else None,
        "rol_clave": fila.get("rol_clave"),
        "rol_nombre": fila.get("rol_nombre"),
        "es_propietario": es_propietario,
        "permisos": permisos,
        "expira_en": fila["expira_en"].isoformat() if fila.get("expira_en") else None,
    }


def revocar_sesion(tenant_id: str, token: str) -> bool:
    """Marca como revocada la sesión del token (logout). Idempotente."""
    if not token:
        return False
    filas = query(
        "UPDATE sesiones_empleado SET revocado_en = now() "
        "WHERE token_hash = %s AND tenant_id = %s AND revocado_en IS NULL "
        "RETURNING id",
        (_hash_token(token), tenant_id),
    )
    return bool(filas)


def revocar_sesiones_empleado(empleado_id: str, tenant_id: str) -> None:
    """Invalida todas las sesiones abiertas de un empleado (PIN/rol/baja)."""
    execute(
        "UPDATE sesiones_empleado SET revocado_en = now() "
        "WHERE empleado_id = %s AND tenant_id = %s AND revocado_en IS NULL",
        (empleado_id, tenant_id),
    )
