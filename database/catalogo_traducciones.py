# ==============================================================================
# backend/database/catalogo_traducciones.py
# Traducciones del catálogo público (migración 104): lectura pública por slug
# e idioma y upsert interno para importar archivos JSON alojados en el repo.
#
# El tenant_id nunca viaja al cliente público: el endpoint resuelve slug →
# tenant internamente, igual que obtener_catalogo_publico.
# ==============================================================================

from psycopg2.extras import Json

from database.conexion import execute, query
from database.catalogo_slugs import resolver_slug_publico

# Idiomas cuya interfaz ya existe en el frontend (los diccionarios fijos).
# El español es la base y no se sirve desde esta tabla.
IDIOMAS_INTERFAZ = ("en", "fr", "pt")
NOMBRES_IDIOMAS = {
    "en": "English",
    "fr": "Français",
    "pt": "Português",
}


def obtener_idiomas_publicos(tenant_id: str) -> list[dict]:
    """Idiomas activos del catálogo (solo los que la interfaz sabe mostrar)."""
    filas = query(
        "SELECT idioma FROM catalogo_traducciones "
        "WHERE tenant_id = %s AND activo = TRUE AND idioma = ANY(%s) "
        "ORDER BY idioma ASC",
        (tenant_id, list(IDIOMAS_INTERFAZ)),
    )
    return [
        {"codigo": fila["idioma"], "nombre": NOMBRES_IDIOMAS.get(fila["idioma"], fila["idioma"])}
        for fila in filas
    ]


def obtener_traduccion_publica(slug: str, idioma: str) -> dict:
    """Traducción (JSON) de un catálogo público activo por slug e idioma.

    Devuelve {"ok": False, "status": 404, "mensaje"} si el catálogo no existe,
    no está activo, el idioma no está soportado o la traducción no está activa.
    """
    idioma = (idioma or "").strip().lower()
    if idioma not in IDIOMAS_INTERFAZ:
        return {"ok": False, "status": 404, "mensaje": "Idioma no disponible"}

    resuelto = resolver_slug_publico(slug)
    if not resuelto:
        return {"ok": False, "status": 404, "mensaje": "Traducción no disponible"}
    filas = query(
        "SELECT ct.contenido, ct.actualizado_en "
        "FROM catalogo_traducciones ct "
        "JOIN catalogo_config cc ON cc.tenant_id = ct.tenant_id "
        "WHERE ct.tenant_id = %s AND cc.activo = TRUE "
        "  AND ct.idioma = %s AND ct.activo = TRUE "
        "LIMIT 1",
        (resuelto["tenant_id"], idioma),
    )
    if not filas:
        return {"ok": False, "status": 404, "mensaje": "Traducción no disponible"}

    fila = filas[0]
    contenido = fila.get("contenido")
    if isinstance(contenido, str):
        # Por si una carga manual antigua guardó texto en vez de jsonb.
        import json
        try:
            contenido = json.loads(contenido)
        except Exception:
            contenido = {}
    return {
        "idioma": idioma,
        "contenido": contenido or {},
        "actualizado_en": fila.get("actualizado_en").isoformat() if fila.get("actualizado_en") else None,
    }


def guardar_traduccion(tenant_id: str, idioma: str, contenido: dict) -> None:
    """Upsert de la traducción (usado por scripts/importar_traduccion.py)."""
    idioma = (idioma or "").strip().lower()
    if idioma not in NOMBRES_IDIOMAS:
        raise ValueError(f"Idioma no reconocido: {idioma!r}")
    if not isinstance(contenido, dict):
        raise ValueError("El contenido de la traducción debe ser un objeto JSON")
    execute(
        "INSERT INTO catalogo_traducciones (tenant_id, idioma, contenido, activo, actualizado_en) "
        "VALUES (%s, %s, %s, TRUE, NOW()) "
        "ON CONFLICT (tenant_id, idioma) DO UPDATE "
        "SET contenido = EXCLUDED.contenido, activo = TRUE, actualizado_en = NOW()",
        (tenant_id, idioma, Json(contenido)),
    )
