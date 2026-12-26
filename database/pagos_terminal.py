# ==============================================================================
# backend/database/pagos_terminal.py
# Cobro en terminales físicas integradas (Mercado Pago Point, migración 111).
#
# Máquina de estados de `pagos_terminal`:
#   enviando -> pendiente -> aprobado -> registrado
#   pendiente -> cancelando -> cancelado | aprobado
#   pendiente -> rechazado | expirado | revisar | error
#
# Regla de oro: la venta NO se registra hasta que el proveedor confirma el
# pago (aprobado). El snapshot del carrito se guarda al crear la intención,
# así que la finalización puede dispararse desde el polling del POS o desde el
# webhook sin depender de la memoria del navegador. `cobrar_carrito` bloquea
# la fila y marca `registrado` en la misma transacción: un pago se registra
# exactamente una vez.
# ==============================================================================

from __future__ import annotations

import logging
import uuid

import psycopg2.extras
from psycopg2.errors import UniqueViolation

from database.conexion import get_conn, release_conn, query
from database.terminales import obtener_credencial
from database.ventas import cobrar_carrito
from integraciones.terminales import mercadopago

logger = logging.getLogger(__name__)

ESTADOS_EN_VUELO = ("enviando", "pendiente", "aprobado", "cancelando", "revisar")
ESTADOS_TERMINALES_SIN_VENTA = ("rechazado", "cancelado", "expirado", "error")


def _uuid_valido(valor: str | None) -> bool:
    if not valor:
        return False
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _fila_a_dict(fila: dict | None) -> dict | None:
    if not fila:
        return None
    d = dict(fila)
    d["id"] = str(d["id"])
    for clave in ("terminal_id", "mesa_id", "orden_id"):
        if d.get(clave) is not None:
            d[clave] = str(d[clave])
    d["monto"] = float(d.get("monto") or 0)
    d.pop("snapshot", None)  # el snapshot es interno; no se expone al frontend
    return d


def _respuesta_error(mensaje: str, *, tipo: str = "validacion") -> dict:
    return {"ok": False, "tipo": tipo, "mensaje": mensaje}


def _marcar_error(pago_id: str, tenant_id: str, mensaje: str) -> None:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pagos_terminal SET estado = 'error', mensaje = %s, actualizado_en = NOW() "
                "WHERE id = %s::uuid AND tenant_id = %s AND estado IN ('enviando', 'pendiente')",
                (mensaje[:500], pago_id, tenant_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo marcar el pago en terminal como error")
    finally:
        release_conn(conn)


def _mensaje_por_estado(estado: str) -> str | None:
    return {
        "enviando": "Enviando el cobro a la terminal…",
        "pendiente": "Esperando que el cliente pague en la terminal…",
        "cancelando": "Cancelando el cobro en la terminal…",
        "aprobado": "Pago aprobado. Registrando la venta…",
        "rechazado": "El pago fue rechazado. Puedes intentarlo de nuevo o cambiar de método.",
        "cancelado": "El cobro se canceló en la terminal. No se registró ninguna venta.",
        "expirado": "La terminal no recibió el pago a tiempo. Inténtalo de nuevo.",
        "revisar": "La terminal pide revisar el cobro. Confirma en la terminal antes de reintentar.",
        "error": "No se pudo completar el cobro en la terminal.",
    }.get(estado)


def iniciar_pago_terminal(tenant_id: str, datos: dict) -> dict:
    """Valida el carrito, crea la intención y manda el monto a la terminal."""
    items_in = datos.get("items") or []
    pago_in = datos.get("pago") or {}
    if not items_in:
        return _respuesta_error("El carrito está vacío")
    metodo = str(pago_in.get("metodo") or "").strip()
    if metodo not in ("tarjeta_debito", "tarjeta_credito"):
        return _respuesta_error("El cobro en terminal solo admite tarjeta de débito o crédito")
    if pago_in.get("pagos"):
        return _respuesta_error("El cobro en terminal no admite pagos mixtos todavía")
    if int(datos.get("puntos_usados") or 0) > 0:
        return _respuesta_error(
            "El cobro en terminal no admite canje de puntos todavía. Quita los puntos o elige una terminal manual."
        )
    terminal_id = str(pago_in.get("terminal_id") or "").strip()
    if not _uuid_valido(terminal_id):
        return _respuesta_error("Selecciona una terminal conectada para cobrar")
    try:
        propina = round(float(pago_in.get("propina") or 0), 2)
    except (TypeError, ValueError):
        return _respuesta_error("La propina no es válida")
    if propina < 0 or propina != propina or propina in (float("inf"), float("-inf")):
        return _respuesta_error("La propina no puede ser negativa")

    # Normaliza ítems y calcula el monto en el servidor (nunca se confía en un
    # monto enviado por el cliente: debe coincidir con lo que registrará ventas).
    items: list[dict] = []
    total_productos = 0.0
    for it in items_in:
        try:
            cantidad = float(it.get("cantidad"))
            precio = float(it.get("precio_real"))
        except (TypeError, ValueError):
            return _respuesta_error("Hay un artículo con cantidad o precio inválido")
        if cantidad <= 0 or cantidad != cantidad or precio < 0 or precio != precio:
            return _respuesta_error("Hay un artículo con cantidad o precio inválido")
        total_productos += cantidad * precio
        items.append({
            "producto": it.get("producto"),
            "cantidad": cantidad,
            "precio_real": precio,
            "id_lote": it.get("id_lote") or None,
            "variacion": it.get("variacion") or None,
            "descripcion": it.get("descripcion") or None,
            "costo": it.get("costo"),
            "categoria": it.get("categoria") or None,
        })
    monto = round(total_productos + propina, 2)
    if monto <= 0:
        return _respuesta_error("El monto a cobrar debe ser mayor a 0")

    filas = query(
        "SELECT id, nombre, proveedor, proveedor_terminal_id, activo "
        "FROM terminales WHERE id = %s::uuid AND tenant_id = %s",
        (terminal_id, tenant_id),
    )
    if not filas:
        return _respuesta_error("La terminal seleccionada no existe")
    terminal = filas[0]
    if not terminal.get("activo"):
        return _respuesta_error("La terminal seleccionada está inactiva")
    proveedor = (terminal.get("proveedor") or "").strip().lower()
    externo_id = (terminal.get("proveedor_terminal_id") or "").strip()
    if proveedor != "mercadopago" or not externo_id:
        return _respuesta_error(
            "Esa terminal aún no está conectada a Mercado Pago. Conéctala en Ajustes → Terminales."
        )
    access_token = obtener_credencial(tenant_id, proveedor)
    if not access_token:
        return _respuesta_error(
            "No hay una cuenta de Mercado Pago conectada. Vuelve a conectar la terminal en Ajustes → Terminales."
        )

    mesa_id = datos.get("mesa_id") or None
    if mesa_id and not _uuid_valido(mesa_id):
        return _respuesta_error("La mesa no es válida")
    if mesa_id:
        en_vuelo = query(
            "SELECT id FROM pagos_terminal WHERE tenant_id = %s AND mesa_id = %s::uuid "
            "AND estado IN ('enviando', 'pendiente', 'aprobado', 'cancelando', 'revisar') LIMIT 1",
            (tenant_id, mesa_id),
        )
        if en_vuelo:
            return _respuesta_error(
                "Ya hay un cobro en la terminal para esta mesa. Espera a que termine o cancélalo primero."
            )

    external_reference = f"nz{uuid.uuid4().hex}"
    idempotency_key = str(uuid.uuid4())
    cliente_id = datos.get("cliente_id") or None
    if cliente_id and not _uuid_valido(cliente_id):
        cliente_id = None
    ajuste_puntos = int(datos.get("ajuste_puntos") or 0)
    ajuste_concepto = datos.get("ajuste_concepto") or None
    if ajuste_puntos != 0 and not (ajuste_concepto or "").strip():
        return _respuesta_error("Indica el motivo del ajuste de puntos")
    snapshot = {
        "items": items,
        "pago": {
            "metodo": metodo,
            "propina": propina,
            "terminal_id": terminal_id,
            "referencia": external_reference,
        },
        "mesa_id": mesa_id,
        "cliente_id": cliente_id,
        "puntos_usados": 0,
        "ajuste_puntos": ajuste_puntos,
        "ajuste_concepto": ajuste_concepto,
    }

    conn = get_conn()
    pago_id: str | None = None
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO pagos_terminal "
                "(tenant_id, terminal_id, mesa_id, proveedor, external_reference, "
                " idempotency_key, monto, estado, snapshot) "
                "VALUES (%s, %s::uuid, %s::uuid, %s, %s, %s, %s, 'enviando', %s) "
                "RETURNING id",
                (
                    tenant_id, terminal_id, mesa_id, proveedor,
                    external_reference, idempotency_key, monto,
                    psycopg2.extras.Json(snapshot),
                ),
            )
            pago_id = str(cur.fetchone()["id"])
        conn.commit()
    except UniqueViolation:
        conn.rollback()
        return _respuesta_error(
            "Ya hay un cobro en la terminal para esta mesa. Espera a que termine o cancélalo primero."
        )
    except Exception:
        conn.rollback()
        logger.exception("No se pudo crear la intención de pago en terminal")
        return _respuesta_error("No se pudo iniciar el cobro en la terminal", tipo="interno")
    finally:
        release_conn(conn)

    try:
        orden = mercadopago.crear_orden(
            access_token,
            terminal_id=externo_id,
            monto=monto,
            external_reference=external_reference,
            idempotency_key=idempotency_key,
            descripcion=f"Venta {terminal.get('nombre') or ''}".strip(),
        )
    except mercadopago.ErrorMercadoPago as e:
        _marcar_error(pago_id, tenant_id, str(e))
        return _respuesta_error(str(e), tipo="proveedor")
    except Exception:
        logger.exception("Error inesperado al crear la orden en Mercado Pago")
        _marcar_error(pago_id, tenant_id, "Error inesperado al contactar a Mercado Pago")
        return _respuesta_error("Error inesperado al contactar a Mercado Pago", tipo="proveedor")

    estado = mercadopago.mapear_estado(orden.get("status"))
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE pagos_terminal SET proveedor_order_id = %s, estado = %s, "
                "estado_proveedor = %s, estado_detalle = %s, actualizado_en = NOW() "
                "WHERE id = %s::uuid AND tenant_id = %s "
                "RETURNING id, terminal_id, mesa_id, proveedor, proveedor_order_id, "
                "estado, estado_proveedor, estado_detalle, monto, mensaje, orden_id, creado_en",
                (
                    str(orden.get("id")), estado,
                    orden.get("status"), orden.get("status_detail"),
                    pago_id, tenant_id,
                ),
            )
            fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "pago": _fila_a_dict(fila)}
    except Exception:
        conn.rollback()
        logger.exception("La orden de Mercado Pago se creó pero no se pudo guardar su ID")
        return _respuesta_error(
            "El cobro se envió, pero no se pudo guardar el seguimiento. Revisa la terminal antes de reintentar.",
            tipo="interno",
        )
    finally:
        release_conn(conn)


def _actualizar_estado_desde_orden(tenant_id: str, pago_id: str, orden: dict) -> dict | None:
    """Aplica el status autoritativo de Mercado Pago a la fila local."""
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, estado, estado_proveedor FROM pagos_terminal "
                "WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (pago_id, tenant_id),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return None
            status = orden.get("status")
            detalle = orden.get("status_detail")
            nuevo = mercadopago.mapear_estado(status)
            actual = fila["estado"]
            if actual == "registrado":
                estado_final = actual
                mensaje = None
            elif actual == "aprobado":
                # Un pago ya aprobado no se degrada por una consulta posterior
                # (reembolsos se reflejan en estado_proveedor para auditoría).
                estado_final = actual
                mensaje = None
            elif nuevo == "pendiente":
                estado_final = "cancelando" if actual == "cancelando" else "pendiente"
                mensaje = None
            elif nuevo == "aprobado":
                estado_final = "aprobado"
                mensaje = None
            else:
                estado_final = nuevo
                mensaje = _mensaje_por_estado(nuevo)
            cur.execute(
                "UPDATE pagos_terminal SET estado = %s, estado_proveedor = %s, "
                "estado_detalle = %s, mensaje = %s, actualizado_en = NOW() "
                "WHERE id = %s::uuid AND tenant_id = %s "
                "RETURNING id, terminal_id, mesa_id, proveedor, proveedor_order_id, "
                "estado, estado_proveedor, estado_detalle, monto, mensaje, orden_id, creado_en",
                (estado_final, status, detalle, mensaje, pago_id, tenant_id),
            )
            actualizada = cur.fetchone()
        conn.commit()
        return _fila_a_dict(actualizada)
    except Exception:
        conn.rollback()
        logger.exception("No se pudo actualizar el estado del pago en terminal")
        return None
    finally:
        release_conn(conn)


def obtener_pago_terminal(tenant_id: str, pago_id: str, *, sincronizar: bool = True) -> dict | None:
    """Lee el pago y, si sigue en vuelo, consulta el estado real en el proveedor."""
    if not _uuid_valido(pago_id):
        return None
    filas = query(
        "SELECT id, terminal_id, mesa_id, proveedor, proveedor_order_id, estado, "
        "       estado_proveedor, estado_detalle, monto, mensaje, orden_id, creado_en, "
        "       actualizado_en "
        "FROM pagos_terminal WHERE id = %s::uuid AND tenant_id = %s",
        (pago_id, tenant_id),
    )
    if not filas:
        return None
    fila = _fila_a_dict(filas[0])
    if not sincronizar or not fila.get("proveedor_order_id"):
        return fila
    if fila["estado"] not in ("pendiente", "cancelando", "revisar", "enviando"):
        return fila
    try:
        token = obtener_credencial(tenant_id, fila["proveedor"])
        if not token:
            return fila
        orden = mercadopago.obtener_orden(token, fila["proveedor_order_id"])
    except mercadopago.ErrorMercadoPago as e:
        # Red caída o respuesta temporal: se conserva el estado actual y el POS
        # seguirá haciendo polling. No convertimos el pago en error por esto.
        fila["mensaje"] = str(e)
        return fila
    except Exception:
        logger.exception("Error inesperado consultando la orden de Mercado Pago")
        return fila
    actualizado = _actualizar_estado_desde_orden(tenant_id, pago_id, orden)
    return actualizado or fila


def finalizar_pago_terminal(tenant_id: str, pago_id: str) -> dict:
    """Registra la venta del pago aprobado. Idempotente vía cobrar_carrito."""
    if not _uuid_valido(pago_id):
        return _respuesta_error("Pago en terminal no encontrado", tipo="no_encontrado")
    filas = query(
        "SELECT id, estado, resultado, snapshot FROM pagos_terminal "
        "WHERE id = %s::uuid AND tenant_id = %s",
        (pago_id, tenant_id),
    )
    if not filas:
        return _respuesta_error("Pago en terminal no encontrado", tipo="no_encontrado")
    fila = filas[0]
    if fila["estado"] == "registrado" and fila.get("resultado"):
        return {**dict(fila["resultado"]), "ok": True}
    if fila["estado"] != "aprobado":
        return _respuesta_error(_mensaje_por_estado(fila["estado"]) or "El pago aún no está aprobado")

    snap = fila.get("snapshot") or {}
    if isinstance(snap, str):
        import json
        snap = json.loads(snap)
    resultado = cobrar_carrito(
        snap.get("items") or [],
        tenant_id,
        pago=snap.get("pago"),
        mesa_id=snap.get("mesa_id"),
        cliente_id=snap.get("cliente_id"),
        puntos_usados=0,
        ajuste_puntos=int(snap.get("ajuste_puntos") or 0),
        ajuste_concepto=snap.get("ajuste_concepto"),
        pago_terminal_id=pago_id,
    )
    if not resultado.get("ok"):
        # El dinero ya se cobró: se deja constancia visible del error para
        # reintentar el registro sin volver a mandar el cobro a la terminal.
        mensaje = f"Pago aprobado, pero no se pudo registrar la venta: {resultado.get('mensaje', 'error desconocido')}"
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pagos_terminal SET mensaje = %s, actualizado_en = NOW() "
                    "WHERE id = %s::uuid AND tenant_id = %s AND estado = 'aprobado'",
                    (mensaje[:500], pago_id, tenant_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            release_conn(conn)
    return resultado


def cancelar_pago_terminal(tenant_id: str, pago_id: str) -> dict:
    """Cancela un cobro todavía no aprobado en el proveedor."""
    if not _uuid_valido(pago_id):
        return _respuesta_error("Pago en terminal no encontrado", tipo="no_encontrado")
    filas = query(
        "SELECT id, estado, proveedor, proveedor_order_id, external_reference "
        "FROM pagos_terminal WHERE id = %s::uuid AND tenant_id = %s",
        (pago_id, tenant_id),
    )
    if not filas:
        return _respuesta_error("Pago en terminal no encontrado", tipo="no_encontrado")
    fila = filas[0]
    estado = fila["estado"]
    if estado == "registrado":
        return _respuesta_error("La venta de este pago ya fue registrada")
    if estado == "aprobado":
        return _respuesta_error(
            "El pago ya fue aprobado en la terminal; ya no se puede cancelar desde el gestor. Termina de registrarlo."
        )
    if estado in ("cancelado", "rechazado", "expirado"):
        actual = obtener_pago_terminal(tenant_id, pago_id, sincronizar=False)
        return {"ok": True, "pago": actual}
    if not fila.get("proveedor_order_id"):
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pagos_terminal SET estado = 'cancelado', actualizado_en = NOW() "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    (pago_id, tenant_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            release_conn(conn)
        return {"ok": True, "pago": obtener_pago_terminal(tenant_id, pago_id, sincronizar=False)}

    token = obtener_credencial(tenant_id, fila["proveedor"])
    if not token:
        return _respuesta_error("No hay credenciales de Mercado Pago conectadas")
    try:
        respuesta_cancel = mercadopago.cancelar_orden(
            token, fila["proveedor_order_id"], str(uuid.uuid4())
        )
    except mercadopago.ErrorMercadoPago as e:
        return _respuesta_error(str(e), tipo="proveedor")

    status = respuesta_cancel.get("status")
    nuevo = mercadopago.mapear_estado(status)
    if nuevo == "cancelado":
        estado_final = "cancelado"
    elif nuevo == "rechazado":
        estado_final = "rechazado"
    elif nuevo == "expirado":
        estado_final = "expirado"
    elif nuevo == "aprobado":
        estado_final = "aprobado"
    else:
        # MP responde 202 mientras la terminal confirma la cancelación.
        estado_final = "cancelando"
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pagos_terminal SET estado = %s, estado_proveedor = %s, "
                "estado_detalle = %s, actualizado_en = NOW() "
                "WHERE id = %s::uuid AND tenant_id = %s",
                (estado_final, status, respuesta_cancel.get("status_detail"), pago_id, tenant_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)
    return {"ok": True, "pago": obtener_pago_terminal(tenant_id, pago_id, sincronizar=False)}


def procesar_webhook_mercadopago(order_id: str) -> dict:
    """Webhook de Mercado Pago: señal para consultar la orden y finalizar.

    No se confía en el cuerpo del webhook: siempre se hace GET /v1/orders/{id}
    con el token del tenant dueño de esa orden.
    """
    order_id = str(order_id or "").strip()
    if not order_id:
        return {"ok": True, "ignorado": True}
    filas = query(
        "SELECT id, tenant_id FROM pagos_terminal "
        "WHERE proveedor = 'mercadopago' AND proveedor_order_id = %s LIMIT 1",
        (order_id,),
    )
    if not filas:
        return {"ok": True, "ignorado": True}
    pago_id = str(filas[0]["id"])
    tenant_id = str(filas[0]["tenant_id"])
    actual = obtener_pago_terminal(tenant_id, pago_id, sincronizar=True)
    if not actual:
        return {"ok": True, "ignorado": True}
    if actual.get("estado") == "aprobado" and not actual.get("orden_id"):
        resultado = finalizar_pago_terminal(tenant_id, pago_id)
        if not resultado.get("ok"):
            logger.error(
                "Webhook MP: pago %s aprobado pero no se pudo registrar la venta: %s",
                pago_id, resultado.get("mensaje"),
            )
    return {"ok": True, "estado": (actual.get("estado") if not actual.get("orden_id") else "registrado")}


def listar_pagos_terminal_pendientes(tenant_id: str, limit: int = 30) -> list[dict]:
    filas = query(
        "SELECT id, terminal_id, mesa_id, proveedor, proveedor_order_id, estado, "
        "       estado_proveedor, estado_detalle, monto, mensaje, orden_id, creado_en "
        "FROM pagos_terminal WHERE tenant_id = %s "
        "AND estado IN ('pendiente', 'cancelando', 'aprobado', 'revisar', 'error') "
        "ORDER BY creado_en DESC LIMIT %s",
        (tenant_id, limit),
    )
    return [_fila_a_dict(f) for f in filas]
