"""Los viajes, armados solos con las fechas y las ubicaciones de las fotos.

Casa es la zona con más fotos con GPS. Un día de viaje es uno con al menos MIN_PHOTOS fotos sacadas a más de
[apps.fotos] trip_km (40 si no se dice) de casa; un viaje, días de viaje seguidos (se perdona un día sin fotos en el
medio). Se llama como el lugar con más fotos de esos días («Bariloche», o «Bariloche y El Bolsón» si el segundo
también tiene bastantes) y se miran todas las fotos de esos días (también las que no tienen GPS: las de una cámara
común, por ejemplo).
"""

from __future__ import annotations

import datetime as dt
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from .photoplaces import distance_km

MIN_PHOTOS = 3          # fotos lejos de casa para que un día cuente como de viaje
GAP_DAYS = 1            # días sin fotos que se perdonan en el medio de un viaje
HOME_CELL = 0.1         # grados: las celdas (~10 km) para encontrar casa
NAME_CELL = 0.05        # grados: las celdas (~5 km) que se nombran (una vez cada una)
SECOND_SHARE = 0.25     # el segundo lugar va en el nombre si tiene al menos esta parte de las fotos


@dataclass(frozen=True)
class Trip:
    name: str               # «Bariloche» · «Bariloche y El Bolsón»
    first: str              # «AAAAMMDD»
    last: str
    days: int               # cuántos días de viaje (con fotos lejos)
    photos: int             # fotos lejos de casa (las que lo armaron)
    place: str = ""         # el lugar con más fotos («Bariloche»): el que se oculta de la lista

    def when(self) -> str:
        from .photos import date_range_text  # noqa: PLC0415
        a = (int(self.first[:4]), int(self.first[4:6]))
        b = (int(self.last[:4]), int(self.last[4:6]))
        return date_range_text(a, b)

    def title(self) -> str:
        return f"{self.name}, {self.when()}"


def home(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """El medio de la zona con más fotos."""
    cells: dict[tuple[int, int], list[float]] = {}
    for lat, lon in points:
        c = cells.setdefault((math.floor(lat / HOME_CELL), math.floor(lon / HOME_CELL)), [0.0, 0.0, 0])
        c[0] += lat
        c[1] += lon
        c[2] += 1
    if not cells:
        return None
    c = max(cells.values(), key=lambda c: c[2])
    return c[0] / c[2], c[1] / c[2]


def find(dated_gps: list[tuple[str, tuple[float, float]]], name_of: Callable[[float, float], str | None],
         far_km: float = 40.0) -> list[Trip]:
    """Los viajes, del más nuevo al más viejo. dated_gps: (día «AAAAMMDD», (latitud, longitud)) de cada foto que
    tiene las dos cosas."""
    here = home([g for _d, g in dated_gps])
    if here is None:
        return []
    far: dict[str, list[tuple[float, float]]] = {}
    for day, g in dated_gps:
        if distance_km(g, here) > far_km:
            far.setdefault(day, []).append(g)
    days = sorted(d for d, gs in far.items() if len(gs) >= MIN_PHOTOS)
    groups: list[list[str]] = []
    prev: dt.date | None = None
    for d in days:
        cur = dt.date(int(d[:4]), int(d[4:6]), int(d[6:]))
        if prev is not None and (cur - prev).days <= GAP_DAYS + 1:
            groups[-1].append(d)
        else:
            groups.append([d])
        prev = cur
    names: dict[tuple[int, int], str] = {}
    out = []
    for g in groups:
        pts = [p for d in g for p in far[d]]
        votes: Counter[str] = Counter()
        for lat, lon in pts:
            cell = (round(lat / NAME_CELL), round(lon / NAME_CELL))
            if cell not in names:
                names[cell] = name_of(cell[0] * NAME_CELL, cell[1] * NAME_CELL) or ""
            votes[names[cell]] += 1
        ranked = [(n, k) for n, k in votes.most_common() if n]
        if not ranked:
            name = "Un viaje"
        elif len(ranked) > 1 and ranked[1][1] >= SECOND_SHARE * len(pts):
            name = f"{ranked[0][0]} y {ranked[1][0]}"
        else:
            name = ranked[0][0]
        out.append(Trip(name, g[0], g[-1], len(g), len(pts), ranked[0][0] if ranked else ""))
    return sorted(out, key=lambda t: t.first, reverse=True)
