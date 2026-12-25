# ==============================================================================
# backend/database/empleados.py
# Empleados por tenant (migración 107): cuentas humanas del negocio ligadas a
# un rol del catálogo roles_tenant. Sin PIN ni contraseña: el acceso se prueba
# con passkeys/WebAuthn y dispositivos vinculados (database/auth_empleado.py).
#
# Guardrails anti-escalamiento (los mismos que la fase anterior):
#   - Un rol no propietario con permiso `empleados` no puede crear, editar,
#     desactivar ni eliminar cuentas dueño ni roles con permisos que no tiene.
#   - No se puede dejar el negocio sin al menos un empleado activo con rol
#     propietario cuando ese empleado existe (la cuenta Supabase del dueño
#     siempre conserva el acceso administrativo).
#   - Un empleado no puede cambiar su propio rol ni eliminarse a sí mismo.
# ==============================================================================

import uuid

import psycopg2.extras

from database.conexion import get_conn, release_conn, query
from database import roles as roles_db


def _es_uuid(valor: str | None) -> bool:
    if not valor:
        return False
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _actor_es_propietario(actor: dict | None) -> bool:
    """Sin actor (llamadas internas) o con es_propietario = dueño."""
    return actor is None or bool(actor.get("es_propietario"))


def _subconjunto_permisos(permisos_nuevos, actor: dict | None) -> bool:
    """¿El actor tiene todos los permisos activos de `permisos_nuevos`?"""
    if _actor_es_propietario(actor):
        return True
    try:
        norm, _ = roles_db.normalizar_permisos(permisos_nuevos or {})
    except Exception:
        norm = {}
    actor_perm = (actor or {}).get("permisos") or {}
    return all(bool(actor_perm.get(k)) for k, v in (norm or {}).items() if v)


def fila_publica(fila: dict) -> dict:
    """Empleado sin datos de autenticación, con el resumen de su rol."""
    return {
        "id": str(fila["id"]),
        "nombre": fila["nombre"],
        "rol_id": str(fila["rol_id"]) if fila.get("rol_id") else None,
        "rol_clave": fila.get("rol_clave"),
        "rol_nombre": fila.get("rol_nombre"),
        "es_propietario": bool(fila.get("es_propietario")),
        "activo": bool(fila.get("activo")),
        "creado_en": fila["creado_en"].isoformat() if fila.get("creado_en") else None,
    }


_SELECT_EMPLEADO = (
    "SELECT e.id, e.nombre, e.rol_id, e.activo, e.creado_en, "
    "       r.clave AS rol_clave, r.nombre AS rol_nombre, r.es_propietario "
    "FROM empleados e "
    "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
)


def listar_empleados(tenant_id: str) -> list[dict]:
    roles_db.asegurar_roles(tenant_id)
    filas = query(
        f"{_SELECT_EMPLEADO} WHERE e.tenant_id = %s "
        "ORDER BY e.activo DESC, LOWER(e.nombre) ASC",
        (tenant_id,),
    )
    return [fila_publica(f) for f in filas]


def _nombre_duplicado(conn, tenant_id: str, nombre: str, excluir_id: str | None = None) -> bool:
    cur = conn.cursor()
    if excluir_id:
        cur.execute(
            "SELECT 1 FROM empleados WHERE tenant_id = %s AND LOWER(nombre) = LOWER(%s) "
            "AND id != %s::uuid",
            (tenant_id, nombre, excluir_id),
        )
    else:
        cur.execute(
            "SELECT 1 FROM empleados WHERE tenant_id = %s AND LOWER(nombre) = LOWER(%s)",
            (tenant_id, nombre),
        )
    return cur.fetchone() is not None


def _resolver_rol(cur, tenant_id: str, rol_id: str | None = None,
                  rol_clave: str | None = None) -> tuple[dict | None, str | None]:
    """Resuelve el rol destino por id (preferido) o por clave."""
    if rol_id is not None and str(rol_id).strip() != "":
        if not _es_uuid(str(rol_id)):
            return None, "El rol seleccionado no es válido"
        cur.execute(
            "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
            "WHERE id = %s::uuid AND tenant_id = %s",
            (str(rol_id), tenant_id),
        )
        fila = cur.fetchone()
        if not fila:
            return None, "El rol seleccionado no existe en este negocio"
        return fila, None

    clave = (rol_clave or "").strip().lower()
    if clave:
        cur.execute(
            "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
            "WHERE tenant_id = %s AND clave = %s",
            (tenant_id, clave),
        )
        fila = cur.fetchone()
        if not fila:
            return None, f"El rol '{clave}' no existe en este negocio"
        return fila, None

    cur.execute(
        "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
        "WHERE tenant_id = %s AND es_propietario = false "
        "ORDER BY es_sistema DESC, creado_en ASC LIMIT 1",
        (tenant_id,),
    )
    fila = cur.fetchone()
    if not fila:
        cur.execute(
            "SELECT id, clave, nombre, es_propietario, permisos FROM roles_tenant "
            "WHERE tenant_id = %s ORDER BY es_propietario DESC, creado_en ASC LIMIT 1",
            (tenant_id,),
        )
        fila = cur.fetchone()
    if not fila:
        return None, "El negocio no tiene roles configurados"
    return fila, None


def _contar_otros_propietarios_activos(cur, tenant_id: str, excluir_id: str | None = None) -> int:
    if excluir_id:
        cur.execute(
            "SELECT COUNT(*) AS c FROM empleados e "
            "JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
            "WHERE e.tenant_id = %s AND e.id != %s::uuid "
            "AND e.activo = true AND r.es_propietario = true",
            (tenant_id, excluir_id),
        )
    else:
        cur.execute(
            "SELECT COUNT(*) AS c FROM empleados e "
            "JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
            "WHERE e.tenant_id = %s AND e.activo = true AND r.es_propietario = true",
            (tenant_id,),
        )
    return int(cur.fetchone()["c"] or 0)


def crear_empleado(
    tenant_id: str,
    nombre: str,
    rol: str | None = None,
    rol_id: str | None = None,
    actor: dict | None = None,
) -> dict:
    nombre = (nombre or "").strip()
    if not nombre:
        return {"ok": False, "tipo": "validacion", "mensaje": "El nombre del empleado es obligatorio"}
    if len(nombre) > 60:
        return {"ok": False, "tipo": "validacion",
                "mensaje": "El nombre del empleado no puede pasar de 60 caracteres"}

    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            rol_elegido, err = _resolver_rol(cur, tenant_id, rol_id=rol_id, rol_clave=rol)
            if err:
                conn.rollback()
                return {"ok": False, "tipo": "validacion", "mensaje": err}

            if not _actor_es_propietario(actor):
                if bool(rol_elegido["es_propietario"]):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes asignar el rol de dueño."}
                if not _subconjunto_permisos(rol_elegido.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes crear un empleado con permisos que tú no tienes."}

            if _nombre_duplicado(conn, tenant_id, nombre):
                conn.rollback()
                return {"ok": False, "tipo": "validacion",
                        "mensaje": f"Ya existe un empleado llamado '{nombre}'"}

            cur.execute(
                "INSERT INTO empleados (tenant_id, nombre, rol_id) "
                "VALUES (%s, %s, %s) RETURNING id",
                (tenant_id, nombre, rol_elegido["id"]),
            )
            nuevo_id = str(cur.fetchone()["id"])
            cur.execute(f"{_SELECT_EMPLEADO} WHERE e.id = %s::uuid AND e.tenant_id = %s",
                        (nuevo_id, tenant_id))
            fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "empleado": fila_publica(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al crear el empleado: {str(e)}"}
    finally:
        release_conn(conn)


def actualizar_empleado(
    empleado_id: str,
    tenant_id: str,
    nombre: str | None = None,
    rol: str | None = None,
    rol_id: str | None = None,
    activo: bool | None = None,
    actor: dict | None = None,
) -> dict:
    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            cur.execute(
                "SELECT e.id, e.rol_id, e.activo, r.es_propietario, r.permisos "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                (empleado_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}

            actor_es_dueno = _actor_es_propietario(actor)
            actor_id = (actor or {}).get("empleado_id")
            hay_cambio_rol = rol_id is not None or (rol is not None and str(rol).strip() != "")
            if not actor_es_dueno:
                if bool(actual.get("es_propietario")):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes modificar la cuenta del dueño."}
                if not _subconjunto_permisos(actual.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes gestionar un empleado con más permisos que los tuyos."}
                if actor_id and str(actor_id) == str(empleado_id):
                    if hay_cambio_rol or activo is False:
                        conn.rollback()
                        return {"ok": False, "tipo": "permiso",
                                "mensaje": "No puedes cambiar tu propio rol ni desactivar tu cuenta."}

            revocar_sesiones = False
            campos: list[str] = []
            params: list = []
            if nombre is not None:
                nombre_limpio = nombre.strip()
                if not nombre_limpio:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": "El nombre no puede quedar vacío"}
                if len(nombre_limpio) > 60:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": "El nombre del empleado no puede pasar de 60 caracteres"}
                if _nombre_duplicado(conn, tenant_id, nombre_limpio, excluir_id=empleado_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion",
                            "mensaje": f"Ya existe un empleado llamado '{nombre_limpio}'"}
                campos.append("nombre = %s")
                params.append(nombre_limpio)

            nuevo_es_propietario = bool(actual.get("es_propietario"))
            if hay_cambio_rol:
                rol_elegido, err = _resolver_rol(
                    cur, tenant_id,
                    rol_id=rol_id if rol_id is not None else None,
                    rol_clave=rol if rol_id is None else None,
                )
                if err:
                    conn.rollback()
                    return {"ok": False, "tipo": "validacion", "mensaje": err}
                if not actor_es_dueno:
                    if bool(rol_elegido["es_propietario"]):
                        conn.rollback()
                        return {"ok": False, "tipo": "permiso",
                                "mensaje": "No puedes asignar el rol de dueño."}
                    if not _subconjunto_permisos(rol_elegido.get("permisos"), actor):
                        conn.rollback()
                        return {"ok": False, "tipo": "permiso",
                                "mensaje": "No puedes asignar un rol con permisos que tú no tienes."}
                nuevo_es_propietario = bool(rol_elegido["es_propietario"])
                campos.append("rol_id = %s")
                params.append(rol_elegido["id"])

            nuevo_activo = bool(actual["activo"]) if activo is None else bool(activo)
            if activo is not None:
                campos.append("activo = %s")
                params.append(nuevo_activo)
                if not nuevo_activo:
                    revocar_sesiones = True

            era_dueno_activo = bool(actual["activo"]) and bool(actual.get("es_propietario"))
            sigue_siendo_dueno_activo = nuevo_activo and nuevo_es_propietario
            if era_dueno_activo and not sigue_siendo_dueno_activo:
                if _contar_otros_propietarios_activos(cur, tenant_id, excluir_id=empleado_id) == 0:
                    conn.rollback()
                    return {
                        "ok": False, "tipo": "validacion",
                        "mensaje": "Debe quedar al menos un empleado activo con el rol de dueño.",
                    }

            if campos:
                campos.append("actualizado_en = now()")
                params.extend([empleado_id, tenant_id])
                cur.execute(
                    f"UPDATE empleados SET {', '.join(campos)} "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    tuple(params),
                )
            if revocar_sesiones:
                # Desactivar al empleado invalida sus sesiones de inmediato; las
                # passkeys quedan guardadas pero el login exige empleado activo.
                cur.execute(
                    "UPDATE sesiones_empleado SET revocado_en = now() "
                    "WHERE empleado_id = %s::uuid AND tenant_id = %s AND revocado_en IS NULL",
                    (empleado_id, tenant_id),
                )
            cur.execute(f"{_SELECT_EMPLEADO} WHERE e.id = %s::uuid AND e.tenant_id = %s",
                        (empleado_id, tenant_id))
            fila = cur.fetchone()
        conn.commit()
        return {"ok": True, "empleado": fila_publica(fila)}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al actualizar el empleado: {str(e)}"}
    finally:
        release_conn(conn)


def eliminar_empleado(empleado_id: str, tenant_id: str,
                      actor: dict | None = None) -> dict:
    roles_db.asegurar_roles(tenant_id)
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"empleados:{tenant_id}",))
            cur.execute(
                "SELECT e.id, e.activo, r.es_propietario, r.permisos "
                "FROM empleados e "
                "LEFT JOIN roles_tenant r ON r.id = e.rol_id AND r.tenant_id = e.tenant_id "
                "WHERE e.id = %s::uuid AND e.tenant_id = %s FOR UPDATE OF e",
                (empleado_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "tipo": "no_encontrado", "mensaje": "Empleado no encontrado"}
            if not _actor_es_propietario(actor):
                if bool(actual.get("es_propietario")):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes eliminar la cuenta del dueño."}
                if not _subconjunto_permisos(actual.get("permisos"), actor):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes gestionar un empleado con más permisos que los tuyos."}
                actor_id = (actor or {}).get("empleado_id")
                if actor_id and str(actor_id) == str(empleado_id):
                    conn.rollback()
                    return {"ok": False, "tipo": "permiso",
                            "mensaje": "No puedes eliminar tu propio empleado."}
            if bool(actual["activo"]) and bool(actual.get("es_propietario")):
                if _contar_otros_propietarios_activos(cur, tenant_id, excluir_id=empleado_id) == 0:
                    conn.rollback()
                    return {
                        "ok": False, "tipo": "validacion",
                        "mensaje": "No se puede eliminar al último dueño activo del negocio.",
                    }
            cur.execute(
                "DELETE FROM empleados WHERE id = %s::uuid AND tenant_id = %s",
                (empleado_id, tenant_id),
            )
        conn.commit()
        return {"ok": True, "id": empleado_id}
    except Exception as e:
        conn.rollback()
        return {"ok": False, "mensaje": f"Error al eliminar el empleado: {str(e)}"}
    finally:
        release_conn(conn)
