# ==============================================================================
# backend/database/auth_rate_limit.py
# Límite de intentos por IP en los endpoints públicos de acceso de empleados
# (passkey/QR): /auth/empleado/*.
#
# ── Por qué existe ──
# Los endpoints de opciones/verificación de WebAuthn y vinculación por QR son
# públicos (el empleado aún no tiene sesión). La criptografía impide falsificar
# una passkey, pero un bot podría llenar `desafios_empleado` o golpear la BD.
# Se limita por IP con ventana de minuto en Postgres (sobrevive reinicios y
# workers), sin guardar la IP en claro (solo SHA-256).
#
# ── Fail-open ──
# Si el contador falla (BD lenta/ausente) se deja pasar el request: un contador
# roto no debe impedir que el personal entre a trabajar. La limpieza de
# ventanas viejas es oportunista para que la tabla no crezca sin límite.
# ==============================================================================

import hashlib
import math
import os
import random
from datetime import datetime, timedelta, timezone

from psycopg2.extras import RealDictCursor

from database.conexion import get_conn, release_conn
from database.trafico import LimiteTraficoExcedido, minuto_actual_utc

BUCKET_PUBLICO = "auth_publico"


def _limite_por_minuto() -> int:
    try:
        valor = int(os.getenv("AUTH_PUBLICO_POR_MINUTO", "60"))
    except (TypeError, ValueError):
        return 60
    return valor if valor > 0 else 60


def _clave_ip(ip: str) -> str:
    """Hash estable de la IP: la tabla no necesita almacenar direcciones IP."""
    return hashlib.sha256((ip or "").strip().lower().encode("utf-8")).hexdigest()


def _segundos_para_siguiente_minuto(ahora: datetime) -> int:
    return max(1, int(math.ceil(60 - (ahora.second + ahora.microsecond / 1_000_000))))


def registrar_acceso_publico(ip: str) -> None:
    """Consume un intento del minuto para esta IP; lanza 429 si se excede.

    Fail-open ante errores de BD. Sin IP no cuenta (no debería ocurrir en
    producción; en tests con cliente sin host se deja pasar).
    """
    ip_limpia = (ip or "").strip()
    if not ip_limpia:
        return
    limite = _limite_por_minuto()
    clave = _clave_ip(ip_limpia)
    ahora = datetime.now(timezone.utc)
    ventana = minuto_actual_utc(ahora)

    try:
        conn = get_conn()
    except Exception as e:
        print(f"[AUTH_RATE] fail-open sin conexión: {type(e).__name__}: {e}")
        return

    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO auth_rate_minuto (clave, ventana, conteo) "
                "VALUES (%s, %s, 1) "
                "ON CONFLICT (clave, ventana) DO UPDATE "
                "SET conteo = auth_rate_minuto.conteo + 1 "
                "WHERE auth_rate_minuto.conteo + 1 <= %s "
                "RETURNING conteo",
                (clave, ventana, limite),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                reintentar = _segundos_para_siguiente_minuto(ahora)
                raise LimiteTraficoExcedido(
                    BUCKET_PUBLICO,
                    reintentar,
                    f"Demasiados intentos de acceso. Espera {reintentar} s antes de intentar de nuevo.",
                    motivo="minuto",
                    limite_minuto=limite,
                    limite_dia=None,
                )
            # Purga oportunista (~0.2%) de ventanas viejas.
            if random.random() < 0.002:
                try:
                    cur.execute(
                        "DELETE FROM auth_rate_minuto WHERE ventana < %s",
                        (ahora - timedelta(hours=2),),
                    )
                except Exception:
                    pass
        conn.commit()
    except LimiteTraficoExcedido:
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[AUTH_RATE] fail-open bucket {BUCKET_PUBLICO}: {type(e).__name__}: {e}")
    finally:
        release_conn(conn)
