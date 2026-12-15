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
import random
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import apps as activities_mod
from ..apps import mapview, photodates, photomap
from ..apps import photosearch as photosearch_mod
from ..system.procs import LOG_DIR
from . import themeicons

if TYPE_CHECKING:
    from ..controller import Controller

log = logging.getLogger("web")
ICONS = Path(__file__).resolve().parent.parent / "ui" / "icons"
MENU_TTL_S = 6.0          # source() mira carpetas (pueden estar en la red): no en cada consulta


def icon_url(icon: str) -> str:
    """El ícono que muestra la TV, para el celular: un SVG propio o uno del tema del sistema (carpeta, play…)."""
    icon = str(icon or "")
    if icon.endswith(".svg"):
        return f"/icons/{icon}" if (ICONS / icon).is_file() else ""
    return themeicons.url(icon) if icon.isascii() else ""


PHOTO_PREVIEW = 150   # cuántas miniaturas manda al celular un filtro de Fotos
LIST_PAGE = 500      # «solo en el celular»: de a cuántas manda la lista de un filtro
LIST_KEEP_S = 900    # y cuánto se guarda la lista armada (para las páginas siguientes)
MAP_STATE_S = 120     # el mapa del celular: cuánto se guardan los puntos (dónde hay fotos) entre un toque y otro


def _count_n(n: int, unit: tuple[str, str]) -> str:
    return f"{n:,} {unit[0] if n == 1 else unit[1]}".replace(",", ".") if n else "ninguna foto"


class MenuWeb:
    def __init__(self, ctl: Controller, launch):
        self.ctl = ctl
        self.launch = launch   # WebRemote.launch(ident, folder=None)
        self._items: list[dict[str, Any]] = []
        self._at = 0.0
        self._lock = asyncio.Lock()
        self._map_states: dict[str, tuple[float, mapview.MapState]] = {}   # el mapa de Fotos del celular
        self._map_png: Path | None = None
        self._lists: dict[tuple, tuple[float, list[str], str, int]] = {}   # «solo en el celular»: las listas armadas

    def invalidate(self) -> None:
        self._at = 0.0

    # ---------------------------------------------------------------- filas
    def _option(self, ident: str, act: Any) -> tuple[str, str]:
        """El botoncito de la fila: (qué abre, cómo se llama)."""
        if isinstance(act, activities_mod.MusicActivity) and not act.command:
            return "music", "Más…"   # artistas, discos, temas (y las carpetas)
        if isinstance(act, activities_mod.MediaActivity):
            return "folders", "Más…"   # carpetas, favoritos; en Fotos también fechas, buscar, mapa, viajes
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
            return {"error": "Esa app no tiene carpetas"}
        path = None
        if query.get("path") == str(activities_mod.videos.FAVORITES_DIR) and isinstance(act, activities_mod.VideosActivity):
            path = activities_mod.videos.FAVORITES_DIR  # «★ Favoritos»: los guardados con 1
        elif query.get("path"):
            path = self.allowed_folder(ident, query["path"])
            if path is None or not path.is_dir():
                return {"error": "Esa carpeta no está entre las configuradas"}
        elif query.get("default"):  # directo en la carpeta predeterminada (la que se abriría)
            path = await asyncio.to_thread(act.folder)
        title, items = await asyncio.to_thread(self.ctl._picker_entries, ident, path)
        if not items:
            return {"error": "No hay carpetas configuradas"}
        return {"title": title, "app": ident, "path": str(path) if path else "",
                "favs": isinstance(act, activities_mod.VideosActivity) and not act.command,  # ★ en cada video
                "items": [{"kind": it["kind"], "path": it["path"], "name": it["name"],
                           "icon": icon_url(it.get("icon", "")),  # el mismo de la TV (carpeta de colores, etc.)
                           "sub": it.get("sub", "").split(" · OK para elegir")[0],  # (en el celular se toca)
                           "enabled": bool(it.get("enabled", True)), "mode": it.get("mode") or "",
                           # Seguir viendo: dónde quedó (y si la fila ya es «Seguir viendo», que no pregunta)
                           "resume": round(it.get("resume") or 0), "direct": bool(it.get("direct")),
                           "fav": bool(it.get("fav")),
                           # Fotos «▶ Ver esta carpeta»: solo fotos, fotos y videos o solo videos (se elige al tocarla)
                           "choices": [{"name": c["name"], "sub": c.get("count", c["sub"]), "mode": c["mode"] or "",
                                        "enabled": c["enabled"]} for c in it.get("choices") or []],
                           "order_fallback": it.get("order_fallback", "")}   # (la fila «Orden» de ¿Qué ver?)
                          for it in items]}

    async def photo_filter(self, query: dict[str, str]) -> dict[str, Any]:
        """Fotos filtradas en una carpeta configurada (texto, personas, fechas y qué se ve, juntos): sin `mode`, lo
        que hace falta para elegir (de qué años hay fotos, las personas, si está el buscador, las últimas búsquedas; lo
        empieza a cargar);
        con `mode` («filter:…»), cuántas hay, las primeras (para verlas en miniatura) y el modo para la TV."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"error": "No hay Fotos"}
        root = self.allowed_folder("fotos", query.get("path", ""))
        if root is None or not root.is_dir():
            return {"error": "Esa carpeta no está entre las configuradas"}
        self.ctl.power.last_activity = time.monotonic()  # alguien la usa desde el celular: el indexado espera
        getattr(self.ctl, "index_stop_now", lambda: None)()
        photos = activities_mod.photos
        if not query.get("mode"):
            t0 = time.monotonic()
            took = []
            years = await asyncio.to_thread(act.date_years, root)
            took.append(f"años {time.monotonic() - t0:.2f} s")
            # Texto, personas y lugar: solo donde hay índice (la colección; ver PhotosActivity.heavy_in)
            searching = act.search_in(root)   # (el celular lo carga al abrir la pantalla: photo_search_warm)
            people = []
            if act.faces_in(root):
                from ..controller.menu import people_rows  # noqa: PLC0415
                people = [{"id": p["id"], "name": p["name"], "sub": p["sub"], "face": p.get("face")}
                          for p in await asyncio.to_thread(people_rows, act)]
                took.append(f"personas {time.monotonic() - t0:.2f} s")
            places = []
            if act.places_in(root):  # los lugares con fotos (para elegir uno por nombre)
                ms = await mapview.load(act, root)
                places = [{"name": n, "lat": round(la, 5), "lon": round(lo, 5), "km": mapview.place_km(la), "count": c}
                          for n, la, lo, c in mapview.all_places(ms)]
                took.append(f"lugares {time.monotonic() - t0:.2f} s")
            log.info("Buscar y filtrar (celular): %s (acumulado)", " · ".join(took))
            if years is None and not searching and not people and not places:
                buckets = await asyncio.to_thread(act.date_buckets, root)
                return {"error": "Todavía no se recorrió esta carpeta: abrí la presentación una vez"
                        if buckets is None else "No se encontraron fechas en estas fotos"}
            return {"title": f"{act.name} · {act.filter_title(root)}", "path": str(root),
                    "years": list(years) if years else None, "months": list(photodates.MONTHS),
                    "search": searching, "status": act.searcher.status() if searching else "", "people": people,
                    "places": places, "map": bool(places) and photomap.available(),
                    "n": act.search_results(), "counts": list(photos.SEARCH_COUNTS),
                    "history": await asyncio.to_thread(photosearch_mod.history) if searching else []}
        if query.get("n", "").isdigit() and int(query["n"]) in photos.SEARCH_COUNTS:
            await asyncio.to_thread(act.set_search_results, int(query["n"]))  # (queda para las próximas, también en la TV)
        flt = photos.parse_filter(query.get("mode"))
        if flt is None:
            return {"error": "Elegí personas, fechas, un lugar o escribí qué buscar"}
        if flt.q and not act.searcher.installed():
            return {"error": act.searcher.missing_text()}
        files = await act.filter_files(root, flt)
        if files is None:
            return {"error": act.searcher.error or "No se pudo buscar"}
        tail: set[str] = set()
        if flt.q:
            await asyncio.to_thread(photosearch_mod.remember, flt.q)
        else:
            # de la más vieja (como en la TV, sin elegir con 2); con un día elegido, las de fecha aproximada al final
            tail = await asyncio.to_thread(act.approx_tail, files, flt.mode())
            head = await asyncio.to_thread(act.date_sort, [f for f in files if f not in tail])
            files = head + (await asyncio.to_thread(act.date_sort, [f for f in files if f in tail]) if tail else [])
        videos = sum(1 for f in files if photos.is_video(f))
        from ..controller.menu import _count_text  # noqa: PLC0415
        count = _count_text(len(files) - videos, videos, act.unit) or act.filter_fail_text(flt)
        if tail:
            count += f" · {len(tail)} con fecha aproximada, al final"
        return {"what": flt.name(), "mode": flt.mode(), "total": len(files), "photos": len(files) - videos, "videos": videos,
                "count": count,
                "items": [{"path": f, "name": Path(f).name, "video": photos.is_video(f)} for f in files[:PHOTO_PREVIEW]]}

    def photo_order(self, mode: str, fallback: str = "", step: bool = False) -> dict[str, Any]:
        """El orden con que van a arrancar unas fotos (la fila «Orden» de ¿Qué ver?); step: pasar al siguiente
        (queda elegido, como 2 en el control o OK sobre esa fila en la TV)."""
        from ..controller.menu import _order_item, _order_next  # noqa: PLC0415
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"ok": False, "error": "Fotos no está"}
        fallback = fallback if fallback in activities_mod.photos.ORDERS else ""
        item = _order_item(act, mode or "mixed", fallback)
        if step:
            item = _order_next(act, item)
        return {"ok": True, "name": item["name"]}

    def photo_search_status(self) -> dict[str, Any]:
        """El buscador por texto de Fotos: «listo», «preparando» o «apagado» (con el error, si no arrancó)."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or not act.searcher.installed():
            return {"status": "apagado", "error": "No hay buscador"}
        return {"status": act.searcher.status(), "error": act.searcher.error}

    def photo_search_warm(self) -> dict[str, Any]:
        """El celular abrió Buscar y filtrar: el buscador se empieza a cargar de fondo (tarda hasta un minuto)."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or not act.searcher.installed():
            return {"ok": False, "error": "No hay buscador"}
        self.ctl.power.last_activity = time.monotonic()
        act.searcher.warm()
        return {"ok": True, "status": act.searcher.status()}

    async def photo_list(self, query: dict[str, str]) -> dict[str, Any]:
        """«Solo en el celular»: toda la lista de un filtro de Fotos, en el orden en que la mostraría la TV, de a
        páginas (offset, limit ≤ LIST_PAGE). Al azar: mezclada con `seed` (vuelve en la respuesta: las páginas
        siguientes la mandan para que sea la misma mezcla). La lista armada se guarda un rato (varias páginas)."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"error": "No hay Fotos"}
        if query.get("path"):
            root = self.allowed_folder("fotos", query["path"])
        else:   # sin carpeta: la que abriría OK sobre Fotos
            root = await asyncio.to_thread(act.folder)
        if root is None or not root.is_dir():
            return {"error": "Esa carpeta no está entre las configuradas"}
        photos = activities_mod.photos
        mode = query.get("mode") or ""
        flt = photos.parse_filter(mode)
        if flt is not None:
            mode = flt.mode()
        elif not mode:
            mode = "photos"   # (como OK sobre Fotos en la TV)
        elif mode not in photos.ALL_MODES:
            return {"error": "Elegí personas, fechas, un lugar o escribí qué buscar"}
        try:
            offset = max(0, int(query.get("offset") or 0))
            limit = max(1, min(LIST_PAGE, int(query.get("limit") or LIST_PAGE)))
            seed = int(query.get("seed") or 0)
        except ValueError:
            return {"error": "Pedido inválido"}
        self.ctl.power.last_activity = time.monotonic()
        key = (str(root), mode, seed)
        cached = self._lists.get(key)
        if cached is None or time.monotonic() - cached[0] > LIST_KEEP_S:
            if flt is not None and flt.q and not act.searcher.installed():
                return {"error": act.searcher.missing_text()}
            files, fail = await act.slideshow_files(root, mode, flt)
            if not files:
                return {"error": fail or "No hay nada para mostrar"}
            order, files = await asyncio.to_thread(act.ordered, files, mode)
            if order == "random":
                seed = seed or random.randrange(1, 2 ** 31)
                key = (str(root), mode, seed)
                files = await asyncio.to_thread(act.mix, list(files), mode, random.Random(seed))
            else:
                seed = 0
            if len(self._lists) > 4:
                self._lists.clear()
            self._lists[key] = (time.monotonic(), files, order, seed)
            cached = self._lists[key]
        _t, files, order, seed = cached
        part = files[offset:offset + limit]
        what = flt.name() if flt is not None else {photos.TODAY: "un día como hoy", photos.FAVORITES: "★ favoritas",
                                                        photos.ALL_FAVORITES: "★ favoritas"}.get(
            mode, photos.MODE_NAMES.get(mode, mode))
        return {"what": what, "mode": mode, "total": len(files), "offset": offset, "order": order,
                "path": str(root),
                "seed": seed, "delay_s": float(act.cfg.get("delay_s", 8) or 8),
                "items": [{"path": f, "name": Path(f).name, "video": photos.is_video(f)} for f in part]}

    async def photo_map(self, query: dict[str, str]) -> dict[str, Any]:
        """El mapa de las fotos para el celular: lat, lon y z (o tap=x,y: centrar donde se tocó, en partes del
        ancho y el alto; zoom=±1; go=N: al lugar N de la lista). Devuelve la imagen, cuántas hay en la zona del medio,
        los lugares con más fotos y el modo para verlas en la TV."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"error": "No hay Fotos"}
        if not photomap.available():
            return {"error": "Para el mapa falta instalar Pillow"}
        root = self.allowed_folder("fotos", query.get("path", ""))
        if root is None or not root.is_dir():
            return {"error": "Esa carpeta no está entre las configuradas"}
        self.ctl.power.last_activity = time.monotonic()  # alguien la usa desde el celular: el indexado espera
        getattr(self.ctl, "index_stop_now", lambda: None)()
        # Con `base` (el filtro de «Buscar y filtrar», sin el lugar): solo esas fotos, para elegir dónde.
        base = activities_mod.photos.parse_filter(query.get("base") or "")
        if base is not None:
            base = base.replace(near=None, where="")
            if base.empty:
                base = None if base.kind == "mixed" else base
        key = str(root) + "|" + (base.mode() if base is not None else "")
        cached = self._map_states.get(key)
        if cached is None or time.monotonic() - cached[0] > MAP_STATE_S:
            if len(self._map_states) > 8:
                self._map_states.clear()
            st = await mapview.load(act, root, base)
            self._map_states[key] = (time.monotonic(), st)
        else:
            st = cached[1]
        if not st.points:
            if base is not None:
                return {"error": f"Ninguna de «{base.name()}» dice dónde se sacó"}
            return {"error": "Todavía no se sabe dónde se sacó ninguna foto" + (f" ({st.reading})" if st.reading else "")}
        try:
            if query.get("lat") and query.get("lon"):
                st.lat, st.lon = float(query["lat"]), float(query["lon"])
            if query.get("z"):
                st.zoom = int(query["z"])
            mapview.zoom(st, 0)  # dentro de los límites
            if query.get("tap"):
                fx, fy = (float(v) for v in query["tap"].split(","))
                # (arrastrando con el dedo se puede ir hasta una pantalla entera para cada lado)
                mapview.pan(st, max(-1.0, min(2.0, fx)) - 0.5, max(-1.0, min(2.0, fy)) - 0.5)
            if query.get("zoom"):
                mapview.zoom(st, 1 if int(query["zoom"]) > 0 else -1)
            if query.get("go"):
                mapview.go(st, int(query["go"]))
        except ValueError:
            return {"error": "Pedido inválido"}
        extra: dict[str, Any]
        if query.get("tiles") == "1":
            # El celular arma el mapa con los mosaicos sueltos (/api/fotos/mosaico, ya precargando alrededor de lo
            # que se ve): acá solo van los círculos de las fotos de la zona (y de un poco más, para arrastrar).
            dots = await asyncio.to_thread(mapview.near_dots, st)
            extra = {"dots": dots, "size": list(mapview.SIZE), "circle": mapview.CIRCLE, "status": st.reading}
        else:
            tiles = str(act.cfg.get("map_tiles") or photomap.TILES)
            out, failed = await asyncio.to_thread(mapview.render, st, LOG_DIR / "celular", tiles)
            self._map_png = out
            extra = {"img": f"/api/fotos/mapa.png?v={st.n}",
                     "status": "Sin conexión: faltan partes del mapa" if failed else st.reading}
        n = await asyncio.to_thread(mapview.inside, st)
        name = await asyncio.to_thread(mapview.where, st)
        return {**extra, "lat": round(st.lat, 6), "lon": round(st.lon, 6),
                "z": st.zoom, "where": name, "count": n, "km": mapview.km_text(mapview.radius_km(st)),
                "km_n": round(mapview.radius_km(st), 2),
                "count_text": _count_n(n, act.unit), "mode": mapview.view_filter(st).mode() if n else "",
                "places": [{"name": p, "count": c} for p, _la, _lo, c in st.places]}

    async def photo_trips(self, query: dict[str, str]) -> dict[str, Any]:
        """Los viajes armados solos (del más nuevo al más viejo), con el modo para verlos en la TV."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return {"error": "No hay Fotos"}
        root = self.allowed_folder("fotos", query.get("path", ""))
        if root is None or not root.is_dir():
            return {"error": "Esa carpeta no está entre las configuradas"}
        self.ctl.power.last_activity = time.monotonic()
        getattr(self.ctl, "index_stop_now", lambda: None)()
        from ..controller.menu import split_hidden, trip_rows  # noqa: PLC0415
        rows, hidden = split_hidden(act, trip_rows(act, await asyncio.to_thread(act.trip_list, root)))
        P = activities_mod.photos
        return {"title": f"{act.name} · Viajes ({len(rows)})",
                "items": [{"name": r["title"], "sub": r["sub"], "place": r["place"],
                           "mode": P.Filter(days=(r["first"], r["last"]), trip=r["title"]).mode()} for r in rows],
                # los lugares ocultos (con cuántos viajes): se muestran al final para poder volver a mostrarlos
                "hidden": [{"place": p, "trips": n} for p, n in hidden]}

    async def photo_hide_place(self, place: str, hidden: bool) -> dict[str, Any]:
        """Ocultar (o volver a mostrar) en Viajes todos los viajes a un lugar."""
        act = self.ctl.activities.get("fotos")
        place = place.strip()
        if not isinstance(act, activities_mod.PhotosActivity) or not place or len(place) > 120:
            return {"ok": False, "error": "No se pudo"}
        if not await asyncio.to_thread(act.set_place_hidden, place, hidden):
            return {"ok": False, "error": "No se pudo guardar"}
        return {"ok": True}

    def photo_map_png(self) -> Path | None:
        return self._map_png

    async def photo_map_tile(self, query: dict[str, str]) -> bytes | None:
        """Un mosaico del mapa para el celular (el guardado en la Pi o pedido a internet, que queda guardado)."""
        act = self.ctl.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or not act.cfg.get("places", True):
            return None
        try:
            z, x, y = int(query.get("z", "")), int(query.get("x", "")), int(query.get("y", ""))
        except ValueError:
            return None
        return await photomap.tile(z, x, y, str(act.cfg.get("map_tiles") or photomap.TILES))

    # ---------------------------------------------------------------- Radio
    async def radio(self) -> dict[str, Any]:
        """Las emisoras, con la que suena (o la última que sonó) marcada; tocar una la pone."""
        act = self.ctl.activities.get("radio")
        if not isinstance(act, activities_mod.RadioActivity) or not act.stations:
            return {"error": "No hay radios: se agregan en la configuración"}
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
            return {"error": "No hay Navegador"}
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
            return {"error": "No hay juegos"}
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
            return {"error": "No hay Android"}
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
