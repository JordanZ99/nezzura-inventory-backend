# ==============================================================================
# backend/schemas/mesas.py
# Contratos de la API de mesas (Fase 2, preset restaurante).
# ==============================================================================

from typing import Optional, List
from pydantic import BaseModel

from schemas.comun import Cantidad, Dinero


class NuevaMesa(BaseModel):
    nombre   : str
    capacidad: Optional[int] = None


class ActualizarMesa(BaseModel):
    nombre   : Optional[str] = None
    capacidad: Optional[int] = None


class ReordenMesa(BaseModel):
    id   : str
    orden: int


class ReordenarMesas(BaseModel):
    mesas: List[ReordenMesa]


class ItemMesa(BaseModel):
    producto       : str
    # Mismas reglas que ItemCarrito: database/mesas.py ya exige > 0 y >= 0.
    cantidad       : Cantidad
    precio_unitario: Dinero
    descripcion    : Optional[str] = None   # texto libre de la venta libre
    variacion      : Optional[str] = None
    costo          : Optional[Dinero] = None  # solo venta libre
    categoria      : Optional[str] = None    # categoría del tenant (migración 060, solo venta libre)
    notas          : Optional[str] = None


class AgregarItemsMesa(BaseModel):
    items: List[ItemMesa]
    # Snapshot de quién abre/comanda (migración 091). Es una etiqueta para el
    # ticket de cocina y la trazabilidad; no es un control de permisos.
    mesero_nombre: Optional[str] = None


class ActualizarItemMesa(BaseModel):
    cantidad       : Optional[Cantidad] = None
    precio_unitario: Optional[Dinero] = None
    notas          : Optional[str] = None
