# ==============================================================================
# backend/database/auth_empleado.py
# Acceso de empleados con passkeys (WebAuthn), vinculación por QR y sesión
# opaca de 30 días deslizantes (migración 107).
#
# Flujo:
#   1. El dueño/gerente genera una invitación de un solo uso (QR) para un
#      empleado activo. El backend guarda solo el SHA-256 del token.
#   2. El empleado abre el enlace, el navegador crea una passkey y el backend
#      verifica la atestación (py_webauthn); guarda clave pública y crea sesión.
#   3. El login diario es una aserción WebAuthn descubrible: el backend busca
#      la credencial por `credential_id`, verifica la firma y emite una sesión.
#   4. La sesión viaja en cookie HttpOnly emitida por el router; aquí solo se
#      devuelve el token en claro una vez y se guarda su SHA-256.
#
# Por qué retos en BD: el backend puede correr con varios workers; un reto en
# memoria no se podría verificar en otro worker. Los retos caducan a los 5 min
# y son de un solo uso.
# ==============================================================================

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timezone

import psycopg2.extras
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

import configuracion
from database.conexion import get_conn, query, release_conn, execute
from database import roles as roles_db

INVITACION_MINUTOS = 10
DESAFIO_MINUTOS = 5


class ErrorPasskey(Exception):
    """Error de flujo WebAuthn con status HTTP y mensaje para el usuario."""

    def __init__(self, mensaje: str, status: int = 400, codigo: str = "PASSKEY_ERROR"):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status
        self.codigo = codigo


def _hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _es_uuid(valor: str | None) -> bool:
    if not valor:
        return False
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _permisos_del_rol(fila: dict) -> dict:
    """Permisos efectivos: dueño = todo; resto = rol normalizado a bool."""
    if bool(fila.get("es_propietario")):
        return {clave: True for clave in roles_db.PERMISOS}
    permisos, _ = roles_db.normalizar_permisos(fila.get("permisos") or {})
    return permisos or {clave: False for clave in roles_db.PERMISOS}


def _interfaz_del_rol(fila: dict) -> list[str]:
    interfaz, _ = roles_db.normalizar_interfaz(fila.get("interfaz") or [])
    return interfaz or []


def _inicio_del_rol(fila: dict) -> str:
    inicio, _ = roles_db.normalizar_inicio(fila.get("inicio"))
    return inicio or "/"


def _snapshot_empleado(fila: dict) -> dict:
    """Snapshot público de sesión para la UI (sin datos de credenciales)."""
    return {
        "id": str(fila["id"]),
        "nombre": fila["nombre"],
        "rol_id": str(fila["rol_id"]) if fila.get("rol_id") else None,
        "rol_clave": fila.get("rol_clave"),
        "rol_nombre": fila.get("rol_nombre"),
        "es_propietario": bool(fila.get("es_propietario")),
        "activo": bool(fila.get("activo", True)),
        "creado_en": fila["creado_en"].isoformat() if fila.get("creado_en") else None,
        "permisos": _permisos_del_rol(fila),
        "interfaz": _interfaz_del_rol(fila),
        "inicio": _inicio_del_rol(fila),
    }


_SELECT_EMPLEADO = (
    "SELECT e.id, e.nombre, e.rol_id, e.activo, e.creado_en, "
    "       r.clave AS rol_clave, r.nombre AS rol_nombre, r.es_propietario, "
    "       r.permisos, r.interfaz, r.inicio "
    "FROM empleados e "
    "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
)


def _actor_puede_gestionar_empleado(cur, actor: dict | None, empleado_id: str,
                                    tenant_id: str) -> tuple[bool, str | None]:
    """Anti-escalamiento para invitaciones/revocación de dispositivos.

    Un actor sin rol propietario no puede tocar la cuenta del dueño ni un
    empleado cuyo rol tenga permisos que él no tiene.
    """
    cur.execute(
        "SELECT e.id, r.es_propietario, r.permisos FROM empleados e "
        "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
        "WHERE e.id = %s::uuid AND e.tenant_id = %s",
        (empleado_id, tenant_id),
    )
    objetivo = cur.fetchone()
    if not objetivo:
        return False, "Empleado no encontrado"
    if actor is None or bool(actor.get("es_propietario")):
        return True, None
    if bool(objetivo.get("es_propietario")):
        return False, "No puedes gestionar la cuenta del dueño."
    actor_perm = actor.get("permisos") or {}
    permisos_obj, _ = roles_db.normalizar_permisos(objetivo.get("permisos") or {})
    if any(v and not bool(actor_perm.get(k)) for k, v in (permisos_obj or {}).items()):
        return False, "No puedes gestionar un empleado con más permisos que los tuyos."
    return True, None


def _limpiar_caducados(cur) -> None:
    """Limpieza oportunista de retos, invitaciones y sesiones viejas."""
    try:
        cur.execute("DELETE FROM desafios_empleado WHERE expira_en < now() - interval '1 day'")
        cur.execute(
            "DELETE FROM empleado_invitaciones WHERE expira_en < now() - interval '7 days' "
            "OR (usado_en IS NOT NULL AND usado_en < now() - interval '7 days')"
        )
        cur.execute(
            "DELETE FROM sesiones_empleado WHERE expira_en < now() - interval '7 days' "
            "OR (revocado_en IS NOT NULL AND revocado_en < now() - interval '7 days')"
        )
    except Exception:
        # La limpieza nunca debe impedir un login válido.
        pass


def crear_sesion_para_empleado(cur, tenant_id: str, empleado_id: str,
                               credencial_id: str | None) -> tuple[str, object]:
    """Inserta una sesión y devuelve (token_en_claro, expira_en)."""
    token = secrets.token_urlsafe(32)
    dias = configuracion.empleado_sesion_dias()
    cur.execute(
        "INSERT INTO sesiones_empleado "
        "(tenant_id, empleado_id, credencial_id, token_hash, expira_en) "
        "VALUES (%s, %s, %s::uuid, %s, now() + make_interval(days => %s)) "
        "RETURNING expira_en",
        (tenant_id, empleado_id, credencial_id, _hash_token(token), dias),
    )
    expira = cur.fetchone()["expira_en"]
    return token, expira


# ── Invitaciones (QR de un solo uso) ─────────────────────────────────────────

def crear_invitacion(tenant_id: str, empleado_id: str,
                     actor: dict | None = None) -> dict:
    """Genera un token de vinculación de un solo uso (10 min) para un empleado."""
    if not _es_uuid(empleado_id):
        return {"ok": False, "tipo": "validacion", "mensaje": "Empleado no válido"}
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"invitaciones:{tenant_id}:{empleado_id}",))
            cur.execute(
                "SELECT id, nombre, activo FROM empleados "
                "WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (empleado_id, tenant_id),
            )
            emp = cur.fetchone()
            if not emp:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}
            if not emp["activo"]:
                conn.rollback()
                return {"ok": False, "tipo": "validacion",
                        "mensaje": "El empleado está desactivado; actívalo antes de vincular un teléfono"}
            ok, err = _actor_puede_gestionar_empleado(cur, actor, empleado_id, tenant_id)
            if not ok:
                conn.rollback()
                return {"ok": False, "tipo": "permiso", "mensaje": err or "Sin permiso"}

            _limpiar_caducados(cur)
            # Un solo QR vigente por empleado: los anteriores sin usar se anulan.
            cur.execute(
                "UPDATE empleado_invitaciones SET revocado_en = now() "
                "WHERE tenant_id = %s AND empleado_id = %s::uuid "
                "AND usado_en IS NULL AND revocado_en IS NULL",
                (tenant_id, empleado_id),
            )
            token = secrets.token_urlsafe(32)
            cur.execute(
                "INSERT INTO empleado_invitaciones "
                "(tenant_id, empleado_id, token_hash, expira_en) "
                "VALUES (%s, %s, %s, now() + make_interval(mins => %s)) "
                "RETURNING id, expira_en",
                (tenant_id, empleado_id, _hash_token(token), INVITACION_MINUTOS),
            )
            fila = cur.fetchone()
        conn.commit()
        return {
            "ok": True,
            "invitacion_id": str(fila["id"]),
            "token": token,
            "expira_en": fila["expira_en"].isoformat(),
            "minutos": INVITACION_MINUTOS,
        }
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al crear la invitación: {str(e)}"}
    finally:
        release_conn(conn)


def _cargar_invitacion_valida(cur, token: str) -> dict | None:
    if not token or not isinstance(token, str):
        return None
    cur.execute(
        "SELECT i.id AS invitacion_id, i.tenant_id, i.empleado_id, i.expira_en, "
        "       e.nombre, e.rol_id, e.activo, e.creado_en, "
        "       r.clave AS rol_clave, r.nombre AS rol_nombre, r.es_propietario, "
        "       r.permisos, r.interfaz, r.inicio, t.empresa "
        "FROM empleado_invitaciones i "
        "JOIN empleados e ON e.id = i.empleado_id AND e.tenant_id = i.tenant_id "
        "JOIN tenants t ON t.id = i.tenant_id "
        "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
        "WHERE i.token_hash = %s AND i.usado_en IS NULL AND i.revocado_en IS NULL "
        "  AND i.expira_en > now() AND e.activo = true "
        "FOR UPDATE OF i",
        (_hash_token(token),),
    )
    return cur.fetchone()


# ── Registro de passkey (vincular teléfono) ──────────────────────────────────

def iniciar_registro(token: str) -> dict:
    if not token or not isinstance(token, str):
        raise ErrorPasskey("Código de vinculación inválido.", 400, "INVITACION_INVALIDA")
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            inv = _cargar_invitacion_valida(cur, token)
            if not inv:
                conn.rollback()
                raise ErrorPasskey(
                    "El código QR no es válido, ya se usó o venció. Pide uno nuevo.",
                    400, "INVITACION_INVALIDA",
                )
            _limpiar_caducados(cur)
            # Credenciales activas que ya tiene el empleado: no se re-registran.
            cur.execute(
                "SELECT credential_id FROM empleado_credenciales "
                "WHERE tenant_id = %s AND empleado_id = %s::uuid AND revocado_en IS NULL",
                (inv["tenant_id"], inv["empleado_id"]),
            )
            excluir = [
                PublicKeyCredentialDescriptor(id=bytes(r["credential_id"]))
                for r in cur.fetchall()
            ]
            challenge = secrets.token_bytes(32)
            cur.execute(
                "INSERT INTO desafios_empleado "
                "(proposito, tenant_id, empleado_id, invitacion_id, challenge, expira_en) "
                "VALUES ('registro', %s, %s::uuid, %s::uuid, %s, now() + make_interval(mins => %s)) "
                "RETURNING id, expira_en",
                (
                    inv["tenant_id"], inv["empleado_id"], inv["invitacion_id"],
                    bytes_to_base64url(challenge), DESAFIO_MINUTOS,
                ),
            )
            desafio = cur.fetchone()
            nombre_mostrado = inv["nombre"]
            if inv.get("empresa"):
                nombre_mostrado = f"{inv['nombre']} — {inv['empresa']}"
            opciones = generate_registration_options(
                rp_id=configuracion.webauthn_rp_id(),
                rp_name=configuracion.webauthn_rp_name(),
                user_id=uuid.UUID(str(inv["empleado_id"])).bytes,
                user_name=str(inv["empleado_id"]),
                user_display_name=nombre_mostrado[:64],
                challenge=challenge,
                timeout=DESAFIO_MINUTOS * 60 * 1000,
                authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.REQUIRED,
                    user_verification=UserVerificationRequirement.PREFERRED,
                ),
                exclude_credentials=excluir or None,
            )
        conn.commit()
    except ErrorPasskey:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise ErrorPasskey("No se pudo iniciar la vinculación. Intenta de nuevo.", 500) from e
    finally:
        release_conn(conn)

    return {
        "desafio_id": str(desafio["id"]),
        "expira_en": desafio["expira_en"].isoformat(),
        "empleado": {
            "id": str(inv["empleado_id"]),
            "nombre": inv["nombre"],
            "empresa": inv.get("empresa") or "",
        },
        "opciones": json.loads(options_to_json(opciones)),
    }


def _nombre_dispositivo(user_agent: str | None) -> str:
    """Etiqueta legible y estable a partir del User-Agent del navegador."""
    ua = (user_agent or "").lower()
    if "iphone" in ua:
        base = "iPhone"
    elif "ipad" in ua:
        base = "iPad"
    elif "android" in ua:
        base = "Android"
    elif "macintosh" in ua or "mac os x" in ua:
        base = "Mac"
    elif "windows" in ua:
        base = "Windows"
    elif "linux" in ua:
        base = "Linux"
    else:
        base = "Teléfono"
    if "chrome" in ua or "crios" in ua:
        navegador = "Chrome"
    elif "safari" in ua and "chrome" not in ua:
        navegador = "Safari"
    elif "firefox" in ua:
        navegador = "Firefox"
    elif "edg" in ua:
        navegador = "Edge"
    else:
        navegador = None
    return f"{base} · {navegador}" if navegador else base


def _transports_desde_credencial(credential) -> list[str]:
    """Extrae los transports declarados por el navegador si son válidos."""
    try:
        data = json.loads(credential) if isinstance(credential, str) else credential
        resp = data.get("response") if isinstance(data, dict) else None
        transports = resp.get("transports") if isinstance(resp, dict) else None
        if isinstance(transports, list):
            return [str(t) for t in transports if isinstance(t, str)][:8]
    except Exception:
        pass
    return []


def verificar_registro(token: str, desafio_id: str, credential,
                       user_agent: str | None = None) -> dict:
    if not token or not _es_uuid(desafio_id) or not credential:
        raise ErrorPasskey("Solicitud de vinculación incompleta.", 400)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT d.id AS desafio_id, d.challenge, d.tenant_id, d.empleado_id, "
                "       i.id AS invitacion_id, i.usado_en AS invitacion_usada, "
                "       i.revocado_en AS invitacion_revocada, "
                "       e.id, e.nombre, e.activo, e.creado_en, e.rol_id, "
                "       r.clave AS rol_clave, r.nombre AS rol_nombre, r.es_propietario, "
                "       r.permisos, r.interfaz, r.inicio "
                "FROM desafios_empleado d "
                "JOIN empleado_invitaciones i ON i.id = d.invitacion_id "
                "JOIN empleados e ON e.id = d.empleado_id AND e.tenant_id = d.tenant_id "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE d.id = %s::uuid AND d.proposito = 'registro' "
                "  AND d.usado_en IS NULL AND d.expira_en > now() "
                "  AND i.token_hash = %s AND i.usado_en IS NULL "
                "  AND i.revocado_en IS NULL AND i.expira_en > now() "
                "  AND e.activo = true "
                "FOR UPDATE OF d, i, e",
                (desafio_id, _hash_token(token)),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                raise ErrorPasskey(
                    "La vinculación expiró o el enlace ya se usó. Pide un nuevo código QR.",
                    400, "INVITACION_INVALIDA",
                )

            expected_challenge = base64url_to_bytes(fila["challenge"])
            try:
                verificacion = verify_registration_response(
                    credential=credential,
                    expected_challenge=expected_challenge,
                    expected_rp_id=configuracion.webauthn_rp_id(),
                    expected_origin=configuracion.webauthn_origin(),
                    require_user_verification=False,
                )
            except Exception:
                conn.rollback()
                raise ErrorPasskey(
                    "No se pudo verificar la passkey de este teléfono. Intenta de nuevo.",
                    400, "PASSKEY_INVALIDA",
                )

            cred_id = bytes(verificacion.credential_id)
            public_key = bytes(verificacion.credential_public_key)
            transports = json.dumps(_transports_desde_credencial(credential))
            nombre_disp = _nombre_dispositivo(user_agent)
            device_type = getattr(verificacion.credential_device_type, "value", None) or str(
                verificacion.credential_device_type
            )
            backed_up = bool(verificacion.credential_backed_up)
            aaguid = str(verificacion.aaguid) if verificacion.aaguid is not None else None

            # ¿La credencial ya existía? Solo se permite reactivar una credencial
            # revocada del MISMO empleado/tenant (re-vinculó el mismo teléfono).
            cur.execute(
                "SELECT id, tenant_id, empleado_id, revocado_en "
                "FROM empleado_credenciales WHERE credential_id = %s FOR UPDATE",
                (cred_id,),
            )
            existente = cur.fetchone()
            if existente:
                if (str(existente["tenant_id"]) != str(fila["tenant_id"])
                        or str(existente["empleado_id"]) != str(fila["empleado_id"])):
                    conn.rollback()
                    raise ErrorPasskey(
                        "Esta passkey ya está vinculada a otra cuenta. Usa un dispositivo distinto.",
                        409, "PASSKEY_EN_USO",
                    )
                if existente.get("revocado_en") is None:
                    conn.rollback()
                    raise ErrorPasskey(
                        "Este teléfono ya está vinculado a tu cuenta.",
                        409, "PASSKEY_YA_VINCULADA",
                    )
                cur.execute(
                    "UPDATE empleado_credenciales SET public_key = %s, sign_count = %s, "
                    "transports = %s::jsonb, aaguid = %s, device_type = %s, backed_up = %s, "
                    "nombre = %s, ultimo_uso_en = now(), revocado_en = NULL WHERE id = %s::uuid "
                    "RETURNING id",
                    (
                        public_key, int(verificacion.sign_count), transports, aaguid,
                        device_type, backed_up, nombre_disp, str(existente["id"]),
                    ),
                )
                credencial_id = str(cur.fetchone()["id"])
            else:
                cur.execute(
                    "INSERT INTO empleado_credenciales "
                    "(tenant_id, empleado_id, credential_id, public_key, sign_count, "
                    " transports, aaguid, device_type, backed_up, nombre, ultimo_uso_en) "
                    "VALUES (%s, %s::uuid, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, now()) "
                    "RETURNING id",
                    (
                        fila["tenant_id"], fila["empleado_id"], cred_id, public_key,
                        int(verificacion.sign_count), transports, aaguid, device_type,
                        backed_up, nombre_disp,
                    ),
                )
                credencial_id = str(cur.fetchone()["id"])

            cur.execute("UPDATE desafios_empleado SET usado_en = now() WHERE id = %s::uuid",
                        (fila["desafio_id"],))
            cur.execute("UPDATE empleado_invitaciones SET usado_en = now() WHERE id = %s::uuid",
                        (fila["invitacion_id"],))
            token_sesion, expira = crear_sesion_para_empleado(
                cur, str(fila["tenant_id"]), str(fila["empleado_id"]), credencial_id
            )
            snapshot = _snapshot_empleado(fila)
        conn.commit()
        return {
            "ok": True,
            "empleado": snapshot,
            "sesion_token": token_sesion,
            "expira_en": expira.isoformat(),
        }
    except ErrorPasskey:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise ErrorPasskey("No se pudo completar la vinculación. Intenta de nuevo.", 500) from e
    finally:
        release_conn(conn)


# ── Login con passkey (credencial descubrible) ───────────────────────────────

def iniciar_sesion_opciones() -> dict:
    challenge = secrets.token_bytes(32)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            _limpiar_caducados(cur)
            cur.execute(
                "INSERT INTO desafios_empleado "
                "(proposito, challenge, expira_en) "
                "VALUES ('login', %s, now() + make_interval(mins => %s)) "
                "RETURNING id, expira_en",
                (bytes_to_base64url(challenge), DESAFIO_MINUTOS),
            )
            fila = cur.fetchone()
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise ErrorPasskey("No se pudo iniciar el acceso. Intenta de nuevo.", 500) from e
    finally:
        release_conn(conn)

    opciones = generate_authentication_options(
        rp_id=configuracion.webauthn_rp_id(),
        challenge=challenge,
        timeout=DESAFIO_MINUTOS * 60 * 1000,
        allow_credentials=[],
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    return {
        "desafio_id": str(fila["id"]),
        "expira_en": fila["expira_en"].isoformat(),
        "opciones": json.loads(options_to_json(opciones)),
    }


def _credential_id_de_credencial(credential) -> bytes | None:
    try:
        data = json.loads(credential) if isinstance(credential, str) else credential
        if not isinstance(data, dict):
            return None
        bruto = data.get("rawId") or data.get("id")
        if not isinstance(bruto, str) or not bruto:
            return None
        return base64url_to_bytes(bruto)
    except Exception:
        return None


def verificar_inicio_sesion(desafio_id: str, credential,
                            user_agent: str | None = None) -> dict:
    if not _es_uuid(desafio_id) or not credential:
        raise ErrorPasskey("Solicitud de acceso incompleta.", 400)
    credential_id = _credential_id_de_credencial(credential)
    if not credential_id:
        raise ErrorPasskey("Credencial de passkey inválida.", 400, "PASSKEY_INVALIDA")

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, challenge, expira_en FROM desafios_empleado "
                "WHERE id = %s::uuid AND proposito = 'login' "
                "  AND usado_en IS NULL AND expira_en > now() FOR UPDATE",
                (desafio_id,),
            )
            desafio = cur.fetchone()
            if not desafio:
                conn.rollback()
                raise ErrorPasskey(
                    "La solicitud de acceso expiró. Intenta de nuevo.",
                    401, "DESAFIO_EXPIRADO",
                )

            cur.execute(
                "SELECT c.id AS credencial_id, c.tenant_id, c.empleado_id, c.public_key, "
                "       c.sign_count, c.nombre AS credencial_nombre, "
                "       e.id, e.nombre, e.rol_id, e.activo, e.creado_en, "
                "       r.clave AS rol_clave, r.nombre AS rol_nombre, r.es_propietario, "
                "       r.permisos, r.interfaz, r.inicio "
                "FROM empleado_credenciales c "
                "JOIN empleados e ON e.id = c.empleado_id AND e.tenant_id = c.tenant_id "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE c.credential_id = %s AND c.revocado_en IS NULL AND e.activo = true "
                "FOR UPDATE OF c",
                (credential_id,),
            )
            fila = cur.fetchone()
            if not fila:
                # Se marca el reto como usado aunque falle: nunca se reutiliza.
                cur.execute("UPDATE desafios_empleado SET usado_en = now() WHERE id = %s::uuid",
                            (desafio["id"],))
                conn.commit()
                raise ErrorPasskey(
                    "Esta passkey no está vinculada a una cuenta activa.",
                    401, "PASSKEY_NO_RECONOCIDA",
                )

            sign_count_guardado = int(fila.get("sign_count") or 0)
            try:
                verificacion = verify_authentication_response(
                    credential=credential,
                    expected_challenge=base64url_to_bytes(desafio["challenge"]),
                    expected_rp_id=configuracion.webauthn_rp_id(),
                    expected_origin=configuracion.webauthn_origin(),
                    credential_public_key=bytes(fila["public_key"]),
                    credential_current_sign_count=sign_count_guardado,
                    require_user_verification=False,
                )
            except Exception:
                conn.rollback()
                raise ErrorPasskey(
                    "No se pudo verificar la passkey. Intenta de nuevo.",
                    401, "PASSKEY_INVALIDA",
                )

            # Detección básica de clonado cuando el autenticador usa contador
            # (las passkeys de plataforma suelen dejar el contador en 0).
            nuevo_contador = int(verificacion.new_sign_count or 0)
            if sign_count_guardado > 0 and nuevo_contador > 0 and nuevo_contador <= sign_count_guardado:
                cur.execute("UPDATE desafios_empleado SET usado_en = now() WHERE id = %s::uuid",
                            (desafio["id"],))
                conn.commit()
                raise ErrorPasskey(
                    "La credencial parece duplicada. Pide ayuda al dueño para revisar tus dispositivos.",
                    401, "PASSKEY_SOSPECHOSA",
                )

            cur.execute(
                "UPDATE desafios_empleado SET usado_en = now() WHERE id = %s::uuid",
                (desafio["id"],),
            )
            cur.execute(
                "UPDATE empleado_credenciales SET "
                "  sign_count = GREATEST(sign_count, %s), ultimo_uso_en = now(), "
                "  backed_up = %s, "
                "  device_type = COALESCE(%s, device_type) "
                "WHERE id = %s::uuid",
                (
                    nuevo_contador, bool(verificacion.credential_backed_up),
                    getattr(verificacion.credential_device_type, "value", None)
                    or str(verificacion.credential_device_type),
                    fila["credencial_id"],
                ),
            )
            token_sesion, expira = crear_sesion_para_empleado(
                cur, str(fila["tenant_id"]), str(fila["empleado_id"]),
                str(fila["credencial_id"]),
            )
            snapshot = _snapshot_empleado(fila)
        conn.commit()
        return {
            "ok": True,
            "empleado": snapshot,
            "sesion_token": token_sesion,
            "expira_en": expira.isoformat(),
        }
    except ErrorPasskey:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise ErrorPasskey("No se pudo iniciar sesión. Intenta de nuevo.", 500) from e
    finally:
        release_conn(conn)


# ── Sesión de empleado (cookie HttpOnly) ─────────────────────────────────────

def validar_sesion_empleado(token: str) -> dict | None:
    """Devuelve el contexto del empleado si la sesión es válida; None si no.

    Renueva la expiración de forma deslizante (como máximo una vez al día por
    la ventana `dias - 1`) y actualiza `ultimo_uso_en` con throttle de 1 min.
    """
    if not token or not isinstance(token, str):
        return None
    filas = query(
        "SELECT s.id AS sesion_id, s.tenant_id, s.empleado_id, s.credencial_id, "
        "       s.expira_en, e.id, e.nombre, e.rol_id, e.activo, e.creado_en, "
        "       r.clave AS rol_clave, r.nombre AS rol_nombre, r.es_propietario, "
        "       r.permisos, r.interfaz, r.inicio "
        "FROM sesiones_empleado s "
        "JOIN empleados e ON e.id = s.empleado_id AND e.tenant_id = s.tenant_id "
        "JOIN empleado_credenciales c ON c.id = s.credencial_id AND c.tenant_id = s.tenant_id "
        "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
        "WHERE s.token_hash = %s AND s.revocado_en IS NULL AND s.expira_en > now() "
        "  AND e.activo = true AND c.revocado_en IS NULL",
        (_hash_token(token),),
    )
    if not filas:
        return None
    fila = filas[0]

    try:
        dias = configuracion.empleado_sesion_dias()
        umbral = max(1, dias - 1)
        execute(
            "UPDATE sesiones_empleado SET "
            "  ultimo_uso_en = CASE WHEN ultimo_uso_en IS NULL "
            "    OR ultimo_uso_en < now() - interval '1 minute' THEN now() "
            "    ELSE ultimo_uso_en END, "
            "  expira_en = CASE WHEN expira_en < now() + make_interval(days => %s) "
            "    THEN now() + make_interval(days => %s) ELSE expira_en END "
            "WHERE id = %s",
            (umbral, dias, str(fila["sesion_id"])),
        )
    except Exception:
        # Un fallo al renovar no debe tumbar una sesión ya válida.
        pass

    return {
        "sesion_id": str(fila["sesion_id"]),
        "tenant_id": str(fila["tenant_id"]),
        "empleado_id": str(fila["empleado_id"]),
        "credencial_id": str(fila["credencial_id"]) if fila.get("credencial_id") else None,
        "nombre": fila.get("nombre"),
        "rol_id": str(fila["rol_id"]) if fila.get("rol_id") else None,
        "rol_clave": fila.get("rol_clave"),
        "rol_nombre": fila.get("rol_nombre"),
        "es_propietario": bool(fila.get("es_propietario")),
        "permisos": _permisos_del_rol(fila),
        "interfaz": _interfaz_del_rol(fila),
        "inicio": _inicio_del_rol(fila),
        "creado_en": fila["creado_en"].isoformat() if fila.get("creado_en") else None,
        "expira_en": fila["expira_en"].isoformat() if fila.get("expira_en") else None,
    }


def revocar_sesion(token: str) -> bool:
    """Logout: marca como revocada la sesión del token en claro (idempotente)."""
    if not token:
        return False
    filas = query(
        "UPDATE sesiones_empleado SET revocado_en = now() "
        "WHERE token_hash = %s AND revocado_en IS NULL RETURNING id",
        (_hash_token(token),),
    )
    return bool(filas)


def revocar_sesiones_empleado(tenant_id: str, empleado_id: str) -> None:
    execute(
        "UPDATE sesiones_empleado SET revocado_en = now() "
        "WHERE tenant_id = %s AND empleado_id = %s::uuid AND revocado_en IS NULL",
        (tenant_id, empleado_id),
    )


# ── Dispositivos vinculados (gestión del dueño/gerente) ──────────────────────

def listar_credenciales(tenant_id: str, empleado_id: str) -> dict:
    if not _es_uuid(empleado_id):
        return {"ok": False, "tipo": "validacion", "mensaje": "Empleado no válido"}
    existe = query(
        "SELECT 1 FROM empleados WHERE id = %s::uuid AND tenant_id = %s",
        (empleado_id, tenant_id),
    )
    if not existe:
        return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}
    filas = query(
        "SELECT id, nombre, device_type, backed_up, creado_en, ultimo_uso_en "
        "FROM empleado_credenciales "
        "WHERE tenant_id = %s AND empleado_id = %s::uuid AND revocado_en IS NULL "
        "ORDER BY ultimo_uso_en DESC NULLS LAST, creado_en DESC",
        (tenant_id, empleado_id),
    )
    return {
        "ok": True,
        "dispositivos": [
            {
                "id": str(f["id"]),
                "nombre": f.get("nombre") or "Teléfono",
                "device_type": f.get("device_type"),
                "backed_up": bool(f.get("backed_up")),
                "creado_en": f["creado_en"].isoformat() if f.get("creado_en") else None,
                "ultimo_uso_en": f["ultimo_uso_en"].isoformat() if f.get("ultimo_uso_en") else None,
            }
            for f in filas
        ],
    }


def revocar_credencial(tenant_id: str, empleado_id: str, credencial_id: str,
                       actor: dict | None = None) -> dict:
    if not _es_uuid(empleado_id) or not _es_uuid(credencial_id):
        return {"ok": False, "tipo": "validacion", "mensaje": "Dispositivo no válido"}
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            ok, err = _actor_puede_gestionar_empleado(cur, actor, empleado_id, tenant_id)
            if not ok:
                conn.rollback()
                return {"ok": False, "tipo": "permiso", "mensaje": err or "Sin permiso"}
            cur.execute(
                "UPDATE empleado_credenciales SET revocado_en = now() "
                "WHERE id = %s::uuid AND empleado_id = %s::uuid AND tenant_id = %s "
                "AND revocado_en IS NULL RETURNING id",
                (credencial_id, empleado_id, tenant_id),
            )
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado",
                        "mensaje": "Dispositivo no encontrado o ya revocado"}
            cur.execute(
                "UPDATE sesiones_empleado SET revocado_en = now() "
                "WHERE credencial_id = %s::uuid AND tenant_id = %s AND revocado_en IS NULL",
                (credencial_id, tenant_id),
            )
        conn.commit()
        return {"ok": True, "id": credencial_id}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al revocar el dispositivo: {str(e)}"}
    finally:
        release_conn(conn)
