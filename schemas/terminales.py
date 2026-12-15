from typing import Optional
from pydantic import BaseModel, Field

from schemas.comun import Dinero


class NuevaTerminal(BaseModel):
    nombre: str = Field(..., min_length=1, description="Nombre identificador (ej. 'Banorte móvil')")
    banco: Optional[str] = None
    comision_debito_pct: Dinero = Field(0, description="% de comisión sobre débito")
    comision_credito_pct: Dinero = Field(0, description="% de comisión sobre crédito")
    comision_fija: Dinero = Field(0, description="Cuota fija por transacción")


class ActualizarTerminal(BaseModel):
    nombre: Optional[str] = None
    banco: Optional[str] = None
    comision_debito_pct: Optional[Dinero] = Field(None)
    comision_credito_pct: Optional[Dinero] = Field(None)
    comision_fija: Optional[Dinero] = Field(None)
    activo: Optional[bool] = None
