"""Mantener al día la base de caras, de fondo, cuando la TV no se usa (como photoindex.py con la búsqueda por texto).

Compara la lista de la presentación con la base de caras (ver faces.py):
- las fotos que no están (o que cambiaron de tamaño), y los videos de los que no hay ningún cuadro, se agregan (las
  de las carpetas más nuevas primero). Mirar el tamaño de cada foto en una carpeta de red tarda: se hace como mucho
  una vez por día;
- las que están en la base pero ya no existen, se sacan, salvo las que tienen alguna cara con nombre (esas quedan:
  si se movió una carpeta, los nombres no se pierden).
Solo las de [apps.fotos] faces_root (las rutas de la base son relativas a esa carpeta), sin las carpetas ocultas
(«.fotos otros»), la papelera ni las de search_skip.

El trabajo lo hace faceindex_worker.py (con el Python de la carpeta de caras, que tiene OpenCV, y la prioridad más
baja). Lo lanza el controller cuando la TV está en reposo o no hay nada abierto hace un rato (después del índice de la
búsqueda por texto: nunca los dos a la vez), y lo corta apenas se toca el control.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sqlite3
import time
from pathlib import Path

from .folders import VIDEO_EXT

log = logging.getLogger("actividades")

WORKER = Path(__file__).with_name("faceindex_worker.py")
GROUPS = Path(__file__).with_name("facegroups.py")
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic", ".webp"}   # las que lee el indexador de caras
SKIP_DIRS = {"Papelera-fotos", "System Volume Information"}
STAT_EVERY_S = 24 * 3600
STAMP_FILE = "revisado.json"   # en la carpeta de caras: {"": cuándo se miraron los tamaños por última vez}
JOBS_FILE = "tareas.json"
STOP_WAIT_S = 30.0


class FaceIndexer:
    def __init__(self, folder: Path, root: str, skip: list[str] | None = None):
        self.dir = Path(folder)
        self.root = str(root).rstrip("/")
        self.skip = [str(Path(s).expanduser()).rstrip("/") + "/" for s in (skip or [])]
        self.proc: asyncio.subprocess.Process | None = None
        self.add: list[str] = []
        self.remove: list[int] = []
        self.planned_at = 0.0
        self.progress = (0, 0)
        self.faces_added = 0
        self._task: asyncio.Task | None = None
        self.killed = False
        self.on_change = None   # se llama (sin argumentos) al empezar, con cada tanda guardada y al terminar
        self.group_proc: asyncio.subprocess.Process | None = None   # rearmando los grupos (ver facegroups.py)
        self.grouped_at = 0.0   # cuándo se terminaron de rearmar por última vez (time.time)
        self.regroup_due = False   # hay caras nuevas: rearmar los grupos cuando nadie use la TV ni el etiquetado
        self.group_task: asyncio.Task | None = None
        self.manual = False     # lo pidieron desde el celular («Recalcular»): no lo corta el control

    def db(self) -> Path:
        return self.dir / "caras.sqlite"

    def worker_ready(self) -> bool:
        """Está con qué buscar caras (el venv y los modelos; la base, si falta, se crea vacía: FaceDB.create)."""
        return all(p.exists() for p in (self.dir / "venv" / "bin" / "python", self.dir / "modelos" / "yunet.onnx",
                                        self.dir / "modelos" / "sface.onnx"))

    def missing(self) -> list[str]:
        """Lo que falta para buscar caras (para tele-cec diagnostico)."""
        return [str(p.relative_to(self.dir)) for p in (self.dir / "venv" / "bin" / "python",
                                                       self.dir / "modelos" / "yunet.onnx",
                                                       self.dir / "modelos" / "sface.onnx") if not p.exists()]

    def running(self) -> bool:
        return self.indexing() or self.grouping()

    def killable(self) -> bool:
        """Trabajando en algo que se corta al tocar el control (lo pedido desde el celular, no)."""
        return self.indexing() or (self.grouping() and not self.manual)

    def indexing(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def grouping(self) -> bool:
        return self.group_proc is not None and self.group_proc.returncode is None

    def badge_text(self) -> str:
        """«caras 35 %» mientras trabaja (el cartelito de la fila de Fotos en el menú); "" si no."""
        if self.grouping():
            return "agrupando caras"
        if not self.indexing():
            return ""
        done, total = self.progress
        return f"caras {max(0, done) * 100 // total if total else 0} %"

    def status_text(self) -> str:
        if self.grouping():
            return "Caras: agrupando las que no tienen nombre (se corta al tocar el control)"
        if self.indexing():
            done, total = self.progress
            return f"Caras: revisando {max(0, done)} de {total} (se corta al tocar el control)"
        if self.add:
            return f"Caras: faltan revisar {len(self.add):,} (se hace con la TV sin usar)".replace(",", ".")
        return "Caras: al día" if self.planned_at else ""

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                log.exception("Caras: no pude avisar el progreso")

    # ------------------------------------------------------------ qué hay que hacer (en un hilo)
    def _wanted(self, path: str) -> bool:
        prefix = self.root + "/"
        if not path.startswith(prefix) or any(path.startswith(s) for s in self.skip):
            return False
        parts = path[len(prefix):].split("/")
        if any(p.startswith(".") or p in SKIP_DIRS for p in parts):
            return False
        return os.path.splitext(path)[1].lower() in PHOTO_EXT | VIDEO_EXT

    def plan(self, listed: list[str], roots: list[str]) -> bool:
        """Arma las tareas comparando la lista de la presentación con la base. True si hay algo para hacer."""
        if not self.db().exists() or not any(self.root == r.rstrip("/") or self.root.startswith(r.rstrip("/") + "/")
                                             or r.startswith(self.root + "/") for r in roots):
            return False
        c = sqlite3.connect(f"file:{self.db()}?mode=ro", uri=True, timeout=30)
        try:
            rows = c.execute("SELECT id, tipo, rel, tam FROM archivos").fetchall()
            named = {r[0] for r in c.execute("SELECT DISTINCT archivo FROM caras WHERE persona IS NOT NULL")}
        finally:
            c.close()
        photos = {rel: (i, tam) for i, tipo, rel, tam in rows if tipo == "foto"}
        videos: dict[str, list[int]] = {}
        for i, tipo, rel, _tam in rows:
            if tipo == "video":
                videos.setdefault(rel.rsplit("__", 1)[0], []).append(i)
        want = [f for f in dict.fromkeys(listed) if self._wanted(f)]
        prefix = self.root + "/"
        add: list[str] = []
        have: list[str] = []
        for f in want:
            rel = f[len(prefix):]
            if os.path.splitext(f)[1].lower() in VIDEO_EXT:
                if rel not in videos:
                    add.append(f)
            elif rel not in photos:
                add.append(f)
            else:
                have.append(f)
        # Las que cambiaron (otro tamaño): como mucho una vez por día.
        changed: list[str] = []
        stamp = self._stamp()
        now = time.time()
        if now - stamp > STAT_EVERY_S:
            for f in have:
                try:
                    size = os.stat(f).st_size
                except OSError:
                    continue
                if size != photos[f[len(prefix):]][1]:
                    changed.append(f)
            self._save_stamp(now)
        # Las que ya no están: solo si la carpeta está montada y de verdad no existen.
        listed_rel = {f[len(prefix):] for f in want}
        # Las que tienen caras con nombre no se sacan nunca (si se movió una carpeta, los nombres no se pierden).
        remove: list[int] = []
        kept = 0
        if os.path.isdir(self.root) and listed_rel:
            gone = [(rel, [i]) for rel, (i, _tam) in photos.items()] + list(videos.items())
            for rel, ids in gone:
                if rel in listed_rel or os.path.exists(prefix + rel) or not self._wanted(prefix + rel):
                    continue
                if any(i in named for i in ids):
                    kept += 1
                else:
                    remove += ids
        if kept:
            log.info("Caras: %d archivos que ya no están tienen caras con nombre: quedan en la base", kept)
        self.add = sorted(set(add + changed), reverse=True)   # las carpetas más nuevas primero
        self.remove = remove
        self.planned_at = time.monotonic()
        if self.add or self.remove:
            log.info("Caras: faltan revisar %d (%d cambiaron), sobran %d archivos", len(add), len(changed), len(remove))
        return bool(self.add or self.remove)

    def _stamp(self) -> float:
        try:
            return float(json.loads((self.dir / STAMP_FILE).read_text("utf-8")).get("", 0))
        except (OSError, ValueError, AttributeError, TypeError):
            return 0.0

    def _save_stamp(self, when: float) -> None:
        try:
            (self.dir / STAMP_FILE).write_text(json.dumps({"": when}), "utf-8")
        except OSError as exc:
            log.warning("Caras: no pude guardar %s (%s)", STAMP_FILE, exc)

    # ------------------------------------------------------------ trabajar y parar
    async def start(self) -> bool:
        if self.running() or not (self.add or self.remove) or not self.worker_ready():
            return self.running()
        jobs = self.dir / JOBS_FILE
        try:
            jobs.write_text(json.dumps({"root": self.root, "remove": self.remove, "add": self.add},
                                       ensure_ascii=False), "utf-8")
            self.proc = await asyncio.create_subprocess_exec(
                str(self.dir / "venv" / "bin" / "python"), "-I", str(WORKER), str(self.dir), str(jobs),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024, start_new_session=True)
        except OSError as exc:
            log.warning("Caras: no pude abrir el indexador: %s", exc)
            return False
        log.info("Caras: empiezo (%d para revisar, %d para sacar)", len(self.add), len(self.remove))
        self.progress = (0, len(self.add))
        self._task = asyncio.create_task(self._listen(self.proc))
        self._changed()
        return True

    def kill(self) -> None:
        for proc in (self.proc, None if self.manual else self.group_proc):
            if proc is None or proc.returncode is not None:
                continue
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            self.killed = True

    async def regroup(self, what: tuple[str, ...] = ("grupos", "personas"), manual: bool = False) -> bool:
        """Rearma los grupos de las caras sin nombre y «por persona» (o «revisar»; ver facegroups.py), aparte y con
        la prioridad más baja; se corta con kill(), salvo si es manual (pedido desde el celular). True si terminó."""
        if self.grouping() or not self.worker_ready():
            return False
        self.manual = manual
        try:
            self.group_proc = await asyncio.create_subprocess_exec(
                str(self.dir / "venv" / "bin" / "python"), "-I", str(GROUPS), str(self.dir), *what,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                start_new_session=True)
        except OSError as exc:
            log.warning("Caras: no pude rearmar los grupos: %s", exc)
            return False
        self._changed()
        proc = self.group_proc
        assert proc.stderr is not None
        await self._drain(proc.stderr, info=True)
        await proc.wait()
        self.killed = False
        self._changed()
        self.manual = False
        if proc.returncode == 0:
            if "grupos" in what:
                self.grouped_at = time.time()
                self.regroup_due = False
            return True
        log.info("Caras: se cortó el armado de los grupos (código %s)", proc.returncode)
        return False

    async def stop(self) -> None:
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
        done = False
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line.decode())
            except ValueError:
                continue
            if "saved" in msg:
                finished = set(msg.get("ok") or []) | set(msg.get("failed") or [])
                self.add = [f for f in self.add if f not in finished]
                self.faces_added += int(msg.get("faces") or 0)
                if msg.get("saved", 0) >= 0:
                    self.progress = (msg.get("saved", 0), msg.get("total", 0))
                self.remove = []
                self._changed()
            elif msg.get("done"):
                done = True
                log.info("Caras: al día (%d caras nuevas)", self.faces_added)
        await proc.wait()
        err.cancel()
        if self.killed or not done:
            self.killed = False
            log.info("Caras: cortado (faltan %d; sigue la próxima vez)", len(self.add))
        self._changed()
        if done and (self.faces_added or not self.grouped_at):
            self.faces_added = 0
            self.regroup_due = True  # con caras nuevas: los grupos y «por persona», cuando nadie esté etiquetando

    async def _drain(self, stream: asyncio.StreamReader, info: bool = False) -> None:
        while True:
            line = await stream.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                (log.info if info else log.debug)("caras: %s", text[:300])
