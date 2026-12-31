-- 116: Amplía la relación global de imágenes de producto para incluir 4:3.
--
-- La relación seleccionada en catalogo_config.relacion_imagen debe respetarse
-- en catálogo, POS, gestor y recortes. Se amplía el CHECK vigente (mig 024)
-- para aceptar 1:1, 4:5 y 4:3.

ALTER TABLE catalogo_config
    DROP CONSTRAINT IF EXISTS catalogo_config_relacion_imagen_check;
ALTER TABLE catalogo_config
    ADD CONSTRAINT catalogo_config_relacion_imagen_check
    CHECK (relacion_imagen = ANY (ARRAY['1:1', '4:5', '4:3']));
