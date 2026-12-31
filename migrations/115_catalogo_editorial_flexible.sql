-- 115: Configuración flexible de la plantilla Editorial.
--
-- `frase_hero`: frase del titular de portada (la última palabra se ilumina).
-- `editorial_titulo_catalogo`: título de la sección de productos ('' = fallback
-- neutral según el giro; la demo usa "La cosecha").
-- `editorial_guia`: configuración del test de recomendación en JSONB:
--   { mostrar, nav, titulo, etiqueta, resultados: [], opciones: [{nombre, resultado, descripcion}] }.

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS frase_hero TEXT DEFAULT '';
ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS editorial_titulo_catalogo TEXT DEFAULT '';
ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS editorial_guia JSONB DEFAULT '{}'::jsonb;
