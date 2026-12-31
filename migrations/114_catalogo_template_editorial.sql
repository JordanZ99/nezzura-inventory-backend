-- 114: Nueva plantilla "Editorial" (editorial).
--
-- La plantilla Editorial es una portada full-page con titular gigante, mosaico
-- de productos y guía de preparación. Se amplía el CHECK de
-- catalogo_config.template para permitir guardarla desde el gestor y el MCP.

ALTER TABLE catalogo_config
    DROP CONSTRAINT IF EXISTS catalogo_config_template_check;
ALTER TABLE catalogo_config
    ADD CONSTRAINT catalogo_config_template_check
    CHECK (template = ANY (ARRAY['grid-clasico', 'grid-card', 'menu', 'menu-fotos', 'editorial']));
