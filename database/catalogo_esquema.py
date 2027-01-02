# ==============================================================================
# backend/database/catalogo_esquema.py
# Esquema del snapshot público (tabla catalogo_publicado.data).
#
# El Modo Local publica por delta dos formas de fila:
#   * clave '__config__'  → config pública del catálogo + contacto + orden de
#     categorías (la forma que arma frontend/src/lib/local/repos/catalogo.ts).
#   * cualquier otra clave → UN producto con sus variaciones anidadas.
#
# Antes de este módulo solo se comprobaba `isinstance(data, dict)`:
# _catalogo_desde_snapshot mezclaba CUALQUIER clave dentro de `config` y los
# productos se servían tal cual. Este es el filtro que faltaba:
#
#   * Escritura (validar_fila_delta): si un campo CONOCIDO trae un tipo o valor
#     inválido, el delta se rechaza (422) — es un bug del publicador y hay que
#     verlo. Las claves DESCONOCIDAS se omiten con aviso en el log, para que el
#     frontend pueda añadir un campo nuevo sin bloquear la publicación entera.
#   * Lectura (normalizar_fila_publicada): tolerante. Descarta lo inválido y lo
#     desconocido en vez de romper la página pública: las filas ya guardadas
#     con datos viejos siguen sirviendo.
#
# URLs: solo https de res.cloudinary.com (la misma regla del gestor). El route
# /catalogo/[slug]/opengraph-image hace fetch() del logo, así que un host ajeno
# reabriría ese SSRF a través del catálogo publicado. Una dataURL (foto que el
# cliente no llegó a subir) se OMITE, nunca se sirve: pesaría MBs por visita.
# ==============================================================================

import math
import re

from database.catalogo_reglas import (
    CANASTA_DESTINOS,
    FUENTES_CATALOGO,
    PORTADA_ESTILOS,
    RE_HEX_COLOR,
    _validar_editorial_guia,
    _validar_editorial_sobre,
    _validar_hero_layout,
    _validar_url_cloudinary,
)

# ── Topes del delta ───────────────────────────────────────────────────────────
# Un publish normal sube solo las filas que cambiaron; el tope protege del
# cliente que manda el catálogo entero en cada request (o de un JSON gigante,
# que hoy no tiene tope global de body).
MAX_FILAS_DELTA = 5000   # = MAX_FILAS_TENANT: un catálogo permitido cabe en 1 envío
MAX_FILAS_TENANT = 5000
MAX_BYTES_FILA = 128 * 1024
MAX_BYTES_DELTA = 16 * 1024 * 1024  # < tope global de body (24 MB)
MAX_LARGO_CLAVE = 200  # = tope del nombre de producto en _limpiar_producto
MAX_LARGO_HASH = 64
MAX_IMAGENES = 12
MAX_VARIACIONES = 60
MAX_CATEGORIAS = 10
MAX_PRECIOS = 60
MAX_CATEGORIAS_ORDEN = 300

# ── Campos de la fila '__config__' ────────────────────────────────────────────
# Este conjunto debe coincidir con las claves que devuelve _config_publica()
# (database/catalogo.py): así una clave nueva del path vivo entra sola al
# snapshot y no hay drift que mantener a mano.
_CONFIG_TEXTO = {
    "titulo": 160,
    "subtitulo": 200,
    "anuncio_texto": 300,
    "canasta_mensaje": 300,
    # Categoría destacada de la plantilla Menú (mig 100): vacío = ninguna
    "seccion_destacada": 120,
    # Mensaje de cierre del menú (mig 101): vacío = no se muestra
    "mensaje_cierre": 160,
    # Plantilla Editorial flexible (mig 115)
    "frase_hero": 100,
    "editorial_titulo_catalogo": 60,
    # Diseño a medida de la plantilla personalizada (mig 118): '' = ninguno
    "personalizado_id": 64,
}
_CONFIG_BOOL = {
    "mostrar_precios",
    "mostrar_stock",
    "mostrar_categorias",
    "permitir_descarga",
    "ocultar_agotados",
    "controlar_inventario",
    "banner_mostrar_texto",
    "banner_mostrar_logo",
    "banner_mostrar_redes",
    "canasta_activada",
    # Miniaturas en plantillas tipo carta (mig 118)
    "carta_fotos",
    # Modo "Filas" (mig 121): secciones como carrusel horizontal
    "secciones_filas",
}
_CONFIG_BOOL_NULO = {"agrupar_por_categoria"}  # null = default del render
_CONFIG_CLAVE = {"tema": 32, "template": 32, "hero_estilo": 32}
_CONFIG_URL = {
    "logo",
    "banner_url",
    "banner_url_movil",
    "fondo_url",
    "hero_url",
    "hero_url_movil",
    "portada_logo_url",
}
_CONFIG_COLOR = {"banner_texto_color", "fondo_color", "hero_color"}
_CONFIG_ENTERO = {
    "columnas_movil": (1, 4),
    "fondo_opacidad": (0, 100),
    "hero_opacidad": (0, 100),
}
_CONFIG_ENUM = {
    "fuente": FUENTES_CATALOGO,
    "fondo_modo": ("cover", "repeat"),
    "canasta_destino": CANASTA_DESTINOS,
    # Portada de las plantillas full-page (mig 120)
    "portada_estilo": PORTADA_ESTILOS,
}
_CONFIG_ESPECIAL = {"relacion_imagen", "hero_layout", "editorial_guia", "editorial_sobre"}

CAMPOS_CONFIG = frozenset(
    set(_CONFIG_TEXTO)
    | _CONFIG_BOOL
    | _CONFIG_BOOL_NULO
    | set(_CONFIG_CLAVE)
    | _CONFIG_URL
    | _CONFIG_COLOR
    | set(_CONFIG_ENTERO)
    | set(_CONFIG_ENUM)
    | _CONFIG_ESPECIAL
)

# Contacto público (migración 043) y orden manual de categorías: viajan en la
# fila '__config__' pero NO son claves de la config.
CONTACTO_CAMPOS = (
    "telefono", "correo", "instagram", "facebook", "tiktok", "sitio_web", "maps",
)
CAMPOS_FILA_CONFIG = CAMPOS_CONFIG | {
    "contacto",
    "orden_categorias",
    "categorias_meta",
    "categorias_padre",
}

# ── Campos de la fila de producto ─────────────────────────────────────────────
CAMPOS_VARIACION = frozenset({"id", "nombre", "precio", "foto", "tamano_cm", "stock"})
CAMPOS_PRECIO = frozenset({"precio", "stock"})
CAMPOS_PRODUCTO = frozenset({
    "producto", "descripcion", "imagen", "sufijo_precio", "tamano_cm", "tipo_producto",
    "precio_venta", "precio_min", "precio_max", "stock_total", "categoria",
    "imagenes", "variaciones", "precios", "orden_catalogo",
})
TIPOS_PRODUCTO = ("stock", "servicio", "compuesto")


class ErrorFila(ValueError):
    """Fila del delta fuera de esquema. El mensaje se devuelve al cliente."""


class _Revision:
    """Acumula lo descartado y, en modo escritura, corta al primer error.

    Lectura: nunca lanza; lo inválido simplemente no se sirve.
    """

    def __init__(self, estricto: bool):
        self.estricto = estricto
        self.descartes: dict[str, str] = {}

    def descartar(self, campo: str, motivo: str) -> None:
        """Valor inválido en un campo CONOCIDO: error de escritura."""
        self.descartes[campo] = motivo
        if self.estricto:
            raise ErrorFila(f"{campo}: {motivo}")

    def omitir(self, campo: str, motivo: str = "campo no publicado") -> None:
        """Clave DESCONOCIDA (o foto sin subir): se descarta sin romper nada."""
        self.descartes[campo] = motivo


# ── Primitivas ────────────────────────────────────────────────────────────────
def _texto(valor, maximo: int) -> str | None:
    if not isinstance(valor, str):
        return None
    valor = valor.strip()
    if len(valor) > maximo:
        return None
    # Caracteres de control invisibles: no aportan y ensucian el HTML público.
    if any(ord(c) < 32 and c not in "\n\t" for c in valor):
        return None
    return valor


def _clave(valor, maximo: int) -> str | None:
    if not isinstance(valor, str):
        return None
    valor = valor.strip()
    if not (1 <= len(valor) <= maximo):
        return None
    return valor if re.fullmatch(r"[a-z0-9_-]+", valor) else None


def _entero(valor, minimo: int, maximo: int) -> int | None:
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        n = valor
    elif isinstance(valor, float):
        if not math.isfinite(valor) or valor != int(valor):
            return None
        n = int(valor)
    else:
        return None
    return n if minimo <= n <= maximo else None


def _decimal(valor, maximo: float = 1_000_000_000.0) -> float | None:
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        if valor < 0 or valor > maximo:
            return None
        return float(valor)
    if isinstance(valor, float):
        if not math.isfinite(valor) or valor < 0 or valor > maximo:
            return None
        return valor
    return None


def _url(valor) -> tuple[str | None, str | None]:
    """('', None) válida; (None, motivo) inválida."""
    if not isinstance(valor, str):
        return None, "debe ser una URL"
    valor = valor.strip()
    if valor == "":
        return "", None
    if len(valor) > 600:
        return None, "URL demasiado larga"
    if valor[:5].lower() == "data:":
        return None, "dataURL sin subir (sube la foto antes de publicar)"
    if _validar_url_cloudinary(valor, "url"):
        return None, "debe ser una URL https de res.cloudinary.com"
    return valor, None


def _url_campo(rev: _Revision, campo: str, valor) -> str | None:
    """Normaliza una URL. Una dataURL se omite (nunca es fatal): el catálogo se
    publica sin esa foto y el cliente la sube en el siguiente publish."""
    limpio, motivo = _url(valor)
    if motivo is None:
        return limpio
    if motivo.startswith("dataURL"):
        rev.omitir(campo, motivo)
        return ""
    rev.descartar(campo, motivo)
    return None


def _color(valor) -> str | None:
    if valor is None:
        return ""
    if not isinstance(valor, str) or not (valor == "" or RE_HEX_COLOR.match(valor)):
        return None
    return valor


def _proporcion(valor) -> str | None:
    if not isinstance(valor, str):
        return None
    return valor if re.fullmatch(r"\d{1,2}:\d{1,2}", valor.strip()) else None


# ── Filas ─────────────────────────────────────────────────────────────────────
def _limpiar_contacto(valor, rev: _Revision) -> dict | None:
    if not isinstance(valor, dict):
        rev.descartar("contacto", "debe ser un objeto")
        return None
    for campo in valor:
        if campo not in CONTACTO_CAMPOS:
            rev.omitir(f"contacto.{campo}")
    limpio = {}
    for campo in CONTACTO_CAMPOS:
        if campo not in valor:
            continue
        texto = _texto(valor[campo], 200)
        if texto is None:
            rev.descartar(f"contacto.{campo}", "texto inválido o de más de 200 caracteres")
            continue
        limpio[campo] = texto
    return limpio


def _limpiar_orden_categorias(valor, rev: _Revision) -> dict | None:
    if not isinstance(valor, dict):
        rev.descartar("orden_categorias", "debe ser un objeto")
        return None
    if len(valor) > MAX_CATEGORIAS_ORDEN:
        rev.descartar(
            "orden_categorias", f"demasiadas categorías (máximo {MAX_CATEGORIAS_ORDEN})"
        )
        return None
    limpio = {}
    for nombre, orden in valor.items():
        nombre_ok = _texto(nombre, 100)
        orden_ok = _entero(orden, 0, 100_000)
        if not nombre_ok or orden_ok is None:
            rev.descartar(
                "orden_categorias", "cada categoría necesita nombre (máx. 100) y orden numérico"
            )
            return None
        limpio[nombre_ok] = orden_ok
    return limpio


def _limpiar_categorias_meta(valor, rev: _Revision) -> dict | None:
    """Títulos públicos y notas por categoría (migración 101) del snapshot."""
    if not isinstance(valor, dict):
        rev.descartar("categorias_meta", "debe ser un objeto")
        return None
    if len(valor) > MAX_CATEGORIAS_ORDEN:
        rev.descartar("categorias_meta", f"demasiadas categorías (máximo {MAX_CATEGORIAS_ORDEN})")
        return None
    limpio = {}
    for nombre, meta in valor.items():
        nombre_ok = _texto(nombre, 100)
        if not nombre_ok or not isinstance(meta, dict):
            rev.descartar("categorias_meta", "cada categoría debe tener nombre y un objeto de textos")
            return None
        for clave in meta:
            if clave not in ("titulo", "nota"):
                rev.omitir(f"categorias_meta.{nombre_ok}.{clave}")
        titulo = _texto(meta.get("titulo", ""), 80)
        nota = _texto(meta.get("nota", ""), 1200)
        if titulo is None or nota is None:
            rev.descartar("categorias_meta", "título (máx. 80) o nota (máx. 1200) inválidos")
            return None
        if titulo or nota:
            limpio[nombre_ok] = {"titulo": titulo, "nota": nota}
    return limpio


def _limpiar_categorias_padre(valor, rev: _Revision) -> dict | None:
    """Mapa subsección → sección padre (migración 110) del snapshot."""
    if not isinstance(valor, dict):
        rev.descartar("categorias_padre", "debe ser un objeto")
        return None
    if len(valor) > MAX_CATEGORIAS_ORDEN:
        rev.descartar("categorias_padre", f"demasiadas categorías (máximo {MAX_CATEGORIAS_ORDEN})")
        return None
    limpio = {}
    for hija, padre in valor.items():
        hija_ok = _texto(hija, 100)
        padre_ok = _texto(padre, 100)
        if not hija_ok or not padre_ok or hija_ok == padre_ok:
            rev.descartar("categorias_padre", "cada subsección necesita nombre de hija y padre válidos")
            return None
        limpio[hija_ok] = padre_ok
    return limpio


def _limpiar_config(data: dict, rev: _Revision) -> dict:
    for campo in data:
        if campo not in CAMPOS_FILA_CONFIG:
            rev.omitir(campo)

    # null = "sin override": el default sale de catalogo_config (el publicador
    # local mezcla la config de la nube, donde varias columnas son NULL). Se
    # omite en vez de rechazar; agrupar_por_categoria sí admite null explícito.
    data = {
        campo: valor
        for campo, valor in data.items()
        if valor is not None or campo in _CONFIG_BOOL_NULO
    }

    limpio: dict = {}

    for campo, maximo in _CONFIG_TEXTO.items():
        if campo in data:
            texto = _texto(data[campo], maximo)
            if texto is None:
                rev.descartar(campo, f"texto inválido o de más de {maximo} caracteres")
            else:
                limpio[campo] = texto

    for campo in _CONFIG_BOOL:
        if campo in data:
            if isinstance(data[campo], bool):
                limpio[campo] = data[campo]
            else:
                rev.descartar(campo, "debe ser booleano")

    for campo in _CONFIG_BOOL_NULO:
        if campo in data:
            valor = data[campo]
            if valor is None or isinstance(valor, bool):
                limpio[campo] = valor
            else:
                rev.descartar(campo, "debe ser booleano o null")

    for campo, maximo in _CONFIG_CLAVE.items():
        if campo in data:
            texto = _clave(data[campo], maximo)
            if texto is None:
                rev.descartar(campo, "debe ser una clave corta (a-z, 0-9, - o _)")
            else:
                limpio[campo] = texto

    for campo, (minimo, maximo) in _CONFIG_ENTERO.items():
        if campo in data:
            n = _entero(data[campo], minimo, maximo)
            if n is None:
                rev.descartar(campo, f"debe ser un entero entre {minimo} y {maximo}")
            else:
                limpio[campo] = n

    for campo in _CONFIG_URL:
        if campo in data:
            limpio[campo] = _url_campo(rev, campo, data[campo])

    for campo in _CONFIG_COLOR:
        if campo in data:
            color = _color(data[campo])
            if color is None:
                rev.descartar(campo, "debe ser un color hex #RRGGBB o vacío")
            else:
                limpio[campo] = color

    for campo, permitidos in _CONFIG_ENUM.items():
        if campo in data:
            if data[campo] in permitidos:
                limpio[campo] = data[campo]
            else:
                rev.descartar(campo, "valor no reconocido")

    if "relacion_imagen" in data:
        proporcion = _proporcion(data["relacion_imagen"])
        if proporcion is None:
            rev.descartar("relacion_imagen", "debe tener la forma ancho:alto (ej. 1:1 o 4:5)")
        else:
            limpio["relacion_imagen"] = proporcion

    if "hero_layout" in data:
        error = _validar_hero_layout(data["hero_layout"])
        if error:
            rev.descartar("hero_layout", error)
        else:
            limpio["hero_layout"] = data["hero_layout"]

    if "editorial_guia" in data:
        error = _validar_editorial_guia(data["editorial_guia"])
        if error:
            rev.descartar("editorial_guia", error)
        else:
            limpio["editorial_guia"] = data["editorial_guia"]

    if "editorial_sobre" in data:
        error = _validar_editorial_sobre(data["editorial_sobre"])
        if error:
            rev.descartar("editorial_sobre", error)
        else:
            limpio["editorial_sobre"] = data["editorial_sobre"]

    if "contacto" in data:
        contacto = _limpiar_contacto(data["contacto"], rev)
        if contacto is not None:
            limpio["contacto"] = contacto

    if "orden_categorias" in data:
        orden = _limpiar_orden_categorias(data["orden_categorias"], rev)
        if orden is not None:
            limpio["orden_categorias"] = orden

    if "categorias_meta" in data:
        meta = _limpiar_categorias_meta(data["categorias_meta"], rev)
        if meta is not None:
            limpio["categorias_meta"] = meta

    if "categorias_padre" in data:
        padres = _limpiar_categorias_padre(data["categorias_padre"], rev)
        if padres is not None:
            limpio["categorias_padre"] = padres

    return limpio


def _limpiar_variaciones(valor, rev: _Revision) -> list | None:
    if not isinstance(valor, list):
        rev.descartar("variaciones", "debe ser una lista")
        return None
    if len(valor) > MAX_VARIACIONES:
        rev.descartar("variaciones", f"máximo {MAX_VARIACIONES} variaciones por producto")
        return None

    salida = []
    for i, variacion in enumerate(valor):
        etiqueta = f"variaciones[{i}]"
        if not isinstance(variacion, dict):
            rev.descartar(etiqueta, "debe ser un objeto")
            continue
        for campo in variacion:
            if campo not in CAMPOS_VARIACION:
                rev.omitir(f"{etiqueta}.{campo}")

        vid = _texto(variacion.get("id"), 80)
        nombre = _texto(variacion.get("nombre"), 120)
        precio = _decimal(variacion.get("precio", 0))
        stock = _decimal(variacion.get("stock", 0))
        if not vid or not nombre:
            rev.descartar(etiqueta, "necesita id y nombre")
            continue
        if precio is None or stock is None:
            rev.descartar(etiqueta, "precio y stock deben ser números ≥ 0")
            continue

        tamano = variacion.get("tamano_cm")
        if tamano is not None:
            tamano = _decimal(tamano, 100_000)
            if tamano is None or tamano <= 0:
                rev.descartar(f"{etiqueta}.tamano_cm", "debe ser un número mayor que 0")
                continue

        salida.append({
            "id": vid,
            "nombre": nombre,
            "precio": precio,
            "foto": _url_campo(rev, f"{etiqueta}.foto", variacion.get("foto", "")) or "",
            "tamano_cm": tamano,
            "stock": stock,
        })
    return salida


def _limpiar_precios(valor, rev: _Revision) -> list | None:
    """Desglose por precio (path vivo del catálogo). El publicador local aún no
    lo manda, pero si llega debe cumplir la misma forma."""
    if not isinstance(valor, list):
        rev.descartar("precios", "debe ser una lista")
        return None
    if len(valor) > MAX_PRECIOS:
        rev.descartar("precios", f"máximo {MAX_PRECIOS} precios por producto")
        return None
    salida = []
    for i, tramo in enumerate(valor):
        if not isinstance(tramo, dict):
            rev.descartar(f"precios[{i}]", "debe ser un objeto")
            continue
        for campo in tramo:
            if campo not in CAMPOS_PRECIO:
                rev.omitir(f"precios[{i}].{campo}")
        precio = _decimal(tramo.get("precio", 0))
        stock = _decimal(tramo.get("stock", 0))
        if precio is None or stock is None:
            rev.descartar(f"precios[{i}]", "precio y stock deben ser números ≥ 0")
            continue
        salida.append({"precio": precio, "stock": stock})
    return salida


def _limpiar_producto(data: dict, rev: _Revision) -> dict | None:
    """Fila de producto. Devuelve None solo si no trae nombre (lectura)."""
    for campo in data:
        if campo not in CAMPOS_PRODUCTO:
            rev.omitir(campo)

    producto = _texto(data.get("producto"), 200)
    if not producto:
        rev.descartar("producto", "falta el nombre del producto")
        return None
    limpio: dict = {"producto": producto}

    for campo, maximo in (("descripcion", 4000), ("sufijo_precio", 24)):
        if campo in data:
            texto = _texto(data[campo], maximo)
            if texto is None:
                rev.descartar(campo, f"texto inválido o de más de {maximo} caracteres")
            else:
                limpio[campo] = texto

    if "tipo_producto" in data:
        if data["tipo_producto"] in TIPOS_PRODUCTO:
            limpio["tipo_producto"] = data["tipo_producto"]
        else:
            rev.descartar("tipo_producto", "debe ser stock, servicio o compuesto")

    for campo in ("precio_venta", "precio_min", "precio_max", "stock_total"):
        if campo in data:
            numero = _decimal(data[campo])
            if numero is None:
                rev.descartar(campo, "debe ser un número finito mayor o igual a 0")
            else:
                limpio[campo] = numero

    if "orden_catalogo" in data:
        if data["orden_catalogo"] is None:
            limpio["orden_catalogo"] = None
        else:
            orden = _entero(data["orden_catalogo"], 0, 1_000_000)
            if orden is None:
                rev.descartar("orden_catalogo", "debe ser un entero mayor o igual a 0 o null")
            else:
                limpio["orden_catalogo"] = orden

    if "tamano_cm" in data:
        tamano = data["tamano_cm"]
        if tamano is None:
            limpio["tamano_cm"] = None
        else:
            tamano = _decimal(tamano, 100_000)
            if tamano is None or tamano <= 0:
                rev.descartar("tamano_cm", "debe ser un número mayor que 0 o null")
            else:
                limpio["tamano_cm"] = tamano

    if "imagen" in data:
        limpio["imagen"] = _url_campo(rev, "imagen", data["imagen"])

    if "imagenes" in data:
        imagenes = data["imagenes"]
        if not isinstance(imagenes, list):
            rev.descartar("imagenes", "debe ser una lista de URLs")
        elif len(imagenes) > MAX_IMAGENES * 2:
            rev.descartar("imagenes", f"máximo {MAX_IMAGENES} fotos por producto")
        else:
            urls: list[str] = []
            for i, valor in enumerate(imagenes):
                url = _url_campo(rev, f"imagenes[{i}]", valor) or ""
                if url and url not in urls:
                    urls.append(url)
            limpio["imagenes"] = urls

    if "categoria" in data:
        categoria = data["categoria"]
        if not isinstance(categoria, list) or len(categoria) > MAX_CATEGORIAS:
            rev.descartar("categoria", f"debe ser una lista de hasta {MAX_CATEGORIAS} categorías")
        else:
            nombres: list[str] = []
            validas = True
            for nombre in categoria:
                texto = _texto(nombre, 60)
                if texto is None:
                    rev.descartar(
                        "categoria", "cada categoría debe ser texto de hasta 60 caracteres"
                    )
                    validas = False
                    break
                if texto and texto not in nombres:
                    nombres.append(texto)
            if validas:
                limpio["categoria"] = nombres

    if "variaciones" in data:
        variaciones = _limpiar_variaciones(data["variaciones"], rev)
        if variaciones is not None:
            limpio["variaciones"] = variaciones

    if "precios" in data:
        precios = _limpiar_precios(data["precios"], rev)
        if precios is not None:
            limpio["precios"] = precios

    return limpio


# ── API pública del módulo ────────────────────────────────────────────────────
def validar_fila_delta(clave: str, data: dict) -> tuple[dict, dict]:
    """Fila del delta lista para guardar, o ErrorFila si un campo conocido es
    inválido. Devuelve (data_limpia, {campo: motivo_de_lo_descartado}).

    Las claves desconocidas NO bloquean el publish: se omiten y se devuelven en
    el segundo valor para que el router las deje en el log.
    """
    rev = _Revision(estricto=True)
    limpio = (
        _limpiar_config(data, rev) if clave == "__config__"
        else _limpiar_producto(data, rev)
    )
    if limpio is None:
        raise ErrorFila("La fila no trae un producto válido.")
    if clave != "__config__" and limpio["producto"] != clave:
        raise ErrorFila("La clave de la fila no coincide con el nombre del producto.")
    return limpio, rev.descartes


def normalizar_fila_publicada(clave: str, data) -> dict | None:
    """Versión tolerante para servir: descarta lo inválido/desconocido y
    devuelve None si la fila ya no sirve (p. ej. producto sin nombre)."""
    if not isinstance(data, dict):
        return None
    rev = _Revision(estricto=False)
    limpio = (
        _limpiar_config(data, rev) if clave == "__config__"
        else _limpiar_producto(data, rev)
    )
    if clave == "__config__":
        # {} es válido: los valores por defecto vienen de _config_publica().
        return limpio
    return limpio if limpio and "producto" in limpio else None
