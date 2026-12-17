# ==============================================================================
# backend/database/trafico.py
# Límites de tráfico UNIFORMES por negocio (migración 093): API autenticada,
# conector MCP y catálogo público comparten la misma política para todos los
# planes. Los contadores viven en Postgres (trafico_minuto / trafico_dia) para
# sobrevivir reinicios y múltiples workers.
#
# ── Por qué buckets separados ──
# El catálogo público lo visitan clientes y bots anónimos; si compartiera cupo
# con el POS (API autenticada) o con el agente (MCP), un pico de visitantes
# dejaría al negocio sin poder cobrar. Cada bucket tiene su propio límite de
# minuto y de día.
#
# ── Por qué fail-open ──
# Si el contador falla (BD lenta, tabla ausente, conexión agotada) se deja
# pasar la solicitud y se registra el error: un contador roto no debe tumbar
# la caja del negocio. El límite diario por clave del MCP sigue viviendo en
# mcp_api_keys y no depende de estas tablas.
#
# ── Ventanas ──
# Minuto y día se calculan en UTC (independiente de la zona del negocio): es
# solo un tope técnico de tráfico, no un corte contable.
# ==============================================================================

import math
import os
import random
from datetime import datetime, timedelta, timezone

from psycopg2.extras import RealDictCursor

from database.conexion import get_conn, query, release_conn

# Buckets reconocidos y etiquetas legibles para la UI.
BUCKETS = ("api", "mcp", "catalogo")
BUCKET_LABELS = {
    "api": "Gestor (API autenticada)",
    "mcp": "Conector IA (MCP)",
    "catalogo": "Catálogo público",
}


def _entero_env(nombre: str, default: int) -> int:
    """Lee un límite positivo de entorno; ignora valores inválidos o <= 0."""
    try:
        valor = int(os.getenv(nombre, str(default)))
    except (TypeError, ValueError):
        return default
    return valor if valor > 0 else default


# Defaults uniformes (todos los planes). Se pueden ajustar por despliegue con
# variables de entorno sin tocar código ni migrar datos.
LIMITE_API_MINUTO = _entero_env("TRAFICO_API_POR_MINUTO", 300)
LIMITE_API_DIA = _entero_env("TRAFICO_API_POR_DIA", 30000)
LIMITE_MCP_MINUTO = _entero_env("TRAFICO_MCP_POR_MINUTO", 120)
LIMITE_MCP_DIA = _entero_env("TRAFICO_MCP_POR_DIA", 10000)
LIMITE_CATALOGO_MINUTO = _entero_env("TRAFICO_CATALOGO_POR_MINUTO", 180)
LIMITE_CATALOGO_DIA = _entero_env("TRAFICO_CATALOGO_POR_DIA", 20000)
# Ráfaga POR CLAVE del MCP (además del bucket agregado del tenant y de la
# cuota diaria por clave). Se puede sobreescribir por clave con
# mcp_api_keys.limite_llamadas_minuto.
LIMITE_MCP_CLAVE_MINUTO = _entero_env("TRAFICO_MCP_CLAVE_POR_MINUTO", 60)


def limites_trafico() -> dict:
    """Límites vigentes por bucket (se releen del entorno en cada consulta
    para permitir ajustes en caliente en pruebas/operación)."""
    return {
        "api": {"minuto": _entero_env("TRAFICO_API_POR_MINUTO", LIMITE_API_MINUTO),
                "dia": _entero_env("TRAFICO_API_POR_DIA", LIMITE_API_DIA)},
        "mcp": {"minuto": _entero_env("TRAFICO_MCP_POR_MINUTO", LIMITE_MCP_MINUTO),
                "dia": _entero_env("TRAFICO_MCP_POR_DIA", LIMITE_MCP_DIA)},
        "catalogo": {"minuto": _entero_env("TRAFICO_CATALOGO_POR_MINUTO", LIMITE_CATALOGO_MINUTO),
                     "dia": _entero_env("TRAFICO_CATALOGO_POR_DIA", LIMITE_CATALOGO_DIA)},
    }


def minuto_actual_utc(ahora: datetime | None = None) -> datetime:
    """Inicio del minuto UTC actual (misma ventana que trafico_minuto)."""
    ahora = ahora or datetime.now(timezone.utc)
    return ahora.replace(second=0, microsecond=0)


class LimiteTraficoExcedido(Exception):
    """429 de dominio: el bucket del tenant agotó su cupo de minuto o de día.
    La levantan database/trafico.py y los validadores MCP; main.py (y el
    middleware ASGI del MCP) la traducen a JSON con Retry-After."""

    def __init__(self, bucket: str, reintentar_en: int, mensaje: str,
                 motivo: str = "minuto", limite_minuto: int | None = None,
                 limite_dia: int | None = None):
        super().__init__(mensaje)
        self.bucket = bucket
        self.reintentar_en = max(1, int(reintentar_en))
        self.mensaje = mensaje
        self.motivo = motivo
        self.limite_minuto = limite_minuto
        self.limite_dia = limite_dia

    def cuerpo(self) -> dict:
        """Cuerpo JSON uniforme para el 429 (mismo formato en API y MCP)."""
        return {
            "codigo": "LIMITE_TRAFICO",
            "detail": self.mensaje,
            "mensaje": self.mensaje,
            "bucket": self.bucket,
            "motivo": self.motivo,
            "reintentar_en": self.reintentar_en,
            "limite_minuto": self.limite_minuto,
            "limite_dia": self.limite_dia,
        }

    def cabeceras(self) -> dict:
        return {"Retry-After": str(self.reintentar_en)}


def _segundos_hasta_proximo_minuto(ahora: datetime) -> int:
    return int(math.ceil(60 - (ahora.second + ahora.microsecond / 1_000_000)))


def _segundos_hasta_manana(ahora: datetime) -> int:
    siguiente = (ahora + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(math.ceil((siguiente - ahora).total_seconds()))


def _mensaje_excedido(bucket: str, motivo: str, reintentar_en: int) -> str:
    etiqueta = BUCKET_LABELS.get(bucket, "El servicio")
    if motivo == "dia":
        return f"{etiqueta} alcanzó su límite diario de tráfico. Reintenta en {reintentar_en} s."
    return f"{etiqueta} alcanzó su límite por minuto. Reintenta en {reintentar_en} s."


def _quizas_limpiar(cur, ahora: datetime) -> None:
    """Purga oportunista (~0.2% de los requests) de ventanas viejas: evita que
    las tablas crezcan sin límite sin pagar un DELETE en cada solicitud."""
    if random.random() >= 0.002:
        return
    try:
        cur.execute(
            "DELETE FROM trafico_minuto WHERE ventana < %s",
            (ahora - timedelta(hours=2),),
        )
        cur.execute(
            "DELETE FROM trafico_dia WHERE dia < %s",
            ((ahora - timedelta(days=14)).date(),),
        )
    except Exception:
        # La limpieza es best-effort: no debe afectar la solicitud en curso.
        pass


_MINUTO_SQL = (
    "INSERT INTO trafico_minuto (tenant_id, bucket, ventana, conteo) "
    "VALUES (%s, %s, %s, %s) "
    "ON CONFLICT (tenant_id, bucket, ventana) "
    "DO UPDATE SET conteo = trafico_minuto.conteo + EXCLUDED.conteo "
    "WHERE trafico_minuto.conteo + EXCLUDED.conteo <= %s "
    "RETURNING conteo"
)

_DIA_SQL = (
    "INSERT INTO trafico_dia (tenant_id, bucket, dia, conteo) "
    "VALUES (%s, %s, %s, %s) "
    "ON CONFLICT (tenant_id, bucket, dia) "
    "DO UPDATE SET conteo = trafico_dia.conteo + EXCLUDED.conteo "
    "WHERE trafico_dia.conteo + EXCLUDED.conteo <= %s "
    "RETURNING conteo"
)


def registrar_trafico(tenant_id: str, bucket: str, costo: int = 1) -> dict:
    """
    Reserva `costo` unidades del bucket para el tenant en la ventana actual.

    - Si hay cupo en minuto y día: devuelve {"permitido": True, "minuto": n, "dia": n}.
    - Si el minuto o el día están llenos: lanza LimiteTraficoExcedido y revierte
      ambos incrementos (el request rechazado no consume cupo).
    - Si la BD falla: fail-open → devuelve {"permitido": True, "fail_open": True}
      y deja la traza en consola; nunca tumba la operación del negocio.
    """
    if not tenant_id or bucket not in BUCKETS:
        return {"permitido": True, "minuto": 0, "dia": 0}
    costo = max(1, int(costo or 1))
    limites = limites_trafico()[bucket]
    limite_min = int(limites["minuto"])
    limite_dia = int(limites["dia"])
    ahora = datetime.now(timezone.utc)
    minuto = minuto_actual_utc(ahora)
    dia = ahora.date()

    try:
        conn = get_conn()
    except Exception as e:
        print(f"[TRAFICO] fail-open: sin conexión para bucket {bucket}: {type(e).__name__}: {e}")
        return {"permitido": True, "fail_open": True}

    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_MINUTO_SQL, (tenant_id, bucket, minuto, costo, limite_min))
            fila_min = cur.fetchone()
            if not fila_min:
                cur.execute(
                    "SELECT conteo FROM trafico_minuto "
                    "WHERE tenant_id = %s AND bucket = %s AND ventana = %s",
                    (tenant_id, bucket, minuto),
                )
                actual = cur.fetchone()
                conn.rollback()
                reintentar = _segundos_hasta_proximo_minuto(ahora)
                raise LimiteTraficoExcedido(
                    bucket,
                    reintentar,
                    _mensaje_excedido(bucket, "minuto", reintentar),
                    motivo="minuto",
                    limite_minuto=limite_min,
                    limite_dia=limite_dia,
                )

            cur.execute(_DIA_SQL, (tenant_id, bucket, dia, costo, limite_dia))
            fila_dia = cur.fetchone()
            if not fila_dia:
                # El rollback también deshace el incremento del minuto: un
                # request rechazado por cupo diario no debe gastar la ráfaga.
                conn.rollback()
                reintentar = _segundos_hasta_manana(ahora)
                raise LimiteTraficoExcedido(
                    bucket,
                    reintentar,
                    _mensaje_excedido(bucket, "dia", reintentar),
                    motivo="dia",
                    limite_minuto=limite_min,
                    limite_dia=limite_dia,
                )

            _quizas_limpiar(cur, ahora)
        conn.commit()
        return {
            "permitido": True,
            "minuto": int(fila_min["conteo"]),
            "dia": int(fila_dia["conteo"]),
            "minuto_limite": limite_min,
            "dia_limite": limite_dia,
        }
    except LimiteTraficoExcedido:
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[TRAFICO] fail-open bucket {bucket}: {type(e).__name__}: {e}")
        return {"permitido": True, "fail_open": True}
    finally:
        release_conn(conn)


def _bloque(bucket: str, minuto_actual: int, dia_actual: int, limites: dict) -> dict:
    limite_min = int(limites["minuto"])
    limite_dia = int(limites["dia"])
    pct_min = round((minuto_actual / limite_min) * 100, 1) if limite_min else 0.0
    pct_dia = round((dia_actual / limite_dia) * 100, 1) if limite_dia else 0.0
    return {
        "nombre": BUCKET_LABELS.get(bucket, bucket),
        "minuto_actual": minuto_actual,
        "minuto_limite": limite_min,
        "minuto_restante": max(0, limite_min - minuto_actual),
        "minuto_porcentaje": pct_min,
        "minuto_excedido": minuto_actual >= limite_min,
        "dia_actual": dia_actual,
        "dia_limite": limite_dia,
        "dia_restante": max(0, limite_dia - dia_actual),
        "dia_porcentaje": pct_dia,
        "dia_excedido": dia_actual >= limite_dia,
    }


def obtener_uso_trafico(tenant_id: str) -> dict:
    """
    Foto del tráfico del tenant en la ventana actual para el medidor del
    gestor (GET /trafico/uso): por bucket (api/mcp/catalogo) y totales.
    Si la lectura falla devuelve ceros con disponible=False: la UI oculta el
    medidor en vez de mostrar datos falsos o romper Ajustes.
    """
    ahora = datetime.now(timezone.utc)
    minuto = minuto_actual_utc(ahora)
    dia = ahora.date()
    limites = limites_trafico()
    usos_min: dict[str, int] = {}
    usos_dia: dict[str, int] = {}
    disponible = True
    try:
        for fila in query(
            "SELECT bucket, conteo FROM trafico_minuto "
            "WHERE tenant_id = %s AND ventana = %s",
            (tenant_id, minuto),
        ):
            usos_min[str(fila["bucket"])] = int(fila["conteo"] or 0)
        for fila in query(
            "SELECT bucket, conteo FROM trafico_dia "
            "WHERE tenant_id = %s AND dia = %s",
            (tenant_id, dia),
        ):
            usos_dia[str(fila["bucket"])] = int(fila["conteo"] or 0)
    except Exception as e:
        disponible = False
        print(f"[TRAFICO] no se pudo leer el uso: {type(e).__name__}: {e}")

    buckets = {
        nombre: _bloque(
            nombre, usos_min.get(nombre, 0), usos_dia.get(nombre, 0), limites[nombre]
        )
        for nombre in BUCKETS
    }
    total_min = sum(b["minuto_actual"] for b in buckets.values())
    total_min_lim = sum(b["minuto_limite"] for b in buckets.values())
    total_dia = sum(b["dia_actual"] for b in buckets.values())
    total_dia_lim = sum(b["dia_limite"] for b in buckets.values())
    return {
        "disponible": disponible,
        "generado_en": ahora.isoformat(),
        "ventana_minuto": minuto.isoformat(),
        "dia": dia.isoformat(),
        "unidad": "solicitudes",
        "buckets": buckets,
        "totales": {
            "minuto_actual": total_min,
            "minuto_limite": total_min_lim,
            "minuto_restante": max(0, total_min_lim - total_min),
            "minuto_porcentaje": round((total_min / total_min_lim) * 100, 1) if total_min_lim else 0.0,
            "minuto_excedido": any(b["minuto_excedido"] for b in buckets.values()),
            "dia_actual": total_dia,
            "dia_limite": total_dia_lim,
            "dia_restante": max(0, total_dia_lim - total_dia),
            "dia_porcentaje": round((total_dia / total_dia_lim) * 100, 1) if total_dia_lim else 0.0,
            "dia_excedido": any(b["dia_excedido"] for b in buckets.values()),
        },
    }
