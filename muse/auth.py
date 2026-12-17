# ==============================================================================
# backend/muse/auth.py
# Autenticación del servidor MCP: header X-API-Key → tenant_id.
#
# Es un middleware ASGI PURO (sin depender de internos de Starlette/FastMCP):
# intercepta los requests http, valida la clave contra mcp_api_keys y guarda
# el tenant_id en un ContextVar que los tools leen. Los scopes que no son
# http (lifespan, websocket) pasan sin tocar la base.
#
# El tenant_id NUNCA lo envía el agente: se deriva de la clave, y todas las
# queries de database/mcp_catalogo.py lo inyectan en el WHERE.
# ==============================================================================

import os
from contextvars import ContextVar

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from database.mcp_claves import validar_clave
from database.oauth_mcp import validar_token_oauth
from database.trafico import LimiteTraficoExcedido, registrar_trafico

# Contexto del request actual. Los tools son síncronos y corren en threadpool:
# anyio copia los contextvars al saltar de async → thread, así que los valores
# fijados acá son visibles dentro de cada tool.
tenant_actual: ContextVar[str] = ContextVar("muse_tenant", default="")
nivel_actual: ContextVar[int] = ContextVar("muse_nivel", default=0)
clave_actual: ContextVar[int] = ContextVar("muse_clave", default=0)
ver_costos_actual: ContextVar[bool] = ContextVar("muse_ver_costos", default=False)
# Roles activos de la clave (081). None = todas las tools (pre-migración).
roles_actual: ContextVar[tuple | None] = ContextVar("muse_roles", default=None)


def tenant_de_request() -> str:
    """Tenant validado por el middleware. Vacío = request sin autenticar."""
    return tenant_actual.get()


def nivel_de_request() -> int:
    """Nivel de permiso de la clave (1, 2 o 3). 0 = request sin autenticar."""
    return nivel_actual.get()


def roles_de_request() -> tuple | None:
    """Roles activos de la clave (081): la UNIÓN de sus tools es lo único
    que el agente ve y puede llamar. None = todas (compatibilidad)."""
    return roles_actual.get()


def clave_de_request() -> int:
    """Id de la clave usada (para borradores y auditoría). 0 = sin clave."""
    return clave_actual.get()


def ver_costos_de_request() -> bool:
    """True si la clave tiene el permiso de ver costos internos (068).
    False = el costo ni siquiera se selecciona en las queries (defensa a
    nivel SQL, no un filtro de presentación)."""
    return ver_costos_actual.get()


class AutenticacionAPIKey:
    """Middleware ASGI: valida X-API-Key en cada request al servidor MCP."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # lifespan sí pasa (arranque del SDK). WebSocket no: el transporte
        # actual es HTTP/SSE y un upgrade sin X-API-Key sería un bypass.
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            clave.decode("latin-1").lower(): valor.decode("latin-1")
            for clave, valor in scope.get("headers", [])
        }
        clave_api = headers.get("x-api-key", "")
        authorization = headers.get("authorization", "")

        # Solo los POST (llamadas reales) gastan cuota del rate limit;
        # GET (stream SSE) y DELETE (cerrar sesión) se validan sin contar.
        contar = scope.get("method") == "POST"
        token_oauth = ""
        if authorization.lower().startswith("bearer "):
            token_oauth = authorization.split(" ", 1)[1].strip()

        # Validación de la clave (cuota diaria + ráfaga por minuto POR CLAVE)
        # y, si pasa, contador agregado del bucket MCP del tenant (093). Todo
        # síncrono en el threadpool: la BD no bloquea el event loop ASGI.
        def _validar_y_contar():
            if token_oauth:
                ctx = validar_token_oauth(token_oauth, contar)
            else:
                ctx = validar_clave(clave_api, contar)
            if ctx[3] is None and contar and ctx[0]:
                registrar_trafico(str(ctx[0]), "mcp")
            return ctx

        try:
            tenant_id, nivel, clave_id, error, ver_costos, roles = await run_in_threadpool(
                _validar_y_contar
            )
        except LimiteTraficoExcedido as exc:
            # Mismo 429 que main.py: el servidor MCP está montado como app
            # aparte, así que su middleware traduce la excepción aquí.
            respuesta = JSONResponse(
                exc.cuerpo(), status_code=429, headers=exc.cabeceras()
            )
            await respuesta(scope, receive, send)
            return

        if error is not None:
            mensajes = {
                401: ("No autorizado: usa OAuth (Bearer) o una clave API válida. "
                      "Genera una clave en Ajustes → Negocio → Conectar mi IA."),
                429: ("Límite de llamadas alcanzado para esta clave "
                      "(por minuto o por día). Reintenta en un minuto."),
            }
            extra_headers = {}
            cuerpo_error = {"error": mensajes.get(error, "No autorizado")}
            if error == 401:
                # Descubrimiento OAuth para clientes MCP (ChatGPT/Claude): ante
                # un 401 deben encontrar la metadata del recurso protegido.
                base = (os.getenv("BACKEND_PUBLIC_URL") or os.getenv("PUBLIC_BACKEND_URL") or "").strip().rstrip("/")
                if not base:
                    proto = headers.get("x-forwarded-proto") or scope.get("scheme") or "https"
                    host = headers.get("x-forwarded-host") or headers.get("host") or ""
                    base = f"{proto}://{host}"
                metadata = f"{base}/.well-known/oauth-protected-resource"
                extra_headers["WWW-Authenticate"] = f'Bearer resource_metadata="{metadata}"'
            elif error == 429:
                extra_headers["Retry-After"] = "60"
                cuerpo_error["codigo"] = "LIMITE_TRAFICO"
                cuerpo_error["reintentar_en"] = 60
            respuesta = JSONResponse(
                cuerpo_error,
                status_code=error,
                headers=extra_headers,
            )
            await respuesta(scope, receive, send)
            return

        tenant_actual.set(tenant_id)
        nivel_actual.set(int(nivel or 1))
        clave_actual.set(int(clave_id or 0))
        ver_costos_actual.set(bool(ver_costos))
        roles_actual.set(roles)
        await self.app(scope, receive, send)
