# ==============================================================================
# backend/routers/trafico.py
# API de consulta del tráfico del tenant (medidor de Ajustes). El tenant_id
# sale siempre del JWT; el consumo real se registra en dependencies.py,
# database/catalogo.py y muse/auth.py.
# ==============================================================================

from fastapi import APIRouter, Depends

from dependencies import requiere_sesion_tenant
from database.trafico import obtener_uso_trafico

router = APIRouter(prefix="/trafico", tags=["Tráfico"])


@router.get("/uso")
def obtener_uso(tenant_id: str = Depends(requiere_sesion_tenant())):
    """Uso de la ventana actual por bucket (API, MCP, catálogo) y totales.
    Límites uniformes para todos los planes; la UI muestra avisos al 80/95 %."""
    return obtener_uso_trafico(tenant_id)
