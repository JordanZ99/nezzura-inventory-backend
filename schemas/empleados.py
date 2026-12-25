# ==============================================================================
# backend/schemas/empleados.py
# Contratos Pydantic de la API de empleados (migración 107).
#
# Los empleados ya no tienen PIN ni contraseña: se crean con nombre y rol, y el
# acceso al POS se vincula después con una passkey mediante QR de un solo uso.
# ==============================================================================

from typing import Optional

from pydantic import BaseModel


class NuevoEmpleado(BaseModel):
    nombre: str
    rol_id: Optional[str] = None
    rol: Optional[str] = None


class ActualizarEmpleado(BaseModel):
    nombre: Optional[str] = None
    rol_id: Optional[str] = None
    rol: Optional[str] = None
    activo: Optional[bool] = None
