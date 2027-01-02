-- 119: Renombra la plantilla "Bazar" a "Comic" y limpia claves de tipografía.
--
-- - `template`: 'bazar' pasa a 'comic' (el CHECK se recrea sin 'bazar'; los
--   ids legados se conservan para no romper filas antiguas).
-- - `fuente`: las claves de presets renombradas en la dirección de tipografías
--   (par-editorial → vitrina, par-clasica → carta, par-impacto → comic) se
--   migran a su clave definitiva. "plantilla" y los presets par-* restantes
--   se conservan tal cual.

-- Primero se suelta el CHECK (el de la 118 aún no permite 'comic'), luego se
-- migran las filas y por último se recrea con el valor nuevo.
ALTER TABLE catalogo_config DROP CONSTRAINT IF EXISTS catalogo_config_template_check;

UPDATE catalogo_config SET template = 'comic' WHERE template = 'bazar';

ALTER TABLE catalogo_config
    ADD CONSTRAINT catalogo_config_template_check
    CHECK (template = ANY (ARRAY[
        'grid-clasico', 'grid-card', 'menu', 'menu-fotos', 'editorial',
        'carta', 'vitrina', 'comic', 'personalizado'
    ]));

UPDATE catalogo_config SET fuente = 'vitrina' WHERE fuente = 'par-editorial';
UPDATE catalogo_config SET fuente = 'carta' WHERE fuente = 'par-clasica';
UPDATE catalogo_config SET fuente = 'comic' WHERE fuente = 'par-impacto';
