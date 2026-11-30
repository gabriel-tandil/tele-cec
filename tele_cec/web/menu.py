"""El menú de actividades en la página del celular: las mismas filas que el panel de la TV y sus opciones.

- las actividades (con su ícono, el texto de abajo, «en uso» / «sonando»), como las arma el menú de la TV;
- tocar una fila hace lo mismo que OK en la TV: abrirla;
- su botoncito, lo mismo que «Carpetas ▸» / «Radios ▸» / «Conectar ▸» en la TV, y algunos más: elegir carpeta
  (Videos, Fotos), elegir la radio, elegir juego, elegir celular o dejar de compartir (Android), buscar (Netflix,
  YouTube), explorar Tidal, salida de sonido;
- cerrar la app que está abierta (vuelve el menú en la TV).

Las carpetas y los juegos que se piden desde el celular se validan contra lo configurado (no se puede abrir
cualquier carpeta de la Pi).
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import apps as activities_mod
from ..apps import photodates
from ..apps import photosearch as photosearch_mod

if TYPE_CHECKING:
    from ..controller import Controller

log = logging.getLogger("web")
ICONS = Path(__file__).resolve().parent.parent / "ui" / "icons"
MENU_TTL_S = 6.0          # source() mira carpetas (pueden estar en la red): no en cada consulta


def icon_url(icon: str) -> str:
    icon = str(icon or "")
    return f"/icons/{icon}" if icon.endswith(".svg") and (ICONS / icon).is_file() else ""


class MenuWeb:
    def __init__(self, ctl: Controller, launch):
        self.ctl = ctl
        self.launch = launch   # WebRemote.launch(ident, folder=None)
        self._items: list[dict[str, Any]] = []
        self._at = 0.0
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._at = 0.0

    # ---------------------------------------------------------------- filas
    def _option(self, ident: str, act: Any) -> tuple[str, str]:
        """El botoncito de la fila: (qué abre, cómo se llama)."""
        if isinstance(act, activities_mod.MusicActivity) and not act.command:
            return "music", "Explorar"   # artistas, discos, temas (y las carpetas)
        if isinstance(act, activities_mod.MediaActivity):
            return "folders", "Carpetas"
        if isinstance(act, activities_mod.MameActivity):
            return "games", "Juegos"
        if isinstance(act, activities_mod.AndroidActivity):
            return "android", "Conectar"
        if isinstance(act, activities_mod.RadioActivity):
            return ("radio", "Radios") if len(act.stations) > 1 else ("", "")
        if isinstance(act, activities_mod.WebActivity):
            return "sites", "Sitios"
        if isinstance(act, activities_mod.TidalActivity) or ident == "tidal":
            return "tidal", "Explorar"
        if ident in ("netflix", "youtube"):
            return "search", "Buscar"
        return "", ""

    def _row(self, e: dict[str, Any]) -> dict[str, Any]:
        ident = e["id"]
        act = self.ctl.activities.get(ident)
        option, chip = self._option(ident, act)
        return {"id": ident, "name": e["name"], "icon": icon_url(e.get("icon", "")),
                "sub": e.get("sub", ""), "enabled": bool(e.get("enabled", True)),
                "current": bool(e.get("current")), "badge": e.get("badge") or "",
                "option": option, "chip": chip, "running": bool(act is not None and act.running()),
                "background": bool(e.get("background")),
                # Videos, Música: tocar la fila (cerrada) abre su carpeta o Explorar, no arranca con todo;
                # Radio, la primera vez (sin una última que sonó): la lista para elegir
                "browse": bool((isinstance(act, activities_mod.MediaActivity) and act.browse_on_ok)
                               or (isinstance(act, activities_mod.RadioActivity) and len(act.stations) > 1
                                   and not act.has_last()))}

    def _build(self) -> list[dict[str, Any]]:
        ctl = self.ctl
        out = []
        for e in ctl._menu_entries():
            ident = e["id"]
            if ident in ("_help",):
                continue  # la ayuda es de las teclas del control
            if ident == "_sound":
                out.append({"id": "_sound", "name": e["name"], "icon": icon_url(e.get("icon", "")),
                            # la salida sola: el volumen lo muestra (y lo cambia) la barra de al lado
                            "sub": e.get("output") or e.get("sub", ""), "enabled": True, "current": False,
                            "badge": "", "option": "sound", "chip": ""})
                continue
            if e.get("group"):  # «Videos y música»: una página con las de adentro
                children = [self._row(c) for c in ctl._menu_entries(e["group"])]
                out.append({"id": ident, "group": e["group"], "name": e["name"], "icon": icon_url(e.get("icon", "")),
                            "sub": e.get("sub", ""), "enabled": True, "current": bool(e.get("current")),
                            "badge": e.get("badge") or "", "option": "group", "chip": "",
                            "running": any(c["running"] for c in children), "children": children,
                            "background": bool(e.get("background")), "bg_id": e.get("bg_id", "")})
                continue
            out.append(self._row(e))
        return out

    async def items(self) -> dict[str, Any]:
        async with self._lock:
            if time.monotonic() - self._at > MENU_TTL_S:
                try:
                    self._items = await asyncio.to_thread(self._build)
                except Exception:  # noqa: BLE001
                    log.exception("Página del celular: no pude armar el menú")
                self._at = time.monotonic()
            cur = self.ctl.current_app()
            for it in self._items:  # lo que está en pantalla cambia más seguido que el resto
                for row in it.get("children") or [it]:
                    if row["id"] in self.ctl.activities:
                        row["current"] = row["id"] == cur
                        row["running"] = self.ctl.activities[row["id"]].running()
                if it.get("children"):
                    it["current"] = any(c["current"] for c in it["children"])
                    it["running"] = any(c["running"] for c in it["children"])
            if any(it.get("background") for it in self._items):
                await self.ctl._menu_playback(self._items)  # «sonando» / «en pausa»: cambia seguido
            return {"title": "Actividades", "items": self._items}

    # ---------------------------------------------------------------- carpetas (Videos, Fotos)
    def _media(self, ident: str) -> activities_mod.MediaActivity | None:
        act = self.ctl.activities.get(ident)
        return act if isinstance(act, activities_mod.MediaActivity) else None

    def allowed_folder(self, ident: str, folder: str) -> Path | None:
        """La carpeta, si está dentro de una de las configuradas para esa app (si no, None)."""
        act = self._media(ident)
        if act is None or not folder:
            return None
        try:
            path = Path(folder).resolve()
        except (OSError, RuntimeError):
            return None
        for root in act.roots():
            try:
                path.relative_to(Path(root).resolve())
            except (ValueError, OSError):
                continue
            if path.is_dir():
                return path
            # Videos: un archivo elegido en la carpeta
            ok = act.pick_files and not act.command and path.suffix.lower() in act.exts and path.is_file()
            return path if ok else None
        return None

    async def folders(self, query: dict[str, str]) -> dict[str, Any]:
        ident = query.get("app", "")
        act = self._media(ident)
        if act is None:
            return {"error": "esa app no tiene carpetas"}
        path = None
        if query.get("path") == str(activities_mod.videos.FAVORITES_DIR) and isinstance(act, activities_mod.VideosActivity):
            path = activities_mod.videos.FAVORITES_DIR  # «★ Favoritos»: los guardados con 1
        elif query.get("path"):
            path = self.allowed_folder(ident, query["path"])
            if path is None or not path.is_dir():
                return {"error": "esa carpeta no está entre las configuradas"}
        elif query.get("default"):  # directo en la carpeta predeterminada (la que se abriría)
            path = await asyncio.to_thread(act.folder)
        title, items = await asyncio.to_thread(self.ctl._picker_entries, ident, path)
        if not items:
            return {"error": "No hay carpetas configuradas"}
        return {"title": title, "app": ident, "path": str(path) if path else "",
                "favs": isinstance(act, activities_mod.VideosActivity) and not act.command,  # ★ en cada video
                "items": [{"kind": it["kind"], "path": it["path"], "name": it["name"], "sub": it.get("sub", ""),
                           "enabled": bool(it.get("enabled", True)), "mode": it.get("mode") or "",
                           # Seguir viendo: dónde quedó (y si la fila ya es «Seguir viendo», que no pregunta)
                           "resume": round(it.get("resume") or 0), "direct": bool(it.get("direct")),
                           "fav": bool(it.get("fav"))}
                          for it in items]}

    async def dates(self, query: dict[str, str]) -> dict[str, Any]:
        """«Por fecha» de Fotos: de qué años hay fotos en esa carpeta y, con `mode` («date:2015-3..2020-6»), qué
        fechas son y cuántas fotos y videos hay."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"error": "no hay Fotos"}
        root = self.allowed_folder("fotos", query.get("path", ""))
        if root is None or not root.is_dir():
            return {"error": "esa carpeta no está entre las configuradas"}
        years = await asyncio.to_thread(act.date_years, root)
        if years is None:
            buckets = await asyncio.to_thread(act.date_buckets, root)
            return {"error": "Todavía no se recorrió esta carpeta: abrí la presentación una vez"
                    if buckets is None else "No encontré fechas en estas fotos"}
        out: dict[str, Any] = {"title": f"{act.name} · {activities_mod.photos.DATES_DIR}", "path": str(root),
                               "years": list(years), "months": list(photodates.MONTHS)}
        dm = activities_mod.photos.parse_date_mode(query.get("mode"))
        if dm:
            from ..controller.menu import dates_summary  # noqa: PLC0415
            what, count, total = await asyncio.to_thread(dates_summary, act, root, *dm)
            out.update(what=what, count=count, total=total, mode=activities_mod.photos.date_mode(*dm))
        return out

    async def search(self, query: dict[str, str]) -> dict[str, Any]:
        """Buscar fotos por texto en una carpeta configurada: sin `q`, si está el buscador (y lo empieza a cargar)
        y las últimas búsquedas; con `q`, lo encontrado (del más parecido al menos) y el modo para verlo en la TV."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"error": "no hay Fotos"}
        if not act.searcher.installed():
            return {"error": act.searcher.missing_text()}
        root = self.allowed_folder("fotos", query.get("path", ""))
        if root is None or not root.is_dir():
            return {"error": "esa carpeta no está entre las configuradas"}
        q = " ".join(str(query.get("q") or "").split())[:200]
        if not q:
            act.searcher.warm()
            return {"title": f"{act.name} · Buscar", "status": act.searcher.status(),
                    "history": await asyncio.to_thread(photosearch_mod.history)}
        files = await act.search_files(root, q)
        if files is None:
            return {"error": act.searcher.error or "No pude buscar"}
        await asyncio.to_thread(photosearch_mod.remember, q)
        en, _n = act.search_found.get(q, ("", 0))
        return {"q": q, "en": en, "total": len(files), "mode": activities_mod.photos.search_mode(q),
                "items": [{"path": f, "name": Path(f).name, "video": activities_mod.photos.is_video(f)}
                          for f in files]}

    # ---------------------------------------------------------------- Radio
    async def radio(self) -> dict[str, Any]:
        """Las emisoras, con la que suena (o la última que sonó) marcada; tocar una la pone."""
        act = self.ctl.activities.get("radio")
        if not isinstance(act, activities_mod.RadioActivity) or not act.stations:
            return {"error": "No hay radios: agregalas en [apps.radio] stations (config.toml)"}
        playing, state, song = -1, "", ""
        if act.running():
            playing, state = await act.current(), await act.playback()
            song = await act.now_playing()
        last = act.last_index() if act.has_last() else -1
        items = []
        for i, st in enumerate(act.stations):
            it = {"index": i, "name": st["name"], "current": i == playing, "sub": "", "badge": ""}
            if i == playing:
                it["badge"] = {"Playing": "sonando", "Paused": "en pausa"}.get(state, "sonando")
                it["sub"] = song
            elif playing < 0 and i == last:
                it["sub"] = "la última que sonó"
            items.append(it)
        return {"title": f"{act.name} · elegir emisora", "playing": playing, "items": items}

    # ---------------------------------------------------------------- Navegador: los sitios
    async def sites(self) -> dict[str, Any]:
        """Los sitios guardados, con el que está abierto marcado; tocar uno lo abre (y abre el Navegador si hace falta)."""
        act = self.ctl.activities.get("navegador")
        if not isinstance(act, activities_mod.WebActivity):
            return {"error": "no hay Navegador"}
        cur = await act.current_url() if act.running() else ""
        activities_mod.navegador.favicons.ensure([b["url"] for b in act.bookmarks])
        items = []
        for b in act.bookmarks:
            host = activities_mod.navegador.favicons.host_of(b["url"])
            items.append({"url": b["url"], "name": b["name"], "sub": host.removeprefix("www."),
                          "img": f"/api/favicon?h={host}" if act.favicon(b["url"]) else "",
                          "current": bool(cur) and cur.rstrip("/").startswith(b["url"].rstrip("/"))})
        return {"title": f"{act.name} · sitios", "running": act.running(), "url": cur, "items": items}

    def allowed_station(self, index: Any) -> int | None:
        act = self.ctl.activities.get("radio")
        if not isinstance(act, activities_mod.RadioActivity) or isinstance(index, bool) or not isinstance(index, int):
            return None
        return index if 0 <= index < len(act.stations) else None

    # ---------------------------------------------------------------- juegos
    async def games(self) -> dict[str, Any]:
        act = self.ctl.activities.get("juegos")
        if not isinstance(act, activities_mod.MameActivity):
            return {"error": "no hay juegos"}
        items, _sel = await asyncio.to_thread(self.ctl._games_entries)
        playing = act.current_game if act.running() else ""
        games = [{"rom": it["rom"], "name": it["name"], "sub": it.get("sub", ""), "current": bool(it.get("current"))}
                 for it in items if it.get("id") == "_game"]
        return {"title": f"{act.name} · {len(games)} juego{'s' if len(games) != 1 else ''}", "playing": playing,
                "items": games}

    def allowed_rom(self, rom: str) -> bool:
        act = self.ctl.activities.get("juegos")
        return isinstance(act, activities_mod.MameActivity) and any(g.rom == rom for g in act.games())

    # ---------------------------------------------------------------- Android
    async def android(self) -> dict[str, Any]:
        act = self.ctl.activities.get("android")
        if not isinstance(act, activities_mod.AndroidActivity):
            return {"error": "no hay Android"}
        devs = await asyncio.to_thread(act.devices)
        running = act.running()
        return {"title": f"{act.name} · conectar el celular", "running": running,
                "devices": [{"serial": d.serial, "name": d.nice_name(), "wifi": d.wifi, "ready": d.ready,
                             "sub": ("Wi‑Fi" if d.wifi else "USB") if d.ready
                             else activities_mod.android.STATE_TEXT.get(d.state, f"Celular: {d.state}"),
                             "current": running and act.serial == d.serial} for d in devs]}

    # ---------------------------------------------------------------- cerrar
    async def close(self, ident: str) -> dict[str, Any]:
        """Cerrar una app (dejar de compartir el celular, salir del juego…). Si no queda nada, vuelve el menú."""
        ctl = self.ctl
        if ident in ctl.activities and ctl.activities[ident].running():
            log.info("Celular: cierro %s", ctl.activities[ident].name)
            ctl.power.note_key()
        try:
            return await ctl.close_activity(ident)
        finally:
            self.invalidate()
