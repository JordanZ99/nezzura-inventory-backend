# ==============================================================================
# backend/database/catalogo_slugs.py
# Slugs legibles del catálogo público (migración 112).
#
# Reglas:
#   - Catálogos existentes conservan su slug (UUID) sin tocarse.
#   - Un catalogo_config nuevo recibe un slug derivado de tenants.empresa
#     (santa-fe, tivy-gift-shop...). Si choca, se agrega -2, -3...
#   - El dueño puede cambiar su enlace a mano; el slug anterior queda en
#     catalogo_slugs_historicos y sigue resolviendo en los endpoints públicos.
#   - Un slug histórico de OTRO tenant no se puede reutilizar (evita que un
#     negocio nuevo "herede" links viejos ajenos).
# ==============================================================================

from __future__ import annotations

import re
import unicodedata

import psycopg2.extras
from psycopg2.errors import UniqueViolation

from database.conexion import get_conn, release_conn, query

MAX_SLUG = 60
MIN_SLUG = 3
# Rutas que no pueden usarse como slug porque ya existen bajo /catalogo/ o
# podrían confundirse con endpoints internos. "demo" es la ruta estática del
# catálogo público de demostración (/catalogo/demo).
SLUGS_RESERVADOS = {
    "demo", "api", "public", "catalogo", "admin", "www", "app",
    "login", "logout", "sitemap", "robots",
}
_PATRON_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def normalizar_slug(texto: str | None) -> str:
    """'Santa Fé' -> 'santa-fe'; '  Tivy Gift Shop!! ' -> 'tivy-gift-shop'."""
    crudo = str(texto or "").strip().lower()
    if not crudo:
        return ""
    # Quitar acentos/diacríticos (NFKD y descartar marcas combinantes)
    sin_acentos = "".join(
        c for c in unicodedata.normalize("NFKD", crudo)
        if not unicodedata.combining(c)
    )
    # Todo lo que no sea a-z/0-9 se vuelve guion; colapsar y recortar
    slug = re.sub(r"[^a-z0-9]+", "-", sin_acentos).strip("-")
    if len(slug) > MAX_SLUG:
        slug = slug[:MAX_SLUG].rstrip("-")
    return slug


def slug_desde_empresa(empresa: str | None) -> str:
    """Slug base para un catálogo nuevo; siempre devuelve algo válido."""
    base = normalizar_slug(empresa)
    if not base:
        base = "negocio"
    if len(base) < MIN_SLUG:
        base = f"negocio-{base}" if base else "negocio"
    return base[:MAX_SLUG].rstrip("-")


def validar_formato_slug(slug: str) -> str | None:
    """Devuelve el mensaje de error del formato o None si es válido."""
    if not slug:
        return "El enlace no puede estar vacío"
    if len(slug) < MIN_SLUG:
        return f"El enlace debe tener al menos {MIN_SLUG} caracteres"
    if len(slug) > MAX_SLUG:
        return f"El enlace no puede pasar de {MAX_SLUG} caracteres"
    if not _PATRON_SLUG.fullmatch(slug):
        return "Usa solo letras minúsculas, números y guiones (sin espacios ni símbolos)"
    if slug in SLUGS_RESERVADOS:
        return "Ese enlace está reservado por el sistema; prueba con otro"
    return None


def _slug_actual(tenant_id: str) -> str | None:
    filas = query(
        "SELECT slug FROM catalogo_config WHERE tenant_id = %s",
        (tenant_id,),
    )
    return filas[0]["slug"] if filas else None


def _ocupado_por_otro(tenant_id: str, slug: str) -> bool:
    """True si el slug es el actual o histórico de OTRO tenant, o está reservado."""
    if slug in SLUGS_RESERVADOS:
        return True
    actual = query(
        "SELECT 1 FROM catalogo_config WHERE slug = %s AND tenant_id <> %s LIMIT 1",
        (slug, tenant_id),
    )
    if actual:
        return True
    historico = query(
        "SELECT 1 FROM catalogo_slugs_historicos "
        "WHERE slug = %s AND tenant_id <> %s LIMIT 1",
        (slug, tenant_id),
    )
    return bool(historico)


def _sugerir_slug(base: str, tenant_id: str) -> str:
    """Primer sufijo disponible: santa-fe -> santa-fe-2, santa-fe-3..."""
    for n in range(2, 100):
        sufijo = f"-{n}"
        candidato = f"{base[:MAX_SLUG - len(sufijo)].rstrip('-')}{sufijo}"
        if not _ocupado_por_otro(tenant_id, candidato):
            return candidato
    # Fallback rarísimo: sufijo con timestamp corto (no se espera agotar 98)
    import time
    sufijo = f"-{int(time.time()) % 100000}"
    return f"{base[:MAX_SLUG - len(sufijo)].rstrip('-')}{sufijo}"


def consultar_disponibilidad_slug(tenant_id: str, texto: str) -> dict:
    """Para el editor de enlaces: normaliza, valida y sugiere si está ocupado."""
    normalizado = normalizar_slug(texto)
    error = validar_formato_slug(normalizado)
    if error:
        return {
            "disponible": False,
            "slug_normalizado": normalizado,
            "sugerencia": None,
            "mensaje": error,
        }
    actual = _slug_actual(tenant_id)
    if normalizado == actual:
        return {
            "disponible": True,
            "slug_normalizado": normalizado,
            "mismo": True,
            "sugerencia": None,
            "mensaje": "Este ya es tu enlace actual",
        }
    if _ocupado_por_otro(tenant_id, normalizado):
        return {
            "disponible": False,
            "slug_normalizado": normalizado,
            "sugerencia": _sugerir_slug(normalizado, tenant_id),
            "mensaje": "Ese enlace ya está en uso. Prueba con otra opción.",
        }
    return {
        "disponible": True,
        "slug_normalizado": normalizado,
        "mismo": False,
        "sugerencia": None,
        "mensaje": "Disponible",
    }


def generar_slug_inicial(tenant_id: str) -> str:
    """Slug para un catalogo_config que se crea por primera vez.

    Si la empresa deriva a un slug reservado, se trata como ocupado y se
    agrega sufijo. No inserta nada: lo usa _asegurar_config con reintento.
    """
    filas = query("SELECT empresa FROM tenants WHERE id = %s", (tenant_id,))
    empresa = filas[0]["empresa"] if filas else None
    base = slug_desde_empresa(empresa)
    if _ocupado_por_otro(tenant_id, base):
        return _sugerir_slug(base, tenant_id)
    return base


def cambiar_slug(tenant_id: str, texto: str) -> dict:
    """Cambia el slug actual y guarda el anterior en el historial."""
    normalizado = normalizar_slug(texto)
    error = validar_formato_slug(normalizado)
    if error:
        return {"ok": False, "status": 422, "mensaje": error}

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT slug FROM catalogo_config WHERE tenant_id = %s FOR UPDATE",
                (tenant_id,),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return {"ok": False, "status": 404, "mensaje": "Configuración del catálogo no encontrada"}
            actual = fila["slug"]
            if actual == normalizado:
                conn.commit()
                return {"ok": True, "slug": normalizado, "sin_cambio": True,
                        "mensaje": "El enlace no cambió"}

            cur.execute(
                "SELECT 1 FROM catalogo_config WHERE slug = %s AND tenant_id <> %s LIMIT 1",
                (normalizado, tenant_id),
            )
            ocupado = cur.fetchone() is not None
            if not ocupado:
                cur.execute(
                    "SELECT 1 FROM catalogo_slugs_historicos "
                    "WHERE slug = %s AND tenant_id <> %s LIMIT 1",
                    (normalizado, tenant_id),
                )
                ocupado = cur.fetchone() is not None
            if ocupado:
                conn.rollback()
                return {
                    "ok": False, "status": 409,
                    "mensaje": "Ese enlace acaba de ocuparse. Prueba con otra opción.",
                    "sugerencia": _sugerir_slug(normalizado, tenant_id),
                }

            # El slug anterior queda como alias permanente de este tenant.
            cur.execute(
                "INSERT INTO catalogo_slugs_historicos (slug, tenant_id) "
                "VALUES (%s, %s) "
                "ON CONFLICT (slug) DO UPDATE SET tenant_id = EXCLUDED.tenant_id, "
                "creado_en = NOW()",
                (actual, tenant_id),
            )
            # Si el tenant recupera un slug suyo que estaba en historial, ya no
            # hace falta como alias (vuelve a ser el actual).
            cur.execute(
                "DELETE FROM catalogo_slugs_historicos WHERE slug = %s AND tenant_id = %s",
                (normalizado, tenant_id),
            )
            cur.execute(
                "UPDATE catalogo_config SET slug = %s, updated_at = now() WHERE tenant_id = %s",
                (normalizado, tenant_id),
            )
        conn.commit()
        return {"ok": True, "slug": normalizado, "mensaje": "Enlace del catálogo actualizado"}
    except UniqueViolation:
        conn.rollback()
        return {
            "ok": False, "status": 409,
            "mensaje": "Ese enlace acaba de ocuparse. Prueba con otra opción.",
            "sugerencia": _sugerir_slug(normalizado, tenant_id),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


def resolver_slug_publico(slug: str) -> dict | None:
    """Resuelve un slug actual o histórico al tenant dueño.

    Devuelve {"tenant_id", "slug_actual", "historico"} o None si no existe.
    """
    valor = str(slug or "").strip()
    if not valor:
        return None
    candidatos = [valor]
    normalizado = normalizar_slug(valor)
    if normalizado and normalizado != valor:
        candidatos.append(normalizado)

    for candidato in candidatos:
        filas = query(
            "SELECT tenant_id, slug FROM catalogo_config WHERE slug = %s LIMIT 1",
            (candidato,),
        )
        if filas:
            return {
                "tenant_id": str(filas[0]["tenant_id"]),
                "slug_actual": filas[0]["slug"],
                "historico": False,
            }

    for candidato in candidatos:
        filas = query(
            "SELECT h.tenant_id, cc.slug AS slug_actual "
            "FROM catalogo_slugs_historicos h "
            "JOIN catalogo_config cc ON cc.tenant_id = h.tenant_id "
            "WHERE h.slug = %s LIMIT 1",
            (candidato,),
        )
        if filas:
            return {
                "tenant_id": str(filas[0]["tenant_id"]),
                "slug_actual": filas[0]["slug_actual"],
                "historico": True,
            }
    return None
