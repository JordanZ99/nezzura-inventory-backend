# ==============================================================================
# backend/database/terminales.py
# Terminales bancarias del negocio: comisiones reales (Fase B) y, desde la
# migración 111, vínculo opcional con una terminal física de Mercado Pago
# Point para mandarle el monto desde el POS.
#
# Las credenciales del proveedor viven cifradas en `terminales_credenciales`
# (una por tenant y proveedor) y nunca se devuelven al frontend.
# ==============================================================================

from __future__ import annotations

import psycopg2.extras
from psycopg2.errors import UniqueViolation

from database.conexion import get_conn, release_conn, query, execute
from database.secretos import cifrar, descifrar, ErrorCredencialCifrada

PROVEEDORES_SOPORTADOS = ("mercadopago",)


def listar_terminales(tenant_id: str, solo_activas: bool = False) -> list[dict]:
    filtro = "AND activo = true" if solo_activas else ""
    return query(
        "SELECT id, nombre, banco, comision_debito_pct, comision_credito_pct, "
        "       comision_fija, activo, proveedor, proveedor_terminal_id, predeterminada "
        f"FROM terminales WHERE tenant_id = %s {filtro} ORDER BY nombre ASC",
        (tenant_id,),
    )


def crear_terminal(tenant_id: str, nombre: str, banco: str | None,
                   comision_debito_pct: float, comision_credito_pct: float,
                   comision_fija: float) -> dict:
    nombre = nombre.strip()
    if not nombre:
        return {"ok": False, "mensaje": "El nombre de la terminal es obligatorio"}
    existe = query(
        "SELECT 1 FROM terminales WHERE tenant_id = %s AND nombre = %s",
        (tenant_id, nombre)
    )
    if existe:
        return {"ok": False, "mensaje": f"Ya existe una terminal llamada '{nombre}'"}
    execute(
        "INSERT INTO terminales (tenant_id, nombre, banco, comision_debito_pct, "
        "                       comision_credito_pct, comision_fija) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (tenant_id, nombre, (banco or "").strip() or None,
         float(comision_debito_pct or 0), float(comision_credito_pct or 0),
         float(comision_fija or 0))
    )
    return {"ok": True, "nombre": nombre}


def _limpiar_predeterminadas(cur, tenant_id: str, excluir_id: str) -> None:
    cur.execute(
        "UPDATE terminales SET predeterminada = false "
        "WHERE tenant_id = %s AND id <> %s::uuid AND predeterminada",
        (tenant_id, excluir_id),
    )


def actualizar_terminal(terminal_id: str, tenant_id: str, nombre: str | None = None,
                        banco: str | None = None, comision_debito_pct: float | None = None,
                        comision_credito_pct: float | None = None,
                        comision_fija: float | None = None,
                        activo: bool | None = None,
                        predeterminada: bool | None = None) -> dict:
    """Actualiza solo los campos enviados (PATCH parcial)."""
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, proveedor, proveedor_terminal_id, activo FROM terminales "
                "WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (terminal_id, tenant_id),
            )
            actual = cur.fetchone()
            if not actual:
                conn.rollback()
                return {"ok": False, "mensaje": "Terminal no encontrada"}

            campos, valores = [], []
            if nombre is not None:
                n = nombre.strip()
                if not n:
                    conn.rollback()
                    return {"ok": False, "mensaje": "El nombre no puede estar vacío"}
                campos.append("nombre = %s"); valores.append(n)
            if banco is not None:
                campos.append("banco = %s"); valores.append(banco.strip() or None)
            if comision_debito_pct is not None:
                campos.append("comision_debito_pct = %s"); valores.append(float(comision_debito_pct))
            if comision_credito_pct is not None:
                campos.append("comision_credito_pct = %s"); valores.append(float(comision_credito_pct))
            if comision_fija is not None:
                campos.append("comision_fija = %s"); valores.append(float(comision_fija))
            if activo is not None:
                campos.append("activo = %s"); valores.append(bool(activo))
                if not activo:
                    # Una terminal inactiva no puede seguir siendo la predeterminada.
                    campos.append("predeterminada = false")
            if predeterminada is not None:
                if predeterminada and not (actual.get("proveedor") and actual.get("proveedor_terminal_id")):
                    conn.rollback()
                    return {
                        "ok": False,
                        "mensaje": "Primero conecta esta terminal a Mercado Pago para usarla por defecto",
                    }
                if predeterminada:
                    _limpiar_predeterminadas(cur, tenant_id, terminal_id)
                campos.append("predeterminada = %s"); valores.append(bool(predeterminada))
            if not campos:
                conn.rollback()
                return {"ok": False, "mensaje": "Nada que actualizar"}
            valores.extend([terminal_id, tenant_id])
            cur.execute(
                f"UPDATE terminales SET {', '.join(campos)} "
                "WHERE id = %s::uuid AND tenant_id = %s RETURNING id",
                tuple(valores),
            )
            fila = cur.fetchone()
        conn.commit()
        if not fila:
            conn.rollback()
            return {"ok": False, "mensaje": "Terminal no encontrada"}
        return {"ok": True, "id": terminal_id}
    except UniqueViolation:
        conn.rollback()
        return {"ok": False, "mensaje": "Ya existe otra terminal con ese nombre"}
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        release_conn(conn)


def vincular_terminal(terminal_id: str, tenant_id: str, proveedor: str,
                      proveedor_terminal_id: str, predeterminada: bool | None = None) -> dict:
    """Vincula una terminal del catálogo con una terminal física del proveedor."""
    proveedor = (proveedor or "").strip().lower()
    if proveedor not in PROVEEDORES_SOPORTADOS:
        return {"ok": False, "mensaje": "Proveedor de terminal no soportado"}
    proveedor_terminal_id = (proveedor_terminal_id or "").strip()
    if not proveedor_terminal_id:
        return {"ok": False, "mensaje": "Selecciona la terminal física a conectar"}
    if not obtener_credencial(tenant_id, proveedor):
        return {"ok": False, "mensaje": "Primero conecta tu cuenta de Mercado Pago"}

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, activo FROM terminales WHERE id = %s::uuid AND tenant_id = %s FOR UPDATE",
                (terminal_id, tenant_id),
            )
            terminal = cur.fetchone()
            if not terminal:
                conn.rollback()
                return {"ok": False, "mensaje": "Terminal no encontrada"}
            if not terminal.get("activo"):
                conn.rollback()
                return {"ok": False, "mensaje": "La terminal está inactiva en el catálogo"}
            cur.execute(
                "SELECT id FROM terminales WHERE tenant_id = %s AND proveedor = %s "
                "AND proveedor_terminal_id = %s AND id <> %s::uuid",
                (tenant_id, proveedor, proveedor_terminal_id, terminal_id),
            )
            if cur.fetchone():
                conn.rollback()
                return {
                    "ok": False,
                    "mensaje": "Esa terminal física de Mercado Pago ya está conectada a otra terminal del catálogo",
                }
            cur.execute(
                "UPDATE terminales SET proveedor = %s, proveedor_terminal_id = %s "
                "WHERE id = %s::uuid AND tenant_id = %s RETURNING id",
                (proveedor, proveedor_terminal_id, terminal_id, tenant_id),
            )
            cur.fetchone()
            if predeterminada is True:
                _limpiar_predeterminadas(cur, tenant_id, terminal_id)
                cur.execute(
                    "UPDATE terminales SET predeterminada = true "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    (terminal_id, tenant_id),
                )
            elif predeterminada is False:
                cur.execute(
                    "UPDATE terminales SET predeterminada = false "
                    "WHERE id = %s::uuid AND tenant_id = %s",
                    (terminal_id, tenant_id),
                )
        conn.commit()
        return {"ok": True, "id": terminal_id, "proveedor": proveedor,
                "proveedor_terminal_id": proveedor_terminal_id}
    except UniqueViolation:
        conn.rollback()
        return {"ok": False, "mensaje": "Esa terminal física ya está conectada a otra terminal"}
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)


def desvincular_terminal(terminal_id: str, tenant_id: str) -> dict:
    filas = query(
        "UPDATE terminales SET proveedor = NULL, proveedor_terminal_id = NULL, "
        "predeterminada = false "
        "WHERE id = %s::uuid AND tenant_id = %s RETURNING id",
        (terminal_id, tenant_id),
    )
    if not filas:
        return {"ok": False, "mensaje": "Terminal no encontrada"}
    return {"ok": True, "id": terminal_id}


def eliminar_terminal(terminal_id: str, tenant_id: str) -> dict:
    filas = query(
        "DELETE FROM terminales WHERE id = %s::uuid AND tenant_id = %s RETURNING id",
        (terminal_id, tenant_id)
    )
    if not filas:
        return {"ok": False, "mensaje": "Terminal no encontrada"}
    return {"ok": True, "id": terminal_id}


# ── Credenciales del proveedor (cifradas por tenant) ─────────────────────────

def guardar_credencial(tenant_id: str, proveedor: str, access_token: str) -> None:
    """Guarda (upsert) el token cifrado. Solo se llama tras validarlo contra el proveedor."""
    cifrado = cifrar(access_token.strip())
    execute(
        "INSERT INTO terminales_credenciales (tenant_id, proveedor, credencial_cifrada, actualizado_en) "
        "VALUES (%s, %s, %s, NOW()) "
        "ON CONFLICT (tenant_id, proveedor) DO UPDATE SET "
        "  credencial_cifrada = EXCLUDED.credencial_cifrada, actualizado_en = NOW()",
        (tenant_id, proveedor, cifrado),
    )


def obtener_credencial(tenant_id: str, proveedor: str) -> str | None:
    """Devuelve el token en claro solo en memoria para llamar al proveedor."""
    filas = query(
        "SELECT credencial_cifrada FROM terminales_credenciales "
        "WHERE tenant_id = %s AND proveedor = %s",
        (tenant_id, proveedor),
    )
    if not filas:
        return None
    try:
        return descifrar(filas[0]["credencial_cifrada"])
    except ErrorCredencialCifrada:
        return None


def tiene_credencial(tenant_id: str, proveedor: str) -> bool:
    filas = query(
        "SELECT 1 FROM terminales_credenciales WHERE tenant_id = %s AND proveedor = %s",
        (tenant_id, proveedor),
    )
    return bool(filas)
