# ==============================================================================
# backend/routers/catalogo_gestion.py
# Router PRIVADO para gestionar la configuración del catálogo público.
#
# Todos los endpoints exigen el JWT del negocio (ver dependencies.py). El SQL y
# las validaciones viven en database/catalogo.py; este router solo rutea HTTP y
# mapea los dicts de dominio {ok, status, mensaje} a HTTPException.
#
# El usuario configura su catálogo desde /personalizacion:
#   - Activar/desactivar
#   - Elegir tema prehecho (default, midnightBlack, strawberry, cozyYellow)
#   - Elegir template (grid-clasico, grid-card, menu, menu-fotos, editorial,
#     carta, vitrina, comic, personalizado)
#   - Editar título y subtítulo
#   - Mostrar/ocultar precios, stock, categorías
#   - Obtener su link y slug
#
# El slug se genera automáticamente al crear el registro (gen_random_uuid).
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException, Query
from dependencies import requiere_permiso_tenant
from database.catalogo import obtener_config, actualizar_config
from database.catalogo_slugs import consultar_disponibilidad_slug
from schemas.catalogo import ActualizarCatalogo

router = APIRouter(prefix="/catalogo_gestion", tags=["Gestión de Catálogo"])


def _traducir_error(resultado: dict) -> None:
    """Convierte el {ok: False, status, mensaje} del dominio en HTTPException."""
    raise HTTPException(
        status_code=resultado.get("status", 422),
        detail=resultado.get("mensaje", "Configuración inválida"),
    )


@router.get("")
def obtener_config_catalogo(tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))):
    """
    Retorna la configuración del catálogo del tenant (incluye el logo del
    negocio, que vive en la tabla tenants).
    Si no existe, crea un registro con valores por defecto (slug auto-generado).
    """
    return obtener_config(tenant_id)


@router.get("/slug/disponible")
def disponibilidad_slug(
    slug: str = Query(..., min_length=1, max_length=80),
    tenant_id: str = Depends(requiere_permiso_tenant("ajustes")),
):
    """Normaliza y verifica disponibilidad del enlace público del catálogo."""
    return consultar_disponibilidad_slug(tenant_id, slug)


@router.put("")
def actualizar_config_catalogo(
    data: ActualizarCatalogo,
    tenant_id: str = Depends(requiere_permiso_tenant("ajustes"))
):
    """
    Actualiza la configuración del catálogo (PATCH parcial).
    Solo actualiza los campos que vengan en el body.
    Si no existe el registro, lo crea primero.
    """
    # mode="json": los Enum (template, fondo_modo) llegan a dominio como su
    # valor string, igual que el .value que se usaba antes en el router.
    resultado = actualizar_config(data.model_dump(mode="json"), tenant_id)
    if resultado.get("ok") is False:
        _traducir_error(resultado)
    return resultado
