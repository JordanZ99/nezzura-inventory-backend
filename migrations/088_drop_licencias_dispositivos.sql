-- ==============================================================================
-- 088: Retiro del Modo Local legado (licencias de dispositivo).
--
-- El plan "local" y su flujo de licencias de dispositivo están retirados:
-- la app opera en nube o en offline híbrido (básico/plus con sesión Supabase),
-- y la publicación del catálogo ya usa el JWT de Supabase.
--
-- Esta tabla solo guardaba qué aparato tenía licencia (migración 058). Sin
-- código que la lea ni la escriba, se elimina para no dejar esquema muerto.
-- ==============================================================================

DROP TABLE IF EXISTS dispositivos_licencia;
