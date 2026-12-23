# ==============================================================================
# backend/routers/empleados.py
# API de empleados (migraciones 091/092/094). El tenant_id SIEMPRE sale del JWT
# y, con modo empleados encendido, la gestión exige sesión + permiso
# `empleados` (o bootstrap si aún no hay empleados). Login/verificar/salir solo
# exigen el JWT de la tablet: son la puerta de entrada de la sesión.
# ==============================================================================

from fastapi import APIRouter, Depends, Header, HTTPException

from dependencies import (
    CABECERA_SESION_EMPLEADO,
    ContextoEmpleado,
    get_tenant_id_supabase,
    requiere_permiso,
)
from schemas.empleados import NuevoEmpleado, ActualizarEmpleado, VerificarEmpleado
from database.empleados import (
    listar_empleados, listar_empleados_login, crear_empleado, actualizar_empleado,
    eliminar_empleado, verificar_empleado,
)
from database.sesiones_empleado import revocar_sesion

router = APIRouter(prefix="/empleados", tags=["Empleados"])


def _resultado(resultado: dict):
    """Convierte el dict de database/ en respuesta o HTTPException (400/403/404/422)."""
    if not resultado.get("ok"):
        tipo = resultado.get("tipo")
        status = (
            404 if tipo == "no_encontrado"
            else 403 if tipo == "permiso"
            else 422 if tipo == "validacion"
            else 400
        )
        raise HTTPException(
            status_code=status,
            detail=resultado.get("mensaje", "Error"),
        )
    return resultado


@router.get("/login")
def login(tenant_id: str = Depends(get_tenant_id_supabase)):
    """Nómina mínima para la pantalla de login (solo JWT, sin sesión aún)."""
    return listar_empleados_login(tenant_id)


@router.get("/")
def listar(
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    """Empleados del negocio con su rol (sin PIN ni hash)."""
    return listar_empleados(ctx.tenant_id)


@router.post("/")
def crear(
    data: NuevoEmpleado,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    """Crea un empleado con PIN de 6 dígitos y rol del catálogo del tenant."""
    return _resultado(crear_empleado(
        ctx.tenant_id, data.nombre, data.pin, rol=data.rol, rol_id=data.rol_id,
        actor=ctx.como_actor(),
    ))


@router.post("/verificar")
def verificar(data: VerificarEmpleado, tenant_id: str = Depends(get_tenant_id_supabase)):
    """
    Login del empleado sobre la tablet ya autenticada como el negocio.
    El PIN identifica al empleado activo (no hace falta elegir nombre); si el
    PIN coincide con más de uno se rechaza para no iniciar la sesión equivocada.
    Un PIN incorrecto responde 200 con ok=false: es un flujo normal del POS,
    no un error del sistema (el frontend muestra "PIN incorrecto" y lockout).
    """
    return verificar_empleado(data.empleado_id, tenant_id, data.pin)


@router.post("/salir")
def salir(
    tenant_id: str = Depends(get_tenant_id_supabase),
    x_empleado_sesion: str | None = Header(None, alias=CABECERA_SESION_EMPLEADO),
):
    """Revoca la sesión de empleado del header (logout). Idempotente."""
    revocada = revocar_sesion(tenant_id, (x_empleado_sesion or "").strip())
    return {"ok": True, "revocada": revocada}


@router.patch("/{empleado_id}")
def actualizar(
    empleado_id: str,
    data: ActualizarEmpleado,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    return _resultado(actualizar_empleado(
        empleado_id, ctx.tenant_id,
        nombre=data.nombre, pin=data.pin, rol=data.rol, rol_id=data.rol_id,
        activo=data.activo, actor=ctx.como_actor(),
    ))


@router.delete("/{empleado_id}")
def eliminar(
    empleado_id: str,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    return _resultado(eliminar_empleado(
        empleado_id, ctx.tenant_id, actor=ctx.como_actor(),
    ))
