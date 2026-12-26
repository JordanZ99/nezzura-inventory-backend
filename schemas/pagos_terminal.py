from typing import Optional

from pydantic import BaseModel, Field

from schemas.ventas import ItemCarrito, PagoCarrito


class PagoTerminalCrear(BaseModel):
    """Intención de cobro en una terminal física (migración 111).

    Reutiliza la forma del carrito del POS. Por ahora solo admite un pago
    simple con tarjeta y sin canje de puntos: el monto que se manda a la
    terminal debe ser exactamente el que después registra cobrar_carrito.
    """
    items: list[ItemCarrito] = Field(..., min_length=1)
    pago: PagoCarrito
    mesa_id: Optional[str] = None
    cliente_id: Optional[str] = None
    puntos_usados: int = 0
    ajuste_puntos: int = 0
    ajuste_concepto: Optional[str] = None
