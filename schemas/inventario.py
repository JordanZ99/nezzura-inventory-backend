from typing import Optional, List
from pydantic import BaseModel, Field

from schemas.comun import Cantidad, Dinero, NumeroFinito, Unidades


class VariacionAlta(BaseModel):
    """Variación a crear en el ALTA de un producto (nombre + precio propio).
    stock_inicial/costo: opcionales — si se da stock, se crea el lote de ESA
    variación y el producto pasa a manejar stock por variación."""
    nombre: str = Field(..., description="Nombre de la variación (ej. 'Doble', 'S')")
    precio: Dinero = Field(0, description="Precio propio de la variación")
    stock_inicial: Optional[Unidades] = Field(None, description="Stock inicial propio de esta variación (crea su lote)")
    costo: Optional[Dinero] = Field(None, description="Costo del lote inicial de esta variación (si se omite, usa el costo del producto)")
    tamano_cm: Optional[Cantidad] = Field(None, description="Tamaño de la variación en cm (pill del catálogo, ej. peluches 30/40/50 cm)")


class RecetaAlta(BaseModel):
    """Material de la receta a crear en el ALTA de un compuesto."""
    material: str = Field(..., description="Nombre del material (producto de stock ya existente)")
    cantidad: Unidades = Field(1, description="Cantidad por unidad (permite 0.5, 150, etc.)")


class NuevoProducto(BaseModel):
    producto       : str
    descripcion    : str  = ""
    costo          : Dinero
    precio_venta   : Dinero
    stock          : Unidades
    imagen         : str  = "No hay foto"
    categoria      : list[str]  = ["General"]
    codigo_interno : Optional[str] = None
    codigo_barras  : Optional[str] = None
    ubicacion      : Optional[str] = None
    etiqueta       : Optional[str] = None
    sufijo_precio  : Optional[str] = None
    fraccionable   : Optional[bool] = None
    tamano_cm      : Optional[Cantidad] = Field(None, description="Tamaño del producto en cm (pill del catálogo)")
    tipo_producto  : str = "stock"
    costo_servicio : Optional[Dinero] = None
    precio_servicio: Optional[Dinero] = None
    visible_en_catalogo : Optional[bool] = None
    variaciones   : Optional[list[VariacionAlta]] = None
    recetas       : Optional[list[RecetaAlta]] = None


class Restock(BaseModel):
    producto    : str
    costo       : Dinero
    precio_venta: Dinero
    stock       : Unidades
    etiqueta    : Optional[str] = None
    variacion   : Optional[str] = None


class ActualizarProducto(BaseModel):
    descripcion         : str
    imagen              : str
    estado              : str
    categoria           : list[str]
    costo               : Optional[Dinero] = None
    precio_venta        : Optional[Dinero] = None
    producto            : Optional[str] = None
    codigo_interno      : Optional[str] = None
    codigo_barras       : Optional[str] = None
    ubicacion           : Optional[str] = None
    visible_en_catalogo : Optional[bool] = None
    sufijo_precio       : Optional[str] = None
    fraccionable        : Optional[bool] = None
    tamano_cm           : Optional[Cantidad] = Field(None, description="Tamaño en cm; None = conservar, 0 no permitido")
    tipo_producto       : Optional[str] = None
    costo_servicio      : Optional[Dinero] = None
    precio_servicio     : Optional[Dinero] = None


class ActualizarLote(BaseModel):
    costo       : Dinero
    precio_venta: Dinero
    # ABSOLUTO, no un delta. Se acepta negativo a propósito: la sobreventa PEPS
    # deja lotes en negativo y el gestor reenvía el valor tal cual al editar el
    # costo o el precio; con `ge=0` no se podría guardar esa edición. Solo se
    # exige que sea un número finito (nada de NaN/Infinity).
    stock       : NumeroFinito
    etiqueta    : Optional[str] = None
    variacion   : Optional[str] = None


class CrearCategoria(BaseModel):
    nombre: str = Field(..., min_length=1, description="Nombre de la categoría a crear")


class RenombrarCategoria(BaseModel):
    nuevo_nombre: str = Field(..., min_length=1, description="Nuevo nombre para la categoría")


class ActualizarCategoriaCatalogo(BaseModel):
    """Textos públicos de una categoría en la plantilla Menú (migración 101)."""
    titulo_publico: Optional[str] = Field(None, max_length=80, description="Título visible en el menú; '' = usar el nombre de la categoría")
    nota: Optional[str] = Field(None, max_length=1200, description="Nota bajo el título de la sección; '' = sin nota")


class BorrarImagen(BaseModel):
    url: str = Field(..., description="URL de Cloudinary a borrar")


class NuevaVariacion(BaseModel):
    producto: str = Field(..., description="Nombre del producto al que pertenece la variación")
    nombre  : str = Field(..., description="Nombre de la variación (ej. 'Doble', 'S', 'Premium')")
    precio  : Dinero = Field(0, description="Precio propio de la variación")
    foto    : str = Field("", description="URL de Cloudinary de la foto propia de la variación (opcional)")
    stock_inicial: Optional[Unidades] = Field(None, description="Stock inicial propio de esta variación")
    costo   : Optional[Dinero] = Field(None, description="Costo del lote inicial (si se omite, usa 0)")
    tamano_cm: Optional[Cantidad] = Field(None, description="Tamaño de la variación en cm (pill del catálogo)")


class ActualizarVariacion(BaseModel):
    nombre : str = Field(..., description="Nuevo nombre de la variación")
    precio : Dinero = Field(0, description="Nuevo precio de la variación")
    foto   : Optional[str] = Field(None, description="URL de la foto; None = conservar, '' = quitar")
    tamano_cm: Optional[Cantidad] = Field(None, description="Tamaño en cm; None = conservar")


class NuevoMaterialReceta(BaseModel):
    producto : str = Field(..., description="Nombre del producto compuesto (el que se vende)")
    material : str = Field(..., description="Nombre del material que consume (producto de stock)")
    cantidad : Unidades = Field(1, description="Cantidad de material por unidad del compuesto")
    variacion_id : Optional[int] = Field(None, description="Id de la variación; None = receta base")


class ActualizarMaterialReceta(BaseModel):
    cantidad : Unidades = Field(..., description="Nueva cantidad de material por unidad")


class ActualizarPerfil(BaseModel):
    modo_precio_sugerido: Optional[str] = None
    zona_horaria: Optional[str] = None
    metodo_pago_default: Optional[str] = None
    gasto_comision_automatico: Optional[bool] = None
    # ── Días de descanso (migración 051): lista de días en que el negocio no abre.
    #    ['lunes'..'domingo']; [] = abre todos. La usa el Análisis Inteligente para
    #    no sugerir promos en días cerrados ni contarlos en la concentración.
    dias_cerrados: Optional[list] = None
    # ── Cartera de clientes (migración 038) ──
    clientes_activos: Optional[bool] = None
    # {email | telefono | pin: {activo, requerido}}; 'nombre' es fijo.
    cliente_campos: Optional[dict] = None
    # ── Sistema de puntos (migración 039) ──
    puntos_activos: Optional[bool] = None
    puntos_valor_punto: Optional[Cantidad] = None   # $ que vale 1 punto (1 = "1 pt = $1"; 0.01 = "100 pts = $1")
    puntos_modo: Optional[str] = None            # 'por_gasto' | 'fijo'
    puntos_gasto_monto: Optional[Cantidad] = None   # Y en "X pts por cada $Y"
    puntos_gasto_pts: Optional[int] = None       # X en "X pts por cada $Y"
    puntos_fijos: Optional[int] = None           # pts por venta cuando modo = 'fijo'
    # ── Intereses moratorios (migración 079, giro 'servicios') ──
    # {"activo": bool, "tasa_mensual": %, "dias_gracia": int} | None = sin cambio
    moratorios: Optional[dict] = None
    # ── Modo empleados con PIN (migración 092, cualquier giro/plan) ──
    modo_empleados: Optional[bool] = None
    # ── Sesión de empleado en servidor (migración 094): duración en horas de
    #    las sesiones NUEVAS (1–24; default 12). Aplica solo a sesiones nuevas.
    empleado_sesion_horas: Optional[int] = None
    # ── Identidad y contacto del negocio (migración 043 + marca): antes el
    #    frontend los leía/escribía directo en Supabase; ahora viajan por aquí
    #    porque PostgREST queda cerrado para tablas de negocio (migración 095).
    empresa: Optional[str] = None
    logo: Optional[str] = None
    telefono: Optional[str] = None
    correo: Optional[str] = None
    instagram: Optional[str] = None
    facebook: Optional[str] = None
    tiktok: Optional[str] = None
    sitio_web: Optional[str] = None
    maps: Optional[str] = None


class ReordenarImagenes(BaseModel):
    ids: list[int] = Field(..., description="Array de IDs de imágenes en el nuevo orden")


class ItemOrdenCategoria(BaseModel):
    id: str
    orden: int


class ReordenarCategorias(BaseModel):
    ordenes: list[ItemOrdenCategoria] = Field(
        ..., description="Lista [{id, orden}] con la posición de cada categoría tras el drag & drop"
    )


class ItemOrdenProducto(BaseModel):
    id: int
    orden: int = Field(..., ge=0, description="Posición manual del producto dentro de su categoría")


class ReordenarProductos(BaseModel):
    categoria: str = Field(..., min_length=1, description="Categoría cuyos platillos se ordenan")
    ordenes: list[ItemOrdenProducto] = Field(
        default_factory=list,
        description="Lista [{id, orden}] en el nuevo orden; vacía = limpiar y volver a alfabético",
    )


class ConteoCaptura(BaseModel):
    """Autosave de un renglón del conteo (PATCH /inventario/conteos/{id}/items).
    El valor es ABSOLUTO (total contado, no un incremento): idempotente ante
    reintentos de red."""
    producto   : str = Field(..., description="Nombre del producto contado")
    variacion  : str = Field("", description="Nombre de la variación contada ('' = base)")
    contado    : Optional[Unidades] = Field(None, description="Total contado físico. None = borrar la captura")


class GuardarCapturasConteo(BaseModel):
    items: list[ConteoCaptura] = Field(..., description="Renglones a actualizar en el autosave")


class AlcanceConteo(BaseModel):
    """Alcance de un conteo PARCIAL (migración 057). Categorías y/o productos
    (unión). None/vacío = conteo completo."""
    categorias  : Optional[list[str]] = Field(None, description="Conteo parcial: solo productos de estas categorías (por nombre)")
    productos   : Optional[list[str]] = Field(None, description="Conteo parcial: solo estos productos (por nombre — la app los identifica por nombre)")
    producto_ids: Optional[list[int]] = Field(None, description="Conteo parcial: solo estos productos (ids internos; alternativa a 'productos')")


class AbrirConteo(BaseModel):
    """Cuerpo opcional de POST /inventario/conteos. Sin alcance = conteo completo."""
    alcance: Optional[AlcanceConteo] = Field(None, description="Alcance parcial (categorías y/o productos). Omitir = conteo completo")


class RenglonManualConteo(BaseModel):
    """Alta de un renglón MANUAL dentro del conteo abierto: un producto que
    nunca se registró en el sistema (POST /inventario/conteos/{id}/items-manual).
    El producto se da de alta al CERRAR el conteo, con lo contado como lote
    inicial; si se declara 'inicial', contado < inicial se declara como venta."""
    producto: str = Field(..., min_length=1, max_length=200, description="Nombre del producto no registrado (no debe existir ya en el inventario)")
    inicial : Optional[Unidades] = Field(None, description="Cuánto había al inicio (para declarar la venta al cerrar). Opcional")
    contado : Optional[Unidades] = Field(None, description="Lo que queda físicamente (también se captura por el autosave). Opcional")


class ConteoResolucion(BaseModel):
    """Decisión de cierre para un renglón con diferencia (POST /inventario/conteos/{id}/cerrar)."""
    producto    : str = Field(..., description="Nombre del producto")
    variacion   : str = Field("", description="Nombre de la variación ('' = base)")
    resolucion  : Optional[str] = Field(None, description="merma | venta | error_sistema | entrada_no_registrada. Si se omite: merma para faltantes, error_sistema para sobrantes")
    costo       : Optional[Dinero] = Field(None, description="Solo entrada_no_registrada: costo de la mercancía hallada (default: costo del último lote activo)")
    precio_venta: Optional[Dinero] = Field(None, description="Solo entrada_no_registrada: precio de venta (default: precio del último lote activo)")
    precio_real : Optional[Dinero] = Field(None, description="Solo venta: precio REAL al que se vendió (subasta, descuento, oferta). Default: precio de lista del lote PEPS")


class CerrarConteo(BaseModel):
    items: list[ConteoResolucion] = Field([], description="Resoluciones por renglón; los no listados usan el default")
    fecha: Optional[str] = Field(None, description="Fecha de las ventas declaradas ('YYYY-MM-DD' o ISO). Default: ahora")
