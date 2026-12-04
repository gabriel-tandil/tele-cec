"""Buscar fotos por texto («perro en la playa», «cumpleaños con torta»): el ayudante y las búsquedas guardadas.

El índice es el de rclip (un vector CLIP por foto) y la búsqueda corre en un proceso aparte con su propio Python
(photosearch_worker.py, con torch): tarda de 20 s a un minuto en cargar los modelos y ~2 s por búsqueda en
una Pi 400, y ocupa
~1 GB de memoria. Por eso se lanza recién cuando se va a buscar (al entrar a «Buscar», en la TV o en el celular) y
se cierra solo después de un rato sin usarlo.

Lo que hace falta, en [apps.fotos] search_dir (~/.local/share/tele-cec/buscador; lo arma ./install.sh): venv/
(Python con torch y transformers), traductor/ y clip-texto/ para buscar, y clip-imagen/ para indexar (ver
photosearch_worker.py). El índice (indice.npy y rutas.txt, de rclip o de photoindex_worker.py) puede no estar:
en una instalación de cero lo arma de a poco el indexador de fondo.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path

from ..system.procs import DATA_DIR, LOG_DIR

log = logging.getLogger("actividades")

WORKER = Path(__file__).with_name("photosearch_worker.py")
DEFAULT_DIR = DATA_DIR / "buscador"
READY_TIMEOUT_S = 180.0   # cargar los modelos en una Pi ocupada (con la presentación andando) puede tardar
SEARCH_TIMEOUT_S = 60.0
IDLE_S = 15 * 60          # sin buscar este rato: se cierra (libera ~1 GB)
HISTORY_FILE = "fotos-busquedas"   # en ~/.cache/tele-cec: las últimas búsquedas, la más reciente primero
HISTORY_MAX = 50
HISTORY_SHOWN = 15   # cuántas se muestran en Buscar (las que coinciden con lo escrito, o las últimas)


class PhotoSearch:
    def __init__(self, folder: Path | str | None = None):
        self.dir = Path(folder).expanduser() if folder else DEFAULT_DIR
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self.error = ""
        self.size = 0                      # cuántas filas tiene el índice
        self._lock = asyncio.Lock()        # una búsqueda a la vez (el ayudante responde en orden)
        self._starting: asyncio.Task | None = None
        self._idle: asyncio.Task | None = None
        self._used = 0.0
        self._cache: dict[str, tuple[str, list[tuple[str, float]]]] = {}

    # ------------------------------------------------------------ qué hay
    def python(self) -> Path:
        return self.dir / "venv" / "bin" / "python"

    def installed(self) -> bool:
        """Están el Python y los modelos (el índice puede faltar o estar vacío: lo llena el indexador de fondo)."""
        return not self.missing()

    def missing(self) -> list[str]:
        """Lo que falta para buscar (para tele-cec diagnostico)."""
        return [str(p.relative_to(self.dir)) for p in (self.python(), self.dir / "traductor", self.dir / "clip-texto")
                if not p.exists()]

    def missing_text(self) -> str:
        return f"Falta el buscador de fotos en {self.dir} (ver tele_cec/apps/photosearch.py)"

    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def status(self) -> str:
        """«listo», «preparando» o «apagado» (para mostrar en la TV y en el celular)."""
        if self.running() and self.ready:
            return "listo"
        return "preparando" if self._starting is not None and not self._starting.done() else "apagado"

    # ------------------------------------------------------------ prender y apagar
    def warm(self) -> None:
        """Empieza a cargarlo de fondo (al entrar a «Buscar»: mientras se escribe, ya se va preparando)."""
        if self.installed() and not (self.running() and self.ready) and (
                self._starting is None or self._starting.done()):
            self._starting = asyncio.create_task(self._start())

    async def start(self) -> bool:
        """Lanza el ayudante (si hace falta) y espera a que esté listo."""
        if self.running() and self.ready:
            return True
        if not self.installed():
            self.error = self.missing_text()
            return False
        self.warm()
        assert self._starting is not None
        return await asyncio.shield(self._starting)

    async def _start(self) -> bool:
        t0 = time.monotonic()
        self.ready = False
        try:
            self.proc = await asyncio.create_subprocess_exec(
                str(self.python()), "-I", str(WORKER), str(self.dir),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024)  # una respuesta con cientos de rutas es una sola línea larga
        except OSError as exc:
            self.error = f"No se pudo abrir el buscador: {exc}"
            log.warning("Buscador de fotos: %s", self.error)
            return False
        assert self.proc.stdout is not None and self.proc.stderr is not None
        asyncio.create_task(self._drain(self.proc.stderr))
        try:
            line = await asyncio.wait_for(self.proc.stdout.readline(), READY_TIMEOUT_S)
            info = json.loads(line.decode() or "{}")
        except (asyncio.TimeoutError, ValueError):
            info = {}
        if not info.get("ready"):
            self.error = "El buscador no arrancó (ver el registro)"
            log.warning("Buscador de fotos: no arrancó")
            await self.stop()
            return False
        self.ready, self.error, self.size = True, "", int(info.get("n") or 0)
        log.info("Buscador de fotos listo en %.0f s (%d en el índice)", time.monotonic() - t0, self.size)
        self._touch()
        return True

    async def _drain(self, stream: asyncio.StreamReader) -> None:
        while True:
            line = await stream.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                log.debug("buscador: %s", text[:300])

    def _touch(self) -> None:
        self._used = time.monotonic()
        if self._idle is None or self._idle.done():
            self._idle = asyncio.create_task(self._idle_watch())

    async def _idle_watch(self) -> None:
        while self.running():
            wait = IDLE_S - (time.monotonic() - self._used)
            if wait <= 0:
                log.info("Buscador de fotos: %d min sin usarlo, lo cierro", IDLE_S // 60)
                await self.stop()
                return
            await asyncio.sleep(wait + 1)

    async def stop(self) -> None:
        proc, self.proc, self.ready = self.proc, None, False
        if proc is None or proc.returncode is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b'{"op": "quit"}\n')
                await proc.stdin.drain()
            await asyncio.wait_for(proc.wait(), 5)
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, RuntimeError):
            proc.kill()

    # ------------------------------------------------------------ buscar
    async def search(self, q: str, n: int = 100, only: set[str] | None = None,
                     ) -> tuple[str, list[tuple[str, float]]] | None:
        """(la búsqueda en inglés, [(ruta, parecido)…] de la más parecida a la menos); None si no se pudo
        (el motivo queda en error). only: puntuar solo esas rutas (las que pasan otro filtro: personas, fechas…),
        así ninguna queda afuera por no estar entre las mejores de todas. Las mismas palabras otra vez salen de la
        memoria."""
        q = " ".join(q.split())[:200]
        paths = sorted(only) if only is not None else None
        key = f"{n}:{q.lower()}"
        if paths is not None:
            key += ":" + hashlib.sha1("\n".join(paths).encode()).hexdigest()
        if key in self._cache:
            self._touch()
            return self._cache[key]
        if not await self.start():
            return None
        async with self._lock:
            assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
            try:
                req: dict = {"op": "search", "q": q, "n": n}
                if paths is not None:
                    req["only"] = paths
                self.proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode())
                await self.proc.stdin.drain()
                line = await asyncio.wait_for(self.proc.stdout.readline(), SEARCH_TIMEOUT_S)
                ans = json.loads(line.decode() or "{}")
            except (asyncio.TimeoutError, ValueError, BrokenPipeError, ConnectionResetError) as exc:
                self.error = f"El buscador no respondió ({type(exc).__name__})"
                log.warning("Buscador de fotos: %s", self.error)
                await self.stop()
                return None
        self._touch()
        if "error" in ans:
            self.error = f"Error del buscador: {ans['error']}"
            log.warning("Buscador de fotos: %s", ans["error"])
            return None
        out = (str(ans.get("en") or ""), [(str(p), float(s)) for p, s in ans.get("results") or []])
        log.info("Fotos: busco «%s» («%s»): %d en %s ms", q, out[0], len(out[1]), ans.get("ms"))
        if len(self._cache) > 50:
            self._cache.clear()
        self._cache[key] = out
        return out


# ---------------------------------------------------------------- las últimas búsquedas
def history(path: Path | None = None) -> list[str]:
    try:
        lines = (path or LOG_DIR / HISTORY_FILE).read_text("utf-8").splitlines()
    except OSError:
        return []
    return [ln for ln in lines if ln.strip()][:HISTORY_MAX]


def _fold(text: str) -> str:
    import unicodedata  # noqa: PLC0415
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def matching(text: str, items: list[str], limit: int = HISTORY_SHOWN) -> list[str]:
    """Las búsquedas anteriores que tienen lo escrito (sin tildes ni mayúsculas): primero las que empiezan así,
    después las que lo tienen en el medio; cada grupo de la más reciente a la más vieja. Sin texto, las últimas."""
    t = _fold(" ".join(text.split()))
    if not t:
        return items[:limit]
    first = [q for q in items if _fold(q).startswith(t)]
    rest = [q for q in items if t in _fold(q) and q not in first]
    return (first + rest)[:limit]


def forget(q: str, path: Path | None = None) -> bool:
    """Saca una búsqueda de las anteriores. True si estaba."""
    f = path or LOG_DIR / HISTORY_FILE
    items = history(f)
    keep = [h for h in items if h.lower() != " ".join(q.split()).lower()]
    if len(keep) == len(items):
        return False
    try:
        f.write_text("".join(f"{h}\n" for h in keep), "utf-8")
    except OSError as exc:
        log.warning("Fotos: no pude borrar la búsqueda: %s", exc)
        return False
    return True


def remember(q: str, path: Path | None = None) -> None:
    q = " ".join(q.split())
    if not q:
        return
    f = path or LOG_DIR / HISTORY_FILE
    items = [q] + [h for h in history(f) if h.lower() != q.lower()]
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("\n".join(items[:HISTORY_MAX]) + "\n", "utf-8")
    except OSError as exc:
        log.warning("Fotos: no pude guardar la búsqueda: %s", exc)
