# ==============================================================================
# backend/database/mcp_ventas.py
# Tools de VENTAS para claves de nivel 2 (solo lectura): ventas_recientes y
# top_vendidos. Cierran lo que el análisis agregado no da: la lista venta por
# venta ("qué se vendió ayer") y el ranking ("qué repetir").
#
# Reutiliza los aliases de periodo y el rango del motor de
# análisis (database/mcp_analisis.py): mismas reglas, mismo mensaje de error.
#
# Privacidad (migrations/068): el costo unitario y la ganancia de CADA venta
# son datos internos — solo viajan si la clave tiene el permiso ver_costos.
# Sin el permiso, las columnas ni siquiera se seleccionan (misma defensa a
# nivel SQL que el catálogo).
# ==============================================================================

from datetime import date, timedelta

from database import mcp_analisis
from database.analitica import _ACTIVO
from database.conexion import query
from database.helpers import ventana_ts_de_rango, zona_tenant

_TOPE_PAGINA = 50


def _num(valor) -> float:
    try:
        return round(float(valor or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _stock(valor) -> float:
    try:
        return float(valor or 0)
    except (TypeError, ValueError):
        return 0.0


def _ventana(tenant_id: str, periodo: str) -> tuple:
    """(desde_ts, hasta_ts) del periodo normalizado."""
    periodo = mcp_analisis._normalizar_periodo(periodo)
    if periodo not in mcp_analisis.PERIODOS:
        raise ValueError(
            f"Periodo inválido: '{periodo}'. Usa 'mes' (mes contable actual), "
            "'30dias', '90dias' o 'todo'."
        )
    desde_d, hasta_d = mcp_analisis._rango_periodo(tenant_id, periodo)
    desde_ts, hasta_ts = ventana_ts_de_rango(tenant_id, desde_d, hasta_d)
    return periodo, desde_ts, hasta_ts


# ── Tool: ventas_recientes ───────────────────────────────────────────────────

def ventas_recientes(
    tenant_id: str, periodo: str = "30dias", pagina: int = 1, limite: int = 20,
    con_costos: bool = False, texto: str = "", desde: str = "", hasta: str = "",
    monto_min: float | None = None, monto_max: float | None = None,
    incluir_anuladas: bool = False, mesa: str = "",
) -> dict:
    """
    Venta por venta, la más nueva primero, con filtros opcionales de texto
    (producto, descripción, categoría o ticket), fechas del día del negocio
    (desde/hasta inclusivos; reemplazan al periodo), rango de monto y para
    incluir anuladas. Sin el permiso ver_costos, costo_unitario y ganancia NO
    se seleccionan de la base.
    """
    if str(desde or "").strip() or str(hasta or "").strip():
        try:
            d_desde = date.fromisoformat(str(desde).strip()) if str(desde or "").strip() else None
            d_hasta = date.fromisoformat(str(hasta).strip()) if str(hasta or "").strip() else None
        except ValueError:
            raise ValueError("Fechas inválidas: usa formato YYYY-MM-DD en 'desde' y 'hasta'.")
        if d_desde and d_hasta and d_desde > d_hasta:
            raise ValueError("'desde' no puede ser posterior a 'hasta'.")
        hasta_excl = (d_hasta + timedelta(days=1)) if d_hasta else None
        desde_ts, hasta_ts = ventana_ts_de_rango(tenant_id, d_desde, hasta_excl)
        periodo = "rango"
    else:
        periodo, desde_ts, hasta_ts = _ventana(tenant_id, periodo)
    limite = max(1, min(int(limite or 20), _TOPE_PAGINA))
    pagina = max(1, int(pagina or 1))

    filtros = ["v.tenant_id = %s"]
    params: list = [tenant_id]
    if not incluir_anuladas:
        filtros.append(_ACTIVO.replace("estado", "v.Estado"))
    if desde_ts is not None:
        filtros.append("v.fecha_ts >= %s")
        params.append(desde_ts)
    if hasta_ts is not None:
        filtros.append("v.fecha_ts < %s")
        params.append(hasta_ts)
    if texto and texto.strip():
        patron = f"%{texto.strip()}%"
        filtros.append(
            "(v.Producto ILIKE %s OR COALESCE(v.descripcion, '') ILIKE %s "
            "OR COALESCE(v.categoria, '') ILIKE %s OR v.n_ticket::text ILIKE %s)"
        )
        params.extend([patron, patron, patron, patron])
    if monto_min is not None:
        filtros.append("v.Total_Venta >= %s")
        params.append(float(monto_min))
    if monto_max is not None:
        filtros.append("v.Total_Venta <= %s")
        params.append(float(monto_max))
    if mesa and mesa.strip():
        filtros.append("o.mesa_nombre ILIKE %s")
        params.append(f"%{mesa.strip()}%")
    where = " AND ".join(filtros)
    join_orden = "LEFT JOIN ordenes o ON o.id = v.orden_id AND o.tenant_id = v.tenant_id"

    # La columna Estado es minúscula en producción; el replace de arriba la
    # normaliza (estado → v.Estado) sin romper el literal 'Inactivo'.
    total = query(
        f"SELECT COUNT(*) AS c FROM ventas v {join_orden} WHERE {where}",
        tuple(params),
    )[0]["c"]

    # Sin el permiso, costo y ganancia ni siquiera salen de la base (068).
    cols_costo = "v.Costo_Unitario AS costo_unitario, v.Ganancia_Bruta AS ganancia," if con_costos else ""
    filas = query(
        f"""
        SELECT v.id, v.n_ticket, v.fecha_ts, v.Fecha AS fecha_texto,
               v.Producto AS producto, v.Cantidad AS cantidad,
               v.Precio_Real AS precio_real, v.Total_Venta AS total,
               {cols_costo}
               v.estado, v.tipo_producto, v.variacion, v.descripcion,
               o.mesa_id, o.mesa_nombre
        FROM ventas v
        {join_orden}
        WHERE {where}
        ORDER BY v.fecha_ts DESC, v.id DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params + [limite, (pagina - 1) * limite]),
    )

    # La fecha viaja al agente en la zona del negocio: el dueño lee "vendido
    # hoy a las 20:30" con SU hora, no la del servidor UTC.
    zona = zona_tenant(tenant_id)
    ventas = []
    for f in filas:
        ts = f.get("fecha_ts")
        item = {
            "id": f["id"],
            "ticket": f.get("n_ticket"),
            "fecha": ts.astimezone(zona).isoformat() if ts else f.get("fecha_texto"),
            "producto": f.get("producto"),
            "variacion": f.get("variacion") or None,
            "cantidad": _stock(f.get("cantidad")),
            "precio_unitario": _num(f.get("precio_real")),
            "total": _num(f.get("total")),
            "tipo": f.get("tipo_producto") or "stock",
        }
        if con_costos:
            item["costo_unitario"] = _num(f.get("costo_unitario"))
            item["ganancia"] = _num(f.get("ganancia"))
        if incluir_anuladas:
            item["estado"] = f.get("estado")
            if f.get("descripcion"):
                item["descripcion"] = f.get("descripcion")
        if f.get("mesa_nombre"):
            item["mesa"] = f.get("mesa_nombre")
            item["mesa_id"] = str(f["mesa_id"]) if f.get("mesa_id") else None
        ventas.append(item)

    return {
        "periodo": periodo,
        "total": int(total),
        "pagina": pagina,
        "paginas": max(1, -(-int(total) // limite)),
        "limite": limite,
        "ventas": ventas,
    }


# ── Tool: top_vendidos ───────────────────────────────────────────────────────

def ver_venta(tenant_id: str, venta_id: int, con_costos: bool = False) -> dict:
    """Ficha de un renglón de venta por ID (incluye anulados para verificar el
    estado final). Costo y ganancia solo con permiso ver_costos."""
    try:
        venta_id = int(venta_id)
    except (TypeError, ValueError):
        return {"error": "El id de la venta debe ser un número."}
    cols_costo = "v.Costo_Unitario AS costo_unitario, v.Ganancia_Bruta AS ganancia," if con_costos else ""
    filas = query(
        f"""
        SELECT v.id, v.n_ticket, v.fecha_ts, v.Fecha AS fecha_texto,
               v.Producto AS producto, v.producto_id, v.descripcion, v.categoria,
               v.Cantidad AS cantidad, v.Precio_Lista AS precio_lista,
               v.Precio_Real AS precio_real, v.Total_Venta AS total,
               {cols_costo}
               v.Estado AS estado, v.tipo_producto, v.variacion, v.consumo,
               v.ID_Lote AS id_lote, v.orden_id
        FROM ventas v
        WHERE v.id = %s AND v.tenant_id = %s
        """,
        (venta_id, tenant_id),
    )
    if not filas:
        return {"error": f"No existe la venta con id {venta_id}."}
    f = filas[0]
    zona = zona_tenant(tenant_id)
    ts = f.get("fecha_ts")
    item = {
        "id": f["id"],
        "ticket": f.get("n_ticket"),
        "fecha": ts.astimezone(zona).isoformat() if ts else f.get("fecha_texto"),
        "producto": f.get("producto"),
        "producto_id": f.get("producto_id"),
        "descripcion": f.get("descripcion"),
        "categoria": f.get("categoria"),
        "variacion": f.get("variacion") or None,
        "cantidad": _stock(f.get("cantidad")),
        "precio_unitario": _num(f.get("precio_real")),
        "total": _num(f.get("total")),
        "tipo": f.get("tipo_producto") or "stock",
        "estado": f.get("estado"),
        "id_lote": f.get("id_lote"),
        "orden_id": str(f["orden_id"]) if f.get("orden_id") else None,
    }
    if f.get("consumo"):
        item["consumo"] = f.get("consumo")
    if con_costos:
        item["costo_unitario"] = _num(f.get("costo_unitario"))
        item["ganancia"] = _num(f.get("ganancia"))
    if f.get("orden_id"):
        orden = query(
            "SELECT estado, total, metodo_pago, pagos, mesa_id, mesa_nombre FROM ordenes "
            "WHERE id = %s::uuid AND tenant_id = %s",
            (f["orden_id"], tenant_id),
        )
        if orden:
            item["ticket_estado"] = orden[0].get("estado")
            item["ticket_total"] = _num(orden[0].get("total"))
            item["metodo_pago"] = orden[0].get("metodo_pago")
            if orden[0].get("mesa_nombre"):
                item["mesa"] = orden[0].get("mesa_nombre")
                item["mesa_id"] = str(orden[0]["mesa_id"]) if orden[0].get("mesa_id") else None
    return item


def top_vendidos(
    tenant_id: str, periodo: str = "30dias", limite: int = 10,
    con_costos: bool = False,
) -> dict:
    """
    Ranking por ingresos del periodo, con stock ACTUAL de cada producto para
    detectar best sellers agotados o por agotarse (lo que el dueño quiere
    saber: qué repetir y qué reponer antes de volver a publicar).
    """
    periodo, desde_ts, hasta_ts = _ventana(tenant_id, periodo)
    limite = max(1, min(int(limite or 10), 50))

    filtros = ["v.tenant_id = %s", _ACTIVO.replace("estado", "v.Estado")]
    params: list = [tenant_id]
    if desde_ts is not None:
        filtros.append("v.fecha_ts >= %s")
        params.append(desde_ts)
    if hasta_ts is not None:
        filtros.append("v.fecha_ts < %s")
        params.append(hasta_ts)

    # Ranking por ventas SOLO (sin joins que multipliquen), y el stock actual
    # se une DESPUÉS con un lateral. La fila es (producto, variación): un
    # vivero con begonias chicas y grandes ve DOS renglones, cada uno con el
    # stock de SU talla (el stock total escondería que la grande se agotó).
    filas = query(
        f"""
        SELECT t.producto, t.variacion, t.unidades, t.ingresos, t.producto_id,
               {("st.costo_unitario," if con_costos else "")}
               COALESCE(st.stock, 0) AS stock_actual
        FROM (
            SELECT v.Producto AS producto, v.variacion AS variacion,
                   SUM(v.Cantidad) AS unidades,
                   SUM(v.Total_Venta) AS ingresos,
                   MAX(p.id) AS producto_id
            FROM ventas v
            LEFT JOIN productos p ON p.tenant_id = v.tenant_id AND p.Producto = v.Producto
            WHERE {' AND '.join(filtros)}
            GROUP BY v.Producto, v.variacion
            ORDER BY SUM(v.Total_Venta) DESC, SUM(v.Cantidad) DESC
            LIMIT %s
        ) t
        LEFT JOIN LATERAL (
            SELECT SUM(l.Stock_Lote) AS stock,
                   {("CASE WHEN COALESCE(SUM(CASE WHEN l.Stock_Lote > 0 THEN l.Stock_Lote END), 0) > 0 "
                     "THEN SUM(CASE WHEN l.Stock_Lote > 0 THEN l.Costo * l.Stock_Lote END) "
                     "/ SUM(CASE WHEN l.Stock_Lote > 0 THEN l.Stock_Lote END) ELSE 0 END AS costo_unitario"
                     if con_costos else "1::int AS uno")}
            FROM lotes l
            LEFT JOIN producto_variaciones vv
                   ON vv.id = l.variacion_id AND vv.tenant_id = l.tenant_id
            WHERE l.producto_id = t.producto_id AND l.tenant_id = %s
              AND l.Estado = 'Activo'
              AND (
                    (t.variacion IS NULL AND l.variacion_id IS NULL)
                 OR (t.variacion IS NOT NULL AND vv.nombre = t.variacion)
              )
        ) st ON TRUE
        """,
        tuple(params + [limite, tenant_id]),
    )

    ranking = []
    for f in filas:
        stock = _stock(f.get("stock_actual"))
        item = {
            "producto": f.get("producto"),
            "variacion": f.get("variacion") or None,
            "producto_id": f.get("producto_id"),
            "unidades": _stock(f.get("unidades")),
            "ingresos": _num(f.get("ingresos")),
            "stock_actual": stock,
            "agotado": stock <= 0,
            "por_agotarse": 0 < stock <= 3,
        }
        if con_costos:
            costo = _num(f.get("costo_unitario"))
            item["costo_unitario"] = costo
            item["margen"] = round(item["ingresos"] - costo * item["unidades"], 2)
        ranking.append(item)

    return {
        "periodo": periodo,
        "total": len(ranking),
        "top": ranking,
    }
