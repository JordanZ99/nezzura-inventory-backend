# ==============================================================================
# backend/muse/server.py
# Servidor MCP (Model Context Protocol) — conector para agentes IA como Muse
# de Meta, con NIVELES de permiso por clave.
#
# Usa el SDK oficial `mcp` v2 (MCPServer, antes FastMCP). Transporte:
# streamable HTTP (el que soportan los custom connectors de Muse).
#
#   URL:     https://<backend>/mcp
#   Header:  X-API-Key: <clave del tenant>
#
# ROLES (el dueño elige al crear la clave, con toggles en el gestor — 081;
# muse/roles.py es la fuente única de verdad; el nivel se deriva del máximo):
#   "publicador"  → catálogo para publicar en redes/Marketplace + ver_producto.
#   "analista"    → + análisis del negocio con datos REALES y lectura P0
#                   (gastos, ventas por ID, auditoría, ver_producto).
#   "disenador"   → fotos: adjuntar/encajar/eliminar/reordenar y ver la config
#                   del catálogo.
#   "inventario"  → crear y editar productos (y la RECETA de los compuestos)
#                   con patrón borrador→confirmar, BANDEJA DE IMPORTACIÓN,
#                   lectura de gastos/ventas, auditoría y deshacer.
#   "cajero"      → ventas y gastos completos por chat (proponer/confirmar,
#                   listar/ver/editar/anular/eliminar con motivo, deshacer y
#                   auditoría). El dueño aprueba cada desglose.
#   "compras"     → restock: entradas de inventario vía lotes con el costo
#                   real, ver_entrada/anular_entrada, deshacer y auditoría.
#   "mesero"      → P1 restaurante: mesas, comandas (con variación/notas/venta
#                   libre), editar/quitar renglón, pedir cuenta/regresar,
#                   cobrar mesa con terminal y turno, cancelar comanda.
#   Cajero además maneja turnos/arqueo y terminales; Inventario maneja conteos
#   físicos/mermas y la configuración del catálogo/carta.
#
# P0 agente-gerente (migración 089): confirmar_* guarda un RECIBO de 24 h
# (reintentar el mismo borrador devuelve el mismo resultado, sin duplicar);
# las correcciones/anulaciones consumen una cuota separada de las escrituras
# nuevas; las anulaciones son destructivas y pasan por borrador con diff +
# motivo + confirmar_anulacion.
#
# Modo del transporte:
#   - stateless_http=True: cada POST es autosuficiente (sin sesiones en el
#     servidor). Robusto detrás de Render: si el servicio duerme o reinicia
#     entre llamadas del agente, nada se pierde.
#   - json_response=True: respuestas JSON planas en lugar de SSE. Cualquier
#     cliente HTTP las entiende; es el subconjunto más compatible del
#     estándar streamable HTTP.
#   - Sin protección DNS-rebinding: es un endpoint público de API (esa
#     protección es para servidores locales); el SDK la activa por defecto
#     para localhost y rompería requests con el Host de producción.
#
# Seguridad (en capas):
#   1. Nivel de la clave: el tenant y el nivel se resuelven en muse/auth.py
#      desde la clave, NUNCA desde datos que envíe el agente.
#   2. tools/list filtrado por ROLES de la clave (ServidorMuse) +
#      re-verificación DENTRO de cada tool (_requiere_permiso: defensa en
#      profundidad — si el filtro falla, el tool responde error en vez de
#      ejecutar).
#   3. Las queries usan columnas explícitas: los costos unitarios nunca salen
#      de la base de datos (el nivel 2 solo expone agregados).
#   4. La escritura (roles disenador/inventario) pasa por borrador con token
#      de un solo uso:
#      confirmar crea SOLO desde lo guardado, el agente no puede alterar
#      datos entre mensajes.
#
# Las descripciones de los tools están en español y son explícitas para que
# el agente sepa CUÁNDO usar cada uno sin adivinar.
# ==============================================================================

import inspect

from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import TransportSecuritySettings
from mcp.types import Tool, ToolAnnotations

from database import actividad as actividad_db
from database import mcp_analisis
from database import mcp_anulaciones
from database import mcp_borradores
from database import mcp_caja
from database import mcp_catalogo as cat
from database import mcp_cobro
from database import mcp_conteos
from database import mcp_escritura
from database import mcp_estilos
from database import mcp_gastos
from database import mcp_compras
from database import mcp_imagenes
from database import mcp_importaciones
from database import mcp_mesas
from database import mcp_recetas
from database import mcp_ventas
from database.mcp_claves import contar_correccion, contar_escritura
from muse.auth import (
    AutenticacionAPIKey,
    clave_de_request,
    roles_de_request,
    tenant_de_request,
    ver_costos_de_request,
)
from muse.roles import (
    ROLES,
    herramienta_en_roles,
    instrucciones_para,
    nombres_de_rol,
    tools_de_roles,
)


class ServidorMuse(MCPServer):
    """MCPServer que filtra tools/list según los ROLES de la clave (081): el
    dueño activa toggles por clave (publicador, analista, disenador,
    inventario) y el agente solo conoce la UNIÓN de las tools de esos roles —
    modelo 'toolsets' como el servidor MCP oficial de GitHub. Menos tools
    visibles = mejor selección y menos alucinación. Roles vacíos (claves
    pre-081) = todas las tools.

    Además REFRESCA la descripción de estilos_foto en cada tools/list con los
    COMANDOS de foto vigentes del tenant (database/mcp_estilos): el dueño
    puede cambiar el comando o añadir otros, y el agente lo ve en el próximo
    tools/list sin re-desplegar nada."""

    async def list_tools(self) -> list[Tool]:
        roles = roles_de_request()
        tools = await super().list_tools()
        visibles = []
        for t in tools:
            if not herramienta_en_roles(t.name, roles):
                continue
            if t.name == "estilos_foto":
                # Copia con los comandos vigentes (nunca se muta el original:
                # otros requests de otros tenants leen el mismo objeto).
                try:
                    comandos = mcp_estilos.comandos_resumen(tenant_de_request())
                except Exception:
                    comandos = mcp_estilos.DEFAULT_ESTUDIO["comando"]
                t = t.model_copy(update={"description": _descripcion_estilos_foto(comandos)})
            visibles.append(t)
        return visibles


def _descripcion_estilos_foto(comandos: str) -> str:
    return (
        "Devuelve los COMANDOS DE FOTO del negocio con su prompt exacto. "
        f"Vigentes: {comandos}. Cuando el dueño escriba uno —o pida quitar el "
        "fondo, retocar o poner en fondo de estudio—: elige el preset, copia su "
        "prompt TAL CUAL y aplícalo a la imagen (sin cambiar el producto); "
        "luego adjunta con adjuntar_imagen (su encaje 'marco' ya respeta la "
        "proporción del catálogo). Nunca inventes un prompt."
    )


servidor = ServidorMuse(
    "Nezzura Inventario",
    instructions=(
        "Conector del gestor de inventario de este negocio. Las herramientas "
        "que ves son EXACTAMENTE las de tu rol: úsalas todas con confianza y "
        "no asumas que existen otras (si algo no está en tu lista, dilo y "
        "pediráselo al dueño). El catálogo son productos activos con precio "
        "de venta al público, descripción, tamaño, stock y fotos: físicos y "
        "COMPUESTOS (ej. los platillos de un restaurante). Un compuesto no "
        "tiene stock propio: se agota por los ingredientes de su receta y su "
        "disponibilidad se lee con ver_receta. Las herramientas de recetas "
        "(ver_receta, proponer_receta, confirmar_receta) solo existen si tu "
        "rol las incluye. Si tu rol incluye fotos y el dueño escribe un "
        "comando de foto (empieza con '/', ej. /img) o pide quitar el fondo, "
        "retocar la foto o ponerla en fondo de estudio: llama estilos_foto, "
        "usa el prompt del preset tal cual y adjunta el resultado con "
        "adjuntar_imagen. Algunas "
        "claves tienen el permiso 'ver costos': si una respuesta incluye "
        "campos de costo o margen, son datos internos del dueño — NUNCA los "
        "menciones en publicaciones, frente a compradores ni en el catálogo "
        "público; datos_para_publicar nunca los incluye. Para VER el detalle "
        "de un producto FÍSICO o PUBLICARLO, la única vía es "
        "datos_para_publicar con el id que te dio la búsqueda o el listado: "
        "incluye ficha completa y fotos en una llamada (los compuestos no se "
        "publican). Nunca inventes precios, stock ni cifras: todo sale de las "
        "herramientas."
    ),
)

# Anotación MCP estándar: tools 100% de lectura (las guías de conectores de
# Meta clasifican los tools en Read / Write / Sensitive write).
SOLO_LECTURA = ToolAnnotations(readOnlyHint=True)

# confirmar_producto modifica el inventario: la flag le indica al cliente
# (Muse) que pida aprobación humana ANTES de cada llamada — la red anti-bucle
# de los roles con escritura. proponer_producto NO es destructive: solo
# guarda un borrador.
CONFIRMACION = ToolAnnotations(destructiveHint=True)


def _tool(annotations: ToolAnnotations):
    """Registra un tool normalizando su docstring con `inspect.cleandoc`.

    El SDK toma la docstring CRUDA, así que la indentación de 4 espacios del
    código viaja al agente en cada línea (~20% más caracteres y texto con
    sangría rara). Normalizar aquí deja el fuente legible sin inflar lo que
    lee el modelo: las descripciones se escriben con su indentación natural y
    el agente recibe párrafos limpios. También centraliza el registro: aquí se
    podría validar el límite de 1024 caracteres por tool si algún día hace
    falta.
    """
    def registrar(fn):
        return servidor.tool(
            annotations=annotations,
            description=inspect.cleandoc(fn.__doc__ or ""),
        )(fn)
    return registrar


def _requiere_permiso(tool: str) -> dict | None:
    """Verificación interna por tool (defensa en profundidad): si el filtro
    de tools/list fallara o el agente llama una tool que no le corresponde,
    esta guarda responde error en vez de ejecutar."""
    if not herramienta_en_roles(tool, roles_de_request()):
        return {
            "error": (
                f"Tu clave no tiene el rol para '{tool}' (lo dan: "
                f"{nombres_de_rol(tool)}). Pídele al dueño activar ese rol "
                "en Ajustes → Negocio → Conectar mi IA."
            )
        }
    return None


def _reclamar_confirmacion(borrador_id: str, reproponer: str):
    """Reclama el borrador de forma atómica. Si ya se confirmó antes, devuelve
    el recibo guardado (mismo resultado, sin duplicar)."""
    tenant = tenant_de_request()
    clave = clave_de_request()
    token = (borrador_id or "").strip()
    try:
        reclamo = mcp_borradores.reclamar_borrador(tenant, clave, token)
    except Exception as e:
        return None, {"error": f"No se pudo recuperar el borrador: {e}"}
    estado = reclamo.get("estado")
    if estado == "recibo":
        resultado = dict(reclamo.get("resultado") or {})
        resultado["recibo"] = True
        return None, resultado
    if estado == "en_curso":
        return None, {
            "error": "Este borrador se está confirmando ahora mismo: reintenta en unos segundos.",
            "codigo": "CONFIRMACION_EN_CURSO",
        }
    if estado == "expirado":
        return None, {
            "error": f"El borrador expiró (15 min). Vuelve a proponer con {reproponer}."
        }
    if estado != "nuevo":
        return None, {
            "error": (
                "El borrador no existe, ya expiró o pertenece a otra clave/negocio. "
                f"Vuelve a proponer con {reproponer}."
            )
        }
    return (tenant, clave, token, reclamo.get("datos") or {}), None


def _finalizar_confirmacion(tenant: str, clave: int, token: str, resultado: dict) -> dict:
    """Guarda el recibo si la acción se aplicó (o quedó parcial); si fue un
    error sin efecto, libera el borrador para permitir corregir y reintentar."""
    if isinstance(resultado, dict) and resultado.get("error") and not resultado.get("ok"):
        mcp_borradores.liberar_borrador(tenant, clave, token)
    else:
        mcp_borradores.guardar_recibo(tenant, clave, token, resultado)
    return resultado


def _sin_cuota(mensaje: str, codigo: str) -> dict:
    return {"error": mensaje, "codigo": codigo}


def _confirmar_con_borrador(borrador_id: str, reproponer: str, cuota: str, funcion) -> dict:
    """Wrapper común de confirmaciones P1 (comanda, cobro de mesa, cierre de
    turno/conteo, terminal, catálogo): reclamo atómico + recibos + cuota."""
    ctx, error = _reclamar_confirmacion(borrador_id, reproponer)
    if error:
        return error
    tenant, clave, token, datos = ctx
    if cuota == "correccion":
        if not contar_correccion(clave):
            mcp_borradores.liberar_borrador(tenant, clave, token)
            return _sin_cuota(
                "Límite diario de correcciones alcanzado para esta clave. "
                "El dueño puede ajustar los límites en Ajustes → Negocio → Conectar mi IA.",
                "CUOTA_CORRECCIONES")
    else:
        if not contar_escritura(clave):
            mcp_borradores.liberar_borrador(tenant, clave, token)
            return _sin_cuota(
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustar los límites en Ajustes → Negocio → Conectar mi IA.",
                "CUOTA_ESCRITURAS")
    try:
        resultado = funcion(tenant, clave, datos)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo aplicar la operación: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


def _cuota_directa(clave: int, cuota: str) -> dict | None:
    if cuota == "correccion":
        if not contar_correccion(clave):
            return _sin_cuota(
                "Límite diario de correcciones alcanzado para esta clave. "
                "El dueño puede ajustar los límites en Ajustes → Negocio → Conectar mi IA.",
                "CUOTA_CORRECCIONES")
    else:
        if not contar_escritura(clave):
            return _sin_cuota(
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustar los límites en Ajustes → Negocio → Conectar mi IA.",
                "CUOTA_ESCRITURAS")
    return None


@_tool(SOLO_LECTURA)
def buscar_productos(consulta: str, solo_con_stock: bool = False, limite: int = 15) -> dict:
    """Busca productos del inventario ('consulta': nombre, descripción,
    categoría o código) — físicos y compuestos (platillos). Tolerante a
    mayúsculas, acentos y espacios; cada palabra se busca en nombre,
    descripción, categoría y códigos ("Sanrio" trae toda esa categoría).
    Devuelve id, nombre, tipo ('stock'/'compuesto'), precio de venta, stock,
    categoría y foto.

    Si un físico tiene variaciones (tallas/tamaños), trae tiene_variaciones,
    'variaciones' [{nombre, precio, stock, tamano_cm}] y precio_desde/hasta:
    ahí están el precio y el stock REALES de cada presentación. Si el dueño no
    dijo cuál, pregúntale antes de cotizar o vender.

    Un compuesto trae stock null y disponibilidad_estimada (unidades que
    alcanzan con su receta). Con permiso 'ver costos' incluye costo_unitario y
    margen (internos: nunca los muestres a compradores).

    Úsalo para obtener el id antes de ver detalle, receta, fotos o vender.
    'solo_con_stock' excluye compuestos (no tienen lotes propios)."""
    tenant = tenant_de_request()
    try:
        productos = cat.buscar_productos(
            tenant, consulta, solo_con_stock, limite, con_costos=ver_costos_de_request()
        )
        return {"productos": productos, "total": len(productos)}
    except Exception as e:
        return {"error": f"No se pudo buscar: {e}"}


@_tool(SOLO_LECTURA)
def listar_productos(
    categoria: str = "",
    estado_stock: str = "",
    umbral_stock_bajo: int = 3,
    sin_datos: str = "",
    orden: str = "",
    pagina: int = 1,
    limite: int = 20,
) -> dict:
    """Lista el inventario paginado (máx. 50 por página) con filtros
    combinables:
    - categoria: todo lo de una categoría.
    - estado_stock: 'stock_bajo' (qué reponer), 'sin_stock' o 'disponible'.
      Solo aplica a físicos; un compuesto se mide por los ingredientes de su
      receta.
    - sin_datos: 'sin_foto', 'sin_descripcion', 'sin_tamanio' o 'incompletos'.
    - umbral_stock_bajo: corte para 'stock_bajo' (default 3).
    - orden: 'nombre' (default), 'stock_asc' o 'recientes'.

    Incluye físicos y compuestos; cada fila trae tipo y, si es compuesto,
    disponibilidad_estimada. Los físicos con variaciones traen 'variaciones'
    [{nombre, precio, stock}] y precio_desde/hasta (stock_disponible = suma de
    tallas). También tiene_foto / sin_descripcion / sin_tamano para reportar
    qué falta. Itera con 'pagina'. Nunca incluye costos salvo permiso 'ver
    costos'."""
    tenant = tenant_de_request()
    try:
        return cat.listar_productos(
            tenant,
            categoria=categoria or None,
            estado_stock=estado_stock or None,
            umbral_stock_bajo=umbral_stock_bajo,
            sin_datos=sin_datos or None,
            orden=orden or None,
            pagina=pagina,
            limite=limite,
            con_costos=ver_costos_de_request(),
        )
    except Exception as e:
        return {"error": f"No se pudo listar el inventario: {e}"}


@_tool(SOLO_LECTURA)
def stock_actual(producto_id: int | None = None, consulta: str | None = None) -> dict:
    """Stock disponible actual de uno o varios productos: por producto_id o
    por consulta de nombre/descripción/categoría (tolerante a acentos y
    mayúsculas). Úsalo cuando pregunten cuántas unidades quedan. Si el producto
    tiene variaciones, devuelve el stock de CADA talla: responde por tamaño, no
    solo el total. En un compuesto no hay stock propio: stock_disponible null y
    disponibilidad_estimada (unidades que alcanzan con sus ingredientes)."""
    tenant = tenant_de_request()
    try:
        if producto_id is None and not (consulta or "").strip():
            return {"error": "Indica un producto_id o una consulta de búsqueda."}
        filas = cat.stock_actual(tenant, producto_id=producto_id, consulta=consulta)
    except Exception as e:
        return {"error": f"No se pudo consultar el stock: {e}"}
    if not filas:
        return {"error": "No se encontró ningún producto activo con ese criterio."}
    return {"productos": filas}


@_tool(SOLO_LECTURA)
def ver_receta(producto: str | int) -> dict:
    """Receta de un producto COMPUESTO (platillo): materiales con cantidad por
    unidad, la variación de cada fila (null = receta base) y
    disponibilidad_estimada (unidades vendibles con el stock actual). Acepta
    nombre o id. Usa el 'receta_id' de cada material para cambiarlo o quitarlo
    con proponer_receta. Si el producto no es compuesto, te lo dice: su stock
    va por lotes."""
    permiso = _requiere_permiso("ver_receta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_recetas.ver_receta(tenant, producto)
    except Exception as e:
        print(f"[MCP] ver_receta fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo leer la receta: {e}"}


@_tool(SOLO_LECTURA)
def listar_categorias() -> dict:
    """Lista las categorías de productos del negocio (físicos y compuestos).
    Útil para explorar el inventario antes de buscar."""
    tenant = tenant_de_request()
    try:
        return {"categorias": cat.listar_categorias(tenant)}
    except Exception as e:
        return {"error": f"No se pudieron listar las categorías: {e}"}


@_tool(SOLO_LECTURA)
def datos_para_publicar(producto_id: int) -> dict:
    """Paquete completo para PUBLICAR o ver la ficha ampliada de un producto
    FÍSICO (producto_id): en una llamada trae nombre, descripción, precio,
    stock, tamaño, categoría, variaciones y fotos con URLs e ids
    (fotos.galeria[].id es el que usan las tools de fotos). Nunca incluye
    costos; para el costo, con permiso 'ver costos', usa buscar_productos o
    listar_productos. Los COMPUESTOS no se publican en el catálogo (su receta
    es interna)."""
    tenant = tenant_de_request()
    try:
        paquete = cat.datos_para_publicar(tenant, producto_id)
    except Exception as e:
        return {"error": f"No se pudo armar el paquete de publicación: {e}"}
    if paquete is None:
        return {"error": (
            f"No existe un producto FÍSICO activo con id {producto_id}. Si es "
            "un producto compuesto, no se publica en Marketplace (su receta "
            "es interna): usa ver_receta para verlo."
        )}
    if not paquete["fotos"]["total"]:
        return {
            "error": (
                f"El producto {producto_id} no tiene fotos cargadas. "
                "Pídele al dueño que le tome una foto antes de publicarlo."
            )
        }
    return paquete


# ── Nivel 2: análisis del negocio con datos reales ───────────────────────────
# Los números salen del MISMO motor que el Análisis Inteligente del gestor
# (database/analitica.py + analisis/reglas.py): el agente no calcula nada,
# solo narra. Agregados sí; costos por producto/venta solo con el permiso
# 'ver costos' de la clave (068).

@_tool(SOLO_LECTURA)
def ventas_recientes(
    periodo: str = "30dias", pagina: int = 1, limite: int = 20,
    texto: str = "", desde: str = "", hasta: str = "",
    monto_min: float | None = None, monto_max: float | None = None,
    incluir_anuladas: bool = False, mesa: str = "",
) -> dict:
    """Lista y BUSCA las VENTAS una por una, la más nueva primero, en la
    ventana pedida ('mes', '30dias' default, '90dias' o 'todo'). Cada venta:
    id, ticket, fecha, producto, cantidad, precio unitario y total; si nació
    de una mesa incluye mesa/mesa_id. Filtros opcionales: texto (producto,
    descripción, categoría o ticket), desde/hasta ('YYYY-MM-DD', día del
    negocio inclusivo), monto_min/monto_max sobre el total y mesa (nombre de
    la mesa). Con incluir_anuladas=true también devuelve los renglones
    anulados con su estado. Paginado (máx. 50). Requiere rol Analista; con
    permiso 'ver costos' añade costo_unitario y ganancia (internos)."""
    permiso = _requiere_permiso("ventas_recientes")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_ventas.ventas_recientes(
            tenant, periodo, pagina, limite, con_costos=ver_costos_de_request(),
            texto=texto, desde=desde, hasta=hasta, monto_min=monto_min,
            monto_max=monto_max, incluir_anuladas=bool(incluir_anuladas),
            mesa=mesa,
        )
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        print(f"[MCP] ventas_recientes fallo: {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}


@_tool(SOLO_LECTURA)
def top_vendidos(periodo: str = "30dias", limite: int = 10) -> dict:
    """Ranking de productos MÁS VENDIDOS del periodo ('mes', '30dias' default,
    '90dias', 'todo') por ingresos, con unidades y stock ACTUAL ('agotado',
    'por_agotarse'). Cada fila es producto + variación: una talla chica y una
    grande salen separadas, con el stock de su talla ('variacion' null = sin
    tallas). Úsalo para decir qué repetir o reponer. Requiere rol Analista y
    Con permiso 'ver costos' añade costo_unitario y margen
    (internos)."""
    permiso = _requiere_permiso("top_vendidos")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_ventas.top_vendidos(
            tenant, periodo, limite, con_costos=ver_costos_de_request()
        )
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        print(f"[MCP] top_vendidos fallo: {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}


@_tool(SOLO_LECTURA)
def resumen_negocio(periodo: str = "mes") -> dict:
    """KPIs con datos REALES del gestor: ingresos, ganancia bruta, margen,
    gastos, utilidad neta, ticket promedio, mejor día/mes, proyección del mes y
    valor del inventario. Nunca costos por producto. Periodo: 'mes' (contable
    actual, default), '30dias', '90dias' o 'todo'. 'rango_analizado' son los
    días CON ventas dentro de la ventana; 'rango_solicitado' es la ventana
    completa. Sin ventas las métricas van en 0: dilo como "no hay registros del
    periodo". Requiere rol Analista."""
    permiso = _requiere_permiso("resumen_negocio")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_analisis.resumen_negocio(tenant, periodo)
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        print(f"[MCP] resumen_negocio fallo: {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}


@_tool(SOLO_LECTURA)
def hallazgos_inteligentes(tipo: str = "todos", periodo: str = "mes") -> dict:
    """Puntos ciegos detectados por el motor de análisis del gestor, con
    severidad (rojo/amarillo/verde), detalle y recomendación: quiebres de best
    sellers, dinero dormido en inventario, tendencias a la baja, márgenes
    bajos, gastos sin confirmar, días de concentración de ventas. Son
    cálculos, no opiniones. 'tipo': 'todos', 'dinero' (márgenes y gastos),
    'stock' o 'ventas'. 'periodo' igual que resumen_negocio ('mes' default).
    Úsalo para dar consejos concretos. Requiere rol Analista."""
    permiso = _requiere_permiso("hallazgos_inteligentes")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_analisis.hallazgos_inteligentes(tenant, periodo, tipo)
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        print(f"[MCP] hallazgos_inteligentes fallo: {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}


# ── Nivel 3: escritura básica (borrador → confirmar) ─────────────────────────
# Patrón de escritura segura: proponer valida y guarda un borrador con token
# (NADA toca el inventario); confirmar crea el producto DESDE LO GUARDADO en
# el borrador — el agente no puede alterar los datos entre mensajes — y
# devuelve al agente un error si los datos son inválidos en vez de crear algo
# a medias. El alta queda en el Historial con origen 'agente_ia'.

@_tool(SOLO_LECTURA)
def proponer_producto(
    nombre: str,
    precio_venta: float,
    costo: float = 0.0,
    stock: float = 0.0,
    descripcion: str = "",
    categoria: list[str] | None = None,
    variaciones: list[dict] | None = None,
    recetas: list[dict] | None = None,
    tipo: str = "stock",
    imagen: str = "",
    codigo_interno: str = "",
    codigo_barras: str = "",
    tamano_cm: float | None = None,
    ubicacion: str = "",
    sufijo_precio: str = "",
    fraccionable: bool = False,
) -> dict:
    """PRIMER paso para crear un producto (rol Inventario): valida y guarda un
    borrador; NO crea nada. Devuelve borrador_id, que debe confirmarse con
    confirmar_producto. Si algo falta o es inválido, devuelve el error exacto.

    - tipo 'stock' (default): físico por lotes. Si mandas variaciones [{nombre,
      precio, stock_inicial, costo}], el stock va en cada variación, no en
      'stock'.
    - tipo 'compuesto': platillo o producto con receta (restaurante, velas,
      panadería). Exige precio_venta > 0; su stock no se cuenta (sale de los
      ingredientes) y se vende por unidades enteras. 'recetas' es [{material,
      cantidad}] con productos FÍSICOS existentes: no se anidan platillos.
      Puedes crearlo sin receta, pero avisa que no se podrá vender hasta usar
      proponer_receta.

    'costo' es interno: no lo cites al público. Extras: codigos, ubicacion,
    tamano_cm, sufijo_precio ('/kg') y fraccionable (stock, por peso). 'imagen'
    solo acepta URL http(s); si tienes archivo/base64, crea primero y luego usa
    adjuntar_imagen."""
    permiso = _requiere_permiso("proponer_producto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_escritura.proponer(tenant, clave_de_request(), {
            "nombre": nombre,
            "precio_venta": precio_venta,
            "costo": costo,
            "stock": stock,
            "descripcion": descripcion,
            "categoria": categoria,
            "variaciones": variaciones,
            "recetas": recetas,
            "tipo_producto": tipo,
            "imagen": imagen,
            "codigo_interno": codigo_interno,
            "codigo_barras": codigo_barras,
            "tamano_cm": tamano_cm,
            "ubicacion": ubicacion,
            "sufijo_precio": sufijo_precio,
            "fraccionable": fraccionable,
        })
    except Exception as e:
        return {"error": f"No se pudo proponer el producto: {e}"}


@_tool(CONFIRMACION)
def confirmar_producto(borrador_id: str) -> dict:
    """SEGUNDO y último paso para crear un producto (rol Inventario): crea
    desde el borrador ya revisado y devuelve id + estado final. Usa SIEMPRE el
    borrador_id de proponer_producto; no reenvíes datos. Reintentar con el
    mismo borrador_id devuelve el MISMO resultado (recibo 24 h). El borrador
    expira a los 15 minutos. Queda en el Historial como creado por el agente IA."""
    permiso = _requiere_permiso("confirmar_producto")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "proponer_producto")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_escritura(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de escrituras alcanzado para esta clave. "
            "El dueño puede ajustarlo o revocarla.", "CUOTA_ESCRITURAS")
    try:
        resultado = mcp_escritura.confirmar(tenant, datos, clave_id=clave)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo crear el producto: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


# ── Rol Cajero: registrar ventas por chat (borrador → confirmar) ──────────────
# El humano es el guardián: proponer_venta resuelve cada producto contra la BD,
# arma el desglose REAL (nombres/precios del inventario) y lo devuelve para que
# el dueño lo apruebe en el chat; confirmar_venta registra con el MISMO motor
# del POS (cobrar_carrito: PEPS, pago, orden con n_ticket). El borrador solo
# guarda productos resueltos por el backend — un producto inventado es
# estructuralmente imposible de registrar. La venta queda en el Historial como
# hecha por el agente IA (origen 'agente_ia'), sin costos en la respuesta.

@_tool(SOLO_LECTURA)
def proponer_venta(
    items: list[dict],
    pago: dict | None = None,
    fecha: str | None = None,
    nota: str = "",
) -> dict:
    """PRIMER paso para registrar una venta (rol Cajero): arma y valida el
    carrito y devuelve el desglose real; NO registra. Úsalo al vender o con un
    ticket.

    items: por renglón, producto_id + cantidad (>0) o 'producto' (nombre
    EXACTO). Opcional: precio_real (si falta, el de la BD; nunca lo calcules);
    variacion es OBLIGATORIA si tiene_variaciones=true. Venta libre:
    venta_libre=true + descripcion + precio_real (>0) + motivo; opcional
    costo_unitario (lo que te costó: queda en el renglón y calcula la ganancia
    real; con permiso ver_costos se muestra en el desglose).

    pago: {metodo: efectivo (monto_recibido), tarjeta_debito|tarjeta_credito|
    mixto (pagos: [{metodo, monto, terminal_id?, referencia?}])}; con
    terminal_id (de listar_terminales) se calcula la comisión bancaria igual
    que el POS. vacío = sin método. fecha 'YYYY-MM-DD' para otro día (no
    futura), nota libre.

    Propón, no interrogues: interpreta con señales (precio del ticket = precio
    del inventario), márcalo y cierra con UNA pregunta: "¿lo registro así o
    corrijo?". Nombre inexistente: propón el más cercano o venta libre.
    Vender de más deja stock negativo. Ticket ilegible: solo lo seguro, di qué
    falta, no inventes.

    Devuelve borrador_id: si aprueba, llama confirmar_venta con él; si no,
    repropón."""
    permiso = _requiere_permiso("proponer_venta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_cobro.proponer_venta(
            tenant, clave_de_request(), items or [], pago, fecha, nota,
            con_costos=ver_costos_de_request(),
        )
    except Exception as e:
        print(f"[MCP] proponer_venta fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo proponer la venta: {e}"}


@_tool(CONFIRMACION)
def confirmar_venta(borrador_id: str) -> dict:
    """SEGUNDO y último paso para registrar una venta (rol Cajero): cobra desde
    el borrador aprobado — descuenta stock (PEPS), genera ticket y pago, igual
    que el POS — y devuelve orden_id, n_ticket y estado final. Usa SIEMPRE el
    borrador_id de proponer_venta; no reenvíes items. Reintentar con el mismo
    borrador_id devuelve la MISMA venta (recibo 24 h). Llámalo SOLO cuando el
    dueño aprobó el desglose: cada confirmación nueva registra una venta real.
    El borrador expira a los 15 minutos. Queda en el Historial con la fecha del
    ticket."""
    permiso = _requiere_permiso("confirmar_venta")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "proponer_venta")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_escritura(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de escrituras alcanzado para esta clave. "
            "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA.",
            "CUOTA_ESCRITURAS")
    try:
        resultado = mcp_cobro.confirmar_venta(tenant, datos, clave_id=clave)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo registrar la venta: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


# ── Rol Cajero: registrar GASTOS por chat (borrador → confirmar) ─────────────
# El que opera la caja registra lo que sale: monto, categoría, descripción y
# fecha con el MISMO motor del gestor (insertar_gasto). El dueño aprueba el
# desglose antes; el gasto queda en el Historial como hecho por el agente IA.

@_tool(SOLO_LECTURA)
def proponer_gasto(
    monto: float, categoria: str, descripcion: str,
    fecha: str | None = None, nota: str = "",
) -> dict:
    """PRIMER paso para registrar un gasto (rol Cajero): valida y guarda un
    borrador; NO registra nada.
    - monto (>0). categoria: la del gestor ('Renta', 'Empaque', 'Insumos'...);
      si no existe se usa como nueva (te avisa). descripcion (1-200 caracteres).
      fecha 'YYYY-MM-DD' si fue otro día (nunca futura); sin fecha queda hoy.
      nota libre.
    Devuelve el desglose y las categorías: muéstralo y haz UNA pregunta ("¿lo
    registro así o corrijo?"). Si aprueba, llama confirmar_gasto con el
    borrador_id; si no, vuelve a proponer."""
    permiso = _requiere_permiso("proponer_gasto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_gastos.proponer_gasto(
            tenant, clave_de_request(), monto, categoria, descripcion, fecha, nota
        )
    except Exception as e:
        print(f"[MCP] proponer_gasto fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo proponer el gasto: {e}"}


@_tool(CONFIRMACION)
def confirmar_gasto(borrador_id: str) -> dict:
    """SEGUNDO y último paso para registrar un gasto (rol Cajero): lo registra
    desde el borrador aprobado, lo deja como 'pagado' y devuelve gasto_id +
    estado final. Usa SIEMPRE el borrador_id de proponer_gasto; no reenvíes
    datos. Reintentar con el mismo borrador_id devuelve el MISMO gasto (recibo
    24 h). Llámalo SOLO cuando el dueño aprobó el desglose. El borrador expira
    a los 15 minutos. Queda en el Historial como registrado por el agente IA."""
    permiso = _requiere_permiso("confirmar_gasto")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "proponer_gasto")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_escritura(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de escrituras alcanzado para esta clave. "
            "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA.",
            "CUOTA_ESCRITURAS")
    try:
        resultado = mcp_gastos.confirmar_gasto(tenant, datos, clave_id=clave)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo registrar el gasto: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


# ── Rol Compras: ENTRADAS de inventario (restock) por chat ───────────────────
# Agrega stock vía lotes con el MISMO motor del gestor (agregar_lote: fusiona
# con el lote existente si coincide costo+precio, o crea lote nuevo, y registra
# el ledger de movimientos). El borrador solo lleva productos resueltos por el
# backend y el COSTO real de la compra (el inventario valorado lo exige): el
# dueño aprueba el desglose antes de que toque sus números.

@_tool(SOLO_LECTURA)
def proponer_entrada(
    producto_id: int | None = None,
    producto: str | None = None,
    cantidad: float = 0,
    costo: float | None = None,
    precio_venta: float | None = None,
    variacion: str | None = None,
    etiqueta: str | None = None,
    nota: str = "",
) -> dict:
    """PRIMER paso para AGREGAR STOCK a un producto existente (restock, rol
    Compras): valida y guarda un borrador; NO toca el inventario.
    - producto_id (de buscar_productos) o producto (nombre EXACTO). DEBE
      existir: si es nuevo, pídele al dueño que lo cree (rol Inventario).
    - cantidad (>0). costo: costo unitario de COMPRA (>0) y real, porque
      alimenta el inventario valorado; si no lo sabes, pregúntale al dueño.
    - precio_venta: opcional (default el del último lote). variacion:
      OBLIGATORIA si tiene tallas ('Grande'). etiqueta ('Caja de 12') y nota:
      opcionales.
    Devuelve el desglose (stock resultante, costo, precio, si fusiona o crea
    lote): muéstralo y haz UNA pregunta ("¿aplico la entrada?"). Si aprueba,
    llama confirmar_entrada con el borrador_id; si no, vuelve a proponer."""
    permiso = _requiere_permiso("proponer_entrada")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_compras.proponer_entrada(
            tenant, clave_de_request(), producto_id, producto, cantidad,
            costo, precio_venta, variacion, etiqueta,
            con_costos=ver_costos_de_request(), nota=nota,
        )
    except Exception as e:
        print(f"[MCP] proponer_entrada fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo proponer la entrada: {e}"}


@_tool(CONFIRMACION)
def confirmar_entrada(borrador_id: str) -> dict:
    """SEGUNDO y último paso para restockear (rol Compras): aplica la entrada con
    el mismo motor del gestor — suma al lote existente o crea uno nuevo con el
    costo aprobado — y devuelve entrada_id, id_lote y estado final. Usa SIEMPRE
    el borrador_id de proponer_entrada; no reenvíes datos. Reintentar con el
    mismo borrador_id devuelve la MISMA entrada (recibo 24 h). Llámalo SOLO
    cuando el dueño aprobó el desglose: cada confirmación nueva mueve su
    inventario valorado. El borrador expira a los 15 minutos."""
    permiso = _requiere_permiso("confirmar_entrada")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "proponer_entrada")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_escritura(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de escrituras alcanzado para esta clave. "
            "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA.",
            "CUOTA_ESCRITURAS")
    try:
        resultado = mcp_compras.confirmar_entrada(tenant, datos, clave_id=clave)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo aplicar la entrada: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


# ── Rol Inventario: BANDEJA DE IMPORTACIÓN de listas grandes ──────────────────
# El agente no lleva la lista en el contexto (alucina/pierde tramos): la
# guarda en la bandeja del tenant y solo maneja el importacion_id. Abrir y
# agregar NO tocan el inventario; confirmar aplica SOLO lo guardado.

@_tool(SOLO_LECTURA)
def abrir_importacion(nota: str = "") -> dict:
    """Abre (o reutiliza) una BANDEJA DE IMPORTACIÓN del inventario (rol
    Inventario): el lugar sólido donde guardar la lista que te pasan (Excel,
    varios tramos, dictado uno por uno). NO toca el inventario. Devuelve
    importacion_id. Vive 48 h y es del NEGOCIO: otra persona con el mismo rol
    puede seguir agregando renglones. Úsala cuando el dueño entregue una lista
    grande o diga 'vamos a cargar el inventario'. Si ya hay una abierta, la
    reutiliza."""
    permiso = _requiere_permiso("abrir_importacion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_importaciones.abrir_importacion(tenant, clave_de_request(), nota)
    except Exception as e:
        print(f"[MCP] abrir_importacion fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo abrir la importación: {e}"}


@_tool(SOLO_LECTURA)
def agregar_renglones(importacion_id: str, renglones: list[dict]) -> dict:
    """Agrega o actualiza renglones en la bandeja (rol Inventario). Envía
    tandas de 1 a 50 (no la lista entera si es grande). Cada renglón:
    {nombre, accion, tipo, cantidad, costo, precio_venta, categoria,
    descripcion, unidad, variacion, etiqueta, recetas}.

    - accion 'crear' = producto nuevo; 'restock' = suma stock a uno existente;
      'contar' = fija lo contado físicamente; 'auto' (default) = si no existe
      lo crea y si existe queda en DUDA para que preguntes si es conteo o
      restock.
    - tipo 'stock' (insumo) o 'compuesto' (platillo; recetas [{material,
      cantidad}]).
    - cantidad: stock inicial (crear), cuánto llegó (restock) o lo contado
      (contar). costo: costo unitario real (obligatorio en restock).

    Es idempotente por nombre: repetir una tanda actualiza el renglón, no lo
    duplica. Devuelve estado por fila: listo, duda (pregunta al dueño) o error
    (corrige SOLO esa fila). Nada se aplica hasta confirmar_importacion."""
    permiso = _requiere_permiso("agregar_renglones")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_importaciones.agregar_renglones(
            tenant, clave_de_request(), importacion_id, renglones or [],
            con_costos=ver_costos_de_request(),
        )
    except Exception as e:
        print(f"[MCP] agregar_renglones fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudieron agregar los renglones: {e}"}


@_tool(SOLO_LECTURA)
def ver_importacion(importacion_id: str) -> dict:
    """Muestra el ACUMULADO de la bandeja (rol Inventario): cuántos renglones
    están listos, en duda o con error, el stock actual y qué pasará al
    confirmar (crear, restock +X o conteo con su diferencia). Úsala antes de
    confirmar y para retomar una importación después de un corte. Revalida
    contra el stock vivo, así que muestra lo que se aplicará AHORA. Si hay
    dudas, pregúntale al dueño y reenvía solo esas filas con
    agregar_renglones."""
    permiso = _requiere_permiso("ver_importacion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_importaciones.ver_importacion(
            tenant, importacion_id, con_costos=ver_costos_de_request()
        )
    except Exception as e:
        print(f"[MCP] ver_importacion fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo ver la importación: {e}"}


@_tool(CONFIRMACION)
def confirmar_importacion(importacion_id: str, estricto: bool = True) -> dict:
    """Aplica la importación (rol Inventario) DESDE LO GUARDADO en la bandeja:
    no reenvíes la lista. Crea productos nuevos, suma restocks con lotes
    (PEPS) y, si hay conteos, abre un conteo REAL parcial visible en el
    historial del gestor y lo cierra con sus resoluciones (merma / entrada /
    ajuste).

    - estricto=true (default): si queda alguna fila en duda o error, NO aplica
      nada y devuelve los pendientes.
    - estricto=false: aplica solo las filas resueltas y reporta las omitidas.

    Los renglones ya aplicados no se repiten: reintentar solo continúa. Llámala
    SOLO cuando el dueño apruebe el preview de ver_importacion. Consume una
    escritura de la cuota diaria por importación aplicada."""
    permiso = _requiere_permiso("confirmar_importacion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_importaciones.confirmar_importacion(
            tenant, clave_de_request(), importacion_id,
            estricto=bool(estricto), con_costos=ver_costos_de_request(),
        )
    except Exception as e:
        print(f"[MCP] confirmar_importacion fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo confirmar la importación: {e}"}


@_tool(SOLO_LECTURA)
def descartar_importacion(importacion_id: str) -> dict:
    """Descarta la bandeja (rol Inventario) SIN tocar el inventario. Úsala si
    el dueño cancela la carga o si la lista estaba mal. Una importación ya
    confirmada no se puede descartar."""
    permiso = _requiere_permiso("descartar_importacion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_importaciones.descartar_importacion(tenant, importacion_id)
    except Exception as e:
        print(f"[MCP] descartar_importacion fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo descartar la importación: {e}"}


# ── Nivel 3: EDICIONES (mismo patrón borrador → confirmar) ───────────────────
# proponer_edicion lee los valores VIEJOS de la base y guarda el diff
# antes→después en el borrador; confirmar_edicion aplica SOLO lo guardado y
# cada edición queda en el Historial como hecha por el agente IA (068).

@_tool(SOLO_LECTURA)
def proponer_edicion(
    tipo: str, entidad_id: int, cambios: dict
) -> dict:
    """PRIMER paso para EDITAR (rol Inventario): valida 'cambios' y guarda un
    borrador con el diff; NO edita nada.
    - tipo 'producto' (entidad_id): descripcion, nombre, precio_venta, estado
      ('Activo'/'Inactivo'), visible_en_catalogo, tamano_cm, codigo_interno,
      codigo_barras, ubicacion, categoria (máx. 5), variaciones y
      variaciones_nuevas. 'costo' solo con permiso 'ver costos'. En un COMPUESTO
      'costo' sale de la receta y la foto va por adjuntar_imagen.
    - VARIACIONES: si tiene tallas, NO envíes 'precio_venta' (cambia el de todos
      los lotes); edita con 'variaciones': [{nombre, precio}] (renombrar:
      nuevo_nombre) y crea con 'variaciones_nuevas': [{nombre, precio,
      stock_inicial, costo}] (crea su lote). Borrar una variación todavía no
      está disponible por chat: destruye sus lotes de stock.
    - tipo 'venta' (id): fecha ('2026-11-12 15:30'), cantidad (>0), precio_real,
      costo_unitario (solo con permiso ver_costos; en compuesto se calcula de la
      receta) y producto_id/'producto' + 'variacion' para corregir el producto
      del renglón: el producto nuevo se resuelve contra la BD, el diff muestra
      el stock afectado y al confirmar se restaura el stock/consumo viejo y se
      descuenta el nuevo bajo la misma orden, fecha, pago y ticket.
    - tipo 'gasto' (id): monto, categoria, descripcion.
    Devuelve el borrador_id para confirmar_edicion; un campo inválido da
    error."""
    permiso = _requiere_permiso("proponer_edicion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_escritura.proponer_edicion(
            tenant, clave_de_request(), tipo, entidad_id, cambios or {},
            con_costos=ver_costos_de_request(),
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la edición: {e}"}


@_tool(CONFIRMACION)
def confirmar_edicion(borrador_id: str) -> dict:
    """SEGUNDO y último paso para EDITAR (rol Inventario): aplica los cambios
    que el dueño ya revisó y devuelve id + estado final. Usa SIEMPRE el
    borrador_id de proponer_edicion; no reenvíes cambios. Reintentar con el
    mismo borrador_id devuelve el MISMO resultado (recibo 24 h). El borrador
    expira a los 15 minutos. Consume cuota de CORRECCIONES (bucket separado de
    las escrituras nuevas). Queda en el Historial como edición del agente IA."""
    permiso = _requiere_permiso("confirmar_edicion")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "proponer_edicion")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_correccion(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de correcciones alcanzado para esta clave. "
            "El dueño puede ajustar los límites en Ajustes → Negocio → Conectar mi IA.",
            "CUOTA_CORRECCIONES")
    try:
        resultado = mcp_escritura.confirmar_edicion(tenant, datos, clave_id=clave)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo aplicar la edición: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


# ── Rol Inventario: RECETA de un compuesto (borrador → confirmar) ────────────
# Un compuesto se vende contra sus materiales (BOM). El agente NO reescribe la
# receta entera: envía cambios puntuales (agregar/cambiar/quitar) y proponer
# los valida contra la receta ACTUAL leída del servidor. confirmar aplica SOLO
# lo guardado con el motor de recetas del gestor y deja el cambio en el
# Historial como hecho por el agente IA.

@_tool(SOLO_LECTURA)
def proponer_receta(producto: str | int, cambios: list[dict]) -> dict:
    """PRIMER paso para CAMBIAR los ingredientes de un compuesto (rol
    Inventario): valida contra la receta actual y guarda un borrador; NO
    modifica nada.
    - producto: nombre o id del compuesto.
    - cambios: lista de operaciones:
        {"accion": "agregar", "material": "Queso", "cantidad": 2}  (material o
          material_id; variacion opcional para la receta de una presentación)
        {"accion": "cambiar", "receta_id": 12, "cantidad": 3}
        {"accion": "quitar", "receta_id": 12}
      Los receta_id salen de ver_receta: NUNCA los inventes.
    Devuelve la receta actual, los cambios y un resumen. Muéstralo y, si
    aprueba, llama confirmar_receta con el borrador_id. Material o id inválido:
    te dice qué corregir."""
    permiso = _requiere_permiso("proponer_receta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_recetas.proponer_receta(
            tenant, clave_de_request(), producto, cambios or []
        )
    except Exception as e:
        print(f"[MCP] proponer_receta fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo proponer el cambio de receta: {e}"}


@_tool(CONFIRMACION)
def confirmar_receta(borrador_id: str) -> dict:
    """SEGUNDO y último paso para cambiar los ingredientes de un compuesto (rol
    Inventario): aplica los cambios aprobados y devuelve id + estado final. Usa
    SIEMPRE el borrador_id de proponer_receta; no reenvíes los cambios.
    Reintentar con el mismo borrador_id devuelve el MISMO resultado (recibo
    24 h). El borrador expira a los 15 minutos; el cambio queda en el Historial
    como hecho por el agente IA. La próxima venta descuenta los materiales
    nuevos."""
    permiso = _requiere_permiso("confirmar_receta")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "proponer_receta")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_escritura(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de escrituras alcanzado para esta clave. "
            "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA.",
            "CUOTA_ESCRITURAS")
    try:
        resultado = mcp_recetas.confirmar_receta(tenant, datos, clave_id=clave)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo aplicar el cambio de receta: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


# ── P0 agente-gerente: lectura ligera, gastos completos, anulaciones y auditoría ─

@_tool(SOLO_LECTURA)
def ver_producto(producto_id: int, incluir_fotos: bool = False) -> dict:
    """Ficha LIGERA de un producto por ID (stock o compuesto), sin pagar el peso
    de datos_para_publicar. Devuelve descripción, tipo, estado, precio, tamaño,
    códigos, ubicación, categorías, variaciones, lotes activos, stock,
    disponibilidad del compuesto, costo promedio (solo con permiso 'ver
    costos') y fotos_count. Con incluir_fotos=true añade principal y galería
    con URLs. Úsala para leer de vuelta la ficha exacta después de escribir o
    para revisar códigos/ubicación/lotes."""
    permiso = _requiere_permiso("ver_producto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        ficha = cat.ver_producto(
            tenant, producto_id, con_costos=ver_costos_de_request(),
            incluir_fotos=bool(incluir_fotos),
        )
    except Exception as e:
        return {"error": f"No se pudo leer el producto: {e}"}
    if ficha is None:
        return {"error": f"No existe un producto de stock o compuesto con id {producto_id}."}
    return ficha


@_tool(SOLO_LECTURA)
def listar_gastos(
    desde: str = "", hasta: str = "", categoria: str = "", texto: str = "",
    monto_min: float | None = None, monto_max: float | None = None,
    incluir_descartados: bool = False, incluir_eliminados: bool = False,
    pagina: int = 1, limite: int = 20,
) -> dict:
    """Lista y BUSCA gastos del negocio (rol Cajero o Analista): fecha
    ('YYYY-MM-DD', día contable inclusive), categoría, texto en descripción o
    categoría, rango de monto y paginación. Por defecto excluye descartados
    (anulados) y eliminados; usa incluir_descartados/incluir_eliminados para
    verlos. Devuelve id, fecha, categoría, descripción, monto y estado de cada
    gasto: usa el id con ver_gasto, proponer_edicion (tipo 'gasto') o
    anular_gasto/eliminar_gasto."""
    permiso = _requiere_permiso("listar_gastos")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_gastos.listar_gastos(
            tenant, desde, hasta, categoria, texto, monto_min, monto_max,
            incluir_descartados, incluir_eliminados, pagina, limite,
        )
    except Exception as e:
        return {"error": f"No se pudieron listar los gastos: {e}"}


@_tool(SOLO_LECTURA)
def ver_gasto(gasto_id: int) -> dict:
    """Ficha de UN gasto por ID (rol Cajero o Analista): monto, categoría,
    descripción, fecha, estado y si fue eliminado. Úsala para leer de vuelta
    después de crear, editar, anular o eliminar."""
    permiso = _requiere_permiso("ver_gasto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_gastos.ver_gasto(tenant, gasto_id)
    except Exception as e:
        return {"error": f"No se pudo leer el gasto: {e}"}


@_tool(SOLO_LECTURA)
def ver_venta(venta_id: int) -> dict:
    """Ficha de UN renglón de venta por ID (rol Cajero o Analista), incluidas
    las anuladas para verificar el estado final. Devuelve producto, cantidad,
    precio, total, estado, ticket/orden y consumo; costo_unitario y ganancia
    solo con permiso 'ver costos'. Úsala para leer de vuelta tras editar o
    anular."""
    permiso = _requiere_permiso("ver_venta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_ventas.ver_venta(
            tenant, venta_id, con_costos=ver_costos_de_request()
        )
    except Exception as e:
        return {"error": f"No se pudo leer la venta: {e}"}


@_tool(SOLO_LECTURA)
def ver_entrada(entrada_id: str) -> dict:
    """Ficha de UNA entrada de inventario (restock) hecha por el conector, por
    su entrada_id (rol Compras): producto, cantidad, lote, stock actual del
    lote, estado ('activa'/'anulada') y motivo de anulación. Costo solo con
    permiso 'ver costos'. Úsala para verificar antes/después de anular."""
    permiso = _requiere_permiso("ver_entrada")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_compras.ver_entrada(
            tenant, entrada_id, con_costos=ver_costos_de_request()
        )
    except Exception as e:
        return {"error": f"No se pudo leer la entrada: {e}"}


@_tool(SOLO_LECTURA)
def anular_gasto(gasto_id: int, motivo: str) -> dict:
    """PRIMER paso para ANULAR un gasto (rol Cajero): NO lo anula todavía;
    guarda un borrador con el diff y el motivo (obligatorio) y devuelve
    borrador_id. Anular = estado 'descartado' (reversible en el gestor). Muestra
    el resumen al dueño y, solo si aprueba, llama confirmar_anulacion."""
    permiso = _requiere_permiso("anular_gasto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_anulaciones.proponer_anular_gasto(
            tenant, clave_de_request(), gasto_id, motivo
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la anulación del gasto: {e}"}


@_tool(SOLO_LECTURA)
def eliminar_gasto(gasto_id: int, motivo: str = "") -> dict:
    """PRIMER paso para ELIMINAR (soft delete) un gasto (rol Cajero): NO lo
    elimina todavía; guarda un borrador con el diff, el motivo (obligatorio) y
    devuelve borrador_id. A diferencia de anular_gasto (estado 'descartado'),
    el soft delete lo saca de listados y cálculos conservando la fila y el
    motivo para auditoría. Llama confirmar_anulacion solo si el dueño aprueba."""
    permiso = _requiere_permiso("eliminar_gasto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_anulaciones.proponer_eliminar_gasto(
            tenant, clave_de_request(), gasto_id, motivo
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la eliminación del gasto: {e}"}


@_tool(SOLO_LECTURA)
def anular_venta(
    venta_id: int | None = None, orden_id: str | None = None, motivo: str = "",
) -> dict:
    """PRIMER paso para ANULAR una venta (rol Cajero): NO anula todavía.
    Declara el alcance: envía venta_id para UN renglón o orden_id para el
    TICKET completo (no ambos) y 'motivo' obligatorio. Devuelve borrador_id,
    diff (producto, cantidad, total, stock a devolver) y resumen. Al confirmar
    con confirmar_anulacion se restaura el stock/consumo exacto (PEPS) y se
    recalcula el ticket y sus pagos. Si es el último renglón, el ticket queda
    Anulado."""
    permiso = _requiere_permiso("anular_venta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_anulaciones.proponer_anular_venta(
            tenant, clave_de_request(), venta_id=venta_id, orden_id=orden_id,
            motivo=motivo,
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la anulación de la venta: {e}"}


@_tool(SOLO_LECTURA)
def anular_entrada(entrada_id: str, motivo: str) -> dict:
    """PRIMER paso para ANULAR una entrada de inventario (rol Compras): NO la
    anula todavía; valida que el lote todavía conserve las unidades de la
    entrada y guarda un borrador con diff y motivo obligatorio. Si el stock ya
    se movió devuelve error estructurado (STOCK_INSUFICIENTE) y no revierte a
    medias. Aplica con confirmar_anulacion."""
    permiso = _requiere_permiso("anular_entrada")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_anulaciones.proponer_anular_entrada(
            tenant, clave_de_request(), entrada_id, motivo
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la anulación de la entrada: {e}"}


@_tool(SOLO_LECTURA)
def deshacer_ultima_accion(motivo: str = "") -> dict:
    """PRIMER paso para DESHACER la última acción exitosa de ESTA clave (últimas
    24 h): NO deshace todavía; guarda un borrador con el diff y devuelve
    borrador_id. Cubre venta registrada, gasto registrado, entrada de
    inventario y ediciones recientes de venta/gasto. Si la acción no es
    reversible o sus dependencias ya cambiaron devuelve error estructurado
    (codigo NO_REVERSIBLE / DEPENDENCIA_CAMBIADA) sin tocar nada. Aplica con
    confirmar_anulacion."""
    permiso = _requiere_permiso("deshacer_ultima_accion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_anulaciones.proponer_deshacer_ultima_accion(
            tenant, clave_de_request(), motivo
        )
    except Exception as e:
        return {"error": f"No se pudo proponer deshacer: {e}"}


@_tool(CONFIRMACION)
def confirmar_anulacion(borrador_id: str) -> dict:
    """SEGUNDO y último paso para ANULAR/ELIMINAR/DESHACER (roles Cajero,
    Compras o Inventario según el borrador): aplica SOLO lo guardado en el
    borrador de anular_gasto, eliminar_gasto, anular_venta, anular_entrada o
    deshacer_ultima_accion, y devuelve id + estado final. Reintentar con el
    mismo borrador_id devuelve el MISMO resultado (recibo 24 h). Consume cuota
    de CORRECCIONES (bucket separado). Queda en la auditoría con tu clave, el
    motivo y el antes/después."""
    permiso = _requiere_permiso("confirmar_anulacion")
    if permiso:
        return permiso
    ctx, error = _reclamar_confirmacion(borrador_id, "la herramienta de anulación correspondiente")
    if error:
        return error
    tenant, clave, token, datos = ctx
    if not contar_correccion(clave):
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return _sin_cuota(
            "Límite diario de correcciones alcanzado para esta clave. "
            "El dueño puede ajustar los límites en Ajustes → Negocio → Conectar mi IA.",
            "CUOTA_CORRECCIONES")
    try:
        resultado = mcp_anulaciones.confirmar_anulacion(tenant, clave, datos)
    except Exception as e:
        mcp_borradores.liberar_borrador(tenant, clave, token)
        return {"error": f"No se pudo aplicar la anulación: {e}"}
    return _finalizar_confirmacion(tenant, clave, token, resultado)


@_tool(SOLO_LECTURA)
def descartar_borrador(borrador_id: str) -> dict:
    """Descarta un BORRADOR pendiente (propuesta que no se confirmará) sin
    tocar ningún dato ni consumir cuota. Úsala si el dueño cancela o si vas a
    volver a proponer. Un borrador ya confirmado no se descarta (su recibo vive
    24 h para reintentos)."""
    permiso = _requiere_permiso("descartar_borrador")
    if permiso:
        return permiso
    token = (borrador_id or "").strip()
    try:
        ok = mcp_borradores.descartar_borrador(
            tenant_de_request(), clave_de_request(), token
        )
    except Exception as e:
        return {"error": f"No se pudo descartar el borrador: {e}"}
    if not ok:
        return {"error": "El borrador no existe, ya se confirmó o expiró."}
    return {"ok": True, "descartado": True}


@_tool(SOLO_LECTURA)
def listar_auditoria(
    limite: int = 20, pagina: int = 1, dominio: str = "", accion: str = "",
    texto: str = "", desde: str = "", hasta: str = "",
    clave_id: int | None = None, solo_agente: bool = False,
) -> dict:
    """Consulta la AUDITORÍA del negocio (rol Analista o de escritura): quién
    (clave de agente o usuario), cuándo, qué entidad, el resumen, el detalle
    antes/después y el motivo declarado. Filtros: dominio ('producto',
    'venta', 'gasto', 'cliente', 'cobro'), accion ('crear', 'editar',
    'anular', 'eliminar', 'deshacer'...), texto en el resumen, fechas
    'YYYY-MM-DD' del día del negocio, clave_id y solo_agente=true. Paginada."""
    permiso = _requiere_permiso("listar_auditoria")
    if permiso:
        return permiso
    for campo, valor in (("desde", desde), ("hasta", hasta)):
        if str(valor or "").strip():
            try:
                from datetime import date as _date
                _date.fromisoformat(str(valor).strip())
            except ValueError:
                return {"error": f"'{campo}' debe ser una fecha YYYY-MM-DD válida.", "campo": campo}
    tenant = tenant_de_request()
    try:
        return actividad_db.listar_auditoria(
            tenant, limite=limite, pagina=pagina, dominio=dominio,
            accion=accion, texto=texto, desde=desde, hasta=hasta,
            clave_id=clave_id, solo_agente=bool(solo_agente),
        )
    except Exception as e:
        return {"error": f"No se pudo leer la auditoría: {e}"}


# ── P1 restaurante: mesas/comandas, caja (turnos/terminales), conteos y carta ─

@_tool(SOLO_LECTURA)
def listar_mesas() -> dict:
    """Parrilla completa de mesas del restaurante (rol Mesero, Cajero o
    Analista): cada mesa con id, nombre, capacidad, estado ('Libre', 'Ocupada',
    'Cuenta'), abierta_en, num_items, total y sus renglones abiertos (id del
    renglón, producto, variación, cantidad, precio, notas, hora). Sirve también
    como vista de cocina: los renglones traen las notas y la hora. Úsala antes
    de agregar, editar, quitar, pedir cuenta o cobrar una mesa."""
    permiso = _requiere_permiso("listar_mesas")
    if permiso:
        return permiso
    try:
        return mcp_mesas.listar_mesas_mcp(tenant_de_request())
    except Exception as e:
        return {"error": f"No se pudieron listar las mesas: {e}"}


@_tool(SOLO_LECTURA)
def proponer_mesa(
    nombre: str | None = None, capacidad: int | None = None,
    mesa_id: str | None = None,
) -> dict:
    """PRIMER paso para CREAR o EDITAR una mesa del restaurante (rol Mesero):
    valida y guarda un borrador con el diff; NO toca la BD. Sin mesa_id crea
    (nombre obligatorio, capacidad opcional); con mesa_id edita nombre y/o
    capacidad. Aplica con confirmar_mesa."""
    permiso = _requiere_permiso("proponer_mesa")
    if permiso:
        return permiso
    try:
        return mcp_mesas.proponer_mesa(
            tenant_de_request(), clave_de_request(), nombre, capacidad, mesa_id
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la mesa: {e}"}


@_tool(CONFIRMACION)
def confirmar_mesa(borrador_id: str) -> dict:
    """SEGUNDO y último paso para guardar la mesa (rol Mesero): crea o
    actualiza y devuelve id + estado ('Libre') + ficha. Reintentar con el
    mismo borrador_id devuelve el MISMO resultado (recibo 24 h)."""
    permiso = _requiere_permiso("confirmar_mesa")
    if permiso:
        return permiso
    return _confirmar_con_borrador(
        borrador_id, "proponer_mesa", "escritura", mcp_mesas.confirmar_mesa
    )


@_tool(SOLO_LECTURA)
def proponer_comanda(
    items: list[dict], mesa_id: str | None = None, mesa: str | None = None,
) -> dict:
    """PRIMER paso para AGREGAR productos a una mesa (rol Mesero): valida
    contra la BD y guarda un borrador; NO toca la mesa. Indica la mesa por
    mesa_id (de listar_mesas) o por nombre ('Mesa 4' o '4').
    items: por renglón {producto_id o producto (nombre exacto), cantidad,
    variacion? (obligatoria si el platillo tiene presentaciones), notas? para
    cocina}; o venta_libre=true + descripcion + precio_unitario (>0) + costo? +
    categoria?. Si falta precio_unitario se usa el de la BD (variación/lote).
    Devuelve desglose y total_estimado: muéstralos y, solo si el dueño aprueba,
    llama confirmar_comanda con el borrador_id."""
    permiso = _requiere_permiso("proponer_comanda")
    if permiso:
        return permiso
    try:
        return mcp_mesas.proponer_comanda(
            tenant_de_request(), clave_de_request(), items, mesa_id, mesa
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la comanda: {e}"}


@_tool(CONFIRMACION)
def confirmar_comanda(borrador_id: str) -> dict:
    """SEGUNDO y último paso para agregar a una mesa (rol Mesero): aplica la
    comanda guardada (abre la mesa si estaba Libre) y devuelve id (mesa_id) +
    estado final. Reintentar con el mismo borrador_id devuelve el MISMO
    resultado (recibo 24 h). Si la mesa está en Cuenta, primero regrésala con
    regresar_mesa."""
    permiso = _requiere_permiso("confirmar_comanda")
    if permiso:
        return permiso
    return _confirmar_con_borrador(
        borrador_id, "proponer_comanda", "escritura", mcp_mesas.confirmar_comanda
    )


@_tool(CONFIRMACION)
def editar_renglon_mesa(
    mesa_id: str, item_id: str, cantidad: float | None = None,
    precio_unitario: float | None = None, notas: str | None = None,
    motivo: str = "",
) -> dict:
    """Corrige UN renglón abierto de una mesa (rol Mesero): cantidad,
    precio_unitario y/o notas de cocina. Devuelve el diff antes/después y
    queda en la auditoría. Para quitar el renglón usa quitar_renglon_mesa."""
    permiso = _requiere_permiso("editar_renglon_mesa")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "correccion")
    if sin:
        return sin
    try:
        return mcp_mesas.editar_renglon_mesa(
            tenant_de_request(), clave, mesa_id, item_id,
            cantidad=cantidad, precio_unitario=precio_unitario, notas=notas,
            motivo=motivo,
        )
    except Exception as e:
        return {"error": f"No se pudo editar el renglón de la mesa: {e}"}


@_tool(CONFIRMACION)
def quitar_renglon_mesa(mesa_id: str, item_id: str, motivo: str) -> dict:
    """Quita UN renglón de la comanda abierta de una mesa (rol Mesero); el
    motivo es obligatorio y queda en la auditoría. Si era el último renglón,
    la mesa vuelve a Libre. Devuelve id + estado final de la mesa."""
    permiso = _requiere_permiso("quitar_renglon_mesa")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "correccion")
    if sin:
        return sin
    try:
        return mcp_mesas.quitar_renglon_mesa(
            tenant_de_request(), clave, mesa_id, item_id, motivo
        )
    except Exception as e:
        return {"error": f"No se pudo quitar el renglón de la mesa: {e}"}


@_tool(CONFIRMACION)
def pedir_cuenta_mesa(mesa_id: str | None = None, mesa: str | None = None) -> dict:
    """Marca una mesa Ocupada como 'Cuenta' (rol Mesero): los clientes
    pidieron la cuenta. No cobra todavía; para cobrar usa proponer_cobro_mesa.
    Acepta mesa_id o nombre ('Mesa 4' / '4'). Mientras esté en Cuenta no se
    pueden agregar renglones (regrésala con regresar_mesa si siguen pidiendo)."""
    permiso = _requiere_permiso("pedir_cuenta_mesa")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "escritura")
    if sin:
        return sin
    try:
        return mcp_mesas.pedir_cuenta_mesa(tenant_de_request(), clave, mesa_id, mesa)
    except Exception as e:
        return {"error": f"No se pudo pedir la cuenta: {e}"}


@_tool(CONFIRMACION)
def regresar_mesa(mesa_id: str | None = None, mesa: str | None = None) -> dict:
    """Regresa una mesa de 'Cuenta' a 'Ocupada' (rol Mesero): se equivocaron
    de mesa o siguen pidiendo. Acepta mesa_id o nombre."""
    permiso = _requiere_permiso("regresar_mesa")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "escritura")
    if sin:
        return sin
    try:
        return mcp_mesas.regresar_mesa(tenant_de_request(), clave, mesa_id, mesa)
    except Exception as e:
        return {"error": f"No se pudo regresar la mesa a Ocupada: {e}"}


@_tool(SOLO_LECTURA)
def proponer_cobro_mesa(
    mesa_id: str | None = None, mesa: str | None = None,
    pago: dict | None = None, nota: str = "",
) -> dict:
    """PRIMER paso para COBRAR una mesa (rol Mesero): arma el desglose REAL
    desde los renglones abiertos de la mesa, valida el pago y guarda un
    borrador; NO cobra ni libera nada. Acepta mesa_id o nombre.
    pago: igual que proponer_venta — efectivo (monto_recibido), tarjeta_debito/
    tarjeta_credito (terminal_id? de listar_terminales, referencia?) o mixto
    (pagos: [{metodo, monto, terminal_id?, referencia?}]); propina opcional;
    vacío = sin método. Devuelve desglose y total_estimado: muéstralos y, solo
    si el dueño aprueba, llama confirmar_cobro_mesa."""
    permiso = _requiere_permiso("proponer_cobro_mesa")
    if permiso:
        return permiso
    try:
        return mcp_mesas.proponer_cobro_mesa(
            tenant_de_request(), clave_de_request(), mesa_id, mesa, pago, nota
        )
    except Exception as e:
        return {"error": f"No se pudo proponer el cobro de la mesa: {e}"}


@_tool(CONFIRMACION)
def confirmar_cobro_mesa(borrador_id: str) -> dict:
    """SEGUNDO y último paso para COBRAR una mesa (rol Mesero): cobra con el
    motor real del POS (PEPS/receta, ticket, pago, comisión de terminal,
    turno abierto), libera la mesa en la misma transacción y devuelve
    orden_id, n_ticket, estado y mesa_estado ('Libre'). Si la comanda cambió
    desde la propuesta devuelve DEPENDENCIA_CAMBIADA y no cobra nada. Reintentar
    con el mismo borrador_id devuelve el MISMO resultado (recibo 24 h)."""
    permiso = _requiere_permiso("confirmar_cobro_mesa")
    if permiso:
        return permiso
    return _confirmar_con_borrador(
        borrador_id, "proponer_cobro_mesa", "escritura",
        mcp_mesas.confirmar_cobro_mesa,
    )


@_tool(SOLO_LECTURA)
def cancelar_comanda(
    mesa_id: str | None = None, mesa: str | None = None, motivo: str = "",
) -> dict:
    """PRIMER paso para CANCELAR una comanda abierta SIN cobrar (rol Mesero):
    NO borra nada; valida motivo obligatorio y guarda un borrador con el diff
    (renglones, total, estado → Libre). Aplica con confirmar_anulacion."""
    permiso = _requiere_permiso("cancelar_comanda")
    if permiso:
        return permiso
    try:
        return mcp_mesas.proponer_cancelar_comanda(
            tenant_de_request(), clave_de_request(), motivo, mesa_id, mesa
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la cancelación de la comanda: {e}"}


@_tool(SOLO_LECTURA)
def ver_turno_actual() -> dict:
    """Turno de caja ABIERTO ahora mismo (rol Mesero o Cajero): id, hora de
    apertura, fondo, número de órdenes, total del turno y efectivo esperado en
    vivo. Devuelve turno: null si no hay ninguno abierto."""
    permiso = _requiere_permiso("ver_turno_actual")
    if permiso:
        return permiso
    try:
        return mcp_caja.ver_turno_actual_mcp(tenant_de_request())
    except Exception as e:
        return {"error": f"No se pudo leer el turno actual: {e}"}


@_tool(SOLO_LECTURA)
def listar_turnos(limite: int = 20) -> dict:
    """Historial de turnos de caja (rol Cajero o Analista), más reciente
    primero: abiertos con esperado en vivo y cerrados con su arqueo
    (efectivo_esperado, efectivo_contado, diferencia, notas, órdenes, total)."""
    permiso = _requiere_permiso("listar_turnos")
    if permiso:
        return permiso
    try:
        return mcp_caja.listar_turnos_mcp(tenant_de_request(), limite)
    except Exception as e:
        return {"error": f"No se pudieron listar los turnos: {e}"}


@_tool(CONFIRMACION)
def abrir_turno(monto_apertura: float) -> dict:
    """Abre un turno de caja con fondo de cajón (rol Cajero). Solo puede haber
    un turno abierto: los cobros siguientes (incluidos los de mesa) se le
    adscriben automáticamente. Devuelve id + estado 'Abierto'."""
    permiso = _requiere_permiso("abrir_turno")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "escritura")
    if sin:
        return sin
    try:
        return mcp_caja.abrir_turno_mcp(tenant_de_request(), clave, monto_apertura)
    except Exception as e:
        return {"error": f"No se pudo abrir el turno: {e}"}


@_tool(SOLO_LECTURA)
def proponer_cierre_turno(
    efectivo_contado: float, turno_id: str | None = None, notas: str = "",
) -> dict:
    """PRIMER paso para CERRAR el turno de caja con arqueo (rol Cajero): NO
    cierra nada; calcula el efectivo esperado en vivo y guarda un borrador con
    contado, diferencia prevista y notas. Si no envías turno_id usa el turno
    abierto. Aplica con confirmar_cierre_turno."""
    permiso = _requiere_permiso("proponer_cierre_turno")
    if permiso:
        return permiso
    try:
        return mcp_caja.proponer_cierre_turno(
            tenant_de_request(), clave_de_request(), efectivo_contado,
            turno_id, notas,
        )
    except Exception as e:
        return {"error": f"No se pudo proponer el cierre del turno: {e}"}


@_tool(CONFIRMACION)
def confirmar_cierre_turno(borrador_id: str) -> dict:
    """SEGUNDO y último paso para CERRAR el turno (rol Cajero): aplica el
    arqueo real contra el efectivo esperado, devuelve id + estado 'Cerrado' +
    efectivo_esperado/contado/diferencia. Reintentar con el mismo borrador_id
    devuelve el MISMO resultado (recibo 24 h)."""
    permiso = _requiere_permiso("confirmar_cierre_turno")
    if permiso:
        return permiso
    return _confirmar_con_borrador(
        borrador_id, "proponer_cierre_turno", "correccion",
        mcp_caja.confirmar_cierre_turno,
    )


@_tool(CONFIRMACION)
def editar_turno(
    turno_id: str, monto_apertura: float | None = None,
    efectivo_contado: float | None = None, notas: str | None = None,
    motivo: str = "",
) -> dict:
    """Edita un turno (rol Cajero). Turno ABIERTO: fondo de caja y/o notas.
    Turno CERRADO: corrección de arqueo cambiando efectivo_contado (recalcula
    la diferencia contra el esperado congelado y marca 'Arqueo corregido') y/o
    notas. Queda en la auditoría con motivo."""
    permiso = _requiere_permiso("editar_turno")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "correccion")
    if sin:
        return sin
    try:
        return mcp_caja.editar_turno_mcp(
            tenant_de_request(), clave, turno_id, monto_apertura,
            efectivo_contado, notas, motivo,
        )
    except Exception as e:
        return {"error": f"No se pudo editar el turno: {e}"}


@_tool(SOLO_LECTURA)
def listar_terminales() -> dict:
    """Lista las terminales bancarias del negocio (rol Mesero o Cajero) con
    su id, nombre, banco, comisiones de débito/crédito y cuota fija. Usa el id
    como terminal_id en los pagos con tarjeta de proponer_venta/proponer_cobro_mesa
    para que la comisión bancaria se calcule igual que en el POS."""
    permiso = _requiere_permiso("listar_terminales")
    if permiso:
        return permiso
    try:
        return mcp_caja.listar_terminales_mcp(tenant_de_request())
    except Exception as e:
        return {"error": f"No se pudieron listar las terminales: {e}"}


@_tool(SOLO_LECTURA)
def proponer_terminal(
    terminal_id: str | None = None, nombre: str | None = None,
    banco: str | None = None, comision_debito_pct: float | None = None,
    comision_credito_pct: float | None = None,
    comision_fija: float | None = None, activo: bool | None = None,
) -> dict:
    """PRIMER paso para CREAR o EDITAR una terminal bancaria (rol Cajero):
    valida y guarda un borrador con el diff; NO guarda nada. Sin terminal_id
    crea (nombre obligatorio; comisiones 0 por defecto); con terminal_id edita
    solo los campos enviados. Aplica con confirmar_terminal."""
    permiso = _requiere_permiso("proponer_terminal")
    if permiso:
        return permiso
    try:
        return mcp_caja.proponer_terminal(
            tenant_de_request(), clave_de_request(), terminal_id, nombre, banco,
            comision_debito_pct, comision_credito_pct, comision_fija, activo,
        )
    except Exception as e:
        return {"error": f"No se pudo proponer la terminal: {e}"}


@_tool(CONFIRMACION)
def confirmar_terminal(borrador_id: str) -> dict:
    """SEGUNDO y último paso para guardar la terminal (rol Cajero): crea o
    actualiza y devuelve id + estado ('activo'/'inactivo') + ficha. Reintentar
    con el mismo borrador_id devuelve el MISMO resultado (recibo 24 h)."""
    permiso = _requiere_permiso("confirmar_terminal")
    if permiso:
        return permiso
    return _confirmar_con_borrador(
        borrador_id, "proponer_terminal", "escritura",
        mcp_caja.confirmar_terminal,
    )


@_tool(SOLO_LECTURA)
def listar_conteos(limite: int = 20) -> dict:
    """Estado de los conteos físicos de inventario (rol Inventario): el conteo
    ABIERTO si existe (activo) y el historial de cerrados con su resumen."""
    permiso = _requiere_permiso("listar_conteos")
    if permiso:
        return permiso
    try:
        return mcp_conteos.listar_conteos_mcp(tenant_de_request(), limite)
    except Exception as e:
        return {"error": f"No se pudieron listar los conteos: {e}"}


@_tool(SOLO_LECTURA)
def ver_conteo(conteo_id: str | None = None) -> dict:
    """Detalle de un conteo (rol Inventario): si no envías conteo_id devuelve
    el conteo abierto actual; si lo envías, ese conteo (abierto o cerrado) con
    sus renglones (esperado, contado, vivo, delta, resolución)."""
    permiso = _requiere_permiso("ver_conteo")
    if permiso:
        return permiso
    try:
        return mcp_conteos.ver_conteo_mcp(tenant_de_request(), conteo_id)
    except Exception as e:
        return {"error": f"No se pudo leer el conteo: {e}"}


@_tool(CONFIRMACION)
def abrir_conteo(alcance: dict | None = None) -> dict:
    """ABRE un conteo físico de inventario (rol Inventario): congela el
    snapshot del stock actual (por producto+variación, incluidos stock 0).
    Solo puede haber UN conteo abierto. alcance opcional para conteo PARCIAL:
    {categorias?: [nombres], productos?: [nombres], producto_ids?: [ids]};
    vacío/omitido = conteo completo. Devuelve id + estado 'abierto' + items."""
    permiso = _requiere_permiso("abrir_conteo")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "escritura")
    if sin:
        return sin
    try:
        return mcp_conteos.abrir_conteo_mcp(tenant_de_request(), clave, alcance)
    except Exception as e:
        return {"error": f"No se pudo abrir el conteo: {e}"}


@_tool(CONFIRMACION)
def guardar_capturas_conteo(conteo_id: str, items: list[dict]) -> dict:
    """Guarda lo CONTADO en un conteo abierto (rol Inventario). items:
    [{producto, variacion? ('' = base), contado}] — valor ABSOLUTO (no
    incremental); contado null borra la captura. Idempotente: repetir una
    captura no la duplica. Devuelve guardados y no_encontrados."""
    permiso = _requiere_permiso("guardar_capturas_conteo")
    if permiso:
        return permiso
    clave = clave_de_request()
    sin = _cuota_directa(clave, "escritura")
    if sin:
        return sin
    try:
        return mcp_conteos.guardar_capturas_conteo_mcp(
            tenant_de_request(), clave, conteo_id, items
        )
    except Exception as e:
        return {"error": f"No se pudo guardar la captura del conteo: {e}"}


@_tool(SOLO_LECTURA)
def proponer_cierre_conteo(
    conteo_id: str, resoluciones: list[dict] | None = None,
    fecha: str | None = None,
) -> dict:
    """PRIMER paso para CERRAR un conteo (rol Inventario): NO cierra nada;
    calcula el preview contra el stock VIVO y guarda un borrador.
    resoluciones: [{producto, variacion?, resolucion?, costo?, precio_venta?,
    precio_real?}]; faltantes: merma (default) | venta | error_sistema;
    sobrantes: error_sistema (default) | entrada_no_registrada. 'venta' acepta
    precio_real (default: precio de lista); entrada_no_registrada acepta
    costo/precio_venta. fecha 'YYYY-MM-DD' para las ventas declaradas.
    Aplica con confirmar_cierre_conteo."""
    permiso = _requiere_permiso("proponer_cierre_conteo")
    if permiso:
        return permiso
    try:
        return mcp_conteos.proponer_cierre_conteo(
            tenant_de_request(), clave_de_request(), conteo_id, resoluciones, fecha
        )
    except Exception as e:
        return {"error": f"No se pudo proponer el cierre del conteo: {e}"}


@_tool(CONFIRMACION)
def confirmar_cierre_conteo(borrador_id: str) -> dict:
    """SEGUNDO y último paso para CERRAR el conteo (rol Inventario): aplica
    las resoluciones en una transacción (merma/venta/entrada/ajuste), deja el
    conteo 'cerrado' y devuelve id + resumen. Si un renglón falla no se aplica
    nada. Reintentar con el mismo borrador_id devuelve el MISMO resultado
    (recibo 24 h)."""
    permiso = _requiere_permiso("confirmar_cierre_conteo")
    if permiso:
        return permiso
    con_costos = ver_costos_de_request()

    def _aplicar(tenant, clave, datos):
        return mcp_conteos.confirmar_cierre_conteo(tenant, clave, datos, con_costos=con_costos)

    return _confirmar_con_borrador(
        borrador_id, "proponer_cierre_conteo", "correccion", _aplicar
    )


@_tool(SOLO_LECTURA)
def proponer_catalogo(cambios: dict) -> dict:
    """PRIMER paso para cambiar la CONFIGURACIÓN DEL CATÁLOGO/CARTA (roles
    Diseñador o Inventario): valida y guarda un borrador con el diff; NO
    cambia nada. Campos: template ('menu' = carta/menú, 'grid-clasico',
    'grid-card', 'menu-fotos', 'editorial', 'carta', 'vitrina', 'comic',
    'personalizado'), personalizado_id (diseño a medida cuando
    template='personalizado', ej. 'santa-fe'; vacío = ninguno), carta_fotos
    (miniaturas en plantillas tipo carta), titulo, subtitulo, tema,
    mostrar_precios, mostrar_stock,
    mostrar_categorias, agrupar_por_categoria, columnas_movil (1|2),
    ocultar_agotados, relacion_imagen ('1:1'|'4:5'|'4:3'), activo (publicar),
    canasta_activada, canasta_destino ('whatsapp'|'instagram'),
    canasta_mensaje, portada_estilo ('auto'|'topografia'|'gradiente'|'imagen'|
    'compacta': fondo de la portada en plantillas full-page), secciones_filas
    (true = cada sección como fila horizontal con flechas/swipe), frase_hero.
    Aplica con confirmar_catalogo."""
    permiso = _requiere_permiso("proponer_catalogo")
    if permiso:
        return permiso
    try:
        return mcp_imagenes.proponer_catalogo(
            tenant_de_request(), clave_de_request(), cambios or {}
        )
    except Exception as e:
        return {"error": f"No se pudo proponer el cambio de catálogo: {e}"}


@_tool(CONFIRMACION)
def confirmar_catalogo(borrador_id: str) -> dict:
    """SEGUNDO y último paso para guardar la configuración del catálogo/carta
    (roles Diseñador o Inventario): aplica solo lo guardado y devuelve id +
    estado 'actualizado' + la configuración resultante. Reintentar con el
    mismo borrador_id devuelve el MISMO resultado (recibo 24 h)."""
    permiso = _requiere_permiso("confirmar_catalogo")
    if permiso:
        return permiso
    return _confirmar_con_borrador(
        borrador_id, "proponer_catalogo", "correccion",
        mcp_imagenes.confirmar_catalogo,
    )


# ── Nivel 3: IMÁGENES (efecto directo, con cuota de escrituras) ───────────────
# Adjuntar una foto no corrompe datos de negocio como crear/editar producto,
# así que NO pasa por borrador→confirmar: se aplica directo, cuenta para la
# cuota de escrituras del día y queda en el Historial como hecho por el agente.
# El pipeline es el MISMO del gestor (reductor de peso + Cloudinary + cuota de
# almacenamiento): la imagen entra como base64 y sale hospedada en el CDN.

@_tool(CONFIRMACION)
def adjuntar_imagen(
    producto_id: int, imagen_base64: str, destino: str = "principal",
    encaje: str = "marco", fondo: str = "blanco",
) -> dict:
    """Adjunta una IMAGEN a un producto (roles Diseñador o Inventario). Úsala
    siempre que tengas una foto como archivo/base64, para uno nuevo o para
    cambiar/agregar la de uno existente: es la única vía para SUBIR fotos que no
    son URL pública.
    - producto_id: el id del producto (de buscar_productos o listar_productos).
    - imagen_base64: archivo en base64 o data URL. El gestor la reduce solo.
    - destino: 'principal' (default, reemplaza la principal) o 'galeria' (foto
      extra; máx. 5 fotos).
    - encaje: 'marco' (default: imagen completa rellenando hasta la proporción
      del catálogo; RECOMENDADO), 'recorte' (llena recortando el centro) o
      'libre' (sin marco, tal cual).
    - fondo: 'blanco' (default), 'negro' o 'rojo'; solo con 'marco'.
    Efecto inmediato: la foto queda en esta llamada, en el Historial como hecha
    por el agente y cuenta para la cuota de escrituras."""
    permiso = _requiere_permiso("adjuntar_imagen")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    try:
        return mcp_imagenes.adjuntar(
            tenant, producto_id, imagen_base64, destino, encaje, fondo
        )
    except Exception as e:
        print(f"[MCP] adjuntar_imagen fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo adjuntar la imagen: {e}"}


# ── Rol Diseñador: gestión de las fotos del catálogo ──────────────────────────
# Solo el rol disenador las ve. eliminar y reordenar son escritura: destructiveHint
# (aprobación humana por llamada) + cuota de escrituras, mismo patrón que el resto.

@_tool(SOLO_LECTURA)
def config_catalogo() -> dict:
    """Configuración del catálogo/carta (roles Diseñador o Inventario):
    relación de aspecto de las fotos ('1:1', '4:5' o '4:3'), color de fondo, tema,
    título, template ('menu' = carta; también 'carta', 'vitrina', 'comic'
    'personalizado', etc.), personalizado_id (diseño a medida cuando
    template='personalizado'), carta_fotos (miniaturas en plantillas tipo
    carta), visibilidad de precios/stock/categorías,
    agrupación y canasta. CONSÚLTALA ANTES de generar o adjuntar imágenes: usa
    esa misma proporción y combina con el fondo/tema. Para cambiarla usa
    proponer_catalogo → confirmar_catalogo."""
    permiso = _requiere_permiso("config_catalogo")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_imagenes.config_catalogo(tenant)
    except Exception as e:
        return {"error": f"No se pudo leer la configuración del catálogo: {e}"}


@_tool(SOLO_LECTURA)
def estilos_foto() -> dict:
    """(La descripción que ve el agente la arma ServidorMuse.list_tools con
    los comandos vigentes del tenant — ver _descripcion_estilos_foto. Esta
    docstring es solo para desarrolladores.)"""
    tenant = tenant_de_request()
    try:
        return mcp_estilos.presets_para_mcp(tenant)
    except Exception as e:
        print(f"[MCP] estilos_foto fallo: {type(e).__name__}: {e}")
        return {"error": "No se pudieron leer los comandos de foto del negocio."}


@_tool(CONFIRMACION)
def eliminar_imagen(producto_id: int, imagen_id: int | None = None, destino: str | None = None) -> dict:
    """Elimina una imagen de un producto (rol Diseñador). Úsala cuando una foto
    se ve mal, quedó repetida o hay que quitar la reemplazada:
    - producto_id: el producto al que pertenece la foto.
    - imagen_id (una foto de fotos.galeria en datos_para_publicar): la borra y,
      si era la principal, asciende la siguiente.
    - destino 'principal': borra SOLO la principal (asciende la siguiente si
      hay).
    Envía imagen_id O destino, no ambos. El borrado es definitivo: sale del
    producto y del almacenamiento."""
    permiso = _requiere_permiso("eliminar_imagen")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    try:
        return mcp_imagenes.eliminar(tenant, producto_id, imagen_id, destino)
    except Exception as e:
        print(f"[MCP] eliminar_imagen fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo eliminar la imagen: {e}"}


@_tool(CONFIRMACION)
def reordenar_imagenes(producto_id: int, orden_ids: list[int]) -> dict:
    """Reordena las fotos de la galería de un producto (producto_id; rol
    Diseñador). Recibe en 'orden_ids' TODOS los ids (fotos.galeria de
    datos_para_publicar) en el orden nuevo: la PRIMERA pasa a ser la foto
    principal. Úsala cuando digan "que esta sea la principal" o "pon esta
    primero"."""
    permiso = _requiere_permiso("reordenar_imagenes")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    try:
        return mcp_imagenes.reordenar(tenant, producto_id, orden_ids or [])
    except Exception as e:
        print(f"[MCP] reordenar_imagenes fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo reordenar las imágenes: {e}"}


# ── App ASGI: streamable HTTP + middleware de API key ────────────────────────
# Se monta en main.py (app.mount("/", app_mcp)) y el session_manager se corre
# desde el lifespan de FastAPI (main.py) — así lo documenta el SDK para
# montar el servidor dentro de una app FastAPI existente.
#
# add_middleware se llama en import (antes del primer request, cuando el
# stack de middleware todavía no se construye): instala la validación de
# X-API-Key sobre TODOS los requests del servidor MCP.
app_mcp = servidor.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    ),
)
app_mcp.add_middleware(AutenticacionAPIKey)
