# ==============================================================================
# backend/database/mcp_imagenes.py
# Adjuntar imágenes a productos desde el conector MCP (claves nivel 3).
#
# El agente (Muse) recibe/produce imágenes como base64; el gestor NO puede
# exigirle que las comprima antes. Este módulo:
#   1. Decodifica el base64 (acepta data URL "data:image/...;base64,..." o
#      base64 puro, con o sin saltos de línea).
#   2. Pasa la imagen por el MISMO reductor de peso que el frontend:
#      reescala a máx. 1600 px y re-comprime a JPEG progresivo (~80 KB-900 KB)
#      antes de tocar Cloudinary. Si Pillow no puede procesarla, entrega los
#      bytes originales y la validación de magic bytes de imagenes.py decide.
#   3. ENCAJA la imagen a la proporción que usa el catálogo del tenant
#      (relacion_imagen: 1:1 o 4:5) — el default 'marco' sube la imagen
#      COMPLETA y rellena el lado corto con blanco/negro/rojo, igual que el
#      recorte manual del frontend; 'recorte' llena el marco recortando el
#      centro y 'libre' deja la foto tal cual. Sin encaje el catálogo
#      letterbox-ea la foto contra el fondo del tema y se ven franjas raras.
#   4. Reutiliza el pipeline REAL de subida (database/imagenes.py):
#      subir_foto() para la principal y subir_imagen_extra() para la galería
#      que ya validan magic bytes, cuota de almacenamiento (071),
#      límite de 5 fotos y sincronizan productos.imagen con la galería.
#   5. Cada adjunto queda en el Historial con origen 'agente_ia'.
#
# Rol Diseñador (081): además de adjuntar, gestiona las fotos existentes:
#   - config_catalogo: proporción/tema/fondo del catálogo para que las fotos
#     que genera el agente encajen con el look del negocio.
#   - eliminar: quita una foto de la galería o la principal (con promoción
#     automática de la siguiente).
#   - reordenar: define el orden de la galería (la primera pasa a principal).
#
# Efecto directo (sin borrador→confirmar): adjuntar una foto no corrompe
# datos de negocio; el límite de defensa es la cuota de escrituras diarias
# de la clave (contada en server.py antes de llamar aquí) y la cuota de
# almacenamiento del tenant.
# ==============================================================================

import base64
import io
import re

from database.actividad import registrar_actividad
from database.catalogo_reglas import (
    PORTADA_ESTILOS,
    RE_PERSONALIZADO_ID,
    RELACIONES_IMAGEN,
    _validar_editorial_guia,
    _validar_editorial_sobre,
)
from database.conexion import query
from database.imagenes import (
    asignar_foto_principal,
    eliminar_imagen_extra,
    quitar_foto_principal,
    reordenar_imagenes,
    subir_foto,
    subir_imagen_extra,
)

# Límite de ENTRADA (bytes decodificados): las fotos de agentes suelen pesar
# 1-2 MB; 10 MB ya es abuso y protege la memoria del server (Render).
MAX_ENTRADA_BYTES = 10 * 1024 * 1024

# base64 ocupa ~4/3 de los bytes que decodifica. Se acota el TEXTO antes de
# decodificar: así una cadena gigante se rechaza sin reservar su decodificado
# (un base64 de 500 MB no llega a `b64decode`).
MAX_ENTRADA_TEXTO = (MAX_ENTRADA_BYTES * 4) // 3 + 4

# Objetivo de salida del reductor: mismo espíritu que el frontend (~80 KB) pero
# sin sacrificar calidad de publicación: se escala la calidad hasta caber.
MAX_SALIDA_KB = 900

_RE_DATA_URL = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,", re.IGNORECASE)


def _decodificar_imagen(valor) -> tuple[bytes | None, str]:
    """
    Decodifica el campo del agente. Devuelve (bytes, mensaje_error).
    bytes es None SOLO cuando hay error (con mensaje orientado al agente).
    """
    if valor is None or not isinstance(valor, str) or not valor.strip():
        return None, "Falta la imagen: envía 'imagen_base64' con el archivo en base64."
    texto = valor.strip()
    texto = _RE_DATA_URL.sub("", texto)      # data:image/png;base64,XXXX → XXXX
    texto = re.sub(r"\s+", "", texto)        # el base64 de los LLMs suele venir con saltos
    if len(texto) > MAX_ENTRADA_TEXTO:
        return None, (
            "La imagen es demasiado grande: el base64 supera el equivalente a "
            "10 MB. El gestor la reduce de peso automáticamente."
        )
    try:
        contenido = base64.b64decode(texto, validate=True)
    except Exception:
        return None, (
            "'imagen_base64' no es un base64 válido. Envía el archivo de la "
            "imagen codificado en base64 (o una data URL 'data:image/...;base64,...')."
        )
    if not contenido:
        return None, "La imagen decodificada está vacía (0 bytes)."
    if len(contenido) > MAX_ENTRADA_BYTES:
        return None, (
            f"La imagen es demasiado grande ({len(contenido) / 1024 / 1024:.1f} MB). "
            "El máximo de entrada es 10 MB; el gestor la reduce de peso automáticamente."
        )
    return contenido, ""


def _comprimir_imagen(contenido: bytes) -> bytes:
    """
    El reductor de peso para fotos de agentes (el frontend comprime en el
    navegador; aquí el server hace ese papel). Reescala a 1600 px de lado
    mayor, aplana transparencias sobre blanco y re-comprime a JPEG bajando la
    calidad hasta caber en MAX_SALIDA_KB. Devuelve el original si queda más
    ligero que el comprimido, o si Pillow no puede procesarlo (HEIC sin
    plugin, GIF animado...) — la validación de magic bytes de imagenes.py
    sigue siendo la última red.
    """
    try:
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(contenido))
        img = ImageOps.exif_transpose(img) or img   # respeta la orientación EXIF
        if img.mode != "RGB":
            if img.mode in ("RGBA", "LA", "P"):
                plano = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                plano.paste(rgba, mask=rgba.getchannel("A"))
                img = plano
            else:
                img = img.convert("RGB")
        if max(img.size) > 1600:
            img.thumbnail((1600, 1600))

        mejor: bytes | None = None
        for calidad in (85, 80, 70, 60):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=calidad, optimize=True)
            mejor = buf.getvalue()
            if len(mejor) <= MAX_SALIDA_KB * 1024:
                break
        if mejor and len(mejor) < len(contenido):
            return mejor
    except Exception as e:
        # Reducción best-effort: sin Pillow o con formato exótico, seguimos
        # con los bytes originales.
        print(f"[MCP] No se pudo reducir la imagen del agente: {type(e).__name__}: {e}")
    return contenido


# Colores de relleno del marco (mismos tonos que el tema del catálogo ofrece).
_COLORES_MARCO = {
    "blanco": (255, 255, 255),
    "negro": (0, 0, 0),
    "rojo": (229, 57, 53),
}


def _relacion_del_tenant(tenant_id: str) -> tuple[int, int]:
    """
    Proporción con la que el catálogo de ESTE tenant muestra las fotos
    (catalogo_config.relacion_imagen, migración 024: '1:1' default o '4:5').
    Si el dueño cambia el catálogo a 4:5, las fotos del agente se adaptan
    solas. Best-effort: ante cualquier duda devuelve 1:1.
    """
    try:
        filas = query(
            "SELECT relacion_imagen FROM catalogo_config WHERE tenant_id = %s",
            (tenant_id,),
        )
        valor = ((filas[0].get("relacion_imagen") if filas else "") or "1:1").strip()
    except Exception as e:
        print(f"[MCP] No se pudo leer relacion_imagen del tenant: {e}")
        valor = "1:1"
    m = re.match(r"^(\d{1,2})\s*:\s*(\d{1,2})$", valor)
    if not m:
        return 1, 1
    ancho, alto = int(m.group(1)), int(m.group(2))
    if ancho <= 0 or alto <= 0:
        return 1, 1
    return ancho, alto


def _encajar_imagen(contenido: bytes, encaje: str, fondo: str, relacion: tuple[int, int]) -> bytes:
    """
    Encaja la imagen a la proporción del catálogo (el papel que hace el
    ImageCropperModal en la subida manual):
      - 'marco'   → la imagen COMPLETA, rellenando el lado corto con el color
                    de fondo (ImageOps.pad): nunca corta nada del producto.
      - 'recorte' → llena el marco recortando el centro (ImageOps.fit): puede
                    cortar bordes, útil cuando el producto ocupa toda la escena.
    El lado mayor del lienzo = el de la foto (máx. 1600), así una foto chica
    NUNCA se escala hacia arriba (se pierde nitidez y pesa más). Tras el
    encaje re-comprime a JPEG porque el marco agrandó el lienzo. Best-effort:
    si Pillow falla, devuelve los bytes tal cual llegaron.
    """
    if encaje not in ("marco", "recorte"):
        return contenido
    try:
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(contenido))
        img = ImageOps.exif_transpose(img) or img
        if img.mode != "RGB":
            if img.mode in ("RGBA", "LA", "P"):
                plano = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                plano.paste(rgba, mask=rgba.getchannel("A"))
                img = plano
            else:
                img = img.convert("RGB")

        ancho_r, alto_r = relacion
        # El lado mayor del lienzo: en 'marco' es el de la foto (se RELLENA el
        # corto, nunca se escala hacia arriba); en 'recorte' es el lado corto
        # de la foto (se CORTA el sobrante, tampoco se escala hacia arriba).
        lado = min(1600, max(img.size) if encaje == "marco" else min(img.size))
        if ancho_r >= alto_r:
            tamano = (lado, max(1, round(lado * alto_r / ancho_r)))
        else:
            tamano = (max(1, round(lado * ancho_r / alto_r)), lado)

        if encaje == "marco":
            img = ImageOps.pad(img, tamano, color=_COLORES_MARCO.get(fondo, _COLORES_MARCO["blanco"]))
        else:
            img = ImageOps.fit(img, tamano)

        mejor: bytes | None = None
        for calidad in (85, 80, 70, 60):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=calidad, optimize=True)
            mejor = buf.getvalue()
            if len(mejor) <= MAX_SALIDA_KB * 1024:
                break
        return mejor or contenido
    except Exception as e:
        print(f"[MCP] No se pudo encajar la imagen del agente: {type(e).__name__}: {e}")
        return contenido


def _producto_del_tenant(tenant_id: str, producto_id: int) -> tuple[int | None, str]:
    """
    Verifica que el producto exista, sea del tenant y sea un producto FÍSICO
    activo (mismo alcance que crear/editar por MCP: servicios y compuestos
    quedan fuera). Devuelve (producto_nombre, error).
    """
    filas = query(
        "SELECT Producto AS producto FROM productos WHERE id = %s AND tenant_id = %s "
        "AND Estado = 'Activo' AND tipo_producto = 'stock'",
        (producto_id, tenant_id),
    )
    if not filas:
        return None, f"No existe un producto físico activo con id {producto_id}."
    return filas[0]["producto"], ""


def adjuntar(
    tenant_id: str, producto_id: int, imagen_b64, destino: str,
    encaje: str = "marco", fondo: str = "blanco",
) -> dict:
    """
    Adjunta una imagen (base64) a un producto. destino:
      - 'principal' → reemplaza/asigna la foto principal (productos.imagen).
      - 'galeria'   → agrega una imagen extra (máx. 5 fotos).
    encaje:
      - 'marco' (default) → la imagen COMPLETA rellenando el lado corto con
        'fondo' (blanco/negro/rojo) hasta la proporción del catálogo del
        tenant: el equivalente exacto del recorte manual del frontend.
      - 'recorte' → llena el marco recortando el centro.
      - 'libre' → la foto tal cual (sin marco).
    Devuelve dicts tipo MCP: {...} en éxito o {"error": ...}.

    'principal' replica el flujo humano COMPLETO (upload + PATCH): subir_foto
    solo manda la imagen a Cloudinary y devuelve la ruta — quien guarda la URL
    en productos.imagen y sincroniza la galería es asignar_foto_principal.
    Sin ese paso la foto quedaba huérfana en Cloudinary y la primera imagen
    de galería terminaba tomando el slot 1 y pisando la principal (bug de la
    Kuromi: 'la de frente se volvió la principal y la de estudio se perdió').
    """
    try:
        producto_id = int(producto_id)
    except (TypeError, ValueError):
        return {"error": "El 'producto_id' debe ser un número."}

    destino = (destino or "principal").strip().lower()
    if destino not in ("principal", "galeria"):
        return {"error": "destino inválido: usa 'principal' o 'galeria'."}

    encaje = (encaje or "marco").strip().lower()
    if encaje not in ("marco", "recorte", "libre"):
        return {"error": "encaje inválido: usa 'marco' (imagen completa con relleno), 'recorte' o 'libre'."}

    fondo = (fondo or "blanco").strip().lower()
    if fondo not in _COLORES_MARCO:
        return {"error": "fondo inválido: usa 'blanco', 'negro' o 'rojo'."}

    contenido, error = _decodificar_imagen(imagen_b64)
    if error:
        return {"error": error}

    producto_nombre, error = _producto_del_tenant(tenant_id, producto_id)
    if error:
        return {"error": error}

    contenido = _comprimir_imagen(contenido)
    if encaje in ("marco", "recorte"):
        contenido = _encajar_imagen(contenido, encaje, fondo, _relacion_del_tenant(tenant_id))

    if destino == "principal":
        resultado = subir_foto(producto_nombre, contenido, tenant_id)
    else:
        resultado = subir_imagen_extra(producto_nombre, contenido, None, tenant_id)

    if not isinstance(resultado, dict) or not resultado.get("ok"):
        mensaje = (resultado or {}).get("mensaje") if isinstance(resultado, dict) else None
        return {"error": mensaje or "No se pudo adjuntar la imagen."}

    url = resultado.get("url") or resultado.get("ruta") or ""

    if destino == "principal":
        # Segundo paso del flujo humano: GUARDAR la URL en la BD. Sin esto la
        # foto solo existe en Cloudinary y el producto sigue "sin foto" —
        # la primera galería que llegue después pisaría la principal.
        asignacion = asignar_foto_principal(producto_id, url, tenant_id)
        if not isinstance(asignacion, dict) or not asignacion.get("ok"):
            mensaje = asignacion.get("mensaje") if isinstance(asignacion, dict) else None
            return {"error": mensaje or "No se pudo asignar la foto principal."}
    respuesta = {
        "ok": True,
        "producto_id": producto_id,
        "destino": destino,
        "url": url,
        "nota": "La imagen ya está en el producto y pasó por el reductor de peso del gestor.",
    }
    if resultado.get("aviso"):
        respuesta["aviso"] = resultado["aviso"]
    if destino == "galeria" and resultado.get("orden") is not None:
        respuesta["orden"] = resultado["orden"]

    try:
        registrar_actividad(
            tenant_id, "producto", "producto", "editar",
            resumen=(
                f"El agente IA adjuntó una foto a {producto_nombre} "
                f"({'principal' if destino == 'principal' else 'galería'})"
            ),
            entidad_id=producto_id,
            detalle={"origen": "agente_ia", "destino": destino, "url": url},
        )
    except Exception:
        pass  # el historial nunca bloquea la operación

    return respuesta


def config_catalogo(tenant_id: str) -> dict:
    """
    Configuración VISUAL del catálogo del tenant (rol Diseñador): el agente
    la consulta ANTES de generar/adjuntar fotos para respetar la proporción
    y el look del negocio. Devuelve dict tipo MCP con los campos que importan
    a las fotos; faltantes con defaults seguros (1:1).
    """
    try:
        filas = query(
            "SELECT titulo AS titulo, tema AS tema, fondo_color AS fondo_color, "
            "relacion_imagen AS relacion_imagen, "
            "COALESCE(template, 'grid-clasico') AS template, "
            "COALESCE(mostrar_precios, true) AS mostrar_precios, "
            "COALESCE(mostrar_stock, true) AS mostrar_stock, "
            "COALESCE(mostrar_categorias, true) AS mostrar_categorias, "
            "COALESCE(agrupar_por_categoria, false) AS agrupar_por_categoria, "
            "COALESCE(columnas_movil, 2) AS columnas_movil, "
            "COALESCE(ocultar_agotados, false) AS ocultar_agotados, "
            "COALESCE(activo, false) AS activo, "
            "COALESCE(canasta_activada, false) AS canasta_activada, "
            "COALESCE(canasta_destino, 'whatsapp') AS canasta_destino, "
            "COALESCE(canasta_mensaje, '') AS canasta_mensaje, "
            "COALESCE(seccion_destacada, '') AS seccion_destacada, "
            "COALESCE(mensaje_cierre, '') AS mensaje_cierre, "
            "COALESCE(frase_hero, '') AS frase_hero, "
            "COALESCE(editorial_titulo_catalogo, '') AS editorial_titulo_catalogo, "
            "COALESCE(editorial_guia, '{}'::jsonb) AS editorial_guia, "
            "COALESCE(editorial_sobre, '{}'::jsonb) AS editorial_sobre, "
            "COALESCE(personalizado_id, '') AS personalizado_id, "
            "COALESCE(carta_fotos, false) AS carta_fotos "
            "FROM catalogo_config WHERE tenant_id = %s LIMIT 1",
            (tenant_id,),
        )
    except Exception as e:
        print(f"[MCP] config_catalogo fallo: {type(e).__name__}: {e}")
        return {"error": "No se pudo leer la configuración del catálogo."}

    if not filas:
        return {
            "ok": True,
            "titulo": "",
            "tema": "",
            "fondo_color": "",
            "relacion_imagen": "1:1",
            "orientacion": "cuadrada",
            "template": "grid-clasico",
            "mostrar_precios": True,
            "mostrar_stock": True,
            "mostrar_categorias": True,
            "agrupar_por_categoria": False,
            "columnas_movil": 2,
            "ocultar_agotados": False,
            "activo": False,
            "canasta_activada": False,
            "canasta_destino": "whatsapp",
            "canasta_mensaje": "",
            "seccion_destacada": "",
            "mensaje_cierre": "",
            "frase_hero": "",
            "editorial_titulo_catalogo": "",
            "editorial_guia": {},
            "editorial_sobre": {},
            "personalizado_id": "",
            "carta_fotos": False,
            "nota": "El negocio no configuró su catálogo todavía: usa fotos 1:1 (cuadradas).",
        }

    cfg = filas[0]
    relacion = str(cfg.get("relacion_imagen") or "1:1").strip() or "1:1"
    if relacion not in RELACIONES_IMAGEN:
        relacion = "1:1"
    return {
        "ok": True,
        "titulo": str(cfg.get("titulo") or ""),
        "tema": str(cfg.get("tema") or ""),
        "fondo_color": str(cfg.get("fondo_color") or "").strip(),
        "relacion_imagen": relacion,
        "orientacion": (
            "vertical (retrato)" if relacion == "4:5"
            else "horizontal (paisaje)" if relacion == "4:3"
            else "cuadrada"
        ),
        "template": str(cfg.get("template") or "grid-clasico"),
        "mostrar_precios": bool(cfg.get("mostrar_precios")),
        "mostrar_stock": bool(cfg.get("mostrar_stock")),
        "mostrar_categorias": bool(cfg.get("mostrar_categorias")),
        "agrupar_por_categoria": bool(cfg.get("agrupar_por_categoria")),
        "columnas_movil": int(cfg.get("columnas_movil") or 2),
        "ocultar_agotados": bool(cfg.get("ocultar_agotados")),
        "activo": bool(cfg.get("activo")),
        "canasta_activada": bool(cfg.get("canasta_activada")),
        "canasta_destino": str(cfg.get("canasta_destino") or "whatsapp"),
        "canasta_mensaje": str(cfg.get("canasta_mensaje") or ""),
        "seccion_destacada": str(cfg.get("seccion_destacada") or ""),
        "mensaje_cierre": str(cfg.get("mensaje_cierre") or ""),
        "frase_hero": str(cfg.get("frase_hero") or ""),
        "editorial_titulo_catalogo": str(cfg.get("editorial_titulo_catalogo") or ""),
        "editorial_guia": cfg.get("editorial_guia") if isinstance(cfg.get("editorial_guia"), dict) else {},
        "editorial_sobre": cfg.get("editorial_sobre") if isinstance(cfg.get("editorial_sobre"), dict) else {},
        "personalizado_id": str(cfg.get("personalizado_id") or ""),
        "carta_fotos": bool(cfg.get("carta_fotos")),
        "nota": (
            "Genera o elige las fotos en esta proporción; adjuntar_imagen con "
            "encaje 'marco' ya rellena el borde hasta ella automáticamente."
        ),
    }


# ── Configuración del catálogo/carta por MCP (borrador → confirmar) ──────────

_CAMPOS_CATALOGO = (
    "template", "titulo", "subtitulo", "tema", "mostrar_precios", "mostrar_stock",
    "mostrar_categorias", "agrupar_por_categoria", "columnas_movil",
    "ocultar_agotados", "relacion_imagen", "activo", "canasta_activada",
    "canasta_destino", "canasta_mensaje", "seccion_destacada", "mensaje_cierre",
    "frase_hero", "editorial_titulo_catalogo", "editorial_guia", "editorial_sobre",
    "personalizado_id", "carta_fotos", "portada_estilo", "secciones_filas",
)
_TEMPLATES = (
    "grid-clasico", "grid-card", "menu", "menu-fotos", "editorial",
    "carta", "vitrina", "comic", "personalizado",
)
_BOOLS_CATALOGO = (
    "mostrar_precios", "mostrar_stock", "mostrar_categorias",
    "agrupar_por_categoria", "ocultar_agotados", "activo", "canasta_activada",
    "carta_fotos", "secciones_filas",
)


def _validar_cambios_catalogo(cambios) -> tuple[dict | None, str | None]:
    if not isinstance(cambios, dict) or not cambios:
        return None, "Envía al menos un campo a cambiar de la configuración del catálogo."
    desconocidos = set(cambios) - set(_CAMPOS_CATALOGO)
    if desconocidos:
        return None, (
            f"Campos no editables del catálogo: {', '.join(sorted(desconocidos))}. "
            f"Permitidos: {', '.join(_CAMPOS_CATALOGO)}."
        )
    out: dict = {}
    for k, v in cambios.items():
        if k == "template":
            t = str(v or "").strip()
            if t not in _TEMPLATES:
                return None, f"Template inválido: '{t}'. Usa {', '.join(_TEMPLATES)} ('menu' = carta)."
            out[k] = t
        elif k in _BOOLS_CATALOGO:
            out[k] = bool(v)
        elif k == "columnas_movil":
            if v not in (1, 2):
                return None, "columnas_movil debe ser 1 o 2."
            out[k] = int(v)
        elif k == "relacion_imagen":
            r = str(v or "").strip()
            if r not in RELACIONES_IMAGEN:
                return None, "relacion_imagen debe ser '1:1', '4:5' o '4:3'."
            out[k] = r
        elif k == "canasta_destino":
            d = str(v or "").strip()
            if d not in ("whatsapp", "instagram"):
                return None, "canasta_destino debe ser 'whatsapp' o 'instagram'."
            out[k] = d
        elif k == "portada_estilo":
            e = str(v or "").strip()
            if e not in PORTADA_ESTILOS:
                return None, "portada_estilo debe ser " + ", ".join(f"'{x}'" for x in PORTADA_ESTILOS) + "."
            out[k] = e
        elif k in ("titulo", "subtitulo", "tema"):
            s = str(v if v is not None else "").strip()
            if len(s) > (120 if k == "titulo" else 200):
                return None, f"'{k}' es demasiado largo."
            out[k] = s
        elif k == "canasta_mensaje":
            s = str(v if v is not None else "").strip()
            if len(s) > 300:
                return None, "canasta_mensaje no puede pasar de 300 caracteres."
            out[k] = s
        elif k == "seccion_destacada":
            s = str(v if v is not None else "").strip()
            if len(s) > 120:
                return None, "seccion_destacada no puede pasar de 120 caracteres."
            out[k] = s
        elif k == "mensaje_cierre":
            s = str(v if v is not None else "").strip()
            if len(s) > 160:
                return None, "mensaje_cierre no puede pasar de 160 caracteres."
            out[k] = s
        elif k == "frase_hero":
            s = str(v if v is not None else "").strip()
            if len(s) > 100:
                return None, "frase_hero no puede pasar de 100 caracteres."
            out[k] = s
        elif k == "editorial_titulo_catalogo":
            s = str(v if v is not None else "").strip()
            if len(s) > 60:
                return None, "editorial_titulo_catalogo no puede pasar de 60 caracteres."
            out[k] = s
        elif k == "editorial_guia":
            err = _validar_editorial_guia(v if v is not None else {})
            if err:
                return None, err
            out[k] = v if v is not None else {}
        elif k == "editorial_sobre":
            err = _validar_editorial_sobre(v if v is not None else {})
            if err:
                return None, err
            out[k] = v if v is not None else {}
        elif k == "personalizado_id":
            # Diseño a medida de la plantilla personalizada (migración 118):
            # misma regla que el PATCH del gestor; '' = quitar el diseño.
            s = str(v if v is not None else "").strip()
            if s != "" and not RE_PERSONALIZADO_ID.match(s):
                return None, (
                    "personalizado_id inválido: usa minúsculas, números y guiones "
                    "(máx. 64 caracteres, ej. 'santa-fe'), o vacío para quitar el diseño."
                )
            out[k] = s
    return out, None


def proponer_catalogo(tenant_id: str, clave_id: int, cambios: dict) -> dict:
    """Valida cambios de la configuración del catálogo/carta y guarda borrador."""
    from database import mcp_borradores
    from database.catalogo import obtener_config

    limpios, err = _validar_cambios_catalogo(cambios)
    if err:
        return {"error": err, "codigo": "CAMBIO_INVALIDO"}
    actual = obtener_config(tenant_id) or {}
    diff = {}
    for k, v in limpios.items():
        antes = actual.get(k)
        if k in _BOOLS_CATALOGO:
            antes = bool(antes)
        elif k == "columnas_movil":
            antes = int(antes or 2)
        elif antes is None:
            antes = ""
        if antes != v:
            diff[k] = [antes, v]
    if not diff:
        return {"error": "Nada que cambiar: los valores nuevos son iguales a los actuales."}
    borrador = mcp_borradores.crear_borrador(tenant_id, clave_id, {
        "tipo": "editar_catalogo",
        "cambios": limpios,
    })
    resumen_diff = " | ".join(f"{k}: {a} → {b}" for k, (a, b) in diff.items())
    return {
        "borrador_id": borrador["token"],
        "expira_minutos": mcp_borradores.TTL_MINUTOS,
        "tipo": "editar_catalogo",
        "cambios_propuestos": diff,
        "resumen": f"Configuración del catálogo/carta: {resumen_diff}",
        "siguiente_paso": (
            "Nada se ha cambiado todavía. Muestra el diff al dueño y, solo si "
            "aprueba, llama confirmar_catalogo con este borrador_id."
        ),
    }


def confirmar_catalogo(tenant_id: str, clave_id: int, datos: dict) -> dict:
    from database.catalogo import actualizar_config, obtener_config

    if datos.get("tipo") != "editar_catalogo":
        return {"error": "Este borrador no es de configuración del catálogo (editar_catalogo).",
                "codigo": "BORRADOR_INVALIDO"}
    cambios = datos.get("cambios") or {}
    r = actualizar_config(cambios, tenant_id)
    if not r.get("ok"):
        return {"error": r.get("mensaje") or "No se pudo actualizar el catálogo.",
                "codigo": "CATALOGO_NO_ACTUALIZADO"}
    cfg = obtener_config(tenant_id) or {}
    try:
        registrar_actividad(
            tenant_id, "producto", "catalogo", "editar",
            resumen="El agente IA actualizó la configuración del catálogo/carta",
            entidad_id=cfg.get("id"),
            detalle={"origen": "agente_ia", "cambios": cambios},
            clave_id=clave_id,
        )
    except Exception:
        pass
    return {
        "ok": True,
        "id": str(cfg.get("id")) if cfg.get("id") else None,
        "estado": "actualizado",
        "config": {
            "template": cfg.get("template"),
            "titulo": cfg.get("titulo"),
            "mostrar_precios": cfg.get("mostrar_precios"),
            "mostrar_stock": cfg.get("mostrar_stock"),
            "agrupar_por_categoria": cfg.get("agrupar_por_categoria"),
            "activo": cfg.get("activo"),
            "canasta_activada": cfg.get("canasta_activada"),
            "canasta_destino": cfg.get("canasta_destino"),
        },
        "cambios": cambios,
    }


def eliminar(tenant_id: str, producto_id, imagen_id, destino) -> dict:
    """
    Elimina una imagen de un producto (rol Diseñador). Exige UNA de las dos
    vías, nunca ambas:
      - imagen_id: fila de producto_imagenes (el id de fotos.galeria en
        datos_para_publicar) → eliminar_imagen_extra, que borra de Cloudinary
        y promueve la siguiente si era la principal.
      - destino='principal': la foto principal del producto →
        quitar_foto_principal (promoción automática, borrado de asset solo
        si quedó huérfano).
    Devuelve dict tipo MCP: {"ok": ...} o {"error": ...}.
    """
    try:
        producto_id = int(producto_id)
    except (TypeError, ValueError):
        return {"error": "El 'producto_id' debe ser un número."}

    tiene_imagen_id = imagen_id is not None and str(imagen_id).strip() != ""
    destino_limpio = (destino or "").strip().lower()

    if destino_limpio and destino_limpio != "principal":
        return {"error": "destino inválido: solo se acepta 'principal'."}
    if tiene_imagen_id and destino_limpio:
        return {"error": "Envía imagen_id O destino='principal', no ambos."}
    if not tiene_imagen_id and not destino_limpio:
        return {
            "error": (
                "Indica qué eliminar: imagen_id (el id de una foto de la "
                "galería, según datos_para_publicar) o destino='principal' "
                "(la foto principal del producto)."
            )
        }
    if tiene_imagen_id:
        try:
            imagen_id = int(imagen_id)
        except (TypeError, ValueError):
            return {"error": "El 'imagen_id' debe ser un número."}

    producto_nombre, error = _producto_del_tenant(tenant_id, producto_id)
    if error:
        return {"error": error}

    if tiene_imagen_id:
        # La imagen debe pertenecer a ESTE producto y tenant: un agente no
        # puede borrar fotos de otra galería ni de otro negocio.
        fila = query(
            "SELECT id FROM producto_imagenes "
            "WHERE id = %s AND producto_id = %s AND tenant_id = %s",
            (imagen_id, producto_id, tenant_id),
        )
        if not fila:
            return {
                "error": (
                    "Esa imagen no existe en la galería de este producto. "
                    "Consulta datos_para_publicar para ver los ids reales "
                    "(fotos.galeria)."
                )
            }
        resultado = eliminar_imagen_extra(imagen_id, tenant_id)
        descripcion = f"la foto de galería (imagen {imagen_id})"
    else:
        resultado = quitar_foto_principal(producto_id, tenant_id)
        descripcion = "la foto principal"

    if not isinstance(resultado, dict) or not resultado.get("ok"):
        mensaje = resultado.get("mensaje") if isinstance(resultado, dict) else None
        return {"error": mensaje or "No se pudo eliminar la imagen."}

    respuesta = {
        "ok": True,
        "producto_id": producto_id,
        "eliminado": descripcion,
    }
    if resultado.get("nueva_principal"):
        respuesta["nueva_principal"] = resultado["nueva_principal"]

    try:
        registrar_actividad(
            tenant_id, "producto", "producto", "editar",
            resumen=f"El agente IA eliminó {descripcion} de {producto_nombre}",
            entidad_id=producto_id,
            detalle={"origen": "agente_ia", "eliminado": descripcion},
        )
    except Exception:
        pass  # el historial nunca bloquea la operación

    return respuesta


def reordenar(tenant_id: str, producto_id, orden_ids) -> dict:
    """
    Reordena la galería de un producto (rol Diseñador). orden_ids
    es el array COMPLETO de ids en el nuevo orden: el primero pasa a ser la
    foto principal. Delega en imagenes.reordenar_imagenes, que ya valida el
    que todos los ids pertenezcan al producto y tenant.
    """
    try:
        producto_id = int(producto_id)
    except (TypeError, ValueError):
        return {"error": "El 'producto_id' debe ser un número."}

    if not isinstance(orden_ids, list) or not orden_ids:
        return {
            "error": (
                "orden_ids debe ser un array NO vacío con TODOS los ids de "
                "las fotos del producto (los de fotos.galeria en "
                "datos_para_publicar): el primero pasa a ser la principal."
            )
        }
    limpios: list[int] = []
    for valor in orden_ids:
        try:
            limpios.append(int(valor))
        except (TypeError, ValueError):
            return {"error": "orden_ids debe contener solo números (ids de fotos)."}
    if len(set(limpios)) != len(limpios):
        return {"error": "orden_ids tiene ids repetidos: envía cada foto una sola vez."}

    producto_nombre, error = _producto_del_tenant(tenant_id, producto_id)
    if error:
        return {"error": error}

    resultado = reordenar_imagenes(producto_nombre, limpios, tenant_id)
    if not isinstance(resultado, dict) or not resultado.get("ok"):
        mensaje = resultado.get("mensaje") if isinstance(resultado, dict) else None
        return {"error": mensaje or "No se pudo reordenar las imágenes."}

    try:
        registrar_actividad(
            tenant_id, "producto", "producto", "editar",
            resumen=f"El agente IA reordenó la galería de fotos de {producto_nombre}",
            entidad_id=producto_id,
            detalle={"origen": "agente_ia", "orden_ids": limpios},
        )
    except Exception:
        pass  # el historial nunca bloquea la operación

    return {
        "ok": True,
        "producto_id": producto_id,
        "nota": "La primera foto del array es ahora la principal del producto.",
    }
