"""El nombre de un lugar a partir de su ubicación («Bariloche»), sin preguntarle a nadie por internet.

Usa la lista pública de ciudades de GeoNames (https://www.geonames.org, licencia CC BY 4.0: las de más de 1000
habitantes, ~10 MB). Se baja de fondo la primera vez que hace falta y se guarda achicada en
~/.local/share/tele-cec/lugares/ciudades.tsv. Así las ubicaciones de las fotos nunca salen de la casa. Cada
REFRESH_DAYS se vuelve a bajar; si falla (o llega algo raro), queda la que había y se reintenta al día siguiente.
"""

from __future__ import annotations

import io
import logging
import math
import os
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

from ..system.procs import DATA_DIR

log = logging.getLogger("actividades")

URL = "https://download.geonames.org/export/dump/cities1000.zip"
FILE = DATA_DIR / "lugares" / "ciudades.tsv"   # nombre, latitud, longitud, país, habitantes
REFRESH_DAYS = 180     # cada cuánto se vuelve a bajar (los nombres de las ciudades casi no cambian)
RETRY_DAYS = 1         # si falló, cuándo se intenta otra vez
MIN_KEEP = 0.8         # una lista nueva con menos de este tanto de las ciudades de la vieja se descarta (rara)


class PlaceNames:
    def __init__(self, file: Path | None = None, url: str = URL):
        self.file = file or FILE
        self.url = url
        self._cells: dict[tuple[int, int], list[tuple[str, float, float, str, int]]] | None = None
        self._lock = threading.Lock()
        self._fetching: threading.Thread | None = None
        self.error = ""

    def available(self) -> bool:
        return self.file.is_file()

    # ------------------------------------------------------------ bajar la lista (una vez)
    def fetch(self) -> bool:
        """Baja la lista de ciudades y la guarda achicada (bloquea: llamarla en un hilo)."""
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": "tele-cec"})
            with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 (dirección fija, https)
                raw = resp.read()
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                name = next(n for n in z.namelist() if n.endswith(".txt"))
                text = z.read(name).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            self.error = f"No se pudo bajar la lista de ciudades: {exc}"
            log.warning("Lugares: %s", self.error)
            return False
        rows = []
        for line in text.splitlines():
            c = line.split("\t")
            if len(c) > 14:
                try:
                    float(c[4]), float(c[5])
                except ValueError:
                    continue
                rows.append("\t".join((c[1], c[4], c[5], c[8], c[14] or "0")))
        old = self._count_rows()
        if not rows or len(rows) < old * MIN_KEEP:
            self.error = f"La lista de ciudades nueva vino rara ({len(rows)}, antes {old}): queda la anterior"
            log.warning("Lugares: %s", self.error)
            return False
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text("\n".join(rows) + "\n", "utf-8")
            tmp.replace(self.file)
        except OSError as exc:
            self.error = f"No se pudo guardar la lista de ciudades: {exc}"
            log.warning("Lugares: %s", self.error)
            return False
        log.info("Lugares: lista de ciudades guardada (%d)", len(rows))
        with self._lock:
            self._cells = None
        return True

    def _count_rows(self) -> int:
        try:
            with self.file.open("rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def _tried_file(self) -> Path:  # su fecha: el último intento de bajarla (para no reintentar a cada rato)
        return self.file.with_name(self.file.name + ".intento")

    def _age_days(self, path: Path) -> float:
        try:
            return (time.time() - path.stat().st_mtime) / 86400
        except OSError:
            return math.inf

    def ensure(self) -> None:
        """Si todavía no está la lista, o ya es vieja, la baja de fondo (sin tocar la que hay hasta tener otra)."""
        if self._fetching is not None and self._fetching.is_alive():
            return
        tried = self._age_days(self._tried_file())
        if self.available() and (self._age_days(self.file) < REFRESH_DAYS or tried < RETRY_DAYS):
            return
        if not self.available() and tried < 1 / 24:  # sin lista: se reintenta, pero como mucho una vez por hora
            return
        try:
            self._tried_file().parent.mkdir(parents=True, exist_ok=True)
            self._tried_file().touch()
            os.utime(self._tried_file())
        except OSError:
            pass
        self._fetching = threading.Thread(target=self.fetch, name="lugares-bajar", daemon=True)
        self._fetching.start()

    # ------------------------------------------------------------ buscar
    def _load(self) -> dict[tuple[int, int], list[tuple[str, float, float, str, int]]]:
        with self._lock:
            if self._cells is None:
                cells: dict[tuple[int, int], list[tuple[str, float, float, str, int]]] = {}
                try:
                    for line in self.file.read_text("utf-8").splitlines():
                        name, lat, lon, cc, pop = line.split("\t")
                        la, lo = float(lat), float(lon)
                        cells.setdefault((math.floor(la), math.floor(lo)), []).append((name, la, lo, cc, int(pop)))
                except (OSError, ValueError):
                    cells = {}
                self._cells = cells
            return self._cells

    def nearest(self, lat: float, lon: float) -> tuple[str, str, float] | None:
        """(nombre, país, a cuántos km) del lugar que mejor nombra ese punto: la ciudad más cercana o, si hay una
        bastante más grande casi igual de cerca, esa (un barrio o un pueblito pegado a una ciudad: la ciudad)."""
        from .photoplaces import distance_km  # noqa: PLC0415
        cells = self._load()
        if not cells:
            return None
        cands = []
        for r in (1, 2, 3):
            cands = [c for dy in range(-r, r + 1) for dx in range(-r, r + 1)
                     for c in cells.get((math.floor(lat) + dy, math.floor(lon) + dx), [])]
            if cands:
                break
        if not cands:
            return None
        scored = [(distance_km((lat, lon), (c[1], c[2])), c) for c in cands]
        best_km = min(k for k, _c in scored)
        near = [(k, c) for k, c in scored if k <= best_km * 1.5 + 3]
        k, c = max(near, key=lambda kc: (kc[1][4], -kc[0]))
        return c[0], c[3], round(k, 1)


_names: PlaceNames | None = None


def names() -> PlaceNames:
    global _names  # noqa: PLW0603
    if _names is None:
        _names = PlaceNames()
    return _names
