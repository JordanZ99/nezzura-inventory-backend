-- 099: Empleados deja de ser una sección del menú y pasa a configurarse
-- dentro de Ajustes → Negocio (Mi negocio → Empleados y roles).
--
-- - El permiso `empleados` se conserva intacto (sigue autorizando los
--   endpoints /empleados/ y /roles/).
-- - Se quita "empleados" del arreglo ordenado `interfaz` de todos los roles.
-- - Los roles que pueden gestionar empleados (permiso `empleados: true`) y no
--   tenían "ajustes" en su interfaz lo reciben, para poder entrar a Ajustes y
--   ver únicamente la tarjeta de Empleados (p. ej. Gerente).
-- - Si el inicio era /empleados, cae a "/".

UPDATE roles_tenant r
SET interfaz = COALESCE((
        SELECT jsonb_agg(to_jsonb(elem) ORDER BY ordinality)
        FROM jsonb_array_elements_text(r.interfaz) WITH ORDINALITY AS t(elem, ordinality)
        WHERE elem <> 'empleados'
    ), '[]'::jsonb),
    inicio = CASE WHEN r.inicio = '/empleados' THEN '/' ELSE r.inicio END,
    actualizado_en = now()
WHERE jsonb_typeof(r.interfaz) = 'array'
  AND (r.interfaz @> '["empleados"]'::jsonb OR r.inicio = '/empleados');

UPDATE roles_tenant
SET interfaz = interfaz || '["ajustes"]'::jsonb,
    actualizado_en = now()
WHERE permisos->>'empleados' = 'true'
  AND NOT (interfaz @> '["ajustes"]'::jsonb);
