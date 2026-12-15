# ==============================================================================
# backend/database/mcp_formato.py
# Helpers de formato para las respuestas de las tools MCP de restaurant/caja.
# psycopg2 devuelve UUID/Decimal/datetime: el SDK MCP serializa a JSON y aquí
# se normaliza a tipos simples para no romper structured_content.
# ==============================================================================

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID


def jsonable(valor):
    """Convierte recursivamente UUID/Decimal/fechas a str/float/ISO."""
    if isinstance(valor, dict):
        return {k: jsonable(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple)):
        return [jsonable(v) for v in valor]
    if isinstance(valor, UUID):
        return str(valor)
    if isinstance(valor, Decimal):
        return float(valor)
    if isinstance(valor, (datetime, date)):
        return valor.isoformat()
    return valor


def num(valor) -> float:
    """Redondea a 2 decimales de forma segura."""
    try:
        return round(float(valor or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def uuid_ok(valor) -> bool:
    """True si el valor es un UUID válido (para no reventar SQL ::uuid)."""
    try:
        UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def nombre_norm(valor) -> str:
    """Normaliza nombres de mesa/producto para comparación tolerante."""
    return " ".join(str(valor or "").strip().lower().split())
