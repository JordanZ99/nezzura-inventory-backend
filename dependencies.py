# ==============================================================================
# backend/dependencies.py
# Autenticación y autorización por request (fase 4, migraciones 094/095).
#
# Dos capas:
#   1. El JWT de Supabase identifica al negocio (tenant_id). Es la credencial
#      de la tablet/cuenta del dueño y sigue siendo obligatoria siempre.
#   2. Si `tenants.modo_empleados = true`, además se exige la cabecera
#      `X-Empleado-Sesion` (token opaco emitido por POST /empleados/verificar,
#      guardado hasheado en sesiones_empleado) y el permiso del rol actual para
#      el endpoint. Los permisos se leen en cada request: un cambio de rol
#      aplica al instante y una baja/PIN/rol nuevo revoca las sesiones.
#
# Con `modo_empleados = false` (default) todo funciona como el POS clásico: el
# JWT del negocio equivale a dueño con todos los permisos. La lista blanca usa
# `get_tenant_id_supabase` (login, config mínima de arranque, catálogo público,
# OAuth/MCP). La ventana de bootstrap (modo encendido y 0 empleados) permite
# crear al dueño/roles y activar el modo con solo el JWT.
#
# El MCP (muse/) mantiene su autenticación propia por clave/OAuth y no pasa
# por estas dependencias.
# ==============================================================================

import os
from dataclasses import dataclass

import jwt
from jwt import PyJWKClient
from fastapi import Depends, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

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

# Cabecera propia de la sesión de empleado (nunca en la URL ni en logs).
CABECERA_SESION_EMPLEADO = "X-Empleado-Sesion"


class ErrorAutorizacion(Exception):
    """Error 401/403 con código estable para el frontend (ver main.py)."""

    def __init__(self, status_code: int, codigo: str, mensaje: str,
                 permiso: str | None = None):
        super().__init__(mensaje)
        self.status_code = status_code
        self.codigo = codigo
        self.detail = mensaje
        self.permiso = permiso


@dataclass
class ContextoEmpleado:
    """Identidad efectiva del request ya autorizada."""
    tenant_id: str
    empleado_id: str | None
    nombre: str | None
    rol_id: str | None
    rol_clave: str | None
    es_propietario: bool
    permisos: dict[str, bool]
    modo_empleados: bool
    sesion_id: str | None = None
    es_bootstrap: bool = False

    def como_actor(self) -> dict:
        """Dict que consumen database/empleados.py y database/roles.py para
        aplicar los guardrails anti-escalamiento sin conocer HTTP."""
        return {
            "empleado_id": self.empleado_id,
            "rol_id": self.rol_id,
            "es_propietario": self.es_propietario,
            "permisos": self.permisos,
            "modo_empleados": self.modo_empleados,
            "es_bootstrap": self.es_bootstrap,
        }


def _todos_los_permisos() -> dict[str, bool]:
    return {clave: True for clave in roles_db.PERMISOS}


def _validar_jwt_supabase(
    credentials: HTTPAuthorizationCredentials | None,
) -> str:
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


def get_tenant_id_supabase(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Solo JWT de Supabase: para la lista blanca (login, config de arranque,
    /init-db) donde todavía no existe sesión de empleado."""
    return _validar_jwt_supabase(credentials)


def _leer_tenant_control(tenant_id: str) -> tuple[bool, int]:
    """(modo_empleados, empleado_sesion_horas) del tenant."""
    from database.conexion import query
    filas = query(
        "SELECT modo_empleados, empleado_sesion_horas FROM tenants WHERE id = %s",
        (tenant_id,),
    )
    if not filas:
        return False, 12
    fila = filas[0]
    try:
        horas = max(1, min(24, int(fila.get("empleado_sesion_horas") or 12)))
    except (TypeError, ValueError):
        horas = 12
    return bool(fila.get("modo_empleados")), horas


def _contar_empleados(tenant_id: str) -> int:
    from database.conexion import query
    filas = query("SELECT COUNT(*) AS c FROM empleados WHERE tenant_id = %s", (tenant_id,))
    return int(filas[0]["c"] or 0) if filas else 0


def _contexto_dueno(tenant_id: str, modo_empleados: bool,
                    permisos_modo: bool = False) -> ContextoEmpleado:
    """Dueño sin rol de empleado (POS clásico o ventana de bootstrap)."""
    return ContextoEmpleado(
        tenant_id=tenant_id,
        empleado_id=None,
        nombre="Dueño",
        rol_id=None,
        rol_clave="dueno",
        es_propietario=True,
        permisos=_todos_los_permisos(),
        modo_empleados=modo_empleados,
        sesion_id=None,
        es_bootstrap=permisos_modo,
    )


def _resolver_contexto(
    credentials: HTTPAuthorizationCredentials | None,
    x_empleado_sesion: str | None,
    permitir_bootstrap: bool = False,
) -> ContextoEmpleado:
    tenant_id = _validar_jwt_supabase(credentials)
    modo_empleados, _ = _leer_tenant_control(tenant_id)

    # POS clásico: el JWT del negocio equivale a dueño con todo permitido.
    if not modo_empleados:
        return _contexto_dueno(tenant_id, modo_empleados=False)

    token = (x_empleado_sesion or "").strip()
    if not token:
        if permitir_bootstrap and _contar_empleados(tenant_id) == 0:
            # Configuración inicial: aún no hay empleado con quién iniciar.
            return _contexto_dueno(tenant_id, modo_empleados=True, permisos_modo=True)
        raise ErrorAutorizacion(
            401, "SESION_EMPLEADO_REQUERIDA",
            "Inicia sesión con tu PIN para continuar.",
        )

    from database.sesiones_empleado import validar_sesion
    datos = validar_sesion(tenant_id, token)
    if not datos:
        raise ErrorAutorizacion(
            401, "SESION_EMPLEADO_EXPIRADA",
            "Tu sesión expiró o ya no es válida. Ingresa tu PIN de nuevo.",
        )
    return ContextoEmpleado(
        tenant_id=tenant_id,
        empleado_id=datos["empleado_id"],
        nombre=datos.get("nombre"),
        rol_id=datos.get("rol_id"),
        rol_clave=datos.get("rol_clave"),
        es_propietario=bool(datos.get("es_propietario")),
        permisos=datos.get("permisos") or {},
        modo_empleados=True,
        sesion_id=datos.get("sesion_id"),
    )


def _exigir_permisos(ctx: ContextoEmpleado, permisos: tuple[str, ...],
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


def requiere_permiso(*permisos: str, permitir_bootstrap: bool = False):
    """Factory de dependencia FastAPI: exige sesión de empleado (si modo
    empleados) y los permisos indicados. Devuelve ContextoEmpleado."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
        x_empleado_sesion: str | None = Header(None, alias=CABECERA_SESION_EMPLEADO),
    ) -> ContextoEmpleado:
        ctx = _resolver_contexto(credentials, x_empleado_sesion,
                                 permitir_bootstrap=permitir_bootstrap)
        _exigir_permisos(ctx, permisos, alguno=False)
        return ctx
    return dependencia


def requiere_alguno(*permisos: str, permitir_bootstrap: bool = False):
    """Como requiere_permiso pero basta con UNO de los permisos indicados."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
        x_empleado_sesion: str | None = Header(None, alias=CABECERA_SESION_EMPLEADO),
    ) -> ContextoEmpleado:
        ctx = _resolver_contexto(credentials, x_empleado_sesion,
                                 permitir_bootstrap=permitir_bootstrap)
        _exigir_permisos(ctx, permisos, alguno=True)
        return ctx
    return dependencia


def requiere_sesion(permitir_bootstrap: bool = True):
    """Cualquier empleado activo (o dueño en bootstrap / POS clásico)."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
        x_empleado_sesion: str | None = Header(None, alias=CABECERA_SESION_EMPLEADO),
    ) -> ContextoEmpleado:
        return _resolver_contexto(credentials, x_empleado_sesion,
                                  permitir_bootstrap=permitir_bootstrap)
    return dependencia


def requiere_propietario():
    """Solo el rol propietario (o POS clásico, donde el JWT es el dueño)."""
    def dependencia(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
        x_empleado_sesion: str | None = Header(None, alias=CABECERA_SESION_EMPLEADO),
    ) -> ContextoEmpleado:
        ctx = _resolver_contexto(credentials, x_empleado_sesion,
                                 permitir_bootstrap=False)
        if not ctx.es_propietario:
            raise ErrorAutorizacion(
                403, "SIN_PERMISO",
                "Solo el dueño del negocio puede realizar esta acción.",
                permiso="propietario",
            )
        return ctx
    return dependencia


def get_tenant_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    x_empleado_sesion: str | None = Header(None, alias=CABECERA_SESION_EMPLEADO),
) -> str:
    """Compatibilidad: tenant autenticado con sesión de empleado cuando el
    modo empleados está encendido (sin permiso específico). Los endpoints de
    negocio usan requiere_permiso/requiere_alguno/requiere_sesion."""
    return _resolver_contexto(credentials, x_empleado_sesion).tenant_id


def _solo_tenant(dep):
    """Envuelve una dependencia de contexto para devolver solo `tenant_id`.

    Los routers existentes conservan `tenant_id: str = Depends(...)` y todo su
    cuerpo: solo cambia la dependencia que impone el permiso del rol. Los
    routers que necesitan la identidad completa (empleados/roles) reciben
    `ContextoEmpleado` directamente.
    """
    def dependencia(ctx: ContextoEmpleado = Depends(dep)) -> str:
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
    """Exige cualquier sesión activa (o dueño clásico/bootstrap) y da tenant_id."""
    return _solo_tenant(requiere_sesion(permitir_bootstrap=permitir_bootstrap))


def requiere_propietario_tenant():
    """Solo propietario; devuelve el tenant_id (string)."""
    return _solo_tenant(requiere_propietario())
