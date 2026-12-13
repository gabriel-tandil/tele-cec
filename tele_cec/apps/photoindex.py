"""Mantener al día el índice de la búsqueda por texto, de fondo, cuando la TV no se usa.

Compara la lista de la presentación (las fotos y videos de las carpetas de Fotos) con el índice:
- las que no están, se agregan (las de las carpetas más nuevas primero);
- las que están en el índice pero ya no existen, se sacan;
- las que cambiaron (otro tamaño u otra fecha de modificación que la que se anotó al indexarlas) se vuelven a hacer.
  Esto pide mirar el tamaño de cada archivo (en una carpeta de red tarda): se hace como mucho una vez por día. Las
  que vinieron de rclip se anotan la primera vez que se miran.

El trabajo lo hace photoindex_worker.py (con el Python del buscador y la prioridad más baja). Lo lanza el
controller cuando la TV está en reposo o no hay nada abierto hace un rato, y lo corta apenas se toca el control:
lo hecho queda guardado y la próxima vez sigue. En cada tanda vuelve a calcular unas pocas fotos ya indexadas y las
compara con lo guardado (si no coinciden, lo dice y las vuelve a hacer).

Anotaciones en la carpeta del buscador: indexado.json ({ruta: [tamaño, fecha]}), fallidos.json ({ruta: cuándo}:
no se pudieron leer; se reintentan a los 30 días) y tareas.json (lo que se le pasa al indexador).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import signal
import time
from pathlib import Path

from . import photoindex_store
from .folders import IMAGE_EXT, VIDEO_EXT

log = logging.getLogger("actividades")

WORKER = Path(__file__).with_name("photoindex_worker.py")
INDEX_EXT = (IMAGE_EXT - {".heic", ".heif"}) | VIDEO_EXT   # (Pillow no lee HEIC)
STAT_EVERY_S = 24 * 3600      # revisar si cambiaron (tamaño y fecha de cada archivo): como mucho una vez por día
RETRY_FAILED_S = 30 * 24 * 3600
CHECK_SAMPLE = 10             # fotos ya indexadas que se vuelven a calcular en cada tanda (si coinciden)
CHECK_MIN_COS = 0.97
STOP_WAIT_S = 30.0


class PhotoIndexer:
    def __init__(self, folder: Path, skip: list[str] | None = None):
        self.dir = Path(folder)
        self.skip = [str(Path(s).expanduser()) for s in (skip or [])]   # carpetas que no se indexan
        self.proc: asyncio.subprocess.Process | None = None
        self.add: list[str] = []
        self.remove: list[str] = []
        self.indexed = 0
        self.planned_at = 0.0
        self.progress = (0, 0)
        self.last_check: list[float] = []
        self._task: asyncio.Task | None = None
        self.killed = False
        self.added_total = 0    # cuántas se agregaron desde que arrancó tele-cec (para el aviso al volver del reposo)
        self._run_from = self._run_remove = 0   # en esta vuelta: desde cuántas agregadas, cuántas para sacar
        self.on_change = None   # se llama (sin argumentos) al empezar, con cada tanda guardada y al terminar o cortarse

    # ------------------------------------------------------------ lo anotado
    def _json(self, name: str) -> dict:
        try:
            data = json.loads((self.dir / name).read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_json(self, name: str, data: dict) -> None:
        f = self.dir / name
        tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
            tmp.replace(f)
        except OSError as exc:
            log.warning("Índice de fotos: no pude guardar %s (%s)", name, exc)

    def worker_ready(self) -> bool:
        return (self.dir / "venv" / "bin" / "python").exists() and (self.dir / "clip-imagen").is_dir()

    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def status_text(self) -> str:
        """«Índice: 59.291 · faltan 1.657 (se agregan con la TV sin usar)»."""
        n = f"{self.indexed:,}".replace(",", ".")
        if self.running():
            done, total = self.progress
            return f"Índice: {n} · agregando {done} de {total} (se corta al tocar el control)"
        if self.add:
            return f"Índice: {n} · faltan {len(self.add):,} (se agregan con la TV sin usar)".replace(",", ".")
        return f"Índice: {n} · al día" if self.planned_at else f"Índice: {n}"

    def badge_text(self) -> str:
        """«indexando 35 %» mientras trabaja (el cartelito de la fila de Fotos en el menú); "" si no."""
        if not self.running():
            return ""
        done, total = self.progress
        return f"indexando {max(0, done) * 100 // total if total else 0} %"

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001  (un aviso que falla no corta el índice)
                log.exception("Índice de fotos: no pude avisar el progreso")

    def rename(self, mapping: dict[str, str]) -> int:
        """Fotos movidas o renombradas (el mismo archivo; ver photomoves): sus vectores pasan a la ruta nueva. Solo
        con el indexador parado (lo llama plan_index). Cuántas filas cambiaron."""
        if self.running() or not mapping:
            return 0
        n = photoindex_store.rename_paths(str(self.dir), mapping)
        if n:
            for name in ("indexado.json", "fallidos.json"):
                data = self._json(name)
                hit = {o: nw for o, nw in mapping.items() if o in data and nw not in data}
                if hit:
                    for o, nw in hit.items():
                        data[nw] = data.pop(o)
                    self._save_json(name, data)
        return n

    # ------------------------------------------------------------ qué hay que hacer (en un hilo: lee y mira archivos)
    def plan(self, listed: list[str], roots: list[str], keep: str | None = None) -> bool:
        """Arma las tareas comparando la lista de la presentación (`listed`, de las carpetas `roots`) con el índice.
        keep: solo va lo de adentro de esa carpeta (la colección): lo de afuera que esté en el índice se saca, aunque
        exista ([apps.fotos] index_scope = "coleccion"). True si hay algo para hacer."""
        indexed = photoindex_store.indexed_paths(str(self.dir))
        if indexed is None:   # instalación de cero (sin el de rclip): se arma entero, de a poco
            log.info("Índice de fotos: todavía no hay índice en %s: empieza de cero", self.dir)
            indexed = set()
        outside: list[str] = []
        if keep:
            inside = keep.rstrip("/") + "/"
            outside = [f for f in indexed if not f.startswith(inside)]
            for name in ("indexado.json", "fallidos.json"):   # (las anotaciones de lo de afuera, también)
                data = self._json(name)
                drop = [f for f in data if f and not f.startswith(inside)]
                if drop:
                    for f in drop:
                        del data[f]
                    self._save_json(name, data)
            if outside:
                log.info("Índice de fotos: %d de afuera de la colección (%s): se sacan", len(outside), keep)
        skip = tuple(s.rstrip("/") + "/" for s in self.skip)
        want = [f for f in dict.fromkeys(listed) if os.path.splitext(f)[1].lower() in INDEX_EXT
                and not f.startswith(skip)]
        want_set = set(want)
        failed = self._json("fallidos.json")
        now = time.time()
        add = [f for f in want if f not in indexed and now - float(failed.get(f, 0)) > RETRY_FAILED_S]
        # Las que ya no están: solo de las carpetas que se recorrieron, y si de verdad no existen.
        in_roots = tuple(r.rstrip("/") + "/" for r in roots)
        remove = [f for f in indexed if f.startswith(in_roots) and f not in want_set and not f.startswith(skip)
                  and not os.path.exists(f)]
        remove = list(dict.fromkeys(remove + outside))
        # Las que cambiaron: como mucho una vez por día (mira el tamaño y la fecha de cada una).
        meta = self._json("indexado.json")
        changed: list[str] = []
        if now - float(meta.get("", 0) or 0) > STAT_EVERY_S:
            for f in want:
                if f not in indexed:
                    continue
                try:
                    st = os.stat(f)
                except OSError:
                    continue
                cur = [st.st_size, int(st.st_mtime)]
                if f not in meta:
                    meta[f] = cur  # (las que vinieron de rclip: se anotan como están)
                elif meta[f] != cur:
                    changed.append(f)
            meta[""] = now
            self._save_json("indexado.json", meta)
        self.add = sorted(add + changed, reverse=True)   # las carpetas más nuevas primero
        self.remove = remove
        self.indexed = len(indexed)
        self.planned_at = time.monotonic()
        if self.add or self.remove:
            log.info("Índice de fotos: %d en el índice, faltan %d (%d cambiaron), sobran %d", len(indexed),
                     len(add), len(changed), len(remove))
        return bool(self.add or self.remove)

    # ------------------------------------------------------------ trabajar y parar
    async def start(self) -> bool:
        if self.running() or not (self.add or self.remove) or not self.worker_ready():
            return self.running()
        indexed = photoindex_store.indexed_paths(str(self.dir)) or set()
        sample = [p for p in random.sample(sorted(indexed), min(len(indexed), 400))
                  if os.path.splitext(p)[1].lower() in IMAGE_EXT][:CHECK_SAMPLE]
        jobs = self.dir / "tareas.json"
        self._save_json("tareas.json", {"remove": self.remove, "add": self.add, "check": sample})
        try:
            self.proc = await asyncio.create_subprocess_exec(
                str(self.dir / "venv" / "bin" / "python"), "-I", str(WORKER), str(self.dir), str(jobs),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024, start_new_session=True)  # su propio grupo: kill() corta también los ffmpeg
        except OSError as exc:
            log.warning("Índice de fotos: no pude abrir el indexador: %s", exc)
            return False
        log.info("Índice de fotos: empiezo (%d para agregar, %d para sacar)", len(self.add), len(self.remove))
        self._run_from, self._run_remove = self.added_total, len(self.remove)   # (para «al día (N agregadas…)»)
        self.progress = (0, len(self.add))
        self._task = asyncio.create_task(self._listen(self.proc))
        self._changed()
        return True

    def kill(self) -> None:
        """Lo corta en el acto (también el ffmpeg de un video a medio leer): alguien usa la TV y no tiene que
        esperar. Se pierde lo que no se guardó (a lo sumo SAVE_EVERY archivos): la próxima vez se rehace."""
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        self.killed = True

    async def stop(self) -> None:
        """Lo corta (guarda lo hecho y sale)."""
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
            await asyncio.wait_for(proc.wait(), STOP_WAIT_S)
        except (asyncio.TimeoutError, ProcessLookupError):
            proc.kill()
        if self._task:
            try:
                await asyncio.wait_for(self._task, 5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

    async def _listen(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None and proc.stderr is not None
        err = asyncio.create_task(self._drain(proc.stderr))
        meta = self._json("indexado.json")
        failed = self._json("fallidos.json")
        bad: list[str] = []
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line.decode())
            except ValueError:
                continue
            if "check" in msg:
                cos = float(msg.get("cos") or 0)
                self.last_check.append(cos)
                if cos < CHECK_MIN_COS:
                    bad.append(msg["check"])
                    log.warning("Índice de fotos: %s no coincide con lo guardado (%.3f): la vuelvo a hacer",
                                msg["check"], cos)
            elif "saved" in msg:
                ok, fail = msg.get("ok") or [], msg.get("failed") or []
                stats = await asyncio.to_thread(_stats, ok)
                meta.update(stats)
                now = time.time()
                failed.update({f: now for f in fail})
                await asyncio.to_thread(self._save_json, "indexado.json", meta)
                await asyncio.to_thread(self._save_json, "fallidos.json", failed)
                done = set(ok) | set(fail)
                self.add = [f for f in self.add if f not in done]
                self.indexed += len(ok)
                self.added_total += len(ok)
                self.progress = (msg.get("saved", 0), msg.get("total", 0))
                self._changed()
            elif msg.get("done"):
                self.remove = []
                added = self.added_total - self._run_from
                log.info("Índice de fotos: al día (%d %s, %d %s)", added, "agregada" if added == 1 else "agregadas",
                         self._run_remove, "sacada" if self._run_remove == 1 else "sacadas")
            elif msg.get("stopped"):
                log.info("Índice de fotos: cortado (faltan %d; sigue la próxima vez)", len(self.add))
        await proc.wait()
        err.cancel()
        if self.killed:
            self.killed = False
            log.info("Índice de fotos: cortado (faltan %d; sigue la próxima vez)", len(self.add))
        self._changed()  # ya no trabaja: el cartelito del menú se va
        if bad:
            self.add = sorted(set(self.add) | set(bad), reverse=True)
            meta = self._json("indexado.json")
            for f in bad:
                meta.pop(f, None)
            self._save_json("indexado.json", meta)
        if self.last_check:
            log.info("Índice de fotos: revisión, parecido mínimo %.3f (%d fotos)", min(self.last_check),
                     len(self.last_check))
            self.last_check = []

    async def _drain(self, stream: asyncio.StreamReader) -> None:
        while True:
            line = await stream.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                log.debug("indexador: %s", text[:300])


def _stats(paths: list[str]) -> dict[str, list[int]]:
    out = {}
    for f in paths:
        try:
            st = os.stat(f)
        except OSError:
            continue
        out[f] = [st.st_size, int(st.st_mtime)]
    return out
