"""El corazón del controller: la cola de teclas, el contexto actual y la ejecución de acciones y macros."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..apps.netflix.cdp import CDPClosed, CDPError
from ..system.cec import OP_STANDBY, CecFrame
from ..keys import key_label
from ..system import audio

log = logging.getLogger("tele")

# Acciones que tiene sentido repetir si se mantiene apretado el botón.
REPEATABLE = {"nav", "seek", "volume", "key", "type", "music", "video", "musica", "radio", "fotos", "yt", "android"}
# Y algunas del Navegador (no todas: OK mantenido no tiene que abrir el enlace varias veces).
REPEATABLE_PREFIXES = ("web:nav:", "web:scroll:", "web:key:", "web:mouse:up", "web:mouse:down", "web:mouse:left",
                       "web:mouse:right")
# Pero estas no, aunque sean de esas apps: mantener ★ apretado no tiene que poner y sacar el me gusta.
ONCE = {"music:like", "fotos:favorite", "yt:like"}
# Una repetición (botón mantenido) que esperó más que esto en la cola ya no se ejecuta.
STALE_REPEAT_S = 0.35
# Con nada abierto, las teclas sin acción abren el menú, salvo estas: los colores y las de encender/apagar
NOT_MENU_KEYS = frozenset({0x71, 0x72, 0x73, 0x74, 0x40, 0x6B, 0x6C, 0x6D})
# Acciones largas: se ejecutan en segundo plano y cualquier otra tecla las cancela.
LONG = {"continue_watching", "profiles", "profile", "home", "my_list", "my_list_toggle", "launch", "macro", "wait", "reload", "app"}
# Acciones con argumento que también tardan (se reconocen por el texto completo).
LONG_FULL = {"music:my_tracks"}
PLAY_ACTIONS = {"play", "play_pause"}
# Indicador "trabajando": texto inicial por acción (las acciones largas lo van actualizando).
# Las que no figuran usan BUSY_DEFAULT; las de QUIET nunca lo muestran (ya se ve lo que hacen).
BUSY_TEXT = {
    "continue_watching": "Buscando «Seguir viendo»…",
    "profiles": "Abriendo los perfiles…",
    "profile": "Entrando al perfil…",
    "home": "Yendo al inicio…",
    "my_list": "Abriendo Mi lista…",
    "launch": "Abriendo Netflix…",
    "reload": "Recargando…",
    "play": "Reproduciendo…",
    "play_pause": "Reproduciendo…",
    "next_episode": "Siguiente episodio…",
    "smart_skip": "Un momento…",
}
BUSY_DEFAULT = "Un momento…"
QUIET = REPEATABLE | {"none", "toast", "my_list_toggle", "wait", "nav_mode", "mute", "subtitles", "audio", "pause", "app", "menu", "help", "web", "close"}
# Acciones que no necesitan el navegador.
OFFLINE_OK = {"launch", "wait", "none", "macro", "app", "music", "menu", "video", "musica", "radio", "fotos", "toast", "help", "yt", "android", "juegos", "web", "close"}


class CoreMixin:
    """Entrada de teclas, contexto y acciones. Los handlers a_<acción> están repartidos en los otros módulos."""

    def _init_core(self) -> None:
        self.queue: asyncio.Queue[tuple[int | str | None, float]] = asyncio.Queue(maxsize=32)
        self._ctx = "offline"
        self._last_key: tuple[int | None, float] = (None, 0.0)
        self._released = True
        self._key_held = False   # la tecla que se está ejecutando es la repetición de un botón mantenido
        # ¿La pulsación anterior avisó que se soltó (0x45)? Hay teles que no repiten la tecla mantenida pero sí avisan
        # al soltarla: ahí, «apretado y sin soltar» ya es mantenido (la flecha del mouse se desliza).
        self._releases = 0
        self._releases_mark = 0
        self._release_works = False
        self._macro_task: asyncio.Task | None = None
        from .sleeptimer import SleepTimer  # noqa: PLC0415
        self.sleep_timer = SleepTimer(self)  # temporizador para apagar (Sonido en el menú, o el celular)

    # ================================================================ entrada
    def on_key(self, code: int) -> None:
        try:
            self.queue.put_nowait((code, time.monotonic()))
        except asyncio.QueueFull:
            log.debug("Cola de teclas llena: descarto %s", key_label(code))

    def on_char(self, ch: str) -> None:
        """Una letra escrita con el teclado en un campo de texto del panel (Buscar): va en la cola, en orden con
        las teclas."""
        try:
            self.queue.put_nowait(("char:" + ch, time.monotonic()))
        except asyncio.QueueFull:
            log.debug("Cola de teclas llena: descarto la letra %r", ch)

    def on_gamepad_key(self, code: int, button: str = "") -> None:
        """Un botón del joystick (ya traducido a tecla del control). En las apps que usan el joystick ellas
        mismas ([gamepad] menu_only_in: los juegos, un emulador propio) el servicio solo atiende exit_buttons
        (p. ej. mantener Back: salir del juego) y menu_buttons (el botón del medio: nuestro menú encima)."""
        mine = (self._gamepad_menu_only and not self._menu_open and not self._switching and not self.page
                and not self.power.asleep and (cur := self.current_app()) is not None
                and self.activities[cur].context in self._gamepad_menu_only)
        if not mine:
            if button == "BACK+START" or button.endswith(":HOLD"):
                return  # fuera de los juegos, esos botones ya hicieron lo suyo por separado
            self.on_key(code)
            return
        if button.upper() in self._gamepad_exit_buttons:
            # Mantener Back: salir del juego (y la lista de juegos) o, en otro programa, el menú.
            if self.used():
                return
            if self.activities[cur].context == "juegos":
                log.info("Joystick: %s mantenido, salgo del juego", button.partition(":")[0])
                self._macro_task = asyncio.get_running_loop().create_task(self._run_bg("juegos:quit"))
                return
            menu = next((c for c, a in (self.cfg.bindings.get("global") or {}).items() if a == "menu"), None)
            if menu is not None:
                self.on_key(menu)
            return
        if button.upper() in self._gamepad_menu_buttons:
            if self.activities[cur].context == "juegos":
                # En un juego: la lista encima del juego (seguir, salir, opciones de MAME, otras actividades).
                exit_code = next((c for c, a in (self.cfg.bindings.get("juegos") or {}).items()
                                  if a == "juegos:list"), None)
                if exit_code is not None:
                    self.on_key(exit_code)
                    return
            menu = next((c for c, a in (self.cfg.bindings.get("global") or {}).items() if a == "menu"), None)
            if menu is not None:
                self.on_key(menu)

    def on_release(self) -> None:
        """La TV avisó que se soltó el botón (0x45)."""
        try:
            self.queue.put_nowait((None, time.monotonic()))
        except asyncio.QueueFull:
            self._released = True

    def on_frame(self, frame: CecFrame) -> None:
        self.power.on_frame(frame)
        if frame.opcode == OP_STANDBY:
            log.info("La TV pasó a standby")
            if self.cfg.cec.get("pause_on_standby", True) and (self.page or self.current_app()):
                asyncio.get_running_loop().create_task(self._pause_if_playing())

    # ================================================================ bucles
    async def run(self) -> None:
        # El panel del menú se abre (oculto) de entrada: así aparece al instante con la tecla Menú.
        warm = asyncio.create_task(self.startup_menu())  # y el menú abierto, si no hay nada en pantalla
        power = asyncio.create_task(self.power.run())
        watch = asyncio.create_task(self.watch_apps())  # si la app en pantalla se cierra sola, vuelve el menú
        dates = asyncio.create_task(self.resume_photo_dates())  # las fechas de las fotos que falten, de fondo
        index = asyncio.create_task(self.photo_index_loop())  # el índice de la búsqueda por texto, sin usar la TV
        pads = asyncio.create_task(self.gamepads.run())  # joysticks: se detectan solos al conectarlos
        people = asyncio.create_task(self.warm_people_later())  # la lista de personas, lista para abrir «Personas»
        try:
            await asyncio.gather(self.browser_loop(), self.key_loop())
        finally:
            warm.cancel()
            people.cancel()
            power.cancel()
            watch.cancel()
            dates.cancel()
            index.cancel()
            pads.cancel()

    async def key_loop(self) -> None:
        while True:
            code, ts = await self.queue.get()
            if code is None:
                self._released = True
                self._releases += 1
                continue
            if isinstance(code, str):  # una letra del teclado (Buscar)
                try:
                    await self.menu_char(code.removeprefix("char:"))
                except Exception:  # noqa: BLE001
                    log.exception("Error escribiendo %r", code)
                continue
            age = time.monotonic() - ts
            if age > 3:
                log.debug("Descarto tecla vieja %s", key_label(code))
                continue
            # Repetición de un botón mantenido que quedó esperando porque la página venía lenta: si se
            # ejecutara, el foco seguiría moviéndose después de soltar el botón.
            if age > STALE_REPEAT_S and code == self._last_key[0] and not self._released:
                log.debug("Descarto repetición atrasada %s (%.0f ms en cola)", key_label(code), age * 1000)
                continue
            try:
                await self.handle_key(code, ts)
            except CDPClosed:
                log.warning("Se perdió %s mientras se ejecutaba la acción", self.bname)
            except Exception:  # noqa: BLE001
                log.exception("Error manejando la tecla %s", key_label(code))

    # ================================================================ teclas
    async def context(self) -> str:
        if self._menu_open or self._switching:
            return "menu"
        return await self.app_context()

    async def app_context(self) -> str:
        """El contexto de la actividad abierta, aunque tenga el menú encima («offline» si no hay ninguna)."""
        if not self.page:
            cur = self.current_app()
            if cur == "tidal":
                return "tidal_nav" if self._tidal_nav else "tidal"
            self._tidal_nav = self.music.start_in_nav  # la próxima vez que se abra, arranca así
            if cur is None:
                return "offline"
            act = self.activities[cur]
            if hasattr(act, "key_context"):  # el Navegador: le pregunta a la página si se está escribiendo
                return await act.key_context()
            return act.context
        try:
            r = await self.js("ctx")
            return r.get("ctx", "browse")
        except CDPClosed:
            return "offline"
        except CDPError as exc:
            log.debug("No pude leer el contexto: %s", exc)
            return "browse"

    def used(self) -> bool:
        """Alguien tocó el control. True si esa tecla solo sirvió para despertar la Pi, cancelar la cuenta regresiva del
        reposo o retrasar el temporizador para apagar (entonces no le llega a la app: un OK no pausa la película)."""
        self.index_stop_now()  # el índice de fotos de fondo: que no le quite nada a lo que se va a hacer
        if self.power.note_key():
            return True
        return self.sleep_timer.note_key()

    async def handle_key(self, code: int, ts: float | None = None) -> None:
        if self.used():  # cualquier tecla: alguien usa la TV (despierta, cancela o retrasa el reposo)
            log.info("Tecla %s: solo para despertar o seguir (no le llega a la app)", key_label(code))
            return
        label = key_label(code)
        if ts is not None and time.monotonic() - ts > 0.15:
            log.debug("Tecla %s: %.0f ms en cola", label, (time.monotonic() - ts) * 1000)
        if self._key_echo and self.page:
            asyncio.get_running_loop().create_task(self._echo(code))
        if self._switching:
            log.info("Tecla %s ignorada: cambiando de actividad", label)
            return
        timer = self.sleep_timer.key_press(code)  # • dos veces seguidas: el temporizador, desde cualquier pantalla
        if timer:
            self._last_key, self._released = (code, time.monotonic()), False
            await self.timer_key(timer)
            return
        self._ctx = await self.context()
        found = self.cfg.action_for(self._ctx, code)
        if not found and self._ctx == "offline" and code not in NOT_MENU_KEYS:
            found = ("menu", "offline")   # nada abierto (la pantalla vacía): cualquier tecla abre el menú (no los colores)
        if not found:
            log.info("Tecla %s: sin acción en el contexto '%s'", label, self._ctx)
            return
        action, where = found
        first = action[0] if isinstance(action, list) and action else action
        name = str(first).partition(":")[0]

        # Botón mantenido = 0x44 repetidos sin 0x45 en el medio. Las acciones "no repetibles"
        # (macros, perfiles, botón inteligente…) solo se ejecutan una vez por pulsación.
        # Si la TV no manda 0x45, se usa debounce_ms como respaldo.
        now = time.monotonic()
        last_code, last_t = self._last_key
        held = (last_code == code and not self._released
                and now - last_t < self.cfg.netflix.get("debounce_ms", 700) / 1000)
        self._last_key = (code, now)
        self._released = False
        self._key_held = held
        if not held:
            self._release_works = self._releases > self._releases_mark
            self._releases_mark = self._releases
        repeatable = (isinstance(action, str) and action.strip() not in ONCE
                      and (name in REPEATABLE or action.strip().startswith(REPEATABLE_PREFIXES)))
        if held and not repeatable:
            log.debug("Tecla %s mantenida: ignorada", label)
            return

        if self._macro_task and not self._macro_task.done():
            self._macro_task.cancel()
            log.info("Acción en curso cancelada por otra tecla")
        if name == "back" and self._busy_persist_until > time.monotonic():
            # Atrás mientras carga lo que se pidió antes: ese indicador ya no corresponde.
            await self.busy_clear()

        log.info("Tecla %s [%s] -> %s", label, self._ctx, action if isinstance(action, str) else " + ".join(map(str, action)))
        # En la lista, PLAY abre la ficha y espera su botón: también va en segundo plano.
        if (isinstance(action, list) or name in LONG or str(first).strip() in LONG_FULL
                or (name in PLAY_ACTIONS and self._ctx == "browse")):
            self._macro_task = asyncio.create_task(self._run_bg(action))
        else:
            await self.run_action(action)

    async def _run_bg(self, action: Any) -> None:
        try:
            await self.run_action(action)
        except asyncio.CancelledError:
            pass
        except CDPClosed:
            log.warning("Se perdió %s durante la acción %s", self.bname, action)
        except Exception:  # noqa: BLE001
            log.exception("Error en la acción %s", action)

    async def run_action(self, action: Any, depth: int = 0) -> None:
        if depth > 8:
            log.warning("Macros demasiado anidadas; corto en %s", action)
            return
        if depth == 0:
            name = str(action[0] if isinstance(action, list) and action else action).strip().partition(":")[0]
            text = "" if name in QUIET else BUSY_TEXT.get(name, BUSY_DEFAULT)
            if name in PLAY_ACTIONS and self._ctx != "browse":
                text = ""  # en el reproductor play/pausa es instantáneo
            start = time.monotonic()
            try:
                async with self.feedback(text):
                    await self.run_action(action, 1)
            finally:
                took = time.monotonic() - start
                (log.info if took >= 1 else log.debug)("%s: %.1f s", action if isinstance(action, str)
                                                       else " + ".join(map(str, action)), took)
            return
        if isinstance(action, list):
            for i, step in enumerate(action):
                if i:
                    self._ctx = await self.context()
                await self.run_action(step, depth + 1)
            return
        name, _, arg = str(action).strip().partition(":")
        handler = getattr(self, f"a_{name}", None)
        if handler is None:
            log.warning("Acción desconocida: %r", action)
            return
        if self.page is None and name not in OFFLINE_OK:
            log.info("%s no está conectado: no puedo ejecutar %s", self.bname, action)
            return
        if name == "macro":
            await self.a_macro(arg, depth)
        else:
            await handler(arg)

    async def output_volume(self, sign: str, step: float = 0.05) -> bool:
        """▲ ▼ (o Vol ±) en Videos, Música, Radio, Tidal y Netflix: el volumen de la salida de sonido (la TV o el
        parlante Bluetooth), no el del programa. PipeWire lo guarda por salida: cambiarlo en una no toca la otra.
        False si no hay PipeWire (entonces se usa el del programa, como antes)."""
        if not audio.available():
            return False
        if not await audio.change_volume("-" if sign == "-" else "+", max(1, round(step * 100))):
            return False
        level, _muted = await audio.get_volume()
        kind = await asyncio.to_thread(audio.default_kind)
        where = {"hdmi": "TV", "bluetooth": "Bluetooth"}.get(kind, "")
        if level is not None:
            log.info("Volumen de la salida%s: %d %%", f" ({where})" if where else "", level)
            await self.toast(f"Volumen {level} %" + (f" · {where}" if where else ""), 1200)
        return True

    async def toast(self, text: str, ms: int = 1800) -> None:
        """Aviso breve: en la página de Netflix o, sin navegador (o con el menú abierto), en el panel."""
        if self.page and not self._menu_open:
            try:
                await self.js("toast", text, ms)
                return
            except CDPError:
                pass
        await self.overlay.toast(text, ms)

    # ---------------------------------------------------------------- acciones generales
    async def a_none(self, arg: str) -> None:
        return None

    async def a_toast(self, arg: str) -> None:
        await self.toast(arg)

    async def a_wait(self, arg: str) -> None:
        try:
            await asyncio.sleep(max(0, int(arg or "500")) / 1000)
        except ValueError:
            log.warning("wait:%s inválido (milisegundos)", arg)

    async def a_macro(self, arg: str, depth: int = 0) -> None:
        macro = self.cfg.macros.get(arg)
        if macro is None:
            log.warning("No existe la macro %r (definila en [macros])", arg)
            return
        await self.run_action(macro if isinstance(macro, list) else [macro], depth + 1)
