# ==============================================================================
# backend/routers/subidas.py
# Lectura de archivos multipart con tope de tamaño.
#
# ¿Por qué existe? `await foto.read()` copia el archivo COMPLETO a memoria y
# solo DESPUÉS database/imagenes.py aplica su límite de 1 MB. Un POST de
# cientos de MB podía tumbar el proceso (OOM) sin llegar nunca al 413.
# Starlette ya escribe la parte a un SpooledTemporaryFile (disco tras 1 MB),
# pero leerlo entero sigue costando RAM: aquí se corta en max_bytes + 1 y, si
# el parser ya conoce un tamaño mayor (`UploadFile.size`), ni se lee.
#
# Es un helper de TRANSPORTE (HTTP), no un router: no se registra en main.py.
# ==============================================================================

from fastapi import HTTPException, UploadFile

# Mismo límite que database/imagenes.MAX_TAMANO_KB y
# database/catalogo_publicado.MAX_FOTO_KB (1 MB): el frontend comprime a ~80 KB.
MAX_FOTO_BYTES = 1024 * 1024


def _error_tamano(max_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=(
            f"La imagen es demasiado grande. El máximo permitido es "
            f"{max_bytes // 1024} KB. El frontend comprime automáticamente "
            "las imágenes antes de subirlas."
        ),
    )


async def leer_foto_limitada(
    foto: UploadFile, max_bytes: int = MAX_FOTO_BYTES
) -> bytes:
    """Devuelve los bytes de `foto` o lanza 413 si supera `max_bytes`.

    Nunca bufferiza más de `max_bytes + 1`: el resto queda en el archivo
    temporal de Starlette y se descarta al cerrar el request.
    """
    tamano = getattr(foto, "size", None)
    if tamano is not None and tamano > max_bytes:
        raise _error_tamano(max_bytes)
    contenido = await foto.read(max_bytes + 1)
    if len(contenido) > max_bytes:
        raise _error_tamano(max_bytes)
    return contenido
