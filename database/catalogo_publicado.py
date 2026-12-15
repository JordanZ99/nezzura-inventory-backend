# ==============================================================================
# backend/database/catalogo_publicado.py
# Snapshot del catálogo publicado desde el modo offline (migración 069).
#
# El catálogo público puede vivir aquí, en filas subidas por DELTA desde el
# dispositivo (solo filas que cambiaron; borrados llegan con data=None). La
# lectura la hace database/catalogo.py (obtener_catalogo_publico) al detectar
# snapshot.
#
# El tenant_id SIEMPRE sale del JWT de Supabase (guard en el router) —
# nunca del body.
# ==============================================================================

import json
import uuid

import cloudinary

from database.conexion import execute, query
from database.catalogo import _asegurar_config
from database.catalogo_esquema import (
    ErrorFila,
    MAX_BYTES_DELTA,
    MAX_BYTES_FILA,
    MAX_FILAS_DELTA,
    MAX_FILAS_TENANT,
    MAX_LARGO_CLAVE,
    MAX_LARGO_HASH,
    normalizar_fila_publicada,
    validar_fila_delta,
)


class ErrorFotoCatalogo(Exception):
    """Error de una subida de foto del catálogo: status HTTP + código para el cliente."""

    def __init__(self, status: int, mensaje: str, codigo: str = "FOTO_INVALIDA"):
        self.status = status
        self.mensaje = mensaje
        self.codigo = codigo
        super().__init__(mensaje)


# Tamaño máximo de foto para el catálogo (mismo límite de seguridad que
# subir_foto: el frontend local comprime a ~80 KB antes de subir).
MAX_FOTO_KB = 1024


def _bytes_json(valor) -> int:
    """Tamaño real de la fila al serializarla (es lo que pesa en la DB)."""
    return len(json.dumps(valor, ensure_ascii=False).encode("utf-8"))


def _error(status: int, mensaje: str) -> dict:
    return {"ok": False, "status": status, "mensaje": mensaje}


def aplicar_delta(tenant_id: str, filas: list) -> dict:
    """
    Aplica el delta de publicación del dispositivo: upsert de filas nuevas/
    modificadas y DELETE de las que llegan con data=None (producto borrado
    u oculto del catálogo localmente).

    Cada fila: {"clave": str, "hash": str, "data": dict|None, "orden": int}.

    El delta se VALIDA ENTERO antes de escribir (catalogo_esquema): un campo
    conocido inválido devuelve 422 y no deja el catálogo a medias; las claves
    desconocidas se omiten (se registran en el log) para no bloquear el publish
    cuando el frontend añade un campo nuevo.

    En el primer publish asegura catalogo_config y deja activo=TRUE: sin eso
    GET /p/{slug} respondería 404 aunque el snapshot exista (la respuesta
    pública exige activo=true).
    """
    if not isinstance(filas, list):
        return _error(422, "Se esperaba una lista de filas.")
    if len(filas) > MAX_FILAS_DELTA:
        return _error(
            413,
            f"El publish trae {len(filas)} filas y el máximo por envío es "
            f"{MAX_FILAS_DELTA}. Publica por partes.",
        )

    # ── Fase 1: validar y normalizar sin tocar la DB ──
    cambios: list[tuple[str, str, dict, int]] = []
    borrados: list[str] = []
    total_bytes = 0
    omitidas = 0

    for indice, fila in enumerate(filas, start=1):
        if not isinstance(fila, dict):
            return _error(422, f"La fila {indice} no es un objeto.")

        clave = fila.get("clave")
        if not isinstance(clave, str) or not clave.strip():
            return _error(422, f"La fila {indice} no trae clave.")
        clave = clave.strip()
        if len(clave) > MAX_LARGO_CLAVE:
            return _error(
                422,
                f"La clave '{clave[:40]}…' supera {MAX_LARGO_CLAVE} caracteres.",
            )
        if any(ord(c) < 32 for c in clave):
            return _error(422, f"La clave de la fila {indice} tiene caracteres inválidos.")

        hash_nuevo = fila.get("hash")
        if hash_nuevo is None:
            hash_nuevo = ""
        if not isinstance(hash_nuevo, str) or len(hash_nuevo) > MAX_LARGO_HASH:
            return _error(422, f"Hash inválido en '{clave}'.")

        data = fila.get("data")
        if data is None:
            borrados.append(clave)
            continue

        if not isinstance(data, dict):
            return _error(422, f"Data inválida en '{clave}'.")

        try:
            limpio, descartes = validar_fila_delta(clave, data)
        except ErrorFila as e:
            return _error(422, f"'{clave}': {e}")

        bytes_fila = _bytes_json(limpio)
        if bytes_fila > MAX_BYTES_FILA:
            return _error(
                413,
                f"'{clave}' pesa {bytes_fila // 1024} KB y el máximo por fila es "
                f"{MAX_BYTES_FILA // 1024} KB. Revisa descripciones y fotos sin subir.",
            )
        total_bytes += bytes_fila

        if descartes:
            omitidas += len(descartes)
            # Traza para diagnosticar drift con el publicador local. Es un
            # publish puntual, no un request caliente: no hace ruido.
            detalle = ", ".join(sorted(descartes)[:12])
            print(f"Catálogo publicado ({tenant_id}) '{clave}': omitido {detalle}")

        try:
            orden = int(fila.get("orden") or 0)
        except (TypeError, ValueError):
            orden = 0
        orden = max(-100_000, min(100_000, orden))
        cambios.append((clave, hash_nuevo, limpio, orden))

    if total_bytes > MAX_BYTES_DELTA:
        return _error(
            413,
            f"El publish pesa {total_bytes // (1024 * 1024)} MB y el máximo es "
            f"{MAX_BYTES_DELTA // (1024 * 1024)} MB. Publica por partes.",
        )

    # Tope de filas del catálogo: solo se consulta si hay altas, para no pagar
    # un COUNT en cada publish incremental.
    if cambios:
        total_actual = query(
            "SELECT COUNT(*) AS n FROM catalogo_publicado WHERE tenant_id = %s",
            (tenant_id,),
        )
        existentes = int((total_actual[0].get("n") if total_actual else 0) or 0)
        if existentes + len(cambios) > MAX_FILAS_TENANT:
            actuales = {
                f["clave"]
                for f in query(
                    "SELECT clave FROM catalogo_publicado WHERE tenant_id = %s",
                    (tenant_id,),
                )
            }
            altas = [clave for clave, *_ in cambios if clave not in actuales]
            if existentes + len(altas) > MAX_FILAS_TENANT:
                return _error(
                    413,
                    f"El catálogo supera el máximo de {MAX_FILAS_TENANT} productos.",
                )

    # ── Fase 2: escribir el delta ya validado ──
    aplicadas = 0
    eliminadas = 0
    for clave in borrados:
        execute(
            "DELETE FROM catalogo_publicado WHERE tenant_id = %s AND clave = %s",
            (tenant_id, clave),
        )
        eliminadas += 1

    for clave, hash_nuevo, limpio, orden in cambios:
        execute(
            """
            INSERT INTO catalogo_publicado (tenant_id, clave, hash, data, orden)
            VALUES (%s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (tenant_id, clave) DO UPDATE
               SET hash = EXCLUDED.hash,
                   data = EXCLUDED.data,
                   orden = EXCLUDED.orden,
                   publicado_en = now()
            """,
            (tenant_id, clave, hash_nuevo, json.dumps(limpio), orden),
        )
        aplicadas += 1

    # El publish explícito habilita el catálogo público del tenant (si el
    # dueño lo quiere ocultar, lo hace desde el gestor; no con un delta).
    _asegurar_config(tenant_id)
    execute(
        "UPDATE catalogo_config SET activo = TRUE WHERE tenant_id = %s AND activo IS NOT TRUE",
        (tenant_id,),
    )

    slug = None
    filas_cfg = query("SELECT slug FROM catalogo_config WHERE tenant_id = %s", (tenant_id,))
    if filas_cfg:
        slug = filas_cfg[0].get("slug")

    return {
        "ok": True,
        "aplicadas": aplicadas,
        "eliminadas": eliminadas,
        "omitidas": omitidas,
        "slug": slug,
    }


def obtener_snapshot_publico(tenant_id: str) -> list:
    """Filas del snapshot del tenant (o [] si nunca publicó): la consume
    obtener_catalogo_publico para servir el catálogo dibujando desde datos.

    Se normalizan al leer (tolerante): una fila vieja con campos inválidos o
    desconocidos sigue sirviendo lo que sí es válido, en vez de romper la
    página pública entera.
    """
    filas = query(
        "SELECT clave, hash, data, orden, publicado_en "
        "FROM catalogo_publicado WHERE tenant_id = %s ORDER BY orden ASC, clave ASC "
        "LIMIT %s",
        (tenant_id, MAX_FILAS_TENANT),
    )
    snapshot = []
    for fila in filas:
        data = normalizar_fila_publicada(fila["clave"], fila.get("data"))
        if data is None:
            continue
        snapshot.append({**fila, "data": data})
    return snapshot



def subir_foto_catalogo(tenant_id: str, contents: bytes, nombre: str = "") -> dict:
    """
    Sube una foto del catálogo local (dataURL decodificado en el cliente) a
    Cloudinary y devuelve la URL segura. En la fila publicada viaja SOLO la
    URL: el catálogo queda ligero para quien lo mira (CDN) y la DB local
    nunca sube dataURLs de MBs.

    Carpeta dedicada por tenant: catalogo_publicado/{tenant_id} — el audit de
    imágenes y un futuro borrado por tenant son triviales.
    """
    if not contents or len(contents) == 0:
        raise ErrorFotoCatalogo(400, "La imagen recibida está vacía (0 bytes).", "FOTO_INVALIDA")

    if len(contents) / 1024 > MAX_FOTO_KB:
        raise ErrorFotoCatalogo(
            413,
            f"La imagen es demasiado grande ({len(contents) / 1024:.0f} KB). "
            f"El máximo permitido es {MAX_FOTO_KB} KB.",
            "FOTO_GRANDE",
        )

    from database.imagenes import _es_imagen_valida
    from database.almacenamiento import reservar, liberar_reserva, confirmar

    if not _es_imagen_valida(contents):
        raise ErrorFotoCatalogo(
            400,
            "El archivo no es una imagen válida (solo JPG, PNG, GIF, WebP, BMP, AVIF o HEIC).",
            "FOTO_INVALIDA",
        )

    # Cuota de almacenamiento (migración 071): el Modo Local es un MODO dentro
    # de básico/plus, y las fotos que publica pesan igual en el plan. Sin
    # crédito de reemplazo: el cliente reutiliza la URL cuando el hash no
    # cambió, así que cada subida aquí es peso nuevo.
    reserva = reservar(tenant_id, len(contents))
    if not reserva.get("ok"):
        raise ErrorFotoCatalogo(
            reserva.get("status", 422),
            reserva.get("mensaje", "Tu espacio está lleno. Libera espacio o mejora a Plus."),
            "CUOTA_LLENA",
        )

    # public_id legible a partir del nombre (producto/variación), saneado.
    base = "".join(c for c in (nombre or "foto") if c.isalnum() or c in " -_").strip()
    base = (base[:60] or "foto").replace(" ", "_")

    try:
        resultado = cloudinary.uploader.upload(
            contents,
            folder=f"catalogo_publicado/{tenant_id}",
            public_id=f"{base}_{uuid.uuid4().hex[:8]}",
            quality="auto:best",
            fetch_format="auto",
        )
    except Exception as e:
        liberar_reserva(tenant_id, len(contents))
        raise ErrorFotoCatalogo(500, f"Error subiendo a Cloudinary: {str(e)}", "FOTO_CLOUDINARY")

    confirmar(
        tenant_id,
        resultado.get("secure_url"),
        len(contents),
        resultado.get("bytes"),
        "Catálogo publicado (Modo Local)",
    )

    return {"ok": True, "ruta": resultado.get("secure_url")}
