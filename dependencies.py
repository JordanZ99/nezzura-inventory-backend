# ==============================================================================
# backend/dependencies.py
# Autenticación y autorización por request (modelo passkeys, migración 107).
#
# Dos identidades posibles:
#   1. Dueño/admin: JWT de Supabase (Bearer). El `sub` ES el tenant_id.
#   2. Empleado: cookie HttpOnly `nezzura_empleado_sesion` con un token opaco.
#      Se valida contra `sesiones_empleado`, empleado activo, credencial no
#      revocada y su rol actual (permisos se leen en cada request).
#
# El navegador del empleado nunca envía JWT de Supabase. Si una petición trae
# Authorization, se valida como dueño y no se mezcla con la cookie.
#
# Los routers declaran sus permisos con `requiere_permiso_tenant(...)`,
# `requiere_alguno_tenant(...)`, `requiere_sesion_tenant()` y
# `requiere_propietario_tenant()`. El dueño (admin o rol propietario) pasa
# siempre; un empleado solo si su rol tiene el permiso exigido.
# ==============================================================================

import os

import jwt
from jwt import PyJWKClient
from fastapi import Depends, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

import configuracion
from database import roles as roles_db

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------
SUPABASE_URL = os.getenv("SUPABASE_URL", os.getenv("NEXT_PUBLIC_SUPABASE_URL", ""))
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", os.getenv("NEXT_PUBLIC_SUPABASE_ANON_KEY", ""))

if not SUPABASE_URL:
    raise RuntimeError("ERROR CRÍTICO: SUPABASE_URL no está configurada en las variables de entorno.")

# URL de las llaves públicas
JWKS_URL = f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json"

# Cliente JWKS
jwks_client = PyJWKClient(JWKS_URL)

_bearer_scheme = HTTPBearer(auto_error=False)

# Cabecera/cookie de la sesión de empleado (nunca en la URL ni en logs).
CABECERA_SESION_EMPLEADO = configuracion.COOKIE_SESION_EMPLEADO


class ErrorAutorizacion(Exception):
    """Error 401/403 con código estable para el frontend (ver main.py)."""

    def __init__(self, status_code: int, codigo: str, mensaje: str,
                 permiso: str | None = None):
        super().__init__(mensaje)
        self.status_code = status_code
        self.codigo = codigo
        self.detail = mensaje
        self.permiso = permiso


def _todos_los_permisos() -> dict[str, bool]:
    return {clave: True for clave in roles_db.PERMISOS}


def _validar_jwt_supabase(credentials: HTTPAuthorizationCredentials | None) -> str:
    """Valida el JWT de Supabase y devuelve el tenant_id (sub) + cuenta tráfico."""
    if credentials is None:
        raise ErrorAutorizacion(401, "SESION_REQUERIDA", "Sesión requerida. Inicie sesión nuevamente.")
    token = credentials.credentials
    try:
        signing_key = jwks_client.get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=["HS256", "RS256", "ES256"],
            audience="authenticated",
        )
        tenant_id = payload.get("sub")
        if not tenant_id:
            raise ErrorAutorizacion(401, "SESION_INVALIDA", "El token no contiene un ID de usuario.")
    except ErrorAutorizacion:
        raise
    except Exception:
        # El detalle de PyJWT no viaja al cliente.
        raise ErrorAutorizacion(401, "SESION_INVALIDA", "Sesión inválida o expirada.")

    # Límite uniforme de tráfico de la API autenticada (migración 093).
    # Se cuenta por tenant en el bucket 'api'; el catálogo público y el MCP
    # tienen buckets propios para que sus picos no afecten al gestor.
    from database.trafico import registrar_trafico
    registrar_trafico(str(tenant_id), "api")
    return str(tenant_id)


class ContextoAutorizacion:
    """Identidad efectiva del request ya autorizada (dueño o empleado)."""

    def __init__(
        self,
        *,
        tenant_id: str,
        empleado_id: str | None,
        nombre: str | None,
        rol_id: str | None,
        rol_clave: str | None,
        rol_nombre: str | None,
        es_propietario: bool,
        permisos: dict[str, bool],
        interfaz: list[str] | None = None,
        inicio: str = "/",
        sesion_id: str | None = None,
        credencial_id: str | None = None,
        es_dueno_admin: bool = False,
    ):
        self.tenant_id = tenant_id
        self.empleado_id = empleado_id
        self.nombre = nombre
        self.rol_id = rol_id
        self.rol_clave = rol_clave
        self.rol_nombre = rol_nombre
        self.es_propietario = es_propietario
        self.permisos = permisos
        self.interfaz = interfaz or []
        self.inicio = inicio
        self.sesion_id = sesion_id
        self.credencial_id = credencial_id
        self.es_dueno_admin = es_dueno_admin

    def como_actor(self) -> dict:
        """Dict que consumen database/empleados.py y database/roles.py."""
        return {
            "empleado_id": self.empleado_id,
            "rol_id": self.rol_id,
            "es_propietario": self.es_propietario,
            "permisos": self.permisos,
        }


# Alias histórico para imports existentes (`ContextoEmpleado`).
ContextoEmpleado = ContextoAutorizacion


def _contexto_dueno(tenant_id: str) -> ContextoAutorizacion:
    return ContextoAutorizacion(
        tenant_id=tenant_id,
        empleado_id=None,
        nombre="Dueño",
        rol_id=None,
        rol_clave="dueno",
        rol_nombre="Dueño",
        es_propietario=True,
        permisos=_todos_los_permisos(),
        interfaz=list(roles_db.SECCIONES),
        inicio="/",
        es_dueno_admin=True,
    )


def _resolver_contexto(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> ContextoAutorizacion:
    # 1) JWT de Supabase = dueño/admin (los teléfonos de empleado no lo tienen).
    if credentials is not None:
        tenant_id = _validar_jwt_supabase(credentials)
        return _contexto_dueno(tenant_id)

    # 2) Cookie opaca de sesión de empleado.
    token = (request.cookies.get(configuracion.COOKIE_SESION_EMPLEADO) or "").strip() if request else ""
    if not token:
        raise ErrorAutorizacion(
            401, "SESION_REQUERIDA",
            "Sesión requerida. Inicie sesión nuevamente.",
        )
    from database.auth_empleado import validar_sesion_empleado
    datos = validar_sesion_empleado(token)
    if not datos:
        raise ErrorAutorizacion(
            401, "SESION_EMPLEADO_EXPIRADA",
            "Tu sesión expiró o ya no es válida. Ingresa de nuevo con tu passkey.",
        )
    # Igual que el JWT del dueño: cada request autenticada consume el bucket
    # 'api' del tenant (límite uniforme de tráfico de la migración 093).
    from database.trafico import registrar_trafico
    registrar_trafico(datos["tenant_id"], "api")

    return ContextoAutorizacion(
        tenant_id=datos["tenant_id"],
        empleado_id=datos["empleado_id"],
        nombre=datos.get("nombre"),
        rol_id=datos.get("rol_id"),
        rol_clave=datos.get("rol_clave"),
        rol_nombre=datos.get("rol_nombre"),
        es_propietario=bool(datos.get("es_propietario")),
        permisos=datos.get("permisos") or {},
        interfaz=datos.get("interfaz") or [],
        inicio=datos.get("inicio") or "/",
        sesion_id=datos.get("sesion_id"),
        credencial_id=datos.get("credencial_id"),
        es_dueno_admin=False,
    )


def _exigir_permisos(ctx: ContextoAutorizacion, permisos: tuple[str, ...],
                     alguno: bool) -> None:
    if ctx.es_propietario:
        return
    if not permisos:
        return
    if alguno:
        if not any(ctx.permisos.get(p) for p in permisos):
            raise ErrorAutorizacion(
                403, "SIN_PERMISO",
                "Tu rol no tiene permiso para esta acción.",
                permiso=",".join(permisos),
            )
    else:
        for p in permisos:
            if not ctx.permisos.get(p):
                raise ErrorAutorizacion(
                    403, "SIN_PERMISO",
                    f"Tu rol no tiene permiso '{p}' para esta acción.",
                    permiso=p,
                )


def get_tenant_id_supabase(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Solo JWT de Supabase (dueño): para endpoints administrativos de arranque."""
    return _validar_jwt_supabase(credentials)


def get_tenant_id(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Compatibilidad: tenant autenticado (dueño o empleado)."""
    return _resolver_contexto(request, credentials).tenant_id


def requiere_permiso(*permisos: str, permitir_bootstrap: bool = False):
    """Factory de dependencia FastAPI: exige los permisos indicados.

    Devuelve ContextoAutorizacion. `permitir_bootstrap` se conserva en la firma
    por compatibilidad con los routers existentes.
    """
    def dependencia(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> ContextoAutorizacion:
        ctx = _resolver_contexto(request, credentials)
        _exigir_permisos(ctx, permisos, alguno=False)
        return ctx
    return dependencia


def requiere_alguno(*permisos: str, permitir_bootstrap: bool = False):
    """Como `requiere_permiso` pero basta con UNO de los permisos indicados."""
    def dependencia(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> ContextoAutorizacion:
        ctx = _resolver_contexto(request, credentials)
        _exigir_permisos(ctx, permisos, alguno=True)
        return ctx
    return dependencia


def requiere_sesion(permitir_bootstrap: bool = True):
    """Cualquier identidad activa (dueño o empleado)."""
    def dependencia(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> ContextoAutorizacion:
        return _resolver_contexto(request, credentials)
    return dependencia


def requiere_propietario():
    """Solo el rol propietario (o la cuenta admin de Supabase)."""
    def dependencia(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> ContextoAutorizacion:
        ctx = _resolver_contexto(request, credentials)
        if not ctx.es_propietario:
            raise ErrorAutorizacion(
                403, "SIN_PERMISO",
                "Solo el dueño del negocio puede realizar esta acción.",
                permiso="propietario",
            )
        return ctx
    return dependencia


def _solo_tenant(dep):
    """Envuelve una dependencia de contexto para devolver solo `tenant_id`."""
    def dependencia(ctx: ContextoAutorizacion = Depends(dep)) -> str:
        return ctx.tenant_id
    return dependencia


def requiere_permiso_tenant(*permisos: str, permitir_bootstrap: bool = False):
    """`requiere_permiso` devolviendo el tenant_id (string)."""
    return _solo_tenant(requiere_permiso(
        *permisos, permitir_bootstrap=permitir_bootstrap,
    ))


def requiere_alguno_tenant(*permisos: str, permitir_bootstrap: bool = False):
    """`requiere_alguno` devolviendo el tenant_id (string)."""
    return _solo_tenant(requiere_alguno(
        *permisos, permitir_bootstrap=permitir_bootstrap,
    ))


def requiere_sesion_tenant(permitir_bootstrap: bool = True):
    """Exige cualquier sesión activa (dueño o empleado) y da tenant_id."""
    return _solo_tenant(requiere_sesion(permitir_bootstrap=permitir_bootstrap))


def requiere_propietario_tenant():
    """Solo propietario; devuelve el tenant_id (string)."""
    return _solo_tenant(requiere_propietario())
