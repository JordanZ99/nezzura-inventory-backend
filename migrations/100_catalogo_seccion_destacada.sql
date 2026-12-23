-- 100: Categoría destacada de la plantilla Menú (panel marmoleado).
--
-- `seccion_destacada` guarda el NOMBRE de una categoría (ej. "Coctelería") y
-- el template `menu` la dibuja dentro del panel de mármol. Vacío = ninguna.
-- Se guarda por nombre y no por id para que el catálogo público (que trabaja
-- con strings de categoría) la resuelva sin joins extra y el dueño pueda
-- escribirla desde Personalización o el conector MCP.

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS seccion_destacada TEXT DEFAULT '';
