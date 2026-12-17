# ==============================================================================
# backend/schemas/empleados.py
# Contratos de la API de empleados del modo restaurante (migración 091).
#
# El PIN viaja en texto SOLO en la entrada: la capa de datos lo hashea con
# PBKDF2-SHA256 y nunca lo devuelve. Los GET exponen únicamente id, nombre,
# rol, activo y creado_en.
# ==============================================================================

from typing import Literal, Optional

from pydantic import BaseModel


RolEmpleado = Literal["mesero", "gerente"]


class NuevoEmpleado(BaseModel):
    nombre: str
    # 4-6 dígitos; database/empleados.py valida el formato con un mensaje claro.
    pin   : str
    rol   : RolEmpleado = "mesero"


class ActualizarEmpleado(BaseModel):
    nombre: Optional[str] = None
    # Opcional en la edición: vacío/None = conservar el PIN actual.
    pin   : Optional[str] = None
    rol   : Optional[RolEmpleado] = None
    activo: Optional[bool] = None


class VerificarEmpleado(BaseModel):
    """Login del empleado sobre la tablet ya autenticada con el JWT del negocio."""
    empleado_id: str
    pin        : str
