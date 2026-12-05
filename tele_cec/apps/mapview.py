"""El mapa de las fotos: dónde hay fotos (círculos con cuántas), una zona elegida en el medio y los lugares con más.

Lo usan la TV (el panel: flechas, Canal ± y números; ver controller/menu.py) y el celular (web/menu.py). Lo que
se ve en el mapa son las fotos de la carpeta con el filtro que se estaba mirando (fechas, texto, solo fotos…), sin
el lugar; con OK se miran las de la zona del medio.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from . import photomap, photoplaces, placenames

SIZE = photomap.SIZE          # (1280, 800)
CIRCLE = 0.32                 # el radio de la zona elegida, en partes del lado más corto del mapa
START_ZOOM = 12               # al ir a un lugar de la lista
PHOTO_ZOOM = 14               # al abrirlo desde una foto con GPS
FIT_MARGIN = 0.9             # al empezar, todas las fotos entran en este tanto de la imagen
_cells_cache: dict[tuple, list[tuple[str, float, float, int]]] = {}


@dataclass
class MapState:
    root: Path
    base: object = None                      # el filtro de lo que se miraba (photos.Filter, sin lugar) o None
    points: list[tuple[float, float]] = field(default_factory=list)
    lat: float = 0.0
    lon: float = 0.0
    zoom: int = START_ZOOM
    cells: list[tuple[str, float, float, int]] = field(default_factory=list)   # ver photoplaces.named_cells
    reading: str = ""                        # «todavía se está leyendo dónde se sacó cada foto: 40 %»
    n: int = 0                               # para alternar el nombre de la imagen (el panel la vuelve a leer)

    @property
    def places(self) -> list[tuple[str, float, float, int]]:
        """Los 9 lugares con más fotos de lo que se ve en el mapa (cambia al moverlo o acercarlo)."""
        return visible_places(self)


async def load(act, root: Path, base=None) -> MapState:
    """Junta los puntos (las fotos con GPS de lo que se ve) y los lugares con más fotos. Puede tardar un poco."""
    from .photos import Filter  # noqa: PLC0415
    files: list[str]
    if base is not None and not base.empty:
        files = await act.filter_files(root, base) or []
    else:
        files = await asyncio.to_thread(act.mode_files, root, "mixed")
        if base is not None:
            files = act.only_kind(files, base.kind)
    pl = photoplaces.places()
    known = await asyncio.to_thread(pl.known, files)
    done, total = await asyncio.to_thread(pl.coverage, files)
    st = MapState(root=root, base=base if isinstance(base, Filter) else None, points=list(known.values()))
    if done < total:
        st.reading = f"Todavía se está leyendo dónde se sacó cada foto: {100 * done // max(1, total)} %"
    names = placenames.names()
    names.ensure()
    key = (str(root), base.mode() if base is not None else "", len(st.points), names.available())
    if key not in _cells_cache:
        def name_of(lat: float, lon: float) -> str | None:
            found = names.nearest(lat, lon) if names.available() else None
            return found[0] if found else None
        _cells_cache.clear()
        _cells_cache[key] = await asyncio.to_thread(photoplaces.named_cells, st.points, name_of)
    st.cells = _cells_cache[key]
    fit(st)
    return st


def fit(st: MapState) -> None:
    """Centra el mapa y elige el zoom más cercano en el que entran todas las fotos (como mucho START_ZOOM)."""
    if not st.points:
        return
    lats = [p[0] for p in st.points]
    lons = [p[1] for p in st.points]
    north, south, west, east = max(lats), min(lats), min(lons), max(lons)
    for z in range(START_ZOOM, photomap.MIN_ZOOM - 1, -1):
        x0, y0 = photomap.to_pixels(north, west, z)
        x1, y1 = photomap.to_pixels(south, east, z)
        if x1 - x0 <= SIZE[0] * FIT_MARGIN and y1 - y0 <= SIZE[1] * FIT_MARGIN:
            break
    st.zoom = z
    st.lat, st.lon = photomap.from_pixels((x0 + x1) / 2, (y0 + y1) / 2, z)


def visible_places(st: MapState, n: int = 9) -> list[tuple[str, float, float, int]]:
    """Los `n` lugares con más fotos dentro de lo que muestra el mapa, de más a menos."""
    x, y = photomap.to_pixels(st.lat, st.lon, st.zoom)
    north, west = photomap.from_pixels(x - SIZE[0] / 2, y - SIZE[1] / 2, st.zoom)
    south, east = photomap.from_pixels(x + SIZE[0] / 2, y + SIZE[1] / 2, st.zoom)
    if east - west >= 360 or west < -180 or east > 180:  # el mapa da toda la vuelta (o cruza la línea de cambio de fecha)
        seen = [c for c in st.cells if south <= c[1] <= north]
    else:
        seen = [c for c in st.cells if south <= c[1] <= north and west <= c[2] <= east]
    return photoplaces.group_places(seen, n)


def all_places(st: MapState, n: int = 400) -> list[tuple[str, float, float, int]]:
    """Todos los lugares con fotos (de lo que se ve), de más a menos: para buscar uno por nombre."""
    return photoplaces.group_places(st.cells, n)


def place_km(lat: float) -> float:
    """El radio de un lugar elegido por nombre: el mismo círculo que el mapa al ir a un lugar de la lista."""
    return round(min(SIZE) * CIRCLE * photomap.meters_per_pixel(lat, START_ZOOM) / 1000, 2)


def radius_km(st: MapState) -> float:
    px = min(SIZE) * CIRCLE
    return px * photomap.meters_per_pixel(st.lat, st.zoom) / 1000


def inside(st: MapState) -> int:
    """Cuántas fotos hay en la zona elegida."""
    km = radius_km(st)
    dlat = km / 111.0
    return sum(1 for p in st.points if abs(p[0] - st.lat) <= dlat and photoplaces.distance_km(p, (st.lat, st.lon)) <= km)


def where(st: MapState) -> str:
    names = placenames.names()
    found = names.nearest(st.lat, st.lon) if names.available() else None
    return found[0] if found else ""


def pan(st: MapState, dx: float, dy: float) -> None:
    """Mueve el mapa: dx, dy en partes del ancho y el alto (0.25 = un cuarto)."""
    x, y = photomap.to_pixels(st.lat, st.lon, st.zoom)
    st.lat, st.lon = photomap.from_pixels(x + dx * SIZE[0], y + dy * SIZE[1], st.zoom)
    st.lat = max(-85.0, min(85.0, st.lat))
    st.lon = (st.lon + 180.0) % 360.0 - 180.0


def zoom(st: MapState, step: int) -> bool:
    new = max(photomap.MIN_ZOOM, min(photomap.MAX_ZOOM, st.zoom + step))
    changed = new != st.zoom
    st.zoom = new
    return changed


def go(st: MapState, index: int) -> bool:
    """Al lugar número `index` (desde 0) de la lista."""
    if not 0 <= index < len(st.places):
        return False
    st.lat, st.lon, st.zoom = st.places[index][1], st.places[index][2], START_ZOOM
    return True


def render(st: MapState, out_dir: Path, tiles: str = photomap.TILES) -> tuple[Path, int]:
    """Dibuja el mapa (bloquea: en un hilo): (la imagen, cuántos mosaicos no se pudieron bajar)."""
    st.n += 1
    out = out_dir / f"mapa-fotos-{st.n % 2}.png"
    maker = photomap.MapMaker(tiles=tiles)
    dots = photomap.bubbles(st.points, st.zoom)
    maker.render(st.lat, st.lon, st.zoom, out, dots=dots, circle_px=round(min(SIZE) * CIRCLE), marker=False)
    return out, maker.failed


def near_dots(st: MapState, reach: float = 1.5, most: int = 500) -> list[list[float]]:
    """Los círculos de las fotos (latitud, longitud, cuántas) a este zoom, de lo que se ve y de alrededor (hasta
    `reach` veces el ancho y el alto desde el medio): el celular los dibuja sobre los mosaicos."""
    x, y = photomap.to_pixels(st.lat, st.lon, st.zoom)
    world = photomap.TILE * 2 ** st.zoom
    out = []
    for lat, lon, count in photomap.bubbles(st.points, st.zoom):
        px, py = photomap.to_pixels(lat, lon, st.zoom)
        dx = (px - x + world / 2) % world - world / 2  # (dando la vuelta al mundo)
        if abs(dx) <= SIZE[0] * reach and abs(py - y) <= SIZE[1] * reach:
            out.append([round(lat, 6), round(lon, 6), count])
    out.sort(key=lambda d: -d[2])
    return out[:most]


def view_filter(st: MapState, kind_default: str = "mixed"):
    """El filtro para mirar las fotos de la zona elegida (con lo demás que se estaba mirando)."""
    from .photos import Filter  # noqa: PLC0415
    base = st.base if st.base is not None else Filter(kind_default)
    km = round(radius_km(st), 2)
    return base.replace(near=(round(st.lat, 5), round(st.lon, 5), km), where=where(st))


def km_text(km: float) -> str:
    return f"{km:.1f} km".replace(".", ",") if km < 10 else f"{km:.0f} km"
