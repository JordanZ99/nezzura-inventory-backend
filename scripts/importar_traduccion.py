# ==============================================================================
# backend/scripts/importar_traduccion.py
# Importa (upsert) un JSON de traducción al catálogo público (migración 104).
#
# Uso (desde backend/):
#   python scripts/importar_traduccion.py --slug <slug> --idioma en \
#       --archivo traducciones/santafe/en.json
#   python scripts/importar_traduccion.py --titulo "Menú" --idioma en \
#       --archivo traducciones/santafe/en.json
#
# La tabla catalogo_traducciones es la fuente de verdad en producción; este
# script versiona el contenido en el repo y lo publica sin redeploy.
# ==============================================================================

import argparse
import json
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from database.conexion import inicializar_db, query  # noqa: E402
from database.catalogo_traducciones import guardar_traduccion  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Importar traducción de catálogo público")
    parser.add_argument("--slug", help="Slug público del catálogo")
    parser.add_argument("--titulo", help="Título del catálogo (alternativa al slug)")
    parser.add_argument("--idioma", required=True, help="Código de idioma (en, fr, pt…)")
    parser.add_argument("--archivo", required=True, help="Ruta al JSON de traducción")
    args = parser.parse_args()

    if not args.slug and not args.titulo:
        parser.error("Indica --slug o --titulo para identificar el catálogo")

    ruta = Path(args.archivo)
    if not ruta.is_absolute():
        ruta = (RAIZ / ruta).resolve()
    with ruta.open(encoding="utf-8") as f:
        contenido = json.load(f)
    if not isinstance(contenido, dict):
        print("El archivo debe contener un objeto JSON", file=sys.stderr)
        return 1

    # Asegura que la migración 104 esté aplicada (idempotente).
    inicializar_db()

    if args.slug:
        filas = query(
            "SELECT tenant_id, titulo FROM catalogo_config WHERE slug = %s",
            (args.slug,),
        )
    else:
        filas = query(
            "SELECT tenant_id, titulo FROM catalogo_config WHERE titulo = %s",
            (args.titulo,),
        )
    if not filas:
        print("No se encontró catálogo con ese slug/título", file=sys.stderr)
        return 1
    if len(filas) > 1:
        print("Hay más de un catálogo con ese título; usa --slug", file=sys.stderr)
        return 1

    fila = filas[0]
    guardar_traduccion(str(fila["tenant_id"]), args.idioma, contenido)
    print(f"OK: {args.idioma} publicado para «{fila['titulo']}» ({len(contenido)} bloques)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
