# ==============================================================================
# backend/schemas/roles.py
# Contratos Pydantic del catálogo de roles por tenant (migración 092).
# Los permisos/interfaz viajan como dict/lista y database/roles.py los normaliza
# contra las listas blancas (PERMISOS / SECCIONES / INICIOS).
# ==============================================================================

from typing import Optional

from pydantic import BaseModel


class NuevoRol(BaseModel):
    nombre: str
    descripcion: Optional[str] = None
    # Si se omite, se deriva del nombre (slug en minúsculas).
    clave: Optional[str] = None
    # {permiso: bool}. Ausentes = false.
    permisos: Optional[dict] = None
    # Lista ordenada de secciones visibles: pos, inventario, ...
    interfaz: Optional[list[str]] = None
    # Ruta inicial: "/", "/inventario", "/gastos", "/cobros", ...
    inicio: Optional[str] = None


class ActualizarRol(BaseModel):
    nombre: Optional[str] = None
    descripcion: Optional[str] = None
    permisos: Optional[dict] = None
    interfaz: Optional[list[str]] = None
    inicio: Optional[str] = None
