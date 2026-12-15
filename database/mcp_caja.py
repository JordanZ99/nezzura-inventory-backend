# ==============================================================================
# backend/database/mcp_caja.py
# Caja para el conector MCP (P1 restaurante): turnos con arqueo y terminales
# bancarias con comisiones. Reutiliza database/turnos.py y database/terminales.py.
#
# Reglas:
#   - abrir_turno y editar_turno son directos (con cuota y auditoría).
#   - cerrar turno (arqueo) es DESTRUCTIVO: proponer_cierre_turno guarda un
#     borrador con el esperado/contado/diferencia previstos y confirmar_cierre_turno
#     aplica con el motor real (que recalcula el esperado al segundo).
#   - Los terminales se crean/editan con borrador + confirmación.
# ==============================================================================

from database import mcp_borradores
from database.actividad import registrar_actividad
from database.conexion import query
from database.mcp_formato import jsonable, num, uuid_ok
from database.terminales import (
    actualizar_terminal,
    crear_terminal,
    listar_terminales,
)
from database.turnos import (
    abrir_turno,
    cerrar_turno,
    editar_turno,
    listar_turnos,
    turno_abierto,
)

MAX_NOTAS = 500


def _error(codigo: str, mensaje: str, **extra) -> dict:
    salida = {"error": mensaje, "codigo": codigo}
    salida.update(extra)
    return salida


def _log(tenant_id, accion, resumen, entidad, entidad_id, detalle, clave_id, motivo=None):
    try:
        registrar_actividad(
            tenant_id, "venta", entidad, accion,
            resumen=resumen,
            entidad_id=entidad_id,
            detalle={"origen": "agente_ia", **detalle},
            clave_id=clave_id,
            motivo=motivo,
        )
    except Exception:
        pass


# ── Turnos ───────────────────────────────────────────────────────────────────

def listar_turnos_mcp(tenant_id: str, limite: int = 20) -> dict:
    limite = max(1, min(int(limite or 20), 100))
    filas = listar_turnos(tenant_id, limite)
    turnos = []
    for t in filas:
        item = jsonable(t)
        for campo in ("monto_apertura", "efectivo_esperado", "efectivo_contado",
                      "diferencia", "total_turno", "efectivo_cobrado"):
            if campo in item and item[campo] is not None:
                item[campo] = num(item[campo])
        turnos.append(item)
    return {"turnos": turnos, "total": len(turnos)}


def ver_turno_actual_mcp(tenant_id: str) -> dict:
    abierto = turno_abierto(tenant_id)
    if not abierto:
        return {"turno": None, "mensaje": "No hay turno abierto."}
    filas = listar_turnos(tenant_id, 20)
    actual = next((t for t in filas if str(t["id"]) == str(abierto["id"])), None)
    if not actual:
        return {"turno": jsonable(abierto)}
    item = jsonable(actual)
    for campo in ("monto_apertura", "efectivo_esperado", "efectivo_contado",
                  "diferencia", "total_turno", "efectivo_cobrado"):
        if campo in item and item[campo] is not None:
            item[campo] = num(item[campo])
    return {"turno": item}


def abrir_turno_mcp(tenant_id: str, clave_id: int, monto_apertura: float) -> dict:
    try:
        monto = round(float(monto_apertura), 2)
    except (TypeError, ValueError):
        return _error("MONTO_INVALIDO", "monto_apertura debe ser un número mayor o igual a 0.", campo="monto_apertura")
    if monto < 0:
        return _error("MONTO_INVALIDO", "El fondo de caja no puede ser negativo.", campo="monto_apertura")
    r = abrir_turno(tenant_id, monto)
    if not r.get("ok"):
        mensaje = r.get("mensaje") or "No se pudo abrir el turno."
        codigo = "TURNO_YA_ABIERTO" if "ya hay un turno abierto" in mensaje.lower() else "TURNO_NO_ABIERTO"
        return _error(codigo, mensaje)
    turno = jsonable(r.get("turno") or {})
    turno_id = turno.get("id")
    _log(
        tenant_id, "crear",
        f"El agente IA abrió un turno de caja con fondo ${monto:.2f}",
        "turno", turno_id,
        {"monto_apertura": monto, "estado": "Abierto"},
        clave_id,
    )
    return {
        "ok": True,
        "id": turno_id,
        "turno_id": turno_id,
        "estado": "Abierto",
        "monto_apertura": monto,
        "turno": turno,
    }


def _buscar_turno_abierto(tenant_id: str, turno_id: str | None) -> dict:
    filas = listar_turnos(tenant_id, 100)
    if turno_id:
        if not uuid_ok(turno_id):
            return _error("ID_INVALIDO", f"El turno_id '{turno_id}' no es válido (UUID).", campo="turno_id")
        turno = next((t for t in filas if str(t["id"]) == str(turno_id)), None)
        if not turno:
            return _error("TURNO_NO_ENCONTRADO", f"No existe el turno {turno_id}.")
    else:
        abierto = turno_abierto(tenant_id)
        if not abierto:
            return _error("SIN_TURNO_ABIERTO", "No hay un turno abierto. Ábrelo con abrir_turno.")
        turno = next((t for t in filas if str(t["id"]) == str(abierto["id"])), None)
        if not turno:
            return _error("TURNO_NO_ENCONTRADO", "No se encontró el turno abierto.")
    if turno.get("estado") != "Abierto":
        return _error("TURNO_CERRADO", "El turno ya está cerrado.", turno_id=str(turno["id"]))
    return jsonable(turno)


def proponer_cierre_turno(
    tenant_id: str, clave_id: int, efectivo_contado: float,
    turno_id: str | None = None, notas: str = "",
) -> dict:
    try:
        contado = round(float(efectivo_contado), 2)
    except (TypeError, ValueError):
        return _error("MONTO_INVALIDO", "efectivo_contado debe ser un número.", campo="efectivo_contado")
    if contado < 0:
        return _error("MONTO_INVALIDO", "El efectivo contado no puede ser negativo.", campo="efectivo_contado")
    notas = str(notas or "").strip()
    if len(notas) > MAX_NOTAS:
        return _error("NOTAS_INVALIDAS", f"Las notas no pueden pasar de {MAX_NOTAS} caracteres.", campo="notas")
    turno = _buscar_turno_abierto(tenant_id, turno_id)
    if "error" in turno:
        return turno
    esperado = round(float(turno.get("efectivo_esperado") or 0), 2)
    diferencia = round(contado - esperado, 2)
    diff = {
        "turno": str(turno["id"]),
        "estado": ["Abierto", "Cerrado"],
        "efectivo_esperado_previsto": esperado,
        "efectivo_contado": contado,
        "diferencia_prevista": diferencia,
    }
    if notas:
        diff["notas"] = notas
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "cerrar_turno",
        "turno_id": str(turno["id"]),
        "efectivo_contado": contado,
        "notas": notas,
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "cerrar_turno",
        "turno_id": str(turno["id"]),
        "cambios_propuestos": diff,
        "resumen": f"Cerrar turno {str(turno['id'])[:8]}: contado ${contado:.2f} vs esperado ${esperado:.2f} (diferencia ${diferencia:.2f})",
        "siguiente_paso": (
            "Nada se ha cerrado todavía. Muestra el arqueo previsto al dueño y, "
            "solo si aprueba, llama confirmar_cierre_turno con este borrador_id."
        ),
    }


def confirmar_cierre_turno(tenant_id: str, clave_id: int, datos: dict) -> dict:
    if datos.get("tipo") != "cerrar_turno":
        return _error("BORRADOR_INVALIDO", "Este borrador no es un cierre de turno (cerrar_turno).")
    turno_id = str(datos.get("turno_id"))
    contado = float(datos.get("efectivo_contado") or 0)
    notas = datos.get("notas") or None
    r = cerrar_turno(turno_id, tenant_id, contado, notas)
    if not r.get("ok"):
        return _error("TURNO_NO_CERRADO", r.get("mensaje") or "No se pudo cerrar el turno.")
    esperado = num(r.get("efectivo_esperado"))
    contado = num(r.get("efectivo_contado"))
    diferencia = num(r.get("diferencia"))
    _log(
        tenant_id, "editar",
        f"El agente IA cerró el turno con arqueo: contado ${contado:.2f}, esperado ${esperado:.2f}, diferencia ${diferencia:.2f}",
        "turno", turno_id,
        {"estado": ["Abierto", "Cerrado"], "efectivo_esperado": esperado,
         "efectivo_contado": contado, "diferencia": diferencia, "notas": notas},
        clave_id,
    )
    return {
        "ok": True,
        "id": turno_id,
        "turno_id": turno_id,
        "estado": "Cerrado",
        "efectivo_esperado": esperado,
        "efectivo_contado": contado,
        "diferencia": diferencia,
    }


def editar_turno_mcp(
    tenant_id: str, clave_id: int, turno_id: str,
    monto_apertura: float | None = None, efectivo_contado: float | None = None,
    notas: str | None = None, motivo: str = "",
) -> dict:
    if not uuid_ok(turno_id):
        return _error("ID_INVALIDO", "El turno_id no es válido (UUID).", campo="turno_id")
    if monto_apertura is None and efectivo_contado is None and notas is None:
        return _error("NADA_QUE_EDITAR", "Envía monto_apertura, efectivo_contado y/o notas.")
    if notas is not None and len(str(notas)) > MAX_NOTAS:
        return _error("NOTAS_INVALIDAS", f"Las notas no pueden pasar de {MAX_NOTAS} caracteres.", campo="notas")
    fila = query(
        "SELECT estado, monto_apertura, efectivo_esperado, efectivo_contado, notas "
        "FROM turnos WHERE id = %s::uuid AND tenant_id = %s",
        (turno_id, tenant_id),
    )
    if not fila:
        return _error("TURNO_NO_ENCONTRADO", f"No existe el turno {turno_id}.")
    r = editar_turno(
        turno_id, tenant_id, monto_apertura=monto_apertura,
        efectivo_contado=efectivo_contado, notas=notas,
    )
    if not r.get("ok"):
        return _error("EDICION_NO_APLICADA", r.get("mensaje") or "No se pudo editar el turno.")
    _log(
        tenant_id, "editar",
        f"El agente IA editó el turno{' (corrección de arqueo)' if efectivo_contado is not None else ''}",
        "turno", turno_id,
        {"cambios": {"monto_apertura": monto_apertura, "efectivo_contado": efectivo_contado,
                     "notas": notas}, "resultado": jsonable(r), "motivo": motivo or None},
        clave_id, motivo or None,
    )
    out = jsonable(r)
    out.update({"ok": True, "id": turno_id, "turno_id": turno_id})
    if out.get("estado") is None:
        out["estado"] = fila[0].get("estado")
    return out


# ── Terminales ───────────────────────────────────────────────────────────────

def listar_terminales_mcp(tenant_id: str) -> dict:
    filas = listar_terminales(tenant_id)
    salida = []
    for t in filas:
        item = jsonable(t)
        for c in ("comision_debito_pct", "comision_credito_pct", "comision_fija"):
            item[c] = num(item.get(c))
        salida.append(item)
    return {"terminales": salida, "total": len(salida)}


def _get_terminal(tenant_id: str, terminal_id: str) -> dict | None:
    filas = query(
        "SELECT id, nombre, banco, comision_debito_pct, comision_credito_pct, "
        "comision_fija, activo FROM terminales WHERE id = %s::uuid AND tenant_id = %s",
        (terminal_id, tenant_id),
    )
    return jsonable(filas[0]) if filas else None


def proponer_terminal(
    tenant_id: str, clave_id: int, terminal_id: str | None = None,
    nombre: str | None = None, banco: str | None = None,
    comision_debito_pct: float | None = None,
    comision_credito_pct: float | None = None,
    comision_fija: float | None = None, activo: bool | None = None,
) -> dict:
    campos: dict = {}
    if terminal_id:
        if not uuid_ok(terminal_id):
            return _error("ID_INVALIDO", "El terminal_id no es válido (UUID).", campo="terminal_id")
        actual = _get_terminal(tenant_id, terminal_id)
        if not actual:
            return _error("TERMINAL_NO_ENCONTRADA", f"No existe la terminal {terminal_id}.")
        if nombre is not None:
            if not str(nombre).strip():
                return _error("NOMBRE_REQUERIDO", "El nombre no puede quedar vacío.", campo="nombre")
            campos["nombre"] = str(nombre).strip()
        if banco is not None:
            campos["banco"] = str(banco).strip() or None
        for campo, valor in (("comision_debito_pct", comision_debito_pct),
                             ("comision_credito_pct", comision_credito_pct),
                             ("comision_fija", comision_fija)):
            if valor is not None:
                try:
                    v = round(float(valor), 2)
                except (TypeError, ValueError):
                    return _error("VALOR_INVALIDO", f"{campo} debe ser un número.", campo=campo)
                if v < 0:
                    return _error("VALOR_INVALIDO", f"{campo} no puede ser negativo.", campo=campo)
                campos[campo] = v
        if activo is not None:
            campos["activo"] = bool(activo)
        if not campos:
            return _error("NADA_QUE_EDITAR", "Envía al menos un campo a cambiar de la terminal.")
        # Nombre duplicado en otra terminal
        if "nombre" in campos:
            dup = query(
                "SELECT 1 FROM terminales WHERE tenant_id = %s AND lower(nombre) = lower(%s) "
                "AND id != %s::uuid",
                (tenant_id, campos["nombre"], terminal_id),
            )
            if dup:
                return _error("TERMINAL_DUPLICADA", f"Ya existe una terminal llamada '{campos['nombre']}'.")
        diff = {}
        for k, v in campos.items():
            if actual.get(k) != v:
                diff[k] = [actual.get(k), v]
        if not diff:
            return _error("NADA_QUE_EDITAR", "Los valores nuevos son iguales a los actuales.")
        resumen = f"Editar terminal {actual.get('nombre')}: " + " | ".join(
            f"{k}: {a} → {b}" for k, (a, b) in diff.items()
        )
    else:
        if not str(nombre or "").strip():
            return _error("NOMBRE_REQUERIDO", "El nombre de la terminal es obligatorio.", campo="nombre")
        n = str(nombre).strip()
        dup = query(
            "SELECT 1 FROM terminales WHERE tenant_id = %s AND lower(nombre) = lower(%s)",
            (tenant_id, n),
        )
        if dup:
            return _error("TERMINAL_DUPLICADA", f"Ya existe una terminal llamada '{n}'.")
        for campo, valor in (("comision_debito_pct", comision_debito_pct),
                             ("comision_credito_pct", comision_credito_pct),
                             ("comision_fija", comision_fija)):
            if valor is None:
                v = 0.0
            else:
                try:
                    v = round(float(valor), 2)
                except (TypeError, ValueError):
                    return _error("VALOR_INVALIDO", f"{campo} debe ser un número.", campo=campo)
                if v < 0:
                    return _error("VALOR_INVALIDO", f"{campo} no puede ser negativo.", campo=campo)
            campos[campo] = v
        campos["nombre"] = n
        campos["banco"] = (str(banco).strip() or None) if banco is not None else None
        if activo is not None:
            campos["activo"] = bool(activo)
        diff = {"terminal_nueva": n, **campos}
        resumen = f"Crear terminal '{n}'"
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "guardar_terminal",
        "terminal_id": terminal_id,
        "campos": campos,
    })
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "guardar_terminal",
        "terminal_id": terminal_id,
        "cambios_propuestos": diff,
        "resumen": resumen,
        "siguiente_paso": (
            "Nada se ha guardado todavía. Muestra el resumen al dueño y, si "
            "aprueba, llama confirmar_terminal con este borrador_id."
        ),
    }


def confirmar_terminal(tenant_id: str, clave_id: int, datos: dict) -> dict:
    if datos.get("tipo") != "guardar_terminal":
        return _error("BORRADOR_INVALIDO", "Este borrador no es una terminal (guardar_terminal).")
    terminal_id = datos.get("terminal_id")
    campos = datos.get("campos") or {}
    if terminal_id:
        r = actualizar_terminal(
            terminal_id, tenant_id,
            nombre=campos.get("nombre"), banco=campos.get("banco"),
            comision_debito_pct=campos.get("comision_debito_pct"),
            comision_credito_pct=campos.get("comision_credito_pct"),
            comision_fija=campos.get("comision_fija"),
            activo=campos.get("activo"),
        )
        if not r.get("ok"):
            return _error("TERMINAL_NO_GUARDADA", r.get("mensaje") or "No se pudo actualizar la terminal.")
        final = _get_terminal(tenant_id, terminal_id)
        accion = "editar"
        resumen = f"El agente IA editó la terminal '{final.get('nombre') if final else terminal_id}'"
        entidad_id = terminal_id
    else:
        r = crear_terminal(
            tenant_id, campos.get("nombre") or "", campos.get("banco"),
            campos.get("comision_debito_pct") or 0,
            campos.get("comision_credito_pct") or 0,
            campos.get("comision_fija") or 0,
        )
        if not r.get("ok"):
            return _error("TERMINAL_NO_GUARDADA", r.get("mensaje") or "No se pudo crear la terminal.")
        filas = query(
            "SELECT id FROM terminales WHERE tenant_id = %s AND lower(nombre) = lower(%s) "
            "ORDER BY id DESC LIMIT 1",
            (tenant_id, campos.get("nombre") or ""),
        )
        entidad_id = str(filas[0]["id"]) if filas else None
        final = _get_terminal(tenant_id, entidad_id) if entidad_id else None
        accion = "crear"
        resumen = f"El agente IA creó la terminal '{campos.get('nombre')}'"
    if not final:
        return _error("TERMINAL_NO_GUARDADA", "No se pudo leer la terminal guardada.")
    if not terminal_id and campos.get("activo") is False and final.get("activo"):
        actualizar_terminal(final["id"], tenant_id, activo=False)
        final["activo"] = False
    _log(
        tenant_id, accion, resumen, "terminal", entidad_id,
        {"campos": campos, "estado": "activo" if final.get("activo") else "inactivo"},
        clave_id,
    )
    return {
        "ok": True,
        "id": str(final["id"]),
        "terminal_id": str(final["id"]),
        "estado": "activo" if final.get("activo") else "inactivo",
        "terminal": final,
    }
