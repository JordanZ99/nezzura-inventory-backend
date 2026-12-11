-- ==============================================================================
-- 086_drop_posts_automaticos.sql
-- Elimina "Posts Automáticos": el generador de tarjetas de producto para redes.
--
-- ¿Por qué? Muse (con un LLM capaz de editar y producir imágenes) ya cubre esa
-- necesidad, y la única ruta que consumía estos datos (`/posts/[producto]`)
-- era un Route Handler con `next/og` que hacía `fetch()` de URLs controladas
-- por el usuario (foto y logo) → superficie de SSRF. Se retira la función
-- completa en vez de arreglar la ruta: menos superficie y menos deuda.
--
-- Qué se elimina:
--   1. post_config  → tabla con los defaults de tarjeta por negocio (mig. 026).
--   2. productos.post_override → JSONB con el override por producto (mig. 027).
--
-- Idempotente: el arnés e2e (tests/e2e/mcp_harness.sql) no marca estas
-- migraciones, así que este archivo debe poder correr sobre una base que ya
-- las aplicó y sobre una que nunca las tuvo.
-- ==============================================================================

-- 1. Defaults de tarjetas de post del negocio (tenant_id es la PK, sin FKs
--    entrantes: nada más apunta a esta tabla).
DROP TABLE IF EXISTS post_config;

-- 2. Override por producto (columna JSONB, nullable; ningún índice ni vista
--    dependía de ella).
ALTER TABLE productos DROP COLUMN IF EXISTS post_override;
