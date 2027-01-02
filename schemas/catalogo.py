from enum import Enum
from typing import Optional, Literal
from pydantic import BaseModel, Field


class TemplateEnum(str, Enum):
    grid_clasico = "grid-clasico"
    grid_card    = "grid-card"
    menu         = "menu"
    menu_fotos   = "menu-fotos"
    editorial    = "editorial"
    carta        = "carta"
    vitrina      = "vitrina"
    comic        = "comic"
    personalizado = "personalizado"


class ModoFondoEnum(str, Enum):
    """Modo de dibujado de la imagen de fondo del catálogo (migración 045)."""
    cover = "cover"    # foto a pantalla completa
    repeat = "repeat"  # textura tileada


class CanastaDestinoEnum(str, Enum):
    """A dónde se dirige el checkout de la canasta (migración 083).
    whatsapp: wa.me con el mensaje pre-armado (texto completo editable).
    instagram: abre el DM del negocio — sin texto pre-cargado posible;
    el frontend copia el mensaje al portapapeles como fallback."""
    whatsapp = "whatsapp"
    instagram = "instagram"


class ActualizarCatalogo(BaseModel):
    # Slug legible editable (migración 112): el backend normaliza, valida
    # formato/disponibilidad y guarda el anterior en el historial.
    slug: Optional[str] = Field(None, max_length=80, description="Enlace público del catálogo (ej. 'santa-fe')")
    activo: Optional[bool] = None
    tema: Optional[str] = None
    template: Optional[TemplateEnum] = None
    titulo: Optional[str] = None
    subtitulo: Optional[str] = None
    # Fuente display del catálogo (migración 044). Claves válidas en frontend
    # (lib/catalogo-fuentes.ts) — se valida en database/catalogo.py.
    fuente: Optional[str] = None
    mostrar_precios: Optional[bool] = None
    mostrar_stock: Optional[bool] = None
    mostrar_categorias: Optional[bool] = None
    agrupar_por_categoria: Optional[bool] = None
    columnas_movil: Optional[Literal[1, 2]] = None
    relacion_imagen: Optional[str] = None
    permitir_descarga: Optional[bool] = None
    ocultar_agotados: Optional[bool] = None
    banner_url: Optional[str] = None
    banner_url_movil: Optional[str] = None
    hero_estilo: Optional[str] = None
    banner_texto_color: Optional[str] = None
    banner_mostrar_texto: Optional[bool] = None
    banner_mostrar_logo: Optional[bool] = None
    banner_mostrar_redes: Optional[bool] = None
    anuncio_texto: Optional[str] = None
    # Fondo del catálogo con imagen (migración 045)
    fondo_url: Optional[str] = None
    fondo_modo: Optional[ModoFondoEnum] = None
    fondo_opacidad: Optional[int] = Field(None, ge=0, le=100, description="Opacidad de la imagen sobre el color de fondo (0-100)")
    fondo_color: Optional[str] = None
    # Modo Hero de la portada (migración 047): imagen a pantalla completa
    hero_url: Optional[str] = None
    hero_url_movil: Optional[str] = None
    hero_color: Optional[str] = None
    hero_opacidad: Optional[int] = Field(None, ge=0, le=100, description="Opacidad del velo sobre la imagen hero (0-100)")
    # Layout personalizable del hero (migración 049, Fase 1): dict PARCIAL de
    # reglas bajo el bloque 'hero' del editor. Valores permitidos en
    # database/catalogo.py (_validar_hero_layout).
    hero_layout: Optional[dict] = None
    # Canasta de compras del catálogo (migración 083)
    canasta_activada: Optional[bool] = None
    canasta_destino: Optional[CanastaDestinoEnum] = None
    # Apertura del mensaje del pedido (migración 084): vacío = saludo por
    # defecto sin emoji con el título del catálogo.
    canasta_mensaje: Optional[str] = None
    # Sección destacada de la plantilla Menú (migración 100): nombre de una
    # categoría que se dibuja dentro del panel marmoleado; vacío = ninguna.
    seccion_destacada: Optional[str] = Field(None, max_length=120)
    # Mensaje grande al final del menú (migración 101): vacío = no se muestra.
    mensaje_cierre: Optional[str] = Field(None, max_length=160)
    # Logo transparente de la portada editorial (migración 102): vacío = logo normal.
    portada_logo_url: Optional[str] = None
    # Plantilla Editorial flexible (migración 115).
    frase_hero: Optional[str] = Field(None, max_length=100)
    editorial_titulo_catalogo: Optional[str] = Field(None, max_length=60)
    editorial_guia: Optional[dict] = None
    # Sección "Sobre el negocio" de la plantilla Editorial (migración 117).
    editorial_sobre: Optional[dict] = None
    # Diseño a medida cuando template='personalizado' (migración 118):
    # clave corta (ej. 'santa-fe'); vacío = ninguno. Se valida en database/.
    personalizado_id: Optional[str] = Field(None, max_length=64)
    # Miniaturas en las plantillas tipo carta (migración 118): Carta y
    # personalizados que digitalizan una carta impresa con fotos.
    carta_fotos: Optional[bool] = None
    # Fondo/tratamiento de la portada en las plantillas full-page (migración 120):
    # 'auto' = portada de firma de la plantilla; 'topografia' | 'gradiente' |
    # 'imagen' | 'compacta'. Whitelist en database/catalogo_reglas.py.
    portada_estilo: Optional[str] = None
    # Modo "Filas" (migración 121): cada sección como fila horizontal con
    # flechas/swipe. Solo aplica a las plantillas full-page que lo soportan.
    secciones_filas: Optional[bool] = None
