-- 103: Nueva plantilla "Menú con fotos" (menu-fotos).
--
-- Reutiliza el índice de texto de la plantilla Menú y añade miniaturas 3:4 con
-- blur-fill solo a los platillos que tienen foto. La plantilla `menu` sigue
-- siendo la carta sin imágenes. Se amplía el CHECK de catalogo_config.template.

ALTER TABLE catalogo_config
    DROP CONSTRAINT IF EXISTS catalogo_config_template_check;
ALTER TABLE catalogo_config
    ADD CONSTRAINT catalogo_config_template_check
    CHECK (template = ANY (ARRAY['grid-clasico', 'grid-card', 'menu', 'menu-fotos']));
