# ==============================================================================
# backend/routers/terminales.py
# CRUD de terminales bancarias con sus comisiones (Fase B) + conexión con
# terminales físicas de Mercado Pago Point (migración 111).
#
# El tenant_id SIEMPRE sale del JWT; nunca del cliente. Las credenciales del
# proveedor se guardan cifradas y nunca se devuelven al frontend.
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException, Request

from configuracion import backend_public_url
from dependencies import requiere_alguno_tenant, requiere_permiso_tenant
from schemas.terminales import (
    NuevaTerminal, ActualizarTerminal, ConectarMercadoPago, VincularTerminal,
)
from database.terminales import (
    listar_terminales, crear_terminal, actualizar_terminal, eliminar_terminal,
    guardar_credencial, obtener_credencial, vincular_terminal, desvincular_terminal,
)
from integraciones.terminales import mercadopago

router = APIRouter(prefix="/terminales", tags=["Terminales"])


def _webhook_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{backend_public_url(proto, host)}/webhooks/mercadopago"


def _listar_terminales_mp(tenant_id: str, access_token: str | None = None) -> list[dict]:
    token = (access_token or "").strip() or obtener_credencial(tenant_id, "mercadopago")
    if not token:
        raise HTTPException(
            status_code=422,
            detail="Primero conecta tu cuenta de Mercado Pago con tu Access Token",
        )
    try:
        return mercadopago.listar_terminales(token)
    except mercadopago.ErrorMercadoPago as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/")
def listar(tenant_id: str = Depends(requiere_alguno_tenant("pos", "ajustes"))):
    return listar_terminales(tenant_id)


@router.post("/")
def crear(data: NuevaTerminal, tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))):
    resultado = crear_terminal(
        tenant_id, data.nombre, data.banco,
        data.comision_debito_pct, data.comision_credito_pct, data.comision_fija,
    )
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado


@router.patch("/{terminal_id}")
def actualizar(terminal_id: str, data: ActualizarTerminal, tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))):
    resultado = actualizar_terminal(
        terminal_id, tenant_id,
        nombre=data.nombre, banco=data.banco,
        comision_debito_pct=data.comision_debito_pct,
        comision_credito_pct=data.comision_credito_pct,
        comision_fija=data.comision_fija,
        activo=data.activo,
        predeterminada=data.predeterminada,
    )
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado


@router.delete("/{terminal_id}")
def borrar(terminal_id: str, tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))):
    resultado = eliminar_terminal(terminal_id, tenant_id)
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado


# ── Mercado Pago Point: conexión (token cifrado) y vínculo con la terminal ──

@router.post("/mercadopago/conectar")
def conectar_mercadopago(
    data: ConectarMercadoPago,
    request: Request,
    tenant_id: str = Depends(requiere_permiso_tenant("ajustes")),
):
    """Valida el token contra Mercado Pago, lo guarda cifrado y devuelve las
    terminales de la cuenta para elegir cuál vincular."""
    terminales = _listar_terminales_mp(tenant_id, data.access_token)
    guardar_credencial(tenant_id, "mercadopago", data.access_token)
    return {
        "ok": True,
        "terminales": terminales,
        "webhook_url": _webhook_url(request),
    }


@router.get("/mercadopago/terminales")
def terminales_mercadopago(
    request: Request,
    tenant_id: str = Depends(requiere_permiso_tenant("ajustes")),
):
    """Lista las terminales de la cuenta ya conectada (token guardado)."""
    terminales = _listar_terminales_mp(tenant_id)
    return {
        "ok": True,
        "terminales": terminales,
        "webhook_url": _webhook_url(request),
    }


@router.post("/{terminal_id}/vincular")
def vincular(
    terminal_id: str,
    data: VincularTerminal,
    tenant_id: str = Depends(requiere_permiso_tenant("ajustes")),
):
    """Conecta una terminal del catálogo con una terminal física de Mercado Pago."""
    proveedor = (data.proveedor or "").strip().lower()
    if proveedor != "mercadopago":
        raise HTTPException(status_code=422, detail="Por ahora solo se puede conectar Mercado Pago")
    disponibles = _listar_terminales_mp(tenant_id)
    fisica = next((t for t in disponibles if t.get("id") == data.proveedor_terminal_id), None)
    if not fisica:
        raise HTTPException(
            status_code=422,
            detail="Esa terminal no aparece en tu cuenta de Mercado Pago. Actualiza la lista e inténtalo de nuevo.",
        )
    modo = (fisica.get("operating_mode") or "").upper()
    if modo and modo != "PDV":
        raise HTTPException(
            status_code=422,
            detail="La terminal está en modo independiente. Ponla en modo integrado (PDV) desde Mercado Pago y vuelve a intentarlo.",
        )
    resultado = vincular_terminal(
        terminal_id, tenant_id, proveedor, data.proveedor_terminal_id, data.predeterminada,
    )
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado


@router.delete("/{terminal_id}/vincular")
def desvincular(terminal_id: str, tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))):
    resultado = desvincular_terminal(terminal_id, tenant_id)
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado
