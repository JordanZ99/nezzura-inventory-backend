# ==============================================================================
# backend/database/mcp_anulaciones.py
# Anulaciones, eliminación lógica y deshacer para el conector MCP (P0).
#
# Todas son acciones DESTRUCTIVAS: siguen el patrón borrador → confirmar.
#   - anular_gasto / eliminar_gasto / anular_venta / anular_entrada y
#     deshacer_ultima_accion son los PRIMEROS pasos: validan, arman el diff y
#     guardan un borrador. NO tocan nada.
#   - confirmar_anulacion(borrador_id) aplica SOLO lo guardado.
#   - motivo es obligatorio en toda anulación/eliminación/deshacer.
#   - Toda acción queda en registro_actividad con clave_id, motivo y antes/después.
#   - Si una dependencia ya cambió (stock insuficiente, ticket ya anulado, valores
#     distintos) se devuelve error estructurado; nunca reversión parcial callada.
# ==============================================================================

from uuid import UUID

from database import mcp_borradores
from database.actividad import registrar_actividad
from database.conexion import query
from database.gastos import (
    descartar_gasto_mcp,
    eliminar_gasto_soft,
    get_gasto,
)


def _texto(valor) -> str:
    return (str(valor) if valor is not None else "").strip()


def _motivo_ok(motivo) -> str:
    m = _texto(motivo)
    if not m:
        return ""
    if len(m) > 300:
        return ""
    return m


def _uuid_ok(valor) -> bool:
    try:
        UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _error(codigo: str, mensaje: str, **extra) -> dict:
    salida = {"error": mensaje, "codigo": codigo}
    salida.update(extra)
    return salida


def _siguiente_paso(accion: str) -> str:
    return (
        f"Nada se ha cambiado todavía. Muestra el resumen y el diff al dueño y, "
        f"solo si aprueba, llama a confirmar_anulacion con este borrador_id."
    )


# ── PROPOSERS ────────────────────────────────────────────────────────────────

def proponer_anular_gasto(tenant_id: str, clave_id: int, gasto_id: int, motivo: str) -> dict:
    motivo_ok = _motivo_ok(motivo)
    if not motivo_ok:
        return _error("MOTIVO_REQUERIDO", "Indica 'motivo' (1-300 caracteres): por qué se anula el gasto.", campo="motivo")
    try:
        gasto_id = int(gasto_id)
    except (TypeError, ValueError):
        return _error("ID_INVALIDO", "El id del gasto debe ser un número.", campo="gasto_id")
    gasto = get_gasto(tenant_id, gasto_id, incluir_eliminados=False)
    if not gasto:
        return _error("GASTO_NO_ENCONTRADO", f"No existe un gasto activo con id {gasto_id}.")
    if (gasto.get("estado") or "").lower() == "descartado":
        return _error("YA_ANULADO", f"El gasto #{gasto_id} ya estaba anulado (descartado).")
    diff = {
        "estado": [gasto.get("estado"), "descartado"],
        "gasto": f"#{gasto_id} {gasto.get('descripcion')} (${gasto.get('monto')}, {gasto.get('fecha')})",
    }
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "anular_gasto",
        "entidad_id": gasto_id,
        "motivo": motivo_ok,
        "base": gasto,
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "anular_gasto",
        "entidad_id": gasto_id,
        "cambios_propuestos": diff,
        "resumen": f"Anular gasto #{gasto_id} '{gasto.get('descripcion')}' (${gasto.get('monto')}): {motivo_ok}",
        "siguiente_paso": _siguiente_paso("anular_gasto"),
    }


def proponer_eliminar_gasto(tenant_id: str, clave_id: int, gasto_id: int, motivo: str = "") -> dict:
    motivo_ok = _motivo_ok(motivo)
    if not motivo_ok:
        return _error("MOTIVO_REQUERIDO", "Indica 'motivo' (1-300 caracteres): por qué se elimina el gasto.", campo="motivo")
    try:
        gasto_id = int(gasto_id)
    except (TypeError, ValueError):
        return _error("ID_INVALIDO", "El id del gasto debe ser un número.", campo="gasto_id")
    gasto = get_gasto(tenant_id, gasto_id, incluir_eliminados=False)
    if not gasto:
        return _error("GASTO_NO_ENCONTRADO", f"No existe un gasto activo con id {gasto_id}.")
    diff = {
        "eliminado": [False, True],
        "gasto": f"#{gasto_id} {gasto.get('descripcion')} (${gasto.get('monto')}, {gasto.get('fecha')})",
    }
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "eliminar_gasto",
        "entidad_id": gasto_id,
        "motivo": motivo_ok or None,
        "base": gasto,
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "eliminar_gasto",
        "entidad_id": gasto_id,
        "cambios_propuestos": diff,
        "resumen": f"Eliminar (soft delete) gasto #{gasto_id} '{gasto.get('descripcion')}' (${gasto.get('monto')})",
        "siguiente_paso": _siguiente_paso("eliminar_gasto"),
    }


def proponer_anular_venta(
    tenant_id: str, clave_id: int, venta_id: int | None = None,
    orden_id: str | None = None, motivo: str = "",
) -> dict:
    motivo_ok = _motivo_ok(motivo)
    if not motivo_ok:
        return _error("MOTIVO_REQUERIDO", "Indica 'motivo' (1-300 caracteres): por qué se anula la venta o el ticket.", campo="motivo")
    if (venta_id is None and not orden_id) or (venta_id is not None and orden_id):
        return _error("ALCANCE_INVALIDO", "Envía venta_id (un renglón) O orden_id (ticket completo), no ambos.", campo="venta_id/orden_id")

    if venta_id is not None:
        try:
            venta_id = int(venta_id)
        except (TypeError, ValueError):
            return _error("ID_INVALIDO", "El venta_id debe ser un número.", campo="venta_id")
        filas = query(
            "SELECT id, n_ticket, Producto AS producto, Cantidad AS cantidad, "
            "Precio_Real AS precio_real, Total_Venta AS total, Estado AS estado, "
            "tipo_producto, variacion, ID_Lote AS id_lote, orden_id "
            "FROM ventas WHERE id = %s AND tenant_id = %s",
            (venta_id, tenant_id),
        )
        if not filas:
            return _error("VENTA_NO_ENCONTRADA", f"No existe la venta con id {venta_id}.")
        v = filas[0]
        if (v.get("estado") or "") == "Inactivo":
            return _error("YA_ANULADA", f"La venta #{venta_id} ya estaba anulada.")
        diff = {
            "producto": v.get("producto"),
            "cantidad": float(v.get("cantidad") or 0),
            "total": round(float(v.get("total") or 0), 2),
            "estado": ["Activo", "Inactivo"],
            "stock": (
                f"devuelve {float(v.get('cantidad') or 0):g} u. "
                + (f"al lote {v.get('id_lote')}" if v.get("id_lote") else "revirtiendo el consumo de la receta")
                if (v.get("tipo_producto") or "stock") != "servicio"
                else "sin inventario (servicio/venta libre)"
            ),
        }
        if v.get("orden_id"):
            diff["ticket"] = v.get("n_ticket")
        datos = {
            "tipo": "anular_venta",
            "alcance": "renglon",
            "entidad_id": venta_id,
            "orden_id": str(v["orden_id"]) if v.get("orden_id") else None,
            "motivo": motivo_ok,
            "base": {
                "producto": v.get("producto"),
                "cantidad": float(v.get("cantidad") or 0),
                "total": round(float(v.get("total") or 0), 2),
                "n_ticket": v.get("n_ticket"),
            },
        }
        resumen = (
            f"Anular renglón de venta #{venta_id} ('{v.get('producto')}', "
            f"{float(v.get('cantidad') or 0):g} u., ${float(v.get('total') or 0):.2f}): {motivo_ok}"
        )
    else:
        orden_id = _texto(orden_id)
        if not _uuid_ok(orden_id):
            return _error("ID_INVALIDO", f"El orden_id '{orden_id}' no tiene formato válido (UUID).", campo="orden_id")
        ordenes = query(
            "SELECT id, n_ticket, estado, total, ganancia, cantidad_items "
            "FROM ordenes WHERE id = %s::uuid AND tenant_id = %s",
            (orden_id, tenant_id),
        )
        if not ordenes:
            return _error("TICKET_NO_ENCONTRADO", f"No existe el ticket/orden {orden_id}.")
        o = ordenes[0]
        if (o.get("estado") or "") == "Anulada":
            return _error("YA_ANULADA", f"El ticket #{o.get('n_ticket')} ya estaba anulado.")
        renglones = query(
            "SELECT id, Producto AS producto, Cantidad AS cantidad, Total_Venta AS total, "
            "Estado AS estado, tipo_producto, ID_Lote AS id_lote "
            "FROM ventas WHERE orden_id = %s::uuid AND tenant_id = %s "
            "AND estado != 'Inactivo' ORDER BY id ASC",
            (orden_id, tenant_id),
        )
        if not renglones:
            return _error("SIN_RENGLONES", f"El ticket #{o.get('n_ticket')} no tiene renglones activos.")
        diff = {
            "ticket": o.get("n_ticket"),
            "estado": [o.get("estado"), "Anulada"],
            "renglones": [
                {
                    "id": r["id"],
                    "producto": r.get("producto"),
                    "cantidad": float(r.get("cantidad") or 0),
                    "total": round(float(r.get("total") or 0), 2),
                }
                for r in renglones
            ],
            "total": round(float(o.get("total") or 0), 2),
            "stock": f"devuelve el stock/consumo de {len(renglones)} renglón(es)",
        }
        datos = {
            "tipo": "anular_venta",
            "alcance": "ticket",
            "entidad_id": orden_id,
            "n_ticket": o.get("n_ticket"),
            "motivo": motivo_ok,
            "base": {
                "n_ticket": o.get("n_ticket"),
                "total": round(float(o.get("total") or 0), 2),
                "renglones": len(renglones),
            },
        }
        resumen = f"Anular ticket #{o.get('n_ticket')} completo (${float(o.get('total') or 0):.2f}, {len(renglones)} renglones): {motivo_ok}"

    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, datos)
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "anular_venta",
        "alcance": datos["alcance"],
        "entidad_id": datos["entidad_id"],
        "cambios_propuestos": diff,
        "resumen": resumen,
        "siguiente_paso": _siguiente_paso("anular_venta"),
    }


def proponer_anular_entrada(
    tenant_id: str, clave_id: int, entrada_id: str, motivo: str,
) -> dict:
    motivo_ok = _motivo_ok(motivo)
    if not motivo_ok:
        return _error("MOTIVO_REQUERIDO", "Indica 'motivo' (1-300 caracteres): por qué se anula la entrada.", campo="motivo")
    entrada_id = _texto(entrada_id)
    if not entrada_id:
        return _error("ID_REQUERIDO", "Envía el entrada_id.", campo="entrada_id")
    if not _uuid_ok(entrada_id):
        return _error("ID_INVALIDO", f"El entrada_id '{entrada_id}' no tiene formato válido (UUID).", campo="entrada_id")
    filas = query(
        "SELECT e.id, e.producto, e.cantidad, e.id_lote, e.anulada_en, "
        "l.Stock_Lote AS stock_lote, l.Producto AS lote_producto "
        "FROM mcp_entradas e "
        "LEFT JOIN lotes l ON l.ID_Lote = e.id_lote AND l.tenant_id = e.tenant_id "
        "WHERE e.id = %s::uuid AND e.tenant_id = %s",
        (entrada_id, tenant_id),
    )
    if not filas:
        return _error("ENTRADA_NO_ENCONTRADA", f"No existe una entrada con id {entrada_id}.")
    e = filas[0]
    if e.get("anulada_en"):
        return _error("YA_ANULADA", "La entrada ya estaba anulada.")
    if not e.get("id_lote") or not e.get("lote_producto"):
        return _error("LOTE_NO_EXISTE", "El lote de la entrada ya no existe: no se puede revertir de forma segura.")
    cantidad = float(e.get("cantidad") or 0)
    stock_actual = float(e.get("stock_lote") or 0)
    if stock_actual + 1e-9 < cantidad:
        return _error(
            "STOCK_INSUFICIENTE",
            f"No se puede anular la entrada: el lote tiene {stock_actual:g} u. y la "
            f"entrada fue de {cantidad:g} u. (parte ya se movió).",
            stock_actual=stock_actual,
            cantidad_entrada=cantidad,
        )
    diff = {
        "producto": e.get("producto"),
        "cantidad": cantidad,
        "id_lote": e.get("id_lote"),
        "stock_lote": [stock_actual, round(stock_actual - cantidad, 3)],
        "estado": ["activa", "anulada"],
    }
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "anular_entrada",
        "entidad_id": entrada_id,
        "motivo": motivo_ok,
        "base": {
            "producto": e.get("producto"),
            "cantidad": cantidad,
            "id_lote": e.get("id_lote"),
        },
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "anular_entrada",
        "entidad_id": entrada_id,
        "cambios_propuestos": diff,
        "resumen": f"Anular entrada de '{e.get('producto')}' (+{cantidad:g} u., lote {e.get('id_lote')}): {motivo_ok}",
        "siguiente_paso": _siguiente_paso("anular_entrada"),
    }


def proponer_deshacer_ultima_accion(
    tenant_id: str, clave_id: int, motivo: str = "",
) -> dict:
    """
    Prepara deshacer la ÚLTIMA acción exitosa de ESTA clave (últimas 24 h).
    No toca nada: guarda un borrador que confirmar_anulacion aplicará.
    Si la acción no es reversible o sus dependencias cambiaron, error
    estructurado (no adivina ni deshace a medias).
    """
    motivo_ok = _motivo_ok(motivo) or "Deshacer última acción"
    if len(motivo_ok) > 300:
        return _error("MOTIVO_INVALIDO", "El motivo no puede pasar de 300 caracteres.", campo="motivo")
    ultimo = mcp_borradores.ultimo_recibo(tenant_id, clave_id)
    if not ultimo:
        return _error("SIN_ACCIONES", "No hay acciones recientes de esta clave que se puedan deshacer (últimas 24 h).")
    datos_orig = ultimo.get("datos") or {}
    res = ultimo.get("resultado") or {}
    tipo_orig = datos_orig.get("tipo") or "desconocido"
    recibo_token = ultimo["token"]

    draft = None
    diff = None
    resumen = None

    if tipo_orig == "registrar_venta":
        orden_id = res.get("orden_id") or res.get("id")
        if not orden_id:
            return _error("NO_REVERSIBLE", "El recibo de la venta no tiene orden_id: no se puede deshacer.", accion=tipo_orig)
        o = query(
            "SELECT estado, n_ticket, total FROM ordenes WHERE id = %s::uuid AND tenant_id = %s",
            (orden_id, tenant_id),
        )
        if not o:
            return _error("DEPENDENCIA_CAMBIADA", "El ticket de la última venta ya no existe.", accion=tipo_orig)
        if (o[0].get("estado") or "") == "Anulada":
            return _error("DEPENDENCIA_CAMBIADA", "El ticket de la última venta ya está anulado.", accion=tipo_orig)
        draft = {
            "accion_original": "registrar_venta",
            "tipo_objetivo": "anular_venta_ticket",
            "target": str(orden_id),
            "n_ticket": o[0].get("n_ticket"),
        }
        diff = {
            "ticket": o[0].get("n_ticket"),
            "estado": [o[0].get("estado"), "Anulada"],
            "total": round(float(o[0].get("total") or 0), 2),
        }
        resumen = f"Deshacer venta (ticket #{o[0].get('n_ticket')}, ${float(o[0].get('total') or 0):.2f}): {motivo_ok}"

    elif tipo_orig == "registrar_gasto":
        gasto_id = res.get("id") or res.get("gasto_id")
        gasto = get_gasto(tenant_id, int(gasto_id), incluir_eliminados=False) if gasto_id else None
        if not gasto:
            return _error("DEPENDENCIA_CAMBIADA", "El gasto de la última acción ya no existe o fue eliminado.", accion=tipo_orig)
        if (gasto.get("estado") or "").lower() == "descartado":
            return _error("DEPENDENCIA_CAMBIADA", "El gasto de la última acción ya estaba anulado.", accion=tipo_orig)
        draft = {
            "accion_original": "registrar_gasto",
            "tipo_objetivo": "anular_gasto",
            "target": int(gasto_id),
        }
        diff = {
            "gasto": f"#{gasto_id} {gasto.get('descripcion')} (${gasto.get('monto')})",
            "estado": [gasto.get("estado"), "descartado"],
        }
        resumen = f"Deshacer gasto #{gasto_id} '{gasto.get('descripcion')}' (${gasto.get('monto')}): {motivo_ok}"

    elif tipo_orig == "entrada_inventario":
        entrada_id = res.get("entrada_id") or res.get("id")
        if not _uuid_ok(entrada_id):
            return _error("NO_REVERSIBLE", "El recibo de la entrada no tiene un id válido.", accion=tipo_orig)
        filas = query(
            "SELECT e.id, e.producto, e.cantidad, e.id_lote, e.anulada_en, "
            "l.Stock_Lote AS stock_lote, l.Producto AS lote_producto "
            "FROM mcp_entradas e LEFT JOIN lotes l "
            "  ON l.ID_Lote = e.id_lote AND l.tenant_id = e.tenant_id "
            "WHERE e.id = %s::uuid AND e.tenant_id = %s",
            (str(entrada_id or ""), tenant_id),
        )
        if not filas:
            return _error("DEPENDENCIA_CAMBIADA", "La entrada de la última acción ya no existe.", accion=tipo_orig)
        e = filas[0]
        if e.get("anulada_en"):
            return _error("DEPENDENCIA_CAMBIADA", "La entrada de la última acción ya estaba anulada.", accion=tipo_orig)
        cantidad = float(e.get("cantidad") or 0)
        stock = float(e.get("stock_lote") or 0)
        if not e.get("lote_producto") or stock + 1e-9 < cantidad:
            return _error(
                "DEPENDENCIA_CAMBIADA",
                f"El lote de la entrada ya no tiene stock suficiente para revertirla ({stock:g} de {cantidad:g} u.).",
                accion=tipo_orig,
            )
        draft = {
            "accion_original": "entrada_inventario",
            "tipo_objetivo": "anular_entrada",
            "target": str(entrada_id),
        }
        diff = {
            "producto": e.get("producto"),
            "cantidad": cantidad,
            "stock_lote": [stock, round(stock - cantidad, 3)],
        }
        resumen = f"Deshacer entrada de '{e.get('producto')}' (+{cantidad:g} u.): {motivo_ok}"

    elif tipo_orig == "editar_gasto":
        anteriores = datos_orig.get("anteriores")
        valores = datos_orig.get("datos") or {}
        if not isinstance(anteriores, dict):
            return _error("NO_REVERSIBLE", "Esa edición de gasto no guardó sus valores previos: no se puede deshacer.", accion=tipo_orig)
        gasto_id = datos_orig.get("entidad_id")
        gasto = get_gasto(tenant_id, int(gasto_id), incluir_eliminados=False) if gasto_id else None
        if not gasto:
            return _error("DEPENDENCIA_CAMBIADA", "El gasto editado ya no existe.", accion=tipo_orig)
        actual = (gasto.get("monto"), gasto.get("categoria"), gasto.get("descripcion"))
        esperado = (
            round(float(valores.get("monto") or 0), 2),
            valores.get("categoria") or "",
            valores.get("descripcion") or "",
        )
        if (round(float(actual[0] or 0), 2), actual[1] or "", actual[2] or "") != esperado:
            return _error("DEPENDENCIA_CAMBIADA", "El gasto cambió después de la edición: no se revierte a ciegas.", accion=tipo_orig)
        draft = {
            "accion_original": "editar_gasto",
            "tipo_objetivo": "revertir_gasto",
            "target": int(gasto_id),
            "anteriores": anteriores,
        }
        diff = {"valores": [valores, anteriores]}
        resumen = f"Deshacer edición del gasto #{gasto_id} (volver a ${anteriores.get('monto')}): {motivo_ok}"

    elif tipo_orig == "editar_venta":
        if datos_orig.get("swap_producto"):
            return _error("NO_REVERSIBLE", "Deshacer un cambio de producto todavía no está soportado; usa anular/editar con confirmación.", accion=tipo_orig)
        anteriores = datos_orig.get("anteriores")
        valores = datos_orig.get("datos") or {}
        if not isinstance(anteriores, dict):
            return _error("NO_REVERSIBLE", "Esa edición de venta no guardó sus valores previos.", accion=tipo_orig)
        venta_id = datos_orig.get("entidad_id")
        filas = query(
            "SELECT Cantidad AS cantidad, Precio_Real AS precio_real, Costo_Unitario AS costo_unitario, "
            "Estado AS estado FROM ventas WHERE id = %s AND tenant_id = %s",
            (venta_id, tenant_id),
        )
        if not filas:
            return _error("DEPENDENCIA_CAMBIADA", "La venta editada ya no existe.", accion=tipo_orig)
        v = filas[0]
        if (v.get("estado") or "") == "Inactivo":
            return _error("DEPENDENCIA_CAMBIADA", "La venta editada fue anulada después.", accion=tipo_orig)
        if round(float(v.get("cantidad") or 0), 3) != round(float(valores.get("cantidad") or 0), 3) \
                or round(float(v.get("precio_real") or 0), 2) != round(float(valores.get("precio_real") or 0), 2):
            return _error("DEPENDENCIA_CAMBIADA", "La venta cambió después de la edición: no se revierte a ciegas.", accion=tipo_orig)
        draft = {
            "accion_original": "editar_venta",
            "tipo_objetivo": "revertir_venta",
            "target": int(venta_id),
            "anteriores": anteriores,
        }
        diff = {"valores": [valores, anteriores]}
        resumen = f"Deshacer edición de la venta #{venta_id} (volver a {anteriores.get('cantidad')} u. × ${anteriores.get('precio_real')}): {motivo_ok}"

    else:
        return _error(
            "NO_REVERSIBLE",
            f"La última acción ('{tipo_orig}') no se puede deshacer automáticamente. "
            "Si necesitas revertirla, usa una anulación específica.",
            accion=tipo_orig,
        )

    datos_final = {"tipo": "deshacer_accion", "recibo_token": recibo_token, "motivo": motivo_ok}
    datos_final.update(draft)
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, datos_final)
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "deshacer_accion",
        "accion_original": tipo_orig,
        "cambios_propuestos": diff,
        "resumen": resumen,
        "siguiente_paso": _siguiente_paso("deshacer_accion"),
    }


# ── CONFIRMAR ────────────────────────────────────────────────────────────────

def _log(tenant_id, dominio, entidad, accion, resumen, entidad_id, detalle, clave_id, motivo):
    try:
        registrar_actividad(
            tenant_id, dominio, entidad, accion,
            resumen=resumen,
            entidad_id=entidad_id,
            detalle=detalle,
            clave_id=clave_id,
            motivo=motivo,
        )
    except Exception:
        pass


def confirmar_anulacion(tenant_id: str, clave_id: int, datos: dict) -> dict:
    """Aplica SOLO lo guardado en el borrador de anulación/eliminación/deshacer."""
    tipo = datos.get("tipo")
    motivo = datos.get("motivo") or ""

    if tipo == "anular_gasto":
        gasto_id = datos.get("entidad_id")
        r = descartar_gasto_mcp(int(gasto_id), tenant_id)
        if not r.get("ok"):
            return _error("GASTO_NO_ENCONTRADO", r.get("mensaje") or "No se pudo anular el gasto.")
        base = datos.get("base") or {}
        _log(
            tenant_id, "gasto", "gasto", "anular",
            f"El agente IA anuló el gasto #{gasto_id} '{base.get('descripcion')}' (${base.get('monto')}): {motivo}",
            gasto_id,
            {"origen": "agente_ia", "estado": [base.get("estado"), "descartado"],
             "descripcion": base.get("descripcion"), "monto": base.get("monto")},
            clave_id, motivo,
        )
        return {"ok": True, "id": gasto_id, "gasto_id": gasto_id, "estado": "descartado"}

    if tipo == "eliminar_gasto":
        gasto_id = datos.get("entidad_id")
        r = eliminar_gasto_soft(int(gasto_id), tenant_id, motivo)
        if not r.get("ok"):
            return _error("GASTO_NO_ENCONTRADO", r.get("mensaje") or "No se pudo eliminar el gasto.")
        base = datos.get("base") or {}
        _log(
            tenant_id, "gasto", "gasto", "eliminar",
            f"El agente IA eliminó (soft delete) el gasto #{gasto_id} '{base.get('descripcion')}' (${base.get('monto')})",
            gasto_id,
            {"origen": "agente_ia", "eliminado": [False, True],
             "descripcion": base.get("descripcion"), "monto": base.get("monto")},
            clave_id, motivo or None,
        )
        return {"ok": True, "id": gasto_id, "gasto_id": gasto_id, "estado": "eliminado"}

    if tipo == "anular_venta":
        from database.ventas import anular_orden, eliminar_venta

        alcance = datos.get("alcance")
        base = datos.get("base") or {}
        if alcance == "renglon":
            venta_id = int(datos.get("entidad_id"))
            r = eliminar_venta(venta_id, tenant_id)
            if not r.get("ok"):
                if "Ya anulada" in str(r.get("mensaje") or ""):
                    return _error("YA_ANULADA", "La venta ya estaba anulada.")
                return _error("NO_SE_PUDO_ANULAR", r.get("mensaje") or "No se pudo anular la venta.")
            _log(
                tenant_id, "venta", "venta", "anular",
                f"El agente IA anuló el renglón de venta #{venta_id} '{base.get('producto')}' "
                f"({base.get('cantidad')} u., ${base.get('total')}): {motivo}",
                venta_id,
                {"origen": "agente_ia", "alcance": "renglon",
                 "stock_restaurado": r.get("stock_restaurado"),
                 "estado": ["Activo", "Inactivo"],
                 "producto": base.get("producto"), "cantidad": base.get("cantidad"),
                 "total": base.get("total")},
                clave_id, motivo,
            )
            return {
                "ok": True, "id": venta_id, "venta_id": venta_id,
                "estado": "Inactivo",
                "stock_restaurado": r.get("stock_restaurado"),
            }
        if alcance == "ticket":
            orden_id = str(datos.get("entidad_id"))
            r = anular_orden(orden_id, tenant_id)
            if not r.get("ok"):
                return _error("NO_SE_PUDO_ANULAR", r.get("mensaje") or "No se pudo anular el ticket.")
            _log(
                tenant_id, "venta", "orden", "anular",
                f"El agente IA anuló el ticket #{datos.get('n_ticket')} completo "
                f"(${base.get('total')}, {base.get('renglones')} renglones): {motivo}",
                orden_id,
                {"origen": "agente_ia", "alcance": "ticket",
                 "n_ticket": datos.get("n_ticket"), "total": base.get("total"),
                 "renglones": base.get("renglones"),
                 "anuladas": r.get("anuladas"),
                 "stock_restaurado": r.get("stock_restaurado"),
                 "estado": ["Activa", "Anulada"]},
                clave_id, motivo,
            )
            return {
                "ok": True, "id": orden_id, "orden_id": orden_id,
                "n_ticket": datos.get("n_ticket"),
                "estado": "Anulada",
                "anuladas": r.get("anuladas"),
                "stock_restaurado": r.get("stock_restaurado"),
            }
        return _error("ALCANCE_INVALIDO", "Borrador de anulación sin alcance válido.")

    if tipo == "anular_entrada":
        from database.mcp_compras import anular_entrada_ejecutar
        r = anular_entrada_ejecutar(tenant_id, str(datos.get("entidad_id")), motivo, clave_id=clave_id)
        if not r.get("ok"):
            return r
        return r

    if tipo == "cancelar_comanda":
        from database.mesas import cancelar_orden_mesa
        mesa_id = str(datos.get("entidad_id"))
        base = datos.get("base") or {}
        r = cancelar_orden_mesa(mesa_id, tenant_id)
        if not r.get("ok"):
            return _error("NO_SE_PUDO_CANCELAR", r.get("mensaje") or "No se pudo cancelar la comanda.")
        _log(
            tenant_id, "venta", "mesa", "anular",
            f"El agente IA canceló la comanda de {datos.get('mesa_nombre')} "
            f"({base.get('items')} renglón(es), ${base.get('total')}): {motivo}",
            mesa_id,
            {"origen": "agente_ia", "mesa_nombre": datos.get("mesa_nombre"),
             "items": base.get("items"), "total": base.get("total"),
             "cancelados": r.get("cancelados"), "estado": ["Ocupada/Cuenta", "Libre"]},
            clave_id, motivo,
        )
        return {
            "ok": True,
            "id": mesa_id,
            "mesa_id": mesa_id,
            "mesa_nombre": datos.get("mesa_nombre"),
            "estado": "Libre",
            "cancelados": r.get("cancelados"),
        }

    if tipo == "deshacer_accion":
        objetivo = datos.get("tipo_objetivo")
        target = datos.get("target")
        base = None
        resultado = None
        dominio_deshacer = None
        entidad_deshacer = None

        if objetivo == "anular_venta_ticket":
            from database.ventas import anular_orden
            r = anular_orden(str(target), tenant_id)
            if not r.get("ok"):
                return _error("NO_SE_PUDO_DESHACER", r.get("mensaje") or "No se pudo anular el ticket.")
            resultado = {
                "ok": True, "id": str(target), "orden_id": str(target),
                "n_ticket": datos.get("n_ticket"), "estado": "Anulada",
                "anuladas": r.get("anuladas"), "stock_restaurado": r.get("stock_restaurado"),
            }
            base = {"n_ticket": datos.get("n_ticket"), "accion_original": "registrar_venta"}
            dominio_deshacer, entidad_deshacer = "venta", "orden"
        elif objetivo == "anular_gasto":
            r = descartar_gasto_mcp(int(target), tenant_id)
            if not r.get("ok"):
                return _error("DEPENDENCIA_CAMBIADA", r.get("mensaje") or "No se pudo anular el gasto.")
            resultado = {"ok": True, "id": int(target), "gasto_id": int(target), "estado": "descartado"}
            base = {"accion_original": "registrar_gasto"}
            dominio_deshacer, entidad_deshacer = "gasto", "gasto"
        elif objetivo == "anular_entrada":
            from database.mcp_compras import anular_entrada_ejecutar
            r = anular_entrada_ejecutar(
                tenant_id, str(target), motivo, clave_id=clave_id,
                accion_log="deshacer",
            )
            if not r.get("ok"):
                return r
            resultado = r
            base = {"accion_original": "entrada_inventario"}
            dominio_deshacer, entidad_deshacer = "producto", "entrada"
        elif objetivo == "revertir_gasto":
            anteriores = datos.get("anteriores") or {}
            from database.gastos import actualizar_gasto
            r = actualizar_gasto(
                gasto_id=int(target),
                monto=float(anteriores.get("monto") or 0),
                categoria=anteriores.get("categoria") or "",
                descripcion=anteriores.get("descripcion") or "",
                tenant_id=tenant_id,
                origen="agente_ia",
                clave_id=clave_id,
            )
            if not r.get("ok"):
                return _error("NO_SE_PUDO_DESHACER", "No se pudo revertir el gasto.")
            fila = query(
                "SELECT Estado AS estado FROM gastos WHERE id = %s AND Tenant_ID = %s",
                (int(target), tenant_id),
            )
            resultado = {"ok": True, "id": int(target), "gasto_id": int(target),
                         "estado": (fila[0]["estado"] if fila else None)}
            base = {"accion_original": "editar_gasto", "restaurado": anteriores}
            dominio_deshacer, entidad_deshacer = "gasto", "gasto"
        elif objetivo == "revertir_venta":
            anteriores = datos.get("anteriores") or {}
            from database.ventas import actualizar_venta
            cantidad = float(anteriores.get("cantidad") or 0)
            precio = float(anteriores.get("precio_real") or 0)
            costo = float(anteriores.get("costo_unitario") or 0)
            r = actualizar_venta(
                venta_id=int(target),
                fecha=anteriores.get("fecha") or "",
                cantidad=cantidad,
                precio_real=precio,
                costo_unitario=costo,
                total_venta=round(precio * cantidad, 2),
                ganancia_bruta=round((precio - costo) * cantidad, 2),
                tenant_id=tenant_id,
                origen="agente_ia",
                clave_id=clave_id,
            )
            if not isinstance(r, dict) or not r.get("ok"):
                msg = r.get("mensaje") if isinstance(r, dict) else None
                return _error("NO_SE_PUDO_DESHACER", msg or "No se pudo revertir la venta.")
            resultado = {"ok": True, "id": int(target), "venta_id": int(target), "estado": "Activo"}
            base = {"accion_original": "editar_venta", "restaurado": anteriores}
            dominio_deshacer, entidad_deshacer = "venta", "venta"
        else:
            return _error("NO_REVERSIBLE", "Borrador de deshacer con objetivo desconocido.")

        # Auditoría del deshacer y marca del recibo original como deshecho.
        if objetivo != "anular_entrada":
            _log(
                tenant_id, dominio_deshacer, entidad_deshacer, "deshacer",
                f"El agente IA deshizo la acción '{datos.get('accion_original')}' "
                f"(recibo {datos.get('recibo_token')}): {motivo}",
                target,
                {"origen": "agente_ia", "accion_original": datos.get("accion_original"),
                 "recibo_token": datos.get("recibo_token"),
                 **{k: v for k, v in (base or {}).items() if k != "accion_original"}},
                clave_id, motivo,
            )
        try:
            mcp_borradores.marcar_deshecho(tenant_id, clave_id, str(datos.get("recibo_token")))
        except Exception:
            pass
        resultado["deshecho"] = True
        resultado["accion_original"] = datos.get("accion_original")
        return resultado

    return _error("BORRADOR_INVALIDO", "Borrador de anulación desconocido.")
