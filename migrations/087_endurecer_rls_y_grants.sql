-- ==============================================================================
-- 087_endurecer_rls_y_grants.sql
-- Cierra dos huecos del API público de Supabase (PostgREST) sin tocar el
-- backend, que conecta como dueño de las tablas (postgres) y por tanto
-- sigue ignorando RLS:
--
--   1. schema_migrations estaba con RLS DESACTIVADO y grants completos a
--      anon/authenticated. Con la anon key (pública, va en el bundle) cualquiera
--      podía leer, insertar o BORRAR marcas de migración: borrarlas hace que el
--      próximo arranque re-ejecute todas las migraciones, e insertar el nombre
--      de una futura hace que se salte. Se activa RLS (deny-all: sin políticas)
--      y se revoca todo acceso a los roles de PostgREST.
--
--   2. anon conservaba DML completo en TODAS las tablas del esquema public. Hoy
--      las políticas (tenant_id = auth.uid(), NULL para anon) ya lo dejan sin
--      filas, pero es una barrera de más que no cuesta nada quitar: el catálogo
--      público lo sirve FastAPI (/public/catalogo/{slug}), no PostgREST, y la
--      sesión del gestor usa el rol authenticated.
--
-- No se usa FORCE ROW LEVEL SECURITY a propósito: el dueño de las tablas es
-- el mismo rol con el que corre el backend y las migraciones, y FORCE le
-- aplicaría las políticas (auth.uid() es NULL en conexión directa) y rompería
-- toda la API.
-- ==============================================================================

-- 1. schema_migrations: RLS activo (sin políticas = nadie salvo el dueño).
ALTER TABLE IF EXISTS schema_migrations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE schema_migrations FROM anon, authenticated;

-- 2. anon no necesita ninguna tabla/secuencia del esquema public.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon;

-- 3. authenticated conserva SELECT/INSERT/UPDATE/DELETE (lo que usa
--    PostgREST para el gestor), pero no TRUNCATE (no pasa por RLS),
--    REFERENCES ni TRIGGER.
REVOKE TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE TRUNCATE, REFERENCES, TRIGGER ON TABLES FROM authenticated;
