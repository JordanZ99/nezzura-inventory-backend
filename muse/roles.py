# ==============================================================================
# backend/muse/roles.py
# ROLES del conector MCP: la fuente única de verdad de qué tools ve cada clave.
#
# Reemplaza la escalera de niveles (1/2/3) como criterio de filtrado: una clave
# tiene ROLES funcionales (toggles que el dueño elige) y el agente ve la UNIÓN
# de las tools de sus roles activos. Modelo "toolsets" como el servidor MCP
# oficial de GitHub: menos tools visibles = mejor selección y menos
# alucinación (la precisión de tool-selection cae con decenas de candidates;
# el punto dulce por rol son 4-9 tools).
#
# El campo `nivel` NO desaparece: se DERIVA de los roles (máx) porque sigue
# siendo la llave de los rate limits (database/mcp_claves.py) y del permiso
# 'ver costos' (068). Las tools de análisis están disponibles en todos los planes
# (se valida en la capa de datos, igual que antes).
#
# Por qué NO alternar toolsets en runtime: el cliente (Muse) cachea tools/list
# al conectar; una meta-tool "cámbiate de rol" dejaría al agente imaginando
# tools que su cliente nunca registró — la alucinación exacta que esto evita.
# El dueño crea una clave por agente/rol; si quiere otro rol, activa el toggle
# y la UNIÓN se aplica en el próximo tools/list.
#
# MIGRACIÓN 081: mcp_api_keys.roles (texto, 'rol1,rol2'). Las claves existentes
# se mapean por su nivel viejo (1→publicador, 2→publicador+analista,
# 3→inventario+disenador) para que queden afiladas, no todoterreno.
# ==============================================================================

ROLES = {
    # ── PUBLICADOR: publicar productos en Marketplace / redes (el nivel 1 de
    #    antes). Nunca costos, nunca escritura.
    "publicador": {
        "nombre": "Publicador",
        "nivel": 1,
        "tools": (
            "buscar_productos",
            "listar_productos",
            "listar_categorias",
            "datos_para_publicar",
            "ver_producto",
        ),
        "instrucciones": (
            "Tu rol es PUBLICAR: cuando el dueño pida publicar o promocionar "
            "un producto en Marketplace o redes sociales, busca el producto y "
            "arma la publicación con datos_para_publicar (ficha completa + "
            "fotos en una llamada) en lugar de pedirle los datos. Nunca "
            "inventes precios, stock ni características: todo sale de los tools. "
            "Ojo: los productos COMPUESTOS (ej. los platillos de un "
            "restaurante) se pueden buscar y ver, pero NO se publican en "
            "Marketplace porque su receta es interna; si te piden publicar "
            "uno, explícalo y ofrece publicar sus ingredientes por separado."
        ),
    },
    # ── ANALISTA: cómo va el negocio.
    "analista": {
        "nombre": "Analista",
        "nivel": 2,
        "tools": (
            "resumen_negocio",
            "hallazgos_inteligentes",
            "ventas_recientes",
            "top_vendidos",
            "stock_actual",
            "listar_productos",
            "ver_producto",
            "listar_gastos",
            "ver_gasto",
            "ver_venta",
            "listar_auditoria",
            "listar_mesas",
            "listar_turnos",
        ),
        "instrucciones": (
            "Tu rol es ANALIZAR el negocio con datos REALES del gestor: usa "
            "resumen_negocio, hallazgos_inteligentes, ventas_recientes y "
            "top_vendidos para responder cómo va el negocio, qué reponer y "
            "qué repetir. top_vendidos trae una fila por producto Y variación "
            "(una begonia chica y una grande van separadas, con el stock de su "
            "talla): úsalo para decir cuál presentación se vende más. NUNCA "
            "inventes cifras: si un periodo no tiene ventas, la respuesta es "
            "que no hay registros. ventas_recientes acepta filtros de texto, "
            "fechas y monto; ver_producto/ver_gasto/ver_venta leen por ID y "
            "listar_auditoria muestra quién hizo qué y cuándo. Los costos por "
            "producto solo aparecen si la clave tiene permiso 'ver costos'."
        ),
    },
    # ── DISEÑADOR: fotos del catálogo (nuevo). Escritura SOLO de imágenes.
    "disenador": {
        "nombre": "Diseñador",
        "nivel": 3,
        "tools": (
            "buscar_productos",
            "listar_productos",
            "datos_para_publicar",
            "ver_producto",
            "config_catalogo",
            "estilos_foto",
            "adjuntar_imagen",
            "eliminar_imagen",
            "reordenar_imagenes",
            "proponer_catalogo",
            "confirmar_catalogo",
        ),
        "instrucciones": (
            "Tu rol es CUIDAR LAS FOTOS del catálogo: antes de generar o "
            "adjuntar una imagen, consulta config_catalogo para conocer la "
            "relación de aspecto (1:1, 4:5 o 4:3) y el fondo del catálogo, y "
            "encaja las fotos a esa proporción (adjuntar_imagen lo hace "
            "solo con encaje 'marco'). Cuando el dueño escriba un comando "
            "de foto o pida quitar/limpiar el fondo, retocar la foto o "
            "ponerla en fondo de estudio: llama estilos_foto, toma el "
            "prompt del preset que corresponda, aplícalo a la imagen que te "
            "dio el dueño (sin cambiar el producto) y adjunta el resultado "
            "con adjuntar_imagen. Nunca inventes un prompt propio. Puedes "
            "reemplazar la foto principal, agregar a la galería, eliminar "
            "la que se ve mal y reordenar cuál va primero. Nunca tocas "
            "precios, stock ni textos."
        ),
    },
    # ── INVENTARIO: crear y mantener productos (antes nivel 3).
    "inventario": {
        "nombre": "Administrador de inventario",
        "nivel": 3,
        "tools": (
            "buscar_productos",
            "listar_productos",
            "stock_actual",
            "listar_categorias",
            "ver_producto",
            "ver_receta",
            "config_catalogo",
            "estilos_foto",
            "proponer_producto",
            "confirmar_producto",
            "proponer_edicion",
            "confirmar_edicion",
            "proponer_receta",
            "confirmar_receta",
            "adjuntar_imagen",
            "abrir_importacion",
            "agregar_renglones",
            "ver_importacion",
            "confirmar_importacion",
            "descartar_importacion",
            "listar_gastos",
            "ver_gasto",
            "ver_venta",
            "listar_auditoria",
            "descartar_borrador",
            "deshacer_ultima_accion",
            "confirmar_anulacion",
            "listar_conteos",
            "ver_conteo",
            "abrir_conteo",
            "guardar_capturas_conteo",
            "proponer_cierre_conteo",
            "confirmar_cierre_conteo",
            "proponer_catalogo",
            "confirmar_catalogo",
        ),
        "instrucciones": (
            "Tu rol es CREAR Y MANTENER productos: SIEMPRE proponer_* "
            "primero (guarda el borrador) y confirmar_* después con el "
            "borrador_id. Si un dato falta, el tool te dirá exactamente qué "
            "corregir. Al crear un producto con foto, confírmalo y adjunta "
            "la imagen con adjuntar_imagen. "
            "PRODUCTOS COMPUESTOS (ej. restaurante, velas, jabones): no tienen "
            "stock propio, se venden contra los materiales de su RECETA. Para "
            "CREAR uno usa proponer_producto con tipo='compuesto', "
            "precio_venta mayor a 0 y recetas [{material, cantidad}] con "
            "productos físicos ya existentes (una receta no anida platillos). "
            "Puedes crearlo sin receta, pero avisa que no se podrá vender "
            "hasta agregarla. Para cambiar los "
            "ingredientes exactos de uno: primero ver_receta (te da cada "
            "material con su receta_id, la cantidad por unidad y cuántas "
            "unidades alcanzan), luego proponer_receta con los cambios "
            "({accion:'agregar', material, cantidad}, {accion:'cambiar', "
            "receta_id, cantidad} o {accion:'quitar', receta_id}), muestra el "
            "resumen al dueño y solo si lo aprueba llama a confirmar_receta. "
            "Nunca inventes receta_id: salen de ver_receta. "
            "VARIACIONES (tallas/tamaños, ej. begonia chica y grande): cada "
            "una tiene su propio precio y stock. Si el producto ya las tiene, "
            "NO edites 'precio_venta' (aplanaría todas las tallas): usa "
            "proponer_edicion con 'variaciones': [{nombre, precio}] y, para "
            "una presentación nueva, 'variaciones_nuevas': [{nombre, precio, "
            "stock_inicial, costo}]. Los nombres de las variaciones salen de "
            "buscar_productos o stock_actual. Borrar una variación todavía no "
            "está disponible por chat: destruye sus lotes de stock. "
            "Cuando el dueño escriba un comando de foto o pida quitar el "
            "fondo/retocarla: llama estilos_foto, usa el prompt del preset "
            "tal cual y adjunta el resultado con adjuntar_imagen. Cada cambio "
            "queda en el Historial como hecho por el agente IA. "
            "IMPORTACIÓN DE LISTAS GRANDES (Excel, varios tramos, dictado uno "
            "por uno): NO lleves la lista en el chat. Abre una bandeja con "
            "abrir_importacion y guarda los renglones en tandas de 1-50 con "
            "agregar_renglones (accion 'crear', 'restock', 'contar' o 'auto'). "
            "La bandeja vive en el servidor 48 h y es del negocio: otra persona "
            "puede seguir agregando tramos. Lee la ficha exacta con ver_producto "
            "(ligero, sin fotos salvo incluir_fotos=true), consulta la auditoría "
            "con listar_auditoria y descarta un borrador pendiente con "
            "descartar_borrador. Si 'auto' deja una fila en DUDA "
            "(el producto ya existe y no sabes si la cantidad es conteo o "
            "restock), pregúntale al dueño y reenvía esa fila con la acción "
            "correcta. Revisa ver_importacion y solo si el dueño aprueba llama "
            "confirmar_importacion: aplica lo guardado (crear, restock y un "
            "conteo real visible en el historial). Nunca inventes cantidades, "
            "costos ni productos: si un dato falta, la fila queda en duda y "
            "preguntas."
        ),
    },
    # ── CAJERO: registrar ventas y gastos por chat (el dueño aprueba). ──
    # Escritura de VENTAS y GASTOS (nivel 3): el que opera la caja registra lo
    # que entra (tickets) y lo que sale (gastos), SIEMPRE vía borrador→
    # confirmar; el dueño ve el desglose real antes de aprobar.
    "cajero": {
        "nombre": "Cajero",
        "nivel": 3,
        "tools": (
            "buscar_productos",
            "ver_producto",
            "proponer_venta",
            "confirmar_venta",
            "proponer_gasto",
            "confirmar_gasto",
            "listar_gastos",
            "ver_gasto",
            "ver_venta",
            "anular_gasto",
            "eliminar_gasto",
            "anular_venta",
            "deshacer_ultima_accion",
            "confirmar_anulacion",
            "descartar_borrador",
            "listar_auditoria",
            "ver_turno_actual",
            "listar_turnos",
            "abrir_turno",
            "proponer_cierre_turno",
            "confirmar_cierre_turno",
            "editar_turno",
            "listar_terminales",
            "proponer_terminal",
            "confirmar_terminal",
            "listar_mesas",
            "proponer_cobro_mesa",
            "confirmar_cobro_mesa",
        ),
        "instrucciones": (
            "Tu rol es REGISTRAR VENTAS: cuando el dueño te diga qué vendió o "
            "te pase la FOTO de un ticket, identifica cada producto con "
            "buscar_productos y arma la venta con proponer_venta (envía el "
            "producto_id de cada renglón). PROPÓN, NO INTERROGUES: si un "
            "renglón es ambiguo, elige tu MEJOR interpretación con señales "
            "reales (precio del ticket = precio del inventario, nombre "
            "parcial, stock del desglose) y márcala — corregir es solo volver "
            "a proponer, nada se registra sin la aprobación del dueño. "
            "Muestra el desglose tal cual y haz UNA sola pregunta: '¿lo "
            "registro así o corriges algo?'. Precio del ticket = precio "
            "unitario por default. Si el producto trae tiene_variaciones=true "
            "(tallas/tamaños), la 'variacion' es OBLIGATORIA y hay que elegir "
            "la correcta: cada talla tiene su propio precio y stock; si el "
            "ticket no dice cuál, pregúntale al dueño en la misma pregunta "
            "única. Los productos COMPUESTOS (platillos con "
            "receta) también se venden: envía su producto_id y, si aplica, la "
            "variación, pero NUNCA id_lote — el sistema valida la receta y "
            "descuenta sus ingredientes. Un nombre que no existe: propón el "
            "producto cuyo precio coincida o sea el más cercano (di por qué) "
            "o regístralo como venta libre con su motivo. Vender más del "
            "stock está permitido y el desglose lo avisa. Nunca inventes un "
            "renglón, un producto_id ni un precio; si un renglón es "
            "ilegible, dilo en la misma pregunta única. "
            "GASTOS Y CORRECCIONES: listar_gastos y ver_gasto leen la caja; "
            "proponer_edicion tipo 'gasto'/'venta' corrige (el costo de venta "
            "solo con permiso ver_costos). anular_gasto, eliminar_gasto, "
            "anular_venta (venta_id o orden_id + motivo) y deshacer_ultima_accion "
            "son DESTRUCTIVOS: primero devuelven borrador con diff y se aplican "
            "solo con confirmar_anulacion. Verifica con ver_gasto/ver_venta/"
            "ver_entrada/listar_auditoria. En venta libre envía costo_unitario "
            "si lo conoces para que la ganancia quede real."
        ),
    },
    # ── COMPRAS: entradas de inventario (restock) por chat. ──
    # Escritura de INVENTARIO VALORADO (nivel 3): agrega stock vía lotes con
    # el MISMO motor del gestor (agregar_lote), SIEMPRE vía borrador→confirmar
    # y con el costo real de la compra aprobado por el dueño.
    "compras": {
        "nombre": "Compras",
        "nivel": 3,
        "tools": (
            "buscar_productos",
            "stock_actual",
            "listar_categorias",
            "ver_producto",
            "proponer_entrada",
            "confirmar_entrada",
            "ver_entrada",
            "anular_entrada",
            "deshacer_ultima_accion",
            "confirmar_anulacion",
            "descartar_borrador",
            "listar_auditoria",
        ),
        "instrucciones": (
            "Tu rol es RESTOCKEAR el inventario: cuando el dueño te diga qué "
            "le llegó (ej. 'llegaron 10 Kuromi a $150'), identifica el "
            "producto con buscar_productos y arma la entrada con "
            "proponer_entrada (producto_id, cantidad y el COSTO real de la "
            "compra). Muestra al dueño el desglose (cuánto subirá el stock y "
            "a qué costo) y haz UNA sola pregunta: '¿aplico la entrada?'. "
            "Solo si aprueba, llama a confirmar_entrada. El costo es "
            "obligatorio: si no lo sabes, pregúntale al dueño — no lo "
            "inventes. Si el producto tiene VARIACIONES (tallas/tamaños), "
            "indica a cuál llegó el stock en 'variacion' ('Grande'): el "
            "sistema rechaza la entrada si falta o si el nombre no existe, y "
            "el stock entra al lote de esa talla. Solo productos físicos "
            "existentes: si el producto no existe, créalo con "
            "proponer_producto primero (si tu clave incluye ese permiso); si "
            "no, avísale al dueño. Cada confirmar_entrada devuelve un "
            "entrada_id: con ver_entrada lo consultas y con anular_entrada "
            "(motivo obligatorio → confirmar_anulacion) reviertes la entrada "
            "si el lote todavía conserva esas unidades."
        ),
    },
    # ── MESERO: mesas, comandas y cobro de mesa (P1 restaurante). ──
    # Opera el salón completo por chat: consulta la parrilla, agrega renglones
    # con borrador→confirmar, edita/quita renglones, pide cuenta, cobra la mesa
    # (con pago/terminal) y cancela comandas con motivo. Toda acción queda en la
    # auditoría con la clave del agente.
    "mesero": {
        "nombre": "Mesero",
        "nivel": 3,
        "tools": (
            "buscar_productos",
            "ver_producto",
            "ver_receta",
            "listar_mesas",
            "proponer_mesa",
            "confirmar_mesa",
            "proponer_comanda",
            "confirmar_comanda",
            "editar_renglon_mesa",
            "quitar_renglon_mesa",
            "pedir_cuenta_mesa",
            "regresar_mesa",
            "proponer_cobro_mesa",
            "confirmar_cobro_mesa",
            "cancelar_comanda",
            "confirmar_anulacion",
            "listar_terminales",
            "ver_turno_actual",
            "ver_venta",
            "descartar_borrador",
            "listar_auditoria",
        ),
        "instrucciones": (
            "Tu rol es MESERO: opera las mesas y comandas del restaurante por "
            "chat sin abrir el gestor. Empieza con listar_mesas (te da mesa_id/"
            "nombre, estado y los renglones abiertos con sus item_id) y busca "
            "platillos con buscar_productos/ver_producto/ver_receta. Para "
            "agregar a una mesa usa proponer_comanda (mesa_id o nombre; items "
            "con producto_id/producto, cantidad, variacion obligatoria si el "
            "platillo tiene presentaciones, notas para cocina; o venta_libre="
            "true + descripcion + precio_unitario) y confirma con "
            "confirmar_comanda solo si el dueño aprueba el desglose. Para "
            "corregir un renglón: editar_renglon_mesa (cantidad/precio/notas) o "
            "quitar_renglon_mesa (motivo obligatorio). pedir_cuenta_mesa marca "
            "la mesa en Cuenta; regresar_mesa la devuelve a Ocupada. Para cobrar: "
            "proponer_cobro_mesa (arma el cobro desde los renglones reales de la "
            "mesa; pago igual que proponer_venta, con terminal_id opcional de "
            "listar_terminales) → muestra desglose → confirmar_cobro_mesa. "
            "cancelar_comanda (motivo) devuelve borrador con diff y se aplica "
            "con confirmar_anulacion. Nunca inventes producto, variación, precio "
            "ni mesa_id: todo sale de las tools. Consulta ver_turno_actual para "
            "saber si hay caja abierta y ver_venta/listar_auditoria para leer de "
            "vuelta."
        ),
    },
}

# Tool → roles que la incluyen (derivado, nunca se edita a mano).
ROL_DE_TOOL: dict[str, tuple[str, ...]] = {}
for _clave_rol, _def in ROLES.items():
    for _tool in _def["tools"]:
        ROL_DE_TOOL.setdefault(_tool, ())
        ROL_DE_TOOL[_tool] = ROL_DE_TOOL[_tool] + (_clave_rol,)

# Todas las tools conocidas (la unión de todos los roles).
TODAS_LAS_TOOLS = tuple(sorted(ROL_DE_TOOL))


def normalizar_roles(roles) -> tuple[str, ...] | None:
    """
    Limpia una lista de roles (viene del REST o de la BD): dedupe, lowercase,
    orden estable. Devuelve None si hay alguno inválido. Lista vacía →
    ('publicador',) — una clave sin roles no sirve de nada.
    """
    if roles is None:
        return ("publicador",)
    if isinstance(roles, str):
        roles = [r.strip() for r in roles.split(",") if r.strip()]
    limpios = []
    for r in roles or []:
        r = str(r or "").strip().lower()
        if not r:
            continue
        if r not in ROLES:
            return None
        if r not in limpios:
            limpios.append(r)
    return tuple(limpios) or ("publicador",)


def nivel_de_roles(roles) -> int:
    """Nivel EFECTIVO de una clave: el máximo de sus roles (para rate limits)."""
    if not roles:
        return 1
    return max(ROLES[r]["nivel"] for r in roles if r in ROLES) if any(r in ROLES for r in roles) else 1


def tools_de_roles(roles) -> tuple[str, ...]:
    """Unión de tools de los roles activos. Roles vacíos/None = todas
    (defensa para claves pre-081 sin migrar)."""
    if not roles:
        return TODAS_LAS_TOOLS
    vistas: list[str] = []
    for rol in roles:
        for tool in ROLES.get(rol, {}).get("tools", ()):
            if tool not in vistas:
                vistas.append(tool)
    return tuple(vistas)


def herramienta_en_roles(tool: str, roles) -> bool:
    """Filtro de defensa dentro de cada tool (defensa en profundidad)."""
    return tool in tools_de_roles(roles)


def nombres_de_rol(tool: str) -> str:
    """Nombres legibles de los roles que habilitan una tool (para errores)."""
    return ", ".join(ROLES[r]["nombre"] for r in ROL_DE_TOOL.get(tool, ()))


def instrucciones_para(roles, comandos: str | None = None) -> str:
    """Instrucciones del servidor para una clave: reglas globales + el brief
    de cada rol activo (cortos a propósito: el contexto largo genérico es lo
    que confunde al agente). `comandos` es el resumen de comandos de foto del
    tenant (database/mcp_estilos.comandos_resumen): si viene y la clave tiene
    roles de foto, se añade el párrafo del comando con los comandos VIGENTES."""
    partes = [ROLES[r]["instrucciones"] for r in (roles or ()) if r in ROLES]
    if comandos and any(r in ("disenador", "inventario") for r in (roles or ())):
        partes.append(
            "COMANDOS DE FOTO de este negocio: " + comandos + ". Cuando el "
            "dueño escriba uno de ellos —o pida quitar/limpiar el fondo, "
            "retocar la foto o ponerla en fondo de estudio— llama "
            "estilos_foto, toma el prompt del preset y aplícalo a la imagen "
            "que te dio el dueño (sin cambiar el producto); luego adjunta el "
            "resultado con adjuntar_imagen, tras consultar config_catalogo "
            "para la proporción."
        )
    if not partes:
        return ""  # legacy: sin roles se usa el texto global del servidor
    return "\n\n".join(partes)
