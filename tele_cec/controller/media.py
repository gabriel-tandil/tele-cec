"""Acciones de las apps que no son Netflix: Videos, Música y Radio (mpv), YouTube, Fotos, Android (scrcpy) y Tidal."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from .. import apps as activities_mod
from ..apps import photodates, photomap
from ..system import keyboard

log = logging.getLogger("tele")

# Fuera de la colección (ver PhotosActivity.heavy_in) no hay índice de búsqueda, caras ni ubicaciones.
OUTSIDE_TEXT = "En esta carpeta no hay {}: solo en la colección ([apps.fotos] index_scope)"



def search_wait(f: activities_mod.PhotosActivity, mode: str) -> str:
    """Si el filtro busca texto y el buscador está cerrado (a los 15 min sin usarlo se cierra), prepararlo tarda hasta
    un minuto: que el cartel con la ruedita lo diga, para que no parezca colgado."""
    flt = activities_mod.photos.parse_filter(mode)
    return " (preparando el buscador: hasta un minuto)" if flt and flt.q and f.searcher.status() != "listo" else ""

class MediaMixin:
    def _init_media(self) -> None:
        self._tidal_nav = self.music.start_in_nav  # flechas = recorrer la interfaz (0 cambia)
        # Qué pantalla de High Tide dejó el último amarillo («my_tracks», «inicio» o "" si no se sabe), y en qué
        # proceso de High Tide (si se reinició, ya no vale).
        self._tidal_view = ""
        self._tidal_pids: tuple[int, ...] = ()
        # Fotos: la foto cuyo cartel «qué foto es» (azul) se está viendo, y hasta cuándo: azul otra vez = el mapa.
        self._fotos_info: tuple[str, float] = ("", 0.0)

    # ---------------------------------------------------------------- Videos, Música (mpv) y Fotos
    async def a_video(self, arg: str) -> None:
        """Videos (mpv): video:play_pause (OK: si se está buscando, salta ahí), play, pause, next, previous, stop,
        seek:+10 (buscar con la barra), volume:+, subtitles, audio, aspect (proporción), back (deja de buscar),
        favorite (★: guardar el video en Favoritos, otra vez lo saca)."""
        v = self.activities.get("videos")
        if arg.strip() in ("favorite", "fav") and isinstance(v, activities_mod.VideosActivity) and v.running():
            await self._video_favorite(v)
            return
        await self._player_action(v, "video", arg)

    async def _video_favorite(self, v: activities_mod.VideosActivity) -> None:
        """1 viendo un video: lo guarda en Favoritos (otra vez lo saca). Se ven desde Carpetas › «★ Favoritos»."""
        path = await v.current_path()
        if not path:
            await self.toast("No se sabe qué video se está viendo", 2500)
            return
        added = await asyncio.to_thread(v.toggle_favorite, path)
        if added is None:
            await self.toast("No se pudo guardar la lista de favoritos", 3000)
            return
        n = len(v.favorites())
        await self.toast(f"★ Guardado en Favoritos ({n}) · 1 otra vez lo saca" if added
                         else f"Sacado de Favoritos ({n})", 2500)

    async def a_musica(self, arg: str) -> None:
        """Música local (mpv): las mismas que video: (play_pause, next, previous, seek:+10, volume:+, audio…), y
        shuffle (mezclar / en orden) y loop (repetir: la lista, el tema, nada)."""
        await self._player_action(self.activities.get("musica"), "musica", arg)

    async def a_radio(self, arg: str) -> None:
        """Radio: radio:play_pause (OK), play, pause, stop, next / previous (otra radio), station:N (la N.ª, desde 1),
        volume:+ / volume:-."""
        r = self.activities.get("radio")
        if not isinstance(r, activities_mod.RadioActivity) or not r.running():
            log.info("La Radio no está abierta: no ejecuto radio:%s", arg)
            return
        cmd, _, rest = arg.strip().lower().partition(":")
        if cmd in ("play_pause", "ok"):
            await r.play_pause()
        elif cmd in ("play", "pause", "stop"):
            await r.set_pause(cmd != "play")
        elif cmd in ("next", "previous"):
            name = await r.step(1 if cmd == "next" else -1)
            await self.toast(f"Radio: {name}" if name else "Hay una sola radio (se agregan más en la configuración)", 1800)
        elif cmd == "info":
            text = await r.info()
            log.info("Radio: %s", text.replace("\n", " · "))
            await self.toast(text, 6000)
        elif cmd in ("list", "lista"):
            await self.radio_open_from_app()
        elif cmd == "station":
            try:
                index = int(rest) - 1
            except ValueError:
                log.warning("radio:station:%s inválida (el número de la radio, desde 1)", rest)
                return
            if await r.play_station(index):
                await self.toast(f"Radio: {r.stations[index]['name']}", 1800)
        elif cmd == "volume":
            if await self.output_volume(rest or "+", float(r.cfg.get("volume_step", 0.05))):
                return
            vol = await r.volume(rest or "+")
            if vol is not None:
                await self.toast(f"Volumen {vol} %", 1200)
        else:
            log.warning("radio:%s desconocida", arg)

    async def _player_action(self, v, prefix: str, arg: str) -> None:
        if not isinstance(v, activities_mod.MpvMediaActivity) or not v.running():
            log.info("%s no está abierto: no ejecuto %s:%s", getattr(v, "name", prefix), prefix, arg)
            return
        cmd, _, rest = arg.strip().partition(":")
        if cmd in ("play_pause", "ok"):
            await v.play_pause()
        elif cmd in ("play", "pause", "stop"):
            await v.set_pause(cmd != "play")
        elif cmd == "next":
            await v.next()
        elif cmd == "previous":
            await v.previous()
        elif cmd == "back":
            # Buscando con ◀ ▶: deja de buscar (sin saltar). Si no, Atrás cierra y vuelve al menú, como ■.
            if await v.scrubbing():
                await v.osd("cancel")
            else:
                await self.a_close(v.id)
        elif cmd == "info":
            text = await v.info()
            log.info("%s: %s", v.name, text.replace("\n", " · "))
            await self.toast(text or "No está sonando nada", 6000)
        elif cmd == "shuffle":
            await self.toast("Mezclado" if await v.toggle_shuffle() else "En orden", 1500)
        elif cmd == "loop":
            loop = await v.cycle_loop()
            await self.toast({"playlist": "Repetir toda la lista", "track": "Repetir este tema"}.get(loop, "Sin repetir"),
                             1500)
        elif cmd == "volume":
            if await self.output_volume(rest or "+", float(v.cfg.get("volume_step", 0.05))):
                return
            vol = await v.volume(rest or "+")
            if vol is not None:
                await self.toast(f"Volumen {vol} %", 1200)
        elif cmd == "seek":
            try:
                await v.seek(int(rest or 10))
            except ValueError:
                log.warning("%s:seek:%s inválido (segundos, p. ej. -10)", prefix, rest)
        elif cmd in ("subtitles", "audio", "aspect"):
            kind, label = {"subtitles": ("sub", "Subtítulos"), "audio": ("audio", "Audio"),
                           "aspect": ("aspect", "Proporción")}[cmd]
            name = await v.cycle(kind)
            log.info("%s: %s %s", v.name, label.lower(), name or "(sin opciones)")
            await self.toast(f"{label}: {name}" if name else f"{label}: este archivo no tiene opciones", 1800)
        else:
            log.warning("%s:%s desconocida", prefix, arg)

    async def a_yt(self, arg: str) -> None:
        """YouTube para TV: yt:key:<Tecla> (flechas, Return, Escape: la interfaz las entiende de fábrica),
        yt:play_pause|play|pause (MPRIS), yt:next|previous (Canal ±), yt:seek:+10|-10, yt:subtitles y yt:like (★, por el canal de control de la página)."""
        y = self.activities.get("youtube")
        if not isinstance(y, activities_mod.YouTubeActivity) or not y.running():
            log.info("YouTube no está abierto: no ejecuto yt:%s", arg)
            return
        cmd, _, rest = arg.strip().partition(":")
        mpris = {"play_pause": "play-pause", "play": "play", "pause": "pause"}
        if cmd == "key":
            if rest:
                await keyboard.wtype_key(rest)
        elif cmd in ("subtitles", "cc"):
            await self.toast(await y.toggle_subtitles(), 2500)
        elif cmd == "like":
            await self.toast(await y.like(), 2500)
        elif cmd in mpris:
            await y.mpris.ctl(mpris[cmd])
        elif cmd == "home":
            if not await y.home():
                await self.toast("Para ir al inicio con Azul, cerrá YouTube y abrilo de nuevo", 2500)
        elif cmd in ("next", "previous"):
            if not await y.step(1 if cmd == "next" else -1):
                await self.toast("No hay otro video en la lista", 1500)
        elif cmd == "seek":
            try:
                await y.mpris.seek(int(rest or 10))
            except ValueError:
                log.warning("yt:seek:%s inválido (segundos, p. ej. -10)", rest)
        else:
            log.warning("yt:%s desconocida", arg)

    async def a_android(self, arg: str) -> None:
        """Android (scrcpy): android:key:<Tecla> (flechas, Return, números: van a la ventana de scrcpy, que se las
        pasa al celular), android:back|home|apps|notifications (botones de Android), android:play_pause|play|pause|
        stop|next|previous|fast_forward|rewind (teclas multimedia), android:keyevent:<N> (cualquier KEYCODE),
        android:list (la lista de celulares, con «Dejar de compartir la pantalla»), android:disconnect (dejar de
        compartir y mostrar esa lista)."""
        a = self.activities.get("android")
        cmd = arg.strip().partition(":")[0].lower()
        if isinstance(a, activities_mod.AndroidActivity) and cmd in ("list", "lista", "disconnect", "desconectar"):
            if cmd in ("disconnect", "desconectar") and a.running():
                await self._android_disconnect()
            else:
                await self.android_connect_open(autostart=False)
            return
        if not isinstance(a, activities_mod.AndroidActivity) or not a.running():
            log.info("Android no está abierto: no ejecuto android:%s", arg)
            return
        cmd, _, rest = arg.strip().partition(":")
        cmd = cmd.lower()
        if cmd == "key":
            if rest:
                await a.key(rest)
        elif cmd == "keyevent":
            await a.keyevent(rest)
        elif cmd == "notifications":
            # Abre la cortina de notificaciones; otra vez la cierra (KEYCODE_NOTIFICATION no anda en todos).
            await a.shell("cmd statusbar expand-notifications" if not a.notif_open else "cmd statusbar collapse")
            a.notif_open = not a.notif_open
        elif cmd in activities_mod.android.KEYCODES:
            a.notif_open = False
            await a.keyevent(cmd)
        else:
            log.warning("android:%s desconocida", arg)

    async def a_fotos(self, arg: str) -> None:
        """Fotos: fotos:next, previous, pause, rotate, random, info, zoom_in, zoom_out, fit (sin zoom),
        scroll:left|right|up|down (mover la foto con zoom), mode (solo fotos → fotos y videos → solo videos),
        date (la fecha de cada foto en una esquina: prender / apagar), favorite (guardar la foto en Favoritas, o
        sacarla), order (al azar → de la más vieja → de la más nueva → carpeta por carpeta; order:oldest elige uno),
        dates (elegir desde y hasta qué fecha), search (buscar por texto)."""
        f = self.activities.get("fotos")
        if not isinstance(f, activities_mod.PhotosActivity) or not f.running():
            log.info("Fotos no está abierto: no ejecuto fotos:%s", arg)
            return
        cmd, _, rest = arg.strip().lower().partition(":")
        if cmd == "next":
            await f.next()
            await f.photo_changed()
        elif cmd in ("previous", "prev"):
            await f.previous()
            await f.photo_changed()
        elif cmd == "pause":
            await f.toggle_pause()
        elif cmd in ("media_next", "media_previous"):
            # Antes pasaban los temas de Tidal de fondo; ahora siempre las fotos (con zoom son las cómodas).
            await (f.next() if cmd == "media_next" else f.previous())
            await f.photo_changed()
        elif cmd in ("media_play_pause", "media_play"):
            # ▶ (media_play) solo sigue: sin música de fondo, retoma la presentación o el video si estaba en pausa
            only_play = cmd == "media_play"
            if f._video_now:  # suena un video (la música ya está en pausa): ⏯ es del video
                if f.paused or not only_play:
                    await f.toggle_pause()
            elif not self.music.running() and self._local_background() is not None:
                await self._local_background().play_pause()  # la música local o la Radio de fondo: ⏯ es de ella
            elif self.music.running():  # Tidal de fondo: ⏯ es de la música
                await self.music.ctl("play-pause")
                await asyncio.sleep(0.4)
                st = await self.music.status()
                what = {"Playing": "♪", "Paused": "♪ en pausa"}.get(st.get("status", ""), "♪")
                title = " — ".join(x for x in (st.get("title"), st.get("artist")) if x)
                await self.toast(f"{what} {title}".strip(), 2500)
            elif f.paused or not only_play:
                await f.toggle_pause()
        elif cmd == "info":
            info = await f.photo_info()
            if info:
                shown, until = self._fotos_info
                has_map = f.cfg.get("map", True) and await asyncio.to_thread(photodates.gps_of, info["path"])
                if has_map and shown == info["path"] and time.monotonic() < until:
                    self._fotos_info = ("", 0.0)
                    await self._fotos_map(f)  # azul otra vez, con el cartel a la vista: dónde se sacó
                    return
                text = await asyncio.to_thread(f.describe_photo, info)   # las caras: lee la base
                log.info("Fotos: %s", text.replace("\n", " · "))
                if has_map:
                    text += "\nAzul otra vez: dónde se sacó (mapa)"
                self._fotos_info = (info["path"], time.monotonic() + 6)
                await self.toast(text, 6000)
            else:
                await f.filename()  # sin el título de la ventana: el texto chico del visor
        elif cmd == "map":
            await self._fotos_map(f)
        elif cmd in ("dates", "fechas"):
            await self._fotos_dates(f)
        elif cmd in ("search", "buscar"):
            await self._fotos_search(f)
        elif cmd in ("place", "lugar"):
            await self._fotos_place(f)
        elif cmd in ("trips", "viajes"):
            if f.command or f.current_folder is None:
                await self.toast("Con el visor de fotos configurado no hay viajes", 3000)
            elif not f.places_in(self._fotos_root(f)):
                await self.toast(OUTSIDE_TEXT.format("viajes"), 3500)
            else:
                await self.trips_open(self._fotos_root(f), fotos=f)
        elif cmd in ("faces", "caras"):
            if f.command or f.current_folder is None:
                await self.toast("Con el visor de fotos configurado no se pueden ver las caras", 3000)
            else:
                await self.faces_open(f)
        elif cmd in ("people", "personas"):
            if f.command or f.current_folder is None:
                await self.toast("Con el visor de fotos configurado no se puede elegir por personas", 3000)
            elif not f.faces_on():
                await self.toast("Todavía no se sabe quién está en las fotos", 3000)
            elif not f.faces_in(self._fotos_root(f)):
                await self.toast(OUTSIDE_TEXT.format("personas"), 3500)
            else:
                await self.people_open(self._fotos_root(f), fotos=f)
        elif cmd in ("photomap", "mapa"):
            if f.command or f.current_folder is None:
                await self.toast("Con el visor de fotos configurado no hay mapa de las fotos", 3000)
            elif not f.places_in(self._fotos_root(f)):
                await self.toast(OUTSIDE_TEXT.format("mapa de las fotos"), 3500)
            else:
                await self.photo_map_open(self._fotos_root(f), fotos=f)
        elif cmd in ("date", "fecha"):
            on = await f.toggle_date()
            if on is None:
                await self.toast("La fecha en la esquina solo anda con el visor mpv", 3000)
            elif not f.faces_on():
                await self.toast("Fecha en la esquina · CC la saca" if on[0] else "Sin la fecha · CC la muestra", 1800)
            else:
                await self.toast({(True, False): "Fecha en la esquina · CC agrega los nombres",
                                  (True, True): "Fecha y nombres · CC deja solo los nombres",
                                  (False, True): "Solo los nombres · CC los saca",
                                  (False, False): "Sin fecha ni nombres · CC muestra la fecha"}[on], 1800)
        elif cmd in ("show_filter", "filtro"):
            on = await f.toggle_filter()
            if on is None:
                await self.toast("El filtro arriba solo anda con el visor mpv", 3000)
            else:
                await self.toast("Filtro y orden arriba · 8 lo saca" if on
                                 else "Sin el filtro arriba · 8 lo muestra", 1800)
        elif cmd in ("favorite", "favorita", "fav"):
            await self._fotos_favorite(f)
        elif cmd == "filename":
            await f.filename()
        elif cmd == "rotate":
            await f.rotate()
            await f.photo_changed(new_file=False)  # la misma foto, girada: sin zoom
        elif cmd == "random":
            await f.random()
            await f.photo_changed()
        elif cmd == "mode":
            await self._fotos_cycle(f, rest)
        elif cmd in ("order", "orden"):
            await self._fotos_order(f, rest)
        elif cmd in ("zoom_in", "zoom_out"):
            # (sin cartel: qué hace cada tecla con zoom está en la ayuda)
            entering = not f.zoom
            if await (f.zoom_in() if cmd == "zoom_in" else f.zoom_out()) and entering:
                log.info("Fotos: zoom (flechas mueven la foto)")
        elif cmd == "zoom_back":   # Atrás con zoom: un paso hacia la foto entera
            await f.zoom_out(smaller=False)
        elif cmd in ("fit", "zoom_fit"):
            await f.fit()
        elif cmd == "zoom_play":
            # ⏯ con zoom: en un video, pausarlo o seguirlo sin perder el zoom; en una foto, la foto entera y sigue
            if f._video_now:
                await f.toggle_pause()
            else:
                await f.fit()
        elif cmd == "scroll" and f.zoom < 0 and rest in ("left", "right"):
            # alejada (más chica que la pantalla) no hay nada que mover: ◀ ▶ pasan de foto, como sin zoom
            await (f.next() if rest == "right" else f.previous())
            await f.photo_changed()
        elif cmd == "scroll":
            if not await f.scroll(rest or "down"):
                log.debug("fotos:scroll:%s sin zoom o dirección inválida (left, right, up, down)", rest)
        else:
            log.warning("fotos:%s desconocida", arg)

    async def _fotos_favorite(self, f: activities_mod.PhotosActivity) -> None:
        """1 en Fotos: guarda la foto que se ve en Favoritas (otra vez la saca). Se ven desde Carpetas ▸."""
        info = await f.photo_info()
        if not info:
            await self.toast("No se sabe qué foto se está viendo", 2500)
            return
        added = await asyncio.to_thread(f.toggle_favorite, info["path"])
        if added is None:
            await self.toast("No se pudo guardar la lista de favoritas", 3000)
            return
        n = len(f.favorites())
        await f.refresh_corner()
        await self.toast(f"★ Guardada en Favoritas ({n}) · 1 otra vez la saca" if added
                         else f"Sacada de Favoritas ({n})", 2500)

    async def _fotos_map(self, f: activities_mod.PhotosActivity) -> None:
        """Azul dos veces en Fotos (o fotos:map): el mapa de dónde se sacó la foto que se ve (si tiene GPS)."""
        if not f.cfg.get("map", True):
            return
        if not photomap.available():
            await self.toast("Para el mapa falta instalar Pillow", 3500)
            return
        info = await f.photo_info()
        gps = await asyncio.to_thread(photodates.gps_of, info["path"]) if info else None
        if not gps:
            await self.toast("Esta foto no tiene la ubicación (GPS)", 2500)
            return
        log.info("Fotos: mapa de %s (%.5f, %.5f)", os.path.basename(info["path"]), *gps)
        await self.map_open(f, info["path"], gps)

    async def _fotos_dates(self, f: activities_mod.PhotosActivity) -> None:
        """3 en Fotos: el selector de fechas (desde y hasta) sobre la presentación, de toda la carpeta
        configurada en la que se está mirando."""
        if f.command or f.current_folder is None:
            await self.toast("Con el visor de fotos configurado no se puede elegir por fecha", 3000)
            return
        root = self._fotos_root(f)
        await self.dates_open(root, fotos=f)

    async def _fotos_search(self, f: activities_mod.PhotosActivity) -> None:
        """4 en Fotos: la pantalla de filtros (texto, personas, fechas, lugar…, todo junto) sobre la presentación, en
        toda la carpeta configurada en la que se mira (ver controller/filters.py)."""
        if f.command or f.current_folder is None:
            await self.toast("Con el visor de fotos configurado no se puede buscar ni filtrar", 3000)
            return
        root = self._fotos_root(f)
        await self.filters_open(root, fotos=f)

    def _fotos_root(self, f: activities_mod.PhotosActivity) -> Path:
        """La carpeta configurada en la que se está mirando (con su lista guardada): los filtros buscan en toda."""
        assert f.current_folder is not None
        return next((r for r in f.roots() if f.current_folder.is_relative_to(r) and f.list_file(r).is_file()),
                    f.current_folder)

    async def _fotos_place(self, f: activities_mod.PhotosActivity) -> None:
        """5 en Fotos: las fotos sacadas cerca de donde se sacó la que se ve (si tiene GPS), sin perder lo demás del
        filtro (fechas, lo buscado, solo fotos…), empezando por esa. Otra vez 5: sin el lugar."""
        from ..apps import photoplaces, placenames
        from ..apps.photos import MODES, Filter, parse_filter
        if f.command or f.current_folder is None:
            await self.toast("Con el visor de fotos configurado no se puede filtrar por lugar", 3000)
            return
        info = await f.photo_info()
        start = info["path"] if info else None
        flt = parse_filter(f.mode)
        root = self._fotos_root(f)
        if not (flt and flt.near) and not f.places_in(root):
            await self.toast(OUTSIDE_TEXT.format("filtro por lugar"), 3500)
            return
        if flt and flt.near:  # otra vez 5: sin el lugar (queda lo demás)
            rest = flt.replace(near=None, where="")
            mode = rest.kind if rest.empty else rest.mode()
            await self._fotos_switch(f, root, mode, start, "Sin el lugar…")
            return
        if not start:
            return
        gps = await asyncio.to_thread(photoplaces.places().gps, start)
        if not gps:
            await self.toast("Esta foto no dice dónde se sacó (no tiene GPS)", 3000)
            return
        names = placenames.names()
        names.ensure()  # la primera vez baja la lista de ciudades (de fondo)
        found = await asyncio.to_thread(names.nearest, *gps) if names.available() else None
        km = float(f.cfg.get("place_km", 1) or 1)
        base = flt or Filter(f.mode if f.mode in MODES else "mixed")
        new = base.replace(near=(round(gps[0], 5), round(gps[1], 5), km), where=found[0] if found else "")
        files = await asyncio.to_thread(f.mode_files, root, "mixed")
        done, total = photoplaces.places().coverage(files)
        note = "" if done >= total else f"\n(Todavía se está leyendo dónde se sacó cada foto: {100 * done // max(1, total)} %)"
        if await self._fotos_switch(f, root, new.mode(), start, "Fotos de este lugar…"):
            await self.toast(f"Fotos {new.parts_text()[0]} (a menos de {km:g} km) · 5 otra vez: sin el lugar{note}",
                             4000)

    async def _fotos_switch(self, f: activities_mod.PhotosActivity, folder: Path, mode: str, start: str | None,
                            busy: str) -> bool:
        """Vuelve a abrir la presentación con otro modo (otro filtro), siguiendo desde `start`; si no se puede, se
        queda como estaba y lo dice."""
        old = f.mode
        old_folder = f.current_folder or folder
        self._switching = True
        self._switch_until = time.monotonic() + 60
        try:
            await self.overlay.busy(busy + search_wait(f, mode))
            await f.close()
            ok = await f.open(folder, mode=mode, start=start)
            await self.overlay.hide()
            if not ok:
                why = f.fail_text or "No se pudo cambiar el filtro"
                await f.open(old_folder, mode=old, start=start)
                await self.overlay.toast(why, 3500)
            return ok
        except BaseException:
            await self.overlay.hide()
            raise
        finally:
            self._switching = False
            self._switch_until = time.monotonic() + 3

    async def _fotos_cycle(self, f: activities_mod.PhotosActivity, want: str = "") -> None:
        """▼ en Fotos: solo fotos → fotos y videos → solo videos → solo fotos, en la misma carpeta y siguiendo
        desde la foto que se estaba viendo (fotos:mode:mixed elige uno en particular)."""
        from ..apps.photos import MODES, mode_kind, with_kind
        from ..apps.photos import mode_name as name_of
        if f.command or f.current_folder is None:
            await self.toast("Con el visor de fotos configurado no hay otros modos", 3000)
            return
        old = f.mode
        kind = mode_kind(old)
        if kind:  # «Por fecha» o una búsqueda: lo mismo, cambiando qué se ve (fotos y videos → solo videos → …)
            new = with_kind(old, want if want in MODES else MODES[(MODES.index(kind) + 1) % len(MODES)])
        elif old not in MODES:  # desde «Un día como hoy»: a la carpeta entera, siguiendo desde la foto que se veía
            new = want if want in MODES else "photos"
        else:
            new = want if want in MODES else MODES[(MODES.index(old) + 1) % len(MODES)]
        if new == old:
            return
        info = await f.photo_info()
        start = info["path"] if info else None
        log.info("Fotos: paso de «%s» a «%s»", name_of(old), name_of(new))
        self._switching = True
        self._switch_until = time.monotonic() + 60
        try:
            await self.overlay.busy(f"Fotos: {name_of(new)}…" + search_wait(f, new))
            await f.close()
            ok = await f.open(f.current_folder, mode=new, start=start)
            await self.overlay.hide()  # el panel no muestra avisos encima de «Fotos: …»: sin esto quedaba ahí
            if not ok:
                why = f.fail_text or f"No se pudo pasar a {name_of(new)}"
                await f.open(f.current_folder, mode=old, start=start)  # se queda como estaba
                await self.overlay.toast(why, 3500)
                return
            f.set_last_kind(mode_kind(new) or new)  # «▶ Ver esta carpeta» arranca con esto la próxima vez
            if kind:
                new_kind = mode_kind(new) or "mixed"
                nxt = MODES[(MODES.index(new_kind) + 1) % len(MODES)]
                text = f"Fotos de {name_of(with_kind(new, 'mixed'))}: {name_of(new_kind)} · ▼ {name_of(nxt)}"
            else:
                nxt = MODES[(MODES.index(new) + 1) % len(MODES)]
                text = f"Fotos: {name_of(new)} · ▼ {name_of(nxt)}"
            await self.overlay.toast(text, 3000)
        except BaseException:
            await self.overlay.hide()
            raise
        finally:
            self._switching = False
            self._switch_until = time.monotonic() + 3

    async def _fotos_order(self, f: activities_mod.PhotosActivity, want: str = "") -> None:
        """2 en Fotos: cambia el orden de la presentación (al azar → de la más vieja a la más nueva → de la más nueva
        a la más vieja → carpeta por carpeta), sigue desde la foto que se veía y queda elegido para las próximas."""
        from ..apps.photos import ORDER_NAMES, SEARCH_ORDERS
        if f.command or f.current_folder is None:
            await self.toast("Con el visor de fotos configurado no se puede cambiar el orden", 3000)
            return
        new = want if want in SEARCH_ORDERS else f.next_order()
        info = await f.photo_info()
        start = info["path"] if info else None
        old_order, mode = f.order, f.mode
        f.set_order(new)
        log.info("Fotos: orden «%s»", ORDER_NAMES[new])
        self._switching = True
        self._switch_until = time.monotonic() + 60
        try:
            await self.overlay.busy(f"Fotos: {ORDER_NAMES[new]}…" + search_wait(f, mode))
            await f.close()
            ok = await f.open(f.current_folder, mode=mode, start=start)
            await self.overlay.hide()
            if not ok:
                f.set_order(old_order or "")
                await f.open(f.current_folder, mode=mode, start=start)  # se queda como estaba
                await self.overlay.toast(f.fail_text or "No se pudo cambiar el orden", 3500)
                return
            await self.overlay.toast(f"Orden: {ORDER_NAMES[new]} · 2 {ORDER_NAMES[f.next_order()]}", 3000)
        except BaseException:
            await self.overlay.hide()
            raise
        finally:
            self._switching = False
            self._switch_until = time.monotonic() + 3

    async def a_music(self, arg: str) -> None:
        """Controles de Tidal (High Tide): music:play_pause, next, previous, volume:+, seek:-10, like, shuffle,
        my_tracks (Mis canciones), nav (flechas para recorrer la interfaz), move:<Flecha> (mover el foco),
        page:inicio|explorar|coleccion, key:<Tecla>, back."""
        cmd, _, rest = arg.strip().partition(":")
        m = self.music
        if not m.running():
            log.info("Tidal no está abierto: no ejecuto music:%s", arg)
            return
        mpris = {"play_pause": "play-pause", "play": "play", "pause": "pause", "next": "next",
                 "previous": "previous", "stop": "stop"}
        # Lo que cambia la pantalla de High Tide: después de eso ya no se sabe si sigue en «Mis canciones».
        if cmd in ("back", "nav", "move", "page", "key", "tab"):
            self._tidal_view = ""
        if cmd in mpris:
            await m.ctl(mpris[cmd])
        elif cmd == "volume":
            if await self.output_volume(rest or "+", float(getattr(m, "volume_step", 0.05))):
                await m.ctl("volume", "1.0")   # el de High Tide, al máximo: manda el de la salida
            else:
                await m.volume(rest or "+")
        elif cmd == "info":
            d = await m.details()
            if not d.get("title"):
                await self.toast("No está sonando nada", 2000)
                return
            lines = [d["title"], " · ".join(x for x in (d.get("artist"), d.get("album")) if x)]
            when = d.get("position", "") + (f" de {d['length']}" if d.get("length") else "")
            if d.get("status") == "Paused":
                when += " · en pausa"
            text = "\n".join(x for x in (*lines, when.strip(" ·")) if x)
            log.info("Tidal: %s", text.replace("\n", " · "))
            await self.toast(text, 6000)
        elif cmd == "seek":
            try:
                await m.seek(int(rest or 10))
            except ValueError:
                log.warning("music:seek:%s inválido (segundos, p. ej. -10)", rest)
        elif cmd == "like":
            await m.like()
        elif cmd == "shuffle":
            await m.shuffle()
        elif cmd == "back":
            # En la primera pantalla de High Tide no hay a dónde volver («no»): cierra Tidal y vuelve al menú.
            reply = await m.command("back")
            if reply == "no":
                await self.a_close("tidal")
            elif reply is None:  # sin el canal de control del parche: el botón «atrás» de High Tide
                await m.go("back")
        elif cmd == "my_tracks":
            # En ciclo: Mis canciones → Colección → Inicio → Mis canciones. Con el canal de control del parche,
            # High Tide decide según la pantalla que muestra.
            went = await m.cycle()
            if went is not None:
                log.info("Amarillo: %s", {"my_tracks": "Mis canciones", "collection": "Colección",
                                         "home": "Inicio"}.get(went, "no pude cambiar de pantalla"))
                return
            # Sin canal (parche desactivado): se lleva la cuenta acá, mientras no se mueva por otro lado,
            # porque preguntarle por accesibilidad qué pantalla muestra puede cerrarlo (error de GTK 4).
            pids = tuple(m.pids())
            view = self._tidal_view if pids == self._tidal_pids else ""
            if view == "my_tracks":
                # «Mis canciones» es una página abierta desde Colección: Atrás vuelve justo ahí.
                if await m.go("back"):
                    self._tidal_view = "coleccion"
                    log.info("Amarillo: Colección")
                return
            if view == "coleccion":
                if await m.go("home"):
                    self._tidal_view = "inicio"
                    log.info("Amarillo: Inicio")
                return
            ok = await m.my_tracks()
            self._tidal_view, self._tidal_pids = ("my_tracks" if ok else ""), pids
            log.info("Mis canciones: %s", "reproduciendo" if ok else "no pude abrirlas")
        elif cmd == "nav":
            self._tidal_nav = not self._tidal_nav
            log.info("Tidal: %s", "flechas recorren la interfaz" if self._tidal_nav else "flechas = controles")
            if not self._tidal_nav:
                await m.stop_nav()
        elif cmd == "move":
            await m.move(rest.capitalize() or "Down")
        elif cmd == "tab":
            await m.tab(back=rest.lower() in ("back", "atras", "atrás", "prev"))
        elif cmd == "lyrics":
            await m.toggle_lyrics()
        elif cmd == "page":
            pages = {"inicio": "home", "home": "home", "explorar": "explore", "explore": "explore",
                     "coleccion": "collection", "colección": "collection", "collection": "collection"}
            page = pages.get(rest.lower())
            if page is None:
                log.warning("music:page:%s desconocida (inicio, explorar, coleccion)", rest)
            else:
                await m.go(page)
        elif cmd == "key":
            if rest:
                await m.key(rest)
        else:
            log.warning("music:%s desconocida", arg)
