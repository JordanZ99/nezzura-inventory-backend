-- 098: El catálogo público de un restaurante se llama "Menú".
--
-- `catalogo_config.titulo` se crea con el valor genérico "Catálogo". En los
-- tenants de giro restaurante se reemplaza solo si sigue siendo ese genérico
-- (cualquier título personalizado del negocio se respeta). El frontend además
-- aplica el mismo criterio al mostrar el título, por si llega de un snapshot.

UPDATE catalogo_config cc
SET titulo = 'Menú',
    updated_at = now()
FROM tenants t
WHERE t.id = cc.tenant_id
  AND t.giro = 'restaurante'
  AND LOWER(BTRIM(COALESCE(cc.titulo, ''))) IN ('catálogo', 'catalogo');
