-- ==============================================================================
-- 107: Nuevo acceso de empleados con passkeys (WebAuthn), vinculación por QR,
--      sesiones deslizables y catálogo de roles/permisos.
--
-- ── Por qué existe ──
-- La migración 106 eliminó el modelo anterior (PIN + sesión del dueño en cada
-- teléfono). El nuevo modelo da identidad propia al empleado:
--   * Cada empleado vincula su teléfono con un QR de un solo uso y registra
--     una passkey (WebAuthn). El servidor solo guarda la clave pública.
--   * El login diario usa la passkey (Face ID / huella / desbloqueo) sin PIN
--     ni contraseña; el backend emite una sesión opaca de 30 días deslizantes
--     en cookie HttpOnly (nunca viaja al teléfono la cuenta del dueño).
--   * Los roles/permisos se restauran como catálogo por tenant; el backend
--     evalúa los permisos del rol en cada petición.
--
-- ── Seguridad ──
--   * `empleado_credenciales`, `empleado_invitaciones`, `desafios_empleado` y
--     `sesiones_empleado` tienen RLS deny-all y sin grants a anon/authenticated:
--     solo el backend (dueño de las tablas) las lee/escribe.
--   * Los tokens de invitación y sesión se guardan solo como SHA-256.
--   * `credential_id`/`public_key` son BYTEA; nunca se exponen al frontend.
-- ==============================================================================

-- ── Roles configurables por tenant (mismo contrato que la migración 092) ──
CREATE TABLE IF NOT EXISTS roles_tenant (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    clave          TEXT NOT NULL,
    nombre         TEXT NOT NULL,
    descripcion    TEXT NOT NULL DEFAULT '',
    permisos       JSONB NOT NULL DEFAULT '{}'::jsonb,
    interfaz       JSONB NOT NULL DEFAULT '[]'::jsonb,
    inicio         TEXT NOT NULL DEFAULT '/',
    es_sistema     BOOLEAN NOT NULL DEFAULT false,
    es_propietario BOOLEAN NOT NULL DEFAULT false,
    creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT roles_tenant_clave_check CHECK (clave ~ '^[a-z0-9][a-z0-9_-]{1,39}$')
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_roles_tenant_tenant_clave
    ON roles_tenant (tenant_id, clave);
CREATE UNIQUE INDEX IF NOT EXISTS idx_roles_tenant_propietario
    ON roles_tenant (tenant_id) WHERE es_propietario;
CREATE INDEX IF NOT EXISTS idx_roles_tenant_tenant
    ON roles_tenant (tenant_id, es_propietario DESC, creado_en ASC);

ALTER TABLE roles_tenant ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON roles_tenant;
CREATE POLICY tenant_isolation ON roles_tenant
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

-- ── Empleados (sin PIN; vinculados a un rol) ──
CREATE TABLE IF NOT EXISTS empleados (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    nombre        TEXT NOT NULL,
    rol_id        UUID REFERENCES roles_tenant(id) ON DELETE SET NULL,
    activo        BOOLEAN NOT NULL DEFAULT true,
    creado_en     TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_empleados_tenant_nombre
    ON empleados (tenant_id, LOWER(nombre));
CREATE INDEX IF NOT EXISTS idx_empleados_tenant_activo
    ON empleados (tenant_id, activo);
CREATE INDEX IF NOT EXISTS idx_empleados_tenant_rol
    ON empleados (tenant_id, rol_id);

ALTER TABLE empleados ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON empleados;
CREATE POLICY tenant_isolation ON empleados
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

-- ── Credenciales passkey (una por teléfono/dispositivo vinculado) ──
CREATE TABLE IF NOT EXISTS empleado_credenciales (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id        UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    empleado_id      UUID NOT NULL REFERENCES empleados(id) ON DELETE CASCADE,
    credential_id    BYTEA NOT NULL UNIQUE,
    public_key       BYTEA NOT NULL,
    sign_count       BIGINT NOT NULL DEFAULT 0,
    transports       JSONB NOT NULL DEFAULT '[]'::jsonb,
    aaguid           TEXT,
    device_type      TEXT,
    backed_up        BOOLEAN NOT NULL DEFAULT false,
    nombre           TEXT NOT NULL DEFAULT 'Teléfono',
    creado_en        TIMESTAMPTZ NOT NULL DEFAULT now(),
    ultimo_uso_en    TIMESTAMPTZ,
    revocado_en      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_empleado_credenciales_empleado
    ON empleado_credenciales (tenant_id, empleado_id, revocado_en);

-- ── Invitaciones QR de un solo uso para vincular un teléfono ──
CREATE TABLE IF NOT EXISTS empleado_invitaciones (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    empleado_id UUID NOT NULL REFERENCES empleados(id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    expira_en   TIMESTAMPTZ NOT NULL,
    usado_en    TIMESTAMPTZ,
    revocado_en TIMESTAMPTZ,
    creado_en   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_empleado_invitaciones_empleado
    ON empleado_invitaciones (tenant_id, empleado_id, revocado_en, usado_en);

-- ── Desafíos WebAuthn (registro y login; efímeros) ──
CREATE TABLE IF NOT EXISTS desafios_empleado (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    proposito     TEXT NOT NULL CHECK (proposito IN ('login', 'registro')),
    tenant_id     UUID REFERENCES tenants(id) ON DELETE CASCADE,
    empleado_id   UUID REFERENCES empleados(id) ON DELETE CASCADE,
    invitacion_id UUID REFERENCES empleado_invitaciones(id) ON DELETE CASCADE,
    challenge     TEXT NOT NULL,
    expira_en     TIMESTAMPTZ NOT NULL,
    usado_en      TIMESTAMPTZ,
    creado_en     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_desafios_empleado_expira
    ON desafios_empleado (expira_en);

-- ── Sesiones de empleado (token opaco; solo SHA-256 en BD) ──
CREATE TABLE IF NOT EXISTS sesiones_empleado (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    empleado_id    UUID NOT NULL REFERENCES empleados(id) ON DELETE CASCADE,
    credencial_id  UUID REFERENCES empleado_credenciales(id) ON DELETE CASCADE,
    token_hash     TEXT NOT NULL UNIQUE,
    creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expira_en      TIMESTAMPTZ NOT NULL,
    revocado_en    TIMESTAMPTZ,
    ultimo_uso_en  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_sesiones_empleado_empleado
    ON sesiones_empleado (empleado_id);
CREATE INDEX IF NOT EXISTS idx_sesiones_empleado_credencial
    ON sesiones_empleado (credencial_id);
CREATE INDEX IF NOT EXISTS idx_sesiones_empleado_tenant_expira
    ON sesiones_empleado (tenant_id, expira_en);

-- Tablas de autenticación: RLS deny-all (sin políticas) y sin grants a
-- PostgREST. El backend conecta como dueño de las tablas.
ALTER TABLE empleado_credenciales ENABLE ROW LEVEL SECURITY;
ALTER TABLE empleado_invitaciones ENABLE ROW LEVEL SECURITY;
ALTER TABLE desafios_empleado ENABLE ROW LEVEL SECURITY;
ALTER TABLE sesiones_empleado ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE empleado_credenciales FROM anon, authenticated;
REVOKE ALL ON TABLE empleado_invitaciones FROM anon, authenticated;
REVOKE ALL ON TABLE desafios_empleado FROM anon, authenticated;
REVOKE ALL ON TABLE sesiones_empleado FROM anon, authenticated;
REVOKE ALL ON TABLE roles_tenant FROM anon, authenticated;
REVOKE ALL ON TABLE empleados FROM anon, authenticated;
