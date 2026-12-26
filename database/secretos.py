# ==============================================================================
# backend/database/secretos.py
# Cifrado simétrico de credenciales de terceros (tokens de terminales).
#
# El token de Mercado Pago da control total sobre la cuenta del negocio: no
# puede quedar en claro en la base ni viajar en respuestas. Usamos Fernet
# (AES-128-CBC + HMAC) con una llave derivada de TERMINALES_CREDENCIALES_KEY.
#
# Si la variable no está configurada se deriva de DATABASE_URL para que la
# instalación existente siga funcionando sin pasos extra; en producción se
# recomienda fijar TERMINALES_CREDENCIALES_KEY (rotarla obliga a reconectar
# las terminales).
# ==============================================================================

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken


class ErrorCredencialCifrada(Exception):
    """La credencial no se pudo descifrar (llave rotada o dato corrupto)."""


def _fernet() -> Fernet:
    material = (
        os.getenv("TERMINALES_CREDENCIALES_KEY")
        or os.getenv("DATABASE_URL")
        or "nezzura-terminales-local"
    )
    # Fernet exige una llave URL-safe base64 de 32 bytes; derivamos 32 bytes
    # estables con SHA-256 para aceptar cualquier secreto de longitud libre.
    derivada = hashlib.sha256(("nezzura-terminales:" + material).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(derivada))


def cifrar(texto: str) -> str:
    return _fernet().encrypt(texto.encode("utf-8")).decode("ascii")


def descifrar(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise ErrorCredencialCifrada(
            "No se pudo leer la credencial guardada. Vuelve a conectar la terminal."
        ) from exc
