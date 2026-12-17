-- ==============================================================================
-- 092: Modo empleados por tenant + roles configurables (roles_tenant).
--
-- ── Por qué existe ──
-- La migración 091 dejó a los empleados con un CHECK fijo ('mesero' | 'gerente')
-- y con el dueño entrando sin PIN. El negocio pidió que TODO giro tenga modo
-- empleados y que cada tenant pueda crear/editar sus propios roles (nombre,
-- permisos, secciones de interfaz y pantalla de inicio) desde el día 1.
--
--   * tenants.modo_empleados: interruptor por negocio (false = el POS clásico
--     de siempre; true = la tablet exige empleado/PIN). Se puede prender en
--     cualquier giro/plan; apagarlo NO borra empleados ni roles.
--   * roles_tenant: catálogo de roles propio de cada tenant. Los roles base
--     se siembran perezosamente según tenants.giro (database/roles.py) y el
--     dueño puede editarlos; el rol propietario (es_propietario) no se borra.
--   * empleados.rol_id: liga cada empleado a su rol del catálogo. La columna
--     legacy `empleados.rol` se conserva para enlazar empleados pre-092
--     durante la siembra perezosa y como espejo de la clave del rol.
--
-- SEGURIDAD: RLS por tenant en roles_tenant; el backend sigue siendo la única
-- vía de escritura del gestor.
-- ==============================================================================

ALTER TABLE tenants ADD COLUMN IF NOT EXISTS modo_empleados BOOLEAN NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS roles_tenant (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    clave          TEXT NOT NULL,
    nombre         TEXT NOT NULL,
    descripcion    TEXT NOT NULL DEFAULT '',
    -- {pos, mesas, cocina, cancelar_ordenes, mesas_gestionar, inventario,
    --  estadisticas, gastos, clientes, cobros, ordenes, empleados, ajustes}
    permisos       JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Lista ordenada de secciones visibles en la navegación:
    -- ["pos","inventario","estadisticas","gastos","cobros","ordenes","empleados","ajustes"]
    interfaz       JSONB NOT NULL DEFAULT '[]'::jsonb,
    inicio         TEXT NOT NULL DEFAULT '/',
    es_sistema     BOOLEAN NOT NULL DEFAULT false,
    es_propietario BOOLEAN NOT NULL DEFAULT false,
    creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT roles_tenant_clave_check CHECK (clave ~ '^[a-z0-9][a-z0-9_-]{1,39}$')
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_roles_tenant_tenant_clave
    ON roles_tenant (tenant_id, clave);
-- Un solo rol propietario por negocio (el que identifica al dueño).
CREATE UNIQUE INDEX IF NOT EXISTS idx_roles_tenant_propietario
    ON roles_tenant (tenant_id) WHERE es_propietario;
CREATE INDEX IF NOT EXISTS idx_roles_tenant_tenant
    ON roles_tenant (tenant_id, es_propietario DESC, creado_en ASC);

ALTER TABLE roles_tenant ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON roles_tenant;
CREATE POLICY tenant_isolation ON roles_tenant
    FOR ALL
    USING (tenant_id = auth.uid())
    WITH CHECK (tenant_id = auth.uid());

-- Empleados → rol del catálogo. ON DELETE SET NULL: el borrado de roles se
-- bloquea en database/roles.py si hay empleados asignados; el SET NULL queda
-- como red de seguridad para borrados administrativos.
ALTER TABLE empleados ADD COLUMN IF NOT EXISTS rol_id UUID REFERENCES roles_tenant(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_empleados_tenant_rol ON empleados (tenant_id, rol_id);

-- El CHECK fijo de 091 ya no aplica: las claves de rol ahora son libres por
-- tenant. `rol` queda como texto legacy/espejo (la verdad es rol_id).
ALTER TABLE empleados DROP CONSTRAINT IF EXISTS empleados_rol_check;
ALTER TABLE empleados ALTER COLUMN rol DROP NOT NULL;
ALTER TABLE empleados ALTER COLUMN rol DROP DEFAULT;
