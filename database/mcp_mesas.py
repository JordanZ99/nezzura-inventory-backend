# ==============================================================================
# backend/database/mcp_mesas.py
# Mesas, comandas y cobro de mesa para el conector MCP (P1 restaurante).
#
# Reutiliza los MOTORES del gestor:
#   - database/mesas.py: CRUD, agregar/editar/quitar renglones, cuenta/cancelar
#   - database/ventas.py::cobrar_carrito: cobra la mesa y la libera atómico
#   - database/mcp_cobro.py: resolución de producto/variación/precio y pago
#
# Reglas:
#   - proponer_comanda / proponer_cobro_mesa / cancelar_comanda son PRIMER paso:
#     validan contra la BD y guardan borrador; NO tocan nada.
#   - confirmar_comanda / confirmar_cobro_mesa / confirmar_anulacion aplican.
#   - Toda acción queda en registro_actividad con clave_id y motivo.
#   - El cobro detecta si la mesa cambió desde la propuesta (error estructurado
#     DEPENDENCIA_CAMBIADA; no cobra una comanda distinta a la aprobada).
# ==============================================================================

from database import mcp_borradores
from database.actividad import registrar_actividad
from database.conexion import query
from database.helpers import ahora_negocio
from database.mcp_cobro import (
    _SQL_GENERICO,
    _SQL_PRODUCTO,
    _SQL_PRODUCTO_POR_NOMBRE,
    _validar_pago,
    _validar_terminales_pago,
)
from database.mcp_formato import jsonable, nombre_norm, num, uuid_ok
from database.mesas import (
    agregar_items_mesa,
    cancelar_orden_mesa,
    editar_item_mesa,
    listar_mesas,
    pedir_cuenta,
    quitar_item_mesa,
    regresar_a_ocupada,
)
from database.ventas import cobrar_carrito

MAX_ITEMS_COMANDA = 50


def _error(codigo: str, mensaje: str, **extra) -> dict:
    salida = {"error": mensaje, "codigo": codigo}
    salida.update(extra)
    return salida


def _log(tenant_id, accion, resumen, entidad_id, detalle, clave_id, motivo=None):
    try:
        registrar_actividad(
            tenant_id, "venta", "mesa", accion,
            resumen=resumen,
            entidad_id=entidad_id,
            detalle={"origen": "agente_ia", **detalle},
            clave_id=clave_id,
            motivo=motivo,
        )
    except Exception:
        pass


def _resolver_mesa(tenant_id: str, mesa_id: str | None = None, mesa: str | None = None) -> dict:
    """Resuelve una mesa por id o por nombre (tolerante: '4' ↔ 'Mesa 4')."""
    tiene_id = bool(mesa_id and str(mesa_id).strip())
    tiene_nombre = bool(mesa is not None and str(mesa).strip())
    if tiene_id and tiene_nombre:
        return _error("MESA_AMBIGUA", "Envía mesa_id O mesa (nombre), no ambos.", campo="mesa_id/mesa")
    if not tiene_id and not tiene_nombre:
        return _error("MESA_REQUERIDA", "Indica la mesa: envía mesa_id (de listar_mesas) o su nombre ('Mesa 4').", campo="mesa")
    filas = query(
        "SELECT id, nombre, capacidad, estado FROM mesas WHERE tenant_id = %s "
        "ORDER BY orden ASC, nombre ASC",
        (tenant_id,),
    )
    if not filas:
        return _error("SIN_MESAS", "El negocio no tiene mesas configuradas. Crea una primero.")
    if mesa_id:
        if not uuid_ok(mesa_id):
            return _error("ID_INVALIDO", f"El mesa_id '{mesa_id}' no es válido (UUID).", campo="mesa_id")
        m = next((f for f in filas if str(f["id"]) == str(mesa_id)), None)
        if not m:
            return _error(
                "MESA_NO_ENCONTRADA", f"No existe la mesa {mesa_id}.",
                disponibles=[f["nombre"] for f in filas],
            )
        return jsonable(m)
    clave = nombre_norm(mesa)
    candidatas = [
        f for f in filas
        if nombre_norm(f["nombre"]) in (clave, nombre_norm(f"mesa {mesa}"))
    ]
    if len(candidatas) == 1:
        return jsonable(candidatas[0])
    if len(candidatas) > 1:
        return _error(
            "MESA_AMBIGUA", "Hay varias mesas que coinciden; elige una por mesa_id.",
            candidatos=[{"id": str(f["id"]), "nombre": f["nombre"]} for f in candidatas],
        )
    return _error(
        "MESA_NO_ENCONTRADA", f"No existe la mesa '{mesa}'.",
        disponibles=[{"id": str(f["id"]), "nombre": f["nombre"]} for f in filas],
    )


def listar_mesas_mcp(tenant_id: str) -> dict:
    """Parrilla completa (mesa + renglones abiertos + totales + notas)."""
    return {"mesas": jsonable(listar_mesas(tenant_id))}


def proponer_mesa(
    tenant_id: str, clave_id: int, nombre: str | None = None,
    capacidad: int | None = None, mesa_id: str | None = None,
) -> dict:
    """Crea o edita una mesa (nombre/capacidad) con borrador; no toca la BD."""
    from database.mesas import actualizar_mesa, crear_mesa

    if mesa_id:
        m = _resolver_mesa(tenant_id, mesa_id=mesa_id)
        if "error" in m:
            return m
        if nombre is None and capacidad is None:
            return _error("NADA_QUE_EDITAR", "Envía nombre y/o capacidad para editar la mesa.")
        campos = {}
        if nombre is not None:
            n = str(nombre).strip()
            if not n:
                return _error("NOMBRE_REQUERIDO", "El nombre de la mesa no puede quedar vacío.", campo="nombre")
            campos["nombre"] = n
        if capacidad is not None:
            try:
                cap = int(capacidad)
            except (TypeError, ValueError):
                return _error("CAPACIDAD_INVALIDA", "La capacidad debe ser un entero.", campo="capacidad")
            if cap <= 0:
                return _error("CAPACIDAD_INVALIDA", "La capacidad debe ser mayor a 0.", campo="capacidad")
            campos["capacidad"] = cap
        diff = {}
        for k, v in campos.items():
            actual = m.get(k)
            if k == "capacidad" and actual is not None:
                actual = int(actual)
            if actual != v:
                diff[k] = [actual, v]
        if not diff:
            return _error("NADA_QUE_EDITAR", "Los valores nuevos son iguales a los actuales.")
        borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
            "tipo": "guardar_mesa", "mesa_id": m["id"], "campos": campos,
        })
        return {
            "borrador_id": borrador["token"], "expira_minutos": mcp_borradores.TTL_MINUTOS,
            "tipo": "guardar_mesa", "mesa_id": m["id"],
            "cambios_propuestos": diff,
            "resumen": f"Editar {m['nombre']}: " + " | ".join(f"{k}: {a} → {b}" for k, (a, b) in diff.items()),
            "siguiente_paso": "Nada se ha guardado todavía. Si el dueño aprueba, llama confirmar_mesa con este borrador_id.",
        }
    n = str(nombre or "").strip()
    if not n:
        return _error("NOMBRE_REQUERIDO", "El nombre de la mesa es obligatorio.", campo="nombre")
    dup = query(
        "SELECT 1 FROM mesas WHERE tenant_id = %s AND lower(nombre) = lower(%s)",
        (tenant_id, n),
    )
    if dup:
        return _error("MESA_DUPLICADA", f"Ya existe una mesa llamada '{n}'.")
    cap = None
    if capacidad is not None:
        try:
            cap = int(capacidad)
        except (TypeError, ValueError):
            return _error("CAPACIDAD_INVALIDA", "La capacidad debe ser un entero.", campo="capacidad")
        if cap <= 0:
            return _error("CAPACIDAD_INVALIDA", "La capacidad debe ser mayor a 0.", campo="capacidad")
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "guardar_mesa", "mesa_id": None,
        "campos": {"nombre": n, "capacidad": cap},
    })
    return {
        "borrador_id": borrador["token"], "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "guardar_mesa", "mesa_id": None,
        "cambios_propuestos": {"mesa_nueva": n, "capacidad": cap},
        "resumen": f"Crear mesa '{n}'" + (f" (capacidad {cap})" if cap else ""),
        "siguiente_paso": "Nada se ha creado todavía. Si el dueño aprueba, llama confirmar_mesa con este borrador_id.",
    }


def confirmar_mesa(tenant_id: str, clave_id: int, datos: dict) -> dict:
    from database.mesas import actualizar_mesa, crear_mesa

    if datos.get("tipo") != "guardar_mesa":
        return _error("BORRADOR_INVALIDO", "Este borrador no es de mesa (guardar_mesa).")
    mesa_id = datos.get("mesa_id")
    campos = datos.get("campos") or {}
    if mesa_id:
        r = actualizar_mesa(
            mesa_id, tenant_id, nombre=campos.get("nombre"), capacidad=campos.get("capacidad")
        )
        if not r.get("ok"):
            return _error("MESA_NO_GUARDADA", r.get("mensaje") or "No se pudo actualizar la mesa.")
        final = query("SELECT nombre, capacidad, estado FROM mesas WHERE id = %s::uuid AND tenant_id = %s",
                      (mesa_id, tenant_id))
        final = jsonable(final[0]) if final else {}
        accion = "editar"
        entidad_id = mesa_id
    else:
        r = crear_mesa(tenant_id, campos.get("nombre") or "", campos.get("capacidad"))
        if not r.get("ok"):
            return _error("MESA_NO_GUARDADA", r.get("mensaje") or "No se pudo crear la mesa.")
        entidad_id = r.get("id")
        final = {"nombre": r.get("nombre"), "capacidad": campos.get("capacidad"), "estado": "Libre"}
        accion = "crear"
    _log(
        tenant_id, accion, f"El agente IA {'editó' if accion == 'editar' else 'creó'} la mesa '{final.get('nombre')}'",
        entidad_id, {"campos": campos, "estado": final.get("estado")}, clave_id,
    )
    return {"ok": True, "id": entidad_id, "mesa_id": entidad_id, "estado": final.get("estado") or "Libre",
            "mesa": final}


def _resolver_item_comanda(tenant_id: str, item, indice: int) -> tuple[dict | None, dict | None, str | None]:
    """Valida un renglón de comanda contra la BD y lo normaliza.
    Devuelve (item_para_mesa, item_desglose, error)."""
    if not isinstance(item, dict):
        return None, None, f"El renglón {indice} debe ser un objeto."

    try:
        cantidad = float(item.get("cantidad", 1))
    except (TypeError, ValueError):
        return None, None, f"El renglón {indice}: la cantidad debe ser un número."
    if cantidad <= 0:
        return None, None, f"El renglón {indice}: la cantidad debe ser mayor a 0."

    notas = str(item.get("notas") or item.get("nota") or "").strip()
    if len(notas) > 300:
        return None, None, f"El renglón {indice}: las notas no pueden pasar de 300 caracteres."

    # ── Venta libre (producto genérico) ──
    if item.get("venta_libre"):
        descripcion = str(item.get("descripcion") or "").strip()
        if not descripcion or len(descripcion) > 120:
            return None, None, f"El renglón {indice}: la venta libre exige 'descripcion' (1-120)."
        precio_raw = item.get("precio_unitario", item.get("precio_real"))
        if precio_raw is None:
            return None, None, f"El renglón {indice}: la venta libre exige 'precio_unitario'."
        try:
            precio = round(float(precio_raw), 2)
        except (TypeError, ValueError):
            return None, None, f"El renglón {indice}: el precio_unitario debe ser un número."
        if precio <= 0:
            return None, None, f"El renglón {indice}: el precio_unitario debe ser mayor a 0."
        costo = None
        if item.get("costo") is not None:
            try:
                costo = round(float(item["costo"]), 2)
            except (TypeError, ValueError):
                return None, None, f"El renglón {indice}: el costo debe ser un número."
            if costo < 0:
                return None, None, f"El renglón {indice}: el costo no puede ser negativo."
        categoria = str(item.get("categoria") or "").strip() or None
        if categoria and len(categoria) > 60:
            return None, None, f"El renglón {indice}: la categoría no puede pasar de 60 caracteres."
        gen = query(_SQL_GENERICO, (tenant_id,))
        if not gen:
            return None, None, (
                "La venta libre no está disponible: el negocio no tiene el producto "
                "genérico 'Venta libre' activo (créalo con proponer_producto, rol Inventario)."
            )
        producto_gen = gen[0]["producto"]
        normalizado = {
            "producto": producto_gen,
            "cantidad": cantidad,
            "precio_unitario": precio,
            "descripcion": descripcion,
            "categoria": categoria,
            "variacion": None,
            "costo": costo,
            "notas": notas or None,
        }
        desglose = {
            "venta_libre": True,
            "producto": producto_gen,
            "descripcion": descripcion,
            "cantidad": cantidad,
            "precio_unitario": precio,
            "subtotal": round(precio * cantidad, 2),
        }
        if notas:
            desglose["notas"] = notas
        return normalizado, desglose, None

    # ── Producto de inventario: producto_id o nombre exacto ──
    producto_id = item.get("producto_id")
    nombre = str(item.get("producto") or "").strip()
    if producto_id is not None and nombre:
        return None, None, f"El renglón {indice}: envía producto_id O producto, no ambos."
    if producto_id is not None:
        try:
            producto_id = int(producto_id)
        except (TypeError, ValueError):
            return None, None, f"El renglón {indice}: el producto_id debe ser un número."
        filas = query(_SQL_PRODUCTO, (producto_id, tenant_id))
    elif nombre:
        filas = query(_SQL_PRODUCTO_POR_NOMBRE, (nombre, tenant_id))
    else:
        return None, None, (
            f"El renglón {indice}: falta el producto — envía producto_id "
            "(de buscar_productos) o venta_libre=true con descripcion."
        )
    if not filas:
        return None, None, f"El renglón {indice}: el producto no existe o no está activo."
    prod = filas[0]
    nombre_real = prod["producto"]
    tipo = prod.get("tipo_producto") or "stock"
    if (prod.get("estado") or "Activo") != "Activo":
        return None, None, f"'{nombre_real}' está inactivo: no se puede agregar a una mesa."
    if tipo not in ("stock", "compuesto"):
        return None, None, (
            f"'{nombre_real}' es {tipo}: usa venta_libre=true con descripcion "
            "(o agrega el servicio a la carta como compuesto)."
        )
    if tipo == "compuesto" and cantidad != int(cantidad):
        return None, None, f"'{nombre_real}' se vende por unidades enteras: corrige la cantidad."
    if tipo == "stock" and not prod.get("fraccionable") and cantidad != int(cantidad):
        return None, None, f"'{nombre_real}' no es fraccionable: la cantidad debe ser entera."

    variacion = str(item.get("variacion") or "").strip() or None
    vars_filas = query(
        "SELECT id, nombre, precio FROM producto_variaciones "
        "WHERE producto_id = %s AND tenant_id = %s ORDER BY nombre",
        (prod["id"], tenant_id),
    )
    nombres_var = [v["nombre"] for v in vars_filas]
    var_match = None
    if nombres_var:
        if not variacion:
            return None, None, (
                f"'{nombre_real}' tiene variaciones ({', '.join(nombres_var)}): "
                "indica 'variacion'."
            )
        var_match = next((v for v in vars_filas if nombre_norm(v["nombre"]) == nombre_norm(variacion)), None)
        if not var_match:
            return None, None, (
                f"La variación '{variacion}' no existe para '{nombre_real}'. "
                f"Existentes: {', '.join(nombres_var)}."
            )
        variacion = var_match["nombre"]
    elif variacion:
        return None, None, f"'{nombre_real}' no tiene variaciones: quita 'variacion'."

    precio_raw = item.get("precio_unitario", item.get("precio_real"))
    if precio_raw is not None:
        try:
            precio = round(float(precio_raw), 2)
        except (TypeError, ValueError):
            return None, None, f"El renglón {indice}: el precio_unitario debe ser un número."
        if precio < 0:
            return None, None, f"El renglón {indice}: el precio_unitario no puede ser negativo."
    else:
        if var_match is not None and float(var_match.get("precio") or 0) > 0:
            precio = round(float(var_match["precio"]), 2)
        elif tipo == "compuesto":
            precio = round(float(prod.get("precio_servicio") or prod.get("precio") or 0), 2)
        else:
            precio = round(float(prod.get("precio") or 0), 2)
        if precio <= 0:
            return None, None, (
                f"'{nombre_real}' no tiene precio de venta: envía el precio_unitario."
            )

    normalizado = {
        "producto": nombre_real,
        "cantidad": cantidad,
        "precio_unitario": precio,
        "descripcion": None,
        "categoria": None,
        "variacion": variacion,
        "costo": None,
        "notas": notas or None,
    }
    desglose = {
        "producto": nombre_real,
        "variacion": variacion,
        "tipo": tipo,
        "cantidad": cantidad,
        "precio_unitario": precio,
        "subtotal": round(precio * cantidad, 2),
    }
    if notas:
        desglose["notas"] = notas
    return normalizado, desglose, None


def proponer_comanda(
    tenant_id: str, clave_id: int, items, mesa_id: str | None = None,
    mesa: str | None = None,
) -> dict:
    """Valida la comanda completa y guarda el borrador; NO toca la mesa."""
    if not isinstance(items, list) or not items:
        return _error("ITEMS_REQUERIDOS", "Envía 'items' con al menos un renglón para la mesa.", campo="items")
    if len(items) > MAX_ITEMS_COMANDA:
        return _error("DEMASIADOS_ITEMS", f"Máximo {MAX_ITEMS_COMANDA} renglones por comanda; divide la comanda.")
    m = _resolver_mesa(tenant_id, mesa_id, mesa)
    if "error" in m:
        return m
    if m.get("estado") == "Cuenta":
        return _error(
            "MESA_EN_CUENTA",
            f"La mesa {m['nombre']} está en Cuenta. Regrésala a Ocupada con regresar_mesa para seguir agregando.",
            mesa_id=m["id"], estado="Cuenta",
        )

    resueltos: list[dict] = []
    desglose: list[dict] = []
    for i, item in enumerate(items, 1):
        norm, desc, err = _resolver_item_comanda(tenant_id, item, i)
        if err:
            return _error("ITEM_INVALIDO", err, renglon=i)
        resueltos.append(norm)
        desglose.append(desc)

    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "agregar_comanda",
        "mesa_id": m["id"],
        "mesa_nombre": m["nombre"],
        "mesa_estado_antes": m.get("estado") or "Libre",
        "items": resueltos,
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "mesa": {"id": m["id"], "nombre": m["nombre"], "estado": m.get("estado")},
        "desglose": desglose,
        "total_estimado": round(sum(d["subtotal"] for d in desglose), 2),
        "siguiente_paso": (
            "Nada se ha agregado todavía. Muestra el desglose al dueño y, solo si "
            "aprueba, llama confirmar_comanda con este borrador_id."
        ),
    }


def confirmar_comanda(tenant_id: str, clave_id: int, datos: dict) -> dict:
    """Aplica la comanda guardada usando database/mesas.agregar_items_mesa."""
    if datos.get("tipo") != "agregar_comanda":
        return _error("BORRADOR_INVALIDO", "Este borrador no es una comanda (agregar_comanda).")
    mesa_id = datos.get("mesa_id")
    items = datos.get("items") or []
    r = agregar_items_mesa(mesa_id, tenant_id, items)
    if not r.get("ok"):
        mensaje = r.get("mensaje") or "No se pudo agregar a la mesa."
        codigo = "MESA_NO_ENCONTRADA" if "no encontrada" in mensaje.lower() else "COMANDA_NO_APLICADA"
        return _error(codigo, mensaje)
    estado = query("SELECT estado, nombre FROM mesas WHERE id = %s::uuid AND tenant_id = %s",
                   (mesa_id, tenant_id))
    estado_final = estado[0]["estado"] if estado else "Ocupada"
    nombre_mesa = estado[0]["nombre"] if estado else datos.get("mesa_nombre")
    accion = "crear" if datos.get("mesa_estado_antes") == "Libre" else "editar"
    total = round(sum(float(it["cantidad"]) * float(it["precio_unitario"]) for it in items), 2)
    _log(
        tenant_id, accion,
        f"El agente IA agregó {len(items)} renglón(es) a {nombre_mesa} (${total})",
        mesa_id,
        {"mesa_nombre": nombre_mesa, "items": items, "total": total,
         "estado_mesa": estado_final},
        clave_id,
    )
    return {
        "ok": True,
        "id": mesa_id,
        "mesa_id": mesa_id,
        "mesa_nombre": nombre_mesa,
        "estado": estado_final,
        "agregados": r.get("agregados", len(items)),
    }


def editar_renglon_mesa(
    tenant_id: str, clave_id: int, mesa_id: str, item_id: str,
    cantidad: float | None = None, precio_unitario: float | None = None,
    notas: str | None = None, motivo: str = "",
) -> dict:
    """Edita un renglón abierto de la mesa (cantidad/precio/notas)."""
    m = _resolver_mesa(tenant_id, mesa_id=mesa_id)
    if "error" in m:
        return m
    if not uuid_ok(item_id):
        return _error("ID_INVALIDO", "El item_id no es válido (UUID).", campo="item_id")
    if cantidad is None and precio_unitario is None and notas is None:
        return _error("NADA_QUE_EDITAR", "Envía cantidad, precio_unitario y/o notas.")
    if cantidad is not None:
        try:
            cantidad = float(cantidad)
        except (TypeError, ValueError):
            return _error("CANTIDAD_INVALIDA", "La cantidad debe ser un número.")
        if cantidad <= 0:
            return _error("CANTIDAD_INVALIDA", "La cantidad debe ser mayor a 0.")
    if precio_unitario is not None:
        try:
            precio_unitario = round(float(precio_unitario), 2)
        except (TypeError, ValueError):
            return _error("PRECIO_INVALIDO", "El precio_unitario debe ser un número.")
        if precio_unitario < 0:
            return _error("PRECIO_INVALIDO", "El precio_unitario no puede ser negativo.")
    if notas is not None and len(str(notas)) > 300:
        return _error("NOTAS_INVALIDAS", "Las notas no pueden pasar de 300 caracteres.")

    actual = query(
        "SELECT id, producto, variacion, cantidad, precio_unitario, notas FROM mesa_items "
        "WHERE id = %s::uuid AND mesa_id = %s::uuid AND tenant_id = %s",
        (item_id, mesa_id, tenant_id),
    )
    if not actual:
        return _error("RENGLON_NO_ENCONTRADO", "No existe ese renglón en la mesa indicada.")
    antes = jsonable(actual[0])
    r = editar_item_mesa(
        mesa_id, item_id, tenant_id,
        cantidad=cantidad, precio_unitario=precio_unitario, notas=notas,
    )
    if not r.get("ok"):
        return _error("EDICION_NO_APLICADA", r.get("mensaje") or "No se pudo editar el renglón.")
    diff = {}
    if cantidad is not None and float(antes.get("cantidad") or 0) != cantidad:
        diff["cantidad"] = [float(antes.get("cantidad") or 0), cantidad]
    if precio_unitario is not None and float(antes.get("precio_unitario") or 0) != precio_unitario:
        diff["precio_unitario"] = [float(antes.get("precio_unitario") or 0), precio_unitario]
    if notas is not None and (antes.get("notas") or "") != str(notas):
        diff["notas"] = [antes.get("notas"), notas]
    _log(
        tenant_id, "editar",
        f"El agente IA editó un renglón de {m['nombre']} ({antes.get('producto')})",
        mesa_id,
        {"mesa_nombre": m["nombre"], "item_id": item_id, "producto": antes.get("producto"),
         "cambios": diff, "motivo": motivo or None},
        clave_id, motivo or None,
    )
    return {"ok": True, "id": item_id, "item_id": item_id, "mesa_id": mesa_id,
            "estado": m.get("estado"), "cambios": diff}


def quitar_renglon_mesa(
    tenant_id: str, clave_id: int, mesa_id: str, item_id: str, motivo: str,
) -> dict:
    """Quita un renglón de la comanda (motivo obligatorio); libera la mesa si queda vacía."""
    motivo = str(motivo or "").strip()
    if not motivo or len(motivo) > 300:
        return _error("MOTIVO_REQUERIDO", "Indica 'motivo' (1-300 caracteres) para quitar el renglón.", campo="motivo")
    m = _resolver_mesa(tenant_id, mesa_id=mesa_id)
    if "error" in m:
        return m
    if not uuid_ok(item_id):
        return _error("ID_INVALIDO", "El item_id no es válido (UUID).", campo="item_id")
    actual = query(
        "SELECT id, producto, variacion, cantidad, precio_unitario, notas FROM mesa_items "
        "WHERE id = %s::uuid AND mesa_id = %s::uuid AND tenant_id = %s",
        (item_id, mesa_id, tenant_id),
    )
    if not actual:
        return _error("RENGLON_NO_ENCONTRADO", "No existe ese renglón en la mesa indicada.")
    item = jsonable(actual[0])
    r = quitar_item_mesa(mesa_id, item_id, tenant_id)
    if not r.get("ok"):
        return _error("QUITAR_NO_APLICADO", r.get("mensaje") or "No se pudo quitar el renglón.")
    mesa_estado = query("SELECT estado FROM mesas WHERE id = %s::uuid AND tenant_id = %s",
                        (mesa_id, tenant_id))
    estado_final = mesa_estado[0]["estado"] if mesa_estado else None
    _log(
        tenant_id, "eliminar",
        f"El agente IA quitó '{item.get('producto')}' de {m['nombre']}: {motivo}",
        mesa_id,
        {"mesa_nombre": m["nombre"], "item": item, "estado_mesa": estado_final},
        clave_id, motivo,
    )
    return {"ok": True, "id": item_id, "item_id": item_id, "mesa_id": mesa_id,
            "estado": estado_final}


def pedir_cuenta_mesa(tenant_id: str, clave_id: int, mesa_id: str | None = None,
                      mesa: str | None = None) -> dict:
    m = _resolver_mesa(tenant_id, mesa_id, mesa)
    if "error" in m:
        return m
    r = pedir_cuenta(m["id"], tenant_id)
    if not r.get("ok"):
        return _error("ESTADO_INVALIDO", r.get("mensaje") or "Solo una mesa Ocupada puede pasar a Cuenta.")
    _log(tenant_id, "editar", f"El agente IA marcó {m['nombre']} en Cuenta", m["id"],
         {"mesa_nombre": m["nombre"], "estado": ["Ocupada", "Cuenta"]}, clave_id)
    return {"ok": True, "id": m["id"], "mesa_id": m["id"], "mesa_nombre": m["nombre"],
            "estado": "Cuenta"}


def regresar_mesa(tenant_id: str, clave_id: int, mesa_id: str | None = None,
                  mesa: str | None = None) -> dict:
    m = _resolver_mesa(tenant_id, mesa_id, mesa)
    if "error" in m:
        return m
    r = regresar_a_ocupada(m["id"], tenant_id)
    if not r.get("ok"):
        return _error("ESTADO_INVALIDO", r.get("mensaje") or "Solo una mesa en Cuenta puede regresar a Ocupada.")
    _log(tenant_id, "editar", f"El agente IA regresó {m['nombre']} a Ocupada", m["id"],
         {"mesa_nombre": m["nombre"], "estado": ["Cuenta", "Ocupada"]}, clave_id)
    return {"ok": True, "id": m["id"], "mesa_id": m["id"], "mesa_nombre": m["nombre"],
            "estado": "Ocupada"}


def proponer_cancelar_comanda(
    tenant_id: str, clave_id: int, motivo: str,
    mesa_id: str | None = None, mesa: str | None = None,
) -> dict:
    """Borrador + diff para cancelar la orden abierta SIN cobrar."""
    motivo = str(motivo or "").strip()
    if not motivo or len(motivo) > 300:
        return _error("MOTIVO_REQUERIDO", "Indica 'motivo' (1-300 caracteres) para cancelar la comanda.", campo="motivo")
    m = _resolver_mesa(tenant_id, mesa_id, mesa)
    if "error" in m:
        return m
    items = query(
        "SELECT id, producto, variacion, cantidad, precio_unitario, notas FROM mesa_items "
        "WHERE mesa_id = %s::uuid AND tenant_id = %s ORDER BY creado_en ASC, id ASC",
        (m["id"], tenant_id),
    )
    if not items or m.get("estado") == "Libre":
        return _error("MESA_SIN_ORDEN", f"La mesa {m['nombre']} no tiene una orden abierta que cancelar.")
    total = round(sum(float(i["cantidad"] or 0) * float(i["precio_unitario"] or 0) for i in items), 2)
    diff = {
        "mesa": m["nombre"],
        "estado": [m.get("estado"), "Libre"],
        "renglones": jsonable(items),
        "total": total,
    }
    datos = {
        "tipo": "cancelar_comanda",
        "entidad_id": m["id"],
        "mesa_nombre": m["nombre"],
        "motivo": motivo,
        "base": {"items": len(items), "total": total},
    }
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, datos)
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "cancelar_comanda",
        "mesa": {"id": m["id"], "nombre": m["nombre"], "estado": m.get("estado")},
        "cambios_propuestos": diff,
        "resumen": f"Cancelar la comanda de {m['nombre']} ({len(items)} renglón(es), ${total}): {motivo}",
        "siguiente_paso": (
            "Nada se ha cancelado todavía. Muestra el diff al dueño y, solo si "
            "aprueba, llama confirmar_anulacion con este borrador_id."
        ),
    }


def _firma_items_mesa(items: list[dict]) -> list[dict]:
    """Huella de los renglones de una mesa para detectar cambios entre
    proponer y confirmar el cobro."""
    salida = []
    for it in items or []:
        salida.append({
            "id": str(it.get("id")),
            "producto": it.get("producto"),
            "variacion": it.get("variacion") or "",
            "cantidad": round(float(it.get("cantidad") or 0), 3),
            "precio_unitario": num(it.get("precio_unitario")),
        })
    return salida


def proponer_cobro_mesa(
    tenant_id: str, clave_id: int, mesa_id: str | None = None,
    mesa: str | None = None, pago: dict | None = None, nota: str = "",
) -> dict:
    """Valida el cobro completo de una mesa (renglones + pago) y guarda borrador."""
    m = _resolver_mesa(tenant_id, mesa_id, mesa)
    if "error" in m:
        return m
    filas = query(
        "SELECT id, producto, descripcion, categoria, variacion, cantidad, "
        "precio_unitario, costo, notas FROM mesa_items "
        "WHERE mesa_id = %s::uuid AND tenant_id = %s ORDER BY creado_en ASC, id ASC",
        (m["id"], tenant_id),
    )
    if not filas:
        return _error("MESA_SIN_ORDEN", f"La mesa {m['nombre']} no tiene artículos que cobrar.")
    items_cobro = []
    desglose = []
    for it in filas:
        items_cobro.append({
            "producto": it["producto"],
            "cantidad": float(it["cantidad"]),
            "precio_real": float(it["precio_unitario"]),
            "variacion": it.get("variacion"),
            "descripcion": it.get("descripcion"),
            "costo": it.get("costo"),
            "categoria": it.get("categoria"),
        })
        desglose.append({
            "producto": it["producto"],
            "variacion": it.get("variacion") or None,
            "cantidad": float(it["cantidad"]),
            "precio_unitario": num(it["precio_unitario"]),
            "subtotal": round(float(it["cantidad"]) * float(it["precio_unitario"]), 2),
            "notas": it.get("notas") or None,
        })
    total = round(sum(d["subtotal"] for d in desglose), 2)
    error_pago = _validar_pago(pago, total)
    if error_pago:
        return _error("PAGO_INVALIDO", error_pago, campo="pago")
    error_term = _validar_terminales_pago(tenant_id, pago)
    if error_term:
        return _error("TERMINAL_INVALIDA", error_term, campo="pago")
    nota = str(nota or "").strip()
    if len(nota) > 500:
        return _error("NOTA_INVALIDA", "La nota no puede pasar de 500 caracteres.", campo="nota")

    datos = {
        "tipo": "cobrar_mesa",
        "mesa_id": m["id"],
        "mesa_nombre": m["nombre"],
        "items": items_cobro,
        "firma": _firma_items_mesa(filas),
        "pago": pago if isinstance(pago, dict) else None,
        "total_estimado": total,
        "nota": nota,
    }
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, datos)
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "mesa": {"id": m["id"], "nombre": m["nombre"], "estado": m.get("estado")},
        "desglose": desglose,
        "total_estimado": total,
        "metodo_pago": pago.get("metodo") if isinstance(pago, dict) else None,
        "siguiente_paso": (
            "Nada se ha cobrado todavía. Muestra el desglose al dueño y, solo si "
            "aprueba, llama confirmar_cobro_mesa con este borrador_id."
        ),
    }


def confirmar_cobro_mesa(tenant_id: str, clave_id: int, datos: dict) -> dict:
    """Cobra la mesa desde el borrador con cobrar_carrito(mesa_id=...) y la libera."""
    if datos.get("tipo") != "cobrar_mesa":
        return _error("BORRADOR_INVALIDO", "Este borrador no es un cobro de mesa (cobrar_mesa).")
    mesa_id = datos.get("mesa_id")
    mesa_nombre = datos.get("mesa_nombre")
    actual = query(
        "SELECT id, producto, descripcion, categoria, variacion, cantidad, "
        "precio_unitario, costo, notas FROM mesa_items "
        "WHERE mesa_id = %s::uuid AND tenant_id = %s ORDER BY creado_en ASC, id ASC",
        (mesa_id, tenant_id),
    )
    if _firma_items_mesa(actual) != _firma_items_mesa(datos.get("firma")):
        return _error(
            "DEPENDENCIA_CAMBIADA",
            f"La comanda de {mesa_nombre} cambió desde que se propuso el cobro. "
            "Vuelve a proponerlo con proponer_cobro_mesa.",
            mesa_id=mesa_id,
        )
    items = datos.get("items") or []
    if not items:
        return _error("MESA_SIN_ORDEN", "El borrador no tiene renglones para cobrar.")
    resultado = cobrar_carrito(
        items, tenant_id, pago=datos.get("pago"), mesa_id=mesa_id,
    )
    if not resultado.get("ok"):
        mensaje = resultado.get("mensaje") or "No se pudo cobrar la mesa."
        return _error("COBRO_NO_APLICADO", mensaje, tipo=resultado.get("tipo"))
    orden_id = resultado.get("orden_id")
    n_ticket = resultado.get("n_ticket")
    total = resultado.get("total_cobrado")
    _log(
        tenant_id, "crear",
        f"El agente IA cobró {mesa_nombre} (ticket #{n_ticket}, ${total})",
        mesa_id,
        {"mesa_nombre": mesa_nombre, "orden_id": orden_id, "n_ticket": n_ticket,
         "total": total, "metodo_pago": resultado.get("metodo_pago"),
         "propina": resultado.get("propina"), "cambio": resultado.get("cambio"),
         "nota": datos.get("nota") or None, "items": len(items)},
        clave_id,
    )
    return {
        "ok": True,
        "id": str(orden_id) if orden_id else None,
        "orden_id": str(orden_id) if orden_id else None,
        "n_ticket": n_ticket,
        "estado": "Activa",
        "mesa_id": mesa_id,
        "mesa_nombre": mesa_nombre,
        "mesa_estado": "Libre",
        "total_cobrado": total,
        "metodo_pago": resultado.get("metodo_pago"),
        "propina": resultado.get("propina"),
        "cambio": resultado.get("cambio"),
        "renglones": len(items),
    }
