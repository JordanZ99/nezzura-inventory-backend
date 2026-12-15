# ==============================================================================
# backend/database/mcp_conteos.py
# Conteos físicos y mermas para el conector MCP (P1 restaurante/inventario).
#
# Reutiliza database/conteos.py:
#   abrir_conteo (snapshot) → guardar_capturas (autosave absoluto) →
#   cerrar_conteo (resoluciones contra stock VIVO: merma / venta /
#   entrada_no_registrada / error_sistema).
#
# El cierre es DESTRUCTIVO (mueve stock, crea ventas/gastos): va con
# proponer_cierre_conteo (diff/preview) → confirmar_cierre_conteo.
# ==============================================================================

from database import conteos
from database import mcp_borradores
from database.actividad import registrar_actividad
from database.conexion import query
from database.mcp_formato import jsonable, num, uuid_ok

RESOLUCIONES_FALTANTE = ("merma", "venta", "error_sistema")
RESOLUCIONES_SOBRANTE = ("error_sistema", "entrada_no_registrada")


def _error(codigo: str, mensaje: str, **extra) -> dict:
    salida = {"error": mensaje, "codigo": codigo}
    salida.update(extra)
    return salida


def _log(tenant_id, accion, resumen, conteo_id, detalle, clave_id):
    try:
        registrar_actividad(
            tenant_id, "producto", "conteo", accion,
            resumen=resumen,
            entidad_id=conteo_id,
            detalle={"origen": "agente_ia", **detalle},
            clave_id=clave_id,
        )
    except Exception:
        pass


def listar_conteos_mcp(tenant_id: str, limite: int = 20) -> dict:
    activo = conteos.get_conteo_activo(tenant_id)
    historial = conteos.historial_conteos(tenant_id, limit=min(max(1, int(limite or 20)), 100))
    return {
        "activo": jsonable(activo.get("conteo")),
        "historial": jsonable(historial),
    }


def ver_conteo_mcp(tenant_id: str, conteo_id: str | None = None) -> dict:
    if not conteo_id:
        r = conteos.get_conteo_activo(tenant_id)
        return jsonable(r)
    if not uuid_ok(conteo_id):
        return _error("ID_INVALIDO", "El conteo_id no es válido (UUID).", campo="conteo_id")
    r = conteos.get_conteo(str(conteo_id), tenant_id)
    if not r.get("ok"):
        return _error("CONTEO_NO_ENCONTRADO", r.get("mensaje") or "Conteo no encontrado.")
    return jsonable(r)


def abrir_conteo_mcp(tenant_id: str, clave_id: int, alcance: dict | None = None) -> dict:
    if alcance is not None and not isinstance(alcance, dict):
        return _error("ALCANCE_INVALIDO", "alcance debe ser un objeto {categorias?, productos?, producto_ids?}.")
    r = conteos.abrir_conteo(tenant_id, alcance)
    if not r.get("ok"):
        return _error("CONTEO_NO_ABIERTO", r.get("mensaje") or "No se pudo abrir el conteo.", tipo=r.get("tipo"))
    conteo = jsonable(r.get("conteo") or {})
    items = jsonable(r.get("items") or [])
    conteo_id = conteo.get("id")
    _log(
        tenant_id, "crear",
        f"El agente IA abrió un conteo físico ({len(items)} renglón(es) en el snapshot)",
        conteo_id,
        {"alcance": alcance, "items": len(items), "estado": "abierto"},
        clave_id,
    )
    return {
        "ok": True,
        "id": conteo_id,
        "conteo_id": conteo_id,
        "estado": "abierto",
        "conteo": conteo,
        "items": items,
        "items_count": len(items),
        "siguiente_paso": (
            "Captura lo contado con guardar_capturas_conteo (valor absoluto por "
            "producto+variación). Al terminar prepara el cierre con "
            "proponer_cierre_conteo."
        ),
    }


def guardar_capturas_conteo_mcp(
    tenant_id: str, clave_id: int, conteo_id: str, items: list[dict],
) -> dict:
    if not uuid_ok(conteo_id):
        return _error("ID_INVALIDO", "El conteo_id no es válido (UUID).", campo="conteo_id")
    if not isinstance(items, list) or not items:
        return _error("ITEMS_REQUERIDOS", "Envía 'items' con al menos un renglón capturado.")
    limpios = []
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            return _error("ITEM_INVALIDO", f"El renglón {i} debe ser un objeto.", renglon=i)
        producto = str(it.get("producto") or "").strip()
        if not producto:
            return _error("ITEM_INVALIDO", f"El renglón {i} necesita 'producto'.", renglon=i)
        variacion = str(it.get("variacion") or "").strip()
        contado = it.get("contado")
        if contado is not None:
            try:
                contado = round(float(contado), 3)
            except (TypeError, ValueError):
                return _error("ITEM_INVALIDO", f"El renglón {i}: 'contado' debe ser un número.", renglon=i)
            if contado < 0:
                return _error("ITEM_INVALIDO", f"El renglón {i}: lo contado no puede ser negativo.", renglon=i)
        limpios.append({"producto": producto, "variacion": variacion, "contado": contado})
    r = conteos.guardar_capturas(conteo_id, tenant_id, limpios)
    if not r.get("ok"):
        return _error("CAPTURA_NO_GUARDADA", r.get("mensaje") or "No se pudo guardar la captura.", tipo=r.get("tipo"))
    _log(
        tenant_id, "editar",
        f"El agente IA guardó {r.get('guardados', 0)} captura(s) de conteo",
        conteo_id,
        {"guardados": r.get("guardados"), "no_encontrados": r.get("no_encontrados")},
        clave_id,
    )
    return {
        "ok": True,
        "id": conteo_id,
        "conteo_id": conteo_id,
        "estado": "abierto",
        "guardados": r.get("guardados", 0),
        "no_encontrados": r.get("no_encontrados") or [],
    }


def _limpiar_resoluciones(resoluciones) -> tuple[list[dict] | None, str | None]:
    if resoluciones is None:
        return [], None
    if not isinstance(resoluciones, list):
        return None, "'resoluciones' debe ser una lista de objetos."
    salida = []
    for i, r in enumerate(resoluciones, 1):
        if not isinstance(r, dict):
            return None, f"La resolución {i} debe ser un objeto."
        producto = str(r.get("producto") or "").strip()
        if not producto:
            return None, f"La resolución {i} necesita 'producto'."
        variacion = str(r.get("variacion") or "").strip()
        resolucion = str(r.get("resolucion") or "").strip().lower() or None
        if resolucion and resolucion not in ("merma", "venta", "error_sistema", "entrada_no_registrada"):
            return None, (
                f"Resolución inválida en '{producto}': '{resolucion}'. Usa merma, "
                "venta, error_sistema o entrada_no_registrada."
            )
        limpio = {"producto": producto, "variacion": variacion}
        if resolucion:
            limpio["resolucion"] = resolucion
        for campo in ("costo", "precio_venta", "precio_real"):
            if r.get(campo) is not None:
                try:
                    v = round(float(r[campo]), 2)
                except (TypeError, ValueError):
                    return None, f"'{campo}' en '{producto}' debe ser un número."
                if v < 0:
                    return None, f"'{campo}' en '{producto}' no puede ser negativo."
                limpio[campo] = v
        salida.append(limpio)
    return salida, None


def proponer_cierre_conteo(
    tenant_id: str, clave_id: int, conteo_id: str,
    resoluciones: list[dict] | None = None, fecha: str | None = None,
) -> dict:
    """Valida el cierre contra el stock VIVO y guarda un borrador con el preview."""
    if not uuid_ok(conteo_id):
        return _error("ID_INVALIDO", "El conteo_id no es válido (UUID).", campo="conteo_id")
    detalle = conteos.get_conteo(conteo_id, tenant_id)
    if not detalle.get("ok"):
        return _error("CONTEO_NO_ENCONTRADO", detalle.get("mensaje") or "Conteo no encontrado.")
    if (detalle.get("conteo") or {}).get("estado") != "abierto":
        return _error("CONTEO_CERRADO", "El conteo ya está cerrado.")
    limpios, err = _limpiar_resoluciones(resoluciones)
    if err:
        return _error("RESOLUCION_INVALIDA", err, campo="resoluciones")
    if fecha is not None:
        try:
            conteos._resolver_fecha_venta(fecha, tenant_id)
        except ValueError as e:
            return _error("FECHA_INVALIDA", str(e), campo="fecha")

    pedidas = {(r["producto"], r["variacion"]): r for r in limpios}
    vivo = {}
    for f in query(conteos._AGRUPADO_SQL, (tenant_id,)):
        vivo[(f["producto"], f["variacion"] or "")] = float(f["stock"] or 0)

    cambios = []
    resumen = {"cuadrados": 0, "sin_contar": 0, "mermas": 0, "ventas": 0,
               "entradas": 0, "ajustes": 0, "omitidos": 0}
    for it in detalle.get("items") or []:
        if (it.get("origen") or "snapshot") == "manual":
            # Los renglones manuales se resuelven al cerrar con su propia lógica.
            continue
        contado = it.get("contado")
        if contado is None:
            resumen["sin_contar"] += 1
            continue
        key = (it["producto"], it["variacion"] or "")
        if key not in vivo:
            resumen["omitidos"] += 1
            continue
        contado = float(contado)
        stock = vivo[key]
        delta = round(contado - stock, 3)
        if abs(delta) <= 0.001:
            resumen["cuadrados"] += 1
            continue
        pedida = pedidas.get(key) or {}
        res = (pedida.get("resolucion") or "").strip().lower()
        if not res:
            res = "merma" if delta < 0 else "error_sistema"
        if delta < 0 and res not in RESOLUCIONES_FALTANTE:
            return _error(
                "RESOLUCION_INVALIDA",
                f"'{it['producto']}' tiene faltante ({delta:g}): la resolución debe ser "
                "merma, venta o error_sistema.",
                producto=it["producto"], variacion=it.get("variacion") or "",
            )
        if delta > 0 and res not in RESOLUCIONES_SOBRANTE:
            return _error(
                "RESOLUCION_INVALIDA",
                f"'{it['producto']}' tiene sobrante (+{delta:g}): la resolución debe ser "
                "error_sistema o entrada_no_registrada.",
                producto=it["producto"], variacion=it.get("variacion") or "",
            )
        if res == "venta":
            resumen["ventas"] += 1
        elif res == "merma":
            resumen["mermas"] += 1
        elif res == "entrada_no_registrada":
            resumen["entradas"] += 1
        else:
            resumen["ajustes"] += 1
        item_cambio = {
            "producto": it["producto"],
            "variacion": it.get("variacion") or "",
            "contado": contado,
            "stock_vivo": stock,
            "delta": delta,
            "resolucion": res,
        }
        for campo in ("costo", "precio_venta", "precio_real"):
            if pedida.get(campo) is not None:
                item_cambio[campo] = pedida[campo]
        cambios.append(item_cambio)

    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "cerrar_conteo",
        "conteo_id": str(conteo_id),
        "resoluciones": limpios,
        "fecha": str(fecha).strip() if fecha and str(fecha).strip() else None,
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "cerrar_conteo",
        "conteo_id": str(conteo_id),
        "cambios_propuestos": cambios,
        "resumen_previsto": resumen,
        "resumen": (
            f"Cerrar conteo: {len(cambios)} diferencia(s) — mermas {resumen['mermas']}, "
            f"ventas {resumen['ventas']}, entradas {resumen['entradas']}, "
            f"ajustes {resumen['ajustes']}, cuadrados {resumen['cuadrados']}, "
            f"sin contar {resumen['sin_contar']}"
        ),
        "siguiente_paso": (
            "Nada se ha cerrado todavía. Muestra el preview al dueño y, solo si "
            "aprueba, llama confirmar_cierre_conteo con este borrador_id."
        ),
    }


def confirmar_cierre_conteo(
    tenant_id: str, clave_id: int, datos: dict, con_costos: bool = False,
) -> dict:
    if datos.get("tipo") != "cerrar_conteo":
        return _error("BORRADOR_INVALIDO", "Este borrador no es un cierre de conteo (cerrar_conteo).")
    conteo_id = str(datos.get("conteo_id"))
    r = conteos.cerrar_conteo(
        conteo_id, tenant_id,
        datos.get("resoluciones") or [], datos.get("fecha"),
    )
    if not r.get("ok"):
        return _error("CONTEO_NO_CERRADO", r.get("mensaje") or "No se pudo cerrar el conteo.", tipo=r.get("tipo"))
    resumen = jsonable(r.get("resumen") or {})
    if not con_costos and "merma_costo" in resumen:
        resumen = {k: v for k, v in resumen.items() if k != "merma_costo"}
    _log(
        tenant_id, "editar",
        f"El agente IA cerró el conteo {conteo_id}: {resumen.get('mermas', 0)} merma(s), "
        f"{resumen.get('ventas', 0)} venta(s), {resumen.get('entradas', 0)} entrada(s), "
        f"{resumen.get('ajustes', 0)} ajuste(s)",
        conteo_id,
        {"estado": ["abierto", "cerrado"], "resumen": resumen,
         "resoluciones": datos.get("resoluciones") or []},
        clave_id,
    )
    return {
        "ok": True,
        "id": conteo_id,
        "conteo_id": conteo_id,
        "estado": "cerrado",
        "resumen": resumen,
    }
