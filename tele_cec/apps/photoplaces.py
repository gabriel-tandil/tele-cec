"""Dónde se sacó cada foto (GPS), guardado, para filtrar por lugar («más fotos de este lugar», los lugares y viajes).

Leer el GPS de miles de fotos en una carpeta de red lleva su tiempo (se lee el principio de cada JPEG y las cajas de
arriba de cada video): se hace una sola vez y de a poco, en segundo plano, y se guarda en
~/.cache/tele-cec/fotos-lugares.json ({ruta: [latitud, longitud]} o 0 si no tiene). Mientras se miran las fotos no
se lee (no compite con la presentación por la red), igual que las fechas (photodates).
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..system.procs import LOG_DIR
from .photodates import gps_of

log = logging.getLogger("actividades")

CACHE_VERSION = 1
SAVE_EVERY = 500
READ_PAUSE_S = 0.05
HOLD_CHECK_S = 5.0
GPS = tuple[float, float]


def distance_km(a: GPS, b: GPS) -> float:
    """La distancia en km entre dos puntos (latitud, longitud), sobre la Tierra."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


class PhotoPlaces:
    def __init__(self, cache_file: Path | None = None):
        self.cache_file = cache_file or (LOG_DIR / "fotos-lugares.json")
        self._lock = threading.Lock()
        self._data: dict[str, list[float] | int] | None = None
        self._thread: threading.Thread | None = None
        self.progress: tuple[int, int] = (0, 0)   # (leídas, por leer) mientras trabaja
        self.hold: Callable[[], bool] | None = None   # mientras devuelva True, no se lee
        self.pause_s = READ_PAUSE_S
        self._unsaved = 0

    # ------------------------------------------------------------ el archivo
    def _load(self) -> dict[str, list[float] | int]:
        if self._data is None:
            try:
                raw = json.loads(self.cache_file.read_text("utf-8"))
                data = raw.get("files") if isinstance(raw, dict) and raw.get("version") == CACHE_VERSION else None
            except (OSError, ValueError):
                data = None
            self._data = data if isinstance(data, dict) else {}
        return self._data

    def _save(self) -> None:
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_name(f"{self.cache_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"version": CACHE_VERSION, "files": self._data}, ensure_ascii=False,
                                      separators=(",", ":")), "utf-8")
            tmp.replace(self.cache_file)
        except OSError as exc:
            log.warning("Fotos: no pude guardar las ubicaciones (%s)", exc)

    # ------------------------------------------------------------ leer de fondo
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def missing(self, files: list[str]) -> list[str]:
        with self._lock:
            data = self._load()
            return [f for f in files if f not in data]

    def update(self, files: list[str]) -> int:
        """Lee las ubicaciones que faltan (bloquea: llamarla en un hilo). Devuelve cuántas leyó. Primero las de
        las carpetas más nuevas (las de los celulares, que son las que suelen tener GPS)."""
        todo = sorted(self.missing(files), reverse=True)
        if not todo:
            return 0
        t0, checked, found = time.monotonic(), 0.0, 0
        self.progress = (0, len(todo))
        for i, f in enumerate(todo, 1):
            if self.hold is not None and time.monotonic() - checked >= HOLD_CHECK_S:
                while self.hold():
                    time.sleep(HOLD_CHECK_S)
                checked = time.monotonic()
            with self._lock:
                if f in self._load():
                    self.progress = (i, len(todo))
                    continue
            got = gps_of(f)
            found += got is not None
            with self._lock:
                self._load()[f] = list(got) if got else 0
                if i % SAVE_EVERY == 0:
                    self._save()
                    self._unsaved = 0
            self.progress = (i, len(todo))
            if self.pause_s:
                time.sleep(self.pause_s)
        with self._lock:
            self._save()
            self._unsaved = 0
        log.info("Fotos: ubicaciones de %d archivos (%d con GPS, %.0f min)", len(todo), found,
                 (time.monotonic() - t0) / 60)
        return len(todo)

    def start(self, files: list[str]) -> bool:
        """Completa las que faltan en segundo plano (una sola vez a la vez). True si quedó trabajando."""
        if self.busy():
            return True
        if not self.missing(files):
            return False
        self._thread = threading.Thread(target=self.update, args=(files,), name="fotos-lugares", daemon=True)
        self._thread.start()
        return True

    # ------------------------------------------------------------ preguntar
    def gps(self, path: str) -> GPS | None:
        """La ubicación de un archivo: la guardada o, si todavía no se leyó, la lee (y la guarda)."""
        with self._lock:
            got = self._load().get(path)
        if got is not None:
            return (got[0], got[1]) if got else None
        found = gps_of(path)
        with self._lock:
            self._load()[path] = list(found) if found else 0
            self._unsaved += 1
        return found

    def flush(self) -> None:
        with self._lock:
            if self._unsaved and self._data is not None:
                self._save()
                self._unsaved = 0

    def prune(self, keep: Callable[[str], bool]) -> int:
        """Saca las guardadas que no pasan `keep` (las de afuera de la colección). Cuántas sacó."""
        if self.busy():
            return 0
        with self._lock:
            data = self._load()
            drop = [f for f in data if not keep(f)]
            for f in drop:
                del data[f]
            if drop:
                self._save()
                self._unsaved = 0
        return len(drop)

    def carry(self, moved: dict[str, str], copied: dict[str, str]) -> int:
        """Fotos y videos movidos (moved: la ruta vieja pasa a la nueva) o convertidos (copied: la nueva, si todavía
        no tiene, se queda con lo de la vieja): no se vuelven a leer sus ubicaciones (ver photomoves). Cuántas cambiaron."""
        n = 0
        with self._lock:
            data = self._load()
            for o, nw in moved.items():
                if o in data and nw not in data:
                    data[nw] = data.pop(o)
                    n += 1
            for o, nw in copied.items():
                if o in data and nw not in data:
                    data[nw] = data[o]
                    n += 1
            if n:
                self._save()
        return n

    def known(self, files: list[str]) -> dict[str, GPS]:
        """{ruta: (latitud, longitud)} de las que ya se sabe que tienen GPS (sin leer ningún archivo)."""
        with self._lock:
            data = self._load()
            return {f: (g[0], g[1]) for f in files if (g := data.get(f))}

    def coverage(self, files: list[str]) -> tuple[int, int]:
        """(cuántas ya se leyeron, cuántas son)."""
        with self._lock:
            data = self._load()
            return sum(1 for f in files if f in data), len(files)

    def near(self, files: list[str], where: GPS, km: float) -> list[str]:
        """Las que se sacaron a menos de `km` de `where` (de las que ya se sabe la ubicación), en el mismo orden."""
        lat, lon = where
        dlat = km / 111.0                                   # un grado de latitud: ~111 km
        dlon = km / max(1e-6, 111.0 * math.cos(math.radians(lat)))
        out = []
        for f, g in self.known(files).items():
            if abs(g[0] - lat) <= dlat and abs(g[1] - lon) <= dlon and distance_km(g, where) <= km:
                out.append(f)
        keep = set(out)
        return [f for f in files if f in keep]


def top_places(points: list[GPS], name_of: Callable[[float, float], str | None], n: int = 9,
               cell_deg: float = 0.05) -> list[tuple[str, float, float, int]]:
    """Los lugares con más fotos: [(nombre, latitud, longitud, cuántas)], de más a menos. Junta los puntos en celdas
    de ~5 km, nombra cada celda (name_of: la ciudad más cercana) y suma las del mismo nombre."""
    return group_places(named_cells(points, name_of, cell_deg), n)


def named_cells(points: list[GPS], name_of: Callable[[float, float], str | None],
                cell_deg: float = 0.05) -> list[tuple[str, float, float, int]]:
    """Los puntos juntados en celdas de ~5 km: [(nombre de la ciudad más cercana, latitud, longitud, cuántas)], con
    el centro en el promedio de sus puntos. Son pocas (con ~19.000 fotos con GPS, ~150): agruparlas es instantáneo."""
    cells: dict[tuple[int, int], list[float]] = {}
    for lat, lon in points:
        c = cells.setdefault((round(lat / cell_deg), round(lon / cell_deg)), [0.0, 0.0, 0])
        c[0] += lat
        c[1] += lon
        c[2] += 1
    out = []
    for sl, so, k in cells.values():
        lat, lon = sl / k, so / k
        out.append((name_of(lat, lon) or f"{lat:.2f}, {lon:.2f}", lat, lon, int(k)))
    return out


def group_places(cells: list[tuple[str, float, float, int]], n: int = 9) -> list[tuple[str, float, float, int]]:
    """Suma las celdas del mismo nombre: los `n` lugares con más fotos, de más a menos. El centro de cada uno es el
    de su celda con más fotos (no el promedio, que puede caer en el campo)."""
    by_name: dict[str, list[float]] = {}
    for name, lat, lon, k in cells:
        b = by_name.setdefault(name, [0, 0.0, 0.0, 0])
        b[0] += k
        if k > b[3]:
            b[1], b[2], b[3] = lat, lon, k
    out = [(name, b[1], b[2], int(b[0])) for name, b in by_name.items()]
    return sorted(out, key=lambda t: -t[3])[:n]


_places: PhotoPlaces | None = None


def places() -> PhotoPlaces:
    global _places  # noqa: PLW0603
    if _places is None:
        _places = PhotoPlaces()
    return _places
