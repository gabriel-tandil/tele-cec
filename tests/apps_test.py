#!/usr/bin/env python3
"""Prueba del menú de actividades (Netflix, Tidal, Videos, Fotos) con navegador, High Tide, VLC, feh y
panel simulados.

No abre nada: verifica qué hace cada tecla según qué actividad está abierta y si el menú está abierto.

    python3 tests/apps_test.py
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tele_cec import apps as activities_mod  # noqa: E402
from tele_cec import config as config_mod  # noqa: E402
from tele_cec.system import keyboard as keyboard_mod  # noqa: E402
from tele_cec.controller import Controller  # noqa: E402
from tele_cec.keys import key_name, parse_key  # noqa: E402
from tele_cec.system import audio as _audio_guard  # noqa: E402

# Las pruebas no tocan el sonido de la máquina donde corren: sin PipeWire, salvo donde una prueba lo simula.
_audio_guard.available = lambda: False  # type: ignore[assignment]

results: list[tuple[bool, str]] = []


def check(cond: bool, text: str) -> None:
    results.append((bool(cond), text))
    print(f"  [{'OK ' if cond else 'MAL'}] {text}", flush=True)


class FakePage:
    """Pestaña de Netflix simulada: responde a window.__nfx.cmd(...)."""

    def __init__(self, log: list[str]):
        self.log = log
        self.closed = asyncio.Event()
        self.url = "https://www.netflix.com/browse"
        self.ctx = "browse"

    async def evaluate(self, expr: str, timeout: float = 10.0):
        m = re.search(r'cmd\("([a-zA-Z]+)"', expr)
        name = m.group(1) if m else "?"
        self.log.append(f"js:{name}")
        if name == "ctx":
            return {"ctx": self.ctx, "url": self.url}
        return {}

    async def bring_to_front(self) -> None:
        pass

    async def navigate(self, url: str) -> None:
        self.log.append(f"navigate:{url}")
        self.url = url
        if "ProfilesGate" in url:
            self.ctx = "profiles"
        elif "/watch/" in url:
            self.ctx = "player"

    async def close(self) -> None:
        self.closed.set()


class FakeBrowser:
    name = "Firefox"
    port = 9222
    firefox = True
    pending_url = None

    def __init__(self, log: list[str]):
        self.log = log
        self.is_alive = False
        self.ctl: Controller | None = None

    async def alive(self) -> bool:
        return self.is_alive

    def can_autolaunch(self) -> bool:
        return True

    async def launch(self, url=None) -> bool:
        self.log.append("browser:launch")
        self.is_alive = True
        # Lo que haría browser_loop al conectarse.
        self.ctl.page = FakePage(self.log)
        self.ctl.connected.set()
        return True

    async def close(self, timeout: float = 30.0) -> bool:
        self.log.append("browser:close")
        self.is_alive = False
        if self.ctl.page:
            await self.ctl.page.close()
        self.ctl.page = None
        self.ctl.connected.clear()
        return True


class FakeMusic:
    resume_on_open = True
    start_in_nav = False  # los tests de abajo arrancan en controles; el arranque en navegación se prueba aparte

    def __init__(self, log: list[str]):
        self.log = log
        self.on = False
        self.can_resume = True

    def installed(self) -> bool:
        return True

    def running(self) -> bool:
        return self.on

    def pids(self, fresh: bool = False) -> list[int]:
        return [self.launches] if self.on else []

    async def launch(self) -> bool:
        self.log.append("music:launch")
        self.on = True
        self.launches = getattr(self, "launches", 0) + 1
        return True

    async def resume(self) -> bool:
        self.log.append("music:resume")
        return self.can_resume

    def saved_index(self) -> int:
        return 11

    async def quit(self, timeout: float = 15.0) -> None:
        self.log.append("music:quit")
        self.on = False

    async def ctl(self, *args: str) -> bool:
        self.log.append("mpris:" + " ".join(args))
        return True

    state = "Playing"

    async def status(self) -> dict:
        if not self.state:
            return {"status": "Stopped"}
        return {"status": self.state, "title": "Volver a Volver", "artist": "Gabo Ferro"}

    async def details(self) -> dict:
        return {"status": "Paused", "title": "Volver a Volver", "artist": "Gabo Ferro", "album": "Mancha de Rolando",
                "position": "1:02", "length": "3:40"}

    back_reply = "ok"  # «no»: High Tide en su primera pantalla, sin a dónde volver

    async def command(self, line: str, timeout: float = 10.0, wait: float = 0.0) -> str:
        self.log.append(f"music:cmd:{line}")
        return self.back_reply if line == "back" else "ok"

    async def volume(self, sign: str) -> bool:
        self.log.append(f"mpris:volume{sign}")
        return True

    async def seek(self, seconds: int) -> bool:
        self.log.append(f"mpris:seek{seconds:+d}")
        return True

    async def key(self, name: str) -> bool:
        self.log.append(f"wtype:{name}")
        return True

    async def press_button(self, names) -> bool:
        self.log.append(f"boton:{names[0]}")
        return True

    # Canal de control del parche: channel=False simula High Tide sin él (respaldo por la cuenta propia).
    channel = False
    page = "home"

    async def go(self, page: str) -> bool:
        self.log.append(f"go:{page}")
        return True

    async def like(self) -> bool:
        self.log.append("like")
        return True

    async def shuffle(self) -> bool:
        self.log.append("shuffle")
        return True

    async def cycle(self):
        if not self.channel:
            return None
        self.page = {"my_tracks": "collection", "collection": "home"}.get(self.page, "my_tracks")
        self.log.append(f"cycle:{self.page}")
        return self.page

    async def move(self, direction: str) -> bool:
        self.log.append(f"move:{direction}")
        return True

    async def tab(self, back: bool = False) -> bool:
        self.log.append("tab:back" if back else "tab")
        return True

    async def toggle_lyrics(self) -> bool:
        self.log.append("letras")
        return True

    async def stop_nav(self) -> None:
        self.log.append("nav:stop")

    async def my_tracks(self, start: int = 0) -> bool:
        self.log.append("music:my_tracks" + (f"@{start}" if start else ""))
        return True


class FakeOverlay:
    """Panel del menú simulado: anota lo que se le pide."""

    error = ""

    def __init__(self, log: list[str]):
        self.log = log
        self.visible = False
        self.items: list[dict] = []
        self.sel = -1
        self.busy_on = False  # como el panel de verdad: con «Abriendo…» a la vista, los avisos no se ven

    _page = None

    def page(self):
        return self._page

    async def page_again(self, page, selected, hint=None) -> bool:
        op, kw = page
        kw = {**kw, **({"selected": selected} if op == "show" else {}), **({} if hint is None else {"hint": hint})}
        return await getattr(self, op)(**kw)

    async def show(self, items, selected, title="Actividades", hint="", numbers=True, columns=1, chip=False,
                   qr=None, typing=False) -> bool:
        self._page = ("show", dict(items=items, selected=selected, title=title, hint=hint, numbers=numbers,
                                   columns=columns, chip=chip, qr=qr, typing=typing))
        self.items, self.sel, self.visible, self.columns, self.qr = items, selected, True, columns, qr
        self.typing = typing
        self.hint, self.title = hint, title
        self.numbers = numbers
        self.busy_on = False
        self.log.append(f"ov:show:{selected}")
        return True

    async def dates(self, title, fields, selected, what, count, hint, can_go=True, is_msg=False) -> bool:
        self._page = ("dates", dict(title=title, fields=fields, selected=selected, what=what, count=count, hint=hint,
                                    can_go=can_go, is_msg=is_msg))
        self.dates_shown = {"title": title, "fields": fields, "selected": selected, "what": what, "count": count,
                            "hint": hint, "can_go": can_go}
        self.visible, self.busy_on = True, False
        self.log.append("ov:dates")
        return True

    async def help(self, title, rows, top, page, hint, ms=0) -> bool:
        self.help_rows, self.busy_on = rows, False
        self.log.append(f"ov:help:{title}")
        return True

    async def select(self, index: int, chip: bool = False) -> bool:
        self.sel, self.chip = index, chip
        self.log.append(f"ov:select:{index}" + (":chip" if chip else ""))
        return True

    async def image(self, title, path, lines, status="", hint="", size=9) -> bool:
        self._page = ("image", dict(title=title, path=path, lines=lines, status=status, hint=hint, size=size))
        self.title, self.image_path, self.status_text = title, path, status
        self.image_lines, self.hint = list(lines), hint
        self.busy_on = False
        self.log.append(f"ov:image:{title}")
        return True

    async def status(self, text: str) -> bool:
        self.status_text = text
        self.log.append(f"ov:status:{text}")
        return True

    async def level(self, index: int, item: dict) -> bool:
        self.items[index] = item
        self.log.append(f"ov:level:{index}:{item.get('level')}" + (":mute" if item.get("muted") else ""))
        return True

    async def badge(self, index: int, text: str) -> bool:
        if 0 <= index < len(self.items):
            self.items[index] = {**self.items[index], "badge": text}
        self.log.append(f"ov:badge:{index}:{text}")
        return True

    backdrop_on = False

    async def backdrop(self, on: bool) -> bool:
        if on != self.backdrop_on:
            self.log.append(f"ov:backdrop:{'on' if on else 'off'}")
        self.backdrop_on = on
        return True

    async def busy(self, text: str) -> bool:
        self.busy_on = True
        self.log.append(f"ov:busy:{text}")
        return True

    async def toast(self, text: str, ms: int = 2000) -> bool:
        self.log.append(f"ov:toast-tapado:{text}" if self.busy_on else f"ov:toast:{text}")
        return True

    async def hide(self) -> bool:
        self.visible = self.busy_on = False
        self.log.append("ov:hide")
        return True

    async def close(self) -> None:
        pass


class FakeMpris:
    def __init__(self, log: list[str], name: str):
        self.log, self.name = log, name

    async def ctl(self, *args: str) -> bool:
        self.log.append(f"{self.name}:" + " ".join(args))
        return True

    async def volume(self, sign: str) -> bool:
        self.log.append(f"{self.name}:volume{sign}")
        return True

    async def seek(self, seconds: int) -> bool:
        self.log.append(f"{self.name}:seek{seconds:+d}")
        return True

    async def quit(self) -> bool:
        return True


class FakeProcMixin:
    """Actividad de proceso simulada (VLC o feh)."""

    def setup(self, log: list[str]) -> None:
        self.log = log
        self.on = False
        self.content = True

    def installed(self) -> bool:
        return True

    def running(self) -> bool:
        return self.on

    def source(self):
        return ("Pendrive TEST", True) if self.content else (self.empty_text, False)

    async def open(self, folder=None, mode=None, start=None) -> bool:
        self.log.append(f"{self.id}:open" + (f":{Path(folder).name}" if folder else "")
                        + (f":{mode}" if mode and mode != "photos" else "") + (f":desde:{Path(start).name}" if start else ""))
        self.on = True
        if mode:
            self.mode = mode
        if hasattr(self, "reset_view"):  # como el real: abrir Fotos empieza sin zoom
            self.reset_view()
        if folder:
            self.current_folder = Path(folder)
        return True

    async def close(self) -> None:
        self.log.append(f"{self.id}:close")
        self.on = False


class FakePlayerMixin:
    """Videos o Música (mpv) simulados: lo que se le pide queda en el registro como «mpv:…»."""

    async def play_pause(self) -> bool:
        self.log.append("mpv:ok")
        return True

    async def set_pause(self, on: bool) -> bool:
        self.log.append(f"mpv:pause={on}")
        return True

    async def pause(self) -> None:
        self.log.append("mpv:pause")

    async def seek(self, seconds: int) -> bool:
        self.log.append(f"mpv:seek{seconds:+d}")
        return True

    async def info(self) -> str:
        self.log.append("mpv:info")
        return "Obsession\n1:02 de 1:40:00\nVideo 1 de 3"

    async def next(self) -> bool:
        self.log.append("mpv:next")
        return True

    async def previous(self) -> bool:
        self.log.append("mpv:previous")
        return True

    async def volume(self, sign: str):
        self.log.append(f"mpv:volume{sign}")
        return 55

    async def osd(self, message, *args) -> bool:
        self.log.append("mpv:osd:" + " ".join([message, *map(str, args)]).strip())
        return True

    scrub = True  # buscando con ◀ ▶ (Atrás deja de buscar); False: Atrás cierra

    async def scrubbing(self) -> bool:
        return self.scrub

    async def toggle_shuffle(self) -> bool:
        self.log.append("mpv:shuffle")
        self.shuffled = not getattr(self, "shuffled", False)
        return self.shuffled

    async def cycle_loop(self) -> str:
        self.log.append("mpv:loop")
        self.looping = {"none": "playlist", "playlist": "track", "track": "none"}[getattr(self, "looping", "none")]
        return self.looping

    async def cycle(self, kind: str) -> str:
        self.log.append(f"mpv:{kind}")
        return {"sub": "Español", "audio": "Inglés", "aspect": "4:3"}[kind]

    async def playback(self) -> str:
        return "Playing" if self.on else ""


class FakeVideos(FakePlayerMixin, FakeProcMixin, activities_mod.VideosActivity):
    # Como un `command` propio: OK abre de una y en las carpetas se reproduce la carpeta (el de verdad se prueba en
    # «OK sobre Videos y Música: la carpeta predeterminada»).
    browse_on_ok = False
    pick_files = False

    def __init__(self, log: list[str]):
        activities_mod.VideosActivity.__init__(self, {})
        self.setup(log)
        self.mpris = FakeMpris(log, "mpv")


class FakeMusicLocal(FakePlayerMixin, FakeProcMixin, activities_mod.MusicActivity):
    browse_on_ok = False
    pick_files = False

    def __init__(self, log: list[str]):
        activities_mod.MusicActivity.__init__(self, {})
        self.setup(log)


class FakePhotos(FakeProcMixin, activities_mod.PhotosActivity):
    def __init__(self, log: list[str]):
        activities_mod.PhotosActivity.__init__(self, {"viewer": "feh"})  # las teclas a feh (mpv se prueba aparte)
        self.setup(log)

    async def next(self) -> bool:
        self.log.append("feh:next")
        return True

    async def previous(self) -> bool:
        self.log.append("feh:previous")
        return True

    async def key(self, name: str) -> bool:
        self.log.append(f"feh:{name}")
        return True

    async def photo_info(self):
        base = self.current_folder or Path("/mnt/fotos-red")
        return {"path": str(base / "2017" / "07" / "IMG_0001.jpg"), "index": 12, "total": 49403}


def help_rows(ctl, ctx):
    from tele_cec.ui import help as help_mod
    return help_mod.rows(ctl.cfg, ctx)


# Programas que las pruebas solo necesitan que «estén» (nunca se abren de verdad: se simulan). En la Pi están; en
# otra máquina (o en una corrida automática) faltan, y sin ellos Fotos deja afuera los videos y el Navegador no
# arranca: muchas pruebas fallaban sin que hubiera nada roto.
NEEDED_PROGRAMS = ("mpv", "firefox")


def stub_missing_programs(bin_dir: Path) -> None:
    """Para cada programa de NEEDED_PROGRAMS que no esté, uno de mentira (no hace nada) adelante en el PATH."""
    missing = [name for name in NEEDED_PROGRAMS if not shutil.which(name)]
    if not missing:
        return
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in missing:
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    print(f"(no están {', '.join(missing)}: uso unos de mentira para las pruebas)")


async def main() -> int:
    from tele_cec.controller import activities as ctl_activities
    ctl_activities.FOTOS_REMINDER_S = 0.0  # el aviso del modo de Fotos, sin esperar en las pruebas
    tmp = Path(tempfile.mkdtemp(prefix="nfx-apps-"))
    stub_missing_programs(tmp / "bin")
    from tele_cec.apps import fileinfo as fileinfo_mod
    fileinfo_mod._video_info = fileinfo_mod.VideoInfo(tmp / "videos-info.json")  # no tocar el de verdad
    from tele_cec.apps import resume as resume_mod
    resume_mod.WATCH_DIR = tmp / "videos-seguir"  # Seguir viendo: tampoco
    from tele_cec.apps import photodates as photodates_mod
    photodates_mod._dates = photodates_mod.PhotoDates(tmp / "fotos-fechas.json")  # las fechas de las fotos: tampoco
    photodates_mod._dates.pause_s = 0.0  # sin la pausa entre fotos (en la Pi va de a poco)
    from tele_cec.apps import photoplaces as photoplaces_mod, placenames as placenames_mod
    photoplaces_mod._places = photoplaces_mod.PhotoPlaces(tmp / "fotos-lugares.json")  # las ubicaciones: tampoco
    photoplaces_mod._places.pause_s = 0.0
    placenames_mod._names = placenames_mod.PlaceNames(tmp / "ciudades.tsv", url="http://127.0.0.1:9/no")  # sin internet
    from tele_cec.apps import photos as photos_main
    photos_main.DATA_DIR = tmp / "datos"  # las fotos favoritas: no tocar las de verdad
    photos_main.PhotosActivity._order_file = lambda self: tmp / "cache" / "fotos-orden"  # el orden (2): tampoco
    photos_main.PhotosActivity._count_file = lambda self: tmp / "cache" / "fotos-busqueda-cuantas"  # ni cuántas
    from tele_cec.apps import videos as videos_main
    videos_main.DATA_DIR = tmp / "datos"  # los videos favoritos: tampoco
    from tele_cec.apps import navegador as navegador_main
    navegador_main.DATA_DIR = tmp / "datos"  # los sitios guardados desde la TV: tampoco
    cfg_file = tmp / "config.toml"
    cfg_file.write_text('[browser]\nengine = "firefox"\nlaunch = "on_key"\n[feedback]\nbusy = false\n'
                        '[menu]\nitems = ["netflix", "tidal", "videos", "fotos"]\nsound = false\n')  # YouTube y Sonido, aparte
    cfg = config_mod.load(cfg_file)
    log: list[str] = []
    browser = FakeBrowser(log)
    ctl = Controller(cfg, browser)  # type: ignore[arg-type]
    browser.ctl = ctl
    ctl.music = FakeMusic(log)  # type: ignore[assignment]
    ctl.overlay = FakeOverlay(log)  # type: ignore[assignment]
    ctl._menu_columns = 1  # los tests de siempre, con el menú en una columna (la grilla se prueba aparte)
    from tele_cec.system import avisos as avisos_mod0
    avisos_mod0._store = avisos_mod0.Avisos(Path(tempfile.mkdtemp()))   # (los avisos de las pruebas, aparte)
    videos, fotos = FakeVideos(log), FakePhotos(log)
    ctl.activities["videos"], ctl.activities["fotos"] = videos, fotos
    cw: list[str] = []

    # Buscar por texto desde la TV: primero la búsqueda con la ruedita (antes se veía el escritorio hasta un minuto).
    class _Srch:
        def status(self):
            return "preparando"

    class _SearchAct:
        searcher = _Srch()
        asked: list = []

        async def filter_files(self, folder, flt):
            self.asked.append((str(folder), flt.q))
            return []
    sa = _SearchAct()
    await ctl._fotos_search_first(sa, "/f", "filter:q=gato")  # type: ignore[arg-type]
    check(log[-1] == "ov:busy:Preparando el buscador y buscando «gato»…" and sa.asked == [("/f", "gato")],
          "buscar por texto: primero busca, con la ruedita a la vista")
    n = len(log)
    await ctl._fotos_search_first(sa, "/f", "filter:kind=videos")  # type: ignore[arg-type]
    check(len(log) == n and len(sa.asked) == 1, "sin texto para buscar: nada antes")

    async def fake_cw(arg: str) -> None:
        cw.append("continue_watching")
    ctl.a_continue_watching = fake_cw  # type: ignore[method-assign]

    async def fake_wtype(name: str) -> bool:
        log.append(f"wtype:{name}")
        return True
    keyboard_mod.wtype_key = fake_wtype  # type: ignore[assignment]

    async def press(*names: str) -> list[str]:
        start = len(log)
        for n in names:
            await ctl.handle_key(parse_key(n))
            ctl._released = True
            if ctl._macro_task:
                await ctl._macro_task
                ctl._macro_task = None
        return log[start:]

    def opened(out: list[str]) -> list[str]:
        return [x for x in out if x.split(":")[0] in ("browser", "music", "videos", "fotos")
                and x.split(":")[1] in ("launch", "open", "close", "quit")]

    names = lambda: [it["name"] for it in ctl.overlay.items]  # noqa: E731

    print("Nada abierto")
    check(await ctl.context() == "offline", "sin nada abierto: contexto 'offline'")
    out = await press("F2_RED", "F4_YELLOW")
    check(not opened(out), f"rojo y amarillo ya no abren apps: {out}")
    out = await press("SELECT")
    check(out == ["ov:show:0"] and names() == ["Netflix", "Tidal", "Videos", "Fotos", "Ayuda"],
          f"OK abre el menú con las 4 actividades y la ayuda: {out} {names()}")
    check(await ctl.context() == "menu", "contexto 'menu'")
    check(not any(it["current"] for it in ctl.overlay.items), "ninguna marcada «en uso»")
    out = await press("DOWN", "UP", "DOWN")
    check(out == ["ov:select:1", "ov:select:0", "ov:select:1"], f"▼ y ▲ mueven: {out}")
    out = await press("DOWN", "DOWN", "DOWN", "DOWN")
    check(out[-1] == "ov:select:0", f"después de la última vuelve a la primera: {out}")
    out = await press("ROOT_MENU")
    check(out == ["ov:hide"] and not ctl._menu_open and await ctl.context() == "offline",
          f"Menú otra vez, en el menú principal, lo cierra (queda el escritorio): {out}")
    out = await press("ROOT_MENU", "NUMBER5")
    check(out[-1].startswith("ov:help:") and ctl._menu_mode == "help", f"Menú lo abre y 5 es la Ayuda: {out}")
    out = await press("ROOT_MENU")
    check(out == ["ov:show:4"] and ctl._menu_open and ctl._menu_mode == "activities",
          f"Menú desde una lista de adentro (la Ayuda) vuelve al menú, como Atrás: {out}")
    await ctl.run_action("menu:next")
    check(ctl._menu_sel == 0, "menu:next sigue siendo «la opción siguiente» (para quien lo quiera en una tecla)")

    print("Avisos en la TV")
    import logging as logging_mod
    from tele_cec.system import avisos as avisos_mod
    lg = logging_mod.getLogger("tele.prueba-avisos")
    lg.handlers, lg.propagate = [avisos_mod.AvisosHandler(avisos_mod.avisos())], False
    lg.setLevel(logging_mod.DEBUG)
    lg.info("Índice de fotos: al día")
    lg.info("Reposo: guardo nada abierto")
    lg.info("Tecla OK")
    await ctl.menu_open(0)
    check(not any(it["id"] == "_avisos" for it in ctl.overlay.items), "los avisos no están en el menú principal")
    await press("NUMBER5", "F4_YELLOW")
    check(ctl._menu_mode == "avisos" and names()[2:] == ["Índice de fotos: al día"]
          and ctl.overlay.items[2].get("badge") == "nuevo", f"de entrada, solo los importantes: {names()}")
    await press("RIGHT")
    check(names()[2:] == ["Reposo: guardo nada abierto", "Índice de fotos: al día"], f"▶ suma los normales: {names()}")
    await press("RIGHT", "DOWN", "RIGHT", "RIGHT")
    check(ctl._avisos["level"] == "detalle" and ctl._avisos["topic"] and len(names()) == 3,
          f"con el detalle, y ▶ en «Tema» deja uno solo: {ctl._avisos['topic']} {names()}")
    await press("BACK")
    check(ctl._menu_mode == "help" and avisos_mod.avisos().unseen() == 0, "Atrás vuelve a la Ayuda, y ya no hay nuevos")
    await press("BACK")
    check(ctl._menu_mode == "activities", "y otra vez Atrás, al menú")
    await ctl.menu_open(1)
    check("Amarillo avisos · Rojo configuración" in ctl.overlay.hint, f"el pie del menú lo dice: {ctl.overlay.hint}")
    for key, mode in (("F4_YELLOW", "avisos"), ("F2_RED", "settings")):
        await press(key)
        was = ctl._menu_mode
        await press("BACK")
        check(was == mode and ctl._menu_mode == "activities" and ctl._menu_sel == 1,
              f"{key} en el menú principal abre «{mode}» y Atrás vuelve al menú, a la misma fila: {was} {ctl._menu_sel}")
    await press("F4_YELLOW", "F4_YELLOW", "F2_RED")
    was = ctl._menu_mode
    await press("BACK")
    check(was == "settings" and ctl._menu_mode == "activities" and ctl._menu_sel == 1,
          f"de los avisos a la configuración, y Atrás vuelve al menú (no a los avisos): {was} {ctl._menu_mode}")

    print("Configuración en la TV")
    await ctl.menu_open(0)
    await press("NUMBER5", "F2_RED")
    keys_ = [it.get("key") for it in ctl.overlay.items]
    check(ctl._menu_mode == "settings" and names()[0] == "Archivo completo: " + str(cfg_file)
          and "apps.fotos.delay_s" in keys_, f"Rojo en la Ayuda: la configuración, con el archivo arriba: {names()[:2]}")
    ctl._menu_sel = keys_.index("apps.fotos.delay_s")
    await press("RIGHT")
    row = ctl.overlay.items[ctl._menu_sel]
    check(ctl.cfg.apps["fotos"]["delay_s"] == 10 and row["badge"] == "10 s" and "Cambiado acá" in row["sub"]
          and (cfg_file.parent / "config-pantalla.toml").is_file(), f"▶ cambia al siguiente y se guarda aparte: {row}")
    await press("F2_RED")
    check(ctl._menu_mode == "settings" and ctl.cfg.apps["fotos"]["delay_s"] == 10, "Rojo ahí no hace nada (ya está)")
    await press("F1_BLUE")
    check(ctl.cfg.apps["fotos"]["delay_s"] == 8 and ctl.overlay.items[ctl._menu_sel]["badge"] == "8 s",
          "Azul saca el cambio")
    ctl._menu_sel = keys_.index("menu.timeout_s")
    await press("SELECT")
    check(ctl._menu_timeout == 20, f"OK pasa a la siguiente y se aplica al momento: {ctl._menu_timeout}")
    await press("F1_BLUE", "BACK")
    check(ctl._menu_mode == "help" and ctl._menu_timeout == 10, "Atrás vuelve a la Ayuda")
    ctl._menu_columns = 1   # (aplicar la configuración la volvió a leer: las pruebas de siempre van en una columna)
    await press("BACK")
    check(ctl.cfg.action_for("menu", parse_key("ROOT_MENU")) == ("menu:back", "menu"),
          "por defecto, la tecla Menú con el menú abierto es menu:back")
    out = await press("EXIT")
    check(out == ["ov:hide"] and await ctl.context() == "offline", f"Atrás cierra el menú sin abrir nada: {out}")
    out = await press("STOP")
    check(out == ["ov:show:0"] and ctl._menu_open, f"con la pantalla vacía, cualquier tecla abre el menú (■): {out}")
    await ctl.menu_close()
    out = await press("DOWN")
    check(out == ["ov:show:0"] and ctl._menu_open, f"…o una flecha: {out}")
    await ctl.menu_close()
    out = await press("F1_BLUE")
    check(out == [] and not ctl._menu_open, f"(los colores no: {out})")
    check(ctl.cfg.action_for("browse", parse_key("NUMBER1"))[0] == "my_list_toggle"
          and ctl.cfg.action_for("player", parse_key("NUMBER1"))[0] == "my_list_toggle"
          and ctl.cfg.action_for("player_menu", parse_key("NUMBER1"))[0] == "my_list_toggle",
          "Netflix: 1 = ★ Mi lista en el inicio, en una ficha y viendo un video")
    check(ctl.cfg.action_for("profiles", parse_key("NUMBER1"))[0] == "profile:1"
          and ctl.cfg.action_for("text", parse_key("NUMBER1"))[0] == "type:1",
          "pero en los perfiles sigue eligiendo el 1, y escribiendo escribe el 1")
    check(ctl.cfg.action_for("youtube", parse_key("NUMBER1"))[0] == "yt:like", "YouTube: 1 = ★ me gusta")
    check(ctl.cfg.action_for("menu", parse_key("DOT")) == ("menu:help", "menu"),
          "con el menú abierto, el punto (•) abre la ayuda (muchas TVs no mandan la tecla Ayuda)")
    check(ctl.cfg.action_for("offline", parse_key("EXIT")) == ("menu", "offline"),
          "sin nada abierto, Atrás abre el menú de actividades")

    print("Menú → Tidal (número)")
    out = await press("ROOT_MENU", "NUMBER2")
    check(out[:2] == ["ov:show:0", "ov:select:1"] and "ov:busy:Abriendo Tidal…" in out,
          f"Menú y 2 eligen Tidal y muestran «Abriendo…»: {out[:3]}")
    check(opened(out) == ["music:launch"] and "music:resume" in out, f"abre Tidal y sigue lo último: {opened(out)}")
    check(out[-1] == "ov:hide" and await ctl.context() == "tidal", "al terminar se oculta el panel: contexto 'tidal'")

    print("Tidal abierto")
    out = await press("F4_YELLOW")
    check(out == ["music:my_tracks"], f"amarillo = Mis canciones: {out}")
    out = await press("F4_YELLOW")
    check(out == ["go:back"], f"amarillo otra vez = Colección (Atrás desde Mis canciones): {out}")
    out = await press("F4_YELLOW")
    check(out == ["go:home"], f"amarillo otra vez = Inicio: {out}")
    out = await press("F4_YELLOW")
    check(out == ["music:my_tracks"], f"y otra vez, de nuevo Mis canciones: {out}")
    await press("NUMBER0", "DOWN", "NUMBER0")  # se movió por la interfaz
    out = await press("F4_YELLOW")
    check(out == ["music:my_tracks"], f"si se movió con las flechas, el amarillo vuelve a Mis canciones: {out}")
    ctl.music.channel = True  # con el canal del parche: High Tide decide según la pantalla que muestra
    out = await press("F4_YELLOW", "F4_YELLOW", "F4_YELLOW", "F4_YELLOW")
    check(out == ["cycle:my_tracks", "cycle:collection", "cycle:home", "cycle:my_tracks"],
          f"con el canal, el amarillo cicla Mis canciones → Colección → Inicio: {out}")
    ctl.music.channel = False
    out = await press("SELECT", "FORWARD", "BACKWARD", "UP", "DOWN", "NUMBER1", "F1_BLUE")
    check(out == ["mpris:play-pause", "mpris:next", "mpris:previous",
                  "like", "ov:toast:Volver a Volver\nGabo Ferro · Mancha de Rolando\n1:02 de 3:40 · en pausa"],
          f"OK, ⏭, ⏮, ▲ ▼ (nada: el volumen es el de la TV), 1 (★ me gusta), azul (qué suena): {out}")
    out = await press("CHANNEL_UP", "CHANNEL_DOWN", "RIGHT", "LEFT", "FAST_FORWARD", "REWIND")
    check(out == ["mpris:next", "mpris:previous", "mpris:seek+10", "mpris:seek-10", "mpris:seek+60", "mpris:seek-60"],
          f"Canal ± = tema, ◀ ▶ = 10 s, ⏪ ⏩ = 1 min (como en Música y Videos): {out}")
    out = await press("EXIT", "F3_GREEN")
    check(out == ["music:cmd:back"], f"Atrás vuelve a la pantalla anterior de High Tide; el verde no hace nada: {out}")
    closed = []
    real_close = ctl.a_close

    async def fake_close(ident: str) -> None:
        closed.append(ident)
    ctl.a_close = fake_close  # type: ignore[method-assign]
    ctl.music.back_reply = "no"
    await press("EXIT")
    check(closed == ["tidal"], f"en la primera pantalla de High Tide (sin a dónde volver), Atrás cierra Tidal: {closed}")
    ctl.music.back_reply = "ok"
    ctl.a_close = real_close  # type: ignore[method-assign]
    out = await press("SUB_PICTURE", "F2_RED")
    check(out == ["letras", "shuffle"], f"CC = letras, rojo = mezclar: {out}")
    await press("NUMBER0")
    check(await ctl.context() == "tidal_nav", "0 activa el modo navegación de Tidal")
    out = await press("DOWN", "LEFT", "SELECT", "EXIT")
    check(out == ["wtype:Down", "wtype:Left", "wtype:Return", "music:cmd:back"],
          f"en modo navegación: flechas, OK y Atrás van tal cual a la app (sin seguir el foco): {out}")
    out = await press("FORWARD", "BACKWARD", "CHANNEL_UP", "CHANNEL_DOWN", "NUMBER1")
    check(out == ["mpris:next", "mpris:previous", "mpris:next", "mpris:previous", "like"],
          f"⏭ ⏮ y Canal ± cambian de tema también recorriendo la interfaz; 1 = ★ me gusta: {out}")
    out = await press("NUMBER4", "NUMBER2")
    check(out == ["go:collection", "go:home"], f"4 = Colección, 2 = Inicio (el 1 es ★): {out}")
    out = await press("ROOT_MENU")
    check(await ctl.context() == "menu", "Menú también se abre en el modo navegación")
    await press("EXIT")
    out = await press("NUMBER0")
    check(await ctl.context() == "tidal" and out == ["nav:stop"],
          f"0 otra vez vuelve a los controles (y deja de seguir el foco): {out}")
    check(ctl._holding_for_activity(), "con Tidal abierto el navegador no se reabre solo (launch = always)")

    print("Menú sobre Tidal")
    out = await press("ROOT_MENU")
    check(out == ["ov:show:1"] and ctl.overlay.items[1]["current"], f"abre con Tidal seleccionada y «en uso»: {out}")
    out = await press("PLAY", "NUMBER0", "FORWARD")
    check(out == [], f"con el menú abierto ninguna tecla llega a Tidal: {out}")
    out = await press("SELECT")
    check(out == ["ov:hide"], f"OK sobre la actual solo cierra el menú: {out}")

    print("Tidal → Videos")
    out = await press("ROOT_MENU", "DOWN", "SELECT")
    check(opened(out) == ["music:quit", "videos:open"], f"cierra Tidal y abre Videos: {opened(out)}")
    check(await ctl.context() == "videos", "contexto 'videos'")
    out = await press("SELECT", "RIGHT", "LEFT", "FAST_FORWARD", "UP", "FORWARD", "CHANNEL_DOWN", "SUB_PICTURE", "F2_RED",
                      "F4_YELLOW", "EXIT", "F1_BLUE")
    check(out == ["mpv:ok", "mpv:seek+10", "mpv:seek-10", "mpv:seek+60",
                  "mpv:next", "mpv:previous", "mpv:sub", "ov:toast:Subtítulos: Español", "mpv:audio",
                  "ov:toast:Audio: Inglés", "mpv:aspect", "ov:toast:Proporción: 4:3", "mpv:osd:cancel", "mpv:info",
                  "ov:toast:Obsession\n1:02 de 1:40:00\nVideo 1 de 3"],
          f"OK, ▶ ◀ (buscar), ⏩ (1 min), ▲ (nada), ⏭, Canal−, CC, rojo, amarillo, Atrás (deja de buscar), azul (qué es): {out}")
    # Con PipeWire, ▲ ▼ son el volumen de la salida (la TV o el Bluetooth), no el del programa: se guarda por salida.
    out_vol: list = []

    async def fake_out_change(what, step=5):
        out_vol.append((what, step))
        return True

    async def fake_out_get():
        return 40, False
    saved_av = (_audio_guard.available, _audio_guard.change_volume, _audio_guard.get_volume, _audio_guard.default_kind)
    _audio_guard.available, _audio_guard.change_volume, _audio_guard.get_volume = (lambda: True), fake_out_change, fake_out_get
    _audio_guard.default_kind = lambda: "bluetooth"
    try:
        out = await press("VOLUME_UP", "VOLUME_DOWN")
    finally:
        (_audio_guard.available, _audio_guard.change_volume, _audio_guard.get_volume,
         _audio_guard.default_kind) = saved_av
    check(out_vol == [("+", 5), ("-", 5)] and "mpv:volume+" not in out
          and out.count("ov:toast:Volumen 40 % · Bluetooth") == 2,
          f"con PipeWire, Vol ± (si la TV los pasa) cambian el volumen de la salida (el del Bluetooth no toca el de la TV): {out_vol} {out}")
    closed.clear()
    ctl.a_close = fake_close  # type: ignore[method-assign]
    ctl.activities["videos"].scrub = False
    out = await press("EXIT")
    check(closed == ["videos"] and "mpv:osd:cancel" not in out, f"sin estar buscando, Atrás cierra Videos (como ■): {closed} {out}")
    ctl.activities["videos"].scrub = True
    ctl.a_close = real_close  # type: ignore[method-assign]

    print("Fotos sin contenido")
    fotos.content = False
    out = await press("ROOT_MENU")
    check(ctl.overlay.items[3]["enabled"] is False and "Sin fotos" in ctl.overlay.items[3]["sub"],
          f"Fotos aparece en gris: {ctl.overlay.items[3]}")
    out = await press("NUMBER4")
    check(not opened(out) and any(x.startswith("ov:toast:Sin fotos") for x in out),
          f"elegirla avisa y no abre nada: {out}")
    check(await ctl.context() == "menu", "el menú sigue abierto")
    await press("EXIT")

    print("Videos → Fotos")
    fotos.content = True
    out = await press("ROOT_MENU", "NUMBER4")
    check(opened(out) == ["videos:close", "fotos:open"], f"cierra VLC y abre feh: {opened(out)}")
    check(await ctl.context() == "fotos", "contexto 'fotos'")
    out = await press("RIGHT", "LEFT", "SELECT")
    check(out == ["feh:next", "feh:previous", "feh:h"], f"▶, ◀, OK: {out}")
    check(ctl.cfg.action_for("fotos", parse_key("EXIT")) == ("close:fotos", "fotos")
          and ctl.cfg.action_for("radio", parse_key("EXIT")) == ("close:radio", "radio"),
          "en Fotos y en la Radio, Atrás cierra y vuelve al menú (como ■)")
    check(fotos.paused, "queda en pausa")
    out = await press("NUMBER1")
    check(out == ["ov:toast:★ Guardada en Favoritas (1) · 1 otra vez la saca"]
          and fotos.favorites() == ["/mnt/fotos-red/2017/07/IMG_0001.jpg"],
          f"1 guarda la foto que se ve en Favoritas (también con feh): {out}")
    out = await press("NUMBER1")
    check(out == ["ov:toast:Sacada de Favoritas (0)"] and fotos.favorites() == [], f"otra vez 1 la saca: {out}")
    check(ctl.cfg.action_for("fotos_zoom", parse_key("NUMBER1"))[0] == "fotos:favorite"
          and ctl.cfg.action_for("tidal", parse_key("NUMBER1"))[0] == "music:like"
          and ctl.cfg.action_for("fotos", parse_key("NUMBER2"))[0] == "fotos:order"
          and ctl.cfg.action_for("fotos", parse_key("NUMBER3"))[0] == "fotos:dates",
          "también con zoom; el 1 es ★ también en Tidal; el 2 cambia el orden; el 3 elige por fecha")
    await press("SELECT")
    fotos.current_folder = Path("/mnt/fotos-red")
    out = await press("F2_RED", "F4_YELLOW", "F1_BLUE")
    where = activities_mod.describe_folder(Path("/mnt/fotos-red"))  # «En red: …» o «Pendrive …» según la máquina
    check(out == ["feh:greater", "feh:z", f"ov:toast:{where} › 2017 › 07\nIMG_0001.jpg\nFoto 12 de 49.403\nSin filtro: solo fotos · Orden: al azar"],
          f"rojo gira, amarillo al azar, azul = qué foto es (carpeta, archivo, número): {out}")

    print("Fotos: el mapa de dónde se sacó (azul dos veces)")
    out = await press("F3_GREEN")
    check(out == [], f"el verde queda libre (la TV no siempre lo manda): {out}")
    out = await press("NUMBER8")
    check(out == ['ov:toast:El filtro arriba solo anda con el visor mpv'],
          f"el 8 muestra u oculta el filtro y el orden (con feh no se puede): {out}")
    out = await press("F1_BLUE")
    check(len(out) == 1 and out[0].startswith("ov:toast:") and "Azul otra vez" not in out[0] and not ctl._menu_open,
          f"una foto sin GPS: el azul otra vez solo vuelve a decir qué foto es: {out}")
    start = len(log)
    await ctl.run_action("fotos:map")
    check(log[start:] == ["ov:toast:Esta foto no tiene la ubicación (GPS)"], f"fotos:map sin GPS lo dice: {log[start:]}")
    from tele_cec.apps import photomap as photomap_mod
    if photomap_mod.available():
        from PIL import Image as PILImage
        gps_jpg = tmp / "fotos-gps" / "2019" / "01" / "IMG_20190120_120000.jpg"
        gps_jpg.parent.mkdir(parents=True)
        ex = PILImage.Exif()
        g = ex.get_ifd(0x8825)
        g[1], g[2], g[3], g[4] = "S", (41.0, 8.0, 3.6), "W", (71.0, 18.0, 36.0)
        PILImage.new("RGB", (16, 16)).save(gps_jpg, exif=ex.tobytes())
        renders: list = []

        def fake_render(self, lat, lon, zoom, out, size=photomap_mod.SIZE):  # sin internet
            renders.append((lat, lon, zoom))
            PILImage.new("RGB", (64, 40), "white").save(out)
            return out
        real_render, real_info = photomap_mod.MapMaker.render, fotos.photo_info

        async def gps_info():
            return {"path": str(gps_jpg), "index": 3, "total": 10}
        photomap_mod.MapMaker.render = fake_render  # type: ignore[method-assign]
        fotos.photo_info = gps_info  # type: ignore[method-assign]
        try:
            ctl._fotos_info = ("", 0.0)
            out = await press("F1_BLUE")
            check(out and out[-1].endswith("Azul otra vez: dónde se sacó (mapa)") and ctl._menu_mode != "map",
                  f"el azul dice qué foto es y avisa que tiene mapa: {out}")
            out = await press("F1_BLUE")
            check(out[:1] == ["feh:h"] and "ov:busy:Buscando el mapa…" in out
                  and out[-1] == "ov:image:Dónde se sacó · IMG_20190120_120000.jpg"
                  and renders == [(-41.134333, -71.31, 15)] and ctl._menu_mode == "map" and fotos.paused,
                  f"azul otra vez: pausa las fotos y muestra el mapa en el lugar de la foto: {out} {renders}")
            await press("UP", "UP", "DOWN")
            check([r[2] for r in renders] == [15, 16, 17, 16], f"▲ acerca, ▼ aleja: {renders}")
            out = await press("EXIT")
            check(out == ["ov:hide", "feh:h"] and not ctl._menu_open and not fotos.paused
                  and await ctl.context() == "fotos", f"Atrás vuelve a las fotos, que siguen: {out}")
        finally:
            photomap_mod.MapMaker.render = real_render  # type: ignore[method-assign]
            fotos.photo_info = real_info  # type: ignore[method-assign]
        check(photomap_mod.to_pixels(0, 0, 0) == (128.0, 128.0)
              and [int(v // 256) for v in photomap_mod.to_pixels(-34.60374, -58.38157, 15)] == [11069, 19744],
              "de latitud y longitud al mapa: el Obelisco cae en el mosaico 15/11069/19744, como en OpenStreetMap")

    print("Temporizador: el punto (•) dos veces, desde cualquier pantalla")
    ctl.sleep_timer.cancel()
    ctl.sleep_timer._panel_until = 0.0
    out = await press("DOT")
    check(ctl._menu_open and ctl._menu_mode == "help", f"un toque: la Ayuda, como siempre: {out}")
    out = await press("DOT")
    check(not ctl._menu_open and "ov:hide" in out
          and out[-1] == "ov:toast:Temporizador · Sin temporizador\n• otra vez: en 15 minutos",
          f"el segundo toque seguido: se va la Ayuda y dice cómo está el temporizador: {out}")
    out = await press("DOT")
    check(ctl.sleep_timer.choice == 15 and ctl.sleep_timer.active()
          and out[-1] == "ov:toast:Temporizador · Se apaga en 15 min\n• otra vez: en 30 minutos"
          and not ctl._menu_open, f"con el aviso a la vista, cada toque pasa a la opción siguiente: {out}")
    await press("DOT")
    check(ctl.sleep_timer.choice == 30 and await ctl.context() == "fotos", "30 minutos, y las fotos siguen ahí")
    ctl.sleep_timer._panel_until = 0.0  # se fue el aviso
    out = await press("DOT")
    check(ctl._menu_mode == "help" and ctl.sleep_timer.choice == 30, f"después, un toque es la Ayuda otra vez: {out}")
    await press("EXIT")
    ctl.sleep_timer._key_last = 0.0
    out = await press("DOT", "RIGHT")
    check(not any(x.startswith("ov:toast:Temporizador") for x in out), f"• y otra tecla: nada del temporizador: {out}")
    await press("EXIT")
    ctl.sleep_timer.cancel()
    ctl.sleep_timer._panel_until = ctl.sleep_timer._key_last = 0.0

    print("La tecla CC (SUB_PICTURE, así la mandan algunas TVs)")
    af = ctl.cfg.action_for
    check(af("radio", 0x71) == ("radio:info", "radio") and af("radio", 0x74) == ("radio:list", "radio")
          and af("musica", 0x71) == ("musica:info", "musica") and af("tidal_nav", 0x71) == ("music:info", "tidal")
          and af("youtube", 0x71) == ("yt:home", "youtube"),
          "azul = qué es / qué suena (Videos, Música, Tidal, Radio), amarillo en Radio = la lista, azul en YouTube = inicio")
    check(af("player", 0x51) == ("subtitles", "player") and af("player_menu", 0x51) == ("subtitles", "player_menu")
          and af("player", 0x71) == ("profiles", "player") and af("videos", 0x51) == ("video:subtitles", "videos")
          and af("videos", 0x71) == ("video:info", "videos") and af("tidal", 0x51) == ("music:lyrics", "tidal")
          and af("tidal_nav", 0x51) == ("music:lyrics", "tidal") and af("tidal", 0x72) == ("music:shuffle", "tidal")
          and af("youtube", 0x51) == ("yt:subtitles", "youtube") and af("fotos", 0x51) == ("fotos:date", "fotos")
          and af("fotos_zoom", 0x51) == ("fotos:date", "fotos"),
          "CC: subtítulos (Netflix, Videos, YouTube), letras (Tidal), la fecha (Fotos); azul en Netflix = perfiles, "
          "en Videos = qué es; rojo en Tidal = mezclar")
    from tele_cec.ui import help as help_t
    check(any(k == "CC" and d == "Subtítulos" for k, d in help_t.rows(ctl.cfg, "player")), "la Ayuda la muestra como CC")

    print("Fotos: ▼ no cambia qué se ve")
    fotos.current_folder = fotos.current_folder or Path("/mnt/fotos-red")
    mode_before = fotos.mode
    out = await press("DOWN")
    check(not any(x.startswith("fotos:") for x in out) and fotos.mode == mode_before and ctl.current_app() == "fotos",
          f"▼ no hace nada (qué se ve se elige antes, en «¿Qué ver?»): {out}")
    out = await press("FAST_FORWARD", "REWIND")
    check(out == ["feh:next", "feh:previous"], f"⏩ ⏪ pasan las fotos, como ◀ ▶: {out}")

    print("Fotos: zoom")
    fotos.RENDER_DELAY = 0.05
    out = await press("UP")
    check(out[:2] == ["feh:h", "feh:Up"] and not any(x.startswith("ov:toast:Zoom") for x in out),
          f"▲ pausa la presentación y acerca (sin cartel: está en la ayuda): {out}")
    check(await ctl.context() == "fotos_zoom" and fotos.zoom == 1, "contexto 'fotos_zoom'")
    out = await press("CHANNEL_UP", "CHANNEL_UP", "LEFT", "UP", "RIGHT", "DOWN")
    check(out == ["feh:Up", "feh:Up", "feh:KP_Left", "feh:KP_Up", "feh:KP_Right", "feh:KP_Down"],
          f"Canal+ acerca, flechas mueven la foto: {out}")
    await asyncio.sleep(0.15)
    check(log[-1] == "feh:R", f"al dejar de moverla se redibuja suavizada: {log[-1]}")
    out = await press("EXIT", "EXIT")
    check(out == ["feh:Down", "feh:Down"] and fotos.zoom == 1, f"Atrás aleja: {out}")
    out = await press("EXIT")
    check(out == ["feh:KP_Divide", "feh:h"], f"desde el primer paso: foto entera y sigue la presentación: {out}")
    check(await ctl.context() == "fotos" and not fotos.paused, "vuelve a 'fotos' y la presentación anda")
    await press("SELECT")  # pausa a mano
    out = await press("UP", "PLAY")
    check([x for x in out if x.startswith("feh:")] == ["feh:Up", "feh:KP_Divide"],
          f"si ya estaba en pausa no la toca; ⏯ = foto entera: {out}")
    check(fotos.paused and await ctl.context() == "fotos", "y sigue en pausa")
    await press("SELECT")
    out = await press("UP", "FORWARD", "BACKWARD")
    check([x for x in out if x.startswith("feh:")] == ["feh:h", "feh:Up", "feh:Up", "feh:Down"],
          f"⏭ ⏮ con zoom (el Philips manda así Canal ±): acercan y alejan, como Canal ±: {out}")
    out = await press("PAUSE_PLAY_FUNCTION")
    check([x for x in out if x.startswith("feh:")][-1:] == ["feh:h"],
          f"⏯ con zoom: la foto entera y sigue la presentación: {out}")
    check(await ctl.context() == "fotos" and not fotos.paused, "vuelve a 'fotos'")
    fotos._video_now = True   # suena un video de la colección
    out = await press("UP")
    check([x for x in out if x.startswith("feh:")] == ["feh:Up"] and not fotos.paused and fotos.zoom == 1,
          f"un video: ▲ acerca sin pausarlo (antes se congelaba y se cortaba el sonido): {out}")
    out = await press("PLAY")
    check([x for x in out if x.startswith("feh:")] == ["feh:h"] and fotos.paused and fotos.zoom == 1
          and await ctl.context() == "fotos_zoom", f"un video con zoom: ⏯ lo pausa y el zoom queda: {out}")
    out = await press("PAUSE_PLAY_FUNCTION")
    check([x for x in out if x.startswith("feh:")] == ["feh:h"] and not fotos.paused and fotos.zoom == 1,
          f"y ⏯ otra vez lo sigue, con el zoom: {out}")
    out = await press("SELECT")
    check([x for x in out if x.startswith("feh:")] == ["feh:KP_Divide"] and not fotos.paused
          and await ctl.context() == "fotos", f"OK: el video entero, y sigue sonando: {out}")
    fotos._video_now = False
    await press("UP")

    print("Fotos → Netflix")
    out = await press("ROOT_MENU", "NUMBER1")
    check(opened(out) == ["fotos:close", "browser:launch"], f"cierra feh y abre Netflix: {opened(out)}")
    check(await ctl.context() == "browse" and ctl.current_app() == "netflix", "queda Netflix (contexto 'browse')")
    check(not ctl._holding_for_activity(), "y el navegador vuelve a poder abrirse solo")

    print("Netflix abierto")
    await press("F2_RED")
    check(cw == ["continue_watching"], f"rojo en el inicio = Seguir viendo: {cw}")
    out = await press("F4_YELLOW")
    check(not opened(out) and "navigate:https://www.netflix.com/browse/my-list" in out,
          f"amarillo en el inicio = Mi lista (ya no abre Tidal): {[x for x in out if not x.startswith('js:')]}")
    out = await press("NUMBER0")
    check(any(x.startswith("navigate:") and "ProfilesGate" in x for x in out), "0 en el inicio abre ¿Quién está viendo?")
    out = await press("ROOT_MENU")
    check(out[-1] == "ov:show:0" and ctl.overlay.items[0]["current"], f"Menú sobre Netflix abre el panel: {out}")
    out = await press("DOWN", "UP", "DOWN")
    check(out == ["ov:select:1", "ov:select:0", "ov:select:1"],
          f"con el menú abierto las teclas no tocan la página de Netflix: {out}")
    out = await press("SELECT")
    check("browser:close" in out and out.index("browser:close") < out.index("music:launch"),
          f"Netflix → Tidal: cierra el navegador y después abre Tidal: {opened(out)}")

    print("Retomar cuando High Tide no puede (lo último fue «Mis canciones»)")
    await press("ROOT_MENU", "NUMBER1")
    ctl.music.can_resume = False
    out = await press("ROOT_MENU", "NUMBER2")
    check([x for x in out if x.startswith("music:")][-3:] == ["music:launch", "music:resume", "music:my_tracks@11"],
          f"abre Tidal y retoma «Mis canciones» en el tema guardado: {[x for x in out if x.startswith('music:')]}")
    ctl.music.can_resume = True

    print("Tidal como viene por defecto: en Inicio, en pausa y con las flechas recorriendo la interfaz")
    await press("ROOT_MENU", "NUMBER1")
    ctl.music.resume_on_open, ctl.music.start_in_nav = False, True
    out = await press("ROOT_MENU", "NUMBER2")
    music = [x for x in out if x.startswith("music:")]
    check(music[-1:] == ["music:launch"], f"abre Tidal sin poner música: {music}")
    check(await ctl.context() == "tidal_nav", "arranca con las flechas recorriendo la interfaz")
    out = await press("DOWN", "SELECT", "NUMBER0", "DOWN")
    check(out == ["wtype:Down", "wtype:Return", "nav:stop"], f"▼ y OK van a la app; 0 pasa a controles (ahí ▼ no hace nada): {out}")
    ctl.music.resume_on_open, ctl.music.start_in_nav = True, False
    ctl._tidal_nav = False

    print("Autocierre y teclas durante el cambio")
    ctl._menu_timeout = 0.2
    await press("ROOT_MENU")
    await asyncio.sleep(0.4)
    check(not ctl._menu_open and log[-1] == "ov:hide", "sin teclas, el menú se cierra solo")
    ctl.current_app = lambda: None  # type: ignore[method-assign]  # sin nada abierto
    await press("ROOT_MENU")
    await asyncio.sleep(0.4)
    check(ctl._menu_open, "sin nada abierto, el menú es la pantalla de inicio: no se cierra solo")
    del ctl.current_app
    await ctl.menu_close()
    await press("ROOT_MENU")  # con una app abierta arranca la cuenta…
    ctl.current_app = lambda: None  # type: ignore[method-assign]  # …y la app termina de cerrarse mientras tanto
    await asyncio.sleep(0.4)
    check(ctl._menu_open, "si la app se cerró después de abrirse el menú, el menú queda a la vista")
    del ctl.current_app
    await ctl.menu_close()
    ctl._menu_timeout = 10
    ctl._switching = True
    out = await press("ROOT_MENU", "DOWN", "SELECT")
    check(out == [], f"mientras se cambia de actividad, las teclas se ignoran: {out}")
    ctl._switching = False

    print("Elegir otra carpeta (▶ sobre Videos)")
    usb = tmp / "pick" / "media" / "usuario" / "USB"
    for d in ("Series/T1", "Series/T2", "Pelis", ".oculta"):
        (usb / d).mkdir(parents=True)
    (usb / "Pelis" / "a.mp4").write_bytes(b"")
    (usb / "Series" / "T1" / "e1.mkv").write_bytes(b"")
    (tmp / "pick" / "Vídeos").mkdir()
    videos.folders = [str(tmp / "pick" / "media" / "*" / "*"), str(tmp / "pick" / "Vídeos")]
    await ctl.menu_close()
    out = await press("ROOT_MENU")
    vid = next(i for i, it in enumerate(ctl.overlay.items) if it["id"] == "videos")
    for _ in range(6):
        if ctl._menu_mode == "activities" and ctl._menu_sel == vid:
            break
        await press("DOWN")
    out = await press("RIGHT")
    names = [it["name"] for it in ctl.overlay.items]
    check(ctl._menu_mode == "folders" and len(names) == 3 and ctl.overlay.items[0]["sub"] == "predeterminada"
          and names[2] == "★ Favoritos", f"▶ sobre Videos: las carpetas configuradas, con la predeterminada marcada, "
          f"y al final «★ Favoritos»: {names}")
    out = await press("RIGHT")
    names = [it["name"] for it in ctl.overlay.items]
    check(names == ["▶ Reproducir esta carpeta", "Pelis", "Series"], f"▶ entra: primero reproducir, después subcarpetas (sin ocultas): {names}")
    await press("DOWN", "DOWN")
    out = await press("SELECT")
    check([it["name"] for it in ctl.overlay.items] == ["▶ Reproducir esta carpeta", "T1", "T2"], "OK sobre una subcarpeta también entra")
    out = await press("LEFT")
    check(ctl._menu_sel == 2 and [it["name"] for it in ctl.overlay.items][2] == "Series",
          f"◀ sube y vuelve a la misma fila: {ctl._menu_sel}")
    await press("RIGHT", "DOWN", "RIGHT")  # Series → T1
    check(ctl.overlay.items[0]["kind"] == "play" and ctl._menu_sel == 0, "en T1, la primera opción es reproducir")
    out = await press("SELECT")
    check(opened(out)[-1:] == ["videos:open:T1"] and not ctl._menu_open,
          f"Reproducir abre VLC en esa carpeta y cierra el menú: {opened(out)}")
    await press("ROOT_MENU")
    for _ in range(6):
        if ctl._menu_mode == "activities" and ctl._menu_sel == vid:
            break
        await press("DOWN")
    await press("RIGHT", "RIGHT", "SELECT")
    out = log[-6:]
    check("videos:close" in out and out.index("videos:close") < out.index("videos:open:USB"),
          f"con Videos ya abierto, otra carpeta lo reabre: {opened(out)}")
    await press("ROOT_MENU")
    for _ in range(6):
        if ctl._menu_mode == "activities" and ctl._menu_sel == vid:
            break
        await press("DOWN")
    await press("RIGHT", "DOWN", "RIGHT")  # ~/Vídeos (vacía)
    check(ctl.overlay.items[0]["enabled"] is False and "No hay videos" in ctl.overlay.items[0]["sub"],
          f"en una carpeta sin videos, «Reproducir» aparece en gris: {ctl.overlay.items[0]}")
    out = await press("SELECT")
    check(not opened(out) and any(x.startswith("ov:toast:No hay videos") for x in out) and ctl._menu_open,
          f"elegirla avisa y no abre nada: {out}")
    await press("LEFT")
    out = await press("EXIT")
    check(ctl._menu_mode == "activities" and out[-1] == f"ov:show:{vid}",
          f"Atrás en las carpetas configuradas vuelve al menú, en Videos: {out}")
    out = await press("EXIT")
    check(out == ["ov:hide"] and not ctl._menu_open, "Atrás otra vez cierra el menú")

    print("OK sobre Videos y Música: la carpeta predeterminada (Videos: se elige el archivo)")
    (usb / "peli.mkv").write_bytes(b"x" * 3 * (1 << 20))
    (usb / "peli.es.srt").write_text("1\n")
    (usb / "notas.txt").write_text("")
    videos.browse_on_ok = videos.pick_files = True
    await videos.close()
    ctl._foreground = None
    try:
        await press("ROOT_MENU")
        for _ in range(6):
            if ctl._menu_mode == "activities" and ctl._menu_sel == vid:
                break
            await press("DOWN")
        out = await press("SELECT")
        kinds = [(it.get("kind"), it["name"]) for it in ctl.overlay.items]
        check(not opened(out) and ctl._menu_mode == "folders" and kinds == [("dir", "Pelis"), ("dir", "Series"),
                                                                           ("file", "peli")],
              f"OK no arranca nada: abre la predeterminada, con subcarpetas y videos (sin «Reproducir»): {kinds}")
        check(ctl.overlay.items[2]["sub"] == "3 MB · con subtítulos", f"el video dice tamaño y subtítulos: {ctl.overlay.items[2]}")
        await press("DOWN", "DOWN")
        out = await press("NUMBER1")
        vact = ctl.activities["videos"]
        check(vact.favorites() == [str(usb / "peli.mkv")] and ctl.overlay.items[ctl._menu_sel]["name"] == "★ peli"
              and ctl._menu_sel == 2 and not opened(out), f"1 sobre un video lo guarda en Favoritos (★ adelante): "
              f"{vact.favorites()} {ctl.overlay.items[ctl._menu_sel]}")
        from tele_cec.apps.videos import FAVORITES_DIR
        roots = ctl._picker_entries("videos", None)[1]
        check(roots[-1]["name"] == "★ Favoritos" and roots[-1]["sub"] == "1 video guardado con 1",
              f"en las carpetas, «★ Favoritos» dice cuántos hay: {roots[-1]}")
        title, favs = ctl._picker_entries("videos", FAVORITES_DIR)
        check(title == "Videos · ★ Favoritos" and [(it["kind"], it["path"]) for it in favs] == [("file", str(usb / "peli.mkv"))],
              f"adentro, los guardados: {title} {favs}")
        out = await press("NUMBER1")
        check(vact.favorites() == [] and ctl.overlay.items[ctl._menu_sel]["name"] == "peli",
              f"1 otra vez lo saca: {ctl.overlay.items[ctl._menu_sel]}")
        check(ctl._picker_entries("videos", FAVORITES_DIR)[1][0]["kind"] == "empty", "sin favoritos, lo dice")
        await press("UP", "UP")
        out = await press("LEFT")
        check(ctl._menu_mode == "folders" and ctl.overlay.items[0]["sub"] == "predeterminada" and ctl._menu_sel == 0,
              f"◀ sube a las carpetas configuradas (hay dos): {[it['name'] for it in ctl.overlay.items]}")
        out = await press("DOWN", "SELECT")
        check([(it["kind"], it["enabled"]) for it in ctl.overlay.items] == [("empty", False)],
              f"una carpeta sin videos lo dice: {ctl.overlay.items}")
        out = await press("SELECT")
        check(not opened(out) and any(x.startswith("ov:toast:No hay videos") for x in out), f"y no abre nada: {out}")
        await press("LEFT", "LEFT")
        check(ctl._menu_mode == "activities" and ctl._menu_sel == vid, "◀ otra vez: al menú, en Videos")
        await press("SELECT", "UP")
        out = await press("SELECT")
        check(opened(out)[-1:] == ["videos:open:peli.mkv"] and not ctl._menu_open,
              f"OK sobre un video: solo ese: {opened(out)}")
        await press("ROOT_MENU")
        for _ in range(6):
            if ctl._menu_mode == "activities" and ctl._menu_sel == vid:
                break
            await press("DOWN")
        out = await press("SELECT")
        check(not ctl._menu_open and not opened(out), f"con Videos abierto, OK sigue viendo: {out}")
        await ctl.activities["videos"].close()
        ctl._foreground = None

        mus_root = tmp / "pick" / "Música"
        (mus_root / "Disco").mkdir(parents=True)
        for n in ("1 - Uno.mp3", "2 - Dos.mp3", "10 - Diez.mp3", "tapa.jpg"):
            (mus_root / "Disco" / n).write_bytes(b"")
        mlocal = FakeMusicLocal(log)
        mlocal.folders, mlocal.browse_on_ok, mlocal.pick_files = [str(mus_root)], True, True
        ctl.activities["musica"] = mlocal
        items_before = ctl.cfg.menu.get("items")
        ctl.cfg.menu["items"] = ["netflix", "tidal", "videos", "musica", "fotos"]
        await press("ROOT_MENU")
        mi = next(i for i, it in enumerate(ctl.overlay.items) if it["id"] == "musica")
        for _ in range(8):
            if ctl._menu_mode == "activities" and ctl._menu_sel == mi:
                break
            await press("DOWN")
        idx = {"version": 1, "files": {str(mus_root / "Disco" / "2 - Dos.mp3"): {
            "sig": fileinfo_mod._sig(str(mus_root / "Disco" / "2 - Dos.mp3")),
            "tags": {"title": "Dos (en vivo)", "artist": "La Banda", "album": "Disco", "dur": 225.4}}}}
        (tmp / "cache-musica").mkdir(exist_ok=True)
        (tmp / "cache-musica" / "musica-indice.json").write_text(json.dumps(idx))
        orig_fi_dir, fileinfo_mod.LOG_DIR = fileinfo_mod.LOG_DIR, tmp / "cache-musica"
        out = await press("SELECT")
        check(not mlocal.on and ctl._menu_mode == "folders" and [it['name'] for it in ctl.overlay.items] == ["▶ Escuchar esta carpeta", "Disco"],
              f"Música: OK abre la carpeta, con «Escuchar esta carpeta» y los discos: {[it['name'] for it in ctl.overlay.items]}")
        check(ctl.overlay.items[0]["sub"] == "en 1 subcarpeta",
              f"sin temas sueltos: «en 1 subcarpeta» (no «con sus subcarpetas»): {ctl.overlay.items[0]['sub']}")
        await press("DOWN", "SELECT")
        got = [(it.get("kind"), it["name"]) for it in ctl.overlay.items]
        check(got == [("play", "▶ Escuchar esta carpeta"), ("file", "1 - Uno"), ("file", "Dos (en vivo)"),
                      ("file", "10 - Diez")],
              f"en un disco: escucharlo entero o elegir un tema (en orden, sin la tapa; con su título): {got}")
        check(ctl.overlay.items[0]["sub"] == "3 temas" and ctl.overlay.items[2]["sub"] == "La Banda · 3:45",
              f"«3 temas» (sin subcarpetas) y el tema dice artista y duración (el disco es esta carpeta): "
              f"{ctl.overlay.items[0]['sub']} / {ctl.overlay.items[2]['sub']}")
        fileinfo_mod.LOG_DIR = orig_fi_dir
        out = await press("DOWN", "DOWN", "SELECT")
        check("musica:open:2 - Dos.mp3" in out and mlocal.on, f"OK sobre un tema lo pone: {out}")
        await mlocal.close()
        ctl._foreground = None
        await press("ROOT_MENU")
        for _ in range(8):
            if ctl._menu_mode == "activities" and ctl._menu_sel == mi:
                break
            await press("DOWN")
        out = await press("SELECT", "SELECT")
        check("musica:open:Música" in out and mlocal.on, f"y escuchar la carpeta entera sigue igual: {out}")
        await mlocal.close()
        del ctl.activities["musica"]
        if items_before is None:
            ctl.cfg.menu.pop("items", None)
        else:
            ctl.cfg.menu["items"] = items_before
    finally:
        videos.browse_on_ok = videos.pick_files = False
        ctl._foreground = None
        await ctl.menu_close()

    print("Temporizador para apagar")
    import time as time_mod
    from types import SimpleNamespace
    from tele_cec.controller import sleeptimer as st_mod
    from tele_cec.system import audio as audio_st
    from tele_cec.web import nowplaying as np_st
    st_log: list = []
    vol_st = {"level": 40}

    async def st_get_volume():
        return vol_st["level"], False

    async def st_change(what, step=5):
        vol_st["level"] = int(what[1:])
        st_log.append(f"vol{what}")
        return True

    async def st_pause(everything=False):
        st_log.append("pausa")

    async def st_sleep(why):
        st_log.append(f"reposo:{why}")

    async def st_toast(text, ms=2000):
        st_log.append(f"aviso:{text}")
    playing = [np_st.Track("mpv", "Playing", "Tema uno", length=200.0, position=100.0)]

    async def st_players():
        return [np_st.Track(**vars(t)) for t in playing]
    fake_ctl = SimpleNamespace(overlay=SimpleNamespace(toast=st_toast), _pause_if_playing=st_pause,
                               power=SimpleNamespace(asleep=False, enabled=True, mode="reposo", sleep=st_sleep))
    saved_st = (audio_st.available, audio_st.get_volume, audio_st.change_volume, np_st.players, st_mod.FADE_S,
                st_mod.TRACK_POLL_S)
    audio_st.available, audio_st.get_volume, audio_st.change_volume = (lambda: True), st_get_volume, st_change
    np_st.players, st_mod.FADE_S, st_mod.TRACK_POLL_S = st_players, 0.15, 0.02
    try:
        tm = st_mod.SleepTimer(fake_ctl)  # type: ignore[arg-type]
        ok, msg = await tm.set(30)
        check(ok and msg == "Se apaga en 30 min" and tm.status()["mode"] == "time" and 1790 < tm.status()["left"] <= 1800
              and tm.text() == "Se apaga en 30 min", f"en 30 minutos: {msg} {tm.status()}")
        tm.until = time_mod.monotonic() + 0.05  # que se cumpla ya
        tm._task.cancel()
        tm._task = asyncio.get_running_loop().create_task(tm._run_time())
        await asyncio.wait_for(tm._task, 3)
        vols = [x for x in st_log if x.startswith("vol")]
        check(vols[0] == "vol=37" and "vol=0" in vols and st_log.index("pausa") > st_log.index("vol=0")
              and st_log[-2:] == ["vol=40", "reposo:temporizador (temporizador)"] and not tm.active(),
              f"al cumplirse: baja el volumen de a poco, pausa, lo deja como estaba y entra en reposo: {st_log}")
        st_log.clear()
        ok, msg = await tm.set("track")
        check(ok and tm.status() == {"mode": "track", "text": "al terminar este tema"}, f"al terminar este tema: {msg}")
        await asyncio.sleep(0.1)
        check(not st_log, "mientras suena, espera")
        playing[0] = np_st.Track("mpv", "Playing", "Tema dos", length=200.0, position=0.5)
        await asyncio.wait_for(tm._task, 3)
        check(st_log == ["pausa", "reposo:temporizador (terminó «Tema uno»)"],
              f"cuando pasa al siguiente: pausa enseguida, sin bajar el volumen, y reposo: {st_log}")
        st_log.clear()
        playing[0] = np_st.Track("mpv", "Playing", "Tema tres", length=200.0, position=199.6)
        await tm.set("track")
        await asyncio.wait_for(tm._task, 3)
        check(st_log[:1] == ["pausa"], f"a punto de terminar: pausa justo antes del siguiente: {st_log}")
        playing.clear()
        ok, msg = await tm.set("track")
        check(not ok and msg == "No suena nada" and not tm.active(), f"sin nada sonando, no: {msg}")
        await tm.set(15)
        ok, msg = await tm.step(1)
        check(tm.choice == 30, f"▶: la opción siguiente: {tm.choice}")
        await tm.step(1)
        await tm.step(1)
        await tm.step(1)
        ok, _ = await tm.step(1)  # «al terminar este tema» sin nada sonando: la saltea
        check(ok and tm.choice == 0 and not tm.active(), f"sin nada sonando, saltea «al terminar» y vuelve a ninguno: "
                                                        f"{tm.choice}")
        await tm.set(60)
        await tm.set(0)
        check(not tm.active() and tm.status() is None and tm.text() == "Sin temporizador", "sacarlo")
        dot = tm.key_code
        check(dot == 0x2A and tm.key_press(dot) is None and tm.key_press(dot) == "show" and tm.key_press(dot) is None,
              "la tecla: el primer toque es lo de siempre, el segundo seguido muestra el temporizador")
        tm._key_last = time_mod.monotonic() - 2
        check(tm.key_press(dot) is None, "dos toques separados (más de 1 s) no cuentan")
        tm.key_press(0x01)
        check(tm.key_press(dot) is None, "otra tecla en el medio, tampoco")
        txt, ms = await tm.key_text("show")
        check(txt == "Temporizador · Sin temporizador\n• otra vez: en 15 minutos" and ms == 4000 and tm.panel_visible()
              and tm.key_press(0x01) is None and tm.key_press(dot) == "step",
              f"con el aviso a la vista, el toque siguiente cambia la opción: {txt}")
        txt, _ = await tm.key_text("step")
        check(tm.choice == 15 and txt.startswith("Temporizador · Se apaga en 15 min"), f"15 min: {txt}")
        seen = [(await tm.key_text("step"))[0].split("\n")[1] for _ in range(4)]
        check(tm.choice == 90 and seen[-1] == "• otra vez: apagarlo",
              f"sin nada sonando, después de 1 h y media no ofrece «al terminar este tema»: apagarlo: {seen}")
        txt, ms = await tm.key_text("step")
        check(txt == "Temporizador apagado" and not tm.active() and not tm.panel_visible() and tm.key_press(dot) is None,
              f"el recorrido termina apagado: el aviso se va y el próximo toque vuelve a ser la Ayuda: {txt}")
        playing.append(np_st.Track("mpv", "Playing", "Tema cuatro", length=200.0, position=10.0))
        await tm.set(90)
        txt, _ = await tm.key_text("show")
        check(txt.endswith("• otra vez: al terminar este tema o video"), f"con algo sonando, sí lo ofrece: {txt}")
        txt, _ = await tm.key_text("step")
        check(tm.choice == "track" and txt.endswith("• otra vez: apagarlo"), f"y después, apagarlo: {txt}")
        txt, _ = await tm.key_text("step")
        check(txt == "Temporizador apagado" and not tm.active(), f"apagado: {txt}")
        playing.clear()
        await tm.set(120)  # desde el celular, algo que no está en la lista
        check(tm._key_next(False) == 0 and (await tm.set(20)) and tm._key_next(False) == 30,
              "un tiempo puesto desde el celular sigue con el siguiente más largo (o apagado)")
        await tm.set(0)
        tm._panel_until = tm._key_last = 0.0

        # el último minuto: cuenta regresiva, y una tecla lo retrasa
        st_log.clear()
        await tm.set(30)
        check(tm.note_key() is False and tm.until - time_mod.monotonic() > 1700,
              "antes del último minuto, las teclas son de la app (no lo retrasan)")
        tm.until = time_mod.monotonic() + 1.2
        tm._task.cancel()
        tm._task = asyncio.get_running_loop().create_task(tm._run_time())
        await asyncio.sleep(0.3)
        check(tm.warning and any(x.startswith("aviso:Se apaga en 1 s\nCualquier tecla: 15 minutos más") for x in st_log),
              f"cuenta regresiva en la TV, diciendo cómo retrasarlo: {st_log}")
        old_task = tm._task
        check(tm.note_key() is True and not tm.warning and 890 < tm.left() <= 900, "una tecla: 15 minutos más")
        await asyncio.sleep(0.05)
        check(old_task.done() and tm.active() and "aviso:15 minutos más · se apaga en 15 min" in st_log
              and not any(x.startswith("reposo") or x == "pausa" for x in st_log),
              f"y lo dice; no pausa ni entra en reposo: {st_log}")
        st_log.clear()
        vol_st["level"] = 40
        tm.until = time_mod.monotonic() + 0.05
        tm._task.cancel()
        tm._task = asyncio.get_running_loop().create_task(tm._run_time())
        await asyncio.sleep(0.08)  # ya bajando el volumen
        check(tm.warning and any(x.startswith("aviso:Bajando el volumen") for x in st_log) and vol_st["level"] < 40,
              f"bajando el volumen, también se puede retrasar: {st_log}")
        tm.note_key()
        await asyncio.sleep(0.05)
        check(vol_st["level"] == 40 and "pausa" not in st_log and tm.active() and 890 < tm.left() <= 900,
              f"retrasado mientras bajaba: el volumen vuelve a como estaba: {vol_st} {st_log}")
        await tm.set(0)
        check([st_mod.choice_text(c) for c in st_mod.CHOICES]
              == ["Sin temporizador", "En 15 minutos", "En 30 minutos", "En 45 minutos", "En 1 h", "En 1 h y media",
                  "Al terminar este tema o video"]
              and st_mod.left_text(3900) == "en 1 h 05 min" and st_mod.left_text(20) == "en menos de un minuto",
              "los textos")
    finally:
        (audio_st.available, audio_st.get_volume, audio_st.change_volume, np_st.players, st_mod.FADE_S,
         st_mod.TRACK_POLL_S) = saved_st

    print("Fechas de las fotos: guardadas")
    pdc = photodates_mod.PhotoDates(tmp / "fechas-vistas.json")
    pdc.pause_s = 0.0
    seen = tmp / "vistas"
    seen.mkdir()
    for i in range(photodates_mod.SAVE_SEEN_EVERY + 1):
        (seen / f"DSC{i:05d}.JPG").write_bytes(b"\xff\xd8\xff\xda\0\x02")
    pdc.date_of(str(seen / "DSC00000.JPG"))
    check(not (tmp / "fechas-vistas.json").exists() and pdc._data[str(seen / "DSC00000.JPG")] == "",
          "la fecha leída al mirar una foto queda en memoria…")
    for i in range(1, photodates_mod.SAVE_SEEN_EVERY):
        pdc.date_of(str(seen / f"DSC{i:05d}.JPG"))
    saved = json.loads((tmp / "fechas-vistas.json").read_text())["files"]
    check(len(saved) == photodates_mod.SAVE_SEEN_EVERY, f"…y se guarda cada {photodates_mod.SAVE_SEEN_EVERY}: {len(saved)}")
    pdc.date_of(str(seen / f"DSC{photodates_mod.SAVE_SEEN_EVERY:05d}.JPG"))
    pdc.flush()
    check(len(json.loads((tmp / "fechas-vistas.json").read_text())["files"]) == photodates_mod.SAVE_SEEN_EVERY + 1,
          "y al cerrar Fotos, las que falten (flush)")
    order: list = []
    real_exif = photodates_mod.exif_date

    def spy_exif(path):
        order.append(("exif", json.loads((tmp / "fechas-orden.json").read_text())["files"]
                      if (tmp / "fechas-orden.json").exists() else {}))
        return None
    photodates_mod.exif_date = spy_exif
    try:
        po = photodates_mod.PhotoDates(tmp / "fechas-orden.json")
        po.pause_s = 0.0
        po.update(["/x/DSC1.JPG", "/x/IMG_20170226_141339.jpg", "/x/IMG-20180321-WA0001.jpg"])
    finally:
        photodates_mod.exif_date = real_exif
    check(order and order[0][1].get("/x/IMG_20170226_141339.jpg") == "20170226"
          and order[0][1].get("/x/IMG-20180321-WA0001.jpg") == "20180321",
          "las del nombre se guardan primero (al instante); después, de a poco, las que hay que abrir")
    from tele_cec.apps import photos as photos_rd
    real_pd_dir = photos_rd.LOG_DIR
    photos_rd.LOG_DIR = tmp / "cache-rd"
    photos_rd.LOG_DIR.mkdir()
    (photos_rd.LOG_DIR / "fotos-abc.lst").write_text("/y/IMG_20100101_000000.jpg\n/y/b.jpg\n")
    (photos_rd.LOG_DIR / "fotos-abc.feh.lst").write_text("/y/no-esta.jpg\n")
    started: list = []
    real_dates = photodates_mod._dates
    photodates_mod._dates = SimpleNamespace(hold=None, start=lambda files: started.append(files) or True)
    try:
        prd = activities_mod.PhotosActivity({"folders": [str(tmp)]})
        ok = prd.resume_dates()
    finally:
        photos_rd.LOG_DIR = real_pd_dir
        photodates_mod._dates = real_dates
    check(ok and started == [["/y/IMG_20100101_000000.jpg", "/y/b.jpg"]],
          f"al arrancar el servicio, sigue con las fechas que falten de las listas guardadas: {started}")

    print("Datos de los archivos (Música y Videos)")
    from tele_cec.controller import menu as menu_ctl
    check([menu_ctl._contents_text(*a, ("tema", "temas")) for a in ((12, 0), (1, 3), (0, 2), (0, 1))]
          == ["12 temas", "1 tema y 3 subcarpetas", "en 2 subcarpetas", "en 1 subcarpeta"],
          "lo que tiene la carpeta, en vez de «con sus subcarpetas»")
    check([fileinfo_mod.quality(*wh) for wh in ((1920, 1080), (1620, 1080), (1280, 720), (3840, 1600), (640, 480))]
          == ["1080p", "1080p", "720p", "4K", "480p"], "la calidad del video (aunque esté recortado)")
    check(fileinfo_mod.video_text({"dur": 6533.2, "w": 1620, "h": 1080}) == ["1 h 49 min", "1080p"]
          and fileinfo_mod.duration_text(225.4) == "3:45", "duraciones")
    vdir = tmp / "vinfo"
    vdir.mkdir()
    (vdir / "rip.2019.1080p.mkv").write_bytes(b"x" * (2 << 20))
    probes: list = []
    orig_probe = fileinfo_mod._ffprobe

    def fake_probe(path):
        probes.append(path)
        return {"dur": 5400.0, "w": 1920, "h": 1080, "title": "La película", "subs": 2}
    fileinfo_mod._ffprobe = fake_probe
    try:
        vi_items = menu_ctl._file_items(vdir, activities_mod.VideosActivity({}))
        check([(i["name"], i["sub"]) for i in vi_items] == [("rip.2019.1080p", "1 h 30 min · 1080p · 2 MB · con subtítulos")],
              f"el video con el nombre del archivo (no el título de las etiquetas), duración, calidad, tamaño y "
              f"subtítulos de adentro: {vi_items}")
        tagged = activities_mod.VideosActivity({"tag_titles": True})
        check([i["name"] for i in menu_ctl._file_items(vdir, tagged)] == ["La película"]
              and "tele_cec_osd-tags=yes" in tagged.scripts()[-1]
              and "tele_cec_osd-tags=no" in activities_mod.VideosActivity({}).scripts()[-1]
              and "tele_cec_osd-tags=yes" in activities_mod.MusicActivity({}).scripts()[-1],
              "con tag_titles = true, el título de las etiquetas (Música siempre las usa)")
        menu_ctl._file_items(vdir, activities_mod.VideosActivity({}))
        check(len(probes) == 1 and json.loads((tmp / "videos-info.json").read_text())["files"],
              f"lo leído se guarda: la segunda vez no se vuelve a leer: {probes}")

        print("Seguir viendo (Videos)")
        peli = str(vdir / "rip.2019.1080p.mkv")
        wdir = resume_mod.WATCH_DIR
        wdir.mkdir(parents=True)
        (wdir / "AAA").write_text(f"# {peli}\nstart=4000.500000\n")      # como lo escribe mpv al cerrarlo
        (wdir / "BBB").write_text("# redirect entry\n# /una/carpeta\n")  # lo que deja de las carpetas
        vargs = activities_mod.VideosActivity({}).extra_args()
        check("--save-position-on-quit" in vargs and f"--watch-later-dir={wdir}" in vargs
              and "--write-filename-in-watch-later-config" in vargs
              and not any("watch-later" in a for a in activities_mod.VideosActivity({"resume": False}).extra_args()),
              f"mpv guarda dónde quedó al cerrarlo (salvo resume = false): {vargs}")
        check("--sub-scale=1.15" in vargs
              and "--sub-scale=1.3" in activities_mod.VideosActivity({"sub_scale": 1.3}).extra_args()
              and "--sub-scale=1.15" in activities_mod.VideosActivity({"sub_scale": "grande"}).extra_args(),
              f"subtítulos un poco más grandes (sub_scale; uno que no es número queda en 1.15): {vargs}")
        vi_items = menu_ctl._file_items(vdir, activities_mod.VideosActivity({}))
        check(vi_items[0]["sub"].startswith("quedó en 1:06:40 · 1 h 30 min") and vi_items[0]["resume"] == 4000.5
              and not (wdir / "BBB").exists(),
              f"en la lista dice dónde quedó (y se limpian las entradas de carpetas): {vi_items[0]}")
        real_videos = ctl.activities["videos"]
        ctl.activities["videos"] = activities_mod.VideosActivity({"folders": [str(vdir)]})
        switched: list = []

        async def fake_switch(item):
            switched.append(item)
            ctl._switching = False
        orig_switch = ctl._menu_switch
        ctl._menu_switch = fake_switch  # type: ignore[method-assign]
        try:
            _, its = ctl._picker_entries("videos", vdir)
            check(its[0]["name"] == "Seguir viendo: rip.2019.1080p" and its[0]["sub"] == "quedó en 1:06:40 de 1:30:00"
                  and its[0].get("direct") and its[1]["kind"] == "file",
                  f"arriba de todo, «Seguir viendo» con el último que quedó a la mitad: {[i['name'] for i in its]}")
            otra = tmp / "otra-carpeta" / "otro.2020.mkv"  # quedó a la mitad en otra carpeta (más reciente)
            otra.parent.mkdir()
            otra.write_bytes(b"")
            (wdir / "CCC").write_text(f"# {otra}\nstart=900\n")
            os.utime(wdir / "CCC", (time.time() + 60, time.time() + 60))
            _, its2 = ctl._picker_entries("videos", vdir)
            seguir = [i["path"] for i in its2 if i["name"].startswith("Seguir viendo")]
            check(seguir == [peli] and resume_mod.recent(3, within=otra.parent) == [(str(otra), 900.0)],
                  f"«Seguir viendo» solo con los de la carpeta actual (y sus subcarpetas): {seguir}")
            # La lista de carpetas: todos los que quedaron a la mitad (el más reciente primero) y, abajo de cada
            # carpeta, qué se está viendo adentro.
            sub = otra.parent / "Temporada 1"
            sub.mkdir()
            (sub / "cap.01.mkv").write_bytes(b"")
            (wdir / "DDD").write_text(f"# {sub / 'cap.01.mkv'}\nstart=600\n")
            os.utime(wdir / "DDD", (time.time() + 120, time.time() + 120))
            ctl.activities["videos"] = activities_mod.VideosActivity({"folders": [str(vdir), str(otra.parent)]})
            _, roots_its = ctl._picker_entries("videos", None)
            seguir = [i["path"] for i in roots_its if i["kind"] == "file"]
            dirs = {i["path"]: i["sub"] for i in roots_its if i["kind"] == "dir"}
            check(seguir == [str(sub / "cap.01.mkv"), str(otra), peli] and roots_its[3]["kind"] == "dir"
                  and all(i.get("direct") for i in roots_its[:3]),
                  f"en la lista de carpetas, todos los «Seguir viendo», del más reciente al más viejo: {seguir}")
            check(dirs[str(otra.parent)] == "viendo: La película (quedó en 10:00) y 1 más"
                  and dirs[str(vdir)].endswith("viendo: La película (quedó en 1:06:40)"),
                  f"abajo de cada carpeta, qué se está viendo adentro: {dirs}")
            _, its3 = ctl._picker_entries("videos", otra.parent)
            check(next(i["sub"] for i in its3 if i["kind"] == "dir") == "viendo: La película (quedó en 10:00)",
                  f"también en las subcarpetas: {[(i['name'], i['sub']) for i in its3]}")
            ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_path = True, "folders", "videos", sub
            ctl._picker_stack = [(otra.parent, 0), (None, 0)][::-1]
            await ctl._picker_back()
            check(ctl._menu_items[ctl._menu_sel]["path"] == str(sub),
                  f"◀ vuelve parado en la carpeta de la que se viene: {ctl._menu_items[ctl._menu_sel]}")
            await ctl._picker_back()
            check(ctl._menu_items[ctl._menu_sel]["path"] == str(otra.parent),
                  f"también en la lista de carpetas (con los «Seguir viendo» arriba): {ctl._menu_items[ctl._menu_sel]}")
            ctl.activities["videos"] = activities_mod.VideosActivity({"folders": [str(vdir)]})
            for n in ("CCC", "DDD"):
                (wdir / n).unlink()
            ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_path = True, "folders", "videos", vdir
            ctl._menu_items, ctl._menu_sel, ctl._picker_stack = its, 1, []
            await ctl._picker_choose(1)
            check([i["name"] for i in ctl.overlay.items] == ["▶ Seguir desde 1:06:40", "Desde el principio"]
                  and not switched, f"elegir el video pregunta: seguir o desde el principio: {ctl.overlay.items}")
            await ctl._picker_back()
            check(ctl._menu_items[0]["name"].startswith("Seguir viendo") and ctl._menu_sel == 1,
                  "◀ vuelve a la carpeta, en el mismo video")
            await ctl._picker_choose(1)
            await ctl._picker_choose(1)  # «Desde el principio»
            await ctl._macro_task
            check(switched and switched[-1]["folder"] == peli and not (wdir / "AAA").exists(),
                  f"desde el principio: se borra dónde quedó y se abre (mpv empieza de cero): {switched}")
            (wdir / "AAA").write_text(f"# {peli}\nstart=4000.5\n")
            ctl._menu_items, ctl._menu_sel, ctl._picker_stack = its, 0, []
            await ctl._picker_choose(0)  # la fila «Seguir viendo»: sin preguntar
            await ctl._macro_task
            check(switched[-1]["folder"] == peli and (wdir / "AAA").exists() and len(switched) == 2,
                  "«Seguir viendo» abre directo (mpv sigue desde ahí)")
            # Azul dos veces: quitar de «Seguir viendo» sin abrirlo (en su fila, la de arriba o el «¿Seguir desde…?»).
            ctl._menu_open = True
            await ctl._picker_show("videos", vdir, 0)
            check("Azul sacar" in ctl.overlay.hint, f"la línea de abajo avisa del azul: {ctl.overlay.hint}")
            await ctl.a_menu("delete")
            check((wdir / "AAA").exists() and "Azul otra vez" in ctl.overlay.hint,
                  f"azul una vez: pregunta: {ctl.overlay.hint}")
            its_was, sel_was, title_was = ctl._menu_items, ctl._menu_sel, ctl.overlay.title
            await ctl.a_menu("config")
            in_cfg = ctl._menu_mode
            await ctl.a_menu("avisos")
            await ctl.a_menu("back")
            check(in_cfg == "settings" and ctl._menu_mode == "folders" and ctl._menu_items is its_was
                  and ctl._menu_sel == ctl.overlay.sel == sel_was and ctl.overlay.title == title_was
                  and "Azul otra vez" not in ctl.overlay.hint and (wdir / "AAA").exists(),
                  f"Rojo y Amarillo también en una carpeta, y Atrás vuelve a la misma fila: {ctl.overlay.title}")
            await ctl.a_menu("delete")
            await ctl.a_menu("down")
            await ctl.a_menu("delete")
            check((wdir / "AAA").exists() and "Azul otra vez" in ctl.overlay.hint,
                  "otra tecla en el medio: no se quita (vuelve a preguntar)")
            await ctl.a_menu("delete")
            check(not (wdir / "AAA").exists() and len(switched) == 2
                  and not ctl._menu_items[0]["name"].startswith("Seguir viendo")
                  and ctl._menu_items[ctl._menu_sel]["path"] == peli and "Se sacó" in ctl.overlay.hint,
                  f"azul otra vez: lo quita sin abrirlo, parado en el mismo video: {ctl.overlay.hint}")
            await ctl.a_menu("delete")
            check("(este no)" in ctl.overlay.hint, f"sobre uno que no quedó a la mitad: {ctl.overlay.hint}")
            (wdir / "AAA").write_text(f"# {peli}\nstart=4000.5\n")
            await ctl._picker_show("videos", vdir, 1)
            await ctl._picker_choose(1)  # «¿Seguir desde…?»
            await ctl.a_menu("delete")
            await ctl.a_menu("delete")
            check(not (wdir / "AAA").exists() and ctl._menu_items[ctl._menu_sel]["path"] == peli
                  and ctl._menu_items[ctl._menu_sel]["kind"] == "file" and len(switched) == 2,
                  "también desde el «¿Seguir desde…?»: lo quita y vuelve a la carpeta")
            (wdir / "AAA").write_text(f"# {peli}\nstart=4000.5\n")
            (wdir / "AAA").write_text(f"# {peli}\nstart=5300\n")
            _, its = ctl._picker_entries("videos", vdir)
            check(not its[0]["name"].startswith("Seguir") and "quedó" not in its[0]["sub"],
                  f"si quedó en los créditos, como si se hubiera terminado: {[i['name'] for i in its]}")
            (wdir / "AAA").write_text(f"# {peli}\nstart=30\n")
            check(not resume_mod.positions(), "menos de un minuto visto: como si no se hubiera empezado")
        finally:
            ctl.activities["videos"] = real_videos
            ctl._menu_switch = orig_switch  # type: ignore[method-assign]
            ctl._menu_open, ctl._menu_mode, ctl._picker_stack = False, "activities", []
    finally:
        fileinfo_mod._ffprobe = orig_probe

    print("Carpetas: filtro T9 con los números")
    from tele_cec.controller.menu import t9_digits, t9_filter
    check(t9_digits("Ñandú 2") == "626382" and t9_digits("Seguir viendo: Año") == "266",
          f"T9: sin tildes, ñ = n, números quedan, signos no: {t9_digits('Ñandú 2')}")
    t9dir = tmp / "t9"
    for n in ("Amor", "Bonito", "Casa", "Ñandú", "zeta 2"):
        (t9dir / n).mkdir(parents=True)
    real_videos = ctl.activities["videos"]
    try:
        ctl.activities["videos"] = activities_mod.VideosActivity({"folders": [str(t9dir)]})
        ctl._menu_open, ctl._picker_t9, ctl._picker_stack = True, "", []
        await ctl._picker_show("videos", t9dir, 0)
        dirs = lambda: [i["name"] for i in ctl._menu_items if i["kind"] == "dir"]  # noqa: E731
        check("2–9 filtrar" in ctl.overlay.hint, f"la línea de abajo avisa: {ctl.overlay.hint}")
        await ctl.a_menu("pick:2")
        check(sorted(dirs()) == ["Amor", "Bonito", "Casa", "zeta 2", "Ñandú"], f"2 (abc): {dirs()}")
        await ctl.a_menu("pick:6")
        check(dirs() == ["Amor", "Bonito", "Ñandú"], f"26 (a/b/c + m/n/o): {dirs()}")
        check("filtro: abc mno" in ctl.overlay.title, f"el título muestra el filtro: {ctl.overlay.title}")
        await ctl.a_menu("pick:9")
        check(dirs() == ["Amor", "Bonito", "Ñandú"] and "Nada con" in ctl.overlay.hint,
              f"un número sin resultados no se suma: {ctl.overlay.hint}")
        await ctl.a_menu("pick:6")
        check(dirs() == ["Amor", "Bonito"], f"266 = «amo», «bon»: {dirs()}")
        await ctl.a_menu("pick:7")
        check(dirs() == ["Amor"], f"2667 = «amor»: {dirs()}")
        check("0 borra una letra" in ctl.overlay.hint, f"con filtro, la línea de abajo avisa del 0: {ctl.overlay.hint}")
        await ctl.a_menu("pick:0")
        check(dirs() == ["Amor", "Bonito"] and ctl._menu_mode == "folders", "0 borra la última letra")
        await ctl._picker_show("videos", t9dir, 0)
        check(dirs() == ["Amor", "Bonito"], "al volver a mostrar la misma carpeta, el filtro sigue")
        await ctl.a_menu("pick:1")
        check(dirs() == ["Amor", "Bonito"], "el 1 no filtra")
        for _ in range(3):
            await ctl.a_menu("pick:0")
        check(len(dirs()) == 5 and "filtro" not in ctl.overlay.title and "0 borra" not in ctl.overlay.hint,
              "borrando todos los números: sin filtro")
        await ctl.a_menu("pick:9")
        await ctl._picker_enter(next(i for i, it in enumerate(ctl._menu_items) if it["name"] == "zeta 2"))
        check(ctl._picker_path == t9dir / "zeta 2" and not ctl._picker_t9, "al entrar a una subcarpeta, sin filtro")
        await ctl.a_menu("left")
        check(ctl._picker_path == t9dir and len(dirs()) == 5 and ctl._menu_items[ctl._menu_sel]["name"] == "zeta 2",
              "◀ vuelve a la carpeta de arriba (no borra números), y el filtro se perdió al salir")
        check(t9_filter([{"kind": "empty", "name": "aaa"}], "2") == [], "la fila «vacía» no queda con un filtro")
    finally:
        ctl.activities["videos"] = real_videos
        ctl._menu_open, ctl._menu_mode, ctl._picker_stack, ctl._picker_t9 = False, "activities", [], ""

    print("Fotos: los modos del selector según lo que haya en la carpeta")
    if shutil.which("mpv"):
        fdirs = {k: tmp / "fmodos" / k for k in ("vacia", "solo-video", "fotos")}
        for d in fdirs.values():
            d.mkdir(parents=True)
        (fdirs["solo-video"] / "v.mp4").write_bytes(b"")
        (fdirs["fotos"] / "a.jpg").write_bytes(b"")
        def kinds(it: dict) -> list:  # [(modo, se puede)] del «¿Qué ver?»
            return [(c["mode"], c["enabled"]) for c in it.get("choices") or []]
        for k, want in (("vacia", (False, [])), ("solo-video", (True, [(None, False), ("mixed", True), ("videos", True)])),
                        ("fotos", (True, [(None, True), ("mixed", True), ("videos", False)]))):
            _, its = ctl._picker_entries("fotos", fdirs[k])
            plays = [it for it in its if it["kind"] == "play"]
            got = (plays[0]["enabled"], kinds(plays[0]))
            check(len(plays) == 1 and plays[0]["name"] == "▶ Ver esta carpeta" and got == want
                  and (k == "vacia" or "OK para elegir" in plays[0]["sub"]),
                  f"{k}: una sola fila «▶ Ver esta carpeta» (OK elige qué ver) = {got} · {plays[0]['sub']}")
        fphoto = ctl.activities["fotos"]
        real_kind = fphoto._kind_file
        fphoto._kind_file = lambda: tmp / "cache" / "fotos-modo-prueba"  # type: ignore[method-assign]
        try:
            fphoto.set_last_kind("videos")
            ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_stack = True, "folders", "fotos", []
            await ctl._picker_show("fotos", fdirs["solo-video"])
            await ctl._picker_choose(0)
            check(ctl.overlay.title.endswith("¿Qué ver?") and [it["name"] for it in ctl._menu_items][:3]
                  == ["▶ Solo fotos", "▶ Fotos y videos", "▶ Solo videos"] and ctl._menu_sel == 2
                  and ctl._menu_items[3]["name"].startswith("Orden: ") and ctl._t9_asking(),
                  f"OK pregunta qué ver, resaltado lo último elegido: {ctl.overlay.title} · {ctl._menu_sel}")
            old_order = fphoto.order
            fphoto.set_order("")
            first_order = ctl._menu_items[3]["name"]
            ctl._menu_sel = 3
            await ctl._picker_choose(3)
            now = ctl._menu_items[3]["name"]
            await ctl._picker_choose(3)
            check(ctl.overlay.title.endswith("¿Qué ver?") and len(ctl._menu_items) == 4 and ctl._menu_sel == 3
                  and first_order != now != ctl._menu_items[3]["name"] and fphoto.order in activities_mod.photos.ORDERS
                  and ctl._menu_items[3]["name"] == "Orden: " + activities_mod.photos.ORDER_NAMES[fphoto.order],
                  f"y al final «Orden»: OK pasa al siguiente (queda elegido, como con 2) sin salir: "
                  f"{first_order} → {now} → {ctl._menu_items[3]['name']}")
            fphoto.set_order(old_order or "")
            await ctl._picker_back()
            check(ctl._picker_path == fdirs["solo-video"] and ctl._menu_items[0]["name"] == "▶ Ver esta carpeta",
                  "Atrás vuelve a la carpeta")
            fphoto.set_last_kind("photos")
            await ctl._picker_show("fotos", fdirs["solo-video"])
            await ctl._picker_choose(0)
            check(ctl._menu_sel == 1, f"si lo último no se puede (no hay fotos), el primero que sí: {ctl._menu_sel}")
            sent = []
            real_switch = ctl._menu_switch
            async def fake_switch(target):
                sent.append(target)
            ctl._menu_switch = fake_switch  # type: ignore[method-assign]
            try:
                await ctl._picker_choose(2)
                await asyncio.sleep(0)
            finally:
                ctl._menu_switch = real_switch  # type: ignore[method-assign]
                ctl._switching = False
            check(sent and sent[0]["mode"] == "videos" and fphoto.last_kind() == "videos",
                  f"elegir «Solo videos» la abre así y queda resaltado para la próxima: {sent}")
        finally:
            fphoto._kind_file = real_kind  # type: ignore[method-assign]
            ctl._menu_open, ctl._menu_mode, ctl._picker_stack = False, "activities", []
        _, its = ctl._picker_entries("fotos", fdirs["vacia"])
        check(its[0]["sub"] == "No hay fotos ni videos en esta carpeta", f"y dice por qué: {its[0]['sub']}")
        (fdirs["fotos"] / "2016").mkdir()
        orig_counts = fotos.counts
        fotos.counts = lambda folder: (49403, 2016)  # type: ignore[method-assign]  # ya recorrida
        try:
            _, its = ctl._picker_entries("fotos", fdirs["fotos"])
        finally:
            fotos.counts = orig_counts  # type: ignore[method-assign]
        first = next(it for it in its if it["kind"] == "play")
        check(first["sub"] == "49.403 fotos y 2.016 videos · 1 subcarpeta · al azar · OK para elegir: solo fotos, "
                              "con videos o solo videos"
              and [c["sub"] for c in first["choices"]] == ["49.403 fotos · al azar",
                                                           "49.403 fotos y 2.016 videos · al azar",
                                                           "2.016 videos · al azar"],
              f"ya recorrida, con subcarpetas: cuántas hay de cada cosa: {first['sub']} · {first['choices']}")
        _, its = ctl._picker_entries("fotos", fdirs["fotos"])
        check(its[0]["sub"].startswith("1 foto · 1 subcarpeta · al azar · OK para elegir"),
              f"sin recorrer todavía: {its[0]['sub']}")
        _, its = ctl._picker_entries("fotos", fdirs["solo-video"])
        check(its[0]["sub"].startswith("1 video · OK para elegir"), f"sin subcarpetas, solo un video: {its[0]['sub']}")

    print("app:<actividad> (para ponerla en un color)")
    await ctl.run_action("app:tidal")
    start = len(log)
    await ctl.run_action("app:videos")
    check(opened(log[start:]) == ["music:quit", "videos:open"], f"app:videos cambia directo: {opened(log[start:])}")

    print("Standby de la TV")
    async def by_tv() -> str:  # el sonido sale por la TV (sin preguntarle a la PipeWire de esta compu)
        return ""
    async def by_bt() -> str:
        return "bluetooth"
    ctl._sound_off_tv = by_tv
    log.clear()
    await ctl._pause_if_playing()
    check(log == ["mpv:pause"], f"con Videos: los pausa: {log}")
    await ctl.run_action("app:tidal")
    log.clear()
    await ctl._pause_if_playing()
    check(log == ["mpris:pause"], f"con Tidal sonando: pausa la música: {log}")

    print("Música de fondo mientras pasan las fotos")
    fotos.content = True
    out = await press("ROOT_MENU", "NUMBER4")
    check("music:quit" not in out and opened(out) == ["fotos:open"],
          f"abrir Fotos con Tidal sonando no cierra la música: {opened(out)}")
    check(await ctl.context() == "fotos" and ctl.current_app() == "fotos",
          "las teclas van a Fotos (la que está en pantalla)")
    out = await press("PAUSE_PLAY_FUNCTION")
    check(out[:1] == ["mpris:play-pause"] and any(x.startswith("ov:toast:♪") for x in out),
          f"⏯ maneja la música (y avisa qué suena): {out}")
    out = await press("FAST_FORWARD", "REWIND")
    check(out == ["feh:next", "feh:previous"], f"⏩ ⏪ pasan las fotos aunque suene música: {out}")
    out = await press("FORWARD", "FORWARD")
    check([x for x in out if x.startswith("feh:")] == ["feh:h", "feh:Up", "feh:Up"]
          and await ctl.context() == "fotos_zoom", f"Canal + (⏭ en el Philips) empieza el zoom directo y acerca: {out}")
    out = await press("BACKWARD", "BACKWARD", "BACKWARD")
    check([x for x in out if x.startswith("feh:")] == ["feh:Down", "feh:KP_Divide", "feh:h", "feh:h", "feh:Down"]
          and fotos.zoom == -1
          and await ctl.context() == "fotos_zoom",
          f"Canal − aleja; desde la foto entera sigue: más chica que la pantalla: {out}")
    out = await press("RIGHT")
    check([x for x in out if x.startswith("feh:")][:1] == ["feh:next"] and fotos.zoom == 0,
          f"alejada (más chica que la pantalla), ▶ pasa a la foto siguiente: {out}")
    await press("BACKWARD")
    out = await press("EXIT")
    check(fotos.zoom == 0 and "feh:KP_Divide" in out and await ctl.context() == "fotos",
          f"alejada, Atrás vuelve directo a la foto entera: {out}")
    out = await press("BACKWARD", "FORWARD")
    check(fotos.zoom == 0 and [x for x in out if x.startswith("feh:")][:2] == ["feh:h", "feh:Down"]
          and await ctl.context() == "fotos", f"sin zoom, Canal − empieza el zoom alejando; Canal + vuelve: {out}")
    out = await press("FORWARD")
    out = await press("FAST_FORWARD")
    check([x for x in out if x.startswith("feh:")][:1] == ["feh:next"] and fotos.zoom == 0
          and await ctl.context() == "fotos", f"con zoom, ⏩ pasa a la foto siguiente (y sale del zoom): {out}")
    out = await press("UP", "FORWARD")
    out = await press("PLAY")
    check(await ctl.context() == "fotos", f"⏯ con zoom: foto entera y sigue: {out}")
    out = await press("SELECT", "RIGHT")
    check(out == ["feh:h", "feh:next"], f"OK pausa las fotos y ▶ pasa de foto: {out}")
    log.clear()
    await fotos._set_video(True)
    check(log == ["mpis:pause".replace("mpis", "mpris")] and ctl._music_by_video,
          f"suena un video de Fotos: la música se pausa: {log}")
    ctl.music.state = "Paused"
    out = await press("PAUSE_PLAY_FUNCTION")
    check(out == ["feh:h"], f"mientras suena el video, ⏯ es del video (no de la música): {out}")
    await press("PAUSE_PLAY_FUNCTION")
    log.clear()
    await fotos._set_video(False)
    check(log == ["mpris:play"] and not ctl._music_by_video, f"terminó el video: la música sigue: {log}")
    ctl.music.state = "Playing"
    await press("SELECT")
    await press("ROOT_MENU")
    tid = next(it for it in ctl.overlay.items if it["id"] == "tidal")
    check(tid.get("badge") == "sonando", f"en el menú Tidal figura «sonando»: {tid}")
    await press("EXIT")
    ctl.music.state = "Paused"
    await press("ROOT_MENU")
    tid = next(it for it in ctl.overlay.items if it["id"] == "tidal")
    check(tid.get("badge") == "en pausa", f"con la música en pausa, Tidal figura «en pausa»: {tid}")
    await press("EXIT")
    ctl.music.state = ""
    await press("ROOT_MENU")
    tid = next(it for it in ctl.overlay.items if it["id"] == "tidal")
    check(tid.get("badge") == "abierto", f"High Tide abierto sin nada cargado: «abierto»: {tid}")
    await press("EXIT")
    ctl.music.state = "Playing"
    log.clear()
    await ctl.run_action("app:tidal")
    check("fotos:close" in log and "music:launch" not in log and "music:cmd:show" in log
          and ctl.current_app() == "tidal",
          f"elegir Tidal (de fondo) desde Fotos cierra las fotos y muestra Tidal, sin reabrirlo: {log}")
    out = await press("ROOT_MENU", "NUMBER4")
    check(opened(out) == ["fotos:open"] and ctl.current_app() == "fotos", f"y se vuelve a las fotos: {out}")
    log.clear()
    await ctl._pause_if_playing()
    check(log == ["mpris:pause"], f"standby con fotos y música: pausa la música: {log}")
    ctl._sound_off_tv = by_bt
    log.clear()
    await ctl._pause_if_playing()
    check(log == [], f"con el sonido por Bluetooth, la música sigue aunque se apague la TV: {log}")
    log.clear()
    await ctl._pause_if_playing(everything=True)
    check(log == ["mpris:pause"], f"pero al entrar en reposo se pausa igual: {log}")
    ctl._sound_off_tv = by_tv
    out = await press("ROOT_MENU", "NUMBER1")
    check("fotos:close" in out and "music:quit" in out and "browser:launch" in out,
          f"ir a Netflix cierra las fotos y la música: {opened(out)}")
    fotos.on = False
    out = await press("ROOT_MENU", "NUMBER4")
    out = await press("PAUSE_PLAY_FUNCTION", "FAST_FORWARD")
    check(out == ["feh:h", "feh:next"], f"sin música, ⏯ pausa las fotos y ⏩ pasa de foto: {out}")
    out = await press("PLAY", "PLAY")
    check(out == ["feh:h"] and not fotos.paused, f"sin música, ▶ sigue la presentación si estaba en pausa (y nada más): {out}")
    out = await press("PAUSE")
    check(out == ["feh:h"] and fotos.paused, f"sin música, ⏸ la pausa: {out}")
    await press("PAUSE")

    print("Ayuda")
    out = await press("ROOT_MENU")
    for _ in range(6):
        if ctl.overlay.items[ctl._menu_sel]["id"] == "_help":
            break
        await press("UP")
    out = await press("SELECT")
    check(out == ["ov:help:Ayuda · Fotos"] and await ctl.context() == "menu",
          f"«Ayuda» en el menú empieza por la app que está abierta: {out}")
    await press("EXIT", "EXIT")
    ctl._ctx = await ctl.context()
    out = await press("DOT")
    check(out == ["ov:help:Ayuda · Fotos"], f"• en la app, la de la app: {out}")
    await press("F4_YELLOW")
    out = await press("EXIT")
    check(out == ["ov:help:Ayuda · Fotos"], f"Atrás desde Avisos vuelve a la misma página de la Ayuda: {out}")
    check(any(k.startswith("Rojo") and "Girar" in d for k, d in ctl.overlay.help_rows),
          f"y lista las teclas de esa app: {ctl.overlay.help_rows[:4]}")
    out = await press("RIGHT")
    check(out and out[-1].startswith("ov:help:Ayuda · Fotos · con zoom"), f"▶ pasa a la página siguiente: {out}")
    out = await press("PLAY")
    check(out == [], f"en la ayuda las demás teclas no hacen nada: {out}")
    out = await press("EXIT")
    check(out == ["ov:hide"] and not ctl._menu_open, f"Atrás la cierra: {out}")
    await ctl.run_action("app:tidal")
    ctl._ctx = await ctl.context()
    out = await press("HELP")
    check(out == ["ov:help:Ayuda · Tidal · controles (después de 0)"], f"la tecla Ayuda abre la ayuda de la app actual: {out}")
    out = await press("EXIT")
    check(out == ["ov:hide"] and not ctl._menu_open, f"Atrás la cierra: {out}")
    out = await press("DOT")
    check(out == ["ov:help:Ayuda · Tidal · controles (después de 0)"],
          f"el punto (•) también: muchas TVs no mandan Info por CEC: {out}")
    await press("EXIT")

    print("YouTube")
    from tele_cec.controller import web as ctl_web
    from tele_cec.ui import help as help_mod_nav
    class FakeYouTube(FakeProcMixin, activities_mod.YouTubeActivity):
        def __init__(self, log):
            activities_mod.YouTubeActivity.__init__(self, {})
            self.setup(log)
            self.mpris = FakeMpris(log, "firefox")
    yt = FakeYouTube(log)
    ctl.activities["youtube"] = yt
    out = await ctl.run_action("app:youtube") or log[-3:]
    check(ctl.current_app() == "youtube" and await ctl.context() == "youtube", "app:youtube abre YouTube (contexto 'youtube')")
    out = await press("DOWN", "RIGHT", "SELECT", "EXIT", "PAUSE_PLAY_FUNCTION", "FAST_FORWARD", "F1_BLUE")
    check(out == ["wtype:Down", "wtype:Right", "wtype:Return", "wtype:Escape", "firefox:play-pause", "firefox:seek+60",
                  "ov:toast:Para ir al inicio con Azul, cerrá YouTube y abrilo de nuevo"],
          f"flechas, OK y Atrás van tal cual a YouTube; ⏯ y ⏩ (1 min) por MPRIS; azul = inicio (sin canal: avisa): {out}")
    out = await press("CHANNEL_UP", "CHANNEL_DOWN", "STOP")
    check(out == ["firefox:next", "firefox:previous", "wtype:Escape"],
          f"Canal ± = video siguiente / anterior (sin canal de control, por MPRIS); ■ = salir del video: {out}")
    rows = dict((d, k) for k, d in help_rows(ctl, "youtube"))
    check("Elegir / OK" in rows and "Volver" in rows, f"la ayuda tiene página de YouTube: {list(rows)[:5]}")
    await ctl.run_action("app:tidal")
    check(not yt.on, "abrir otra app cierra YouTube")
    del ctl.activities["youtube"]

    print("Navegador")
    from tele_cec.apps import navegador as nav_mod
    from tele_cec.apps.navegador import favicons as fav_mod
    real_fav = (fav_mod.LOG_DIR, fav_mod.ensure, fav_mod._fetch)
    fav_mod.LOG_DIR = tmp / "cache-fav"
    fav_mod.ensure = lambda urls: None  # type: ignore[assignment]  (sin salir a internet en las pruebas)
    from tele_cec.apps.navegador.t9 import T9
    t9 = T9(1000)
    seq = [t9.press(k, now=1.0 + i * 0.2) for i, k in enumerate(("2", "2", "2", "6", "0"))]
    check([(c, r) for c, r, _l, _i in seq] == [("a", False), ("b", True), ("c", True), ("m", False), (" ", False)]
          and seq[1][2] == "abc2" and seq[1][3] == 1,
          f"T9: el mismo número seguido pasa a la letra siguiente (reemplaza); otro número, letra nueva; 0 espacio: {seq}")
    check(t9.press("2", now=1.9)[0] == "a" and t9.press("2", now=5.0)[0] == "a",
          "después de un rato (t9_ms) la misma tecla empieza de nuevo")
    check(t9.next_mode() == "ABC" and t9.press("3", now=6.0)[0] == "D" and t9.next_mode() == "123"
          and t9.press("3", now=6.1) == ("3", False, "", 0) and t9.next_mode() == "abc", "modos: abc → ABC → 123 → abc")
    check(t9.press("x") == ("", False, "", 0) and t9.press("1", now=9.0)[0] == ".", "una tecla que no es número: nada; 1 = signos")
    check(nav_mod.target_url("clarin.com") == "https://clarin.com" and nav_mod.target_url("http://x.y/z?a=1") == "http://x.y/z?a=1"
          and nav_mod.target_url("clima mañana") == "https://www.google.com/search?q=clima+ma%C3%B1ana"
          and nav_mod.target_url("hola", "https://duckduckgo.com/?q={q}") == "https://duckduckgo.com/?q=hola"
          and nav_mod.target_url("  ") == "",
          "«Ir a»: una dirección (con o sin https://) o una búsqueda en el buscador configurado")
    check(nav_mod.allowed_url("https://es.wikipedia.org/wiki/Pi") and not nav_mod.allowed_url("file:///etc/passwd")
          and not nav_mod.allowed_url("javascript:alert(1)") and not nav_mod.allowed_url("about:config"),
          "desde el celular solo páginas web (http, https)")
    bms = nav_mod.bookmarks_from({"bookmarks": ["infobae.com", {"name": "Wiki", "url": "https://es.wikipedia.org"}, {"name": "sin"}]})
    check(bms == [{"name": "infobae.com", "url": "https://infobae.com"}, {"name": "Wiki", "url": "https://es.wikipedia.org"}]
          and [b["name"] for b in nav_mod.bookmarks_from({})] == ["Google", "DuckDuckGo", "Wikipedia"],
          f"los sitios: una dirección sola sirve; sin url se saltea; sin la lista, unos de muestra: {bms}")
    wa = nav_mod.WebActivity({"profile": str(tmp / "nav-perfil"), "bookmarks": [{"name": "Wiki", "url": "https://es.wikipedia.org"}]},
                             {"engine": "firefox", "reduce_effects": True})
    wargs = wa.browser.args(wa.home_url())
    check(wa.browser.port == 9223 and wa.browser.unit == "navegador-firefox" and "--kiosk" in wargs
          and "--no-remote" in wargs and str(tmp / "nav-perfil") in wargs and "9223" in wargs,
          f"Firefox aparte: perfil propio, puerto de control 9223 (no el 9222 de Netflix), scope propio: {wargs}")
    wprefs = wa.browser.firefox_prefs()
    check(wprefs.get("layout.css.devPixelsPerPx") == "1.5" and wprefs.get("browser.link.open_newwindow") == 1
          and wprefs.get("ui.prefersReducedMotion") == 1 and wprefs.get("app.normandy.enabled") is False
          and wprefs.get("extensions.autoDisableScopes") == 0 and wprefs.get("permissions.default.geo") == 2,
          "sus preferencias: todo al 150 %, sin ventanas nuevas, sin animaciones ni trabajo de fondo (como Netflix), "
          "extensiones copiadas habilitadas, sin preguntar por ubicación")
    check("layout.css.devPixelsPerPx" not in nav_mod.WebActivity({"scale": 1.0}, {}).prefs(), "scale = 1.0: como una PC")
    icons_dir = Path(nav_mod.__file__).resolve().parent.parent.parent / "ui" / "icons"
    check(nav_mod.WebActivity({}, {}).icon == "firefox.svg" and nav_mod.WebActivity({}, {"engine": "chromium"}).icon
          == "chromium.svg" and nav_mod.WebActivity({"icon": "x.svg"}, {"engine": "chromium"}).icon == "x.svg"
          and (icons_dir / "firefox.svg").is_file() and (icons_dir / "chromium.svg").is_file(),
          "el ícono del Navegador es el del navegador configurado (Firefox o Chromium)")
    page_html = wa.start_page_html()
    check(wa.home_url() == (tmp / "nav-perfil" / "inicio.html").as_uri() and (tmp / "nav-perfil" / "inicio.html").is_file()
          and 'href="https://es.wikipedia.org"' in page_html and "<small>" not in page_html and "0 escribir" in page_html and "1 guardar" in page_html,
          "la página de inicio: un archivo propio con los sitios en cuadros grandes (sin números)")
    check(nav_mod.WebActivity({"home": "https://www.google.com"}, {}).home_url() == "https://www.google.com"
          and nav_mod.WebActivity({}, {"engine": "chromium"}).profile.name == "chromium-navegador"
          and any(a.startswith("--force-device-scale-factor=1.5") for a in
                  nav_mod.WebActivity({"profile": str(tmp / "nav-ch")}, {"engine": "chromium"}).browser.args("https://x")),
          "home propia; con Chromium, perfil chromium-navegador y la escala como flag")
    check(wa.source() == ("Wiki", True) and "window.__tcnav" in wa.script and wa.version in wa.script, "en el menú, los sitios; el script con su versión")

    # el ícono de cada sitio (favicon)
    import io as io_mod
    from PIL import Image as PILImage

    def png_bytes(w, h, color=(255, 0, 0, 255), fmt="PNG"):
        b = io_mod.BytesIO()
        PILImage.new("RGBA", (w, h), color).save(b, fmt)
        return b.getvalue()
    page_links = ('<link rel="icon" href="/a.svg"><link rel="shortcut icon" href="/f.ico">'
                  '<link rel="apple-touch-icon" sizes="180x180" href="t.png"><link rel="mask-icon" href="/m.png">'
                  '<meta itemprop="image" content="/logo128.png">')
    check(fav_mod.icon_links(page_links, "https://x.example/p/") == ["https://x.example/p/t.png", "https://x.example/f.ico"]
          and fav_mod.meta_images(page_links, "https://x.example/") == ["https://x.example/logo128.png"],
          "los íconos que declara la página: el más grande primero, sin SVG ni mask-icon; y el logo de <meta itemprop>")
    small, side = fav_mod.to_png(png_bytes(32, 32))
    check(side == 32 and PILImage.open(io_mod.BytesIO(small)).size == (128, 128) and fav_mod.to_png(b"no") is None
          and fav_mod.to_png(png_bytes(8, 8)) is None and fav_mod.to_png(png_bytes(300, 100), square=True) is None
          and fav_mod.to_png(png_bytes(64, 32))[1] == 64, "a PNG de 128 px (las chicas se agrandan); una imagen que no es "
          "cuadrada no vale como logo; una diminuta o algo que no es imagen, no")
    ico = io_mod.BytesIO()
    PILImage.new("RGBA", (48, 48), (0, 0, 255, 255)).save(ico, "ICO", sizes=[(16, 16), (48, 48)])
    check(fav_mod.to_png(ico.getvalue())[1] == 48, "de un .ico, el tamaño más grande")
    # las claves de los sitios que la piden con la ventanita del navegador
    from tele_cec.apps.navegador import claves as claves_mod
    claves_mod.FILE = tmp / "claves-sitios.json"
    check(claves_mod.for_url("http://10.0.0.1:9091/") is None, "sin claves-sitios.json, ninguna clave")
    claves_mod.FILE.write_text('{"10.0.0.1:9091": {"user": "u", "password": "p"}, "nas.example": {"user": "n", "password": "q"}}')
    claves_mod.FILE.chmod(0o644)
    check(claves_mod.for_url("http://10.0.0.1:9091/") is None, "si lo pueden leer otros usuarios, no se usa")
    claves_mod.FILE.chmod(0o600)
    check(claves_mod.for_url("http://10.0.0.1:9091/web/") == ("u", "p") and claves_mod.for_url("http://10.0.0.1/") is None
          and claves_mod.for_url("http://10.0.0.1:4714/") is None and claves_mod.for_url("https://nas.example/x") == ("n", "q")
          and claves_mod.for_url("http://nas.example:81/") is None and claves_mod.for_url("http://nas.example.otro/") is None,
          "la clave va solo a ese sitio y puerto")
    claves_mod.FILE.unlink()
    fetched_fav: list = []
    site_files = {"https://sitio.example/": (page_links.encode(), "https://sitio.example/"),
                  "https://sitio.example/p/t.png": (png_bytes(40, 40), ""), "https://sitio.example/f.ico": (png_bytes(32, 32), ""),
                  "https://sitio.example/apple-touch-icon.png": (png_bytes(120, 120), "")}

    def fake_fav_fetch(url):
        fetched_fav.append(url)
        if url not in site_files:
            raise OSError("404")
        return site_files[url]
    fav_mod._fetch = fake_fav_fetch  # type: ignore[assignment]
    got_fav = fav_mod.fetch("https://sitio.example/algo")
    check(got_fav == tmp / "cache-fav" / "favicons" / "sitio.example.png" and fav_mod.path_for("sitio.example") == got_fav
          and fetched_fav[-1] == "https://sitio.example/apple-touch-icon.png",
          f"se queda con el más grande (y deja de buscar al encontrar uno de 96 px o más): {fetched_fav}")
    fetched_fav.clear()
    check(fav_mod.fetch("https://sitio.example/") == got_fav and not fetched_fav, "la segunda vez, de la caché")
    check(fav_mod.fetch("https://nada.example/") is None and fav_mod._failed_recently("nada.example")
          and fav_mod.fetch("https://nada.example/") is None and fetched_fav.count("https://nada.example/") == 1,
          "sin ícono: se recuerda y no se vuelve a pedir enseguida")
    check(fav_mod.path_for("../etc") is None and fav_mod.host_of("javascript:x") == "", "solo nombres de sitio")
    wfav = nav_mod.WebActivity({"profile": str(tmp / "nav-perfil"), "bookmarks": [{"name": "S", "url": "https://sitio.example/x"}]}, {})
    check(wfav.favicon("https://sitio.example/x") == got_fav and got_fav.as_uri() in wfav.start_page_html(),
          "en la página de inicio, cada sitio con su ícono")
    # uBlock: el del Firefox de siempre
    real_profiles = nav_mod.USER_PROFILES
    (tmp / "ffuser" / "abc.default-release" / "extensions").mkdir(parents=True)
    (tmp / "ffuser" / "abc.default-release" / "extensions" / nav_mod.UBLOCK_XPI).write_bytes(b"xpi")
    nav_mod.USER_PROFILES = (str(tmp / "ffuser" / "*" / "extensions"),)
    try:
        wub = nav_mod.WebActivity({"profile": str(tmp / "nav-ub")}, {})
        check(wub.user_ublock() == tmp / "ffuser" / "abc.default-release" / "extensions" / nav_mod.UBLOCK_XPI,
              "encuentra el uBlock del Firefox de siempre")
        wub._copy_extensions()
        check((tmp / "nav-ub" / "extensions" / nav_mod.UBLOCK_XPI).read_bytes() == b"xpi"
              and wub.prefs().get("extensions.startupScanScopes") == 1, "y lo copia al perfil del Navegador (habilitado solo)")
        wno = nav_mod.WebActivity({"profile": str(tmp / "nav-noub"), "ublock": False}, {})
        wno._copy_extensions()
        check(not (tmp / "nav-noub" / "extensions").exists(), "ublock = false: no")
    finally:
        nav_mod.USER_PROFILES = real_profiles

    # site_scale: el zoom por sitio de Firefox (content-prefs.sqlite), relativo a scale
    import sqlite3

    def zooms(prof):
        con = sqlite3.connect(prof / "content-prefs.sqlite")
        try:
            return dict(con.execute("SELECT g.name, p.value FROM prefs p JOIN groups g ON g.id = p.groupID "
                                    "JOIN settings s ON s.id = p.settingID WHERE s.name = ?", (nav_mod.ZOOM_PREF,)))
        finally:
            con.close()
    wz = nav_mod.WebActivity({"profile": str(tmp / "nav-zoom"), "scale": 1.5,
                              "site_scale": {"192.168.0.8": 1.2, "NAS.local": "1.5", "malo": "x"}}, {})
    wz._site_zoom()
    z = zooms(tmp / "nav-zoom")
    check(z == {"192.168.0.8": 0.8, "nas.local": 1.0}, f"site_scale: crea content-prefs.sqlite con el zoom de cada sitio (1.2 / 1.5 = 0.8): {z}")
    wz.cfg["site_scale"] = {"nas.local": 1.0}
    wz._site_zoom()
    z = zooms(tmp / "nav-zoom")
    check(z == {"nas.local": round(1.0 / 1.5, 4)}, f"cambiarlo lo actualiza, y el que se saca de la lista vuelve al de siempre: {z}")
    con = sqlite3.connect(tmp / "nav-zoom" / "content-prefs.sqlite")
    con.execute("INSERT INTO groups(name) VALUES ('otro.com')")
    con.execute("INSERT INTO prefs(groupID, settingID, value) VALUES ((SELECT id FROM groups WHERE name = 'otro.com'), "
                "(SELECT id FROM settings WHERE name = ?), 1.3)", (nav_mod.ZOOM_PREF,))
    con.commit()
    con.close()
    wz.cfg["site_scale"] = {}
    wz._site_zoom()
    check(zooms(tmp / "nav-zoom") == {"otro.com": 1.3}, "sin site_scale saca solo los que puso tele-cec (no los de otro)")

    class FakeNavPage:
        """La página con nav.js simulada: anota los comandos y se comporta como un campo de texto."""

        def __init__(self, log):
            self.log, self.ctx, self.value, self.text_next, self.gobox = log, "page", "", False, False
            self.url, self.mxy = "https://x.example/p", None

        async def evaluate(self, expr, timeout=10.0):
            m = re.search(r'cmd\("([a-zA-Z]+)", (\[.*\])\)', expr)
            name, args = m.group(1), json.loads(m.group(2))
            self.log.append("web:" + name + ("" if not args else ":" + ":".join(map(str, args))))
            if name == "ctx":
                return {"ctx": self.ctx, "gobox": self.gobox, "url": self.url, "title": "Una página - El sitio"}
            if name == "mouse":
                if args[0] == "show":
                    self.mxy = (args[1] if args[1] is not None else 640, args[2] if args[2] is not None else 360)
                    return {"on": True, "x": self.mxy[0], "y": self.mxy[1]}
                if args[0] == "move":
                    self.mxy = (max(0, min(1279, self.mxy[0] + args[1])), max(0, min(719, self.mxy[1] + args[2])))
                    return {"x": self.mxy[0], "y": self.mxy[1]}
                if args[0] == "where":
                    return {"on": self.mxy is not None, "x": self.mxy[0], "y": self.mxy[1], "text": False} if self.mxy else {"on": False}
                if args[0] == "hide":
                    self.mxy = None
                    return {"on": False}
            if name == "activate":
                if self.text_next:
                    numeric = self.text_next == "numeric"
                    self.ctx, self.text_next = "text", False
                    return {"text": True, "numeric": numeric, "label": "tamaño" if numeric else "buscar"}
                return {"x": 10, "y": 20, "label": "Link"}
            if name == "type":
                self.value = (self.value[:-1] if args[1] else self.value) + args[0]
                return {"ok": True}
            if name == "submit":
                if self.gobox:
                    self.ctx, self.gobox, v = "page", False, self.value
                    return {"go": v}
                return {"enter": True}
            if name == "back":
                self.ctx, self.gobox = "page", False
                return {"done": getattr(self, "back_done", "blur")}
            if name == "go":
                self.ctx, self.gobox, self.value = "text", True, ""
                return {"ok": True}
            if name == "clear":
                self.value = ""
                return {"ok": True}
            if name == "playPause":
                return {"none": True}
            return {}

        async def navigate(self, url):
            self.log.append("web:navigate:" + url)

        async def key_press(self, name):
            self.log.append("web:key:" + name)

        async def mouse_click(self, x, y):
            self.log.append(f"web:click:{x},{y}")

        async def mouse_move(self, x, y):
            self.log.append(f"web:move:{x},{y}")

        async def reload(self):
            self.log.append("web:reload")

        async def bring_to_front(self):
            pass

        async def close(self):
            pass

    class FakeWeb(nav_mod.WebActivity):
        def __init__(self, log):
            super().__init__({"profile": str(tmp / "nav-perfil"), "bookmarks": [
                {"name": "Wiki", "url": "https://es.wikipedia.org"}, {"name": "Clarín", "url": "https://www.clarin.com"}]},
                {"engine": "firefox"})
            self.log, self.on, self.fake = log, False, FakeNavPage(log)

        def installed(self):
            return True

        def running(self):
            return self.on

        async def active(self):
            return self.on

        async def open(self, url=None):
            if url is None:
                url, self.want_url = self.want_url, None
            self.log.append("navegador:open" + (f":{url}" if url and url != self.home_url() else ""))
            self.on, self.page = True, self.fake
            return True

        async def close(self):
            self.log.append("navegador:close")
            self.on, self.page = False, None

        async def _ensure_page(self):
            return self.on

    wf = FakeWeb(log)
    ctl.activities["navegador"] = wf
    await ctl.run_action("app:navegador")
    check(ctl.current_app() == "navegador" and await ctl.context() == "navegador" and wf.page is wf.fake,
          "app:navegador abre el Navegador (contexto 'navegador')")
    out = await press("DOWN", "RIGHT", "SELECT", "EXIT", "F1_BLUE", "CHANNEL_DOWN", "NUMBER2", "PAUSE_PLAY_FUNCTION")
    check(out == ["web:ctx", "web:nav:down", "web:ctx", "web:nav:right", "web:ctx", "web:activate", "web:click:10,20",
                  "web:clicked", "web:ctx",
                  "web:back", "web:ctx", "web:navigate:" + wf.home_url(), "web:ctx", "web:scroll:down", "web:ctx",
                  "web:ctx", "web:playPause:",
                  "ov:toast:No hay ningún video en esta página"],
          f"flechas = moverse, OK = clic de verdad (y pregunta si le llegó), Atrás, azul = inicio, Canal− = página "
          f"abajo, 2 = nada (los sitios, con el amarillo), ⏯: {out}")
    closed_web = []
    real_close_web = ctl.a_close

    async def fake_close_web(ident: str) -> None:
        closed_web.append(ident)
    ctl.a_close = fake_close_web  # type: ignore[method-assign]
    wf.fake.back_done = "none"
    await press("EXIT")
    check(closed_web == ["navegador"], f"en la primera página (sin a dónde volver), Atrás cierra el Navegador: {closed_web}")
    del wf.fake.back_done
    ctl.a_close = real_close_web  # type: ignore[method-assign]

    async def hold(name: str, times: int, gap: float = 0.0) -> list[str]:
        """Un botón mantenido: la tecla repetida sin «soltado» en el medio."""
        start = len(log)
        for _ in range(times):
            await ctl.handle_key(parse_key(name))
            if gap:
                await asyncio.sleep(gap)
        return log[start:]
    out = await hold("DOWN", 3)
    ctl._released = True
    check(out.count("web:nav:down") == 3, f"▼ mantenido sigue bajando (web:nav se repite): {out}")
    out = await hold("SELECT", 3)
    ctl._released = True
    check(out.count("web:activate") == 1, f"OK mantenido abre una sola vez: {out}")
    wf.fake.text_next = True
    out = await press("SELECT")
    check(out[-2:] == ["web:activate", "ov:toast:" + ctl_web.TEXT_HINT] and await ctl.context() == "navegador_text",
          f"OK en un campo de texto: entra a escribir (contexto 'navegador_text'): {out}")
    out = await press("NUMBER2", "NUMBER2", "NUMBER6", "NUMBER0", "F2_RED", "NUMBER4")
    check(wf.fake.value == "bm g" and "web:type:a:False:abc2:0" in out and "web:type:b:True:abc2:1" in out
          and "web:key:Backspace" in out, f"los números escriben (T9), rojo borra: «{wf.fake.value}» {out}")
    out = await press("F4_YELLOW", "NUMBER2", "F3_GREEN")
    check("ov:toast:ABC · MAYÚSCULAS" in out and "web:type:A:False:ABC2:0" in out and "web:clear" not in out
          and wf.fake.value == "bm gA", f"amarillo = mayúsculas, el verde queda libre: «{wf.fake.value}» {out}")
    wf.t9.next_mode(); wf.t9.next_mode()  # de vuelta a abc
    out = await press("SELECT", "EXIT")
    check(out[-3:] == ["web:submit", "web:key:Enter", "web:ctx"] or "web:key:Enter" in out, f"OK escribiendo = Enter: {out}")
    check(await ctl.context() == "navegador" and "web:back" in out, "Atrás sale del campo")
    wf.fake.text_next, wf.fake.value = "numeric", ""
    out = await press("SELECT", "NUMBER2", "NUMBER5")
    check("ov:toast:" + ctl_web.NUMERIC_HINT in out and wf.t9.mode == "123" and wf.fake.value == "25",
          f"un campo de números: pasa solo a 123 y los números escriben números: «{wf.fake.value}» {out}")
    await press("EXIT")
    wf.fake.text_next, wf.fake.value = True, ""
    out = await press("SELECT", "NUMBER2")
    check(wf.t9.mode == "abc" and wf.fake.value == "a" and "ov:toast:" + ctl_web.TEXT_HINT in out,
          f"y en el siguiente campo de texto vuelve a abc: «{wf.fake.value}» {out}")
    await press("EXIT")
    out = await press("NUMBER0", "NUMBER3", "NUMBER3", "SELECT")
    check("web:go:" in out and not wf.fake.gobox and out[-1] == "web:navigate:https://www.google.com/search?q=e",
          f"0 abre «Ir a», se escribe con los números y OK busca (o abre la dirección): {out}")
    rows = dict((d, k) for k, d in help_rows(ctl, "navegador_text"))
    check(("navegador", "Navegador · recorriendo la página") in help_mod_nav.pages(ctl.cfg, {"navegador"})
          and not any(c == "navegador" for c, _t in help_mod_nav.pages(ctl.cfg, {"netflix"}))
          and rows.get("Escribir: cada número, sus letras (seguido = la siguiente)", "").startswith("0"),
          f"la ayuda: dos páginas del Navegador, con los números juntos: {list(rows)[:4]}")

    # el menú: el botoncito «Sitios», la lista, y el amarillo desde el Navegador
    items_before, cols_before = ctl.cfg.menu.get("items"), ctl._menu_columns
    ctl.cfg.menu["items"] = ["netflix", "navegador", "fotos"]
    ctl._menu_columns = 2
    try:
        await ctl.menu_open()
        row = next(i for i in ctl.overlay.items if i["id"] == "navegador")
        check(row.get("action") == "Sitios" and row["current"], f"en el menú, Navegador con el botoncito «Sitios»: {row}")
        (tmp / "cache-fav" / "favicons" / "es.wikipedia.org.png").write_bytes(png_bytes(128, 128))
        await ctl._menu_options(ctl.overlay.items.index(row))
        check(ctl._menu_mode == "sites" and [i["name"] for i in ctl.overlay.items]
              == ["Wiki", "Clarín", "Guardar esta página", "Escribir una dirección o buscar"]
              and ctl.overlay.items[2]["sub"] == "Una página - El sitio" and ctl._menu_sel == 0,
              f"la lista de sitios (con «Guardar esta página», que no está guardada): {[i['name'] for i in ctl.overlay.items]}")
        check(ctl.overlay.items[0]["icon"] == str(tmp / "cache-fav" / "favicons" / "es.wikipedia.org.png")
              and ctl.overlay.items[1]["icon"] == "navegador.svg",
              f"cada sitio con su ícono (si ya se bajó; si no, el genérico): {[i['icon'] for i in ctl.overlay.items]}")
        start = len(log)
        await ctl.a_menu("down")
        await ctl.a_menu("ok")
        check(log[start:] == ["ov:select:1", "web:navigate:https://www.clarin.com", "ov:hide"] and not ctl._menu_open,
              f"elegir uno lo abre y cierra el menú: {log[start:]}")
        await ctl.a_web("sites")
        check(ctl._menu_open and ctl._menu_mode == "sites" and ctl._sites_back_closes, "amarillo en el Navegador: la lista encima")
        out = await press("EXIT")
        check(out == ["ov:hide"] and not ctl._menu_open, f"Atrás vuelve a la página: {out}")
        await ctl.a_web("sites")
        check(ctl._menu_sel == 2, "desde el Navegador, con una página sin guardar: «Guardar esta página» ya resaltado")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")
        check(not ctl._menu_open and log[-1] == "web:go:", f"«Escribir una dirección» abre el cuadro «Ir a»: {log[-3:]}")

        # guardar la página que se ve y borrar sitios (rojo dos veces)
        sites_file = tmp / "datos" / "navegador-sitios.json"
        wf.fake.ctx, wf.fake.gobox = "page", False  # el cuadro «Ir a», cerrado
        check(not sites_file.exists(), "sin cambios desde la TV, los sitios son los de la configuración (sin archivo)")
        await ctl.a_web("sites")
        await press("SELECT")
        check([b["name"] for b in wf.bookmarks] == ["Wiki", "Clarín", "Una página - El sitio"] and ctl._menu_open
              and ctl._menu_sel == 2 and "Guardar esta página" not in [i["name"] for i in ctl.overlay.items]
              and json.loads(sites_file.read_text("utf-8"))[2] == {"name": "Una página - El sitio", "url": "https://x.example/p"},
              f"OK en «Guardar esta página»: queda al final (con el título corto) y se guarda en el archivo: {wf.bookmarks}")
        check(nav_mod.site_name("Raspberry Pi 400 - Wikipedia, la enciclopedia libre", "https://es.wikipedia.org/x")
              == "Raspberry Pi 400" and nav_mod.site_name("", "https://www.clarin.com/") == "clarin.com",
              "el nombre de un sitio nuevo: el título (sin la cola larga) o el nombre del sitio")
        check("Una página" in wf.start_page_html() and ctl.overlay.items[2]["current"], "y aparece en la página de inicio")
        check("<small>" not in wf.start_page_html(), "la página de inicio, sin números en los cuadros")
        await press("EXIT")
        out = await press("NUMBER3")
        check(not any(x.startswith("web:navigate") for x in out) and len(wf.bookmarks) == 3,
              f"los números ya no abren sitios: {out}")
        out = await press("NUMBER1")
        check([b["name"] for b in wf.bookmarks] == ["Wiki", "Clarín"]
              and any(x.startswith("ov:toast:Se sacó «Una página - El sitio»") for x in out),
              f"1 en una página guardada: la saca de los sitios: {out}")
        out = await press("NUMBER1")
        check([b["name"] for b in wf.bookmarks] == ["Wiki", "Clarín", "Una página - El sitio"]
              and any(x.startswith("ov:toast:★ Se guardó") for x in out), f"1 otra vez: la guarda (★): {out}")
        await ctl.a_web("save")
        check(len(wf.bookmarks) == 3 and log[-1].startswith("ov:toast:Ya estaba guardado"), f"web:save otra vez: ya estaba: {log[-1]}")
        await ctl.a_web("sites")
        await press("UP", "F1_BLUE")  # abre en la página que se ve (la 3.ª): ▲ = Clarín
        check(len(wf.bookmarks) == 3 and ctl._sites_delete is not None and ctl._sites_delete[0] == 1,
              "azul una vez sobre un sitio: pregunta (no lo borra)")
        await press("DOWN", "F1_BLUE")
        check(len(wf.bookmarks) == 3 and ctl._sites_delete == (2, ctl._sites_delete[1]),
              "otra tecla cancela; azul sobre otro sitio vuelve a preguntar")
        await press("F1_BLUE")
        check([b["name"] for b in wf.bookmarks] == ["Wiki", "Clarín"] and ctl._menu_open and ctl._menu_mode == "sites"
              and [i["name"] for i in ctl.overlay.items][:3] == ["Wiki", "Clarín", "Guardar esta página"]
              and len(json.loads(sites_file.read_text("utf-8"))) == 2,
              f"azul otra vez: lo borra (y la lista se rearma): {[i['name'] for i in ctl.overlay.items]}")
        await press("UP", "UP", "F1_BLUE", "F1_BLUE")
        check([b["name"] for b in wf.bookmarks] == ["Clarín"], f"y se puede borrar cualquiera: {wf.bookmarks}")
        wf2 = nav_mod.WebActivity({"profile": str(tmp / "nav-perfil"), "bookmarks": [{"name": "Otro", "url": "https://otro.example"}]}, {})
        check([b["name"] for b in wf2.bookmarks] == ["Clarín"], "el archivo manda sobre [apps.navegador] bookmarks (al reabrir)")
        await press("EXIT")
        await ctl.a_web("sites")
        check(ctl.overlay.numbers is False, "la lista de sitios, sin números al lado (los números ya no eligen)")
        check(ctl._menu_sel == 1, "abre en «Guardar esta página» (la que se ve no está guardada)")
        await press("UP", "NUMBER2")
        check([b["name"] for b in wf.bookmarks] == ["Clarín"] and ctl._menu_open and ctl._menu_sel == 0,
              "en la lista, los números (salvo el 1) no hacen nada")
        await press("NUMBER1")
        check(wf.bookmarks == [] and ctl._menu_open and ctl._menu_mode == "sites"
              and ctl.overlay.items[0]["name"] == "Guardar esta página",
              f"en la lista, 1 saca el sitio resaltado (sin preguntar): {[i['name'] for i in ctl.overlay.items]}")
        check(ctl._menu_sel == 0, "queda resaltada la fila que vino a ese lugar")
        await press("NUMBER1")
        check([b["name"] for b in wf.bookmarks] == ["Una página - El sitio"],
              f"y 1 sobre «Guardar esta página» la guarda: {wf.bookmarks}")
        wf.remove_bookmark(0)
        wf._save_sites([{"name": "Clarín", "url": "https://www.clarin.com"}])
        await press("EXIT")

        # modo mouse (CC)
        start = len(log)
        out = await press("SUB_PICTURE")
        check(wf.mouse and wf.mouse_xy == (640, 360) and await ctl.context() == "navegador_mouse"
              and any(x.startswith("ov:toast:Modo mouse") for x in out), f"CC prende el modo mouse: {out}")
        nav_mod.MOUSE_REPEAT_S = 10.0
        out = await press("RIGHT", "RIGHT", "DOWN")
        check(wf.mouse_xy == (640 + 8 + 8 * 1.3, 360 + 8) and "web:move:640.0,368.0" not in out
              and f"web:move:{640 + 8 + 8 * 1.3},368.0" in out,
              f"las flechas mueven la flecha (apretando seguido, más rápido) y la mueven de verdad (hover): {wf.mouse_xy} {out}")
        out = await press("SELECT")
        check(f"web:click:{640 + 8 + 8 * 1.3},368" in out, f"OK = clic de verdad donde está la flecha: {out}")
        xy0 = wf.mouse_xy
        out = await hold("LEFT", 6, 0.1)  # mantenido ~0,6 s: se desliza sola
        check(ctl._web_glide is not None and not ctl._web_glide.done() and len(out) > 0
              and wf.mouse_xy[0] < xy0[0] - 40, f"◀ mantenido: la flecha se desliza sola y acelera: {xy0} → {wf.mouse_xy}")
        ctl._released = True  # se soltó
        await asyncio.sleep(0.15)
        x_stop = wf.mouse_xy
        await asyncio.sleep(0.15)
        check(ctl._web_glide.done() and wf.mouse_xy == x_stop and log[-1].startswith("web:move:"),
              f"al soltar se frena (y el puntero de verdad va ahí): {log[-2:]}")
        check(not ctl._release_works, "sin avisos de «soltado» (0x45): un toque nunca se desliza solo")

        # Una tele que no repite la tecla mantenida pero sí avisa al soltarla.
        async def tap(name: str, release_after: float | None) -> None:
            await ctl.handle_key(parse_key(name))
            if release_after is not None:
                await asyncio.sleep(release_after)
                ctl._released = True
                ctl._releases += 1
        await tap("RIGHT", 0.05)
        await asyncio.sleep(0.2)
        nav_mod.MOUSE_REPEAT_S = 0.0  # cada toque, un paso chico
        xy0 = wf.mouse_xy
        await tap("RIGHT", 0.05)
        await asyncio.sleep(0.6)
        check(ctl._release_works and wf.mouse_xy[0] == xy0[0] + nav_mod.MOUSE_STEP,
              f"esa tele, un toque (soltado enseguida): un paso, sin deslizarse: {xy0} → {wf.mouse_xy}")
        xy0 = wf.mouse_xy
        await tap("LEFT", None)  # apretado y sin soltar
        await asyncio.sleep(0.8)
        check(ctl._web_glide is not None and not ctl._web_glide.done() and wf.mouse_xy[0] < xy0[0] - 30,
              f"esa tele, apretado sin soltar: pasado un ratito se desliza: {xy0} → {wf.mouse_xy}")
        ctl._released = True
        ctl._releases += 1
        await asyncio.sleep(0.15)
        x_stop = wf.mouse_xy
        await asyncio.sleep(0.15)
        check(ctl._web_glide.done() and wf.mouse_xy == x_stop, "y al soltarlo se frena")
        nav_mod.MOUSE_REPEAT_S = 10.0
        wf.fake.mxy = wf.mouse_xy = (678.4, 384.0)  # de vuelta, para lo que sigue
        wf.fake.ctx = "text"  # un campo con el foco (Google lo enfoca solo al abrir)
        out = await press("RIGHT", "NUMBER2", "SELECT")
        check(any(x.startswith("web:mouse:move:") for x in out) and "web:type:a:False:abc2:0" in out
              and "web:submit" in out and not any(x.startswith("web:click") for x in out),
              f"escribiendo con el modo mouse: ◀ ▶ mueven la flecha, los números escriben, OK (sin mover) busca: {out}")
        out = await press("LEFT", "SELECT")
        check(any(x.startswith("web:click:") for x in out) and "web:submit" not in out,
              f"y si la flecha se movió después de escribir, OK es un clic: {out}")
        wf.fake.ctx = "page"
        out = await press("NUMBER2")
        check("web:ctx:{'x': 678.4, 'y': 384.0}" in out or any(x.startswith("web:ctx:") for x in out),
              f"con cada tecla la página se entera de dónde va la flecha (por si cambió de página): {out}")
        out = await press("SUB_PICTURE")
        check(not wf.mouse and "web:mouse:hide" in out and await ctl.context() == "navegador", f"CC otra vez: lo apaga: {out}")
        nav_mod.MOUSE_REPEAT_S = 0.6
        await ctl.run_action("app:tidal")
        check(not wf.on and "navegador:close" in log[-6:], "abrir otra app cierra el Navegador")
        switched_w: list = []

        async def fake_switch_w(item):
            switched_w.append(item)
            wf.on = True  # como si abriera
        real_menu_switch_w = ctl._menu_switch
        ctl._menu_switch = fake_switch_w  # type: ignore[method-assign]
        try:
            await ctl.menu_open(select_id="navegador")
            await ctl._menu_options(ctl._menu_sel)
            check([i["name"] for i in ctl.overlay.items] == ["Clarín"], "cerrado: la lista sin «Guardar» ni «Escribir una dirección»")
            await ctl.a_menu("ok")
            await ctl._macro_task
            check(switched_w and switched_w[0]["id"] == "navegador" and wf.want_url == "https://www.clarin.com",
                  f"cerrado: elegir un sitio abre el Navegador en él: {switched_w} {wf.want_url}")
        finally:
            ctl._menu_switch = real_menu_switch_w  # type: ignore[method-assign]
            ctl._switching = False
            wf.want_url, wf.on = None, False
    finally:
        ctl.cfg.menu["items"], ctl._menu_columns = items_before, cols_before
        ctl._menu_open = False
        del ctl.activities["navegador"]
        fav_mod.LOG_DIR, fav_mod.ensure, fav_mod._fetch = real_fav
    await ctl.run_action("app:tidal")

    print("YouTube con Chromium")
    ych = activities_mod.YouTubeActivity({}, {"engine": "chromium"})
    yargs = ych.args("/usr/bin/chromium")
    check(ych.engine == "chromium" and ych.profile.name == "chromium-youtube" and ych.mpris.player == "chromium",
          f"sigue browser.engine: perfil y MPRIS de Chromium: {ych.profile} {ych.mpris.player}")
    check(any(a.startswith("--user-agent=") and "Cobalt" in a for a in yargs)
          and any(a.startswith("--load-extension=") and a.endswith("h264") for a in yargs)
          and "--kiosk" in yargs and yargs[-1] == "https://www.youtube.com/tv",
          f"con user agent de TV, la extensión H.264 y en kiosco: {yargs}")
    check(activities_mod.YouTubeActivity({}, {"engine": "firefox"}).engine == "firefox"
          and activities_mod.YouTubeActivity({"engine": "firefox"}, {"engine": "chromium"}).engine == "firefox",
          "Firefox por defecto, y [apps.youtube] engine manda")
    yfx_prefs = activities_mod.YouTubeActivity({}, {}).prefs()
    check(yfx_prefs.get("ui.prefersReducedMotion") == 1 and yfx_prefs.get("accessibility.force_disabled") == 1
          and "--force-prefers-reduced-motion" in yargs,
          "YouTube también va sin animaciones (browser.reduce_effects, como Netflix)")
    yfx_plain = activities_mod.YouTubeActivity({}, {"reduce_effects": False}).prefs()
    check("ui.prefersReducedMotion" not in yfx_plain and yfx_plain.get("browser.newtab.preload") is False,
          "con reduce_effects = false vuelven las animaciones, pero sigue sin el trabajo en segundo plano")
    fake_argv = {101: ["/usr/lib/chromium/chromium", f"--user-data-dir={ych.profile}", "https://www.youtube.com/tv"],
                 102: ["/usr/lib/chromium/chromium", "--type=renderer", f"--user-data-dir={ych.profile}"],
                 # Chromium reescribe su línea de comandos en /proc como un solo texto:
                 104: [f"/usr/lib/chromium/chromium --user-data-dir={ych.profile} --kiosk https://www.youtube.com/tv"],
                 105: [f"/usr/lib/chromium/chromium --type=gpu-process --user-data-dir={ych.profile}"],
                 103: ["/usr/lib/chromium/chromium", "--user-data-dir=/home/x/.config/chromium-netflix"]}
    from tele_cec.system import procs as procs_mod
    real_table = procs_mod.proc_table
    procs_mod.proc_table = lambda fresh=False: list(fake_argv.items())  # type: ignore[assignment]
    try:
        check(ych.pids() == [101, 104], f"encuentra solo el proceso principal de su perfil: {ych.pids()}")
    finally:
        procs_mod.proc_table = real_table  # type: ignore[assignment]

    print("YouTube: CC = subtítulos (por el canal de control de la página)")
    yfx = activities_mod.YouTubeActivity({}, {})
    fargs = yfx.args("/usr/bin/firefox")
    check(fargs[fargs.index("--remote-debugging-port") + 1] == "9224" and "--remote-debugging-port=9224" in yargs
          and "--remote-debugging-port" not in activities_mod.YouTubeActivity({"debug_port": 0}, {}).args("/f"),
          f"abre con su canal de control (9224, otro que Netflix y el Navegador; 0 lo apaga): {fargs}")
    yt_answers = [json.dumps({"on": True, "name": "Español"}), json.dumps({"on": False}),
                  json.dumps({"error": "none"}), json.dumps({"error": "novideo"})]
    yt_exprs: list = []

    async def fake_yt_js(expression, timeout=8.0):
        yt_exprs.append(expression)
        return yt_answers.pop(0)
    yfx.js = fake_yt_js  # type: ignore[method-assign]
    texts = [await yfx.toggle_subtitles() for _ in range(4)]
    check(texts == ["Subtítulos: Español", "Sin subtítulos", "Este video no tiene subtítulos",
                    "Los subtítulos, con un video puesto"] and "toggleSubtitlesOn" in yt_exprs[0] and "setOption('captions', 'track', {})" in yt_exprs[0],
          f"prende o apaga con toggleSubtitlesOn (y apaga con setOption) y dice cuál quedó: {texts}")
    yold = activities_mod.YouTubeActivity({"debug_port": 0}, {})
    check(await yold.toggle_subtitles() == "Para los subtítulos con CC, cerrá YouTube y abrilo de nuevo",
          "un YouTube abierto sin el canal: avisa que hay que reabrirlo")

    print("Android (scrcpy)")
    android_mod = activities_mod.android

    class FakeAndroid(FakeProcMixin, activities_mod.AndroidActivity):
        def __init__(self, log):
            activities_mod.AndroidActivity.__init__(self, {})
            self.setup(log)
            self.ok = True

        async def open(self, folder=None) -> bool:
            if not self.ok:
                self.fail_text = "Aceptá «Permitir depuración USB» en el celular"
                return False
            return await FakeProcMixin.open(self)

        async def keyevent(self, what) -> bool:
            self.log.append(f"adb:{what}")
            return True

        async def shell(self, command: str) -> bool:
            self.log.append(f"adbsh:{command}")
            return True

        # «Android · conectar»: adb y la red simulados
        net_devices: list = []
        connect_services: list = []
        pairing_services: list = []
        paired: dict = {}

        def devices(self):
            self._last = list(self.net_devices)
            return self._last

        @staticmethod
        def discovery_available() -> bool:
            return True

        def browse(self, kind, timeout=5.0):
            return list(self.pairing_services if kind == android_mod.PAIRING else self.connect_services)

        def pair(self, addr, code):
            self.log.append(f"pair:{addr}:{code}")
            ok = self.paired.get(addr) == code
            return ok, "Successfully paired" if ok else "Failed: Wrong password"

        def connect(self, addr):
            self.log.append(f"connect:{addr}")
            ok = any(s.addr == addr for s in self.connect_services) and self.paired_ok
            if ok and not any(d.serial == addr for d in self.net_devices):
                self.net_devices.append(android_mod.Device(addr, "device", "Pixel_8"))
            return ok

        def write_qr(self, path, payload):
            self.qr = payload
            return True

        async def open(self, folder=None) -> bool:
            if not self.ok:
                self.fail_text = "Aceptá «Permitir depuración USB» en el celular"
                return False
            self.log.append(f"android:open:{self.want_serial}")
            self.serial = self.want_serial or self.serial
            self.want_serial = ""
            self.on = True
            return True
    andr = FakeAndroid(log)
    ctl.activities["android"] = andr
    await ctl.run_action("app:android")
    check(ctl.current_app() == "android" and await ctl.context() == "android",
          "app:android abre Android (contexto 'android')")
    out = await press("UP", "RIGHT", "SELECT", "NUMBER4", "CLEAR")
    check(out == ["wtype:Up", "wtype:Right", "wtype:Return", "wtype:4", "wtype:BackSpace"],
          f"flechas, OK, números y Borrar van a la ventana de scrcpy: {out}")
    out = await press("EXIT", "F1_BLUE", "F2_RED", "PAUSE_PLAY_FUNCTION", "FORWARD", "FAST_FORWARD", "STOP",
                      "CHANNEL_UP", "CHANNEL_DOWN")
    check(out == ["adb:back", "adb:home", "adb:apps", "adb:play_pause", "adb:next", "adb:fast_forward", "adb:stop",
                  "adb:next", "adb:previous"],
          f"Atrás, azul (Inicio), rojo (recientes) y las multimedia van por adb (⏭ no es el botón inteligente): {out}")
    out = await press("F4_YELLOW", "F4_YELLOW")
    check(out == ["adbsh:cmd statusbar expand-notifications", "adbsh:cmd statusbar collapse"],
          f"amarillo abre las notificaciones y otra vez las cierra: {out}")
    rows = dict((d, k) for k, d in help_rows(ctl, "android"))
    check(rows.get("Inicio de Android") == "Azul" and rows.get("Atrás (botón de Android)") == "Atrás"
          and "Moverse" in rows and any("Depuración USB" in d for d in rows),
          f"la ayuda tiene página de Android, con las teclas y cómo conectar el celular: {list(rows)[:6]}")
    from tele_cec.ui import help as help_mod
    check(("android", "Android · la pantalla del celular") in help_mod.pages(ctl.cfg, {"netflix", "android"})
          and not any(c == "android" for c, _t in help_mod.pages(ctl.cfg, {"netflix"}))
          and not any(c == "app" for c, _t in help_mod.pages(ctl.cfg, {"netflix", "android"})),
          "la página de Android aparece solo si está instalado (y no cuenta como «Otras apps»)")
    out = await press("HELP")
    check(out == ["ov:help:Ayuda · Android · la pantalla del celular"], f"la tecla Ayuda empieza por Android: {out}")
    await press("EXIT")

    print("App que se cierra sola (el celular se desconectó)")
    check(ctl._left_alone() is None, "con Android abierto, nada que hacer")
    andr.on = False  # scrcpy se cerró: el celular apagó la depuración inalámbrica
    check(ctl._left_alone() is None, "recién abierto (o cambiando de app) todavía no cuenta")
    ctl._switch_until = 0.0
    check(ctl._left_alone() == "android", "después sí: Android se cerró sola")
    start = len(log)
    await ctl._app_gone("android")
    check(log[start:] == ["android:close", "ov:show:0", "ov:toast:Se desconectó el celular"] and ctl._menu_open
          and ctl._left_alone() is None, f"vuelve el menú, con el aviso: {log[start:]}")
    await press("EXIT")
    await ctl.run_action("app:android")
    ctl._switch_until = 0.0
    await ctl.sleep_apps()
    andr.on = False
    check(ctl._left_alone() is None, "las que cierra el reposo no cuentan como cerradas solas")
    await ctl.run_action("app:android")
    await ctl.run_action("app:videos")
    check(not andr.on, "abrir otra app cierra Android")
    print("Android · conectar (vincular por Wi‑Fi con el control)")
    ctl.cfg.menu["items"] = ["netflix", "tidal", "videos", "fotos", "android"]
    andr.on, andr.paired_ok = False, False
    andr.source = lambda: (setattr(andr, "ready", bool([d for d in andr.net_devices if d.ready]))  # type: ignore
                           or (android_mod.NO_DEVICE, True))

    async def settle() -> None:
        for _ in range(20):
            await asyncio.sleep(0)
        if ctl._and_task:
            await asyncio.wait([ctl._and_task], timeout=2)
        if ctl._macro_task:
            await ctl._macro_task
            ctl._macro_task = None

    android_ctl = sys.modules["tele_cec.controller.android"]
    android_ctl.SCAN_EVERY_S = 0.01  # type: ignore[attr-defined]
    fake_usb: list = []
    android_ctl.usb_phones = lambda: list(fake_usb)  # type: ignore[attr-defined]
    await ctl.run_action("app:videos")
    await press("ROOT_MENU")
    idx = [it["id"] for it in ctl._menu_items].index("android")
    out = await press(f"NUMBER{idx + 1}")
    await settle()
    ids = [it["id"] for it in ctl.overlay.items]
    check(ctl._menu_mode == "android" and ids[:3] == ["_qr", "_code", "_usb"] and "_rescan" in ids,
          f"sin celular, OK sobre Android abre «Android · conectar» (QR, código, USB): {ids}")
    out = await press("EXIT")
    check(ctl._menu_mode == "activities" and ctl.overlay.items[ctl._menu_sel]["id"] == "android",
          f"Atrás vuelve al menú, sobre Android: {out}")

    # Vincular con código: el celular lo muestra, se escribe con los números
    out = await press("RIGHT")
    await settle()
    out = await press("DOWN", "SELECT")
    check(ctl._menu_mode == "android_code" and ctl.overlay.items[0]["name"].startswith("Código:"),
          f"«Vincular con código» pide el código: {ctl.overlay.items[:1]}")
    andr.pairing_services = [android_mod.Service("adb-XYZ-1", "192.168.0.60", 37000)]
    andr.connect_services = [android_mod.Service("adb-XYZ-2", "192.168.0.60", 41000)]
    andr.paired = {"192.168.0.60:37000": "123456"}
    await settle()
    check("Celular encontrado" in ctl.overlay.items[0]["sub"], f"encuentra al celular en la red: {ctl.overlay.items[0]}")
    out = await press("NUMBER1", "NUMBER2", "NUMBER9", "LEFT", "NUMBER3")
    check(ctl.overlay.items[0]["name"] == "Código:  1  2  3  _  _  _", f"los números escriben y ◀ borra: {ctl.overlay.items[0]['name']}")
    andr.paired_ok = True
    out = await press("NUMBER4", "NUMBER5", "NUMBER6")
    await settle()
    check("pair:192.168.0.60:37000:123456" in log and "connect:192.168.0.60:41000" in log
          and "android:open:192.168.0.60:41000" in log and ctl.current_app() == "android",
          f"con el 6.º número vincula, conecta y muestra la pantalla de ese celular: {log[-6:]}")

    # Vincular con QR: el celular lo escanea y anuncia la vinculación con el nombre del QR
    await ctl.run_action("app:videos")
    andr.net_devices, andr.paired_ok = [], False
    await press("ROOT_MENU")
    idx = [it["id"] for it in ctl._menu_items].index("android")
    await press(*["DOWN"] * ((idx - ctl._menu_sel) % len(ctl._menu_items)), "RIGHT")
    await settle()
    qr_row = [it["id"] for it in ctl._menu_items].index("_qr")
    out = await press(*["DOWN"] * qr_row, "SELECT")
    check(ctl._menu_mode == "android_qr" and "ov:image:Android · vincular con código QR" in out
          and andr.qr.startswith("WIFI:T:ADB;S:tele-cec-"), f"«Vincular con QR» muestra el QR: {out[-2:]} {andr.qr}")
    name = andr.qr.split("S:")[1].split(";")[0]
    password = andr.qr.split("P:")[1].split(";")[0]
    andr.pairing_services = [android_mod.Service("adb-otro", "192.168.0.61", 1), android_mod.Service(name, "192.168.0.62", 38000)]
    andr.connect_services = [android_mod.Service("adb-Q", "192.168.0.62", 42000)]
    andr.paired = {"192.168.0.62:38000": password}
    andr.paired_ok = True
    await settle()
    await settle()
    check(f"pair:192.168.0.62:38000:{password}" in log and "android:open:192.168.0.62:42000" in log,
          f"cuando el celular lee el QR: vincula con esa contraseña (no con otro celular), conecta y abre: {log[-5:]}")

    # Ya vinculado (después de reiniciar la Pi): OK sobre Android lo conecta solo y lo abre
    await ctl.run_action("app:videos")
    andr.net_devices = []
    andr.pairing_services = []
    await press("ROOT_MENU")
    idx = [it["id"] for it in ctl._menu_items].index("android")
    start = len(log)
    await press(f"NUMBER{idx + 1}")
    await settle()
    await settle()
    check("connect:192.168.0.62:42000" in log[start:] and "android:open:192.168.0.62:42000" in log[start:],
          f"un celular ya vinculado se conecta y se abre directo: {log[start:]}")

    print("Android por USB: autorizar desde el celular, y dejar de compartir")
    android_ctl.WATCH_EVERY_S = 0.01  # type: ignore[attr-defined]

    async def wait_for(cond, tries: int = 200) -> None:
        for _ in range(tries):
            if cond():
                break
            await asyncio.sleep(0.005)
        await settle()

    await ctl.run_action("app:videos")
    andr.net_devices = [android_mod.Device("XY123", "unauthorized", "moto_e7_plus")]
    andr.connect_services = []
    await press("ROOT_MENU")
    idx = [it["id"] for it in ctl._menu_items].index("android")
    start = len(log)
    await press(f"NUMBER{idx + 1}")
    await settle()
    ids = [it["id"] for it in ctl.overlay.items]
    check(ctl._menu_mode == "android" and ids[0] == "_bad" and ctl._menu_sel == 0,
          f"enchufado sin autorizar: la lista lo muestra esperando «Permitir»: {ids}")
    out = await press("SELECT")
    check("ov:toast:Aceptá «Permitir depuración USB» en el celular" in out,
          f"OK sobre él todavía sin autorizar: repite el aviso: {out[-2:]}")
    andr.net_devices = [android_mod.Device("XY123", "device", "moto_e7_plus")]  # se tocó «Permitir»
    await wait_for(lambda: ctl._macro_task is not None or "android:open:XY123" in log[start:])
    check("android:open:XY123" in log[start:] and ctl.current_app() == "android" and not ctl._menu_open,
          f"apenas se acepta en el celular, la lista se entera sola y muestra su pantalla: {log[start:][-4:]}")

    ctl._switch_until = 0.0
    out = await press("F3_GREEN")
    check(not ctl._menu_open and andr.on and ctl.current_app() == "android",
          f"el verde queda libre en Android (la TV no siempre lo manda): {out}")
    await ctl.run_action("android:list")  # quien la mapee a una tecla: la lista sobre la pantalla del celular
    items = ctl.overlay.items
    check(ctl._menu_open and ctl._menu_mode == "android" and [it["id"] for it in items[:2]] == ["_resume", "_stop"]
          and ctl._menu_sel == 0 and "moto e7 plus" in items[0]["name"] and andr.on
          and not any(it["id"] == "_dev" for it in items),
          f"android:list, compartiendo: «Seguir viendo» y «Dejar de compartir» arriba (el celular no se repite): "
          f"{[(it['id'], it['name']) for it in items]}")
    out = await press("EXIT")
    check(not ctl._menu_open and andr.on and ctl.current_app() == "android",
          f"Atrás (entrando desde la pantalla) vuelve a la pantalla del celular: {out}")
    await ctl.run_action("android:list")
    out = await press("SELECT")
    check(not ctl._menu_open and andr.on, f"OK sobre «Seguir viendo»: vuelve a la pantalla: {out}")
    await press("ROOT_MENU")
    check(ctl._menu_mode == "activities" and ctl._menu_items[ctl._menu_sel]["id"] == "android",
          "compartiendo, el menú abre parado sobre Android")
    out = await press("SELECT")
    check(ctl._menu_open and ctl._menu_mode == "android" and ctl.overlay.items[0]["id"] == "_resume" and andr.on,
          f"Menú › OK sobre Android: la lista con «Seguir viendo» y «Dejar de compartir»: {out}")
    out = await press("EXIT")
    check(ctl._menu_mode == "activities" and ctl._menu_open and andr.on,
          f"ahí Atrás vuelve al menú (y la pantalla sigue): {out}")
    await press("SELECT")
    start = len(log)
    out = await press("DOWN", "SELECT")
    await settle()
    ids = [it["id"] for it in ctl.overlay.items]
    check("android:close" in log[start:] and not andr.on and ctl._menu_open and ctl._menu_mode == "android"
          and "_stop" not in ids and "_dev" in ids and ctl._left_alone() is None and ctl.current_app() is None,
          f"«Dejar de compartir» cierra scrcpy y queda la lista (sin el aviso de «se desconectó»): {log[start:]} {ids}")
    out = await press("EXIT")
    check(ctl._menu_mode == "activities" and ctl._menu_open, f"ahí Atrás vuelve al menú de actividades: {out}")
    andr.net_devices = [android_mod.Device("XY123", "device", "moto_e7_plus")]
    await press("EXIT")
    await ctl.run_action("app:android")
    ctl._switch_until = 0.0
    start = len(log)
    await ctl.run_action("android:disconnect")
    await settle()
    check("android:close" in log[start:] and not andr.on and ctl._menu_mode == "android" and ctl._menu_open,
          f"android:disconnect hace lo mismo desde la pantalla: {log[start:]}")
    andr.net_devices = []  # se desenchufó
    await wait_for(lambda: not any(it["id"] == "_dev" for it in ctl.overlay.items))
    check(not any(it["id"] == "_dev" for it in ctl.overlay.items),
          f"desenchufado: la lista se actualiza sola: {[it['id'] for it in ctl.overlay.items]}")
    await press("EXIT")
    await press("EXIT")

    print("Android · la fila «Por USB» dice qué ve la Pi")
    with tempfile.TemporaryDirectory() as sysfs:
        def mk(path: str, **files: str) -> None:
            os.makedirs(os.path.join(sysfs, path), exist_ok=True)
            for k, v in files.items():
                Path(sysfs, path, k).write_text(v + "\n")
        mk("usb1")
        mk("1-1", product="USB2.0 Hub")
        mk("1-1:1.0", bInterfaceClass="09", bInterfaceSubClass="00", bInterfaceProtocol="00")
        mk("1-1.1", manufacturer="motorola", product="moto e(7) plus", serial="XY12345678")
        mk("1-1.1:1.0", bInterfaceClass="ff", bInterfaceSubClass="ff", bInterfaceProtocol="00", interface="MTP")
        mk("1-1.1:1.1", bInterfaceClass="ff", bInterfaceSubClass="42", bInterfaceProtocol="01", interface="ADB Interface")
        mk("1-1.2", manufacturer="Samsung", product="Galaxy", serial="R5CR")
        mk("1-1.2:1.0", bInterfaceClass="06", bInterfaceSubClass="01", bInterfaceProtocol="01")
        mk("1-1.3", product="Raspberry Pi Internal Keyboard")
        mk("1-1.3:1.0", bInterfaceClass="03", bInterfaceSubClass="01", bInterfaceProtocol="01")
        found = android_mod.usb_phones(sysfs)
    check([(p.name, p.serial, p.adb) for p in found]
          == [("motorola moto e(7) plus", "XY12345678", True), ("Samsung Galaxy", "R5CR", False)],
          f"/sys: encuentra los celulares (con y sin depuración USB) y no el hub ni el teclado: {found}")
    await ctl.menu_close()   # (con nada abierto, Atrás ya no lo cierra)
    await ctl.run_action("app:videos")
    andr.net_devices = []
    await press("ROOT_MENU")
    idx = [it["id"] for it in ctl._menu_items].index("android")
    await press(f"NUMBER{idx + 1}")
    await settle()
    usb_row = next(it for it in ctl.overlay.items if it["id"] == "_usb")
    check("no detecto ningún celular" in usb_row["name"] and "cable de datos" in usb_row["sub"] and usb_row["enabled"],
          f"sin nada enchufado lo dice (y sugiere el cable): {usb_row}")
    ctl._menu_sel = [it["id"] for it in ctl.overlay.items].index("_usb")
    out = await press("SELECT")
    check(any(o.startswith("ov:toast:Por USB: no detecto") for o in out), f"OK sobre «Por USB» vuelve a mirar y avisa: {out}")
    fake_usb.append(android_mod.UsbPhone("motorola moto e(7) plus", "XY12345678", False))
    await wait_for(lambda: "sin depuración" in next(it for it in ctl.overlay.items if it["id"] == "_usb")["name"])
    usb_row = next(it for it in ctl.overlay.items if it["id"] == "_usb")
    check("sin depuración" in usb_row["name"] and "Depuración USB" in usb_row["sub"]
          and ctl.overlay.items[ctl._menu_sel]["id"] == "_usb",
          f"enchufado sin la depuración: lo dice solo, y la selección sigue en esa fila: {usb_row}")
    fake_usb.clear()
    await press("EXIT")
    await press("EXIT")

    del andr.source
    andr.net_devices = []
    ctl.cfg.menu["items"] = ["netflix", "tidal", "videos", "fotos"]
    await ctl.run_action("app:videos")

    andr.ok = False
    andr.ready = True
    out = await press("ROOT_MENU")
    ctl._menu_items.append({"id": "android", "name": "Android", "icon": "", "sub": "", "enabled": True,
                            "current": False})
    out = await press(*["DOWN"] * (len(ctl._menu_items) - 1 - ctl._menu_sel), "SELECT")
    check("ov:toast:Aceptá «Permitir depuración USB» en el celular" in out,
          f"si no puede abrir, el menú dice por qué: {out[-3:]}")
    del ctl.activities["android"]
    await ctl.run_action("app:videos")

    devs = android_mod.parse_devices(
        "List of devices attached\n"
        "R58M1234   device usb:1-1 product:beyond1 model:SM_G973F device:beyond1 transport_id:1\n"
        "192.168.0.50:5555 unauthorized transport_id:2\n"
        "ZY22 no permissions (missing udev rules?); see [http://developer.android.com/tools/device.html] usb:1-2\n")
    check([(d.serial, d.state, d.model, d.wifi) for d in devs]
          == [("R58M1234", "device", "SM_G973F", False), ("192.168.0.50:5555", "unauthorized", "", True),
              ("ZY22", "no permissions", "", False)],
          f"lee `adb devices -l` (estado, modelo, USB o Wi‑Fi): {devs}")
    real = activities_mod.AndroidActivity({})
    real.devices = lambda: devs[:1]  # type: ignore[method-assign]
    check(real.source() == ("SM G973F · USB", True), f"el menú muestra el modelo y cómo está conectado: {real.source()}")
    real.devices = lambda: devs[1:2]  # type: ignore[method-assign]
    check(real.source() == (android_mod.STATE_TEXT["unauthorized"], True) and not real.ready,
          "sin autorizar: dice qué hacer (y OK abre «conectar»)")
    real.devices = lambda: []  # type: ignore[method-assign]
    check(real.source() == (android_mod.NO_DEVICE, True) and not real.ready, "sin celular: OK abre «conectar»")
    wifi = activities_mod.AndroidActivity({"serial": "192.168.0.50"})
    wifi.devices = lambda: []  # type: ignore[method-assign]
    check(wifi._target() == "192.168.0.50:5555" and wifi.source()[1],
          f"por Wi‑Fi (puerto 5555 si no se pone): se puede elegir aunque no esté conectado aún: {wifi.source()}")
    aargs = activities_mod.AndroidActivity({"max_size": 1280, "audio": False, "extra_args": ["--video-codec=h265"]}
                                           ).args("/usr/local/bin/scrcpy", "R58M1234")
    check(aargs[:2] == ["/usr/local/bin/scrcpy", "--serial=R58M1234"] and "--fullscreen" in aargs
          and "--max-size=1280" in aargs and "--max-fps=30" not in aargs and "--no-audio" in aargs
          and "--stay-awake" in aargs and aargs[-1] == "--video-codec=h265",
          f"scrcpy en pantalla completa, con el celular elegido y las opciones de [apps.android]: {aargs}")
    dargs = activities_mod.AndroidActivity(ctl.cfg.apps.get("android")).args("scrcpy", "X")
    check("--max-size=1920" in dargs and "--max-fps=30" in dargs and "--no-audio" not in dargs,
          f"por defecto: 1920 px, 30 cuadros y con sonido: {dargs}")

    print("Apagado automático")
    from tele_cec.system import power as power_mod
    from tele_cec.system.cec import CecFrame
    pw = power_mod.IdleShutdown(ctl, {"enabled": True, "mode": "apagar", "idle_minutes": 180, "tv_off_minutes": 15,
                                      "warn_seconds": 2, "command": ["true"]})
    ctl.power = pw
    power_mod.audio_playing = lambda: False  # type: ignore[assignment]  # que no dependa del sonido de esta máquina
    now = pw.last_activity
    check(pw.reason(now + 179 * 60) is None and pw.reason(now + 181 * 60), "a las 3 h sin sonido ni teclas: apagar")
    pw.on_frame(CecFrame(initiator=0, destination=15, opcode=0x36))
    check(pw.tv_off_since is not None and pw.reason(pw.tv_off_since + 16 * 60), "TV en standby: a los 15 min")
    pw.on_frame(CecFrame(initiator=0, destination=15, opcode=0x86))
    check(pw.tv_off_since is None and pw.reason(now + 16 * 60) is None, "la TV vuelve a avisar que está en uso")
    await press("EXIT")
    check(pw.last_activity > now, "una tecla reinicia la cuenta")
    sent: list[str] = []

    class FakeSource:
        async def send(self, cmd: str) -> bool:
            sent.append(cmd)
            return True

        async def activate_source(self) -> None:
            sent.append("as")
    ctl.source = FakeSource()
    task = asyncio.create_task(pw._count_and_rest("prueba"))
    pw._countdown = task
    await asyncio.sleep(0.3)
    start = len(log)
    await press("EXIT")
    await asyncio.sleep(0.1)
    check(task.cancelled() or task.done(), "una tecla durante la cuenta regresiva cancela el apagado")
    check("ov:toast:Cancelado: sigue andando" in log[start:]
          and all(x.startswith("ov:toast") for x in log[start:]),
          f"y avisa; esa tecla no le llega a la app (un OK no pausa la película): {log[start:]}")
    check(sent == [], f"sin apagar la TV: {sent}")
    pw.tv_standby = True
    real_sleep = asyncio.sleep

    async def fast_sleep(t, *a):
        await real_sleep(0)
    power_mod.asyncio.sleep = fast_sleep  # type: ignore[assignment]
    try:
        start = len(log)
        await pw._count_and_rest("prueba")
    finally:
        power_mod.asyncio.sleep = real_sleep  # type: ignore[assignment]
    check(sent == ["standby 0"], f"al apagar: primero la TV por CEC: {sent}")
    check(any("se apaga en 2 s" in x for x in log[start:]) and "ov:toast:Apagando…" in log[start:],
          f"con cuenta regresiva en pantalla: {[x for x in log[start:] if x.startswith('ov:')]}")

    print("Reposo")
    rp = power_mod.IdleShutdown(ctl, {"enabled": True, "warn_seconds": 2, "resume_apps": True})
    ctl.power = rp
    check(rp.mode == "reposo" and rp.verb == "entra en reposo", "el modo por defecto es reposo")
    check(not power_mod.IdleShutdown(ctl, {}).resume_apps, "por defecto, al volver muestra el menú (resume_apps = false)")
    await ctl.run_action("app:tidal")
    await ctl.switch_to("fotos", tmp / "pick" / "media" / "usuario" / "USB")
    check(ctl.current_app() == "fotos" and ctl.music.running(), "fotos en pantalla con música de fondo")
    fotos_act = ctl.activities["fotos"]
    check(ctl.overlay.backdrop_on == fotos_act.backdrop(),
          f"fondo negro detrás de Fotos solo con mpv (backend {fotos_act.backend}): {ctl.overlay.backdrop_on}")
    sent.clear()
    start = len(log)
    await rp.sleep("prueba")
    out = log[start:]
    check(rp.asleep and rp.saved.get("app") == "fotos" and rp.saved.get("music") and rp.saved.get("folder", "").endswith("USB"),
          f"guarda qué estaba abierto: {rp.saved}")
    check("mpris:pause" in out and "fotos:close" in out and "music:quit" in out and sent == ["standby 0"],
          f"pausa, cierra todo y apaga la TV: {[x for x in out if not x.startswith('ov:')]} {sent}")
    start = len(log)
    out = await press("RIGHT")
    check(not any(x.startswith("feh:") for x in out), f"la tecla que despierta no hace nada más: {out}")
    await rp._wake_task
    out = log[start:]
    check("music:launch" in out and "music:resume" not in out and "fotos:open:USB" in out,
          f"al volver: la música (sin ponerla) y las fotos en la misma carpeta: {opened(out)}")
    check(sent[-1:] == ["as"] and ctl.current_app() == "fotos", f"despertada con el control: la TV cambia a la Pi: {sent}")
    check(any(x.startswith("ov:busy:Volviendo a Fotos") for x in out), "muestra «Volviendo a Fotos…»")

    print("Tecla mientras entra en reposo")
    real_sleep_apps = ctl.sleep_apps
    entering_seen: list[bool] = []

    async def slow_sleep_apps():
        entering_seen.append(rp.entering)
        out = await press("LEFT")  # alguien aprieta una tecla a mitad de camino
        entering_seen.append(bool(out))
        await real_sleep_apps()
    ctl.sleep_apps = slow_sleep_apps  # type: ignore[method-assign]
    start = len(log)
    await rp.sleep("prueba")
    ctl.sleep_apps = real_sleep_apps  # type: ignore[method-assign]
    if rp._wake_task:
        await rp._wake_task
    out = log[start:]
    check(entering_seen == [True, False] and "fotos:close" in out and "fotos:open:USB" in out and not rp.asleep,
          f"no se corta a la mitad: termina de entrar y vuelve enseguida: {entering_seen} {opened(out)}")

    print("Varios días en reposo: apagarla de verdad")
    lp = power_mod.IdleShutdown(ctl, {"enabled": True, "command": ["true"]})
    check(lp.off_after == 72 * 3600, f"por defecto, a las 72 h seguidas en reposo: {lp.off_after / 3600:g} h")
    lp.asleep, lp._asleep_at = True, 0.0
    sent.clear()
    start = len(log)
    await lp.long_rest_off()
    check("standby 0" not in sent and "ov:toast:Apagando…" in log[start:],
          f"se apaga sin tocar la TV (puede estar mirando otra entrada): {sent} {log[start:]}")
    lp.command = ["false"]
    before = lp._asleep_at
    await lp.long_rest_off()
    check(lp._asleep_at > before, "si no puede apagar, reintenta recién dentro de otro período")

    print("Reposo con Netflix y despertar al prender la TV")
    await ctl.run_action("app:netflix")
    await ctl.page.navigate("https://www.netflix.com/watch/80001?trackId=1")
    sent.clear()
    await rp.sleep("prueba")
    check(rp.saved == {"app": "netflix", "url": "https://www.netflix.com/watch/80001?trackId=1"},
          f"guarda la página de Netflix: {rp.saved}")
    check(ctl.page is None, "cerró el navegador")
    rp.on_frame(CecFrame(initiator=0, destination=1, opcode=0x90, params=[0x00]))
    check(rp.asleep, "recién dormida, un «prendida» de la TV se ignora")
    rp._asleep_at -= 60
    rp.on_frame(CecFrame(initiator=0, destination=1, opcode=0x90, params=[0x01]))
    check(rp.asleep, "«en standby» no la despierta")
    start = len(log)
    rp.on_frame(CecFrame(initiator=0, destination=1, opcode=0x90, params=[0x00]))
    check(not rp.asleep, "la TV prendida la despierta")
    await rp._wake_task
    out = log[start:]
    check("browser:launch" in out and "navigate:https://www.netflix.com/watch/80001?trackId=1" in out and "js:pause" in out,
          f"vuelve al mismo título y lo pausa: {[x for x in out if not x.startswith(('js:ctx', 'ov:'))]}")
    check("as" not in sent, f"despertada por la TV: no le cambia la entrada: {sent}")

    print("Reposo por defecto: al volver, el menú")
    dp = power_mod.IdleShutdown(ctl, {"enabled": True})
    ctl.power = dp
    await ctl.run_action("app:netflix")
    sent.clear()
    await dp.sleep("prueba")
    check(dp.asleep and dp.saved == {} and ctl.page is None, f"no guarda nada y cierra todo: {dp.saved}")
    start = len(log)
    await press("RIGHT")
    await dp._wake_task
    out = log[start:]
    check(not opened(out) and ctl._menu_open and "ov:show:0" in out, f"con una tecla: no abre nada, muestra el menú: {out}")
    check(sent[-1:] == ["as"], f"y la TV cambia a la Pi: {sent}")
    await ctl.menu_close()
    await dp.sleep("prueba")
    dp._asleep_at -= 60
    sent.clear()
    start = len(log)
    dp.on_frame(CecFrame(initiator=0, destination=1, opcode=0x90, params=[0x00]))
    await dp._wake_task
    out = log[start:]
    check(not opened(out) and ctl._menu_open and "as" not in sent,
          f"al prender la TV: el menú, sin cambiarle la entrada: {out} {sent}")
    await ctl.menu_close()

    print("Solo el menú, sin nada abierto: reposo corto")
    mp = power_mod.IdleShutdown(ctl, {"enabled": True})
    ctl.power = mp
    check(mp.menu_idle == 10 * 60, f"por defecto, a los 10 min: {mp.menu_idle / 60:g}")
    check(ctl.nothing_open(), "sin ninguna actividad abierta")
    t0 = mp.last_activity
    mp._note_open(t0)
    check(mp.idle_since == t0 and mp.reason(t0 + 9 * 60) is None and mp.reason(t0 + 11 * 60),
          f"a los 10 min sin teclas: reposo ({mp.reason(t0 + 11 * 60)})")
    mp.last_activity = t0 + 5 * 60
    check(mp.reason(t0 + 11 * 60) is None and mp.reason(t0 + 16 * 60), "una tecla reinicia la cuenta corta")
    mp.last_activity = t0 - 3600  # p. ej. una presentación de fotos sin música que terminó sola
    mp.idle_since = None
    mp._note_open(t0)
    check(mp.reason(t0 + 60) is None, "la cuenta corta arranca cuando se cerró la última app, no antes")
    await ctl.switch_to("fotos", tmp / "pick" / "media" / "usuario" / "USB")
    mp._note_open(t0 + 20 * 60)
    check(not ctl.nothing_open() and mp.idle_since is None and mp.reason(t0 + 20 * 60) is None,
          "con una actividad abierta no cuenta (vale idle_minutes)")
    off = power_mod.IdleShutdown(ctl, {"menu_idle_minutes": 0})
    off.idle_since = off.last_activity
    check(off.reason(off.last_activity + 60 * 60) is None, "menu_idle_minutes = 0: espera idle_minutes")
    await mp.sleep("prueba")
    mp._asleep_at -= 60
    mp.on_frame(CecFrame(initiator=0, destination=1, opcode=0x90, params=[0x00]))
    await mp._wake_task
    check(not mp.tv_ours, "despertada porque se prendió la TV: puede estar en otra entrada")
    sent.clear()
    await mp.sleep("prueba")
    check("standby 0" not in sent, f"si nadie tocó el control, vuelve al reposo sin apagar la TV: {sent}")
    await press("RIGHT")
    await mp._wake_task
    check(mp.tv_ours, "con una tecla, la TV está en la Pi")
    sent.clear()
    await mp.sleep("prueba")
    check(sent == ["standby 0"], f"y entonces sí apaga la TV: {sent}")
    await press("RIGHT")
    await mp._wake_task
    await ctl.menu_close()
    ctl.power = power_mod.IdleShutdown(ctl, {})

    print("Menú con el teclado")
    from tele_cec.keys import NAME_TO_CODE
    from tele_cec.ui.overlay import Overlay
    got: list = []
    kov = Overlay(True, lambda c: got.append(c), lambda: got.append("suelta"))
    check(kov.extra_env == {"TELE_CEC_MENU_KEYBOARD": "1"}, f"le avisa al panel que tome el teclado: {kov.extra_env}")
    check(Overlay().extra_env == {"TELE_CEC_MENU_KEYBOARD": "0"}, "por defecto (sin [menu] keyboard) no")
    for m in ({"key": "UP"}, {"release": True}, {"key": "SELECT"}, {"key": "NUMBER3"}, {"key": "???"}):
        kov.on_message(m)
    check(got == [NAME_TO_CODE["UP"], "suelta", NAME_TO_CODE["SELECT"], NAME_TO_CODE["NUMBER3"]],
          f"las teclas del panel llegan como las del control: {got}")

    print("Fondo negro detrás de Fotos")
    bov = Overlay()
    bsent: list = []

    async def fake_send(msg):
        bsent.append(msg)
        return True
    bov.send = fake_send  # type: ignore[method-assign]
    bov.running = lambda: True  # type: ignore[method-assign]
    for on in (True, True, False, False):
        await bov.backdrop(on)
    check(bsent == [{"op": "backdrop", "on": True}, {"op": "backdrop", "on": False}],
          f"solo se manda cuando cambia: {bsent}")
    bov.on_ready({"ready": True})
    await bov.backdrop(False)
    check(bsent[-1:] == [{"op": "backdrop", "on": False}], "un panel nuevo (se cayó y volvió) recibe la orden de nuevo")
    try:
        from tele_cec.ui import menu_ui
        from gi.repository import Gdk
    except Exception as exc:  # noqa: BLE001  (sin GTK en esta máquina)
        print(f"  (sin GTK: no pruebo el mapa de teclas: {exc})")
    else:
        from gi.repository import GdkPixbuf as GdkPixbuf_t
        sq_ = GdkPixbuf_t.Pixbuf.new(GdkPixbuf_t.Colorspace.RGB, False, 8, 40, 40)
        sq_.fill(0xff0000ff)
        rd_ = menu_ui.round_pixbuf(sq_)
        px_, rs_ = rd_.get_pixels(), rd_.get_rowstride()
        check(rd_.get_has_alpha() and px_[3] == 0 and px_[20 * rs_ + 20 * 4 + 3] == 255 and px_[20 * rs_ + 20 * 4] == 255,
              "la cara de una persona, redonda: las esquinas transparentes, el centro igual")
        kb_names = {k: menu_ui.keyboard_key(Gdk.keyval_from_name(k))
                 for k in ("Up", "Down", "Left", "Right", "Return", "KP_Enter", "Escape", "BackSpace", "5", "KP_7",
                           "F1", "a")}
        check(kb_names == {"Up": "UP", "Down": "DOWN", "Left": "LEFT", "Right": "RIGHT", "Return": "SELECT",
                        "KP_Enter": "SELECT", "Escape": "EXIT", "BackSpace": "EXIT", "5": "NUMBER5", "KP_7": "NUMBER7",
                        "F1": "HELP", "a": None}, f"teclas del teclado → teclas del control: {kb_names}")
        check(all(menu_ui.KEYBOARD_KEYS[k] in NAME_TO_CODE for k in menu_ui.KEYBOARD_KEYS),
              "todas tienen código CEC")
        bindings = ctl.cfg.bindings.get("menu") or {}
        check(all(NAME_TO_CODE[v] in bindings for v in set(menu_ui.KEYBOARD_KEYS.values())),
              "y todas hacen algo en el menú")
    start = len(log)
    await ctl.menu_open()
    ctl.overlay.on_key = ctl.on_key  # type: ignore[attr-defined]
    ctl.on_key(NAME_TO_CODE["DOWN"])
    code, ts = await ctl.queue.get()
    await ctl.handle_key(code, ts)
    check("ov:select:1" in log[start:], f"▼ del teclado mueve la selección del menú: {log[start:]}")
    await ctl.menu_close()

    print("Joystick")
    from tele_cec.system import gamepad as gp
    devices = """I: Bus=0003 Vendor=045e Product=028e Version=0114
N: Name="Microsoft X-Box 360 pad"
H: Handlers=event7 js0
B: EV=20000b
B: KEY=7cdb000000000000 0 0 0 0

I: Bus=0003 Vendor=04d9 Product=0006 Version=0111
N: Name="Teclado"
H: Handlers=sysrq kbd event3 leds
B: KEY=1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe

I: Bus=0005 Vendor=2dc8 Product=6101 Version=0001
N: Name="8BitDo SN30 Pro"
H: Handlers=event9
B: KEY=7fff000000000000 0 0 0 0
"""
    found = gp.find_joysticks(devices)
    check(found == {"/dev/input/event7": "Microsoft X-Box 360 pad", "/dev/input/event9": "8BitDo SN30 Pro"},
          f"detecta los joysticks (y no el teclado): {found}")
    keys: list = []
    pads = gp.Gamepads({"repeat_delay_ms": 30, "repeat_ms": 20, "buttons": {"X": "", "Y": "F2_RED"}},
                       lambda c, b="": keys.append(key_name(c)), lambda: keys.append("suelta"))
    pad = gp.Pad("/dev/input/event7", "Xbox", -1)
    for ax in (gp.ABS_X, gp.ABS_Y, gp.ABS_RX, gp.ABS_RY):
        pad.axes[ax] = gp.Axis(-32768, 32767)
    pad.axes[gp.ABS_Z] = pad.axes[gp.ABS_RZ] = gp.Axis(0, 255)
    pad.axes[gp.ABS_HAT0X] = pad.axes[gp.ABS_HAT0Y] = gp.Axis(-1, 1)
    pad.triggers_on_z = True
    ev = lambda t, c, v: pads.handle(pad, t, c, v)  # noqa: E731
    ev(gp.EV_KEY, 0x130, 1); ev(gp.EV_KEY, 0x130, 0)
    ev(gp.EV_KEY, 0x133, 1); ev(gp.EV_KEY, 0x133, 0)
    ev(gp.EV_KEY, 0x134, 1); ev(gp.EV_KEY, 0x134, 0)
    ev(gp.EV_KEY, 0x13C, 1); ev(gp.EV_KEY, 0x13C, 0)
    check(keys == ["SELECT", "suelta", "F2_RED", "suelta", "CONTENTS_MENU", "suelta"],
          f"A = OK, X anulado, Y cambiado a rojo, el botón del medio = Menú: {keys}")
    keys.clear()
    ev(gp.EV_ABS, gp.ABS_HAT0Y, 1); ev(gp.EV_ABS, gp.ABS_HAT0Y, 0)
    check(keys == ["DOWN", "suelta"], f"la cruz: {keys}")
    keys.clear()
    ev(gp.EV_ABS, gp.ABS_X, 30000)
    await asyncio.sleep(0.1)
    ev(gp.EV_ABS, gp.ABS_X, 15000)   # todavía lejos del centro: sigue apretada
    n = len(keys)
    ev(gp.EV_ABS, gp.ABS_X, 1000)
    await asyncio.sleep(0.05)
    check(keys[0] == "RIGHT" and n >= 3 and all(k == "RIGHT" for k in keys[:n]) and keys[n:] == ["suelta"],
          f"la palanca: mantenerla repite, y se suelta cerca del centro: {keys}")
    keys.clear()
    ev(gp.EV_ABS, gp.ABS_Y, -30000); ev(gp.EV_ABS, gp.ABS_X, 30000); ev(gp.EV_ABS, gp.ABS_Y, 0); ev(gp.EV_ABS, gp.ABS_X, 0)
    check(keys == ["UP", "suelta", "RIGHT", "suelta"], f"de arriba a la derecha: {keys}")
    keys.clear()
    ev(gp.EV_ABS, gp.ABS_RZ, 250); ev(gp.EV_ABS, gp.ABS_RZ, 120); ev(gp.EV_ABS, gp.ABS_RZ, 10)
    ev(gp.EV_ABS, gp.ABS_RY, -32000); ev(gp.EV_ABS, gp.ABS_RY, 0)
    check(keys == ["FAST_FORWARD", "suelta", "VOLUME_UP", "suelta"], f"gatillo derecho y palanca derecha: {keys}")
    pads._stop_repeat()
    keys.clear()
    held_btns: list = []
    pads.on_key = lambda c, b="": held_btns.append(b)  # type: ignore[assignment]
    pads.hold_time = 0.05
    ev(gp.EV_KEY, 0x13A, 1); ev(gp.EV_KEY, 0x13A, 0)
    await asyncio.sleep(0.1)
    ev(gp.EV_KEY, 0x13A, 1)
    await asyncio.sleep(0.1)
    ev(gp.EV_KEY, 0x13A, 0)
    check(held_btns == ["BACK", "BACK", "BACK:HOLD"], f"Back mantenido avisa «BACK:HOLD» (un toque corto no): {held_btns}")
    check(gp.Axis(0, 255).norm(128) < 0.01 and gp.Axis(0, 255).norm(255) == 1.0, "palancas de 0 a 255 (otros joysticks)")

    from tele_cec.ui import help as help_mod
    jrows = dict(help_mod.rows(ctl.cfg, "joystick"))
    check(jrows.get("A") == "como OK del control" and jrows.get("Y") == "como Amarillo del control"
          and "▲ ▼ ◀ ▶" in jrows.get("Cruz y palanca izq.", ""), f"página de ayuda del joystick: {jrows}")

    got.clear()
    real_on_key = ctl.on_key
    ctl.on_key = lambda c: got.append(key_name(c))  # type: ignore[method-assign]
    ctl._gamepad_menu_only = {"fotos"}
    await ctl.switch_to("fotos", tmp / "pick" / "media" / "usuario" / "USB")
    for code, btn in (("RIGHT", "DPAD_RIGHT"), ("CONTENTS_MENU", "START"), ("F1_BLUE", "BACK"),
                      ("F1_BLUE", "BACK+START"), ("F1_BLUE", "BACK:HOLD")):
        ctl.on_gamepad_key(NAME_TO_CODE[code], btn)
    check(got == [], f"en un programa que usa el joystick, sus botones son suyos (Start, Back…): {got}")
    ctl.on_gamepad_key(NAME_TO_CODE["CONTENTS_MENU"], "GUIDE")
    check(len(got) == 1 and got[0] in ("ROOT_MENU", "CONTENTS_MENU", "SETUP_MENU"),
          f"el botón del medio abre nuestro menú: {got}")
    got.clear()
    ctl._gamepad_exit_buttons = {"BACK:HOLD"}
    ctl.on_gamepad_key(NAME_TO_CODE["F1_BLUE"], "BACK:HOLD")
    check(len(got) == 1, f"con exit_buttons = [\"BACK:HOLD\"], mantener Back abre el menú (fuera de Juegos): {got}")
    ctl._gamepad_exit_buttons = set()
    got.clear()
    ctl._gamepad_menu_only = set()
    ctl.on_gamepad_key(NAME_TO_CODE["F1_BLUE"], "BACK+START")
    ctl.on_gamepad_key(NAME_TO_CODE["F1_BLUE"], "BACK:HOLD")
    check(got == [], f"fuera de los juegos, Back+Start y Back mantenido no hacen nada extra: {got}")
    ctl._gamepad_menu_only = {"app"}
    got.clear()
    ctl.on_gamepad_key(NAME_TO_CODE["RIGHT"])
    check(got == ["RIGHT"], f"en las demás, todo: {got}")
    ctl._gamepad_menu_only = {"juegos", "app"}
    ctl.on_key = real_on_key  # type: ignore[method-assign]
    await ctl.activities["fotos"].close()
    ctl._foreground = None

    print("Juegos (MAME)")
    from tele_cec.apps import mame as mame_mod
    check(mame_mod.split_title("Bubble Bobble (Japan, Ver 0.1)") == ("Bubble Bobble", "Japan, Ver 0.1")
          and mame_mod.split_title("Bubble 2000") == ("Bubble 2000", ""), "separa el nombre de la versión")
    mroot = tmp / "mame"
    (mroot / "roms").mkdir(parents=True)
    (mroot / "roms2").mkdir()
    for f in ("bublbobl.zip", "wboy.zip", "neogeo.zip", "drivedroid.img", "drivedroid.nfo"):
        (mroot / "roms" / f).write_bytes(b"x")
    (mroot / "roms2" / "suprmrio.7z").write_bytes(b"x")
    (mroot / "mame.ini").write_text(f"window 0\nrompath   {mroot}/roms;{mroot}/roms2;/no/existe\n")
    check(mame_mod.mame_ini_rompath(mroot / "mame.ini") == [f"{mroot}/roms", f"{mroot}/roms2", "/no/existe"],
          "lee el rompath de mame.ini")
    calls = mroot / "calls.txt"
    fake_mame = mroot / "mame"
    fake_mame.write_text(f"""#!/bin/sh
echo "$@" >> {calls}
[ "$1" = "-listxml" ] || exit 0
shift
echo '<?xml version="1.0"?><mame build="0.276">'
for r in "$@"; do case $r in
  bublbobl) echo '<machine name="bublbobl"><description>Bubble Bobble (Japan, Ver 0.1)</description><year>1986</year><manufacturer>Taito</manufacturer></machine>';;
  wboy) echo '<machine name="wboy" sourcefile="x"><description>Wonder Boy (set 1, 315-5177)</description><year>1986</year><manufacturer>Escape (Sega license)</manufacturer></machine>';;
  suprmrio) echo '<machine name="suprmrio"><description>Vs. Super Mario Bros. (set SM4-4 E)</description><year>1986</year><manufacturer>Nintendo</manufacturer></machine>';;
  neogeo) echo '<machine name="neogeo" isbios="yes"><description>Neo-Geo MV-6F</description></machine>';;
esac; done
echo '</mame>'
""")
    fake_mame.chmod(0o755)
    real_mame = mame_mod.MameActivity({"binary": str(fake_mame), "rompath": [str(mroot / "roms"), str(mroot / "roms2")]},
                                      cache_dir=mroot / "cache")
    games = real_mame.games()
    check([g.title for g in games] == ["Bubble Bobble", "Vs. Super Mario Bros.", "Wonder Boy"],
          f"lista los juegos (sin el BIOS ni lo que no es de MAME), por nombre: {[g.rom for g in games]}")
    check(games[0].sub == "1986 · Taito · Japan, Ver 0.1", f"con año, fabricante y versión: {games[0].sub}")
    check(real_mame.source() == ("3 juegos", True), f"en el menú: {real_mame.source()}")
    n_calls = len(calls.read_text().splitlines())
    again = mame_mod.MameActivity({"binary": str(fake_mame), "rompath": [str(mroot / "roms"), str(mroot / "roms2")]},
                                  cache_dir=mroot / "cache")
    check([g.rom for g in again.games()] == [g.rom for g in games] and len(calls.read_text().splitlines()) == n_calls,
          "la segunda vez sale del caché, sin preguntarle a MAME")
    (mroot / "roms" / "wboy.zip").unlink()
    check([g.rom for g in again.games()] == ["bublbobl", "suprmrio"], "si se borra una ROM, deja de aparecer")
    margs = real_mame.args("bublbobl")
    check(margs == [str(fake_mame), "-rompath", f"{mroot}/roms;{mroot}/roms2", "-ctrlrpath", f"{mroot}/cache/mame-ctrlr",
                    "-ctrlr", "tele-cec", "-autoboot_script", f"{mroot}/cache/mame-tele-cec.lua", "-autoboot_delay", "0",
                    "bublbobl"], f"cómo abre MAME (con su archivo de controles y el script de órdenes): {margs}")
    real_mame.write_lua()
    lua = (mroot / "cache" / "mame-tele-cec.lua").read_text()
    check("emu.pause()" in lua and "manager.machine:exit()" in lua and str(real_mame.cmd_file) in lua,
          "el script Lua pausa, sigue y sale con la API de MAME")
    real_mame.write_ctrlr()
    ctrlr = (mroot / "cache" / "mame-ctrlr" / "tele-cec.cfg").read_text()
    check('<port type="UI_MENU">' in ctrlr and "KEYCODE_TAB" in ctrlr and "JOYCODE" not in ctrlr,
          "el menú de MAME queda solo en Tab (el botón del medio es del nuestro)")
    check("-ctrlr" not in mame_mod.MameActivity({"guide_menu": False}).args("x"), "guide_menu = false: sin eso")
    empty = mame_mod.MameActivity({"binary": str(fake_mame), "rompath": [str(mroot / "vacia")]}, cache_dir=mroot / "c2")
    check(empty.source()[1] is False, f"sin ROMs no se puede elegir: {empty.source()}")

    class FakeMame(FakeProcMixin, mame_mod.MameActivity):
        def __init__(self, log):
            mame_mod.MameActivity.__init__(self, {"binary": str(fake_mame), "rompath": [str(mroot / "roms"),
                                                                                         str(mroot / "roms2")]},
                                           cache_dir=mroot / "cache")
            self.setup(log)

        async def open(self, rom=None) -> bool:
            self.log.append(f"juegos:open:{rom}")
            self.on, self.current_game, self.frozen = True, rom or self.current_game, False
            return True

        async def key(self, name) -> bool:
            self.log.append(f"mame:key:{name}")
            return True

        async def command(self, what, timeout=1.5) -> bool:
            self.log.append(f"mame:cmd:{what}")
            return self.on

        async def close(self) -> None:
            self.frozen = False
            await FakeProcMixin.close(self)
    mnames = lambda: [it["name"] for it in ctl.overlay.items]  # noqa: E731
    jm = FakeMame(log)
    ctl.activities["juegos"] = jm
    menu_items_before = ctl.cfg.menu.get("items")
    ctl.cfg.menu["items"] = ["netflix", "tidal", "videos", "fotos", "juegos"]
    await ctl.menu_open()
    check("Juegos" in mnames(), f"«Juegos» en el menú: {mnames()}")
    jm.current_game, start = "bublbobl", len(log)
    await ctl.run_action("app:juegos")
    check(ctl._menu_mode == "games" and not any(x.startswith("juegos:open") for x in log[start:]),
          f"app:juegos sin elegir juego: la lista, no el último que se jugó: {log[start:]}")
    jm.current_game = ""
    await ctl.menu_open()
    await ctl.menu_open(mnames().index("Juegos"))
    await press("SELECT")
    check(ctl._menu_mode == "games" and mnames() == ["Bubble Bobble", "Vs. Super Mario Bros."],
          f"OK sobre Juegos muestra la lista: {mnames()}")
    out = await press("DOWN", "SELECT")
    check("juegos:open:suprmrio" in out and ctl.current_app() == "juegos" and not ctl._menu_open,
          f"OK abre ese juego: {[x for x in out if not x.startswith('ov:')]}")
    check(await ctl.context() == "juegos", "contexto «juegos»")
    start = len(log)
    out = await press("EXIT")
    check(ctl._menu_mode == "games" and mnames()[:4] == ["Seguir jugando", "Salir del juego", "Opciones de MAME",
                                                         "Otras actividades"] and ctl.overlay.sel == 0,
          f"Atrás (jugando) muestra la lista encima del juego: {mnames()} {ctl.overlay.sel}")
    check(out.index("mame:cmd:pause") < out.index("ov:show:0") and jm.frozen,
          f"y pausa el juego antes de mostrarla: {out}")
    out = await press("EXIT")
    check(not ctl._menu_open and jm.on and not jm.frozen and "mame:cmd:resume" in out, f"Atrás otra vez: sigue jugando, sin pausa: {out}")
    while not ctl.queue.empty():
        ctl.queue.get_nowait()
    ctl.on_gamepad_key(NAME_TO_CODE["CONTENTS_MENU"], "START")
    ctl.on_gamepad_key(NAME_TO_CODE["F1_BLUE"], "BACK")
    check(ctl.queue.empty(), "Start y Back del joystick son del juego")
    ctl.on_gamepad_key(NAME_TO_CODE["CONTENTS_MENU"], "GUIDE")
    code, ts = await ctl.queue.get()
    await ctl.handle_key(code, ts)
    check(ctl._menu_open and ctl._menu_mode == "games" and jm.frozen,
          f"el botón del medio del joystick muestra nuestra lista (con el juego en pausa): {mnames()}")
    out = await press("SELECT")
    check(not ctl._menu_open and not jm.frozen, "«Seguir jugando» la cierra y saca la pausa")
    await press("EXIT")
    out = await press("DOWN", "DOWN", "SELECT")
    check(not ctl._menu_open and out[-2:] == ["mame:cmd:resume", "mame:key:Tab"] and not jm.frozen,
          f"«Opciones de MAME»: saca la pausa y abre el menú de MAME (Tab): {out}")
    await press("EXIT")
    await ctl.menu_open(0)  # ▼▼▼ seguidas las descarta el filtro de repeticiones: se elige directo
    await ctl.menu_close()
    await press("EXIT")
    ctl._menu_sel = 3
    await press("SELECT")
    check(ctl._menu_open and ctl._menu_mode == "activities" and jm.frozen and jm.on,
          "«Otras actividades»: el menú principal, con el juego todavía en pausa")
    await ctl.menu_close()
    check(not jm.frozen, "al cerrar el menú, el juego sigue")
    await press("EXIT")
    ctl._menu_sel = mnames().index("Bubble Bobble")
    out = await press("SELECT")
    check("juegos:open:bublbobl" in out and not jm.frozen,
          f"elegir otro juego lo cambia: {[x for x in out if not x.startswith('ov:')]}")
    await press("EXIT")
    ctl._menu_sel = 1
    await press("SELECT")  # «Salir del juego»
    check(not jm.on and ctl._menu_open and ctl._menu_mode == "activities", "«Salir del juego» cierra MAME y vuelve al menú")
    ctl._gamepad_exit_buttons = {"BACK:HOLD"}
    await ctl.menu_close()
    await ctl.switch_to("juegos", "wboy")
    ctl.on_gamepad_key(NAME_TO_CODE["F1_BLUE"], "BACK:HOLD")
    await ctl._macro_task
    check(not jm.on and ctl._menu_open and ctl._menu_mode == "games",
          f"con exit_buttons = [\"BACK:HOLD\"], mantener Back sale del juego y muestra la lista: {mnames()}")
    ctl._gamepad_exit_buttons = set()
    await ctl.menu_close()
    await ctl.switch_to("juegos", "bublbobl")
    jm.on = False   # el jugador salió con Esc en MAME
    ctl._switch_until = 0.0
    await ctl._app_gone("juegos")
    check(ctl._menu_open and ctl._menu_mode == "games" and "Bubble Bobble" in mnames(),
          f"si MAME se cierra solo, aparece la lista de juegos: {mnames()}")
    await press("EXIT")
    check(ctl._menu_open and ctl._menu_mode == "activities", "y Atrás vuelve al menú (no había juego abierto)")
    await ctl.menu_close()
    del ctl.activities["juegos"]
    if menu_items_before is None:
        ctl.cfg.menu.pop("items", None)
    else:
        ctl.cfg.menu["items"] = menu_items_before

    print("Menú en dos columnas")
    ctl._menu_columns = 2
    menu_items_before = ctl.cfg.menu.get("items")
    ctl.cfg.menu["items"] = ["netflix", "tidal", "videos", "fotos", "juegos"]
    jm.on = False
    ctl.activities["juegos"] = jm
    await ctl.menu_open(0)
    grid = mnames()
    check(ctl.overlay.columns == 2 and grid == ["Netflix", "Tidal", "Videos", "Fotos", "Juegos", "Ayuda"],
          f"el menú va en dos columnas: {grid} ({ctl.overlay.columns})")
    # 6 opciones → 3 por columna: Netflix Tidal Videos | Fotos Juegos Ayuda
    moves = []
    for k in ("DOWN", "RIGHT", "UP", "LEFT", "UP", "DOWN", "DOWN", "DOWN", "DOWN", "UP", "RIGHT"):
        await ctl.run_action(f"menu:{k.lower()}")
        moves.append(grid[ctl._menu_sel])
    check(moves == ["Tidal", "Juegos", "Fotos", "Netflix", "Ayuda", "Netflix", "Tidal", "Videos", "Fotos", "Videos", "Videos"]
          and ctl._menu_chip,
          f"▲ ▼ en el orden del menú (del último al primero y del final de una columna a la otra), ◀ ▶ a la otra "
          f"columna (en Videos, ▶ va a su botoncito): {moves}")
    await ctl.run_action("menu:right")
    check(grid[ctl._menu_sel] == "Ayuda", "▶ desde el botoncito: la otra columna")
    await ctl.run_action("menu:right")
    check(grid[ctl._menu_sel] == "Ayuda", "▶ en la última columna no hace nada")
    check([it.get("action") for it in ctl.overlay.items] == [None, None, "Más…", "Más…", None, None],
          f"Videos y Fotos muestran el botoncito «Más…»: {[it.get('action') for it in ctl.overlay.items]}")
    await ctl.menu_open(grid.index("Videos"))
    out = await press("RIGHT")
    check(out == ["ov:select:2:chip"] and ctl._menu_chip, f"▶ sobre Videos enfoca su botoncito: {out}")
    out = await press("LEFT")
    check(out == ["ov:select:2"] and not ctl._menu_chip, f"◀ vuelve a la fila: {out}")
    await ctl.run_action("menu:right")
    await ctl.run_action("menu:right")
    check(grid[ctl._menu_sel] == "Ayuda" and not ctl._menu_chip, "▶ otra vez pasa a la otra columna")
    await ctl.run_action("menu:left")
    check(grid[ctl._menu_sel] == "Videos" and not ctl._menu_chip, "◀ desde la otra columna vuelve a la fila (no al botoncito)")
    await ctl.run_action("menu:right")
    await press("SELECT")
    check(ctl._menu_mode == "folders" and all(it.get("kind") == "dir" for it in ctl.overlay.items)
          and ctl.overlay.items[0]["sub"] == "predeterminada",
          f"OK sobre el botoncito: la lista de carpetas (sin repetir la de siempre): {mnames()}")
    await press("EXIT")
    check(ctl._menu_mode == "activities" and grid[ctl._menu_sel] == "Videos" and not ctl._menu_chip,
          "Atrás desde la lista vuelve a la misma casilla")
    await press("RIGHT", "SELECT", "DOWN")
    out = await press("DOT")
    check(ctl.current_app() is None and out == ["ov:help:Ayuda · Menú de actividades"],
          f"• en la lista de Videos, sin nada abierto: la ayuda del menú: {out}")
    await press("EXIT")
    check(ctl._menu_mode == "activities" and grid[ctl._menu_sel] == "Videos", "Atrás vuelve al menú, sobre Videos")
    start = len(log)
    await press("SELECT")
    check("videos:open" in log[start:] and ctl.current_app() == "videos" and not ctl._menu_open,
          f"OK sobre la fila abre de una: {[x for x in log[start:] if not x.startswith('ov:')]}")
    await ctl.menu_open()
    check(grid[ctl._menu_sel] == "Videos", "con Videos abierto, el menú lo marca")
    out = await press("DOT")
    check(out == ["ov:help:Ayuda · Videos"], f"• en el menú, con Videos abierto: la ayuda de Videos: {out}")
    await press("EXIT")
    out = await press("SELECT")
    check(not ctl._menu_open and not opened(out), "OK sobre la que está en uso: solo cierra el menú")
    await ctl.menu_close()
    await ctl.activities["videos"].close()
    ctl._foreground = None
    del ctl.activities["juegos"]
    if menu_items_before is None:
        ctl.cfg.menu.pop("items", None)
    else:
        ctl.cfg.menu["items"] = menu_items_before
    ctl._menu_columns = 1

    print("Menú: el grupo «Videos y música»")
    musica = FakeMusicLocal(log)
    ctl.activities["musica"] = musica
    items_before = ctl.cfg.menu.get("items")
    ctl.cfg.menu["items"] = ["netflix", "tidal", "local", "fotos"]
    ctl.cfg.menu["groups"] = {"local": {"name": "Videos y música", "icon": "local.svg", "items": ["videos", "musica"]}}
    try:
        await ctl.menu_close()
        await press("ROOT_MENU")
        names = [it["name"] for it in ctl.overlay.items]
        grp = next(it for it in ctl.overlay.items if it.get("group") == "local")
        check(names[:4] == ["Netflix", "Tidal", "Videos y música", "Fotos"] and "Videos" not in names
              and "Música" not in names and grp["sub"] == "Videos · Música",
              f"una sola fila «Videos y música» (Videos y Música van adentro): {names} {grp['sub']}")
        out = await press("NUMBER3")
        check([it["name"] for it in ctl.overlay.items] == ["Videos", "Música"] and ctl._menu_group == "local"
              and ctl._menu_open, f"OK la abre: su lista, con Videos y Música: {[it['name'] for it in ctl.overlay.items]}")
        out = await press("EXIT")
        check(ctl._menu_open and ctl._menu_group is None and ctl.overlay.items[ctl.overlay.sel].get("group") == "local",
              f"Atrás vuelve al menú, con «Videos y música» elegida: {ctl.overlay.sel}")
        await press("RIGHT")
        out = await press("DOWN", "SELECT")
        check("musica:open" in out and ctl.current_app() == "musica" and not ctl._menu_open,
              f"▶ también la abre; elegir Música la abre: {[x for x in out if not x.startswith('ov:')]}")
        check(await ctl.context() == "musica", "contexto «musica»")
        out = await press("SELECT", "RIGHT", "FORWARD", "F2_RED", "F3_GREEN", "F1_BLUE")
        check(out[:5] == ["mpv:ok", "mpv:seek+10", "mpv:next", "mpv:shuffle", "ov:toast:Mezclado"] and out[5] == "mpv:info",
              f"en Música: OK, ▶ (buscar), ⏭ (tema siguiente), rojo (mezclar, como en Tidal), azul (qué suena); verde nada: {out}")
        out = await press("F4_YELLOW", "F4_YELLOW", "F4_YELLOW")
        check(out == ["mpv:loop", "ov:toast:Repetir toda la lista", "mpv:loop", "ov:toast:Repetir este tema",
                      "mpv:loop", "ov:toast:Sin repetir"], f"amarillo: repetir la lista, el tema, nada: {out}")
        await press("ROOT_MENU")
        grp = next(it for it in ctl.overlay.items if it.get("group") == "local")
        check(grp["current"] and ctl.overlay.items[ctl.overlay.sel] is grp,
              f"con Música abierta, el menú abre con «Videos y música» elegida y «en uso»: {grp}")
        fotos.content, fotos.on = True, False
        out = await press("NUMBER4")
        check("fotos:open" in out and "musica:close" not in out and musica.on,
              f"abrir Fotos con la música local sonando no la corta: {[x for x in out if not x.startswith('ov:')]}")
        await press("ROOT_MENU")
        grp = next(it for it in ctl.overlay.items if it.get("group") == "local")
        check(grp.get("badge") == "sonando", f"y en el menú, «Videos y música» dice «sonando»: {grp}")
        await press("EXIT")
        out = await press("PAUSE_PLAY_FUNCTION")
        check(out == ["mpv:ok"], f"en Fotos, ⏯ es de la música local: {out}")
        log.clear()
        await fotos._set_video(True)
        await fotos._set_video(False)
        check(log == ["mpv:pause=True", "mpv:pause=False"], f"un video de Fotos la pausa y al terminar sigue: {log}")
        out = await press("STOP")
        check(not fotos.on and musica.on and ctl._menu_open and "ov:busy:Cerrando Fotos…" in out,
              f"■ cierra Fotos (la música de fondo sigue) y muestra el menú: {out}")
        await press("EXIT")
        check(await ctl.context() == "musica", "Atrás cierra el menú y queda la Música")
        out = await press("STOP")
        check(not musica.on and ctl._menu_open and ctl._foreground is None and "ov:busy:Cerrando Música…" in out,
              f"■ en Música la cierra y muestra el menú (no parece que se cerró sola): {out}")
        await press("EXIT")
        await fotos.close()
    finally:
        ctl.cfg.menu["items"] = items_before
        ctl.cfg.menu.pop("groups", None)
        await musica.close()
        del ctl.activities["musica"]

    print("Menú al arrancar")
    ov_running = True
    ctl.overlay.running = lambda: ov_running  # type: ignore[attr-defined]

    async def no_warm() -> None:
        return None
    ctl.overlay.warm = no_warm  # type: ignore[attr-defined]
    real_sleep = asyncio.sleep

    async def quick_sleep(t, *a):
        await real_sleep(0)
    from tele_cec.controller import menu as menu_mod
    menu_mod.asyncio.sleep = quick_sleep  # type: ignore[assignment]
    try:
        await ctl.menu_close()
        start = len(log)
        await ctl.startup_menu()
        check(ctl._menu_open and log[start:] == ["ov:show:0"], f"sin nada abierto: el menú aparece solo: {log[start:]}")
        await ctl.menu_close()
        await ctl.run_action("app:tidal")
        start = len(log)
        await ctl.startup_menu()
        check(not ctl._menu_open and log[start:] == [], "con algo abierto (servicio reiniciado): no lo tapa")
        ctl.cfg.menu["open_on_start"] = False
        await ctl.run_action("app:netflix")
        await ctl.browser.close()
        await ctl.startup_menu()
        check(not ctl._menu_open, "menu.open_on_start = false: no")
        ctl.cfg.menu["open_on_start"] = True
    finally:
        menu_mod.asyncio.sleep = real_sleep  # type: ignore[assignment]

    print("QR del celular en el menú")
    qr = {"path": "/tmp/q.svg", "url": "192.168.1.50:8765", "title": "Manejá la TV desde el celular", "text": "…"}
    ctl.phone_qr = lambda: qr
    await ctl.menu_open()
    check(ctl.overlay.qr == qr, f"el menú de actividades muestra el QR de la página del celular: {ctl.overlay.qr}")
    await ctl.menu_close()

    def broken_qr():
        raise OSError("sin qrencode")
    ctl.phone_qr = broken_qr
    await ctl.menu_open()
    check(ctl._menu_open and ctl.overlay.qr is None, "si el QR falla, el menú igual se abre (sin QR)")
    await ctl.menu_close()
    ctl.phone_qr = None

    print("Sonido")
    menu_names = lambda: [it["name"] for it in ctl.overlay.items]  # noqa: E731
    from tele_cec.controller import menu as menu_mod
    from tele_cec.system import audio as audio_mod
    outs = [audio_mod.Output("TV (HDMI)", "hdmi", 53, "alsa_output.hdmi", default=True),
            audio_mod.Output("Parlante JBL", "bluetooth", None, mac="AA:BB:CC:DD:EE:FF")]
    chosen: list[str] = []
    nearby = [[audio_mod.Output("Auriculares Sony", "bluetooth", mac="11:22:33:44:55:66", paired=False)]]

    async def fake_select(o):
        chosen.append(o.name)
        if all(x.name != o.name for x in outs):
            outs.append(audio_mod.Output(**vars(o)))
        for x in outs:
            x.default = x.name == o.name
            x.paired = True
        return True, f"Sonido por {o.name}"

    class FakeScan:
        def __init__(self):
            self.on = False
            self.starts = 0

        def available(self):
            return True

        async def start(self, seconds=25):
            self.on, self.starts = True, self.starts + 1
            return True

        def running(self):
            return self.on

        async def stop(self):
            self.on = False

    def fake_nearby(skip):
        found = nearby.pop(0) if nearby else []
        return [o for o in found if o.mac not in skip]
    vol = {"level": 40, "muted": False}
    vol_calls: list[str] = []

    async def fake_change_volume(what, step=5):
        vol_calls.append(what)
        if what == "mute":
            vol["muted"] = not vol["muted"]
        else:
            vol["level"] = max(0, min(100, vol["level"] + (step if what == "+" else -step))) if what in "+-" else int(what[1:])
            vol["muted"] = False
        return True

    async def fake_get_volume():
        return vol["level"], vol["muted"]
    saved_audio = (audio_mod.available, audio_mod.list_outputs, audio_mod.current_name, audio_mod.select,
                   audio_mod.bt_nearby_audio, menu_mod.BT_SCAN_SECONDS, menu_mod.BT_POLL_SECONDS, ctl._bt_scan,
                   audio_mod.change_volume, audio_mod.get_volume, audio_mod.volume_now)
    audio_mod.change_volume = fake_change_volume  # type: ignore[assignment]
    audio_mod.get_volume = fake_get_volume  # type: ignore[assignment]
    audio_mod.volume_now = lambda: (vol["level"], vol["muted"])  # type: ignore[assignment]
    audio_mod.available = lambda: True  # type: ignore[assignment]
    audio_mod.list_outputs = lambda: [audio_mod.Output(**vars(o)) for o in outs]  # type: ignore[assignment]
    audio_mod.current_name = lambda: next(o.name for o in outs if o.default)  # type: ignore[assignment]
    audio_mod.select = fake_select  # type: ignore[assignment]
    audio_mod.bt_nearby_audio = fake_nearby  # type: ignore[assignment]
    menu_mod.BT_SCAN_SECONDS, menu_mod.BT_POLL_SECONDS = 0.3, 0.02  # type: ignore[assignment]
    scan = FakeScan()
    ctl._bt_scan = scan  # type: ignore[assignment]
    ctl._sound_on = True
    try:
        await press("ROOT_MENU")
        check(menu_names()[-2:] == ["Sonido", "Ayuda"] and ctl.overlay.items[-2]["sub"] == "TV (HDMI) · volumen 40 %",
              f"«Sonido» antes de la ayuda, con la salida actual: {menu_names()} {ctl.overlay.items[-2]['sub']}")
        snd = menu_names().index("Sonido") + 1
        nearby_backup = list(nearby)
        nearby.clear()  # primero, sin nada nuevo cerca
        await press(f"NUMBER{snd}")
        await asyncio.sleep(0.01)  # que arranque la búsqueda (va en segundo plano)
        check(ctl._menu_mode == "sound"
              and menu_names() == ["Volumen", "Temporizador para apagar", "TV (HDMI)", "Parlante JBL",
                                   "Buscando parlantes y auriculares…"]
              and ctl.overlay.sel == 2 and scan.starts == 1,
              f"OK abre el volumen y las salidas al instante, con la actual elegida, y busca Bluetooth: {menu_names()}")
        check(ctl.overlay.items[0]["level"] == 40 and not ctl.overlay.items[0]["muted"],
              f"la fila «Volumen» con su barra: {ctl.overlay.items[0]}")
        check("desconectado" in ctl.overlay.items[3]["sub"], f"el Bluetooth desconectado lo dice: {ctl.overlay.items[3]['sub']}")
        start = len(log)
        await press("UP", "UP", "LEFT", "LEFT", "RIGHT")
        check(vol_calls == ["-", "-", "+"] and vol["level"] == 35 and ctl.overlay.items[0]["level"] == 35
              and ctl._menu_mode == "sound" and "ov:level:0:35" in log[start:],
              f"en «Volumen», ◀ ▶ bajan y suben (la barra se actualiza sin rearmar la lista): {vol_calls} {log[start:]}")
        await press("SELECT")
        check(vol["muted"] and ctl.overlay.items[0]["badge"] == "en silencio" and ctl._menu_mode == "sound",
              f"OK pone el silencio: {ctl.overlay.items[0]}")
        await press("RIGHT")
        check(not vol["muted"] and vol["level"] == 40, f"subir el volumen saca el silencio: {vol}")
        await press("DOWN", "RIGHT")
        check(ctl.sleep_timer.active() and ctl.overlay.items[1]["sub"].startswith("Se apaga en 15 min")
              and ctl._menu_mode == "sound" and ctl.overlay.sel == 1,
              f"«Temporizador»: ▶ lo pone en 15 min: {ctl.overlay.items[1]}")
        await press("RIGHT", "SELECT")
        check(ctl.sleep_timer.choice == 45, f"▶ u OK: la opción siguiente (30, 45…): {ctl.sleep_timer.choice}")
        await press("LEFT", "LEFT", "LEFT")
        check(not ctl.sleep_timer.active() and ctl.overlay.items[1]["sub"].startswith("Sin temporizador"),
              f"◀ vuelve hasta «sin temporizador»: {ctl.overlay.items[1]['sub']}")
        await press("RIGHT", "EXIT")
        check(ctl._menu_mode == "activities" and ctl.overlay.items[snd - 1]["sub"].endswith("se apaga en 15 min"),
              f"el menú dice que está el temporizador: {ctl.overlay.items[snd - 1]['sub']}")
        ctl.sleep_timer.cancel()
        nearby.clear()
        await press(f"NUMBER{snd}")
        await asyncio.sleep(0.01)
        check(ctl._menu_mode == "sound" and ctl.overlay.sel == 2, f"y se vuelve a Sonido: {ctl.overlay.sel}")
        vol_calls.clear()
        start = len(log)
        await press("DOWN", "SELECT")
        out = log[start:]
        check(chosen == ["Parlante JBL"] and "ov:busy:Conectando Parlante JBL…" in out and not scan.on,
              f"elegir el Bluetooth corta la búsqueda y lo conecta: {chosen} {out}")
        check(ctl._menu_mode == "activities" and "ov:toast:Sonido por Parlante JBL" in out
              and ctl.overlay.items[snd - 1]["sub"] == "Parlante JBL · volumen 40 %",
              f"vuelve al menú con la salida nueva: {out} {ctl.overlay.items[snd - 1]['sub']}")

        nearby[:] = nearby_backup
        await press("RIGHT")
        check(ctl._menu_mode == "sound", "▶ sobre Sonido también abre las salidas")
        await press("DOWN")  # de JBL (la actual) a la fila de búsqueda
        await ctl._sound_scan_task
        check(menu_names() == ["Volumen", "Temporizador para apagar", "TV (HDMI)", "Parlante JBL", "Auriculares Sony",
                               "Buscar Bluetooth otra vez"]
              and "nuevo" in ctl.overlay.items[4]["sub"] and ctl.overlay.sel == 5,
              f"los auriculares que aparecen cerca se agregan al final (la selección no salta): {menu_names()} sel={ctl.overlay.sel}")
        await press("SELECT")
        await asyncio.sleep(0.01)
        check(scan.starts == 4 and menu_names()[-1] == "Buscando parlantes y auriculares…",
              f"«Buscar Bluetooth otra vez» vuelve a buscar: {menu_names()[-1]}")
        start = len(log)
        await press("UP", "SELECT")
        out = log[start:]
        check(chosen[-1] == "Auriculares Sony" and "ov:busy:Emparejando Auriculares Sony…" in out
              and ctl.overlay.items[snd - 1]["sub"].startswith("Auriculares Sony"),
              f"elegir uno nuevo lo empareja y pasa el sonido ahí: {out}")
        await press("RIGHT")
        out = await press("LEFT")
        check(ctl._menu_mode == "activities" and ctl._menu_open and not scan.on and not vol_calls,
              f"sobre una salida, ◀ vuelve al menú (no toca el volumen) y corta la búsqueda: {out} {vol_calls}")
        await press("RIGHT")
        out = await press("EXIT")
        check(ctl._menu_mode == "activities" and ctl._menu_open and not scan.on,
              f"Atrás vuelve al menú y corta la búsqueda: {out}")
        await press("EXIT")
    finally:
        (audio_mod.available, audio_mod.list_outputs, audio_mod.current_name, audio_mod.select,
         audio_mod.bt_nearby_audio, menu_mod.BT_SCAN_SECONDS, menu_mod.BT_POLL_SECONDS, ctl._bt_scan,
         audio_mod.change_volume, audio_mod.get_volume, audio_mod.volume_now) = saved_audio
        ctl._sound_on = False

    def dump(default: str) -> list[dict]:
        node = lambda i, name, **p: {"id": i, "type": "PipeWire:Interface:Node",  # noqa: E731
                                     "info": {"state": "idle", "props": {"media.class": "Audio/Sink",
                                                                         "node.name": name, **p}}}
        return [node(84, "alsa_output.platform-hdmi.stereo", **{"alsa.card_name": "vc4-hdmi-0"}),
                node(69, "bluez_output.8B_D9.1", **{"device.api": "bluez5"}),
                {"type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
                 "metadata": [{"key": "default.audio.sink", "value": {"name": default}}]}]
    saved_dump, saved_avail = audio_mod._pw_dump, audio_mod.available
    audio_mod.available = lambda: True  # type: ignore[assignment]
    try:
        audio_mod._pw_dump = lambda: dump("bluez_output.8B_D9.1")  # type: ignore[assignment]
        check(audio_mod.default_kind() == "bluetooth", "la salida actual: Bluetooth")
        del ctl._sound_off_tv  # la de verdad
        check(await ctl._sound_off_tv() == "bluetooth", "con Bluetooth, el sonido no sale por la TV")
        audio_mod._pw_dump = lambda: dump("alsa_output.platform-hdmi.stereo")  # type: ignore[assignment]
        check(await ctl._sound_off_tv() == "", "por HDMI, el sonido sale por la TV")
        audio_mod._pw_dump = lambda: []  # type: ignore[assignment]
        check(await ctl._sound_off_tv() == "", "sin saber (sin PipeWire), como si saliera por la TV: se pausa")
    finally:
        audio_mod._pw_dump, audio_mod.available = saved_dump, saved_avail
        ctl._sound_off_tv = by_tv

    cmds: list[str] = []

    async def fake_run(cmd, timeout=None):
        cmds.append(" ".join(cmd[1:]))
        return 0, "Volume: 0.35 [MUTED]\n"
    saved_run = audio_mod.run_cmd
    audio_mod.run_cmd = fake_run  # type: ignore[assignment]
    try:
        S = audio_mod.SINK
        await audio_mod.change_volume("+", 5)
        await audio_mod.change_volume("=70")
        await audio_mod.change_volume("mute")
        bad = await audio_mod.change_volume("=1000;rm")
        check(cmds == [f"set-volume -l 1.0 {S} 5%+", f"set-mute {S} 0", f"set-volume -l 1.0 {S} 70%",
                       f"set-mute {S} 0", f"set-mute {S} toggle"] and not bad,
              f"volumen: subir y fijar sacan el silencio; OK cambia el silencio; lo raro no se manda: {cmds}")
        check(await audio_mod.get_volume() == (35, True), "leer el volumen y el silencio")
    finally:
        audio_mod.run_cmd = saved_run  # type: ignore[assignment]

    print("Carpetas de contenido")
    usb = tmp / "media" / "usuario" / "KINGSTON"
    local = tmp / "Vídeos"
    (local / "serie").mkdir(parents=True)
    (local / "serie" / "cap1.MKV").write_bytes(b"")
    usb.mkdir(parents=True)
    (usb / "notas.txt").write_text("x")
    pats = [str(tmp / "media" / "*" / "*"), str(local)]
    found = activities_mod.find_media_folder(pats, activities_mod.VIDEO_EXT)
    check(found == local, f"pendrive sin videos: usa la carpeta local: {found}")
    (usb / "peli.mp4").write_bytes(b"")
    found = activities_mod.find_media_folder(pats, activities_mod.VIDEO_EXT)
    check(found == usb and activities_mod.describe_folder(Path("/media/usuario/KINGSTON")) == "Pendrive KINGSTON",
          f"con videos en el pendrive, va primero: {found}")
    check(activities_mod.find_media_folder(pats, activities_mod.IMAGE_EXT) is None, "sin fotos en ninguna: None")
    v = activities_mod.VideosActivity({"folders": pats, "command": ["vlc", "--qt-minimal-view", "{carpeta}"]})
    check(activities_mod._custom_command(v.command, usb) == ["vlc", "--qt-minimal-view", str(usb)]
          and v.procs == {"vlc"}, "command propio: {carpeta} se reemplaza")
    fotos_dir = tmp / "fotos" / "2020"
    fotos_dir.mkdir(parents=True)
    for n in ("b.jpg", "a.JPG", ".oculta.jpg", "nota.txt"):
        (fotos_dir / n).write_bytes(b"")
    ph = activities_mod.PhotosActivity({"folders": [str(tmp / "fotos")]})
    ph_list = ph.list_file(tmp / "fotos")
    ph.list_file = lambda folder: tmp / "cache" / "fotos.lst"  # type: ignore[method-assign]  # en la prueba, fuera de la caché
    n = ph.write_list(tmp / "fotos")
    lines = (tmp / "cache" / "fotos.lst").read_text().split()
    check(n == 2 and [Path(x).name for x in lines] == ["a.JPG", "b.jpg"] and ph_list.name.startswith("fotos-"),
          f"lista de fotos guardada (sin ocultos ni otros archivos): {[Path(x).name for x in lines]}")
    fargs = ph.default_args(tmp / "fotos", tmp / "cache" / "fotos.feh.lst")
    check(fargs[-2:] == ["--filelist", str(tmp / "cache" / "fotos.feh.lst")] and "--recursive" not in fargs,
          f"feh arranca con la lista (--filelist), sin recorrer la carpeta: {fargs[-2:]}")
    print("Un día como hoy (Fotos)")
    import datetime as dt_mod
    from tele_cec.apps import photos as photos_mod
    import struct

    def jpeg_exif(when: str, bo: str = "MM") -> bytes:
        """Un JPEG mínimo con la fecha en que se sacó (DateTimeOriginal), como los de una cámara."""
        e = ">" if bo == "MM" else "<"
        val = (when + "\0").encode()
        exif_off, data_off = 8 + 18, 8 + 18 + 18
        tiff = (bo.encode() + struct.pack(e + "HI", 42, 8)
                + struct.pack(e + "H", 1) + struct.pack(e + "HHII", 0x8769, 4, 1, exif_off) + struct.pack(e + "I", 0)
                + struct.pack(e + "H", 1) + struct.pack(e + "HHII", 0x9003, 2, len(val), data_off)
                + struct.pack(e + "I", 0) + val)
        app1 = b"Exif\0\0" + tiff
        return (b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0"
                + b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda\0\x08" + b"\0" * 6)
    hoy = tmp / "hoy"
    for rel in ("2014/11/IMG_20141115_100000.jpg", "2017/11/IMG-20171115-WA0003.jpg", "2017/11/VID_20171115_200000.mp4",
                "2020/11/IMG_20201113_090000.jpg", "2025/11/IMG_20251115_080000.jpg", "2018/03/IMG_20180321_120000.jpg",
                "2008/12/20-12-2008 presentacion/DSC00001.JPG"):
        (hoy / rel).parent.mkdir(parents=True, exist_ok=True)
        (hoy / rel).write_bytes(b"")
    (hoy / "2009" / "11").mkdir(parents=True)
    (hoy / "2009" / "11" / "DSC02815.JPG").write_bytes(jpeg_exif("2009:11:15 18:30:00", "MM"))
    (hoy / "2009" / "11" / "100_4558.JPG").write_bytes(jpeg_exif("2009:11:15 10:00:00", "II"))
    (hoy / "2009" / "11" / "sin_fecha.jpg").write_bytes(b"\xff\xd8\xff\xda\0\x02")
    check([photodates_mod.name_date(str(hoy / r)) for r in ("2014/11/IMG_20141115_100000.jpg", "x/IMG-20171115-WA0003.jpg",
                                                            "x/2017-11-15 10.00.00.jpg", "2009/11/DSC02815.JPG",
                                                            "2008/12/20-12-2008 presentacion/DSC00001.JPG",
                                                            "x/IMG_20211345_000000.jpg")]
          == ["20141115", "20171115", "20171115", None, "20081220", None],
          "la fecha del nombre (o de una carpeta «20-12-2008 …»); un número que no es fecha, no")
    check(photodates_mod.exif_date(str(hoy / "2009/11/DSC02815.JPG")) == "20091115"
          and photodates_mod.exif_date(str(hoy / "2009/11/100_4558.JPG")) == "20091115"
          and photodates_mod.exif_date(str(hoy / "2009/11/sin_fecha.jpg")) is None,
          "la fecha de la foto (EXIF), en los dos órdenes de bytes de las cámaras")
    ph = activities_mod.PhotosActivity({"folders": [str(hoy)]})
    ph.list_file = lambda folder: tmp / "cache" / "hoy.lst"  # type: ignore[method-assign]
    ph.running = lambda: False  # type: ignore[method-assign]
    # Un índice propio: el de otras pruebas puede tener su hilo esperando (sus Fotos «parecen abiertas»).
    photodates_mod._dates = photodates_mod.PhotoDates(tmp / "fotos-fechas.json")
    photodates_mod._dates.pause_s = 0.0
    ph.write_list(hoy)
    d = photodates_mod.dates()
    if d._thread is not None:
        d._thread.join(5)
    files_hoy = ph.mode_files(hoy, "mixed")
    check(not d.missing(files_hoy) and json.loads((tmp / "fotos-fechas.json").read_text())["files"]
          [str(hoy / "2009/11/DSC02815.JPG")] == "20091115",
          "al actualizar la lista, las fechas se leen de fondo y se guardan")
    check(d.update(files_hoy) == 0, "la segunda vez no se vuelve a leer nada")
    held = photodates_mod.PhotoDates(tmp / "fechas-pausa.json")
    held.pause_s, waits = 0.0, []
    real_hold_s = photodates_mod.HOLD_CHECK_S
    photodates_mod.HOLD_CHECK_S = 0.01
    held.hold = lambda: (waits.append(1) or len(waits) < 3)  # «Fotos abierta» las dos primeras veces
    try:
        held.update([str(hoy / "2009/11/DSC02815.JPG")])
    finally:
        photodates_mod.HOLD_CHECK_S = real_hold_s
    check(len(waits) == 3 and not held.missing([str(hoy / "2009/11/DSC02815.JPG")]),
          "mientras se miran las fotos, espera; después sigue leyendo")
    got, spread = ph.today_files(hoy, dt_mod.date(2025, 11, 15))
    check([Path(f).name for f in got] == ["100_4558.JPG", "DSC02815.JPG", "IMG_20141115_100000.jpg",
                                          "IMG-20171115-WA0003.jpg", "VID_20171115_200000.mp4"] and spread == 0,
          f"un día como hoy: las de un 15 de noviembre de otros años (no las de este año), de la más vieja a la más "
          f"nueva, con los videos: {[Path(f).name for f in got]}")
    got, spread = ph.today_files(hoy, dt_mod.date(2025, 11, 11))
    check(spread == 3 and [Path(f).name for f in got] == ["IMG_20201113_090000.jpg"],
          f"si no hay de ese día: las de esa semana (± 3 días): {[Path(f).name for f in got]}")
    check(ph.today_files(hoy, dt_mod.date(2025, 6, 1)) == ([], 0), "sin nada cerca: nada")

    class FakeDate(dt_mod.date):
        @classmethod
        def today(cls):
            return cls(2025, 11, 15)
    real_dt_menu, real_dt_pd = menu_ctl.datetime, photodates_mod.dt
    menu_ctl.datetime = SimpleNamespace(date=FakeDate, timedelta=dt_mod.timedelta)  # type: ignore[assignment]
    photodates_mod.dt = SimpleNamespace(date=FakeDate, timedelta=dt_mod.timedelta)  # type: ignore[assignment]
    real_fotos = ctl.activities["fotos"]
    ctl.activities["fotos"] = ph
    try:
        _, its = ctl._picker_entries("fotos", hoy)
        row = next((i for i in its if i.get("mode") == "today"), None)
        check(row is not None and row["name"] == "▶ Un día como hoy" and row["enabled"]
              and row["sub"] == "15 de noviembre: 4 fotos y 1 video de 2009, 2014 y 2017"
              and its.index(row) == 1 and its[2].get("mode") == "favorites" and its[3]["kind"] == "filter",
              f"en la carpeta de Fotos, después de los modos: «Un día como hoy» (y «Favoritas») con cuántas y de qué "
              f"años: {row}")
        _, its = ctl._picker_entries("fotos", hoy / "2014")
        check(not any(i.get("mode") == "today" for i in its), "en las subcarpetas no aparece")
        opened_files: list = []

        async def fake_open_mpv(files, start):
            opened_files.extend(files)
            return True
        ph._open_mpv = fake_open_mpv  # type: ignore[method-assign]
        real_which_hoy = photos_mod.shutil.which
        photos_mod.shutil.which = lambda name: "/usr/bin/" + name
        try:
            ok = await ph.open(hoy, mode="today")
        finally:
            photos_mod.shutil.which = real_which_hoy
        check(ok and ph.mode == "today" and ph.random_order and sorted(Path(f).name for f in opened_files)
              == sorted(["100_4558.JPG", "DSC02815.JPG", "IMG_20141115_100000.jpg", "IMG-20171115-WA0003.jpg",
                         "VID_20171115_200000.mp4"]),
              f"abrirlo: esas fotos y videos, al azar: {[Path(f).name for f in opened_files]}")
        check(ph._show_year and any(a.endswith("tele_cec_corner.lua") for a in ph.mpv_args(tmp / "p.lst", 0)),
              "con el script que escribe el año en la esquina")
        ordered: list = []

        async def fake_open_mpv_ordered(files, start):
            ordered.extend(files)
            return True
        ph._open_mpv = fake_open_mpv_ordered  # type: ignore[method-assign]
        ph.cfg["today_shuffle"] = False
        photos_mod.shutil.which = lambda name: "/usr/bin/" + name
        try:
            await ph.open(hoy, mode="today")
        finally:
            photos_mod.shutil.which = real_which_hoy
            ph.cfg.pop("today_shuffle")
        check(not ph.random_order and [Path(f).name for f in ordered][:2] == ["100_4558.JPG", "DSC02815.JPG"],
              f"con today_shuffle = false: año por año, del más viejo al más nuevo: {[Path(f).name for f in ordered]}")
        corner: list = []

        async def corner_cmd(*a, timeout=3.0):
            corner.append(a)
            return True, None
        ph.mpv.command = corner_cmd  # type: ignore[method-assign]
        ph.show_date = False
        await ph._mpv_file(str(hoy / "2009" / "11" / "DSC02815.JPG"))
        check(("script-message-to", "tele_cec_corner", "show", "2009", "hace 16 años") in corner,
              f"en cada foto, el año (de la foto misma, EXIF) y hace cuánto, en una esquina: {corner}")
        corner.clear()
        (hoy / "sueltas").mkdir()
        (hoy / "sueltas" / "sin_fecha.jpg").write_bytes(b"\xff\xd8\xff\xda\0\x02")
        await ph._mpv_file(str(hoy / "sueltas" / "sin_fecha.jpg"))
        check(("script-message-to", "tele_cec_corner", "clear") in corner, "sin fecha: no muestra nada")
        corner.clear()
        ph._show_year = False
        await ph._mpv_file(str(hoy / "2009" / "11" / "DSC02815.JPG"))
        check(corner == [("script-message-to", "tele_cec_corner", "clear")]
              and any("corner" in a for a in ph.mpv_args(tmp / "p.lst", 0)),
              f"en los otros modos, sin nada en la esquina (pero con el script, para prenderla con 1): {corner}")

        print("Fotos: la fecha en la esquina (1)")
        ph._show_date_file = lambda: tmp / "cache" / "fotos-fecha-en-pantalla"  # type: ignore[method-assign]
        ph.mode = "photos"

        async def mpv_path(prop):
            return str(hoy / "2009" / "11" / "DSC02815.JPG") if prop == "path" else None
        ph.mpv.get = mpv_path  # type: ignore[method-assign]
        real_use_mpv = ph.use_mpv
        ph.use_mpv = lambda mode: True  # type: ignore[method-assign]
        corner.clear()
        on = await ph.toggle_date()
        check(on == (True, False) and ("script-message-to", "tele_cec_corner", "show", "domingo 15 de noviembre de 2009",
                              "hace 16 años") in corner,
              f"1 la prende: el día exacto (de la foto) y hace cuánto: {corner}")
        check((tmp / "cache" / "fotos-fecha-en-pantalla").read_text().strip() == "si"
              and ph._load_show_date() is True, "y se acuerda para la próxima vez")
        corner.clear()
        (hoy / "2003" / "Diciembre").mkdir(parents=True)
        (hoy / "2003" / "Diciembre" / "DSC0001.JPG").write_bytes(b"\xff\xd8\xff\xda\0\x02")
        await ph._mpv_file(str(hoy / "2003" / "Diciembre" / "DSC0001.JPG"))
        await ph._mpv_file(str(hoy / "2009" / "11" / "sin_fecha.jpg"))
        await ph._mpv_file(str(hoy / "2008" / "12" / "20-12-2008 presentacion" / "DSC00001.JPG"))
        shown = [c[3] for c in corner if c[2] == "show"]
        check(shown == ["diciembre de 2003", "noviembre de 2009", "sábado 20 de diciembre de 2008"],
              f"sin el día en el nombre ni en la foto: el mes y el año de las carpetas: {shown}")
        corner.clear()
        ph._show_year = True  # en «Un día como hoy», con la fecha prendida: el día entero, no solo el año
        await ph._mpv_file(str(hoy / "2009" / "11" / "DSC02815.JPG"))
        check(corner and corner[-1][3] == "domingo 15 de noviembre de 2009", f"un día como hoy + fecha: {corner}")
        ph._show_year = False
        print("Fotos: un globo junto a la fecha si la foto o el video tiene la ubicación")

        def box(kind: bytes, body: bytes) -> bytes:
            return (8 + len(body)).to_bytes(4, "big") + kind + body
        xyz = box(b"udta", box(b"\xa9xyz", (18).to_bytes(2, "big") + b"\x15\xc7-34.6037-058.3816/"))
        mp4 = box(b"ftyp", b"isom\0\0\2\0isom") + box(b"mdat", b"\0" * 4000) + box(b"moov", box(b"mvhd", b"\0" * 20) + xyz)
        loci = box(b"loci", b"\0\0\0\0\x15\xc7\0\0" + int(-58.3816 * 65536).to_bytes(4, "big", signed=True)
                   + int(-34.6037 * 65536).to_bytes(4, "big", signed=True) + b"\0\0\0\0earth\0\0")
        apple = (box(b"keys", b"\0" * 8 + box(b"mdta", b"com.apple.quicktime.location.ISO6709"))
                 + box(b"ilst", box(b"\0\0\0\1", box(b"data", b"\0\0\0\1\0\0\0\0+40.7128-074.0060+010.000/"))))
        vdir = hoy / "2017" / "11"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "VID_20171115_200000.mp4").write_bytes(mp4)
        (vdir / "VID_20171115_200001.mp4").write_bytes(box(b"moov", box(b"udta", loci)) + box(b"mdat", b"\0" * 100))
        (vdir / "IMG_2001.MOV").write_bytes(box(b"ftyp", b"qt  ") + box(b"moov", box(b"meta", apple)))
        (vdir / "VID_20171115_200002.mp4").write_bytes(box(b"ftyp", b"isom") + box(b"moov", box(b"mvhd", b"\0" * 20)))
        gps = photodates_mod.video_gps
        check(gps(str(vdir / "VID_20171115_200000.mp4")) == (-34.6037, -58.3816)
              and gps(str(vdir / "VID_20171115_200001.mp4")) == (-34.603699, -58.381592)
              and gps(str(vdir / "IMG_2001.MOV")) == (40.7128, -74.006)
              and gps(str(vdir / "VID_20171115_200002.mp4")) is None and gps(str(hoy / "2009" / "11" / "DSC02815.JPG")) is None,
              "la ubicación de un video: ©xyz (Android, con el índice al final), loci (3GPP) e ISO6709 (iPhone)")
        corner.clear()
        await ph._mpv_file(str(vdir / "VID_20171115_200000.mp4"))
        check(corner and corner[-1][2] == "show" and corner[-1][3] == "miércoles 15 de noviembre de 2017"
              and corner[-1][-1] == "globe",
              f"con la fecha prendida y ubicación: el globo al lado: {corner}")
        corner.clear()
        await ph._mpv_file(str(vdir / "VID_20171115_200002.mp4"))
        check(corner and corner[-1][-1] != "globe" and corner[-1][3].endswith("2017"), f"sin ubicación, sin globo: {corner}")
        ph.cfg["show_location"] = False
        corner.clear()
        await ph._mpv_file(str(vdir / "VID_20171115_200000.mp4"))
        check(corner and corner[-1][-1] != "globe", f"[apps.fotos] show_location = false lo apaga: {corner}")
        ph.cfg.pop("show_location")
        ph.show_date = False
        corner.clear()
        await ph._mpv_file(str(vdir / "VID_20171115_200000.mp4"))
        check(not any(c[-1] == "globe" for c in corner), f"con la fecha apagada, tampoco: {corner}")
        ph.show_date = True
        for f in vdir.glob("VID_20171115_20000[12].mp4"):
            f.unlink()
        (vdir / "IMG_2001.MOV").unlink()
        corner.clear()
        off = await ph.toggle_date()
        check(off == (False, False) and corner == [("script-message-to", "tele_cec_corner", "clear")]
              and (tmp / "cache" / "fotos-fecha-en-pantalla").read_text().strip() == "no",
              "otra vez 1: la saca (y se acuerda)")
        ph.use_mpv = lambda mode: False  # type: ignore[method-assign]
        check(await ph.toggle_date() is None and ph.show_date is False, "con feh no se puede (lo avisa el controlador)")
        ph.use_mpv = real_use_mpv  # type: ignore[method-assign]

        print("Fotos: CC con los nombres de las caras (abajo a la izquierda)")
        import tele_cec.apps.photos as photos_m
        real_log_dir = photos_m.LOG_DIR
        photos_m.LOG_DIR = tmp / "cache"
        real_faces_on, real_names_seen = ph.faces_on, ph.faces.names_seen
        seen_lvl: list = []
        ph.faces_on = lambda: True  # type: ignore[method-assign]

        def fake_names(path, level=3):
            seen_lvl.append(level)
            return ["Persona A ✓", "Persona B ?"]
        ph.faces.names_seen = fake_names  # type: ignore[method-assign]
        steps = []
        for _ in range(4):
            corner.clear()
            steps.append((await ph.toggle_date(), [c[2:] for c in corner if c[2] == "names"]))
        check([x[0] for x in steps] == [(True, False), (True, True), (False, True), (False, False)],
              f"CC: nada → fecha → fecha y nombres → nombres → nada: {[x[0] for x in steps]}")
        check(steps[0][1] == [] and steps[1][1] == [("names", "Persona A ✓ · Persona B ?")]
              and steps[2][1] == [("names", "Persona A ✓ · Persona B ?")] and steps[3][1] == [("names",)],
              f"los nombres abajo a la izquierda, y al apagarlos se borran: {[x[1] for x in steps]}")
        await ph.toggle_date()
        await ph.toggle_date()
        check(ph.show_names and (tmp / "cache" / "fotos-nombres-en-pantalla").read_text().strip() == "si"
              and ph._load_show_names() is True, "los nombres se acuerdan para la próxima vez")
        corner.clear()
        seen_lvl.clear()
        ph.cfg["names_level"] = 0
        await ph._mpv_file(str(hoy / "2003" / "Diciembre" / "DSC0001.JPG"))
        check(seen_lvl == [0] and any(c[2] == "names" for c in corner),
              f"en cada foto nueva, con el nivel de la configuración (names_level): {seen_lvl}")
        ph.cfg.pop("names_level")
        ph.faces_on = lambda: False  # type: ignore[method-assign]
        corner.clear()
        await ph._mpv_file(str(hoy / "2003" / "Diciembre" / "DSC0001.JPG"))
        sd = ph.show_date
        check(corner[-1] == ("script-message-to", "tele_cec_corner", "names") and (await ph.toggle_date())[0] != sd,
              "sin base de caras: no hay nombres, y CC solo prende y apaga la fecha")
        ph.show_names = False
        ph.faces_on, ph.faces.names_seen = real_faces_on, real_names_seen  # type: ignore[method-assign]
        photos_m.LOG_DIR = real_log_dir
        ph.show_date = False
        check(photodates_mod.date_text((2026, 11, 14), dt_mod.date(2026, 11, 15))[1] == "ayer"
              and photodates_mod.date_text((2026, 8, 1), dt_mod.date(2026, 11, 15))[1] == "hace 3 meses"
              and photodates_mod.date_parts("/f/2005/Mar del Plata/a.jpg") == (2005, None, None, None)
              and photodates_mod.date_parts("/f/2019/Viaje/1/a.jpg") == (2019, None, None, None)
              and photodates_mod.date_parts("/f/sin fecha/a.jpg") is None,
              "hace cuánto (ayer, meses); «Mar del Plata» no es marzo; una subcarpeta «1» no es enero")
        dp = photodates_mod.date_parts
        check(dp("/f/2007/10/dcao0424.jpg", "20020101") == (2007, 10, None, None)
              and dp("/f/2008/IMG_20071231_2300.jpg", "20071231") == (2007, 12, 31, None)
              and dp("/f/2007/bajadas 10-12-07/DCAO0281.JPG", "20071121") == (2007, 11, 21, None)
              and dp("/f/2007/10/dcao0001.jpg", "20070101") == (2007, 10, None, None)
              and dp("/f/2018/01/IMG_20180101_0010.jpg", "20180101") == (2018, 1, 1, None),
              "una fecha que contradice la carpeta (el reloj de la cámara sin poner) no vale: manda la carpeta "
              "(salvo el 31 de diciembre en la carpeta del año siguiente)")
        check(dp("/f/1980-2000/IMG-20200113-WA0005.jpg", "20200113") == (1980, None, None, 2000)
              and photodates_mod.date_text((1980, None, None, 2000)) == ("entre 1980 y 2000", ""),
              "una carpeta «1980-2000»: entre esos años (no la fecha en que se escaneó o se mandó)")
        check(dp("/f/Varias/casa/108 (09-08).jpg") == (2008, 9, None, None)
              and dp("/f/Varias/casa/015 (10-97).jpg") == (1997, 10, None, None),
              "«108 (09-08).jpg»: septiembre de 2008")
        hits = photodates_mod.PhotoDates(tmp / "fechas-plaus.json")
        hits._data = {"/f/2007/10/a.jpg": "20020101", "/f/2002/01/b.jpg": "20020101"}
        check(hits.on_this_day(list(hits._data), dt_mod.date(2025, 1, 1)) == ["/f/2002/01/b.jpg"],
              "y en «Un día como hoy» tampoco aparece (si no, cada 1.º de enero se llenaba de esas)")
        FakeDate.today = classmethod(lambda cls: cls(2025, 6, 1))  # type: ignore[method-assign]
        _, its = ctl._picker_entries("fotos", hoy)
        row = next(i for i in its if i.get("mode") == "today")
        check(not row["enabled"] and row["sub"] == "No hay fotos de un 1 de junio en otros años",
              f"sin fotos de esa fecha: lo dice: {row['sub']}")
        check(menu_ctl._years_text([2009, 2010, 2012, 2014, 2023]) == "de 5 años, entre 2009 y 2023"
              and menu_ctl._years_text([2014]) == "de 2014", "los años")

        print("Fotos: favoritas (2)")
        fav = str(hoy / "2009" / "11" / "DSC02815.JPG")
        vid = str(hoy / "2017" / "11" / "VID_20171115_200000.mp4")
        check(ph.favorites() == [] and not ph.is_favorite(fav), "de entrada no hay ninguna")
        check(ph.toggle_favorite(fav) is True and ph.is_favorite(fav)
              and (tmp / "datos" / "fotos-favoritas.txt").read_text() == fav + "\n",
              "2 guarda la foto que se ve en ~/.local/share/tele-cec/fotos-favoritas.txt (no en la caché)")
        ph.show_date = False
        corner.clear()
        await ph._mpv_file(fav)
        check(corner == [("script-message-to", "tele_cec_corner", "show", "★", "")],
              f"en la esquina se ve un ★ (aunque la fecha esté apagada): {corner}")
        ph.show_date = True
        corner.clear()
        await ph.refresh_corner()
        check(corner and corner[-1][3] == "★ domingo 15 de noviembre de 2009", f"con la fecha prendida: ★ y la fecha: {corner}")
        ph.show_date = False
        corner.clear()
        await ph._mpv_file(str(hoy / "2009" / "11" / "sin_fecha.jpg"))
        check(corner == [("script-message-to", "tele_cec_corner", "clear")], "una que no es favorita: nada")
        ph.toggle_favorite(vid)
        ph.toggle_favorite("/no/existe.jpg")
        check(ph.favorite_files() == [fav, vid], "para verlas: las que existen, en el orden en que se guardaron")
        _, its = ctl._picker_entries("fotos", None)
        row = its[-1]
        check(row.get("mode") == "favorites_all" and row["name"] == "▶ ★ Favoritas" and row["enabled"]
              and row["sub"] == "1 foto y 1 video guardadas con 1 · otra vez 1 las saca" and row["path"] == its[0]["path"]
              and its[0]["kind"] == "dir",
              f"en Carpetas ▸ (la lista de carpetas), al final: «★ Favoritas» con cuántas hay: {row}")
        _, its = ctl._picker_entries("fotos", hoy)
        check([i.get("mode") for i in its if i.get("mode") in ("today", "favorites")] == ["today", "favorites"],
              "y adentro de la carpeta, después de «Un día como hoy»")
        check(ph.favorite_files(hoy / "2009") == [fav] and ph.favorite_files(hoy / "2017") == [vid]
              and ph.favorite_files(hoy / "20") == [], "adentro de una carpeta, solo las de ahí (y sus subcarpetas)")
        _, its = ctl._picker_entries("fotos", hoy / "2009")
        row = [i for i in its if i.get("mode") == "favorites"]
        check(len(row) == 1 and row[0]["path"] == str(hoy / "2009") and row[0]["sub"].startswith("1 foto guardada con 1"),
              f"en una subcarpeta con favoritas, también la fila (con las de ahí): {row}")
        favs_opened: list = []

        async def fake_open_mpv_favs(files, start):
            favs_opened.extend(files)
            return True
        ph._open_mpv = fake_open_mpv_favs  # type: ignore[method-assign]
        photos_mod.shutil.which = lambda name: "/usr/bin/" + name
        try:
            ok = await ph.open(hoy, mode="favorites")
            check(ok and favs_opened == [fav, vid] and ph.mode == "favorites" and not ph.random_order
                  and not ph._show_year, f"abrirlas: las favoritas en el orden guardado, con mpv: {favs_opened}")
            ph._favorites = None  # se vuelven a leer del archivo
            check(ph.toggle_favorite(fav) is False and not ph.is_favorite(fav)
                  and ph.favorites() == [vid, "/no/existe.jpg"], "otra vez 2: la saca")
            ph._favorites = []
            ph._save_favorites()
            ok = await ph.open(hoy, mode="favorites")
            check(not ok and ph.fail_text.startswith("No hay favoritas en esta carpeta"), f"sin ninguna: avisa: {ph.fail_text}")
            ok = await ph.open(hoy, mode="favorites_all")
            check(not ok and ph.fail_text.startswith("Todavía no hay favoritas"), f"y desde afuera de las carpetas: {ph.fail_text}")
            row = ctl._picker_entries("fotos", None)[1][-1]
            check(not row["enabled"] and row["sub"].startswith("Todavía no hay"), f"y en Carpetas ▸ queda en gris: {row}")
        finally:
            photos_mod.shutil.which = real_which_hoy
        check(photos_mod.FAVORITES in photos_mod.ALL_MODES and photos_mod.MODE_NAMES[photos_mod.FAVORITES] == "favoritas"
              and photos_mod.ALL_FAVORITES in photos_mod.ALL_MODES,
              "es un modo más (el celular también puede pedirlo)")
    finally:
        ctl.activities["fotos"] = real_fotos
        menu_ctl.datetime, photodates_mod.dt = real_dt_menu, real_dt_pd

    print("Fotos y videos (mpv)")
    from tele_cec.apps import photos as photos_mod
    mix = tmp / "mix" / "2020" / "11"
    mix.mkdir(parents=True)
    for n in ("IMG_20201130_185306.jpg", "VID_20201108_154412.3gp", "IMG_20201101_090000.jpg",
              "VID-20201120-WA0001.mp4", "sin_fecha.png"):
        (mix / n).write_bytes(b"")
    pm = activities_mod.PhotosActivity({"folders": [str(tmp / "mix")], "delay_s": 6})
    pm.list_file = lambda folder: tmp / "cache" / "mix.lst"  # type: ignore[method-assign]
    pm.write_list(tmp / "mix")
    names = lambda files: [Path(f).name for f in files]  # noqa: E731
    mixed = pm.mode_files(tmp / "mix", "mixed")
    check(names(mixed) == ["IMG_20201101_090000.jpg", "VID_20201108_154412.3gp", "VID-20201120-WA0001.mp4",
                           "IMG_20201130_185306.jpg", "sin_fecha.png"],
          f"fotos y videos: por la fecha del nombre (cada video en su lugar): {names(mixed)}")
    check(names(pm.mode_files(tmp / "mix", "videos")) == ["VID_20201108_154412.3gp", "VID-20201120-WA0001.mp4"]
          and len(pm.mode_files(tmp / "mix", "photos")) == 3 and pm.counts(tmp / "mix") == (3, 2),
          f"solo videos / solo fotos / cuántos hay: {pm.counts(tmp / 'mix')}")
    import threading as _th
    for i in range(300):  # una carpeta más grande: que escribir la lista tarde un poco
        (mix / f"IMG_2020110{i % 9}_{i:06d}.jpg").write_bytes(b"")
    workers = [_th.Thread(target=pm.write_list, args=(tmp / "mix",)) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    check(pm.counts(tmp / "mix") == (303, 2) and not list((tmp / "cache").glob("*.tmp")),
          f"cuatro actualizaciones a la vez: la lista queda entera y sin temporales: {pm.counts(tmp / 'mix')}")
    pm._refresh_task = None
    pm._refresh_later(tmp / "mix")
    check(pm._refresh_task is None, "recién actualizada: no la vuelve a recorrer (cambiar de modo con ▼ no la repite)")
    vids = pm.mode_files(tmp / "mix", "videos")
    check(pm._start_at(vids, str(mix / "IMG_20201110_120000.jpg")) == 1 and pm._start_at(mixed, mixed[3]) == 3,
          "al cambiar de modo sigue desde ahí (el mismo archivo o el siguiente por fecha)")
    margs = pm.mpv_args(tmp / "cache" / "p.lst", 3)
    check(margs[0] == "mpv" and "--fs" in margs and "--image-display-duration=6" in margs
          and "--playlist-start=3" in margs and any(a.startswith("--input-ipc-server=") for a in margs),
          f"mpv: pantalla completa, el mismo tiempo por foto, desde ahí y con canal de control: {margs}")
    check("--prefetch-playlist=yes" in margs, "mpv lee la foto siguiente mientras se ve esta")
    check("--sub-auto=no" in margs and "--audio-file-auto=no" in margs,
          "Fotos no recorre la carpeta buscando subtítulos ni audio aparte (por la red tardaba segundos cada video)")
    from tele_cec.apps import mpv as mpv_mod
    real_pi, real_env = mpv_mod.pi_decoder, os.environ.get("WAYLAND_DISPLAY")
    try:
        mpv_mod.pi_decoder = lambda: True
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        pi_args = mpv_mod.video_args()
        mpv_mod.pi_decoder = lambda: False
        other = mpv_mod.video_args()
        # Al prender la Pi el servicio arranca antes que el escritorio: sin WAYLAND_DISPLAY en su entorno (las fotos
        # salían azules). Se encuentra igual, por el socket de Wayland.
        mpv_mod.pi_decoder = lambda: True
        os.environ.pop("WAYLAND_DISPLAY", None)
        run_dir = tmp / "run-user"
        run_dir.mkdir()
        (run_dir / "wayland-0").write_text("")
        real_xdg = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = str(run_dir)
        try:
            boot_args = mpv_mod.video_args()
        finally:
            if real_xdg is None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
            else:
                os.environ["XDG_RUNTIME_DIR"] = real_xdg
    finally:
        mpv_mod.pi_decoder = real_pi
        if real_env is None:
            os.environ.pop("WAYLAND_DISPLAY", None)
        else:
            os.environ["WAYLAND_DISPLAY"] = real_env
    check(boot_args[:3] == ["--vo=gpu", "--gpu-api=opengl", "--hwdec=no"],
          f"recién prendida la Pi (el servicio sin WAYLAND_DISPLAY): igual con OpenGL, no azul: {boot_args}")
    check(pi_args[:3] == ["--vo=gpu", "--gpu-api=opengl", "--hwdec=no"] and pi_args[3].endswith("tele_cec_vo.lua")
          and Path(pi_args[3].split("=", 1)[1]).is_file(),
          f"en la Pi: fotos con OpenGL (8 bits), sin hardware, y el script elige la salida de cada archivo: {pi_args}")
    check(other == ["--hwdec=auto-safe"], f"fuera de la Pi: lo que elija mpv: {other}")
    # Reinicio del servicio con la presentación abierta: se recuerda de qué carpeta y con qué modo era (si no, ▼ decía
    # «con el visor configurado no hay otros modos»).
    from tele_cec.apps import photos as photos_ro
    real_ro_dir, real_ro_pids = photos_ro.LOG_DIR, photos_ro.PhotosActivity.pids
    try:
        photos_ro.LOG_DIR = tmp / "cache-abierta"
        photos_ro.LOG_DIR.mkdir()
        photos_ro.PhotosActivity.pids = lambda self, fresh=False: [777]
        fo = activities_mod.PhotosActivity({})
        check(fo.current_folder is None, "sin nada anotado: no sabe de qué carpeta es")
        fo.current_folder, fo.mode, fo.random_order, fo.order_now = Path("/f/2024"), "videos", True, "random"
        fo._save_open()
        fr = activities_mod.PhotosActivity({})
        check(fr.current_folder == Path("/f/2024") and fr.mode == "videos" and fr.random_order,
              "reiniciado con la misma presentación abierta: sigue sabiendo la carpeta, el modo y el orden")
        photos_ro.PhotosActivity.pids = lambda self, fresh=False: [888]
        fx = activities_mod.PhotosActivity({})
        check(fx.current_folder is None, "otra presentación (otro proceso): no usa lo anotado")
    finally:
        photos_ro.LOG_DIR, photos_ro.PhotosActivity.pids = real_ro_dir, real_ro_pids
    # El servicio se reinició con la presentación abierta: nadie escuchaba a su mpv (la fecha quedaba fija).
    real_pids = mpv_mod.mpv_pids
    try:
        mpv_mod.mpv_pids = lambda sock, fresh=False: [4321]
        fa = activities_mod.PhotosActivity({})
        fa.mpv.socket_path = tmp / "fotos-test.sock"
        check(not fa.mpv.lost_watch() and not fa.rewatch(), "sin el canal de mpv (Fotos cerrado): nada que escuchar")
        fa.mpv.socket_path.touch()
        check(fa.mpv.lost_watch() and fa.rewatch() and not fa.rewatch(),
              "Fotos abierto y nadie escuchando a su mpv (reinicio del servicio): lo vuelve a escuchar, una vez")
        fa.mpv.stop_watch()
        check(not fa.mpv.lost_watch() and not fa.rewatch(),
              "al cerrar se deja de escuchar a propósito: aunque mpv tarde en irse, no lo vuelve a escuchar")
        ra = activities_mod.RadioActivity({"stations": [{"name": "X", "url": "http://x"}]})
        ra.mpv.socket_path = fa.mpv.socket_path
        check(ra.rewatch() == bool(ra.covers), "la Radio también (si busca tapas)")
        ra.mpv.stop_watch()
        ctl_rw = SimpleNamespace(activities={"fotos": activities_mod.PhotosActivity({})})
        ctl_rw.activities["fotos"].mpv.socket_path = fa.mpv.socket_path
        Controller._rewatch(ctl_rw)
        check(ctl_rw.activities["fotos"].mpv._watch is not None, "watch_apps lo revisa cada 1,5 s")
        ctl_rw.activities["fotos"].mpv.stop_watch()
        await asyncio.sleep(0)
    finally:
        mpv_mod.mpv_pids = real_pids
        (tmp / "fotos-test.sock").unlink(missing_ok=True)
    real_which = photos_mod.shutil.which
    try:
        photos_mod.shutil.which = lambda name: "/usr/bin/" + name
        check(activities_mod.PhotosActivity({}).use_mpv("photos")
              and not activities_mod.PhotosActivity({"viewer": "feh"}).use_mpv("photos")
              and activities_mod.PhotosActivity({"viewer": "feh"}).use_mpv("videos"),
              "«solo fotos» va con mpv (la placa de video); con viewer = \"feh\", el de antes (los videos, siempre mpv)")
        photos_mod.shutil.which = lambda name: None if name == "mpv" else "/usr/bin/" + name
        check(not activities_mod.PhotosActivity({}).use_mpv("photos"), "sin mpv instalado, «solo fotos» sigue con feh")
    finally:
        photos_mod.shutil.which = real_which
    one = [str(mix / f"IMG_2020110{i}_000000.jpg") for i in range(6)]
    many = one + [str(mix / "2019" / f"IMG_2019010{i}_000000.jpg") for i in range(6)]
    check(not pm.shuffled_order(one) and pm.shuffled_order(many),
          "al azar si hay subcarpetas con fotos; una carpeta sola, en orden")
    pm.shuffle = True
    check(pm.shuffled_order(one), "con shuffle = true, siempre al azar")
    pm.shuffle = False
    import random as _random
    _random.seed(7)
    mixed_up, first = pm.shuffle_from(many, many[8])
    check(first == many[8] and mixed_up[0] == many[8] and sorted(mixed_up) == sorted(many) and mixed_up != many,
          f"mezclada, empezando por la foto que se veía (al cambiar de modo con ▼): {[Path(x).name for x in mixed_up[:3]]}")
    mixed_up, first = pm.shuffle_from(many, None)
    check(first is None and sorted(mixed_up) == sorted(many), "al abrir: toda mezclada")
    pm.random_order = True
    fargs = pm.default_args(tmp / "mix", tmp / "cache" / "x.lst")
    check("--randomize" not in fargs and "--sort=filename" not in fargs,
          f"feh con la lista ya mezclada: la deja como viene (sin ordenarla por nombre): {fargs[-4:]}")
    pm.random_order = False
    fargs = pm.default_args(tmp / "mix", tmp / "cache" / "x.lst")
    check("--sort=filename" not in fargs and "--randomize" not in fargs,
          "en orden: feh también la deja como viene (ya va en el orden elegido con 2)")
    check("--sort=filename" in pm.default_args(tmp / "mix"), "sin la lista: por nombre")

    real_pka = ctl._play_kind_ask   # «¿Qué ver?» antes de abrir: se prueba aparte (ver «la pregunta ¿Qué ver?»)

    async def no_ask(*_a):
        return False
    ctl._play_kind_ask = no_ask  # type: ignore[method-assign]
    print("Fotos: el orden (2) y «Por fecha»")
    pf_root = tmp / "porfecha"
    (pf_root / "2020" / "11").mkdir(parents=True)
    for n in ("IMG_20201130_185306.jpg", "VID_20201108_154412.3gp", "IMG_20201101_090000.jpg",
              "VID-20201120-WA0001.mp4", "sin_fecha.png"):
        (pf_root / "2020" / "11" / n).write_bytes(b"")
    (pf_root / "1900-1980").mkdir()
    (pf_root / "1900-1980" / "abuela.jpg").write_bytes(b"")
    (pf_root / "2018").mkdir()
    (pf_root / "2018" / "playa.jpg").write_bytes(b"")
    pd = activities_mod.PhotosActivity({"folders": [str(pf_root)]})
    pd.list_file = lambda folder: tmp / "cache" / "porfecha.lst"  # type: ignore[method-assign]
    pd.write_list(pf_root)
    pm_ = photos_mod.parse_date_mode
    check(pm_("date:2015") == ((2015, 1), (2015, 12)) and pm_("date:2015-12") == ((2015, 12), (2015, 12))
          and pm_("date:1990..2005") == ((1990, 1), (2005, 12)) and pm_("date:2015-3..2020-6") == ((2015, 3), (2020, 6))
          and pm_("date:2015-3..2015") == ((2015, 3), (2015, 12)) and pm_("date:2005..1990") is None
          and pm_("date:2015-6..2015-3") is None and pm_("date:2015-13") is None and pm_("photos") is None
          and photos_mod.valid_mode("date:2015-3") and photos_mod.valid_mode("mixed")
          and not photos_mod.valid_mode("date:hola"),
          "los modos de «Por fecha»: date:AAAA[-M][..AAAA[-M]]; el celular también puede pedirlos")
    check(pm_("date:2015-3..2016:videos") == ((2015, 3), (2016, 12)) and photos_mod.date_kind("date:2015:videos") == "videos"
          and photos_mod.date_kind("date:2015") == "mixed" and photos_mod.date_mode((2015, 3), kind="photos")
          == "filter:kind=photos&date=2015-3"
          and photos_mod.mode_name("date:2015:videos") == "2015 · solo videos" and photos_mod.valid_mode("date:2015:photos"),
          "con qué se ve de esas fechas (▼): los de antes (date:…:photos) se siguen entendiendo")
    check(photos_mod.date_mode((2015, 3)) == "filter:date=2015-3" and photos_mod.date_mode((2015, 1), (2015, 12))
          == "filter:date=2015" and photos_mod.date_mode((1990, 1), (2005, 6)) == "filter:date=1990..2005-6"
          and photos_mod.date_mode((2015, 3), (2015, 12)) == "filter:date=2015-3..2015",
          "y al revés: filter:date=… (lo más corto)")
    check([photos_mod.mode_name(m) for m in ("date:2015", "date:2015-12", "date:1990..2005", "date:2015-3..2015-6",
                                             "date:2015-3..2020-6", "mixed")]
          == ["2015", "diciembre de 2015", "1990 a 2005", "marzo a junio de 2015", "marzo de 2015 a junio de 2020",
              "fotos y videos"], "cómo se llaman")
    pfd = photos_mod.parse_filter
    check(pfd("filter:date=2020-11-8") and (pfd("filter:date=2020-11-8").d1, pfd("filter:date=2020-11-8").d2) == (8, 8)
          and pfd("filter:date=2020-11-8..2020-12-3").mode() == "filter:date=2020-11-8..2020-12-3"
          and pfd("filter:date=2020-11-8..2020-12").name() == "del 8 de noviembre al 31 de diciembre de 2020"
          and pfd("filter:date=2020-2-30") is None and pfd("filter:date=2020-11-20..2020-11-8") is None
          and pfd("filter:date=2020-11-8").replace(start=(2019, 1), end=(2019, 12)).mode() == "filter:date=2019",
          "con días: AAAA-M-D[..AAAA-M[-D]] (días que existen, y otras fechas sin los días de antes)")
    tail_m = "filter:date=2020-11-8..2020-11-20"
    got = [f for f in pd.date_files(pf_root, (2020, 11), (2020, 11), 8, 20)]
    order, arranged = pd.ordered(got, tail_m)
    check(names(arranged) == ["VID_20201108_154412.3gp", "VID-20201120-WA0001.mp4", "sin_fecha.png"],
          f"del 8 al 20: los de esos días y, al final, las de fecha aproximada (solo el mes o el año): {names(arranged)}")
    mixed_d = pd.mix(got, tail_m)
    check(names(mixed_d)[-1] == "sin_fecha.png" and len(mixed_d) == 3, f"al azar también, al final: {names(mixed_d)}")
    burst = ["20261213_142950(1).jpg", "20261213_142951.jpg", "20261213_142950.jpg", "20261213_142950(0).jpg",
             "IMG_20170221_164639_1.jpg", "IMG_20170221_164639.jpg"]
    check(sorted(burst, key=photos_mod._date_key) == ["IMG_20170221_164639.jpg", "IMG_20170221_164639_1.jpg",
                                                       "20261213_142950.jpg", "20261213_142950(0).jpg",
                                                       "20261213_142950(1).jpg", "20261213_142951.jpg"],
          "las del mismo segundo (una ráfaga): primero la sin número, después (0), (1)… o _1, _2…")
    allm = [f for f in pd.mode_files(pf_root, "mixed") if "/2020/" in f]
    check(names(pd.date_sort(allm)) == ["sin_fecha.png", "IMG_20201101_090000.jpg", "VID_20201108_154412.3gp",
                                        "VID-20201120-WA0001.mp4", "IMG_20201130_185306.jpg"],
          f"por fecha (la del nombre; sin fecha en el nombre, la de la carpeta 2020/11): {names(pd.date_sort(allm))}")
    check(names(pd.date_sort(allm, newest=True))[0] == "IMG_20201130_185306.jpg", "y de la más nueva a la más vieja")
    real_order = pd.order
    try:
        pd.order = None
        got = pd.arrange(list(allm), "mixed")
        check(pd.order_now == "folder" and not pd.random_order and got == allm,
              "sin elegir con 2: el de siempre (una carpeta sola: carpeta por carpeta)")
        got = pd.arrange(list(allm), "date:2020-11")
        check(pd.order_now == "oldest" and names(got)[1] == "IMG_20201101_090000.jpg",
              "«Por fecha», sin elegir: de la más vieja a la más nueva")
        pd.set_order("newest")
        check((tmp / "cache" / "fotos-orden").read_text().strip() == "newest" and pd._load_order() == "newest",
              "lo elegido con 2 queda guardado para las próximas veces")
        got = pd.arrange(list(allm), "mixed")
        check(pd.order_now == "newest" and names(got)[0] == "IMG_20201130_185306.jpg" and pd.next_order() == "folder",
              f"y se usa en todos los modos; 2 otra vez: carpeta por carpeta ({names(got)[:2]})")
        pd.set_order("random")
        pd.arrange(list(allm), "mixed")
        check(pd.random_order and pd.next_order() == "oldest", "al azar (después: de la más vieja)")
        pd.set_order("folder")
        pd.arrange(list(allm), "favorites")
        check(pd.order_now == "folder" and pd.next_order() == "random", "carpeta por carpeta → al azar (vuelve a empezar)")
    finally:
        pd.set_order(real_order or "")
    buckets = pd.date_buckets(pf_root)
    check(buckets is not None and sorted(buckets) == [(2018, 0), (2020, 11)] and len(buckets[(2020, 11)]) == 5,
          f"los años y meses de la lista guardada: {buckets and {k: len(v) for k, v in buckets.items()}}")
    check(names(sum(pd.date_ranges(pf_root).values(), [])) == ["abuela.jpg"]
          and list(pd.date_ranges(pf_root)) == [(1900, 1980)], "las de «1900-1980/» van aparte")
    df = pd.date_files
    check(len(df(pf_root, (2020, 11), (2020, 11))) == 5 and len(df(pf_root, (2020, 1), (2020, 12))) == 5
          and df(pf_root, (2019, 1), (2019, 12)) == [] and df(pf_root, (2020, 12), (2021, 3)) == [],
          "los de un mes, los de un año, y de otras fechas ninguno")
    check(names(df(pf_root, (1950, 1), (1950, 12))) == ["abuela.jpg"]
          and names(df(pf_root, (1970, 1), (2018, 12))) == ["abuela.jpg", "playa.jpg"]
          and names(df(pf_root, (2018, 3), (2018, 3))) == ["playa.jpg"]
          and len(df(pf_root, (2018, 1), (2020, 12))) == 6 and df(pf_root, (1981, 1), (2017, 12)) == [],
          "con las de fecha aproximada que podrían ser: 1900-1980 entra en 1950; la de 2018 (sin mes) en marzo de 2018")
    check(pd.date_count(pf_root, (2018, 1), (2020, 12)) == (4, 2, 1) and pd.date_years(pf_root) == (1900, 2020),
          f"cuántas (fotos, videos, aproximadas) y de qué años hay: {pd.date_count(pf_root, (2018, 1), (2020, 12))}")
    real_fotos_d = ctl.activities["fotos"]
    ctl.activities["fotos"] = pd
    try:
        root = pd.roots()[0]
        rows = ctl._picker_entries("fotos", root)[1]
        frow = next((r for r in rows if r["kind"] == "filter"), None)
        check(frow is not None and frow["name"] == "Buscar y filtrar" and frow["path"] == str(root)
              and not any(r["kind"] in ("dates", "search", "photomap", "people") for r in rows),
              f"en la carpeta configurada está «Buscar y filtrar» (en lugar de Por fecha, Buscar, Mapa y Personas): {frow}")
        rows = rows + [menu_mod._dates_item(pd, root)]   # (el selector de fechas, como se abre desde la pantalla de filtros)
        row = rows[-1]
        # El selector en la TV: desde Carpetas ▸ «Por fecha»
        ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_path = True, "folders", "fotos", root
        ctl._menu_items, ctl._menu_sel = rows, rows.index(row)
        ctl._dates = {}
        await ctl.a_menu("ok")
        ov = ctl.overlay
        dv = ov.dates_shown
        check(ctl._menu_mode == "dates" and dv["fields"][2]["value"] == "2020" and dv["fields"][1]["value"] == "todo el año"
              and dv["fields"][5]["value"] == "—" and dv["fields"][0]["off"] and dv["selected"] == 1
              and [f["cap"] for f in dv["fields"]] == ["día", "mes", "año"] * 2
              and dv["what"] == "2020" and dv["count"] == "3 fotos y 2 videos",
              f"OK en «Por fecha»: el selector, en el último año, sin «hasta»: {dv}")
        await ctl.a_menu("down")  # el mes: ▼ = el de antes (de «todo el año» a diciembre)
        check(ov.dates_shown["fields"][1]["value"] == "diciembre" and ov.dates_shown["count"] == "No hay fotos de esas fechas"
              and not ov.dates_shown["can_go"], f"▼ en el mes: diciembre, y no hay: {ov.dates_shown}")
        await ctl.a_menu("down")
        check(ov.dates_shown["what"] == "Noviembre de 2020" and ov.dates_shown["count"] == "3 fotos y 2 videos",
              f"noviembre: {ov.dates_shown}")
        for k in ("right", "pick:2", "pick:0", "pick:1"):
            await ctl.a_menu(k)
        check(ov.dates_shown["fields"][2]["value"] == "201_", f"el año, escribiéndolo con los números: {ov.dates_shown}")
        await ctl.a_menu("pick:8")
        check(ctl._dates["y1"] == 2018 and ov.dates_shown["what"] == "Noviembre de 2018"
              and ov.dates_shown["count"] == "1 foto · 1 con fecha aproximada", f"2018: {ov.dates_shown}")
        for k in ("right", "right", "right", "up", "up", "up"):  # hasta: el año (desde «—»: 2018, 2019, 2020)
            await ctl.a_menu(k)
        check(ov.dates_shown["what"] == "Noviembre de 2018 a diciembre de 2020" and ov.dates_shown["count"] ==
              "4 fotos y 2 videos · 1 con fecha aproximada", f"con «hasta»: {ov.dates_shown}")
        for _ in range(4):
            await ctl.a_menu("down")  # 2020 → 2019 → 2018 → sin «hasta» (no baja de «desde»)
        check(ctl._dates["y2"] is None and ov.dates_shown["fields"][5]["value"] == "—", "más atrás que «desde»: sin «hasta»")
        await ctl.a_menu("back")
        check(ctl._menu_mode == "folders", "Atrás: a Carpetas")
        ctl._menu_items, ctl._menu_sel = rows, rows.index(row)   # (la fila de fechas agregada arriba)
        await ctl.a_menu("ok")
        check(ctl._menu_mode == "dates" and ctl._dates["y1"] == 2018 and ctl._dates["m1"] == 11,
              "al volver a entrar, lo último elegido")
        for k in ("right", "right", "right", "right", "up", "up", "up"):
            await ctl.a_menu(k)
        switched: list = []

        async def fake_switch(item):
            switched.append(item)
            ctl._switching = False
        real_sw = ctl._menu_switch
        ctl._menu_switch = fake_switch  # type: ignore[method-assign]
        try:
            await ctl.a_menu("ok")
            await asyncio.sleep(0)
        finally:
            ctl._menu_switch = real_sw  # type: ignore[method-assign]
        check(switched and switched[0]["mode"] == "filter:date=2018-11..2020" and switched[0]["folder"] == str(root),
              f"OK: abre la presentación de esas fechas: {switched}")
        today_ = datetime.date.today()
        check(menu_mod._max_month(today_.year) == today_.month and menu_mod._max_month(today_.year - 1) == 12
              and menu_mod._max_day(today_.year, today_.month) == today_.day
              and menu_mod._max_day(2020, 2) == 29, "nada después de hoy: este año hasta este mes, y este mes hasta hoy")
        st_save = ctl._dates
        ctl._dates = {"y1": today_.year, "m1": 12, "d1": 31, "y2": None, "m2": 0, "d2": 0}
        ctl._dates_fix()
        check((ctl._dates["m1"], ctl._dates["d1"]) == (today_.month, min(31, today_.day))
              if today_.month == 12 else ctl._dates["m1"] == today_.month,
              f"una fecha después de hoy queda en hoy: {ctl._dates}")
        # «hasta» no ofrece lo anterior a «desde»: ▲ ▼ no bajan del mes ni del día de «desde» (0 = todo el año o mes)
        st_ = {"y1": 2020, "m1": 6, "d1": 15, "y2": 2020, "m2": 6, "d2": 0}
        check(menu_mod._m2_values(st_) == [0, 6, 7, 8, 9, 10, 11, 12]
              and menu_mod._d2_values(st_) == [0] + list(range(15, 31))
              and menu_mod._step(menu_mod._d2_values(st_), 0, 1) == 15
              and menu_mod._step(menu_mod._m2_values(st_), 6, -1) == 0
              and menu_mod._m2_values(dict(st_, y2=2021))[:3] == [0, 1, 2],
              "«hasta»: solo desde el mes y el día de «desde» (otro año: todos)")
        ctl._dates = st_save
        # El día: un casillero más, a la izquierda del mes («todo el mes» no filtra)
        ctl._menu_open, ctl._menu_mode = True, "folders"
        ctl._menu_items, ctl._menu_sel = rows, rows.index(row)
        ctl._dates = {}
        await ctl.a_menu("ok")
        await ctl.a_menu("left")   # del mes («todo el año») al día: sin mes, no hay día
        await ctl.a_menu("up")
        check(ov.dates_shown["fields"][0]["off"] and ctl._dates["d1"] == 0 and "primero elegí el mes" in ov.dates_shown["hint"],
              f"sin mes, el día no se puede elegir (y lo dice): {ov.dates_shown['hint']}")
        for k in ("right", "down", "down"):   # noviembre de 2020
            await ctl.a_menu(k)
        await ctl.a_menu("left")
        check(ov.dates_shown["fields"][0]["value"] == "todo el mes" and ov.dates_shown["fields"][0]["next"] == "1"
              and ov.dates_shown["fields"][0]["prev"] == "30", f"con mes: el día, «todo el mes» (▲ 1, ▼ 30): {ov.dates_shown['fields'][0]}")
        for k in ("pick:0", "pick:8"):
            await ctl.a_menu(k)
        check(ctl._dates["d1"] == 8 and ov.dates_shown["what"] == "8 de noviembre de 2020"
              and ov.dates_shown["count"] == "1 foto y 1 video · 1 con fecha aproximada, al final",
              f"el día con los números (dos cifras): ese día, y la de solo el mes entra al final: {ov.dates_shown}")
        await ctl.a_menu("pick:4")
        check(ctl._dates["d1"] == 4, "una cifra que no puede seguir (4 a 9): ya es el día")
        await ctl.a_menu("pick:9")   # 9 (ninguna) ... vuelve a 8 con ▲ ▼
        for k in ("down",):
            await ctl.a_menu(k)
        check(ctl._dates["d1"] == 8, f"▼ en el día: el de antes: {ctl._dates['d1']}")
        for k in ("right", "right", "right", "up"):   # hasta: el día (empieza en el mismo, y ▲ el siguiente)
            await ctl.a_menu(k)
        for _ in range(11):
            await ctl.a_menu("up")
        check((ctl._dates["y2"], ctl._dates["m2"], ctl._dates["d2"]) == (2020, 11, 20)
              and ov.dates_shown["what"] == "Del 8 al 20 de noviembre de 2020"
              and ov.dates_shown["count"] == "1 foto y 2 videos · 1 con fecha aproximada, al final",
              f"hasta el 20: {ov.dates_shown['what']} · {ov.dates_shown['count']}")
        switched.clear()
        ctl._menu_switch = fake_switch  # type: ignore[method-assign]
        try:
            await ctl.a_menu("right")
            await ctl.a_menu("right")
            await ctl.a_menu("right")
            await ctl.a_menu("ok")
            await asyncio.sleep(0)
        finally:
            ctl._menu_switch = real_sw  # type: ignore[method-assign]
        check(switched and switched[0]["mode"] == "filter:date=2020-11-8..2020-11-20",
              f"OK: esos días: {switched}")
        ctl._menu_open, ctl._menu_mode = False, "activities"
        await ov.hide()  # el «Abriendo…» (la presentación no se abrió de verdad)
        # 3 mientras se mira: el selector encima, con las fechas que se ven; Atrás sigue la presentación
        pauses: list = []

        async def fake_pause():
            pauses.append(1)
            pd.paused = not pd.paused  # type: ignore[misc]
        real_tp, real_mode_, real_paused = pd.toggle_pause, pd.mode, getattr(pd, "paused", False)
        pd.toggle_pause, pd.mode, pd.paused = fake_pause, "date:2020-11:videos", False  # type: ignore[method-assign,misc]
        try:
            await ctl.dates_open(root, fotos=pd)
            check(ctl._menu_mode == "dates" and pd.paused and ov.dates_shown["what"] == "Noviembre de 2020, solo videos"
                  and ov.dates_shown["count"] == "2 videos",
                  f"3 en la presentación: pausa y abre el selector en lo que se mira: {ov.dates_shown['what']}")
            await ctl.a_menu("back")
            check(not ctl._menu_open and not pd.paused and len(pauses) == 2, "Atrás: cierra y sigue la presentación")
        finally:
            pd.toggle_pause, pd.mode, pd.paused = real_tp, real_mode_, real_paused  # type: ignore[method-assign,misc]
        opened_d: list = []

        async def fake_open_mpv_d(files, start):
            opened_d.extend(files)
            return True
        real_om, real_which_d = pd._open_mpv, photos_mod.shutil.which
        pd._open_mpv = fake_open_mpv_d  # type: ignore[method-assign]
        photos_mod.shutil.which = lambda name: "/usr/bin/" + name
        try:
            pd.order = None
            ok = await pd.open(root, mode="date:2020-11")
            check(ok and pd.mode == "filter:date=2020-11" and names(opened_d)[:2] == ["sin_fecha.png", "IMG_20201101_090000.jpg"],
                  f"abrir un mes: sus fotos y videos, de la más vieja: {names(opened_d)}")
            opened_d.clear()
            ok = await pd.open(root, mode="date:2020-11:videos")
            check(ok and names(opened_d) == ["VID_20201108_154412.3gp", "VID-20201120-WA0001.mp4"],
                  f"solo los videos de ese mes: {names(opened_d)}")
            opened_d.clear()
            ok = await pd.open(root, mode="date:2020-11:photos")
            check(ok and len(opened_d) == 3 and not any(photos_mod.is_video(f) for f in opened_d),
                  f"solo las fotos de ese mes: {names(opened_d)}")
            # ▼ con fechas: cambia qué se ve, sin perder las fechas
            seen_modes: list = []
            real_close, real_open_, real_info = pd.close, pd.open, pd.photo_info

            async def fake_close():
                return None

            async def fake_open(folder=None, mode=None, start=None):
                seen_modes.append(mode)
                pd.mode = mode
                return True

            async def fake_info():
                return None
            pd.close, pd.open, pd.photo_info = fake_close, fake_open, fake_info  # type: ignore[method-assign]
            pd.current_folder, pd.mode = root, "date:2020-11"
            try:
                for _ in range(3):
                    await ctl._fotos_cycle(pd)
            finally:
                pd.close, pd.open, pd.photo_info = real_close, real_open_, real_info  # type: ignore[method-assign]
            check(seen_modes == ["filter:kind=videos&date=2020-11", "filter:kind=photos&date=2020-11", "filter:date=2020-11"],
                  f"▼ en «Por fecha»: solo videos → solo fotos → fotos y videos, siempre noviembre de 2020: {seen_modes}")
            ok = await pd.open(root, mode="date:2019")
            check(not ok and pd.fail_text == "No hay fotos de 2019", f"un año sin fotos lo dice: {pd.fail_text}")
            opened_d.clear()
            ok = await pd.open(root, mode="date:1970..2018")
            check(ok and names(opened_d) == ["abuela.jpg", "playa.jpg"], f"de un año a otro: {names(opened_d)}")
        finally:
            pd._open_mpv, photos_mod.shutil.which = real_om, real_which_d  # type: ignore[method-assign]
    finally:
        ctl.activities["fotos"] = real_fotos_d

    class FakeMpv:
        def __init__(self):
            self.sent, self.props = [], {"playlist-count": 5, "playlist-pos-1": 2, "path": mixed[1]}

        async def command(self, *a, timeout=3.0):
            self.sent.append(" ".join(map(str, a)))
            return True, None

        async def get(self, prop):
            return self.props.get(prop)

        async def set(self, prop, value):
            self.sent.append(f"{prop}={value}")
            self.props[prop] = value
            return True

        def stop_watch(self):
            pass
    fm = FakeMpv()
    pm.mpv, pm.mode = fm, "mixed"  # type: ignore[assignment]
    events = []

    async def on_video(now):
        events.append(now)
    pm.on_video = on_video
    await pm.next()
    await pm.zoom_in()
    await pm.rotate()
    check(fm.sent == ["playlist-next force", "pause=True", "video-zoom=0.32", "video-rotate=90"] and pm.paused,
          f"con mpv: siguiente, zoom (pausa la presentación) y girar van por su canal: {fm.sent}")
    fm.sent.clear()
    await pm.photo_changed(new_file=False)
    check("video-rotate=0" not in fm.sent and "video-zoom=0" in fm.sent and pm.rotation == 90,
          f"girar con zoom: la misma foto, entera y girada (el giro queda): {fm.sent}")
    pm._mpv_dirty, pm.zoom = True, 1
    fm.sent.clear()
    await pm.photo_changed()
    check("video-rotate=0" in fm.sent and not pm._mpv_dirty,
          f"pasar a otra foto: entera y derecha enseguida, sin esperar el aviso de mpv: {fm.sent}")
    pm._mpv_dirty, pm.zoom, pm.paused, pm._zoom_paused = True, 1, True, True  # con zoom (que pausó la presentación)
    fm.sent.clear()
    await pm._mpv_file(mixed[1])
    check({"video-zoom=0", "video-rotate=0", "pause=False"} <= set(fm.sent) and events == [True] and not pm.zoom,
          f"pasa a un video: entero, derecho, sigue la presentación y avisa que suena un video: {fm.sent} {events}")
    await pm._mpv_file(mixed[3])
    check(events == [True, False], f"y al volver a una foto, avisa que terminó: {events}")
    pm.paused, pm._zoom_paused, pm.zoom = False, False, 0
    fm.sent.clear()
    await pm.zoom_out()
    check(fm.sent == ["video-zoom=-0.32"] and pm.zoom == -1 and not pm.paused,
          f"Canal − (más chica que la pantalla): la presentación sigue, sin pausar: {fm.sent}")
    fm.sent.clear()
    await pm._mpv_file(mixed[4])
    check("video-zoom=0" in fm.sent and pm.zoom == 0 and not pm.paused,
          f"y la foto siguiente vuelve entera (ocupa la pantalla): {fm.sent}")
    pm._video_now = True
    fm.sent.clear()
    await pm.zoom_in()
    check(fm.sent == ["video-zoom=0.32"] and pm.zoom == 1 and not pm.paused,
          f"con mpv, un video: acercar no lo pausa (la presentación espera a que termine): {fm.sent}")
    pm._mpv_dirty = True
    await pm._mpv_file(mixed[4])
    check(pm.zoom == 0 and "video-zoom=0" in fm.sent and not pm.paused and events[-1] is False,
          f"y cuando termina, lo siguiente vuelve entero: {fm.sent}")
    info = await pm.photo_info()
    check(info == {"path": mixed[1], "index": 2, "total": 5}, f"qué foto es, preguntado a mpv: {info}")

    args = activities_mod.VideosActivity({}).default_args(usb, tmp / "v.lst")
    check(args[0] == "mpv" and "--fs" in args and "--load-scripts=no" in args and args[-1] == f"--playlist={tmp / 'v.lst'}"
          and any(a.endswith("tele_cec_osd.lua") for a in args) and any(a.endswith("thumbfast.lua") for a in args)
          and any(a.startswith("--input-ipc-server=") and a.endswith("videos-mpv.sock") for a in args),
          f"Videos con mpv: pantalla completa, sin la configuración personal, con la barra, miniaturas y canal: {args}")
    margs = activities_mod.MusicActivity({}).default_args(usb, tmp / "m.lst")
    check(not any(a.endswith("thumbfast.lua") for a in margs) and "--cover-art-auto=fuzzy" in margs
          and any("tele_cec_osd-audio=yes" in a for a in margs) and any(a.endswith("musica-mpv.sock") for a in margs),
          f"Música: la tapa del disco, la barra siempre a la vista, sin miniaturas y con su propio canal: {margs}")
    mdir = tmp / "musica" / "Disco"
    mdir.mkdir(parents=True)
    for n in ("10 - Diez.mp3", "2 - Dos.flac", "1 - Uno.ogg", "cover.jpg", "notas.txt"):
        (mdir / n).write_bytes(b"")
    check([Path(f).name for f in activities_mod.MusicActivity({}).files(tmp / "musica")]
          == ["1 - Uno.ogg", "2 - Dos.flac", "10 - Diez.mp3"], "Música: solo los temas, en orden natural (2 antes que 10)")

    print("Fotos: buscar por texto (4 o «Buscar»)")
    from tele_cec.apps import photosearch as ps_mod
    from tele_cec.apps import photosearch_worker as psw
    import numpy as np_
    idx = psw.Index(str(tmp))
    idx.matrix = np_.array([[1, 0], [0.9, 0.1], [0.95, 0.05], [0, 1]], dtype=np_.float32)
    idx.paths = ["/a/perro.jpg", "/a/video.mp4", "/a/video.mp4", "/a/gato.jpg"]
    top = idx.top(np_.array([1, 0], dtype=np_.float32), 3)
    check([t[0] for t in top] == ["/a/perro.jpg", "/a/video.mp4", "/a/gato.jpg"] and abs(top[1][1] - 0.95) < 1e-3,
          f"el índice: de la más parecida a la menos, un video con varios cuadros una vez (con el mejor): {top}")
    check(photos_mod.parse_search_mode("search:mixed:perro en  la playa") == ("mixed", "perro en la playa")
          and photos_mod.parse_search_mode("search:videos:a:b") == ("videos", "a:b")
          and photos_mod.parse_search_mode("search:mixed: ") is None and photos_mod.valid_mode("search:photos:nieve")
          and photos_mod.search_mode("nieve", "videos") == "filter:kind=videos&q=nieve"
          and photos_mod.mode_name("search:videos:nieve") == "«nieve» · solo videos"
          and photos_mod.with_kind("search:mixed:nieve", "photos") == "filter:kind=photos&q=nieve"
          and photos_mod.mode_kind("search:videos:x") == "videos" and photos_mod.mode_kind("mixed") is None,
          "el modo de una búsqueda: search:qué se ve:lo buscado")
    hist_ = ["nieve", "Pesca en el río", "perro en la playa", "la peña", "Perú"]
    check(ps_mod.matching("pe", hist_) == ["Pesca en el río", "perro en la playa", "Perú", "la peña"]
          and ps_mod.matching("PEÑ", hist_) == ["la peña"] and ps_mod.matching("", hist_, 2) == ["nieve", "Pesca en el río"],
          "las búsquedas anteriores, filtradas con lo escrito (primero las que empiezan así; sin tildes ni mayúsculas)")
    print("Fotos: la base de caras (personas)")
    import sqlite3 as sqlite3_f
    import numpy as np_f
    from tele_cec.apps import faces as faces_mod
    fdir = tmp / "caras"
    fdir.mkdir()
    fcon = sqlite3_f.connect(str(fdir / "caras.sqlite"))
    fcon.executescript("""
    CREATE TABLE archivos(id INTEGER PRIMARY KEY, tipo TEXT, rel TEXT, tam INT, mtime INT, error TEXT, UNIQUE(tipo, rel));
    CREATE TABLE personas(id INTEGER PRIMARY KEY, nombre TEXT UNIQUE);
    CREATE TABLE caras(id INTEGER PRIMARY KEY, archivo INT REFERENCES archivos(id) ON DELETE CASCADE,
      x1 REAL, y1 REAL, x2 REAL, y2 REAL, puntaje REAL, vector BLOB, recorte BLOB, persona INT REFERENCES personas(id));
    INSERT INTO personas VALUES (1, 'Persona A'), (2, 'Persona B'), (3, '(ignorar)');""")
    rng_f = np_f.random.default_rng(3)
    base_v = {1: rng_f.normal(size=128), 2: rng_f.normal(size=128), None: rng_f.normal(size=128), 3: rng_f.normal(size=128)}

    def fvec(who):
        v = base_v[who] + rng_f.normal(size=128) * 0.3
        return (v / np_f.linalg.norm(v)).astype(np_f.float32).tobytes()
    face_files = [("foto", "2018/playa.jpg", [(1, 10), (2, 100)]), ("foto", "2020/11/IMG_20201101_090000.jpg", [(1, 5)]),
                  ("video", "2020/11/VID-20201120-WA0001.mp4__1.jpg", [(2, 20)]),
                  ("video", "2020/11/VID-20201120-WA0001.mp4__2.jpg", [(1, 30)]),
                  ("foto", "1900-1980/abuela.jpg", [(None, 40), (3, 80)])]
    for i_f, (tipo_f, rel_f, cs_f) in enumerate(face_files, 1):
        fcon.execute("INSERT INTO archivos VALUES (?, ?, ?, 0, 1, NULL)", (i_f, tipo_f, rel_f))
        for who_f, x_f in cs_f:
            fcon.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) "
                         "VALUES (?, ?, 10, ?, 60, 0.9, ?, X'FFD8', ?)", (i_f, x_f, x_f + 50, fvec(who_f), who_f))
    fcon.execute("INSERT INTO archivos VALUES (6, 'foto', 'otra/carpeta.jpg', 1, 1, NULL)")  # (no está en la lista)
    for _ in range(12):  # más caras con nombre, para que el parecido tenga de dónde sacar
        for who_f in (1, 2):
            fcon.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) "
                         "VALUES (6, 0, 0, 1, 1, 0.9, ?, NULL, ?)", (fvec(who_f), who_f))
    fcon.commit()
    fcon.close()
    fdb = faces_mod.FaceDB(fdir, str(pf_root))
    playa_f = str(pf_root / "2018" / "playa.jpg")
    vid_f = str(pf_root / "2020" / "11" / "VID-20201120-WA0001.mp4")
    check([(p_["name"], p_["files"]) for p_ in fdb.people()] == [("Persona A", 4), ("Persona B", 3)],
          f"las personas, de la que está en más archivos (sin «(ignorar)»): {fdb.people()}")
    check(fdb.files_with([1, 2]) == {playa_f, vid_f, str(pf_root / "otra" / "carpeta.jpg")}
          and str(pf_root / "2020" / "11" / "IMG_20201101_090000.jpg") in fdb.files_with([1]),
          f"donde están juntas (los cuadros de un video cuentan como el video): {fdb.files_with([1, 2])}")
    check(fdb.people_in(playa_f) == ["Persona A", "Persona B"] and fdb.people_in(vid_f) == ["Persona B", "Persona A"]
          and fdb.people_in(str(pf_root / "1900-1980" / "abuela.jpg")) == [] and fdb.indexed(playa_f)
          and not fdb.indexed(str(pf_root / "2018" / "otra.jpg")),
          f"quiénes están en una foto o un video (de izquierda a derecha, por cuadro): {fdb.people_in(vid_f)}")
    fdb2 = faces_mod.FaceDB(fdir, str(pf_root))   # como al reiniciar el servicio
    fdb2._named_vectors = None  # type: ignore[assignment,method-assign]   # (si recalculara las caras, fallaría)
    check(fdb2.people() == fdb.people() and fdb2.portraits() == fdb.portraits(),
          "la lista de personas y sus caras quedan guardadas: al reiniciar no se vuelven a calcular")
    saved_f = (fdir / faces_mod.PEOPLE_CACHE_FILE).read_text(encoding="utf-8")
    (fdir / faces_mod.PEOPLE_CACHE_FILE).write_text(saved_f.replace('"stamp": [', '"stamp": [7, '), encoding="utf-8")
    fdb3 = faces_mod.FaceDB(fdir, str(pf_root))
    fdb3._disk_load()
    check(fdb3._people is None and fdb3._portrait_keys, "si la base cambió se recalcula (las caras de cada una sirven)")
    (fdir / faces_mod.PEOPLE_CACHE_FILE).write_text(saved_f, encoding="utf-8")
    unk = [f_ for f_ in fdb.faces_of(str(pf_root / "1900-1980" / "abuela.jpg")) if f_["person"] is None][0]
    sug = fdb.suggest(unk["id"])
    check(len(sug) == 2 and all(-1 <= x[2] <= 1 for x in sug), f"sugerir quién es: {sug}")
    abuela_f = str(pf_root / "1900-1980" / "abuela.jpg")

    def pp_save(sim_a):
        np_f.savez(fdir / "pp.tmp.npz", ids=np_f.array([unk["id"]]), arch=np_f.array([5]),
                   per=np_f.array([[1, 2]]), sim=np_f.array([[sim_a, 0.3]], np_f.float32))
        (fdir / "pp.tmp.npz").replace(fdir / "por_persona.npz")   # (como facegroups.py: se reemplaza entero)
    check([abuela_f in fdb.files_with([1], m_) for m_ in range(4)] == [False] * 4,
          "sin «por persona» calculado, solo cuentan las confirmadas")
    pp_save(0.58)
    check([abuela_f in fdb.files_with([1], m_) for m_ in range(4)] == [False, False, True, True]
          and abuela_f not in fdb.files_with([2], 3),
          "una cara sin nombre que se parece 0,58 a Persona A («?»): cuenta desde «también ?», y solo para la más parecida")
    pp_save(0.7)
    check([abuela_f in fdb.files_with([1], m_) for m_ in range(4)] == [False, True, True, True]
          and abuela_f in fdb.files_with([1]),
          "si se parece mucho (sin «?»), cuenta ya por defecto; con «solo ✓», no")
    fdb._c().execute("INSERT INTO noes VALUES (?, 1)", (unk["id"],))
    fdb._c().commit()
    check(abuela_f not in fdb.files_with([1], 3) and abuela_f not in fdb.files_with([2], 3),
          "si se dijo «no es Persona A», no cuenta (ni pasa a la siguiente, que se parece poco)")
    fdb._c().execute("DELETE FROM noes")
    fdb._c().commit()
    img_f = str(pf_root / "2020" / "11" / "IMG_20201101_090000.jpg")
    check(fdb.files_with([1], alone=True) == {img_f} and fdb.files_with([2], alone=True) == set()
          and fdb.files_with([1, 2], alone=True) == {playa_f, vid_f, str(pf_root / "otra" / "carpeta.jpg")}
          and abuela_f not in fdb.files_with([1], 3, alone=True),
          f"sin nadie más: ninguna otra cara (en un video, de ningún cuadro; ni «nadie conocido»): "
          f"{fdb.files_with([1], alone=True)}")
    fc_ = fdb._c()
    fc_.execute("INSERT INTO archivos VALUES (7, 'foto', '2019/dos.jpg', 0, 1, NULL)")
    fc_.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) "
                "VALUES (7, 0, 0, 1, 1, 0.9, ?, NULL, 1)", (fvec(1),))
    unk2 = fc_.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) "
                       "VALUES (7, 2, 0, 3, 1, 0.9, ?, NULL, NULL)", (fvec(None),)).lastrowid
    fc_.commit()
    dos_f = str(pf_root / "2019" / "dos.jpg")
    check(dos_f in fdb.files_with([1]) and dos_f not in fdb.files_with([1], alone=True),
          "sin nadie más: una cara desconocida la saca")
    np_f.savez(fdir / "pp.tmp.npz", ids=np_f.array([unk["id"], unk2]), arch=np_f.array([5, 7]),
               per=np_f.array([[1, 2], [1, 2]]), sim=np_f.array([[0.3, 0.2], [0.7, 0.3]], np_f.float32))
    (fdir / "pp.tmp.npz").replace(fdir / "por_persona.npz")
    check([dos_f in fdb.files_with([1], m_, alone=True) for m_ in range(4)] == [False, True, True, True]
          and dos_f not in fdb.files_with([2], 3, alone=True),
          "sin nadie más: una cara sin nombre que se le parece cuenta como ella (según cuáles caras cuentan)")
    check(fdb.files_with([1, 2], [2, 3]) == fdb.files_with([1, 2], 3) and dos_f in fdb.files_with([1], [1])
          and dos_f not in fdb.files_with([1], [0], alone=True) and fdb.files_with([1, 2], [0]) == fdb.files_with([1, 2]),
          "un nivel por persona (si no coinciden con las personas, el de siempre)")
    fdb.not_face([unk2])
    check(dos_f in fdb.files_with([1], 0, alone=True) and [p_["name"] for p_ in fdb.people()] == ["Persona A", "Persona B"]
          and fdb.people_in(dos_f) == ["Persona A"] and faces_mod.face_text(faces_mod.NOT_FACE) == "",
          "«No es una cara» no cuenta como otra cara (ni es una persona)")
    fdb.ignore([unk2])
    check(dos_f not in fdb.files_with([1], 3, alone=True), "«Nadie conocido» sí cuenta como otra cara")
    fdb.undo()
    check(dos_f in fdb.files_with([1], 0, alone=True), "deshacer vuelve a «No es una cara»")
    fc_.execute("DELETE FROM caras WHERE archivo = 7")
    fc_.execute("DELETE FROM archivos WHERE id = 7")
    fc_.commit()
    fdb._undo.clear()   # (lo de esta foto de prueba ya no se deshace)
    (fdir / "por_persona.npz").unlink()
    fm_ = photos_mod.Filter(people=(1,), who="Persona A", match=3)
    check(photos_mod.parse_filter(fm_.mode()) == fm_ and "match=3" in fm_.mode()
          and "match" not in fm_.replace(match=1).mode() and fm_.name() == "Persona A (también «?» y «??»)"
          and photos_mod.parse_filter("filter:people=1&match=9") is None,
          f"el filtro guarda cuáles caras cuentan (por defecto no se escribe): {fm_.mode()} · {fm_.name()}")
    fs_ = photos_mod.Filter(people=(1, 2), who="Persona A y Persona B", alone=True)
    check(photos_mod.parse_filter(fs_.mode()) == fs_ and "alone=1" in fs_.mode()
          and "alone" not in fs_.replace(alone=False).mode() and fs_.name() == "Persona A y Persona B (sin nadie más)"
          and fs_.replace(match=0).name() == "Persona A y Persona B (solo ✓, sin nadie más)"
          and photos_mod.parse_filter("filter:people=1&alone=2") is None
          and photos_mod.parse_filter("filter:q=x&alone=1") == photos_mod.Filter(q="x"),
          f"el filtro guarda «sin nadie más»: {fs_.mode()} · {fs_.name()}")
    fl_ = photos_mod.parse_filter("filter:people=1,2&levels=0,3")
    check(fl_ is not None and fl_.matches == (0, 3) and fl_.levels() == [0, 3]
          and photos_mod.parse_filter("filter:people=1,2&levels=3,3") == photos_mod.Filter(people=(1, 2), match=3)
          and photos_mod.parse_filter("filter:people=1,2&levels=0") is None
          and photos_mod.parse_filter("filter:people=1,2&levels=0,9") is None
          and fl_.replace(people=(4, 5)).levels() == [1, 1] and fl_.replace(people=(4, 5)).matches == ()
          and photos_mod.people_filter(photos_mod.Filter(), [(1, "Persona A", 0), (2, "Persona B", 0)]).name()
          == "Persona A y Persona B (solo ✓)",
          f"un nivel por persona en el filtro (levels=, solo si difieren): {fl_}")
    fa = fdb.faces_of(playa_f)[0]
    sug_a = fdb.suggest(fa["id"])
    check(sug_a[0][1] == "Persona A" and sug_a[0][2] > sug_a[1][2] + 0.3,
          f"una cara de Persona A: la más parecida es Persona A: {sug_a}")
    check(fdb.name([unk["id"]], "persona c") == 1 and fdb.people_in(str(pf_root / "1900-1980" / "abuela.jpg")) == ["persona c"]
          and fdb.name([unk["id"]], "Persona A") == 1 and fdb.undo() == 1 and fdb.undo() == 1
          and fdb.people_in(str(pf_root / "1900-1980" / "abuela.jpg")) == [] and fdb.undo() == 0,
          "ponerle nombre (una persona nueva o una que ya está, sin importar mayúsculas) y deshacer")
    check(fdb.name([unk["id"]], "PERSONA C") == 1 and fdb.faces_of(str(pf_root / "1900-1980" / "abuela.jpg"))[0]["name"] == "persona c"
          and fdb.unname([unk["id"]]) == 1, "el mismo nombre con otras mayúsculas es la misma persona")
    check([faces_mod.guess_text("Persona A", x_) for x_ in (0.7, 0.62, 0.55, 0.45, 0.3)]
          == ["Persona A", "Persona A", "Persona A ?", "Persona A ??", ""]
          and faces_mod.face_text("Persona B") == "Persona B ✓" and faces_mod.face_text("(ignorar)") == ""
          and faces_mod.face_text("", (1, "Persona A", 0.5)) == "Persona A ??" and faces_mod.face_text("") == "",
          "quién es una cara: «✓» con el nombre puesto; sin nombre, el más parecido con «?» o «??» según el parecido")
    check(fdb.people_seen(playa_f) == ["Persona A ✓", "Persona B ✓"], f"con nombre: {fdb.people_seen(playa_f)}")
    check(fdb.unname([fa["id"]]) == 1 and fdb.people_seen(playa_f, quick=False) == ["Persona A", "Persona B ✓"]
          and fdb.undo() == 1, "una cara sin nombre muy parecida a Persona A: «Persona A», sin el ✓")
    fcon = sqlite3_f.connect(str(fdir / "caras.sqlite"))
    fcon.execute("CREATE TABLE IF NOT EXISTS noes(cara INTEGER, persona INTEGER, PRIMARY KEY(cara, persona))")
    fcon.execute("INSERT INTO noes VALUES (?, 1)", (fa["id"],))
    fcon.commit()
    check(fdb.suggest(fa["id"])[0][1] == "Persona B", "si se dijo que no es Persona A, no se sugiere Persona A")
    fcon.execute("DELETE FROM noes")
    fcon.commit()
    fcon.close()
    by_f = {f_["id"]: f_ for f_ in fdb.faces_of(playa_f) + fdb.faces_of(vid_f)
            + fdb.faces_of(str(pf_root / "2020" / "11" / "IMG_20201101_090000.jpg"))}
    port_ = {p_["name"]: p_["face"] for p_ in fdb.people()}
    check(by_f.get(port_["Persona A"], {}).get("frame") == "" and by_f.get(port_["Persona B"], {}).get("frame") == "",
          f"la cara de cada persona: una de foto (no de video), grande y con recorte: {port_}")
    vid_a = [f_ for f_ in fdb.faces_of(vid_f) if f_["person"] == 1][0]["id"]
    vid_b = [f_ for f_ in fdb.faces_of(vid_f) if f_["person"] == 2][0]["id"]
    check(not fdb.set_portrait(1, vid_b) and fdb.set_portrait(1, vid_a)
          and {p_["name"]: p_["face"] for p_ in fdb.people()}["Persona A"] == vid_a
          and fdb.portraits()[2] == port_["Persona B"],
          "se puede elegir otra cara (solo una de esa persona)")
    pf_file = fdb.portrait_file(vid_a)
    check(pf_file.endswith(f"retratos/{vid_a}.jpg") and Path(pf_file).read_bytes() == b"\xff\xd8"
          and fdb.portrait_file(None) == "", f"el recorte en un archivo, para el panel de la TV: {pf_file}")
    pf_ = photos_mod.Filter(people=(1, 2), who="Persona A y Persona B")
    check(pf_.mode() == "filter:people=1%2C2&who=Persona+A+y+Persona+B" and photos_mod.parse_filter(pf_.mode()) == pf_
          and pf_.name() == "Persona A y Persona B" and not pf_.empty
          and photos_mod.parse_filter("filter:people=1,x") is None and photos_mod.parse_filter("filter:people=0") is None
          and photos_mod.parse_filter("filter:who=Nadie") is None,
          f"las personas en el filtro: {pf_.mode()}")
    real_faces = pd.faces
    pd.faces = fdb
    sdir = tmp / "buscador"
    for d in ("venv/bin", "traductor", "clip-texto"):
        (sdir / d).mkdir(parents=True, exist_ok=True)
    (sdir / "venv/bin/python").symlink_to(sys.executable)
    (sdir / "indice.npy").write_bytes(b"")
    sfiles = [str(pf_root / "2018" / "playa.jpg"), "/no/esta/en/la/lista.jpg",
              str(pf_root / "2020" / "11" / "VID-20201120-WA0001.mp4"), str(pf_root / "1900-1980" / "abuela.jpg")]
    (sdir / "rutas.txt").write_text("\n".join(sfiles) + "\n")
    fake_worker = tmp / "fake_worker.py"
    fake_worker.write_text(
        "import json, sys\n"
        "rutas = open(sys.argv[1] + '/rutas.txt').read().split()\n"
        "print(json.dumps({'ready': True, 'n': len(rutas)}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    r = json.loads(line)\n"
        "    if r['op'] == 'quit': break\n"
        "    if r['q'] == 'error': print(json.dumps({'error': 'mal'}), flush=True); continue\n"
        "    some = [p for p in rutas if 'only' not in r or p in r['only']]\n"
        "    print(json.dumps({'en': 'in english: ' + r['q'], 'ms': 1,\n"
        "                      'results': [[p, 1 - i / 10] for i, p in enumerate(some)][:r['n']]}), flush=True)\n")
    real_worker, real_hist, real_ps_log = ps_mod.WORKER, ps_mod.HISTORY_FILE, ps_mod.LOG_DIR
    ps_mod.WORKER, ps_mod.LOG_DIR = fake_worker, tmp / "cache"
    ps_mod.HISTORY_FILE = "busquedas-prueba"
    searcher = ps_mod.PhotoSearch(sdir)
    try:
        check(searcher.installed() and searcher.status() == "apagado", "el buscador está (y apagado hasta que se use)")
        r = await searcher.search("perro")
        check(r is not None and r[0] == "in english: perro" and [x[0] for x in r[1]][:2] == sfiles[:2]
              and searcher.status() == "listo" and searcher.size == 4, f"buscar: lo lanza, espera y responde: {r}")
        check(await searcher.search("perro") is r, "lo mismo otra vez: de la memoria")
        check(await searcher.search("error") is None and "mal" in searcher.error, "un error del buscador lo dice")
        real_searcher = pd.searcher
        pd.searcher = searcher
        opened_s: list = []

        async def fake_open_mpv_s(files, start):
            opened_s[:] = list(files)
            return True
        real_om_s, real_which_s = pd._open_mpv, photos_mod.shutil.which
        pd._open_mpv = fake_open_mpv_s  # type: ignore[method-assign]
        photos_mod.shutil.which = lambda name: "/usr/bin/" + name
        try:
            pd.order = None
            ok = await pd.open(pf_root, mode="search:mixed:playa")
            check(ok and opened_s == [sfiles[0], sfiles[2], sfiles[3]] and pd.order_now == "relevance",
                  f"abrir una búsqueda: las de la carpeta, de la más parecida a la menos: {names(opened_s)}")
            ok = await pd.open(pf_root, mode="search:videos:playa")
            check(ok and names(opened_s) == ["VID-20201120-WA0001.mp4"], f"solo los videos: {names(opened_s)}")
            pd.order = "oldest"
            ok = await pd.open(pf_root, mode="search:photos:playa")
            check(ok and names(opened_s) == ["abuela.jpg", "playa.jpg"], f"por fecha, si se eligió con 2: {names(opened_s)}")
            # Todo junto: texto + fechas + qué se ve, con el orden que se eligió
            both = photos_mod.search_mode("playa", "mixed", (2018, 1), (2020, 12))
            check(photos_mod.parse_filter(both) == photos_mod.Filter("mixed", (2018, 1), (2020, 12), "playa")
                  and photos_mod.mode_name(both) == "«playa» · 2018 a 2020"
                  and photos_mod.parse_filter(photos_mod.with_kind(both, "videos"))
                  == photos_mod.Filter("videos", (2018, 1), (2020, 12), "playa"),
                  f"texto y fechas en un mismo filtro; ▼ cambia solo qué se ve: {both}")
            pd.order = None
            ok = await pd.open(pf_root, mode=both)
            check(ok and names(opened_s) == ["playa.jpg", "VID-20201120-WA0001.mp4"] and pd.order_now == "relevance",
                  f"texto y fechas juntos: las parecidas que son de esas fechas (la de 1900-1980 no): {names(opened_s)}")
            check(pd._filter_label == "Filtro: «playa» · 2018 a 2020 · Orden: de la más parecida a la menos"
                  and pd._filter_label in pd.describe_photo({"path": sfiles[0]}),
                  f"arriba a la izquierda y con azul: qué se filtra (y el orden): {pd._filter_label!r}")
            # Los tres juntos: personas + texto + fechas (el texto ordena solo entre las que pasan lo demás)
            three = photos_mod.parse_filter(both).replace(people=(1,), who="Persona A")
            ok = await pd.open(pf_root, mode=three.mode())
            check(ok and names(opened_s) == ["playa.jpg", "VID-20201120-WA0001.mp4"] and pd.order_now == "relevance"
                  and three.name() == "«playa» · Persona A · 2018 a 2020",
                  f"personas, texto y fechas juntos: {names(opened_s)} · {three.name()}")
            ok = await pd.open(pf_root, mode=three.replace(people=(2,), who="Persona B", start=(2020, 1)).mode())
            check(ok and names(opened_s) == ["VID-20201120-WA0001.mp4"], f"…otra persona y otras fechas: {names(opened_s)}")
            ok = await pd.open(pf_root, mode=three.replace(people=(1, 2), who="Persona A y Persona B",
                                                           start=None, end=None).mode())
            check(ok and names(opened_s) == ["playa.jpg", "VID-20201120-WA0001.mp4"],
                  f"…dos personas juntas y texto, sin fechas: {names(opened_s)}")
            check("Personas: Persona A ✓ y Persona B ✓" in pd.describe_photo({"path": playa_f}),
                  "con azul: quiénes están en la foto")
            ok = await pd.open(pf_root, mode=photos_mod.with_kind(both, "photos"))
            check(ok and names(opened_s) == ["playa.jpg"], f"…solo fotos: {names(opened_s)}")
            ok = await pd.open(pf_root, mode=photos_mod.with_kind(both, "videos"))
            check(ok and names(opened_s) == ["VID-20201120-WA0001.mp4"], f"…solo videos: {names(opened_s)}")
            pd.order = "newest"
            ok = await pd.open(pf_root, mode=both)
            check(ok and names(opened_s) == ["VID-20201120-WA0001.mp4", "playa.jpg"] and pd.order_now == "newest",
                  f"…de la más nueva a la más vieja, si se eligió con 2: {names(opened_s)}")
            pd.order = "random"
            ok = await pd.open(pf_root, mode=both)
            check(ok and pd.order_now == "random" and pd.random_order
                  and sorted(names(opened_s)) == ["VID-20201120-WA0001.mp4", "playa.jpg"], "…al azar, si se eligió con 2")
            pd.order_now = "folder"
            check(pd.next_order() == "relevance" and pd.next_order("filter:date=2018") == "random",
                  "2 con una búsqueda: también «de la más parecida»; sin texto no")
            pd.order = "relevance"
            ok = await pd.open(pf_root, mode="filter:date=2018..2020")
            check(ok and pd.order_now == "oldest", "«por parecido» sin texto: el de siempre (de la más vieja)")
            ok = await pd.open(pf_root, mode="mixed")
            check(ok and pd._filter_label.startswith("Sin filtro: fotos y videos · Orden: "),
                  f"sin filtro, arriba igual: qué se ve y el orden: {pd._filter_label!r}")
            real_sf = pd._show_filter_file
            pd._show_filter_file = lambda: pf_root / "filtro-prueba"  # type: ignore[method-assign]
            sent_f = []
            real_cmd = pd.mpv.command
            async def fake_cmd(*a):
                sent_f.append(a)
                return True, None
            pd.mpv.command = fake_cmd  # type: ignore[method-assign]
            try:
                pd._filter_sent = None
                off = await pd.toggle_filter()
                on = await pd.toggle_filter()
                check(off is False and on is True and [a[-1] for a in sent_f] == ["", pd._filter_label]
                      and pd._load_show_filter(), f"8 lo oculta y lo vuelve a mostrar (y se recuerda): {sent_f}")
            finally:
                pd.mpv.command = real_cmd  # type: ignore[method-assign]
                pd._show_filter_file = real_sf  # type: ignore[method-assign]
                pd.show_filter = True
            # Por lugar (5): dónde se sacó cada una, leído de fondo
            print("Fotos: por lugar (5)")
            pl = photoplaces_mod.places()
            fake_gps = {sfiles[0]: (-41.13, -71.30), sfiles[2]: (-41.135, -71.305), sfiles[3]: (-37.3, -59.1)}
            real_gps_of = photoplaces_mod.gps_of
            photoplaces_mod.gps_of = lambda f: fake_gps.get(f)
            try:
                allf = pd.mode_files(pf_root, "mixed")
                check(pl.coverage(allf)[0] == 0, "al principio no se sabe ninguna")
                pl.update(allf)
                check(pl.coverage(allf) == (len(allf), len(allf)) and len(pl.known(allf)) == 3,
                      f"leídas de fondo: todas, 3 con GPS: {pl.coverage(allf)}")
                check(abs(photoplaces_mod.distance_km((-41.13, -71.30), (-41.135, -71.305)) - 0.69) < 0.05
                      and sorted(names(pl.near(allf, (-41.13, -71.30), 1))) == ["VID-20201120-WA0001.mp4", "playa.jpg"],
                      "las de a menos de 1 km")
                nm = placenames_mod.PlaceNames(tmp / "ciudades-prueba.tsv")
                nm.file.write_text("Barrio\t-41.131\t-71.301\tAR\t1500\nBariloche\t-41.14\t-71.31\tAR\t110000\n"
                                   "Lejos\t-37.3\t-59.1\tAR\t120000\n")
                check(nm.nearest(-41.13, -71.30)[:2] == ("Bariloche", "AR") and nm.nearest(-37.31, -59.11)[0] == "Lejos",
                      f"el nombre del lugar: la ciudad grande de al lado, no el barrio: {nm.nearest(-41.13, -71.30)}")
                # La lista de ciudades se vuelve a bajar cada tanto; si falla o viene rara, queda la vieja.
                import zipfile as zipfile_mod
                upd = placenames_mod.PlaceNames(tmp / "ciudades-upd" / "ciudades.tsv")
                upd.file.parent.mkdir()
                upd.file.write_text("A\t1\t1\tAR\t5\nB\t2\t2\tAR\t5\nC\t3\t3\tAR\t5\n")

                def geo_zip(n_rows: int) -> str:
                    zp = tmp / f"cities-{n_rows}.zip"
                    line = "\t".join(["1", "Nueva", "", "", "4.0", "4.0", "", "", "AR"] + [""] * 5 + ["9"])
                    with zipfile_mod.ZipFile(zp, "w") as z:
                        z.writestr("cities1000.txt", "\n".join([line] * n_rows) + "\n")
                    return zp.as_uri()
                upd.url = geo_zip(1)
                check(not upd.fetch() and "rara" in upd.error and upd._count_rows() == 3,
                      "una lista nueva con muchas menos ciudades: queda la vieja")
                upd.url = "http://127.0.0.1:9/no"
                check(not upd.fetch() and upd._count_rows() == 3, "sin internet: queda la vieja")
                upd.url = geo_zip(4)
                check(upd.fetch() and upd._count_rows() == 4, "una buena: la reemplaza")
                upd.ensure()
                check(upd._fetching is None, "recién bajada: no la baja de nuevo")
                old_t = time.time() - 200 * 86400
                os.utime(upd.file, (old_t, old_t))
                upd._tried_file().touch()
                upd.ensure()
                check(upd._fetching is None, "vieja, pero ya se intentó hoy: espera a mañana")
                os.utime(upd._tried_file(), (old_t, old_t))
                upd.ensure()
                check(upd._fetching is not None, "vieja y sin intentos recientes: la vuelve a bajar de fondo")
                upd._fetching.join(10)
                here = photos_mod.Filter(near=(-41.13, -71.3, 1.0), where="Bariloche")
                check(photos_mod.parse_filter(here.mode()) == here and here.name() == "cerca de Bariloche"
                      and photos_mod.parse_filter("filter:near=99,0,1") is None, f"el lugar en el filtro: {here.mode()}")
                lejos = photos_mod.Filter(near=(-28.0, -48.6, 1105.8), where="Garopaba")  # el mapa alejado (zoom 5)
                check(photos_mod.parse_filter(lejos.mode()) == lejos,
                      "una zona grande del mapa alejado (más de 500 km) también filtra, no muestra todo")
                pd.order = None
                ok = await pd.open(pf_root, mode=here.mode())
                check(ok and sorted(names(opened_s)) == ["VID-20201120-WA0001.mp4", "playa.jpg"]
                      and pd._filter_label.startswith("Filtro: cerca de Bariloche · Orden: "), f"abrir por lugar: {names(opened_s)}")
                ok = await pd.open(pf_root, mode=here.replace(kind="photos", start=(2018, 1), end=(2018, 12)).mode())
                check(ok and names(opened_s) == ["playa.jpg"], f"lugar + fechas + solo fotos: {names(opened_s)}")
                ok = await pd.open(pf_root, mode=here.replace(q="playa").mode())
                check(ok and names(opened_s) == ["playa.jpg", "VID-20201120-WA0001.mp4"],
                      f"lugar + texto: las parecidas de ese lugar: {names(opened_s)}")
                # El 5 mientras se mira
                seen5: list = []
                real5 = (pd.close, pd.open, pd.photo_info, pd.running)

                async def close5():
                    return None

                async def open5(folder=None, mode=None, start=None):
                    seen5.append((mode, start))
                    pd.mode = mode
                    return True

                async def info5():
                    return {"path": sfiles[0], "index": 1, "total": 3}
                pd.close, pd.open, pd.photo_info = close5, open5, info5  # type: ignore[method-assign]
                pd.running = lambda: True  # type: ignore[method-assign]
                pd.current_folder, pd.mode = pf_root, "filter:kind=photos&date=2018..2020"
                real_fotos5 = ctl.activities["fotos"]
                ctl.activities["fotos"] = pd
                try:
                    await ctl.a_fotos("place")
                    await ctl.a_fotos("place")
                    fake_gps.clear()
                    pl._load().pop(sfiles[0], None)
                    n_log = len(log)
                    await ctl.a_fotos("place")
                    out5 = log[n_log:]
                finally:
                    pd.close, pd.open, pd.photo_info, pd.running = real5  # type: ignore[method-assign]
                    ctl.activities["fotos"] = real_fotos5
                check([m for m, _s in seen5] == ["filter:kind=photos&date=2018..2020&near=-41.13000%2C-71.30000%2C1",
                                                 "filter:kind=photos&date=2018..2020"]
                      and all(st_ == sfiles[0] for _m, st_ in seen5),
                      f"5: este lugar sin perder lo demás, desde la misma foto; otra vez 5: sin el lugar: {seen5}")
                check(any("no tiene GPS" in x for x in out5), f"una foto sin GPS lo dice: {out5}")
                # El mapa de las fotos (6 o Carpetas ▸ «Mapa»)
                print("Fotos: el mapa de las fotos (6)")
                from tele_cec.apps import photomap as photomap_mod
                import os as os_
                import urllib.request as ureq
                tcache = tmp / "mosaicos"
                old_tile = tcache / "5" / "1" / "2.png"
                old_tile.parent.mkdir(parents=True)
                old_tile.write_bytes(b"\x89PNG viejo")
                os_.utime(old_tile, (1, 1))  # muy viejo: se vuelve a pedir

                class FakeResp:
                    def __init__(self, data):
                        self.data = data

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def read(self):
                        return self.data
                real_urlopen = ureq.urlopen
                try:
                    ureq.urlopen = lambda *a, **k: FakeResp(b"<html>error</html>")  # type: ignore[assignment]
                    got_t = photomap_mod.MapMaker(cache_dir=tcache)._fetch(5, 1, 2)
                    check(got_t == b"\x89PNG viejo" and old_tile.read_bytes() == b"\x89PNG viejo",
                          "mapa: si llega algo que no es una imagen, se usa el mosaico viejo (y no se pisa)")

                    def boom(*a, **k):
                        raise OSError("sin internet")
                    ureq.urlopen = boom  # type: ignore[assignment]
                    check(photomap_mod.MapMaker(cache_dir=tcache)._fetch(5, 1, 2) == b"\x89PNG viejo"
                          and old_tile.exists(), "sin internet: el viejo (nunca se borra)")
                    ureq.urlopen = lambda *a, **k: FakeResp(b"\x89PNG nuevo")  # type: ignore[assignment]
                    check(photomap_mod.MapMaker(cache_dir=tcache)._fetch(5, 1, 2) == b"\x89PNG nuevo"
                          and old_tile.read_bytes() == b"\x89PNG nuevo" and not old_tile.with_suffix(".tmp").exists(),
                          "con uno nuevo bueno: lo reemplaza")
                    # Los mosaicos sueltos del celular: el guardado (sin pedirlo) o pedido (y guardado); inválidos, no.
                    fresh_t = tcache / "6" / "3" / "4.png"
                    fresh_t.parent.mkdir(parents=True)
                    fresh_t.write_bytes(b"\x89PNG guardado")
                    photomap_mod.MapMaker.__init__.__defaults__ = (tcache, photomap_mod.TILES)
                    asked_t: list = []

                    def net(req, *a, **k):
                        asked_t.append(req.full_url)
                        return FakeResp(b"\x89PNG de internet")
                    ureq.urlopen = net  # type: ignore[assignment]
                    t1 = await photomap_mod.tile(6, 3, 4)
                    t2 = await photomap_mod.tile(7, 5, 9)
                    t3 = await photomap_mod.tile(7, 5, 9)
                    bad = [await photomap_mod.tile(*zxy) for zxy in ((2, 0, 0), (19, 0, 0), (5, 32, 0), (5, 0, -1))]
                    check(t1 == b"\x89PNG guardado" and t2 == t3 == b"\x89PNG de internet"
                          and asked_t == ["https://tile.openstreetmap.org/7/5/9.png"] and bad == [None] * 4,
                          f"celular: un mosaico suelto, el guardado o pedido una vez (y fuera del mundo, nada): {asked_t}")
                finally:
                    ureq.urlopen = real_urlopen
                    photomap_mod.MapMaker.__init__.__defaults__ = (None, photomap_mod.TILES)
                from tele_cec.apps import mapview as mapview_mod
                fake_gps.update({sfiles[0]: (-41.13, -71.30), sfiles[2]: (-41.135, -71.305), sfiles[3]: (-37.3, -59.1)})
                for f_ in sfiles:
                    pl._load()[f_] = list(fake_gps[f_]) if f_ in fake_gps else 0
                placenames_mod._names = nm  # Bariloche y Lejos (ver arriba)
                mst = await mapview_mod.load(pd, pf_root)
                check(sorted(mst.points) == sorted([(-41.13, -71.30), (-41.135, -71.305), (-37.3, -59.1)])
                      and [p_[0] for p_ in mst.places] == ["Bariloche", "Lejos"] and mst.places[0][3] == 2
                      and mst.zoom < mapview_mod.START_ZOOM and -41.2 < mst.lat < -37.2 and -71.4 < mst.lon < -59,
                      f"arranca con un zoom en el que entran todos los lugares: {mst.places} {mst.zoom} {mst.lat} {mst.lon}")
                mst.lat, mst.lon, mst.zoom = mst.places[0][1], mst.places[0][2], 12
                check([p_[0] for p_ in mst.places] == ["Bariloche"],
                      f"la lista: solo los lugares de lo que se ve en el mapa: {mst.places}")
                nd = mapview_mod.near_dots(mst)
                check(len(nd) == 1 and nd[0][2] == 2 and abs(nd[0][0] + 41.1325) < 0.01,
                      f"celular: los círculos de las fotos de la zona (los de lejos no): {nd}")
                check(mapview_mod.inside(mst) == 2 and mapview_mod.where(mst) == "Bariloche"
                      and 3 < mapview_mod.radius_km(mst) < 10, f"en el círculo: {mapview_mod.inside(mst)}, "
                      f"{mapview_mod.radius_km(mst):.1f} km")
                vf = mapview_mod.view_filter(mst)
                check(vf.where == "Bariloche" and vf.near and abs(vf.near[0] + 41.13) < 0.01, f"OK: el filtro de la zona: {vf}")
                lat0 = mst.lat
                mapview_mod.pan(mst, 0, -0.25)
                check(mst.lat > lat0 and mapview_mod.zoom(mst, 1) and mst.zoom == 13 and not mapview_mod.zoom(mst, 99)
                      or mst.zoom == 18, "flechas mueven y Canal ± acerca y aleja (con tope)")
                mapview_mod.fit(mst)
                check(mapview_mod.go(mst, 1) and mapview_mod.where(mst) == "Lejos" and not mapview_mod.go(mst, 5),
                      "un número va a un lugar de la lista")
                # En la TV, sobre la presentación
                rendered: list = []

                def fake_render(st_, out_dir, tiles=""):
                    rendered.append((st_.lat, st_.lon, st_.zoom))
                    out_ = out_dir / "mapa-prueba.png"
                    out_.write_bytes(b"png")
                    return out_, 0
                real_render = mapview_mod.render
                mapview_mod.render = fake_render
                real6 = (pd.photo_info, pd.running, pd.toggle_pause)
                pauses6: list = []

                async def tp6():
                    pauses6.append(1)
                    pd.paused = not pd.paused  # type: ignore[misc]

                async def info6():
                    return {"path": sfiles[0], "index": 1, "total": 3}
                pd.photo_info, pd.running, pd.toggle_pause = info6, (lambda: True), tp6  # type: ignore[method-assign]
                pd.current_folder, pd.mode, pd.paused = pf_root, "filter:kind=photos&date=2018..2020", False  # type: ignore[misc]
                real_fotos6 = ctl.activities["fotos"]
                ctl.activities["fotos"] = pd
                reopened6: list = []

                async def fake_switch6(item):
                    reopened6.append(item["mode"])
                    ctl._switching = False
                real_sw6 = ctl._menu_switch
                ctl._menu_switch = fake_switch6  # type: ignore[method-assign]
                ov = ctl.overlay
                try:
                    n_log = len(log)
                    await ctl.a_fotos("photomap")
                    imgs = [x for x in log[n_log:] if x.startswith("ov:image")]
                    check(ctl._menu_mode == "photomap" and pd.paused and rendered[-1][2] == mapview_mod.PHOTO_ZOOM
                          and abs(rendered[-1][0] + 41.13) < 1e-6 and imgs,
                          f"6 en la presentación: el mapa, donde se sacó la foto que se ve: {rendered[-1:]} {imgs}")
                    await ctl.a_menu("zoom_out")
                    await ctl.a_menu("right")
                    await ctl.a_menu("pick:1")
                    check(rendered[-1][2] == mapview_mod.START_ZOOM and len(rendered) == 4,
                          f"Canal −, ▶ y 1 (ir a Bariloche): {rendered}")
                    await ctl.a_menu("ok")
                    await asyncio.sleep(0)
                    check(reopened6 and photos_mod.parse_filter(reopened6[0]).where == "Bariloche"
                          and photos_mod.parse_filter(reopened6[0]).kind == "photos"
                          and photos_mod.parse_filter(reopened6[0]).dated,
                          f"OK: las de la zona, sin perder lo demás (solo fotos, fechas): {reopened6}")
                    await ov.hide()
                    ctl._menu_open, ctl._menu_mode = False, "activities"
                    pd.paused = False  # type: ignore[misc]
                    await ctl.a_fotos("photomap")
                    await ctl.a_menu("back")
                    check(not ctl._menu_open and not pd.paused, "Atrás: sigue la presentación")
                    pd.mode, pd.paused = "filter:q=nada&date=1990", False  # type: ignore[misc]
                    real_ff = pd.filter_files

                    async def no_files(folder, flt):
                        return []
                    pd.filter_files = no_files  # type: ignore[method-assign]
                    try:
                        await ctl.a_fotos("photomap")
                    finally:
                        pd.filter_files = real_ff  # type: ignore[method-assign]
                    check(ctl._menu_mode == "photomap" and ctl._pmap and len(ctl._pmap.points) == 3
                          and "se muestran todas" in (ov.status_text or ""),
                          f"si lo que se mira no tiene ubicaciones: el mapa de todas, avisando: {ov.status_text!r}")
                    await ctl.a_menu("back")
                    check(ctl.cfg.action_for("fotos", parse_key("NUMBER6"))[0] == "fotos:photomap"
                          and ctl.cfg.action_for("menu", parse_key("CHANNEL_UP"))[0] == "menu:zoom_in",
                          "el 6 abre el mapa; en el menú, Canal ± acercan y alejan")
                    rows6 = ctl._picker_entries("fotos", pd.roots()[0])[1]
                    check(not any(r_["kind"] == "photomap" for r_ in rows6), "en Carpetas ya no está «Mapa» (va en filtros)")
                finally:
                    mapview_mod.render = real_render
                    pd.photo_info, pd.running, pd.toggle_pause = real6  # type: ignore[method-assign]
                    ctl.activities["fotos"] = real_fotos6
                    ctl._menu_switch = real_sw6  # type: ignore[method-assign]
                    ctl._menu_open, ctl._menu_mode = False, "activities"
            finally:
                photoplaces_mod.gps_of = real_gps_of
            searcher.installed = lambda: False  # type: ignore[method-assign]
            searcher._cache.clear()
            await searcher.stop()
            ok = await pd.open(pf_root, mode="search:mixed:otra")
            check(not ok and "Falta el buscador" in pd.fail_text, f"sin el buscador lo dice: {pd.fail_text}")
            del searcher.installed
        finally:
            pd._open_mpv, photos_mod.shutil.which = real_om_s, real_which_s  # type: ignore[method-assign]
            pd.order = None
        # En la TV: Carpetas ▸ «Buscar», escribir con los números y OK
        real_fotos_s = ctl.activities["fotos"]
        ctl.activities["fotos"] = pd
        try:
            root = pd.roots()[0]
            rows = ctl._picker_entries("fotos", root)[1] + [menu_mod._search_item(pd, root)]
            row = rows[-1]
            check(row is not None and row["name"] == "Buscar", f"la pantalla de buscar: {rows[-3:]}")
            ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_path = True, "folders", "fotos", root
            ctl._menu_items, ctl._menu_sel, ctl._picker_all = rows, rows.index(row), rows
            await ctl.a_menu("ok")
            ov = ctl.overlay
            check(ctl._menu_mode == "search" and ov.items[0]["name"] == "Escribí con los números o el teclado" and ov.typing
                  and not ov.items[0]["enabled"], f"la pantalla de buscar: {ov.title} {ov.items[:1]}")
            for ch in "Perr\bx\b\b\b\b":  # con el teclado de la Pi: letras y borrar
                await ctl.menu_char(ch)
            check(ctl._search["text"] == "", f"el teclado escribe y borra: {ctl._search['text']!r}")
            await ctl.menu_char("a")
            check(ov.title.endswith(": a▏"), f"…y se ve: {ov.title}")
            await ctl.menu_char("\b")
            for k in ("3", "6", "6", "6", "6", "4"):  # d · o (6 cuatro veces: m n ñ o) · g
                await ctl.a_menu("pick:" + k)
            check(ctl._search["text"] == "dog" and ov.title.endswith("dog▏") and ov.items[0]["name"] == "▶ Buscar «dog»",
                  f"escribir con los números, como en un celular: {ctl._search['text']!r} {ov.title}")
            await ctl.a_menu("delete")
            check(ctl._search["text"] == "", "azul borra todo")
            for k in ("3", "6"):
                await ctl.a_menu("pick:" + k)
            await ctl.a_menu("left")
            check(ctl._search["text"] == "d", "◀ borra una letra")
            for k in ("6", "6", "6", "6", "4"):
                await ctl.a_menu("pick:" + k)
            switched_s: list = []

            async def fake_switch_s(item):
                switched_s.append(item)
                ctl._switching = False
            real_sw_s = ctl._menu_switch
            ctl._menu_switch = fake_switch_s  # type: ignore[method-assign]
            try:
                await ctl.a_menu("ok")
                await asyncio.sleep(0)
            finally:
                ctl._menu_switch = real_sw_s  # type: ignore[method-assign]
            check(switched_s and switched_s[0]["mode"] == "filter:q=dog" and switched_s[0]["folder"] == str(root)
                  and ps_mod.history()[0] == "dog", f"OK: abre la búsqueda (y queda en las últimas): {switched_s}")
            await ov.hide()
            ctl._menu_open, ctl._menu_mode = False, "activities"
            # 4 mientras se mira: encima de la presentación, en lo que se mira; Atrás sigue
            pauses_s: list = []

            async def fake_pause_s():
                pauses_s.append(1)
                pd.paused = not pd.paused  # type: ignore[misc]
            real_tp_s = pd.toggle_pause
            pd.toggle_pause, pd.mode, pd.paused = fake_pause_s, "videos", False  # type: ignore[method-assign,misc]
            try:
                await ctl.search_open(root, fotos=pd)
                check(ctl._menu_mode == "search" and pd.paused and "solo videos" in ov.title
                      and ov.items[2]["name"] == "«dog»", f"4 en la presentación: {ov.title} {ov.items[2:3]}")
                await ctl.a_menu("down")
                await ctl.a_menu("down")
                check("Azul dos veces" in ov.hint, f"sobre una búsqueda anterior, la ayuda dice que el azul la borra: {ov.hint}")
                await ctl.a_menu("delete")
                check("Azul otra vez: sacar «dog»" in ov.hint and "dog" in ps_mod.history(), f"el primer azul pregunta: {ov.hint}")
                await ctl.a_menu("delete")
                check("dog" not in ps_mod.history() and "Se sacó «dog»" in ov.hint
                      and not any(it.get("query") == "dog" for it in ov.items),
                      f"el segundo la borra: {ps_mod.history()} {ov.hint}")
                ps_mod.remember("dog")
                await ctl.a_menu("avisos")
                await ctl.a_menu("back")
                check(ctl._menu_mode == "search" and ov.typing and pd.paused, "Amarillo y Atrás: sigue en Buscar")
                await ctl.a_menu("back")
                check(not ctl._menu_open and not pd.paused and len(pauses_s) == 2, "Atrás: sigue la presentación")
                await ctl.search_open(root, fotos=pd)
                await ctl.a_menu("config")
                await ctl.menu_close()
                check(not ctl._menu_open and not pd.paused, "si se cierra desde la Configuración, también sigue")
                # 3 sobre una búsqueda: las fechas cambian, el texto y qué se ve quedan; azul saca las fechas
                pd.mode, pd.paused = "filter:kind=videos&date=2018..2020&q=playa", False  # type: ignore[misc]
                reopened: list = []

                async def fake_switch_r(item):
                    reopened.append(item["mode"])
                    ctl._switching = False
                real_sw_r = ctl._menu_switch
                ctl._menu_switch = fake_switch_r  # type: ignore[method-assign]
                try:
                    await ctl.dates_open(root, fotos=pd)
                    check("con «playa»" in ov.dates_shown["title"] and "Azul sacar las fechas" in ov.dates_shown["hint"]
                          and ov.dates_shown["what"] == "2018 a 2020, solo videos",
                          f"3 sobre una búsqueda: dice que sigue buscando «playa»: {ov.dates_shown}")
                    await ctl.a_menu("ok")
                    await asyncio.sleep(0)
                    await ctl.dates_open(root, fotos=pd)
                    await ctl.a_menu("delete")
                    await asyncio.sleep(0)
                    pd.mode, pd.paused = "filter:date=2018..2020", False  # type: ignore[misc]
                    await ctl.search_open(root, fotos=pd)
                    check("(2018 a 2020)" in ov.title and not any(it.get("clear") for it in ov.items),
                          f"4 sobre fechas: busca entre esas fechas: {ov.title}")
                    for k in ("2", "4", "4", "4"):  # a · i
                        await ctl.a_menu("pick:" + k)
                    await ctl.a_menu("ok")
                    await asyncio.sleep(0)
                    pd.mode, pd.paused = "filter:date=2018..2020&q=playa", False  # type: ignore[misc]
                    await ctl.search_open(root, fotos=pd)
                    clear = next((i for i, it in enumerate(ov.items) if it.get("clear")), None)
                    check(clear == 2 and ov.items[2]["name"] == "✕ Sin buscar «playa»"
                          and ov.items[2]["sub"] == "Volver a 2018 a 2020", f"…y sacar la búsqueda: {ov.items[2:3]}")
                    # Cuántas fotos: OK en esa fila la cambia (y queda para las próximas)
                    check(ov.items[1]["name"] == f"Cuántas fotos: {pd.search_results()}" and pd.search_results() == 80,
                          f"la fila de cuántas fotos: {ov.items[1]}")
                    await ctl.a_menu("down")
                    await ctl.a_menu("ok")
                    check(pd.search_results() == 150 and ov.items[1]["name"] == "Cuántas fotos: 150"
                          and ctl._menu_mode == "search", f"OK la cambia a la siguiente: {ov.items[1]}")
                    for _ in range(3):
                        await ctl.a_menu("ok")
                    check(pd.search_results() == 40, "…y da la vuelta (40 → 80 → 150 → 300 → 600 → 40)")
                    await ctl.a_menu("ok")
                    await ctl.a_menu("down")
                    await ctl.a_menu("ok")
                    await asyncio.sleep(0)
                finally:
                    ctl._menu_switch = real_sw_r  # type: ignore[method-assign]
                    await ov.hide()
                    ctl._menu_open, ctl._menu_mode = False, "activities"
                check(reopened == ["filter:kind=videos&date=2018..2020&q=playa", "filter:kind=videos&q=playa",
                                   "filter:date=2018..2020&q=ai", "filter:date=2018..2020"],
                      f"cada uno cambia lo suyo y deja lo demás: {reopened}")
            finally:
                pd.toggle_pause, pd.mode = real_tp_s, "photos"  # type: ignore[method-assign]
            check(ctl.cfg.action_for("fotos", parse_key("NUMBER4"))[0] == "fotos:search"
                  and ctl.cfg.action_for("fotos", parse_key("NUMBER5"))[0] == "fotos:place", "el 4 busca, el 5 este lugar")
        finally:
            ctl.activities["fotos"] = real_fotos_s
            pd.searcher = real_searcher
    finally:
        await searcher.stop()
        ps_mod.WORKER, ps_mod.HISTORY_FILE, ps_mod.LOG_DIR = real_worker, real_hist, real_ps_log

    print("Fotos: los viajes (7)")
    from tele_cec.apps import trips as trips_mod
    casa, bari, mdq = (-37.32, -59.13), (-41.13, -71.30), (-38.0, -57.55)
    data = [("20230101", casa)] * 40 + [("20230105", bari)] * 5 + [("20230106", bari)] * 4 \
        + [("20230108", bari)] * 3 + [("20230108", (-41.96, -71.53))] * 2 + [("20230120", mdq)] * 2 \
        + [("20230301", mdq)] * 6 + [("20230302", casa)] * 9
    namer = lambda lat, lon: "Bariloche" if lat < -41.5 + 0.4 and lat > -41.5 else ("El Bolsón" if lat < -41.5 else  # noqa: E731
                                                                               "Mar del Plata" if lon > -58 else "Tandil")
    found_t = trips_mod.find(data, namer)
    check([(t.name, t.first, t.last, t.days) for t in found_t]
          == [("Mar del Plata", "20230301", "20230301", 1), ("Bariloche", "20230105", "20230108", 3)]
          and found_t[1].title() == "Bariloche, enero de 2023",
          f"viajes: días lejos de casa seguidos (uno sin fotos en el medio se perdona; 2 fotos no alcanzan): "
          f"{[(t.name, t.first, t.last, t.days) for t in found_t]}")
    data2 = data + [("20230107", (-41.96, -71.53))] * 6
    check(trips_mod.find(data2, namer)[1].name == "Bariloche y El Bolsón", "dos lugares con bastantes fotos: los dos")
    tf = photos_mod.Filter(days=("20201101", "20201120"), trip="Viaje de prueba")
    check(photos_mod.parse_filter(tf.mode()) == tf and tf.name() == "Viaje de prueba"
          and photos_mod.Filter(days=("20201101", "20201101")).name() == "1 de noviembre de 2020"
          and photos_mod.parse_filter("filter:days=20201120..20201101") is None and not tf.empty,
          f"el viaje en el filtro: {tf.mode()}")
    real_om_t, real_which_t = pd._open_mpv, photos_mod.shutil.which
    opened_t: list = []

    async def fake_open_mpv_t(files, start):
        opened_t[:] = list(files)
        return True
    pd._open_mpv = fake_open_mpv_t  # type: ignore[method-assign]
    photos_mod.shutil.which = lambda name: "/usr/bin/" + name
    try:
        pd.order = None
        ok = await pd.open(pf_root, mode=tf.mode())
        check(ok and names(opened_t) == ["IMG_20201101_090000.jpg", "VID_20201108_154412.3gp", "VID-20201120-WA0001.mp4"],
              f"abrir un viaje: todas las de esos días (con GPS o sin), de la más vieja: {names(opened_t)}")
        ok = await pd.open(pf_root, mode=tf.replace(kind="videos").mode())
        check(ok and len(opened_t) == 2, "…y ▼ solo los videos de esos días")
    finally:
        pd._open_mpv, photos_mod.shutil.which = real_om_t, real_which_t  # type: ignore[method-assign]
    # En la TV
    real_fotos_t = ctl.activities["fotos"]
    ctl.activities["fotos"] = pd
    real_tl = pd.trip_list
    fake_trip = trips_mod.Trip("Bariloche", "20201101", "20201120", 3, 9)
    pd.trip_list = lambda folder: [{"trip": fake_trip, "photos": 1, "videos": 2}]  # type: ignore[method-assign]
    switched_t: list = []

    async def fake_switch_t(item):
        switched_t.append(item["mode"])
        ctl._switching = False
    real_sw_t = ctl._menu_switch
    ctl._menu_switch = fake_switch_t  # type: ignore[method-assign]
    real_tp_t = pd.toggle_pause
    try:
        root = pd.roots()[0]
        rows = ctl._picker_entries("fotos", root)[1]
        trow = next((r_ for r_ in rows if r_["kind"] == "trips"), None)
        check(trow is not None and trow["name"] == "Viajes", "en Carpetas están «Viajes»")
        ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_path = True, "folders", "fotos", root
        ctl._menu_items, ctl._menu_sel, ctl._picker_all = rows, rows.index(trow), rows
        await ctl.a_menu("ok")
        ov = ctl.overlay
        check(ctl._menu_mode == "trips" and ov.items[0]["name"] == "▶ Bariloche, noviembre de 2020"
              and ov.items[0]["sub"] == "3 días · 1 foto y 2 videos", f"la lista de viajes: {ov.items[:1]}")
        await ctl.a_menu("ok")
        await asyncio.sleep(0)
        await ov.hide()
        # 7 sobre una búsqueda con lugar: el viaje reemplaza fechas y lugar; lo buscado y qué se ve quedan
        async def tp_t():
            pd.paused = not pd.paused  # type: ignore[misc]
        pd.toggle_pause = tp_t  # type: ignore[method-assign]
        pd.mode, pd.paused = "filter:kind=photos&date=2019&q=perro&near=-41.1%2C-71.3%2C1", False  # type: ignore[misc]
        await ctl.trips_open(root, fotos=pd)
        await ctl.a_menu("ok")
        await asyncio.sleep(0)
        await ov.hide()
        pd.mode, pd.paused = tf.replace(kind="photos").mode(), False  # type: ignore[misc]
        await ctl.trips_open(root, fotos=pd)
        check(ov.items[0].get("clear") and ov.items[1]["current"], f"sobre un viaje: «✕ Sin el viaje» y el actual marcado: {ov.items[:2]}")
        await ctl.a_menu("ok")
        await asyncio.sleep(0)
        await ov.hide()
        check(switched_t == ["filter:days=20201101..20201120&trip=Bariloche%2C+noviembre+de+2020",
                             "filter:kind=photos&q=perro&days=20201101..20201120&trip=Bariloche%2C+noviembre+de+2020",
                             "photos"], f"OK abre el viaje; sobre otro filtro deja lo buscado; ✕ lo saca: {switched_t}")
        check(ctl.cfg.action_for("fotos", parse_key("NUMBER7"))[0] == "fotos:trips", "el 7 abre los viajes")
        # Azul oculta todos los viajes a un lugar; quedan al final para volver a mostrarlos
        mdp = [trips_mod.Trip("Mar del Plata", f"20{y}0110", f"20{y}0115", 5, 9, "Mar del Plata") for y in (19, 21)]
        pd.trip_list = lambda folder: [{"trip": t, "photos": 1, "videos": 0}  # type: ignore[method-assign]
                                       for t in (mdp[1], fake_trip, mdp[0])]
        pd.mode = "mixed"  # type: ignore[misc]
        await ctl.trips_open(root)
        check(len(ov.items) == 3 and "Azul ocultar" in ov.hint, f"tres viajes y cómo ocultar: {ov.hint}")
        await ctl.a_menu("delete")
        names_h = [it["name"] for it in ov.items]
        check(pd.hidden_places() == ["Mar del Plata"] and names_h[1] == "▶ Bariloche, noviembre de 2020"
              and names_h[0] == "Mostrar otra vez: Mar del Plata" and len(names_h) == 2
              and "2 viajes" in ov.items[0]["sub"] and "1 lugar oculto" in ov.title and ctl._menu_sel == 1,
              f"Azul oculta los dos de Mar del Plata y lo dice arriba (resaltado, el viaje): {names_h} · {ov.title}")
        ctl._menu_sel = 0
        await ctl.a_menu("ok")
        check(pd.hidden_places() == [] and len(ov.items) == 3 and ov.items[ctl._menu_sel].get("trip"),
              f"OK en «Mostrar otra vez» los devuelve: {ov.items}")
        await ov.hide()
    finally:
        pd.trip_list = real_tl  # type: ignore[method-assign]
        pd.toggle_pause = real_tp_t  # type: ignore[method-assign]
        ctl._menu_switch = real_sw_t  # type: ignore[method-assign]
        ctl.activities["fotos"] = real_fotos_t
        ctl._menu_open, ctl._menu_mode = False, "activities"

    print("Fotos: por personas (0)")
    real_om_p, real_which_p = pd._open_mpv, photos_mod.shutil.which
    opened_p: list = []

    async def fake_open_mpv_p(files, start):
        opened_p[:] = list(files)
        return True
    pd._open_mpv = fake_open_mpv_p  # type: ignore[method-assign]
    photos_mod.shutil.which = lambda name: "/usr/bin/" + name
    try:
        pd.order = None
        ok = await pd.open(pf_root, mode=photos_mod.Filter(people=(1,), who="Persona A").mode())
        check(ok and names(opened_p) == ["playa.jpg", "IMG_20201101_090000.jpg", "VID-20201120-WA0001.mp4"]
              and pd.order_now == "oldest", f"las fotos de una persona, de la más vieja: {names(opened_p)}")
        ok = await pd.open(pf_root, mode=pf_.mode())
        check(ok and names(opened_p) == ["playa.jpg", "VID-20201120-WA0001.mp4"], f"dos juntas: {names(opened_p)}")
        ok = await pd.open(pf_root, mode=photos_mod.Filter(start=(2020, 1), end=(2020, 12), people=(1,)).mode())
        check(ok and names(opened_p) == ["IMG_20201101_090000.jpg", "VID-20201120-WA0001.mp4"],
              f"una persona y fechas: {names(opened_p)}")
        ok = await pd.open(pf_root, mode=photos_mod.Filter("videos", people=(1,)).mode())
        check(ok and names(opened_p) == ["VID-20201120-WA0001.mp4"], f"…y ▼ solo videos: {names(opened_p)}")
    finally:
        pd._open_mpv, photos_mod.shutil.which = real_om_p, real_which_p  # type: ignore[method-assign]
    real_fotos_p = ctl.activities["fotos"]
    ctl.activities["fotos"] = pd
    switched_p: list = []

    async def fake_switch_p(item):
        switched_p.append(item["mode"])
        ctl._switching = False
    real_sw_p = ctl._menu_switch
    ctl._menu_switch = fake_switch_p  # type: ignore[method-assign]
    real_tp_p = pd.toggle_pause
    try:
        root = pd.roots()[0]
        rows = ctl._picker_entries("fotos", root)[1] + [menu_mod._people_item(pd, root)]
        prow = rows[-1]
        check(prow is not None and prow["name"] == "Personas", "la lista de «Personas»")
        ctl._menu_open, ctl._menu_mode, ctl._picker_act, ctl._picker_path = True, "folders", "fotos", root
        ctl._menu_items, ctl._menu_sel, ctl._picker_all = rows, rows.index(prow), rows
        await ctl.a_menu("ok")
        ov = ctl.overlay

        async def to_top():   # ▲ hasta arriba («▶ Ver…», si hay alguna marcada)
            for _ in range(8):
                await ctl.a_menu("up")
        check(ctl._menu_mode == "people" and [it["name"] for it in ov.items] == ["Persona A", "Persona B"]
              and ov.hint.startswith("2–9 buscar un nombre") and "OK marcar" in ov.hint and "Amarillo" not in ov.hint
              and ov.items[0]["sub"] == "4 fotos y videos" and ctl._menu_sel == 0,
              f"la lista de personas (sin marcadas: ni «▶ Ver» ni «Sin nadie más»): {ov.items}")
        await ctl.a_menu("options")
        check(not ctl._people.get("matchask") and [it["name"] for it in ov.items] == ["Persona A", "Persona B"],
              "menu:options no hace nada en las personas")
        await ctl.a_menu("ok")
        check(ctl._people.get("matchask") and len(ov.items) == 4 and ov.items[1]["name"].startswith("✓ ")
              and ctl._menu_sel == 1 and "Persona A · ¿Cuáles fotos?" in ov.title and not switched_p
              and "OK marcarla" in ov.hint and all(it["icon"].endswith("retratos/5.jpg") for it in ov.items),
              f"OK en una persona: antes, cuáles fotos (la de siempre marcada): {ov.title} {[it['name'] for it in ov.items]}")
        await ctl.a_menu("back")
        check(not ctl._people.get("matchask") and ctl._menu_mode == "people" and ctl._menu_sel == 0
              and ov.items[0]["name"] == "Persona A", "Atrás vuelve a la lista, en la misma persona")
        await ctl.a_menu("ok")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")        # Persona A: también «?»
        names_p = [it["name"] for it in ov.items]
        check(not ctl._people.get("matchask") and names_p == ["▶ Ver sus fotos", "Sin nadie más",
                                                              "✓ Persona A", "Persona B"]
              and ctl._menu_sel == 2 and ov.items[2]["sub"] == "4 fotos y videos · también «?»"
              and ov.items[2]["badge"] == "marcada" and ov.items[1]["badge"] == "no" and "arriba ▶ Ver" in ov.hint
              and not switched_p, f"queda marcada, con su nivel abajo (sin abrir nada) y arriba «▶ Ver»: {names_p}")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")
        await ctl.a_menu("up")
        await ctl.a_menu("ok")        # Persona B: solo ✓
        check(all("retratos/" in it["icon"] for it in ov.items if it.get("person")), f"cada persona con su cara: {[it['icon'] for it in ov.items]}")
        check([it["name"] for it in ov.items if it.get("person")] == ["✓ Persona A", "✓ Persona B"]
              and ov.items[3]["sub"].endswith("· solo ✓") and "marcadas: Persona A y Persona B" in ov.title
              and ov.items[0]["name"] == "▶ Ver donde están juntas" and ov.items[0]["sub"] == "Persona A y Persona B",
              f"OK marca varias, cada una con su nivel: {ov.title} {ov.items[0]['name']}")
        await ctl.a_menu("pick:9")
        check(ov.items[0]["kind"] == "empty" and "wxyz" in ov.title, f"2–9 buscan un nombre (T9): {ov.title}")
        await ctl.a_menu("pick:0")
        await ctl.a_menu("pick:7")
        check(len(ov.items) == 2 and ctl._people["t9"] == "7", "0 borra la última letra (y con letras, solo las personas)")
        await ctl.a_menu("back")
        await to_top()
        await ctl.a_menu("ok")   # «▶ Ver…»: cada una con lo suyo
        await asyncio.sleep(0)
        both_p = photos_mod.people_filter(photos_mod.Filter(), [(1, "Persona A", 2), (2, "Persona B", 0)])
        check(len(switched_p) == 1 and switched_p[0] == both_p.mode() and "levels=2%2C0" in both_p.mode()
              and both_p.name() == "Persona A (también «?») y Persona B (solo ✓)",
              f"«▶ Ver» abre las marcadas, con el nivel de cada una: {switched_p} · {both_p.name()}")
        await ov.hide()
        await ctl.people_open(root)
        await ctl.a_menu("ok")
        await ctl.a_menu("ok")
        await ctl.a_menu("up")
        await ctl.a_menu("ok")   # «Sin nadie más»: se prende, sin abrir, y queda en esa fila
        check(ov.items[1]["name"] == "Sin nadie más" and ov.items[1]["badge"] == "sí" and ctl._menu_sel == 1
              and "sin nadie más" in ov.title and ov.items[0]["sub"] == "Persona A · sin nadie más"
              and not ctl._people.get("matchask") and len(switched_p) == 1,
              f"«Sin nadie más» arriba, OK lo prende: {ov.title} {ov.items[:2]}")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")   # OK en una marcada: cambiar cuáles fotos o desmarcarla
        check(ov.items[-1]["name"] == "✕ Desmarcarla" and "OK cambiarlo" in ov.hint, f"marcada: también desmarcarla: {ov.items[-1]}")
        ctl._menu_sel = len(ov.items) - 1
        await ctl.a_menu("ok")
        check([it["name"] for it in ov.items] == ["Persona A", "Persona B"], "desmarcada: se van «▶ Ver» y «Sin nadie más»")
        await ctl.a_menu("ok")
        await ctl.a_menu("ok")
        await to_top()
        await ctl.a_menu("ok")
        await asyncio.sleep(0)
        await ov.hide()

        async def tp_p():
            pd.paused = not pd.paused  # type: ignore[misc]
        pd.toggle_pause = tp_p  # type: ignore[method-assign]
        pd.mode, pd.paused = "filter:kind=photos&date=2019&q=perro", False  # type: ignore[misc]
        await ctl.people_open(root, fotos=pd)  # 0 sobre una búsqueda con fechas: lo demás queda
        check(pd.paused and "con «perro» · 2019 · solo fotos" in ov.title, f"sobre la presentación: {ov.title}")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")
        await ctl.a_menu("ok")
        check(ov.items[0]["sub"] == "Persona B · «perro» · 2019 · solo fotos", f"«▶ Ver» dice lo demás elegido: {ov.items[0]}")
        await to_top()
        await ctl.a_menu("ok")
        await asyncio.sleep(0)
        await ov.hide()
        pd.mode, pd.paused = photos_mod.Filter("photos", q="perro", people=(1, 2), who="Persona A y Persona B").mode(), False  # type: ignore[misc]
        await ctl.people_open(root, fotos=pd)
        check(ov.items[0].get("show") and ov.items[1].get("alone") and ov.items[2].get("clear")
              and ov.items[3]["name"] == "✓ Persona A" and ctl._menu_sel == 0,
              f"sobre unas personas: «▶ Ver», «Sin nadie más», «✕ Sin personas» y ellas ya marcadas: {ov.items[:3]}")
        await ctl.a_menu("down")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")
        await asyncio.sleep(0)
        await ov.hide()
        check(switched_p == [both_p.mode(), photos_mod.Filter(people=(1,), who="Persona A", alone=True).mode(),
                             "filter:kind=photos&date=2019&q=perro&people=2&who=Persona+B",
                             "filter:kind=photos&q=perro"],
              f"«▶ Ver» abre las personas; sobre otro filtro lo deja; ✕ las saca: {switched_p}")
        check(ctl.cfg.action_for("fotos", parse_key("NUMBER0"))[0] == "fotos:people", "el 0 elige por personas")

        print("Fotos: la pantalla de filtros (4)")
        n_sw = len(switched_p)
        pd.mode, pd.paused = "filter:kind=photos&date=2019&q=perro", False  # type: ignore[misc]
        ctl._menu_open, ctl._menu_mode = False, "activities"
        await ctl.filters_open(root, fotos=pd)   # (lo que hace 4 sobre la presentación)
        names_f = [it["name"] for it in ov.items]
        check(ctl._menu_mode == "filters" and pd.paused and names_f[0].startswith("▶ Ver las más parecidas a «perro»")
              and "Texto: «perro»" in names_f and "Fechas: 2019" in names_f and "Personas: —" in names_f
              and "Fotos o videos: solo fotos" in names_f and names_f[-1] == "✕ Sacar todos los filtros",
              f"4 sobre la presentación: todo lo elegido, en una lista: {names_f}")

        def row_f(field):
            return next(i for i, it in enumerate(ov.items) if it.get("field") == field)

        async def go_row(field):
            ctl._menu_sel = ctl._filters["sel"] = row_f(field)
        await go_row("people")
        await ctl.a_menu("ok")
        check(ctl._menu_mode == "people" and "con «perro» · 2019 · solo fotos" in ov.title,
              f"OK en Personas: la lista, con lo demás elegido: {ov.title}")
        await ctl.a_menu("ok")
        await ctl.a_menu("ok")   # (cuáles fotos: la de siempre)
        check(ov.items[0]["name"] == "✓ Usar esta persona" and "arriba ✓ Usar" in ov.hint,
              f"desde la pantalla de filtros vuelve allá: «Usar», no «Ver»: {ov.items[0]['name']}")
        for _ in range(8):
            await ctl.a_menu("up")
        await ctl.a_menu("ok")   # «✓ Usar…»
        check(ctl._menu_mode == "filters" and ctl._filters["base"].people == (1,) and len(switched_p) == n_sw
              and any(it["name"] == "Personas: Persona A" for it in ov.items),
              f"lo elegido vuelve a la pantalla de filtros (sin abrir nada): {[it['name'] for it in ov.items]}")
        await go_row("people")
        await ctl.a_menu("ok")
        await ctl.a_menu("back")
        check(ctl._menu_mode == "filters" and ctl._filters["base"].people == (1,), "Atrás en un elector: vuelve sin cambiar")
        await go_row("q")
        await ctl.a_menu("delete")
        await go_row("dates")
        await ctl.a_menu("delete")
        flt_f = ctl._filters["base"]
        check(not flt_f.q and not flt_f.dated and flt_f.people == (1,) and ov.items[0]["name"].startswith("▶ Ver: "),
              f"Azul saca el de la fila (el texto y las fechas): {flt_f} {ov.items[0]['name']}")
        await go_row("kind")
        await ctl.a_menu("ok")
        kn = [it["name"] for it in ov.items]
        check(ctl._menu_mode == "kinds" and kn == ["✓ Solo fotos", "Fotos y videos", "Solo videos"] and ctl._menu_sel == 0
              and "Fotos o videos" in ov.title, f"OK en «Fotos o videos»: solo fotos, fotos y videos o solo videos: {kn}")
        await ctl.a_menu("down")
        await ctl.a_menu("ok")
        check(ctl._menu_mode == "filters" and ctl._filters["base"].kind == "mixed" and len(switched_p) == n_sw
              and any(it["name"] == "Fotos o videos: fotos y videos" for it in ov.items),
              "elegido ahí: vuelve a la lista (sin abrir nada)")
        await go_row("go")
        await ctl.a_menu("ok")
        kn = [it["name"] for it in ov.items]
        check(ctl._menu_mode == "kinds" and kn[:3] == ["▶ Solo fotos", "▶ Fotos y videos", "▶ Solo videos"]
              and kn[3].startswith("Orden: ")
              and ctl._menu_sel == 1 and "¿Qué ver?" in ov.title,
              f"con «fotos y videos», ▶ Ver pregunta qué ver (la de la última vez, marcada): {kn}")
        await ctl.a_menu("down")
        await ctl.a_menu("back")
        check(ctl._menu_mode == "filters" and ctl._filters["base"].kind == "mixed" and len(switched_p) == n_sw,
              "Atrás ahí: vuelve a la lista sin abrir nada")
        await go_row("order")
        before = next(it["name"] for it in ov.items if it.get("field") == "order")
        await ctl.a_menu("ok")
        after = next(it["name"] for it in ov.items if it.get("field") == "order")
        check(ctl._menu_mode == "filters" and before.startswith("Orden: ") and after.startswith("Orden: ")
              and before != after and len(switched_p) == n_sw,
              f"la fila «Orden»: OK pasa al siguiente, sin abrir nada: {before} → {after}")
        ctl.activities["fotos"].set_order("")
        await go_row("place")
        await ctl.a_menu("ok")
        check(ctl._menu_mode == "places" and ov.items[0].get("map"), f"OK en Lugar: el mapa y los lugares: {ov.items[:2]}")
        prow_f = next((i for i, it in enumerate(ov.items) if it.get("place")), None)
        if prow_f is not None:
            ctl._menu_sel = prow_f
            pname = ov.items[prow_f]["place"][0]
            await ctl.a_menu("ok")
            check(ctl._menu_mode == "filters" and ctl._filters["base"].where == pname and ctl._filters["base"].near
                  and ctl._filters["base"].people == (1,), f"elegir un lugar por nombre: {ctl._filters['base']}")
        else:
            await ctl.a_menu("back")
        real_inst_f = pd.searcher.installed
        pd.searcher.installed = lambda: True  # type: ignore[method-assign]
        try:
            await ctl.a_menu("pick:7")
            check(ctl._menu_mode == "search" and ctl._search["text"] == "p" and ctl._filters.get("child"),
                  f"un número sobre la pantalla de filtros empieza a escribir qué buscar: {ctl._search.get('text')}")
            await ctl.a_menu("back")
        finally:
            pd.searcher.installed = real_inst_f  # type: ignore[method-assign]
        await ctl.a_menu("back")
        check(ctl._menu_mode == "activities" and not pd.paused and len(switched_p) == n_sw,
              "Atrás: sigue la presentación como estaba")
        for kind_ in ("mixed", "photos"):
            await ctl.filters_open(root, fotos=pd)
            await go_row("people")
            await ctl.a_menu("ok")
            await ctl.a_menu("ok")
            await ctl.a_menu("ok")   # (cuáles fotos: la de siempre)
            for _ in range(8):
                await ctl.a_menu("up")
            await ctl.a_menu("ok")   # «▶ Ver…»
            if kind_ == "mixed":   # «Fotos o videos: fotos y videos»: ▶ Ver pregunta, y OK en «Fotos y videos»
                await go_row("kind")
                await ctl.a_menu("ok")
                await ctl.a_menu("down")
                await ctl.a_menu("ok")
            ctl._menu_sel = ctl._filters["sel"] = 0
            await ctl.a_menu("ok")
            if kind_ == "mixed":
                await ctl.a_menu("ok")
            await asyncio.sleep(0)
            await ov.hide()
        check(switched_p[n_sw:] == ["filter:date=2019&q=perro&people=1&who=Persona+A",
                                    "filter:kind=photos&date=2019&q=perro&people=1&who=Persona+A"],
              f"▶ Ver abre todo lo elegido junto: con «fotos y videos» después de preguntar; con solo fotos, "
              f"directo: {switched_p[n_sw:]}")
        check(ctl.cfg.action_for("fotos", parse_key("NUMBER4"))[0] == "fotos:search", "el 4 abre la pantalla de filtros")

        print("Fotos: las caras de esta foto (9)")
        from tele_cec.apps import facesview as fv_mod
        from tele_cec.controller import faces as cfaces_mod
        drawn: list = []
        real_rp, real_rc, real_pi = fv_mod.render_photo, fv_mod.render_crops, pd.photo_info
        fv_mod.render_photo = lambda path, boxes, sel, out: drawn.append(("foto", len(boxes), sel)) or out
        fv_mod.render_crops = lambda crops, sel, out: drawn.append(("video", len(crops), sel)) or out
        now_path = [playa_f]

        async def fake_pi():
            return {"path": now_path[0], "index": 1, "total": 3}
        pd.photo_info = fake_pi  # type: ignore[method-assign]
        try:
            pd.mode, pd.paused = photos_mod.Filter("photos", q="perro").mode(), False  # type: ignore[misc]
            await ctl.a_menu("close")
            await ctl.faces_open(pd)
            check(ctl._menu_mode == "faces" and pd.paused and ov.image_lines == ["▸ 1 · Persona A ✓", "2 · Persona B ✓"]
                  and drawn[-1] == ("foto", 2, 0) and "Caras de esta foto (2)" == ov.title,
                  f"9: la foto con las caras numeradas y sus nombres: {ov.image_lines}")
            await ctl.a_menu("right")
            check(ov.image_lines[1].startswith("▸ 2") and drawn[-1] == ("foto", 2, 1), "◀ ▶ eligen otra cara")
            await ctl.a_menu("ok")
            names_n = [it["name"] for it in ov.items]
            check(ctl._menu_mode == "facename" and names_n[0] == "Persona A" and "Otra persona…" in names_n
                  and names_n.index("No es Persona B") < names_n.index("Desconocido") < names_n.index("Sacar el nombre")
                  < names_n.index("▶ Ver las fotos de Persona B") and ctl._menu_sel == 0 and ov.typing,
                  f"OK en una cara con nombre: primero cambiarlo (por si está mal); ver sus fotos, abajo: {names_n}")
            await ctl.a_menu("pick:7")  # «p»
            names_n = [it["name"] for it in ov.items]
            check(ctl._faces["text"] == "p" and names_n[:2] == ["Persona A", "Persona B"] and "▏" in ov.title,
                  f"con los números se escribe y aparecen las que coinciden: {names_n}")
            await ctl.a_menu("ok")  # Persona A
            check(ctl._menu_mode == "faces" and fdb.people_in(playa_f) == ["Persona A"] and "Cara 2: Persona A" in ov.status_text,
                  f"OK le pone ese nombre y vuelve a la foto: {fdb.people_in(playa_f)} · {ov.status_text}")
            await ctl.a_menu("ok")
            undo_at = next(i for i, it in enumerate(ov.items) if it.get("undo"))
            for _ in range(undo_at):
                await ctl.a_menu("down")
            await ctl.a_menu("ok")
            check(fdb.people_in(playa_f) == ["Persona A", "Persona B"] and "Se deshizo" in ov.status_text,
                  "«Deshacer lo último» lo vuelve atrás")
            await ctl.a_menu("ok")
            nf_at = next(i for i, it in enumerate(ov.items) if it.get("notface"))
            check(ov.items[nf_at]["name"] == "No es una cara" and any(it.get("ignore") for it in ov.items),
                  f"«No es una cara», aparte de «Desconocido»: {[it['name'] for it in ov.items]}")
            for _ in range(nf_at):
                await ctl.a_menu("down")
            await ctl.a_menu("ok")
            check(ov.image_lines[1] == "▸ 2 · no es una cara" and "no es una cara" in ov.status_text
                  and fdb.people_in(playa_f) == ["Persona A"],
                  f"…y se sigue viendo en la foto, así: {ov.image_lines} · {ov.status_text}")
            check(fdb.undo() == 1 and fdb.people_in(playa_f) == ["Persona A", "Persona B"], "(deshecho)")
            await ctl.a_menu("ok")
            for ch in "xy":
                await ctl.menu_char(ch)
            check(ov.items[0]["name"] == "＋ Nueva persona: Xy", f"con el teclado: una persona nueva: {ov.items[0]}")
            await ctl.a_menu("ok")
            check(fdb.people_in(playa_f) == ["Persona A", "Xy"], f"…creada y puesta: {fdb.people_in(playa_f)}")
            check(fdb.undo() == 1 and fdb.people_in(playa_f) == ["Persona A", "Persona B"], "(deshecho)")
            ctl._faces["faces"] = cfaces_mod.FacesMenuMixin._faces_load(pd, playa_f, False)
            ctl._faces["sel"] = 0   # Persona A (se muestra con la cara del video): mostrarla con esta
            ctl._menu_mode = "faces"
            await ctl.a_menu("ok")
            names_n = [it["name"] for it in ov.items]
            port_at = next((i for i, it in enumerate(ov.items) if it.get("portrait")), None)
            check(port_at is not None and names_n[port_at] == "Mostrar a Persona A con esta cara"
                  and any("retratos/" in str(it.get("icon")) for it in ov.items if it.get("person")),
                  f"«Mostrar a … con esta cara», y las personas parecidas con su cara: {names_n}")
            for _ in range(port_at or 0):
                await ctl.a_menu("down")
            await ctl.a_menu("ok")
            check(fdb.portraits()[1] == ctl._faces["faces"][0]["id"] and "con esta cara" in ov.status_text,
                  f"…y queda esa: {ov.status_text}")
            await ctl.a_menu("ok")
            check(not any(it.get("portrait") for it in ov.items), "(ya es esa: no se ofrece)")
            await ctl.a_menu("back")
            # una cara sin nombre que se parece a Persona A: «No es Persona A»
            fdb.unname([ctl._faces["faces"][0]["id"]])
            ctl._faces["faces"] = cfaces_mod.FacesMenuMixin._faces_load(pd, playa_f, False)
            ctl._faces["sel"] = 0
            await ctl._faces_render()
            line0 = ov.image_lines[0]
            await ctl.a_menu("ok")
            not_at = next((i for i, it in enumerate(ov.items) if it.get("notthis")), None)
            check(line0 == "▸ 1 · Persona A" and not_at is not None and ov.items[not_at]["name"] == "No es Persona A",
                  f"sin nombre: «Persona A» y, en la lista, «No es Persona A»: {line0} {[it['name'] for it in ov.items]}")
            for _ in range(not_at or 0):
                await ctl.a_menu("down")
            await ctl.a_menu("ok")
            check(ctl._faces["sel"] == 0 and "Persona A" not in ov.image_lines[0] and "no es Persona A" in ov.status_text
                  and fdb.suggest(ctl._faces["faces"][0]["id"])[0][1] != "Persona A",
                  f"…ya no se la sugiere (queda en la misma cara): {ov.image_lines[0]} · {ov.status_text}")
            check(fdb.undo() == 1 and fdb.suggest(ctl._faces["faces"][0]["id"])[0][1] == "Persona A"
                  and fdb.undo() == 1 and fdb.people_in(playa_f) == ["Persona A", "Persona B"],
                  "«Deshacer» la vuelve a sugerir (y el nombre vuelve)")
            ctl._faces["faces"] = cfaces_mod.FacesMenuMixin._faces_load(pd, playa_f, False)
            ctl._faces["sel"] = 1
            ctl._menu_mode = "faces"
            await ctl.a_menu("ok")
            notb = next(i for i, it in enumerate(ov.items) if it["name"] == "No es Persona B")
            for _ in range(notb):
                await ctl.a_menu("down")
            await ctl.a_menu("ok")   # «No es Persona B» sobre la que tiene ese nombre (estaba mal)
            check(fdb.people_in(playa_f) == ["Persona A"] and ctl._faces["sel"] == 1
                  and all(x[0] != 2 for x in fdb.suggest(ctl._faces["faces"][1]["id"])),
                  f"«No es Fulano» en una cara con su nombre: se lo saca y no se lo vuelve a sugerir: {fdb.people_in(playa_f)}")
            check(fdb.undo() == 1 and fdb.people_in(playa_f) == ["Persona A", "Persona B"]
                  and not fdb._c().execute("SELECT 1 FROM noes").fetchone(), "«Deshacer» lo vuelve todo atrás de una vez")
            ctl._faces["faces"] = cfaces_mod.FacesMenuMixin._faces_load(pd, playa_f, False)
            ctl._faces["sel"] = 1
            ctl._menu_mode = "faces"
            await ctl.a_menu("ok")
            see = next(i for i, it in enumerate(ov.items) if it.get("see"))
            for _ in range(see):
                await ctl.a_menu("down")
            await ctl.a_menu("ok")  # ▶ Ver las fotos de Persona B (con lo que se estaba mirando)
            await asyncio.sleep(0)
            await ov.hide()
            check(switched_p[-1] == "filter:kind=photos&q=perro&people=2&who=Persona+B",
                  f"«Ver las fotos de» es «esta persona», con lo demás igual: {switched_p[-1]}")
            print("Fotos: la pregunta ¿Qué ver? antes de abrir")
            ctl._play_kind_ask = real_pka  # type: ignore[method-assign]
            n_pk = len(switched_p)
            await ctl.people_open(root)
            await ctl._fotos_reopen(str(root), "filter:people=1&who=Persona+A", "Abriendo…")
            pk = [(it["name"], it["sub"]) for it in ov.items]
            check(ctl._menu_mode == "playkind" and pk[:3] == [("▶ Solo fotos", "2 fotos"), ("▶ Fotos y videos", "2 fotos y 1 video"),
                                                              ("▶ Solo videos", "1 video")] and pk[3][0].startswith("Orden: ")
                  and ctl._menu_sel == 1 and "Persona A" in ov.title and len(switched_p) == n_pk,
                  f"cualquier ▶ de Fotos pregunta qué ver, con cuántas hay: {pk} · {ov.title}")
            await ctl.a_menu("back")
            check(ctl._menu_mode == "people" and any(it.get("person") for it in ov.items) and len(switched_p) == n_pk,
                  "Atrás: vuelve a la pantalla de antes, sin abrir nada")
            await ctl._fotos_reopen(str(root), "filter:people=1&who=Persona+A", "Abriendo…")
            await ctl.a_menu("up")
            await ctl.a_menu("ok")
            await asyncio.sleep(0)
            await ov.hide()
            check(switched_p[n_pk:] == ["filter:kind=photos&people=1&who=Persona+A"] and pd.last_kind() == "photos",
                  f"OK abre con eso (y queda marcado para la próxima): {switched_p[n_pk:]}")
            await ctl.people_open(root)
            await ctl._fotos_reopen(str(root), "filter:people=2&who=Persona+B&q=x", "Buscando…")
            check(ctl._menu_mode == "playkind" and ctl._menu_sel == 0 and ov.items[0]["sub"] == "",
                  "con texto buscado no cuenta (tardaría), y marca la de la última vez")
            await ctl.a_menu("back")
            n_pk = len(switched_p)
            for kind_ in ("photos", "videos"):
                await ctl.people_open(root)
                await ctl._fotos_reopen(str(root), f"filter:kind={kind_}&people=1&who=Persona+A", "Abriendo…")
                await asyncio.sleep(0)
                await ov.hide()
            check(switched_p[n_pk:] == ["filter:kind=photos&people=1&who=Persona+A",
                                        "filter:kind=videos&people=1&who=Persona+A"],
                  f"con solo fotos o solo videos ya elegido, no pregunta: abre directo: {switched_p[n_pk:]}")
            pd.mode = "photos"  # type: ignore[misc]
            pd.kind_chosen = False
            check(pd.base_filter().kind == "mixed", "OK sobre Fotos (lo de siempre): qué se ve no se eligió (los ▶ preguntan)")
            pd.kind_chosen = True
            check(pd.base_filter().kind == "photos", "con ▼ o ▶ Ver esta carpeta: queda elegido")
            ctl._play_kind_ask = no_ask  # type: ignore[method-assign]
            now_path[0] = vid_f
            pd.paused = False  # type: ignore[misc]
            await ctl.faces_open(pd)
            check(drawn[-1] == ("video", 2, 0) and ov.title == "Caras de este video (2)"
                  and ov.image_lines == ["▸ 1 · Persona B ✓", "2 · Persona A ✓"],
                  f"en un video: los recortes de sus cuadros, sin repetir persona: {ov.image_lines}")
            await ctl.a_menu("back")
            check(ctl._menu_mode == "activities" and not pd.paused, "Atrás cierra y sigue la presentación")
            now_path[0] = str(pf_root / "2018" / "nueva.jpg")
            ov.log.clear()
            await ctl.faces_open(pd)
            check(ctl._menu_mode == "activities" and any("Todavía no se buscaron caras" in x for x in ov.log),
                  f"una foto todavía sin revisar: lo dice: {ov.log[-2:]}")
            check(ctl.cfg.action_for("fotos", parse_key("NUMBER9"))[0] == "fotos:faces", "el 9 muestra las caras")
        finally:
            fv_mod.render_photo, fv_mod.render_crops = real_rp, real_rc
            pd.photo_info = real_pi  # type: ignore[method-assign]
        from PIL import Image as PImage
        timg = tmp / "caras-prueba.jpg"
        PImage.new("RGB", (3200, 2000), (0, 90, 160)).save(timg)
        out_ = fv_mod.render_photo(str(timg), [(100, 100, 300, 300), (800, 200, 1000, 420)], 1, tmp / "caras.png")
        check(PImage.open(out_).size == (1100, 688), f"la foto con los recuadros, achicada para el panel: {PImage.open(out_).size}")

        print("Fotos: el indexador de caras (qué falta) y los grupos")
        from tele_cec.apps import faceindex as faceindex_mod, facegroups as fg_mod
        (pf_root / ".fotos otros").mkdir(exist_ok=True)
        (pf_root / ".fotos otros" / "oculta.jpg").write_bytes(b"")
        fx_ = faceindex_mod.FaceIndexer(fdir, str(pf_root), [str(pf_root / "1900-1980")])
        listed_ = pd.mode_files(pf_root, "mixed") + [str(pf_root / ".fotos otros" / "oculta.jpg")]
        check(fx_.plan(listed_, [str(pf_root)]), "hay caras para buscar")
        rel_add = sorted(os.path.relpath(x, pf_root) for x in fx_.add)
        check(rel_add == ["2020/11/IMG_20201130_185306.jpg", "2020/11/VID_20201108_154412.3gp", "2020/11/sin_fecha.png"],
              f"faltan las que no están (un video con algún cuadro ya está; sin ocultas ni search_skip): {rel_add}")
        check(fx_.remove == [], f"«otra/carpeta.jpg» no está pero tiene caras con nombre: no se saca ({fx_.remove})")
        fcon = sqlite3_f.connect(str(fdir / "caras.sqlite"))
        fcon.execute("INSERT INTO archivos VALUES (7, 'foto', 'borrada.jpg', 1, 1, NULL)")
        fcon.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector) VALUES (7, 0, 0, 1, 1, 0.9, ?)",
                     (fvec(None),))
        fcon.execute("UPDATE archivos SET tam = 999 WHERE rel = '2018/playa.jpg'")
        fcon.commit()
        fcon.close()
        (fdir / faceindex_mod.STAMP_FILE).unlink(missing_ok=True)
        fx_.plan(listed_, [str(pf_root)])
        check(fx_.remove == [7] and str(pf_root / "2018" / "playa.jpg") in fx_.add,
              f"una que ya no está (sin nombres) se saca; una de otro tamaño se vuelve a hacer: {fx_.remove}")
        check(not fx_.worker_ready() and fx_.badge_text() == "" and "faltan revisar 4" in fx_.status_text(),
              f"sin el Python con OpenCV no arranca; el estado: {fx_.status_text()}")
        rng_g = np_f.random.default_rng(5)
        cents = rng_g.normal(size=(2, 128))
        Vg = np_f.concatenate([c + rng_g.normal(size=(6, 128)) * 0.25 for c in cents]).astype(np_f.float32)
        Vg /= np_f.linalg.norm(Vg, axis=1, keepdims=True)
        g_ = fg_mod.cluster(Vg)
        check(len(set(g_[:6].tolist())) == 1 and len(set(g_[6:].tolist())) == 1 and g_[0] != g_[6],
              f"agrupar: dos personas, dos grupos: {g_.tolist()}")
        bk = fdb.backup(keep=1)
        import gzip as gzip_f
        with gzip_f.open(bk, "rt") as fh_:
            bdata = json.load(fh_)
        check(bk is not None and bdata["formato"] == 2 and len(bdata["nombres"]) == 30 and fdb.last_backup() > 0
              and ["foto", "2018/playa.jpg", 10, 10, 60, 60, "Persona A"] in bdata["nombres"],
              f"el respaldo de los nombres (formato de respaldar.py): {len(bdata['nombres'])}")
        check(fg_mod.regroup(fdir) == 1, "en la base de prueba: las dos caras sin nombre de la misma persona, un grupo")
        print("Caras: el etiquetado del celular")
        from tele_cec.apps import facelabel as fl_mod
        from tele_cec.web import faces as fw_mod
        lab = fl_mod.FaceLabeler(fdb)
        gl0 = lab.groups(0, "todos", True, "fecha")   # (sin el orden de fondo: lo calcula aquí)
        check(fg_mod.order(fdir) == 1 and lab._load_order(), "el orden de los grupos, calculado aparte")
        gl = lab.groups(0, "todos", False, "fecha")
        check(gl["grupos"][0]["sug"] == gl0["grupos"][0]["sug"], "con el orden de fondo, la misma sugerencia")
        free_ = gl["grupos"][0]["caras"] if gl["grupos"] else []
        check(gl["total"] == 1 and gl["grupos"][0]["n"] == 2 and len(free_) == 2 and gl["hechas"] == 30
              and [x_[1] for x_ in gl["personas"]][:2] == ["Persona A", "Persona B"],
              f"Grupos: el grupo de las caras sin nombre, con las personas: {gl}")
        g0_ = gl["grupos"][0]["g"]
        for pid_, pn_ in ((1, "Persona A"), (2, "Persona B")):
            gn_ = lab.groups(0, "todos", False, "fecha", near=pid_)
            want_ = int(lab._order[pid_][g0_] >= fl_mod.FLOOR_ALL)
            check(gn_["total"] == want_ and (not want_ or gn_["grupos"][0]["sug"][0] == pn_)
                  and lab.groups(0, "tam", False, "fecha", near=pid_)["total"] == want_,
                  f"«parecidos a {pn_}»: solo si se le parece ({lab._order[pid_][g0_]:.2f}), y sugiere a esa persona")
        check(lab.groups(0, "todos", False, "fecha", near=99)["total"] == 1, "una persona que no está: sin filtro")
        keep_o_ = lab._order[2][g0_]
        lab._order[2][g0_] = 0.6
        gn_ = lab.groups(0, "cerca", False, "fecha", near=2)
        gt_ = lab.groups(0, "todos", False, "fecha", near=2)
        lab._order[2][g0_] = keep_o_
        check(gn_["total"] == 1 and "cerca" in gn_["grupos"][0] and gt_["grupos"][0]["sug"] == ["Persona B", 0.6],
              f"uno que se le parece: queda, con cualquier orden: {gt_['grupos'][0]['sug']}")
        gc_ = lab.groups(0, "cerca", False, "fecha")
        vv_ = [fl_mod.FaceLabeler._vec(fdb._c().execute("SELECT vector FROM caras WHERE id = ?", (i_,)).fetchone()[0])
               for i_ in free_]
        vv_ = [v_ / np_f.linalg.norm(v_) for v_ in vv_]
        check(gc_["total"] == 1 and abs(gc_["grupos"][0]["cerca"] - round(float(vv_[0] @ vv_[1]), 2)) < 0.011
              and "cerca" not in gl["grupos"][0],
              f"«los más unidos primero»: con el parecido entre sus caras: {gc_['grupos'][0].get('cerca')}")
        Vc_ = np_f.concatenate([np_f.tile(Vg[:1], (3, 1)), Vg[6:9]]).astype(np_f.float32)

        class _C:
            def execute(self, *_a):
                class _R:
                    def fetchall(self_):
                        return [(5, v_.tobytes()) for v_ in Vc_[:3]] + [(9, v_.tobytes()) for v_ in Vc_[3:]]
                return _R()
        cl_ = lab._closeness(_C(), [(5, 3), (9, 3)])
        check(abs(cl_[5] - 1) < 1e-5 and 0 < cl_[9] < 0.99, f"iguales: 1; parecidas: menos: {cl_}")
        cand_ = lab.candidates([], gl["grupos"][0]["g"])
        check([c_[0] for c_ in cand_] and sorted(c_[0] for c_ in cand_) == ["Persona A", "Persona B"]
              and cand_[0][1] >= cand_[1][1], f"los candidatos, de más a menos parecidos: {cand_}")
        inf_ = lab.info(free_[0], True)
        check(inf_["nombre"] is None and "rel" in inf_ and isinstance(inf_["quienes"], list),
              f"info de una cara sin nombre: {inf_}")
        pl_ = lab.people()
        check(all(len(x_) == 4 for x_ in pl_) and pl_[0][3] == fdb.portraits()[pl_[0][0]],
              f"las personas, con la cara que las muestra: {pl_}")
        some_b = [f_["id"] for f_ in fdb.faces_of(playa_f) if f_["person"] == 2][0]
        bad_ = False
        try:
            lab.action({"que": "retrato", "p": 1, "cara": some_b})
        except ValueError:
            bad_ = True
        check(bad_ and lab.action({"que": "retrato", "p": 2, "cara": some_b}).startswith("Listo")
              and fdb.portraits()[2] == some_b, "«Mostrar con la marcada»: solo con una cara de esa persona")
        msg_ = lab.action({"que": "noes", "i": some_b})
        check(msg_ == "No es Persona B: quedó sin nombre" and fdb.faces_of(playa_f)[1]["person"] is None
              and fdb._c().execute("SELECT persona FROM noes WHERE cara = ?", (some_b,)).fetchone() == (2,)
              and (lab.suggested(some_b, 1, None) or ["x"])[0] != "Persona B",
              f"celular, «No es Fulano» en una cara con nombre: se lo saca y no se lo vuelve a proponer: {msg_}")
        check(lab.action({"que": "deshacer"}) == "Deshecho" and fdb.faces_of(playa_f)[1]["person"] == 2
              and not fdb._c().execute("SELECT 1 FROM noes WHERE cara = ?", (some_b,)).fetchone(),
              "…y «Deshacer» lo vuelve todo atrás")
        bad_ = False
        try:
            lab.action({"que": "noes", "i": [f_["id"] for f_ in fdb.faces_of(str(pf_root / "1900-1980" / "abuela.jpg"))
                                              if f_["person"] is None][0]})
        except ValueError:
            bad_ = True
        check(bad_, "«No es» en una cara sin nombre: no (ahí se elige otro nombre)")
        n0_ = fdb.names_seen(playa_f, 0)
        n3_ = fdb.names_seen(playa_f, 3)
        check(n0_ == fdb.people_in(playa_f) and all("✓" not in x and "?" not in x for x in n0_)
              and [x for x in n3_ if x.endswith(" ✓")] == [x + " ✓" for x in n0_] and len(n3_) >= len(n0_),
              f"los nombres de la esquina: nivel 0 solo los puestos (sin ✓); nivel 3 con ✓ y las parecidas: {n0_} {n3_}")
        nl_ = faces_mod.names_lines([f"Persona {c}" for c in "ABCDEFGHIJKLMNOP"], width=30, max_lines=2)
        check(nl_ == ["Persona A · Persona B", "Persona C · Persona D y 12 más"] and faces_mod.names_lines([]) == []
              and faces_mod.names_lines(["Persona A"]) == ["Persona A"],
              f"muchos nombres: en renglones, y lo que no entra, contado: {nl_}")
        check(len(lab.together([1, 2])) == 3,
              f"juntas: la playa, el video (los cuadros, como uno) y la otra carpeta: {lab.together([1, 2])}")
        n_undo = len(fdb._undo)
        try:
            lab.action({"que": "nombrar_ids", "ids": [], "nombre": "X"})
            bad_ = False
        except ValueError:
            bad_ = True
        check(bad_ and len(fdb._undo) == n_undo, "un pedido mal hecho no cambia nada (ni deja algo para deshacer)")
        msg_ = lab.action({"que": "nombrar", "g": gl["grupos"][0]["g"], "nombre": "  Persona   Q ", "fuera": [free_[1]]})
        con_ = sqlite3_f.connect(str(fdir / "caras.sqlite"))

        def who_(i):
            r_ = con_.execute("SELECT p.nombre FROM caras c LEFT JOIN personas p ON p.id = c.persona WHERE c.id = ?",
                              (i,)).fetchone()
            return r_[0] if r_ else "?"

        def grp_(i):
            r_ = con_.execute("SELECT grupo FROM grupos WHERE cara = ?", (i,)).fetchone()
            return r_[0] if r_ else None
        check(msg_ == "1 caras → Persona Q" and who_(free_[0]) == "Persona Q" and who_(free_[1]) is None
              and grp_(free_[1]) is None,
              f"nombrar el grupo menos la sacada (queda suelta): {msg_} {who_(free_[0])} {who_(free_[1])} {grp_(free_[1])}")
        check(lab.action({"que": "deshacer"}) == "Deshecho" and who_(free_[0]) is None
              and grp_(free_[1]) == gl["grupos"][0]["g"], "deshacer: vuelven el nombre y el grupo")
        pa_ = con_.execute("SELECT id FROM personas WHERE nombre = 'Persona A'").fetchone()[0]
        msg_ = lab.action({"que": "tanda", "p": pa_, "si": [free_[0]], "no": [free_[1]]})
        check(who_(free_[0]) == "Persona A" and con_.execute("SELECT count(*) FROM noes WHERE cara = ? AND persona = ?",
                                                             (free_[1], pa_)).fetchone()[0] == 1
              and (lab.suggested(free_[1], -1, None) or [""])[0] != "Persona A",
              f"Por persona: las confirmadas se nombran; la marcada queda como «no es» (y no se sugiere): {msg_}")
        lab.action({"que": "deshacer"})
        check(who_(free_[0]) is None and con_.execute("SELECT count(*) FROM noes").fetchone()[0] == 0,
              "deshacer la tanda también saca los «no es»")
        fdb.name([free_[0]], "Persona Z")
        pz_ = con_.execute("SELECT id FROM personas WHERE nombre = 'Persona Z'").fetchone()[0]
        lab.action({"que": "renombrar", "p": pz_, "nombre": "persona a"})
        check(who_(free_[0]) == "Persona A", "renombrar con un nombre que ya existe (sin mayúsculas): se unen")
        lab.action({"que": "deshacer"})
        lab.action({"que": "soltar", "ids": [free_[0]]})
        check(who_(free_[0]) is None and grp_(free_[0]) is not None, "soltar: sin nombre pero en su grupo")
        (fdir / "revisar.json").write_text(json.dumps([
            {"tipo": "dudosa", "clave": "d1-Persona A", "nombre": "Persona A", "ids": [1], "texto": "t"},
            {"tipo": "dudosa", "clave": "d2-Persona B", "nombre": "Persona B", "ids": [1], "texto": "t"}]), "utf-8")
        rv_ = lab.review()
        lab.action({"que": "bien", "clave": "d1-Persona A"})
        check([x_["clave"] for x_ in rv_] == ["d1-Persona A"] and lab.review() == [],
              f"Revisar: solo los casos cuyas caras siguen con ese nombre; «Está bien» lo saca: {rv_}")
        check(lab.per_person_page(None, "seguras") == {"falta": True}, "Por persona sin calcular: lo dice")
        con_.close()

        class FakeCtlF:
            activities = {"fotos": pd}
        check(fw_mod.video_fracs(["v.mp4__1.jpg", "v.mp4__2.jpg", "v.mp4__3.jpg"]) == (0.15, 0.5, 0.85)
              and fw_mod.video_fracs(["v.mp4__1.jpg", "v.mp4__4.jpg"]) == (0.1, 0.3, 0.5, 0.7, 0.9)
              and fw_mod.frame_number("a__b.mp4__5.jpg") == 5 and fw_mod.frame_number("raro") == 0,
              "el cuadro de cada cara: con cinco cuadros (los de la notebook) al 10, 30, 50, 70 y 90 %; con tres, al 15, 50 y 85 %")
        fw = fw_mod.FacesWeb(FakeCtlF())  # type: ignore[arg-type]
        st_, body_, ct_, _h = await fw.get("/api/caras/personas", {})
        check(st_ == 200 and json.loads(body_)[0][1] == "Persona A" and fdb.touched > 0,
              "la página: /api/caras/personas (y anota que se está etiquetando)")
        pid_ = json.loads(body_)[0][0]
        _s, b_old, _c, _h = await fw.get("/api/caras/persona", {"p": str(pid_), "caras": "fecha"})
        _s, b_new, _c, _h = await fw.get("/api/caras/persona", {"p": str(pid_), "caras": "nueva"})
        old_, new_ = json.loads(b_old), json.loads(b_new)
        check(len(old_) > 1 and sorted(old_) == sorted(new_) and old_ != new_,
              f"las caras de una persona: de la más vieja a la más nueva, o al revés: {old_} {new_}")
        st_, body_, ct_, _h = await fw.get(f"/api/caras/cara/{free_[0]}", {})
        check(st_ == 200 and ct_ == "image/jpeg" and body_ == b"\xff\xd8", "el recorte de una cara")
        check("max-age=2592000" in _h["Cache-Control"] and "stale-while-revalidate" in _h["Cache-Control"],
              f"el navegador guarda los recortes: {_h}")
        _s, body_, _c, _h = await fw.get("/api/caras/dearchivo", {"p": str(pf_root / "2018" / "playa.jpg")})
        da_ = json.loads(body_)
        check(not da_["video"] and da_["caras"] and da_["caras"][0]["box"] == [10, 10, 60, 60]
              and "Persona A" in [x_["nombre"] for x_ in da_["caras"]] and all("sug" in x_ for x_ in da_["caras"]),
              f"«Caras de esta foto»: las caras de un archivo, con su recuadro y nombre: {da_}")
        _s, body_, _c, _h = await fw.get("/api/caras/dearchivo", {"i": str(da_["caras"][0]["id"])})
        check(json.loads(body_) == da_, "las mismas, pedidas por una de sus caras (desde el visor)")
        st_, _b, _c, _h = await fw.get("/api/caras/dearchivo", {"i": "999999"})
        check("error" in json.loads(_b), "una cara que ya no está: avisa")
        _s, body_, _c, _h = await fw.get("/api/caras/dearchivo", {"p": "/otro/lado.jpg"})
        check(json.loads(body_) == {"video": False, "caras": []}, "un archivo fuera de la base: sin caras")
        st_, body_, _c, _h = await fw.post({"que": "nombrar_ids", "ids": [free_[0]], "nombre": "Persona B"})
        st2_, body2_, _c, _h = await fw.post({"que": "deshacer"})
        check(st_ == 200 and json.loads(body_)["ok"] == "1 caras → Persona B" and json.loads(body2_)["ok"] == "Deshecho",
              f"la página: nombrar y deshacer: {body_!r}")
        st_, body_, _c, _h = await fw.post({"que": "rara"})
        check(st_ == 400 and "desconocida" in json.loads(body_)["error"], "una acción desconocida: error 400")
        pd.faces = faces_mod.FaceDB(tmp / "sin-caras", str(pf_root))
        check(menu_mod._people_item(pd, root) is None and "personas" not in menu_mod._filter_item(pd, root)["sub"],
              "sin la base de caras no aparece «Personas» (ni en la pantalla de filtros)")
    finally:
        pd.faces = fdb
        pd.toggle_pause = real_tp_p  # type: ignore[method-assign]
        ctl._menu_switch = real_sw_p  # type: ignore[method-assign]
        ctl.activities["fotos"] = real_fotos_p
        ctl._menu_open, ctl._menu_mode = False, "activities"

    print("■ cierra y vuelve a la pantalla del menú desde la que se abrió")
    real_fotos_r = ctl.activities["fotos"]
    ctl.activities["fotos"] = pd
    real_switch_to, real_running_r, real_close_r, real_tl_r = ctl.switch_to, pd.running, pd.close, pd.trip_list
    running_r = [False]

    async def fake_switch_to(want, folder=None, mode=None):
        running_r[0] = True
        return True

    async def fake_close_r():
        running_r[0] = False
    ctl.switch_to = fake_switch_to  # type: ignore[method-assign]
    pd.running = lambda: running_r[0]  # type: ignore[method-assign]
    pd.close = fake_close_r  # type: ignore[method-assign]
    pd.trip_list = lambda folder: [{"trip": trips_mod.Trip("Bariloche", "20201101", "20201120", 3, 9),  # type: ignore[method-assign]
                                    "photos": 1, "videos": 2}]
    ov = ctl.overlay
    try:
        root = pd.roots()[0]
        sub = root / "2020"
        await ctl.menu_open()
        ctl._menu_act_sel = 0
        ctl._picker_stack = [(None, 0), (root, 3)]
        ctl._menu_open = True
        await ctl._picker_show("fotos", sub, 0)
        await ctl._menu_switch({"id": "fotos", "name": "Fotos", "folder": str(sub), "mode": None})
        check(ctl._return_to and ctl._return_to[1]["mode"] == "folders", f"al abrir, se anota de dónde: {ctl._return_to}")
        await ctl.a_close("fotos")
        check(ctl._menu_open and ctl._menu_mode == "folders" and ctl._picker_path == sub
              and ctl._picker_stack == [(None, 0), (root, 3)], f"■: vuelve a la carpeta desde la que se abrió: {ov.title}")
        await ctl.trips_open(root)
        await ctl.a_menu("down")
        await ctl._menu_switch({"id": "fotos", "name": "Fotos", "folder": str(root), "mode": "filter:days=20201101..20201120"})
        # Encima de la presentación (3, 4, 6, 7): no cambia adónde se vuelve
        ctl._menu_mode, ctl._dates = "dates", {"over_show": True, "root": root}
        await ctl._menu_switch({"id": "fotos", "name": "Fotos", "folder": str(root), "mode": "filter:date=2020"})
        await ctl.a_close("fotos")
        check(ctl._menu_open and ctl._menu_mode == "trips" and ov.title.startswith("Fotos · Viajes"),
              f"■ después de abrir un viaje (y cambiar las fechas con 3 encima): vuelve a Viajes: {ov.title}")
        await ctl.a_menu("back")
        check(ctl._menu_mode == "folders" and ctl._picker_path == sub, "y Atrás desde ahí, a Carpetas como antes")
        await ctl.menu_open(2)
        await ctl._menu_switch({"id": "fotos", "name": "Fotos"})
        await ctl.a_close("fotos")
        check(ctl._menu_mode == "activities" and ctl._menu_sel == 2, "desde el menú de actividades: vuelve a él, en la misma fila")
        check(ctl.cfg.action_for("menu", parse_key("FORWARD"))[0] == "menu:zoom_in"
              and ctl.cfg.action_for("menu", parse_key("BACKWARD"))[0] == "menu:zoom_out",
              "Canal ± del control Philips (llegan como ⏭ ⏮): en el mapa acercan y alejan")
        # En todas las pantallas: el Philips manda Canal ± como ⏭ ⏮, así que tienen que hacer lo mismo.
        odd = []
        for ctx_ in ctl.cfg.bindings:
            if ctx_ in ("player", "navegador_text"):  # Netflix: ⏭ = saltar, ⏮ = −10 s · escribiendo: ⏮ borra
                continue
            for ch, fw in (("CHANNEL_UP", "FORWARD"), ("CHANNEL_DOWN", "BACKWARD")):
                a1 = ctl.cfg.action_for(ctx_, parse_key(ch))
                a2 = ctl.cfg.action_for(ctx_, parse_key(fw))
                if a1 and (a2 is None or a2[0] != a1[0]):
                    odd.append((ctx_, ch, a1[0], a2 and a2[0]))
        check(not odd, f"Canal ± y ⏭ ⏮ hacen lo mismo en todas las pantallas (salvo Netflix): {odd}")
        # Canal ± en una lista del menú: de a una página
        await ctl.menu_close()
        ctl._menu_open = True
        await ctl._picker_show("fotos", root, 0)
        n_items = len(ctl._menu_items)
        await ctl.a_menu("zoom_out")
        sel_down = ctl._menu_sel
        await ctl.a_menu("zoom_in")
        check(sel_down == min(n_items - 1, 8) and ctl._menu_sel == 0,
              f"en una lista, Canal − baja una página y Canal + sube (sin dar la vuelta): {sel_down} de {n_items}")
    finally:
        ctl.switch_to = real_switch_to  # type: ignore[method-assign]
        pd.running, pd.close, pd.trip_list = real_running_r, real_close_r, real_tl_r  # type: ignore[method-assign]
        ctl.activities["fotos"] = real_fotos_r
        await ctl.menu_close()
        ctl._return_to = None

    print("Fotos: instalación de cero (sin índice de la búsqueda ni base de caras)")
    from tele_cec.apps import faceindex as fi0, faces as fc0, photoindex as pi0, photosearch as ps0
    import importlib.util as ilu0
    import numpy as np2_0
    z = tmp / "de-cero"
    zs, zf, zp = z / "buscador", z / "caras", z / "fotos"
    for d_ in (zs / "venv" / "bin", zs / "traductor", zs / "clip-texto", zs / "clip-imagen", zf / "venv" / "bin",
               zf / "modelos", zp):
        d_.mkdir(parents=True)
    for f_ in (zs / "venv" / "bin" / "python", zf / "venv" / "bin" / "python", zf / "modelos" / "yunet.onnx",
               zf / "modelos" / "sface.onnx", zp / "a.jpg", zp / "b.jpg"):
        f_.write_bytes(b"x")
    s0 = ps0.PhotoSearch(zs)
    check(s0.installed() and s0.missing() == [], "con el Python y los modelos, se puede buscar aunque no haya índice")
    (zs / "traductor").rmdir()
    check(not s0.installed() and s0.missing() == ["traductor"], f"sin un modelo, no; y se dice cuál: {s0.missing()}")
    (zs / "traductor").mkdir()
    i0 = pi0.PhotoIndexer(zs)
    check(i0.worker_ready() and i0.plan([str(zp / "a.jpg"), str(zp / "b.jpg")], [str(zp)])
          and sorted(i0.add) == [str(zp / "a.jpg"), str(zp / "b.jpg")],
          f"el indexador de la búsqueda empieza de cero si no hay índice: {i0.add}")
    spec0 = ilu0.spec_from_file_location("psw0", ps0.WORKER)
    psw0 = ilu0.module_from_spec(spec0)
    spec0.loader.exec_module(psw0)  # type: ignore[union-attr]
    ix0 = psw0.Index(str(zs))
    ix0.load()
    check(ix0.top(np2_0.ones(512, np2_0.float32), 10) == [], "buscar con el índice vacío no falla: no da nada")
    db0 = fc0.FaceDB(zf, str(zp))
    fx0 = fi0.FaceIndexer(zf, str(zp), [])
    check(fx0.worker_ready() and fx0.missing() == [] and not db0.available()
          and not fx0.plan([str(zp / "a.jpg")], [str(zp)]),
          "con el Python y los modelos el indexador de caras está listo, aunque falte la base")
    db0.create()
    tabs0 = {r[0] for r in db0._c().execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    check(db0.available() and db0.people() == [] and {"archivos", "caras", "personas", "grupos", "noes",
                                                      "revisados", "retratos"} <= tabs0,
          f"la base nueva tiene todas las tablas, vacías: {sorted(tabs0)}")
    (zf / fi0.STAMP_FILE).unlink(missing_ok=True)
    check(fx0.plan([str(zp / "a.jpg"), str(zp / "b.jpg")], [str(zp)]) and len(fx0.add) == 2,
          f"y el indexador de caras planea todas las fotos: {fx0.add}")
    db0.close()
    (zf / "modelos" / "sface.onnx").unlink()
    check(not fx0.worker_ready() and fx0.missing() == ["modelos/sface.onnx"], f"sin un modelo, no: {fx0.missing()}")

    from tele_cec.apps.photos import PhotosActivity as PA0
    r0 = [PA0({"folders": fl, **({"faces_root": fr} if fr else {})}).faces_root() for fl, fr in (
        (["/mnt/fotosRemotas", "/media/*/*", "~/Imágenes"], ""), (["/media/*/*", "~/Imágenes"], ""),
        (["/media/*/*"], "/otra"))]
    check(r0 == ["/mnt/fotosRemotas", str(Path.home() / "Imágenes"), "/otra"],
          f"las caras son de la primera carpeta de Fotos sin comodines (o de faces_root): {r0}")
    pa0 = PA0({"folders": ["/media/*/*", "/col"]})
    ic0 = pa0.in_collection(["/col/a.jpg", "/colx/b.jpg", "/media/u/p/c.jpg", "/col/sub/d.mp4"])
    check(ic0 == ["/col/a.jpg", "/col/sub/d.mp4"],
          f"solo la colección se indexa, tiene caras y se le lee el lugar de fondo: {ic0}")
    seen0: list = []
    pa0.roots = lambda: [Path("/media/u/p"), Path("/col")]  # type: ignore[method-assign]
    pa0.list_file = lambda r: tmp / f"lista-{r.name}.lst"  # type: ignore[method-assign]
    (tmp / "lista-p.lst").write_text("/media/u/p/c.jpg\n", encoding="utf-8")
    (tmp / "lista-col.lst").write_text("/col/a.jpg\n", encoding="utf-8")
    pa0.indexer.plan = lambda listed, roots, keep=None: seen0.append((listed, roots, keep)) or False  # type: ignore
    pa0.plan_index()
    check(seen0 == [(["/col/a.jpg"], ["/col"], "/col")],
          f"el índice de la búsqueda no mira el pendrive, y saca lo de afuera de la colección: {seen0}")
    pa1 = PA0({"folders": ["/media/*/*", "/col"], "index_scope": "todas"})
    check(pa1.in_collection(["/col/a.jpg", "/media/u/p/c.jpg"]) == ["/col/a.jpg", "/media/u/p/c.jpg"]
          and pa1.places_in("/media/u/p") and not pa0.places_in("/media/u/p"),
          "con index_scope = \"todas\", el índice y los lugares son de todas las carpetas")
    seen0.clear()
    pa1.roots, pa1.list_file = pa0.roots, pa0.list_file  # type: ignore[method-assign]
    pa1.indexer.plan = pa0.indexer.plan  # type: ignore[method-assign]
    pa1.plan_index()
    check(seen0 == [(["/media/u/p/c.jpg", "/col/a.jpg"], ["/media/u/p", "/col"], None)],
          f"y el índice planea todas, sin sacar nada: {seen0}")
    check([pa0.heavy_in(x) for x in ("/col", "/col/sub", "/", "/colx", "/media/u/p")] == [True, True, True, False, False]
          and not pa0.places_in("/colx") and not pa0.faces_in("/colx") and not pa1.faces_in("/media/u/p"),
          "Texto, personas y lugar: solo en la colección (o en una carpeta que la contiene)")
    from tele_cec.controller.menu import _filter_item as fi0, _trips_item as ti0
    check(ti0(pa0, Path("/media/u/p")) is None and ti0(pa0, Path("/col")) is not None
          and fi0(pa0, Path("/media/u/p"))["sub"] == "Fechas, fotos o videos y el orden"
          and fi0(pa0, Path("/media/u/p"))["name"] == "Filtrar" and fi0(pa0, Path("/col"))["name"] == "Buscar y filtrar",
          f"en el pendrive no hay Viajes y es solo «Filtrar» (fechas): {fi0(pa0, Path('/media/u/p'))}")
    from tele_cec.apps.photoplaces import PhotoPlaces as PP0
    pp0 = PP0(tmp / "lugares-prueba.json")
    pp0._load().update({"/col/a.jpg": [1.0, 2.0], "/media/u/p/c.jpg": [3.0, 4.0], "/colx/d.jpg": 0})
    n0 = pp0.prune(lambda f: f.startswith("/col/"))
    check(n0 == 2 and set(PP0(tmp / "lugares-prueba.json")._load()) == {"/col/a.jpg"},
          f"las ubicaciones guardadas de afuera de la colección se sacan: {n0}")

    print("Fotos: el índice de la búsqueda, al día de fondo")
    from tele_cec.apps import photoindex as pix_mod, photoindex_store as pst
    import numpy as np2
    idir = tmp / "indice-prueba"
    idir.mkdir()
    v = lambda k: np2.eye(512, dtype=np2.float16)[k]  # noqa: E731
    np2.save(idir / "indice.npy", np2.stack([v(0), v(1), v(2)]))
    (idir / "rutas.txt").write_text("/f/a.jpg\n/f/b.jpg\n/f/vid.mp4\n")
    stq = pst.Store(str(idir))
    stq.read()
    stq.add("/f/c.jpg", [v(3)])
    stq.remove({"/f/b.jpg"})
    stq.save_new()
    st2 = pst.Store(str(idir))
    st2.read()
    m2, p2 = st2.matrix()
    check(p2 == ["/f/a.jpg", "/f/vid.mp4", "/f/c.jpg"] and m2.shape == (3, 512) and float(m2[2][3]) == 1.0
          and pst.indexed_paths(str(idir)) == {"/f/a.jpg", "/f/vid.mp4", "/f/c.jpg"}
          and not (idir / "indice.npy").stat().st_size > 10_000_000,
          f"lo nuevo y lo borrado van aparte (la base no se reescribe): {p2}")
    st2.compact()
    st3 = pst.Store(str(idir))
    st3.read()
    check(st3.matrix()[1] == p2 and not (idir / "nuevos.txt").exists() and not (idir / "borrados.txt").exists()
          and st3.base_paths == p2 and st3.base.shape == (3, 512), "al terminar: se junta todo en la base")
    (idir / "nuevos.txt").write_text("/f/x.jpg\n")  # a medio escribir: rutas sin sus filas
    try:
        pst.Store(str(idir)).read()
        half = False
    except ValueError:
        half = True
    (idir / "nuevos.txt").unlink()
    check(half, "si se está escribiendo (filas ≠ rutas), quien lee se da cuenta (y sigue con el de antes)")
    (idir / "nuevos.txt").write_text("/f/x.jpg\n/f/y.jpg\n")  # lo cortaron entre nuevos.txt y nuevos.npy
    np2.save(idir / "nuevos.npy", np2.stack([v(5)]))
    stt = pst.Store(str(idir))
    stt.read(tolerant=True)
    check(stt.new_paths == ["/f/x.jpg"] and len(stt.new_rows) == 1,
          "el indexador, al seguir después de un corte justo guardando: se queda con lo completo")
    (idir / "nuevos.txt").unlink()
    (idir / "nuevos.npy").unlink()
    # Qué hay que hacer
    fdir = tmp / "fotos-ix"
    (fdir / "2026").mkdir(parents=True)
    for n_ in ("a.jpg", "nueva.jpg", "otra.png", "foto.heic"):
        (fdir / "2026" / n_).write_bytes(b"x")
    (fdir / "celu").mkdir()
    (fdir / "celu" / "c.jpg").write_bytes(b"x")
    a_, nueva, otra = (str(fdir / "2026" / n_) for n_ in ("a.jpg", "nueva.jpg", "otra.png"))
    np2.save(idir / "indice.npy", np2.stack([v(0), v(1)]))
    (idir / "rutas.txt").write_text(f"{a_}\n{fdir}/2026/ya-no-esta.jpg\n")
    ix = pix_mod.PhotoIndexer(idir, skip=[str(fdir / "celu")])
    listed = [a_, nueva, otra, str(fdir / "2026" / "foto.heic"), str(fdir / "celu" / "c.jpg")]
    check(ix.plan(listed, [str(fdir)]) and ix.add == [otra, nueva] and ix.remove == [f"{fdir}/2026/ya-no-esta.jpg"]
          and ix.indexed == 2 and "faltan 2" in ix.status_text(),
          f"faltan las nuevas (no HEIC, no lo salteado); sobra la que ya no existe: {ix.add} {ix.remove}")
    meta = json.loads((idir / "indexado.json").read_text())
    check(a_ in meta and meta[""] > 0, "las que ya estaban se anotan (tamaño y fecha) para ver si cambian")
    (fdir / "2026" / "a.jpg").write_bytes(b"cambiada")
    ix.plan(listed, [str(fdir)])
    check(a_ not in ix.add, "revisar si cambiaron: como mucho una vez por día")
    meta[""] = 0
    (idir / "indexado.json").write_text(json.dumps(meta))
    ix.plan(listed, [str(fdir)])
    check(a_ in ix.add, f"una que cambió se vuelve a hacer: {ix.add}")
    meta2 = json.loads((idir / "indexado.json").read_text())
    meta2["/pendrive/x.jpg"] = [1, 2]
    (idir / "indexado.json").write_text(json.dumps(meta2))
    (idir / "rutas.txt").write_text(f"{a_}\n/pendrive/x.jpg\n")
    ix.plan(listed, [str(fdir)], keep=str(fdir))
    check(ix.remove == ["/pendrive/x.jpg"] and "/pendrive/x.jpg" not in json.loads((idir / "indexado.json").read_text()),
          f"lo de afuera de la colección se saca del índice, aunque exista: {ix.remove}")
    (idir / "rutas.txt").write_text(f"{a_}\n{fdir}/2026/ya-no-esta.jpg\n")
    # El indexador (uno de mentira, sin torch): avisa lo hecho y se puede cortar
    fake_ix = tmp / "fake_indexer.py"
    fake_ix.write_text(
        "import json, sys, signal, time\n"
        "stop = []\n"
        "signal.signal(signal.SIGTERM, lambda *a: stop.append(1))\n"
        "job = json.load(open(sys.argv[2]))\n"
        "print(json.dumps({'ready': True}), flush=True)\n"
        "print(json.dumps({'check': '/f/a.jpg', 'cos': 0.5}), flush=True)\n"
        "add = job['add']\n"
        "print(json.dumps({'saved': 1, 'total': len(add), 'ok': add[:1], 'failed': []}), flush=True)\n"
        "while not stop: time.sleep(0.05)\n"
        "print(json.dumps({'saved': -1, 'total': len(add), 'ok': [], 'failed': add[1:2]}), flush=True)\n"
        "print(json.dumps({'stopped': True}), flush=True)\n")
    (idir / "venv/bin").mkdir(parents=True)
    (idir / "venv/bin/python").symlink_to(sys.executable)
    (idir / "clip-imagen").mkdir()
    real_ixw = pix_mod.WORKER
    pix_mod.WORKER = fake_ix
    try:
        todo = list(ix.add)
        check(await ix.start() and ix.running(), "arranca con algo para hacer")
        for _ in range(100):
            if ix.add != todo:
                break
            await asyncio.sleep(0.05)
        await ix.stop()
        await asyncio.sleep(0.1)
        meta = json.loads((idir / "indexado.json").read_text())
        failed_ix = json.loads((idir / "fallidos.json").read_text())
        check(not ix.running() and todo[0] not in ix.add and todo[0] in meta and todo[1] in failed_ix
              and "/f/a.jpg" in ix.add,
              f"lo hecho queda anotado, lo que falló no se reintenta enseguida, la que no coincidió se rehace: {ix.add}")
        # Una tecla lo corta en el acto (con todo su grupo), sin esperar a que termine lo que estaba haciendo
        real_fotos_k = ctl.activities["fotos"]
        fk = activities_mod.PhotosActivity({"folders": [str(fdir)]})
        fk.indexer = ix
        ctl.activities["fotos"] = fk
        ix.on_change = ctl.index_badge_changed
        try:
            await ctl.menu_open(group=None)
            fila = next((i for i, it in enumerate(ctl._menu_items) if it["id"] == "fotos"
                         or "fotos" in ctl._menu_groups().get(it.get("group") or "", {}).get("items", [])), -1)
            check(fila >= 0 and not ctl._menu_items[fila].get("badge"), "sin indexar: la fila de Fotos sin cartelito")
            check(await ix.start(), "vuelve a arrancar")
            for _ in range(100):
                if ix.progress[0]:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.05)
            badge_on = [x for x in log if x.startswith(f"ov:badge:{fila}:indexando")]
            check(badge_on and ix.badge_text().startswith("indexando ") and ix.badge_text().endswith(" %"),
                  f"mientras indexa, la fila de Fotos del menú lo dice: {badge_on[-1:]} ({ix.badge_text()!r})")
            await ctl.menu_open(group=None)
            check(ctl._menu_items[fila].get("badge", "").startswith("indexando"),
                  "al volver a armar el menú también lo dice")
            t_kill = time.monotonic()
            ctl.used()
            for _ in range(100):
                if not ix.running():
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.1)
            check(not ix.running() and time.monotonic() - t_kill < 1.5,
                  f"una tecla lo corta en el acto ({time.monotonic() - t_kill:.2f} s)")
            check(log[-1:] == [f"ov:badge:{fila}:"] or f"ov:badge:{fila}:" in log[-5:],
                  f"al cortarse, el cartelito se va: {[x for x in log if 'badge' in x][-2:]}")
            # Al volver del reposo: cuántas se agregaron mientras tanto (y cuántas faltan), o nada si no hubo
            await ctl.menu_close()
            await ctl.sleep_apps()
            check(ctl._index_wake_note() == "", "sin nada indexado en reposo: no hay aviso")
            await ctl.sleep_apps()
            ix.added_total += 1234
            pend = list(ix.add)
            ix.add = [f"/f/p{k}.jpg" for k in range(600)]
            del log[:]
            await ctl.restore({})
            note = [x for x in log if x.startswith("ov:toast:Índice de fotos")]
            check(note == ["ov:toast:Índice de fotos: se agregaron 1.234 mientras estaba en reposo · faltan 600"],
                  f"al volver del reposo, el aviso de lo que se indexó: {note}")
            await ctl.sleep_apps()
            ix.added_total += 5
            ix.add = []
            check(ctl._index_wake_note().endswith("se agregaron 5 mientras estaba en reposo · al día"),
                  "si terminó: «al día»")
            check(ctl._index_wake_note() == "", "el aviso sale una sola vez")
            ix.add = pend
        finally:
            ix.on_change = None
            await ctl.menu_close()
            ctl.activities["fotos"] = real_fotos_k
    finally:
        pix_mod.WORKER = real_ixw
        await ix.stop()
    # Cuándo: solo con nada abierto y sin tocar el control (o en reposo)
    pw = ctl.power
    real_pw = (pw.asleep, pw.entering, pw.last_activity)
    real_no = ctl.nothing_open
    try:
        pw.asleep, pw.entering = False, False
        pw.last_activity = time.monotonic()
        ctl.nothing_open = lambda: True  # type: ignore[method-assign]
        recent = ctl._index_idle()
        pw.last_activity = time.monotonic() - 3600
        quiet = ctl._index_idle()
        ctl.nothing_open = lambda: False  # type: ignore[method-assign]
        busy = ctl._index_idle()
        pw.asleep = True
        asleep_ok = ctl._index_idle()
        pw.asleep, pw.entering = False, True
        entering = ctl._index_idle()
    finally:
        pw.asleep, pw.entering, pw.last_activity = real_pw
        ctl.nothing_open = real_no  # type: ignore[method-assign]
    check(not recent and quiet and not busy and asleep_ok and entering,
          "indexa solo sin nadie usando la TV: nada abierto y 10 min sin teclas, o en reposo (también entrando: no se "
          "corta para volver a empezar); nunca con algo abierto")

    print("Música: temas elegidos desde el celular")
    sargs2 = activities_mod.MusicActivity({"shuffle": True}).default_args(usb, tmp / "m.lst", 2)
    check("--playlist-start=2" in sargs2 and "--shuffle" not in sargs2,
          f"temas elegidos: en ese orden (aunque Música mezcle), desde el elegido: {sargs2}")
    from tele_cec.apps import player as player_mod
    mu = activities_mod.MusicActivity({"folders": [str(tmp / "musica")]})
    mu.mpv.socket_path = tmp / "cache" / "musica-mpv.sock"   # no tocar el de verdad
    spawned: list = []

    async def fake_spawn(argv):
        spawned.append(argv)
        return True

    async def fake_ready(timeout=10.0):
        return True
    mu.spawn, mu.mpv.ready = fake_spawn, fake_ready
    orig_log_dir = player_mod.LOG_DIR
    player_mod.LOG_DIR = tmp / "cache"
    try:
        chosen = [str(mdir / "2 - Dos.flac"), str(mdir / "1 - Uno.ogg")]
        mu.want_files = (chosen, 1)
        ok = await mu.open()
        lst = Path(next(a for a in spawned[-1] if a.startswith("--playlist=")).split("=", 1)[1])
        check(ok and lst.read_text().splitlines() == chosen and "--playlist-start=1" in spawned[-1]
              and mu.want_files is None and mu.current_folder == mdir,
              f"abre Música con esos temas (no la carpeta entera), desde el segundo: {spawned[-1]}")
        vi = activities_mod.VideosActivity({"folders": [str(mdir)]})
        vi.mpv.socket_path = tmp / "cache" / "videos-mpv.sock"
        vi.spawn, vi.mpv.ready = fake_spawn, fake_ready
        (mdir / "peli.mkv").write_bytes(b"")
        ok = await vi.open(mdir / "peli.mkv")
        lst = Path(next(a for a in spawned[-1] if a.startswith("--playlist=")).split("=", 1)[1])
        check(ok and lst.read_text().splitlines() == [str(mdir / "peli.mkv")] and vi.current_folder == mdir,
              f"Videos con un archivo elegido: solo ese (no la carpeta): {lst.read_text().splitlines()}")
        (mdir / "peli.mkv").unlink()
        mu2 = activities_mod.MusicActivity({"folders": [str(mdir)]})
        mu2.mpv.socket_path = tmp / "cache" / "musica2-mpv.sock"
        mu2.spawn, mu2.mpv.ready = fake_spawn, fake_ready
        ok = await mu2.open(mdir / "2 - Dos.flac")
        lst = Path(next(a for a in spawned[-1] if a.startswith("--playlist=")).split("=", 1)[1])
        names_ = [Path(x).name for x in lst.read_text().splitlines()]
        check(ok and names_[:3] == ["1 - Uno.ogg", "2 - Dos.flac", "10 - Diez.mp3"]
              and f"--playlist-start={names_.index('2 - Dos.flac')}" in spawned[-1],
              f"Música con un tema elegido: desde ese, con los demás de la carpeta: {names_} {spawned[-1][-2:]}")
        sent: list = []

        async def fake_cmd(*args, timeout=3.0):
            sent.append(args)
            return True, None
        mu.mpv.command = fake_cmd
        ok = await mu.play_files([str(mdir / "10 - Diez.mp3"), str(mdir / "1 - Uno.ogg")], 5)
        check(ok and ("set_property", "options/playlist-start", 1) in sent
              and sent.index(("set_property", "options/playlist-start", 1)) < next(
                  i for i, c in enumerate(sent) if c[0] == "loadlist")
              and ("set_property", "options/playlist-start", "auto") in sent
              and ("set_property", "pause", False) in sent and ("set_property", "options/shuffle", False) in sent,
              f"ya abierta: cambia la lista y arranca en el elegido (sin pasarse del último), sin pausa: {sent}")
        props: dict = {"shuffle": False, "loop-file": False, "loop-playlist": False, "playlist-count": 2}

        async def fake_cmd2(*args, timeout=3.0):
            sent.append(args)
            if args[0] == "get_property":
                return True, props.get(args[1])
            if args[0] == "set_property":
                props[args[1]] = args[2]
            return True, None
        mu.mpv.command = fake_cmd2
        mu.osd = lambda *a: asyncio.sleep(0)  # type: ignore[method-assign]
        sent.clear()
        ok = await mu.play_files([str(mdir / "10 - Diez.mp3"), str(mdir / "1 - Uno.ogg")], 1, shuffle=True)
        loads = [i for i, c in enumerate(sent) if c[0] == "loadlist"]
        mixes = [i for i, c in enumerate(sent) if c == ("playlist-shuffle",)]
        check(ok and loads and mixes and loads[0] < mixes[0] and props["shuffle"] is True,
              f"«Mezclar» desde el celular: la lista en orden y después mpv mezcla los demás (aleatorio prendido): {sent}")
        sent.clear()
        on = await mu.toggle_shuffle()
        check(on is False and ("playlist-unshuffle",) in sent and props["shuffle"] is False,
              f"aleatorio otra vez: vuelve al orden (y lo anota para la barra y el celular): {sent}")
        on = await mu.toggle_shuffle()
        check(on and ("playlist-shuffle",) in sent and props["shuffle"] is True, "y de nuevo mezcla")
        got = [await mu.cycle_loop() for _ in range(3)]
        check(got == ["playlist", "track", "none"] and props["loop-file"] == "no" and props["loop-playlist"] == "no",
              f"repetir: la lista → el tema → nada: {got} {props}")
        props["loop-playlist"] = "inf"
        check(await mu.cycle_loop() == "track" and props["loop-file"] == "inf" and props["loop-playlist"] == "no",
              "si el celular puso «repetir la lista», el verde sigue desde ahí: el tema")
        mu.mpv.command = fake_cmd
        sent.clear()
        await mu.enqueue("/x/tema.mp3", True)
        await mu.enqueue("/x/otro.mp3", False)
        check(sent == [("loadfile", "/x/tema.mp3", "insert-next"), ("loadfile", "/x/otro.mp3", "append")],
              f"a la cola: después del actual o al final: {sent}")
    finally:
        player_mod.LOG_DIR = orig_log_dir

    print("Música: la biblioteca (artistas, discos, temas)")
    from tele_cec.apps import library as library_mod
    check(library_mod.from_path("/m/Charly García/Clics Modernos/1-02 Nos Siguen Pegando Abajo.m4a", "/m")
          == {"title": "Nos Siguen Pegando Abajo", "artist": "Charly García", "album": "Clics Modernos",
              "album_artist": "Charly García", "track": 2, "disc": 1}, "sin etiquetas: de las carpetas (disco-número)")
    check(library_mod.from_path("/m/suelto.mp3", "/m")["title"] == "suelto", "un tema suelto: el nombre del archivo")
    check(library_mod.fold("Andrés CALAMARO") == "andres calamaro", "buscar sin tildes ni mayúsculas")
    lroot = tmp / "biblio"
    tags = {"Comp/Rock 90/01 Uno.mp3": {"title": "Uno", "artist": "Banda A", "album": "Rock 90", "track": 1},
            "Comp/Rock 90/02 Dos.mp3": {"title": "Dos", "artist": "Banda B", "album": "Rock 90", "track": 2},
            "The Beatles/Help/03 Help.mp3": {"title": "Help!", "artist": "The Beatles", "album": "Help!",
                                             "album_artist": "The Beatles", "track": 3, "dur": 140.2},
            "Abel Pintos/Sueño Dorado/01 Aquí te espero.mp3": {}}
    for rel in tags:
        (lroot / rel).parent.mkdir(parents=True, exist_ok=True)
        (lroot / rel).write_bytes(b"")
    reads: list = []
    orig_read = library_mod.read_tags

    def fake_read(path):
        reads.append(path)
        return dict(tags[os.path.relpath(path, lroot)])
    library_mod.read_tags = fake_read
    try:
        lib = library_mod.MusicLibrary(lambda: [lroot], tmp / "cache" / "indice.json")
        lib.refresh()
        check([a.name for a in lib.artists.values()] == ["Abel Pintos", "The Beatles", "Varios"],
              f"artistas en orden («The Beatles» con la B), un disco de varios al final: {list(lib.artists.values())}")
        beatles = next(a for a in lib.artists.values() if a.name == "The Beatles")
        check(beatles.albums[0].title == "Help!" and beatles.songs[0].dur == 140.2, "las etiquetas mandan")
        n = len(reads)
        lib.refresh()
        check(len(reads) == n, "otra vez enseguida: no vuelve a recorrer la carpeta")
        lib2 = library_mod.MusicLibrary(lambda: [lroot], tmp / "cache" / "indice.json")
        lib2.refresh()
        check(len(reads) == n and len(lib2.songs) == 4, "con el índice guardado: no vuelve a leer las etiquetas")
        (lroot / "Abel Pintos/Sueño Dorado/01 Aquí te espero.mp3").write_bytes(b"x")
        lib2.refresh(force=True)
        check(len(reads) == n + 1, "un archivo que cambió: solo ese se lee de nuevo")
    finally:
        library_mod.read_tags = orig_read

    print("Aviso de emparejamiento del panel del escritorio")
    from tele_cec.system import audio as audio_mod2
    from tele_cec.system import desktop as desktop_mod

    class Node:
        def __init__(self, role, name="", children=(), showing=True, on_click=None):
            self.role, self.name, self.children, self.showing, self.on_click = role, name, list(children), showing, on_click

        def get_child_count(self):
            return len(self.children)

        def get_child_at_index(self, i):
            return self.children[i]

        def get_role_name(self):
            return self.role

        def get_name(self):
            return self.name

        def get_state_set(self):
            node = self

            class States:
                def contains(self, s):
                    return node.showing
            return States()

        def get_action_iface(self):
            node = self

            class Act:
                def get_n_actions(self):
                    return 1 if node.on_click else 0

                def do_action(self, i):
                    node.on_click(node)
                    return True
            return Act()

    clicked: list[str] = []

    def click(n):
        clicked.append(n.name)

    def pair_dialog(*body):
        return Node("frame", "Pairing...", [Node("filler", "", body)])

    notice = pair_dialog(Node("label", "Connection successful"), Node("text", showing=False),
                         Node("filler", "", [Node("button", "Cancel", showing=False, on_click=click),
                                             Node("button", "OK", on_click=click)]))
    asks = pair_dialog(Node("label", "Please confirm that 'X' is showing the code '123456' to pair"),
                       Node("filler", "", [Node("button", "Cancel", on_click=click),
                                           Node("button", "OK", on_click=click)]))
    other = Node("frame", "Add New Device", [Node("button", "OK", on_click=click)])
    bar = Node("frame", "", [Node("button", "Menú", on_click=click)])
    desk = Node("desktop", "", [Node("application", "high-tide", [Node("frame", "Pairing...", [
        Node("button", "OK", on_click=click)])]), Node("application", "wf-panel-pi", [bar, other, asks, notice])])

    class FakeAtspi:
        class StateType:
            SHOWING = "showing"

        @staticmethod
        def get_desktop(i):
            return desk

    real_atspi = desktop_mod._atspi
    desktop_mod._atspi = lambda: FakeAtspi  # type: ignore[assignment]
    closed = desktop_mod.close_pairing_notices()
    check(clicked == ["OK"] and closed == ["Connection successful"],
          f"cierra solo el aviso del panel que tiene únicamente OK: {clicked} {closed}")
    desktop_mod._atspi = lambda: None  # type: ignore[assignment]
    check(desktop_mod.close_pairing_notices() == [], "sin accesibilidad no hace nada")
    desktop_mod._atspi = real_atspi  # type: ignore[assignment]

    closer_log: list[str] = []

    class FakeCloser:
        def start(self):
            closer_log.append("start")

        def finish(self, grace=8.0):
            closer_log.append("finish")

    async def fail_pair(o, timeout=25.0):
        closer_log.append("pair")
        return False, "no"

    real_closer, real_pair = desktop_mod.PairingNoticeCloser, audio_mod2.pair
    desktop_mod.PairingNoticeCloser = FakeCloser  # type: ignore[assignment,misc]
    audio_mod2.pair = fail_pair  # type: ignore[assignment]
    try:
        r = await audio_mod2.select(audio_mod2.Output("Auriculares BT", "bluetooth", mac="AA:BB:CC:DD:EE:01", paired=False))
        check(r == (False, "no") and closer_log == ["start", "pair", "finish"],
              f"al emparejar se vigilan los avisos del panel (y se suelta aunque falle): {closer_log}")
        closer_log.clear()
        await audio_mod2.select(audio_mod2.Output("TV (HDMI)", "hdmi", None))
        check(closer_log == [], "cambiar a una salida ya emparejada no vigila nada")
    finally:
        desktop_mod.PairingNoticeCloser = real_closer  # type: ignore[misc]
        audio_mod2.pair = real_pair  # type: ignore[assignment]

    print("Pasar el sonido a la TV desconecta el Bluetooth")
    real = (audio_mod2.list_outputs, audio_mod2.run_cmd)
    cmds: list[str] = []
    speaker_on = [True]

    async def fake_run(cmd, timeout=5.0):
        cmds.append(" ".join(cmd))
        if cmd[:2] == ["bluetoothctl", "disconnect"]:
            speaker_on[0] = False
        return 0, ""
    tv = audio_mod2.Output("TV (HDMI)", "hdmi", 55)
    try:
        audio_mod2.run_cmd = fake_run
        audio_mod2.list_outputs = lambda: [tv, audio_mod2.Output("Auriculares BT", "bluetooth", 77 if speaker_on[0] else None,
                                                                 mac="AA:BB:CC:DD:EE:01")]
        r = await audio_mod2.select(tv)
        check(r[0] and cmds == ["wpctl set-default 55", "bluetoothctl disconnect AA:BB:CC:DD:EE:01"],
              f"elegir la TV: el sonido pasa a la TV y el parlante se desconecta: {cmds}")
        cmds.clear()
        r = await audio_mod2.select(tv)
        check(r[0] and cmds == ["wpctl set-default 55"], f"con el parlante ya desconectado, no hace nada más: {cmds}")
        cmds.clear()
        speaker_on[0] = True
        r = await audio_mod2.select(audio_mod2.Output("Auriculares BT", "bluetooth", 77, mac="AA:BB:CC:DD:EE:01"))
        check(r[0] and cmds == ["wpctl set-default 77"], f"elegir el parlante no desconecta nada: {cmds}")
    finally:
        audio_mod2.list_outputs, audio_mod2.run_cmd = real

    print("Radio")
    from tele_cec.apps import radio as radio_mod
    real_radio_dir = radio_mod.LOG_DIR
    radio_mod.LOG_DIR = tmp / "cache-radio"   # la última radio y la lista: no tocar las de verdad
    try:
        r0 = ctl.activities.get("radio")
        check(isinstance(r0, activities_mod.RadioActivity) and r0.stations == []
              and r0.context == "radio" and r0.audio_only,
              f"no viene con ninguna radio (se ponen en config.toml): {getattr(r0, 'stations', None)}")
        check(r0.source() == ("Sin radios: se agregan en la configuración", False)
              and activities_mod.RadioActivity({"stations": [{"name": "Radio Uno", "url": "https://a.example/x"}]})
              .source() == ("Radio Uno", True), "en el menú: las radios (o que no hay)")
        two = {"stations": [{"name": "Radio Uno", "url": "https://a.example/320.mp3"},
                            "https://otra.example:8000/stream", {"name": "sin url"}]}
        radio = activities_mod.RadioActivity(two)
        check([s["name"] for s in radio.stations] == ["Radio Uno", "otra.example:8000"],
              f"una dirección sola sirve (el nombre sale de la dirección); sin url, se saltea: {radio.stations}")
        check(radio.playlist_text() == "#EXTM3U\n#EXTINF:-1,Radio Uno\nhttps://a.example/320.mp3\n"
              "#EXTINF:-1,otra.example:8000\nhttps://otra.example:8000/stream\n", "la lista .m3u con los nombres")
        spawned: list = []

        async def radio_spawn(args, env=None):
            spawned.append(args)
            return True

        async def radio_ready(timeout=10.0):
            return True
        radio.spawn = radio_spawn  # type: ignore[method-assign]
        radio.mpv.ready = radio_ready  # type: ignore[method-assign]
        check(await radio.open() and "--playlist-start=0" in spawned[-1]
              and any(a.endswith("tele_cec_radio.lua") for a in spawned[-1])
              and "--cache-pause-initial=yes" in spawned[-1] and "--loop-playlist=inf" in spawned[-1]
              and any(a.startswith("--stream-lavf-o=reconnect=1") for a in spawned[-1])
              and any(a.startswith("--input-ipc-server=") for a in spawned[-1]),
              f"abre mpv con la lista, la pantalla de la radio, un colchón y reconexión: {spawned[-1]}")
        rcmds: list = []
        radio_state = {"pos": 0, "pause": False}

        async def radio_cmd(*a, timeout=3.0):
            rcmds.append(a)
            if a[0] == "playlist-play-index":
                radio_state["pos"] = a[1]
            return True, None

        async def radio_get(prop):
            return {"playlist-pos": radio_state["pos"], "pause": radio_state["pause"]}.get(prop)

        async def radio_set(prop, value):
            rcmds.append(("set", prop, value))
            if prop == "pause":
                radio_state["pause"] = value
            return True
        radio.mpv.command, radio.mpv.get, radio.mpv.set = radio_cmd, radio_get, radio_set  # type: ignore[method-assign]
        check(await radio.step(1) == "otra.example:8000" and radio_state["pos"] == 1
              and await radio.step(1) == "Radio Uno" and radio_state["pos"] == 0,
              "⏭: la radio siguiente (y da la vuelta)")
        await radio.step(1)
        check(radio.last_index() == 1, "se acuerda de la última que sonó")
        await radio.close()
        check(await radio.open() and "--playlist-start=1" in spawned[-1], "y la próxima vez arranca con esa")
        rcmds.clear()
        await radio.play_pause()
        check(radio_state["pause"] is True and radio._paused_at is not None, "OK: pausa")
        radio._paused_at -= radio_mod.LIVE_AGAIN_S + 1
        rcmds.clear()
        await radio.play_pause()
        check(("playlist-play-index", 1) in rcmds and radio_state["pause"] is False and radio._paused_at is None,
              f"después de una pausa larga, OK vuelve a conectar: lo que sale ahora, no lo de hace un rato: {rcmds}")
        await radio.play_pause()
        rcmds.clear()
        await radio.play_pause()
        check(not any(c[0] == "playlist-play-index" for c in rcmds) and radio_state["pause"] is False,
              "una pausa corta: sigue donde estaba")
        check(activities_mod.RadioActivity({"stations": ["https://x.example/a"]}).playlist_text().count("#EXTINF") == 1
              and await activities_mod.RadioActivity({"stations": ["https://x.example/a"]}).step(1) == "",
              "con una sola radio, ⏭ no hace nada")

        print("Radio: la tapa del disco de lo que suena (iTunes)")
        from tele_cec.apps import covers as covers_mod
        real_cover_dir, covers_mod.LOG_DIR = covers_mod.LOG_DIR, tmp / "cache-radio"
        real_fetch, real_find = covers_mod._fetch, covers_mod.find
        fetched: list[str] = []
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, "PNG")
        png = buf.getvalue()

        def fake_fetch(url):
            fetched.append(url)
            if "itunes.apple.com/search" in url:
                return json.dumps({"results": [
                    {"artistName": "Charly García", "trackName": "Demoliendo hoteles", "collectionName": "Piano bar",
                     "artworkUrl100": "https://a.example/100x100bb.jpg"}]}).encode()
            return png
        covers_mod._fetch = fake_fetch  # type: ignore[assignment]
        try:
            check(covers_mod.song_parts("Charly Garcia - Demoliendo Hoteles") == ("Charly Garcia", "Demoliendo Hoteles")
                  and covers_mod.song_parts("Soda Stereo – De música ligera") == ("Soda Stereo", "De música ligera")
                  and covers_mod.song_parts("Radio Dos FM") is None and covers_mod.song_parts("") is None,
                  "«Artista - Tema» (también con guion largo); sin guion no se busca (saldría cualquier disco)")
            check(covers_mod._similar("Charly García", "charly garcia") and covers_mod._similar("Pericos", "Los Pericos")
                  and covers_mod._similar("Charly García", "Charly Garcia feat. Fito") and not covers_mod._similar("Soda Stereo", "Gustavo Cerati"),
                  "el artista de iTunes tiene que parecerse al que mandó la emisora")
            path = covers_mod.find("Charly Garcia", "Demoliendo Hoteles")
            check(path is not None and path.is_file() and path.read_bytes() == png and path.suffix == ".png"
                  and fetched == ["https://itunes.apple.com/search?media=music&entity=song&limit=5"
                                  "&term=Charly+Garcia+Demoliendo+Hoteles", "https://a.example/600x600bb.jpg"],
                  f"busca en iTunes y baja la tapa grande a ~/.cache/tele-cec/radio-tapas: {fetched}")
            fetched.clear()
            check(covers_mod.find("charly garcía", "demoliendo hoteles") == path and not fetched,
                  "la segunda vez (sin tildes ni mayúsculas) sale de la caché, sin red")
            check(covers_mod.find("Los Pericos", "Demoliendo Hoteles") is None and len(fetched) == 1,
                  "otro artista (iTunes devuelve a Charly): no se acepta, mejor sin tapa que una equivocada")
            fetched.clear()
            check(covers_mod.find("Los Pericos", "Demoliendo Hoteles") is None and not fetched,
                  "y eso también se recuerda (no se vuelve a preguntar)")
            raw = covers_mod.raw_bgra(path, 48)
            px = raw.read_bytes() if raw else b""
            mid = (24 * 48 + 24) * 4
            check(raw is not None and len(px) == 48 * 48 * 4 and px[mid:mid + 4] == b"\x00\x00\xff\xff" and px[3] == 0,
                  f"los píxeles BGRA para mpv (overlay-add), con las puntas redondeadas: {len(px)}")
            check(covers_mod.raw_bgra(path, 48) == raw, "convertida una vez, queda")

            # la actividad: cuando cambia lo que manda la emisora, saca la tapa vieja y busca la nueva
            covers_mod.find = lambda a, t: path if a == "Charly Garcia" else None  # type: ignore[assignment]
            rcmds.clear()
            await radio._on_metadata({"icy-title": "Charly Garcia - Demoliendo Hoteles"})
            await radio._cover_task
            raw480 = covers_mod.raw_bgra(path, 480)
            check(radio.cover_path == path and raw480 is not None
                  and ("script-message-to", "tele_cec_radio", "cover", str(raw480), "480", "480") in rcmds,
                  f"otro tema: la tapa va a la pantalla de la radio (480 px): {rcmds}")
            rcmds.clear()
            await radio._on_metadata({"icy-title": "Charly Garcia - Demoliendo Hoteles"})
            check(not rcmds and radio.cover_path == path, "el mismo tema otra vez: nada")
            await radio._on_metadata({"icy-title": "Los Pericos - Runaway"})
            await radio._cover_task
            check(rcmds == [("script-message-to", "tele_cec_radio", "nocover")] and radio.cover_path is None,
                  f"un tema sin tapa: se saca la de antes y queda sin tapa: {rcmds}")
            rcmds.clear()
            await radio._on_metadata({"icy-title": "Tanda publicitaria"})
            await radio._cover_task
            check(not rcmds and radio.cover_path is None, "sin «Artista - Tema» no se busca")
            check(radio.song_of({"ICY-TITLE": " x - y "}) == "x - y" and radio.song_of(None) == "", "icy-title, como venga")
            check(not activities_mod.RadioActivity({"stations": ["https://x.example/a"], "covers": False}).covers
                  and radio.covers, "[apps.radio] covers = false lo apaga")
        finally:
            covers_mod._fetch, covers_mod.find, covers_mod.LOG_DIR = real_fetch, real_find, real_cover_dir

        # en el controlador: teclas, menú, ayuda, de fondo con las fotos
        real_radio_act = ctl.activities["radio"]
        ctl.activities["radio"] = radio
        radio.running = lambda: True  # type: ignore[method-assign]
        ctl._foreground = "radio"
        try:
            act = ctl.cfg.action_for("radio", parse_key("FORWARD"))
            check(act == ("radio:next", "radio") and ctl.cfg.action_for("radio", parse_key("NUMBER2"))[0]
                  == "radio:station:2" and ctl.cfg.action_for("radio", parse_key("UP")) is None
                  and ctl.cfg.action_for("radio", parse_key("VOLUME_UP"))[0] == "radio:volume:+",
                  f"teclas: ⏭ otra radio, 1 – 9 una de la lista, ▲ nada (Vol + el volumen): {act}")
            radio_state["pos"] = 0
            start = len(log)
            await ctl.a_radio("next")
            await ctl.a_radio("station:1")
            check("ov:toast:Radio: otra.example:8000" in log[start:] and "ov:toast:Radio: Radio Uno" in log[start:]
                  and radio_state["pos"] == 0, f"radio:next y radio:station:N, con aviso: {log[start:]}")
            radio._song = "Fito - Mariposa"
            start = len(log)
            await ctl.a_radio("info")
            check(any(x.startswith("ov:toast:Radio Uno\nFito - Mariposa") for x in log[start:]),
                  f"azul: la radio y el tema que suena: {log[start:]}")
            ctx_before = ctl._ctx
            await ctl.a_radio("list")
            check(ctl._menu_open and ctl._menu_mode == "radio" and ctl._radio_back_closes,
                  "amarillo: la lista de radios encima de la Radio")
            await ctl.run_action("menu:back")
            check(not ctl._menu_open and ctl._ctx == ctx_before, "Atrás vuelve a la Radio (no al menú de actividades)")
            rows = help_rows(ctl, "radio")
            check(any(d == "Radio siguiente" and "Canal +" in k for k, d in rows)
                  and any(d == "Esa radio de la lista" and "1 – 9" in k for k, d in rows)
                  and not any("⏭" in k or "⏯" in k for k, _d in rows),
                  f"la ayuda tiene la página de la Radio (sin ⏭ ⏯, que el control no tiene): {rows}")
            from tele_cec.ui import help as help_mod2
            check(("radio", "Radio") in help_mod2.pages(ctl.cfg, {"radio"})
                  and not any(c == "radio" for c, _t in help_mod2.pages(ctl.cfg, {"netflix"})),
                  "la página de la ayuda, solo si está la Radio")
            check(ctl_activities.KEEP_PLAYING["fotos"] >= {"radio"} and ctl._local_background() is radio,
                  "con las fotos sigue sonando de fondo (como la música)")
            radio_state["pause"] = False
            ctl.music.running = lambda: False  # type: ignore[method-assign]
            await ctl._fotos_video(True)
            paused_by_video = radio_state["pause"]
            await ctl._fotos_video(False)
            check(paused_by_video is True and radio_state["pause"] is False,
                  "un video de las fotos la pausa, y al terminar sigue")

            # el menú: elegir Radio muestra la lista de emisoras
            radio_state["pos"] = 1
            ctl._menu_open = True
            await ctl._radio_open()
            items = ctl.overlay.items
            check(ctl._menu_mode == "radio" and [i["name"] for i in items] == ["Radio Uno", "otra.example:8000"]
                  and ctl._menu_sel == 1 and items[1]["current"] and items[1].get("badge") == "sonando",
                  f"Radio en el menú: la lista, con la que suena resaltada: {[(i['name'], i.get('badge')) for i in items]}")
            await ctl.a_menu("pick:1")
            check(radio_state["pos"] == 0 and not ctl._menu_open, "elegir otra emisora la cambia y cierra el menú")
            switched: list = []

            async def fake_switch(item):
                switched.append(item)
            real_menu_switch = ctl._menu_switch
            ctl._menu_switch = fake_switch  # type: ignore[method-assign]
            radio.running = lambda: False  # type: ignore[method-assign]
            ctl._foreground = None
            try:
                ctl._menu_open = True
                await ctl._radio_open()
                check(ctl.overlay.items[radio.last_index()].get("sub") == "la última que sonó"
                      and not any(i["current"] for i in ctl.overlay.items), "cerrada: resalta la última que sonó")
                await ctl.a_menu("pick:2")
                await ctl._macro_task
                check(radio.want_station == 1 and switched and switched[0]["id"] == "radio",
                      f"cerrada: elegir una la abre con esa: {radio.want_station} {switched}")
            finally:
                ctl._menu_switch = real_menu_switch  # type: ignore[method-assign]
                ctl._switching = False
                radio.want_station = None

            # OK sobre Radio en el menú: pone la última que sonó de una; el botoncito «Radios» (o ▶), la lista
            radio.running = lambda: False  # type: ignore[method-assign]
            radio.installed = lambda: True  # type: ignore[method-assign]
            ctl._foreground = None
            items_before, cols_before = ctl.cfg.menu.get("items"), ctl._menu_columns
            ctl.cfg.menu["items"] = ["netflix", "radio", "fotos"]
            ctl._menu_columns = 2
            ctl._menu_switch = fake_switch  # type: ignore[method-assign]
            switched.clear()
            try:
                check(radio.has_last() and radio.source() == ("Radio Uno (la última) · 2 radios", True),
                      f"en el menú, abajo de Radio, cuál es la última que sonó: {radio.source()}")
                await ctl.menu_open()
                row = next(i for i in ctl.overlay.items if i["id"] == "radio")
                check(row.get("action") == "Radios", f"con el botoncito «Radios»: {row}")
                await ctl._menu_choose(ctl.overlay.items.index(row))
                await ctl._macro_task
                check(switched and switched[0]["id"] == "radio" and ctl._menu_mode == "activities"
                      and radio.want_station is None, f"OK la abre de una, con la última (sin preguntar): {switched}")
                ctl._switching = False
                await ctl.menu_open(select_id="radio")
                ctl._menu_chip = True
                await ctl._menu_choose(ctl._menu_sel)
                check(ctl._menu_mode == "radio" and [i["name"] for i in ctl.overlay.items] == ["Radio Uno", "otra.example:8000"]
                      and ctl.overlay.items[0]["sub"] == "la última que sonó",
                      f"OK sobre el botoncito: la lista para elegir otra: {[i['name'] for i in ctl.overlay.items]}")
                out = await press("ROOT_MENU")
                check(ctl._menu_mode == "activities" and ctl._menu_open and out[-1].startswith("ov:show:"),
                      f"la tecla Menú vuelve al menú: {out}")
                radio._last_file().unlink()
                switched.clear()
                check(not radio.has_last() and radio.source()[0] == "Radio Uno · otra.example:8000",
                      "sin una última (nunca sonó): abajo de Radio, la lista")
                await ctl.menu_open(select_id="radio")
                await ctl._menu_choose(ctl._menu_sel)
                check(ctl._menu_mode == "radio" and not switched, "y OK abre la lista para elegir (no hay una «última»)")
                await ctl.menu_close()
            finally:
                ctl._menu_switch = real_menu_switch  # type: ignore[method-assign]
                ctl._switching = False
                ctl.cfg.menu["items"], ctl._menu_columns = items_before, cols_before
                radio.want_station = None
        finally:
            ctl.activities["radio"] = real_radio_act
            ctl._foreground = None
            del ctl.music.running
    finally:
        radio_mod.LOG_DIR = real_radio_dir

    bad = [t for ok, t in results if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} verificaciones OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
