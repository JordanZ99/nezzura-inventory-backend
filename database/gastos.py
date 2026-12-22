# ==============================================================================
# backend/database/gastos.py
# CRUD sobre la tabla gastos.
# ==============================================================================

from datetime import date

from database.conexion import query, execute
from database.helpers import fecha_negocio_de


# ==============================================================================
# CRUD para categorías de gasto (editables por el usuario)
# Sigue el mismo patrón que categorias.py de inventario.
# ==============================================================================


def listar_categorias_gasto(tenant_id: str) -> list[dict]:
    """
    Devuelve todas las categorías de gasto del tenant.
    """
    return query(
        "SELECT id, nombre FROM gastos_categorias WHERE tenant_id = %s ORDER BY nombre ASC",
        (tenant_id,)
    )


def crear_categoria_gasto(nombre: str, tenant_id: str) -> dict:
    """
    Crea una categoría de gasto nueva para el tenant.
    Si ya existe, retorna la existente.
    """
    nombre = nombre.strip()
    result = query("""
        INSERT INTO gastos_categorias (tenant_id, nombre)
        VALUES (%s, %s)
        ON CONFLICT (tenant_id, nombre) DO NOTHING
        RETURNING id, nombre
    """, (tenant_id, nombre))

    if not result:
        existente = query(
            "SELECT id, nombre FROM gastos_categorias WHERE nombre = %s AND tenant_id = %s",
            (nombre, tenant_id)
        )
        if existente:
            return {"ok": True, "categoria": existente[0], "mensaje": f"La categoría '{nombre}' ya existía"}
        return {"ok": False, "mensaje": "Error al crear la categoría"}

    return {"ok": True, "categoria": result[0], "mensaje": f"Categoría '{nombre}' creada"}


def renombrar_categoria_gasto(anterior_nombre: str, nuevo_nombre: str, tenant_id: str) -> dict:
    """
    Cambia el nombre de una categoría de gasto y actualiza todos los gastos que la usan.
    La categoría 'Otros' está protegida y no puede renombrarse.
    """
    anterior_nombre = anterior_nombre.strip()
    nuevo_nombre = nuevo_nombre.strip()

    # Proteger la categoría 'Otros' de ser renombrada
    if anterior_nombre == "Otros":
        return {"ok": False, "mensaje": "La categoría 'Otros' no puede renombrarse"}

    result = query("""
        UPDATE gastos_categorias
        SET nombre = %s
        WHERE nombre = %s AND tenant_id = %s
        RETURNING id, nombre
    """, (nuevo_nombre, anterior_nombre, tenant_id))

    if not result:
        return {"ok": False, "mensaje": f"Categoría '{anterior_nombre}' no encontrada"}

    # Actualizar también los gastos existentes que usaban el nombre anterior
    execute(
        "UPDATE gastos SET Categoria = %s WHERE Categoria = %s AND Tenant_ID = %s",
        (nuevo_nombre, anterior_nombre, tenant_id)
    )

    return {"ok": True, "categoria": result[0]}


def eliminar_categoria_gasto(nombre: str, tenant_id: str) -> dict:
    """
    Elimina una categoría de gasto del tenant.
    Los gastos que la usaban se reasignan a 'Otros'.
    La categoría 'Otros' está protegida y no puede eliminarse.
    """
    nombre = nombre.strip()

    # Proteger la categoría 'Otros' de ser eliminada
    if nombre == "Otros":
        return {"ok": False, "mensaje": "La categoría 'Otros' no puede eliminarse"}

    # Reasignar gastos existentes a 'Otros' antes de eliminar
    execute(
        "UPDATE gastos SET Categoria = 'Otros' WHERE Categoria = %s AND Tenant_ID = %s",
        (nombre, tenant_id)
    )

    execute(
        "DELETE FROM gastos_categorias WHERE nombre = %s AND tenant_id = %s",
        (nombre, tenant_id)
    )

    return {"ok": True, "categoria_eliminada": nombre}


def get_gastos(
    tenant_id: str,
    desde: date | None = None,
    hasta: date | None = None,
) -> list[dict]:
    """
    Gastos ordenados por día contable descendente. desde/hasta acotan la
    ventana [inclusive, exclusiva) sobre fecha_negocio (día contable canónico,
    NOT NULL con índice idx_gastos_tenant_fecha_negocio); None = abierto.
    Sin filtros el router pasa el mes contable actual.
    """
    sql = (
        "SELECT id, Fecha, Categoria, Descripcion, Monto, Estado, Gasto_Programado_ID "
        "FROM gastos WHERE Tenant_ID = %s AND eliminado_en IS NULL"
    )
    params: list = [tenant_id]
    if desde is not None:
        sql += " AND fecha_negocio >= %s"
        params.append(desde)
    if hasta is not None:
        sql += " AND fecha_negocio < %s"
        params.append(hasta)
    sql += " ORDER BY fecha_negocio DESC, id DESC"
    return query(sql, tuple(params))


def buscar_gastos_paginado(
    tenant_id: str,
    desde: date | None = None,
    hasta: date | None = None,
    pagina: int = 1,
    por_pagina: int = 20,
    busqueda: str | None = None,
    estado: str | None = None,
) -> dict:
    """
    Movimientos de gastos PAGINADOS en servidor para la pestaña Gastos de
    Estadísticas: el histórico completo (?todo=true) puede crecer por años y
    no debe descargarse entero. Ventana [desde, hasta) sobre fecha_negocio;
    ?busqueda filtra descripción/categoría; ?estado whitelisted:
    pagado | pendiente | descartado | todos. Devuelve {gastos, total, pagina,
    por_pagina, total_paginas} con la misma forma de fila que get_gastos.
    """
    pagina = max(1, pagina)
    por_pagina = min(max(1, por_pagina), 100)

    where = "Tenant_ID = %s AND eliminado_en IS NULL"
    params: list = [tenant_id]
    if desde is not None:
        where += " AND fecha_negocio >= %s"
        params.append(desde)
    if hasta is not None:
        where += " AND fecha_negocio < %s"
        params.append(hasta)
    if busqueda and busqueda.strip():
        patron = f"%{busqueda.strip()}%"
        where += " AND (COALESCE(Descripcion, '') ILIKE %s OR COALESCE(Categoria, '') ILIKE %s)"
        params.extend([patron, patron])

    # Misma clasificación de estados que stats.py (evita divergencias entre
    # las tarjetas KPI y la tabla de movimientos).
    if estado == "pendiente":
        where += " AND lower(COALESCE(Estado, '')) = 'pendiente'"
    elif estado == "descartado":
        where += " AND lower(COALESCE(Estado, '')) = 'descartado'"
    elif estado == "pagado":
        where += " AND lower(COALESCE(Estado, '')) NOT IN ('pendiente', 'descartado')"

    total = int(query(f"SELECT COUNT(*) AS total FROM gastos WHERE {where}", tuple(params))[0]["total"] or 0)
    filas = query(
        "SELECT id, Fecha, Categoria, Descripcion, Monto, Estado, Gasto_Programado_ID "
        f"FROM gastos WHERE {where} "
        "ORDER BY fecha_negocio DESC, id DESC LIMIT %s OFFSET %s",
        tuple(params) + (por_pagina, (pagina - 1) * por_pagina)
    )
    return {
        "gastos": filas,
        "total": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
        "total_paginas": max(1, -(-total // por_pagina)),
    }


def insertar_gasto(
    fecha: str,
    categoria: str,
    descripcion: str,
    monto: float,
    tenant_id: str,
    estado: str = "pagado",
    gasto_programado_id: str | None = None
) -> dict:
    """Inserta un nuevo gasto y devuelve el ID creado."""
    cat = categoria.strip()
    desc = descripcion.strip()
    # Dual-write (migración 031): fecha TEXT = copia legada;
    # fecha_negocio DATE = día contable canónico en la zona del negocio.
    filas = query(
        "INSERT INTO gastos (Fecha, fecha_negocio, Categoria, Descripcion, Monto, Tenant_ID, Estado, Gasto_Programado_ID) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (fecha, fecha_negocio_de(fecha, tenant_id), cat, desc, monto, tenant_id, estado, gasto_programado_id)
    )
    return {"ok": True, "id": filas[0]["id"]}


def buscar_gastos(
    tenant_id: str,
    desde: date | None = None,
    hasta: date | None = None,
    categoria: str | None = None,
    texto: str | None = None,
    monto_min: float | None = None,
    monto_max: float | None = None,
    incluir_descartados: bool = False,
    incluir_eliminados: bool = False,
    pagina: int = 1,
    limite: int = 20,
) -> dict:
    """Lista/busca gastos con filtros combinables (fecha del día del negocio,
    categoría, texto en descripción/categoría y rango de monto). Excluye
    descartados y eliminados salvo que se pidan explícitamente."""
    pagina = max(1, int(pagina or 1))
    limite = max(1, min(int(limite or 20), 100))
    where = ["Tenant_ID = %s"]
    params: list = [tenant_id]
    if not incluir_eliminados:
        where.append("eliminado_en IS NULL")
    if not incluir_descartados:
        where.append("lower(COALESCE(Estado, '')) <> 'descartado'")
    if desde is not None:
        where.append("fecha_negocio >= %s")
        params.append(desde)
    if hasta is not None:
        where.append("fecha_negocio <= %s")
        params.append(hasta)
    if categoria and categoria.strip():
        where.append("Categoria ILIKE %s")
        params.append(f"%{categoria.strip()}%")
    if texto and texto.strip():
        where.append("(Descripcion ILIKE %s OR Categoria ILIKE %s)")
        params.extend([f"%{texto.strip()}%", f"%{texto.strip()}%"])
    if monto_min is not None:
        where.append("Monto >= %s")
        params.append(float(monto_min))
    if monto_max is not None:
        where.append("Monto <= %s")
        params.append(float(monto_max))
    clausula = " AND ".join(where)
    total = query(
        f"SELECT COUNT(*) AS c FROM gastos WHERE {clausula}", tuple(params)
    )[0]["c"]
    filas = query(
        f"SELECT id, Fecha, to_char(fecha_negocio, 'YYYY-MM-DD') AS fecha_negocio, "
        f"Categoria, Descripcion, Monto, Estado, Gasto_Programado_ID, "
        f"eliminado_en, eliminado_motivo "
        f"FROM gastos WHERE {clausula} "
        f"ORDER BY fecha_negocio DESC, id DESC LIMIT %s OFFSET %s",
        tuple(params) + (limite, (pagina - 1) * limite),
    )
    gastos = []
    for f in filas:
        item = {
            "id": f["id"],
            "fecha": f.get("fecha_negocio") or f.get("fecha"),
            "fecha_texto": f.get("fecha"),
            "categoria": f.get("categoria"),
            "descripcion": f.get("descripcion"),
            "monto": round(float(f.get("monto") or 0), 2),
            "estado": f.get("estado"),
            "gasto_programado_id": str(f["gasto_programado_id"]) if f.get("gasto_programado_id") else None,
        }
        if f.get("eliminado_en") is not None:
            item["eliminado"] = True
            item["eliminado_motivo"] = f.get("eliminado_motivo")
        gastos.append(item)
    return {
        "gastos": gastos,
        "total": int(total or 0),
        "pagina": pagina,
        "paginas": max(1, -(-int(total or 0) // limite)),
        "limite": limite,
    }


def get_gasto(tenant_id: str, gasto_id: int, incluir_eliminados: bool = False) -> dict | None:
    """Ficha de un gasto por id (mismo tenant). None si no existe."""
    sql = (
        "SELECT id, Fecha, to_char(fecha_negocio, 'YYYY-MM-DD') AS fecha_negocio, "
        "Categoria, Descripcion, Monto, Estado, Gasto_Programado_ID, "
        "eliminado_en, eliminado_motivo "
        "FROM gastos WHERE id = %s AND Tenant_ID = %s"
    )
    if not incluir_eliminados:
        sql += " AND eliminado_en IS NULL"
    filas = query(sql, (gasto_id, tenant_id))
    if not filas:
        return None
    f = filas[0]
    item = {
        "id": f["id"],
        "fecha": f.get("fecha_negocio") or f.get("fecha"),
        "fecha_texto": f.get("fecha"),
        "categoria": f.get("categoria"),
        "descripcion": f.get("descripcion"),
        "monto": round(float(f.get("monto") or 0), 2),
        "estado": f.get("estado"),
        "gasto_programado_id": str(f["gasto_programado_id"]) if f.get("gasto_programado_id") else None,
    }
    if f.get("eliminado_en") is not None:
        item["eliminado"] = True
        item["eliminado_motivo"] = f.get("eliminado_motivo")
    return item


def eliminar_gasto(gasto_id: int, tenant_id: str) -> dict:
    """Elimina un gasto por id (hard delete del gestor)."""
    execute("DELETE FROM gastos WHERE id=%s AND Tenant_ID = %s", (gasto_id, tenant_id))
    return {"ok": True, "id": gasto_id}


def eliminar_gasto_soft(gasto_id: int, tenant_id: str, motivo: str = "") -> dict:
    """Soft delete (MCP): conserva la fila para auditoría pero la excluye de
    listados y cálculos. Idempotente sobre el estado final."""
    filas = query(
        "UPDATE gastos SET eliminado_en = COALESCE(eliminado_en, now()), "
        "eliminado_motivo = COALESCE(NULLIF(%s, ''), eliminado_motivo) "
        "WHERE id = %s AND Tenant_ID = %s RETURNING id, Estado, eliminado_en",
        ((motivo or "").strip(), gasto_id, tenant_id),
    )
    if not filas:
        return {"ok": False, "mensaje": "Gasto no encontrado"}
    return {"ok": True, "id": gasto_id, "estado": "eliminado"}


def descartar_gasto_mcp(gasto_id: int, tenant_id: str) -> dict:
    """Anula un gasto desde MCP (estado 'descartado', reversible en el gestor)."""
    filas = query(
        "UPDATE gastos SET Estado = 'descartado' WHERE id = %s AND Tenant_ID = %s "
        "AND eliminado_en IS NULL RETURNING id, Estado",
        (gasto_id, tenant_id),
    )
    if not filas:
        return {"ok": False, "mensaje": "Gasto no encontrado"}
    return {"ok": True, "id": gasto_id, "estado": filas[0]["estado"]}


def confirmar_gasto(gasto_id: int, tenant_id: str) -> dict:
    """Cambia el estado del gasto a 'pagado'."""
    execute(
        "UPDATE gastos SET Estado = 'pagado' WHERE id = %s AND Tenant_ID = %s",
        (gasto_id, tenant_id)
    )
    return {"ok": True, "id": gasto_id, "estado": "pagado"}


def descartar_gasto(gasto_id: int, tenant_id: str) -> dict:
    """Cambia el estado del gasto a 'descartado'."""
    execute(
        "UPDATE gastos SET Estado = 'descartado' WHERE id = %s AND Tenant_ID = %s",
        (gasto_id, tenant_id)
    )
    return {"ok": True, "id": gasto_id, "estado": "descartado"}


def actualizar_gasto(
    gasto_id: int, monto: float, categoria: str, descripcion: str, tenant_id: str,
    origen: str = "", clave_id: int | None = None,
) -> dict:
    """Actualiza monto, categoría y descripción de un gasto existente.
    El Historial (068) registra TODA edición — la haga el dueño o el agente
    IA ('agente_ia' en origen la atribuye) — con el diff de lo que cambió."""
    viejo = query(
        "SELECT Monto, Categoria, Descripcion FROM gastos "
        "WHERE id = %s AND Tenant_ID = %s AND eliminado_en IS NULL",
        (gasto_id, tenant_id),
    )
    execute(
        "UPDATE gastos SET Monto = %s, Categoria = %s, Descripcion = %s WHERE id = %s AND Tenant_ID = %s",
        (monto, categoria.strip(), descripcion.strip(), gasto_id, tenant_id)
    )

    try:
        from database.actividad import registrar_actividad

        diff: dict = {}
        if viejo:
            v = viejo[0]
            try:
                if round(float(v.get("monto") or 0), 2) != round(float(monto), 2):
                    diff["monto"] = [round(float(v.get("monto") or 0), 2), round(float(monto), 2)]
            except (TypeError, ValueError):
                pass
            if (v.get("categoria") or "") != categoria.strip():
                diff["categoria"] = [v.get("categoria"), categoria.strip()]
            if (v.get("descripcion") or "") != descripcion.strip():
                diff["descripcion"] = [v.get("descripcion"), descripcion.strip()]
        if diff:
            if origen:
                resumen = f"El agente IA editó el gasto #{gasto_id} ({categoria.strip()})"
                diff["origen"] = origen
            else:
                resumen = f"Editó el gasto #{gasto_id} ({categoria.strip()})"
            registrar_actividad(
                tenant_id, "gasto", "gasto", "editar",
                resumen=resumen,
                entidad_id=gasto_id,
                detalle=diff,
                clave_id=clave_id,
            )
    except Exception:
        pass

    return {"ok": True, "id": gasto_id, "monto": monto, "categoria": categoria.strip(), "descripcion": descripcion.strip()}