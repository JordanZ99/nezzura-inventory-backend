-- 105: Orden manual de platillos en el catálogo público.
--
-- `orden_catalogo` es opcional: NULL = el catálogo los ordena alfabéticamente
-- como siempre. Un entero fija la posición manual dentro de su categoría
-- (el ajuste se hace desde Personalización › Catálogo › Opciones).
-- El orden solo se compara entre productos de la misma categoría.

ALTER TABLE productos
    ADD COLUMN IF NOT EXISTS orden_catalogo INTEGER;
