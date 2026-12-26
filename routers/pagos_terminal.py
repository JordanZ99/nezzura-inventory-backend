# ==============================================================================
# backend/routers/pagos_terminal.py
# Cobro en terminales físicas integradas (Mercado Pago Point, migración 111).
#
# El POS crea la intención con el snapshot del carrito; el backend manda el
# monto a la terminal y el POS consulta el estado hasta que se aprueba. Solo
# entonces se registra la venta (finalizar) — idempotente, también disparable
# desde el webhook si la pantalla se cerró.
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies import requiere_permiso_tenant
from schemas.pagos_terminal import PagoTerminalCrear
from database import pagos_terminal as db

router = APIRouter(prefix="/pagos-terminal", tags=["Pagos en terminal"])
webhook_router = APIRouter(tags=["Webhooks"])


def _resultado_error(resultado: dict):
    status = 404 if resultado.get("tipo") == "no_encontrado" else 422
    raise HTTPException(status_code=status, detail=resultado.get("mensaje", "Error"))


@router.post("/")
def crear(
    data: PagoTerminalCrear,
    tenant_id: str = Depends(requiere_permiso_tenant("pos")),
):
    """Crea la intención y manda el monto a la terminal seleccionada."""
    resultado = db.iniciar_pago_terminal(tenant_id, data.model_dump())
    if not resultado.get("ok"):
        _resultado_error(resultado)
    return resultado


@router.get("/pendientes")
def pendientes(tenant_id: str = Depends(requiere_permiso_tenant("pos"))):
    """Pagos recientes que requieren atención (aprobados sin venta, en vuelo)."""
    return {"pagos": db.listar_pagos_terminal_pendientes(tenant_id)}


@router.get("/{pago_id}")
def consultar(pago_id: str, tenant_id: str = Depends(requiere_permiso_tenant("pos"))):
    """Estado actual del pago; si sigue en vuelo lo sincroniza con el proveedor."""
    pago = db.obtener_pago_terminal(tenant_id, pago_id, sincronizar=True)
    if not pago:
        raise HTTPException(status_code=404, detail="Pago en terminal no encontrado")
    return {"ok": True, "pago": pago}


@router.post("/{pago_id}/finalizar")
def finalizar(pago_id: str, tenant_id: str = Depends(requiere_permiso_tenant("pos"))):
    """Registra la venta del pago aprobado. Es idempotente."""
    resultado = db.finalizar_pago_terminal(tenant_id, pago_id)
    if not resultado.get("ok"):
        _resultado_error(resultado)
    return resultado


@router.post("/{pago_id}/cancelar")
def cancelar(pago_id: str, tenant_id: str = Depends(requiere_permiso_tenant("pos"))):
    """Cancela en el proveedor mientras el pago no esté aprobado."""
    resultado = db.cancelar_pago_terminal(tenant_id, pago_id)
    if not resultado.get("ok"):
        _resultado_error(resultado)
    return resultado


@webhook_router.post("/webhooks/mercadopago")
async def webhook_mercadopago(request: Request):
    """Notificación de Mercado Pago (Orders). Pública: se autentica consultando
    la orden directamente a Mercado Pago con las credenciales del tenant; el
    cuerpo del webhook nunca se toma como verdad."""
    order_id = request.query_params.get("data.id")
    cuerpo = {}
    try:
        cuerpo = await request.json()
    except Exception:
        cuerpo = {}
    if not order_id and isinstance(cuerpo, dict):
        data = cuerpo.get("data")
        if isinstance(data, dict):
            order_id = data.get("id")
    if order_id:
        try:
            db.procesar_webhook_mercadopago(str(order_id))
        except Exception:
            # Devolver 500 hace que Mercado Pago reintente; el procesamiento
            # es idempotente, así que un reintento no duplica la venta.
            raise
    return {"ok": True}
