# ==============================================================================
# backend/routers/publico.py
# Router PÚBLICO para el catálogo compartible.
#
# SEGURIDAD:
#   - NO usa Depends(get_tenant_id) — no requiere JWT
#   - El cliente manda un slug (UUID aleatorio), no el tenant_id
#   - El backend resuelve slug → tenant_id internamente (database/catalogo.py)
#     y NUNCA lo devuelve
#   - Solo expone campos públicos: nombre, descripción, imagen, precio, stock, categoría
#   - No expone: costo, ganancia_bruta, codigo_interno, tenant_id
#   - Solo tiene un endpoint GET — no hay POST/PUT/DELETE aquí
#   - Cache-Control: no-store para garantizar datos siempre frescos
#
# El ensamblado del catálogo (SQL + filtro de agotados) vive en
# database/catalogo.py (obtener_catalogo_publico).
# ==============================================================================

from fastapi import APIRouter, HTTPException, Response
from database.catalogo import obtener_catalogo_publico as obtener_catalogo_publico_dominio
from database.catalogo_og import generar_og_catalogo
from database.catalogo_traducciones import obtener_traduccion_publica

router = APIRouter(prefix="/public", tags=["Catálogo Público"])


@router.get("/catalogo/{slug}")
def obtener_catalogo_publico(slug: str, response: Response):
    """
    Endpoint público: devuelve la configuración del catálogo + los productos
    activos del tenant identificado por el slug.

    El slug es un UUID v4 aleatorio generado al activar el catálogo desde
    la sección de ajustes. No es derivable del tenant_id ni secuencial.

    Cache-Control: no-store  →  garantiza que el navegador nunca cachee la
    respuesta. Así, si el tenant cambia precios/stock/activación, el visitante
    siempre verá los datos más recientes.

    Respuesta (sin tenant_id, sin costos, sin datos sensibles):
    {
      "config": { "titulo", "subtitulo", "tema", "template", "mostrar_precios", ... },
      "productos": [{ "producto", "descripcion", "imagen", "imagenes", "precio_venta", "precio_min", "precio_max", "stock_total", "categoria", "sufijo_precio", "tamano_cm", "tipo_producto", "precios", "variaciones" }]
        donde "imagenes" es la galería completa (principal + extras de producto_imagenes),
        "precios" es el desglose [{precio, stock}] de lotes con stock a distinto
        precio (solo productos SIN variaciones — el costo nunca se expone) y
        "variaciones" trae su precio/stock propio por presentación
    }
    """
    # Cache-Control: prohibir caché para garantizar datos frescos
    response.headers["Cache-Control"] = "no-store"

    resultado = obtener_catalogo_publico_dominio(slug)
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 404),
            detail=resultado.get("mensaje", "Catálogo no encontrado o no activo"),
        )
    return resultado


@router.get("/catalogo/{slug}/og.png")
def obtener_og_catalogo(slug: str):
    """Imagen preset para compartir el link (1200×630): color del tema del
    catálogo + logo + nombre del negocio + "Catálogo"/"Menú". Pública y con
    caché CDN; la URL incluye ?v=hash desde generateMetadata para invalidarla
    cuando cambia la marca del negocio."""
    resultado = generar_og_catalogo(slug)
    if not resultado.get("ok"):
        raise HTTPException(
            status_code=resultado.get("status", 500),
            detail=resultado.get("mensaje", "No se pudo generar la imagen del catálogo"),
        )
    return Response(
        content=resultado["png"],
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=0, s-maxage=86400, stale-while-revalidate=604800",
        },
    )


@router.get("/catalogo/{slug}/traduccion/{idioma}")
def obtener_traduccion_catalogo(slug: str, idioma: str, response: Response):
    """Devuelve el JSON de traducción del contenido de un catálogo público.

    Público (sin JWT): el slug aleatorio resuelve al tenant y el idioma se
    valida contra los soportados. Solo se sirven traducciones activas.
    """
    response.headers["Cache-Control"] = "no-store"
    resultado = obtener_traduccion_publica(slug, idioma)
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 404),
            detail=resultado.get("mensaje", "Traducción no disponible"),
        )
    return resultado
