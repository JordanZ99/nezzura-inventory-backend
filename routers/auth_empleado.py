# ==============================================================================
# backend/routers/auth_empleado.py
# Endpoints públicos/dispositivo del acceso de empleados con passkeys:
#   - Vincular teléfono con QR (registro WebAuthn).
#   - Iniciar sesión con passkey descubrible.
#   - Consultar / cerrar la sesión actual.
#
# La sesión viaja en cookie HttpOnly `nezzura_empleado_sesion` (SameSite=Lax;
# Secure en producción). Como el frontend vive en productos.nezzura.digital y
# el backend en api.nezzura.digital (mismo sitio), la cookie se envía con
# `credentials: include` y CORS exacto. Nunca se usa la sesión de Supabase del
# dueño en el teléfono del empleado.
# ==============================================================================

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from typing import Any

import configuracion
from dependencies import ErrorAutorizacion
from database import auth_empleado as auth_emp
from database.auth_empleado import ErrorPasskey
from database.auth_rate_limit import registrar_acceso_publico

router = APIRouter(prefix="/auth/empleado", tags=["Auth empleado"])


def _ip_cliente(request: Request) -> str:
    """IP real detrás del proxy (Render) o del cliente directo en desarrollo."""
    reenviada = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if reenviada:
        return reenviada
    return request.client.host if request.client else ""


def limitar_auth_publica(request: Request) -> None:
    """Dependencia compartida por los endpoints de /auth/empleado.

    Limita a 60 intentos/minuto por IP (AUTH_PUBLICO_POR_MINUTO). Al exceder,
    registrar_acceso_publico lanza LimiteTraficoExcedido y main.py responde
    429 con Retry-After y cuerpo LIMITE_TRAFICO.
    """
    registrar_acceso_publico(_ip_cliente(request))


class VinculacionOpciones(BaseModel):
    token: str


class VinculacionVerificar(BaseModel):
    token: str
    desafio_id: str
    credential: Any


class LoginVerificar(BaseModel):
    desafio_id: str
    credential: Any


def _poner_cookie_sesion(response: Response, token: str, expira_en: str | None) -> None:
    """Cookie HttpOnly de sesión de empleado con la misma caducidad de BD."""
    max_age = configuracion.empleado_sesion_dias() * 86400
    if expira_en:
        try:
            exp = datetime.fromisoformat(str(expira_en).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            restante = int((exp - datetime.now(timezone.utc)).total_seconds())
            if restante > 0:
                max_age = restante
        except Exception:
            pass
    response.set_cookie(
        key=configuracion.COOKIE_SESION_EMPLEADO,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=configuracion.cookie_secure(),
        samesite="lax",
        path="/",
    )


def _borrar_cookie_sesion(response: Response) -> None:
    response.delete_cookie(
        key=configuracion.COOKIE_SESION_EMPLEADO,
        path="/",
        httponly=True,
        secure=configuracion.cookie_secure(),
        samesite="lax",
    )


@router.post("/vincular/opciones", dependencies=[Depends(limitar_auth_publica)])
def vinculacion_opciones(data: VinculacionOpciones, request: Request):
    """Valida el token del QR y devuelve las opciones WebAuthn de registro."""
    try:
        return auth_emp.iniciar_registro(data.token)
    except ErrorPasskey as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=exc.status, detail=exc.mensaje)


@router.post("/vincular/verificar", dependencies=[Depends(limitar_auth_publica)])
def vinculacion_verificar(data: VinculacionVerificar, request: Request, response: Response):
    """Verifica la passkey recién creada, marca el QR como usado y abre sesión."""
    try:
        resultado = auth_emp.verificar_registro(
            data.token, data.desafio_id, data.credential,
            user_agent=request.headers.get("user-agent"),
        )
    except ErrorPasskey as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=exc.status, detail=exc.mensaje)
    _poner_cookie_sesion(response, resultado.pop("sesion_token"), resultado.get("expira_en"))
    return resultado


@router.post("/passkey/opciones", dependencies=[Depends(limitar_auth_publica)])
def passkey_opciones():
    """Opciones WebAuthn para login descubrible (sin pedir usuario ni negocio)."""
    try:
        return auth_emp.iniciar_sesion_opciones()
    except ErrorPasskey as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=exc.status, detail=exc.mensaje)


@router.post("/passkey/verificar", dependencies=[Depends(limitar_auth_publica)])
def passkey_verificar(data: LoginVerificar, request: Request, response: Response):
    """Verifica la aserción de la passkey y emite cookie de sesión."""
    try:
        resultado = auth_emp.verificar_inicio_sesion(
            data.desafio_id, data.credential,
            user_agent=request.headers.get("user-agent"),
        )
    except ErrorPasskey as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=exc.status, detail=exc.mensaje)
    _poner_cookie_sesion(response, resultado.pop("sesion_token"), resultado.get("expira_en"))
    return resultado


@router.get("/yo", dependencies=[Depends(limitar_auth_publica)])
def yo(request: Request, response: Response):
    """Devuelve la sesión de empleado actual (cookie HttpOnly) o 401.

    Renueva también la cookie en el navegador (30 días desde ahora) para que
    la sesión sea realmente deslizante al abrir el gestor.
    """
    token = (request.cookies.get(configuracion.COOKIE_SESION_EMPLEADO) or "").strip()
    datos = auth_emp.validar_sesion_empleado(token) if token else None
    if not datos:
        raise ErrorAutorizacion(
            401, "SESION_EMPLEADO_EXPIRADA",
            "Tu sesión expiró o ya no es válida. Ingresa de nuevo con tu passkey.",
        )
    _poner_cookie_sesion(response, token, None)
    return {
        "ok": True,
        "empleado": {
            "id": datos["empleado_id"],
            "nombre": datos.get("nombre"),
            "rol_id": datos.get("rol_id"),
            "rol_clave": datos.get("rol_clave"),
            "rol_nombre": datos.get("rol_nombre"),
            "es_propietario": bool(datos.get("es_propietario")),
            "activo": True,
            "permisos": datos.get("permisos") or {},
            "interfaz": datos.get("interfaz") or [],
            "inicio": datos.get("inicio") or "/",
            "creado_en": datos.get("creado_en"),
            "expira_en": datos.get("expira_en"),
        },
    }


@router.post("/salir", dependencies=[Depends(limitar_auth_publica)])
def salir(request: Request, response: Response):
    """Revoca la sesión de empleado del cookie y la borra del navegador."""
    token = (request.cookies.get(configuracion.COOKIE_SESION_EMPLEADO) or "").strip()
    revocada = auth_emp.revocar_sesion(token) if token else False
    _borrar_cookie_sesion(response)
    return {"ok": True, "revocada": revocada}
