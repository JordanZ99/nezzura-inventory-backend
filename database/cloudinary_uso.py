# ==============================================================================
# backend/database/cloudinary_uso.py
# Uso global de la cuenta de Cloudinary (migración 113).
#
# /usage de Cloudinary es account-level: mezcla todos los negocios y reporta
# almacenamiento, bandwidth (tráfico), transformaciones y créditos. NO sirve
# para cobrar cuota por tenant; por eso se guarda en su propia caché de una
# fila (`cloudinary_uso`) y se expone aparte del medidor por plan.
#
# La consulta al Admin API es lenta y Cloudinary actualiza el dato ~1 vez al
# día: cacheamos en BD con TTL para no golpear la API en cada visita. El cron
# nocturno también sincroniza, y aquí se refresca si el snapshot está vencido.
# ==============================================================================

import json
import os
import threading
from datetime import date, datetime, timezone

import cloudinary
import cloudinary.api

from database.conexion import query, execute

# TTL de la caché en BD (15 min): el uso reportado ya es diario, pero un TTL
# corto permite ver un corte nuevo sin esperar al cron ni llamar a la API en
# cada render de la página.
_TTL_SEGUNDOS = 15 * 60
_LOCK = threading.Lock()


def _configurar() -> bool:
    """Configura el SDK y devuelve True si hay credenciales completas."""
    cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME")
    api_key = os.getenv("CLOUDINARY_API_KEY")
    api_secret = os.getenv("CLOUDINARY_API_SECRET")
    if not (cloud_name and api_key and api_secret):
        return False
    cloudinary.config(cloud_name=cloud_name, api_key=api_key, api_secret=api_secret)
    return True


def _num(valor, default=0.0) -> float:
    try:
        return float(valor)
    except (TypeError, ValueError):
        return float(default)


def _entero(valor, default=0) -> int:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return int(default)


def _mapear_usage(data: dict) -> dict:
    """Traduce la respuesta de cloudinary.api.usage() a columnas de la tabla.

    La API no devuelve límites de storage/bandwidth/transformaciones en plan
    Free: el límite real es el de créditos (credits.usage / credits.limit).
    Cada métrica trae su contribución en créditos (`credits_usage`), que sí
    mostramos al dueño para que entienda de dónde sale el consumo.
    """
    data = data or {}
    storage = data.get("storage") or {}
    bandwidth = data.get("bandwidth") or {}
    transforms = data.get("transformations") or {}
    credits = data.get("credits") or {}

    usados = _num(credits.get("usage"))
    limite = _num(credits.get("limit"))
    porcentaje = _num(credits.get("used_percent"))
    if not porcentaje and limite > 0:
        porcentaje = round(usados / limite * 100, 2)

    ultimo = data.get("last_updated")
    ultimo_reporte = None
    if isinstance(ultimo, str) and ultimo:
        try:
            ultimo_reporte = date.fromisoformat(ultimo[:10])
        except ValueError:
            ultimo_reporte = None

    return {
        "plan": str(data.get("plan") or ""),
        "storage_bytes": _entero(storage.get("usage")),
        "bandwidth_bytes": _entero(bandwidth.get("usage")),
        "transformations": _entero(transforms.get("usage")),
        "objects": _entero((data.get("objects") or {}).get("usage")),
        "resources": _entero(data.get("resources")),
        "derived_resources": _entero(data.get("derived_resources")),
        "requests": _entero(data.get("requests")),
        "impressions": _entero((data.get("impressions") or {}).get("usage")),
        "credits_usados": round(usados, 2),
        "credits_limite": round(limite, 2),
        "credits_porcentaje": round(porcentaje, 2),
        "storage_credits": round(_num(storage.get("credits_usage")), 2),
        "bandwidth_credits": round(_num(bandwidth.get("credits_usage")), 2),
        "transformations_credits": round(_num(transforms.get("credits_usage")), 2),
        "ultimo_reporte": ultimo_reporte,
        "detalle": data,
    }


def _leer_snapshot() -> dict | None:
    filas = query(
        "SELECT plan, storage_bytes, bandwidth_bytes, transformations, objects, "
        "       resources, derived_resources, requests, impressions, "
        "       credits_usados, credits_limite, credits_porcentaje, "
        "       storage_credits, bandwidth_credits, transformations_credits, "
        "       ultimo_reporte, actualizado_en "
        "FROM cloudinary_uso WHERE id = 1"
    )
    return filas[0] if filas else None


def _guardar_snapshot(datos: dict) -> None:
    execute(
        "INSERT INTO cloudinary_uso ("
        "  id, plan, storage_bytes, bandwidth_bytes, transformations, objects, "
        "  resources, derived_resources, requests, impressions, "
        "  credits_usados, credits_limite, credits_porcentaje, "
        "  storage_credits, bandwidth_credits, transformations_credits, "
        "  ultimo_reporte, detalle, actualizado_en"
        ") VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now()) "
        "ON CONFLICT (id) DO UPDATE SET "
        "  plan = EXCLUDED.plan, "
        "  storage_bytes = EXCLUDED.storage_bytes, "
        "  bandwidth_bytes = EXCLUDED.bandwidth_bytes, "
        "  transformations = EXCLUDED.transformations, "
        "  objects = EXCLUDED.objects, "
        "  resources = EXCLUDED.resources, "
        "  derived_resources = EXCLUDED.derived_resources, "
        "  requests = EXCLUDED.requests, "
        "  impressions = EXCLUDED.impressions, "
        "  credits_usados = EXCLUDED.credits_usados, "
        "  credits_limite = EXCLUDED.credits_limite, "
        "  credits_porcentaje = EXCLUDED.credits_porcentaje, "
        "  storage_credits = EXCLUDED.storage_credits, "
        "  bandwidth_credits = EXCLUDED.bandwidth_credits, "
        "  transformations_credits = EXCLUDED.transformations_credits, "
        "  ultimo_reporte = EXCLUDED.ultimo_reporte, "
        "  detalle = EXCLUDED.detalle, "
        "  actualizado_en = now()",
        (
            datos["plan"], datos["storage_bytes"], datos["bandwidth_bytes"],
            datos["transformations"], datos["objects"], datos["resources"],
            datos["derived_resources"], datos["requests"], datos["impressions"],
            datos["credits_usados"], datos["credits_limite"],
            datos["credits_porcentaje"], datos["storage_credits"],
            datos["bandwidth_credits"], datos["transformations_credits"],
            datos["ultimo_reporte"], json.dumps(datos["detalle"], default=str),
        ),
    )


def sincronizar_uso_cloudinary() -> dict:
    """Consulta /usage y actualiza la caché en BD. Nunca lanza.

    Devuelve {"ok": True, "datos": snapshot} o {"ok": False, "mensaje": ...}.
    """
    if not _configurar():
        return {"ok": False, "mensaje": "Cloudinary no está configurado en este servidor."}
    try:
        usage = cloudinary.api.usage()
    except Exception as e:
        print(f"Cloudinary /usage falló: {e}")
        return {"ok": False, "mensaje": "No se pudo consultar el uso de Cloudinary."}
    try:
        datos = _mapear_usage(usage)
        _guardar_snapshot(datos)
        return {"ok": True, "datos": datos}
    except Exception as e:
        print(f"No se pudo guardar el uso de Cloudinary en BD: {e}")
        return {"ok": False, "mensaje": "No se pudo guardar el uso de Cloudinary."}


def _fresco(actualizado_en, ahora: datetime) -> bool:
    if not isinstance(actualizado_en, datetime):
        return False
    if actualizado_en.tzinfo is None:
        actualizado_en = actualizado_en.replace(tzinfo=timezone.utc)
    return (ahora - actualizado_en).total_seconds() < _TTL_SEGUNDOS


def _serializar(fila: dict | None, *, desactualizado: bool = False,
                error: str | None = None) -> dict:
    """Respuesta para el frontend: plana, con fechas ISO y números JSON."""
    base = {
        "ok": True,
        "disponible": bool(fila),
        "desactualizado": desactualizado,
        "error": error,
    }
    if not fila:
        base["mensaje"] = "El uso global de Cloudinary no está disponible."
        return base
    actualizado = fila.get("actualizado_en")
    ultimo = fila.get("ultimo_reporte")
    base.update({
        "plan": fila.get("plan") or "",
        "storage_bytes": _entero(fila.get("storage_bytes")),
        "bandwidth_bytes": _entero(fila.get("bandwidth_bytes")),
        "transformations": _entero(fila.get("transformations")),
        "objects": _entero(fila.get("objects")),
        "resources": _entero(fila.get("resources")),
        "derived_resources": _entero(fila.get("derived_resources")),
        "requests": _entero(fila.get("requests")),
        "impressions": _entero(fila.get("impressions")),
        "credits_usados": _num(fila.get("credits_usados")),
        "credits_limite": _num(fila.get("credits_limite")),
        "credits_porcentaje": _num(fila.get("credits_porcentaje")),
        "storage_credits": _num(fila.get("storage_credits")),
        "bandwidth_credits": _num(fila.get("bandwidth_credits")),
        "transformations_credits": _num(fila.get("transformations_credits")),
        "ultimo_reporte": ultimo.isoformat() if isinstance(ultimo, (date, datetime)) else (str(ultimo) if ultimo else None),
        "actualizado_en": actualizado.isoformat() if isinstance(actualizado, datetime) else (str(actualizado) if actualizado else None),
    })
    return base


def obtener_uso_cloudinary(forzar: bool = False) -> dict:
    """Snapshot para el bloque global; refresca si venció el TTL o no existe.

    Si Cloudinary falla pero hay un snapshot previo, devuelve el último dato
    con `desactualizado=True` (mejor un dato viejo marcado que romper la
    tarjeta). Si nunca hubo dato, `disponible=False`.
    """
    fila = _leer_snapshot()
    ahora = datetime.now(timezone.utc)
    if fila and not forzar and _fresco(fila.get("actualizado_en"), ahora):
        return _serializar(fila)

    with _LOCK:
        # Otra petición pudo refrescar mientras esperábamos el lock.
        fila = _leer_snapshot()
        ahora = datetime.now(timezone.utc)
        if fila and not forzar and _fresco(fila.get("actualizado_en"), ahora):
            return _serializar(fila)
        res = sincronizar_uso_cloudinary()
        if res.get("ok"):
            return _serializar(_leer_snapshot())
        return _serializar(
            fila,
            desactualizado=bool(fila),
            error=res.get("mensaje") or "No se pudo consultar Cloudinary.",
        )
