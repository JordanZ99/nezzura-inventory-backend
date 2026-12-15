# ==============================================================================
# backend/database/mcp_borradores.py
# Borradores y recibos de confirmación para las escrituras del conector MCP.
#
# El transporte MCP es stateless (cada POST es autosuficiente), así que el
# "borrador a medio armar" del agente no puede vivir en memoria: vive AQUÍ,
# con token de un solo uso y expiración a los 15 minutos.
#
# Flujo (patrón de escritura segura en 2 llamadas):
#   1. proponer_* valida los datos y guarda el borrador — NO toca el negocio.
#      Devuelve al agente el resumen legible + el token.
#   2. confirmar_* consume el token y ejecuta SOLO lo guardado. El token se
#      reclama una vez (consumido_en) y, al terminar, se guarda el resultado
#      en la misma fila (recibo). Reintentar la confirmación con el mismo
#      token dentro de 24 h devuelve EXACTAMENTE ese resultado en vez de
#      duplicar la escritura: el borrador es la clave de idempotencia.
# ==============================================================================

import json
import secrets
from datetime import datetime, timedelta, timezone

from database.conexion import execute, query

# Vida útil del borrador: sobra para una conversación; al expirar se descarta
# (la primera limpieza que pase por aquí lo borra).
TTL_MINUTOS = 15
# El recibo del resultado (ID creado + estado final) sobrevive al TTL del
# borrador: un reintento tardío del cliente recibe el mismo resultado.
RECIBO_HORAS = 24


def limpiar_expirados() -> None:
    """Borra borradores vencidos y recibos con más de RECIBO_HORAS."""
    execute(
        "DELETE FROM mcp_borradores WHERE "
        "(consumido_en IS NULL AND expira_en < now()) OR "
        "(consumido_en IS NOT NULL AND consumido_en < now() - %s * interval '1 hour')",
        (RECIBO_HORAS,),
    )


def crear_borrador(tenant_id: str, clave_id: int, datos: dict) -> dict:
    """Guarda el borrador validado. Devuelve {token, expira_en}."""
    limpiar_expirados()
    token = secrets.token_urlsafe(24)
    filas = query(
        "INSERT INTO mcp_borradores (token, tenant_id, clave_id, datos, expira_en) "
        "VALUES (%s, %s, %s, %s::jsonb, now() + %s * interval '1 minute') "
        "RETURNING expira_en",
        (token, tenant_id, clave_id, execute_json(datos), TTL_MINUTOS),
    )
    return {"token": token, "expira_en": filas[0]["expira_en"]}


def obtener_borrador(tenant_id: str, clave_id: int, token: str) -> dict | None:
    """Datos del borrador si existe, no expiró y pertenece a esta clave+tenant."""
    filas = query(
        "SELECT datos FROM mcp_borradores "
        "WHERE token = %s AND tenant_id = %s AND clave_id = %s "
        "AND consumido_en IS NULL AND expira_en >= now()",
        (token, tenant_id, clave_id),
    )
    return filas[0]["datos"] if filas else None


def reclamar_borrador(tenant_id: str, clave_id: int, token: str) -> dict:
    """
    Intenta consumir el borrador de forma atómica.

    Devuelve:
      {"estado": "nuevo", "datos": {...}}         → ejecutar la acción
      {"estado": "recibo", "resultado": {...}}    → reintento: devolver esto
      {"estado": "en_curso"}                      → otra llamada lo está aplicando
      {"estado": "expirado"}                      → pasó el TTL sin confirmarse
      {"estado": "no_existe"}                     → token inválido / recibo vencido
    """
    filas = query(
        "UPDATE mcp_borradores SET consumido_en = now() "
        "WHERE token = %s AND tenant_id = %s AND clave_id = %s "
        "AND consumido_en IS NULL AND expira_en >= now() "
        "RETURNING datos",
        (token, tenant_id, clave_id),
    )
    if filas:
        return {"estado": "nuevo", "datos": filas[0]["datos"]}

    actual = query(
        "SELECT datos, consumido_en, resultado FROM mcp_borradores "
        "WHERE token = %s AND tenant_id = %s AND clave_id = %s",
        (token, tenant_id, clave_id),
    )
    if not actual:
        return {"estado": "no_existe"}
    fila = actual[0]
    if fila.get("consumido_en") is None:
        return {"estado": "expirado"}
    consumido = fila["consumido_en"]
    vigente = (
        consumido is not None
        and consumido >= datetime.now(timezone.utc) - timedelta(hours=RECIBO_HORAS)
    )
    if fila.get("resultado") is not None:
        if not vigente:
            return {"estado": "no_existe"}
        return {"estado": "recibo", "resultado": fila["resultado"], "datos": fila.get("datos")}
    return {"estado": "en_curso"}


def guardar_recibo(tenant_id: str, clave_id: int, token: str, resultado: dict) -> None:
    """Guarda el resultado de la confirmación como recibo reintentable 24 h."""
    try:
        execute(
            "UPDATE mcp_borradores SET resultado = %s::jsonb, "
            "consumido_en = COALESCE(consumido_en, now()) "
            "WHERE token = %s AND tenant_id = %s AND clave_id = %s",
            (execute_json(resultado), token, tenant_id, clave_id),
        )
    except Exception as e:
        print(f"[MCP] guardar_recibo fallo: {type(e).__name__}: {e}")


def liberar_borrador(tenant_id: str, clave_id: int, token: str) -> None:
    """Si la confirmación falló ANTES de aplicar nada, devuelve el borrador
    a 'pendiente' para que el agente pueda corregir y reintentar."""
    execute(
        "UPDATE mcp_borradores SET consumido_en = NULL "
        "WHERE token = %s AND tenant_id = %s AND clave_id = %s "
        "AND consumido_en IS NOT NULL AND resultado IS NULL",
        (token, tenant_id, clave_id),
    )


def descartar_borrador(tenant_id: str, clave_id: int, token: str) -> bool:
    """Elimina un borrador PENDIENTE (no consume ni toca recibos)."""
    filas = query(
        "DELETE FROM mcp_borradores "
        "WHERE token = %s AND tenant_id = %s AND clave_id = %s "
        "AND consumido_en IS NULL RETURNING token",
        (token, tenant_id, clave_id),
    )
    return bool(filas)


def ultimo_recibo(tenant_id: str, clave_id: int) -> dict | None:
    """Recibo exitoso más reciente de esta clave (últimas 24 h), para deshacer.
    Ignora las propias acciones de deshacer y las que ya se deshicieron."""
    filas = query(
        "SELECT token, datos, resultado, consumido_en FROM mcp_borradores "
        "WHERE tenant_id = %s AND clave_id = %s "
        "AND consumido_en IS NOT NULL AND resultado IS NOT NULL "
        "AND deshecho_en IS NULL "
        "AND consumido_en >= now() - %s * interval '1 hour' "
        "AND COALESCE(datos->>'tipo', '') <> 'deshacer_accion' "
        "ORDER BY consumido_en DESC, id DESC LIMIT 1",
        (tenant_id, clave_id, RECIBO_HORAS),
    )
    return filas[0] if filas else None


def marcar_deshecho(tenant_id: str, clave_id: int, token: str) -> None:
    """Marca el recibo original como deshecho para que no se repita."""
    execute(
        "UPDATE mcp_borradores SET deshecho_en = now() "
        "WHERE token = %s AND tenant_id = %s AND clave_id = %s",
        (token, tenant_id, clave_id),
    )


def execute_json(datos: dict) -> str:
    """Serializa el dict a texto JSONB-safe (jsonb del INSERT lo parsea)."""
    return json.dumps(datos, ensure_ascii=False, default=str)
