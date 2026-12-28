# ==============================================================================
# backend/database/variaciones.py
# Variaciones de producto (Fase 2)
# Una variación es una presentación con su PROPIO precio para un mismo
# producto (ej. Sencilla/Doble, S/M/L, Caballero/Dama). Aplica a cualquier
# tipo de producto (stock, servicio o compuesto). En esta fase no consume
# nada extra: solo cambia el precio.
# Extraído de lotes.py — Fase 1/2 del refactor por dominio.
# ==============================================================================

import uuid
from psycopg2.errors import UniqueViolation
from database.conexion import query, get_conn, release_conn
from database.helpers import _resolver_producto_id, ahora_negocio, _parsear_ts, _q, _e
from database.movimientos import registrar_movimiento_inventario
from database.actividad import registrar_actividad
from database.imagenes import borrar_imagen_cloudinary


def _adjuntar_variaciones(filas: list[dict], tenant_id: str) -> None:
    """
    Adjunta las variaciones de cada producto a una lista de filas que ya
    contienen la llave `producto` (nombre). Muta las filas in-place añadiendo
    el campo `variaciones` = [{id, nombre, precio}, ...].

    Los productos sin variaciones quedan con lista vacía (el frontend lo trata
    como "sin selector").
    """
    if not filas:
        return
    variaciones = query("""
        SELECT p.Producto AS producto, v.producto_id, v.id, v.nombre, v.precio, v.foto, v.tamano_cm
        FROM producto_variaciones v
        JOIN productos p ON p.id = v.producto_id
        WHERE p.tenant_id = %s
        ORDER BY p.Producto ASC, v.nombre ASC
    """, (tenant_id,))
    # Suma el stock de los lotes ligados a cada variación (cada variación
    # lleva su propio inventario).
    stocks = query("""
        SELECT l.producto_id AS producto_id, l.variacion_id AS variacion_id,
               SUM(l.Stock_Lote) AS stock
        FROM lotes l
        WHERE l.tenant_id = %s AND l.Estado = 'Activo' AND l.variacion_id IS NOT NULL
        GROUP BY l.producto_id, l.variacion_id
    """, (tenant_id,))
    stock_por_var: dict = {}
    for s in stocks:
        stock_por_var[(s["producto_id"], s["variacion_id"])] = float(s["stock"] or 0)
    por_producto: dict = {}
    for v in variaciones:
        por_producto.setdefault(v["producto"], []).append({
            "id": v["id"],
            "nombre": v["nombre"],
            "precio": float(v["precio"] or 0),
            "foto": v.get("foto") or "",
            # Tamaño propio de la variación (066): pill "X cm" en el catálogo
            # (ej. peluche vendido en 30/40/50 cm). None = sin tamaño.
            "tamano_cm": float(v["tamano_cm"]) if v.get("tamano_cm") is not None else None,
            "stock": stock_por_var.get((v["producto_id"], v["id"]), 0),
        })
    for f in filas:
        f["variaciones"] = por_producto.get(f["producto"], [])


def listar_variaciones_producto(producto: str, tenant_id: str) -> list[dict]:
    """Variaciones de un producto concreto (nombre + precio propio + foto)."""
    pid = _resolver_producto_id(producto, tenant_id)
    if not pid:
        return []
    return query("""
        SELECT v.id, v.nombre, v.precio, v.foto, v.tamano_cm,
               COALESCE((SELECT SUM(l.Stock_Lote) FROM lotes l
                         WHERE l.variacion_id = v.id AND l.Estado='Activo'
                           AND l.tenant_id = v.tenant_id), 0) AS stock
        FROM producto_variaciones v
        WHERE v.producto_id = %s AND v.tenant_id = %s
        ORDER BY v.nombre ASC
    """, (pid, tenant_id))


def crear_variacion(producto: str, nombre: str, precio: float, tenant_id: str, foto: str = "", stock_inicial: float | None = None, costo: float | None = None, tamano_cm: float | None = None) -> dict:
    """
    Crea una variación nueva para un producto.
    Si ya existe una variación con el mismo nombre, devuelve error (UNIQUE).

    Si stock_inicial > 0 y el producto es de tipo 'stock', crea el LOTE de esa
    variación (costo propio opcional; si se omite usa 0) — misma semántica que
    el ALTA de producto, para que una variación agregada en edición pueda nacer
    con stock en lugar de aparecer "Agotado" sin forma de darle inventario.
    """
    producto = (producto or "").strip()
    nombre = (nombre or "").strip()
    if not nombre:
        return {"ok": False, "mensaje": "El nombre de la variación es obligatorio"}

    # Variación + lote inicial + movimiento en UNA transacción: antes el
    # INSERT de la variación committeaba solo y un fallo al crear el lote
    # dejaba la variación sin stock y el reintento chocaba con "ya existe".
    conn = get_conn()
    try:
        pid_row = _q(conn,
            "SELECT id FROM productos WHERE Producto = %s AND tenant_id = %s",
            (producto, tenant_id))
        pid = pid_row[0]["id"] if pid_row else None
        if not pid:
            conn.rollback()
            return {"ok": False, "mensaje": "Producto no encontrado"}
        try:
            result = _q(conn, """
                INSERT INTO producto_variaciones (producto_id, nombre, precio, tenant_id, foto, tamano_cm)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, nombre, precio, foto, tamano_cm
            """, (pid, nombre, float(precio or 0), tenant_id, foto or "",
                  tamano_cm if tamano_cm is not None else None))
        except UniqueViolation:
            conn.rollback()
            return {"ok": False, "mensaje": "Ya existe una variación con ese nombre"}
        if not result:
            conn.rollback()
            return {"ok": False, "mensaje": "Ya existe una variación con ese nombre"}
        v = result[0]

        # Lote inicial de la variación (espejo del ALTA): solo si trae stock y el
        # producto es de tipo stock.
        stock_final = 0
        if float(stock_inicial or 0) > 0:
            tipo_row = _q(conn,
                "SELECT tipo_producto FROM productos WHERE id = %s AND tenant_id = %s",
                (pid, tenant_id))
            es_stock = (tipo_row[0].get("tipo_producto") or "stock") == "stock" if tipo_row else True
            if es_stock:
                stock_final = float(stock_inicial)
                costo_lote = float(costo or 0) or 0
                fecha_var = str(ahora_negocio(tenant_id))
                id_lote_var = str(uuid.uuid4())[:12]
                _e(conn, """
                    INSERT INTO lotes (ID_Lote, Producto, producto_id, Costo, Precio_Venta,
                                       Stock_Lote, Fecha_Entrada, fecha_entrada_ts, Estado, tenant_id, variacion_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'Activo', %s, %s)
                """, (id_lote_var, producto, pid, costo_lote, float(precio or 0),
                      stock_final, fecha_var, _parsear_ts(fecha_var), tenant_id, v["id"]))
                registrar_movimiento_inventario(
                    tenant_id, producto, "entrada", "restock", stock_final,
                    id_lote=id_lote_var, conn=conn,
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)

    # Registro de actividad (062): alta de variación. Best-effort fuera de la
    # transacción: un fallo del feed no debe tumbar la variación ya confirmada.
    try:
        registrar_actividad(
            tenant_id, "producto", "variacion", "crear",
            resumen=f"Creó la variación {nombre} de {producto}",
            entidad_id=v["id"],
            detalle={"precio": round(float(precio or 0), 2),
                     **({"stock_inicial": stock_final} if stock_final else {})},
        )
    except Exception:
        pass
    return {"ok": True, "variacion": {"id": v["id"], "nombre": v["nombre"], "precio": float(v["precio"] or 0), "foto": v.get("foto") or "", "tamano_cm": float(v["tamano_cm"]) if v.get("tamano_cm") is not None else None, "stock": stock_final}}


def actualizar_variacion(variacion_id: int, nombre: str, precio: float, tenant_id: str, foto: str | None = None, tamano_cm: float | None = None) -> dict:
    """Actualiza nombre y/o precio de una variación (validando pertenencia del tenant).
    foto: None = conservar la actual; '' = quitar la foto.
    tamano_cm: None = conservar el actual (mismo patrón que foto)."""
    nombre = (nombre or "").strip()
    if not nombre:
        return {"ok": False, "mensaje": "El nombre de la variación es obligatorio"}
    # Snapshot ANTES del UPDATE: diff para el registro de actividad (062).
    vieja = query(
        "SELECT v.nombre, v.precio, v.foto, v.tamano_cm, p.Producto AS producto "
        "FROM producto_variaciones v JOIN productos p ON p.id = v.producto_id "
        "WHERE v.id = %s AND v.tenant_id = %s",
        (variacion_id, tenant_id)
    )
    a = vieja[0] if vieja else None
    try:
        result = query("""
            UPDATE producto_variaciones
            SET nombre = %s, precio = %s, foto = COALESCE(%s, foto),
                tamano_cm = COALESCE(%s, tamano_cm)
            WHERE id = %s AND tenant_id = %s
            RETURNING id, nombre, precio, foto, tamano_cm
        """, (nombre, float(precio or 0), foto, tamano_cm, variacion_id, tenant_id))
    except UniqueViolation:
        return {"ok": False, "mensaje": "Ya existe una variación con ese nombre"}
    if not result:
        return {"ok": False, "mensaje": "Variación no encontrada"}
    v = result[0]
    # Si la foto cambió (reemplazo o se quitó con foto=''), la anterior ya no
    # está en la fila: se limpia en Cloudinary si ninguna otra tabla la usa.
    if a and foto is not None:
        foto_anterior = (a.get("foto") or "").strip()
        foto_nueva = (v.get("foto") or "").strip()
        if foto_anterior and foto_anterior != foto_nueva and "res.cloudinary.com" in foto_anterior:
            try:
                borrar_imagen_cloudinary(foto_anterior)
            except Exception as e:
                print(f"No se pudo limpiar la foto anterior de la variación: {e}")
    # Registro de actividad (062): diff de lo que cambió.
    try:
        if a:
            diff: dict = {}
            if a["nombre"].strip() != nombre:
                diff["nombre"] = [a["nombre"], nombre]
            if round(float(a["precio"] or 0), 2) != round(float(precio or 0), 2):
                diff["precio"] = [round(float(a["precio"] or 0), 2), round(float(precio or 0), 2)]
            nueva_foto = a["foto"] if foto is None else foto
            if (a["foto"] or "") != (nueva_foto or ""):
                diff["foto"] = [(a["foto"] or "")[:60], (nueva_foto or "")[:60]]
            # Tamaño (066): solo se reporta si llegó un valor nuevo (None = conservar).
            if tamano_cm is not None:
                viejo_t = float(a["tamano_cm"]) if a.get("tamano_cm") is not None else None
                nuevo_t = float(tamano_cm)
                if viejo_t != nuevo_t:
                    diff["tamano_cm"] = [viejo_t, nuevo_t]
            if diff:
                registrar_actividad(
                    tenant_id, "producto", "variacion", "editar",
                    resumen=f"Editó la variación {nombre} de {a['producto']}",
                    entidad_id=variacion_id, detalle=diff,
                )
    except Exception:
        pass
    return {"ok": True, "variacion": {"id": v["id"], "nombre": v["nombre"], "precio": float(v["precio"] or 0), "foto": v.get("foto") or "", "tamano_cm": float(v["tamano_cm"]) if v.get("tamano_cm") is not None else None}}


def eliminar_variacion(variacion_id: int, tenant_id: str) -> dict:
    """Elimina una variación (validando pertenencia del tenant)."""
    # Contexto ANTES del DELETE (el borrado en cascada se lleva los lotes).
    contexto = query("""
        SELECT v.nombre, p.Producto AS producto
        FROM producto_variaciones v JOIN productos p ON p.id = v.producto_id
        WHERE v.id = %s AND v.tenant_id = %s
    """, (variacion_id, tenant_id))
    result = query("""
        DELETE FROM producto_variaciones
        WHERE id = %s AND tenant_id = %s
        RETURNING id
    """, (variacion_id, tenant_id))
    if not result:
        return {"ok": False, "mensaje": "Variación no encontrada"}
    # Registro de actividad (062).
    try:
        if contexto:
            registrar_actividad(
                tenant_id, "producto", "variacion", "eliminar",
                resumen=f"Eliminó la variación {contexto[0]['nombre']} de {contexto[0]['producto']}",
                entidad_id=variacion_id,
            )
    except Exception:
        pass
    return {"ok": True, "id": variacion_id}


def eliminar_variacion_verificada(variacion_id: int, confirmar: bool, tenant_id: str) -> dict:
    """
    Elimina una variación con aviso previo de stock (movida desde
    routers/inventario.py — borrar_variacion_endpoint).

    Si la variación tiene STOCK en sus lotes y no llega confirmar=True, NO
    borra nada: devuelve el aviso {requiere_confirmacion} para que el frontend
    muestre el modal "mover/desvincular o eliminar de todos modos". Con
    confirmar=True se elimina (sus lotes se borran en cascada: el stock
    desaparece a propósito).

    Al eliminar se borra también su foto de Cloudinary (best-effort: si falla,
    la eliminación sigue).
    """
    # Si NO hay confirmación, primero advertir por el stock — aquí NO se borra
    # nada (la foto de Cloudinary se borra solo si realmente se elimina).
    if not confirmar:
        stock_info = query("""
            SELECT COALESCE(SUM(Stock_Lote), 0) AS unidades, COUNT(*) AS lotes
            FROM lotes
            WHERE variacion_id = %s AND tenant_id = %s AND Estado = 'Activo'
        """, (variacion_id, tenant_id))
        if stock_info and (float(stock_info[0]["unidades"] or 0) > 0 or int(stock_info[0]["lotes"] or 0) > 0):
            return {
                "ok": False,
                "requiere_confirmacion": True,
                "unidades": float(stock_info[0]["unidades"] or 0),
                "lotes": int(stock_info[0]["lotes"] or 0),
                "mensaje": "Esta variación tiene stock. Puedes moverlo a otra variación o desvincularlo antes de eliminar, o eliminar de todos modos (su stock desaparecerá del inventario).",
            }

    # Aquí sí se elimina. Primero se borra la fila (para que la URL deje de
    # estar referenciada) y DESPUÉS se destruye su foto en Cloudinary; si se
    # hiciera al revés, la guardia de referencias impediría borrar el asset.
    foto = ""
    try:
        fila = query("SELECT foto FROM producto_variaciones WHERE id=%s AND tenant_id=%s", (variacion_id, tenant_id))
        foto = (fila[0].get("foto") or "").strip() if fila else ""
    except Exception as e:
        print(f"Error leyendo foto de variación: {e}")
    resultado = eliminar_variacion(variacion_id, tenant_id)
    if resultado.get("ok") and foto:
        try:
            borrar_imagen_cloudinary(foto)
        except Exception as e:
            print(f"Error borrando foto de variación en Cloudinary: {e}")
    return resultado
