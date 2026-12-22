# ==============================================================================
# backend/routers/turnos.py
# Turnos de caja con arqueo (Fase C): abrir (con fondo), listar con agregados
# y cerrar (contando el cajón contra el efectivo esperado).
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException

from dependencies import requiere_alguno_tenant
from schemas.turnos import AbrirTurno, CerrarTurno, ActualizarTurno
from database.turnos import abrir_turno, cerrar_turno, listar_turnos, editar_turno

router = APIRouter(prefix="/turnos", tags=["Turnos"])


@router.get("/")
def listar(limit: int = 50, tenant_id: str = Depends(requiere_alguno_tenant("pos", "mesas"))):
    """Historial de turnos (abiertos con esperado en vivo, cerrados con arqueo)."""
    return listar_turnos(tenant_id, limit)


@router.post("/")
def abrir(data: AbrirTurno, tenant_id: str = Depends(requiere_alguno_tenant("pos", "mesas"))):
    resultado = abrir_turno(tenant_id, data.monto_apertura)
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado


@router.post("/{turno_id}/cerrar")
def cerrar(turno_id: str, data: CerrarTurno, tenant_id: str = Depends(requiere_alguno_tenant("pos", "mesas"))):
    resultado = cerrar_turno(turno_id, tenant_id, data.efectivo_contado, data.notas)
    if not resultado.get("ok"):
        raise HTTPException(status_code=400, detail=resultado.get("mensaje"))
    return resultado


@router.patch("/{turno_id}")
def editar(turno_id: str, data: ActualizarTurno, tenant_id: str = Depends(requiere_alguno_tenant("pos", "mesas"))):
    """
    Turno ABIERTO: edita fondo de caja y/o notas.
    Turno CERRADO: corrección de arqueo — edita contado (recomputa diferencia
    contra el esperado snapshot) y/o notas; marca "Arqueo corregido".
    """
    resultado = editar_turno(
        turno_id, tenant_id,
        monto_apertura=data.monto_apertura,
        efectivo_contado=data.efectivo_contado,
        notas=data.notas,
    )
    if not resultado.get("ok"):
        raise HTTPException(
            status_code=422 if resultado.get("tipo") == "validacion" else 400,
            detail=resultado.get("mensaje"),
        )
    return resultado
