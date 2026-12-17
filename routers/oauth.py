# ==============================================================================
# backend/routers/oauth.py
# Servidor de autorización OAuth 2.1 para el conector MCP de Nezzura.
#
# Permite que clientes remotos como ChatGPT o Claude conecten al /mcp con
# Authorization: Bearer en vez de una API key estática. Mantiene el flujo de
# X-API-Key intacto (Muse, Cursor y demás).
#
# Piezas:
#   - Descubrimiento: /.well-known/oauth-protected-resource (RFC 9728) y
#     /.well-known/oauth-authorization-server (RFC 8414).
#   - Registro dinámico de clientes: POST /oauth/register (RFC 7591).
#   - Autorización: GET /oauth/authorize → redirige al frontend (/oauth/consent)
#     donde el dueño inicia sesión con Supabase y elige roles; el frontend
#     llama POST /oauth/authorize/approve (con JWT) y recibe redirect_url.
#   - Token: POST /oauth/token (authorization_code + PKCE S256, refresh_token).
#   - Revocación/introspección: /oauth/revoke, /oauth/introspect.
#
# Los tokens son opacos y viven hasheados en oauth_tokens (090). El backend
# resuelve tenant_id/roles/clave sintética en cada request del MCP.
# ==============================================================================

import base64
import os
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse

from database import oauth_mcp
from dependencies import requiere_propietario_tenant
from schemas.oauth import AutorizarOAuth, DenegarOAuth

router = APIRouter(tags=["OAuth MCP"])


def _base_url(request: Request) -> str:
    fija = (os.getenv("BACKEND_PUBLIC_URL") or os.getenv("PUBLIC_BACKEND_URL") or "").strip()
    if fija:
        return fija.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def _frontend_url() -> str:
    return (os.getenv("FRONTEND_URL") or "https://nezzura-digital.vercel.app").rstrip("/")


def _add_query(url: str, params: dict) -> str:
    partes = urlsplit(url)
    actuales = dict(parse_qsl(partes.query, keep_blank_values=True))
    for k, v in params.items():
        if v is not None and v != "":
            actuales[k] = v
    return urlunsplit((partes.scheme, partes.netloc, partes.path, urlencode(actuales), partes.fragment))


def _json_error(error: str, descripcion: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": descripcion},
        status_code=status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ── Descubrimiento ───────────────────────────────────────────────────────────

def _protected_resource(request: Request) -> dict:
    base = _base_url(request)
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": ["mcp"],
        "bearer_methods_supported": ["header"],
        "resource_name": "Nezzura Gestor de Inventarios",
        "resource_documentation": f"{base}/docs" if not os.getenv("RENDER") else None,
    }


@router.get("/.well-known/oauth-protected-resource")
def protected_resource_root(request: Request):
    return _protected_resource(request)


@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_mcp(request: Request):
    return _protected_resource(request)


@router.get("/.well-known/oauth-authorization-server")
def authorization_server_metadata(request: Request):
    base = _base_url(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "introspection_endpoint": f"{base}/oauth/introspect",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": [
            "none", "client_secret_post", "client_secret_basic",
        ],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": ["mcp"],
        "client_id_metadata_document_supported": False,
        "authorization_response_iss_parameter_supported": True,
    }


# ── Registro dinámico de clientes ────────────────────────────────────────────

@router.post("/oauth/register")
async def register_client(request: Request):
    try:
        datos = await request.json()
    except Exception:
        return _json_error("invalid_client_metadata", "JSON inválido.")
    resultado = oauth_mcp.registrar_cliente(datos)
    if resultado.get("error"):
        return _json_error(resultado["error"], resultado.get("error_description") or "Registro inválido.")
    return JSONResponse(resultado, status_code=201)


# ── Autorización (redirige al consentimiento del frontend) ───────────────────

@router.get("/oauth/authorize")
def authorize(
    request: Request,
    response_type: str = "",
    client_id: str = "",
    redirect_uri: str = "",
    scope: str = "mcp",
    state: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "S256",
    resource: str = "",
):
    cli = oauth_mcp.obtener_cliente(client_id)
    if not cli:
        return _json_error("invalid_client", "client_id desconocido.")
    if not oauth_mcp.redirect_uri_permitida(cli, redirect_uri):
        return _json_error("invalid_redirect_uri", "redirect_uri no registrada para este cliente.")
    if response_type != "code":
        return _json_error("unsupported_response_type", "Solo response_type=code.")
    if not code_challenge:
        return _json_error("invalid_request", "Falta code_challenge (PKCE obligatorio).")
    if (code_challenge_method or "S256") != "S256":
        return _json_error("invalid_request", "Solo PKCE S256.")

    params = {
        "client_id": client_id,
        "client_name": cli.get("client_name") or "Cliente MCP",
        "redirect_uri": redirect_uri,
        "scope": scope or "mcp",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "resource": resource,
    }
    destino = _frontend_url() + "/oauth/consent?" + urlencode({k: v for k, v in params.items() if v})
    return RedirectResponse(destino, status_code=302)


@router.post("/oauth/authorize/approve")
def authorize_approve(
    data: AutorizarOAuth, request: Request, tenant_id: str = Depends(requiere_propietario_tenant())
):
    cli = oauth_mcp.obtener_cliente(data.client_id)
    if not cli:
        return _json_error("invalid_client", "client_id desconocido.")
    if not oauth_mcp.redirect_uri_permitida(cli, data.redirect_uri):
        return _json_error("invalid_redirect_uri", "redirect_uri no registrada.")
    r = oauth_mcp.crear_codigo_autorizacion(
        tenant_id=tenant_id,
        client_id=data.client_id,
        redirect_uri=data.redirect_uri,
        scope=data.scope or "mcp",
        code_challenge=data.code_challenge,
        code_challenge_method=data.code_challenge_method or "S256",
        resource=data.resource or f"{_base_url(request)}/mcp",
        roles=data.roles,
        ver_costos=bool(data.ver_costos),
    )
    if r.get("error"):
        return _json_error(r["error"], r.get("error_description") or "No se pudo autorizar.")
    destino = _add_query(data.redirect_uri, {"code": r["code"], "state": data.state})
    return {"ok": True, "redirect_url": destino, "clave_id": r.get("clave_id")}


@router.post("/oauth/authorize/deny")
def authorize_deny(data: DenegarOAuth):
    cli = oauth_mcp.obtener_cliente(data.client_id)
    if not cli:
        return _json_error("invalid_client", "client_id desconocido.")
    if not oauth_mcp.redirect_uri_permitida(cli, data.redirect_uri):
        return _json_error("invalid_redirect_uri", "redirect_uri no registrada.")
    destino = _add_query(data.redirect_uri, {"error": "access_denied", "state": data.state})
    return {"ok": True, "redirect_url": destino}


# ── Token / refresh / revoke / introspect ────────────────────────────────────

async def _params_oauth(request: Request) -> dict:
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        try:
            datos = await request.json()
            return datos if isinstance(datos, dict) else {}
        except Exception:
            return {}
    try:
        form = await request.form()
        return {k: form.get(k) for k in form.keys()}
    except Exception:
        return {}


def _cliente_de_request(request: Request, datos: dict) -> tuple[str, str | None]:
    """client_id/secret desde form o HTTP Basic."""
    client_id = str(datos.get("client_id") or "").strip()
    secret = datos.get("client_secret")
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("basic "):
        try:
            dec = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
            if ":" in dec:
                cid, cs = dec.split(":", 1)
                client_id = client_id or unquote(cid)
                secret = secret or unquote(cs)
        except Exception:
            pass
    return client_id, (str(secret) if secret is not None else None)


@router.post("/oauth/token")
async def token_endpoint(request: Request):
    datos = await _params_oauth(request)
    client_id, client_secret = _cliente_de_request(request, datos)
    cli, err = oauth_mcp.verificar_cliente(client_id, client_secret)
    if err or not cli:
        return _json_error("invalid_client", err or "Cliente inválido.", status=401)
    grant = str(datos.get("grant_type") or "").strip()
    if grant == "authorization_code":
        r = oauth_mcp.canjear_codigo(
            client_id=client_id,
            code=str(datos.get("code") or ""),
            redirect_uri=str(datos.get("redirect_uri") or ""),
            code_verifier=datos.get("code_verifier"),
            resource=datos.get("resource"),
        )
    elif grant == "refresh_token":
        r = oauth_mcp.refrescar_token(
            str(datos.get("refresh_token") or ""), client_id
        )
    else:
        return _json_error("unsupported_grant_type", "grant_type no soportado.")
    if r.get("error"):
        return _json_error(r["error"], r.get("error_description") or "Error al emitir token.")
    return JSONResponse(
        r,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.post("/oauth/revoke")
async def revoke_endpoint(request: Request):
    datos = await _params_oauth(request)
    token = str(datos.get("token") or "").strip()
    if token:
        oauth_mcp.revocar_token(token)
    return JSONResponse({}, headers={"Cache-Control": "no-store"})


@router.post("/oauth/introspect")
async def introspect_endpoint(request: Request):
    datos = await _params_oauth(request)
    return JSONResponse(
        oauth_mcp.info_token(str(datos.get("token") or "")),
        headers={"Cache-Control": "no-store"},
    )
