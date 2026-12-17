-- ==============================================================================
-- 093: Límites de tráfico uniformes (API autenticada, MCP y catálogo público)
--      + ráfaga por minuto por clave MCP.
--
-- ── Por qué existe ──
-- Los límites de tráfico dejan de depender del plan: todos los negocios tienen
-- el mismo tope razonable, medido en el servidor con contadores durables. El
-- catálogo público tiene su propio bucket para que un pico de visitantes/bots
-- nunca consuma ni bloquee el cupo del POS (API autenticada) ni del agente
-- (MCP). El MCP conserva sus cuotas diarias por clave (067/089) y suma una
-- ráfaga por minuto por clave + el bucket agregado del tenant.
--
--   * trafico_minuto: contador atómico por tenant/bucket/ventana de minuto
--     (UPSERT con WHERE conteo < límite).
--   * trafico_dia: contador atómico por tenant/bucket/día UTC.
--   * mcp_api_keys: columnas de ráfaga por minuto por clave y su override.
--
-- SEGURIDAD: RLS por tenant en ambas tablas de tráfico. El backend escribe
-- como dueño de las tablas; PostgREST no necesita tocar estos contadores.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS trafico_minuto (
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    bucket    TEXT NOT NULL,
    ventana   TIMESTAMPTZ NOT NULL,
    conteo    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, bucket, ventana)
);

CREATE TABLE IF NOT EXISTS trafico_dia (
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    bucket    TEXT NOT NULL,
    dia       DATE NOT NULL,
    conteo    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, bucket, dia)
);

ALTER TABLE trafico_minuto ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON trafico_minuto;
CREATE POLICY tenant_isolation ON trafico_minuto
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

ALTER TABLE trafico_dia ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON trafico_dia;
CREATE POLICY tenant_isolation ON trafico_dia
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

-- Purga de ventanas viejas (el backend borra oportunistamente).
CREATE INDEX IF NOT EXISTS idx_trafico_minuto_ventana ON trafico_minuto (ventana);
CREATE INDEX IF NOT EXISTS idx_trafico_dia_dia ON trafico_dia (dia);

-- Ráfaga por minuto de las claves MCP (por clave, bucket separado del diario).
ALTER TABLE mcp_api_keys
    ADD COLUMN IF NOT EXISTS llamadas_minuto INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS minuto_uso TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS limite_llamadas_minuto INTEGER;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'mcp_limite_llamadas_minuto_check'
    ) THEN
        ALTER TABLE mcp_api_keys
            ADD CONSTRAINT mcp_limite_llamadas_minuto_check
            CHECK (limite_llamadas_minuto IS NULL OR limite_llamadas_minuto > 0);
    END IF;
END $$;
