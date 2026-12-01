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
_places_cache: dict[tuple, list[tuple[str, float, float, int]]] = {}


@dataclass
class MapState:
    root: Path
    base: object = None                      # el filtro de lo que se miraba (photos.Filter, sin lugar) o None
    points: list[tuple[float, float]] = field(default_factory=list)
    lat: float = 0.0
    lon: float = 0.0
    zoom: int = START_ZOOM
    places: list[tuple[str, float, float, int]] = field(default_factory=list)
    reading: str = ""                        # «todavía se está leyendo dónde se sacó cada foto: 40 %»
    n: int = 0                               # para alternar el nombre de la imagen (el panel la vuelve a leer)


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
    if key not in _places_cache:
        def name_of(lat: float, lon: float) -> str | None:
            found = names.nearest(lat, lon) if names.available() else None
            return found[0] if found else None
        _places_cache.clear()
        _places_cache[key] = await asyncio.to_thread(photoplaces.top_places, st.points, name_of)
    st.places = _places_cache[key]
    if st.places:
        st.lat, st.lon = st.places[0][1], st.places[0][2]
    return st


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


def view_filter(st: MapState, kind_default: str = "mixed"):
    """El filtro para mirar las fotos de la zona elegida (con lo demás que se estaba mirando)."""
    from .photos import Filter  # noqa: PLC0415
    base = st.base if st.base is not None else Filter(kind_default)
    km = round(radius_km(st), 2)
    return base.replace(near=(round(st.lat, 5), round(st.lon, 5), km), where=where(st))


def km_text(km: float) -> str:
    return f"{km:.1f} km".replace(".", ",") if km < 10 else f"{km:.0f} km"
