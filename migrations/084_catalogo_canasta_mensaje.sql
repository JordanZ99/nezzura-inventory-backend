-- ==============================================================================
-- 084_catalogo_canasta_mensaje.sql
-- Mensaje de apertura del pedido configurable por el tenant (migración 083).
-- El default interno era '¡Hola {titulo}! Quiero hacer un pedido:' con emoji:
-- el título del catálogo suele empezar con "Catálogo …" y quedaba raro
-- ("¡Hola Catálogo Casa Maye! 👋"). El tenant escribe su propio saludo
-- (ej. "¡Hola Casa Maye! Quiero hacer un pedido:"); vacío = saludo por
-- defecto SIN emoji. Solo la apertura es configurable: items, total, nota
-- y pie son estructurales y siempre viajan.
-- ==============================================================================

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS canasta_mensaje text NOT NULL DEFAULT '';
