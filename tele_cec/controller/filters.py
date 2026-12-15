"""La pantalla de filtros de Fotos, en la TV: todo lo que se puede elegir, junto, en una lista.

Se abre con 4 mientras se miran fotos (sobre la presentación, que se pausa) o desde Carpetas ▸ «Buscar y filtrar»:

  ▶ Ver: 1.234 fotos y 20 videos        (cuántas quedan con todo lo elegido; OK las muestra: con «fotos y
                                         videos» en «Fotos o videos», antes pregunta qué ver)
  Texto: «playa»                        (OK: escribir; los números también empiezan a escribir)
  Personas: Persona A y Persona B
  Fechas: 2015 a 2020
  Lugar: cerca de Bariloche             (OK: buscar un lugar por nombre o elegirlo en el mapa)
  Viaje: —                              (un viaje reemplaza las fechas y el lugar)
  Fotos o videos: fotos y videos        (OK: solo fotos, fotos y videos o solo videos)
  ✕ Sacar todos los filtros

OK en una fila abre el elector de siempre (el de 3, 0, 6, 7…), con lo demás ya elegido; lo que se elige ahí vuelve
a esta lista en vez de abrir las fotos, así se suman criterios. Rojo saca el de la fila. Atrás: sobre la presentación,
sigue como estaba (lo elegido acá no cambia nada hasta ▶ Ver). Las teclas sueltas (3, 0, 5, 6, 7) siguen andando.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from .. import apps as activities_mod
from ..apps import mapview
from .menu import ORDER_ROW_SUB, T9_KEYS, _count_text, _order_item, _order_next, _plural, t9_digits

log = logging.getLogger("tele")

FILTERS_HINT = "▲ ▼ elegir · OK cambiar · Rojo sacar ese · Números escribir qué buscar · Atrás volver"
FILTERS_HINT_NO_TEXT = "▲ ▼ elegir · OK cambiar · Rojo sacar ese · Atrás volver"   # (sin buscador en esa carpeta)
PLACES_MAX = 400


def _filter_of(mode: str) -> activities_mod.photos.Filter:
    P = activities_mod.photos
    return P.parse_filter(mode) or P.Filter(mode if mode in P.MODES else "mixed")


class FiltersMenuMixin:
    # ------------------------------------------------------------ abrir
    async def filters_open(self, root: Path, fotos: activities_mod.PhotosActivity | None = None,
                           base: activities_mod.photos.Filter | None = None, sel: int = 0) -> None:
        """La pantalla de filtros. Con `fotos` (4 mientras se mira), arranca con lo que se está mirando; con `base`,
        con ese filtro (al volver con ■ desde lo que se abrió)."""
        act = self.activities["fotos"]
        assert isinstance(act, activities_mod.PhotosActivity)
        self.warm_people()   # por si se elige «Personas»
        st: dict[str, Any] = {"root": root, "resume": False, "over_show": fotos is not None, "child": False,
                              "sel": sel, "counts": {}}
        if fotos is not None:
            st["base"] = _filter_of(fotos.mode)
            st["playing"] = fotos.mode
            st["resume"] = not fotos.paused
            if st["resume"]:
                await fotos.toggle_pause()
            self._menu_from_ctx = self._ctx
        else:
            st["base"] = base or activities_mod.photos.Filter()   # (sin nada elegido: ▶ Ver pregunta qué ver)
        self._filters = st
        self._menu_mode, self._menu_open = "filters", True
        await self._filters_render()
        log.info("Menú: Fotos · %s (%s)", act.filter_title(root), st["base"].name())

    def _filters_played(self) -> activities_mod.photos.Filter | None:
        """El filtro con que se abrieron las fotos desde la pantalla de filtros (para volver a ella con ■)."""
        return self._filters.get("played")

    # ------------------------------------------------------------ cuántas
    async def _filters_count(self, flt) -> tuple[int, int] | None:
        """(fotos, videos) que pasan todo menos el texto (el texto ordena por parecido dentro de esas). None si no
        se pudo (el buscador no anda)."""
        st = self._filters
        act = self.activities["fotos"]
        rest = flt.replace(q="")
        key = rest.mode() if not rest.empty else rest.kind
        if key in st["counts"]:
            return st["counts"][key]
        if rest.empty:
            files = act.only_kind(await asyncio.to_thread(act.mode_files, st["root"], "mixed"), rest.kind)
        else:
            files = await act.filter_files(st["root"], rest)
        if files is None:
            return None
        videos = sum(1 for f in files if activities_mod.photos.is_video(f))
        st["counts"][key] = (len(files) - videos, videos)
        return st["counts"][key]

    # ------------------------------------------------------------ la lista
    def _filters_items(self, flt, counts: tuple[int, int] | None) -> list[dict]:
        st = self._filters
        act = self.activities["fotos"]
        P = activities_mod.photos
        root = str(st["root"])

        def row(field: str, name: str, sub: str, icon: str, enabled: bool = True) -> dict:
            return {"kind": "play", "path": root, "name": name, "sub": sub, "icon": icon, "enabled": enabled,
                    "current": False, "field": field}
        n = sum(counts) if counts else 0
        what = _count_text(counts[0], counts[1], act.unit) if counts and n else "ninguna"
        if flt.q:
            go = (f"▶ Ver las más parecidas a «{flt.q}»", f"entre {what}" if n else "No hay ninguna con lo demás")
        else:
            go = ("▶ Ver: " + what if n else "▶ Ver: no hay ninguna con todo esto",
                  (P.MODE_NAMES[flt.kind][:1].upper() + P.MODE_NAMES[flt.kind][1:] if flt.kind != "mixed"
                   else "Toda la carpeta") if flt.empty else " · ".join(flt.parts_text()))
        items = [row("go", go[0], go[1] if n else "Sacá algún filtro (Rojo sobre su fila)", "fotos.svg", bool(n))]
        items[0]["key_dots"] = not n   # «Rojo» con su punto de color (lo otro son los filtros: nombres, lugares)
        # Texto, personas y lugar: solo donde hay índice (la colección; ver PhotosActivity.heavy_in). Si ya están
        # elegidos, quedan igual, para poder sacarlos.
        if act.search_in(root) or flt.q:   # (con texto, aunque falte el buscador: para poder sacarlo)
            items.append(row("q", f"Texto: «{flt.q}»" if flt.q else "Texto: —",
                             "Escribir qué se ve: «perro en la playa»", "buscar.svg"))
        if act.faces_in(root) or flt.people:
            items.append(row("people", "Personas: " + (flt.who or f"{len(flt.people)}") if flt.people else "Personas: —",
                             "Varias: donde están juntas", "personas.svg"))
        items.append(row("dates", "Fechas: " + P.date_range_text(flt.start, flt.end, flt.d1, flt.d2) if flt.dated else "Fechas: —",
                         "Un día, un mes o un año (o desde y hasta)", "calendario.svg"))
        if act.places_in(root) or flt.near or flt.days:
            items.append(row("place", f"Lugar: cerca de {flt.where}" if flt.near and flt.where
                             else "Lugar: este lugar" if flt.near else "Lugar: —",
                             f"a menos de {mapview.km_text(flt.near[2])}" if flt.near
                             else "Buscar un lugar por nombre, o elegirlo en el mapa", "mapa.svg"))
            items.append(row("trip", f"Viaje: {flt.trip or P.days_text(*flt.days)}" if flt.days else "Viaje: —",
                             "Un viaje reemplaza las fechas y el lugar", "viajes.svg"))
        items.append(row("kind", f"Fotos o videos: {P.MODE_NAMES[flt.kind]}",
                         "Con fotos y videos, ▶ Ver pregunta qué ver" if flt.kind == "mixed"
                         else "Solo fotos, fotos y videos o solo videos", "fotos.svg"))
        order = _order_item(act, self._filter_mode(flt))
        items.append(row("order", order["name"], ORDER_ROW_SUB, order["icon"]))
        if not flt.empty:
            items.append(row("clear", "✕ Sacar todos los filtros", "Queda toda la carpeta", "fotos.svg"))
        return items

    async def _filters_render(self, note: str = "") -> None:
        st = self._filters
        flt = st["base"]
        if not st.get("counted"):
            await self.overlay.busy("Contando…")
        counts = await self._filters_count(flt)
        st["counted"] = True
        if self._menu_mode != "filters" or self._filters is not st:
            return
        items = self._filters_items(flt, counts)
        st["sel"] = max(0, min(st["sel"], len(items) - 1))
        self._menu_items, self._menu_sel = items, st["sel"]
        act = self.activities["fotos"]
        title = f"Fotos · {act.filter_title(st['root'])}"   # («Filtrar» solo, donde no hay qué buscar)
        hint = FILTERS_HINT if act.search_in(st["root"]) else FILTERS_HINT_NO_TEXT
        await self.overlay.show(items, st["sel"], title=title, numbers=False, hint=note or hint)
        self._menu_restart_timer()

    # ------------------------------------------------------------ teclas
    async def _filters_key(self, sub: str, rest: str = "") -> None:
        st = self._filters
        items = self._menu_items
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        field = item.get("field", "")
        flt = st["base"]
        P = activities_mod.photos
        if sub in ("up", "previous", "prev", "down"):
            if items:
                self._menu_sel = st["sel"] = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub == "pick" and rest.isdigit():
            if self.activities["fotos"].search_in(st["root"]):  # empezar a escribir qué buscar
                await self._filters_child("q")
                if self._menu_mode == "search":
                    self._search["text"] = ""   # un texto nuevo (el de antes se cambia con OK en su fila)
                    await self._search_key("pick", rest)
            else:
                self._menu_restart_timer()
        elif sub == "delete":
            new = {"q": lambda: flt.replace(q=""), "people": lambda: flt.replace(people=(), who=""),
                   "dates": lambda: flt.replace(start=None, end=None),
                   "place": lambda: flt.replace(near=None, where=""),
                   "trip": lambda: flt.replace(days=None, trip=""), "kind": lambda: flt.replace(kind="mixed"),
                   }.get(field)
            if new is None or new() == flt:
                self._menu_restart_timer()
                return
            st["base"] = new()
            await self._filters_render()
        elif sub == "ok":
            if field == "go":
                if flt.kind == "mixed":
                    await self.kinds_open(ask=True)   # ¿solo fotos, fotos y videos o solo videos? y las muestra
                else:
                    await self._filters_go()   # ya se eligió qué se ve
            elif field == "kind":
                await self.kinds_open(ask=False)
            elif field == "order":
                await asyncio.to_thread(_order_next, self.activities["fotos"],
                                        _order_item(self.activities["fotos"], self._filter_mode(flt)))
                await self._filters_render()
            elif field == "clear":
                st["base"] = P.Filter(flt.kind)
                await self._filters_render()
            elif field:
                await self._filters_child(field)
            else:
                self._menu_restart_timer()
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            if st.get("over_show"):
                await self.menu_close()  # sobre la presentación: sigue como estaba
            else:
                await self._picker_show("fotos", self._picker_path, self._menu_act_sel_kind("filter"))
        else:
            self._menu_restart_timer()

    async def filters_char(self, ch: str) -> None:
        """Una letra del teclado de la Pi sobre la pantalla de filtros: empieza a escribir qué buscar."""
        if ch == "\b" or not self.activities["fotos"].searcher.installed():
            return
        await self._filters_child("q")
        if self._menu_mode == "search":
            self._search["text"] = ""
            await self.menu_char(ch)

    async def _filters_go(self) -> None:
        st = self._filters
        flt = st["base"]
        mode = self._filter_mode(flt)
        if st.get("over_show") and mode == (self._filter_mode(_filter_of(st.get("playing", ""))) if st.get("playing")
                                            else None):
            await self.menu_close()  # lo mismo que se estaba mirando: sigue
            return
        st["played"] = flt
        log.info("Menú: Fotos, %s", flt.name())
        busy = f"Buscando «{flt.q}»…" if flt.q else "Abriendo Fotos…"
        await self._fotos_reopen(str(st["root"]), mode, busy, ask=False)   # (ya se preguntó qué ver)

    # ------------------------------------------------------------ los electores, desde acá
    async def _filters_child(self, field: str) -> None:
        """Abre el elector de esa fila con lo demás ya elegido; lo que se elija vuelve acá (ver _fotos_reopen)."""
        st = self._filters
        root, flt = st["root"], st["base"]
        st["child"] = True
        if field == "q":
            await self.search_open(root, base=flt)
        elif field == "people":
            await self.people_open(root, base_flt=flt)
        elif field == "dates":
            await self.dates_open(root, base=flt)
        elif field == "place":
            await self.places_open()
        elif field == "trip":
            await self.trips_open(root, base_flt=flt)
        if self._menu_mode == "filters":   # no se pudo abrir (sin fechas, sin buscador…): sigue acá
            st["child"] = False

    async def _filters_child_done(self, mode: str) -> None:
        """Se eligió algo en un elector abierto desde acá: vuelve a la lista con eso."""
        st = self._filters
        st["child"] = False
        st["base"] = _filter_of(mode)
        self._menu_mode = "filters"
        await self._filters_render()

    async def _filters_back(self) -> bool:
        """Atrás en un elector: si se abrió desde la pantalla de filtros, vuelve a ella sin cambiar nada."""
        st = self._filters
        if not st.get("child") or self._menu_mode in ("filters",):
            return False
        st["child"] = False
        self._menu_mode = "filters"
        await self._filters_render()
        return True

    # ------------------------------------------------------------ Fotos o videos / ▶ Ver: ¿solo fotos, fotos y videos…?
    async def kinds_open(self, ask: bool = False) -> None:
        """Solo fotos, fotos y videos o solo videos: la fila «Fotos o videos» (OK elige y vuelve a la lista) o, con ask,
        la pregunta de ▶ Ver (OK empieza, con la de la última vez marcada)."""
        st = self._filters
        st["kinds_ask"] = ask
        act = self.activities["fotos"]
        P = activities_mod.photos
        flt = st["base"]
        self._menu_mode = "kinds"
        counts = await self._filters_count(flt.replace(kind="mixed"))
        if self._menu_mode != "kinds" or self._filters is not st:
            return
        pn, vn = counts if counts else (None, None)
        subs = {"photos": _plural(pn, act.unit) if pn is not None else "",
                "mixed": _count_text(pn, vn, act.unit) if counts else "",
                "videos": _plural(vn, ("video", "videos")) if vn is not None else ""}
        items = [{"kind": "play", "path": str(st["root"]), "icon": "fotos.svg", "enabled": True,
                  "name": ("▶ " if ask else "✓ " if m == flt.kind else "") + P.MODE_NAMES[m][:1].upper()
                  + P.MODE_NAMES[m][1:],
                  "sub": subs[m], "current": not ask and m == flt.kind, "kindpick": m} for m in P.MODES]
        if ask:
            items.append(_order_item(act, self._filter_mode(flt)))   # elegir el orden antes de empezar
        mark = await asyncio.to_thread(act.last_kind) if ask else flt.kind
        sel = P.MODES.index(mark) if mark in P.MODES else 1
        self._menu_items, self._menu_sel = items, sel
        self._order_view = ("Fotos · ¿Qué ver?" if ask else "Fotos · Fotos o videos",
                            "▲ ▼ elegir · OK " + ("empezar" if ask else "ese") + " · Atrás volver")
        await self.overlay.show(items, sel, title=self._order_view[0], numbers=False, hint=self._order_view[1])
        self._menu_restart_timer()

    async def _kinds_key(self, sub: str, rest: str = "") -> None:
        st = self._filters
        items = self._menu_items
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        if sub in ("up", "previous", "prev", "down"):
            if items:
                self._menu_sel = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub == "ok" and item.get("kind") == "order":
            await self._order_row_ok(self.activities["fotos"])
        elif sub == "ok" and item.get("kindpick"):
            log.info("Menú: Fotos · qué ver: %s", item["kindpick"])
            st["base"] = st["base"].replace(kind=item["kindpick"])
            if not self.activities["fotos"].command:
                await asyncio.to_thread(self.activities["fotos"].set_last_kind, item["kindpick"])  # la próxima vez
            self._menu_mode = "filters"
            if st.get("kinds_ask"):
                await self._filters_go()
            else:
                await self._filters_render()
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            self._menu_mode = "filters"
            await self._filters_render()
        else:
            self._menu_restart_timer()

    # ------------------------------------------------------------ Lugar: buscar por nombre o en el mapa
    async def places_open(self) -> None:
        st = self._filters
        act = self.activities["fotos"]
        self._places = pl = {"t9": "", "rows": [], "sel": 0}
        self._menu_mode = "places"
        await self.overlay.busy("Buscando los lugares…")
        t0 = time.monotonic()
        base = st["base"].replace(near=None, where="")
        ms = await mapview.load(act, st["root"], base)
        if self._menu_mode != "places" or self._places is not pl:
            return
        pl["rows"] = mapview.all_places(ms, PLACES_MAX)
        log.info("Menú: Fotos · Lugares (%d) en %.2f s", len(pl["rows"]), time.monotonic() - t0)
        pl["reading"] = ms.reading
        await self._places_render()

    async def _places_render(self) -> None:
        st, pl = self._filters, self._places
        flt = st["base"]
        root = str(st["root"])
        act = self.activities["fotos"]
        seq = pl["t9"]
        shown = [r for r in pl["rows"] if not seq or seq in t9_digits(r[0])]
        items: list[dict] = []
        if not seq:
            items.append({"kind": "play", "path": root, "name": "Elegir en el mapa", "icon": "mapa.svg",
                          "enabled": True, "current": False, "map": True,
                          "sub": "Mover y acercar el mapa: el círculo del medio es el lugar"})
            if flt.near:
                items.append({"kind": "play", "path": root, "icon": "mapa.svg", "enabled": True, "current": False,
                              "clear": True, "name": f"✕ Sin lugar ({flt.where or 'el elegido'})", "sub": ""})
        for name, lat, lon, count in shown:
            on = bool(flt.near and flt.where == name)
            items.append({"kind": "play", "path": root, "name": ("✓ " if on else "") + name, "icon": "mapa.svg",
                          "sub": _plural(count, act.unit), "enabled": True, "current": on,
                          "place": (name, lat, lon)})
        if not pl["rows"]:
            items.append({"kind": "empty", "path": root, "name": "Todavía no se sabe dónde se sacaron",
                          "icon": "mapa.svg", "enabled": False, "current": False, "sub": pl.get("reading", "")})
        elif not shown:
            items.append({"kind": "empty", "path": root, "name": "Ningún lugar con esas letras", "icon": "mapa.svg",
                          "enabled": False, "current": False, "sub": "0 borra la última"})
        pl["items"] = items
        first = next((i for i, it in enumerate(items) if it.get("place")), 0)
        sel = pl["sel"] if 0 <= pl["sel"] < len(items) else 0
        if seq:
            sel = first
        self._menu_items, self._menu_sel = items, sel
        others = flt.replace(near=None, where="").parts_text()
        title = f"Fotos · Lugar ({len(pl['rows'])})" + (f" · con {' · '.join(others)}" if others else "")
        if seq:
            title = self._t9_title(title, seq)
        hint = ("0 borra una letra" if seq else "2–9 buscar por nombre") + " · ▲ ▼ elegir · OK ese lugar · Atrás volver"
        await self.overlay.show(items, sel, title=title, numbers=False, hint=hint)
        self._menu_restart_timer()

    async def _places_key(self, sub: str, rest: str = "") -> None:
        st, pl = self._filters, self._places
        items = pl.get("items") or []
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        if sub == "pick" and rest.isdigit():
            seq = pl["t9"]
            new = seq[:-1] if rest == "0" else seq + rest if rest in T9_KEYS else seq
            if new != seq:
                pl["t9"] = new
                await self._places_render()
            else:
                self._menu_restart_timer()
        elif sub in ("zoom_in", "zoom_out"):
            await self._menu_page(sub)
        elif sub in ("up", "previous", "prev", "down"):
            if items:
                self._menu_sel = pl["sel"] = max(0, min(len(items) - 1,
                                                        self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub == "ok":
            flt = st["base"]
            if item.get("map"):
                st["child"] = True
                await self.photo_map_open(st["root"], base_flt=flt)
            elif item.get("clear"):
                await self._filters_child_done(self._filter_mode(flt.replace(near=None, where="")))
            elif item.get("place"):
                name, lat, lon = item["place"]
                new = flt.replace(near=(round(lat, 5), round(lon, 5), mapview.place_km(lat)), where=name)
                log.info("Menú: Fotos · Lugar: %s", name)
                await self._filters_child_done(new.mode())
            else:
                self._menu_restart_timer()
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            if pl["t9"] and sub == "back":
                pl["t9"] = ""
                await self._places_render()
            else:
                st["child"] = False
                self._menu_mode = "filters"
                await self._filters_render()
        else:
            self._menu_restart_timer()
