-- ==============================================================================
-- 094: Sesiones de empleado en el servidor (fase 4: autorización real) +
--      horas de sesión por negocio + lockout de PIN.
--
-- ── Por qué existe ──
-- Hasta la fase 3 la sesión del empleado era un JSON en localStorage: el JWT
-- del negocio seguía teniendo todos los permisos y un empleado podía llamar
-- la API a mano. Ahora el backend emite una credencial opaca al validar el PIN
-- y la exige en cada request cuando `tenants.modo_empleados = true`.
--
--   * sesiones_empleado: token opaco guardado SOLO como SHA-256; expira_en
--     fijo al crearse (horas configuradas por el negocio), revocable al salir,
--     desactivar/eliminar al empleado, cambiarle el PIN o su rol.
--   * tenants.empleado_sesion_horas: duración por negocio (1–24, default 12).
--     Cambiarla aplica a sesiones NUEVAS; las vigentes conservan su expira_en.
--   * empleados.pin_intentos / pin_bloqueado_hasta: fuerza bruta de PIN.
--     5 fallos → 1 min, 10 → 5 min, 15+ → 15 min. Un login correcto resetea.
--
-- SEGURIDAD: RLS deny-all en sesiones_empleado y sin grants a anon/authenticated
-- (solo el backend, dueño de las tablas, las toca). Las sesiones no deben ser
-- legibles por PostgREST ni con la anon key.
-- ==============================================================================

ALTER TABLE tenants
    ADD COLUMN IF NOT EXISTS empleado_sesion_horas SMALLINT NOT NULL DEFAULT 12;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'tenants_empleado_sesion_horas_check'
    ) THEN
        ALTER TABLE tenants
            ADD CONSTRAINT tenants_empleado_sesion_horas_check
            CHECK (empleado_sesion_horas BETWEEN 1 AND 24);
    END IF;
END $$;

ALTER TABLE empleados
    ADD COLUMN IF NOT EXISTS pin_intentos SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE empleados
    ADD COLUMN IF NOT EXISTS pin_bloqueado_hasta TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS sesiones_empleado (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    empleado_id    UUID NOT NULL REFERENCES empleados(id) ON DELETE CASCADE,
    token_hash     TEXT NOT NULL UNIQUE,
    creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expira_en      TIMESTAMPTZ NOT NULL,
    revocado_en    TIMESTAMPTZ,
    ultimo_uso_en  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_sesiones_empleado_empleado
    ON sesiones_empleado (empleado_id);
CREATE INDEX IF NOT EXISTS idx_sesiones_empleado_tenant_expira
    ON sesiones_empleado (tenant_id, expira_en);

ALTER TABLE sesiones_empleado ENABLE ROW LEVEL SECURITY;
-- Sin políticas = deny-all para PostgREST; el backend conecta como dueño.
REVOKE ALL ON TABLE sesiones_empleado FROM anon, authenticated;
