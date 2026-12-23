# ==============================================================================
# backend/schemas/empleados.py
# Contratos de la API de empleados (migraciones 091/092/094).
#
# El PIN viaja en texto SOLO en la entrada: la capa de datos lo hashea con
# PBKDF2-SHA256 y nunca lo devuelve. Los GET exponen id, nombre, rol_id,
# rol_clave, rol_nombre, es_propietario, activo y creado_en. /verificar añade
# el snapshot del rol (permisos, interfaz, inicio) y la sesión opaca
# (sesion_token, expira_en, sesion_horas). Los PIN nuevos son de 6 dígitos.
# ==============================================================================

from typing import Optional

from pydantic import BaseModel


class NuevoEmpleado(BaseModel):
    nombre: str
    # Exactamente 6 dígitos para PIN nuevos; database/empleados.py valida el
    # formato con un mensaje claro (los PIN legacy de 4–5 siguen validando).
    pin: str
    # Rol del catálogo roles_tenant (preferido). Si se omite, `rol` (clave
    # legacy) o el primer rol no propietario del negocio funciona como fallback.
    rol_id: Optional[str] = None
    rol: Optional[str] = None


class ActualizarEmpleado(BaseModel):
    nombre: Optional[str] = None
    # Opcional en la edición: vacío/None = conservar el PIN actual. Uno nuevo
    # debe tener exactamente 6 dígitos y resetea el lockout de intentos.
    pin: Optional[str] = None
    rol_id: Optional[str] = None
    rol: Optional[str] = None
    activo: Optional[bool] = None


class VerificarEmpleado(BaseModel):
    """Login del empleado sobre la tablet ya autenticada con el JWT del negocio.

    El PIN identifica por sí solo al empleado activo (la pantalla ya no muestra
    la nómina). `empleado_id` se conserva opcional por compatibilidad con
    clientes anteriores.
    """
    pin: str
    empleado_id: Optional[str] = None
