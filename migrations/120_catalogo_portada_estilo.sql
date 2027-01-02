-- 120: Estilo de portada para las plantillas full-page (Editorial, Vitrina, Carta y Comic).
--
-- Hasta ahora las plantillas full-page ignoraban `hero_estilo` (sistema legado
-- de la capa shell) y dibujaban una portada fija. `portada_estilo` permite
-- elegir el fondo/tratamiento sin perder la personalidad de cada plantilla:
--   'auto'       → portada de firma de la plantilla (default; cero cambio visual)
--   'topografia' → curvas de nivel (el SVG de Editorial) como fondo de la portada
--   'gradiente'  → degradado del tema activo
--   'imagen'     → foto del tenant (hero_url / banner_url) con velo
--   'compacta'   → sin portada a pantalla completa; cabecera mínima
-- La portada 'imagen' reutiliza las columnas ya existentes de hero/banner y
-- velo (hero_url, hero_url_movil, hero_color, hero_opacidad), así que no se
-- duplican URLs ni se toca la limpieza de Cloudinary.

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS portada_estilo TEXT DEFAULT 'auto';
