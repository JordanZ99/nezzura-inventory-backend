-- ==============================================================================
-- 112: Slugs legibles e historial de enlaces del catálogo público.
--
-- Los catálogos existentes conservan su slug actual (UUID); a partir de ahora
-- un catálogo nuevo recibe un slug derivado de tenants.empresa. El dueño puede
-- cambiar su enlace manualmente desde "Publicar y compartir"; cada slug
-- anterior se guarda aquí para que los QR impresos y links ya compartidos
-- sigan resolviendo al mismo catálogo.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS catalogo_slugs_historicos (
    slug        TEXT PRIMARY KEY,
    tenant_id   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    creado_en   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE catalogo_slugs_historicos ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON catalogo_slugs_historicos;
CREATE POLICY tenant_isolation ON catalogo_slugs_historicos
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

CREATE INDEX IF NOT EXISTS idx_catalogo_slugs_historicos_tenant
    ON catalogo_slugs_historicos (tenant_id, creado_en DESC);
