"""Página web para manejar tele-cec desde el celular (en la misma red): http://<pi>:8765/

- el control remoto en la pantalla: las teclas entran a la misma cola que las del control de la TV (contexto, menú,
  reposo: una tecla despierta a la Pi, igual que el control);
- lo que está sonando (MPRIS) con play/pausa, anterior, siguiente, ir a otra parte del tema, aleatorio, repetir
  y, en Tidal, «Me gusta»;
- abrir una app (Netflix, YouTube, Tidal…) y escribir texto en la TV (buscar en Netflix o YouTube);
- Tidal: la biblioteca, la búsqueda y la cola, a través de High Tide (web/tidal.py);
- la música local, igual: artistas, discos, temas, búsqueda y la cola de mpv (web/music.py);
- el volumen de la salida actual y la salida de sonido (TV por HDMI, parlante Bluetooth…).

Es un servidor HTTP mínimo con asyncio (sin dependencias). El celular pregunta el estado cada un par de segundos.

Seguridad: no tiene contraseña. Solo atiende direcciones de la red local (privadas o loopback), y los pedidos que
cambian algo tienen que traer el encabezado X-Tele-CEC: así una página de internet abierta en el celular no puede
mandarle teclas (el navegador no deja agregar ese encabezado a otro sitio sin permiso, y no lo damos).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import mimetypes
import re
import shutil
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .. import apps as activities_mod
from .. import settings as settings_mod
from ..apps import photodates, photoplaces, placenames, resume
from ..apps.folders import describe_folder
from ..apps.netflix.cdp import CDPError
from ..apps.photos import valid_mode
from ..keys import parse_key
from ..system import audio, avisos, keyboard
from ..system.procs import LOG_DIR
from ..ui import help as help_mod
from . import nowplaying, themeicons
from .faces import FacesWeb
from .menu import MenuWeb
from .music import LocalMusicWeb
from .tidal import TidalWeb

if TYPE_CHECKING:
    from ..controller import Controller

log = logging.getLogger("web")
# Lo que se sirve tal cual de static/: el manifiesto y el logo (el ícono de la pestaña y del acceso directo).
STATIC_FILES = {"manifest.webmanifest", "icon.svg", "icon-192.png", "icon-512.png", "icon-maskable-512.png",
                "apple-touch-icon.png", "favicon.ico"}
STATIC = Path(__file__).with_name("static")


def _page_version(name: str) -> str:
    """Un resumen de una página del celular: si cambia (se instaló otra versión), la que está abierta se recarga."""
    try:
        return hashlib.sha1((STATIC / name).read_bytes()).hexdigest()[:10]
    except OSError:
        return ""


PAGES = {n: _page_version(n) for n in ("index.html", "caras.html")}
UI_VERSION = PAGES["index.html"]
VERSION_MARK = b"@VERSION@"   # (en las páginas: ahí va su versión, para que una copia guardada sepa que es vieja)
ICONS = Path(__file__).resolve().parent.parent / "ui" / "icons"
REMOTE_APPS = ("netflix", "youtube", "tidal", "navegador", "android")
TEXT_APPS = {"youtube", "tidal", "android"}  # (el Navegador escribe por su script, no con wtype)
NETFLIX_SEARCH = "https://www.netflix.com/search?q="   # apps Wayland: el texto se escribe con wtype (Netflix: por el navegador)
APPS_TTL_S = 30.0
MAX_BODY = 512 * 1024   # (el etiquetado de caras manda listas largas de caras marcadas)
STATE_TTL_S = 0.8       # varios celulares mirando: el estado se arma como mucho una vez por este lapso
OUTPUTS_TTL_S = 6.0     # las salidas de sonido cambian poco (pw-dump y bluetoothctl tardan un poco)
HEADER = "x-tele-cec"
SHARE_MAX_MB = 150.0  # Fotos: lo más grande que se baja al celular ([web] share_max_mb)
FRAME_PX = 1280      # el espejo, «cuadro fijo»: el ancho del cuadro de un video
CHUNK = 256 * 1024   # un archivo grande se manda de a pedazos (no entero en memoria)

# Teclas que acepta la página (las del control remoto que dibuja).
KEYS = {"UP", "DOWN", "LEFT", "RIGHT", "SELECT", "EXIT", "CONTENTS_MENU", "HELP", "F1_BLUE", "F2_RED", "F3_GREEN",
        "F4_YELLOW", "PAUSE_PLAY_FUNCTION", "PLAY", "PAUSE", "STOP", "FORWARD", "BACKWARD", "REWIND",
        "FAST_FORWARD", "CLEAR", "CHANNEL_UP", "CHANNEL_DOWN", "SUB_PICTURE"} | {f"NUMBER{i}" for i in range(10)}


# Las VPN de la casa: Tailscale usa 100.64.0.0/10 (no cuenta como privada) y fd7a:115c:a1e0::/48.
VPN_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def allowed_host(host: str) -> bool:
    """El nombre con el que se pidió la página: una IP, un nombre .local, localhost o un nombre sin puntos (el de la
    Pi en la red). Un dominio de internet que apunte a la Pi (DNS rebinding) no."""
    name = host.strip().lower()
    if name.startswith("["):  # [IPv6]:puerto
        name = name[1:].partition("]")[0]
    elif name.count(":") == 1:
        name = name.partition(":")[0]
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name == "localhost" or name.endswith((".local", ".lan", ".home", ".internal", ".ts.net")) or "." not in name


def allowed_client(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local or any(ip in net for net in VPN_NETS)


class WebRemote:
    def __init__(self, ctl: Controller, cfg: dict[str, Any] | None = None):
        cfg = cfg or {}
        self.ctl = ctl
        self.enabled = bool(cfg.get("enabled", True))
        self.port = int(cfg.get("port", 8765))
        self.bind = str(cfg.get("bind") or "0.0.0.0")  # noqa: S104  (es para la red de la casa; ver allowed_client)
        self.lan_only = bool(cfg.get("lan_only", True))
        self.configure(cfg)
        ctl.web_remote = self   # (Configuración: cambiar lo de configure() sin reiniciar)
        # Actividades que abren solas el control remoto de la página (las que se manejan con flechas y colores).
        self.remote_apps = {str(a) for a in cfg.get("remote_apps", REMOTE_APPS)}
        self._qr_url = ""
        self._qr_warned = False
        self._thumbs: dict[str, bytes] = {}   # miniaturas de Fotos (para los resultados de una búsqueda)
        self._thumb_lock = asyncio.Lock()
        self._mirror_info: tuple[tuple[str, int], float, dict[str, Any]] | None = None  # los datos de lo que se ve
        self.server: asyncio.AbstractServer | None = None
        self._state: dict[str, Any] | None = None
        self._state_at = 0.0
        self._state_lock = asyncio.Lock()
        self._outputs: list[audio.Output] = []
        self._outputs_at = 0.0
        self._art: str = ""          # archivo de la tapa que se está mostrando (file://)
        self._apps: list[dict[str, Any]] = []
        self._apps_at = 0.0
        self.tidal = TidalWeb(ctl, self.launch)
        self.music = LocalMusicWeb(ctl, self.launch)
        self.menu = MenuWeb(ctl, self.launch)
        self.faces = FacesWeb(ctl)

    def configure(self, cfg: dict[str, Any]) -> None:
        self.volume_step = int(cfg.get("volume_step", 5))
        self.menu_qr = bool(cfg.get("menu_qr", True))
        self.qr_name = bool(cfg.get("qr_name", True))
        self.fullscreen_prompt = bool(cfg.get("fullscreen_prompt", False))
        # Fotos: hasta qué tamaño se baja al celular una foto o un video (MB; 0 = nada).
        self.share_max_mb = max(0.0, float(cfg.get("share_max_mb", SHARE_MAX_MB)))
        if getattr(self, "server", None) is not None:   # ya andando: el QR del menú, según la opción
            self.ctl.phone_qr = self.phone_qr if self.menu_qr else None

    # ---------------------------------------------------------------- servidor
    async def start(self) -> bool:
        if not self.enabled:
            return False
        try:
            self.server = await asyncio.start_server(self._handle, self.bind, self.port)
        except OSError as exc:
            log.warning("No pude abrir la página del celular en el puerto %d: %s", self.port, exc)
            return False
        log.info("Control desde el celular: http://%s:%d/", _hostname(), self.port)
        if self.menu_qr:
            self.ctl.phone_qr = self.phone_qr  # el menú de la TV muestra el QR de esta página
        return True

    def phone_qr(self) -> dict[str, Any] | None:
        """El QR para abrir esta página desde el celular: con el nombre de la Pi en la red («RaspberryPiTele.local»,
        sigue valiendo si cambia la IP) o, con qr_name = false, con su IP (los nombres .local no andan en todos los
        celulares). Se regenera solo si cambia la dirección. None = no se puede mostrar."""
        if self.server is None:
            return None
        url = f"http://{_hostname() if self.qr_name else (_lan_ip() or _hostname())}:{self.port}/"
        path = LOG_DIR / "celular-qr.svg"
        if url != self._qr_url or not path.is_file():
            if not shutil.which("qrencode"):
                if not self._qr_warned:
                    log.warning("Falta qrencode (sudo apt install qrencode): el menú no muestra el QR del celular")
                    self._qr_warned = True
                return None
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                subprocess.run(["qrencode", "-t", "SVG", "-m", "1", "-o", str(path), url],  # noqa: S603,S607
                               check=True, capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("No pude armar el QR del celular: %s", exc)
                return None
            self._qr_url = url
        return {"path": str(path), "url": url.removeprefix("http://").rstrip("/"),
                "title": "Desde el celular", "text": "Apuntá la cámara del celular a este código"}

    async def close(self) -> None:
        if self.server is None:
            return
        self.server.close()
        try:
            await asyncio.wait_for(self.server.wait_closed(), 2)
        except asyncio.TimeoutError:
            pass
        self.server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername") or ("", 0)
        try:
            if self.lan_only and not allowed_client(str(peer[0])):
                log.warning("Página del celular: rechazo %s (no es de la red local)", peer[0])
                await _respond(writer, 403, b"Solo desde la red de la casa\n", "text/plain; charset=utf-8")
                return
            req = await asyncio.wait_for(_read_request(reader), 10)
            if req is None:
                return
            method, path, query, headers, body = req
            if self.lan_only and not allowed_host(headers.get("host", "")):
                log.warning("Página del celular: rechazo el nombre %r", headers.get("host", ""))
                await _respond(writer, 403, b"Nombre no permitido\n", "text/plain; charset=utf-8")
                return
            status, payload, ctype, extra = await self.route(method, path, query, headers, body)
            if isinstance(payload, FileSlice):
                await _respond_file(writer, status, payload, ctype, extra)
            else:
                await _respond(writer, status, payload, ctype, extra)
        except (asyncio.TimeoutError, ConnectionError, ValueError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("Página del celular: error atendiendo un pedido")
            try:
                await _respond(writer, 500, b"error\n", "text/plain")
            except ConnectionError:
                pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- rutas
    async def route(self, method: str, path: str, query: dict[str, str], headers: dict[str, str],
                    body: bytes) -> tuple[int, bytes | FileSlice, str, dict[str, str]]:
        if method == "GET":
            if path == "/api/state":
                return _json(await self.state())
            if path == "/api/art":
                return self._art_file()
            if path == "/api/config":  # Configuración: las opciones elegidas (ver settings.py)
                return _json(settings_mod.listing(self.ctl.cfg))
            if path == "/api/avisos":  # el registro, por importancia y tema (ver system/avisos.py)
                return _json(await asyncio.to_thread(self.avisos_list, query))
            if path == "/api/keyhelp":
                return _json(await self.key_help())
            if path == "/api/menu":
                return _json(await self.menu.items())
            if path == "/api/folders":
                return _json(await self.menu.folders(query))
            if path == "/api/fotos/filtro":  # buscar y filtrar: texto, fechas y fotos/videos (sin mode: para elegir)
                return _json(await self.menu.photo_filter(query))
            if path == "/api/fotos/miniatura":  # una foto (o un cuadro de un video) chiquita, para los resultados
                return await self.photo_thumb(query)
            if path == "/api/fotos/viajes":  # los viajes armados solos
                return _json(await self.menu.photo_trips(query))
            if path == "/api/fotos/mapa":  # el mapa de las fotos (dónde hay; centrar, acercar, ir a un lugar)
                return _json(await self.menu.photo_map(query))
            if path == "/api/fotos/mapa.png":  # la imagen del último mapa pedido
                png = self.menu.photo_map_png()
                try:
                    data = await asyncio.to_thread(png.read_bytes) if png else None
                except OSError:
                    data = None
                if data is None:
                    return 404, b"", "text/plain", {}
                return 200, data, "image/png", {"Cache-Control": "no-store"}
            if path == "/api/fotos/mosaico":  # un mosaico del mapa (el celular los acomoda y precarga alrededor)
                data = await self.menu.photo_map_tile(query)
                if not data:
                    return 404, b"", "text/plain", {}
                kind = "image/jpeg" if data.startswith(b"\xff\xd8") else "image/png"
                return 200, data, kind, {"Cache-Control": "max-age=604800"}
            if path == "/api/games":
                return _json(await self.menu.games())
            if path == "/api/radio":
                return _json(await self.menu.radio())
            if path == "/api/sites":
                return _json(await self.menu.sites())
            if path == "/api/favicon":  # el ícono de un sitio guardado (solo los ya bajados, por nombre de sitio)
                ico = activities_mod.navegador.favicons.path_for(query.get("h", ""))
                if ico is None:
                    return 404, b"", "text/plain", {}
                return 200, ico.read_bytes(), "image/png", {"Cache-Control": "max-age=86400"}
            if path == "/api/android":
                return _json(await self.menu.android())
            if path == "/api/tidal/library":
                return _json(await self.tidal.library(query))
            if path == "/api/tidal/list":
                return _json(await self.tidal.items(query))
            if path == "/api/tidal/search":
                return _json(await self.tidal.search(query))
            if path == "/api/tidal/queue":
                return _json(await self.tidal.queue())
            if path == "/api/music/library":
                return _json(await self.music.library(query))
            if path == "/api/music/list":
                return _json(await self.music.items(query))
            if path == "/api/music/search":
                return _json(await self.music.search(query))
            if path == "/api/music/queue":
                return _json(await self.music.queue())
            if path == "/api/fotos/actual":  # la foto que se ve en la TV, para bajarla al celular
                return _json(await self.photo_current())
            if path == "/api/fotos/archivo":  # el archivo de una foto (o, para mirar con view=1, de un video de Videos)
                return await self.photo_file(query, headers)
            if path == "/api/espejo":  # lo que se ve en la TV (Fotos o Videos), para seguirlo en el celular
                return _json(await self.mirror())
            if path == "/api/espejo/cuadro":  # un cuadro de un video (el modo «cuadro fijo» del espejo)
                return await self.mirror_frame(query)
            if path == "/api/fotos/datos":  # los datos de una foto (fecha, lugar, quiénes…): «solo en el celular»
                return _json(await self.photo_data(query))
            if path == "/api/fotos/buscador":  # si el buscador por texto ya cargó (el cartel de Buscar y filtrar)
                return _json(self.menu.photo_search_status())
            if path == "/api/fotos/orden":  # la fila «Orden» de ¿Qué ver?: el que va a usar
                return _json(await asyncio.to_thread(self.menu.photo_order, query.get("mode", ""),
                                                     query.get("fallback", "")))
            if path == "/api/fotos/lista":  # toda la lista de un filtro, de a páginas: «solo en el celular»
                return _json(await self.menu.photo_list(query))
            if path == "/api/music/art":
                art = await self.music.art(query)
                if art is None:
                    return 404, b"", "text/plain", {}
                return 200, art[0], art[1], {"Cache-Control": "max-age=86400"}
            if path.startswith("/api/caras/"):  # el etiquetado de caras (web/faces.py)
                return await self.faces.get(path, query)
            if path in ("/", "/index.html"):
                return _page("index.html", headers)
            if path == "/caras":
                return _page("caras.html", headers)
            if path.startswith("/icons/tema/"):  # los del tema del sistema (carpeta, play…), como en la TV
                return _theme_icon(path[len("/icons/tema/"):])
            if path.startswith("/icons/"):
                return _icon(path[len("/icons/"):])
            name = path.lstrip("/")
            if name in STATIC_FILES:
                return _static(name)
            return 404, b"no existe\n", "text/plain", {}
        if method != "POST":
            return 405, b"", "text/plain", {}
        if headers.get(HEADER) != "1":
            return 403, b"falta el encabezado X-Tele-CEC\n", "text/plain", {}
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return _json({"ok": False, "error": "JSON inválido"}, 400)
        if not isinstance(data, dict):
            return _json({"ok": False, "error": "JSON inválido"}, 400)
        if path == "/api/key":
            return _json(await self.key(str(data.get("key") or "")))
        if path == "/api/caras/accion":
            return await self.faces.post(data)
        if path == "/api/media":
            return _json(await self.media(str(data.get("command") or ""), str(data.get("player") or ""),
                                          data.get("value")))
        if path == "/api/app":
            return _json(await self.open_app(data))
        if path == "/api/close":
            return _json(await self.menu.close(str(data.get("id") or "")))
        if path == "/api/videos/forget":  # quitar un video de «Seguir viendo» (sin abrirlo)
            return _json(await self.forget_video(str(data.get("path") or "")))
        if path == "/api/videos/favorite":  # un video (o el que se ve en la TV): guardarlo en Favoritos (o sacarlo)
            return _json(await self.video_favorite(str(data.get("path") or "")))
        if path == "/api/fotos/olvidar":  # borrar una búsqueda de las anteriores
            from ..apps import photosearch  # noqa: PLC0415
            q = str(data.get("q") or "")
            ok = bool(q) and await asyncio.to_thread(photosearch.forget, q)
            return _json({"ok": ok} if ok else {"ok": False, "error": "Esa búsqueda ya no estaba"})
        if path == "/api/fotos/ocultar-lugar":  # Viajes: ocultar (o volver a mostrar) los viajes a un lugar
            return _json(await self.menu.photo_hide_place(str(data.get("place") or ""), bool(data.get("hidden", True))))
        if path == "/api/fotos/favorite":  # la foto que se ve en la TV (o la de `path`): a Favoritas (o sacarla)
            return _json(await self.photo_favorite(str(data.get("path") or "")))
        if path == "/api/fotos/orden":  # tocar «Orden» en ¿Qué ver?: el que sigue
            return _json(await asyncio.to_thread(self.menu.photo_order, str(data.get("mode") or ""),
                                                 str(data.get("fallback") or ""), True))
        if path == "/api/fotos/buscador":  # se abrió Buscar y filtrar: cargar el buscador de fondo
            return _json(self.menu.photo_search_warm())
        if path == "/api/espejo/control":  # el espejo: anterior, siguiente o pausa de lo que se ve en la TV
            return _json(await self.mirror_control(str(data.get("do") or "")))
        if path == "/api/search":
            return _json(await self.search(str(data.get("app") or ""), str(data.get("text") or "")))
        if path == "/api/text":
            return _json(await self.type_text(str(data.get("text") or ""), str(data.get("key") or "")))
        if path == "/api/tidal/play":
            return _json(await self.tidal.play(data))
        if path == "/api/tidal/enqueue":
            return _json(await self.tidal.enqueue(data))
        if path == "/api/tidal/jump":
            return _json(await self.tidal.jump(data))
        if path == "/api/music/play":
            return _json(await self.music.play(data))
        if path == "/api/music/enqueue":
            return _json(await self.music.enqueue(data))
        if path == "/api/music/jump":
            return _json(await self.music.jump(data))
        if path == "/api/sleep":  # temporizador para apagar: {"choice": 30} (minutos), "track" o 0 (sacarlo)
            choice = data.get("choice")
            if not (choice == "track" or (isinstance(choice, int) and not isinstance(choice, bool)
                                          and 0 <= choice <= 600)):
                return _json({"ok": False, "error": "Pedido inválido"})
            ok, msg = await self.ctl.sleep_timer.set(choice)
            self._state = None
            return _json({"ok": ok, "message": msg} if ok else {"ok": False, "error": msg})
        if path == "/api/client-log":
            # Lo que pasa en el celular con los controles de la pantalla bloqueada (para ver por qué no aparecen).
            msg = re.sub(r"[^\w\s:·.,;()/+%-]", "", str(data.get("msg") or ""))[:200].strip()
            if msg:
                log.info("Celular: %s", msg)
            return _json({"ok": True})
        if path == "/api/volume":
            level = data.get("level")  # la barra del celular: fijarlo en ese porcentaje
            change = str(data.get("change") or "")
            if isinstance(level, (int, float)) and not isinstance(level, bool):
                change = f"={max(0, min(100, int(level)))}"
            ok = await nowplaying.change_volume(change, self.volume_step)
            self._state = None
            return _json({"ok": ok})
        if path == "/api/sound":
            return _json(await self.sound(str(data.get("id") or "")))
        if path == "/api/config":  # cambiar una opción ({key, value} o {key, clear: true})
            r = await asyncio.to_thread(settings_mod.change, self.ctl, str(data.get("key") or ""), data.get("value"),
                                        bool(data.get("clear")))
            self._state = None
            return _json(r)
        if path == "/api/config/restart":  # reiniciar para aplicar las que se aplican al arrancar
            return _json({"ok": await asyncio.to_thread(settings_mod.restart_service)})
        if path == "/api/avisos/visto":  # se miraron los avisos (vale también para la TV)
            await asyncio.to_thread(avisos.avisos().mark_seen)
            self._state = None
            return _json({"ok": True})
        if path == "/api/avisos/caras":  # se cerró «Caras de este video»: si ya están todas, el viejo se saca
            return _json(await asyncio.to_thread(self.aviso_faces_done, str(data.get("foto") or "")))
        return 404, b"no existe\n", "text/plain", {}

    def _faces_db(self) -> Any:
        act = self.ctl.activities.get("fotos")
        db = getattr(act, "faces", None)
        return db if db is not None and act.faces_on() else None

    def _aviso_faces(self, old: str, new: str) -> dict[str, Any] | None:
        """Cómo está hoy un aviso de caras (un video convertido al que le faltan personas): {"foto", "estado":
        falta | sin_caras | listo, "faltan": [nombres]}; None sin la base de caras."""
        db = self._faces_db()
        if db is None:
            return None
        st = db.carry_state(old, new)
        state = "listo" if not st["faltan"] else "falta" if st["caras"] else "sin_caras"
        return {"foto": new, "estado": state, "faltan": st["faltan"]}

    def aviso_faces_done(self, new: str) -> dict[str, Any]:
        """Después de nombrar las caras de un video de los avisos: con todas las personas, lo del viejo se saca de la
        base (como hace photomoves solo). Solo los que están en un aviso."""
        pair, db = avisos.avisos().faces_pair(new), self._faces_db()
        if pair is None or db is None:
            return {"ok": False, "error": "Ese video no está en los avisos"}
        st = db.carry_state(*pair)
        if st["viejo"] and st["caras"] and not st["faltan"]:
            _got, _missing, dropped = db.carry_names(*pair)
            if dropped:
                log.info("Caras: %s ya tiene a todas las personas del viejo, que se saca de la base", Path(new).name)
        return {"ok": True, **(self._aviso_faces(*pair) or {})}

    def avisos_list(self, query: dict[str, str]) -> dict[str, Any]:
        out = avisos.avisos().query(query.get("nivel") or "importante", query.get("tema") or "")
        now = time.time()
        for a in out["items"]:
            a["cuando"] = avisos.when_text(a["t"], now)
        # Los de caras que faltan nombrar: cómo están ahora (el mismo video puede estar en varios avisos)
        done: dict[str, Any] = {}
        items = []
        for a in out["items"]:
            a = dict(a)   # (el de la lista guardada no se toca)
            pair = a.pop("caras", None)
            if pair:
                try:
                    if pair[1] not in done:
                        done[pair[1]] = self._aviso_faces(*pair)
                    a["arreglo"] = done[pair[1]]
                except Exception:  # noqa: BLE001  (sin el botón, el aviso se lee igual)
                    log.debug("Avisos: no pude ver las caras de %s", pair[1], exc_info=True)
            items.append(a)
        out["items"] = items
        return out

    # ---------------------------------------------------------------- acciones
    async def key(self, name: str) -> dict[str, Any]:
        name = name.strip().upper()
        code = parse_key(name) if name in KEYS else None
        if code is None:
            return {"ok": False, "error": f"Tecla no permitida: {name!r}"}
        log.info("Celular: tecla %s", name)
        self.ctl.on_key(code)
        await asyncio.sleep(0.03)
        self.ctl.on_release()
        self._state = None
        return {"ok": True}

    async def key_help(self) -> dict[str, Any]:
        """Qué hace ahora cada tecla del control del celular (lo que muestra la ayuda de la TV en este contexto):
        el cuadrito que aparece al mantener apretado un botón. "" = no hace nada acá."""
        try:
            ctx = await asyncio.wait_for(self.ctl.context(), 3)
        except (asyncio.TimeoutError, CDPError):
            ctx = self.ctl._ctx  # la página tarda en contestar: el último contexto conocido
        cfg = self.ctl.cfg
        keys = {}
        for name in sorted(KEYS):
            found = cfg.action_for(ctx, parse_key(name))
            keys[name] = help_mod.describe(found[0], ctx, cfg) if found else ""
        return {"ctx": ctx, "keys": keys}

    async def media(self, command: str, player: str, value: Any = None) -> dict[str, Any]:
        tracks = await nowplaying.players()
        track = next((t for t in tracks if t.player == player), None)
        if track is None:  # solo reproductores que existen ahora
            return {"ok": False, "error": "Ese reproductor ya no está"}
        log.info("Celular: %s en %s", command, player)
        self.ctl.power.last_activity = time.monotonic()  # alguien está usando la música: no entrar en reposo
        self._state = None
        if command == "like":
            if not self._is_tidal(player):
                return {"ok": False, "error": "«Me gusta» es solo para Tidal"}
            return await self.tidal.like()
        if command == "loop":
            value = track.loop
        act = self._act_of(player)
        if command in ("shuffle", "loop") and isinstance(act, activities_mod.RadioActivity):
            return {"ok": False, "error": "La radio es en vivo: no se mezcla ni se repite"}
        if command == "shuffle" and isinstance(act, activities_mod.MpvMediaActivity) and act.running():
            # Música: como el amarillo de la TV (mpv-mpris mezcla, pero al apagarlo no vuelve al orden)
            on = await act.toggle_shuffle()
            return {"ok": True, "message": "Mezclado" if on else "En orden"}
        ok = await nowplaying.control(player, command, value)
        return {"ok": ok} if ok else {"ok": False, "error": "Ese reproductor no lo permite"}

    def _is_tidal(self, player: str) -> bool:
        mpris = self._mpris("tidal")
        return mpris is not None and (player == mpris.player or player.startswith(mpris.player + "."))

    # ---------------------------------------------------------------- abrir apps
    def _output_kind(self) -> str:
        cur = next((o for o in self._outputs if o.default), None)
        return cur.kind if cur else ""

    async def open_app(self, data: dict[str, Any]) -> dict[str, Any]:
        """/api/app: {id} y, según la app, {folder} (Videos, Fotos), {rom} (Juegos), {serial} (Android) o
        {station} (Radio: el número de la emisora, desde 0)."""
        ident = str(data.get("id") or "")
        folder: str | None = None
        mode = str(data.get("mode") or "") or None
        if mode is not None and (not valid_mode(mode) or not isinstance(self.ctl.activities.get(ident),
                                                                       activities_mod.PhotosActivity)):
            return {"ok": False, "error": "Pedido inválido"}
        if data.get("folder"):
            path = self.menu.allowed_folder(ident, str(data["folder"]))
            if path is None:
                return {"ok": False, "error": "Esa carpeta no está entre las configuradas"}
            folder = str(path)
            if data.get("restart") and isinstance(self.ctl.activities.get(ident), activities_mod.VideosActivity):
                await asyncio.to_thread(resume.forget, folder)  # Seguir viendo: «Desde el principio»
        elif data.get("rom"):
            if ident != "juegos" or not self.menu.allowed_rom(str(data["rom"])):
                return {"ok": False, "error": "Ese juego no está"}
            folder = str(data["rom"])
        elif data.get("serial"):
            act = self.ctl.activities.get(ident)
            if not isinstance(act, activities_mod.AndroidActivity):
                return {"ok": False, "error": "Pedido inválido"}
            serial = str(data["serial"])
            if not any(d.serial == serial and d.ready for d in await asyncio.to_thread(act.devices)):
                return {"ok": False, "error": "Ese celular ya no está listo"}
            if act.running() and act.serial != serial:
                await self.menu.close(ident)  # otro celular: se cierra y se abre con el elegido
            act.want_serial = serial
        elif ident == "juegos" and isinstance(self.ctl.activities.get(ident), activities_mod.MameActivity):
            return {"ok": False, "error": "Elegí un juego"}  # sin uno por defecto (no el último que se jugó)
        elif data.get("url"):  # el Navegador: una dirección (un sitio de la lista)
            act = self.ctl.activities.get(ident)
            if ident != "navegador" or not isinstance(act, activities_mod.WebActivity):
                return {"ok": False, "error": "Pedido inválido"}
            url = str(data["url"]).strip()
            if not activities_mod.navegador.allowed_url(url):
                return {"ok": False, "error": "Esa dirección no es una página web"}
            if act.running():
                await act.navigate(url)
                self._state = None
                if self.ctl.current_app() == ident:
                    if self.ctl._menu_open:
                        await self.ctl.menu_close()
                    return {"ok": True, "message": f"{act.name}: {url.split('//', 1)[-1].split('/', 1)[0]}"}
                return await self.launch(ident)  # abierto de fondo: al frente
            folder = url
        elif ident == "radio" and isinstance(self.ctl.activities.get(ident), activities_mod.RadioActivity):
            act = self.ctl.activities[ident]
            if "station" in data:
                station = self.menu.allowed_station(data.get("station"))
                if station is None:
                    return {"ok": False, "error": "Esa radio no está en la lista"}
                if act.running():  # ya suena (en pantalla o de fondo): se cambia la emisora
                    if await act.current() != station:
                        await act.play_station(station)
                    elif await act.playback() == "Paused":
                        await act.set_pause(False)
                    self._state = None
                    if self.ctl.current_app() == ident:
                        if self.ctl._menu_open:
                            await self.ctl.menu_close()
                        return {"ok": True, "message": f"Radio: {act.stations[station]['name']}"}
                else:
                    act.want_station = station
            elif not act.running() and not act.has_last() and len(act.stations) > 1:
                return {"ok": False, "error": "Elegí una radio"}  # la primera vez no hay una «última»
        return await self.launch(ident, folder, mode)

    async def launch(self, ident: str, folder: str | None = None, mode: str | None = None) -> dict[str, Any]:
        """Abrir una app desde el celular, como elegirla en el menú. Despierta a la Pi si está en reposo. Tidal con
        el sonido en un parlante Bluetooth no prende la TV ni le cambia la entrada (es solo música). Con folder:
        esa carpeta (Videos, Fotos), ese juego (Juegos) o esa dirección (YouTube)."""
        ctl = self.ctl
        act = ctl.activities.get(ident)
        if act is None:
            return {"ok": False, "error": "Esa app no existe"}
        if not await asyncio.to_thread(act.installed):
            return {"ok": False, "error": f"{act.name} no está instalado"}
        if time.monotonic() - self._outputs_at > OUTPUTS_TTL_S and audio.available():
            await self._refresh_outputs()
        quiet = ident in ("tidal", "musica", "radio") and self._output_kind() == "bluetooth"  # solo sonido: sin prender la TV
        if ctl.power.asleep:
            log.info("Celular: despierto la Pi para abrir %s", act.name)
            ctl.power.wake(by_key=not quiet)
            task = getattr(ctl.power, "_wake_task", None)
            if task is not None:
                await asyncio.wait([task], timeout=30)
        else:
            ctl.power.note_key()  # cuenta como uso (cancela una cuenta regresiva de reposo)
        if ctl._switching:
            return {"ok": False, "error": "Esperá: está cambiando de app"}
        if ctl.current_app() == ident and folder is None:
            if ctl._menu_open:
                await ctl.menu_close()
            return {"ok": True, "message": f"{act.name} ya está abierto"}
        if ctl._menu_open:
            await ctl.menu_close()
        log.info("Celular: abro %s%s", act.name, " (sin prender la TV: el sonido va al Bluetooth)" if quiet else "")
        before = ctl._no_activate
        ctl._no_activate = before or quiet
        ok = False
        try:
            await ctl.overlay.busy(f"Abriendo {act.name}…")
            ok = await ctl.switch_to(ident, folder, mode) if mode else await ctl.switch_to(ident, folder)
        finally:
            ctl._no_activate = before
            await ctl.overlay.hide()
            self._state = None
            self._apps_at = 0.0
            self.menu.invalidate()
        if not ok:
            why = getattr(act, "fail_text", "") or f"No se pudo abrir {act.name}"
            await ctl.overlay.toast(why, 3000)
            return {"ok": False, "error": why}
        return {"ok": True}

    # ---------------------------------------------------------------- Fotos: favoritas
    async def photo_favorite(self, path: str = "") -> dict[str, Any]:
        """★ de Fotos: la que se ve en la TV o, con `path`, esa (la que se mira «solo en el celular")."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity):
            return {"ok": False, "error": "No hay Fotos"}
        if path:
            found = await asyncio.to_thread(self._photo_path, act, path)
            if found is None:
                return {"ok": False, "error": "Esa foto no está entre las carpetas de Fotos"}
            path = path if act.is_favorite(path) else str(found[0])
        else:
            if not act.running():
                return {"ok": False, "error": "Fotos no está abierto"}
            info = await act.photo_info()
            if not info:
                return {"ok": False, "error": "No se sabe qué foto se está viendo"}
            path = info["path"]
        added = await asyncio.to_thread(act.toggle_favorite, path)
        if added is None:
            return {"ok": False, "error": "No se pudo guardar la lista de favoritas"}
        self._mirror_info = None  # (el espejo vuelve a leer si es ★)
        if act.running():
            await act.refresh_corner()
        n = len(act.favorites())
        log.info("Celular: %s %s", "guardo en Favoritas" if added else "saco de Favoritas", Path(path).name)
        return {"ok": True, "added": added, "count": n,
                "message": f"★ Guardada en Favoritas ({n})" if added else f"Sacada de Favoritas ({n})"}

    # ---------------------------------------------------------------- Fotos: bajar al celular
    @property
    def share_max(self) -> int:
        return int(self.share_max_mb * 1024 * 1024)

    async def photo_current(self) -> dict[str, Any]:
        """La foto (o el video) que se ve en la TV, fija: la página la muestra y la baja por su ruta aunque la
        presentación siga. Lo que pase de [web] share_max_mb, no."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or not act.running():
            return {"ok": False, "error": "Fotos no está abierto en la TV"}
        info = await act.photo_info()
        if not info:
            return {"ok": False, "error": "No se sabe qué foto se está viendo"}
        found = await asyncio.to_thread(self._photo_path, act, info["path"])
        if found is None:
            return {"ok": False, "error": "Ese archivo no se puede bajar"}
        path, size = found
        if size > self.share_max:
            log.info("Celular: %s es demasiado grande para compartir (%s)", path.name, _size_text(size))
            return {"ok": False, "error": self._too_big(size)}
        d = await asyncio.to_thread(self._media_info, act, path, size, info)
        log.info("Celular: muestro para bajar %s", path.name)
        return {"ok": True, "name": d["name"], "where": d["where"], "pos": d["pos"], "size": size, "video": d["video"],
                "url": "/api/fotos/archivo?" + urllib.parse.urlencode({"p": str(path)})}

    def _too_big(self, size: int) -> str:
        return (f"El archivo es demasiado grande para compartir ({_size_text(size)}; "
                f"el límite es {_size_text(self.share_max)})")

    def _media_info(self, act: Any, path: Path, size: int, info: dict[str, Any] | None = None) -> dict[str, Any]:
        """Lo que la página muestra de una foto o un video (bloquea un poco: en un hilo): nombre, carpeta, número
        (con info de la presentación), quiénes, fecha, lugar, si es ★, la dirección para mirarlo (sin límite de
        tamaño: se trae de a pedazos) y para bajarlo (solo hasta share_max_mb). id: para saber si cambió."""
        raw = str(info["path"]) if info else str(path)
        video = path.suffix.lower() in activities_mod.VIDEO_EXT
        out: dict[str, Any] = {"id": hashlib.sha1(raw.encode()).hexdigest()[:16], "name": path.name, "where": "",
                               "pos": "", "people": "", "date": "", "ago": "", "place": "", "video": video,
                               "size": size, "dl_ok": size <= self.share_max,
                               "dl_error": "" if size <= self.share_max else self._too_big(size),
                               "url": "/api/fotos/archivo?" + urllib.parse.urlencode({"p": str(path), "view": "1"}),
                               "dl": "/api/fotos/archivo?" + urllib.parse.urlencode({"p": str(path), "dl": "1"}),
                               "fav": False, "raw": raw, "faces": 0}
        try:
            out["fav"] = bool(act.is_favorite(raw))
        except Exception:
            log.debug("Celular: no pude ver si %s es favorita", raw, exc_info=True)
        if isinstance(act, activities_mod.PhotosActivity):
            lines = act.describe_photo(info or {"path": str(path)}).split("\n")
            out["where"] = lines[0]
            out["pos"] = next((x for x in lines[2:] if x.startswith("Foto ")), "")
            out["people"] = act.people_line(raw).removeprefix("Personas: ")
            try:
                out["faces"] = len(act.faces.faces_of(raw)) if act.faces_on() else 0
            except Exception:  # (la base ocupada o rota: sin el enlace)
                log.debug("Celular: no pude contar las caras de %s", raw, exc_info=True)
            try:
                parts = photodates.date_parts(raw, photodates.dates().date_of(raw))
                if parts:
                    out["date"], out["ago"] = photodates.date_text(parts)
            except Exception:  # (sin fecha: el resto igual)
                log.debug("Celular: no pude leer la fecha de %s", raw, exc_info=True)
            try:
                gps = photoplaces.places().known([raw]).get(raw)
                names = placenames.names()
                found = names.nearest(*gps) if gps and names.available() else None
                out["place"] = found[0] if found else ""
            except Exception:
                log.debug("Celular: no pude leer el lugar de %s", raw, exc_info=True)
        else:  # Videos: la carpeta, contada desde la configurada
            base = next((Path(r) for r in act.roots() if path.is_relative_to(Path(r).resolve())), None)
            where = describe_folder(base) if base else str(path.parent)
            try:
                rel = path.parent.relative_to(base.resolve()) if base else None
            except ValueError:
                rel = None
            if rel is not None and str(rel) != ".":
                where += " › " + " › ".join(rel.parts)
            out["where"] = where
        return out

    @staticmethod
    def _video_path(act: Any, raw: str) -> tuple[Path, int] | None:
        """Un video de las carpetas de Videos (y su tamaño); si no, None."""
        try:
            path = Path(raw).resolve()
            if path.suffix.lower() not in activities_mod.VIDEO_EXT or not path.is_file():
                return None
            size = path.stat().st_size
            roots = [Path(r).resolve() for r in act.roots()]
        except (OSError, RuntimeError, ValueError):
            return None
        if not any(path.is_relative_to(r) for r in roots) or size <= 0:
            return None
        return path, size

    def _view_path(self, raw: str) -> tuple[Path, int] | None:
        """Para mirar en el celular: de las carpetas de Fotos o un video de las de Videos."""
        fotos, videos = self.ctl.activities.get("fotos"), self.ctl.activities.get("videos")
        found = None
        if isinstance(fotos, activities_mod.PhotosActivity):
            found = self._photo_path(fotos, raw)
        if found is None and isinstance(videos, activities_mod.VideosActivity):
            found = self._video_path(videos, raw)
        return found

    # ---------------------------------------------------------------- el espejo: ver en el celular lo de la TV
    async def mirror(self) -> dict[str, Any]:
        """Lo que se ve en la TV, para que el celular lo siga (lo pregunta cada segundo, solo con el espejo abierto):
        kind = fotos, videos o nada; los datos de la foto o el video y, si es un video, por dónde va (time, en
        segundos, a la hora `at` del servidor) y si está en pausa."""
        ctl = self.ctl
        cur = ctl.current_app() if not ctl.power.asleep else None
        act = ctl.activities.get(cur) if cur in ("fotos", "videos") else None
        if act is None or not act.running():
            return {"kind": "nada", "text": "La TV no está mostrando Fotos ni Videos"}
        if isinstance(act, activities_mod.PhotosActivity):
            info = await act.photo_info()
            if not info:
                return {"kind": "nada", "text": "Esperando la foto…"}
            found = await asyncio.to_thread(self._photo_path, act, info["path"])
        else:
            raw = await act.current_path()
            info = None
            found = await asyncio.to_thread(self._video_path, act, raw) if raw else None
        if found is None:
            return {"kind": "nada", "text": "Lo que se ve en la TV no se puede mostrar acá"}
        key = (str(found[0]), found[1])
        cached = self._mirror_info
        if cached is None or cached[0] != key or time.monotonic() - cached[1] > 10:
            d = await asyncio.to_thread(self._media_info, act, found[0], found[1], info)
            self._mirror_info = (key, time.monotonic(), d)
        else:
            d = dict(cached[2])
            if info and info.get("total"):  # el número puede cambiar (otra vuelta de la lista)
                d["pos"] = f"Foto {info['index']:,} de {info['total']:,}".replace(",", ".")
        out = {"kind": cur, **d}
        if d["video"] and getattr(act, "backend", "mpv") == "mpv":
            pos, paused = await act.mpv.get("time-pos"), await act.mpv.get("pause")
            out.update({"time": float(pos or 0), "paused": bool(paused), "at": time.time()})
        elif isinstance(act, activities_mod.PhotosActivity):
            out["paused"] = bool(act.paused)
        return out

    async def mirror_control(self, do: str) -> dict[str, Any]:
        """El espejo: «prev», «next» o «pause» sobre lo que se ve en la TV (en Videos, prev y next van 10 s)."""
        ctl = self.ctl
        cur = ctl.current_app()
        act = ctl.activities.get(cur) if cur in ("fotos", "videos") else None
        if act is None or not act.running() or do not in ("prev", "next", "pause"):
            return {"ok": False, "error": "La TV no está mostrando Fotos ni Videos"}
        ctl.power.note_key()
        log.info("Celular (espejo): %s en %s", do, act.name)
        if cur == "fotos":
            await ctl.a_fotos({"prev": "previous", "next": "next", "pause": "pause"}[do])
        elif do == "pause":
            await act.play_pause()
        else:
            await act.seek(-10 if do == "prev" else 10)
        self._mirror_info = None if do != "pause" else self._mirror_info
        return {"ok": True}

    async def mirror_frame(self, query: dict[str, str]) -> tuple[int, bytes, str, dict[str, str]]:
        """Un cuadro JPEG (~1280 px) de un video de Fotos o de Videos, en el segundo t."""
        found = await asyncio.to_thread(self._view_path, query.get("p", ""))
        if found is None or found[0].suffix.lower() not in activities_mod.VIDEO_EXT:
            return 404, b"", "text/plain", {}
        try:
            t = max(0.0, float(query.get("t") or 0))
        except ValueError:
            t = 0.0
        async with self._thumb_lock:
            data = await asyncio.to_thread(_video_frame, found[0], t)
        if not data:
            return 404, b"", "text/plain", {}
        return 200, data, "image/jpeg", {"Cache-Control": "no-store"}

    async def photo_data(self, query: dict[str, str]) -> dict[str, Any]:
        """Los datos de una foto o video de Fotos (para mirarla «solo en el celular»)."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity):
            return {"ok": False, "error": "No hay Fotos"}
        raw = query.get("p", "")
        found = await asyncio.to_thread(self._photo_path, act, raw)
        if found is None:
            return {"ok": False, "error": "Esa foto no está entre las carpetas de Fotos"}
        d = await asyncio.to_thread(self._media_info, act, found[0], found[1], {"path": raw})
        return {"ok": True, **d}

    @staticmethod
    def _photo_path(act: Any, raw: str) -> tuple[Path, int] | None:
        """La foto o el video (y su tamaño) si está dentro de una de las carpetas de Fotos; si no, None."""
        try:
            path = Path(raw).resolve()
            if path.suffix.lower() not in activities_mod.IMAGE_EXT | activities_mod.VIDEO_EXT or not path.is_file():
                return None
            size = path.stat().st_size
            roots = [Path(r).resolve() for r in act.roots()]
        except (OSError, RuntimeError, ValueError):
            return None
        if not any(path.is_relative_to(r) for r in roots) or size <= 0:
            return None
        return path, size

    async def photo_thumb(self, query: dict[str, str]) -> tuple[int, bytes, str, dict[str, str]]:
        """Una miniatura JPEG (~320 px) de una foto o de un video de las carpetas de Fotos (se guardan unas
        cuantas en memoria)."""
        act = self.ctl.activities.get("fotos")
        found = None
        if isinstance(act, activities_mod.PhotosActivity):
            found = await asyncio.to_thread(self._photo_path, act, query.get("p", ""))
        if found is None:
            return 404, b"", "text/plain", {}
        path = found[0]
        data = self._thumbs.get(str(path))
        if data is None:
            async with self._thumb_lock:  # de a una: en una Pi, muchas a la vez frenan la presentación
                data = await asyncio.to_thread(_make_thumb, path)
            if data is None:
                return 404, b"", "text/plain", {}
            if len(self._thumbs) >= THUMBS_KEPT:
                self._thumbs.pop(next(iter(self._thumbs)))
            self._thumbs[str(path)] = data
        return 200, data, "image/jpeg", {"Cache-Control": "private, max-age=86400"}

    async def photo_file(self, query: dict[str, str],
                         headers: dict[str, str]) -> tuple[int, bytes | FileSlice, str, dict[str, str]]:
        """El archivo, de a pedazos y con Range (para ver un video en el celular sin bajarlo entero)."""
        act = self.ctl.activities.get("fotos")
        found = None
        # view=1 (el espejo, «solo en el celular»): para mirar, sin límite de tamaño (se trae de a pedazos lo que se
        # mira) y también los videos de Videos; bajarlo (dl=1) sigue con el límite.
        view = query.get("view") == "1" and not query.get("dl")
        if view:
            found = await asyncio.to_thread(self._view_path, query.get("p", ""))
        elif isinstance(act, activities_mod.PhotosActivity):
            found = await asyncio.to_thread(self._photo_path, act, query.get("p", ""))  # puede estar en Samba
        if found is None:
            return 404, "Ese archivo no se puede bajar\n".encode(), "text/plain; charset=utf-8", {}
        path, size = found
        if size > self.share_max and not view:
            return 413, "Demasiado grande para compartir\n".encode(), "text/plain; charset=utf-8", {}
        extra = {"Content-Disposition": _disposition("attachment" if query.get("dl") else "inline", path.name),
                 "Cache-Control": "private, max-age=3600", "Accept-Ranges": "bytes"}
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        rng = _byte_range(headers.get("range", ""), size)
        if rng is False:
            return 416, b"", "text/plain", {"Content-Range": f"bytes */{size}"}
        if rng is None:
            if query.get("dl"):
                log.info("Celular: bajo %s (%s)", path.name, _size_text(size))
            return 200, FileSlice(path, 0, size), ctype, extra
        start, end = rng
        extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        return 206, FileSlice(path, start, end - start + 1), ctype, extra

    # ---------------------------------------------------------------- escribir
    async def type_text(self, text: str, key: str) -> dict[str, Any]:
        """Escribir en la TV (buscar en Netflix o YouTube…): el texto y, si se pide, Enter o Borrar."""
        ctl = self.ctl
        text = "".join(ch for ch in text if ch.isprintable())[:200]
        if key not in ("", "Enter", "BackSpace"):
            return {"ok": False, "error": "Tecla no permitida"}
        if not text and not key:
            return {"ok": False, "error": "No hay nada para escribir"}
        if ctl.power.asleep:
            return {"ok": False, "error": "La Pi está en reposo: tocá una tecla del control primero"}
        if ctl._menu_open:
            return {"ok": False, "error": "Cerrá el menú de la TV primero (Atrás)"}
        cur = ctl.current_app()
        ctl.power.note_key()
        if cur == "netflix" and ctl.page is not None:
            info = await ctl.js("ctx")
            where, url = str(info.get("ctx") or ""), str(info.get("url") or "")
            if where == "profiles":
                return {"ok": False, "error": "Elegí el perfil en la TV primero"}
            if text and (where != "text" or "/search" in url):
                # Sin un campo de texto enfocado (o con el del buscador, que tiene la búsqueda anterior): la
                # búsqueda de Netflix con ese texto. Un PIN u otro campo sí se escribe letra por letra.
                log.info("Celular: busco en Netflix «%s»", text)
                await ctl.navigate(NETFLIX_SEARCH + urllib.parse.quote(text.strip()))
                return {"ok": True, "message": f"Buscando «{text.strip()}» en Netflix"}
            for ch in text:
                await ctl.key(ch)
            if key:
                await ctl.key("Backspace" if key == "BackSpace" else "Enter")
        elif cur == "youtube" and text and hasattr(ctl.activities[cur], "search_url"):
            return await self._youtube_search(text)
        elif cur == "navegador" and isinstance(ctl.activities[cur], activities_mod.WebActivity):
            act = ctl.activities[cur]
            try:
                info = await act.js("ctx")
                if text and info.get("ctx") != "text":  # sin un campo con el foco: una dirección o una búsqueda
                    url = await act.go(text)
                    return {"ok": True, "message": f"Abriendo {url.split('//', 1)[-1][:60]}"}
                if text:
                    await act.js("type", text, False)
                if key == "Enter":
                    r = await act.js("submit")
                    if r.get("go"):
                        await act.go(r["go"])
                    elif r.get("enter"):
                        await act.key_press("Enter")
                elif key:
                    await act.key_press("Backspace")
            except CDPError as exc:
                return {"ok": False, "error": f"No se pudo escribir en el Navegador ({exc})"}
        elif cur in TEXT_APPS:
            if text and not await keyboard.wtype_text(text):
                return {"ok": False, "error": "No se pudo escribir en la TV"}
            if key and not await keyboard.wtype_key("Return" if key == "Enter" else "BackSpace"):
                return {"ok": False, "error": "No se pudo escribir en la TV"}
        else:
            name = ctl.activities[cur].name if cur else "Sin nada abierto, la TV"
            return {"ok": False, "error": f"{name} no recibe texto"}
        log.info("Celular: escribo %d letras en %s%s", len(text), cur, f" + {key}" if key else "")
        return {"ok": True}

    async def sound(self, ident: str) -> dict[str, Any]:
        outs = await asyncio.to_thread(audio.list_outputs)
        out = next((o for o in outs if _out_id(o) == ident), None)
        if out is None:
            return {"ok": False, "error": "Esa salida ya no está"}
        log.info("Celular: sonido por %s", out.name)
        ok, msg = await audio.select(out)
        self._outputs_at = 0.0
        self._state = None
        if ok:
            await self.ctl.overlay.toast(msg, 2000)
        return {"ok": ok, "message": msg}

    async def search(self, app: str, text: str) -> dict[str, Any]:
        """Buscar en Netflix o YouTube desde el celular; si la app está cerrada, la abre primero."""
        text = " ".join("".join(ch for ch in text if ch.isprintable()).split())[:120]
        if app not in ("netflix", "youtube", "navegador") or app not in self.ctl.activities:
            return {"ok": False, "error": "Solo Netflix, YouTube y el Navegador"}
        if not text:
            return {"ok": False, "error": "Escribí qué buscar"}
        ctl = self.ctl
        act = ctl.activities[app]
        if app == "navegador":
            url = activities_mod.navegador.target_url(text, act.search)
            if act.running():
                await act.navigate(url)
                if ctl.current_app() != app:
                    await self.launch(app)
                return {"ok": True, "message": f"Abriendo {url.split('//', 1)[-1][:60]}"}
            log.info("Celular: abro el Navegador en «%s»", text)
            r = await self.launch(app, url)
            return {**r, "message": f"Abriendo {url.split('//', 1)[-1][:60]}"} if r.get("ok") else r
        if app == "youtube":
            if act.running():
                return await self._youtube_search(text)
            log.info("Celular: abro YouTube en la búsqueda «%s»", text)
            r = await self.launch("youtube", act.search_url(text))
            return {**r, "message": f"Buscando «{text}» en YouTube"} if r.get("ok") else r
        if ctl.page is None:
            r = await self.launch("netflix")
            if not r.get("ok"):
                return r
            deadline = time.monotonic() + 30
            while ctl.page is None and time.monotonic() < deadline:
                await asyncio.sleep(0.5)
            if ctl.page is None:
                return {"ok": False, "error": "Netflix no terminó de abrir: probá de nuevo"}
            await asyncio.sleep(2)  # que cargue la página (perfiles o inicio)
        return await self.type_text(text, "")

    async def _youtube_search(self, text: str) -> dict[str, Any]:
        """YouTube para TV: se reabre en su búsqueda con el texto puesto. Escribir con el teclado no sirve: la
        primera tecla abre la búsqueda y las siguientes se pierden, el campo conserva lo anterior, y Borrar con el
        campo vacío es Atrás."""
        ctl, act = self.ctl, self.ctl.activities["youtube"]
        log.info("Celular: busco en YouTube «%s»", text)
        ctl._switching = True
        ok = False
        try:
            await ctl.overlay.busy(f"Buscando «{text.strip()}» en YouTube…")
            await act.close()
            ok = await act.open(act.search_url(text))
        finally:
            ctl._switching = False
            ctl._switch_until = time.monotonic() + 5  # que no parezca que YouTube se cerró solo
            await ctl.overlay.hide()
        if not ok:
            return {"ok": False, "error": "No se pudo abrir la búsqueda de YouTube"}
        return {"ok": True, "message": f"Buscando «{text.strip()}» en YouTube"}

    # ---------------------------------------------------------------- estado
    async def state(self) -> dict[str, Any]:
        async with self._state_lock:
            if self._state is not None and time.monotonic() - self._state_at < STATE_TTL_S:
                return self._state
            self._state = await self._build_state()
            self._state_at = time.monotonic()
            return self._state

    def _mpris(self, ident: str) -> Any:
        """El MPRIS de una actividad (Tidal lo tiene en ctl.music, High Tide; las demás, propio)."""
        if ident == "tidal":
            return getattr(getattr(self.ctl, "music", None), "mpris", None)
        return getattr(self.ctl.activities.get(ident), "mpris", None)

    def _players_for(self, ident: str | None) -> list[str]:
        """Los nombres MPRIS de la app en pantalla (para preferir su reproductor)."""
        if not ident:
            return []
        mpris = self._mpris(ident)
        names = [mpris.player] if mpris is not None else []
        if ident == "netflix":
            names.append(self.ctl.browser.engine)
        return names

    async def forget_video(self, path: str) -> dict[str, Any]:
        """Quita un video de «Seguir viendo»: borra dónde quedó (como «Desde el principio», pero sin abrirlo)."""
        if not path or self.menu.allowed_folder("videos", path) is None:
            return {"ok": False, "error": "Ese video no está entre las carpetas de Videos"}
        gone = await asyncio.to_thread(resume.forget, path)
        return {"ok": True, "gone": gone}

    async def video_favorite(self, path: str) -> dict[str, Any]:
        """★ de Videos: el video `path` (uno de la lista) o, sin path, el que se está viendo en la TV."""
        act = self.ctl.activities.get("videos")
        if not isinstance(act, activities_mod.VideosActivity):
            return {"ok": False, "error": "Videos no está configurado"}
        if not path:
            path = await act.current_path()
            if not path:
                return {"ok": False, "error": "No se está viendo ningún video"}
        if self.menu.allowed_folder("videos", path) is None:
            return {"ok": False, "error": "Ese video no está entre las carpetas de Videos"}
        self._mirror_info = None
        added = await asyncio.to_thread(act.toggle_favorite, path)
        if added is None:
            return {"ok": False, "error": "No se pudo guardar la lista de favoritos"}
        n = len(act.favorites())
        log.info("Celular: %s %s", "guardo en Favoritos" if added else "saco de Favoritos", Path(path).name)
        return {"ok": True, "added": added,
                "message": f"★ Guardado en Favoritos ({n})" if added else f"Sacado de Favoritos ({n})"}

    def _app_of(self, player: str) -> str:
        """De qué app es un reproductor (para mostrarlo: «Tidal», «Videos»…)."""
        base = player.split(".")[0]
        if base in ("firefox", "chromium"):
            # Netflix y YouTube son el mismo navegador para MPRIS: la que esté en pantalla.
            cur = self.ctl.current_app()
            return self.ctl.activities[cur].name if cur in ("netflix", "youtube") else "Navegador"
        act = self._act_of(player)
        return act.name if act is not None else base

    def _act_of(self, player: str) -> Any:
        """La actividad de un reproductor MPRIS (o None)."""
        found = []
        for ident, act in self.ctl.activities.items():
            mpris = self._mpris(ident)
            if mpris is not None and (player == mpris.player or player.startswith(mpris.player + ".")):
                found.append(act)
        # Videos y Música son los dos mpv: el que esté abierto (si están los dos, el de la pantalla).
        cur = self.ctl.activities.get(self.ctl.current_app() or "")
        return min(found, key=lambda a: (a is not cur, not a.running()), default=None)

    async def _build_state(self) -> dict[str, Any]:
        ctl = self.ctl
        cur = ctl.current_app()
        tracks, (vol, muted) = await asyncio.gather(nowplaying.players(), nowplaying.volume())
        track = nowplaying.pick(tracks, self._players_for(cur))
        now = None
        if track is not None:
            now = track.to_dict()
            now["app"] = self._app_of(track.player)
            if track.art.startswith("file://"):
                self._art = urllib.parse.unquote(urllib.parse.urlparse(track.art).path)
                now["art"] = f"/api/art?v={abs(hash(self._art)) % 10 ** 8}"
            elif not track.art.startswith(("http://", "https://")):
                now["art"] = ""
            if not now["art"] and track.url.startswith("file://"):  # Música local: la tapa del disco
                now["art"] = await self.music.art_for(urllib.parse.unquote(urllib.parse.urlparse(track.url).path))
            act = self._act_of(track.player)
            if isinstance(act, activities_mod.RadioActivity):
                now["shuffle"], now["loop"] = None, ""  # en vivo no hay lista que mezclar ni repetir: sin esos botones
                if not now["art"] and act.cover_path is not None:  # la tapa que se encontró en línea para lo que suena
                    self._art = str(act.cover_path)
                    now["art"] = f"/api/art?v={abs(hash(self._art)) % 10 ** 8}"
            if isinstance(act, activities_mod.VideosActivity) and track.url.startswith("file://"):
                # ★ en el celular: si el video que se ve está en Favoritos
                now["fav"] = act.is_favorite(urllib.parse.unquote(urllib.parse.urlparse(track.url).path))
            now.pop("url", None)
            now["tidal"] = self._is_tidal(track.player)
            if now["tidal"]:
                now["liked"] = await self.tidal.liked()
        if time.monotonic() - self._outputs_at > OUTPUTS_TTL_S and audio.available():
            await self._refresh_outputs()
        if time.monotonic() - self._apps_at > APPS_TTL_S:
            self._apps = await asyncio.to_thread(self._app_list)
            self._apps_at = time.monotonic()
        for a in self._apps:
            a["current"] = a["id"] == cur
        return {
            "apps": self._apps,
            "tidal": self.tidal.available(),
            "tidal_open": bool(self.tidal.music is not None and self.tidal.music.running()),
            "text": cur in TEXT_APPS or cur == "navegador" or (cur == "netflix" and ctl.page is not None),
            "app": {"id": cur, "name": ctl.activities[cur].name if cur else ""},
            "menu": bool(ctl._menu_open),
            "asleep": bool(ctl.power.asleep),
            "sleep": ctl.sleep_timer.status(),  # temporizador para apagar (None = no hay)
            "now": now,
            "volume": {"level": vol, "muted": muted},
            "outputs": [{"id": _out_id(o), "name": o.name, "detail": _detail(o), "kind": o.kind,
                         "current": o.default} for o in self._outputs if o.paired],
            "ui": UI_VERSION,
            "avisos": avisos.avisos().unseen(),  # importantes sin ver (el número en la campanita)
            "remote": cur in self.remote_apps,  # la página abre sola su control remoto ([web] remote_apps)
            "fullscreen_prompt": self.fullscreen_prompt,  # cortina «Tocá para pantalla completa» ([web] fullscreen_prompt)
        }

    async def _refresh_outputs(self) -> None:
        try:
            self._outputs = await asyncio.to_thread(audio.list_outputs)
        except Exception:  # noqa: BLE001
            log.exception("Página del celular: no pude leer las salidas de sonido")
        self._outputs_at = time.monotonic()

    def _app_list(self) -> list[dict[str, Any]]:
        """Las apps del menú que están instaladas, en el orden del menú."""
        order = list(self.ctl.cfg.menu.get("items") or []) if hasattr(self.ctl, "cfg") else []
        order += [i for i in self.ctl.activities if i not in order]
        out = []
        for ident in order:
            act = self.ctl.activities.get(ident)
            if act is None:
                continue
            try:
                if not act.installed():
                    continue
            except Exception:  # noqa: BLE001
                continue
            icon = str(getattr(act, "icon", "") or "")
            out.append({"id": ident, "name": act.name,
                        "icon": f"/icons/{icon}" if icon.endswith(".svg") and (ICONS / icon).is_file() else ""})
        return out

    def _art_file(self) -> tuple[int, bytes, str, dict[str, str]]:
        """La tapa del tema actual cuando el reproductor la da como archivo local (solo esa, nada más)."""
        path = Path(self._art) if self._art else None
        if path is None or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            return 404, b"", "text/plain", {}
        ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        if not ctype.startswith("image/"):
            return 404, b"", "text/plain", {}
        return 200, path.read_bytes(), ctype, {"Cache-Control": "max-age=3600"}


# ---------------------------------------------------------------- HTTP mínimo
@dataclass(frozen=True)
class FileSlice:
    """Un pedazo de un archivo para mandar de a poco (una foto o un video, sin cargarlo entero en memoria)."""
    path: Path
    start: int
    length: int


def _byte_range(header: str, size: int) -> tuple[int, int] | None | Literal[False]:
    """El pedazo que pide «Range: bytes=…» (desde, hasta, inclusive). None = el archivo entero (sin Range, o uno que
    no se entiende o con varios pedazos); False = fuera del archivo (416)."""
    m = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", header or "")
    if not m or m.group(1) == m.group(2) == "":
        return None
    if m.group(1) == "":  # los últimos N
        n = int(m.group(2))
        return (max(0, size - n), size - 1) if n > 0 else False
    start = int(m.group(1))
    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    if start >= size or end < start:
        return False
    return start, end


def _size_text(n: int) -> str:
    """«3,4 MB», «100 MB», «2,9 GB»."""
    mb = n / (1024 * 1024)
    if mb >= 1024:
        txt = f"{mb / 1024:.1f} GB"
    elif mb >= 10 or mb == int(mb):
        txt = f"{mb:.0f} MB"
    else:
        txt = f"{mb:.1f} MB"
    return txt.replace(".", ",")


THUMBS_KEPT = 400
THUMB_PX = 320


def _make_thumb(path: Path) -> bytes | None:
    """La miniatura JPEG de una foto (con Pillow, leyendo la JPEG ya achicada) o de un video (un cuadro, con
    ffmpeg). None si no se puede."""
    import io  # noqa: PLC0415
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415
    except ImportError:
        return None
    try:
        if path.suffix.lower() in activities_mod.VIDEO_EXT:
            if not shutil.which("ffmpeg"):
                return None
            out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "1", "-i", str(path), "-frames:v", "1",
                                  "-vf", f"scale={THUMB_PX}:-2", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                                 capture_output=True, timeout=30, check=False).stdout
            return out or None
        with Image.open(path) as img:
            img.draft("RGB", (THUMB_PX, THUMB_PX))  # una JPEG grande se lee ya achicada (mucho más rápido)
            img = ImageOps.exif_transpose(img)
            img.thumbnail((THUMB_PX, THUMB_PX))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=72)
            return buf.getvalue()
    except Exception:  # noqa: BLE001
        log.debug("Miniatura: no pude con %s", path, exc_info=True)
        return None


def _video_frame(path: Path, t: float) -> bytes | None:
    """Un cuadro JPEG de un video en el segundo t (con ffmpeg), de hasta FRAME_PX de ancho. None si no se puede."""
    if not shutil.which("ffmpeg"):
        return None
    try:
        out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1",
                              "-vf", f"scale='min({FRAME_PX},iw)':-2", "-f", "image2", "-c:v", "mjpeg", "-q:v", "4",
                              "pipe:1"], capture_output=True, timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def _disposition(kind: str, name: str) -> str:
    """Content-Disposition con el nombre del archivo: en ASCII para los navegadores viejos y en UTF-8 (RFC 6266)."""
    plain = "".join(c if c.isascii() and c.isprintable() and c not in '"\\;' else "_" for c in name) or "foto"
    return f"{kind}; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}"


def _icon(name: str) -> tuple[int, bytes, str, dict[str, str]]:
    """Los íconos del menú (tele_cec/ui/icons/*.svg), solo por nombre: nada de rutas."""
    if not re.match(r"^[a-z0-9_-]{1,40}\.svg$", name):
        return 404, b"", "text/plain", {}
    path = ICONS / name
    if not path.is_file():
        return 404, b"", "text/plain", {}
    return 200, path.read_bytes(), "image/svg+xml", {"Cache-Control": "max-age=86400"}


def _theme_icon(name: str) -> tuple[int, bytes, str, dict[str, str]]:
    """Un ícono del tema de íconos del sistema, solo por nombre (themeicons.find valida el nombre)."""
    path = themeicons.find(name)
    if path is None:
        return 404, b"", "text/plain", {}
    kind = "image/svg+xml" if path.suffix == ".svg" else "image/png"
    return 200, path.read_bytes(), kind, {"Cache-Control": "max-age=86400"}


def _detail(o: audio.Output) -> str:
    if o.kind == "bluetooth" and o.sink_id is None:
        return "Bluetooth · desconectado (tocá para conectarlo)"
    return o.detail


def _out_id(o: audio.Output) -> str:
    return o.mac or o.node_name or o.name


def _lan_ip() -> str:
    """La IP de la Pi en la red de la casa (la de la ruta por defecto). Un socket UDP «conectado» no manda nada."""
    import socket  # noqa: PLC0415
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.254.254.254", 1))
            ip = sock.getsockname()[0]
    except OSError:
        return ""
    return "" if ip.startswith("127.") or ip == "0.0.0.0" else ip  # noqa: S104


def _hostname() -> str:
    import socket  # noqa: PLC0415
    name = socket.gethostname()
    return name if "." in name else f"{name}.local"


def _json(obj: Any, status: int = 200) -> tuple[int, bytes, str, dict[str, str]]:
    return status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", \
        {"Cache-Control": "no-store"}


def _page(name: str, headers: dict[str, str]) -> tuple[int, bytes, str, dict[str, str]]:
    """Una página, con su versión adentro. El navegador la guarda y pregunta si cambió (no-cache + ETag): si no, 304
    sin volver a mandarla. Al volver atrás o recuperar una pestaña muestra la guardada sin preguntar: si es vieja, la
    misma página lo nota por su versión y se recarga."""
    try:
        data = (STATIC / name).read_bytes().replace(VERSION_MARK, PAGES[name].encode())
    except OSError:
        return 404, b"", "text/plain", {}
    tag = f'"{hashlib.sha1(data).hexdigest()[:16]}"'
    extra = {"Cache-Control": "no-cache", "ETag": tag}
    same = tag in [t.strip().removeprefix("W/") for t in headers.get("if-none-match", "").split(",")]
    return (304 if same else 200), (b"" if same else data), "text/html; charset=utf-8", extra


def _static(name: str) -> tuple[int, bytes, str, dict[str, str]]:
    path = STATIC / name
    try:
        data = path.read_bytes()
    except OSError:
        return 404, b"", "text/plain", {}
    ctype = {"webmanifest": "application/manifest+json"}.get(path.suffix.lstrip("."), "") \
        or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype.endswith(("+json", "+xml")):
        ctype += "; charset=utf-8"
    return 200, data, ctype, {"Cache-Control": "max-age=86400"}


async def _read_request(reader: asyncio.StreamReader):
    line = await reader.readline()
    if not line:
        return None
    parts = line.decode("latin-1").strip().split()
    if len(parts) != 3:
        raise ValueError("pedido inválido")
    method, target, _ = parts
    headers: dict[str, str] = {}
    while True:
        h = await reader.readline()
        if h in (b"\r\n", b"\n", b""):
            break
        k, _, v = h.decode("latin-1").partition(":")
        headers[k.strip().lower()] = v.strip()
        if len(headers) > 64:
            raise ValueError("demasiados encabezados")
    length = int(headers.get("content-length") or 0)
    if length < 0 or length > MAX_BODY:
        raise ValueError("cuerpo demasiado grande")
    body = await reader.readexactly(length) if length else b""
    url = urllib.parse.urlsplit(target)
    query = dict(urllib.parse.parse_qsl(url.query))
    return method.upper(), url.path, query, headers, body


async def _respond(writer: asyncio.StreamWriter, status: int, body: bytes, ctype: str,
                   extra: dict[str, str] | None = None) -> None:
    writer.write(_head(status, len(body), ctype, extra) + body)
    await writer.drain()


def _head(status: int, length: int, ctype: str, extra: dict[str, str] | None) -> bytes:
    reason = {200: "OK", 206: "Partial Content", 304: "Not Modified", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
              405: "Method Not Allowed", 413: "Content Too Large", 416: "Range Not Satisfiable",
              500: "Internal Server Error"}.get(status, "OK")
    head = [f"HTTP/1.1 {status} {reason}", f"Content-Type: {ctype}",
            *([] if status == 304 else [f"Content-Length: {length}"]), "Connection: close", "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer"]
    head += [f"{k}: {v}" for k, v in (extra or {}).items()]
    return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1")


async def _respond_file(writer: asyncio.StreamWriter, status: int, part: FileSlice, ctype: str,
                        extra: dict[str, str] | None = None) -> None:
    """Manda un pedazo de archivo de a CHUNK: leer en otro hilo (puede estar en Samba) y esperar al celular."""
    fh = await asyncio.to_thread(open, part.path, "rb")
    try:
        writer.write(_head(status, part.length, ctype, extra))
        await asyncio.to_thread(fh.seek, part.start)
        left = part.length
        while left > 0:
            chunk = await asyncio.to_thread(fh.read, min(CHUNK, left))
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
            left -= len(chunk)
    finally:
        fh.close()
