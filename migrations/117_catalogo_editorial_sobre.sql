-- 117: Sección "Sobre el negocio" de la plantilla Editorial.
--
-- `editorial_sobre`: configuración en JSONB de la banda editorial con imagen:
--   { mostrar, titulo, texto, imagen }  (imagen = URL de Cloudinary o '').
-- Se guarda como JSONB (no columnas sueltas) para seguir el patrón de
-- `editorial_guia` (migración 115): el bloque es opcional y evoluciona sin
-- añadir una migración por cada matiz del diseño.

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS editorial_sobre JSONB DEFAULT '{}'::jsonb;
