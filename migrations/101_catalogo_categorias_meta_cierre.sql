-- 101: Textos de categoría para el menú público y cierre del catálogo.
--
-- `categorias.titulo_publico` permite que en el menú la sección se llame como
-- en la carta impresa ("Para abrir apetito") sin renombrar la categoría
-- interna que usa el POS/inventario. `nota` es el texto de sección (ej. la
-- receta de la Abuela Aurora) que se muestra una sola vez bajo el título.
-- `catalogo_config.mensaje_cierre` es el texto grande al final del menú
-- (vacío = no se muestra).

ALTER TABLE categorias
    ADD COLUMN IF NOT EXISTS titulo_publico TEXT DEFAULT '';
ALTER TABLE categorias
    ADD COLUMN IF NOT EXISTS nota TEXT DEFAULT '';
ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS mensaje_cierre TEXT DEFAULT '';

-- La portada editorial ('portada') entra al CHECK de hero_estilo vigente
-- (migración 047: gradiente | imagen | hero).
ALTER TABLE catalogo_config
    DROP CONSTRAINT IF EXISTS catalogo_config_hero_estilo_check;
ALTER TABLE catalogo_config
    ADD CONSTRAINT catalogo_config_hero_estilo_check
    CHECK (hero_estilo = ANY (ARRAY['gradiente', 'imagen', 'hero', 'portada']));
