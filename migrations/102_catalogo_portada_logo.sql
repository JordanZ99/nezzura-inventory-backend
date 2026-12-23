-- 102: Logo limpio de la portada editorial ("portada").
--
-- `portada_logo_url` es una imagen de Cloudinary (idealmente PNG/WebP con
-- fondo transparente) que la portada muestra centrada sobre el ladrillo sin
-- el recorte circular del logo del negocio. Vacío = usa el logo normal con
-- blend screen. Se sube desde Personalización > Apariencia.

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS portada_logo_url TEXT DEFAULT '';
