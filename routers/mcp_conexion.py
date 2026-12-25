# ==============================================================================
# backend/routers/mcp_conexion.py
# Router PRIVADO para gestionar las claves del servidor MCP (conector Muse).
#
# Todos los endpoints exigen el JWT del dueño (requiere_propietario_tenant): es
# la parte del gestor. El agente IA NUNCA toca este router — solo el endpoint
# /mcp con su X-API-Key (ver muse/auth.py).
#
# El "conector" en Muse no se registra vía API (Meta no la expone): el flujo
# es copiar/pegar un prompt en un chat de Muse, que crea el custom connector
# con la URL del /mcp y la clave. Ese prompt lo arma el frontend con la
# clave recién creada (solo se muestra una vez).
# ==============================================================================

from fastapi import APIRouter, Depends, HTTPException

from database import mcp_claves
from database import mcp_estilos
from dependencies import requiere_propietario_tenant
from muse.roles import ROLES, tools_de_roles
from schemas.mcp import CrearClaveMcp, CrearPresetFotoMcp, EditarClaveMcp, GuardarPresetFotoMcp

router = APIRouter(prefix="/mcp-conexion", tags=["Conector IA (MCP)"])


@router.get("/claves")
def listar_claves(tenant_id: str = Depends(requiere_propietario_tenant())):
    """Claves del tenant (sin hash ni clave en claro: solo el prefijo)."""
    return {"claves": mcp_claves.listar_claves(tenant_id)}


@router.get("/roles")
def listar_roles(_tenant_id: str = Depends(requiere_propietario_tenant())):
    """Catálogo de roles activables por clave (muse/roles.py es la fuente
    única de verdad): el frontend pinta los toggles con esto."""
    return {
        "roles": [
            {"id": rol_id, "nombre": definicion["nombre"], "tools": list(definicion["tools"])}
            for rol_id, definicion in ROLES.items()
        ]
    }


@router.post("/claves")
def crear_clave(data: CrearClaveMcp, tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    Genera una clave nueva. La respuesta trae la clave en claro UNA sola
    vez: el backend solo guardó su hash. Si el dueño la pierde, revoca y
    genera otra.
    """
    resultado = mcp_claves.crear_clave(tenant_id, data.nombre, data.roles)
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 422),
            detail=resultado.get("mensaje", "No se pudo crear la clave"),
        )
    return {"ok": True, "clave": resultado["clave"], "id": resultado.get("id")}


@router.patch("/claves/{clave_id}")
def editar_clave(clave_id: int, data: EditarClaveMcp, tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    Edita una clave ACTIVA sin tocar su hash: el agente no se reconecta.
    - roles: cambia QUÉ TRABAJO hace el agente; tools/list se ajusta en el
      próximo request (la UNIÓN de las tools de los roles activos).
    - limite_llamadas / limite_escrituras: override por clave; null = vuelve
      al default del nivel (el nivel se deriva de los roles: máximo).
    """
    filas = mcp_claves.listar_claves(tenant_id)
    if not any(c["id"] == clave_id for c in filas):
        raise HTTPException(status_code=404, detail="Clave no encontrada")

    cambios = []
    if data.roles is not None:
        if not mcp_claves.cambiar_roles(clave_id, tenant_id, data.roles):
            raise HTTPException(
                status_code=422,
                detail="Roles inválidos. Usa: " + ", ".join(mcp_claves.ROLES_VALIDOS),
            )
        cambios.append("roles")
    if data.limite_llamadas is not None or data.limite_escrituras is not None:
        if not mcp_claves.actualizar_limites(
            clave_id, tenant_id, data.limite_llamadas, data.limite_escrituras
        ):
            raise HTTPException(
                status_code=422,
                detail="Límites inválidos: deben ser enteros positivos (o null para el default)",
            )
        cambios.append("limites")
    if "limite_llamadas_minuto" in data.model_fields_set:
        # null o 0 = vuelve al default uniforme de ráfaga por minuto.
        if not mcp_claves.actualizar_limites(
            clave_id, tenant_id, limite_minuto=data.limite_llamadas_minuto
        ):
            raise HTTPException(
                status_code=422,
                detail="Límite por minuto inválido: debe ser un entero positivo (o null para el default)",
            )
        cambios.append("limite_minuto")
    if data.ver_costos is not None:
        if not mcp_claves.cambiar_ver_costos(clave_id, tenant_id, data.ver_costos):
            raise HTTPException(status_code=404, detail="Clave no encontrada")
        cambios.append("ver_costos")
    if not cambios:
        raise HTTPException(
            status_code=422, detail="Nada que editar: envía roles, límites y/o ver_costos"
        )
    return {"ok": True, "cambiado": cambios}


@router.delete("/claves/{clave_id}")
def eliminar_clave(clave_id: int, tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    ELIMINA la clave definitivamente (hard delete): la fila desaparece y el
    agente queda desconectado al instante (401 en el próximo request).
    El Historial del gestor no se toca: lo que el agente ya creó queda
    registrado con su atribución.
    """
    if not mcp_claves.revocar_clave(clave_id, tenant_id):
        raise HTTPException(status_code=404, detail="Clave no encontrada")
    return {"ok": True}


# ── Probar conexión y regenerar (083) ────────────────────────────────────────
# Son las dos piezas de UX que eliminan el "¿funcionó?" y el ritual "perdí la
# clave": probar dice qué ve el agente AHORA MISMO; regenerar reemplaza la
# clave sin reconfigurar roles/límites ni rehacer el conector en el agente
# (Cursor/Claude solo hay que volver a pegar la clave nueva).

# ── Conexiones OAuth (ChatGPT, Claude y clientes con OAuth 2.1) ─────────────

@router.get("/oauth/conexiones")
def listar_conexiones_oauth(tenant_id: str = Depends(requiere_propietario_tenant())):
    """Conexiones OAuth vigentes del tenant (cliente, roles, último uso)."""
    from database import oauth_mcp
    return {"conexiones": oauth_mcp.listar_conexiones(tenant_id)}


@router.delete("/oauth/conexiones/{conexion_id}")
def revocar_conexion_oauth(conexion_id: int, tenant_id: str = Depends(requiere_propietario_tenant())):
    """Desconecta una conexión OAuth (revoca tokens y elimina la clave
    sintética asociada)."""
    from database import oauth_mcp
    if not oauth_mcp.revocar_conexion(tenant_id, conexion_id):
        raise HTTPException(status_code=404, detail="Conexión no encontrada")
    return {"ok": True}


@router.post("/claves/{clave_id}/probar")
def probar_clave(clave_id: int, tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    "Probar conexión". El gestor NO puede hablar MCP con la clave en claro
    (solo guarda su hash), así que valida lo que sí puede saber sin riesgo:

      - la clave existe en este tenant (no fue eliminada),
      - qué tools ve el agente: la UNIÓN de sus roles,
      - si el agente YA la usó (ultimo_uso_en).

    `conectado` = el agente hizo al menos un request real con la clave. Con
    False la clave está lista pero el conector aún no se estrena; la UI lo
    explica para no vender un "conectado" falso.
    """
    fila = next(
        (c for c in mcp_claves.listar_claves(tenant_id) if c["id"] == clave_id),
        None,
    )
    if not fila:
        raise HTTPException(status_code=404, detail="Clave no encontrada")

    # roles None/'' = clave legacy pre-081: ve TODAS las tools.
    roles = tuple(fila["roles"] or ())
    efectivos = roles or tuple(ROLES)
    tools = tools_de_roles(roles)  # roles vacíos = todas
    return {
        "ok": True,
        "activa": True,
        "conectado": fila["ultimo_uso_en"] is not None,
        "roles": list(efectivos),
        "nombres_roles": [ROLES[r]["nombre"] for r in efectivos if r in ROLES],
        "tools": len(tools),
        "llamadas_hoy": fila["llamadas_hoy"],
        "ultimo_uso_en": fila["ultimo_uso_en"],
    }


@router.post("/claves/{clave_id}/regenerar")
def regenerar_clave(clave_id: int, tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    Reemplaza la clave por otra con los MISMOS roles, límites y permiso de
    costos (database/mcp_claves.regenerar_clave, en una transacción). La
    anterior deja de funcionar al instante y la nueva se muestra UNA vez.

    Casos de uso: el dueño perdió la clave antes de conectarla, o quiere
    cortar el acceso de un agente sospechoso conservando su configuración.
    """
    resultado = mcp_claves.regenerar_clave(clave_id, tenant_id)
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 500),
            detail=resultado.get("mensaje", "No se pudo regenerar la clave"),
        )
    return {
        "ok": True,
        "clave": resultado["clave"],
        "id": resultado.get("id"),
    }


# ── Presets de FOTO por comando (082) ────────────────────────────────────────
# El dueño define comandos de foto (ej. /img) con su prompt: cuando escribe el
# comando en el chat —o pide quitar el fondo, retocar la foto...— el agente
# llama estilos_foto y aplica el prompt del preset a la imagen que le dieron.

@router.get("/estilos-foto")
def listar_estilos(tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    Presets de foto del tenant para la UI: el DEFAULT ('estudio', con su
    override si el dueño lo editó y el prompt recomendado para restaurar) +
    los presets extra (activos e inactivos).
    """
    return {"presets": mcp_estilos.listar_para_gestor(tenant_id)}


@router.put("/estilos-foto/{clave}")
def guardar_estilo(
    clave: str, data: GuardarPresetFotoMcp, tenant_id: str = Depends(requiere_propietario_tenant())
):
    """
    Edita un preset: comando, nombre y prompt. El default 'estudio' guarda un
    override (borrarlo devuelve el prompt recomendado del código); los extras
    se actualizan directo en su fila.
    """
    resultado = mcp_estilos.editar_preset(
        tenant_id, clave, data.comando, data.nombre or "", data.prompt
    )
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 422),
            detail=resultado.get("mensaje", "No se pudo guardar el preset"),
        )
    return {"ok": True}


@router.post("/estilos-foto")
def crear_estilo(data: CrearPresetFotoMcp, tenant_id: str = Depends(requiere_propietario_tenant())):
    """Añade OTRO comando de foto con su preset (ej. /detalle para macros)."""
    resultado = mcp_estilos.crear_preset(
        tenant_id, data.comando, data.nombre, data.prompt
    )
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 422),
            detail=resultado.get("mensaje", "No se pudo crear el preset"),
        )
    return resultado


@router.delete("/estilos-foto/{clave}")
def eliminar_estilo(clave: str, tenant_id: str = Depends(requiere_propietario_tenant())):
    """
    Elimina un preset extra. Para el default 'estudio' también vale: borra el
    override y el prompt recomendado del código vuelve a regir.
    """
    resultado = mcp_estilos.eliminar_preset(tenant_id, clave)
    if resultado.get("ok") is False:
        raise HTTPException(
            status_code=resultado.get("status", 422),
            detail=resultado.get("mensaje", "No se pudo eliminar el preset"),
        )
    return {"ok": True}
