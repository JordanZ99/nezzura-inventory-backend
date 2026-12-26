-- 110: Subsecciones de categorías (un solo nivel sección → subsección).
--
-- `categorias.parent_id` apunta a la categoría padre del mismo tenant. Las
-- categorías raíz conservan parent_id NULL (comportamiento anterior intacto).
-- El orden de las subsecciones se guarda en `categorias.orden` igual que el de
-- las raíces; cada lista se ordena entre hermanas.
--
-- El trigger valida que el padre exista, sea del mismo tenant y que la
-- jerarquía no pase de un nivel (una subsección no puede tener hijas).

ALTER TABLE categorias
    ADD COLUMN IF NOT EXISTS parent_id UUID REFERENCES categorias(id) ON DELETE RESTRICT;

CREATE INDEX IF NOT EXISTS idx_categorias_tenant_parent_orden
    ON categorias (tenant_id, parent_id, orden);

CREATE OR REPLACE FUNCTION validar_categoria_padre_subseccion()
RETURNS TRIGGER AS $$
DECLARE
    v_tenant UUID;
    v_parent_id UUID;
BEGIN
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;

    IF NEW.parent_id = NEW.id THEN
        RAISE EXCEPTION 'Una categoría no puede ser su propia subsección';
    END IF;

    SELECT tenant_id, parent_id INTO v_tenant, v_parent_id
    FROM categorias
    WHERE id = NEW.parent_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'La categoría padre no existe';
    END IF;

    IF v_tenant <> NEW.tenant_id THEN
        RAISE EXCEPTION 'La categoría padre pertenece a otro negocio';
    END IF;

    IF v_parent_id IS NOT NULL THEN
        RAISE EXCEPTION 'Solo se permite un nivel de subsecciones';
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_validar_categoria_padre_subseccion ON categorias;
CREATE TRIGGER trg_validar_categoria_padre_subseccion
    BEFORE INSERT OR UPDATE OF parent_id ON categorias
    FOR EACH ROW
    EXECUTE FUNCTION validar_categoria_padre_subseccion();
