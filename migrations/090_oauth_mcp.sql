-- ==============================================================================
-- 090: OAuth 2.1 para el servidor MCP (ChatGPT, Claude y otros clientes
-- remotos que no aceptan una API key estática).
--
-- Flujo:
--   cliente MCP → descubre /.well-known/oauth-protected-resource y
--   /.well-known/oauth-authorization-server → se registra (DCR /oauth/register)
--   → autoriza en el navegador del dueño (login Supabase + pantalla de
--   consentimiento) → canjea code + PKCE en /oauth/token → usa
--   Authorization: Bearer <access_token> en /mcp.
--
-- Tokens opacos (no JWT) guardados como hash SHA-256: el middleware los
-- resuelve contra esta tabla, así se revocan al instante y no hacen falta
-- llaves de firma. Cada conexión OAuth crea una fila sintética en
-- mcp_api_keys (roles/cuotas/auditoría/borradores existentes funcionan igual
-- que con las claves API normales).
-- ==============================================================================

CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id                  TEXT PRIMARY KEY,
    client_secret_hash         TEXT,
    client_name                TEXT NOT NULL DEFAULT 'Cliente MCP',
    redirect_uris              JSONB NOT NULL DEFAULT '[]'::jsonb,
    grant_types                JSONB NOT NULL DEFAULT '["authorization_code","refresh_token"]'::jsonb,
    response_types             JSONB NOT NULL DEFAULT '["code"]'::jsonb,
    token_endpoint_auth_method TEXT NOT NULL DEFAULT 'none',
    scope                      TEXT,
    creado_en                  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS oauth_authorization_codes (
    code_hash             TEXT PRIMARY KEY,
    client_id             TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    tenant_id             UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    clave_id              INTEGER NOT NULL REFERENCES mcp_api_keys(id) ON DELETE CASCADE,
    redirect_uri          TEXT NOT NULL,
    scope                 TEXT NOT NULL DEFAULT 'mcp',
    code_challenge        TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL DEFAULT 'S256',
    resource              TEXT,
    expires_at            TIMESTAMPTZ NOT NULL,
    used_at               TIMESTAMPTZ,
    creado_en             TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_oauth_codes_expira ON oauth_authorization_codes (expires_at);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    id                 SERIAL PRIMARY KEY,
    access_token_hash  TEXT NOT NULL UNIQUE,
    refresh_token_hash TEXT UNIQUE,
    client_id          TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    tenant_id          UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    clave_id           INTEGER NOT NULL REFERENCES mcp_api_keys(id) ON DELETE CASCADE,
    scope              TEXT NOT NULL DEFAULT 'mcp',
    access_expires_at  TIMESTAMPTZ NOT NULL,
    refresh_expires_at TIMESTAMPTZ,
    revocado_en        TIMESTAMPTZ,
    ultimo_uso_en      TIMESTAMPTZ,
    creado_en          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_oauth_tokens_tenant ON oauth_tokens (tenant_id, creado_en DESC);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_clave ON oauth_tokens (clave_id);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_access ON oauth_tokens (access_token_hash);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_refresh ON oauth_tokens (refresh_token_hash);

ALTER TABLE oauth_clients ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON oauth_clients;
CREATE POLICY tenant_isolation ON oauth_clients
    FOR ALL
    USING (auth.uid() IS NOT NULL)
    WITH CHECK (auth.uid() IS NOT NULL);

ALTER TABLE oauth_authorization_codes ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON oauth_authorization_codes;
CREATE POLICY tenant_isolation ON oauth_authorization_codes
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

ALTER TABLE oauth_tokens ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON oauth_tokens;
CREATE POLICY tenant_isolation ON oauth_tokens
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());
