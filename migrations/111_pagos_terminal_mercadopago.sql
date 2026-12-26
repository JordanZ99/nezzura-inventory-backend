-- ==============================================================================
-- 111: Cobro en terminales integradas (Mercado Pago Point).
--
-- `terminales` deja de ser solo un catálogo de comisiones: opcionalmente se
-- vincula a una terminal física de un proveedor con API (por ahora Mercado Pago
-- Point; la columna queda abierta para Clip). Las credenciales del proveedor
-- se guardan CIFRADAS por tenant en `terminales_credenciales` (nunca viajan al
-- frontend ni se devuelven en los GET).
--
-- `pagos_terminal` es la máquina de estados del cobro físico. Guarda el
-- snapshot completo del carrito para poder registrar la venta aunque la
-- pantalla del mesero se cierre después de que la terminal apruebe:
--   enviando -> pendiente -> aprobado -> registrado
--   pendiente -> cancelando -> cancelado | aprobado (si el cliente pagó antes)
--   pendiente -> rechazado | expirado | revisar | error
-- La venta NO se registra hasta que el proveedor confirma el pago; el
-- `orden_id` único garantiza que un pago aprobado se registre una sola vez.
-- ==============================================================================

ALTER TABLE terminales ADD COLUMN IF NOT EXISTS proveedor TEXT;
ALTER TABLE terminales ADD COLUMN IF NOT EXISTS proveedor_terminal_id TEXT;
ALTER TABLE terminales ADD COLUMN IF NOT EXISTS predeterminada BOOLEAN NOT NULL DEFAULT false;

-- Una terminal física del proveedor solo puede vincularse a un registro del
-- mismo tenant (evita cobros cruzados entre negocios).
CREATE UNIQUE INDEX IF NOT EXISTS uq_terminales_proveedor_externo
    ON terminales (tenant_id, proveedor, proveedor_terminal_id)
    WHERE proveedor IS NOT NULL AND proveedor_terminal_id IS NOT NULL;

-- Una sola terminal integrada predeterminada por negocio.
CREATE UNIQUE INDEX IF NOT EXISTS uq_terminales_predeterminada
    ON terminales (tenant_id)
    WHERE predeterminada AND activo;

CREATE TABLE IF NOT EXISTS terminales_credenciales (
    tenant_id            UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    proveedor            TEXT NOT NULL,
    credencial_cifrada   TEXT NOT NULL,
    actualizado_en       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, proveedor)
);

ALTER TABLE terminales_credenciales ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON terminales_credenciales;
CREATE POLICY tenant_isolation ON terminales_credenciales
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

CREATE TABLE IF NOT EXISTS pagos_terminal (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id               UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    terminal_id             UUID REFERENCES terminales(id) ON DELETE SET NULL,
    mesa_id                 UUID REFERENCES mesas(id) ON DELETE SET NULL,
    proveedor               TEXT NOT NULL,
    proveedor_order_id      TEXT,
    external_reference      TEXT NOT NULL,
    idempotency_key         TEXT NOT NULL,
    monto                   NUMERIC(14,2) NOT NULL,
    estado                  TEXT NOT NULL DEFAULT 'enviando',
    estado_proveedor        TEXT,
    estado_detalle          TEXT,
    snapshot                JSONB NOT NULL,
    resultado               JSONB,
    orden_id                UUID REFERENCES ordenes(id) ON DELETE SET NULL,
    mensaje                 TEXT,
    creado_en               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actualizado_en          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE pagos_terminal ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON pagos_terminal;
CREATE POLICY tenant_isolation ON pagos_terminal
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

CREATE UNIQUE INDEX IF NOT EXISTS uq_pagos_terminal_external_ref
    ON pagos_terminal (tenant_id, external_reference);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pagos_terminal_idempotencia
    ON pagos_terminal (tenant_id, idempotency_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pagos_terminal_orden
    ON pagos_terminal (orden_id)
    WHERE orden_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pagos_terminal_tenant_estado
    ON pagos_terminal (tenant_id, estado, creado_en DESC);
CREATE INDEX IF NOT EXISTS idx_pagos_terminal_proveedor_order
    ON pagos_terminal (proveedor, proveedor_order_id)
    WHERE proveedor_order_id IS NOT NULL;
-- Solo un cobro en vuelo por mesa: evita mandar dos montos a la terminal por
-- la misma cuenta mientras el mesero espera el primero.
CREATE UNIQUE INDEX IF NOT EXISTS uq_pagos_terminal_mesa_en_vuelo
    ON pagos_terminal (tenant_id, mesa_id)
    WHERE mesa_id IS NOT NULL
      AND estado IN ('enviando', 'pendiente', 'aprobado', 'cancelando', 'revisar');
