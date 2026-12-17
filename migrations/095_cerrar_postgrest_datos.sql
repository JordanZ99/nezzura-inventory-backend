-- ==============================================================================
-- 095: Cerrar PostgREST para las tablas de negocio (fase 4, nivel 2).
--
-- ── Por qué existe ──
-- El frontend ya no consulta `tenants` directo con supabase.from(...): la
-- marca/logo/contacto/config viajan por FastAPI (/inventario/me). Mientras el
-- rol authenticated conservara DML sobre las tablas de public, cualquier
-- empleado con acceso a la tablet podía copiar el JWT del dueño (que vive en
-- localStorage de Supabase) y leer/escribir todo el negocio por PostgREST,
-- saltándose la autorización por rol del backend.
--
-- El backend conecta como dueño de las tablas (postgres) e ignora estos
-- revokes. Supabase Auth sigue funcionando: usa su propio esquema `auth`.
-- El catálogo público lo sirve FastAPI (/public/catalogo/{slug}).
-- ==============================================================================

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM anon, authenticated;

ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE ALL ON TABLES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated;
