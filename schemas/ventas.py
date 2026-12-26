from typing import Optional, List
from pydantic import BaseModel

from schemas.comun import Cantidad, Dinero, NumeroFinito, Unidades


class ItemCarrito(BaseModel):
    producto   : str
    cantidad   : Cantidad
    precio_real: Dinero
    id_lote    : Optional[str] = None
    variacion  : Optional[str] = None
    # Venta libre (migración 036): renglón del producto genérico 'Venta libre'.
    # descripcion = texto libre para el ticket ("Cereal", "Silla usada");
    # costo = costo opcional capturado en el POS (default 0 → ganancia = precio).
    # categoria = categoría del tenant elegida en el POS (migración 060); sin
    # ella el renglón cuenta como "Sin categoría".
    descripcion: Optional[str] = None
    costo      : Optional[Dinero] = None
    categoria  : Optional[str] = None


class PagoItem(BaseModel):
    metodo    : str
    # La capa de negocio ya rechaza montos <= 0 en los pagos (ventas.py
    # actualizar_pago_orden y _procesar_pago); aquí se corta antes y sin NaN.
    monto     : Cantidad
    referencia: Optional[str] = None
    # Terminal del catálogo usada (migración 034/111). Antes Pydantic la
    # descartaba en silencio y la comisión del POS nunca se guardaba.
    terminal_id: Optional[str] = None


class PagoCarrito(BaseModel):
    metodo        : str
    propina       : Dinero = 0.0
    pagos         : Optional[list[PagoItem]] = None
    monto_recibido: Optional[Dinero] = None
    terminal_id   : Optional[str] = None
    referencia    : Optional[str] = None


class Carrito(BaseModel):
    items: list[ItemCarrito]
    pago : Optional[PagoCarrito] = None
    # Cobro de mesa (Fase 2, migración 037): si viene, el backend convierte
    # estos items en el ticket de ESA mesa y la libera en la misma transacción.
    mesa_id: Optional[str] = None
    # ── Cliente + puntos (migraciones 038/039, Fase B) ──
    # cliente_id: liga el ticket al cliente de la cartera.
    # puntos_usados: pagar con puntos (canje) — se valida contra el saldo del
    # ledger, se convierten a dinero con el valor del punto vigente y reducen
    # lo que queda por pagar en dinero.
    # ajuste_puntos (+/− con ajuste_concepto): dar/quitar puntos manualmente en
    # el mismo ticket (ej. promo especial del 50% aplicada a mano).
    cliente_id     : Optional[str] = None
    puntos_usados  : int = 0
    ajuste_puntos  : int = 0
    ajuste_concepto: Optional[str] = None


class ActualizarVenta(BaseModel):
    fecha         : Optional[str]   = None
    # ge=0 (no gt=0): una venta legada o declarada por conteo puede haber
    # quedado en 0 unidades y debe poder editarse sin romper.
    cantidad      : Optional[Unidades] = None
    precio_real   : Optional[Dinero] = None
    costo_unitario: Optional[Dinero] = None
    total_venta   : Optional[Dinero] = None
    # La ganancia puede ser NEGATIVA (venta con pérdida); solo se exige finita.
    ganancia_bruta: Optional[NumeroFinito] = None


class ActualizarOrden(BaseModel):
    fecha      : Optional[str] = None
    # Edición del cobro del ticket (Etapas): con solo metodo_pago se reconstruye
    # 1 pago por el total + propina; con pagos completo se valida la suma.
    metodo_pago: Optional[str] = None
    pagos      : Optional[List[PagoItem]] = None
    propina    : Optional[Dinero] = None
