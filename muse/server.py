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
#   "publicador"  → catálogo para publicar en redes/Marketplace (4 tools).
#   "analista"    → + análisis del negocio con datos REALES (6 tools, plan Plus).
#   "disenador"   → fotos: adjuntar/encajar/eliminar/reordenar y ver la config
#                   del catálogo (8 tools).
#   "inventario"  → + crear y editar productos (y la RECETA de los compuestos)
#                   con patrón borrador→confirmar y BANDEJA DE IMPORTACIÓN
#                   para listas grandes (18 tools).
#   "cajero"      → registrar ventas y gastos por chat (proponer_venta →
#                   confirmar_venta, proponer_gasto → confirmar_gasto; 5
#                   tools). El dueño aprueba el desglose antes de que se
#                   registre nada.
#   "compras"     → restock: entradas de inventario vía lotes con el costo
#                   real (proponer_entrada → confirmar_entrada; 5 tools).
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

from database import mcp_analisis
from database import mcp_borradores
from database import mcp_catalogo as cat
from database import mcp_cobro
from database import mcp_escritura
from database import mcp_estilos
from database import mcp_gastos
from database import mcp_compras
from database import mcp_imagenes
from database import mcp_importaciones
from database import mcp_recetas
from database import mcp_ventas
from database.mcp_claves import contar_escritura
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
def ventas_recientes(periodo: str = "30dias", pagina: int = 1, limite: int = 20) -> dict:
    """Lista las VENTAS una por una, la más nueva primero, en la ventana pedida
    ('mes', '30dias' default, '90dias' o 'todo'). Cada venta: fecha, producto,
    cantidad, precio unitario y total. Paginado (máx. 50): itera con 'pagina'.
    Úsalo para "qué se vendió ayer" o revisar registros. Requiere rol Analista
    y plan Plus. Con permiso 'ver costos' añade costo_unitario y ganancia
    (internos)."""
    permiso = _requiere_permiso("ventas_recientes")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        return mcp_ventas.ventas_recientes(
            tenant, periodo, pagina, limite, con_costos=ver_costos_de_request()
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
    plan Plus. Con permiso 'ver costos' añade costo_unitario y margen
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
    periodo". Requiere rol Analista y plan Plus."""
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
    Úsalo para dar consejos concretos. Requiere rol Analista y plan Plus."""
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
    desde el borrador ya revisado. Usa SIEMPRE el borrador_id de
    proponer_producto; no reenvíes datos. El borrador se consume: una sola
    confirmación y expira a los 15 minutos. Queda en el Historial como creado
    por el agente IA."""
    permiso = _requiere_permiso("confirmar_producto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        datos = mcp_borradores.consumir_borrador(
            tenant, clave_de_request(), (borrador_id or "").strip()
        )
    except Exception as e:
        return {"error": f"No se pudo recuperar el borrador: {e}"}
    if datos is None:
        return {
            "error": (
                "El borrador no existe, ya se confirmó antes o expiró (15 min). "
                "Vuelve a proponer el producto con proponer_producto."
            )
        }
    # Cuota de escrituras: contada desde el día 1 (valor inicial generoso;
    # bajarlo luego es cambiar LIMITE_ESCRITURAS_DIARIO en database/mcp_claves).
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarlo o revocarla."
            )
        }
    return mcp_escritura.confirmar(tenant, datos)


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
    venta_libre=true + descripcion + precio_real (>0) + motivo.

    pago: {metodo: efectivo (monto_recibido), tarjeta_debito|tarjeta_credito|
    mixto (pagos: [{metodo, monto}])}; vacío = sin método. fecha 'YYYY-MM-DD'
    para otro día (no futura), nota libre.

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
            tenant, clave_de_request(), items or [], pago, fecha, nota
        )
    except Exception as e:
        print(f"[MCP] proponer_venta fallo: {type(e).__name__}: {e}")
        return {"error": f"No se pudo proponer la venta: {e}"}


@_tool(CONFIRMACION)
def confirmar_venta(borrador_id: str) -> dict:
    """SEGUNDO y último paso para registrar una venta (rol Cajero): cobra desde
    el borrador aprobado — descuenta stock (PEPS), genera ticket y pago, igual
    que el POS. Usa SIEMPRE el borrador_id de proponer_venta; no reenvíes
    items. Llámalo SOLO cuando el dueño aprobó el desglose: cada confirmación
    registra una venta real. El borrador se consume una vez y expira a los 15
    minutos. Queda en el Historial con la fecha del ticket."""
    permiso = _requiere_permiso("confirmar_venta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        datos = mcp_borradores.consumir_borrador(
            tenant, clave_de_request(), (borrador_id or "").strip()
        )
    except Exception as e:
        return {"error": f"No se pudo recuperar el borrador: {e}"}
    if datos is None:
        return {
            "error": (
                "El borrador no existe, ya se confirmó antes o expiró (15 min). "
                "Vuelve a proponer la venta con proponer_venta."
            )
        }
    # Cuota de escrituras ANTES de ejecutar (patrón de confirmar_producto):
    # cada venta registrada gasta una escritura de la clave.
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    return mcp_cobro.confirmar_venta(tenant, datos)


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
    en el gestor desde el borrador aprobado y queda como 'pagado'. Usa SIEMPRE
    el borrador_id de proponer_gasto; no reenvíes datos. Llámalo SOLO cuando el
    dueño aprobó el desglose. El borrador se consume una vez y expira a los 15
    minutos. Queda en el Historial como registrado por el agente IA."""
    permiso = _requiere_permiso("confirmar_gasto")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        datos = mcp_borradores.consumir_borrador(
            tenant, clave_de_request(), (borrador_id or "").strip()
        )
    except Exception as e:
        return {"error": f"No se pudo recuperar el borrador: {e}"}
    if datos is None:
        return {
            "error": (
                "El borrador no existe, ya se confirmó antes o expiró (15 min). "
                "Vuelve a proponer el gasto con proponer_gasto."
            )
        }
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    return mcp_gastos.confirmar_gasto(tenant, datos)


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
    costo aprobado — y queda en el Historial como hecha por el agente IA. Usa
    SIEMPRE el borrador_id de proponer_entrada; no reenvíes datos. Llámalo SOLO
    cuando el dueño aprobó el desglose: cada confirmación mueve su inventario
    valorado. El borrador se consume una vez y expira a los 15 minutos."""
    permiso = _requiere_permiso("confirmar_entrada")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        datos = mcp_borradores.consumir_borrador(
            tenant, clave_de_request(), (borrador_id or "").strip()
        )
    except Exception as e:
        return {"error": f"No se pudo recuperar el borrador: {e}"}
    if datos is None:
        return {
            "error": (
                "El borrador no existe, ya se confirmó antes o expiró (15 min). "
                "Vuelve a proponer la entrada con proponer_entrada."
            )
        }
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    return mcp_compras.confirmar_entrada(tenant, datos)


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
      stock_inicial, costo}] (crea su lote). Borrar no se permite: hazlo en el
      gestor.
    - tipo 'venta' (id): fecha ('2026-11-12 15:30'), cantidad (>0) y precio_real;
      totales y stock se recalculan.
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
    que el dueño ya revisó. Usa SIEMPRE el borrador_id de proponer_edicion; no
    reenvíes cambios. El borrador se consume una vez y expira a los 15 minutos.
    Queda en el Historial como edición del agente IA."""
    permiso = _requiere_permiso("confirmar_edicion")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        datos = mcp_borradores.consumir_borrador(
            tenant, clave_de_request(), (borrador_id or "").strip()
        )
    except Exception as e:
        return {"error": f"No se pudo recuperar el borrador: {e}"}
    if datos is None:
        return {
            "error": (
                "El borrador no existe, ya se confirmó antes o expiró (15 min). "
                "Vuelve a proponer los cambios con proponer_edicion."
            )
        }
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    return mcp_escritura.confirmar_edicion(tenant, datos)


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
    Inventario): aplica los cambios aprobados. Usa SIEMPRE el borrador_id de
    proponer_receta; no reenvíes los cambios. El borrador se consume una vez y
    expira a los 15 minutos; el cambio queda en el Historial como hecho por el
    agente IA. La próxima venta descuenta los materiales nuevos."""
    permiso = _requiere_permiso("confirmar_receta")
    if permiso:
        return permiso
    tenant = tenant_de_request()
    try:
        datos = mcp_borradores.consumir_borrador(
            tenant, clave_de_request(), (borrador_id or "").strip()
        )
    except Exception as e:
        return {"error": f"No se pudo recuperar el borrador: {e}"}
    if datos is None:
        return {
            "error": (
                "El borrador no existe, ya se confirmó antes o expiró (15 min). "
                "Vuelve a proponer los cambios con proponer_receta."
            )
        }
    if not contar_escritura(clave_de_request()):
        return {
            "error": (
                "Límite diario de escrituras alcanzado para esta clave. "
                "El dueño puede ajustarla en Ajustes → Negocio → Conectar mi IA."
            )
        }
    return mcp_recetas.confirmar_receta(tenant, datos)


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
      extra; plan Plus, máx. 5 fotos).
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
    """Configuración VISUAL del catálogo (rol Diseñador): relación de aspecto de
    las fotos ('1:1' o '4:5'), color de fondo, tema y título. CONSÚLTALA ANTES
    de generar o adjuntar imágenes: usa esa misma proporción y combina con el
    fondo/tema. adjuntar_imagen con encaje 'marco' ya rellena el borde hasta esa
    proporción."""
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
    Diseñador, plan Plus). Recibe en 'orden_ids' TODOS los ids (fotos.galeria de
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
