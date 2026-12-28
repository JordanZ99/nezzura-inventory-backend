# ==============================================================================
# backend/scripts/limpiar_huerfanos.py
# Detección y limpieza de fotos HUÉRFANAS (migración 071 + limpieza legacy 113).
#
# Dos universos distintos, ambos con dry-run por defecto:
#
#   1. LEDGER (siempre se revisa): subidas activas en storage_eventos cuya URL
#      ya NO se referencia en NINGUNA tabla de NINGÚN tenant (producto,
#      galería, variación, logo, banner/hero/fondo/portada o el JSONB de
#      catalogo_publicado). Siguen costando dinero en Cloudinary aunque nadie
#      las vea.
#
#   2. LEGACY (con --cloudinary): assets que existen en las carpetas de la app
#      en Cloudinary pero que NO están referenciados en la BD y tampoco en el
#      ledger (quedaron de versiones anteriores del medidor o de borrados que
#      fallaron en silencio). Se cruzan por public_id contra TODAS las URLs
#      referenciadas, solo dentro de las carpetas permitidas (allowlist) y con
#      antigüedad mínima. Los assets raíz/compartidos (presets, logos de la
#      portada del SaaS) quedan fuera de la allowlist y no se tocan.
#
# Red de seguridad: solo se destruyen candidatos con más de N días (default 7)
# para no tocar una subida EN CURSO que todavía no se ha guardado.
#
# La destrucción pasa SIEMPRE por borrar_imagen_cloudinary: verifica
# referencias globales, y la cuota del ledger solo se libera cuando Cloudinary
# confirma 'ok' o 'not_found'. Si el destroy falla, NO se libera cuota.
#
# Uso (desde backend/):
#   python -m scripts.limpiar_huerfanos                       # dry-run ledger
#   python -m scripts.limpiar_huerfanos --cloudinary          # dry-run ledger + legacy
#   python -m scripts.limpiar_huerfanos --apply               # destruye ledger (+7d)
#   python -m scripts.limpiar_huerfanos --cloudinary --apply  # destruye ambos
#   python -m scripts.limpiar_huerfanos --apply --dias 14
# ==============================================================================

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

# Permitir importar database.* corriendo desde backend/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database.almacenamiento import detectar_huerfanos, urls_referenciadas  # noqa: E402
from database.imagenes import _extraer_public_id, borrar_imagen_cloudinary  # noqa: E402

MB = 1024 * 1024

# Solo carpetas propias de la app. Cualquier asset fuera de aquí (p. ej.
# "Nezzura_logo_ByN_..." en la raíz, presets o logos compartidos) se protege.
PREFIJOS_PERMITIDOS = (
    "productos/",
    "variaciones/",
    "branding/",
    "catalogo_publicado/",
)


def _parsear_fecha(valor) -> datetime | None:
    if not valor:
        return None
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)
    try:
        texto = str(valor).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(texto)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _norm_pid(public_id: str) -> str:
    return unquote((public_id or "").strip())


def _public_ids_referenciados() -> set[str]:
    """public_ids de todas las URLs de Cloudinary referenciadas en la BD."""
    pids: set[str] = set()
    for url in urls_referenciadas(None):
        pid = _extraer_public_id(url)
        if pid:
            pids.add(_norm_pid(pid))
    return pids


def _listar_assets_cloudinary(prefijos: tuple[str, ...]) -> list[dict]:
    """Lista todos los assets de imagen (originales) en las carpetas dadas."""
    import cloudinary.api

    vistos: dict[str, dict] = {}
    for prefix in prefijos:
        cursor = None
        while True:
            kwargs = {
                "type": "upload",
                "resource_type": "image",
                "prefix": prefix,
                "max_results": 500,
            }
            if cursor:
                kwargs["next_cursor"] = cursor
            res = cloudinary.api.resources(**kwargs)
            for asset in res.get("resources", []):
                pid = asset.get("public_id") or ""
                if pid:
                    vistos[pid] = asset
            cursor = res.get("next_cursor")
            if not cursor:
                break
    return list(vistos.values())


def detectar_huerfanos_cloudinary(
    dias: int,
    prefijos: tuple[str, ...] = PREFIJOS_PERMITIDOS,
    excluir_public_ids: set[str] | None = None,
) -> tuple[list[dict], dict]:
    """Candidatos legacy en Cloudinary: no referenciados en BD, allowlist y +dias."""
    ahora = datetime.now(timezone.utc)
    ref_pids = _public_ids_referenciados()
    excluir = {_norm_pid(p) for p in (excluir_public_ids or set())}
    assets = _listar_assets_cloudinary(prefijos)

    stats = {
        "total": len(assets),
        "referenciados": 0,
        "recientes": 0,
        "fuera_allowlist": 0,
        "en_ledger": 0,
        "sin_fecha": 0,
    }
    candidatos: list[dict] = []
    for asset in assets:
        pid = asset.get("public_id") or ""
        if not any(pid.startswith(p) for p in prefijos):
            stats["fuera_allowlist"] += 1
            continue
        if _norm_pid(pid) in ref_pids:
            stats["referenciados"] += 1
            continue
        if _norm_pid(pid) in excluir:
            stats["en_ledger"] += 1
            continue
        creado = _parsear_fecha(asset.get("created_at"))
        if not creado:
            stats["sin_fecha"] += 1
            continue
        edad = (ahora - creado).days
        if edad < dias:
            stats["recientes"] += 1
            continue
        url = asset.get("secure_url") or asset.get("url") or ""
        if not url:
            continue
        candidatos.append({
            "public_id": pid,
            "url": url,
            "bytes": int(asset.get("bytes") or 0),
            "creado_en": creado,
            "dias": edad,
        })
    candidatos.sort(key=lambda c: c["bytes"], reverse=True)
    return candidatos, stats


def _imprimir_ledger(huerfanos: list[dict], dias_min: int) -> list[dict]:
    """Imprime los huérfanos del ledger y devuelve los que cumplen antigüedad."""
    ahora = datetime.now(timezone.utc)
    listos: list[dict] = []
    print(f"── Huérfanos del ledger: {len(huerfanos)} "
          f"({sum(int(h['bytes'] or 0) for h in huerfanos) / MB:.1f} MB en el medidor)\n")
    for h in huerfanos:
        creado = _parsear_fecha(h.get("creado_en"))
        dias = (ahora - creado).days if creado else -1
        viejo = dias >= dias_min
        if viejo:
            listos.append(h)
        print(f"  [{str(h['tenant_id'])[:8]}…] {h['url'][:90]}")
        print(f"      {int(h['bytes'] or 0) / MB:.1f} MB · subida hace {dias} día(s) · "
              f"{'DESTRUIBLE' if viejo else 'aún muy reciente, se conserva'}")
    return listos


def _imprimir_legacy(candidatos: list[dict], stats: dict) -> None:
    print(f"\n── Assets legacy en Cloudinary (fuera del ledger): "
          f"{len(candidatos)} candidato(s) "
          f"({sum(c['bytes'] for c in candidatos) / MB:.1f} MB)\n")
    print(f"   Revisados: {stats['total']} · referenciados en BD: {stats['referenciados']} · "
          f"recientes (<días): {stats['recientes']} · ya en ledger: {stats['en_ledger']} · "
          f"fuera de allowlist: {stats['fuera_allowlist']} · sin fecha: {stats['sin_fecha']}")
    for c in candidatos:
        print(f"  {c['public_id'][:90]}")
        print(f"      {c['bytes'] / MB:.1f} MB · creado hace {c['dias']} día(s) · "
              f"{c['creado_en'].date().isoformat()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Detección/limpieza de fotos huérfanas")
    parser.add_argument("--apply", action="store_true",
                        help="Destruye las huérfanas (por defecto es dry-run)")
    parser.add_argument("--dias", type=int, default=7,
                        help="Antigüedad mínima en días para destruir (default 7)")
    parser.add_argument("--tenant", help="Limita el ledger a un tenant (uuid)")
    parser.add_argument("--cloudinary", action="store_true",
                        help="Escanea también assets legacy de Cloudinary fuera del ledger")
    parser.add_argument("--prefijos", default=",".join(PREFIJOS_PERMITIDOS),
                        help="Carpetas permitidas para la limpieza legacy, separadas por coma")
    args = parser.parse_args()

    huerfanos = detectar_huerfanos(args.tenant)
    listos_ledger: list[dict] = []
    if huerfanos:
        listos_ledger = _imprimir_ledger(huerfanos, args.dias)
    else:
        print("Sin huérfanos en el ledger: todas las subidas activas están referenciadas. [OK]")

    candidatos_legacy: list[dict] = []
    stats_legacy: dict = {}
    if args.cloudinary:
        if args.tenant:
            print("\n(--tenant limita solo el ledger; se omite el escaneo legacy de toda la cuenta.)")
        else:
            prefijos = tuple(
                p.strip() if p.strip().endswith("/") else p.strip() + "/"
                for p in args.prefijos.split(",")
                if p.strip()
            )
            try:
                excluir = {
                    _norm_pid(_extraer_public_id(h["url"]) or "")
                    for h in huerfanos
                }
                candidatos_legacy, stats_legacy = detectar_huerfanos_cloudinary(
                    args.dias, prefijos, excluir,
                )
                _imprimir_legacy(candidatos_legacy, stats_legacy)
            except Exception as e:
                print(f"\n⚠️ No se pudo escanear Cloudinary (se omite la limpieza legacy): {e}")

    if not args.apply:
        print("\n(Dry-run: no se destruyó nada. Pasa --apply para limpiar.)")
        if not args.cloudinary:
            print("(Usa --cloudinary para escanear también assets legacy fuera del ledger.)")
        return

    # ── Ledger: destroy real; la cuota solo se libera si Cloudinary confirma ──
    destruidos_ledger = 0
    fallidos_ledger = 0
    bytes_ledger = 0
    for h in listos_ledger:
        res = borrar_imagen_cloudinary(h["url"])
        if res.get("ok"):
            destruidos_ledger += 1
            bytes_ledger += int(h["bytes"] or 0)
        else:
            fallidos_ledger += 1
            print(f"  ⚠️ No se pudo destruir {h['url'][:90]} "
                  f"({res.get('estado')}: {res.get('mensaje')}) · la cuota NO se liberó")

    # ── Legacy: se re-verifica cada URL contra referencias globales ──
    destruidos_legacy = 0
    fallidos_legacy = 0
    bytes_legacy = 0
    for c in candidatos_legacy:
        res = borrar_imagen_cloudinary(c["url"])
        if res.get("ok"):
            destruidos_legacy += 1
            bytes_legacy += int(c["bytes"] or 0)
        else:
            fallidos_legacy += 1
            print(f"  ⚠️ No se pudo destruir {c['public_id']} "
                  f"({res.get('estado')}: {res.get('mensaje')})")

    print(f"\n[OK] Ledger: {destruidos_ledger} destruidos, {fallidos_ledger} fallidos, "
          f"{bytes_ledger / MB:.1f} MB liberados del medidor.")
    if args.cloudinary and not args.tenant:
        print(f"[OK] Legacy: {destruidos_legacy} destruidos, {fallidos_legacy} fallidos, "
              f"{bytes_legacy / MB:.1f} MB liberados de Cloudinary.")


if __name__ == "__main__":
    main()
