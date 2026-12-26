-- ==============================================================================
-- 108: Límite de intentos por IP para endpoints públicos de auth de empleados.
--
-- ── Por qué existe ──
-- /auth/empleado/* son públicos (passkey/QR). La criptografía impide falsificar
-- una passkey, pero sin límite un bot podría insertar desafíos o martillar la
-- BD. Contador atómico por hash de IP y minuto UTC, con ventana de 60 s.
--
-- Se guarda SHA-256 de la IP (nunca la IP en claro). RLS deny-all y sin grants
-- a anon/authenticated: solo el backend toca esta tabla. El backend limpia
-- ventanas viejas de forma oportunista.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS auth_rate_minuto (
    clave   TEXT NOT NULL,
    ventana TIMESTAMPTZ NOT NULL,
    conteo  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (clave, ventana)
);

CREATE INDEX IF NOT EXISTS idx_auth_rate_minuto_ventana ON auth_rate_minuto (ventana);

ALTER TABLE auth_rate_minuto ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE auth_rate_minuto FROM anon, authenticated;
