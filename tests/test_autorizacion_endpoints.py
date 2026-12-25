# ==============================================================================
# backend/tests/test_autorizacion_endpoints.py
# Auditoría estática de la autorización por endpoint (sin Postgres ni FastAPI).
#
# ── Por qué existe ──
# La autorización real vive en `Depends(...)` dentro de cada función de router.
# Un refactor que copie un endpoint o cambie una firma puede quitar el
# `Depends` sin que `compileall` lo note. Esta prueba corre en segundos y falla
# si algún endpoint de negocio queda sin dependencia de autenticación.
#
# Tras la migración 106 (reinicio del sistema de empleados) no hay roles ni
# permisos: todo JWT válido es el dueño del negocio. Los envoltorios
# `requiere_*_tenant` se conservan para que el futuro sistema de empleados
# vuelva a evaluar permisos sin cambiar las firmas de los routers.
#
# Uso:  python tests/test_autorizacion_endpoints.py
# ==============================================================================

from __future__ import annotations

import ast
import os
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROUTERS = os.path.join(RAIZ, "routers")

# Routers públicos a propósito (sin JWT) o dependencias internas de FastAPI.
EXCLUIDOS = {"__init__.py", "subidas.py"}
# `publico.py` sirve el catálogo público y `oauth.py` expone metadatos/token
# del flujo OAuth; solo `authorize_approve` toca datos del negocio y sí exige
# propietario.
ROUTER_PUBLICO = "publico.py"
ROUTER_OAUTH = "oauth.py"
# Endpoints públicos de acceso de empleado: validan el QR/cookie/WebAuthn dentro
# del propio handler; no usan un Bearer/Contexto de las dependencias de negocio.
ROUTER_AUTH_EMPLEADO = "auth_empleado.py"
FUNCIONES_OAUTH_PUBLICAS = {
    "protected_resource_root",
    "protected_resource_mcp",
    "authorization_server_metadata",
    "register_client",
    "authorize",
    "authorize_deny",
    "token_endpoint",
    "revoke_endpoint",
    "introspect_endpoint",
}

DEPENDENCIAS_AUTORIZACION = (
    "requiere_permiso_tenant",
    "requiere_alguno_tenant",
    "requiere_sesion_tenant",
    "requiere_propietario_tenant",
    "requiere_permiso",
    "requiere_alguno",
    "requiere_sesion",
    "requiere_propietario",
    "get_tenant_id_supabase",
)


class Endpoint:
    def __init__(self, archivo: str, funcion: str, metodo: str, ruta: str,
                 firma: str, fuente_funcion: str):
        self.archivo = archivo
        self.funcion = funcion
        self.metodo = metodo
        self.ruta = ruta
        self.firma = firma
        self.fuente_funcion = fuente_funcion

    @property
    def clave(self) -> str:
        return f"{self.archivo}:{self.funcion}"

    def usa(self, nombre: str) -> bool:
        return nombre in self.firma


def _extraer_endpoints(archivo: str) -> list[Endpoint]:
    ruta_archivo = os.path.join(ROUTERS, archivo)
    with open(ruta_archivo, encoding="utf-8") as fh:
        fuente = fh.read()
    lineas = fuente.splitlines()
    arbol = ast.parse(fuente)
    endpoints: list[Endpoint] = []
    for nodo in arbol.body:
        if not isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decoradores_router = []
        for dec in nodo.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "router"
            ):
                metodo = dec.func.attr.upper()
                ruta = ast.literal_eval(dec.args[0]) if dec.args else ""
                decoradores_router.append((metodo, ruta))
        if not decoradores_router:
            continue
        # La firma (parámetros con Depends) va desde el `def` hasta el cuerpo.
        primera_linea_cuerpo = nodo.body[0].lineno
        firma = "\n".join(lineas[nodo.lineno - 1:primera_linea_cuerpo - 1])
        for metodo, ruta in decoradores_router:
            endpoints.append(Endpoint(
                archivo=archivo,
                funcion=nodo.name,
                metodo=metodo,
                ruta=ruta,
                firma=firma,
                fuente_funcion=ast.get_source_segment(fuente, nodo) or "",
            ))
    return endpoints


def _dependencia_autorizacion(firma: str) -> str | None:
    """Devuelve el nombre de la dependencia de autorización exigida, si hay."""
    for nombre in DEPENDENCIAS_AUTORIZACION:
        if nombre in firma:
            return nombre
    return None


def auditar() -> list[str]:
    errores: list[str] = []
    endpoints: list[Endpoint] = []

    for archivo in sorted(os.listdir(ROUTERS)):
        if not archivo.endswith(".py") or archivo in EXCLUIDOS:
            continue
        endpoints.extend(_extraer_endpoints(archivo))

    if not endpoints:
        return ["No se encontró ningún endpoint en routers/."]

    for ep in endpoints:
        if ep.archivo == ROUTER_PUBLICO:
            continue
        if ep.archivo == ROUTER_AUTH_EMPLEADO:
            continue
        if ep.archivo == ROUTER_OAUTH and ep.funcion in FUNCIONES_OAUTH_PUBLICAS:
            continue
        dep = _dependencia_autorizacion(ep.firma)
        if dep is None:
            errores.append(f"{ep.clave}: endpoint de negocio sin dependencia de autorización")

    # ── Mapeos críticos: solo dueño / solo JWT ──
    por_clave = {(ep.archivo, ep.funcion): ep for ep in endpoints}

    def tiene(archivo: str, funcion: str, fragmento: str) -> None:
        ep = por_clave.get((archivo, funcion))
        if ep is None:
            errores.append(f"{archivo}:{funcion}: endpoint esperado no encontrado")
        elif fragmento not in ep.firma:
            errores.append(
                f"{archivo}:{funcion}: se esperaba dependencia '{fragmento}'"
            )

    # Solo propietario (JWT de dueño).
    for archivo, funcion in (
        ("exportacion.py", "exportar_respaldo"),
        ("mcp_conexion.py", "listar_claves"),
        ("mcp_conexion.py", "crear_clave"),
        ("mcp_conexion.py", "editar_clave"),
        ("mcp_conexion.py", "eliminar_clave"),
        ("mcp_conexion.py", "revocar_conexion_oauth"),
        ("mcp_conexion.py", "listar_estilos"),
        ("mcp_conexion.py", "guardar_estilo"),
        ("mcp_conexion.py", "crear_estilo"),
        ("mcp_conexion.py", "eliminar_estilo"),
        ("mcp_conexion.py", "listar_roles"),
        ("oauth.py", "authorize_approve"),
    ):
        tiene(archivo, funcion, "requiere_propietario_tenant")

    tiene("inventario.py", "obtener_mi_perfil", "requiere_sesion_tenant")
    tiene("inventario.py", "actualizar_mi_perfil", "requiere_permiso_tenant")

    # Empleados y roles: gestión con permiso `empleados` (dueño o rol que lo tenga).
    for archivo, funcion in (
        ("empleados.py", "listar"), ("empleados.py", "crear"),
        ("empleados.py", "crear_invitacion"), ("empleados.py", "listar_dispositivos"),
        ("empleados.py", "revocar_dispositivo"), ("empleados.py", "actualizar"),
        ("empleados.py", "eliminar"),
        ("roles.py", "listar"), ("roles.py", "crear"),
        ("roles.py", "actualizar"), ("roles.py", "eliminar"),
    ):
        tiene(archivo, funcion, "requiere_permiso")

    # Mapeos de permisos concretos que deben seguir exigiéndose en servidor.
    tiene("ventas.py", "cobrar_carrito", 'requiere_permiso_tenant("pos")')

    return errores


if __name__ == "__main__":
    fallos = auditar()
    if fallos:
        print("FALLÓ la auditoría de autorización:")
        for fallo in fallos:
            print(f"  - {fallo}")
        sys.exit(1)
    print("Auditoría de autorización OK: endpoints de negocio protegidos y mapeos críticos verificados.")
