from typing import Optional
from pydantic import BaseModel, Field

from schemas.comun import Dinero


class AbrirTurno(BaseModel):
    monto_apertura: Dinero = Field(0, description="Fondo de caja con el que inicia el turno")


class CerrarTurno(BaseModel):
    efectivo_contado: Dinero = Field(..., description="Efectivo contado en el cajón")
    notas: Optional[str] = None


class ActualizarTurno(BaseModel):
    """Edición AMABLE del turno: fondo del abierto, contado/notas del cerrado.
    El esperado de un cerrado NUNCA se recalcula (snapshot del cierre)."""
    monto_apertura: Optional[Dinero] = None
    efectivo_contado: Optional[Dinero] = None
    notas: Optional[str] = None
