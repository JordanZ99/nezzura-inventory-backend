# ==============================================================================
# backend/routers/catalogo_publicado.py
# Publish del catálogo desde el modo OFFLINE (híbrido básico/plus).
#
# Autenticación normal de la API: JWT de Supabase + permiso `ajustes` cuando
# modo_empleados está encendido (publicar el catálogo es configuración). El tenant
# sale SIEMPRE de la sesión, nunca del body. El Modo Local legado (licencia
# de dispositivo) está retirado.
#
# Endpoints:
#   POST /catalogo-publicado/delta → upsert/borrado de filas del snapshot
#   POST /catalogo-publicado/foto  → foto (bytes) a Cloudinary → URL
#
# El catálogo público se SIRVE por el endpoint de siempre (GET /p/{slug});
# database/catalogo.py detecta el snapshot y lo dibuja desde datos.
# ==============================================================================

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from database.catalogo_publicado import (
    ErrorFotoCatalogo,
    aplicar_delta,
    subir_foto_catalogo,
)
from database.catalogo_esquema import MAX_LARGO_CLAVE, MAX_LARGO_HASH
from dependencies import requiere_permiso_tenant
from routers.subidas import leer_foto_limitada

router = APIRouter(prefix="/catalogo-publicado", tags=["Catálogo publicado"])


class FilaDelta(BaseModel):
    # Topes del esquema del snapshot (database/catalogo_esquema.py): la clave es
    # el nombre del producto y el hash un djb2 de 8 hex. El contenido de `data`
    # se valida en profundidad al aplicarlo (esquema por tipo de fila).
    clave: str = Field(min_length=1, max_length=MAX_LARGO_CLAVE)
    hash: str = Field(max_length=MAX_LARGO_HASH)
    data: dict | None = None         # None = borrar la fila (delta de borrados)
    orden: int = 0


class SolicitudDelta(BaseModel):
    filas: list[FilaDelta]


@router.post("/delta")
def publicar_delta(data: SolicitudDelta, tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))):
    """Aplica el delta del dispositivo: filas nuevas/cambiadas + borrados.

    Respuesta: {"ok": True, "aplicadas": N, "eliminadas": N, "slug": uuid} —
    el slug lo usa el cliente para armar el link "Ver catálogo" y guardarlo
    junto al snapshot local.
    """
    resultado = aplicar_delta(tenant_id, [f.model_dump() for f in data.filas])
    if not resultado.get("ok"):
        raise HTTPException(status_code=resultado.get("status", 422), detail=resultado.get("mensaje"))
    return resultado


@router.post("/foto")
async def publicar_foto(
    foto: UploadFile = File(...),
    nombre: str = Form(""),
    tenant_id: str = Depends(requiere_permiso_tenant("ajustes")),
):
    """Sube UNA foto del catálogo local a Cloudinary y devuelve su URL.

    El cliente la llama solo para fotos cuyo hash cambió (delta también en
    fotos): la URL devuelta se reutiliza si la foto no volvió a cambiar.
    """
    contents = await leer_foto_limitada(foto)
    try:
        return subir_foto_catalogo(tenant_id, contents, nombre)
    except ErrorFotoCatalogo as e:
        raise HTTPException(
            status_code=e.status,
            detail=e.mensaje,
            headers={"x-codigo": e.codigo},
        )
