# ==============================================================================
# backend/routers/roles.py
# API de roles configurables por tenant (migración 092). El tenant_id sale
# siempre del JWT y, con modo empleados encendido, la gestión exige sesión +
# permiso `empleados` (o bootstrap si aún no hay empleados). El router solo
# traduce el resultado de database/roles.py a HTTP.
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException

from dependencies import ContextoEmpleado, requiere_permiso
from schemas.roles import NuevoRol, ActualizarRol
from database import roles as roles_db

router = APIRouter(prefix="/roles", tags=["Roles"])


def _resultado(resultado: dict):
    if not resultado.get("ok"):
        tipo = resultado.get("tipo")
        status = (
            404 if tipo == "no_encontrado"
            else 403 if tipo == "permiso"
            else 422 if tipo == "validacion"
            else 400
        )
        raise HTTPException(status_code=status, detail=resultado.get("mensaje", "Error"))
    return resultado


@router.get("/")
def listar(
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    """Catálogo de roles del negocio (roles base sembrados si es el primer uso)."""
    return roles_db.listar_roles(ctx.tenant_id)


@router.post("/")
def crear(
    data: NuevoRol,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    """Crea un rol personalizado con permisos, interfaz y pantalla de inicio."""
    return _resultado(roles_db.crear_rol(
        ctx.tenant_id,
        nombre=data.nombre,
        descripcion=data.descripcion,
        clave=data.clave,
        permisos=data.permisos,
        interfaz=data.interfaz,
        inicio=data.inicio,
        actor=ctx.como_actor(),
    ))


@router.patch("/{rol_id}")
def actualizar(
    rol_id: str,
    data: ActualizarRol,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    """Edita nombre, descripción, permisos, interfaz o inicio de un rol."""
    return _resultado(roles_db.actualizar_rol(
        rol_id, ctx.tenant_id, data.model_dump(), actor=ctx.como_actor(),
    ))


@router.delete("/{rol_id}")
def eliminar(
    rol_id: str,
    ctx: ContextoEmpleado = Depends(requiere_permiso("empleados", permitir_bootstrap=True)),
):
    """Elimina un rol no propietario y sin empleados asignados."""
    return _resultado(roles_db.eliminar_rol(
        rol_id, ctx.tenant_id, actor=ctx.como_actor(),
    ))
