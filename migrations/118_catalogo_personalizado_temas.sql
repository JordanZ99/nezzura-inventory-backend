-- 118: Plantilla personalizada, nuevas plantillas de catálogo y renombre de temas.
--
-- `personalizado_id`: clave del diseño a medida cuando template='personalizado'
--   (ej. 'santa-fe', 'menu-pdf'). Vacío = ninguno. Se guarda como texto corto
--   (no FK) porque cada diseño vive en el frontend y aquí solo se elige cuál.
-- `carta_fotos`: miniaturas en las plantillas tipo carta/menú (Carta y personalizados
--   que digitalizan una carta impresa con fotos).
-- CHECK de template: se amplía con carta, vitrina, bazar y personalizado; los ids
--   legados se conservan durante la transición para no romper filas históricas
--   ni el frontend viejo mientras se despliega el nuevo.
-- Temas: 'dorado-ladrillo' pasa a llamarse 'golden-grill' (Golden Grill) y absorbe
--   a los tenants que lo usaban (antes de reasignar la fila de Santa Fe, que
--   conserva el mismo diseño con capa dorada/ladrillo/mármol). 'blackGrill' se
--   retiró (los catálogos no lo usan).

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS personalizado_id TEXT DEFAULT '';
ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS carta_fotos BOOLEAN DEFAULT false;

ALTER TABLE catalogo_config DROP CONSTRAINT IF EXISTS catalogo_config_template_check;
ALTER TABLE catalogo_config
    ADD CONSTRAINT catalogo_config_template_check
    CHECK (template = ANY (ARRAY[
        'grid-clasico', 'grid-card', 'menu', 'menu-fotos', 'editorial',
        'carta', 'vitrina', 'bazar', 'personalizado'
    ]));

UPDATE catalogo_config SET tema = 'golden-grill' WHERE tema = 'dorado-ladrillo';

-- Santa Fe conserva su menú a medida: pasa a diseño personalizado 'santa-fe'
-- (mismo diseño con capa dorada/ladrillo/mármol), con fotos en platillos.
UPDATE catalogo_config
   SET template = 'personalizado',
       personalizado_id = 'santa-fe',
       tema = 'golden-grill',
       carta_fotos = true
 WHERE slug = 'santafe-rda'
   AND template IN ('menu', 'menu-fotos');
