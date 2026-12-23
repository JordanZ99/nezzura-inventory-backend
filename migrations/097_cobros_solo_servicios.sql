-- 097: Cobros es exclusivo del giro servicios.
--
-- En restaurante/tienda la sección se había colado en la interfaz del rol
-- Dueño porque la plantilla vieja sembraba todas las secciones. Se quita
-- `cobros` del arreglo ordenado `interfaz` de los roles de tenants que no son
-- de servicios, preservando el orden del resto de las secciones. Los tenants
-- de servicios conservan su sección intacta.

UPDATE roles_tenant r
SET interfaz = COALESCE((
        SELECT jsonb_agg(to_jsonb(elem) ORDER BY ordinality)
        FROM jsonb_array_elements_text(r.interfaz) WITH ORDINALITY AS t(elem, ordinality)
        WHERE elem <> 'cobros'
    ), '[]'::jsonb),
    actualizado_en = now()
WHERE jsonb_typeof(r.interfaz) = 'array'
  AND r.interfaz @> '["cobros"]'::jsonb
  AND EXISTS (
      SELECT 1 FROM tenants t
      WHERE t.id = r.tenant_id AND t.giro <> 'servicios'
  );

-- Si alguna pantalla de inicio apuntaba a /cobros en un giro sin Cobros, cae
-- al inicio por defecto ("/").
UPDATE roles_tenant r
SET inicio = '/',
    actualizado_en = now()
WHERE r.inicio = '/cobros'
  AND EXISTS (
      SELECT 1 FROM tenants t
      WHERE t.id = r.tenant_id AND t.giro <> 'servicios'
  );
