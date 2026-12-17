# ==============================================================================
# backend/routers/empleados.py
# API de empleados del modo restaurante (migraciones 091/092). El tenant_id
# SIEMPRE sale del JWT; nunca del cliente.
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException

from dependencies import get_tenant_id
from schemas.empleados import NuevoEmpleado, ActualizarEmpleado, VerificarEmpleado
from database.empleados import (
    listar_empleados, crear_empleado, actualizar_empleado, eliminar_empleado,
    verificar_empleado,
)

router = APIRouter(prefix="/empleados", tags=["Empleados"])


def _resultado(resultado: dict):
    """Convierte el dict de database/ en respuesta o HTTPException (404/422/400)."""
    if not resultado.get("ok"):
        tipo = resultado.get("tipo")
        status = 404 if tipo == "no_encontrado" else (422 if tipo == "validacion" else 400)
        raise HTTPException(
            status_code=status,
            detail=resultado.get("mensaje", "Error"),
        )
    return resultado


@router.get("/")
def listar(tenant_id: str = Depends(get_tenant_id)):
    """Empleados del negocio con su rol (sin PIN ni hash)."""
    return listar_empleados(tenant_id)


@router.post("/")
def crear(data: NuevoEmpleado, tenant_id: str = Depends(get_tenant_id)):
    """Crea un empleado con PIN de 4-6 dígitos y rol del catálogo del tenant."""
    return _resultado(crear_empleado(
        tenant_id, data.nombre, data.pin, rol=data.rol, rol_id=data.rol_id,
    ))


@router.post("/verificar")
def verificar(data: VerificarEmpleado, tenant_id: str = Depends(get_tenant_id)):
    """
    Login del empleado sobre la tablet ya autenticada como el negocio.
    Un PIN incorrecto responde 200 con ok=false: es un flujo normal del POS,
    no un error del sistema (el frontend muestra "PIN incorrecto").
    """
    return verificar_empleado(data.empleado_id, tenant_id, data.pin)


@router.patch("/{empleado_id}")
def actualizar(empleado_id: str, data: ActualizarEmpleado,
               tenant_id: str = Depends(get_tenant_id)):
    return _resultado(actualizar_empleado(
        empleado_id, tenant_id,
        nombre=data.nombre, pin=data.pin, rol=data.rol, rol_id=data.rol_id,
        activo=data.activo,
    ))


@router.delete("/{empleado_id}")
def eliminar(empleado_id: str, tenant_id: str = Depends(get_tenant_id)):
    return _resultado(eliminar_empleado(empleado_id, tenant_id))
