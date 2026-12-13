"""Configuración desde la TV y el celular: una lista elegida de opciones (no todo el archivo).

Lo que se cambia acá se guarda en config-pantalla.toml, al lado de config.toml, y se suma encima de él (tiene
prioridad): el archivo escrito a mano y sus comentarios no se tocan. «Sacar el cambio» lo borra de ese archivo y
vuelve a valer lo de config.toml (o el valor por defecto).

Solo opciones de elegir (sí/no o de una lista): nada de comandos, teclas ni selectores (esos, en el archivo). La
mayoría se aplica al momento (apply); las de restart=True, al reiniciar el servicio (la pantalla lo ofrece).
"""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config as config_mod

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

if TYPE_CHECKING:
    from .controller import Controller

log = logging.getLogger("tele")

FILE_NAME = "config-pantalla.toml"
GROUPS = ("Fotos", "Reposo automático", "Menú", "Celular", "Mantenimiento")


def _mins(n: int) -> str:
    return f"{n // 60} h" + (f" {n % 60} min" if n % 60 else "") if n >= 60 else f"{n} min"


def _yes(v: Any) -> str:
    return "sí" if v else "no"


# (clave, grupo, nombre, explicación, opciones [(valor, texto)] o None = sí/no, reiniciar)
_S: list[tuple[str, str, str, str, list[tuple[Any, str]] | None, bool]] = [
    ("apps.fotos.delay_s", "Fotos", "Segundos por foto", "Cuánto se ve cada foto en la presentación",
     [(n, f"{n} s") for n in (3, 5, 8, 10, 15, 20, 30, 60)], False),
    ("apps.fotos.names_level", "Fotos", "Qué nombres se muestran",
     "Con los nombres prendidos (CC): qué caras dicen quién es",
     [(0, "solo las confirmadas (✓)"), (1, "también las muy parecidas"), (2, "también las de «?»"),
      (3, "también las de «?» y «??»")], False),
    ("apps.fotos.show_location", "Fotos", "Globo si se sabe dónde se sacó",
     "Con la fecha en la esquina, un globo terráqueo si la foto tiene GPS", None, False),
    ("apps.fotos.show_filter", "Fotos", "Qué se mira, arriba a la izquierda",
     "Al empezar, el filtro y el orden arriba a la izquierda (hasta tocar una tecla)", None, False),
    ("apps.fotos.on_this_day", "Fotos", "«Un día como hoy»", "En Carpetas, las fotos de esta fecha en otros años",
     None, False),
    ("apps.fotos.today_shuffle", "Fotos", "«Un día como hoy» al azar",
     "Si no, del año más viejo al más nuevo", None, False),
    ("apps.fotos.map", "Fotos", "Mapa de dónde se sacó", "Con GPS: Azul dos veces muestra el mapa de OpenStreetMap", None, False),
    ("apps.fotos.search_results", "Fotos", "Fotos por búsqueda de texto",
     "Cuántas trae una búsqueda, de la más parecida a la menos", [(n, str(n)) for n in (40, 80, 150, 300)], False),
    ("apps.fotos.search_index", "Fotos", "Preparar la búsqueda de las fotos nuevas",
     "De fondo, solo con la TV sin usar", None, False),
    ("apps.fotos.places", "Fotos", "Leer dónde se sacó cada foto",
     "De fondo, para filtrar por lugar y armar los viajes", None, False),
    ("apps.fotos.index_scope", "Fotos", "Buscar por texto y por lugar en",
     "Solo en la colección (lo de afuera se saca al arrancar) o en todas las carpetas de Fotos",
     [("coleccion", "la colección"), ("todas", "todas las carpetas")], False),
    ("power.enabled", "Reposo automático", "Reposo automático", "Descansar sola cuando nadie la usa", None, True),
    ("power.mode", "Reposo automático", "Qué hace", "Reposo (vuelve con el control) o apagarse del todo",
     [("reposo", "reposo"), ("apagar", "apagarse")], True),
    ("power.idle_minutes", "Reposo automático", "Sin usar, después de",
     "Sin sonido ni teclas del control (una presentación sin música no cuenta)",
     [(n, _mins(n)) for n in (30, 60, 90, 120, 180, 240, 360)], False),
    ("power.menu_idle_minutes", "Reposo automático", "Con solo el menú, después de",
     "Sin nada abierto y sin tocar el menú",
     [(0, "como sin usar")] + [(n, _mins(n)) for n in (5, 10, 15, 30, 60)], False),
    ("power.tv_off_minutes", "Reposo automático", "Con la TV apagada, después de",
     "Si la TV avisó que se apagó", [(n, _mins(n)) for n in (5, 10, 15, 30, 60)], False),
    ("power.warn_seconds", "Reposo automático", "Aviso antes", "Cuenta regresiva en pantalla (una tecla la cancela)",
     [(n, f"{n} s") for n in (15, 30, 60, 120)], False),
    ("power.tv_standby", "Reposo automático", "Apagar también la TV", "Por HDMI-CEC", None, False),
    ("power.wake_on_tv", "Reposo automático", "Volver al prender la TV", "Sin cambiarle la entrada", None, False),
    ("power.resume_apps", "Reposo automático", "Al volver, reabrir lo que estaba",
     "Si no, aparece el menú", None, False),
    ("power.off_after_hours", "Reposo automático", "Apagarse del todo después de",
     "En reposo tanto tiempo seguido sin que nadie la despierte",
     [(0, "nunca"), (24, "1 día"), (48, "2 días"), (72, "3 días"), (168, "1 semana")], False),
    ("menu.columns", "Menú", "Columnas", "El menú de actividades en una, dos o tres columnas",
     [(1, "1"), (2, "2"), (3, "3")], False),
    ("menu.timeout_s", "Menú", "Se cierra solo después de", "Con algo abierto, si no se toca nada",
     [(0, "no se cierra solo")] + [(n, f"{n} s") for n in (5, 10, 20, 30, 60)], False),
    ("menu.open_on_start", "Menú", "Abierto al prender", "Al arrancar, el menú aparece abierto", None, False),
    ("menu.sound", "Menú", "Opción «Sonido»", "Al final del menú: por dónde sale el sonido y el volumen", None, False),
    ("web.volume_step", "Celular", "Paso del volumen", "Cuánto sube o baja cada toque",
     [(n, f"{n} %") for n in (2, 5, 10)], False),
    ("web.menu_qr", "Celular", "QR en el menú de la TV", "Para abrir esta página con la cámara del celular",
     None, False),
    ("web.qr_name", "Celular", "QR con el nombre de la Pi", "Sí: el nombre en la red (sirve aunque cambie la IP). "
     "No: la IP (si algún celular no abre la página con el nombre)", None, False),
    ("web.fullscreen_prompt", "Celular", "Pedir pantalla completa", "Al abrir la página, si estaba prendida",
     None, False),
    ("web.share_max_mb", "Celular", "Bajar fotos y videos hasta", "Lo que se ve en la TV, al celular",
     [(0, "no bajar"), (50, "50 MB"), (150, "150 MB"), (500, "500 MB")], False),
    ("feedback.key_echo", "Mantenimiento", "Mostrar cada tecla",
     "Un instante, arriba a la izquierda, cada tecla que llega del control", None, False),
]
SETTINGS = [{"key": k, "group": g, "name": n, "help": h, "choices": c, "restart": r} for k, g, n, h, c, r in _S]
BY_KEY = {s["key"]: s for s in SETTINGS}

_lock = threading.Lock()
_restart_from: dict[str, Any] = {}   # las de reiniciar ya cambiadas: con qué valor arrancó el servicio


def file_for(cfg: config_mod.Config) -> Path:
    return (cfg.path or config_mod.USER_CONFIG).parent / FILE_NAME


def _get(tbl: dict, key: str) -> Any:
    for part in key.split("."):
        if not isinstance(tbl, dict) or part not in tbl:
            return None
        tbl = tbl[part]
    return tbl


def _has(tbl: dict, key: str) -> bool:
    *head, last = key.split(".")
    for part in head:
        tbl = tbl.get(part) if isinstance(tbl, dict) else None
    return isinstance(tbl, dict) and last in tbl


def _set(tbl: dict, key: str, value: Any) -> None:
    *head, last = key.split(".")
    for part in head:
        tbl = tbl.setdefault(part, {})
    tbl[last] = value


def _del(tbl: dict, key: str) -> None:
    parts = key.split(".")
    chain = [tbl]
    for part in parts[:-1]:
        nxt = chain[-1].get(part)
        if not isinstance(nxt, dict):
            return
        chain.append(nxt)
    chain[-1].pop(parts[-1], None)
    for i in range(len(chain) - 1, 0, -1):   # sin tablas vacías
        if not chain[i]:
            chain[i - 1].pop(parts[i - 1], None)


def _read(path: Path) -> dict:
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _dump(tbl: dict) -> str:
    out = ["# Lo cambiado desde la TV o el celular (Configuración). Tiene prioridad sobre config.toml.",
           "# Se puede borrar: vuelve a valer lo de config.toml.", ""]

    def walk(t: dict, prefix: str) -> None:
        plain = {k: v for k, v in t.items() if not isinstance(v, dict)}
        if plain:
            if prefix:
                out.append(f"[{prefix}]")
            out.extend(f"{k} = {_toml_value(v)}" for k, v in plain.items())
            out.append("")
        for k, v in t.items():
            if isinstance(v, dict):
                walk(v, f"{prefix}.{k}" if prefix else k)
    walk(tbl, "")
    return "\n".join(out)


def _valid(s: dict, value: Any) -> Any:
    """El valor, ya del tipo de la opción; ValueError si no es uno de los posibles."""
    if s["choices"] is None:
        if isinstance(value, bool):
            return value
        raise ValueError("tiene que ser sí o no")
    for v, _t in s["choices"]:
        if value == v or str(value) == str(v):
            return v
    raise ValueError("no es una de las opciones")


def value_text(s: dict, value: Any) -> str:
    if s["choices"] is None:
        return _yes(value)
    return next((t for v, t in s["choices"] if v == value), str(value))


def listing(cfg: config_mod.Config) -> dict[str, Any]:
    """Las opciones con su valor de ahora y de dónde sale (cambiado acá, del archivo o por defecto)."""
    mine = _read(file_for(cfg))
    user = _read(cfg.path) if cfg.path else {}
    defaults = _read(config_mod.DEFAULTS_FILE)
    items = []
    for s in SETTINGS:
        k = s["key"]
        value = _get(cfg.raw, k)
        src = "aquí" if _has(mine, k) else "archivo" if _has(user, k) else "defecto"
        base = _get(user, k) if _has(user, k) else _get(defaults, k)
        if s["choices"] is not None and not any(v == value for v, _t in s["choices"]):   # (un valor a mano)
            choices = [*s["choices"], (value, str(value))]
        else:
            choices = s["choices"]
        items.append({"key": k, "group": s["group"], "name": s["name"], "help": s["help"], "value": value,
                      "text": value_text({**s, "choices": choices}, value), "source": src,
                      "base": value_text(s, base) if src == "aquí" else "",
                      "base_from": "archivo" if _has(user, k) else "defecto",
                      "choices": None if choices is None else [{"value": v, "text": t} for v, t in choices],
                      "restart": s["restart"], "pending": k in _restart_from})
    return {"items": items, "groups": list(GROUPS), "file": str(cfg.path or config_mod.USER_CONFIG),
            "file_exists": bool(cfg.path), "mine": str(file_for(cfg)), "defaults": str(config_mod.DEFAULTS_FILE),
            "restart": [BY_KEY[k]["name"] for k in _restart_from]}


def change(ctl: Controller, key: str, value: Any = None, clear: bool = False) -> dict[str, Any]:
    """Cambia una opción (o, con clear, saca el cambio) y la aplica. {"ok", "message"}."""
    cfg = ctl.cfg
    s = BY_KEY.get(key)
    if s is None:
        return {"ok": False, "message": "Esa opción no se puede cambiar desde acá"}
    with _lock:
        path = file_for(cfg)
        mine = _read(path)
        old = _get(cfg.raw, key)
        if clear:
            _del(mine, key)
            user = _read(cfg.path) if cfg.path else {}
            new = _get(user, key) if _has(user, key) else _get(_read(config_mod.DEFAULTS_FILE), key)
        else:
            try:
                new = _valid(s, value)
            except ValueError as exc:
                return {"ok": False, "message": f"{s['name']}: {exc}"}
            _set(mine, key, new)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(_dump(mine), "utf-8")
            tmp.replace(path)
        except OSError as exc:
            log.warning("Configuración: no pude guardar %s (%s)", path, exc)
            return {"ok": False, "message": "No se pudo guardar"}
        if new is None:
            _del(cfg.raw, key)
        else:
            _set(cfg.raw, key, new)
        if s["restart"]:
            start = _restart_from.setdefault(key, old)
            if start == new:
                _restart_from.pop(key, None)
    apply(ctl)
    log.info("Configuración: %s = %s%s", key, _toml_value(new), " (sacado el cambio)" if clear else "")
    msg = f"{s['name']}: {value_text(s, new)}"
    if s["restart"] and key in _restart_from:
        msg += " · se aplica al reiniciar"
    return {"ok": True, "message": msg, "restart": key in _restart_from}


def apply(ctl: Controller) -> None:
    """Lo que el servicio guardó al arrancar, otra vez desde la configuración (lo demás se lee cada vez)."""
    cfg = ctl.cfg
    try:
        ctl.power.configure(cfg.raw.get("power") or {})
    except AttributeError:
        pass
    m = cfg.menu
    ctl._menu_timeout = float(m.get("timeout_s", 10) or 0)
    ctl._menu_columns = max(1, min(int(m.get("columns", 2) or 1), 3))
    ctl._sound_on = bool(m.get("sound", True))
    ctl._key_echo = bool((cfg.raw.get("feedback") or {}).get("key_echo", False))
    web = getattr(ctl, "web_remote", None)
    if web is not None:
        web.configure(cfg.raw.get("web") or {})


def restart_service() -> bool:
    """Reiniciar tele-cec (systemd lo vuelve a levantar): para las opciones que se aplican al arrancar."""
    log.info("Configuración: reinicio el servicio para aplicar %s", ", ".join(_restart_from) or "los cambios")
    try:
        subprocess.Popen(["systemctl", "--user", "restart", "tele-cec"], start_new_session=True,  # noqa: S607
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError as exc:
        log.warning("Configuración: no pude reiniciar (%s)", exc)
        return False
