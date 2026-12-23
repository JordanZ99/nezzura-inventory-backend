-- 104: Traducciones del catálogo público por tenant e idioma.
--
-- Cada fila guarda un JSON de texto con las traducciones del CONTENIDO del
-- negocio (títulos, categorías, productos, variaciones, hero) para un idioma.
-- El español no necesita fila: es el contenido base que ya devuelve
-- GET /public/catalogo/{slug}. Si una clave falta en el JSON, el frontend
-- muestra el texto original en español (fallback seguro).
--
-- El contenido se edita como texto/JSON y se actualiza sin redeploy; el
-- endpoint público GET /public/catalogo/{slug}/traduccion/{idioma} lo sirve.
-- Los textos fijos de la interfaz viven en los diccionarios del frontend.

CREATE TABLE IF NOT EXISTS catalogo_traducciones (
    id             SERIAL PRIMARY KEY,
    tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    idioma         TEXT NOT NULL,
    contenido      JSONB NOT NULL DEFAULT '{}'::jsonb,
    activo         BOOLEAN NOT NULL DEFAULT TRUE,
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, idioma)
);

CREATE INDEX IF NOT EXISTS idx_catalogo_traducciones_tenant
    ON catalogo_traducciones (tenant_id);
