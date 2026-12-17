# ==============================================================================
# backend/routers/analitica.py
# Análisis Inteligente: reporte determinista del negocio del tenant.
# Disponible para todos los planes (el plan solo limita uso, no funciones).
# Solo lectura. El período sigue ?desde/?hasta/?todo, igual que /stats.
# ==============================================================================

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from analisis.reglas import evaluar
from database.analitica import generar
from database.helpers import resolver_rango_q, ventana_ts_de_rango
from dependencies import requiere_permiso_tenant

router = APIRouter(prefix="/analitica", tags=["Análisis Inteligente"])


@router.get("/resumen")
def resumen(
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    todo: bool = False,
    tenant_id: str = Depends(requiere_permiso_tenant("estadisticas")),
):
    """Métricas + hallazgos del período."""
    if todo:
        desde_d, hasta_d = None, None
    else:
        try:
            desde_d, hasta_d = resolver_rango_q(tenant_id, desde, hasta)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    desde_ts, hasta_ts = ventana_ts_de_rango(tenant_id, desde_d, hasta_d)
    paquete = generar(tenant_id, desde_ts, hasta_ts, desde_d, hasta_d)
    hechos = paquete.pop("hechos")
    paquete["hallazgos"] = evaluar(hechos)
    return paquete
