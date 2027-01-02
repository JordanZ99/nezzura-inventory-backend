# ==============================================================================
# backend/database/catalogo_og.py
# Imagen preset (Open Graph / Twitter) del link público del catálogo.
#
# Composición 1200×630:
#   - fondo sólido con el color del tema que el tenant eligió para su catálogo
#   - logo del negocio centrado (Cloudinary; si falla se omite)
#   - debajo: nombre del negocio (tenants.empresa) y etiqueta "Catálogo"/"Menú"
#
# Se genera con Pillow en el backend (no con next/og): evita el fallo de
# opengraph-image en Edge que devolvía 200 vacío en producción y el bug de rutas
# de next/og en Windows. La ruta pública es GET /public/catalogo/{slug}/og.png.
# ==============================================================================

import io
import re
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from database.catalogo_slugs import resolver_slug_publico
from database.conexion import query

ANCHO = 1200
ALTO = 630

# Lato (SIL Open Font License, ver assets/fonts/OFL.txt): incluye acentos y
# ñ/ü del español. La fuente por defecto de Pillow (Aileron) no los trae.
_FUENTES_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

# Mismo mapa de colores por tema que el CSS/loader del catálogo (globals.css).
_TEMAS = {
    "default": "#3a7dbf",
    "midnightSlate": "#1f2321",
    "strawberry": "#f33376",
    "cozyYellow": "#FEED90",
    "botanical": "#24a85b",
    "cottonCandy": "#f472b6",
    "golden-grill": "#0a0908",
    "coffe-brown": "#170e0a",
}
# Temas renombrados/retirados que pueden seguir en filas viejas: se resuelven
# al nombre y color vigentes para no perder el fondo en la imagen OG.
_TEMAS_LEGADO = {
    "midnightBlack": "midnightSlate",
    "blackGrill": "golden-grill",
    "dorado-ladrillo": "golden-grill",
}


def _hex_a_rgb(color: str) -> tuple[int, int, int]:
    limpio = (color or "").lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", limpio):
        limpio = "3a7dbf"
    return int(limpio[0:2], 16), int(limpio[2:4], 16), int(limpio[4:6], 16)


def _normalizar_tema(tema: str | None) -> str:
    clave = (tema or "default").strip() or "default"
    return _TEMAS_LEGADO.get(clave, clave)


def _color_fondo(tema: str | None) -> str:
    return _TEMAS.get(_normalizar_tema(tema), _TEMAS["default"])


def _color_texto(fondo_hex: str) -> tuple[int, int, int]:
    """Blanco o tinta oscura según el mayor contraste WCAG aproximado."""
    r, g, b = (c / 255 for c in _hex_a_rgb(fondo_hex))

    def lineal(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    luminancia = 0.2126 * lineal(r) + 0.7152 * lineal(g) + 0.0722 * lineal(b)
    contraste_blanco = 1.05 / (luminancia + 0.05)
    # Luminancia aproximada de #14181c.
    contraste_oscuro = (luminancia + 0.05) / 0.059
    return (255, 255, 255) if contraste_blanco >= contraste_oscuro else (20, 24, 28)


def _limpiar_texto(texto: str | None) -> str:
    """Quita emojis/símbolos que la fuente Latin del generador no puede pintar."""
    def es_emoji(cp: int) -> bool:
        return (
            0x1F000 <= cp <= 0x1FAFF
            or 0x2600 <= cp <= 0x27BF
            or cp in (0xFE0F, 0x200D, 0x20E3)
        )

    limpio = "".join(ch for ch in (texto or "") if not es_emoji(ord(ch)))
    return re.sub(r"\s+", " ", limpio).strip()


def _etiqueta_catalogo(giro: str | None) -> str:
    return "Menú" if giro == "restaurante" else "Catálogo"


def _transformar_logo_url(url: str) -> str | None:
    """Pide a Cloudinary el logo en PNG cuadrado; si no es Cloudinary, None."""
    marca = "/image/upload/"
    if "res.cloudinary.com" not in url or marca not in url:
        return None
    antes, despues = url.split(marca, 1)
    return f"{antes}{marca}w_280,h_280,c_pad,b_transparent,f_png,q_auto:good/{despues.lstrip('/')}"


def _cargar_logo(url: str | None):
    """Descarga el logo (solo Cloudinary HTTPS) y lo devuelve como RGBA Pillow."""
    original = (url or "").strip()
    if not original:
        return None
    try:
        parsed = urlparse(original)
    except Exception:
        return None
    if parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com":
        return None

    optimizada = _transformar_logo_url(original)
    candidatas = []
    for candidata in (optimizada, original):
        if candidata and candidata not in candidatas:
            candidatas.append(candidata)

    for candidata in candidatas:
        try:
            req = urllib.request.Request(
                candidata,
                headers={"User-Agent": "Nezzura-OG/1.0"},
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                if getattr(resp, "status", 200) != 200:
                    continue
                tipo = (resp.headers.get("Content-Type") or "").lower()
                if not tipo.startswith("image/"):
                    continue
                datos = resp.read(2_500_001)
                if not datos or len(datos) > 2_500_000:
                    continue
            from PIL import Image
            logo = Image.open(io.BytesIO(datos))
            logo.load()
            logo = logo.convert("RGBA")
            resample = getattr(Image, "Resampling", Image).LANCZOS
            logo.thumbnail((190, 190), resample)
            return logo
        except Exception as e:
            print(f"OG catálogo: no se pudo cargar el logo ({candidata[:70]}): {e}")
            continue
    return None


def _fuente(tamano: int, negrita: bool = False):
    from PIL import ImageFont
    archivo = _FUENTES_DIR / ("Lato-Bold.ttf" if negrita else "Lato-Regular.ttf")
    try:
        return ImageFont.truetype(str(archivo), tamano)
    except Exception as e:
        print(f"OG catálogo: no se pudo cargar la fuente {archivo.name} ({e}); uso la de Pillow")
    try:
        return ImageFont.load_default(size=tamano)
    except TypeError:
        # Pillow antiguo sin load_default(size=...): fuente bitmap de respaldo.
        return ImageFont.load_default()


def _partir_lineas(draw, texto: str, fuente, ancho_max: float) -> list[str]:
    palabras = texto.split()
    if not palabras:
        return [""]
    lineas: list[str] = []
    actual = ""
    for palabra in palabras:
        prueba = f"{actual} {palabra}".strip()
        try:
            ancho = draw.textlength(prueba, font=fuente)
        except Exception:
            ancho = len(prueba) * 0.55 * 40
        if not actual or ancho <= ancho_max:
            actual = prueba
        else:
            lineas.append(actual)
            actual = palabra
    if actual:
        lineas.append(actual)
    return lineas


def _truncar_linea(draw, linea: str, fuente, ancho_max: float) -> str:
    try:
        if draw.textlength(linea, font=fuente) <= ancho_max:
            return linea
    except Exception:
        return linea
    recorte = linea
    while recorte and draw.textlength(recorte + "…", font=fuente) > ancho_max:
        recorte = recorte[:-1]
    return recorte.rstrip() + "…"


def _elegir_texto(draw, texto: str, ancho_max: float, max_lineas: int = 2):
    """Busca tamaño de fuente y líneas para que el nombre quepa en 2 líneas."""
    ultima_fuente = _fuente(32, negrita=True)
    ultimas_lineas = [texto]
    for tamano in range(68, 31, -4):
        fuente = _fuente(tamano, negrita=True)
        lineas = _partir_lineas(draw, texto, fuente, ancho_max)
        ultima_fuente, ultimas_lineas = fuente, lineas
        if len(lineas) <= max_lineas and all(
            draw.textlength(linea, font=fuente) <= ancho_max for linea in lineas
        ):
            return lineas, fuente, tamano
    lineas = ultimas_lineas[:max_lineas]
    lineas[-1] = _truncar_linea(draw, lineas[-1], ultima_fuente, ancho_max)
    return lineas, ultima_fuente, 32


def _renderizar(*, empresa: str, giro: str | None, tema: str | None, logo_url: str | None) -> bytes:
    from PIL import Image, ImageDraw

    fondo_hex = _color_fondo(tema)
    fondo = _hex_a_rgb(fondo_hex)
    texto = _color_texto(fondo_hex)
    etiqueta = _etiqueta_catalogo(giro)
    nombre = _limpiar_texto(empresa) or etiqueta

    img = Image.new("RGB", (ANCHO, ALTO), fondo)
    draw = ImageDraw.Draw(img)

    ancho_max = ANCHO - 2 * 96
    lineas, fuente_nombre, tamano_nombre = _elegir_texto(draw, nombre, ancho_max)
    alto_linea = round(tamano_nombre * 1.16)
    fuente_etiqueta = _fuente(26, negrita=False)
    alto_etiqueta = 34
    logo = _cargar_logo(logo_url)

    gap_logo = 34 if logo else 0
    alto_logo = logo.height if logo else 0
    total = alto_logo + gap_logo + alto_linea * len(lineas) + 16 + alto_etiqueta
    y = max(32, (ALTO - total) // 2)

    if logo:
        img.paste(logo, ((ANCHO - logo.width) // 2, y), logo)
        y += logo.height + gap_logo

    for linea in lineas:
        ancho_linea = draw.textlength(linea, font=fuente_nombre)
        draw.text(
            ((ANCHO - ancho_linea) / 2, y),
            linea,
            font=fuente_nombre,
            fill=texto,
        )
        y += alto_linea

    y += 16
    etiqueta_mayus = etiqueta.upper()
    ancho_etiqueta = draw.textlength(etiqueta_mayus, font=fuente_etiqueta)
    draw.text(
        ((ANCHO - ancho_etiqueta) / 2, y),
        etiqueta_mayus,
        font=fuente_etiqueta,
        fill=texto,
    )

    buffer = io.BytesIO()
    img.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _datos_catalogo(slug: str) -> dict | None:
    resuelto = resolver_slug_publico(slug)
    if not resuelto:
        return None
    tenant_id = resuelto["tenant_id"]
    filas = query(
        "SELECT cc.tema, cc.titulo, cc.portada_logo_url, "
        "       t.logo, t.empresa, t.giro "
        "FROM catalogo_config cc "
        "JOIN tenants t ON t.id = cc.tenant_id "
        "WHERE cc.tenant_id = %s AND cc.activo = true LIMIT 1",
        (tenant_id,),
    )
    return filas[0] if filas else None


def generar_og_catalogo(slug: str) -> dict:
    """Genera el PNG del preview público. Devuelve {ok, png} o {ok: False, status}."""
    try:
        datos = _datos_catalogo(slug)
    except Exception as e:
        print(f"OG catálogo: error consultando '{slug}': {e}")
        return {"ok": False, "status": 500, "mensaje": "No se pudo generar la imagen del catálogo."}
    if not datos:
        return {"ok": False, "status": 404, "mensaje": "Catálogo no encontrado o no activo"}

    empresa = (datos.get("empresa") or "").strip() or (datos.get("titulo") or "").strip()
    logo_url = (datos.get("logo") or "").strip() or (datos.get("portada_logo_url") or "").strip()
    try:
        png = _renderizar(
            empresa=empresa,
            giro=datos.get("giro"),
            tema=datos.get("tema"),
            logo_url=logo_url,
        )
        return {"ok": True, "png": png}
    except Exception as e:
        print(f"OG catálogo: error generando PNG de '{slug}': {e}")
        try:
            png = _renderizar(empresa="Catálogo", giro=None, tema="default", logo_url=None)
            return {"ok": True, "png": png}
        except Exception as e2:
            print(f"OG catálogo: fallback también falló: {e2}")
            return {"ok": False, "status": 500, "mensaje": "No se pudo generar la imagen del catálogo."}
