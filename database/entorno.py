# ==============================================================================
# backend/database/entorno.py
# Entorno de ejecución del backend, en un solo lugar.
#
# Antes esta expresión vivía duplicada en main.py (para apagar /docs) y ahora
# también la necesita database/licencias.py (para exigir LICENSE_SECRET en
# producción). Un cambio de criterio debe tocar UN archivo.
# ==============================================================================

import os

# Render define RENDER=1 en los servicios; ENV=production es el alias que se
# usa en despliegues propios. En local ninguna está definida → modo desarrollo.
ES_PRODUCCION = bool(os.getenv("RENDER")) or os.getenv("ENV") == "production"
