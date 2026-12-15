-- ==============================================================================
-- 089: P0 agente-gerente (conector MCP como API principal).
--
-- 1. Recibo reintentable de confirmaciones: el borrador se marca consumido en
--    vez de borrarse y guarda el resultado (ID creado + estado final). El
--    token sigue viviendo 15 min como borrador; el recibo vive 24 h para que
--    un reintento de la misma confirmación devuelva el MISMO resultado sin
--    duplicar la escritura (el borrador es la clave de idempotencia).
-- 2. Cuota de correcciones separada de la cuota de escrituras: una anulación
--    o corrección no debe consumir el cupo para operar (y viceversa).
-- 3. Auditoría con actor y motivo: registro_actividad suma clave_id (qué
--    agente) y motivo; se amplía el CHECK de acciones con 'anular'/'deshacer'.
-- 4. Soft delete de gastos: eliminado_en / eliminado_motivo. Las consultas
--    de negocio deben ignorar los gastos con eliminado_en NOT NULL.
-- 5. mcp_entradas: registro de las entradas de inventario hechas por MCP
--    para poder verlas y anularlas por ID (ver_entrada / anular_entrada).
-- ==============================================================================

-- ── 1. Borradores: recibo reintentable ───────────────────────────────────────
ALTER TABLE mcp_borradores
    ADD COLUMN IF NOT EXISTS consumido_en TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS resultado JSONB,
    ADD COLUMN IF NOT EXISTS deshecho_en TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_mcp_borradores_clave_consumido
    ON mcp_borradores (tenant_id, clave_id, consumido_en DESC);

-- ── 2. Cuota de correcciones por clave ──────────────────────────────────────
ALTER TABLE mcp_api_keys
    ADD COLUMN IF NOT EXISTS correcciones_hoy INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS dia_correcciones DATE;

-- ── 3. Auditoría: actor (clave) y motivo ────────────────────────────────────
ALTER TABLE registro_actividad
    ADD COLUMN IF NOT EXISTS clave_id INTEGER,
    ADD COLUMN IF NOT EXISTS motivo TEXT;

ALTER TABLE registro_actividad
    DROP CONSTRAINT IF EXISTS registro_actividad_accion_check;
ALTER TABLE registro_actividad
    ADD CONSTRAINT registro_actividad_accion_check
    CHECK (accion IN (
        'crear', 'editar', 'eliminar', 'abonar', 'quitar_abono',
        'generar', 'ajustar_puntos', 'anular', 'deshacer'));

CREATE INDEX IF NOT EXISTS idx_actividad_tenant_clave
    ON registro_actividad (tenant_id, clave_id, fecha DESC);

-- ── 4. Soft delete de gastos ────────────────────────────────────────────────
ALTER TABLE gastos
    ADD COLUMN IF NOT EXISTS eliminado_en TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS eliminado_motivo TEXT;

CREATE INDEX IF NOT EXISTS idx_gastos_tenant_no_eliminados
    ON gastos (tenant_id, fecha_negocio DESC)
    WHERE eliminado_en IS NULL;

-- ── 5. Entradas de inventario hechas por MCP ────────────────────────────────
CREATE TABLE IF NOT EXISTS mcp_entradas (
    id              UUID PRIMARY KEY,
    tenant_id       UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    clave_id        INTEGER,
    producto_id     INTEGER,
    producto        TEXT NOT NULL,
    variacion       TEXT,
    etiqueta        TEXT,
    cantidad        NUMERIC(14,3) NOT NULL,
    costo           NUMERIC(14,2) NOT NULL,
    precio_venta    NUMERIC(14,2) NOT NULL,
    id_lote         TEXT,
    borrador_token  TEXT,
    creada_en       TIMESTAMPTZ NOT NULL DEFAULT now(),
    anulada_en      TIMESTAMPTZ,
    motivo_anulacion TEXT
);

CREATE INDEX IF NOT EXISTS idx_mcp_entradas_tenant
    ON mcp_entradas (tenant_id, creada_en DESC);

ALTER TABLE mcp_entradas ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON mcp_entradas;
CREATE POLICY tenant_isolation ON mcp_entradas
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());
