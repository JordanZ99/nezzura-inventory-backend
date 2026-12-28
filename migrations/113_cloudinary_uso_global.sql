-- ==============================================================================
-- 113: Snapshot del uso global de la cuenta de Cloudinary.
--
-- Cloudinary Admin API (/usage) es ACCOUNT-LEVEL: reporta el consumo de TODA
-- la cuenta (almacenamiento, tráfico/bandwidth, transformaciones y créditos),
-- no separado por negocio. Por eso NO se mezcla con la cuota por tenant
-- (tenant_storage + storage_eventos): esa cuota sigue siendo la fuente de
-- verdad de lo que cada negocio puede subir según su plan.
--
-- Esta tabla es una caché de una sola fila (id = 1) que alimenta el bloque
-- informativo "Uso global de Cloudinary" visible solo para el dueño/admin.
-- La refresca el cron nocturno (scripts/reconciliar_storage.py) o el propio
-- endpoint GET /almacenamiento/cloudinary cuando el snapshot está vencido.
-- Cloudinary actualiza el usage una vez al día, así que el dato puede tener
-- retraso respecto al consumo real: la UI lo deja claro.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS cloudinary_uso (
    id                      SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    plan                    TEXT,
    storage_bytes           BIGINT       NOT NULL DEFAULT 0,
    bandwidth_bytes         BIGINT       NOT NULL DEFAULT 0,
    transformations         BIGINT       NOT NULL DEFAULT 0,
    objects                 BIGINT       NOT NULL DEFAULT 0,
    resources               INTEGER      NOT NULL DEFAULT 0,
    derived_resources       INTEGER      NOT NULL DEFAULT 0,
    requests                BIGINT       NOT NULL DEFAULT 0,
    impressions             BIGINT       NOT NULL DEFAULT 0,
    credits_usados          NUMERIC(12,2) NOT NULL DEFAULT 0,
    credits_limite          NUMERIC(12,2) NOT NULL DEFAULT 0,
    credits_porcentaje      NUMERIC(6,2)  NOT NULL DEFAULT 0,
    storage_credits         NUMERIC(12,2) NOT NULL DEFAULT 0,
    bandwidth_credits       NUMERIC(12,2) NOT NULL DEFAULT 0,
    transformations_credits NUMERIC(12,2) NOT NULL DEFAULT 0,
    -- Último corte diario informado por Cloudinary ("last_updated" del usage).
    ultimo_reporte          DATE,
    actualizado_en          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    detalle                 JSONB
);

-- Sin políticas: solo el backend (dueño de la tabla) lee/escribe. PostgREST no
-- expone el consumo global de la cuenta a los tenants.
ALTER TABLE cloudinary_uso ENABLE ROW LEVEL SECURITY;
