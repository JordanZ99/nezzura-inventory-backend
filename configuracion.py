# ==============================================================================
# backend/configuracion.py
# Única fuente de verdad para URLs públicas y orígenes CORS del backend.
#
# Antes FRONTEND_URL se leía por separado en main.py y routers/oauth.py, y CORS
# confiaba en cualquier subdominio *.vercel.app. Aquí se valida de forma estricta
# y se resume todo para que CORS, OAuth y la metadata del MCP no diverjan.
# ==============================================================================

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

FRONTEND_URL_DEFECTO = "https://productos.nezzura.digital"
ORIGEN_CAPACITOR_ANDROID = "https://localhost"
DIAS_SESION_EMPLEADO_DEFECTO = 30
EMPLEADO_SESION_DIAS_MAX = 90
COOKIE_SESION_EMPLEADO = "nezzura_empleado_sesion"

# Orígenes locales que usa el desarrollo web. Nunca se exponen en producción:
# en Render/ENV=production solo entran FRONTEND_URL, Capacitor y extras exactos.
ORIGENES_DESARROLLO = (
    "http://localhost:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
)

_RE_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*$"
)


def _entorno(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def es_produccion(env: Mapping[str, str] | None = None) -> bool:
    """Mismo criterio que database/entorno.py, pero evaluable en tests."""
    e = _entorno(env)
    return bool(e.get("RENDER")) or e.get("ENV") == "production"


def _hostname_valido(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    # Un host formado solo por dígitos y puntos debe ser una IPv4 real; si no,
    # aceptaríamos cosas como 999.999.999.999 como si fueran un dominio.
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return bool(_RE_HOSTNAME.fullmatch(host))


def _normalizar_origen(valor: str, campo: str, *, exigir_https: bool) -> str:
    """Valida un origen http(s) exacto y lo devuelve sin barra final.

    Se rechazan rutas (salvo '/'), query, fragmento, credenciales, comodines y
    caracteres de control: un origen CORS o una URL pública nunca los llevan.
    """
    if not isinstance(valor, str):
        raise RuntimeError(f"{campo}: el origen debe ser texto.")
    v = valor.strip()
    if not v:
        raise RuntimeError(f"{campo}: el origen está vacío.")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in v):
        raise RuntimeError(f"{campo}: contiene espacios o caracteres de control.")
    if "*" in v or "\\" in v:
        raise RuntimeError(f"{campo}: no se permiten comodines ni barras invertidas.")

    try:
        partes = urlsplit(v)
        puerto = partes.port
    except ValueError as exc:
        raise RuntimeError(f"{campo}: origen mal formado ({exc}).") from exc

    if partes.scheme not in ("http", "https"):
        raise RuntimeError(f"{campo}: solo se admite http:// o https://.")
    if exigir_https and partes.scheme != "https":
        raise RuntimeError(f"{campo}: en producción debe usar https://.")
    if not partes.hostname:
        raise RuntimeError(f"{campo}: falta el hostname.")
    if partes.username is not None or partes.password is not None or "@" in partes.netloc:
        raise RuntimeError(f"{campo}: no se permiten usuario ni contraseña.")
    if partes.query or partes.fragment or "?" in v or "#" in v:
        raise RuntimeError(f"{campo}: no se permiten query ni fragmento.")
    if partes.path not in ("", "/"):
        raise RuntimeError(f"{campo}: debe ser un origen sin ruta.")
    if partes.netloc.endswith(":"):
        raise RuntimeError(f"{campo}: puerto vacío.")
    if puerto is not None and puerto <= 0:
        raise RuntimeError(f"{campo}: puerto inválido.")

    host = partes.hostname.lower()
    if not _hostname_valido(host):
        raise RuntimeError(f"{campo}: hostname inválido.")

    # Los puertos por defecto no forman parte del Origin que envía el navegador.
    if (partes.scheme == "http" and puerto == 80) or (partes.scheme == "https" and puerto == 443):
        puerto = None
    host_salida = f"[{host}]" if ":" in host else host
    puerto_salida = f":{puerto}" if puerto is not None else ""
    return f"{partes.scheme}://{host_salida}{puerto_salida}"


def frontend_url(env: Mapping[str, str] | None = None) -> str:
    """URL pública del frontend; en producción exige https y falla si es inválida."""
    e = _entorno(env)
    bruto = (e.get("FRONTEND_URL") or "").strip() or FRONTEND_URL_DEFECTO
    return _normalizar_origen(bruto, "FRONTEND_URL", exigir_https=es_produccion(e))


def origenes_cors(env: Mapping[str, str] | None = None) -> list[str]:
    """Lista explícita y deduplicada de orígenes permitidos por CORS.

    Sin regex abiertos: cualquier preview de Vercel debe listarse exacto en
    CORS_EXTRA_ORIGINS. https://localhost se conserva por Capacitor Android.
    """
    e = _entorno(env)
    produccion = es_produccion(e)
    origenes = [
        frontend_url(e),
        _normalizar_origen(
            ORIGEN_CAPACITOR_ANDROID,
            "origen de Capacitor",
            exigir_https=produccion,
        ),
    ]
    if not produccion:
        for origen in ORIGENES_DESARROLLO:
            origenes.append(_normalizar_origen(origen, "origen de desarrollo", exigir_https=False))

    extras = e.get("CORS_EXTRA_ORIGINS") or ""
    for item in extras.split(","):
        valor = item.strip()
        if not valor:
            continue
        origenes.append(
            _normalizar_origen(valor, "CORS_EXTRA_ORIGINS", exigir_https=produccion)
        )

    vistos: set[str] = set()
    resultado: list[str] = []
    for origen in origenes:
        if origen not in vistos:
            vistos.add(origen)
            resultado.append(origen)
    return resultado


def backend_public_url(
    proto: str | None = None,
    host: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """URL pública del backend para metadata OAuth y WWW-Authenticate.

    En producción no se deriva del Host del request (evita envenenar metadata
    con cabeceras del cliente): debe existir una de las variables configuradas.
    """
    e = _entorno(env)
    produccion = es_produccion(e)
    for campo in ("BACKEND_PUBLIC_URL", "PUBLIC_BACKEND_URL", "RENDER_EXTERNAL_URL"):
        valor = (e.get(campo) or "").strip()
        if valor:
            return _normalizar_origen(valor, campo, exigir_https=produccion)

    if produccion:
        raise RuntimeError(
            "Falta la URL pública del backend en producción: define "
            "BACKEND_PUBLIC_URL (o PUBLIC_BACKEND_URL / RENDER_EXTERNAL_URL)."
        )

    proto_limpio = (proto or "").strip().lower()
    host_limpio = (host or "").strip()
    if not proto_limpio or not host_limpio:
        raise RuntimeError(
            "No se pudo resolver la URL pública del backend en desarrollo: "
            "faltan proto/host del request."
        )
    return _normalizar_origen(
        f"{proto_limpio}://{host_limpio}",
        "URL pública del backend (request)",
        exigir_https=False,
    )


def validar_configuracion_inicial(env: Mapping[str, str] | None = None) -> None:
    """Fail-fast al importar main.py si la configuración de URLs no es válida."""
    e = _entorno(env)
    origenes_cors(e)
    if es_produccion(e):
        backend_public_url(env=e)
    # Valida también RP ID/origen de WebAuthn para no arrancar con passkeys rotas.
    webauthn_rp_id(e)


# ── WebAuthn / sesión de empleados ───────────────────────────────────────────

def webauthn_origin(env: Mapping[str, str] | None = None) -> str:
    """Origen exacto donde corre la app web que invoca WebAuthn (el gestor)."""
    return frontend_url(env)


def webauthn_rp_id(env: Mapping[str, str] | None = None) -> str:
    """Relying Party ID de WebAuthn.

    Por defecto es el host del frontend (productos.nezzura.digital), la opción
    más restrictiva. WEBAUTHN_RP_ID permite usar el dominio padre
    (nezzura.digital) si en el futuro el gestor se mueve de subdominio; debe
    ser igual o dominio padre del host del frontend.
    """
    e = _entorno(env)
    host = (urlsplit(frontend_url(e)).hostname or "").lower()
    rp = (e.get("WEBAUTHN_RP_ID") or host).strip().lower().rstrip(".")
    if not rp or not _hostname_valido(rp):
        raise RuntimeError("WEBAUTHN_RP_ID: hostname inválido.")
    if host != rp and not host.endswith("." + rp):
        raise RuntimeError(
            "WEBAUTHN_RP_ID debe ser el host del frontend o un dominio padre "
            f"({host} no pertenece a {rp})."
        )
    return rp


def webauthn_rp_name(env: Mapping[str, str] | None = None) -> str:
    e = _entorno(env)
    return (e.get("WEBAUTHN_RP_NAME") or "Nezzura Digital").strip()[:64] or "Nezzura Digital"


def empleado_sesion_dias(env: Mapping[str, str] | None = None) -> int:
    """Duración deslizante de la sesión de empleado (1–90 días, default 30)."""
    e = _entorno(env)
    crudo = (e.get("EMPLEADO_SESION_DIAS") or "").strip()
    if not crudo:
        return DIAS_SESION_EMPLEADO_DEFECTO
    try:
        dias = int(crudo)
    except ValueError as exc:
        raise RuntimeError("EMPLEADO_SESION_DIAS debe ser un número entero.") from exc
    if not (1 <= dias <= EMPLEADO_SESION_DIAS_MAX):
        raise RuntimeError(
            f"EMPLEADO_SESION_DIAS debe estar entre 1 y {EMPLEADO_SESION_DIAS_MAX} días."
        )
    return dias


def cookie_secure(env: Mapping[str, str] | None = None) -> bool:
    """Secure por defecto en producción; en local se permite http para probar."""
    e = _entorno(env)
    return es_produccion(e) or (e.get("COOKIE_SECURE") or "").strip() == "1"


# ── Validación de redirect_uri OAuth ─────────────────────────────────────────

def _host_redirect_valido(host: str) -> bool:
    return bool(host) and _hostname_valido(host)


def redirect_uri_valida(uri: str) -> bool:
    """Valida una redirect_uri OAuth 2.1 sin normalizarla.

    - HTTPS: hostname válido, sin usuario/contraseña, comodines ni fragmento.
    - HTTP: solo loopback real (localhost, 127.0.0.1 o ::1), puerto opcional.
    - Rechaza controles, puertos inválidos y URIs que urlsplit no puede leer.
    """
    if not isinstance(uri, str) or not uri:
        return False
    if uri != uri.strip():
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in uri):
        return False
    if "*" in uri or "\\" in uri:
        return False
    try:
        partes = urlsplit(uri)
        puerto = partes.port  # fuerza ValueError en puertos no numéricos/fuera de rango
    except ValueError:
        return False

    if partes.scheme not in ("http", "https"):
        return False
    if not partes.hostname:
        return False
    if partes.username is not None or partes.password is not None or "@" in partes.netloc:
        return False
    if partes.fragment or "#" in uri:
        return False
    if partes.netloc.endswith(":"):
        return False
    if puerto is not None and puerto <= 0:
        return False

    host = partes.hostname.lower()
    if not _host_redirect_valido(host):
        return False
    if partes.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
        return False
    return True


def redirect_uri_registrada_permitida(registradas: list, solicitada: str) -> bool:
    """Exige coincidencia exacta y revalida también la URI guardada.

    Revalidar las registradas cierra el hueco de filas antiguas creadas con la
    validación por prefijo (p. ej. http://localhost.evil.com).
    """
    if not redirect_uri_valida(solicitada):
        return False
    return any(
        isinstance(uri, str) and redirect_uri_valida(uri) and uri == solicitada
        for uri in registradas
    )
