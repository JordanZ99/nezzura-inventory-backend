# ==============================================================================
# backend/tests/test_autorizacion_endpoints.py
# Auditoría estática de la autorización por endpoint (fase 4, migraciones
# 094/095). No necesita Postgres ni levantar FastAPI: parsea los routers y
# verifica que cada endpoint de negocio tenga una dependencia de autorización
# y que los mapeos críticos de la matriz de permisos sigan en su sitio.
#
# ── Por qué existe ──
# La autorización real vive en `Depends(...)` dentro de cada función de router.
# Un refactor que copie un endpoint o cambie una firma puede quitar el
# `Depends` sin que `compileall` lo note. Esta prueba corre en segundos y
# falla si algún endpoint de negocio queda sin autorización o si un mapeo
# crítico se relaja por accidente.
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


def _permisos_validos() -> set[str]:
    """Lee `PERMISOS` de database/roles.py sin importar la capa de BD."""
    ruta = os.path.join(RAIZ, "database", "roles.py")
    with open(ruta, encoding="utf-8") as fh:
        arbol = ast.parse(fh.read())
    for nodo in arbol.body:
        if isinstance(nodo, ast.Assign):
            for target in nodo.targets:
                if isinstance(target, ast.Name) and target.id == "PERMISOS":
                    return set(ast.literal_eval(nodo.value))
    raise AssertionError("No se encontró PERMISOS en database/roles.py")


def _dependencia_permiso(firma: str) -> str | None:
    """Devuelve el nombre de la dependencia de autorización exigida, si hay."""
    for nombre in (
        "requiere_permiso_tenant",
        "requiere_alguno_tenant",
        "requiere_sesion_tenant",
        "requiere_propietario_tenant",
        "requiere_permiso",
        "requiere_alguno",
        "requiere_sesion",
        "requiere_propietario",
    ):
        if nombre in firma:
            return nombre
    if "get_tenant_id_supabase" in firma:
        return "get_tenant_id_supabase"
    if "Depends(get_tenant_id)" in firma:
        return "get_tenant_id"
    return None


def auditar() -> list[str]:
    errores: list[str] = []
    permisos_validos = _permisos_validos()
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
        if ep.archivo == ROUTER_OAUTH and ep.funcion in FUNCIONES_OAUTH_PUBLICAS:
            continue
        dep = _dependencia_permiso(ep.firma)
        if dep is None:
            errores.append(f"{ep.clave}: endpoint de negocio sin dependencia de autorización")
            continue
        if dep == "get_tenant_id":
            errores.append(f"{ep.clave}: usa get_tenant_id sin permiso; usar requiere_*_tenant")

        # Todos los permisos citados en la dependencia deben existir en la
        # lista blanca de database/roles.py.
        if dep in ("requiere_permiso_tenant", "requiere_alguno_tenant",
                   "requiere_permiso", "requiere_alguno"):
            for permiso in _permisos_en_firma(ep.firma):
                if permiso not in permisos_validos:
                    errores.append(
                        f"{ep.clave}: permiso desconocido '{permiso}' "
                        "(no está en PERMISOS)"
                    )

    # ── Mapeos críticos de la matriz aprobada ──
    por_clave = {(ep.archivo, ep.funcion): ep for ep in endpoints}

    def tiene(archivo: str, funcion: str, fragmento: str) -> None:
        ep = por_clave.get((archivo, funcion))
        if ep is None:
            errores.append(f"{archivo}:{funcion}: endpoint esperado no encontrado")
        elif fragmento not in ep.firma:
            errores.append(
                f"{archivo}:{funcion}: se esperaba dependencia '{fragmento}'"
            )

    # Solo propietario / solo JWT de Supabase.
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

    for funcion in ("login", "verificar", "salir"):
        tiene("empleados.py", funcion, "get_tenant_id_supabase")

    tiene("inventario.py", "obtener_mi_perfil", "get_tenant_id_supabase")
    tiene("inventario.py", "actualizar_mi_perfil",
          'requiere_permiso_tenant("ajustes", permitir_bootstrap=True)')

    # Gestión de empleados/roles con permiso + bootstrap.
    for archivo, funcion in (
        ("empleados.py", "listar"), ("empleados.py", "crear"),
        ("empleados.py", "actualizar"), ("empleados.py", "eliminar"),
        ("roles.py", "listar"), ("roles.py", "crear"),
        ("roles.py", "actualizar"), ("roles.py", "eliminar"),
    ):
        tiene(archivo, funcion, 'requiere_permiso("empleados", permitir_bootstrap=True)')

    # Mapeos concretos aprobados.
    tiene("exportacion.py", "exportar_json", 'requiere_permiso_tenant("ajustes")')
    tiene("exportacion.py", "exportar_xlsx", 'requiere_permiso_tenant("ajustes")')
    tiene("ventas.py", "cobrar_carrito", 'requiere_permiso_tenant("pos")')
    tiene("ventas.py", "editar_orden", 'requiere_permiso_tenant("cancelar_ordenes")')
    tiene("ventas.py", "borrar_venta", 'requiere_permiso_tenant("cancelar_ordenes")')
    tiene("clientes.py", "verificar", 'requiere_permiso_tenant("pos")')
    tiene("mesas.py", "agregar_items", 'requiere_permiso_tenant("mesas")')
    tiene("mesas.py", "crear", 'requiere_permiso_tenant("mesas_gestionar")')
    tiene("mesas.py", "cancelar", 'requiere_permiso_tenant("cancelar_ordenes")')
    tiene("gastos.py", "crear_gasto", 'requiere_permiso_tenant("gastos")')
    tiene("cobros.py", "crear_extra", 'requiere_permiso_tenant("cobros")')
    tiene("ordenes.py", "crear", 'requiere_permiso_tenant("ordenes")')
    tiene("stats.py", "resumen", 'requiere_permiso_tenant("estadisticas")')
    tiene("stats.py", "gastos_agregados", 'requiere_alguno_tenant("estadisticas", "gastos")')
    tiene("gastos.py", "listar_gastos_paginado", 'requiere_permiso_tenant("gastos")')
    tiene("actividad.py", "listar_actividad", 'requiere_permiso_tenant("estadisticas")')
    tiene("turnos.py", "abrir", 'requiere_alguno_tenant("pos", "mesas")')
    tiene("sync.py", "subir", "requiere_sesion_tenant()")
    tiene("trafico.py", "obtener_uso", "requiere_sesion_tenant()")
    tiene("almacenamiento.py", "uso", "requiere_sesion_tenant()")
    tiene("almacenamiento.py", "imagenes", 'requiere_permiso_tenant("ajustes")')
    tiene("almacenamiento.py", "liberar", 'requiere_permiso_tenant("ajustes")')
    tiene("catalogo_gestion.py", "obtener_config_catalogo",
          'requiere_permiso_tenant("ajustes")')
    tiene("catalogo_publicado.py", "publicar_delta",
          'requiere_permiso_tenant("ajustes")')
    tiene("terminales.py", "listar", 'requiere_alguno_tenant("pos","ajustes")')
    tiene("terminales.py", "crear", 'requiere_permiso_tenant("ajustes")')

    return errores


def _permisos_en_firma(firma: str) -> list[str]:
    """Extrae los literales de permiso de llamadas requiere_*(...)."""
    import re

    permisos: list[str] = []
    for args in re.findall(
        r"requiere_(?:permiso|alguno)(?:_tenant)?\(([^)]*)\)", firma
    ):
        permisos.extend(re.findall(r"['\"]([a-z_]+)['\"]", args))
    return permisos


if __name__ == "__main__":
    fallos = auditar()
    if fallos:
        print("FALLÓ la auditoría de autorización:")
        for fallo in fallos:
            print(f"  - {fallo}")
        sys.exit(1)
    print("Auditoría de autorización OK: endpoints de negocio y mapeos críticos verificados.")
