# ==============================================================================
# backend/dependencies.py
# Autenticación de requests del gestor.
#
# Por qué existe así (fase de reinicio de empleados):
#   El sistema anterior de empleados/PIN/roles se retiró por completo (migración
#   106). Mientras se construye el nuevo acceso de empleados con passkeys, todo
#   endpoint de negocio exige únicamente el JWT de Supabase del dueño: el `sub`
#   del token ES el tenant_id. La capa de empleados desaparece, no queda modo
#   empleados ni cabecera X-Empleado-Sesion.
#
# Se conservan los nombres `requiere_*_tenant` como envoltorios de solo
# propietario para no reescribir los ~195 endpoints existentes. Cuando llegue
# el nuevo sistema de empleados (permisos por rol), esos envoltorios volverán a
# consultar el rol/permisos reales sin tocar la firma de los routers.
# ==============================================================================

import os

import jwt
from jwt import PyJWKClient
from fastapi import Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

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


class ErrorAutorizacion(Exception):
    """Error 401/403 con código estable para el frontend (ver main.py)."""

    def __init__(self, status_code: int, codigo: str, mensaje: str):
        super().__init__(mensaje)
        self.status_code = status_code
        self.codigo = codigo
        self.detail = mensaje


def get_tenant_id_supabase(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Valida el JWT de Supabase y devuelve el tenant_id (su `sub`).

    En el modelo actual el usuario autenticado de Supabase es la cuenta del
    negocio, por lo que `sub` es directamente el tenant. Cualquier error de
    firma, vigencia o ausencia del token se traduce a 401 con código estable;
    el detalle de PyJWT nunca viaja al cliente.
    """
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


def get_tenant_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Alias histórico de `get_tenant_id_supabase` (compatibilidad de imports)."""
    return get_tenant_id_supabase(credentials)


def requiere_permiso_tenant(*_permisos: str, permitir_bootstrap: bool = False):
    """Exige sesión válida y devuelve el tenant_id.

    Durante el reinicio del sistema de empleados no existe matriz de permisos:
    cualquier JWT válido es el dueño del negocio y tiene acceso total. Los
    argumentos se aceptan para conservar la firma de los routers y facilitar
    que el nuevo sistema de roles los vuelva a evaluar sin tocarlos.
    """
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> str:
        return get_tenant_id_supabase(credentials)
    return dependencia


def requiere_alguno_tenant(*_permisos: str, permitir_bootstrap: bool = False):
    """Igual que `requiere_permiso_tenant` (sin permisos hasta el nuevo sistema)."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> str:
        return get_tenant_id_supabase(credentials)
    return dependencia


def requiere_sesion_tenant(permitir_bootstrap: bool = True):
    """Exige cualquier sesión válida (dueño) y devuelve el tenant_id."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> str:
        return get_tenant_id_supabase(credentials)
    return dependencia


def requiere_propietario_tenant():
    """Solo propietario; devuelve el tenant_id."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> str:
        return get_tenant_id_supabase(credentials)
    return dependencia
