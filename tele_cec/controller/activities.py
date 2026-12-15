"""Cambio de actividad: cuál está en primer plano, abrir una cerrando la otra (con lo que puede seguir sonando)."""

from __future__ import annotations

import asyncio
import datetime
import logging
import sqlite3
import time
from pathlib import Path

from .. import apps as activities_mod
from ..apps import photodates
from ..apps.photos import MODE_NAMES, ORDER_NAMES, TODAY, is_favorites, parse_filter
from ..system import audio as audio_mod

log = logging.getLogger("tele")

# Apps que pueden quedar sonando de fondo al abrir otra: con Fotos, la música de Tidal (o la local) sigue.
KEEP_PLAYING = {"fotos": {"tidal", "musica", "radio"}}   # siguen sonando de fondo con las fotos
WATCH_EVERY_S = 1.5    # cada cuánto se mira si la app en pantalla se cerró sola
FOTOS_REMINDER_S = 3.0  # cuánto se espera con el cartel de Fotos antes de abrir la presentación
FOTOS_REMINDER_MS = 9000  # cuánto se ve el cartel en total (sigue encima mientras arranca)
PHOTO_DATES_AFTER_S = 120  # al arrancar el servicio, a los 2 min sigue leyendo las fechas de las fotos que falten
PHOTO_INDEX_AFTER_S = 300  # el índice de la búsqueda por texto: se empieza a mirar a los 5 min de arrancar
PHOTO_INDEX_IDLE_S = 600   # …y trabaja solo con nada abierto y 10 min sin tocar el control (o en reposo)
FACES_LABEL_QUIET_S = 15 * 60   # sin etiquetar en el celular hace tanto: se pueden rearmar los grupos
FACES_BACKUP_S = 24 * 3600   # los nombres de las caras se respaldan una vez por día (con la TV sin usar)
PHOTO_INDEX_REPLAN_S = 6 * 3600   # cada tanto vuelve a comparar la lista de fotos con el índice
CLOSED_TEXT = {"android": "Se desconectó el celular", "videos": "Terminó el video", "juegos": "Terminó el juego"}


class ActivitiesMixin:
    def _init_activities(self) -> None:
        # Actividades (Netflix, YouTube, Tidal, Videos, Fotos, [activities.*]) y el menú para elegirlas.
        self.activities: dict[str, activities_mod.Activity] = activities_mod.build(self, self.cfg)
        # La app que se eligió última (la que está en pantalla), aunque otra siga abierta de fondo.
        self._foreground: str | None = None
        # Mientras se cambia de actividad las teclas se ignoran (cortar el cambio a mitad dejaría todo
        # cerrado), y con launch = "always" el navegador no se reabre solo.
        self._switching = False
        self._switch_until = 0.0
        self._no_activate = False      # al volver del reposo porque se prendió la TV: no cambiarle la entrada
        self._music_by_video = False   # un video de Fotos pausó la música de Tidal (vuelve al terminar)

    async def _sound_off_tv(self) -> str:
        """El tipo de salida si el sonido no sale por la TV (p. ej. "bluetooth"); "" si sale por la TV o no se sabe."""
        kind = await asyncio.to_thread(audio_mod.default_kind)
        return kind if kind not in ("", "hdmi") else ""

    async def _pause_if_playing(self, everything: bool = False) -> None:
        """La TV pasó a standby: pausar lo que se ve. La música sigue si suena por otro lado (parlantes Bluetooth),
        salvo con everything (al entrar en reposo)."""
        if self.page:
            await self.pause_netflix()
            return
        off_tv: str | None = None  # se pregunta una sola vez, y solo si hace falta
        for ident, act in self.activities.items():  # p. ej. Fotos con música de fondo: pausa las dos
            if ident == "netflix" or not act.running():
                continue
            if act.audio_only and not everything:
                if off_tv is None:
                    off_tv = await self._sound_off_tv()
                if off_tv:
                    log.info("%s sigue sonando: el sonido no sale por la TV (%s)", act.name, off_tv)
                    continue
            await act.pause()

    # ---------------------------------------------------------------- actividades
    def _holding_for_activity(self) -> bool:
        """Con otra actividad abierta (o mientras se cambia, o en reposo) el navegador no se reabre solo."""
        if time.monotonic() < self._switch_until or self.power.asleep:
            return True
        return any(a.running() for k, a in self.activities.items() if k != "netflix")

    def current_app(self) -> str | None:
        """La actividad en primer plano: Netflix si hay pestaña conectada; si no, la última elegida si sigue
        abierta (Fotos, aunque Tidal suene de fondo); si no, la primera abierta."""
        if self.page:
            return "netflix"
        fg = self._foreground
        if fg and fg != "netflix" and fg in self.activities and self.activities[fg].running():
            return fg
        for ident, act in self.activities.items():
            if ident != "netflix" and act.running():
                return ident
        return None

    def nothing_open(self) -> bool:
        """Ninguna actividad abierta (ni abriéndose): en pantalla queda solo el menú (o el escritorio)."""
        if self.page or self._switching or time.monotonic() < self._switch_until:
            return False
        return not any(act.running() for act in self.activities.values())

    async def close_activity(self, ident: str, show_menu: bool = False) -> dict:
        """Cierra una actividad a propósito (■, o «Cerrar» en el celular). Después aparece el menú: siempre con
        show_menu, o si no quedó nada abierto."""
        act = self.activities.get(ident)
        if act is None:
            return {"ok": False, "error": "Esa app no existe"}
        if not act.running():
            return {"ok": True, "message": f"{act.name} ya estaba cerrado"}
        if self._switching:
            return {"ok": False, "error": "Esperá: está cambiando de app"}
        log.info("Cierro %s", act.name)
        self._switching = True
        try:
            if self._menu_open:
                await self.menu_close()
            await self.overlay.busy(f"Cerrando {act.name}…")
            if self._foreground == ident:
                self._foreground = None  # se cierra a propósito: que no parezca que se cerró sola
            await act.close()
        finally:
            self._switching = False
            self._switch_until = time.monotonic() + 3
            await self.overlay.hide()
            await self.sync_backdrop()
        if show_menu or (self.current_app() is None and not self.page):
            if not await self.screen_restore(ident):  # la pantalla del menú desde la que se abrió (o el menú)
                await self.menu_open()
        return {"ok": True, "message": f"{act.name} cerrado"}

    async def a_close(self, arg: str) -> None:
        """close:<actividad> (■): la cierra y muestra el menú. Videos guarda por dónde iba."""
        ident = arg.strip().lower()
        if ident not in self.activities:
            log.warning("close:%s desconocida (válidas: %s)", arg, ", ".join(self.activities))
            return
        r = await self.close_activity(ident, show_menu=True)
        if not r.get("ok"):
            await self.toast(r.get("error") or "No se pudo cerrar", 2000)

    async def a_app(self, arg: str) -> None:
        """app:<actividad>: la abre (cerrando la actual) o, si ya está abierta, hace su on_reselect."""
        want = arg.strip().lower()
        if want not in self.activities:
            log.warning("app:%s desconocida (válidas: %s)", arg, ", ".join(self.activities))
            return
        if self.current_app() == want:
            again = (self.cfg.apps.get(want) or {}).get("on_reselect")
            if again:
                log.info("%s ya está abierto: %s", self.activities[want].name, again)
                await self.run_action(again)
            return
        if isinstance(self.activities[want], activities_mod.MameActivity):
            await self.games_open()  # Juegos: la lista para elegir cuál (no abre el último que se jugó)
            return
        await self.switch_to(want)

    async def switch_to(self, want: str, folder: str | Path | None = None, mode: str | None = None) -> bool:
        """Cierra la actividad abierta (pausando antes lo que suena) y abre `want`.

        Con `folder` (Videos o Fotos, elegida en el menú) la abre en esa carpeta; si ya estaba abierta, la reabre.
        """
        act = self.activities[want]
        if not await asyncio.to_thread(act.installed):
            log.error("%s no está instalado (ver README)", act.name)
            await self.toast(f"{act.name} no está instalado", 2500)
            return False
        # Ya estaba abierta (por ejemplo, Tidal sonando de fondo detrás de Fotos, o tras reiniciar el servicio):
        # no se reabre, pero lo que la tapa se cierra igual (si no, la presentación seguiría encima).
        already = folder is None and want != "netflix" and act.running() and self.current_app() != want
        if already:
            log.info("%s ya estaba abierto: pasa a primer plano", act.name)
        else:
            log.info("Cambio a %s", act.name)
        outer = self._switching  # el menú ya lo marcó (y lo desmarca él al ocultar el panel)
        self._switching = True
        self._switch_until = time.monotonic() + 120
        try:
            keep = KEEP_PLAYING.get(want, set())
            for ident, other in self.activities.items():
                if ident in keep and other.running():
                    log.info("%s sigue de fondo", other.name)
                    continue
                if (ident != want or folder is not None) and await other.active():
                    log.info("Cierro %s", other.name)
                    await other.close()
            if already:
                self._foreground = want  # antes de mostrarla: que no parezca que se cerró sola
                await act.bring_front()
                return True
            self._tidal_nav = self.music.start_in_nav
            if (want != "netflix" and self.source and not self._no_activate
                    and self.cfg.cec.get("activate_source") in ("launch", "both")):
                await self.source.activate_source()  # a_launch lo hace para Netflix
            if isinstance(act, activities_mod.PhotosActivity) and not act.command:
                act.on_video = self._fotos_video  # un video pausa la música de fondo
                if act.faces_on():  # para que 9 (las caras) no tarde la primera vez
                    asyncio.get_running_loop().run_in_executor(None, act.faces.warm)
                await self._fotos_search_first(act, folder, mode)
                await self._fotos_reminder(mode or "photos", folder)
                ok = await act.open(Path(folder) if folder is not None else None, mode=mode)
            elif folder is not None and isinstance(act, activities_mod.MediaActivity):
                log.info("%s en %s", act.name, folder)
                ok = await act.open(Path(folder))
            elif folder is not None and isinstance(act, activities_mod.MameActivity):
                ok = await act.open(str(folder))  # el juego elegido
            elif folder is not None and isinstance(act, (activities_mod.YouTubeActivity, activities_mod.WebActivity)):
                ok = await act.open(str(folder))  # una dirección (la búsqueda desde el celular, un sitio del menú)
            else:
                ok = await act.open()
            if ok:
                self._foreground = want
        finally:
            self._switching = outer
            self._switch_until = 0.0 if want == "netflix" else time.monotonic() + 5
            await self.sync_backdrop()
        if not ok:
            log.warning("No pude abrir %s", act.name)
        return ok

    # ---------------------------------------------------------------- Fotos: modos y música
    async def _fotos_search_first(self, act: activities_mod.PhotosActivity, folder: str | Path | None,
                                  mode: str | None) -> None:
        """Con texto para buscar, la búsqueda va antes del cartel, con la ruedita: preparar el buscador puede tardar
        hasta un minuto y, si no, se veía el escritorio todo ese rato. Así el cartel ya dice cuántas encontró, y la
        presentación usa lo encontrado (queda en la memoria del buscador)."""
        flt = parse_filter(mode or "")
        if not flt or not flt.q or folder is None:
            return
        ready = act.searcher.status() == "listo"
        await self.overlay.busy(f"Buscando «{flt.q}»…" if ready else f"Preparando el buscador y buscando «{flt.q}»…")
        try:
            await act.filter_files(Path(folder), flt)
        except Exception:  # noqa: BLE001  (si falla, la presentación lo intenta de nuevo y dice qué pasó)
            log.exception("Fotos: no pude buscar antes «%s»", flt.q)

    async def _fotos_reminder(self, mode: str, folder: str | Path | None = None) -> None:
        """Antes de la presentación, unos segundos: qué se va a ver, en qué orden y las teclas principales (una
        tabla, como la ayuda; se va sola mientras arranca la presentación)."""
        fotos = self.activities.get("fotos")
        await self.overlay.hide()  # el panel no muestra avisos encima de «Abriendo…»
        flt = parse_filter(mode)
        if mode == TODAY:
            what = f"Un día como hoy: las fotos del {photodates.month_day_text(datetime.date.today())} de otros años"
        elif is_favorites(mode):
            what = "★ Favoritas: las guardadas con 1"
        elif flt:
            _en, n = getattr(fotos, "search_found", {}).get(flt.q, ("", 0)) if flt.q else ("", 0)
            found = f" ({n} {'resultado' if n == 1 else 'resultados'})" if n else ""
            what = f"Filtro: {flt.name()}{found}"
        else:
            what = f"Toda la carpeta, {MODE_NAMES.get(mode, mode)}"
        order = fotos.planned_order(mode) if isinstance(fotos, activities_mod.PhotosActivity) else ""
        order_text = ORDER_NAMES.get(order, "") or "carpeta por carpeta (al azar si hay subcarpetas)"
        # Lo que se puede en esa carpeta: fuera de la colección no hay texto, personas ni lugar (ver can_search_in)
        root = None
        if isinstance(fotos, activities_mod.PhotosActivity):
            root = folder if folder is not None else await asyncio.to_thread(fotos.folder)
        heavy = root is None or fotos.can_search_in(root)
        places = root is None or fotos.places_in(root)
        faces = isinstance(fotos, activities_mod.PhotosActivity) and fotos.faces_on() and (root is None
                                                                                            or fotos.faces_in(root))
        rows = [("Se ve", what),
                ("Orden", order_text),
                ("OK", "Pausar o seguir la presentación"),
                ("◀ ▶  ⏪ ⏩", "Foto anterior y siguiente"),
                ("Canal ±", "Zoom: Canal + acerca (pausa), Canal − achica (sigue) · OK foto entera"),
                ("2", "Cambiar el orden"),
                ("4  3", "Buscar y filtrar (todo junto) · por fecha" if heavy else "Filtrar · por fecha"),
                *([("5  6  7", "Fotos de este lugar · mapa · viajes")] if places else []),
                *([("9  0", "Caras de esta foto (ponerles nombre) · elegir por personas")] if faces else []),
                ("1", "★ Guardar la foto en Favoritas"),
                ("Azul", "Qué foto es (otra vez: dónde se sacó)"),
                ("8", "Mostrar u ocultar arriba el filtro y el orden")]
        await self.overlay.help("Fotos: empieza la presentación", rows, 0, "",
                                "Atrás salir · • ayuda con todas las teclas · este cartel se va solo",
                                ms=FOTOS_REMINDER_MS)
        await asyncio.sleep(FOTOS_REMINDER_S)

    async def _fotos_video(self, playing: bool) -> None:
        """Mientras suena un video de Fotos, la música de fondo (Tidal o la local) se pausa; al terminar, sigue."""
        m = self.music
        local = self._local_background()
        if playing:
            if m.running() and (await m.status()).get("status") == "Playing":
                log.info("Fotos: suena un video, pauso la música")
                await m.ctl("pause")
                self._music_by_video = True
            elif local is not None and await local.playback() == "Playing":
                log.info("Fotos: suena un video, pauso la música")
                await local.set_pause(True)
                self._music_by_video = True
        elif self._music_by_video:
            self._music_by_video = False
            log.info("Fotos: terminó el video, sigue la música")
            if m.running():
                await m.ctl("play")
            elif local is not None:
                await local.set_pause(False)

    async def resume_photo_dates(self) -> None:
        """Un rato después de arrancar: que siga la lectura de fondo de las fechas de las fotos (la cortan los
        reinicios del servicio y antes recién seguía al volver a abrir Fotos)."""
        await asyncio.sleep(PHOTO_DATES_AFTER_S)
        f = self.activities.get("fotos")
        if isinstance(f, activities_mod.PhotosActivity):
            try:
                await asyncio.to_thread(f.resume_dates)
            except Exception:  # noqa: BLE001
                log.exception("Fotos: no pude seguir leyendo las fechas")

    def index_stop_now(self) -> None:
        """Alguien tocó el control (o el celular): si el indexado de fondo está trabajando, cortarlo ya."""
        f = self.activities.get("fotos")
        for ix in (getattr(f, "indexer", None), getattr(f, "faceindexer", None)):
            if ix is not None and (ix.killable() if hasattr(ix, "killable") else ix.running()):
                log.info("Índice de fotos: alguien usa la TV, lo corto")
                ix.kill()

    def _index_idle(self, check_open: bool = True) -> bool:
        """¿Se puede trabajar en el índice de fotos? Solo si nadie usa la TV: en reposo, o con el menú y ninguna
        actividad abierta (ni música de fondo) y sin tocar el control hace PHOTO_INDEX_IDLE_S."""
        p = self.power
        if p.asleep or p.entering:  # en reposo (o entrando: se está cerrando todo) nadie la usa
            return True
        if time.monotonic() - p.last_activity < PHOTO_INDEX_IDLE_S:
            return False
        return self.nothing_open() if check_open else True

    async def photo_index_loop(self) -> None:
        """De fondo: mantener al día el índice de la búsqueda por texto (ver apps/photoindex.py) mientras nadie usa
        la TV; apenas se toca el control o se abre algo, lo corta (lo hecho queda guardado)."""
        await asyncio.sleep(PHOTO_INDEX_AFTER_S)
        f = self.activities.get("fotos")
        if not isinstance(f, activities_mod.PhotosActivity) or f.command or not f.cfg.get("search_index", True):
            return
        ix, fx = f.indexer, f.faceindexer
        ix.on_change = fx.on_change = getattr(self, "index_badge_changed", None)  # «indexando 35 %» en el menú
        if f.cfg.get("faces", True) and fx.worker_ready() and not f.faces.available():
            try:   # instalación de cero: está con qué buscar caras pero no la base: una vacía, que se va llenando
                await asyncio.to_thread(f.faces.create)
                log.info("Caras: base nueva y vacía en %s", f.faces.path())
            except (OSError, sqlite3.Error) as exc:
                log.warning("Caras: no pude crear la base en %s (%s)", f.faces.path(), exc)
        text_ok = f.searcher.installed() and ix.worker_ready()
        faces_ok = f.faces_on() and fx.worker_ready()
        if not text_ok:
            log.info("Índice de fotos: no está el buscador (%s): no indexo", f.searcher.dir)
        if not faces_ok:
            log.info("Caras: no está la base o el indexador de caras (%s): no las busco", fx.dir)
        if not (text_ok or faces_ok):
            return
        n = 0
        while True:
            try:
                busy = ix if ix.running() else fx if fx.running() else None
                if busy is fx and not fx.killable():   # «Recalcular» pedido desde el celular: que termine
                    await asyncio.sleep(2)
                    continue
                if busy is not None:
                    n += 1
                    # Las teclas lo cortan en el acto (index_stop_now); acá, por si se abrió algo de otra forma.
                    if not self._index_idle(check_open=n % 5 == 0):
                        log.info("Índice de fotos: alguien usa la TV, lo corto")
                        busy.kill()
                        if busy is fx:   # cambiaron las caras: la lista de personas, de nuevo (para «Personas»)
                            self.warm_people()
                    await asyncio.sleep(2)
                    continue
                if self._index_idle():
                    if faces_ok and time.time() - f.faces.last_backup() > FACES_BACKUP_S:  # una vez por día
                        await asyncio.to_thread(f.faces.backup)
                    # Primero el de la búsqueda por texto; con ese al día, las caras (nunca los dos a la vez).
                    if text_ok and (not ix.planned_at or time.monotonic() - ix.planned_at > PHOTO_INDEX_REPLAN_S):
                        await asyncio.to_thread(f.plan_index)
                    if text_ok and (ix.add or ix.remove) and await ix.start():
                        continue
                    if faces_ok and (not fx.planned_at or time.monotonic() - fx.planned_at > PHOTO_INDEX_REPLAN_S):
                        await asyncio.to_thread(f.plan_index, fx)
                    if faces_ok and (fx.add or fx.remove) and await fx.start():
                        continue
                    # Grupos al día, pero no mientras se etiqueta en el celular (cambiarían debajo de los dedos).
                    if faces_ok and fx.regroup_due and time.time() - f.faces.touched > FACES_LABEL_QUIET_S:
                        fx.group_task = asyncio.create_task(fx.regroup())
                        await asyncio.sleep(2)
                        continue
                    if faces_ok:   # nada más que hacer: la lista de personas al día (si no cambió nada, no cuesta)
                        self.warm_people()
            except Exception:  # noqa: BLE001
                log.exception("Índice de fotos: error")
            await asyncio.sleep(30)

    def _local_background(self):
        """La música local o la Radio abierta (las que pueden sonar de fondo con las fotos, además de Tidal)."""
        for ident in ("musica", "radio"):
            act = self.activities.get(ident)
            if isinstance(act, (activities_mod.MpvMediaActivity, activities_mod.RadioActivity)) and not getattr(
                    act, "command", None) and act.running():
                return act
        return None

    # ---------------------------------------------------------------- app que se cierra sola
    def _left_alone(self) -> str | None:
        """La app que estaba en pantalla y se cerró sola (no la cerró tele-cec al cambiar o al entrar en reposo)."""
        fg = self._foreground
        if not fg or fg == "netflix" or fg not in self.activities:
            return None
        if (self._switching or time.monotonic() < self._switch_until or self.power.asleep or self.power.entering
                or self.activities[fg].running()):
            return None
        return fg

    async def watch_apps(self) -> None:
        """Si la app en pantalla se cierra sola (el celular se desconectó, terminó la carpeta de videos, un programa se
        cayó), vuelve el menú de actividades: si no, quedaría el escritorio sin nada que hacer con el control."""
        while True:
            await asyncio.sleep(WATCH_EVERY_S)
            try:
                self._rewatch()
                await self.sync_backdrop()
                gone = self._left_alone()
                if gone is None:
                    continue
                await asyncio.sleep(0.5)  # que no sea un instante de un cambio que recién empieza
                if self._left_alone() != gone:
                    continue
                await self._app_gone(gone)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Error vigilando las apps abiertas")

    async def sync_backdrop(self) -> None:
        """El fondo negro detrás de las apps (ver Activity.backdrop): prendido mientras haya una abierta que lo pida."""
        want = any(act.backdrop() and act.running() for act in self.activities.values())
        try:
            await self.overlay.backdrop(want)
        except Exception:  # noqa: BLE001
            log.exception("No pude %s el fondo negro", "poner" if want else "sacar")

    def _rewatch(self) -> None:
        """Fotos y Radio escuchan los avisos de su mpv (qué foto se ve, qué tema sale). Si el servicio se reinició con
        una de ellas abierta, nadie los escuchaba: la fecha de la esquina quedaba fija. Se vuelven a escuchar."""
        for act in self.activities.values():
            rewatch = getattr(act, "rewatch", None)
            if rewatch is not None and rewatch():
                log.info("%s estaba abierta sin escuchar a su mpv: lo vuelvo a escuchar", act.name)

    async def _app_gone(self, ident: str) -> None:
        act = self.activities[ident]
        log.info("%s se cerró sola", act.name)
        self._foreground = None
        try:
            await act.close()  # lo que le quede abierto (p. ej. el shell de adb de Android)
        except Exception:  # noqa: BLE001
            log.exception("No pude terminar de cerrar %s", act.name)
        if self.page or self.current_app() is not None or self._menu_open:
            return  # hay otra cosa en pantalla (o el menú ya está abierto)
        if isinstance(act, activities_mod.MameActivity):
            await self.games_open()  # salió del juego (Esc en MAME): la lista, para elegir otro
            await self.overlay.toast(CLOSED_TEXT["juegos"], 2500)
            return
        await self.menu_open()
        await self.overlay.toast(getattr(act, "fail_text", "") or CLOSED_TEXT.get(ident) or f"{act.name} se cerró",
                                 4000)

    async def open_tidal(self) -> None:
        """Nombre anterior: elegir Tidal."""
        await self.switch_to("tidal")
