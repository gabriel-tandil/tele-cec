"""El mapa de dónde se sacó una foto (las que tienen GPS en el EXIF), para mostrarlo en el panel de la TV.

Se arma una imagen con los mosaicos de OpenStreetMap alrededor del punto (una marca en el medio) con Pillow. Los
mosaicos se guardan en ~/.cache/tele-cec/mapas para no volver a pedirlos (pasado un mes se piden de nuevo, pero el
viejo nunca se borra: si no se puede bajar uno nuevo, o llega algo que no es una imagen, se sigue usando el viejo): así lo pide OpenStreetMap, junto
con decir de quién es el mapa (va abajo a la derecha) y pedirlos de a poco (dos a la vez). Para eso la Pi le pide a
tile.openstreetmap.org los mosaicos de la zona: es lo único que sale de la casa ([apps.fotos] map = false lo apaga;
map_tiles cambia de dónde salen).
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..system.procs import LOG_DIR

log = logging.getLogger("actividades")

TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "tele-cec/1.0 (control de la TV con HDMI-CEC; uso personal)"
TILE = 256
KEEP_S = 30 * 24 * 3600     # cuánto se usa un mosaico guardado antes de volver a pedirlo
MIN_ZOOM, MAX_ZOOM, START_ZOOM = 3, 18, 15
SIZE = (1280, 800)
_tile_pool: ThreadPoolExecutor | None = None   # el celular pide mosaicos sueltos: de a dos a internet, como pide OSM


def to_pixels(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Latitud y longitud → píxel en el mapa del mundo a ese zoom (Web Mercator, como OpenStreetMap)."""
    n = TILE * 2 ** zoom
    lat = max(-85.0511, min(85.0511, lat))
    x = (lon + 180.0) / 360.0 * n
    y = (1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n
    return x, y


class MapMaker:
    def __init__(self, cache_dir: Path | None = None, tiles: str = TILES):
        self.cache_dir = cache_dir or (LOG_DIR / "mapas")
        self.tiles = tiles
        self.failed = 0   # mosaicos que no se pudieron bajar en el último mapa

    def fresh(self, z: int, x: int, y: int) -> bytes | None:
        """El mosaico guardado, si es de este mes (si no, None: hay que pedirlo)."""
        path = self.cache_dir / str(z) / str(x) / f"{y}.png"
        try:
            if time.time() - path.stat().st_mtime < KEEP_S:
                return path.read_bytes()
        except OSError:
            pass
        return None

    def _fetch(self, z: int, x: int, y: int) -> bytes | None:
        """Un mosaico: el guardado (si es de este mes) o pedido a OpenStreetMap."""
        data = self.fresh(z, x, y)
        if data is not None:
            return data
        path = self.cache_dir / str(z) / str(x) / f"{y}.png"
        url = self.tiles.format(z=z, x=x, y=y)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310  (la dirección es la de la configuración)
                data = r.read()
        except Exception as exc:  # noqa: BLE001  (sin internet: el mapa sale con huecos, no se cae)
            log.debug("Mapa: no pude bajar %s (%s)", url, exc)
            try:
                return path.read_bytes()  # uno viejo es mejor que nada
            except OSError:
                return None
        if not data.startswith((b"\x89PNG", b"\xff\xd8")):  # no es una imagen (una página de error…)
            log.debug("Mapa: %s no devolvió una imagen", url)
            try:
                return path.read_bytes()  # el viejo, si hay
            except OSError:
                return None
        try:  # primero a un archivo aparte: si se corta a la mitad, el viejo queda entero
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError:
            pass
        return data

    def render(self, lat: float, lon: float, zoom: int, out: Path, size: tuple[int, int] = SIZE,
               dots: list[tuple[float, float, int]] | None = None, circle_px: int = 0, marker: bool = True) -> Path:
        """Arma el mapa centrado en el punto y lo guarda en `out` (PNG). Bloquea: en un hilo. Con la marca (el
        alfiler) en el medio o, para recorrer las fotos en el mapa: `dots` ((latitud, longitud, cuántas fotos):
        un círculo naranja, más grande cuantas más) y `circle_px` (la zona elegida, alrededor del medio)."""
        from PIL import Image, ImageDraw  # noqa: PLC0415
        w, h = size
        cx, cy = to_pixels(lat, lon, zoom)
        left, top = cx - w / 2, cy - h / 2
        n = 2 ** zoom
        want = [(tx, ty) for tx in range(math.floor(left / TILE), math.floor((left + w) / TILE) + 1)
                for ty in range(math.floor(top / TILE), math.floor((top + h) / TILE) + 1) if 0 <= ty < n]
        with ThreadPoolExecutor(max_workers=2) as pool:  # de a dos, como pide OpenStreetMap
            got = list(pool.map(lambda t: self._fetch(zoom, t[0] % n, t[1]), want))
        img = Image.new("RGB", (w, h), (225, 225, 220))
        self.failed = 0
        for (tx, ty), data in zip(want, got):
            if data is None:
                self.failed += 1
                continue
            try:
                tile = Image.open(io.BytesIO(data)).convert("RGB")
            except Exception:  # noqa: BLE001
                self.failed += 1
                continue
            img.paste(tile, (round(tx * TILE - left), round(ty * TILE - top)))
        d = ImageDraw.Draw(img, "RGBA")
        x, y = w / 2, h / 2
        if circle_px:  # la zona elegida: lo de adentro es lo que se va a ver
            d.ellipse([x - circle_px, y - circle_px, x + circle_px, y + circle_px], fill=(37, 99, 235, 28),
                      outline=(37, 99, 235, 230), width=4)
            d.line([x - 14, y, x + 14, y], fill=(37, 99, 235, 255), width=3)
            d.line([x, y - 14, x, y + 14], fill=(37, 99, 235, 255), width=3)
        font = _font(22)
        for dlat, dlon, count in sorted(dots or [], key=lambda d_: -d_[2]):  # las chicas encima de las grandes
            px, py = to_pixels(dlat, dlon, zoom)
            px, py = px - left, py - top
            if not (-30 <= px <= w + 30 and -30 <= py <= h + 30):
                continue
            r = min(36.0, 9 + 3.0 * math.log2(max(1, count)))
            d.ellipse([px - r, py - r, px + r, py + r], fill=(234, 88, 12, 215), outline=(255, 255, 255, 255),
                      width=3)
            if count > 1:
                label = f"{count:,}".replace(",", ".") if count < 10000 else f"{count // 1000}k"
                d.text((px, py), label, fill=(255, 255, 255, 255), font=font, anchor="mm")
        if not marker:
            self._credit(d, w, h)
            out.parent.mkdir(parents=True, exist_ok=True)
            img.convert("RGB").save(out, "PNG")
            return out
        r = 22  # la marca: un alfiler rojo con borde blanco, la punta en el lugar
        d.polygon([(x, y), (x - r * 0.75, y - r * 1.6), (x + r * 0.75, y - r * 1.6)], fill=(220, 38, 38),
                  outline=(255, 255, 255))
        d.ellipse([x - r, y - r * 2.6, x + r, y - r * 0.6], fill=(220, 38, 38), outline=(255, 255, 255), width=4)
        d.ellipse([x - r * 0.38, y - r * 1.98, x + r * 0.38, y - r * 1.22], fill=(255, 255, 255))
        self._credit(d, w, h)
        out.parent.mkdir(parents=True, exist_ok=True)
        img.convert("RGB").save(out, "PNG")
        log.info("Mapa: %.5f, %.5f a zoom %d (%d mosaicos%s)", lat, lon, zoom, len(want),
                 f", {self.failed} sin bajar" if self.failed else "")
        return out


    @staticmethod
    def _credit(d, w: int, h: int) -> None:
        """De quién es el mapa (lo pide OpenStreetMap), abajo a la derecha."""
        credit = "© OpenStreetMap"
        tw = d.textlength(credit)
        d.rectangle([w - tw - 16, h - 24, w, h], fill=(255, 255, 255))
        d.text((w - tw - 8, h - 20), credit, fill=(40, 40, 40))


def valid_tile(z: int, x: int, y: int) -> bool:
    return MIN_ZOOM <= z <= MAX_ZOOM and 0 <= x < 2 ** z and 0 <= y < 2 ** z


async def tile(z: int, x: int, y: int, tiles: str = TILES) -> bytes | None:
    """Un mosaico suelto (para el mapa del celular, que los acomoda él): el guardado o, si no está o es viejo,
    pedido a internet en un grupo aparte de dos hilos (así no se piden más de dos a la vez ni se traban los
    demás trabajos que van a hilos)."""
    global _tile_pool
    if not valid_tile(z, x, y):
        return None
    maker = MapMaker(tiles=tiles)
    data = await asyncio.to_thread(maker.fresh, z, x, y)
    if data is not None:
        return data
    if _tile_pool is None:
        _tile_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mosaicos")
    return await asyncio.get_running_loop().run_in_executor(_tile_pool, maker._fetch, z, x, y)


def _font(px: int):
    """Una letra legible para los números de los círculos (la de DejaVu si está; si no, la de Pillow)."""
    from PIL import ImageFont  # noqa: PLC0415
    for name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    try:
        return ImageFont.load_default(px)
    except TypeError:
        return ImageFont.load_default()


def meters_per_pixel(lat: float, zoom: int) -> float:
    """Cuántos metros del terreno ocupa un píxel del mapa en esa latitud y ese zoom."""
    return 156543.03392 * math.cos(math.radians(lat)) / 2 ** zoom


def from_pixels(x: float, y: float, zoom: int) -> tuple[float, float]:
    """Al revés que to_pixels: un píxel del mapa del mundo a ese zoom → (latitud, longitud)."""
    n = TILE * 2 ** zoom
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lat, lon


def bubbles(points: list[tuple[float, float]], zoom: int, cell_px: int = 80) -> list[tuple[float, float, int]]:
    """Junta los puntos que en el mapa quedarían encimados (en celdas de cell_px a ese zoom): (latitud y longitud
    del medio de los que juntó, cuántos)."""
    cells: dict[tuple[int, int], list[float]] = {}
    for lat, lon in points:
        x, y = to_pixels(lat, lon, zoom)
        c = cells.setdefault((int(x // cell_px), int(y // cell_px)), [0.0, 0.0, 0])
        c[0] += lat
        c[1] += lon
        c[2] += 1
    return [(c[0] / c[2], c[1] / c[2], int(c[2])) for c in cells.values()]


def available() -> bool:
    try:
        import PIL  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True
