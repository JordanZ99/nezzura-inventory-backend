# ==============================================================================
# backend/database/mcp_claves.py
# Gestión de claves API del servidor MCP (conector para agentes IA como Muse).
#
# Una clave = un agente IA conectado. El flujo:
#   1. El dueño genera la clave desde Ajustes → Negocio (routers/mcp_conexion.py)
#   2. Se guarda SOLO el hash SHA-256 — la clave en claro se muestra una vez
#   3. El agente envía la clave en cada request (header X-API-Key) y el
#      middleware muse/auth.py la valida aquí: resuelve el tenant_id,
#      chequea revocación y aplica el rate limit diario.
#
# El daño de una clave filtrada depende de sus ROLES (081): una clave
# publicadora solo expone LECTURA del catálogo propio (productos, precios de
# venta, fotos) y los costos internos jamás se seleccionan; una clave con
# roles de escritura además queda limitada por la cuota diaria de escrituras
# y el patrón borrador→confirmar con aprobación humana.
# ==============================================================================

import hashlib
import secrets
from datetime import date

from psycopg2.extras import RealDictCursor

from database.conexion import query, execute, get_conn, release_conn
from database.trafico import LIMITE_MCP_CLAVE_MINUTO, minuto_actual_utc
from muse.roles import normalizar_roles, nivel_de_roles, ROLES

# Centinela para distinguir "no tocar esta columna" de "limpiar override".
SIN_CAMBIO = object()

# Un negocio no necesita más agentes simultáneos que esto; el tope evita
# crear claves en bucle para evadir el rate limit individual.
MAX_CLAVES_POR_TENANT = 5

# Roles funcionales de una clave (migrations/081 + muse/roles.py): el dueño
# elige QUÉ TRABAJO hace el agente y la clave ve solo las tools de esos roles.
# El NIVEL se deriva de los roles (máximo) y sigue alimentando los rate
# limits y el permiso 'ver costos'.
ROLES_VALIDOS = tuple(ROLES)

# Rate limit diario POR CLAVE, según su nivel. La escalera: más permisos,
# menos margen. El nivel 1 es generoso a propósito (1000): el catálogo es
# barato de leer y el caso de uso principal (auditar el catálogo, iterar
# listados paginados de a 50) no debe topar. El dueño puede apretar cada
# clave con el override por clave (migrations/067).
LIMITE_LLAMADAS_DIARIO = 1000
_LIMITE_POR_NIVEL = {1: 1000, 2: 300, 3: 100}

# Escrituras por día (solo nivel 3, contadas desde el día 1). Valor inicial
# generoso para probar el agente sin topar; bajarlo después es cambiar ESTA
# constante, sin código nuevo. Además de este límite, confirmar_producto es
# destructiveHint=True: Muse pide aprobación humana en cada llamada.
LIMITE_ESCRITURAS_DIARIO = 1000

# Cuota SEPARADA de correcciones/anulaciones (migración 089): el gerente que
# corrige errores no debe quedarse sin cupo para operar (ni un bucle de
# correcciones debe ser ilimitado). Bucket propio, mismo default generoso.
LIMITE_CORRECCIONES_DIARIO = 1000


def _hashear(clave: str) -> str:
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()


def _generar_clave() -> str:
    """Clave en claro con prefijo reconocible en logs: nezzura_mcp_<48 hex>."""
    return f"nezzura_mcp_{secrets.token_hex(24)}"


def crear_clave(tenant_id: str, nombre: str | None, roles=None) -> dict:
    """
    Genera una clave nueva para el tenant con sus ROLES funcionales (081).
    Devuelve {ok: True, clave, id} — la clave en claro viaja UNA sola vez al
    frontend (de aquí en adelante solo existe su hash); el id lo usa la UI
    para ofrecer "Probar conexión" justo después de crearla.
    """
    roles_norm = normalizar_roles(roles)
    if roles_norm is None:
        return {
            "ok": False,
            "status": 422,
            "mensaje": (
                "Roles inválidos. Usa: " + ", ".join(ROLES_VALIDOS) + "."
            ),
        }
    nivel = nivel_de_roles(roles_norm)

    activas = query(
        "SELECT COUNT(*) AS c FROM mcp_api_keys "
        "WHERE tenant_id = %s AND revocada_en IS NULL "
        "AND key_prefix NOT LIKE 'oauth:%%'",
        (tenant_id,),
    )[0]["c"]
    if activas >= MAX_CLAVES_POR_TENANT:
        return {
            "ok": False,
            "status": 409,
            "mensaje": (
                f"Ya tienes {MAX_CLAVES_POR_TENANT} claves activas. "
                "Revoca alguna antes de crear otra."
            ),
        }

    clave = _generar_clave()
    filas = query(
        "INSERT INTO mcp_api_keys (tenant_id, nombre, key_hash, key_prefix, nivel, roles) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (
            tenant_id, (nombre or "").strip() or "Mi IA", _hashear(clave),
            clave[:12] + "…", nivel, ",".join(roles_norm),
        ),
    )
    return {"ok": True, "clave": clave, "id": int(filas[0]["id"])}


def listar_claves(tenant_id: str) -> list[dict]:
    """Claves del tenant SIN el hash (la UI muestra solo el prefijo).
    Solo activas: eliminar es ahora un hard delete, ya no hay revocadas.
    `roles` llega ya como lista (el frontend pinta los toggles con ella)."""
    filas = query(
        """SELECT id, nombre, key_prefix, nivel, roles, creada_en, ultimo_uso_en,
                  llamadas_hoy, dia_uso, escrituras_hoy, dia_escrituras,
                  limite_llamadas_diarias, limite_escrituras_diarias,
                  limite_llamadas_minuto, llamadas_minuto, minuto_uso, ver_costos
           FROM mcp_api_keys
           WHERE tenant_id = %s AND key_prefix NOT LIKE 'oauth:%%'
           ORDER BY creada_en DESC""",
        (tenant_id,),
    )
    for fila in filas:
        crudos = (fila.get("roles") or "").strip()
        fila["roles"] = [r for r in crudos.split(",") if r.strip()] or None
    return filas


def revocar_clave(clave_id: int, tenant_id: str) -> bool:
    """Elimina la clave DEFINITIVAMENTE (hard delete).
    - La clave deja de validar al instante: la validación busca el hash y la
      fila ya no existe → 401.
    - Libera el slot de las MAX_CLAVES_POR_TENANT.
    - El Historial (registro_actividad) NO se toca: las altas que hizo el
      agente siguen ahí con su atribución.
    - Borradores huérfanos de la clave: no confirmables (pertenecen a una
      clave muerta) y expiran solos en minutos."""
    filas = query(
        "SELECT id FROM mcp_api_keys WHERE id = %s AND tenant_id = %s",
        (clave_id, tenant_id),
    )
    if not filas:
        return False
    execute("DELETE FROM mcp_api_keys WHERE id = %s AND tenant_id = %s", (clave_id, tenant_id))
    return True


def regenerar_clave(clave_id: int, tenant_id: str) -> dict:
    """
    Reemplaza una clave ACTIVA por otra con los MISMOS roles, nivel, límites
    y permiso de costos, en UNA sola transacción:

      1. INSERT de la clave nueva (contadores en cero, misma config).
      2. DELETE de la vieja → deja de validar al instante.

    El INSERT va primero: si falla, el rollback deja viva la clave vieja (el
    dueño nunca se queda sin acceso). El slot de MAX_CLAVES_POR_TENANT no se
    ocupa de más porque se libera en la misma transacción.

    Devuelve {ok: True, clave, id} — la clave en claro viaja UNA sola vez,
    igual que en crear_clave. El `roles` se copia TAL CUAL (NULL = clave
    legacy pre-081 que ve todas las tools: regenerar no debe recortarle
    permisos por sorpresa).
    """
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT nombre, nivel, roles, limite_llamadas_diarias,
                          limite_escrituras_diarias, limite_llamadas_minuto,
                          ver_costos
                   FROM mcp_api_keys
                   WHERE id = %s AND tenant_id = %s
                   FOR UPDATE""",
                (clave_id, tenant_id),
            )
            fila = cur.fetchone()
            if not fila:
                return {"ok": False, "status": 404, "mensaje": "Clave no encontrada"}

            clave = _generar_clave()
            cur.execute(
                """INSERT INTO mcp_api_keys
                       (tenant_id, nombre, key_hash, key_prefix, nivel, roles,
                        limite_llamadas_diarias, limite_escrituras_diarias,
                        limite_llamadas_minuto, ver_costos)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (
                    tenant_id,
                    fila["nombre"] or "Mi IA",
                    _hashear(clave),
                    clave[:12] + "…",
                    int(fila["nivel"] or 1),
                    fila["roles"],
                    fila["limite_llamadas_diarias"],
                    fila["limite_escrituras_diarias"],
                    fila["limite_llamadas_minuto"],
                    bool(fila["ver_costos"]),
                ),
            )
            nuevo_id = int(cur.fetchone()["id"])
            cur.execute(
                "DELETE FROM mcp_api_keys WHERE id = %s AND tenant_id = %s",
                (clave_id, tenant_id),
            )
        conn.commit()
        return {"ok": True, "clave": clave, "id": nuevo_id}
    except Exception as e:
        conn.rollback()
        print(f"[MCP] regenerar_clave fallo: {type(e).__name__}: {e}")
        return {"ok": False, "status": 500, "mensaje": "No se pudo regenerar la clave."}
    finally:
        release_conn(conn)


def cambiar_roles(clave_id: int, tenant_id: str, roles) -> bool:
    """
    Cambia los ROLES de una clave ACTIVA sin tocar su hash: el agente no se
    reconecta y tools/list se ajusta en el próximo request. El nivel se
    recalcula de los roles (máximo) porque alimenta los rate limits.
    """
    roles_norm = normalizar_roles(roles)
    if roles_norm is None:
        return False
    filas = query(
        "SELECT id FROM mcp_api_keys WHERE id = %s AND tenant_id = %s",
        (clave_id, tenant_id),
    )
    if not filas:
        return False
    execute(
        "UPDATE mcp_api_keys SET roles = %s, nivel = %s WHERE id = %s",
        (",".join(roles_norm), nivel_de_roles(roles_norm), clave_id),
    )
    return True


def actualizar_limites(clave_id: int, tenant_id: str,
                       limite_llamadas: int | None = SIN_CAMBIO,
                       limite_escrituras: int | None = SIN_CAMBIO,
                       limite_minuto: int | None = SIN_CAMBIO) -> bool:
    """
    Override de límites por clave. 0 o None = vuelve al default (limpia la
    columna); >0 = fija el override. Omitir un argumento (SIN_CAMBIO) deja esa
    columna como estaba. Los cambios no son retroactivos: los contadores ya
    gastados siguen contando. `limite_minuto` limita la ráfaga por minuto de
    la clave (migración 093), sumada a la cuota diaria existente.
    """
    def _limpiar(valor):
        if valor is SIN_CAMBIO:
            return SIN_CAMBIO
        if valor is None:
            return None
        try:
            n = int(valor)
        except (TypeError, ValueError):
            return False
        if n == 0:
            return None  # 0 = volver al default
        return n if n > 0 else False

    llamadas = _limpiar(limite_llamadas)
    escrituras = _limpiar(limite_escrituras)
    minuto = _limpiar(limite_minuto)
    if llamadas is False or escrituras is False or minuto is False:
        return False

    filas = query(
        "SELECT id FROM mcp_api_keys WHERE id = %s AND tenant_id = %s",
        (clave_id, tenant_id),
    )
    if not filas:
        return False

    asignaciones: list[str] = []
    valores: list = []
    if llamadas is not SIN_CAMBIO:
        asignaciones.append("limite_llamadas_diarias = %s")
        valores.append(llamadas)
    if escrituras is not SIN_CAMBIO:
        asignaciones.append("limite_escrituras_diarias = %s")
        valores.append(escrituras)
    if minuto is not SIN_CAMBIO:
        asignaciones.append("limite_llamadas_minuto = %s")
        valores.append(minuto)
    if not asignaciones:
        return True
    valores.append(clave_id)
    execute(
        f"UPDATE mcp_api_keys SET {', '.join(asignaciones)} WHERE id = %s",
        tuple(valores),
    )
    return True


def cambiar_ver_costos(clave_id: int, tenant_id: str, ver_costos: bool) -> bool:
    """
    Permite o prohíbe que el agente de esta clave vea costos internos
    (costo promedio de los lotes y margen en fichas/listados/análisis).
    Independiente del nivel: el nivel controla QUÉ ACCIONES puede hacer el
    agente; este switch controla QUÉ DATOS sensibles puede leer.
    La red de seguridad no cambia con esto: datos_para_publicar JAMÁS
    devuelve costos (es el canal público, Marketplace).
    """
    filas = query(
        "SELECT id FROM mcp_api_keys WHERE id = %s AND tenant_id = %s",
        (clave_id, tenant_id),
    )
    if not filas:
        return False
    execute("UPDATE mcp_api_keys SET ver_costos = %s WHERE id = %s", (bool(ver_costos), clave_id))
    return True


def _contexto_de_fila(fila: dict):
    """Normaliza la fila de mcp_api_keys al contrato del middleware."""
    crudos_roles = (fila.get("roles") or "").strip()
    roles = tuple(r.strip() for r in crudos_roles.split(",") if r.strip()) or None
    return (
        str(fila["tenant_id"]),
        int(fila["nivel"] or 1),
        int(fila["id"]),
        None,
        bool(fila["ver_costos"]),
        roles,
    )


def validar_clave(clave: str, contar_uso: bool = True):
    """
    Valida una clave para el middleware del servidor MCP.
    Devuelve (tenant_id, nivel, clave_id, None, ver_costos, roles) si es
    válida, o (None, None, None, status_http, False, None) si no:
      401 = no existe o está revocada · 429 = límite diario agotado.
    roles: tupla de roles activos de la clave (081). None/'' = todas las
    tools (defensa para claves pre-081 sin migrar).

    contar_uso: solo los POST (llamadas reales) gastan cuota; GET (SSE) y
    DELETE (cerrar sesión) se validan sin contar.
    """
    if not clave:
        return None, None, None, 401, False, None

    clave_hash = _hashear(clave)

    # Sin contar uso no se modifica el contador: basta una lectura.
    if not contar_uso:
        filas = query(
            "SELECT id, tenant_id, nivel, roles, revocada_en, ver_costos "
            "FROM mcp_api_keys WHERE key_hash = %s",
            (clave_hash,),
        )
        if not filas or filas[0]["revocada_en"]:
            return None, None, None, 401, False, None
        return _contexto_de_fila(filas[0])

    # Con uso: SELECT ... FOR UPDATE + UPDATE en la MISMA transacción. Antes
    # eran query() y execute() en conexiones distintas: N requests paralelos
    # leían el mismo contador y todos pasaban el límite.
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, tenant_id, nivel, roles, revocada_en, llamadas_hoy, "
                "dia_uso, limite_llamadas_diarias, llamadas_minuto, minuto_uso, "
                "limite_llamadas_minuto, ver_costos "
                "FROM mcp_api_keys WHERE key_hash = %s FOR UPDATE",
                (clave_hash,),
            )
            fila = cur.fetchone()
            if not fila or fila["revocada_en"]:
                conn.rollback()
                return None, None, None, 401, False, None

            # Ráfaga por minuto POR CLAVE (093): protege contra bucles del
            # agente antes de agotar la cuota diaria. Ventana UTC por minuto.
            minuto = minuto_actual_utc()
            usadas_min = (
                fila["llamadas_minuto"] if fila["minuto_uso"] == minuto else 0
            ) or 0
            limite_min = fila["limite_llamadas_minuto"] or LIMITE_MCP_CLAVE_MINUTO
            if usadas_min >= limite_min:
                conn.rollback()
                return None, None, None, 429, False, None

            nivel = int(fila["nivel"] or 1)
            hoy = date.today()
            usadas = fila["llamadas_hoy"] if fila["dia_uso"] == hoy else 0
            # Override por clave (NULL = default del nivel, migrations/067)
            limite = fila["limite_llamadas_diarias"] or _LIMITE_POR_NIVEL.get(nivel, LIMITE_LLAMADAS_DIARIO)
            if usadas >= limite:
                conn.rollback()
                return None, None, None, 429, False, None

            cur.execute(
                "UPDATE mcp_api_keys SET llamadas_hoy = %s, dia_uso = %s, "
                "llamadas_minuto = %s, minuto_uso = %s, "
                "ultimo_uso_en = now() WHERE id = %s",
                (usadas + 1, hoy, usadas_min + 1, minuto, fila["id"]),
            )
        conn.commit()
        return _contexto_de_fila(fila)
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


def contar_escritura(clave_id: int) -> bool:
    """
    Reserva una cuota de escritura para una clave nivel 3.
    Devuelve False si ya alcanzó el límite diario. La escritura SE cuenta
    aunque luego falle la creación: el costo de intentarlo ya se pagó.

    El SELECT ... FOR UPDATE serializa las reservas concurrentes de la misma
    clave; sin él, dos confirmaciones simultáneas leían el mismo contador y
    ambas pasaban el límite.
    """
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT escrituras_hoy, dia_escrituras, limite_escrituras_diarias "
                "FROM mcp_api_keys WHERE id = %s FOR UPDATE",
                (clave_id,),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return False
            hoy = date.today()
            usadas = fila["escrituras_hoy"] if fila["dia_escrituras"] == hoy else 0
            # Override por clave (NULL = default global, migrations/067)
            limite = fila["limite_escrituras_diarias"] or LIMITE_ESCRITURAS_DIARIO
            if usadas >= limite:
                conn.rollback()
                return False
            cur.execute(
                "UPDATE mcp_api_keys SET escrituras_hoy = %s, dia_escrituras = %s "
                "WHERE id = %s",
                (usadas + 1, hoy, clave_id),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


def contar_correccion(clave_id: int) -> bool:
    """
    Reserva una cuota de CORRECCIÓN (anulación, eliminación, deshacer o
    edición) para una clave. Bucket separado de contar_escritura (089).
    Devuelve False si alcanzó su límite diario.
    """
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT correcciones_hoy, dia_correcciones "
                "FROM mcp_api_keys WHERE id = %s FOR UPDATE",
                (clave_id,),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return False
            hoy = date.today()
            usadas = fila["correcciones_hoy"] if fila["dia_correcciones"] == hoy else 0
            if usadas >= LIMITE_CORRECCIONES_DIARIO:
                conn.rollback()
                return False
            cur.execute(
                "UPDATE mcp_api_keys SET correcciones_hoy = %s, dia_correcciones = %s "
                "WHERE id = %s",
                (usadas + 1, hoy, clave_id),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)
