# ==============================================================================
# backend/routers/empleados.py
# Gestión de empleados y de sus dispositivos vinculados (migración 107).
#
# Requieren sesión + permiso `empleados` (dueño/admin siempre pasa). Los
# endpoints públicos de passkey/QR viven en routers/auth_empleado.py.
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException

from dependencies import ContextoEmpleado, requiere_permiso
from schemas.empleados import NuevoEmpleado, ActualizarEmpleado
from database.empleados import (
    listar_empleados, crear_empleado, actualizar_empleado, eliminar_empleado,
)
from database import auth_empleado as auth_emp

router = APIRouter(prefix="/empleados", tags=["Empleados"])


def _resultado(resultado: dict):
    """Convierte el dict de database/ en respuesta o HTTPException (400/403/404/409/422)."""
    if not resultado.get("ok"):
        tipo = resultado.get("tipo")
        status = (
            404 if tipo == "no_encontrado"
            else 403 if tipo == "permiso"
            else 409 if tipo == "conflicto"
            else 422 if tipo == "validacion"
            else 400
        )
        raise HTTPException(status_code=status, detail=resultado.get("mensaje", "Error"))
    return resultado


@router.get("/")
def listar(
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    """Empleados del negocio con su rol (sin secretos ni credenciales)."""
    return listar_empleados(ctx.tenant_id)


@router.post("/")
def crear(
    data: NuevoEmpleado,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    """Crea un empleado con nombre y rol; después se vincula su teléfono por QR."""
    return _resultado(crear_empleado(
        ctx.tenant_id, data.nombre, rol=data.rol, rol_id=data.rol_id,
        actor=ctx.como_actor(),
    ))


@router.post("/{empleado_id}/invitaciones")
def crear_invitacion(
    empleado_id: str,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    """Genera un QR de un solo uso (10 min) para vincular un teléfono.

    Devuelve `token` en claro UNA vez; la BD solo guarda su SHA-256. El
    frontend arma el enlace `{SITE_URL}/vincular#t={token}`.
    """
    return _resultado(auth_emp.crear_invitacion(
        ctx.tenant_id, empleado_id, actor=ctx.como_actor(),
    ))


@router.get("/{empleado_id}/dispositivos")
def listar_dispositivos(
    empleado_id: str,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    """Teléfonos/passkeys activos del empleado (para revocarlos)."""
    return _resultado(auth_emp.listar_credenciales(ctx.tenant_id, empleado_id))


@router.delete("/{empleado_id}/dispositivos/{credencial_id}")
def revocar_dispositivo(
    empleado_id: str,
    credencial_id: str,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    """Revoca una passkey y todas las sesiones emitidas a ese dispositivo."""
    return _resultado(auth_emp.revocar_credencial(
        ctx.tenant_id, empleado_id, credencial_id, actor=ctx.como_actor(),
    ))


@router.patch("/{empleado_id}")
def actualizar(
    empleado_id: str,
    data: ActualizarEmpleado,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    return _resultado(actualizar_empleado(
        empleado_id, ctx.tenant_id,
        nombre=data.nombre, rol=data.rol, rol_id=data.rol_id,
        activo=data.activo, actor=ctx.como_actor(),
    ))


@router.delete("/{empleado_id}")
def eliminar(
    empleado_id: str,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados")),
):
    return _resultado(eliminar_empleado(
        empleado_id, ctx.tenant_id, actor=ctx.como_actor(),
    ))
