"""Los avisos: el registro de tele-cec para leer desde la TV o el celular, por importancia y por tema.

Cada línea del registro (logging) pasa por AvisosHandler y queda con su hora, su nivel y su tema:

- **importante**: los errores y advertencias, y lo que se quiere saber después (el índice de fotos o las caras al
  día, las fotos movidas o convertidas, una lista de fotos actualizada, el arranque).
- **normal**: lo demás.
- **detalle**: lo que sirve solo para mirar de cerca (cada tecla, cada pantalla del menú, los tiempos de las
  búsquedas, lo que hace la presentación).

El tema es lo que va antes de «:» en el mensaje («Caras», «Fotos», «Reposo»…). Los importantes y normales se
guardan en un archivo (una línea JSON por aviso; se recorta solo); los de detalle, solo en memoria (cada tecla
gastaría la tarjeta). «Visto» (abrir los avisos en la TV o el celular) es uno solo para los dos.
"""

from __future__ import annotations

import collections
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from .procs import DATA_DIR

LEVELS = ("importante", "normal", "detalle")
FILE = "avisos.jsonl"
SEEN_FILE = "avisos-visto.json"
KEEP = 4000          # en el archivo (y en memoria, de los que se guardan)
KEEP_DETAIL = 3000   # de detalle, solo en memoria
KEEP_DAYS = 30

IMPORTANT = re.compile("|".join((
    r"^Índice de fotos: (al día|se agregaron)",
    r"^Caras: al día",
    r"^Caras: .+ → .+: ",                  # un video convertido: sus personas
    r"^Caras: \d+ grupos con",
    r"^Fotos movidas",
    r"^Fotos: ubicaciones de \d+ archivos",
)))
DETAIL = re.compile("|".join((
    r"^Tecla ", r"^Menú:", r"^menu[:\s]", r"^nav[:\s]", r"^(ok|play|close)\b", r"^Filtro:", r"^Buscar y filtrar",
    r"^Fotos: (busco|paso de|zoom|mapa de|fecha en la esquina|suena un video|terminó el video|listas de fondo)",
    r"^Fotos: .+ \((?:fotos|videos|fotos y videos)",   # cada presentación que se abre (lo dice la pantalla)
    r"^Índice de fotos: (empiezo|revisión|\d+ en el índice|alguien usa la TV)",
    r"^Caras: (empiezo|faltan revisar|orden de|«por persona»|\d+ casos|las fotos de esta persona)",
    r"^Página del celular: ", r"^Joystick", r"^CEC: ", r"^Clic en",
)))
# El tema: por cómo empieza el mensaje (el primero que coincide); si no, «General».
TOPICS = [(re.compile(rx, re.I), t) for rx, t in (
    (r"^(Fotos|Índice de fotos|Buscador de fotos|Filtro|Buscar y filtrar|Abriendo Fotos)\b", "Fotos"),
    (r"^Caras\b", "Caras"),
    (r"^(Reposo|En \d+ s la Pi|TV en standby|Apagado)", "Reposo"),
    (r"^(Menú|menu)\b", "Menú"),
    (r"^Tecla\b", "Teclas"),
    (r"^(Control desde el celular|Celular|Página del celular)\b", "Celular"),
    (r"^(CEC|Adaptador CEC)\b", "CEC"),
    (r"Firefox|Chromium|^Navegador|^nav\b", "Navegador"),
    (r"^Netflix\b", "Netflix"), (r"^Radio\b", "Radio"), (r"^Tidal\b", "Tidal"), (r"^Música\b", "Música"),
    (r"^Videos\b", "Videos"), (r"^YouTube\b", "YouTube"), (r"^Sonido\b", "Sonido"), (r"^Juegos\b", "Juegos"),
    (r"^(Android|scrcpy)\b", "Android"),
)]


def classify(rec: logging.LogRecord, msg: str) -> tuple[str, str]:
    """(nivel, tema) de una línea del registro."""
    if rec.levelno >= logging.WARNING or IMPORTANT.search(msg):
        level = "importante"
    elif rec.levelno < logging.INFO or DETAIL.search(msg):
        level = "detalle"
    else:
        level = "normal"
    topic = next((t for rx, t in TOPICS if rx.search(msg)), "General")
    return level, topic


class Avisos:
    def __init__(self, folder: Path | None = None):
        self.dir = Path(folder or DATA_DIR)
        self._lock = threading.Lock()
        self._kept: collections.deque[dict] = collections.deque(maxlen=KEEP)
        self._detail: collections.deque[dict] = collections.deque(maxlen=KEEP_DETAIL)
        self._loaded = False
        self._writes = 0

    def _file(self) -> Path:
        return self.dir / FILE

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        old = time.time() - KEEP_DAYS * 86400
        try:
            lines = self._file().read_text("utf-8").splitlines()
        except OSError:
            return
        for ln in lines[-KEEP:]:
            try:
                a = json.loads(ln)
            except ValueError:
                continue
            if isinstance(a, dict) and float(a.get("t", 0)) >= old and a.get("lvl") in LEVELS:
                self._kept.append(a)
        if len(lines) > KEEP * 1.5:
            self._rewrite()

    def _rewrite(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self._file().with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(a, ensure_ascii=False) + "\n" for a in self._kept), "utf-8")
            tmp.replace(self._file())
        except OSError:
            pass

    def add(self, level: str, topic: str, msg: str, when: float | None = None,
            extra: dict[str, Any] | None = None) -> None:
        """extra: datos del aviso además del texto (caras: [ruta vieja, ruta nueva], para arreglarlo desde el
        celular; ver apps/photomoves.py)."""
        a = {"t": round(when or time.time(), 3), "lvl": level, "tema": topic, "msg": msg, **(extra or {})}
        with self._lock:
            self._load()
            if level == "detalle":
                self._detail.append(a)
                return
            self._kept.append(a)
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                with open(self._file(), "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(a, ensure_ascii=False) + "\n")
            except OSError:
                return
            self._writes += 1
            if self._writes % 500 == 0:   # de vez en cuando, recortar el archivo a los últimos
                self._rewrite()

    def query(self, level: str = "importante", topic: str = "", limit: int = 300) -> dict[str, Any]:
        """Los avisos de ese nivel o más importantes (y de ese tema, si se da), del más nuevo al más viejo; los temas
        que hay (con cuántos) y cuántos importantes hay sin ver."""
        allowed = set(LEVELS[:LEVELS.index(level) + 1]) if level in LEVELS else {"importante"}
        with self._lock:
            self._load()
            every = list(self._kept) + (list(self._detail) if "detalle" in allowed else [])
        every.sort(key=lambda a: a["t"])
        shown = [a for a in every if a["lvl"] in allowed]
        topics = collections.Counter(a["tema"] for a in shown)
        if topic:
            shown = [a for a in shown if a["tema"] == topic]
        seen = self.seen()
        return {"items": shown[::-1][:limit], "total": len(shown),
                "temas": [{"tema": t, "n": n} for t, n in topics.most_common()],
                "nuevos": self.unseen(seen), "visto": seen}

    def unseen(self, seen: float | None = None) -> int:
        seen = self.seen() if seen is None else seen
        with self._lock:
            self._load()
            return sum(1 for a in self._kept if a["lvl"] == "importante" and a["t"] > seen)

    def faces_pair(self, new: str) -> tuple[str, str] | None:
        """(ruta vieja, ruta nueva) del último aviso de caras de esa foto o video convertido, o None."""
        with self._lock:
            self._load()
            return next((tuple(a["caras"]) for a in reversed(self._kept) if (a.get("caras") or [0, 0])[1] == new), None)

    def last_important(self) -> dict | None:
        with self._lock:
            self._load()
            return next((a for a in reversed(self._kept) if a["lvl"] == "importante"), None)

    def seen(self) -> float:
        try:
            return float(json.loads((self.dir / SEEN_FILE).read_text("utf-8")).get("t", 0))
        except (OSError, ValueError, AttributeError, TypeError):
            return 0.0

    def mark_seen(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / SEEN_FILE).write_text(json.dumps({"t": time.time()}), "utf-8")
        except OSError:
            pass


class AvisosHandler(logging.Handler):
    """Cada línea del registro, a los avisos (sin cortar nada si falla)."""

    def __init__(self, store: Avisos):
        super().__init__(logging.DEBUG)
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info and record.levelno >= logging.ERROR:
                exc = record.exc_info[1]
                msg += f" ({type(exc).__name__}: {exc})" if exc else ""
            level, topic = classify(record, msg)
            caras = getattr(record, "caras", None)
            self.store.add(level, topic, msg, record.created, {"caras": list(caras)} if caras else None)
        except Exception:  # noqa: BLE001
            pass


_store: Avisos | None = None


def avisos() -> Avisos:
    global _store  # noqa: PLW0603
    if _store is None:
        _store = Avisos()
    return _store


def install(root: logging.Logger | None = None) -> None:
    """Engancha los avisos al registro (lo llama setup_logging del servicio)."""
    root = root or logging.getLogger()
    if not any(isinstance(h, AvisosHandler) for h in root.handlers):
        root.addHandler(AvisosHandler(avisos()))


def when_text(t: float, now: float | None = None) -> str:
    """«14:32» si es de hoy, «ayer 14:32», o «lun 8 dic 14:32»."""
    lt, ln = time.localtime(t), time.localtime(now or time.time())
    hm = time.strftime("%H:%M", lt)
    if lt.tm_year == ln.tm_year and lt.tm_yday == ln.tm_yday:
        return hm
    if lt.tm_year == ln.tm_year and lt.tm_yday == ln.tm_yday - 1:
        return f"ayer {hm}"
    days = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
    months = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
    return f"{days[lt.tm_wday]} {lt.tm_mday} {months[lt.tm_mon - 1]} {hm}"

