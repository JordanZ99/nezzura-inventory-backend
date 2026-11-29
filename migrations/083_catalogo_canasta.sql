-- ==============================================================================
-- 083_catalogo_canasta.sql
-- Canasta de compras del catálogo público (fase 1 del flujo "pedidos"):
--   - canasta_activada: el tenant decide si su catálogo muestra la canasta
--     (botón en cada producto + drawer + checkout). OFF por defecto: el
--     catálogo de quien no la pida queda idéntico a como estaba.
--   - canasta_destino: a dónde se dirige el checkout con el mensaje de la
--     canasta pre-armado. 'whatsapp' usa wa.me con ?text= (mensaje completo);
--     'instagram' abre el DM (ig.me) — Instagram NO acepta texto pre-cargado,
--     el frontend copia el mensaje al portapapeles como fallback.
-- El destino vive como text con whitelist en la capa de dominio
-- (database/catalogo.py), igual que fondo_modo; sin CHECK en la BD para no
-- bloquear destinos futuros (ej. Telegram) con una migración destructiva.
-- ==============================================================================

ALTER TABLE catalogo_config
    ADD COLUMN IF NOT EXISTS canasta_activada boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS canasta_destino text NOT NULL DEFAULT 'whatsapp';
