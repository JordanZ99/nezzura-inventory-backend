# ==============================================================================
# backend/integraciones/terminales/mercadopago.py
# Adaptador de Mercado Pago Point (Orders API) usando solo la librería estándar.
#
# Flujo:
#   - listar_terminales(): GET /terminals/v1/list con el access token del negocio.
#   - crear_orden(): POST /v1/orders con type="point", monto como string con dos
#     decimales, external_reference único y X-Idempotency-Key.
#   - obtener_orden(): GET /v1/orders/{id} — fuente de verdad del resultado;
#     el webhook solo es una señal para consultar.
#   - cancelar_orden(): POST /v1/orders/{id}/cancel.
#
# El access token NUNCA se registra en logs ni en mensajes de error.
# ==============================================================================

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.mercadopago.com"
TIMEOUT_SEG = 20

# Estados internos de pagos_terminal que entiende el POS.
ESTADOS = {
    "pendiente", "aprobado", "rechazado", "cancelado", "expirado",
    "revisar", "cancelando", "error", "registrado", "reembolsado",
}


class ErrorMercadoPago(Exception):
    """Fallo de la API de Mercado Pago con mensaje apto para el usuario final."""

    def __init__(self, mensaje: str, status: int | None = None):
        super().__init__(mensaje)
        self.status = status


def _mensaje_error(cuerpo: object, status: int) -> str:
    """Extrae el mensaje más útil que devuelva Mercado Pago sin filtrar tokens."""
    if isinstance(cuerpo, dict):
        for clave in ("message", "error", "detail"):
            valor = cuerpo.get(clave)
            if isinstance(valor, str) and valor.strip():
                return valor.strip()
        causas = cuerpo.get("cause")
        if isinstance(causas, list):
            for causa in causas:
                if isinstance(causa, dict):
                    desc = causa.get("description") or causa.get("message")
                    if isinstance(desc, str) and desc.strip():
                        return desc.strip()
    if status == 401:
        return "El Access Token de Mercado Pago es inválido o expiró"
    if status == 403:
        return "La cuenta de Mercado Pago no tiene permiso para esta operación"
    if status == 404:
        return "Mercado Pago no encontró la terminal u orden"
    return f"Mercado Pago respondió con error {status}"


def _solicitar(
    metodo: str,
    ruta: str,
    access_token: str,
    *,
    cuerpo: dict | None = None,
    headers: dict[str, str] | None = None,
) -> object:
    token = (access_token or "").strip()
    if not token:
        raise ErrorMercadoPago("Falta el Access Token de Mercado Pago")
    cabeceras = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if headers:
        cabeceras.update(headers)
    datos = None
    if cuerpo is not None:
        datos = json.dumps(cuerpo).encode("utf-8")
        cabeceras["Content-Type"] = "application/json"
    solicitud = urllib.request.Request(
        f"{API_BASE}{ruta}", data=datos, headers=cabeceras, method=metodo
    )
    try:
        with urllib.request.urlopen(solicitud, timeout=TIMEOUT_SEG) as respuesta:
            texto = respuesta.read().decode("utf-8") or "{}"
            return json.loads(texto) if texto.strip() else {}
    except urllib.error.HTTPError as exc:
        texto = ""
        try:
            texto = exc.read().decode("utf-8")
            cuerpo_error = json.loads(texto) if texto.strip() else {}
        except Exception:
            cuerpo_error = {}
        raise ErrorMercadoPago(_mensaje_error(cuerpo_error, exc.code), exc.code) from exc
    except urllib.error.URLError as exc:
        raise ErrorMercadoPago(
            "No se pudo conectar con Mercado Pago. Revisa la conexión a internet e inténtalo de nuevo."
        ) from exc
    except TimeoutError as exc:
        raise ErrorMercadoPago(
            "Mercado Pago tardó demasiado en responder. Inténtalo de nuevo."
        ) from exc


def listar_terminales(access_token: str) -> list[dict]:
    """Devuelve las terminales Point de la cuenta con su modo de operación."""
    respuestas = _solicitar("GET", "/terminals/v1/list", access_token)
    crudas: list = []
    if isinstance(respuestas, dict):
        data = respuestas.get("data")
        if isinstance(data, dict) and isinstance(data.get("terminals"), list):
            crudas = data["terminals"]
        elif isinstance(respuestas.get("terminals"), list):
            crudas = respuestas["terminals"]
        elif isinstance(data, list):
            crudas = data
    elif isinstance(respuestas, list):
        crudas = respuestas

    terminales: list[dict] = []
    for t in crudas:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        terminales.append({
            "id": str(t.get("id")),
            "pos_id": str(t.get("pos_id")) if t.get("pos_id") is not None else None,
            "store_id": str(t.get("store_id")) if t.get("store_id") is not None else None,
            "external_pos_id": t.get("external_pos_id"),
            "operating_mode": str(t.get("operating_mode") or "").upper() or None,
        })
    return terminales


def crear_orden(
    access_token: str,
    *,
    terminal_id: str,
    monto: float,
    external_reference: str,
    idempotency_key: str,
    descripcion: str | None = None,
) -> dict:
    """Crea la orden en Mercado Pago; la terminal la recibe automáticamente."""
    if not terminal_id:
        raise ErrorMercadoPago("La terminal no tiene un ID de Mercado Pago configurado")
    if monto <= 0:
        raise ErrorMercadoPago("El monto a cobrar debe ser mayor a 0")
    cuerpo: dict = {
        "type": "point",
        "external_reference": external_reference,
        "expiration_time": "PT5M",
        "transactions": {"payments": [{"amount": f"{float(monto):.2f}"}]},
        "config": {"point": {"terminal_id": terminal_id}},
    }
    if descripcion:
        cuerpo["description"] = descripcion[:120]
    resultado = _solicitar(
        "POST",
        "/v1/orders",
        access_token,
        cuerpo=cuerpo,
        headers={"X-Idempotency-Key": idempotency_key},
    )
    if not isinstance(resultado, dict) or not resultado.get("id"):
        raise ErrorMercadoPago("Mercado Pago no devolvió el ID de la orden")
    return resultado


def obtener_orden(access_token: str, order_id: str) -> dict:
    resultado = _solicitar(
        "GET", f"/v1/orders/{urllib.parse.quote(str(order_id), safe='')}", access_token
    )
    if not isinstance(resultado, dict):
        raise ErrorMercadoPago("Respuesta inválida de Mercado Pago al consultar la orden")
    return resultado


def cancelar_orden(access_token: str, order_id: str, idempotency_key: str) -> dict:
    resultado = _solicitar(
        "POST",
        f"/v1/orders/{urllib.parse.quote(str(order_id), safe='')}/cancel",
        access_token,
        headers={"X-Idempotency-Key": idempotency_key},
    )
    return resultado if isinstance(resultado, dict) else {}


def mapear_estado(status: object) -> str:
    """Traduce el status de la orden de Mercado Pago al estado interno."""
    valor = str(status or "").strip().lower()
    return {
        "created": "pendiente",
        "at_terminal": "pendiente",
        "processed": "aprobado",
        "failed": "rechazado",
        "canceled": "cancelado",
        "expired": "expirado",
        "action_required": "revisar",
        "refunded": "reembolsado",
    }.get(valor, "pendiente")
