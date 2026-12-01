"""Los íconos del tema del sistema (carpeta, play, video…) para el celular: los mismos que dibuja el panel de la TV.

El panel los pide a GTK por nombre («folder», «media-playback-start»); acá se buscan los archivos igual que GTK,
sin cargar GTK: el tema configurado, los que hereda, y al final hicolor y Adwaita.
"""

from __future__ import annotations

import configparser
import functools
import os
import re
import subprocess
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,60}$")
# El celular las muestra a ~40 px (el doble en pantallas densas): primero los tamaños cercanos a 96
SIZES = ("96x96", "128x128", "80x80", "64x64", "160x160", "192x192", "256x256", "48x48", "scalable",
         "512x512", "40x40", "32x32")


def _bases() -> list[Path]:
    home = Path.home()
    data = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    return [home / ".icons", home / ".local/share/icons"] + [Path(d) / "icons" for d in data.split(":") if d]


@functools.lru_cache(maxsize=1)
def theme_name() -> str:
    """El tema de íconos de GTK: settings.ini del usuario, si no gsettings, si no Adwaita."""
    ini = Path.home() / ".config/gtk-3.0/settings.ini"
    try:
        cp = configparser.ConfigParser()
        cp.read(ini)
        name = cp.get("Settings", "gtk-icon-theme-name", fallback="").strip()
        if name:
            return name
    except (OSError, configparser.Error):
        pass
    try:
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"],
                             capture_output=True, text=True, timeout=3).stdout.strip().strip("'\"")
        if out:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return "Adwaita"


def _theme_dirs(name: str) -> list[Path]:
    return [b / name for b in _bases() if (b / name).is_dir()]


@functools.lru_cache(maxsize=1)
def themes() -> tuple[str, ...]:
    """El tema y los que hereda (Inherits=), en orden, y después hicolor y Adwaita."""
    out: list[str] = []
    todo = [theme_name()]
    while todo:
        name = todo.pop(0)
        if name in out or not _theme_dirs(name):
            continue
        out.append(name)
        for d in _theme_dirs(name):
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                cp.read(d / "index.theme")
                todo += [t.strip() for t in cp.get("Icon Theme", "Inherits", fallback="").split(",") if t.strip()]
            except (OSError, configparser.Error):
                pass
    for extra in ("hicolor", "Adwaita"):
        if extra not in out and _theme_dirs(extra):
            out.append(extra)
    return tuple(out)


@functools.lru_cache(maxsize=64)
def find(name: str) -> Path | None:
    """El archivo del ícono `name` (PNG o SVG), o None si no está o el nombre no es válido."""
    if not NAME_RE.match(name or "") or ".." in name:
        return None
    for theme in themes():
        for d in _theme_dirs(theme):
            for size in SIZES:
                sd = d / size
                if not sd.is_dir():
                    continue
                for ext in (".png", ".svg"):
                    hits = sorted(sd.glob(f"*/{name}{ext}"))
                    if hits:
                        return hits[0]
    return None


def url(name: str) -> str:
    """La dirección del ícono para el celular, o "" si el tema no lo tiene."""
    return f"/icons/tema/{name}" if find(name) else ""
