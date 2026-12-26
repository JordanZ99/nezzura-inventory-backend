-- 109: Modo sin control de inventario por tenant.
--
-- controlar_inventario = FALSE oculta existencias/agotados en POS, menú de
-- mesas, tarjetas de producto y catálogo público, y omite los avisos de stock
-- al cobrar. Los productos y las ventas siguen funcionando igual (el backend
-- permite vender sin lotes creando un lote virtual negativo si hace falta).
-- Default TRUE para no cambiar el comportamiento de los negocios existentes.
ALTER TABLE tenants
    ADD COLUMN IF NOT EXISTS controlar_inventario BOOLEAN NOT NULL DEFAULT TRUE;
