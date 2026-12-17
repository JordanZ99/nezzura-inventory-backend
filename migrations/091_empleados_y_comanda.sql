-- ==============================================================================
-- 091: Empleados con PIN + comanda de cocina (Fase roles del modo restaurante).
--
-- ── Por qué existe ──
-- Hasta hoy el restaurante tenía UNA sola cuenta (la del dueño): no se podía
-- crear un login de mesero que solo comandeje, ni imprimir el ticket de cocina
-- sin que el cocinero toque el sistema. Esta migración habilita el escenario
-- que pidió el dueño:
--   * `empleados`: cuentas humanas del POS con PIN y rol ('mesero' | 'gerente').
--     El dueño crea a sus meseros desde el gestor; la tablet sigue autenticada
--     con el JWT del negocio y el empleado entra encima con su PIN (mismo
--     modelo que Square: device code + employee passcode).
--   * `mesa_items.enviado_en`: marca qué renglones YA se imprimieron en cocina,
--     para que "Enviar a cocina" solo mande lo nuevo (nunca se cocina dos veces
--     el mismo platillo) y se pueda reimprimir una comanda si el papel se pierde.
--   * `mesas.mesero_nombre`: snapshot de quién abrió la orden, para el ticket
--     de cocina y para la trazabilidad del gerente.
--
-- SEGURIDAD: el PIN se guarda hasheado (PBKDF2-SHA256 con sal aleatoria); la
-- tabla tiene RLS por tenant igual que el resto de tablas de negocio.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS empleados (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    nombre     TEXT NOT NULL,
    pin_hash   TEXT NOT NULL,
    -- 'mesero': solo comandas/mesas/cobro; 'gerente': además cancelaciones,
    -- turnos y gestión de empleados.
    rol        TEXT NOT NULL DEFAULT 'mesero' CHECK (rol IN ('mesero', 'gerente')),
    activo     BOOLEAN NOT NULL DEFAULT true,
    creado_en  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE empleados ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON empleados;
CREATE POLICY tenant_isolation ON empleados
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

-- Un mismo nombre no se repite dentro del negocio (sin distinguir mayúsculas).
-- Es un índice de expresión: el chequeo amable vive en database/empleados.py.
CREATE UNIQUE INDEX IF NOT EXISTS idx_empleados_tenant_nombre
    ON empleados (tenant_id, LOWER(nombre));
CREATE INDEX IF NOT EXISTS idx_empleados_tenant_activo
    ON empleados (tenant_id, activo);

-- Comanda de cocina: instante en que el renglón se mandó a imprimir.
-- NULL = pendiente de enviar; el botón "Enviar a cocina" solo toma los NULL.
ALTER TABLE mesa_items ADD COLUMN IF NOT EXISTS enviado_en TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_mesa_items_pendientes
    ON mesa_items (tenant_id, mesa_id)
    WHERE enviado_en IS NULL;

-- Quién abrió la orden (snapshot; se limpia al liberar la mesa).
ALTER TABLE mesas ADD COLUMN IF NOT EXISTS mesero_nombre TEXT;
