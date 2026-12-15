# ==============================================================================
# backend/database/mcp_escritura.py
# Escritura básica para claves de nivel 3: crear productos desde borradores.
#
# Reglas:
#   - El único punto de entrada es crear_producto_desde_borrador(datos): los
#     datos vienen de mcp_borradores (guardados por proponer_producto), nunca
#     re-enviados por el agente en la confirmación.
#   - Productos físicos ('stock') y COMPUESTOS con receta ('compuesto').
#     Los servicios quedan fuera (su cobro es otro flujo). Un compuesto se
#     crea con su receta en la MISMA transacción; su stock no se cuenta.
#   - Cada creación queda en registro_actividad con detalle.origen =
#     'agente_ia': el Historial del gestor muestra qué hizo el agente.
#   - validar_datos_producto SÍ acepta visible_en_catalogo (lo usa la
#     importación masiva: un insumo de restaurante NO debe salir al catálogo
#     público). La etiqueta sigue fuera del alcance del agente: el agente crea
#     el producto o platillo y la etiqueta queda pendiente de configurar aparte.
# ==============================================================================

from database import mcp_borradores
from database.conexion import query
from database.productos import actualizar_producto, crear_producto_completo


def _num(valor, campo: str, minimo: float = 0.0) -> float:
    try:
        n = float(valor)
    except (TypeError, ValueError):
        raise ValueError(f"'{campo}' debe ser un número.")
    if n < minimo:
        raise ValueError(f"'{campo}' no puede ser negativo.")
    return n


def _texto(valor) -> str:
    return (str(valor) if valor is not None else "").strip()


def _imagen_segura(valor) -> str:
    """Solo URLs http(s); cualquier otra cosa = 'No hay foto'."""
    url = _texto(valor)
    if url.startswith(("http://", "https://")):
        return url
    return "No hay foto"


_TIPOS_PRODUCTO = ("stock", "compuesto")


def _validar_recetas(valor) -> list[dict]:
    """
    Normaliza la receta de un compuesto: [{material, cantidad}].
    No toca la BD: la existencia y el tipo de cada material se validan en
    proponer() (ahí sí hay tenant) y otra vez en la transacción del alta.
    """
    if valor in (None, ""):
        return []
    if not isinstance(valor, list):
        raise ValueError(
            "'recetas' debe ser una lista de {material, cantidad}."
        )

    limpias: list[dict] = []
    vistos: set[str] = set()
    for i, r in enumerate(valor, start=1):
        if not isinstance(r, dict):
            raise ValueError(
                f"La receta #{i} debe ser un objeto {{material, cantidad}}."
            )
        material = _texto(r.get("material") or r.get("material_id"))
        if not material:
            raise ValueError(
                f"La receta #{i}: falta 'material' (nombre del ingrediente)."
            )
        clave = material.lower()
        if clave in vistos:
            raise ValueError(
                f"El material '{material}' aparece dos veces en la receta: "
                "deja una sola fila."
            )
        vistos.add(clave)
        cantidad = _num(r.get("cantidad"), f"cantidad del material '{material}'")
        if cantidad <= 0:
            raise ValueError(
                f"La receta #{i}: la cantidad de '{material}' debe ser mayor a 0."
            )
        limpias.append({"material": material, "cantidad": cantidad})
    return limpias


def _resolver_materiales_receta(
    tenant_id: str, recetas: list[dict],
) -> tuple[list[dict], str | None]:
    """
    Valida que cada material exista, esté activo y sea FÍSICO (tipo stock).
    Devuelve la receta con el nombre REAL de la BD (tolera mayúsculas) o un
    error listo para el agente. El motor solo descuenta un nivel de receta:
    un compuesto dentro de otro compuesto rompería el cobro.
    """
    resueltas: list[dict] = []
    for r in recetas:
        material = r["material"]
        filas = query(
            "SELECT id, Producto AS producto, tipo_producto FROM productos "
            "WHERE tenant_id = %s AND Estado = 'Activo' "
            "AND lower(Producto) = lower(%s) ORDER BY id LIMIT 2",
            (tenant_id, material),
        )
        if not filas:
            return [], (
                f"El material '{material}' no existe como producto activo. "
                "Créalo primero con proponer_producto (tipo stock) y vuelve a "
                "proponer el platillo."
            )
        if len(filas) > 1:
            return [], (
                f"Hay más de un producto llamado '{material}'. Usa un nombre "
                "distinto o renombra el ingrediente con proponer_edicion "
                "(tipo 'producto', campo 'nombre')."
            )
        fila = filas[0]
        if (fila.get("tipo_producto") or "stock") != "stock":
            return [], (
                f"'{fila['producto']}' es un compuesto: una receta solo lleva "
                "ingredientes físicos (tipo stock), no otros platillos."
            )
        resueltas.append({
            "material": fila["producto"],
            "cantidad": r["cantidad"],
        })
    return resueltas, None


def validar_datos_producto(datos: dict) -> dict:
    """
    Normaliza y valida el borrador. Lanza ValueError con mensaje claro
    (orientado al agente, que debe poder corregirse solo).
    """
    if not isinstance(datos, dict):
        raise ValueError("Datos de producto inválidos.")

    tipo = _texto(datos.get("tipo_producto") or datos.get("tipo")).lower() or "stock"
    if tipo not in _TIPOS_PRODUCTO:
        raise ValueError(
            "Tipo de producto inválido: usa 'stock' (producto físico) o "
            "'compuesto' (platillo/producto con receta)."
        )

    nombre = _texto(datos.get("nombre"))
    if not nombre:
        raise ValueError("Falta el nombre del producto: es el único dato obligatorio.")
    if len(nombre) > 200:
        raise ValueError("El nombre es demasiado largo (máximo 200 caracteres).")

    precio_venta = _num(datos.get("precio_venta"), "precio_venta")
    costo = _num(datos.get("costo") or 0, "costo")
    stock = _num(datos.get("stock") or 0, "stock")

    if tipo == "compuesto":
        if precio_venta <= 0:
            raise ValueError(
                "Un producto compuesto necesita 'precio_venta' mayor a 0 "
                "(es el precio del platillo o producto con receta)."
            )
        stock = 0.0
        fraccionable = False
    else:
        fraccionable = bool(datos.get("fraccionable"))

    recetas = _validar_recetas(datos.get("recetas"))
    if tipo == "stock" and recetas:
        raise ValueError(
            "'recetas' solo aplica a productos compuestos: para un producto "
            "físico usa lotes (precio_venta, costo y stock)."
        )

    descripcion = _texto(datos.get("descripcion"))
    if len(descripcion) > 2000:
        raise ValueError("La descripción es demasiado larga (máximo 2000 caracteres).")

    categoria = datos.get("categoria")
    if isinstance(categoria, str):
        categoria = [c.strip() for c in categoria.split(",") if c.strip()]
    elif isinstance(categoria, list):
        categoria = [_texto(c) for c in categoria if _texto(c)]
    else:
        categoria = []
    categoria = categoria[:5] or ["General"]

    variaciones = datos.get("variaciones") or []
    limpias_var = []
    if not isinstance(variaciones, list):
        raise ValueError("'variaciones' debe ser una lista de {nombre, precio, stock_inicial, costo}.")
    nombres_var: set[str] = set()
    for v in variaciones:
        if not isinstance(v, dict):
            raise ValueError("Cada variación debe ser un objeto {nombre, precio, stock_inicial, costo}.")
        nombre_v = _texto(v.get("nombre"))
        if not nombre_v:
            raise ValueError("Hay una variación sin nombre.")
        if nombre_v.lower() in nombres_var:
            raise ValueError(f"Variación duplicada: '{nombre_v}'.")
        nombres_var.add(nombre_v.lower())
        limpias_var.append({
            "nombre": nombre_v,
            "precio": _num(v.get("precio") or precio_venta, "precio de la variación"),
            "stock_inicial": _num(v.get("stock_inicial") or 0, "stock de la variación"),
            "costo": _num(v.get("costo") or costo, "costo de la variación"),
        })
    if limpias_var and stock:
        raise ValueError(
            "Si defines variaciones, TODO el stock vive por variación: no mezcles "
            "'stock' general con 'variaciones'. Pon el stock en cada variación."
        )

    tamano_cm = None
    if datos.get("tamano_cm") not in (None, ""):
        tamano_cm = _num(datos.get("tamano_cm"), "tamano_cm")

    # Visibilidad: None = "no lo especificó" (crear_producto_completo aplica
    # su default). La importación manda False para los insumos y True para los
    # platillos; el gestor sigue pudiendo cambiarlo después.
    visible = datos.get("visible_en_catalogo")
    visible = bool(visible) if visible is not None else None

    return {
        "tipo_producto": tipo,
        "nombre": nombre,
        "descripcion": descripcion,
        "imagen": _imagen_segura(datos.get("imagen")),
        "costo": costo,
        "precio_venta": precio_venta,
        "stock": stock,
        "categoria": categoria,
        "codigo_interno": _texto(datos.get("codigo_interno")) or None,
        "codigo_barras": _texto(datos.get("codigo_barras")) or None,
        "ubicacion": _texto(datos.get("ubicacion")) or None,
        "sufijo_precio": _texto(datos.get("sufijo_precio"))[:20],
        "fraccionable": fraccionable,
        "tamano_cm": tamano_cm,
        "variaciones": limpias_var,
        "recetas": recetas,
        "visible_en_catalogo": visible,
    }


def _resumen_legible(d: dict) -> str:
    variaciones = d.get("variaciones") or []
    if d.get("tipo_producto") == "compuesto":
        receta = ", ".join(
            f"{r['material']} x{r['cantidad']:g}" for r in (d.get("recetas") or [])
        )
        parts = [
            f"{d['nombre']} — precio ${d['precio_venta']:g}, "
            f"receta: {receta or 'SIN RECETA (no se podrá vender hasta agregarla)'}"
        ]
    else:
        parts = [
            f"{d['nombre']} — precio ${d['precio_venta']:g}, costo ${d['costo']:g}, "
            f"stock {d['stock']:g}, categoría {', '.join(d['categoria'])}"
        ]
    if variaciones:
        parts.append("variaciones: " + "; ".join(
            f"{v['nombre']} (${v['precio']:g}, {v['stock_inicial']:g} u.)" for v in variaciones
        ))
    return " | ".join(parts)


def proponer(tenant_id: str, clave_id: int, datos_crudos: dict) -> dict:
    """Valida y guarda el borrador. Devuelve token + resumen. No toca inventario."""
    try:
        datos = validar_datos_producto(datos_crudos)
    except ValueError as e:
        return {"error": str(e)}

    if datos.get("tipo_producto") == "compuesto":
        # Un upsert silencioso conservaría el tipo viejo del producto y dejaría
        # la receta colgada de un físico: mejor frenar y decir qué hacer.
        existente = query(
            "SELECT id, tipo_producto FROM productos "
            "WHERE tenant_id = %s AND lower(Producto) = lower(%s) LIMIT 1",
            (tenant_id, datos["nombre"]),
        )
        if existente:
            tipo_prev = existente[0].get("tipo_producto") or "stock"
            return {"error": (
                f"Ya existe un producto llamado '{datos['nombre']}' "
                f"(#{existente[0]['id']}, tipo {tipo_prev}). Para un platillo "
                "nuevo usa otro nombre; para cambiar su receta usa "
                "proponer_receta y para su ficha proponer_edicion."
            )}
        if datos["recetas"]:
            recetas, error = _resolver_materiales_receta(tenant_id, datos["recetas"])
            if error:
                return {"error": error}
            datos["recetas"] = recetas

    datos["tipo"] = "crear_producto"  # distingue el borrador de una EDICIÓN
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, datos)
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "producto_propuesto": datos,
        "resumen": _resumen_legible(datos),
        "siguiente_paso": (
            "Nada se ha creado todavía. Llama a confirmar_producto con este "
            "borrador_id para crear el producto real."
        ),
    }


def confirmar(tenant_id: str, datos: dict, clave_id: int | None = None) -> dict:
    """Crea el producto desde el borrador consumido. El Historial queda en
    registrar_actividad (productos.py) con origen 'agente_ia'."""
    if datos.get("tipo") not in (None, "crear_producto"):
        return {
            "error": (
                "Este borrador es una EDICIÓN, no un producto nuevo: "
                "confírmalo con confirmar_edicion."
            )
        }

    try:
        datos = validar_datos_producto(datos)
    except ValueError as e:
        return {"error": f"El borrador ya no es válido: {e}"}

    tipo = datos.get("tipo_producto") or "stock"
    es_compuesto = tipo == "compuesto"

    try:
        resultado = crear_producto_completo(
            producto=datos["nombre"],
            descripcion=datos["descripcion"],
            costo=datos["costo"],
            precio_venta=datos["precio_venta"],
            stock=0 if es_compuesto else datos["stock"],
            imagen=datos["imagen"],
            categoria=datos["categoria"],
            tenant_id=tenant_id,
            codigo_interno=datos["codigo_interno"],
            codigo_barras=datos["codigo_barras"],
            ubicacion=datos["ubicacion"],
            sufijo_precio=datos["sufijo_precio"],
            fraccionable=datos["fraccionable"],
            tamano_cm=datos["tamano_cm"],
            tipo_producto=tipo,
            costo_servicio=datos["costo"] if es_compuesto else None,
            precio_servicio=datos["precio_venta"] if es_compuesto else None,
            variaciones=datos["variaciones"] or None,
            recetas=datos["recetas"] if es_compuesto else None,
            visible_en_catalogo=datos.get("visible_en_catalogo"),
            origen="agente_ia",
            clave_id=clave_id,
        )
    except Exception as e:
        return {"error": f"No se pudo crear el producto: {e}"}

    if not isinstance(resultado, dict) or not resultado.get("ok"):
        mensaje = (resultado or {}).get("mensaje") if isinstance(resultado, dict) else None
        return {"error": f"No se pudo crear el producto: {mensaje or 'error desconocido'}"}

    producto_id = resultado.get("id")
    respuesta = {
        "ok": True,
        "id": producto_id,
        "producto_id": producto_id,
        "tipo": tipo,
        "estado": "Activo",
        "resumen": _resumen_legible(datos),
        "nota": (
            "El producto ya existe en tu inventario y quedó registrado en el "
            "Historial como creado por el agente IA."
        ),
    }
    if es_compuesto:
        respuesta["recetas_creadas"] = len(datos["recetas"])
        respuesta["nota"] = (
            "El platillo/producto compuesto ya existe con su receta y quedó "
            "registrado en el Historial como creado por el agente IA. Su stock "
            "no se cuenta: se calcula con los ingredientes."
        )
        try:
            from database import mcp_recetas
            ficha = mcp_recetas.ver_receta(tenant_id, producto_id)
            if isinstance(ficha, dict) and "error" not in ficha:
                respuesta["disponibilidad_estimada"] = ficha.get("disponibilidad_estimada")
                respuesta["materiales"] = ficha.get("materiales") or []
        except Exception:
            pass
        if not datos["recetas"]:
            respuesta["aviso"] = (
                "El platillo se creó sin receta: no se podrá vender hasta "
                "agregar materiales con proponer_receta."
            )
    return respuesta


# ══════════════════════════════════════════════════════════════════════════════
# EDICIONES (nivel 3): proponer_edicion → confirmar_edicion.
#
# MISMO patrón que la creación: proponer valida, lee los valores VIEJOS del
# server (nunca del agente) y guarda el diff antes→después en el borrador;
# confirmar aplica SOLO lo guardado. Cada edición queda en registro_actividad
# con atribución "El agente IA editó..." (068: productos, ventas y gastos).
#
# Alcance a propósito (lo que el agente puede tocar sin corromper el negocio):
#   producto → descripción, nombre, precio de venta (en un compuesto es su
#              precio_servicio), costo (solo con permiso ver_costos y NUNCA en
#              compuestos), estado, visibilidad, tamaño, códigos, ubicación,
#              categorías y VARIACIONES (precio/nombre de las existentes y
#              creación de nuevas con su stock inicial). NUNCA imagen (binario)
#              ni recetas: la receta se edita con proponer_receta. Las
#              variaciones no se BORRAN todavía (destruyen sus lotes; se
#              añadirá un flujo con borrador + aviso de stock + confirmación).
#   venta    → fecha, cantidad, precio. Los totales y el stock se recalculan
#              en el server (actualizar_venta ya maneja PEPS y compuestos).
#   gasto    → monto, categoría, descripción.
# ══════════════════════════════════════════════════════════════════════════════

_TIPOS_EDICION = ("producto", "venta", "gasto")

_CAMPOS_PRODUCTO = (
    "nombre", "descripcion", "precio_venta", "costo", "estado",
    "visible_en_catalogo", "tamano_cm", "codigo_interno", "codigo_barras",
    "ubicacion", "categoria", "variaciones", "variaciones_nuevas",
)
_CAMPOS_VENTA = (
    "fecha", "cantidad", "precio_real", "costo_unitario",
    "producto_id", "producto", "variacion",
)
_CAMPOS_GASTO = ("monto", "categoria", "descripcion")

_ESTADOS_PRODUCTO = ("Activo", "Inactivo")


def _fmt_valor(v) -> str:
    if v is None or v == "":
        return "(vacío)"
    if isinstance(v, bool):
        return "Sí" if v else "No"
    if isinstance(v, float):
        return f"{v:g}"
    s = str(v)
    return s if len(s) <= 60 else s[:57] + "…"


def _diff_legible(diff: dict) -> str:
    """'campo: antes → después | campo2: ...' — lo que verá el dueño al revisar."""
    return " | ".join(f"{c}: {_fmt_valor(a)} → {_fmt_valor(d)}" for c, (a, d) in diff.items())


def _lista_categoria(valor) -> list[str]:
    if isinstance(valor, str):
        return [c.strip() for c in valor.split(",") if c.strip()]
    if isinstance(valor, list):
        return [_texto(c) for c in valor if _texto(c)]
    raise ValueError("'categoria' debe ser una lista de nombres o un texto separado por comas.")


def _producto_actual(tenant_id: str, producto_id: int) -> dict | None:
    """Fila ACTUAL del producto activo (físico o compuesto) + costo/precio del
    lote más reciente + precio de compuesto + categorías vigentes. None si no
    existe o no es del tenant."""
    filas = query(
        """
        SELECT p.id, p.Producto AS producto, COALESCE(p.Descripcion, '') AS descripcion,
               COALESCE(p.Imagen, 'No hay foto') AS imagen, COALESCE(p.Estado, 'Activo') AS estado,
               p.codigo_interno, p.codigo_barras, p.ubicacion, p.visible_en_catalogo,
               COALESCE(p.sufijo_precio, '') AS sufijo_precio,
               COALESCE(p.fraccionable, false) AS fraccionable, p.tamano_cm,
               COALESCE(p.tipo_producto, 'stock') AS tipo_producto,
               COALESCE(p.precio_servicio, 0) AS precio_servicio,
               (SELECT l.Costo FROM lotes l WHERE l.producto_id = p.id
                  AND l.tenant_id = p.tenant_id AND l.Estado = 'Activo'
                  ORDER BY l.Fecha_Entrada DESC LIMIT 1) AS costo_lote,
               (SELECT l.Precio_Venta FROM lotes l WHERE l.producto_id = p.id
                  AND l.tenant_id = p.tenant_id AND l.Estado = 'Activo'
                  ORDER BY l.Fecha_Entrada DESC LIMIT 1) AS precio_lote,
               COALESCE((SELECT array_agg(c.nombre ORDER BY c.nombre)
                         FROM producto_categorias pc
                         JOIN categorias c ON c.id = pc.categoria_id
                         WHERE pc.producto_id = p.id), '{}') AS categorias
        FROM productos p
        WHERE p.id = %s AND p.tenant_id = %s
          AND p.Estado = 'Activo'
          AND p.tipo_producto IN ('stock', 'compuesto')
        """,
        (producto_id, tenant_id),
    )
    return filas[0] if filas else None


def _variaciones_actuales(tenant_id: str, producto_id: int) -> list[dict]:
    """Variaciones vigentes del producto con su precio y stock por lotes.
    Base del diff antes→después de las ediciones por variación."""
    filas = query(
        """
        SELECT v.id, v.nombre, v.precio, v.tamano_cm,
               COALESCE((SELECT SUM(l.Stock_Lote) FROM lotes l
                         WHERE l.variacion_id = v.id AND l.Estado = 'Activo'
                           AND l.tenant_id = v.tenant_id), 0) AS stock
        FROM producto_variaciones v
        WHERE v.producto_id = %s AND v.tenant_id = %s
        ORDER BY v.nombre ASC
        """,
        (producto_id, tenant_id),
    )
    return [
        {
            "id": f["id"],
            "nombre": f["nombre"],
            "precio": round(float(f["precio"] or 0), 2),
            "tamano_cm": (
                float(f["tamano_cm"]) if f.get("tamano_cm") is not None else None
            ),
            "stock": _num_simple(f.get("stock")) or 0,
        }
        for f in filas
    ]


def _validar_variaciones_edicion(
    lista, actuales: list[dict], producto: str,
) -> list[dict]:
    """Normaliza [{nombre, precio?, nuevo_nombre?, tamano_cm?}] contra las
    variaciones que YA existen. Solo toca datos; no escribe nada."""
    if not isinstance(lista, list) or not lista:
        raise ValueError(
            "'variaciones' debe ser una lista de {nombre, precio} con "
            "variaciones que ya existen (para crear una usa 'variaciones_nuevas')."
        )
    por_nombre = {v["nombre"].strip().lower(): v for v in actuales}
    opciones = ", ".join(f"'{v['nombre']}'" for v in actuales) or "(ninguna)"
    vistas: set[str] = set()
    out: list[dict] = []
    for v in lista:
        if not isinstance(v, dict):
            raise ValueError("Cada variación a editar debe ser un objeto {nombre, precio}.")
        nombre = _texto(v.get("nombre"))
        if not nombre:
            raise ValueError("Hay una variación sin nombre.")
        clave = nombre.lower()
        if clave in vistas:
            raise ValueError(f"Variación repetida: '{nombre}'.")
        vistas.add(clave)
        actual = por_nombre.get(clave)
        if actual is None:
            raise ValueError(
                f"La variación '{nombre}' no existe para '{producto}'. Para "
                f"crearla usa 'variaciones_nuevas'. Existentes: {opciones}."
            )
        precio = (
            actual["precio"] if v.get("precio") in (None, "")
            else _num(v.get("precio"), f"precio de la variación {nombre}")
        )
        nuevo_nombre = _texto(v.get("nuevo_nombre")) or actual["nombre"]
        if nuevo_nombre.lower() != clave and nuevo_nombre.lower() in por_nombre:
            raise ValueError(f"Ya existe una variación llamada '{nuevo_nombre}'.")
        tamano = actual["tamano_cm"]
        if "tamano_cm" in v:
            tamano = (
                None if v["tamano_cm"] in (None, "")
                else _num(v["tamano_cm"], "tamano_cm de la variación")
            )
        out.append({
            "id": actual["id"],
            "nombre": actual["nombre"],
            "nuevo_nombre": nuevo_nombre,
            "precio_antes": actual["precio"],
            "precio": precio,
            "tamano_cm": tamano,
        })
    return out


def _validar_variaciones_nuevas(
    lista, actuales: list[dict], producto: str, es_compuesto: bool,
) -> list[dict]:
    """Normaliza [{nombre, precio, stock_inicial?, costo?, tamano_cm?}] para
    CREAR variaciones en un producto que ya existe. El stock inicial crea el
    lote de esa presentación (misma semántica que el alta del gestor)."""
    if not isinstance(lista, list) or not lista:
        raise ValueError(
            "'variaciones_nuevas' debe ser una lista de {nombre, precio, "
            "stock_inicial, costo}."
        )
    existentes = {v["nombre"].strip().lower() for v in actuales}
    vistas: set[str] = set()
    out: list[dict] = []
    for v in lista:
        if not isinstance(v, dict):
            raise ValueError(
                "Cada variación nueva debe ser un objeto {nombre, precio, "
                "stock_inicial, costo}."
            )
        nombre = _texto(v.get("nombre"))
        if not nombre:
            raise ValueError("Hay una variación nueva sin nombre.")
        clave = nombre.lower()
        if clave in existentes:
            raise ValueError(
                f"La variación '{nombre}' ya existe para '{producto}': edítala "
                "en 'variaciones' en vez de crearla."
            )
        if clave in vistas:
            raise ValueError(f"Variación nueva repetida: '{nombre}'.")
        vistas.add(clave)
        precio = _num(v.get("precio"), f"precio de la variación {nombre}")
        if precio <= 0:
            raise ValueError(
                f"La variación '{nombre}' necesita un precio mayor a 0."
            )
        stock = _num(v.get("stock_inicial") or 0, f"stock de la variación {nombre}")
        costo = _num(v.get("costo") or 0, f"costo de la variación {nombre}")
        if es_compuesto and stock > 0:
            raise ValueError(
                f"'{producto}' es un compuesto: no tiene stock propio, así que "
                f"la variación '{nombre}' no lleva stock_inicial (su "
                "disponibilidad sale de la receta, con proponer_receta)."
            )
        tamano = None
        if v.get("tamano_cm") not in (None, ""):
            tamano = _num(v["tamano_cm"], "tamano_cm de la variación")
        out.append({
            "nombre": nombre,
            "precio": precio,
            "stock_inicial": stock,
            "costo": costo,
            "tamano_cm": tamano,
        })
    return out


def _venta_actual(tenant_id: str, venta_id: int) -> dict | None:
    filas = query(
        "SELECT id, Producto AS producto, producto_id, Fecha AS fecha, fecha_ts, "
        "Cantidad AS cantidad, Precio_Real AS precio_real, "
        "Costo_Unitario AS costo_unitario, tipo_producto, variacion, "
        "COALESCE(descripcion, '') AS descripcion, categoria, "
        "Precio_Lista AS precio_lista, ID_Lote AS id_lote, n_ticket "
        "FROM ventas WHERE id = %s AND tenant_id = %s "
        "AND estado != 'Inactivo'",
        (venta_id, tenant_id),
    )
    return filas[0] if filas else None


def _gasto_actual(tenant_id: str, gasto_id: int) -> dict | None:
    filas = query(
        "SELECT id, Monto AS monto, Categoria AS categoria, "
        "COALESCE(Descripcion, '') AS descripcion "
        "FROM gastos WHERE id = %s AND Tenant_ID = %s AND eliminado_en IS NULL",
        (gasto_id, tenant_id),
    )
    return filas[0] if filas else None


def proponer_edicion(
    tenant_id: str, clave_id: int, tipo: str, entidad_id: int,
    cambios: dict, con_costos: bool = False,
) -> dict:
    """
    Valida la edición, calcula el diff antes→después leyendo la base y guarda
    el borrador. NO toca nada todavía. Devuelve token + diff legible.
    """
    tipo = (tipo or "").strip().lower()
    if tipo not in _TIPOS_EDICION:
        return {"error": f"Tipo inválido: '{tipo}'. Usa 'producto', 'venta' o 'gasto'."}
    if not isinstance(cambios, dict) or not cambios:
        return {"error": "Envía al menos un campo a editar en 'cambios'."}
    try:
        entidad_id = int(entidad_id)
    except (TypeError, ValueError):
        return {"error": "El id de la entidad debe ser un número."}

    if tipo == "producto":
        resultado = _proponer_edicion_producto(tenant_id, entidad_id, cambios, con_costos)
    elif tipo == "venta":
        resultado = _proponer_edicion_venta(tenant_id, entidad_id, cambios, con_costos)
    else:
        resultado = _proponer_edicion_gasto(tenant_id, entidad_id, cambios)

    if "error" in resultado:
        return resultado

    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, resultado["datos"])
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": tipo,
        "entidad_id": entidad_id,
        "cambios_propuestos": resultado["diff"],
        "resumen": resultado["resumen"],
        "siguiente_paso": (
            "Nada se ha editado todavía. Llama a confirmar_edicion con este "
            "borrador_id para aplicar los cambios reales."
        ),
    }


def _proponer_edicion_producto(
    tenant_id: str, producto_id: int, cambios: dict, con_costos: bool,
) -> dict:
    actual = _producto_actual(tenant_id, producto_id)
    if actual is None:
        return {"error": f"No existe un producto activo con id {producto_id}."}

    es_compuesto = (actual.get("tipo_producto") or "stock") == "compuesto"

    desconocidos = set(cambios) - set(_CAMPOS_PRODUCTO)
    if desconocidos:
        return {"error": (
            f"Campos no editables por el agente: {', '.join(sorted(desconocidos))}. "
            f"Permitidos: {', '.join(_CAMPOS_PRODUCTO)}."
        )}
    if es_compuesto and "costo" in cambios:
        return {"error": (
            "El costo de un compuesto se calcula de su receta: para cambiarlo "
            "edita los materiales con proponer_receta."
        )}
    if "costo" in cambios and not con_costos:
        return {"error": (
            "Editar el costo requiere el permiso 'ver costos': pídele al "
            "dueño que lo active en esta clave."
        )}

    # Variaciones: un producto con tamaños/presentaciones tiene un precio y un
    # stock POR variación. Editar 'precio_venta' ahí reescribiría el precio de
    # TODOS sus lotes y aplanaría los tamaños, así que se rechaza y se guía a
    # 'variaciones' (precio/nombre de las existentes) y 'variaciones_nuevas'.
    variaciones_actuales = _variaciones_actuales(tenant_id, producto_id)
    if variaciones_actuales and "precio_venta" in cambios and not es_compuesto:
        nombres = ", ".join(f"'{v['nombre']}'" for v in variaciones_actuales)
        return {"error": (
            f"'{actual['producto']}' tiene variaciones ({nombres}) y cada una "
            "tiene su propio precio: no edites 'precio_venta' (cambiaría el "
            "precio de TODOS sus lotes). Edita cada precio en 'variaciones': "
            "[{nombre: 'Grande', precio: 250}]."
        )}

    base = {
        "producto": actual["producto"],
        "descripcion": actual["descripcion"],
        "imagen": actual["imagen"],
        "estado": actual["estado"],
        "categorias": list(actual["categorias"]) if actual["categorias"] else ["General"],
        "tipo_producto": actual.get("tipo_producto") or "stock",
        "costo_lote": _num_simple(actual.get("costo_lote")),
        "precio_lote": _num_simple(actual.get("precio_lote")),
        "precio_servicio": _num_simple(actual.get("precio_servicio")),
    }
    # El precio vigente de un compuesto vive en precio_servicio (no hay lote).
    precio_actual = base["precio_servicio"] if es_compuesto else base["precio_lote"]

    resueltos: dict = {}
    diff: dict = {}
    variaciones_editadas: list[dict] = []
    variaciones_nuevas: list[dict] = []

    try:
        if "nombre" in cambios:
            nombre = _texto(cambios["nombre"])
            if not nombre:
                return {"error": "El nombre no puede quedar vacío."}
            if len(nombre) > 200:
                return {"error": "El nombre es demasiado largo (máximo 200 caracteres)."}
            resueltos["nombre"] = nombre
        if "descripcion" in cambios:
            desc = _texto(cambios["descripcion"])
            if len(desc) > 2000:
                return {"error": "La descripción es demasiado larga (máximo 2000 caracteres)."}
            resueltos["descripcion"] = desc
        if "precio_venta" in cambios:
            resueltos["precio_venta"] = _num(cambios["precio_venta"], "precio_venta")
        if "costo" in cambios:
            resueltos["costo"] = _num(cambios["costo"], "costo")
        if "estado" in cambios:
            estado = _texto(cambios["estado"]).capitalize()
            if estado not in _ESTADOS_PRODUCTO:
                return {"error": f"Estado inválido: usa 'Activo' o 'Inactivo'."}
            resueltos["estado"] = estado
        if "visible_en_catalogo" in cambios:
            resueltos["visible_en_catalogo"] = bool(cambios["visible_en_catalogo"])
        if "tamano_cm" in cambios:
            v = cambios["tamano_cm"]
            resueltos["tamano_cm"] = None if v in (None, "") else _num(v, "tamano_cm")
        for campo in ("codigo_interno", "codigo_barras", "ubicacion"):
            if campo in cambios:
                resueltos[campo] = _texto(cambios[campo])
        if "categoria" in cambios:
            cats = _lista_categoria(cambios["categoria"])
            if len(cats) > 5:
                return {"error": "Máximo 5 categorías por producto."}
            resueltos["categoria"] = cats or ["General"]
        if "variaciones" in cambios:
            variaciones_editadas = _validar_variaciones_edicion(
                cambios["variaciones"], variaciones_actuales, actual["producto"]
            )
        if "variaciones_nuevas" in cambios:
            variaciones_nuevas = _validar_variaciones_nuevas(
                cambios["variaciones_nuevas"], variaciones_actuales,
                actual["producto"], es_compuesto,
            )
    except ValueError as e:
        return {"error": str(e)}

    # ── Diff antes→después (solo lo que de verdad cambia) ──
    pares = {
        "nombre": (base["producto"], resueltos.get("nombre")),
        "descripcion": (base["descripcion"], resueltos.get("descripcion")),
        "estado": (base["estado"], resueltos.get("estado")),
        "precio_venta": (precio_actual, resueltos.get("precio_venta")),
        "costo": (base["costo_lote"], resueltos.get("costo")),
        "visible_en_catalogo": (bool(actual["visible_en_catalogo"]), resueltos.get("visible_en_catalogo")),
        "tamano_cm": (float(actual["tamano_cm"]) if actual["tamano_cm"] is not None else None,
                      resueltos.get("tamano_cm")),
        "codigo_interno": (actual["codigo_interno"], resueltos.get("codigo_interno")),
        "codigo_barras": (actual["codigo_barras"], resueltos.get("codigo_barras")),
        "ubicacion": (actual["ubicacion"], resueltos.get("ubicacion")),
        "categoria": (base["categorias"], resueltos.get("categoria")),
    }
    for campo, (antes, despues) in pares.items():
        if despues is None or campo not in resueltos:
            continue
        if _round_cmp(antes, despues):
            continue
        diff[campo] = [antes, despues]

    # Variaciones: el diff se ve igual de legible que el resto ("Grande
    # (precio): 350 → 400") y el dueño aprueba exactamente lo que se aplicará.
    for v in variaciones_editadas:
        if v["nombre"].strip().lower() != v["nuevo_nombre"].strip().lower():
            diff[f"variación {v['nombre']} (nombre)"] = [v["nombre"], v["nuevo_nombre"]]
        if round(v["precio"] or 0, 2) != round(v["precio_antes"] or 0, 2):
            diff[f"variación {v['nombre']} (precio)"] = [v["precio_antes"], v["precio"]]
    for v in variaciones_nuevas:
        detalle = f"${v['precio']:g}"
        if v["stock_inicial"] > 0:
            detalle += f" · {v['stock_inicial']:g} u."
        if v["costo"] > 0:
            detalle += f" · costo ${v['costo']:g}"
        diff[f"variación nueva {v['nombre']}"] = [None, detalle]

    if not diff:
        return {"error": "Nada que editar: los valores nuevos son iguales a los actuales."}

    return {
        "datos": {
            "tipo": "editar_producto",
            "entidad_id": producto_id,
            "base": base,
            "cambios": resueltos,
            "variaciones": variaciones_editadas,
            "variaciones_nuevas": variaciones_nuevas,
        },
        "diff": diff,
        "resumen": f"Edición de {base['producto']}: {_diff_legible(diff)}",
    }


def _proponer_edicion_venta(
    tenant_id: str, venta_id: int, cambios: dict, con_costos: bool = False,
) -> dict:
    actual = _venta_actual(tenant_id, venta_id)
    if actual is None:
        return {"error": f"No existe una venta activa con id {venta_id}."}

    desconocidos = set(cambios) - set(_CAMPOS_VENTA)
    if desconocidos:
        return {"error": (
            f"Campos no editables en una venta: {', '.join(sorted(desconocidos))}. "
            f"Permitidos: {', '.join(_CAMPOS_VENTA)}."
        )}

    fecha = _texto(actual.get("fecha"))
    cantidad = _stock_simple(actual.get("cantidad"))
    precio = _num_simple(actual.get("precio_real"))
    costo = _num_simple(actual.get("costo_unitario"))
    diff: dict = {}

    if "costo_unitario" in cambios:
        if not con_costos:
            return {"error": (
                "Editar el costo_unitario requiere el permiso 'ver costos': "
                "pídele al dueño que lo active en esta clave."
            )}
        if (actual.get("tipo_producto") or "stock") == "compuesto":
            return {"error": (
                "El costo de un compuesto se calcula con su receta: no se edita "
                "directo (cambia los materiales con proponer_receta)."
            )}

    try:
        if "fecha" in cambios:
            nueva = _texto(cambios["fecha"])
            from database.helpers import _parsear_ts
            _parsear_ts(nueva)  # valida el formato ANTES de guardar el borrador
            resueltos_fecha = nueva
        else:
            resueltos_fecha = fecha
        if "cantidad" in cambios:
            resueltos_cant = _stock_simple(cambios["cantidad"])
            if resueltos_cant is None:
                return {"error": "La cantidad debe ser un número."}
            if resueltos_cant <= 0:
                return {"error": "La cantidad debe ser mayor a 0."}
        else:
            resueltos_cant = cantidad
        if "precio_real" in cambios:
            resueltos_precio = _num(cambios["precio_real"], "precio_real")
        else:
            resueltos_precio = precio
        if "costo_unitario" in cambios:
            resueltos_costo = _num(cambios["costo_unitario"], "costo_unitario")
        else:
            resueltos_costo = costo
    except ValueError as e:
        return {"error": str(e)}

    # ── Cambio de producto/variación: se resuelve contra la BD (nunca un id
    # inventado). El motor de ventas hará la transacción única que devuelve el
    # stock del renglón viejo y consume el nuevo bajo la misma orden/ticket.
    viejo_pid = actual.get("producto_id")
    viejo_prod = actual.get("producto")
    viejo_tipo = actual.get("tipo_producto") or "stock"
    viejo_var = (actual.get("variacion") or "").strip() or None
    producto_nuevo = None
    variacion_nueva = viejo_var

    if "producto_id" in cambios and "producto" in cambios:
        return {"error": "Envía producto_id O producto (nombre exacto), no ambos."}

    if "producto_id" in cambios or "producto" in cambios:
        if "producto_id" in cambios:
            try:
                pid_nuevo = int(cambios["producto_id"])
            except (TypeError, ValueError):
                return {"error": "El producto_id debe ser un número."}
            filas = query(
                "SELECT id, Producto AS producto, COALESCE(tipo_producto,'stock') AS tipo_producto, "
                "COALESCE(Estado,'Activo') AS estado FROM productos "
                "WHERE id = %s AND tenant_id = %s",
                (pid_nuevo, tenant_id),
            )
        else:
            nombre_nuevo = _texto(cambios["producto"])
            if not nombre_nuevo:
                return {"error": "El nombre del producto no puede ir vacío."}
            filas = query(
                "SELECT id, Producto AS producto, COALESCE(tipo_producto,'stock') AS tipo_producto, "
                "COALESCE(Estado,'Activo') AS estado FROM productos "
                "WHERE lower(Producto) = lower(%s) AND tenant_id = %s",
                (nombre_nuevo, tenant_id),
            )
        if not filas:
            return {"error": "No existe el producto indicado en el inventario."}
        p = filas[0]
        if p.get("estado") != "Activo":
            return {"error": f"'{p['producto']}' está inactivo: no se puede usar en una venta."}
        if p.get("tipo_producto") not in ("stock", "compuesto"):
            return {"error": "Solo se puede cambiar a un producto de stock o compuesto."}
        producto_nuevo = p
    elif "variacion" in cambios:
        # Cambiar solo la presentación del mismo producto también requiere
        # devolver/consumir stock, así que entra por el mismo motor.
        filas = query(
            "SELECT id, Producto AS producto, COALESCE(tipo_producto,'stock') AS tipo_producto, "
            "COALESCE(Estado,'Activo') AS estado FROM productos "
            "WHERE id = %s AND tenant_id = %s",
            (viejo_pid, tenant_id),
        )
        producto_nuevo = filas[0] if filas else None

    swap = False
    if producto_nuevo is not None:
        if "variacion" in cambios:
            variacion_nueva = _texto(cambios.get("variacion")) or None
        elif producto_nuevo["id"] != viejo_pid:
            variacion_nueva = None  # producto nuevo: la variación se pide explícita
        # Validar variaciones del producto destino
        vars_dest = query(
            "SELECT nombre FROM producto_variaciones WHERE producto_id = %s AND tenant_id = %s",
            (producto_nuevo["id"], tenant_id),
        )
        nombres_var = [v["nombre"] for v in vars_dest]
        if nombres_var:
            if not variacion_nueva:
                return {"error": (
                    f"'{producto_nuevo['producto']}' tiene variaciones "
                    f"({', '.join(nombres_var)}): indica 'variacion'."
                )}
            match = next((n for n in nombres_var if n.lower() == variacion_nueva.lower()), None)
            if not match:
                return {"error": (
                    f"La variación '{variacion_nueva}' no existe para "
                    f"'{producto_nuevo['producto']}'. Existentes: {', '.join(nombres_var)}."
                )}
            variacion_nueva = match
        elif variacion_nueva and "variacion" in cambios:
            return {"error": f"'{producto_nuevo['producto']}' no tiene variaciones: quita 'variacion'."}
        if producto_nuevo["tipo_producto"] == "compuesto" and variacion_nueva:
            # mcp_cobro acepta la variación del compuesto solo si existe; aquí
            # la validación profunda de receta la hace el motor al confirmar.
            pass
        swap = bool(
            producto_nuevo["id"] != viejo_pid
            or (variacion_nueva or None) != viejo_var
        )

    if _round_cmp(cantidad, resueltos_cant) is False:
        diff["cantidad"] = [cantidad, resueltos_cant]
    if _round_cmp(precio, resueltos_precio) is False:
        diff["precio_real"] = [precio, resueltos_precio]
    if _round_cmp(costo, resueltos_costo) is False:
        diff["costo_unitario"] = [costo, resueltos_costo]
    from database.helpers import fecha_negocio_de
    try:
        if fecha_negocio_de(fecha, tenant_id) != fecha_negocio_de(resueltos_fecha, tenant_id):
            diff["fecha"] = [fecha, resueltos_fecha]
    except Exception:
        diff["fecha"] = [fecha, resueltos_fecha]

    if swap and producto_nuevo is not None:
        if producto_nuevo["id"] != viejo_pid:
            diff["producto"] = [viejo_prod, producto_nuevo["producto"]]
        if (variacion_nueva or None) != viejo_var:
            diff["variacion"] = [viejo_var, variacion_nueva]
        diff["stock"] = [
            f"devuelve {cantidad:g} u. del renglón original ({viejo_prod})",
            f"descuenta PEPS de '{producto_nuevo['producto']}' por {resueltos_cant:g} u.",
        ]

    if not diff:
        return {"error": "Nada que editar: los valores nuevos son iguales a los actuales."}

    datos_borrador = {
        "tipo": "editar_venta",
        "entidad_id": venta_id,
        "producto": actual.get("producto"),
        "costo_unitario": _num_simple(actual.get("costo_unitario")),
        "datos": {
            "fecha": resueltos_fecha,
            "cantidad": resueltos_cant,
            "precio_real": resueltos_precio,
            "costo_unitario": resueltos_costo,
        },
        "anteriores": {
            "fecha": fecha,
            "cantidad": cantidad,
            "precio_real": precio,
            "costo_unitario": costo,
        },
    }
    if swap and producto_nuevo is not None:
        datos_borrador["producto_nuevo_id"] = producto_nuevo["id"]
        datos_borrador["producto_nuevo"] = producto_nuevo["producto"]
        datos_borrador["variacion_nueva"] = variacion_nueva
        datos_borrador["swap_producto"] = True

    return {
        "datos": datos_borrador,
        "diff": diff,
        "resumen": f"Edición de la venta #{venta_id} ({actual.get('producto')}): {_diff_legible(diff)}",
    }


def _proponer_edicion_gasto(tenant_id: str, gasto_id: int, cambios: dict) -> dict:
    actual = _gasto_actual(tenant_id, gasto_id)
    if actual is None:
        return {"error": f"No existe un gasto con id {gasto_id}."}

    desconocidos = set(cambios) - set(_CAMPOS_GASTO)
    if desconocidos:
        return {"error": (
            f"Campos no editables en un gasto: {', '.join(sorted(desconocidos))}. "
            f"Permitidos: {', '.join(_CAMPOS_GASTO)}."
        )}

    monto = _num_simple(actual.get("monto"))
    categoria = actual.get("categoria") or ""
    descripcion = actual.get("descripcion") or ""
    diff: dict = {}

    try:
        resueltos_monto = _num(cambios["monto"], "monto") if "monto" in cambios else monto
        resueltos_cat = _texto(cambios["categoria"]) if "categoria" in cambios else categoria
        resueltos_desc = _texto(cambios["descripcion"]) if "descripcion" in cambios else descripcion
    except ValueError as e:
        return {"error": str(e)}
    if not resueltos_cat:
        return {"error": "El gasto necesita una categoría."}

    if _round_cmp(monto, resueltos_monto) is False:
        diff["monto"] = [monto, resueltos_monto]
    if resueltos_cat != categoria:
        diff["categoria"] = [categoria, resueltos_cat]
    if resueltos_desc != descripcion:
        diff["descripcion"] = [descripcion, resueltos_desc]

    if not diff:
        return {"error": "Nada que editar: los valores nuevos son iguales a los actuales."}

    return {
        "datos": {
            "tipo": "editar_gasto",
            "entidad_id": gasto_id,
            "datos": {
                "monto": resueltos_monto,
                "categoria": resueltos_cat,
                "descripcion": resueltos_desc,
            },
            "anteriores": {
                "monto": monto,
                "categoria": categoria,
                "descripcion": descripcion,
            },
        },
        "diff": diff,
        "resumen": f"Edición del gasto #{gasto_id}: {_diff_legible(diff)}",
    }


def _round_cmp(a, b) -> bool:
    """True si 'iguales' para efectos de diff (floats redondeados a 2 dec)."""
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return round(float(a), 2) == round(float(b), 2)
    return a == b


def _num_simple(valor) -> float | None:
    try:
        return round(float(valor), 2) if valor is not None else None
    except (TypeError, ValueError):
        return None


def _stock_simple(valor) -> float | None:
    try:
        return float(valor) if valor is not None else None
    except (TypeError, ValueError):
        return None


def confirmar_edicion(tenant_id: str, datos: dict, clave_id: int | None = None) -> dict:
    """Aplica la edición guardada en el borrador consumido. Cada edición
    queda en el Historial con atribución 'El agente IA editó...' (068)."""
    tipo = datos.get("tipo")
    if tipo == "crear_producto":
        return {"error": "Este borrador es una CREACIÓN: confírmalo con confirmar_producto."}
    if tipo == "editar_producto":
        return _confirmar_edicion_producto(tenant_id, datos, clave_id=clave_id)
    if tipo == "editar_venta":
        return _confirmar_edicion_venta(tenant_id, datos, clave_id=clave_id)
    if tipo == "editar_gasto":
        return _confirmar_edicion_gasto(tenant_id, datos, clave_id=clave_id)
    return {"error": "Borrador de edición desconocido."}


def _aplicar_variaciones(tenant_id: str, datos: dict) -> dict:
    """Aplica las variaciones del borrador de edición.

    Las CREACIONES van primero: `crear_variacion` resuelve el producto por su
    nombre ACTUAL y la misma edición puede renombrarlo. Nada de lo aquí hecho
    toca el precio de los lotes del producto: cada variación manda su precio.
    """
    from database.variaciones import actualizar_variacion, crear_variacion

    producto = (datos.get("base") or {}).get("producto") or ""
    actualizadas: list[str] = []
    creadas: list[str] = []
    errores: list[str] = []

    # Pre-chequeo: si alguna variación a editar ya no existe (otra sesión la
    # borró), se aborta ANTES de crear nada. Así un fallo no deja la edición a
    # medias (variación nueva creada + precio viejo sin cambiar).
    a_editar = datos.get("variaciones") or []
    if a_editar:
        vigentes = {
            f["id"] for f in query(
                "SELECT id FROM producto_variaciones WHERE tenant_id = %s",
                (tenant_id,),
            )
        }
        faltantes = [v["nombre"] for v in a_editar if v["id"] not in vigentes]
        if faltantes:
            return {
                "actualizadas": [],
                "creadas": [],
                "errores": [
                    "ya no existe la variación " + ", ".join(f"'{n}'" for n in faltantes)
                    + " (pudo borrarla otra sesión). Vuelve a proponer la edición."
                ],
            }

    for v in datos.get("variaciones_nuevas") or []:
        r = crear_variacion(
            producto, v["nombre"], v["precio"], tenant_id,
            stock_inicial=v.get("stock_inicial") or None,
            costo=v.get("costo") or None,
            tamano_cm=v.get("tamano_cm"),
        )
        if not r.get("ok"):
            errores.append(
                f"No se pudo crear la variación '{v['nombre']}': "
                f"{r.get('mensaje') or 'error desconocido'}."
            )
        else:
            creadas.append(v["nombre"])

    for v in datos.get("variaciones") or []:
        r = actualizar_variacion(
            v["id"], v["nuevo_nombre"], v["precio"], tenant_id,
            tamano_cm=v.get("tamano_cm"),
        )
        if not r.get("ok"):
            errores.append(
                f"No se pudo actualizar la variación '{v['nombre']}': "
                f"{r.get('mensaje') or 'error desconocido'}."
            )
        else:
            actualizadas.append(v["nuevo_nombre"])

    return {"actualizadas": actualizadas, "creadas": creadas, "errores": errores}


def _confirmar_edicion_producto(
    tenant_id: str, datos: dict, clave_id: int | None = None,
) -> dict:
    base = datos.get("base") or {}
    cambios = datos.get("cambios") or {}
    producto_id = datos.get("entidad_id")
    es_compuesto = (base.get("tipo_producto") or "stock") == "compuesto"

    # Variaciones primero: si algo falla no se toca el producto (el borrador ya
    # validó todo; un fallo aquí es un cambio externo entre proponer y
    # confirmar, ej. otra sesión renombró la variación).
    cambios_var = _aplicar_variaciones(tenant_id, datos)
    if cambios_var["errores"]:
        return {
            "error": "No se aplicó la edición: " + " ".join(cambios_var["errores"]),
            "variaciones_actualizadas": cambios_var["actualizadas"] or None,
            "variaciones_creadas": cambios_var["creadas"] or None,
        }

    nombre_nuevo = cambios.get("nombre")
    resultado = actualizar_producto(
        producto=base.get("producto") or "",
        # Los valores DESPUÉS viven en 'cambios'; 'base' es solo el respaldo
        # de los campos que la edición no toca (imagen, etc.).
        descripcion=(cambios["descripcion"] if "descripcion" in cambios
                     else base.get("descripcion") or ""),
        imagen=base.get("imagen") or "No hay foto",
        estado=cambios.get("estado") or base.get("estado") or "Activo",
        categoria=cambios.get("categoria") or base.get("categorias") or ["General"],
        costo=(None if es_compuesto or cambios.get("costo") is None
               else float(cambios["costo"])),
        precio_venta=(None if es_compuesto or cambios.get("precio_venta") is None
                      else float(cambios["precio_venta"])),
        tenant_id=tenant_id,
        nuevo_producto=nombre_nuevo,
        codigo_interno=(None if "codigo_interno" not in cambios else cambios["codigo_interno"]),
        codigo_barras=(None if "codigo_barras" not in cambios else cambios["codigo_barras"]),
        ubicacion=(None if "ubicacion" not in cambios else cambios["ubicacion"]),
        visible_en_catalogo=(None if "visible_en_catalogo" not in cambios else bool(cambios["visible_en_catalogo"])),
        tamano_cm=(None if "tamano_cm" not in cambios else cambios["tamano_cm"]),
        precio_servicio=(float(cambios["precio_venta"])
                         if es_compuesto and cambios.get("precio_venta") is not None
                         else None),
        origen="agente_ia",
        clave_id=clave_id,
    )
    if not isinstance(resultado, dict) or not resultado.get("ok"):
        mensaje = (resultado or {}).get("mensaje") if isinstance(resultado, dict) else None
        return {
            "error": f"No se pudo editar el producto: {mensaje or 'error desconocido'}",
            "variaciones_actualizadas": cambios_var["actualizadas"] or None,
            "variaciones_creadas": cambios_var["creadas"] or None,
        }
    estado_final = cambios.get("estado") or base.get("estado") or "Activo"
    respuesta = {
        "ok": True,
        "id": producto_id,
        "entidad": "producto",
        "entidad_id": producto_id,
        "tipo": base.get("tipo_producto") or "stock",
        "estado": estado_final,
        "nombre_final": resultado.get("producto"),
        "nota": "Los cambios ya están aplicados y quedaron en el Historial como hechos por el agente IA.",
    }
    if cambios_var["actualizadas"]:
        respuesta["variaciones_actualizadas"] = cambios_var["actualizadas"]
    if cambios_var["creadas"]:
        respuesta["variaciones_creadas"] = cambios_var["creadas"]
    return respuesta


def _confirmar_edicion_venta(
    tenant_id: str, datos: dict, clave_id: int | None = None,
) -> dict:
    from database.actividad import registrar_actividad
    from database.ventas import actualizar_venta, reemplazar_producto_venta

    venta_id = datos.get("entidad_id")
    valores = datos.get("datos") or {}
    cantidad = float(valores.get("cantidad") or 0)
    precio = float(valores.get("precio_real") or 0)
    if cantidad <= 0:
        return {"error": "La cantidad debe ser mayor a 0."}
    costo = valores.get("costo_unitario")
    if costo is None:
        costo = datos.get("costo_unitario") or 0
    costo = float(costo)

    if datos.get("swap_producto"):
        resultado = reemplazar_producto_venta(
            venta_id=venta_id,
            producto_nuevo_id=int(datos.get("producto_nuevo_id")),
            producto_nuevo=str(datos.get("producto_nuevo") or ""),
            variacion_nueva=datos.get("variacion_nueva"),
            cantidad=cantidad,
            precio_real=precio,
            fecha=valores.get("fecha") or "",
            tenant_id=tenant_id,
            origen="agente_ia",
            clave_id=clave_id,
        )
        if not isinstance(resultado, dict) or not resultado.get("ok"):
            mensaje = (resultado or {}).get("mensaje") if isinstance(resultado, dict) else None
            return {"error": f"No se pudo cambiar el producto de la venta: {mensaje or 'error desconocido'}"}
        try:
            registrar_actividad(
                tenant_id, "venta", "venta", "editar",
                resumen=(
                    f"El agente IA cambió el producto de la venta #{venta_id}: "
                    f"{datos.get('producto')} → {datos.get('producto_nuevo')}"
                ),
                entidad_id=venta_id,
                detalle={
                    "origen": "agente_ia",
                    "producto": [datos.get("producto"), datos.get("producto_nuevo")],
                    "variacion": [datos.get("variacion_nueva")],
                    "ventas_nuevas": resultado.get("ventas_nuevas"),
                },
                clave_id=clave_id,
            )
        except Exception:
            pass
        return {
            "ok": True,
            "id": venta_id,
            "entidad": "venta",
            "entidad_id": venta_id,
            "ventas_nuevas": resultado.get("ventas_nuevas") or [],
            "estado": "Activo",
            "nota": (
                "La venta ya tiene el producto nuevo: el stock se recalculó, la "
                "fecha, el pago y el ticket se conservaron y quedó en el Historial."
            ),
        }

    resultado = actualizar_venta(
        venta_id=venta_id,
        fecha=valores.get("fecha") or "",
        cantidad=cantidad,
        precio_real=precio,
        costo_unitario=costo,
        total_venta=round(precio * cantidad, 2),
        ganancia_bruta=round((precio - costo) * cantidad, 2),
        tenant_id=tenant_id,
        origen="agente_ia",
        clave_id=clave_id,
    )
    if not isinstance(resultado, dict) or not resultado.get("ok"):
        mensaje = (resultado or {}).get("mensaje") if isinstance(resultado, dict) else None
        return {"error": f"No se pudo editar la venta: {mensaje or 'error desconocido'}"}
    return {
        "ok": True,
        "id": venta_id,
        "entidad": "venta",
        "entidad_id": venta_id,
        "estado": "Activo",
        "nota": (
            "La venta ya está editada: el stock se recalculó solo y quedó en "
            "el Historial como hecha por el agente IA."
        ),
    }


def _confirmar_edicion_gasto(
    tenant_id: str, datos: dict, clave_id: int | None = None,
) -> dict:
    from database.gastos import actualizar_gasto

    gasto_id = datos.get("entidad_id")
    valores = datos.get("datos") or {}
    resultado = actualizar_gasto(
        gasto_id=gasto_id,
        monto=float(valores.get("monto") or 0),
        categoria=valores.get("categoria") or "",
        descripcion=valores.get("descripcion") or "",
        tenant_id=tenant_id,
        origen="agente_ia",
        clave_id=clave_id,
    )
    if not isinstance(resultado, dict) or not resultado.get("ok"):
        return {"error": "No se pudo editar el gasto."}
    estado_fila = query(
        "SELECT Estado AS estado FROM gastos WHERE id = %s AND Tenant_ID = %s",
        (gasto_id, tenant_id),
    )
    return {
        "ok": True,
        "id": gasto_id,
        "entidad": "gasto",
        "entidad_id": gasto_id,
        "estado": (estado_fila[0]["estado"] if estado_fila else None),
        "nota": "El gasto ya está editado y quedó en el Historial como hecho por el agente IA.",
    }
