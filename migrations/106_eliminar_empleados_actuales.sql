-- ==============================================================================
-- 106: Reinicio del sistema de empleados — elimina por completo el modelo
--      anterior de empleados con PIN, roles por tenant y sesiones de empleado.
--
-- ── Por qué existe ──
-- La auditoría de seguridad encontró que el teléfono de cada empleado guardaba
-- la sesión de Supabase del dueño (el PIN era solo una capa encima de esa
-- credencial) y que el login por PIN tenía un bloqueo compartido que permitía
-- dejar fuera a toda la nómina. El negocio aún no usaba el modo empleados, así
-- que se borra todo para construirlo desde cero con passkeys y dispositivos
-- vinculados (migraciones posteriores).
--
-- Se eliminan:
--   * sesiones_empleado (tokens opacos de empleado),
--   * empleados (cuentas humanas con pin_hash / lockout),
--   * roles_tenant (catálogo de roles del negocio),
--   * tenants.modo_empleados y tenants.empleado_sesion_horas,
--   * nombres históricos de meseros guardados en mesas.mesero_nombre.
--
-- No se tocan las migraciones 091/092/094/096/097/099 ya aplicadas ni los roles
-- del conector MCP (muse/roles.py y mcp_api_keys.roles son otra cosa).
-- Las migraciones corren una sola vez por `schema_migrations`; esta deja el
-- esquema limpio para las tablas nuevas.
-- ==============================================================================

DROP TABLE IF EXISTS sesiones_empleado CASCADE;
DROP TABLE IF EXISTS empleados CASCADE;
DROP TABLE IF EXISTS roles_tenant CASCADE;

ALTER TABLE tenants DROP COLUMN IF EXISTS modo_empleados;
ALTER TABLE tenants DROP COLUMN IF EXISTS empleado_sesion_horas;

UPDATE mesas SET mesero_nombre = NULL WHERE mesero_nombre IS NOT NULL;
