"""Las claves de los sitios que la piden con una ventanita del navegador (HTTP «basic»: Transmission, un router…).

Esa ventanita no es parte de la página y no se maneja con el control remoto. Con el sitio anotado en
~/.config/tele-cec/claves-sitios.json, tele-cec la contesta solo (y la usa para bajar el ícono):

    {"192.168.0.8:9091": {"user": "gaby", "password": "…"}}

El archivo tiene que ser solo del usuario (chmod 600): si otros lo pueden leer, no se usa. La clave va únicamente a
ese sitio (nombre y puerto exactos) y nunca a los registros, al celular ni a la dirección de la página.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
from pathlib import Path

log = logging.getLogger("actividades")

FILE = Path("~/.config/tele-cec/claves-sitios.json").expanduser()


def load() -> dict[str, tuple[str, str]]:
    """{"sitio:puerto": (usuario, clave)}. Se lee cada vez: un cambio vale sin reiniciar."""
    try:
        if FILE.stat().st_mode & 0o077:
            log.warning("Navegador: %s lo pueden leer otros usuarios (chmod 600): no lo uso", FILE)
            return {}
        raw = json.loads(FILE.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("Navegador: no pude leer %s (%s)", FILE, type(exc).__name__)
        return {}
    out = {}
    for host, c in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(c, dict) and c.get("user") is not None and c.get("password") is not None:
            out[str(host).strip().lower()] = (str(c["user"]), str(c["password"]))
    return out


def for_url(url: str) -> tuple[str, str] | None:
    """(usuario, clave) de esa dirección, o None."""
    try:
        p = urllib.parse.urlparse(str(url))
        host, port = (p.hostname or "").lower(), p.port
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not host:
        return None
    creds = load()
    usual = 443 if p.scheme == "https" else 80
    return creds.get(f"{host}:{port or usual}") or (creds.get(host) if port in (None, usual) else None)
