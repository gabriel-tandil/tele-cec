#!/usr/bin/env python3
"""Pruebas de settings.py: la configuración desde la TV y el celular (config-pantalla.toml, encima de config.toml).
Sin la Pi: todo en una carpeta temporal."""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tele_cec import config as config_mod  # noqa: E402
from tele_cec import settings  # noqa: E402
from tele_cec.system.power import IdleShutdown  # noqa: E402

results: list[tuple[bool, str]] = []


def check(cond: bool, text: str) -> None:
    results.append((bool(cond), text))
    print(f"  [{'OK ' if cond else 'MAL'}] {text}", flush=True)


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    user = tmp / "config.toml"
    user.write_text("# mi configuración, a mano\n[apps.fotos]\ndelay_s = 10   # comentario\n\n[power]\nenabled = true\n",
                    "utf-8")
    original = user.read_text("utf-8")
    cfg = config_mod.load(user)
    ctl = types.SimpleNamespace(cfg=cfg, _menu_timeout=0, _menu_columns=2, _sound_on=True, _key_echo=False)
    ctl.power = IdleShutdown(ctl, cfg.raw.get("power"))
    fotos = cfg.apps["fotos"]   # (como lo guarda PhotosActivity: el mismo diccionario)

    print("Listado")
    data = settings.listing(cfg)
    by = {it["key"]: it for it in data["items"]}
    check(data["file"] == str(user) and data["file_exists"] and data["mine"] == str(tmp / settings.FILE_NAME),
          f"dice dónde está el archivo completo y dónde se guarda lo de acá: {data['file']} · {data['mine']}")
    check(by["apps.fotos.delay_s"]["value"] == 10 and by["apps.fotos.delay_s"]["source"] == "archivo"
          and by["menu.columns"]["source"] == "defecto", "el valor de ahora y de dónde sale")
    check(not any("command" in k or k.startswith("keys.") for k in by), "nada de comandos ni teclas")

    print("Cambiar")
    r = settings.change(ctl, "apps.fotos.delay_s", 5)
    check(r["ok"] and fotos["delay_s"] == 5 and user.read_text("utf-8") == original,
          f"se aplica al momento y config.toml queda igual (con sus comentarios): {r}")
    check(config_mod.load(user).apps["fotos"]["delay_s"] == 5, "al volver a cargar, config-pantalla.toml tiene prioridad")
    r = settings.change(ctl, "power.idle_minutes", 60)
    check(ctl.power.idle == 3600 and not r.get("restart"), "el reposo toma el tiempo nuevo sin reiniciar")
    r = settings.change(ctl, "menu.columns", 3)
    check(ctl._menu_columns == 3, "el menú, también")
    check(not settings.change(ctl, "apps.fotos.delay_s", 7)["ok"] and fotos["delay_s"] == 5,
          "un valor que no es de la lista no se guarda")
    check(not settings.change(ctl, "power.command", ["rm"])["ok"], "una opción que no es de la lista, tampoco")
    r = settings.change(ctl, "power.enabled", False)
    check(r["restart"] and settings.listing(cfg)["restart"] == ["Reposo automático"],
          f"las que se aplican al arrancar piden reiniciar: {r['message']}")
    r = settings.change(ctl, "power.enabled", True)
    check(not r["restart"] and not settings.listing(cfg)["restart"], "si vuelve a como arrancó, ya no")

    print("Sacar el cambio")
    by = {it["key"]: it for it in settings.listing(cfg)["items"]}
    check(by["apps.fotos.delay_s"]["source"] == "aquí" and by["apps.fotos.delay_s"]["base"] == "10 s",
          "lo cambiado dice qué había en el archivo")
    sc = by["apps.fotos.index_scope"]
    check(sc["value"] == "coleccion" and sc["group"] == "Fotos" and not sc["restart"]
          and [c["value"] for c in sc["choices"]] == ["coleccion", "todas"],
          f"dónde se busca por texto y por lugar se elige desde la TV y el celular: {sc['text']}")
    from tele_cec.apps.photos import PhotosActivity
    pa = PhotosActivity(fotos)
    before = pa.places_in("/media/u/pendrive")
    r = settings.change(ctl, "apps.fotos.index_scope", "todas")
    check(r["ok"] and not r.get("restart") and not before and pa.index_all() and pa.places_in("/media/u/pendrive"),
          f"y se aplica al momento, sin reiniciar: {r['message']}")
    settings.change(ctl, "apps.fotos.index_scope", clear=True)
    check(not pa.index_all(), "sacar el cambio vuelve a «solo la colección»")
    settings.change(ctl, "apps.fotos.delay_s", clear=True)
    settings.change(ctl, "menu.columns", clear=True)
    check(fotos["delay_s"] == 10 and ctl._menu_columns == 2 and config_mod.load(user).apps["fotos"]["delay_s"] == 10,
          "vuelve lo del archivo (o el valor por defecto)")
    mine = (tmp / settings.FILE_NAME).read_text("utf-8")
    check("delay_s" not in mine and "[menu]" not in mine and "idle_minutes = 60" in mine,
          "y se borra de config-pantalla.toml (sin tablas vacías)")

    ok = sum(1 for c, _ in results if c)
    print(f"\n{ok}/{len(results)} verificaciones OK")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
