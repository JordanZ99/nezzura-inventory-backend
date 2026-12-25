# ==============================================================================
# backend/database/oauth_mcp.py
# Datos y lógica del servidor OAuth 2.1 para el conector MCP.
#
# Tokens y códigos opacos guardados como SHA-256. Un code se canjea UNA vez y
# expira en 5 minutos. El access token dura 30 días y el refresh 60; al
# refrescar se rota el refresh token. Cada autorización crea una fila
# sintética en mcp_api_keys para reutilizar roles, cuotas, borradores y
# auditoría sin duplicar esa maquinaria.
# ==============================================================================

import base64
import hashlib
import json
import secrets
from datetime import date, timedelta

from psycopg2.extras import RealDictCursor

from configuracion import (
    redirect_uri_registrada_permitida,
    redirect_uri_valida,
)
from database.conexion import execute, get_conn, query, release_conn
from database.trafico import LIMITE_MCP_CLAVE_MINUTO, minuto_actual_utc
from muse.roles import nivel_de_roles, normalizar_roles

CODE_TTL_MINUTOS = 5
ACCESS_TTL_DIAS = 30
REFRESH_TTL_DIAS = 60


def _hash(valor: str) -> str:
    return hashlib.sha256(valor.encode("utf-8")).hexdigest()


def _token(nbytes: int = 48) -> str:
    return secrets.token_urlsafe(nbytes)


def _ahora():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def limpiar_expirados() -> None:
    """Limpia codes vencidos y tokens revocados/expirados antiguos."""
    try:
        execute("DELETE FROM oauth_authorization_codes WHERE expires_at < now() - interval '1 day'")
        execute(
            "DELETE FROM oauth_tokens WHERE "
            "(revocado_en IS NOT NULL AND revocado_en < now() - interval '7 days') OR "
            "(access_expires_at < now() - interval '7 days' "
            " AND (refresh_expires_at IS NULL OR refresh_expires_at < now() - interval '7 days'))"
        )
    except Exception:
        pass


# ── Clientes OAuth (Dynamic Client Registration) ─────────────────────────────

def registrar_cliente(datos: dict) -> dict:
    """Registra un cliente dinámico (RFC 7591). Devuelve client_id y, si el
    método lo requiere, client_secret en claro UNA vez."""
    if not isinstance(datos, dict):
        return {"error": "invalid_client_metadata", "error_description": "Cuerpo inválido."}
    nombre = str(datos.get("client_name") or "Cliente MCP").strip()[:80] or "Cliente MCP"
    uris = datos.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        return {"error": "invalid_redirect_uri", "error_description": "Falta redirect_uris."}
    limpias = []
    for u in uris:
        if not redirect_uri_valida(u):
            return {
                "error": "invalid_redirect_uri",
                "error_description": (
                    "Las redirect_uris deben ser HTTPS válidas (sin usuario, "
                    "fragmento ni comodines) o HTTP solo para loopback local "
                    "(localhost, 127.0.0.1 o ::1)."
                ),
            }
        limpias.append(u)
    grant_types = datos.get("grant_types") or ["authorization_code", "refresh_token"]
    response_types = datos.get("response_types") or ["code"]
    auth_method = str(datos.get("token_endpoint_auth_method") or "none").strip().lower()
    if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
        return {"error": "invalid_client_metadata", "error_description": "token_endpoint_auth_method inválido."}
    for gt in grant_types:
        if gt not in ("authorization_code", "refresh_token"):
            return {"error": "invalid_client_metadata", "error_description": f"grant_type no soportado: {gt}."}
    if "authorization_code" not in grant_types:
        return {"error": "invalid_client_metadata", "error_description": "Se requiere authorization_code."}

    client_id = "nk_" + secrets.token_urlsafe(24).replace("-", "").replace("_", "")[:32]
    client_secret = None
    secret_hash = None
    if auth_method != "none":
        client_secret = "nks_" + _token(32)
        secret_hash = _hash(client_secret)
    execute(
        "INSERT INTO oauth_clients (client_id, client_secret_hash, client_name, "
        "redirect_uris, grant_types, response_types, token_endpoint_auth_method, scope) "
        "VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s)",
        (
            client_id, secret_hash, nombre,
            json.dumps(limpias), json.dumps(grant_types), json.dumps(response_types),
            auth_method, str(datos.get("scope") or "mcp")[:200],
        ),
    )
    salida = {
        "client_id": client_id,
        "client_name": nombre,
        "redirect_uris": limpias,
        "grant_types": grant_types,
        "response_types": response_types,
        "token_endpoint_auth_method": auth_method,
        "scope": str(datos.get("scope") or "mcp")[:200],
    }
    if client_secret:
        salida["client_secret"] = client_secret
    return salida


def obtener_cliente(client_id: str) -> dict | None:
    if not client_id:
        return None
    filas = query(
        "SELECT client_id, client_name, redirect_uris, grant_types, response_types, "
        "token_endpoint_auth_method, scope, client_secret_hash "
        "FROM oauth_clients WHERE client_id = %s",
        (client_id,),
    )
    return filas[0] if filas else None


def verificar_cliente(client_id: str, client_secret: str | None = None) -> tuple[dict | None, str | None]:
    """Valida client_id y, si es confidencial, el secret. Devuelve (cliente, error)."""
    cli = obtener_cliente(client_id)
    if not cli:
        return None, "Client desconocido."
    metodo = cli.get("token_endpoint_auth_method") or "none"
    if metodo != "none":
        if not client_secret or _hash(client_secret) != cli.get("client_secret_hash"):
            return None, "client_secret inválido."
    return cli, None


def redirect_uri_permitida(cliente: dict, redirect_uri: str) -> bool:
    uris = cliente.get("redirect_uris") or []
    if isinstance(uris, str):
        try:
            uris = json.loads(uris)
        except Exception:
            uris = []
    if not isinstance(uris, list):
        return False
    # Comparación exacta, sin recortar el request, y revalidando lo guardado:
    # así una fila antigua con URI mal formada tampoco se acepta.
    return redirect_uri_registrada_permitida(uris, redirect_uri)


# ── Códigos de autorización ──────────────────────────────────────────────────

def crear_codigo_autorizacion(
    tenant_id: str, client_id: str, redirect_uri: str, scope: str,
    code_challenge: str, code_challenge_method: str, resource: str | None,
    roles: list[str], ver_costos: bool = False,
) -> dict:
    """Crea la clave sintética (roles elegidos por el dueño) y el code OAuth."""
    cli = obtener_cliente(client_id)
    if not cli:
        return {"error": "invalid_client", "error_description": "Cliente desconocido."}
    roles_norm = normalizar_roles(roles)
    if roles_norm is None:
        return {"error": "invalid_scope", "error_description": "Roles inválidos."}
    if not roles:
        return {"error": "invalid_scope", "error_description": "Elige al menos un rol."}
    if not code_challenge or str(code_challenge).strip() == "":
        return {"error": "invalid_request", "error_description": "Falta code_challenge (PKCE)."}
    if (code_challenge_method or "S256") != "S256":
        return {"error": "invalid_request", "error_description": "Solo PKCE S256."}

    limpiar_expirados()
    # Fila sintética en mcp_api_keys: misma maquinaria de cuotas/roles/auditoría
    # y aparece en la lista del gestor como una conexión más.
    nombre = (f"{cli['client_name'][:30]} (OAuth)")[:40]
    secreto_interno = _token(32)
    filas = query(
        "INSERT INTO mcp_api_keys (tenant_id, nombre, key_hash, key_prefix, nivel, roles, ver_costos) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            tenant_id, nombre, _hash(secreto_interno),
            ("oauth:" + str(cli["client_name"]))[:12],
            nivel_de_roles(roles_norm), ",".join(roles_norm), bool(ver_costos),
        ),
    )
    clave_id = int(filas[0]["id"])
    code = _token(32)
    execute(
        "INSERT INTO oauth_authorization_codes "
        "(code_hash, client_id, tenant_id, clave_id, redirect_uri, scope, "
        " code_challenge, code_challenge_method, resource, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, 'S256', %s, "
        " now() + %s * interval '1 minute')",
        (
            _hash(code), client_id, tenant_id, clave_id, redirect_uri,
            scope or "mcp", code_challenge, resource, CODE_TTL_MINUTOS,
        ),
    )
    return {"ok": True, "code": code, "clave_id": clave_id}


def _emitir_tokens(cur, client_id: str, tenant_id: str, clave_id: int, scope: str) -> dict:
    access = "nzo_" + _token(40)
    refresh = "nzr_" + _token(40)
    ahora = _ahora()
    access_exp = ahora + timedelta(days=ACCESS_TTL_DIAS)
    refresh_exp = ahora + timedelta(days=REFRESH_TTL_DIAS)
    cur.execute(
        "INSERT INTO oauth_tokens "
        "(access_token_hash, refresh_token_hash, client_id, tenant_id, clave_id, scope, "
        " access_expires_at, refresh_expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            _hash(access), _hash(refresh), client_id, tenant_id, clave_id,
            scope or "mcp", access_exp, refresh_exp,
        ),
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_DIAS * 24 * 3600,
        "refresh_token": refresh,
        "scope": scope or "mcp",
    }


def canjear_codigo(
    client_id: str, code: str, redirect_uri: str,
    code_verifier: str | None, resource: str | None = None,
) -> dict:
    if not client_id or not code or not redirect_uri or not code_verifier:
        return {"error": "invalid_request", "error_description": "Faltan parámetros del code."}
    code_hash = _hash(str(code))
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM oauth_authorization_codes "
                "WHERE code_hash = %s FOR UPDATE",
                (code_hash,),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "Code inválido."}
            if fila["used_at"] is not None:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "El code ya fue usado."}
            if fila["expires_at"] < _ahora():
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "El code expiró."}
            if fila["client_id"] != client_id:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "El code es de otro cliente."}
            if fila["redirect_uri"] != redirect_uri:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "redirect_uri no coincide."}
            if resource and fila.get("resource") and str(resource).rstrip("/") != str(fila["resource"]).rstrip("/"):
                conn.rollback()
                return {"error": "invalid_target", "error_description": "resource no coincide."}
            if _pkce_s256(str(code_verifier)) != fila["code_challenge"]:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "PKCE inválido."}
            cur.execute(
                "UPDATE oauth_authorization_codes SET used_at = now() WHERE code_hash = %s",
                (code_hash,),
            )
            tokens = _emitir_tokens(
                cur, client_id, str(fila["tenant_id"]), int(fila["clave_id"]),
                fila.get("scope") or "mcp",
            )
        conn.commit()
        return tokens
    except Exception as e:
        conn.rollback()
        return {"error": "server_error", "error_description": f"No se pudo canjear el code: {e}"}
    finally:
        release_conn(conn)


def refrescar_token(refresh_token: str, client_id: str) -> dict:
    if not refresh_token or not client_id:
        return {"error": "invalid_request", "error_description": "Faltan refresh_token/client_id."}
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM oauth_tokens WHERE refresh_token_hash = %s FOR UPDATE",
                (_hash(str(refresh_token)),),
            )
            fila = cur.fetchone()
            if not fila or fila["revocado_en"] is not None:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "Refresh token inválido o revocado."}
            if fila["client_id"] != client_id:
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "El refresh token es de otro cliente."}
            if not fila.get("refresh_expires_at") or fila["refresh_expires_at"] < _ahora():
                conn.rollback()
                return {"error": "invalid_grant", "error_description": "Refresh token expirado."}
            # Rota: invalida el refresh anterior y emite tokens nuevos para la
            # misma clave (mismos roles/permisos).
            cur.execute(
                "UPDATE oauth_tokens SET revocado_en = now() WHERE id = %s",
                (fila["id"],),
            )
            tokens = _emitir_tokens(
                cur, client_id, str(fila["tenant_id"]), int(fila["clave_id"]),
                fila.get("scope") or "mcp",
            )
        conn.commit()
        return tokens
    except Exception as e:
        conn.rollback()
        return {"error": "server_error", "error_description": f"No se pudo refrescar: {e}"}
    finally:
        release_conn(conn)


# ── Validación de access token (middleware MCP) ──────────────────────────────

def validar_token_oauth(token: str, contar: bool = True):
    """
    Mismo contrato que database.mcp_claves.validar_clave:
    (tenant_id, nivel, clave_id, error, ver_costos, roles).
    Resuelve el token OAuth y aplica la cuota diaria de la clave sintética.
    """
    if not token:
        return None, None, None, 401, False, None
    h = _hash(token)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, client_id, tenant_id, clave_id, scope, access_expires_at, "
                "revocado_en FROM oauth_tokens WHERE access_token_hash = %s FOR UPDATE",
                (h,),
            )
            tok = cur.fetchone()
            if not tok or tok["revocado_en"] is not None or tok["access_expires_at"] < _ahora():
                conn.rollback()
                return None, None, None, 401, False, None
            cur.execute(
                "SELECT id, tenant_id, nivel, roles, llamadas_hoy, dia_uso, "
                "limite_llamadas_diarias, llamadas_minuto, minuto_uso, "
                "limite_llamadas_minuto, ver_costos FROM mcp_api_keys "
                "WHERE id = %s FOR UPDATE",
                (tok["clave_id"],),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return None, None, None, 401, False, None
            nivel = int(fila["nivel"] or 1)
            if contar:
                # Ráfaga por minuto POR CLAVE (093), igual que claves estáticas.
                minuto = minuto_actual_utc()
                usadas_min = (
                    fila["llamadas_minuto"] if fila["minuto_uso"] == minuto else 0
                ) or 0
                limite_min = fila["limite_llamadas_minuto"] or LIMITE_MCP_CLAVE_MINUTO
                if usadas_min >= limite_min:
                    conn.rollback()
                    return None, None, None, 429, False, None
                hoy = date.today()
                usadas = fila["llamadas_hoy"] if fila["dia_uso"] == hoy else 0
                limite = fila["limite_llamadas_diarias"] or {1: 1000, 2: 300, 3: 100}.get(nivel, 1000)
                if usadas >= limite:
                    conn.rollback()
                    return None, None, None, 429, False, None
                cur.execute(
                    "UPDATE mcp_api_keys SET llamadas_hoy = %s, dia_uso = %s, "
                    "llamadas_minuto = %s, minuto_uso = %s, "
                    "ultimo_uso_en = now() WHERE id = %s",
                    (usadas + 1, hoy, usadas_min + 1, minuto, fila["id"]),
                )
                cur.execute(
                    "UPDATE oauth_tokens SET ultimo_uso_en = now() WHERE id = %s",
                    (tok["id"],),
                )
            roles_crudos = (fila.get("roles") or "").strip()
            roles = tuple(r.strip() for r in roles_crudos.split(",") if r.strip()) or None
            ctx = (
                str(fila["tenant_id"]), nivel, int(fila["id"]), None,
                bool(fila["ver_costos"]), roles,
            )
        conn.commit()
        return ctx
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


def revocar_token(token: str) -> bool:
    """Revoca un access o refresh token (RFC 7009). Idempotente."""
    if not token:
        return True
    h = _hash(str(token))
    filas = query(
        "UPDATE oauth_tokens SET revocado_en = COALESCE(revocado_en, now()) "
        "WHERE access_token_hash = %s OR refresh_token_hash = %s RETURNING id",
        (h, h),
    )
    return bool(filas)


def info_token(token: str) -> dict:
    """Introspección mínima: {active, scope, client_id, exp}."""
    if not token:
        return {"active": False}
    filas = query(
        "SELECT client_id, scope, access_expires_at, revocado_en FROM oauth_tokens "
        "WHERE access_token_hash = %s",
        (_hash(str(token)),),
    )
    if not filas:
        return {"active": False}
    f = filas[0]
    activo = f["revocado_en"] is None and f["access_expires_at"] and f["access_expires_at"] > _ahora()
    if not activo:
        return {"active": False}
    return {
        "active": True,
        "scope": f.get("scope") or "mcp",
        "client_id": f.get("client_id"),
        "exp": int(f["access_expires_at"].timestamp()),
        "token_type": "Bearer",
    }


# ── Conexiones para el gestor ────────────────────────────────────────────────

def listar_conexiones(tenant_id: str) -> list[dict]:
    """Conexiones OAuth vigentes del tenant (para la tarjeta Conectar mi IA)."""
    filas = query(
        """
        SELECT t.id, t.client_id, c.client_name, t.scope, t.creado_en,
               t.ultimo_uso_en, t.access_expires_at, t.refresh_expires_at,
               t.clave_id, k.nombre AS clave_nombre, k.roles, k.nivel,
               k.ver_costos, k.llamadas_hoy, k.escrituras_hoy,
               k.ultimo_uso_en AS clave_ultimo_uso
        FROM oauth_tokens t
        JOIN oauth_clients c ON c.client_id = t.client_id
        JOIN mcp_api_keys k ON k.id = t.clave_id
        WHERE t.tenant_id = %s AND t.revocado_en IS NULL
          AND (t.access_expires_at > now() OR t.refresh_expires_at > now())
        ORDER BY t.creado_en DESC
        """,
        (tenant_id,),
    )
    salida = []
    for f in filas:
        roles_crudos = (f.get("roles") or "").strip()
        roles = [r.strip() for r in roles_crudos.split(",") if r.strip()]
        salida.append({
            "id": f["id"],
            "client_id": f["client_id"],
            "client_name": f.get("client_name") or "Cliente MCP",
            "scope": f.get("scope") or "mcp",
            "roles": roles,
            "clave_id": f["clave_id"],
            "clave_nombre": f.get("clave_nombre"),
            "ver_costos": bool(f.get("ver_costos")),
            "llamadas_hoy": f.get("llamadas_hoy") or 0,
            "escrituras_hoy": f.get("escrituras_hoy") or 0,
            "creado_en": f.get("creado_en"),
            "ultimo_uso_en": f.get("ultimo_uso_en") or f.get("clave_ultimo_uso"),
            "expira_en": f.get("access_expires_at"),
        })
    return salida


def revocar_conexion(tenant_id: str, conexion_id: int) -> bool:
    """Desconecta una conexión OAuth: borra la clave sintética (cascade a
    tokens) y marca revocados por si quedara algo."""
    filas = query(
        "SELECT clave_id FROM oauth_tokens WHERE id = %s AND tenant_id = %s",
        (conexion_id, tenant_id),
    )
    if not filas:
        return False
    clave_id = filas[0]["clave_id"]
    execute(
        "UPDATE oauth_tokens SET revocado_en = COALESCE(revocado_en, now()) "
        "WHERE tenant_id = %s AND clave_id = %s",
        (tenant_id, clave_id),
    )
    execute(
        "DELETE FROM mcp_api_keys WHERE id = %s AND tenant_id = %s",
        (clave_id, tenant_id),
    )
    return True
