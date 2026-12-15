# ==============================================================================
# backend/database/mcp_gastos.py
# Registrar GASTOS desde el agente IA (rol Cajero): proponer_gasto →
# confirmar_gasto. El dueño aprueba el desglose (monto, categoría, descripción,
# fecha) antes de que toque su caja contable.
#
# Reglas de diseño:
#   - Reutiliza el MISMO motor del gestor: insertar_gasto (gastos.py) con su
#     dual-write de fecha (fecha_negocio_de: 'YYYY-MM-DD' tal cual).
#   - Estado SIEMPRE 'pagado' en v1: el gasto que el agente registra ya salió
#     de la caja (gastos programados/pendientes son flujo del gestor).
#   - La categoría es texto del negocio: si la propuesta no coincide con las
#     categorías existentes del tenant, AVISO (no bloqueo) con la lista — el
#     dueño decide si era una categoría nueva legítima.
#   - Fail-closed: todo se valida ANTES de crear el borrador. El Historial
#     queda en registrar_actividad (los gastos creados a mano no lo tienen:
#     el agente es el que necesita auditoría).
# ==============================================================================

from datetime import date

from database import mcp_borradores
from database.actividad import registrar_actividad
from database.gastos import (
    buscar_gastos,
    get_gasto,
    insertar_gasto,
    listar_categorias_gasto,
)
from database.helpers import hoy_negocio
from database.mcp_cobro import _validar_fecha


def _fecha_filtro(valor, campo: str):
    """'YYYY-MM-DD' → date (None si vacío). Error legible si es inválida."""
    texto = str(valor or "").strip()
    if not texto:
        return None
    try:
        return date.fromisoformat(texto)
    except ValueError:
        raise ValueError(f"'{campo}' debe ser una fecha YYYY-MM-DD válida.")


def listar_gastos(
    tenant_id: str,
    desde: str = "",
    hasta: str = "",
    categoria: str = "",
    texto: str = "",
    monto_min: float | None = None,
    monto_max: float | None = None,
    incluir_descartados: bool = False,
    incluir_eliminados: bool = False,
    pagina: int = 1,
    limite: int = 20,
) -> dict:
    """Lista/busca gastos del tenant con filtros combinables."""
    try:
        d_desde = _fecha_filtro(desde, "desde")
        d_hasta = _fecha_filtro(hasta, "hasta")
    except ValueError as e:
        return {"error": str(e)}
    if d_desde and d_hasta and d_desde > d_hasta:
        return {"error": "'desde' no puede ser posterior a 'hasta'."}
    rango = {}
    try:
        if monto_min is not None:
            rango["monto_min"] = float(monto_min)
            if rango["monto_min"] < 0:
                return {"error": "monto_min no puede ser negativo."}
        if monto_max is not None:
            rango["monto_max"] = float(monto_max)
            if rango["monto_max"] < 0:
                return {"error": "monto_max no puede ser negativo."}
    except (TypeError, ValueError):
        return {"error": "monto_min y monto_max deben ser números."}
    if "monto_min" in rango and "monto_max" in rango and rango["monto_min"] > rango["monto_max"]:
        return {"error": "monto_min no puede ser mayor que monto_max."}
    return buscar_gastos(
        tenant_id,
        desde=d_desde,
        hasta=d_hasta,
        categoria=categoria,
        texto=texto,
        incluir_descartados=bool(incluir_descartados),
        incluir_eliminados=bool(incluir_eliminados),
        pagina=pagina,
        limite=limite,
        **rango,
    )


def ver_gasto(tenant_id: str, gasto_id: int, incluir_eliminados: bool = True) -> dict:
    """Ficha de un gasto por id. Si fue eliminado (soft delete) lo muestra
    marcado para que el agente pueda verificar el estado final."""
    try:
        gasto_id = int(gasto_id)
    except (TypeError, ValueError):
        return {"error": "El id del gasto debe ser un número."}
    fila = get_gasto(tenant_id, gasto_id, incluir_eliminados=incluir_eliminados)
    if fila is None:
        return {"error": f"No existe un gasto con id {gasto_id}."}
    return fila


def proponer_gasto(
    tenant_id: str, clave_id: int,
    monto: float, categoria: str, descripcion: str,
    fecha: str | None = None, nota: str = "",
) -> dict:
    """Valida el gasto (fail-early) y guarda el borrador tipo 'registrar_gasto'."""
    try:
        monto = round(float(monto), 2)
    except (TypeError, ValueError):
        return {"error": "El monto debe ser un número mayor a 0."}
    if monto <= 0:
        return {"error": "El monto debe ser mayor a 0."}

    descripcion = str(descripcion or "").strip()
    if not descripcion or len(descripcion) > 200:
        return {"error": "La descripción es obligatoria (1-200 caracteres): qué se gastó."}
    categoria = str(categoria or "").strip()
    if not categoria or len(categoria) > 60:
        return {"error": "La categoría es obligatoria (1-60 caracteres): ej. 'Renta', 'Empaque'."}

    error_fecha = _validar_fecha(fecha, tenant_id)
    if error_fecha:
        return {"error": error_fecha}
    fecha = str(fecha).strip() if fecha else None

    nota = str(nota or "").strip()
    if len(nota) > 500:
        return {"error": "La nota no puede pasar de 500 caracteres."}

    # Categorías del negocio (texto libre, sin FK): si la propuesta no coincide
    # con ninguna existente, aviso — el dueño ve al aprobar si era legítima.
    existentes = listar_categorias_gasto(tenant_id)
    nombres_existentes = [str(c.get("nombre") or "").strip() for c in existentes]
    avisos: list[str] = []
    if categoria not in nombres_existentes:
        avisos.append(
            f"⚠ La categoría '{categoria}' no existe en tu gestor aún: se usará "
            "como categoría nueva."
        )

    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "registrar_gasto",
        "monto": monto,
        "categoria": categoria,
        "descripcion": descripcion,
        "fecha": fecha,
        "nota": nota,
    })

    desglose = {
        "monto": monto,
        "categoria": categoria,
        "descripcion": descripcion,
        "estado": "pagado",
    }
    if fecha:
        desglose["fecha"] = fecha

    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "desglose": desglose,
        "categorias_del_negocio": [n for n in nombres_existentes if n],
        "avisos": avisos,
        "siguiente_paso": (
            "Nada se ha registrado todavía. Muestra ESTE desglose al dueño y "
            "haz UNA sola pregunta: '¿lo registro así o corriges algo?'. Solo "
            "si aprueba, llama a confirmar_gasto con este borrador_id."
        ),
    }


def confirmar_gasto(tenant_id: str, datos: dict, clave_id: int | None = None) -> dict:
    """Registra el gasto con el motor del gestor y lo deja en el Historial."""
    if datos.get("tipo") != "registrar_gasto":
        tipo = datos.get("tipo") or "crear_producto"
        return {
            "error": (
                f"Este borrador no es un gasto (es '{tipo}'): confírmalo con la "
                "herramienta correspondiente, no con confirmar_gasto."
            )
        }

    fecha = datos.get("fecha") or str(hoy_negocio(tenant_id))
    try:
        insertado = insertar_gasto(
            fecha=fecha,
            categoria=datos["categoria"],
            descripcion=datos["descripcion"],
            monto=float(datos["monto"]),
            tenant_id=tenant_id,
            estado="pagado",
        )
    except Exception as e:
        return {"error": f"No se pudo registrar el gasto: {e}"}
    gasto_id = insertado.get("id")

    detalle = {"origen": "agente_ia", "categoria": datos["categoria"], "fecha": fecha}
    if datos.get("nota"):
        detalle["nota"] = datos["nota"]
    try:
        registrar_actividad(
            tenant_id, "gasto", "gasto", "crear",
            resumen=(
                f"El agente IA registró el gasto: '{datos['descripcion']}' "
                f"(${datos['monto']}, {datos['categoria']})"
            ),
            entidad_id=gasto_id,
            detalle=detalle,
            clave_id=clave_id,
        )
    except Exception:
        pass

    return {
        "ok": True,
        "id": gasto_id,
        "gasto_id": gasto_id,
        "estado": "pagado",
        "monto": float(datos["monto"]),
        "categoria": datos["categoria"],
        "descripcion": datos["descripcion"],
        "fecha_registrada": fecha,
        "siguiente_paso": (
            "Gasto registrado. Dile al dueño el ID y el monto; queda en su "
            "Historial como hecho por el agente IA."
        ),
    }
