# ==============================================================================
# backend/routers/roles.py
# API de roles configurables por tenant (migración 092). El tenant_id sale
# siempre del JWT; el router solo traduce el resultado de database/roles.py a
# HTTP. La gestión de empleados/roles es gating de cliente hasta la fase 4.
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException

from dependencies import get_tenant_id
from schemas.roles import NuevoRol, ActualizarRol
from database import roles as roles_db

router = APIRouter(prefix="/roles", tags=["Roles"])


def _resultado(resultado: dict):
    if not resultado.get("ok"):
        tipo = resultado.get("tipo")
        status = 404 if tipo == "no_encontrado" else (422 if tipo == "validacion" else 400)
        raise HTTPException(status_code=status, detail=resultado.get("mensaje", "Error"))
    return resultado


@router.get("/")
def listar(tenant_id: str = Depends(get_tenant_id)):
    """Catálogo de roles del negocio (roles base sembrados si es el primer uso)."""
    return roles_db.listar_roles(tenant_id)


@router.post("/")
def crear(data: NuevoRol, tenant_id: str = Depends(get_tenant_id)):
    """Crea un rol personalizado con permisos, interfaz y pantalla de inicio."""
    return _resultado(roles_db.crear_rol(
        tenant_id,
        nombre=data.nombre,
        descripcion=data.descripcion,
        clave=data.clave,
        permisos=data.permisos,
        interfaz=data.interfaz,
        inicio=data.inicio,
    ))


@router.patch("/{rol_id}")
def actualizar(rol_id: str, data: ActualizarRol, tenant_id: str = Depends(get_tenant_id)):
    """Edita nombre, descripción, permisos, interfaz o inicio de un rol."""
    return _resultado(roles_db.actualizar_rol(rol_id, tenant_id, data.model_dump()))


@router.delete("/{rol_id}")
def eliminar(rol_id: str, tenant_id: str = Depends(get_tenant_id)):
    """Elimina un rol no propietario y sin empleados asignados."""
    return _resultado(roles_db.eliminar_rol(rol_id, tenant_id))
