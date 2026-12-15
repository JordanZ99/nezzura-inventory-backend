# ==============================================================================
# backend/schemas/comun.py
# Tipos numéricos compartidos por los esquemas Pydantic de ENTRADA.
#
# ¿Por qué existen? Pydantic acepta por defecto `NaN` e `Infinity` en un float
# (JSON no los permite, pero Python/httpx sí los envían y Postgres los guarda
# en `numeric`). Un solo renglón con NaN envenena para siempre los totales,
# promedios y KPIs del periodo, y `Infinity` rompe cualquier serie. Los
# negativos, además, producen tickets y gastos con signo invertido.
#
# Las tools del MCP ya validan esto (database/mcp_escritura._num); estos tipos
# replican esa regla en la API REST, que es la que usan el gestor, la app
# nativa y cualquier cliente externo con la anon key.
#
# Se usan como `Annotated` para no repetir `Field(...)` en cada atributo.
# ==============================================================================

from typing import Annotated

from pydantic import Field


# Dinero (costo, precio, monto, propina): >= 0 y finito.
# El 0 es legítimo: venta de cortesía, producto sin precio, gasto en 0,
# costo capturado sin dato.
Dinero = Annotated[float, Field(ge=0, allow_inf_nan=False)]

# Unidades de stock en valor ABSOLUTO (stock de un lote, conteo físico):
# >= 0 y finito. Se usa cuando el sistema no admite negativos.
Unidades = Annotated[float, Field(ge=0, allow_inf_nan=False)]

# Cantidad estrictamente positiva y finita (renglón de venta, cantidad de
# receta, tamaño en cm). Un 0 aquí no representa nada: el renglón se quita,
# no se guarda en 0.
Cantidad = Annotated[float, Field(gt=0, allow_inf_nan=False)]

# Número finito SIN cota de signo. Se usa donde el negativo es un estado real
# del negocio y no corrupción:
#   - stock de un lote: la sobreventa PEPS lo deja en negativo a propósito
#     (ver database/lotes.descontar_stock_peps),
#   - ganancia bruta: una venta puede ser pérdida.
NumeroFinito = Annotated[float, Field(allow_inf_nan=False)]
