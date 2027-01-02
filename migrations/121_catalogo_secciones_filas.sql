-- 121: Modo "Filas" del catálogo público (carrusel horizontal por sección).
--
-- Con `secciones_filas = TRUE`, las plantillas full-page que lo soportan
-- (Editorial, Vitrina y Comic) dibujan cada sección/categoría como una fila
-- horizontal con flechas en escritorio y swipe en móvil, con un botón
-- "Ver todos (N)" que expande la sección a su rejilla completa. Default FALSE
-- para que los catálogos existentes no cambien de aspecto.

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS secciones_filas BOOLEAN DEFAULT FALSE;
