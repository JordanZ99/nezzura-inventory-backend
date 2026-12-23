-- 096: Permiso explícito `turnos` para el arqueo de caja.
--
-- Antes los endpoints /turnos/* aceptaban cualquier rol con `pos` o `mesas`,
-- así que un mesero (pos+mesas) podía abrir/cerrar turnos. Ahora el arqueo
-- exige `turnos: true`.
--
-- Backfill de roles existentes:
--   - Se concede a propietarios y a roles de gestión (los que ya tenían
--     `mesas_gestionar`, `empleados` o `ajustes`): Dueño, Gerente, Encargado.
--   - Mesero, Vendedor, Cobrador, Cocinero y roles operativos quedan sin él.
-- El mapa se completa con `turnos: false` en el resto para que el JSONB guarde
-- la misma forma que normaliza la app.

UPDATE roles_tenant
SET permisos = permisos || '{"turnos": true}'::jsonb,
    actualizado_en = now()
WHERE es_propietario = true
   OR permisos->>'mesas_gestionar' = 'true'
   OR permisos->>'empleados' = 'true'
   OR permisos->>'ajustes' = 'true';

UPDATE roles_tenant
SET permisos = permisos || '{"turnos": false}'::jsonb,
    actualizado_en = now()
WHERE NOT (permisos ? 'turnos');
