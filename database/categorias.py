# ==============================================================================
# backend/database/categorias.py
# CRUD de categorías (tabla categorias + pivote producto_categorias).
# Extraído de lotes.py — Fase 1/2 del refactor por dominio.
# ==============================================================================

from database.conexion import query, execute, get_conn, release_conn
from database.helpers import _slugify


def listar_categorias(tenant_id: str) -> list[dict]:
    """
    Devuelve todas las categorías del tenant con el conteo de productos asociados.
    Útil para mostrar en la gestión de categorías del frontend.

    Orden: `orden ASC` (personalizado, drag & drop desde Personalización) y
    las categorías sin orden personalizado (NULL) van al final, alfabéticas.
    """
    return query("""
        SELECT
            c.id,
            c.nombre,
            c.slug,
            c.visible_en_catalogo,
            c.orden,
            c.titulo_publico,
            c.nota,
            c.parent_id,
            padre.nombre AS padre,
            COUNT(pc.producto_id) AS total_productos
        FROM categorias c
        LEFT JOIN categorias padre ON padre.id = c.parent_id
        LEFT JOIN producto_categorias pc ON pc.categoria_id = c.id
        WHERE c.tenant_id = %s
        GROUP BY c.id, c.nombre, c.slug, c.visible_en_catalogo, c.orden,
                 c.titulo_publico, c.nota, c.parent_id, padre.nombre
        ORDER BY c.orden ASC NULLS LAST, c.nombre ASC
    """, (tenant_id,))


def crear_categoria(nombre: str, tenant_id: str, parent_id: str | None = None) -> dict:
    """
    Crea una categoría nueva para el tenant. Con `parent_id` crea una
    subsección (migración 110): el padre debe ser una categoría raíz del mismo
    tenant y solo se admite un nivel. Si ya existe, retorna la existente.

    `orden` queda NULL: se muestra al final del listado personalizado
    (NULLS LAST) hasta que el tenant arrastre y guarde un reordenamiento.
    """
    nombre = (nombre or "").strip()
    if not nombre:
        return {"ok": False, "mensaje": "El nombre de la categoría es obligatorio"}

    parent = None
    if parent_id:
        parent = query(
            "SELECT id, parent_id FROM categorias WHERE id = %s AND tenant_id = %s",
            (str(parent_id), tenant_id),
        )
        if not parent:
            return {"ok": False, "mensaje": "La sección padre no encontrada"}
        if parent[0].get("parent_id"):
            return {"ok": False, "mensaje": "Solo se permite un nivel de subsecciones"}

    slug = _slugify(nombre)

    result = query("""
        INSERT INTO categorias (tenant_id, nombre, slug, parent_id)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (tenant_id, nombre) DO NOTHING
        RETURNING id, nombre, slug, parent_id
    """, (tenant_id, nombre, slug, str(parent_id) if parent_id else None))

    if not result:
        # Si no se insertó es porque ya existe, la recuperamos
        existente = query(
            "SELECT id, nombre, slug, parent_id FROM categorias "
            "WHERE nombre = %s AND tenant_id = %s",
            (nombre, tenant_id)
        )
        if existente:
            return {"ok": True, "categoria": existente[0], "mensaje": f"La categoría '{nombre}' ya existía"}
        return {"ok": False, "mensaje": "Error al crear la categoría"}

    return {"ok": True, "categoria": result[0], "mensaje": f"Categoría '{nombre}' creada"}


def renombrar_categoria(viejo_nombre: str, nuevo_nombre: str, tenant_id: str) -> dict:
    """
    Cambia el nombre de una categoría y actualiza su slug.
    Retorna la categoría actualizada o un error si no existe.
    """
    viejo_nombre = viejo_nombre.strip()
    nuevo_nombre = nuevo_nombre.strip()
    nuevo_slug = _slugify(nuevo_nombre)

    result = query("""
        UPDATE categorias
        SET nombre = %s, slug = %s
        WHERE nombre = %s AND tenant_id = %s
        RETURNING id, nombre, slug
    """, (nuevo_nombre, nuevo_slug, viejo_nombre, tenant_id))

    if not result:
        return {"ok": False, "mensaje": f"Categoría '{viejo_nombre}' no encontrada"}

    return {
        "ok": True,
        "categoria": result[0]
    }


def eliminar_categoria_de_productos(categoria: str, tenant_id: str) -> dict:
    """
    Elimina una categoría de todos los productos del tenant.
    Busca la categoría por nombre en la tabla 'categorias',
    elimina todas las relaciones en 'producto_categorias' y
    luego elimina la categoría misma.
    """
    categoria = categoria.strip()

    # Buscar la categoría por nombre y tenant
    result = query(
        "SELECT id FROM categorias WHERE nombre = %s AND tenant_id = %s",
        (categoria, tenant_id)
    )

    if not result:
        return {
            "ok": True,
            "categoria_eliminada": categoria,
            "productos_actualizados": 0
        }

    cat_id = result[0]["id"]

    # Una sección con subsecciones no se borra en silencio: primero hay que
    # vaciarla/mover sus hijas para no perder productos ni jerarquía.
    hijas = query(
        "SELECT COUNT(*) AS count FROM categorias WHERE parent_id = %s AND tenant_id = %s",
        (cat_id, tenant_id),
    )
    if hijas and hijas[0]["count"]:
        return {
            "ok": False,
            "mensaje": "La sección tiene subsecciones; elimínalas o muévelas primero",
        }

    # Contar cuántos productos tenían esta categoría
    affected = query(
        "SELECT COUNT(*) as count FROM producto_categorias WHERE categoria_id = %s",
        (cat_id,)
    )
    actualizados = affected[0]["count"] if affected else 0

    # Eliminar relaciones en la tabla pivote (CASCADE también lo haría,
    # pero hacemos DELETE explícito para claridad y control)
    execute(
        "DELETE FROM producto_categorias WHERE categoria_id = %s",
        (cat_id,)
    )

    # Eliminar la categoría de la tabla madre
    execute(
        "DELETE FROM categorias WHERE id = %s AND tenant_id = %s",
        (cat_id, tenant_id)
    )

    return {
        "ok": True,
        "categoria_eliminada": categoria,
        "productos_actualizados": actualizados
    }


def actualizar_categoria_catalogo(
    categoria: str,
    titulo_publico: str | None,
    nota: str | None,
    tenant_id: str,
) -> dict:
    """
    Guarda los textos públicos de una categoría para la plantilla Menú
    (migración 101): `titulo_publico` reemplaza al nombre solo en el menú y
    `nota` es el texto bajo el título de la sección. None = conservar el valor
    actual; '' = quitarlo.
    """
    categoria = categoria.strip()
    fila = query(
        "SELECT id, titulo_publico, nota FROM categorias "
        "WHERE nombre = %s AND tenant_id = %s",
        (categoria, tenant_id),
    )
    if not fila:
        return {"ok": False, "mensaje": f"Categoría '{categoria}' no encontrada"}

    titulo = (fila[0]["titulo_publico"] or "") if titulo_publico is None else titulo_publico.strip()
    texto_nota = (fila[0]["nota"] or "") if nota is None else nota.strip()
    if len(titulo) > 80:
        return {"ok": False, "mensaje": "El título del menú no puede pasar de 80 caracteres"}
    if len(texto_nota) > 1200:
        return {"ok": False, "mensaje": "La nota de la categoría no puede pasar de 1200 caracteres"}

    execute(
        "UPDATE categorias SET titulo_publico = %s, nota = %s "
        "WHERE id = %s AND tenant_id = %s",
        (titulo, texto_nota, fila[0]["id"], tenant_id),
    )
    return {
        "ok": True,
        "categoria": {
            "nombre": categoria,
            "titulo_publico": titulo,
            "nota": texto_nota,
        },
        "mensaje": f"Categoría '{categoria}' actualizada",
    }


def toggle_visibilidad_categoria(categoria: str, tenant_id: str) -> dict:
    """
    Alterna la visibilidad de una categoría en el catálogo público.
    Si estaba visible, la oculta y viceversa.
    """
    categoria = categoria.strip()

    # Obtener estado actual
    actual = query(
        "SELECT visible_en_catalogo FROM categorias WHERE nombre = %s AND tenant_id = %s",
        (categoria, tenant_id)
    )
    if not actual:
        return {"ok": False, "mensaje": f"Categoría '{categoria}' no encontrada"}

    nuevo_valor = not actual[0]["visible_en_catalogo"]
    execute(
        "UPDATE categorias SET visible_en_catalogo = %s WHERE nombre = %s AND tenant_id = %s",
        (nuevo_valor, categoria, tenant_id)
    )

    return {
        "ok": True,
        "categoria": categoria,
        "visible_en_catalogo": nuevo_valor,
        "mensaje": f"Categoría '{categoria}' {'visible' if nuevo_valor else 'oculta'} en el catálogo"
    }


def reordenar_categorias(tenant_id: str, ordenes: list[dict]) -> dict:
    """
    Guarda el orden de categorías tras un drag & drop desde Personalización >
    Catálogo: [{id, orden}] con orden 1..N. Tras la migración 110 el orden se
    guarda entre HERMANAS: todas las filas enviadas deben pertenecer al mismo
    nivel (raíces o hijas de un mismo padre). El frontend envía una lista por
    nivel para poder ordenar secciones y subsecciones por separado.
    """
    if not ordenes:
        return {"ok": True}

    ids = [fila.get("id") for fila in ordenes]
    if any(not i for i in ids) or len(set(ids)) != len(ids):
        return {"ok": False, "mensaje": "Hay categorías repetidas o sin id en el orden"}

    filas = query(
        "SELECT id, parent_id FROM categorias WHERE tenant_id = %s AND id = ANY(%s::uuid[])",
        (tenant_id, ids),
    )
    if len(filas) != len(ids):
        return {"ok": False, "mensaje": "Alguna categoría no pertenece a tu cuenta"}

    padres = {fila.get("parent_id") for fila in filas}
    if len(padres) > 1:
        return {"ok": False, "mensaje": "Solo se pueden reordenar categorías del mismo nivel"}

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for fila in ordenes:
                try:
                    orden = int(fila["orden"])
                except (KeyError, TypeError, ValueError):
                    conn.rollback()
                    return {"ok": False, "mensaje": "Cada categoría necesita un orden numérico"}
                cur.execute(
                    "UPDATE categorias SET orden = %s WHERE id = %s AND tenant_id = %s",
                    (orden, fila["id"], tenant_id)
                )
                if cur.rowcount == 0:
                    conn.rollback()
                    return {"ok": False, "mensaje": "Alguna categoría no pertenece a tu cuenta"}
        conn.commit()
        return {"ok": True}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al reordenar las categorías: {str(e)}"}
    finally:
        release_conn(conn)
