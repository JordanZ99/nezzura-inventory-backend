-- ==============================================================================
-- 085_mcp_importaciones.sql — Bandeja de importación de inventario del MCP.
--
-- El agente IA (Muse) recibe listas grandes (Excel, dictado, varios tramos) y
-- NO puede llevarlas en su contexto: alucina, las pierde entre mensajes y el
-- transporte MCP es stateless. La lista vive AQUÍ, por tenant, con vida de 48
-- horas, y el agente solo maneja el importacion_id.
--
-- Ciclo:
--   abrir_importacion      → reutiliza la sesión abierta del tenant o crea una.
--   agregar_renglones      → tandas de 1-50 filas; upsert por nombre
--                            normalizado (repetir una tanda ACTUALIZA, no
--                            duplica).
--   ver_importacion        → preview acumulado: listos, dudas, errores.
--   confirmar_importacion  → aplica SOLO lo guardado (nunca lo que reenvía el
--                            agente) y deja reporte por fila.
--   descartar_importacion  → marca la sesión como descartada (la purga el TTL)
--                            sin tocar el inventario.
--
-- Por qué una tabla y no un JSONB en mcp_borradores:
--   - estado por renglón (listo / duda / error / aplicado) sin
--     leer-modificar-escribir,
--   - índice único (importacion_id, nombre_norm) para idempotencia real,
--   - la sesión se comparte entre claves/personas del MISMO tenant (varios
--     tramos) sin pelearse por un blob.
--
-- estados de la sesión:
--   abierta     → se pueden seguir agregando/corrigiendo renglones.
--   aplicando   → un confirm está en curso (lock lógico; si el proceso muere,
--                 se libera solo a los 10 minutos).
--   confirmada  → todo lo aplicable quedó aplicado.
--   descartada  → el dueño la tiró (no toca inventario).
--
-- estados del renglón:
--   listo    → validado y con todos los datos para aplicarse.
--   duda     → el backend necesita que el agente pregunte algo (ej. un
--              producto existente con acción 'auto': ¿conteo o restock?).
--   error    → dato inválido; el agente corrige SOLO esa fila.
--   aplicado → ya se aplicó; no se vuelve a tocar ni se duplica al reintentar.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS mcp_importaciones (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    clave_id       INTEGER,
    estado         TEXT NOT NULL DEFAULT 'abierta'
                   CHECK (estado IN ('abierta', 'aplicando', 'confirmada', 'descartada')),
    nota           TEXT NOT NULL DEFAULT '',
    resumen        JSONB,
    conteo_id      UUID,
    creada_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizada_en TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmada_en  TIMESTAMPTZ,
    expira_en      TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '48 hours')
);

CREATE TABLE IF NOT EXISTS mcp_importacion_renglones (
    id                  SERIAL PRIMARY KEY,
    importacion_id      UUID NOT NULL REFERENCES mcp_importaciones(id) ON DELETE CASCADE,
    tenant_id           UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    nombre              TEXT NOT NULL,
    nombre_norm         TEXT NOT NULL,
    tipo                TEXT NOT NULL DEFAULT 'stock'
                        CHECK (tipo IN ('stock', 'compuesto')),
    accion              TEXT NOT NULL DEFAULT 'auto'
                        CHECK (accion IN ('auto', 'crear', 'restock', 'contar')),
    estado              TEXT NOT NULL DEFAULT 'listo'
                        CHECK (estado IN ('listo', 'duda', 'error', 'aplicado')),
    cantidad            NUMERIC(14,3),
    costo               NUMERIC(14,2),
    precio_venta        NUMERIC(14,2),
    categoria           JSONB,
    descripcion         TEXT NOT NULL DEFAULT '',
    unidad              TEXT NOT NULL DEFAULT '',
    visible_en_catalogo BOOLEAN,
    variacion           TEXT NOT NULL DEFAULT '',
    etiqueta            TEXT NOT NULL DEFAULT '',
    recetas             JSONB,
    producto_id         INTEGER,
    pregunta            TEXT,
    error               TEXT,
    resultado           JSONB,
    creada_en           TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizada_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (importacion_id, nombre_norm)
);

CREATE INDEX IF NOT EXISTS idx_mcp_importaciones_tenant
    ON mcp_importaciones (tenant_id, estado, creada_en DESC);
CREATE INDEX IF NOT EXISTS idx_mcp_importaciones_expira
    ON mcp_importaciones (expira_en);
CREATE INDEX IF NOT EXISTS idx_mcp_import_renglones_importacion
    ON mcp_importacion_renglones (importacion_id, estado);

ALTER TABLE mcp_importaciones ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON mcp_importaciones;
CREATE POLICY tenant_isolation ON mcp_importaciones
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

ALTER TABLE mcp_importacion_renglones ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON mcp_importacion_renglones;
CREATE POLICY tenant_isolation ON mcp_importacion_renglones
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());
