# ==============================================================================
# backend/database/entorno.py
# Entorno de ejecución del backend, en un solo lugar.
#
# Vive aquí para que cualquier módulo que necesite distinguir producción de
# desarrollo no duplique la expresión (por ejemplo main.py para apagar /docs).
# Un cambio de criterio debe tocar UN archivo.
# ==============================================================================

import os

# Render define RENDER=1 en los servicios; ENV=production es el alias que se
# usa en despliegues propios. En local ninguna está definida → modo desarrollo.
ES_PRODUCCION = bool(os.getenv("RENDER")) or os.getenv("ENV") == "production"
