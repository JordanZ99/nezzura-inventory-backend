# ==============================================================================
# backend/schemas/mcp.py — Bodies de routers/mcp_conexion.py
# ==============================================================================

from typing import List, Optional
from pydantic import BaseModel, Field


class CrearClaveMcp(BaseModel):
    """Alta de clave para conectar un agente IA (custom connector de Muse)."""
    nombre: Optional[str] = Field(
        default=None,
        max_length=40,
        description="Etiqueta para reconocer la clave en la lista (ej. 'Muse del celular')",
    )
    roles: Optional[List[str]] = Field(
        default=None,
        description=(
            "ROLES funcionales de la clave (081): la UNIÓN de sus tools es lo "
            "que el agente ve. Valores (ver muse/roles.py): publicador, analista, "
            "disenador, inventario, cajero, mesero, compras. Lista vacía u "
            "omitida = publicador."
        ),
    )


class EditarClaveMcp(BaseModel):
    """Edición de una clave ACTIVA (sin tocar su hash: el agente no se reconecta)."""
    roles: Optional[List[str]] = Field(
        default=None,
        description=(
            "Nuevos roles de la clave (mínimo 1: una clave sin roles no ve "
            "ninguna tool). Omitir = no cambiar."
        ),
    )
    limite_llamadas: Optional[int] = Field(
        default=None,
        ge=0,
        le=1000000,
        description="Override de llamadas por día. Omitir = no cambiar. 0 = volver al default del nivel.",
    )
    limite_escrituras: Optional[int] = Field(
        default=None,
        ge=0,
        le=1000000,
        description="Override de escrituras por día. Omitir = no cambiar. 0 = volver al default del nivel.",
    )
    limite_llamadas_minuto: Optional[int] = Field(
        default=None,
        ge=0,
        le=1000000,
        description=(
            "Override de la ráfaga por minuto de esta clave (migración 093). "
            "Omitir = no cambiar. 0 o null = volver al default uniforme."
        ),
    )
    ver_costos: Optional[bool] = Field(
        default=None,
        description=(
            "Permiso de ESTA clave para que el agente lea costos internos y "
            "márgenes (migrations/068). Independiente de los roles. Omitir = no cambiar."
        ),
    )


class GuardarPresetFotoMcp(BaseModel):
    """Edita el preset DEFAULT de foto ('estudio'): su comando y su prompt.
    El prompt recomendado vive en el código; esta fila solo existe si el
    dueño lo editó alguna vez (override, migrations/082)."""
    comando: str = Field(
        min_length=2,
        max_length=20,
        description="Comando que el dueño escribe en el chat (ej. '/img').",
    )
    nombre: Optional[str] = Field(
        default=None,
        max_length=40,
        description="Nombre legible del preset (ej. 'Foto de estudio').",
    )
    prompt: str = Field(
        min_length=10,
        max_length=2000,
        description=(
            "Prompt EXACTO que el agente aplica a la imagen (preservar el "
            "producto → cambio concreto → luz → restricciones)."
        ),
    )


class CrearPresetFotoMcp(BaseModel):
    """Añade OTRO preset de foto con su propio comando (ej. /detalle)."""
    comando: str = Field(
        min_length=2,
        max_length=20,
        description="Comando nuevo para el agente (ej. '/detalle').",
    )
    nombre: str = Field(
        min_length=1,
        max_length=40,
        description="Nombre legible del preset (ej. 'Detalle macro').",
    )
    prompt: str = Field(
        min_length=10,
        max_length=2000,
        description="Prompt EXACTO que el agente aplica a la imagen.",
    )
