# ==============================================================================
# backend/database/catalogo_reglas.py
# Reglas de validación COMPARTIDAS del catálogo público.
#
# Vivían dentro de database/catalogo.py (path del gestor) y las necesitan dos
# caminos que no pueden importarse entre sí:
#   * catalogo.py           → PATCH del gestor (mensajes de error por campo).
#   * catalogo_esquema.py   → snapshot publicado por el Modo Local (coerción).
#
# catalogo.py importa catalogo_publicado de forma diferida y catalogo_publicado
# importa catalogo en top-level: si las reglas vivieran en catalogo.py, el
# esquema del snapshot crearía un ciclo de imports. Este módulo no importa nada
# del proyecto a propósito.
# ==============================================================================

import re
from urllib.parse import urlparse

# Color personalizable (fondo, hero, elementos): hex #RRGGBB o '' = automático.
RE_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

# Diseño a medida de la plantilla personalizada (migración 118): clave corta en
# minúsculas, números y guiones (ej. 'santa-fe'); '' = sin diseño. Se comparte
# entre el PATCH del gestor y el conector MCP para validar igual en ambos.
RE_PERSONALIZADO_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def _validar_color_texto(valor, campo: str) -> str | None:
    """
    Valida un color de la config: hex #RRGGBB o '' (automático).
    Devuelve el mensaje de error, o None si el valor es válido.
    """
    if not isinstance(valor, str) or not (valor == "" or RE_HEX_COLOR.match(valor)):
        return f"{campo} debe ser un color hex (#RRGGBB) o una cadena vacía para usar el color por defecto"
    return None


# Claves de tipografía del catálogo (migración 044 + direcciones 2026). Coinciden
# con frontend/src/lib/catalogo-fuentes.ts — claves nuevas = actualizar ambos lados.
#   - Claves legadas (serif, jost, fraunces…): fuente display única para shell,
#     plantillas legadas y diseños personalizados.
#   - "plantilla": pareja curada por defecto de la plantilla full-page activa.
#   - editorial / vitrina / carta / comic: tipografías con nombre de plantilla,
#     utilizables en cualquier plantilla full-page (migración 119).
#   - par-*: presets extra de pares tipográficos (display + cuerpo + mono).
#   - par-editorial / par-clasica / par-impacto: claves antiguas (mig 118),
#     aceptadas como alias para snapshots locales o clientes sin actualizar.
FUENTES_CATALOGO = (
    "serif", "sistema", "playfair", "fraunces", "cormorant", "poppins", "quicksand",
    "oswald", "baloo2", "cinzel", "jost",
    "plantilla",
    "editorial", "vitrina", "carta", "comic",
    "par-moderna", "par-calida", "par-romana", "par-condensada", "par-dulce", "par-playfair",
    "par-editorial", "par-clasica", "par-impacto",
)

# Destinos del checkout de la canasta (migración 083). Coinciden con
# CanastaDestinoEnum de schemas/catalogo.py.
CANASTA_DESTINOS = ("whatsapp", "instagram")

# Relaciones globales de las fotos de producto (migración 116): mismo valor
# que usa catalogo_config.relacion_imagen y el frontend.
RELACIONES_IMAGEN = ("1:1", "4:5", "4:3")

# Estilos de portada de las plantillas full-page (migración 120). Coinciden
# con frontend/src/lib/catalogo-portada.ts:
#   auto       → portada de firma de la plantilla (default)
#   topografia → curvas de nivel como fondo
#   gradiente  → degradado del tema activo
#   imagen     → foto del tenant (hero/banner) con velo
#   compacta   → sin portada a pantalla completa
PORTADA_ESTILOS = ("auto", "topografia", "gradiente", "imagen", "compacta")


def _validar_url_cloudinary(valor: str, campo: str) -> str | None:
    """Acepta vacío o una URL https de res.cloudinary.com.

    Las URLs de banner/hero/fondo se descargan en el respaldo ZIP; aceptar
    cualquier host convertía ese endpoint en un SSRF autenticado. El filtro
    exacto del ZIP es la última barrera; esta evita guardar el vector.

    El snapshot del Modo Local usa la MISMA regla: sus fotos también se suben a
    Cloudinary (POST /catalogo-publicado/foto), y /catalogo/[slug]/opengraph-image
    hace fetch() del logo — un host ajeno reabriría ese SSRF por la puerta del
    catálogo publicado.
    """
    if valor == "":
        return None
    try:
        partes = urlparse(valor)
    except ValueError:
        return f"{campo} no es una URL válida"
    if partes.scheme != "https" or partes.hostname != "res.cloudinary.com":
        return f"{campo} debe ser una URL https de res.cloudinary.com"
    return None


def _validar_hero_layout(layout) -> str | None:
    """
    Valida el layout del bloque hero (migración 049, Fases 1/2): posiciones,
    flags y el mini-canva de elementos posicionados libremente.
    Devuelve el mensaje de error, o None si el layout es válido.
    """
    if not isinstance(layout, dict):
        return "hero_layout debe ser un objeto"
    # Solo se guardan las claves conocidas del bloque hero (esto explica el
    # subset check): el editor manda el layout COMPLETO al instante, claves
    # nuevas de Fase 2 se agregan aquí. texto_posicion con whitelist.
    permitidas = {"texto_posicion", "mostrar_logo", "mostrar_redes", "mostrar_boton", "elementos", "elementos_movil"}
    if not set(layout.keys()).issubset(permitidas):
        return "hero_layout contiene claves no permitidas"
    if layout.get("texto_posicion") is not None and layout["texto_posicion"] not in ("centro", "arriba-izq", "abajo-izq"):
        return "texto_posicion debe ser centro, arriba-izq o abajo-izq"
    for clave in ("mostrar_logo", "mostrar_redes", "mostrar_boton"):
        if layout.get(clave) is not None and not isinstance(layout[clave], bool):
            return f"{clave} debe ser booleano"
    # Mini-canva (Fase 2): elementos posicionados libremente. El body manda
    # el array completo (estado final tras cada gesto del editor).
    # Coordenadas en % del hero (0-100). Hay DOS sets: 'elementos' (el
    # canva de escritorio) y 'elementos_movil' (vista teléfono, opcional;
    # ausente = hereda el de escritorio escalado).
    for clave_set in ("elementos", "elementos_movil"):
        if clave_set not in layout:
            continue
        elementos = layout[clave_set]
        if not isinstance(elementos, list) or len(elementos) > 30:
            return f"{clave_set} debe ser una lista de hasta 30 elementos"
        claves_elem = {"id", "tipo", "x", "y", "w", "texto", "fuente", "tamano", "color", "peso", "align", "red",
                       "radio", "accion", "estilo", "color_texto"}
        tipos_elem = ("texto", "redes", "boton", "logo", "red")
        redes_validas = ("instagram", "facebook", "tiktok", "whatsapp")
        vistos: set = set()
        for el in elementos:
            if not isinstance(el, dict) or not set(el.keys()).issubset(claves_elem):
                return f"{clave_set} contiene campos no permitidos"
            if el.get("tipo") not in tipos_elem:
                return "tipo debe ser texto, logo, redes, red o boton"
            if el.get("tipo") == "red" and el.get("red") not in redes_validas:
                return "red debe ser instagram, facebook, tiktok o whatsapp"
            try:
                x = float(el["x"]); y = float(el["y"])
            except (TypeError, KeyError, ValueError, OverflowError):
                return "cada elemento necesita x e y numéricos"
            if not (0 <= x <= 100 and 0 <= y <= 100):
                return "x e y deben estar entre 0 y 100"
            # w/tamano/radio llegan como number del editor; un string corrupto
            # (o NaN) no debe tumbar el request con un ValueError sin manejar.
            if el.get("w") is not None:
                try:
                    w = float(el["w"])
                except (TypeError, ValueError, OverflowError):
                    return "w debe ser numérico"
                if not (2 <= w <= 100):
                    return "w debe estar entre 2 y 100"
            if el.get("tamano") is not None:
                try:
                    t = float(el["tamano"])
                except (TypeError, ValueError, OverflowError):
                    return "tamano debe ser numérico"
                if not (8 <= t <= 320):
                    return "tamano debe estar entre 8 y 320"
            if el.get("texto") is not None:
                if not isinstance(el["texto"], str) or len(el["texto"]) > 300:
                    return "texto demasiado largo"
            if el.get("fuente") is not None and el["fuente"] not in FUENTES_CATALOGO:
                return "Fuente del elemento no reconocida"
            if el.get("color") is not None:
                err = _validar_color_texto(el["color"], "color del elemento")
                if err:
                    return err
            if el.get("color_texto") is not None:
                err = _validar_color_texto(el["color_texto"], "color_texto del elemento")
                if err:
                    return err
            # Solo boton (migración 049): redondeo, función, estilo y color del texto
            if el.get("radio") is not None:
                try:
                    r = float(el["radio"])
                except (TypeError, ValueError, OverflowError):
                    return "radio debe ser numérico"
                if not (0 <= r <= 999):
                    return "radio debe estar entre 0 y 999 (999 = píldora)"
            if el.get("accion") is not None and el["accion"] not in ("catalogo", "maps"):
                return "accion debe ser catalogo o maps"
            if el.get("estilo") is not None and el["estilo"] not in ("solido", "outline"):
                return "estilo debe ser solido o outline"
            if el.get("peso") is not None:
                if not (isinstance(el["peso"], str) and str(el["peso"]) in ("400", "600", "700", "800")):
                    return "peso debe ser 400, 600, 700 u 800"
            if el.get("align") is not None:
                if el["align"] not in ("left", "center", "right"):
                    return "align debe ser left, center o right"
            eid = el.get("id")
            # id entra a un set: un dict/lista aquí reventaría con TypeError.
            if eid is not None and not isinstance(eid, str):
                return "id del elemento debe ser texto"
            if eid in vistos:
                return "ids de elementos duplicados"
            if eid is not None:
                vistos.add(eid)
    return None


def _validar_editorial_guia(guia) -> str | None:
    """Valida el test de recomendación de la plantilla Editorial (migración 115).

    Forma: { mostrar, nav, titulo, etiqueta, resultados: [..], opciones: [{nombre, resultado, descripcion}] }.
    Devuelve el mensaje de error, o None si es válido.
    """
    if not isinstance(guia, dict):
        return "editorial_guia debe ser un objeto"
    permitidas = {"mostrar", "nav", "titulo", "etiqueta", "resultados", "opciones"}
    if not set(guia.keys()).issubset(permitidas):
        return "editorial_guia contiene claves no permitidas"
    if "mostrar" in guia and not isinstance(guia["mostrar"], bool):
        return "editorial_guia.mostrar debe ser booleano"
    for campo, maximo in (("nav", 40), ("titulo", 80), ("etiqueta", 60)):
        if campo in guia:
            valor = guia[campo]
            if not isinstance(valor, str) or len(valor.strip()) > maximo:
                return f"editorial_guia.{campo} debe ser texto de hasta {maximo} caracteres"
    if "resultados" in guia:
        resultados = guia["resultados"]
        if not isinstance(resultados, list) or len(resultados) > 8:
            return "editorial_guia.resultados debe ser una lista de hasta 8 elementos"
        for r in resultados:
            if not isinstance(r, str) or not r.strip() or len(r.strip()) > 30:
                return "cada resultado debe ser texto no vacío de hasta 30 caracteres"
    if "opciones" in guia:
        opciones = guia["opciones"]
        if not isinstance(opciones, list) or len(opciones) > 12:
            return "editorial_guia.opciones debe ser una lista de hasta 12 opciones"
        claves_opcion = {"nombre", "resultado", "descripcion"}
        for op in opciones:
            if not isinstance(op, dict) or not set(op.keys()).issubset(claves_opcion):
                return "cada opción del test contiene campos no permitidos"
            for campo, maximo in (("nombre", 80), ("resultado", 40), ("descripcion", 300)):
                valor = op.get(campo, "")
                if not isinstance(valor, str) or len(valor.strip()) > maximo:
                    return f"opción.{campo} debe ser texto de hasta {maximo} caracteres"
            if not str(op.get("nombre") or "").strip():
                return "cada opción del test necesita un nombre"
    return None


def _validar_editorial_sobre(sobre) -> str | None:
    """Valida la sección "Sobre el negocio" de la plantilla Editorial (migración 117).

    Forma: { mostrar, titulo, texto, imagen } donde imagen es '' o una URL https
    de Cloudinary. Se valida aquí (y no solo en el schema Pydantic) porque el
    mismo JSONB entra por el PATCH del gestor, por el MCP y por el snapshot del
    Modo Local: la última barrera no puede depender del camino de entrada.
    Devuelve el mensaje de error, o None si es válido.
    """
    if not isinstance(sobre, dict):
        return "editorial_sobre debe ser un objeto"
    permitidas = {"mostrar", "titulo", "texto", "imagen"}
    if not set(sobre.keys()).issubset(permitidas):
        return "editorial_sobre contiene claves no permitidas"
    if "mostrar" in sobre and not isinstance(sobre["mostrar"], bool):
        return "editorial_sobre.mostrar debe ser booleano"
    for campo, maximo in (("titulo", 80), ("texto", 1200)):
        if campo in sobre:
            valor = sobre[campo]
            if not isinstance(valor, str) or len(valor.strip()) > maximo:
                return f"editorial_sobre.{campo} debe ser texto de hasta {maximo} caracteres"
    if "imagen" in sobre:
        imagen = sobre["imagen"]
        # Reutiliza la regla de Cloudinary: la URL se descarga en el respaldo
        # ZIP y se sirve en el catálogo público (mismo riesgo de SSRF).
        if not isinstance(imagen, str):
            return "editorial_sobre.imagen debe ser texto"
        err = _validar_url_cloudinary(imagen, "editorial_sobre.imagen")
        if err:
            return err
    return None
