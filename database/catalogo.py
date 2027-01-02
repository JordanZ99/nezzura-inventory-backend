# ==============================================================================
# backend/database/catalogo.py
# Configuración del catálogo público (catalogo_config): lectura, PATCH parcial
# del gestor y ensamblado del catálogo público por slug.
#
# Refactor de routers/catalogo_gestion.py y routers/publico.py: el SQL y las
# validaciones viven aquí; los routers solo rutean HTTP y mapean los dicts de
# dominio a HTTPException (mismo patrón que database/imagenes.py y tenants.py).
#
# Contrato de dominio: el payload en éxito; {"ok": False, "status": 422|404,
# "mensaje": ...} en error de validación / no encontrado.
# ==============================================================================

import json

from psycopg2.errors import UniqueViolation

from database.conexion import query, execute
from database.almacenamiento import COLUMNAS_IMAGEN_CATALOGO
from database.catalogo_slugs import (
    cambiar_slug,
    generar_slug_inicial,
    resolver_slug_publico,
)
from database.catalogo_traducciones import obtener_idiomas_publicos
from database.helpers import _obtener_categorias_subquery
# Reglas compartidas con el snapshot del Modo Local (database/catalogo_esquema.py).
# Se importan con sus nombres privados a propósito: los call sites de este
# módulo (PATCH del gestor) no cambian y las dos rutas validan exactamente igual.
from database.catalogo_reglas import (
    CANASTA_DESTINOS,
    FUENTES_CATALOGO,
    PORTADA_ESTILOS,
    RE_PERSONALIZADO_ID,
    RELACIONES_IMAGEN,
    _validar_color_texto,
    _validar_editorial_guia,
    _validar_editorial_sobre,
    _validar_hero_layout,
    _validar_url_cloudinary,
)

# SELECT compartido de la config del gestor: config del catálogo + logo y
# contacto del negocio (tenants). Antes estaba duplicado literal en el GET.
_SELECT_CONFIG_GESTION = (
    "SELECT cc.id, cc.slug, cc.activo, cc.tema, cc.template, cc.titulo, cc.subtitulo, cc.fuente, "
    "       cc.mostrar_precios, cc.mostrar_stock, cc.mostrar_categorias, cc.agrupar_por_categoria, cc.columnas_movil, cc.permitir_descarga, cc.ocultar_agotados, cc.relacion_imagen, "
    "       cc.banner_url, cc.banner_url_movil, cc.hero_estilo, cc.banner_texto_color, cc.banner_mostrar_texto, cc.banner_mostrar_logo, cc.banner_mostrar_redes, cc.anuncio_texto, "
    "       cc.fondo_url, cc.fondo_modo, cc.fondo_opacidad, cc.fondo_color, "
    "       cc.hero_url, cc.hero_url_movil, cc.hero_color, cc.hero_opacidad, cc.hero_layout, "
    "       cc.canasta_activada, cc.canasta_destino, cc.canasta_mensaje, cc.seccion_destacada, cc.mensaje_cierre, cc.portada_logo_url, cc.frase_hero, cc.editorial_titulo_catalogo, cc.editorial_guia, cc.editorial_sobre, cc.personalizado_id, cc.carta_fotos, cc.portada_estilo, cc.secciones_filas, "
    "       cc.created_at, "
    "       t.logo AS logo, "
    "       t.telefono, t.instagram, t.facebook, t.tiktok, t.maps "
    "FROM catalogo_config cc "
    "LEFT JOIN tenants t ON cc.tenant_id = t.id "
    "WHERE cc.tenant_id = %s"
)


def _asegurar_config(tenant_id: str) -> None:
    """
    Crea la fila de catalogo_config con los valores por defecto si aún no
    existe. Los catálogos existentes conservan su slug (UUID); un catálogo
    nuevo recibe un slug legible derivado de tenants.empresa (migración 112).
    """
    existe = query("SELECT id FROM catalogo_config WHERE tenant_id = %s", (tenant_id,))
    if existe:
        return
    # Reintenta con sufijo si otro tenant ganó el mismo slug en paralelo.
    for _ in range(12):
        slug = generar_slug_inicial(tenant_id)
        try:
            execute(
                "INSERT INTO catalogo_config (tenant_id, slug) VALUES (%s, %s) "
                "ON CONFLICT (tenant_id) DO NOTHING",
                (tenant_id, slug),
            )
            return
        except UniqueViolation:
            continue
    # Último recurso: deja que la BD genere el UUID histórico.
    execute(
        "INSERT INTO catalogo_config (tenant_id) VALUES (%s) "
        "ON CONFLICT (tenant_id) DO NOTHING",
        (tenant_id,),
    )


def obtener_config(tenant_id: str) -> dict:
    """
    Config del catálogo del tenant (incluye el logo del negocio, que vive en
    la tabla tenants). Si no existe, crea un registro con valores por defecto
    (slug auto-generado).
    """
    resultado = query(_SELECT_CONFIG_GESTION, (tenant_id,))
    if not resultado:
        _asegurar_config(tenant_id)
        resultado = query(_SELECT_CONFIG_GESTION, (tenant_id,))
    return resultado[0] if resultado else {}


def actualizar_config(campos: dict, tenant_id: str) -> dict:
    """
    Actualiza la configuración del catálogo (PATCH parcial). `campos` trae las
    claves del schema ActualizarCatalogo (model_dump mode=json); None = no
    tocar. Si no existe el registro, lo crea primero.

    Valida los valores contra las listas permitidas: devuelve
    {"ok": False, "status": 422, "mensaje"} si son inválidos.

    Si cambia una columna de imagen (banner/hero/fondo/portada_logo), captura
    la URL anterior ANTES del UPDATE y, tras guardar, pide limpiar el asset
    viejo en Cloudinary. La guardia global de borrado solo lo destruye si ya
    ninguna otra columna/tabla lo sigue usando.
    """
    _asegurar_config(tenant_id)

    columnas_imagen_a_tocar = [
        c for c in COLUMNAS_IMAGEN_CATALOGO if campos.get(c) is not None
    ]
    imagenes_previas: dict = {}
    if columnas_imagen_a_tocar:
        fila_previa = query(
            f"SELECT {', '.join(COLUMNAS_IMAGEN_CATALOGO)} "
            "FROM catalogo_config WHERE tenant_id = %s",
            (tenant_id,),
        )
        imagenes_previas = fila_previa[0] if fila_previa else {}

    # La imagen de `editorial_sobre` vive dentro del JSONB (mig 117), no en
    # COLUMNAS_IMAGEN_CATALOGO. Se captura la URL anterior ANTES del UPDATE
    # para poder liberar el asset viejo después de guardar; la guardia global
    # de borrado decide si sigue en uso en otra columna/tabla o tenant.
    imagen_sobre_previa = ""
    if campos.get("editorial_sobre") is not None:
        fila_sobre = query(
            "SELECT editorial_sobre->>'imagen' AS imagen "
            "FROM catalogo_config WHERE tenant_id = %s",
            (tenant_id,),
        )
        if fila_sobre:
            imagen_sobre_previa = (fila_sobre[0].get("imagen") or "").strip()

    asignaciones = []
    valores = []
    if campos.get("activo") is not None:
        asignaciones.append("activo = %s")
        valores.append(campos["activo"])
    if campos.get("tema") is not None:
        asignaciones.append("tema = %s")
        valores.append(campos["tema"])
    if campos.get("template") is not None:
        asignaciones.append("template = %s")
        valores.append(campos["template"])
    if campos.get("fuente") is not None:
        # Fuente display: whitelist de claves del frontend (migración 044)
        if campos["fuente"] not in FUENTES_CATALOGO:
            return {"ok": False, "status": 422, "mensaje": "Fuente del catálogo no reconocida"}
        asignaciones.append("fuente = %s")
        valores.append(campos["fuente"])
    if campos.get("titulo") is not None:
        asignaciones.append("titulo = %s")
        valores.append(campos["titulo"])
    if campos.get("subtitulo") is not None:
        asignaciones.append("subtitulo = %s")
        valores.append(campos["subtitulo"])
    if campos.get("mostrar_precios") is not None:
        asignaciones.append("mostrar_precios = %s")
        valores.append(campos["mostrar_precios"])
    if campos.get("mostrar_stock") is not None:
        asignaciones.append("mostrar_stock = %s")
        valores.append(campos["mostrar_stock"])
    if campos.get("mostrar_categorias") is not None:
        asignaciones.append("mostrar_categorias = %s")
        valores.append(campos["mostrar_categorias"])
    if campos.get("agrupar_por_categoria") is not None:
        asignaciones.append("agrupar_por_categoria = %s")
        valores.append(campos["agrupar_por_categoria"])
    if campos.get("columnas_movil") is not None:
        asignaciones.append("columnas_movil = %s")
        valores.append(campos["columnas_movil"])
    if campos.get("permitir_descarga") is not None:
        asignaciones.append("permitir_descarga = %s")
        valores.append(campos["permitir_descarga"])
    if campos.get("ocultar_agotados") is not None:
        asignaciones.append("ocultar_agotados = %s")
        valores.append(campos["ocultar_agotados"])
    if campos.get("banner_url") is not None:
        err = _validar_url_cloudinary(campos["banner_url"], "banner_url")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("banner_url = %s")
        valores.append(campos["banner_url"])
    if campos.get("banner_url_movil") is not None:
        err = _validar_url_cloudinary(campos["banner_url_movil"], "banner_url_movil")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("banner_url_movil = %s")
        valores.append(campos["banner_url_movil"])
    if campos.get("hero_estilo") is not None:
        asignaciones.append("hero_estilo = %s")
        valores.append(campos["hero_estilo"])
    if campos.get("banner_texto_color") is not None:
        asignaciones.append("banner_texto_color = %s")
        valores.append(campos["banner_texto_color"])
    if campos.get("banner_mostrar_texto") is not None:
        asignaciones.append("banner_mostrar_texto = %s")
        valores.append(campos["banner_mostrar_texto"])
    if campos.get("banner_mostrar_logo") is not None:
        asignaciones.append("banner_mostrar_logo = %s")
        valores.append(campos["banner_mostrar_logo"])
    if campos.get("banner_mostrar_redes") is not None:
        asignaciones.append("banner_mostrar_redes = %s")
        valores.append(campos["banner_mostrar_redes"])
    if campos.get("anuncio_texto") is not None:
        asignaciones.append("anuncio_texto = %s")
        valores.append(campos["anuncio_texto"])
    if campos.get("fondo_url") is not None:
        err = _validar_url_cloudinary(campos["fondo_url"], "fondo_url")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("fondo_url = %s")
        valores.append(campos["fondo_url"])
    if campos.get("fondo_modo") is not None:
        asignaciones.append("fondo_modo = %s")
        valores.append(campos["fondo_modo"])  # whitelist del Enum ('cover' | 'repeat')
    if campos.get("fondo_opacidad") is not None:
        asignaciones.append("fondo_opacidad = %s")
        valores.append(campos["fondo_opacidad"])
    if campos.get("fondo_color") is not None:
        # Color de fondo: hex #RRGGBB o cadena vacía (= color del tema)
        err = _validar_color_texto(campos["fondo_color"], "fondo_color")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("fondo_color = %s")
        valores.append(campos["fondo_color"])
    if campos.get("relacion_imagen") is not None:
        relacion = str(campos["relacion_imagen"]).strip()
        if relacion not in RELACIONES_IMAGEN:
            return {"ok": False, "status": 422, "mensaje": "Relación de imágenes no reconocida"}
        asignaciones.append("relacion_imagen = %s")
        valores.append(relacion)
    # Modo Hero de la portada (migración 047)
    if campos.get("hero_url") is not None:
        err = _validar_url_cloudinary(campos["hero_url"], "hero_url")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("hero_url = %s")
        valores.append(campos["hero_url"])
    if campos.get("hero_url_movil") is not None:
        err = _validar_url_cloudinary(campos["hero_url_movil"], "hero_url_movil")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("hero_url_movil = %s")
        valores.append(campos["hero_url_movil"])
    if campos.get("hero_opacidad") is not None:
        asignaciones.append("hero_opacidad = %s")
        valores.append(campos["hero_opacidad"])
    if campos.get("hero_color") is not None:
        # Color del velo: hex #RRGGBB o cadena vacía (= gradiente del tema)
        err = _validar_color_texto(campos["hero_color"], "hero_color")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("hero_color = %s")
        valores.append(campos["hero_color"])
    # Layout personalizable del hero (migración 049, Fase 1)
    if campos.get("hero_layout") is not None:
        layout = campos["hero_layout"]
        err = _validar_hero_layout(layout)
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("hero_layout = COALESCE(hero_layout, '{}'::jsonb) || %s::jsonb")
        valores.append(json.dumps(layout))

    # Canasta de compras (migración 083)
    if campos.get("canasta_activada") is not None:
        asignaciones.append("canasta_activada = %s")
        valores.append(campos["canasta_activada"])
    if campos.get("canasta_destino") is not None:
        # Whitelist igual que fondo_modo: el Enum del schema ya limita, pero
        # la capa de dominio es la última barrera (y documenta los válidos).
        if campos["canasta_destino"] not in CANASTA_DESTINOS:
            return {"ok": False, "status": 422, "mensaje": "Destino de la canasta no reconocido"}
        asignaciones.append("canasta_destino = %s")
        valores.append(campos["canasta_destino"])
    if campos.get("canasta_mensaje") is not None:
        # Apertura del pedido (mig 084): texto libre corto. '' = volver al
        # saludo por defecto del frontend.
        mensaje = campos["canasta_mensaje"].strip()
        if len(mensaje) > 300:
            return {"ok": False, "status": 422, "mensaje": "El mensaje de la canasta no puede pasar de 300 caracteres"}
        asignaciones.append("canasta_mensaje = %s")
        valores.append(mensaje)
    if campos.get("seccion_destacada") is not None:
        # Categoría destacada del menú (mig 100): nombre libre corto.
        # '' = ninguna sección con mármol.
        seccion = str(campos["seccion_destacada"]).strip()
        if len(seccion) > 120:
            return {"ok": False, "status": 422, "mensaje": "La sección destacada no puede pasar de 120 caracteres"}
        asignaciones.append("seccion_destacada = %s")
        valores.append(seccion)
    if campos.get("mensaje_cierre") is not None:
        # Cierre del menú (mig 101): texto corto; '' = no se muestra.
        mensaje_cierre = str(campos["mensaje_cierre"]).strip()
        if len(mensaje_cierre) > 160:
            return {"ok": False, "status": 422, "mensaje": "El mensaje de cierre no puede pasar de 160 caracteres"}
        asignaciones.append("mensaje_cierre = %s")
        valores.append(mensaje_cierre)
    if campos.get("portada_logo_url") is not None:
        # Logo transparente de la portada editorial (mig 102): Cloudinary o ''.
        err = _validar_url_cloudinary(campos["portada_logo_url"], "portada_logo_url")
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("portada_logo_url = %s")
        valores.append(campos["portada_logo_url"])
    if campos.get("frase_hero") is not None:
        frase = str(campos["frase_hero"]).strip()
        if len(frase) > 100:
            return {"ok": False, "status": 422, "mensaje": "La frase de portada no puede pasar de 100 caracteres"}
        asignaciones.append("frase_hero = %s")
        valores.append(frase)
    if campos.get("editorial_titulo_catalogo") is not None:
        titulo_catalogo = str(campos["editorial_titulo_catalogo"]).strip()
        if len(titulo_catalogo) > 60:
            return {"ok": False, "status": 422, "mensaje": "El título de la sección no puede pasar de 60 caracteres"}
        asignaciones.append("editorial_titulo_catalogo = %s")
        valores.append(titulo_catalogo)
    if campos.get("editorial_guia") is not None:
        err = _validar_editorial_guia(campos["editorial_guia"])
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("editorial_guia = %s::jsonb")
        valores.append(json.dumps(campos["editorial_guia"]))
    if campos.get("editorial_sobre") is not None:
        # Sección "Sobre el negocio" de la plantilla Editorial (migración 117).
        err = _validar_editorial_sobre(campos["editorial_sobre"])
        if err:
            return {"ok": False, "status": 422, "mensaje": err}
        asignaciones.append("editorial_sobre = %s::jsonb")
        valores.append(json.dumps(campos["editorial_sobre"]))
    if campos.get("personalizado_id") is not None:
        # Diseño a medida de la plantilla personalizada (migración 118):
        # clave corta; '' = quitar el diseño. Se valida también aquí porque
        # el valor entra por PATCH y por el MCP.
        diseno = str(campos["personalizado_id"]).strip()
        if diseno != "" and not RE_PERSONALIZADO_ID.match(diseno):
            return {"ok": False, "status": 422, "mensaje": "El diseño personalizado no es válido"}
        asignaciones.append("personalizado_id = %s")
        valores.append(diseno)
    if campos.get("carta_fotos") is not None:
        # Miniaturas en plantillas tipo carta (migración 118).
        asignaciones.append("carta_fotos = %s")
        valores.append(bool(campos["carta_fotos"]))
    if campos.get("portada_estilo") is not None:
        # Fondo de portada de las plantillas full-page (migración 120).
        # Whitelist en la capa de dominio: el MCP y el snapshot entran por aquí.
        estilo_portada = str(campos["portada_estilo"]).strip()
        if estilo_portada not in PORTADA_ESTILOS:
            return {"ok": False, "status": 422, "mensaje": "Estilo de portada no reconocido"}
        asignaciones.append("portada_estilo = %s")
        valores.append(estilo_portada)
    if campos.get("secciones_filas") is not None:
        # Modo "Filas" del catálogo público (migración 121).
        asignaciones.append("secciones_filas = %s")
        valores.append(bool(campos["secciones_filas"]))

    # Slug legible editable (migración 112): cambiar_slug valida disponibilidad,
    # guarda el anterior en el historial y actualiza la fila en su transacción.
    slug_resultado = None
    if campos.get("slug") is not None:
        slug_resultado = cambiar_slug(tenant_id, str(campos["slug"]))
        if not slug_resultado.get("ok"):
            return slug_resultado

    if not asignaciones:
        if slug_resultado is not None:
            return {
                "ok": True,
                "slug": slug_resultado.get("slug"),
                "mensaje": slug_resultado.get("mensaje", "Enlace del catálogo actualizado"),
            }
        return {"ok": True, "mensaje": "Nada que actualizar"}

    asignaciones.append("updated_at = now()")
    valores.append(tenant_id)
    execute(
        f"UPDATE catalogo_config SET {', '.join(asignaciones)} WHERE tenant_id = %s",
        tuple(valores)
    )

    # Limpieza centralizada de imágenes reemplazadas/quitadas del catálogo.
    # Se hace DESPUÉS de guardar para que la URL vieja ya no esté referenciada
    # en esta columna; si otra columna/tabla la usa, borrar_imagen_cloudinary
    # la conserva.
    if columnas_imagen_a_tocar:
        try:
            from database.imagenes import borrar_imagen_cloudinary
            for columna in columnas_imagen_a_tocar:
                anterior = (imagenes_previas.get(columna) or "").strip()
                nueva = (campos.get(columna) or "").strip()
                if anterior and anterior != nueva and "res.cloudinary.com" in anterior:
                    borrar_imagen_cloudinary(anterior)
        except Exception as e:
            print(f"No se pudo limpiar una imagen anterior del catálogo: {e}")

    # Limpieza de la imagen previa de `editorial_sobre` (mig 117): va aparte
    # porque la URL vive en el JSONB. Se hace tras el UPDATE y solo si cambió;
    # borrar_imagen_cloudinary aplica su guardia global (si otra columna,
    # tabla o tenant la usa, la conserva).
    if campos.get("editorial_sobre") is not None:
        sobre_nuevo = campos.get("editorial_sobre")
        nueva_sobre = (
            ((sobre_nuevo.get("imagen") or "").strip()
             if isinstance(sobre_nuevo, dict) else "")
        )
        if (
            imagen_sobre_previa
            and imagen_sobre_previa != nueva_sobre
            and "res.cloudinary.com" in imagen_sobre_previa
        ):
            try:
                from database.imagenes import borrar_imagen_cloudinary
                borrar_imagen_cloudinary(imagen_sobre_previa)
            except Exception as e:
                print(f"No se pudo limpiar la imagen anterior de editorial_sobre: {e}")

    respuesta = {"ok": True, "mensaje": "Configuración del catálogo actualizada"}
    if slug_resultado is not None:
        respuesta["slug"] = slug_resultado.get("slug")
    return respuesta


def obtener_catalogo_publico(slug: str) -> dict:
    """
    Catálogo público del tenant identificado por su slug actual o histórico
    (los slugs viejos guardados en catalogo_slugs_historicos siguen resolviendo).

    SEGURIDAD (misma que cuando vivía en routers/publico.py):
      - El tenant_id se resuelve por slug INTERNAMENTE y nunca se devuelve.
      - Solo campos públicos de los productos: sin costo, ganancia_bruta,
        codigo_interno ni tenant_id.
      - Solo expone el catálogo si activo = true; si el tenant oculta los
        agotados, se filtran aquí (el cliente no debe descargar datos que no
        debe ver; servicios y compuestos SIEMPRE se muestran: no se agotan).

    Devuelve {"ok": False, "status": 404, "mensaje"} si el slug no existe o el
    catálogo no está activo.
    """
    # 0. Resolver slug actual o histórico (links y QR antiguos siguen vivos).
    resuelto = resolver_slug_publico(slug)
    if not resuelto:
        return {"ok": False, "status": 404, "mensaje": "Catálogo no encontrado o no activo"}
    tenant_slug = resuelto["tenant_id"]

    # 1. Una sola query: obtiene config + tenant_id + logo al mismo tiempo.
    #    Solo retorna resultado si activo = true (catálogo habilitado).
    #    LEFT JOIN con tenants para obtener el logo personalizado del negocio.
    config_rows = query(
        "SELECT cc.tenant_id, cc.tema, cc.template, cc.titulo, cc.subtitulo, cc.fuente, "
        "       cc.mostrar_precios, cc.mostrar_stock, cc.mostrar_categorias, cc.agrupar_por_categoria, cc.columnas_movil, cc.permitir_descarga, cc.ocultar_agotados, cc.relacion_imagen, "
        "       cc.banner_url, cc.banner_url_movil, cc.hero_estilo, cc.banner_texto_color, cc.banner_mostrar_texto, cc.banner_mostrar_logo, cc.banner_mostrar_redes, cc.anuncio_texto, "
        "       cc.fondo_url, cc.fondo_modo, cc.fondo_opacidad, cc.fondo_color, "
        "       cc.hero_url, cc.hero_url_movil, cc.hero_color, cc.hero_opacidad, cc.hero_layout, "
        "       cc.canasta_activada, cc.canasta_destino, cc.canasta_mensaje, cc.seccion_destacada, cc.mensaje_cierre, cc.portada_logo_url, cc.frase_hero, cc.editorial_titulo_catalogo, cc.editorial_guia, cc.editorial_sobre, cc.personalizado_id, cc.carta_fotos, cc.portada_estilo, cc.secciones_filas, "
        "       t.logo, t.empresa, t.telefono, t.correo, t.instagram, t.facebook, t.tiktok, t.sitio_web, t.maps, t.giro, "
        "       t.controlar_inventario "
        "FROM catalogo_config cc "
        "LEFT JOIN tenants t ON cc.tenant_id = t.id "
        "WHERE cc.tenant_id = %s AND cc.activo = true",
        (tenant_slug,)
    )
    if not config_rows:
        return {"ok": False, "status": 404, "mensaje": "Catálogo no encontrado o no activo"}

    cfg = config_rows[0]

    # tenant_id se usa INTERNAMENTE — nunca se devuelve al cliente
    tenant_id = cfg["tenant_id"]

    # Bucket propio del catálogo público (migración 093): los picos de
    # visitantes/bots no consumen el cupo del POS ni del MCP. Se cuenta ya
    # resuelto el slug → tenant y antes de armar la respuesta (también aplica
    # al snapshot del modo local). Si el contador falla, registrar_trafico
    # deja pasar la solicitud (fail-open).
    from database.trafico import registrar_trafico
    registrar_trafico(str(tenant_id), "catalogo")

    # 2-bis. Snapshot del MODO LOCAL (migración 069): si el tenant publicó su
    # catálogo desde el dispositivo, los productos viven en catalogo_publicado
    # y se sirven de ahí (dibujando desde datos, NO un HTML estático). Los
    # tenants de nube nunca tienen filas aquí y siguen el path vivo de abajo.
    # Import diferido: catalogo_publicado importa _asegurar_config de este
    # módulo — un import top-level aquí crearía un ciclo.
    from database.catalogo_publicado import obtener_snapshot_publico
    snapshot = obtener_snapshot_publico(tenant_id)
    if snapshot:
        respuesta = _catalogo_desde_snapshot(cfg, snapshot)
        respuesta["idiomas"] = obtener_idiomas_publicos(tenant_id)
        return respuesta

    # 2. Productos activos: solo campos públicos.
    #    Se incluye stock_total para que el cliente sepa si hay disponibilidad,
    #    pero NO se incluye costo, ganancia_bruta, codigo_interno ni tenant_id.
    #
    #    NOTA: precio_venta y stock_total viven en la tabla `lotes`, no en `productos`.
    #    Esta query sigue el mismo patrón que get_inventario_consolidado() en lotes.py.
    # Solo categorías marcadas como visibles en el catálogo
    cat_subquery = _obtener_categorias_subquery("p", visible_only=True)
    productos = query(f"""
        SELECT
            p.Producto                    AS producto,
            p.Descripcion                 AS descripcion,
            p.Imagen                      AS imagen,
            p.sufijo_precio               AS sufijo_precio,
            p.tamano_cm                   AS tamano_cm,
            p.tipo_producto               AS tipo_producto,
            p.orden_catalogo              AS orden_catalogo,
            -- Las variaciones traen su propio `stock` (ver query de variaciones abajo)
            -- Servicios (sin lotes) usan su precio de servicio; productos normales el MAX de lotes
            -- Precio MAX de lotes CON stock; si ninguno tiene, cae al MAX de todos
            COALESCE(MAX(CASE WHEN l.Stock_Lote > 0 THEN l.Precio_Venta END), MAX(l.Precio_Venta), p.precio_servicio, 0) AS precio_venta,
            -- Rango de precios de los lotes CON stock (para mostrar "$X – $Y")
            COALESCE(MIN(CASE WHEN l.Stock_Lote > 0 THEN l.Precio_Venta END), MAX(l.Precio_Venta), p.precio_servicio, 0) AS precio_min,
            COALESCE(MAX(CASE WHEN l.Stock_Lote > 0 THEN l.Precio_Venta END), MAX(l.Precio_Venta), p.precio_servicio, 0) AS precio_max,
            CASE WHEN p.tipo_producto IN ('servicio', 'compuesto') THEN 0
                 ELSE COALESCE(SUM(l.Stock_Lote), 0) END          AS stock_total,
            {cat_subquery}
        FROM productos p
        LEFT JOIN lotes l ON l.producto_id = p.id AND l.tenant_id = p.tenant_id AND l.Estado = 'Activo'
        WHERE p.Estado = 'Activo' AND p.tenant_id = %s
        AND p.visible_en_catalogo = true
        GROUP BY p.Producto, p.Descripcion, p.Imagen, p.sufijo_precio, p.tamano_cm, p.tipo_producto, p.precio_servicio, p.orden_catalogo, p.id
        ORDER BY p.orden_catalogo ASC NULLS LAST, p.Producto ASC
    """, (tenant_id,))

    # 3. Galería completa por producto: foto principal + extras (producto_imagenes).
    #    producto_imagenes solo existe para tenants Plus; si no hay filas, la
    #    galería queda solo con la foto principal (o vacía si no tiene foto).
    extras = query(
        "SELECT p.Producto AS producto, pi.url AS url "
        "FROM producto_imagenes pi "
        "JOIN productos p ON pi.producto_id = p.id "
        "WHERE p.tenant_id = %s "
        "ORDER BY p.Producto ASC, pi.orden ASC",
        (tenant_id,)
    )
    extras_por_producto: dict = {}
    for fila in extras:
        extras_por_producto.setdefault(fila["producto"], []).append(fila["url"])

    # 3b. Variaciones por producto (nombre + precio propio).
    #     Si un producto tiene variaciones, el catálogo muestra "desde $X"
    #     (precio mínimo) y el modal permite elegir la variación.
    # Suma el stock de los lotes ligados a cada variación (cada variación
    # lleva su propio inventario).
    variaciones = query("""
        SELECT p.Producto AS producto, p.tipo_producto AS tipo_producto,
               v.id, v.nombre, v.precio, v.foto, v.tamano_cm,
               COALESCE((SELECT SUM(l.Stock_Lote) FROM lotes l
                         WHERE l.variacion_id = v.id AND l.Estado='Activo'
                           AND l.tenant_id = v.tenant_id), 0) AS stock
        FROM producto_variaciones v
        JOIN productos p ON p.id = v.producto_id
        WHERE p.tenant_id = %s
        ORDER BY p.Producto ASC, v.nombre ASC
    """, (tenant_id,))
    variaciones_por_producto: dict = {}
    for v in variaciones:
        item = {
            "id": v["id"],
            "nombre": v["nombre"],
            "precio": float(v["precio"] or 0),
            "foto": v.get("foto") or "",
            # Tamaño propio de la variación (066): pill "X cm" del modal.
            "tamano_cm": float(v["tamano_cm"]) if v.get("tamano_cm") is not None else None,
        }
        # El stock solo controla disponibilidad en productos de inventario:
        # compuesto/servicio (sin lotes) nunca deben verse "Agotados" y la
        # ausencia de `stock` indica al frontend que la variación siempre está.
        # Con controlar_inventario=false tampoco se expone (modo menú).
        controla_inventario = cfg.get("controlar_inventario") is not False
        if (v.get("tipo_producto") or "stock") == "stock" and controla_inventario:
            item["stock"] = float(v["stock"] or 0)
        variaciones_por_producto.setdefault(v["producto"], []).append(item)

    # 3c. Desglose por PRECIO: lotes activos CON stock agrupados por precio.
    #     El mismo producto comprado a distinto costo sale a distinto precio
    #     (ej. plantas: un lote a $120 y otro a $160) — el modal muestra
    #     "cuántas uds quedan a cada precio". Solo precio y unidades: el costo
    #     NUNCA se expone en el catálogo público. Los lotes ligados a una
    #     variación quedan fuera (cada variación ya trae su precio/stock).
    precios_lote = query("""
        SELECT p.Producto AS producto, l.Precio_Venta AS precio,
               SUM(l.Stock_Lote) AS stock
        FROM lotes l
        JOIN productos p ON p.id = l.producto_id
        WHERE l.tenant_id = %s AND p.tenant_id = %s
          AND p.Estado = 'Activo' AND p.visible_en_catalogo = true
          AND l.Estado = 'Activo' AND l.Stock_Lote > 0
          AND l.variacion_id IS NULL
        GROUP BY p.Producto, l.Precio_Venta
        ORDER BY p.Producto ASC, l.Precio_Venta ASC
    """, (tenant_id, tenant_id))
    precios_por_producto: dict = {}
    for fila in precios_lote:
        precios_por_producto.setdefault(fila["producto"], []).append({
            "precio": round(float(fila["precio"] or 0), 2),
            "stock": float(fila["stock"] or 0),
        })

    # Armar el campo imagenes (sin duplicados y sin "No hay foto")
    for p in productos:
        galeria: list[str] = []
        if p.get("imagen") and p["imagen"] != "No hay foto":
            galeria.append(p["imagen"])
        for url in extras_por_producto.get(p["producto"], []):
            if url and url not in galeria:
                galeria.append(url)
        p["imagenes"] = galeria
        p["variaciones"] = variaciones_por_producto.get(p["producto"], [])
        # El desglose por precio solo aplica SIN variaciones (con variaciones
        # cada una gobierna su propio precio/stock y se muestra "desde $X").
        p["precios"] = [] if p["variaciones"] else precios_por_producto.get(p["producto"], [])

    # Si el tenant oculta los productos agotados, excluirlos de la respuesta.
    # En modo sin inventario (controlar_inventario=false) nada se considera
    # agotado: no se filtra ningún producto de stock.
    if bool(cfg.get("ocultar_agotados")) and cfg.get("controlar_inventario") is not False:
        productos = [
            p for p in productos
            if p.get("tipo_producto") in ("servicio", "compuesto") or (p.get("stock_total") or 0) > 0
        ]

    # 4. Orden manual de las categorías (drag & drop desde Personalización).
    #     El catálogo público agrupa por categoría: el frontend recibe el mapa
    #     nombre→orden y respeta ese orden; todo lo que no esté en el mapa
    #     (ej. "Sin categoría") sigue al final, alfabético.
    ordenes = query(
        "SELECT nombre, orden FROM categorias WHERE tenant_id = %s AND orden IS NOT NULL ORDER BY orden ASC",
        (tenant_id,)
    )
    mapa_orden = {fila["nombre"]: fila["orden"] for fila in ordenes}

    # 4-bis. Título público y nota por categoría (migración 101): el template
    #        Menú los usa para mostrar "Para abrir apetito" o las notas de
    #        sección sin cambiar los nombres internos del POS/inventario.
    filas_meta = query(
        "SELECT nombre, titulo_publico, nota FROM categorias WHERE tenant_id = %s",
        (tenant_id,)
    )
    categorias_meta = {
        fila["nombre"]: {
            "titulo": fila.get("titulo_publico") or "",
            "nota": fila.get("nota") or "",
        }
        for fila in filas_meta
        if (fila.get("titulo_publico") or fila.get("nota"))
    }

    # 4-ter. Subsecciones (migración 110): mapa hijo → padre. Las raíces no
    # aparecen en el mapa. El frontend arma el árbol sección → subsección con
    # esto y `orden_categorias` (que ordena hermanas).
    filas_padre = query(
        "SELECT h.nombre AS hija, p.nombre AS padre "
        "FROM categorias h JOIN categorias p ON p.id = h.parent_id "
        "WHERE h.tenant_id = %s",
        (tenant_id,),
    )
    categorias_padre = {fila["hija"]: fila["padre"] for fila in filas_padre}

    # 4-quater. Ranking de más vendidos (solo ordinal, para destacar en el
    # hero de plantillas como Editorial). Solo aplica a productos visibles.
    ranking_ventas = _ranking_ventas_publico(tenant_id)
    for p in productos:
        if p["producto"] in ranking_ventas:
            p["ranking_ventas"] = ranking_ventas[p["producto"]]

    # 5. Contacto y config pública: helpers compartidos con el snapshot del
    #    Modo Local (database/catalogo_publicado.py).
    return {
        "config": _config_publica(cfg),
        "productos": productos,
        "orden_categorias": mapa_orden,
        "categorias_meta": categorias_meta,
        "categorias_padre": categorias_padre,
        "contacto": _contacto_publico(cfg),
        # Idiomas activos (migración 104): solo metadatos; el JSON de contenido
        # se descarga bajo demanda desde /traduccion/{idioma}.
        "idiomas": obtener_idiomas_publicos(tenant_id),
        # El giro permite a la vista pública usar "Menú" en restaurante y
        # "Catálogo" en el resto (sin exponer el tenant_id).
        "giro": cfg.get("giro") or "tienda",
    }


def _contacto_publico(cfg: dict) -> dict:
    """Datos de contacto del negocio (migración 043): solo columnas públicas
    escritas voluntariamente por el tenant. Se normalizan (trim) y se devuelven
    como strings vacíos cuando no existen; el footer del catálogo renderiza
    únicamente lo que venga lleno. Compartido por el path vivo y el snapshot."""
    return {
        "telefono": (cfg.get("telefono") or "").strip(),
        "correo": (cfg.get("correo") or "").strip(),
        "instagram": (cfg.get("instagram") or "").strip(),
        "facebook": (cfg.get("facebook") or "").strip(),
        "tiktok": (cfg.get("tiktok") or "").strip(),
        "sitio_web": (cfg.get("sitio_web") or "").strip(),
        "maps": (cfg.get("maps") or "").strip(),
    }


def _ranking_ventas_publico(tenant_id: str) -> dict[str, int]:
    """Ranking ordinal de productos por unidades vendidas activas.

    Solo se expone la posición (1 = más vendido) para que las plantillas puedan
    destacar productos populares sin revelar unidades vendidas. Las ventas
    anuladas/inactivas se excluyen y los empates se ordenan por nombre.
    """
    if not tenant_id:
        return {}
    try:
        filas = query(
            "SELECT producto, SUM(cantidad) AS vendidos "
            "FROM ventas "
            "WHERE tenant_id = %s AND estado != 'Inactivo' "
            "GROUP BY producto "
            "HAVING SUM(cantidad) > 0 "
            "ORDER BY vendidos DESC, producto ASC",
            (tenant_id,),
        )
    except Exception as e:
        # El catálogo público no debe fallar si la tabla de ventas no existe
        # todavía o el agregado falla; simplemente cae al orden normal.
        print(f"[CATALOGO] ranking de ventas no disponible: {type(e).__name__}: {e}")
        return {}
    ranking: dict[str, int] = {}
    for i, fila in enumerate(filas, start=1):
        nombre = str(fila.get("producto") or "")
        if nombre and nombre not in ranking:
            ranking[nombre] = i
    return ranking


def _config_publica(cfg: dict) -> dict:
    """Config pública del catálogo a partir de la fila de catalogo_config.

    Fuente ÚNICA de las claves de config: la usan el path vivo y el snapshot
    del Modo Local. Así una clave nueva entra sola a los dos caminos (y la
    whitelist de database/catalogo_esquema.py la acepta sin tocar nada más).
    """
    return {
        "tema": cfg["tema"],
        "template": cfg["template"],
        "titulo": cfg["titulo"],
        "subtitulo": cfg.get("subtitulo", ""),
        "fuente": cfg.get("fuente") or "serif",
        "mostrar_precios": cfg["mostrar_precios"],
        # El stock se muestra por defecto: null/true → true
        "mostrar_stock": cfg["mostrar_stock"] is not False,
        "mostrar_categorias": cfg["mostrar_categorias"],
        "agrupar_por_categoria": cfg.get("agrupar_por_categoria"),
        "columnas_movil": cfg.get("columnas_movil") or 2,
        "permitir_descarga": bool(cfg.get("permitir_descarga")),
        "ocultar_agotados": bool(cfg.get("ocultar_agotados")),
        # Modo sin inventario (migración 109): el catálogo público ignora el
        # stock (sin "Agotado"/unidades) cuando el negocio no controla existencias.
        "controlar_inventario": cfg.get("controlar_inventario") is not False,
        "banner_url": cfg.get("banner_url") or "",
        "banner_url_movil": cfg.get("banner_url_movil") or "",
        "hero_estilo": cfg.get("hero_estilo") or "gradiente",
        "banner_texto_color": cfg.get("banner_texto_color") or "#ffffff",
        "banner_mostrar_texto": cfg.get("banner_mostrar_texto") is not False,
        "banner_mostrar_logo": cfg.get("banner_mostrar_logo") is not False,
        "banner_mostrar_redes": cfg.get("banner_mostrar_redes") is not False,
        "anuncio_texto": cfg.get("anuncio_texto") or "",
        "relacion_imagen": cfg.get("relacion_imagen") or "1:1",
        "logo": cfg.get("logo") or "",
        # Nombre del negocio para la imagen OG del link público (no es un dato
        # sensible: ya se muestra en el negocio/catálogo). El título del catálogo
        # (`titulo`) puede ser genérico ("Catálogo"/"Menú") o una frase editable.
        "empresa": (cfg.get("empresa") or "").strip(),
        # Fondo del catálogo con imagen (migración 045): '' = usa el tema
        "fondo_url": cfg.get("fondo_url") or "",
        "fondo_modo": cfg.get("fondo_modo") if cfg.get("fondo_modo") in ("cover", "repeat") else "cover",
        "fondo_opacidad": int(cfg["fondo_opacidad"]) if cfg.get("fondo_opacidad") is not None else 100,
        "fondo_color": cfg.get("fondo_color") or "",
        # Modo Hero de la portada (migración 047)
        "hero_url": cfg.get("hero_url") or "",
        "hero_url_movil": cfg.get("hero_url_movil") or "",
        "hero_color": cfg.get("hero_color") or "",
        "hero_opacidad": int(cfg["hero_opacidad"]) if cfg.get("hero_opacidad") is not None else 40,
        # Layout personalizable del hero (migración 049): dict parcial;
        # vacío = defaults (texto centro, logo y botón visibles, sin redes)
        "hero_layout": cfg.get("hero_layout") or {},
        # Canasta de compras (migración 083): el público solo la ve si el
        # tenant la activó; el destino decide el checkout (whatsapp/instagram)
        "canasta_activada": bool(cfg.get("canasta_activada")),
        "canasta_destino": cfg.get("canasta_destino") if cfg.get("canasta_destino") in CANASTA_DESTINOS else "whatsapp",
        # Apertura del pedido (mig 084): '' = el frontend usa su saludo default
        "canasta_mensaje": cfg.get("canasta_mensaje") or "",
        # Categoría destacada con panel marmoleado en la plantilla Menú (mig 100)
        "seccion_destacada": cfg.get("seccion_destacada") or "",
        # Cierre del menú (mig 101): '' = no se muestra
        "mensaje_cierre": cfg.get("mensaje_cierre") or "",
        # Logo transparente de la portada editorial (mig 102); '' = logo normal
        "portada_logo_url": cfg.get("portada_logo_url") or "",
        "frase_hero": cfg.get("frase_hero") or "",
        "editorial_titulo_catalogo": cfg.get("editorial_titulo_catalogo") or "",
        "editorial_guia": cfg.get("editorial_guia") if isinstance(cfg.get("editorial_guia"), dict) else {},
        "editorial_sobre": cfg.get("editorial_sobre") if isinstance(cfg.get("editorial_sobre"), dict) else {},
        # Diseño a medida (migración 118): '' = plantilla estándar.
        "personalizado_id": cfg.get("personalizado_id") or "",
        # Miniaturas en plantillas tipo carta (migración 118).
        "carta_fotos": bool(cfg.get("carta_fotos")),
        # Portada de las plantillas full-page (migración 120): 'auto' = firma
        # de la plantilla (cero cambio visual para catálogos existentes).
        "portada_estilo": cfg.get("portada_estilo") if cfg.get("portada_estilo") in PORTADA_ESTILOS else "auto",
        # Modo "Filas" (migración 121): secciones como carrusel horizontal.
        "secciones_filas": bool(cfg.get("secciones_filas")),
    }


def _catalogo_desde_snapshot(cfg: dict, snapshot: list) -> dict:
    """
    Arma la respuesta pública desde el snapshot del Modo Local (mismas formas
    que el path vivo de arriba). La fila '__config__' trae SOLO los overrides
    del tenant local (titulo, logo ya en Cloudinary, subtitulo, contacto,
    orden_categorias…); el resto sale de catalogo_config (valores default) —
    los productos llegan ya en el orden guardado (columna `orden`).

    El snapshot llega normalizado por database/catalogo_esquema.py; el filtro
    `if k in config` es la segunda barrera: ni una fila vieja sin normalizar
    puede meter claves nuevas en la config pública.
    """
    fila_config = next((f for f in snapshot if f["clave"] == "__config__"), None)
    extra = dict((fila_config or {}).get("data") or {})
    # contacto y orden_categorias viajan en la fila de config, pero NO son
    # claves de config: se extraen antes del overlay.
    contacto_snap = extra.pop("contacto", None)
    orden_snap = extra.pop("orden_categorias", None)
    categorias_meta_snap = extra.pop("categorias_meta", None)
    categorias_padre_snap = extra.pop("categorias_padre", None)
    if not isinstance(contacto_snap, dict):
        contacto_snap = {}
    if not isinstance(orden_snap, dict):
        orden_snap = {}
    if not isinstance(categorias_meta_snap, dict):
        categorias_meta_snap = {}
    if not isinstance(categorias_padre_snap, dict):
        categorias_padre_snap = {}

    productos = []
    for fila in snapshot:
        if fila["clave"] == "__config__":
            continue
        p = dict(fila["data"])
        p.setdefault("variaciones", [])
        p.setdefault("precios", [])
        p.setdefault("imagenes", [])
        productos.append(p)

    # Mismo orden que el path vivo: primero los que tienen orden manual y
    # después los alfabéticos. El frontend agrupa por categoría conservando
    # esta secuencia.
    productos.sort(key=lambda p: (
        p.get("orden_catalogo") is None,
        p.get("orden_catalogo") if p.get("orden_catalogo") is not None else 0,
        str(p.get("producto") or "").casefold(),
    ))

    # Config: defaults del path vivo + overrides publicados por el tenant.
    # Solo se copian claves que YA existen en la config pública: aunque llegue
    # una fila sin normalizar, nada ajeno entra a la respuesta.
    config = _config_publica(cfg)
    for k, v in extra.items():
        if k in config:
            config[k] = v

    ranking_ventas = _ranking_ventas_publico(str(cfg.get("tenant_id") or ""))
    for p in productos:
        if p.get("producto") in ranking_ventas:
            p["ranking_ventas"] = ranking_ventas[p["producto"]]

    return {
        "config": config,
        "productos": productos,
        "orden_categorias": orden_snap,
        "categorias_meta": categorias_meta_snap,
        "categorias_padre": categorias_padre_snap,
        "contacto": {**_contacto_publico(cfg), **contacto_snap},
        "giro": cfg.get("giro") or "tienda",
    }
