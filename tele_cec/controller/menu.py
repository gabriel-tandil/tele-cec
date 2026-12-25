"""El menú de actividades en el panel: elegir actividad, el selector de carpetas (Videos, Fotos), la salida de
sonido y la ayuda."""

from __future__ import annotations

import calendar
import asyncio
import datetime
import logging
import shutil
import time
from pathlib import Path

from .. import apps as activities_mod
from ..apps import faces as faces_mod
from ..apps import fileinfo, photodates, photomap, resume
from ..apps import mapview, photoplaces, placenames
from ..apps import photosearch as photosearch_mod
from ..apps.navegador.t9 import T9
from ..apps.library import fold
from ..system import audio
from ..system.procs import LOG_DIR
from ..ui import help as help_mod
from .activities import KEEP_PLAYING

log = logging.getLogger("tele")

# Ayuda al pie del menú.
MENU_HINT = "▲ ▼ elegir · OK abrir · ▶ más opciones (Videos, Fotos, Radio, Juegos, Android) · Atrás cerrar · • ayuda"
MAIN_HINT = "\nAmarillo avisos · Rojo configuración"   # segundo renglón del pie, solo en el menú principal
GRID_HINT = "▲ ▼ ◀ ▶ moverse · OK abrir · Atrás cerrar · • (punto) ayuda, en cualquier app"
FOLDER_HINT = "▲ ▼ elegir · OK abrir · ◀ volver"
RESUME_HINT = FOLDER_HINT + " · Azul sacar de «Seguir viendo»"  # si hay alguno a la mitad en la lista
FAV_HINT = " · 1 ★ favorito"   # Videos: si hay videos en la lista, el 1 guarda (o saca) el resaltado
SOUND_HINT = "▲ ▼ elegir · Volumen y temporizador: ◀ ▶ cambiar · OK usar esa salida · Atrás volver"
RADIO_HINT = "▲ ▼ o 1–9 elegir · OK escuchar · Atrás volver"
SITES_HINT = "▲ ▼ elegir · OK abrir · 1 sacar de la lista · Atrás volver"
SITES_DELETE_S = 5.0   # azul sobre un sitio: hay que apretarlo otra vez antes de esto para borrarlo
VOLUME_STEP = 5        # % por cada ◀ ▶ en la fila «Volumen»
SOUND_FIRST = 2        # en Sonido, las salidas empiezan después de las filas «Volumen» y «Temporizador»
BT_SCAN_SECONDS = 25   # cuánto se buscan parlantes y auriculares Bluetooth al abrir «Sonido»
BT_POLL_SECONDS = 2.0  # cada cuánto se mira qué encontró la búsqueda
HELP_HINT = "◀ ▶ otra app · ▲ ▼ más filas · Amarillo avisos · Rojo configuración · Atrás volver"
MAP_HINT = "▲ u OK acercar · ▼ alejar · Atrás volver a las fotos"
MAP_SIZE = 30          # el mapa en el panel, en tamaños de letra (30 = 900 px en 1080p)
FORGET_S = 5.0         # Buscar: el segundo azul, dentro de tanto, borra la búsqueda anterior resaltada
LIST_PAGE = 8          # Canal ± en una lista del menú: de a tantas filas
PMAP_HINT = "Flechas mover · Canal + / − acercar y alejar · 1–9 ir a un lugar · OK ver las de la zona · Atrás volver"
GROUP_HINT = "▲ ▼ elegir · OK abrir · ▶ más opciones · Atrás volver"
MAINT_MODES = ("avisos", "settings")   # Avisos y Configuración: se abren encima de cualquier pantalla del menú
KEEP = "\0mismo"   # menu_open(group=KEEP): quedarse en la lista en que estaba
BACKGROUND_BADGE = {"Playing": "sonando", "Paused": "en pausa"}  # si no, «abierto» (sin nada cargado)
# Filtro tipo T9 en las carpetas: los números 2–9 son sus letras, como en un teclado de teléfono.
T9_KEYS = {"2": "abc", "3": "def", "4": "ghi", "5": "jkl", "6": "mno", "7": "pqrs", "8": "tuv", "9": "wxyz"}
T9_OF = {ch: d for d, letters in T9_KEYS.items() for ch in letters}
T9_HINT = " · 2–9 filtrar"


SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".vtt"}


def _size_text(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB".replace(".", ",")
    return f"{max(1, round(n / (1 << 20)))} MB"


def _plural(n: int, unit: tuple[str, str]) -> str:
    """«1 tema», «12 temas», «49.403 fotos»."""
    return f"{n:,}".replace(",", ".") + f" {unit[0] if n == 1 else unit[1]}"


def _contents_text(files_here: int, subfolders: int, unit: tuple[str, str]) -> str:
    """Lo que tiene la carpeta: «12 temas», «12 temas y 3 subcarpetas», «en 3 subcarpetas»."""
    subs = _plural(subfolders, ("subcarpeta", "subcarpetas"))
    if files_here and subfolders:
        return f"{_plural(files_here, unit)} y {subs}"
    if files_here:
        return _plural(files_here, unit)
    return f"en {subs}" if subfolders else ""


def _song_items(folder: Path, files: list[Path]) -> list[dict]:
    """Los temas con lo que dicen sus etiquetas: el título y, abajo, artista (y disco, si no es esta carpeta) y
    duración."""
    tags = fileinfo.song_tags([str(f) for f in files])
    here = fold(folder.name)
    out = []
    for f in files:
        t = tags.get(str(f)) or {}
        info = [t.get("artist") or t.get("album_artist") or ""]
        if t.get("album") and fold(t["album"]) != here:
            info.append(t["album"])
        if t.get("dur"):
            info.append(fileinfo.duration_text(t["dur"]))
        out.append({"kind": "file", "path": str(f), "name": t.get("title") or f.stem, "icon": "audio-x-generic",
                    "sub": " · ".join(x for x in info if x), "enabled": True, "current": False})
    return out


def _video_name(act: activities_mod.MediaActivity, path: Path, meta: dict) -> str:
    """El nombre de un video en las listas: el que diga la actividad (Videos: el del archivo, salvo tag_titles)."""
    name = getattr(act, "display_name", None)
    return name(path, meta) if callable(name) else (meta.get("title") or path.stem)


def _file_items(folder: Path, act: activities_mod.MediaActivity, files: list[Path] | None = None) -> list[dict]:
    """Los archivos de la carpeta para elegir uno: los temas (Música) o los videos (con su título, duración,
    calidad, tamaño y si tienen subtítulos)."""
    if files is None:
        files = activities_mod.list_media(folder, act.exts)
    if not files:
        return []
    if getattr(act, "audio_only", False):
        return _song_items(folder, files)
    infos = fileinfo.video_info().get([str(f) for f in files])
    try:
        subs = [p.stem.lower() for p in folder.iterdir() if p.suffix.lower() in SUB_EXT]
    except OSError:
        subs = []
    left = resume.positions()  # Seguir viendo: los que quedaron a la mitad
    favs = set(act.favorites()) if isinstance(act, activities_mod.VideosActivity) else set()
    out = []
    for f in files:
        meta = infos.get(str(f)) or {}
        info = fileinfo.video_text(meta)
        pos = left.get(str(f))
        if pos and resume.finished(pos, meta.get("dur")):
            pos = None
        if pos:
            info.insert(0, f"quedó en {fileinfo.duration_text(pos)}")
        try:
            info.append(_size_text(f.stat().st_size))
        except OSError:
            pass
        stem = f.stem.lower()
        if meta.get("subs") or any(s.startswith(stem) for s in subs):  # adentro, o «peli.srt», «peli.es.srt»…
            info.append("con subtítulos")
        fav = str(f) in favs
        out.append({"kind": "file", "path": str(f), "name": ("★ " if fav else "") + _video_name(act, f, meta),
                    "icon": "video-x-generic", "sub": " · ".join(info), "enabled": True, "current": False,
                    "fav": fav, **({"resume": pos} if pos else {})})
    return out


def _video_favorites_item(act: activities_mod.VideosActivity) -> dict:
    """«★ Favoritos» en la lista de carpetas de Videos: los guardados con 1 (de todas las carpetas)."""
    n = len(act.favorite_files())
    return {"kind": "dir", "path": str(activities_mod.videos.FAVORITES_DIR), "name": "★ Favoritos", "icon": "folder",
            "sub": _plural(n, act.unit) + (" guardado" if n == 1 else " guardados") + " con 1" if n
            else "Todavía no hay: 1 guarda el video resaltado",
            "enabled": True, "current": False}


def _video_favorite_items(act: activities_mod.VideosActivity) -> list[dict]:
    """Adentro de «★ Favoritos»: los videos guardados, en el orden en que se guardaron."""
    out: list[dict] = []
    for p in act.favorite_files():
        out += _file_items(Path(p).parent, act, [Path(p)])
    if not out:
        out.append({"kind": "empty", "path": str(activities_mod.videos.FAVORITES_DIR), "name": "Todavía no hay favoritos",
                    "icon": "folder", "sub": "1 sobre un video (en la lista o mirándolo) lo guarda acá",
                    "enabled": False, "current": False})
    return out


def t9_digits(name: str) -> str:
    """El nombre como se tipea en un teclado de teléfono («Andrés 2» → «2637372»): las letras (sin tildes) por su
    número, los números quedan, y los espacios y signos no cuentan."""
    name = name.removeprefix("Seguir viendo: ")
    return "".join(T9_OF.get(ch, ch if ch.isdigit() else "") for ch in fold(name))


def t9_filter(items: list[dict], seq: str) -> list[dict]:
    """Las filas cuyo nombre tiene esa secuencia de números T9 en alguna parte."""
    if not seq:
        return items
    return [it for it in items if it.get("kind") != "empty" and seq in t9_digits(it.get("name", ""))]


def _years_text(years: list[int]) -> str:
    """«de 2014», «de 2014, 2017 y 2021», «de 9 años, entre 2009 y 2023»."""
    if not years:
        return ""
    if len(years) > 4:
        return f"de {len(years)} años, entre {years[0]} y {years[-1]}"
    return "de " + (", ".join(map(str, years[:-1])) + " y " if len(years) > 1 else "") + str(years[-1])


def _today_item(act: activities_mod.PhotosActivity, path: Path) -> dict | None:
    """«Un día como hoy»: las fotos de esta fecha en otros años (si no hay, las de esta semana)."""
    if act.command or not act.cfg.get("on_this_day", True):
        return None
    try:
        listed = [ln for ln in act.list_file(path).read_text(encoding="utf-8").splitlines() if ln]
    except OSError:
        return None  # la carpeta todavía no se recorrió: se ve la próxima vez
    dates = photodates.dates()
    dates.hold = act.running  # mientras se miran las fotos, no compite con ellas por la red
    dates.start(listed)  # las fechas que falten (de fondo y de a poco)
    hits, spread = act.today_files(path)
    today = datetime.date.today()
    if spread:
        a, b = today - datetime.timedelta(days=spread), today + datetime.timedelta(days=spread)
        when = (f"del {a.day} al {photodates.month_day_text(b)}" if a.month == b.month
                else f"del {photodates.month_day_text(a)} al {photodates.month_day_text(b)}")
    else:
        when = photodates.month_day_text(today)
    item = {"kind": "play", "mode": activities_mod.photos.TODAY, "path": str(path), "icon": "media-playback-start",
            "name": "▶ Esta semana, otros años" if spread else "▶ Un día como hoy", "enabled": bool(hits),
            "current": False}
    if hits:
        videos = sum(1 for f in hits if activities_mod.photos.is_video(f))
        what = _plural(len(hits) - videos, act.unit) + (f" y {_plural(videos, ('video', 'videos'))}" if videos else "")
        item["sub"] = f"{when}: {what} {_years_text(dates.years(hits))}"
    else:
        item["sub"] = f"No hay fotos de un {photodates.month_day_text(today)} en otros años"
    if dates.busy():
        done, total = dates.progress
        item["sub"] += f" · buscando fechas ({100 * done // max(1, total)} %)"
    return item


ORDER_ROW_SUB = "OK lo cambia · 2 también, mientras mirás"


def _order_item(act: activities_mod.PhotosActivity, mode: str, fallback: str = "") -> dict:
    """«Orden: al azar»: la fila de Fotos para elegir el orden antes de empezar (OK pasa al siguiente, como 2
    mientras se mira). fallback: el que va a usar si no se eligió ninguno y depende de la carpeta."""
    P = activities_mod.photos
    cur = act.planned_order(mode) or fallback
    name = P.ORDER_NAMES.get(cur) or "carpeta por carpeta (al azar si hay subcarpetas)"
    return {"kind": "order", "path": "", "icon": "view-refresh", "name": "Orden: " + name, "sub": ORDER_ROW_SUB,
            "enabled": True, "current": False, "ordermode": mode, "orderfallback": fallback}


def _order_next(act: activities_mod.PhotosActivity, item: dict) -> dict:
    """OK en la fila «Orden»: el que sigue (queda elegido, como con 2) y la fila nueva."""
    P = activities_mod.photos
    mode, fallback = item["ordermode"], item.get("orderfallback", "")
    flt = P.parse_filter(mode)
    orders = P.SEARCH_ORDERS if flt and flt.q else P.ORDERS
    cur = act.planned_order(mode) or fallback
    act.set_order(orders[(orders.index(cur) + 1) % len(orders)] if cur in orders else orders[0])
    return _order_item(act, mode, fallback)


def _favorites_item(act: activities_mod.PhotosActivity, path: Path, everywhere: bool = False,
                    files: list[str] | None = None) -> dict:
    """«★ Favoritas»: las fotos guardadas con 1 en esta carpeta (con sus subcarpetas) o, `everywhere` (afuera de las
    carpetas), las de todas; en el orden en que se guardaron."""
    if files is None:
        files = act.favorite_files(None if everywhere else path)
    mode = activities_mod.photos.ALL_FAVORITES if everywhere else activities_mod.photos.FAVORITES
    item = {"kind": "play", "mode": mode, "path": str(path), "icon": "media-playback-start",
            "name": "▶ ★ Favoritas", "enabled": bool(files), "current": False}
    if files:
        videos = sum(1 for f in files if activities_mod.photos.is_video(f))
        photos = len(files) - videos
        parts = [_plural(photos, act.unit)] if photos else []
        if videos:
            parts.append(_plural(videos, ("video", "videos")))
        item["sub"] = " y ".join(parts) + (" guardada con 1 · otra vez 1 la saca" if len(files) == 1
                                           else " guardadas con 1 · otra vez 1 las saca")
    else:
        item["sub"] = ("Todavía no hay" if everywhere else "No hay en esta carpeta") + ": 1 guarda la foto que se está viendo"
    return item


def _dates_item(act: activities_mod.PhotosActivity, root: Path) -> dict:
    """«Por fecha» en la carpeta configurada: abre el selector de fechas (desde y hasta)."""
    return {"kind": "dates", "path": str(root), "name": activities_mod.photos.DATES_DIR, "icon": "calendario.svg",
            "enabled": True, "current": False, "sub": "Elegí desde qué día, mes o año (y hasta cuál, si querés)"}


def _search_item(act: activities_mod.PhotosActivity, root: Path) -> dict | None:
    """«Buscar» en la carpeta configurada (si está el buscador): escribir qué se busca."""
    if not act.search_in(root):
        return None
    return {"kind": "search", "path": str(root), "name": "Buscar", "icon": "buscar.svg", "enabled": True,
            "current": False, "sub": "Escribí qué buscar: «perro en la playa», «torta de cumpleaños»…"}


def _map_item(act: activities_mod.PhotosActivity, root: Path) -> dict | None:
    """«Mapa» en la carpeta configurada: dónde hay fotos (si se leen las ubicaciones y está Pillow)."""
    if not act.places_in(root) or not photomap.available():
        return None
    return {"kind": "photomap", "path": str(root), "name": "Mapa", "icon": "mapa.svg", "enabled": True,
            "current": False, "sub": "Dónde hay fotos: elegí una zona o un lugar"}


def _trips_item(act: activities_mod.PhotosActivity, root: Path) -> dict | None:
    """«Viajes» en la carpeta configurada: los armados solos con las fechas y las ubicaciones."""
    if not act.places_in(root):   # (fuera de la colección no se leen las ubicaciones: ver PhotosActivity.heavy_in)
        return None
    return {"kind": "trips", "path": str(root), "name": "Viajes", "icon": "viajes.svg", "enabled": True,
            "current": False, "sub": "Los días lejos de casa, armados solos con las fechas y los lugares"}


def _filter_item(act: activities_mod.PhotosActivity, root: Path) -> dict:
    """«Buscar y filtrar» en la carpeta configurada: la pantalla de filtros (texto, personas, fechas, lugar, viaje y
    qué se ve, todo junto; ver controller/filters.py)."""
    what = [x for x, on in (("texto", act.search_in(root)), ("personas", act.faces_in(root)), ("fechas", True),
                            ("lugar", act.places_in(root))) if on]
    return {"kind": "filter", "path": str(root), "name": act.filter_title(root), "icon": "buscar.svg", "enabled": True,
            "current": False, "sub": ((", ".join(what[:-1]) + " y " + what[-1]).capitalize() + ", todo junto"
                                      if len(what) > 1 else "Fechas, fotos o videos y el orden")}


def _people_item(act: activities_mod.PhotosActivity, root: Path) -> dict | None:
    """«Personas» en la carpeta configurada: elegir quiénes (si está la base de caras)."""
    if not act.faces_in(root):
        return None
    return {"kind": "people", "path": str(root), "name": "Personas", "icon": "personas.svg", "enabled": True,
            "current": False, "sub": "Las fotos de una persona, o de varias juntas"}


# Qué caras cuentan de una persona marcada (Filter.match), abajo de su nombre en la lista de personas.
LEVEL_SHORT = ("solo ✓", "✓ y muy parecidas", "también «?»", "también «?» y «??»")


def people_rows(act: activities_mod.PhotosActivity) -> list[dict]:
    """Las personas con caras, de la que está en más fotos a la que está en menos: [{"id", "name", "files", "face",
    "sub", "icon"}] (icon: el recorte de su cara, para el panel)."""
    return [dict(p, sub=_plural(p["files"], ("foto o video", "fotos y videos")),
                 icon=act.faces.portrait_file(p.get("face")) or "personas.svg") for p in act.faces.people()]


def trip_rows(act: activities_mod.PhotosActivity, entries: list[dict]) -> list[dict]:
    """Las filas de los viajes: «▶ Bariloche, enero de 2023» · «6 días · 320 fotos y 12 videos»."""
    rows = []
    for e in entries:
        t = e["trip"]
        days = f"{t.days} día" + ("" if t.days == 1 else "s")
        rows.append({"name": f"▶ {t.title()}", "sub": " · ".join(x for x in (days, _count_text(
            e["photos"], e["videos"], act.unit)) if x), "first": t.first, "last": t.last, "title": t.title(),
            "place": t.place})
    return rows


def split_hidden(act: activities_mod.PhotosActivity, rows: list[dict]) -> tuple[list[dict], list[tuple[str, int]]]:
    """(los viajes a la vista, [(lugar oculto, cuántos viajes tiene)]): los lugares ocultos se sacan de la lista."""
    hidden = act.hidden_places()
    shown = [r for r in rows if r["place"] not in hidden]
    return shown, [(p, sum(1 for r in rows if r["place"] == p)) for p in hidden]


def _trips_word(n: int) -> str:
    return f"{n} viaje" + ("" if n == 1 else "s")


def _count_text(photos_n: int, videos_n: int, unit: tuple[str, str]) -> str:
    """«120 fotos y 3 videos» con los números ya contados."""
    parts = [_plural(photos_n, unit)] if photos_n else []
    if videos_n:
        parts.append(_plural(videos_n, ("video", "videos")))
    return " y ".join(parts)


# «Por fecha» en la TV: los casilleros, de izquierda a derecha (desde día, mes y año; hasta día, mes y año; «▶ Ver»)
DATE_DAY1, DATE_MONTH1, DATE_YEAR1, DATE_DAY2, DATE_MONTH2, DATE_YEAR2, DATE_GO = range(7)


def _month_days(y: int, m: int) -> int:
    return calendar.monthrange(y, m)[1]


def _max_month(y: int) -> int:
    """El último mes que se puede elegir de ese año: hasta hoy, no después."""
    today = datetime.date.today()
    return today.month if y >= today.year else 12


def _max_day(y: int, m: int) -> int:
    """El último día que se puede elegir de ese mes: hasta hoy, no después."""
    today = datetime.date.today()
    return today.day if (y, m) >= (today.year, today.month) else _month_days(y, m)


def _m2_values(st: dict) -> list[int]:
    """Los meses que se pueden elegir en «hasta»: 0 (todo el año) y, en el mismo año que «desde», desde su mes."""
    lo = st["m1"] if st["y2"] == st["y1"] and st["m1"] else 1
    return [0] + list(range(lo, _max_month(st["y2"]) + 1))


def _d2_values(st: dict) -> list[int]:
    """Los días que se pueden elegir en «hasta»: 0 (todo el mes) y, en el mismo mes que «desde», desde su día."""
    lo = st["d1"] if (st["y2"], st["m2"]) == (st["y1"], st["m1"]) and st["m1"] and st["d1"] else 1
    return [0] + list(range(lo, _max_day(st["y2"], st["m2"]) + 1))


def _step(values: list[int], cur: int, d: int) -> int:
    """El valor de al lado (d = 1 o -1, dando la vuelta); si cur no está, el primero."""
    return values[(values.index(cur) + d) % len(values)] if cur in values else values[0]


def dates_summary(act: activities_mod.PhotosActivity, root: Path, start: tuple[int, int],
                  end: tuple[int, int], kind: str = "mixed", d1: int = 0, d2: int = 0) -> tuple[str, str, int]:
    """(«De marzo de 2015 a junio de 2020», «1.234 fotos y 20 videos · 98 con fecha aproximada», cuántos).
    kind «photos» o «videos»: solo esos (lo que se estaba mirando). d1, d2: los días (0 = el mes entero)."""
    photos_n, videos_n, approx = act.date_count(root, start, end, d1, d2)
    if kind != "mixed":
        photos_n, videos_n, approx = (photos_n, 0, 0) if kind == "photos" else (0, videos_n, 0)
    what = activities_mod.photos.date_range_text(start, end, d1, d2)
    if kind != "mixed":
        what += f", {activities_mod.photos.MODE_NAMES[kind]}"
    total = photos_n + videos_n
    if not total:
        return what[:1].upper() + what[1:], "No hay fotos de esas fechas", 0
    count = _count_text(photos_n, videos_n, act.unit)
    if approx:
        count += f" · {approx} con fecha aproximada" + (", al final" if d1 or d2 else "")
    return what[:1].upper() + what[1:], count, total


CONTINUE_MAX_ROOT = 20  # «Seguir viendo» en la lista de carpetas: todos (hasta este tope), del más reciente al más viejo
CONTINUE_MAX_FOLDER = 3


def _resume_on(act: activities_mod.MediaActivity) -> bool:
    """Videos con «Seguir viendo» ([apps.videos] resume)."""
    return isinstance(act, activities_mod.VideosActivity) and not act.command and bool(act.cfg.get("resume", True))


def _in_progress(act: activities_mod.MediaActivity, within: list[Path]) -> list[tuple[Path, float, dict]]:
    """Los videos de esas carpetas (o sus subcarpetas) que quedaron a la mitad, el más reciente primero, sin los que
    quedaron en los créditos: (ruta, segundos, datos del video)."""
    found = [(Path(p), s) for p, s in resume.recent(None, within=within) if Path(p).suffix.lower() in act.exts]
    if not found:
        return []
    infos = fileinfo.video_info().get([str(p) for p, _s in found], budget=0.5)
    out = []
    for p, secs in found:
        meta = infos.get(str(p)) or {}
        if not resume.finished(secs, meta.get("dur")):
            out.append((p, secs, meta))
    return out


def _continue_items(act: activities_mod.MediaActivity, found: list[tuple[Path, float, dict]],
                    limit: int = CONTINUE_MAX_FOLDER) -> list[dict]:
    """«Seguir viendo»: los últimos que quedaron a la mitad (arriba de todo; siguen directo, sin preguntar)."""
    out = []
    for p, secs, meta in found[:limit]:
        of = f" de {fileinfo.duration_text(meta['dur'])}" if meta.get("dur") else ""
        out.append({"kind": "file", "path": str(p), "name": f"Seguir viendo: {_video_name(act, p, meta)}",
                    "icon": "media-playback-start", "sub": f"quedó en {fileinfo.duration_text(secs)}{of}",
                    "enabled": True, "current": False, "resume": secs, "direct": True})
    return out


def _watching_text(folder: Path, found: list[tuple[Path, float, dict]]) -> str:
    """Abajo de una carpeta: qué se está viendo adentro («viendo: La película (quedó en 1:06:40) y 2 más»)."""
    here = [(p, s, m) for p, s, m in found if p.is_relative_to(folder)]
    if not here:
        return ""
    p, secs, meta = here[0]
    more = f" y {len(here) - 1} más" if len(here) > 1 else ""
    return f"viendo: {meta.get('title') or p.stem} (quedó en {fileinfo.duration_text(secs)}){more}"


def _add_watching(items: list[dict], found: list[tuple[Path, float, dict]]) -> None:
    """A cada carpeta de la lista le agrega qué se está viendo adentro."""
    for it in items:
        if it["kind"] == "dir":
            text = _watching_text(Path(it["path"]), found)
            if text:
                it["sub"] = " · ".join(x for x in (it["sub"], text) if x)


class MenuMixin:
    def _init_menu(self) -> None:
        self._menu_open = False
        self._menu_items: list[dict] = []
        self._menu_sel = 0
        self._menu_timer: asyncio.Task | None = None
        self._menu_timeout = float(self.cfg.menu.get("timeout_s", 10) or 0)
        # En grilla (2 columnas, sin desplazar), ◀ ▶ cambian de columna. Videos, Fotos y Android tienen un
        # botoncito en la fila («Carpetas», «Conectar»): ▶ lo enfoca y OK abre esas opciones; OK sobre la fila
        # abre de una. Con 1 columna, ▶ es «más opciones».
        self._menu_columns = max(1, min(int(self.cfg.menu.get("columns", 2) or 1), 3))
        self._menu_chip = False
        # Selector de carpetas (▶ sobre Videos o Fotos): qué actividad, en qué carpeta (None = las configuradas)
        # y por dónde se vino (para volver con ◀ a la carpeta de arriba y a la misma fila).
        self._menu_mode = "activities"
        self._menu_act_sel = 0
        self._menu_group: str | None = None   # adentro de un grupo del menú («Videos y música»)
        self._picker_act = ""
        self._picker_path: Path | None = None
        self._picker_stack: list[tuple[Path | None, int]] = []
        # Filtro T9 (números 2–9) de la carpeta que se está viendo (se pierde al salir de ella) y su lista entera.
        self._picker_t9 = ""
        self._picker_all: list[dict] = []
        # Lista de juegos: si se abrió desde el juego (menú cerrado), Atrás vuelve al juego en vez de al menú.
        self._games_back_closes = False
        self._radio_back_closes = False  # la lista de radios abierta desde la Radio (amarillo): Atrás vuelve a ella
        self._sites_back_closes = False  # la lista de sitios abierta desde el Navegador (amarillo): Atrás vuelve a él
        self._sites_delete: tuple[int, float] | None = None  # azul una vez sobre un sitio: (cuál, cuándo)
        self._picker_title_text = ""
        self._resume_ask_title = ""
        self._resume_delete: tuple[str, float] | None = None  # azul una vez sobre un video a la mitad: (ruta, cuándo)
        # Ayuda (desde el menú, con • o con la tecla Ayuda): páginas por app y desde dónde se abrió.
        self._help_pages: list[tuple[str, str]] = []
        self._help_idx = 0
        self._help_top = 0
        self._help_from_menu = False
        self._maint_from: dict = {"mode": "help"}   # la pantalla de la que se abrieron Avisos o Configuración (ver _maint_enter)
        # Salida de sonido (entrada «Sonido» del menú): las salidas que se mostraron.
        self._sound_outputs: list[audio.Output] = []
        self._map: dict = {}  # el mapa de la foto que se está mostrando (azul dos veces en Fotos)
        self._dates: dict = {}  # el selector de fechas de Fotos (ver dates_open)
        self._search: dict = {}  # buscar fotos por texto (ver search_open)
        self._pmap: mapview.MapState | None = None  # el mapa de las fotos (ver photo_map_open)
        self._pmap_info: dict = {}  # sobre la presentación: {"resume": …}
        self._trips: dict = {}  # la lista de viajes (ver trips_open)
        self._avisos: dict = {}  # Avisos (ver controller/avisos.py)
        self._people: dict = {}  # la lista de personas (ver people_open)
        self._filters: dict = {}  # la pantalla de filtros (ver controller/filters.py)
        self._playask: dict = {}  # «¿Qué ver?» antes de abrir Fotos (ver _play_kind_ask)
        self._order_view: tuple[str, str] = ("", "")  # título y ayuda de la lista con la fila «Orden» (ver _order_row_ok)
        self._places: dict = {}   # sus lugares (buscar un lugar por nombre)
        self._faces: dict = {}   # las caras de la foto que se ve (ver controller/faces.py)
        self._return_to: tuple[str, dict] | None = None  # (actividad, la pantalla del menú desde la que se abrió)
        self._sound_volume: tuple[int | None, bool] = (None, False)  # (porcentaje, silencio) de la fila «Volumen»
        self._sound_on = bool(self.cfg.menu.get("sound", True))
        self.phone_qr = None  # la página del celular lo pone (WebRemote.phone_qr): el QR abajo del menú
        self._bt_scan = audio.BluetoothScan()
        self._sound_scan_task: asyncio.Task | None = None
        self._sound_scanning = False

    async def startup_menu(self) -> None:
        """Al arrancar el servicio (al prender la Pi): el panel listo y el menú abierto, si no hay nada en pantalla."""
        await self.overlay.warm()
        if not self.cfg.menu.get("open_on_start", True) or not self.overlay.running():
            return
        await asyncio.sleep(2)  # que browser_loop alcance a encontrar un navegador que ya estaba abierto
        if (self._menu_open or self._switching or self.power.asleep or self.current_app()
                or await self.browser.alive()):
            return
        log.info("Arranque: abro el menú de actividades")
        await self.menu_open()

    # ---------------------------------------------------------------- menú de actividades
    def _menu_groups(self) -> dict[str, dict]:
        """[menu.groups.<id>]: filas que abren otra lista («Videos y música» → Videos, Música)."""
        out = {}
        for gid, g in (self.cfg.menu.get("groups") or {}).items():
            if not isinstance(g, dict):
                continue
            items = [str(i).strip().lower() for i in g.get("items") or []]
            items = [i for i in items if i in self.activities]
            if items:
                out[str(gid).strip().lower()] = {"name": str(g.get("name") or gid), "icon": str(g.get("icon") or ""),
                                                 "items": items}
        return out

    def _menu_order(self, group: str | None = None) -> list[str]:
        """Las filas, en orden: ids de actividades y «_group:<id>» para los grupos (o las de adentro de un grupo)."""
        groups = self._menu_groups()
        if group:
            return list(groups.get(group, {}).get("items", []))
        items = [str(i).strip().lower() for i in (self.cfg.menu.get("items") or [])]
        used = [i for i in items if i in groups and i not in self.activities]
        inside = {a for g in used for a in groups[g]["items"]}
        out: list[str] = []
        for i in items:
            if i in used:
                out.append("_group:" + i)
            elif i in self.activities and i not in inside:
                out.append(i)
            elif i not in self.activities:
                log.warning("menu.items: no hay ninguna actividad ni grupo «%s»", i)
        out += [k for k in self.activities if k not in out and k not in activities_mod.BUILTIN and k not in inside]
        return out

    def _menu_row(self, ident: str, cur: str | None) -> dict | None:
        act = self.activities[ident]
        try:
            if not act.installed():
                return None
            sub, enabled = act.source()
        except Exception:  # noqa: BLE001
            log.exception("Menú: no pude revisar %s", ident)
            return None
        item = {"id": ident, "name": act.name, "icon": act.icon, "sub": sub, "enabled": enabled,
                "current": ident == cur}
        if self._menu_columns > 1 and isinstance(act, (activities_mod.MediaActivity,
                                                       activities_mod.AndroidActivity)):
            # Fotos, Videos y Música: «Más…» (carpetas, favoritos, seguir viendo, fechas, buscar…)
            item["action"] = "Conectar" if isinstance(act, activities_mod.AndroidActivity) else "Más…"
        elif self._menu_columns > 1 and isinstance(act, activities_mod.RadioActivity) and len(act.stations) > 1:
            item["action"] = "Radios"  # OK pone la última que sonó; el botoncito, la lista para elegir otra
        elif self._menu_columns > 1 and isinstance(act, activities_mod.WebActivity) and act.bookmarks:
            item["action"] = "Sitios"  # OK abre la página de inicio; el botoncito, la lista de sitios guardados
        if ident != cur and ident in KEEP_PLAYING.get(cur or "", set()) and act.running():
            item["badge"] = "sonando"  # p. ej. Tidal de fondo mientras pasan las fotos
            item["background"] = True  # _menu_playback la corrige si en realidad está en pausa
        elif isinstance(act, activities_mod.PhotosActivity) and not item.get("badge"):
            indexing = act.indexer.badge_text() or act.faceindexer.badge_text()  # los índices trabajando de fondo
            if indexing:
                item.update(badge=indexing, indexing=True)
        return item

    def _group_row(self, gid: str, g: dict, cur: str | None) -> dict | None:
        rows = [r for r in (self._menu_row(i, cur) for i in g["items"]) if r is not None]
        if not rows:
            return None
        with_content = [r["name"] for r in rows if r["enabled"]]
        item = {"id": "_group:" + gid, "group": gid, "name": g["name"], "icon": g["icon"] or "local.svg",
                "sub": " · ".join(with_content) if with_content else "Sin contenido: conectá un pendrive",
                "enabled": True, "current": any(r["current"] for r in rows)}
        bg = next((r for r in rows if r.get("background")), None)
        if bg is not None:  # Música de fondo con las fotos: la fila del grupo lo dice
            item.update(badge="sonando", background=True, bg_id=bg["id"])
        else:
            ix = next((r for r in rows if r.get("indexing")), None)
            if ix is not None:  # el índice de Fotos trabajando: la fila del grupo también lo dice
                item.update(badge=ix["badge"], indexing=True)
        return item

    def index_badge_changed(self) -> None:
        """El índice de fotos empezó, avanzó o paró: con el menú de actividades abierto, el cartelito de la fila de
        Fotos (o del grupo que la tiene) dice «indexando 35 %», o se va. No pisa «sonando» ni «en uso»."""
        if not (self._menu_open and self._menu_mode == "activities"):
            return
        fotos = self.activities.get("fotos")
        if not isinstance(fotos, activities_mod.PhotosActivity):
            return
        text = fotos.indexer.badge_text() or fotos.faceindexer.badge_text()
        groups = self._menu_groups()
        for i, it in enumerate(self._menu_items):
            mine = it.get("id") == "fotos" or "fotos" in groups.get(it.get("group") or "", {}).get("items", [])
            if not mine or (it.get("badge") and not it.get("indexing")):
                continue
            if (it.get("badge") or "") == text:
                continue
            it["badge"], it["indexing"] = text, bool(text)
            asyncio.create_task(self.overlay.badge(i, text))

    def _menu_entries(self, group: str | None = None) -> list[dict]:
        """Las opciones del menú, o las de adentro de un grupo (en un hilo aparte: mira qué está instalado y busca
        contenido en carpetas)."""
        cur = self.current_app()
        groups = self._menu_groups()
        out = []
        for ident in self._menu_order(group):
            item = (self._group_row(ident[7:], groups[ident[7:]], cur) if ident.startswith("_group:")
                    else self._menu_row(ident, cur))
            if item is not None:
                out.append(item)
        if group:
            return out
        if self._sound_on and audio.available():
            try:
                current = audio.current_name()
            except Exception:  # noqa: BLE001  (sin la salida actual, el menú igual se abre)
                log.exception("Menú: no pude leer la salida de sonido")
                current = ""
            try:
                level, muted = audio.volume_now()
            except Exception:  # noqa: BLE001
                level, muted = None, False
            vol = "en silencio" if muted else f"volumen {level} %" if level is not None else ""
            timer = self.sleep_timer.text().lower() if self.sleep_timer.active() else ""
            out.append({"id": "_sound", "name": "Sonido", "icon": "sonido.svg",
                        "sub": " · ".join(x for x in (current, vol, timer) if x) or "Elegir por dónde sale el sonido",
                        "output": current, "enabled": True, "current": False})
        out.append({"id": "_help", "name": "Ayuda", "icon": "ayuda.svg", "sub": "Qué hace cada tecla (también con •)",
                    "enabled": True, "current": False})
        return out

    def _menu_restart_timer(self) -> None:
        if self._menu_timer:
            self._menu_timer.cancel()
        self._menu_timer = None
        # Sin nada abierto el menú es la pantalla de inicio: no se cierra solo (Atrás sí lo cierra).
        if self._menu_timeout > 0 and self.current_app() is not None:
            self._menu_timer = asyncio.get_running_loop().create_task(self._menu_autoclose())

    def _menu_wait(self) -> float:
        """Cuánto espera el menú sin teclas antes de cerrarse (la ayuda se lee con más calma, y en «Sonido» se
        espera a que aparezcan los Bluetooth; al vincular un celular, a que lea el QR o se escriba el código)."""
        if self._menu_mode.startswith("android"):
            return max(self._menu_timeout, 180.0)
        return max(self._menu_timeout, 60.0) if self._menu_mode in ("help", "sound", "radio", "sites", "games", "map", "dates", "search", "photomap", "trips", "people", "faces", "facename", "filters", "places", "kinds", "playkind") else self._menu_timeout

    async def _menu_autoclose(self) -> None:
        wait = self._menu_wait()
        await asyncio.sleep(wait)
        if self._menu_open and not self._switching:
            # Se vuelve a mirar al final: si la app se terminó de cerrar mientras tanto (el menú aparece apenas se
            # pide cerrarla, antes de que se vaya del todo), el menú quedó solo en pantalla y no se oculta.
            if self.current_app() is None:
                log.info("Menú: no se cierra solo, no quedó nada abierto detrás")
                return
            log.info("Menú cerrado solo (sin teclas en %.0f s)", wait)
            await self.menu_close()

    async def _menu_playback(self, items: list[dict]) -> None:
        """La app abierta de fondo (Tidal detrás de Fotos) dice «sonando» solo si de verdad suena."""
        for item in items:
            if not item.get("background"):
                continue
            try:
                st = await self.activities[item.get("bg_id") or item["id"]].playback()
            except Exception:  # noqa: BLE001
                log.exception("Menú: no pude ver si %s está sonando", item["id"])
                continue
            item["badge"] = BACKGROUND_BADGE.get(st, "sonando" if not st else "abierto")

    async def menu_open(self, sel: int | None = None, group: str | None = KEEP, select_id: str = "") -> None:
        """Abre el menú de actividades (o vuelve a él). group: la lista de adentro de un grupo; sin decirlo, se
        queda en la que estaba si el menú ya estaba abierto (al volver de Carpetas, Sonido…). select_id: elegir
        esa fila."""
        self._sound_scan_stop()
        self._android_stop()
        if group is KEEP:
            group = self._menu_group if self._menu_open else None
        items = await asyncio.to_thread(self._menu_entries, group)
        await self._menu_playback(items)
        self._menu_group = group
        if select_id:
            sel = next((i for i, it in enumerate(items) if it["id"] == select_id), sel)
        if not items:
            await self.toast("No hay actividades para elegir")
            return
        if sel is None:
            sel = next((i for i, it in enumerate(items) if it["current"]), 0)
        sel = max(0, min(sel, len(items) - 1))
        mame = self.activities.get("juegos")
        if not self._menu_open and isinstance(mame, activities_mod.MameActivity) and self.current_app() == "juegos":
            await mame.freeze()  # el menú encima del juego: en pausa
        self._menu_mode = "activities"
        self._menu_items, self._menu_sel = items, sel
        self._menu_chip = False
        qr = None
        if self.phone_qr is not None and not group:
            try:
                qr = await asyncio.to_thread(self.phone_qr)
            except Exception:  # noqa: BLE001  (sin QR el menú igual se abre)
                log.exception("Menú: no pude armar el QR del celular")
        title = self._menu_groups().get(group or "", {}).get("name") or "Actividades"
        hint = GROUP_HINT if group else (GRID_HINT if self._grid() else MENU_HINT) + MAIN_HINT
        if not await self.overlay.show(items, sel, title=title, hint=hint,
                                       columns=self._menu_columns if self._grid() else 1, qr=qr):
            log.warning("No pude mostrar el menú: %s", self.overlay.error or "?")
            await self.toast("No se pudo mostrar el menú")
            return
        self._menu_open = True
        log.info("Menú: %s", " · ".join(("[" + it["name"] + "]") if i == sel else it["name"]
                                        for i, it in enumerate(items)))
        self._menu_restart_timer()

    async def menu_close(self) -> None:
        if self._menu_mode in MAINT_MODES:   # Avisos o Configuración encima de otra pantalla: se cierran las dos
            self._menu_mode = self._maint_from["mode"]
        resume_photos = ((self._menu_mode == "map" and self._map.get("resume"))  # el mapa había pausado las fotos
                         or (self._menu_mode == "dates" and self._dates.get("resume"))  # o el selector de fechas
                         or (self._menu_mode == "search" and self._search.get("resume"))  # o el de buscar
                         or (self._menu_mode == "photomap" and self._pmap_info.get("resume"))  # o el mapa
                         or (self._menu_mode == "trips" and self._trips.get("resume"))  # o los viajes
                         or (self._menu_mode == "people" and self._people.get("resume"))  # o las personas
                         or (self._menu_mode in ("faces", "facename") and self._faces.get("resume"))  # o las caras
                         # o la pantalla de filtros (también con uno de sus electores abierto encima)
                         or (self._filters.get("resume") and (self._menu_mode in ("filters", "places", "kinds")
                                                              or self._filters.get("child"))))
        faces_closed = self._menu_mode in ("faces", "facename")   # se pudo haber puesto un nombre: la esquina
        self._filters["child"] = False
        self._sound_scan_stop()
        self._android_stop()
        self._menu_open = False
        self._menu_group = None
        self._menu_mode = "activities"
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        await self.overlay.hide()
        mame = self.activities.get("juegos")
        if isinstance(mame, activities_mod.MameActivity) and mame.frozen:
            await mame.unfreeze()  # se vuelve al juego
        fotos = self.activities.get("fotos")
        if faces_closed and isinstance(fotos, activities_mod.PhotosActivity) and fotos.running():
            await fotos.refresh_corner()   # los nombres de abajo, con lo que se haya puesto
        if resume_photos and isinstance(fotos, activities_mod.PhotosActivity) and fotos.paused:
            await fotos.toggle_pause()  # sigue la presentación

    def _grid(self) -> bool:
        return (self._menu_columns > 1 and self._menu_mode == "activities" and len(self._menu_items) > 1
                and not self._menu_group)  # adentro de un grupo, una lista simple

    async def _grid_move(self, drow: int, dcol: int) -> None:
        """Moverse por la grilla del menú (la primera columna se llena primero, como la dibuja el panel)."""
        n = len(self._menu_items)
        per_col = -(-n // self._menu_columns)
        cols = -(-n // per_col)
        col, row = divmod(self._menu_sel, per_col)
        has_chip = bool(self._menu_items[self._menu_sel].get("action"))
        if (dcol > 0 and has_chip and not self._menu_chip) or (dcol < 0 and self._menu_chip):
            # ▶ enfoca el botoncito de la fila («Carpetas», «Conectar»); ◀ vuelve a la fila.
            self._menu_chip = dcol > 0
            await self.overlay.select(self._menu_sel, chip=self._menu_chip)
            self._menu_restart_timer()
            return
        chip_before, self._menu_chip = self._menu_chip, False
        if dcol:
            col = max(0, min(cols - 1, col + dcol))
            length = min(per_col, n - col * per_col)
            row = min(row, length - 1)
        else:
            length = min(per_col, n - col * per_col)
            row = min(row, length - 1)
        # ▲ ▼ siguen el orden del menú: del final de una columna al principio de la otra, y del último, al primero
        sel = (col * per_col + row + drow) % n if drow else col * per_col + row
        if sel != self._menu_sel or chip_before:
            self._menu_sel = sel
            await self.overlay.select(sel)
            log.debug("Menú: %s", self._menu_items[sel]["name"])
        self._menu_restart_timer()

    async def _menu_options(self, index: int) -> bool:
        """Las opciones de una fila del menú (el botoncito, o el azul): carpetas, conectar, juegos, salidas."""
        item = self._menu_items[index]
        act = self.activities.get(item["id"])
        self._menu_act_sel = index
        self._menu_chip = False
        if item.get("group"):
            await self.menu_open(group=item["group"])
        elif isinstance(act, activities_mod.MediaActivity):
            self._menu_sel = index
            await self._picker_open(item["id"])
        elif isinstance(act, activities_mod.AndroidActivity):
            await self.android_connect_open(autostart=False)
        elif isinstance(act, activities_mod.MameActivity):
            await self.games_open()
        elif item["id"] == "_sound":
            await self._sound_open()
        elif isinstance(act, activities_mod.RadioActivity) and act.stations:
            await self._radio_open()
        elif isinstance(act, activities_mod.WebActivity) and act.bookmarks:
            await self._sites_open()
        else:
            return False
        return True

    async def _menu_move(self, delta: int) -> None:
        n = len(self._menu_items)
        if not n:
            return
        self._menu_sel = (self._menu_sel + delta) % n
        self._menu_chip = False
        await self.overlay.select(self._menu_sel)
        log.debug("Menú: %s", self._menu_items[self._menu_sel]["name"])
        self._menu_restart_timer()

    async def _menu_page(self, sub: str) -> None:
        """Canal ± en una lista (carpetas, viajes, radios…): de a una página (Canal + sube, Canal − baja), sin dar
        la vuelta."""
        n = len(self._menu_items)
        if n < 2:
            self._menu_restart_timer()
            return
        new = max(0, min(n - 1, self._menu_sel + (-LIST_PAGE if sub == "zoom_in" else LIST_PAGE)))
        if new != self._menu_sel:
            self._menu_sel = new
            self._menu_chip = False
            if self._menu_mode == "search":
                self._search["sel"] = new
            await self.overlay.select(new)
        self._menu_restart_timer()

    async def _menu_choose(self, index: int) -> None:
        if not 0 <= index < len(self._menu_items):
            self._menu_restart_timer()
            return
        if self._menu_mode == "folders":
            await self._picker_choose(index)
            return
        if self._menu_mode == "sound":
            await self._sound_choose(index)
            return
        if self._menu_mode == "radio":
            await self._radio_choose(index)
            return
        if self._menu_mode == "sites":
            await self._sites_choose(index)
            return
        if self._menu_mode == "games":
            await self._games_choose(index)
            return
        if self._menu_mode == "help":
            self._menu_restart_timer()
            return
        item = self._menu_items[index]
        if item.get("group"):
            await self.menu_open(group=item["group"])  # «Videos y música»: su lista
            return
        if item["id"] == "_help":
            self._menu_act_sel = index
            await self.help_open(from_menu=True)
            return
        if item["id"] == "_sound":
            self._menu_act_sel = index
            await self._sound_open()
            return
        act = self.activities.get(item["id"])
        if isinstance(act, activities_mod.AndroidActivity) and not act.ready and item["id"] != self.current_app():
            # Sin celular listo: elegirlo, conectarlo por USB o vincularlo por Wi‑Fi, en el mismo panel.
            self._menu_act_sel = index
            await self.android_connect_open(autostart=True)
            return
        if index != self._menu_sel:
            self._menu_sel = index
            await self.overlay.select(index)
        if isinstance(act, activities_mod.MameActivity) and item["enabled"] and item["id"] != self.current_app():
            self._menu_act_sel = index
            await self.games_open()  # hay que elegir qué juego
            return
        if self._grid() and self._menu_chip and index == self._menu_sel and item.get("action"):
            await self._menu_options(index)  # OK sobre el botoncito («Carpetas», «Conectar»)
            return
        if not item["enabled"]:
            await self.overlay.toast(self.activities[item["id"]].unavailable_text(), 2500)
            self._menu_restart_timer()
            return
        if isinstance(act, activities_mod.RadioActivity) and not act.running() and not act.has_last():
            self._menu_act_sel = index
            await self._radio_open()  # Radio por primera vez: la lista de emisoras, para elegir cuál
            return
        if item["id"] == self.current_app() and isinstance(act, activities_mod.AndroidActivity):
            # Compartiendo la pantalla del celular: «Seguir viendo», «Dejar de compartir» u otro celular.
            self._menu_act_sel = index
            await self.android_connect_open(autostart=False)
            return
        if item["id"] == self.current_app():
            log.info("Menú: sigo en %s", item["name"])
            await self.menu_close()
            return
        if isinstance(act, activities_mod.MediaActivity) and act.browse_on_ok and not act.running():
            await self._picker_open(item["id"], at_default=True)  # Videos, Música: elegir qué, desde la carpeta
            return
        log.info("Menú: elijo %s", item["name"])
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        self._switching = True  # desde ya: que ninguna tecla corte el cambio
        await self.overlay.busy(f"Abriendo {item['name']}…")
        self._macro_task = asyncio.create_task(self._menu_switch(item))

    def _screen_now(self) -> dict | None:
        """La pantalla del menú que se ve (para volver a ella al cerrar con ■ lo que se abra desde acá). None si es
        una puesta encima de la presentación (3, 4, 6, 7…): ahí se vuelve a la de antes de abrir las fotos."""
        mode = self._menu_mode
        if mode == "activities":
            return {"mode": mode, "group": self._menu_group, "sel": self._menu_sel}
        if mode == "folders":
            return {"mode": mode, "act": self._picker_act, "path": self._picker_path, "sel": self._menu_sel,
                    "stack": list(self._picker_stack), "main_sel": self._menu_act_sel}
        if self._filters.get("child") or mode in ("filters", "places", "kinds"):   # desde la pantalla de filtros: a ella
            st = self._filters
            if st.get("over_show"):
                return None
            return {"mode": "filters", "root": st.get("root"), "sel": 0, "picker": self._screen_picker()}
        state = {"trips": self._trips, "dates": self._dates, "search": self._search,
                 "photomap": self._pmap_info, "people": self._people}.get(mode)
        if state is not None:
            if state.get("over_show"):
                return None
            root = self._pmap.root if mode == "photomap" and self._pmap is not None else state.get("root")
            return {"mode": mode, "root": root, "sel": self._menu_sel, "picker": self._screen_picker()}
        if mode in ("radio", "sites", "games"):
            return {"mode": mode, "sel": self._menu_sel, "main_sel": self._menu_act_sel}
        return None

    def _screen_picker(self) -> dict:
        """Carpetas, por debajo de una pantalla de Fotos (para que Atrás desde ella siga andando)."""
        return {"act": self._picker_act, "path": self._picker_path, "stack": list(self._picker_stack),
                "sel": self._menu_sel, "main_sel": self._menu_act_sel, "all": self._picker_all}

    async def screen_restore(self, ident: str) -> bool:
        """Al cerrar con ■: la pantalla del menú desde la que se abrió esa actividad. False si no hay (o no se pudo
        mostrar): entonces va el menú de actividades."""
        back = self._return_to
        if not back or back[0] != ident:
            return False
        desc = back[1]
        mode = desc["mode"]
        try:
            if mode == "activities":
                await self.menu_open(desc["sel"], group=desc["group"])
                return True
            pk = desc if mode == "folders" else desc.get("picker")
            if pk:
                self._picker_act, self._picker_path = pk["act"], pk["path"]
                self._picker_stack = list(pk["stack"])
                self._menu_act_sel = pk["main_sel"]
                self._picker_all = pk.get("all") or self._picker_all
            self._menu_open = True
            if mode == "folders":
                return await self._picker_show(desc["act"], desc["path"], desc["sel"])
            root = desc.get("root")
            if mode == "filters":
                await self.filters_open(root, base=self._filters_played())
            elif mode == "trips":
                await self.trips_open(root)
            elif mode == "people":
                await self.people_open(root)
            elif mode == "dates":
                await self.dates_open(root)
            elif mode == "search":
                await self.search_open(root)
            elif mode == "photomap":
                await self.photo_map_open(root)
            elif mode == "radio":
                self._menu_act_sel = desc["main_sel"]
                await self._radio_open()
            elif mode == "sites":
                self._menu_act_sel = desc["main_sel"]
                await self._sites_open(sel=desc["sel"])
            elif mode == "games":
                self._menu_act_sel = desc["main_sel"]
                await self.games_open()
            else:
                return False
            if mode in ("trips", "search", "people") and self._menu_open and self._menu_mode == mode and self._menu_items:
                self._menu_sel = max(0, min(desc["sel"], len(self._menu_items) - 1))
                await self.overlay.select(self._menu_sel)
            return self._menu_open
        except Exception:  # noqa: BLE001
            log.exception("Menú: no pude volver a la pantalla de antes")
            return False

    async def _menu_switch(self, item: dict) -> None:
        screen = self._screen_now()  # para volver acá al cerrarla con ■
        if screen is not None:
            self._return_to = (item["id"], screen)
        elif not (self._return_to and self._return_to[0] == item["id"]):
            self._return_to = None
        ok = False
        try:
            ok = await self.switch_to(item["id"], item.get("folder"), item.get("mode"))
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("Error cambiando a %s", item["name"])
        finally:
            self._switching = False
            self._menu_open = False
            await self.overlay.hide()
        if not ok:
            # La actividad puede saber por qué (Android: «Aceptá el aviso en el celular»…).
            why = getattr(self.activities.get(item["id"]), "fail_text", "")
            await self.overlay.toast(why or f"No se pudo abrir {item['name']}", 4000 if why else 3000)

    async def a_menu(self, arg: str) -> None:
        """menu (abrir; abierto = volver atrás o cerrarlo), menu:up|down|left|right|ok|back|close|open|next|pick:N.

        ▶ (right) sobre Videos o Fotos abre el selector de carpetas; ahí ◀ (left) o Atrás (back) sube. La tecla
        Menú con el menú abierto hace lo mismo que Atrás: sale de la lista de adentro (Carpetas, Sonido, Radios,
        Ayuda…) o, en el menú principal, lo cierra.
        """
        sub, _, rest = arg.strip().lower().partition(":")
        if self._switching:
            return
        if self._menu_open and sub in ("", "toggle"):
            sub = "back"
        if self._menu_open and sub in ("avisos", "config"):
            # Amarillo y Rojo: lo mismo en todas las pantallas del menú, aunque la ayuda de abajo no lo diga.
            if self._menu_mode == ("avisos" if sub == "avisos" else "settings"):
                self._menu_restart_timer()   # (ya está ahí)
            else:
                await (self.avisos_open() if sub == "avisos" else self.settings_open())
            return
        if self._menu_open and self._menu_mode == "help":
            await self._help_key(sub)
            return
        if sub == "help":
            if not self._menu_open:
                self._menu_act_sel = 0
            elif self._menu_mode == "activities":   # (en una lista de adentro ya está guardada la fila del menú)
                self._menu_act_sel = self._menu_sel
            await self.help_open(from_menu=self._menu_open)
            return
        if self._menu_open and self._menu_mode.startswith("android"):
            await self._android_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "map":
            await self._map_key(sub)
            return
        if self._menu_open and self._menu_mode == "dates":
            await self._dates_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "search":
            await self._search_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "photomap":
            await self._pmap_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "trips":
            await self._trips_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "avisos":
            await self._avisos_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "settings":
            await self._settings_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "people":
            await self._people_key(sub, rest)
            return
        if self._menu_open and self._menu_mode in ("faces", "facename"):
            await self._faces_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "filters":
            await self._filters_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "places":
            await self._places_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "kinds":
            await self._kinds_key(sub, rest)
            return
        if self._menu_open and self._menu_mode == "playkind":
            await self._playkind_key(sub)
            return
        if sub in ("", "next", "toggle"):
            if self._menu_open:
                await self._menu_move(+1)  # menu:next: la opción siguiente (como era antes la tecla Menú)
            else:
                await self.menu_open()
            return
        if sub == "open":
            if not self._menu_open:
                await self.menu_open()
            return
        if not self._menu_open:
            log.debug("menu:%s con el menú cerrado: lo abro", arg)
            await self.menu_open()
            return
        if sub == "delete" and self._menu_mode != "activities":
            if self._menu_mode == "sites":
                await self._sites_delete_key()
            elif self._menu_mode == "folders":
                await self._resume_delete_key()
            else:
                self._menu_restart_timer()
            return
        if self._resume_delete is not None:
            self._resume_delete = None  # otra tecla: no se quita
            if self._menu_mode == "folders" and sub in ("up", "prev", "previous", "down"):
                asking = any(it["kind"] == "resume" for it in self._menu_items)
                await self.overlay.show(self._menu_items, self._menu_sel, numbers=False, hint=self._picker_hint(),
                                        title=self._resume_ask_title if asking else self._picker_title_text)
        if self._sites_delete is not None:
            self._sites_delete = None
            if self._menu_mode == "sites" and sub in ("up", "prev", "previous", "down"):
                await self.overlay.show(self._menu_items, self._menu_sel, title=self._sites_title(), hint=SITES_HINT,
                                        numbers=False)  # sin el «azul otra vez para borrar»
        if sub in ("up", "prev", "previous", "down", "left", "right") and self._grid():
            await self._grid_move({"up": -1, "prev": -1, "previous": -1, "down": 1}.get(sub, 0),
                                  {"left": -1, "right": 1}.get(sub, 0))
        elif sub in ("up", "prev", "previous"):
            await self._menu_move(-1)
        elif sub == "down":
            await self._menu_move(+1)
        elif sub == "close":
            await self.menu_close()
        elif sub in ("delete", "options"):   # Azul en el menú o en la lista de un grupo: las opciones de la fila
            if not (self._menu_mode == "activities" and await self._menu_options(self._menu_sel)):
                self._menu_restart_timer()
        elif sub in ("left", "right") and self._menu_mode == "sound" and self._menu_sel == 0:
            await self._volume_change("+" if sub == "right" else "-")
        elif sub in ("left", "right") and self._menu_mode == "sound" and self._menu_sel == 1:
            await self._timer_step(1 if sub == "right" else -1)
        elif sub == "right":
            if self._menu_mode == "folders":
                await self._picker_enter(self._menu_sel)
            elif self._menu_mode == "activities" and self._menu_items[self._menu_sel].get("group"):
                await self.menu_open(group=self._menu_items[self._menu_sel]["group"])
            elif self._menu_mode == "activities" and self._menu_items[self._menu_sel]["id"] == "_sound":
                self._menu_act_sel = self._menu_sel
                await self._sound_open()
            elif self._menu_mode == "activities" and self._menu_items[self._menu_sel]["id"] == "android":
                self._menu_act_sel = self._menu_sel
                await self.android_connect_open(autostart=False)
            elif self._menu_mode == "activities" and self._is_media(self._menu_items[self._menu_sel]["id"]):
                await self._picker_open(self._menu_items[self._menu_sel]["id"])
            elif self._menu_mode == "activities" and self._menu_items[self._menu_sel]["id"] == "juegos":
                self._menu_act_sel = self._menu_sel
                await self.games_open()
            elif self._menu_mode == "activities" and self._menu_items[self._menu_sel]["id"] in ("radio", "navegador"):
                await self._menu_options(self._menu_sel)
            else:
                self._menu_restart_timer()
        elif sub in ("left", "back") and self._menu_mode == "games":
            if self._games_back_closes:
                await self.menu_close()  # se había abierto desde el juego: seguir jugando
            else:
                await self.menu_open(self._menu_act_sel)
        elif sub in ("left", "back") and self._menu_mode == "radio" and self._radio_back_closes:
            await self.menu_close()  # se había abierto desde la Radio (amarillo): seguir escuchando
        elif sub in ("left", "back") and self._menu_mode == "sites":
            if self._sites_back_closes:
                await self.menu_close()  # se había abierto desde el Navegador (amarillo): seguir ahí
            else:
                await self.menu_open(self._menu_act_sel)
        elif sub == "left":
            if self._menu_mode == "folders":
                await self._picker_back()
            elif self._menu_mode in ("sound", "radio"):
                await self.menu_open(self._menu_act_sel)
            elif self._menu_mode == "activities" and self._menu_group:
                await self.menu_open(group=None, select_id="_group:" + self._menu_group)
            else:
                self._menu_restart_timer()
        elif sub == "back":
            if self._menu_mode == "folders":
                await self._picker_back()
            elif self._menu_mode in ("sound", "radio"):
                await self.menu_open(self._menu_act_sel)
            elif self._menu_mode == "activities" and self._menu_group:
                await self.menu_open(group=None, select_id="_group:" + self._menu_group)  # al menú principal
            else:
                await self.menu_close()
        elif sub == "ok":
            await self._menu_choose(self._menu_sel)
        elif sub == "pick" and self._menu_mode == "sites":
            await self._sites_number_key(rest)
        elif sub == "pick" and self._menu_mode == "folders" and await self._picker_number_key(rest):
            pass
        elif sub == "pick" and self._menu_mode == "folders":
            await self._t9_key(rest)  # los demás números filtran (T9); el 0 borra el último
        elif sub == "pick":
            try:
                await self._menu_choose(int(rest) - 1)
            except ValueError:
                log.warning("menu:pick:%s inválido (número de opción)", rest)
        elif sub in ("zoom_in", "zoom_out"):  # Canal ± fuera de un mapa: en una lista, de a una página
            if self._menu_mode == "activities":  # (la lista de actividades es corta: nada)
                self._menu_restart_timer()
            else:
                await self._menu_page(sub)
        else:
            log.warning("menu:%s desconocida (up, down, left, right, ok, back, close, pick:N)", arg)

    # ---------------------------------------------------------------- selector de carpetas (Videos, Fotos)
    def _is_media(self, ident: str) -> bool:
        return isinstance(self.activities.get(ident), activities_mod.MediaActivity)

    def _picker_title(self, act: activities_mod.MediaActivity, path: Path) -> str:
        """«Fotos · En red: fotos-red › 2017 › 07» (las últimas partes, si es muy largo)."""
        if path == activities_mod.videos.FAVORITES_DIR:
            return "★ Favoritos"
        for root in act.roots():
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            parts = list(rel.parts)
            if len(parts) > 3:
                parts = ["…"] + parts[-3:]
            return " › ".join([activities_mod.describe_folder(root), *parts])
        return str(path)

    def _picker_entries(self, ident: str, path: Path | None) -> tuple[str, list[dict]]:
        """Título y opciones del selector (en un hilo aparte: lista carpetas, que pueden estar en la red)."""
        act = self.activities[ident]
        assert isinstance(act, activities_mod.MediaActivity)
        items: list[dict] = []
        if path is None:
            default = act.folder()
            for root in act.roots():
                items.append({"kind": "dir", "path": str(root), "name": activities_mod.describe_folder(root),
                              "icon": "folder", "sub": "predeterminada" if root == default else "",
                              "enabled": True, "current": False})
            if isinstance(act, activities_mod.PhotosActivity) and not act.command and items:
                items.append(_favorites_item(act, Path(items[0]["path"]), everywhere=True))  # las guardadas con 1
            if isinstance(act, activities_mod.VideosActivity) and not act.command and items:
                items.append(_video_favorites_item(act))  # los guardados con 1
            if _resume_on(act) and items:
                found = _in_progress(act, act.roots())
                _add_watching(items, found)
                items[:0] = _continue_items(act, found, CONTINUE_MAX_ROOT)  # todos, el más reciente primero
            return f"{act.name} · elegir carpeta", items
        if path == activities_mod.videos.FAVORITES_DIR and isinstance(act, activities_mod.VideosActivity):
            return f"{act.name} · ★ Favoritos", _video_favorite_items(act)
        pick = act.pick_files and not act.command  # los archivos, para elegir uno (Videos, Música)
        subfolders = activities_mod.list_subfolders(path)
        files = activities_mod.list_media(path, act.exts, limit=None)  # los de acá (sin las subcarpetas)
        if act.play_folder or not pick:
            has = bool(files) or activities_mod.count_media(path, act.exts) > 0  # corta en el primero (con tope)
            items.append({"kind": "play", "path": str(path), "name": act.play_label, "icon": "media-playback-start",
                          "sub": (_contents_text(len(files), len(subfolders), act.unit) or "con sus subcarpetas")
                          if has else act.empty_in_folder, "enabled": has, "current": False})
        if isinstance(act, activities_mod.PhotosActivity) and not act.command and shutil.which("mpv"):
            # Los otros modos. Cuántos hay se sabe si ya se recorrió.
            counts = act.counts(path)
            photos, videos = counts if counts else (None, None)
            if videos is None and activities_mod.count_media(path, activities_mod.VIDEO_EXT) == 0:
                videos = 0  # sin la lista guardada: alcanza con saber si hay alguno (corta en el primero)
            no_videos = videos == 0
            nothing = no_videos and not has
            vunit = ("video", "videos")
            # Al azar si hay fotos o videos en las subcarpetas (como lo decide la presentación al abrir).
            here = len(activities_mod.list_media(path, act.media_exts, None))
            spread = act.shuffle or (photos + videos > here if counts else bool(subfolders))
            order = (activities_mod.photos.ORDER_NAMES[act.order] if act.order  # el elegido con 2
                     else "al azar" if spread else "")
            # Una sola fila; OK pregunta qué ver: solo fotos, fotos y videos o solo videos (resaltado lo último que
            # se eligió).
            names = activities_mod.photos.MODE_NAMES
            first = items[-1]
            first.update(name="▶ Ver esta carpeta", enabled=not nothing,
                         order_fallback="random" if spread else "folder")
            if nothing:
                first["sub"] = "No hay fotos ni videos en esta carpeta"
            else:
                if photos is not None and videos is not None:  # ya se recorrió: con las subcarpetas
                    what = _count_text(photos, videos, act.unit)
                else:  # sin recorrer: las de acá
                    what = _count_text(len(files), max(0, here - len(files)), act.unit)
                if subfolders:
                    what = " · ".join(x for x in (what, _plural(len(subfolders), ("subcarpeta", "subcarpetas"))) if x)
                first["sub"] = " · ".join(x for x in (what, order) if x) + " · OK para elegir: solo fotos, con videos o solo videos"
                kind = act.last_kind()
                pn = photos if photos is not None else len(files)
                vn = videos if videos is not None else max(0, here - len(files))
                counted = photos is not None and videos is not None
                choices = [("photos", has, _plural(pn, act.unit) if counted or pn else "las fotos",
                            act.empty_in_folder),
                           ("mixed", True, _count_text(pn, vn, act.unit) if counted else "las fotos y los videos",
                            ""),
                           ("videos", not no_videos, _plural(vn, ("video", "videos")) if counted or vn else "los videos",
                            "No hay videos en esta carpeta")]
                first["choices"] = [{"mode": None if m == "photos" else m, "name": names[m].capitalize(),
                                     "enabled": ok, "current": m == kind,
                                     "sub": " · ".join(x for x in (what_m, order) if x) if ok else why,
                                     "count": what_m if ok else why}
                                    for m, ok, what_m, why in choices]
        if isinstance(act, activities_mod.PhotosActivity) and path in act.roots():
            today_item = _today_item(act, path)
            if today_item is not None:
                items.append(today_item)
            if not act.command:
                items.append(_favorites_item(act, path))   # las de esta carpeta
                items.append(_filter_item(act, path))   # (texto, personas, fechas y lugar: todo en una pantalla)
                trip_item = _trips_item(act, path)
                if trip_item:
                    items.append(trip_item)
        elif isinstance(act, activities_mod.PhotosActivity) and not act.command:
            favs = act.favorite_files(path)   # en las subcarpetas, solo si hay alguna guardada acá
            if favs:
                items.append(_favorites_item(act, path, files=favs))
        for d in subfolders:
            items.append({"kind": "dir", "path": str(d), "name": d.name, "icon": "folder", "sub": "",
                          "enabled": True, "current": False})
        if pick:
            if _resume_on(act):
                found = _in_progress(act, [path])  # solo los de esta carpeta (y sus subcarpetas)
                _add_watching(items, found)
                items[:0] = _continue_items(act, found)
            items += _file_items(path, act, files[:500])
            if not items:
                items.append({"kind": "empty", "path": str(path), "name": act.empty_in_folder, "icon": "folder",
                              "sub": "Conectá un pendrive o elegí otra carpeta", "enabled": False, "current": False})
        return f"{act.name} · {self._picker_title(act, path)}", items

    async def _picker_show(self, ident: str, path: Path | None, sel: int = 0, came_from: Path | None = None,
                           at_file: str | None = None, note: str = "") -> bool:
        """Muestra una carpeta del selector, parado en `sel` o, si está, en la subcarpeta de la que se vuelve o en el
        archivo `at_file` (las filas «Seguir viendo» de arriba pueden haber cambiado y correr las demás)."""
        if ident == "fotos":   # de Fotos se suele ir a Personas: que ya esté lista
            self.warm_people()
        title, items = await asyncio.to_thread(self._picker_entries, ident, path)
        self._picker_all = items
        if self._menu_mode != "folders" or path != self._picker_path:
            self._picker_t9 = ""  # otra carpeta: el filtro se pierde (se queda solo al volver a mostrar la misma)
        if self._picker_t9 and items:
            shown = t9_filter(items, self._picker_t9)
            if shown:
                items, title = shown, self._t9_title(title, self._picker_t9)
            else:
                self._picker_t9 = ""  # ya no queda nada con ese filtro (se borró algo): sin filtro
        if came_from is not None:
            sel = next((i for i, it in enumerate(items) if it["kind"] == "dir" and it["path"] == str(came_from)), sel)
        if at_file is not None:
            sel = next((i for i, it in enumerate(items)
                        if it["kind"] == "file" and not it.get("direct") and it["path"] == at_file), sel)
        if not items:
            await self.overlay.toast("No hay carpetas configuradas", 3000)
            self._menu_restart_timer()
            return False
        self._menu_mode, self._picker_act, self._picker_path = "folders", ident, path
        self._menu_items, self._menu_sel = items, max(0, min(sel, len(items) - 1))
        self._picker_title_text, self._resume_delete = title, None
        hint = self._picker_hint()
        await self.overlay.show(items, self._menu_sel, title=title,
                                hint=f"{note} · {hint}" if note else hint, numbers=False)
        log.info("Menú: %s", title)
        self._menu_restart_timer()
        return True

    def _picker_hint(self) -> str:
        hint = RESUME_HINT if any(it.get("resume") or it["kind"] == "resume" for it in self._menu_items) else FOLDER_HINT
        if self._picker_act == "videos" and any(it["kind"] == "file" for it in self._menu_items):
            hint += FAV_HINT
        if self._t9_active():
            hint += " · 0 borra una letra"
        elif not self._t9_asking() and len(self._menu_items) > 1:
            hint += T9_HINT
        return hint

    # ---------------------------------------------------------------- filtro T9 (números en las carpetas)
    def _t9_asking(self) -> bool:
        """El «¿Seguir desde…?» de un video o el «¿Qué ver?» de Fotos: ahí los números no filtran."""
        return any(it["kind"] in ("resume", "restart") or it.get("kindask") for it in self._menu_items)

    def _t9_active(self) -> str:
        return "" if self._t9_asking() else self._picker_t9

    @staticmethod
    def _t9_title(title: str, seq: str) -> str:
        return f"{title} · filtro: " + " ".join(T9_KEYS[d] if d in T9_KEYS else d for d in seq)

    async def _t9_key(self, n: str) -> None:
        """Un número en las carpetas: 2–9 suman su letra al filtro (como escribir en un teléfono viejo, una vez por
        letra: «266» encuentra «Amor», «Bonito»…); el 0 borra la última letra. El 1 no hace nada
        (en Videos guarda en Favoritos, ver _picker_number_key)."""
        self._menu_restart_timer()
        if self._t9_asking() or not self._picker_all:
            return
        seq = self._picker_t9
        if n == "0":
            new = seq[:-1]
        elif n in T9_KEYS:
            new = seq + n
        else:
            return
        if new == seq:
            return
        shown = t9_filter(self._picker_all, new)
        if not shown:
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._picker_title_text, numbers=False,
                                    hint=f"Nada con «{T9_KEYS[n]}» después de lo que ya filtraste · "
                                         + self._picker_hint())
            return
        cur = self._menu_items[self._menu_sel] if 0 <= self._menu_sel < len(self._menu_items) else None
        self._picker_t9 = new
        # Se queda en la misma fila si sigue en la lista; si no, en la primera que coincide.
        sel = next((i for i, it in enumerate(shown) if it is cur), 0)
        base = self._picker_title_text.split(" · filtro: ")[0]
        self._menu_items, self._menu_sel = shown, sel
        self._picker_title_text = self._t9_title(base, new) if new else base
        await self.overlay.show(shown, sel, title=self._picker_title_text, numbers=False, hint=self._picker_hint())
        log.info("Menú: filtro T9 «%s» (%d de %d)", new, len(shown), len(self._picker_all))

    async def _picker_number_key(self, n: str) -> bool:
        """Un número en las carpetas de Videos: el 1 (★, como en las otras apps) guarda en Favoritos el video
        resaltado, o lo saca si ya estaba. False si no es para eso (los demás números siguen eligiendo)."""
        act = self.activities.get(self._picker_act)
        if n != "1" or not isinstance(act, activities_mod.VideosActivity) or act.command:
            return False
        item = self._menu_items[self._menu_sel] if 0 <= self._menu_sel < len(self._menu_items) else None
        self._menu_restart_timer()
        if item is None or item["kind"] not in ("file", "resume", "restart"):
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._picker_title_text, numbers=False,
                                    hint="1 guarda en Favoritos un video (esto no es uno) · " + self._picker_hint())
            return True
        path = item["path"]
        added = await asyncio.to_thread(act.toggle_favorite, path)
        if added is None:
            note = "No se pudo guardar la lista de favoritos"
        else:
            note = (f"★ Se guardó «{Path(path).stem}» en Favoritos" if added
                    else f"Se sacó «{Path(path).stem}» de Favoritos")
        if item["kind"] in ("resume", "restart"):  # el «¿Seguir desde…?»: se queda ahí
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._resume_ask_title, numbers=False,
                                    hint=f"{note} · {RESUME_HINT}")
            return True
        await self._picker_show(self._picker_act, self._picker_path, self._menu_sel,
                                at_file=None if item.get("direct") else path, note=note)
        return True

    async def _resume_delete_key(self) -> None:
        """Azul sobre un video que quedó a la mitad (su fila, la de «Seguir viendo» o el «¿Seguir desde…?»): la primera
        vez pregunta; la segunda (enseguida), lo quita de «Seguir viendo» sin abrirlo."""
        item = self._menu_items[self._menu_sel] if 0 <= self._menu_sel < len(self._menu_items) else None
        self._menu_restart_timer()
        asking = item is not None and item["kind"] in ("resume", "restart")  # el «¿Seguir desde…?»
        if item is None or not (asking or (item["kind"] == "file" and item.get("resume"))):
            self._resume_delete = None
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._picker_title_text,
                                    hint="Azul saca de «Seguir viendo» un video que quedó a la mitad (este no)",
                                    numbers=False)
            return
        path = item["path"]
        name = Path(path).stem if asking else item["name"].removeprefix("Seguir viendo: ")
        pending, self._resume_delete = self._resume_delete, None
        if pending is None or pending[0] != path or time.monotonic() - pending[1] > SITES_DELETE_S:
            self._resume_delete = (path, time.monotonic())
            title = self._resume_ask_title if asking else self._picker_title_text
            await self.overlay.show(self._menu_items, self._menu_sel, title=title,
                                    hint=f"Azul otra vez: sacar «{name}» de «Seguir viendo» · otra tecla: no",
                                    numbers=False)
            return
        await asyncio.to_thread(resume.forget, path)
        sel = self._menu_sel
        if asking and self._picker_stack:  # vuelve a la carpeta
            _path, sel = self._picker_stack.pop()
        await self._picker_show(self._picker_act, self._picker_path, sel, at_file=path,
                                note=f"Se sacó «{name}» de «Seguir viendo»")

    async def _picker_open(self, ident: str, at_default: bool = False) -> None:
        """El selector: la lista de carpetas configuradas o, con at_default, directo en la predeterminada (◀ vuelve a
        la lista si hay más de una, o al menú)."""
        self._menu_act_sel = self._menu_sel
        self._picker_stack = []
        self._picker_t9 = ""
        if at_default:
            act = self.activities[ident]
            roots, default = await asyncio.to_thread(lambda: (act.roots(), act.folder()))
            if default is not None:
                if len(roots) > 1:
                    self._picker_stack = [(None, roots.index(default) if default in roots else 0)]
                if await self._picker_show(ident, default):
                    return
                self._picker_stack = []
        await self._picker_show(ident, None)

    async def _picker_enter(self, index: int) -> None:
        item = self._menu_items[index]
        if item.get("kind") == "filter":
            await self.filters_open(Path(item["path"]))
            return
        if item.get("kind") == "dates":
            await self.dates_open(Path(item["path"]))
            return
        if item.get("kind") == "search":
            await self.search_open(Path(item["path"]))
            return
        if item.get("kind") == "photomap":
            await self.photo_map_open(Path(item["path"]))
            return
        if item.get("kind") == "trips":
            await self.trips_open(Path(item["path"]))
            return
        if item.get("kind") == "people":
            await self.people_open(Path(item["path"]))
            return
        if item.get("kind") != "dir":
            self._menu_restart_timer()
            return
        self._picker_stack.append((self._picker_path, index))
        if not await self._picker_show(self._picker_act, Path(item["path"])):
            self._picker_stack.pop()

    async def _picker_back(self) -> None:
        if self._picker_stack:
            came_from = self._picker_path
            path, sel = self._picker_stack.pop()
            await self._picker_show(self._picker_act, path, sel, came_from)
        else:
            await self.menu_open(self._menu_act_sel)

    async def _picker_choose(self, index: int) -> None:
        if index != self._menu_sel:
            self._menu_sel = index
            await self.overlay.select(index)
        item = self._menu_items[index]
        if item.get("kind") == "dir":
            await self._picker_enter(index)
            return
        if item.get("kind") == "filter":
            await self.filters_open(Path(item["path"]))
            return
        if item.get("kind") == "dates":
            await self.dates_open(Path(item["path"]))
            return
        if item.get("kind") == "search":
            await self.search_open(Path(item["path"]))
            return
        if item.get("kind") == "photomap":
            await self.photo_map_open(Path(item["path"]))
            return
        if item.get("kind") == "trips":
            await self.trips_open(Path(item["path"]))
            return
        if item.get("kind") == "people":
            await self.people_open(Path(item["path"]))
            return
        act = self.activities[self._picker_act]
        if not item.get("enabled", True):
            why = item["name"] if item.get("kind") == "empty" else item.get("sub")
            await self.overlay.toast(why or act.unavailable_text(), 2500)
            self._menu_restart_timer()
            return
        if item.get("kind") == "file" and item.get("resume") and not item.get("direct"):
            await self._resume_ask(index, item)  # quedó a la mitad: ¿seguir o desde el principio?
            return
        if item.get("kind") == "order" and isinstance(act, activities_mod.PhotosActivity):
            await self._order_row_ok(act)  # «Orden: …» de ¿Qué ver?: el que sigue
            return
        if item.get("choices"):
            await self._kind_ask(index, item)  # Fotos: ¿solo fotos, fotos y videos o solo videos?
            return
        if item.get("kindask") and isinstance(act, activities_mod.PhotosActivity):
            await asyncio.to_thread(act.set_last_kind, item.get("mode") or "photos")  # resaltado la próxima vez
        if item.get("kind") == "restart":
            await asyncio.to_thread(resume.forget, item["path"])
        log.info("Menú: %s %s", act.name, ("en " if item.get("kind") == "play" else "con ") + item["path"])
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        self._switching = True
        await self.overlay.busy(f"Abriendo {act.name}…")
        self._macro_task = asyncio.create_task(
            self._menu_switch({"id": self._picker_act, "name": act.name, "folder": item["path"],
                               "mode": item.get("mode")}))

    async def _kind_ask(self, index: int, item: dict) -> None:
        """«▶ Ver esta carpeta» de Fotos: elegir solo fotos, fotos y videos o solo videos (◀ o Atrás vuelve)."""
        self._picker_stack.append((self._picker_path, index))
        items = [{"kind": "play", "kindask": True, "path": item["path"], "mode": c["mode"],
                  "name": "▶ " + c["name"], "icon": "media-playback-start", "sub": c.get("count", c["sub"]),
                  "enabled": c["enabled"], "current": False} for c in item["choices"]]
        act = self.activities[self._picker_act]
        if isinstance(act, activities_mod.PhotosActivity):
            items.append(_order_item(act, "mixed", item.get("order_fallback", "")))   # elegir el orden antes
        sel = next((i for i, c in enumerate(item["choices"]) if c["current"] and c["enabled"]),
                   next((i for i, c in enumerate(item["choices"]) if c["enabled"]), 0))
        self._menu_items, self._menu_sel = items, sel
        title = f"{self._picker_title_text} · ¿Qué ver?"
        hint = "▲ ▼ elegir · OK empezar · Atrás volver"
        self._order_view = (title, hint)
        await self.overlay.show(items, sel, title=title, numbers=False, hint=hint)
        log.info("Menú: %s · ¿qué ver?", self._picker_title_text)
        self._menu_restart_timer()

    async def _order_row_ok(self, act: activities_mod.PhotosActivity) -> None:
        """OK sobre «Orden: …» (en ¿Qué ver? o en Buscar y filtrar): pasa al siguiente y se queda en la fila."""
        i = self._menu_sel
        new = await asyncio.to_thread(_order_next, act, self._menu_items[i])
        self._menu_items[i] = new
        log.info("Menú: Fotos · %s", new["name"])
        title, hint = self._order_view
        await self.overlay.show(self._menu_items, i, title=title, numbers=False, hint=hint)
        self._menu_restart_timer()

    async def _resume_ask(self, index: int, item: dict) -> None:
        """Un video que quedó a la mitad: «Seguir desde 1:12:30» o «Desde el principio» (◀ vuelve a la carpeta)."""
        at = fileinfo.duration_text(item["resume"])
        self._picker_stack.append((self._picker_path, index))
        items = [{"kind": "resume", "path": item["path"], "name": f"▶ Seguir desde {at}", "icon": "media-playback-start",
                  "sub": "Donde quedó la última vez", "enabled": True, "current": False},
                 {"kind": "restart", "path": item["path"], "name": "Desde el principio", "icon": "view-refresh",
                  "sub": "Empezar de nuevo", "enabled": True, "current": False}]
        self._menu_items, self._menu_sel = items, 0
        self._resume_ask_title, self._resume_delete = item["name"], None
        await self.overlay.show(items, 0, title=item["name"], hint=RESUME_HINT, numbers=False)
        log.info("Menú: %s quedó en %s", item["name"], at)
        self._menu_restart_timer()

    # ---------------------------------------------------------------- Radio: elegir la emisora
    async def _radio_open(self, from_app: bool = False) -> None:
        """La lista de [apps.radio] stations: resaltada la que suena (o la última que sonó). OK la pone."""
        self._radio_back_closes = from_app
        r = self.activities["radio"]
        assert isinstance(r, activities_mod.RadioActivity)
        playing, state = -1, ""
        if r.running():
            playing, state = await r.current(), await r.playback()
        last = r.last_index()
        items = []
        for i, st in enumerate(r.stations):
            item = {"id": f"_radio{i}", "name": st["name"], "icon": r.icon, "enabled": True,
                    "current": i == playing, "sub": "la última que sonó" if playing < 0 and i == last else ""}
            if i == playing:
                item["badge"] = BACKGROUND_BADGE.get(state, "sonando")
            items.append(item)
        sel = playing if playing >= 0 else last
        self._menu_mode, self._menu_items, self._menu_sel = "radio", items, max(0, min(sel, len(items) - 1))
        await self.overlay.show(items, self._menu_sel, title=r.name, hint=RADIO_HINT, numbers=True)
        log.info("Menú: radios: %s", " · ".join(s["name"] for s in r.stations))
        self._menu_restart_timer()

    async def _radio_choose(self, index: int) -> None:
        if index != self._menu_sel:
            self._menu_sel = index
            await self.overlay.select(index)
        r = self.activities["radio"]
        assert isinstance(r, activities_mod.RadioActivity)
        st = r.stations[index]
        if r.running():
            if await r.current() != index:
                await r.play_station(index)
            elif await r.playback() == "Paused":
                await r.set_pause(False)
            if self.current_app() == "radio":
                log.info("Menú: Radio: %s", st["name"])
                await self.menu_close()
                return
        else:
            r.want_station = index
        log.info("Menú: elijo la Radio: %s", st["name"])
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        self._switching = True
        await self.overlay.busy(f"Abriendo {st['name']}…")
        self._macro_task = asyncio.create_task(self._menu_switch({"id": "radio", "name": r.name}))

    # ---------------------------------------------------------------- Navegador: los sitios guardados
    async def _sites_open(self, from_app: bool = False, sel: int | None = None) -> None:
        """Los sitios guardados en el panel (desde el menú, o con el amarillo desde el Navegador). OK abre; azul
        borra. Con el Navegador abierto, al final: «Guardar esta página» (si no está guardada) y «Escribir una
        dirección»."""
        w = self.activities["navegador"]
        assert isinstance(w, activities_mod.WebActivity)
        cur, title = await w.page_info() if w.running() else ("", "")
        items = []
        for i, b in enumerate(w.bookmarks):
            host = b["url"].split("//", 1)[-1].split("/", 1)[0].removeprefix("www.")
            ico = w.favicon(b["url"])
            items.append({"id": f"_site{i}", "url": b["url"], "name": b["name"], "enabled": True,
                          "icon": str(ico) if ico else "navegador.svg",
                          "sub": host, "current": bool(cur) and cur.rstrip("/").startswith(b["url"].rstrip("/"))})
        save = -1
        if w.running() and activities_mod.navegador.allowed_url(cur) and w.saved_index(cur) < 0:
            save = len(items)
            items.append({"id": "_site_save", "url": cur, "name": "Guardar esta página", "icon": "★",
                          "sub": activities_mod.navegador.site_name(title, cur), "enabled": True, "current": False})
        if w.running():
            items.append({"id": "_site_go", "url": "", "name": "Escribir una dirección o buscar", "icon": "edit-find",
                          "sub": "con los números del control (0 en el Navegador)", "enabled": True, "current": False})
        if sel is None:
            # Desde el Navegador, con una página sin guardar: «Guardar esta página» ya resaltado.
            sel = save if from_app and save >= 0 else next((i for i, it in enumerate(items) if it["current"]), 0)
        sel = max(0, min(sel, len(items) - 1))
        self._sites_back_closes = from_app
        self._sites_delete = None
        self._menu_mode, self._menu_items, self._menu_sel = "sites", items, sel
        await self.overlay.show(items, sel, title=self._sites_title(), hint=SITES_HINT, numbers=False)
        log.info("Menú: sitios: %s", " · ".join(b["name"] for b in w.bookmarks))
        self._menu_restart_timer()

    def _sites_title(self) -> str:
        return f"{self.activities['navegador'].name} · sitios"

    async def _sites_delete_key(self) -> None:
        """Azul sobre un sitio: la primera vez pregunta; la segunda (enseguida), lo borra."""
        item = self._menu_items[self._menu_sel] if 0 <= self._menu_sel < len(self._menu_items) else None
        self._menu_restart_timer()
        if item is None or not str(item["id"]).removeprefix("_site").isdigit():
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._sites_title(),
                                    hint="Azul saca un sitio guardado (este no es uno)", numbers=False)
            return
        index = int(str(item["id"]).removeprefix("_site"))
        pending, self._sites_delete = self._sites_delete, None
        if pending is None or pending[0] != index or time.monotonic() - pending[1] > SITES_DELETE_S:
            self._sites_delete = (index, time.monotonic())
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._sites_title(),
                                    hint=f"Azul otra vez: sacar «{item['name']}» · otra tecla: no", numbers=False)
            return
        await self._sites_remove(index)

    async def _sites_remove(self, index: int) -> None:
        w = self.activities["navegador"]
        assert isinstance(w, activities_mod.WebActivity)
        gone = w.remove_bookmark(index)
        await self._sites_open(from_app=self._sites_back_closes, sel=self._menu_sel)
        if gone is not None:
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._sites_title(),
                                    hint=f"Se sacó «{gone['name']}» · " + SITES_HINT, numbers=False)
            if w.running() and w.on_start_page(await w.current_url()):
                await w.navigate(w.home_url())  # la página de inicio, sin el sitio borrado

    async def _sites_number_key(self, n: str) -> None:
        """Un número en la lista de sitios: el 1 (★, como en las otras apps) saca el sitio resaltado, sin preguntar
        (se vuelve a guardar con 1 en su página), o guarda «Guardar esta página». Los demás no hacen nada."""
        self._sites_delete = None
        item = self._menu_items[self._menu_sel] if 0 <= self._menu_sel < len(self._menu_items) else None
        if n != "1" or item is None:
            self._menu_restart_timer()
            return
        if item["id"] == "_site_save":
            await self._sites_choose(self._menu_sel)
            return
        self._menu_restart_timer()
        if not str(item["id"]).removeprefix("_site").isdigit():
            await self.overlay.show(self._menu_items, self._menu_sel, title=self._sites_title(),
                                    hint="1 saca un sitio guardado (este no es uno) · " + SITES_HINT, numbers=False)
            return
        await self._sites_remove(int(str(item["id"]).removeprefix("_site")))

    async def radio_open_from_app(self) -> None:
        """Amarillo en la Radio: la lista de radios encima; OK cambia, Atrás vuelve a la Radio."""
        r = self.activities.get("radio")
        if self._menu_open or self._switching or not isinstance(r, activities_mod.RadioActivity) or not r.stations:
            return
        self._menu_act_sel = 0
        self._menu_open = True
        await self._radio_open(from_app=True)

    async def sites_open_from_app(self) -> None:
        """Amarillo en el Navegador: la lista de sitios encima de la página; Atrás vuelve a la página."""
        if self._menu_open or self._switching:
            return
        self._menu_act_sel = 0
        self._menu_open = True
        await self._sites_open(from_app=True)

    async def _sites_choose(self, index: int) -> None:
        if index != self._menu_sel:
            self._menu_sel = index
            await self.overlay.select(index)
        w = self.activities["navegador"]
        assert isinstance(w, activities_mod.WebActivity)
        item = self._menu_items[index]
        if item["id"] == "_site_go":
            await self.menu_close()
            await self.a_web("go")
            return
        if item["id"] == "_site_save":
            added = w.add_bookmark(item["url"], item["sub"])
            if added < 0:
                await self.overlay.show(self._menu_items, index, title=self._sites_title(),
                                        hint="No se pudo guardar esta página · " + SITES_HINT, numbers=False)
                return
            await self._sites_open(from_app=self._sites_back_closes, sel=added)
            await self.overlay.show(self._menu_items, added, title=self._sites_title(),
                                    hint=f"Se guardó «{w.bookmarks[added]['name']}» · 1 sacarlo · Atrás volver", numbers=False)
            if w.on_start_page(await w.current_url()):
                await w.navigate(w.home_url())
            return
        if w.running():
            log.info("Menú: Navegador: %s", item["name"])
            await w.navigate(item["url"])
            if self.current_app() == "navegador":
                await self.menu_close()
                return
        else:
            w.want_url = item["url"]
        log.info("Menú: elijo el Navegador en %s", item["name"])
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        self._switching = True
        await self.overlay.busy(f"Abriendo {item['name']}…")
        self._macro_task = asyncio.create_task(self._menu_switch({"id": "navegador", "name": w.name}))

    # ---------------------------------------------------------------- salida de sonido
    # La lista aparece enseguida con lo que ya se conoce (HDMI, Bluetooth emparejados…) y, mientras tanto, se buscan
    # parlantes y auriculares Bluetooth cercanos: los que aparecen se agregan al final, antes de la fila de búsqueda.
    async def _sound_open(self) -> None:
        outs = await asyncio.to_thread(audio.list_outputs)
        if not outs and not self._bt_scan.available():
            await self.overlay.toast("No se encontraron salidas de sonido", 2500)
            self._menu_restart_timer()
            return
        self._sound_outputs = outs
        self._sound_volume = await audio.get_volume()
        self._sound_scanning = self._bt_scan.available()  # la fila dice «Buscando…» desde el primer momento
        await self._sound_render(SOUND_FIRST + next((i for i, o in enumerate(outs) if o.default), 0))
        log.info("Menú: salidas de sonido: %s", " · ".join(("[" + o.name + "]") if o.default else o.name for o in outs))
        self._sound_scan_start()

    def _volume_item(self) -> dict:
        """La fila «Volumen» (la primera de Sonido): con barra; ◀ ▶ lo cambian y OK pone o saca el silencio."""
        level, muted = self._sound_volume
        return {"id": "_vol", "name": "Volumen", "icon": "audio-volume-muted" if muted else "audio-volume-high",
                "sub": "" if level is not None else "Volumen desconocido", "level": level if level is not None else -1,
                "muted": muted, "badge": "en silencio" if muted else "", "enabled": level is not None,
                "current": False}

    async def _volume_change(self, what: str) -> None:
        """◀ ▶ (bajar, subir) u OK (silencio) sobre la fila «Volumen»."""
        await audio.change_volume(what, VOLUME_STEP)
        self._sound_volume = await audio.get_volume()
        level, muted = self._sound_volume
        log.info("Menú: volumen %s", "en silencio" if muted else f"{level} %")
        if self._in_sound():
            self._menu_items[0] = self._volume_item()
            await self.overlay.level(0, self._menu_items[0])
        self._menu_restart_timer()

    def _timer_item(self) -> dict:
        """La fila «Temporizador» (la segunda de Sonido): ◀ ▶ u OK pasan por 15, 30, 45 min, 1 h, 1 h y media,
        al terminar este tema, ninguno."""
        t = self.sleep_timer
        return {"id": "_timer", "name": "Temporizador para apagar", "icon": "temporizador.svg",
                "sub": t.text() + (" · ◀ ▶ cambiarlo" if t.active() else " · ◀ ▶ elegir"), "enabled": True,
                "current": False, **({"badge": "prendido"} if t.active() else {})}

    async def timer_key(self, what: str) -> None:
        """• dos veces seguidas («show»), y cada toque mientras se ve el aviso («step»): el temporizador para apagar,
        en un aviso encima de lo que esté en pantalla (la app no se entera de esas teclas)."""
        if self._menu_open and self._menu_mode == "help":  # el primer toque abrió la Ayuda: se va
            if self._help_from_menu:
                await self.menu_open(self._menu_act_sel)
            else:
                await self.menu_close()
        text, ms = await self.sleep_timer.key_text(what)
        log.info("Temporizador (tecla): %s", text.replace("\n", " · "))
        if self._menu_open:
            if self._in_sound():
                await self._sound_render(1)  # la fila del temporizador, al día
            self._menu_restart_timer()
            await self.overlay.toast(text.replace("\n", " · "), ms)  # en la línea de abajo del menú
        else:
            await self.overlay.toast(text, ms)  # el panel: encima de todo (como la cuenta regresiva del final)

    async def _timer_step(self, delta: int) -> None:
        ok, msg = await self.sleep_timer.step(delta)
        if self._in_sound():
            await self._sound_render(1)
        if not ok:
            await self.overlay.toast(msg, 2000)
        self._menu_restart_timer()

    def _sound_items(self) -> list[dict]:
        icons = {"bluetooth": "bluetooth", "hdmi": "video-display"}
        items = [self._volume_item(), self._timer_item()]
        items += [{"id": f"_out{i}", "name": o.name, "icon": icons.get(o.kind, "audio-speakers"), "sub": o.detail,
                  "enabled": True, "current": o.default} for i, o in enumerate(self._sound_outputs)]
        if self._bt_scan.available():
            if self._sound_scanning:
                items.append({"id": "_scan", "name": "Buscando parlantes y auriculares…", "icon": "bluetooth",
                              "sub": "Ponelos en modo emparejamiento", "enabled": False, "current": False})
            else:
                items.append({"id": "_scan", "name": "Buscar Bluetooth otra vez", "icon": "bluetooth",
                              "sub": "Parlantes y auriculares cercanos", "enabled": True, "current": False})
        return items

    async def _sound_render(self, sel: int) -> None:
        items = self._sound_items()
        sel = max(0, min(sel, len(items) - 1))
        self._menu_mode, self._menu_items, self._menu_sel = "sound", items, sel
        await self.overlay.show(items, sel, title="Sonido", hint=SOUND_HINT, numbers=False)
        self._menu_restart_timer()

    def _sound_scan_start(self) -> None:
        self._sound_scan_stop()
        if self._bt_scan.available():
            self._sound_scan_task = asyncio.get_running_loop().create_task(self._sound_scan_loop())

    def _sound_scan_stop(self) -> None:
        if self._sound_scan_task and not self._sound_scan_task.done():
            self._sound_scan_task.cancel()
        self._sound_scan_task = None

    def _in_sound(self) -> bool:
        return self._menu_open and self._menu_mode == "sound" and not self._switching

    async def _sound_scan_loop(self) -> None:
        self._sound_scanning = True
        try:
            if not await self._bt_scan.start(BT_SCAN_SECONDS):
                return
            deadline = time.monotonic() + BT_SCAN_SECONDS
            while time.monotonic() < deadline and self._bt_scan.running():
                await asyncio.sleep(BT_POLL_SECONDS)
                if not self._in_sound():
                    return
                skip = {o.mac for o in self._sound_outputs if o.mac}
                new = await asyncio.to_thread(audio.bt_nearby_audio, skip)
                if not new or not self._in_sound():
                    continue
                log.info("Bluetooth: encontré %s", ", ".join(o.name for o in new))
                sel = self._menu_sel
                if sel >= SOUND_FIRST + len(self._sound_outputs):  # estaba sobre la fila de búsqueda: que siga ahí
                    sel += len(new)
                self._sound_outputs += new
                await self._sound_render(sel)
        finally:
            current = self._sound_scan_task is asyncio.current_task()
            if current or self._sound_scan_task is None:  # si ya arrancó otra búsqueda, no tocar la suya
                self._sound_scanning = False
                await self._bt_scan.stop()
            if current and self._in_sound():
                await self._sound_render(self._menu_sel)  # la fila pasa a «Buscar Bluetooth otra vez»

    async def _sound_choose(self, index: int) -> None:
        if index != self._menu_sel:
            self._menu_sel = index
            await self.overlay.select(index)
        if index == 0:  # la fila «Volumen»: OK = silencio
            await self._volume_change("mute")
            return
        if index == 1:  # «Temporizador»: OK = la opción siguiente
            await self._timer_step(1)
            return
        index -= SOUND_FIRST
        if index >= len(self._sound_outputs):  # la fila de búsqueda
            if not self._sound_scanning:
                self._sound_scanning = True
                await self._sound_render(SOUND_FIRST + index)
                self._sound_scan_start()
            else:
                self._menu_restart_timer()
            return
        out = self._sound_outputs[index]
        if out.default:
            await self.menu_open(self._menu_act_sel)
            return
        self._sound_scan_stop()  # emparejar y conectar anda mejor sin una búsqueda andando
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        self._switching = True  # conectar un Bluetooth tarda: que ninguna tecla lo corte
        busy = (f"Emparejando {out.name}…" if not out.paired else f"Conectando {out.name}…" if out.sink_id is None
                else f"Cambiando a {out.name}…")
        await self.overlay.busy(busy)
        self._macro_task = asyncio.create_task(self._sound_switch(out))

    async def _sound_switch(self, out: audio.Output) -> None:
        ok, text = False, ""
        try:
            ok, text = await audio.select(out)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("Error cambiando la salida de sonido a %s", out.name)
            text = "No se pudo cambiar la salida de sonido"
        finally:
            self._switching = False
        await self.menu_open(self._menu_act_sel)
        if text:
            await self.overlay.toast(text, 3000 if ok else 4000)

    # ---------------------------------------------------------------- ayuda
    async def help_open(self, from_menu: bool = False) -> None:
        installed = await asyncio.to_thread(
            lambda: {i for i, a in self.activities.items() if a.installed()})
        self._help_pages = help_mod.pages(self.cfg, installed)
        # La de la actividad que está abierta ahora (también con el menú encima); sin ninguna, la del menú.
        ctx = await self.app_context()
        start = "menu" if ctx == "offline" else help_mod.page_for(ctx)
        self._help_idx = next((i for i, (ctx, _t) in enumerate(self._help_pages) if ctx == start), 0)
        self._help_top = 0
        self._help_from_menu = from_menu
        self._menu_mode = "help"
        self._menu_open = True
        await self._help_render()
        log.info("Ayuda: %s", self._help_pages[self._help_idx][1])

    async def _help_render(self) -> None:
        ctx, title = self._help_pages[self._help_idx]
        rows = help_mod.rows(self.cfg, ctx)
        self._help_top = max(0, min(self._help_top, max(0, len(rows) - 10)))
        page = f"{self._help_idx + 1} / {len(self._help_pages)}"
        await self.overlay.help(f"Ayuda · {title}", rows, self._help_top, page, HELP_HINT)
        self._menu_restart_timer()

    def _maint_enter(self) -> None:
        """Se abre Avisos o Configuración: recordar en qué pantalla del menú se estaba, para que Atrás vuelva a esa
        misma. De una a la otra no cuenta: Atrás vuelve a la de antes de las dos."""
        if self._menu_mode in MAINT_MODES:
            return
        hint = None   # (el «Azul otra vez para sacar…» ya no vale al volver)
        if self._resume_delete is not None:
            hint = self._picker_hint()
        elif self._sites_delete is not None:
            hint = SITES_HINT
        self._resume_delete = self._sites_delete = None
        self._maint_from = {"mode": self._menu_mode, "items": self._menu_items, "sel": self._menu_sel,
                            "page": self.overlay.page(), "hint": hint}
        self._sound_scan_stop()   # (al volver a Sonido o a Android se busca otra vez)
        self._android_stop()

    async def _maint_back(self) -> None:
        """Atrás en Avisos o Configuración: a la pantalla de la que se abrieron, como estaba."""
        was = self._maint_from
        mode = was["mode"]
        if mode == "help":
            self._menu_mode = "help"
            await self._help_render()
        elif mode == "activities" or not was["page"]:
            await self.menu_open(was["sel"] if mode == "activities" else self._menu_act_sel)
        elif mode == "sound":
            await self._sound_open()
        elif mode.startswith("android"):
            self._menu_mode = mode   # (que Atrás siga volviendo a donde volvía)
            await self.android_connect_open(autostart=False)
        else:
            self._menu_mode, self._menu_items, self._menu_sel = mode, was["items"], was["sel"]
            await self.overlay.page_again(was["page"], was["sel"], was["hint"])
            self._menu_restart_timer()

    async def _help_key(self, sub: str) -> None:
        if sub in ("left", "right"):
            n = len(self._help_pages)
            self._help_idx = (self._help_idx + (1 if sub == "right" else -1)) % n
            self._help_top = 0
            await self._help_render()
        elif sub in ("up", "down"):
            self._help_top += 1 if sub == "down" else -1
            self._help_top = max(0, self._help_top)
            await self._help_render()
        elif sub in ("ok", "back", "", "next", "help", "close"):
            if self._help_from_menu and sub != "close":
                await self.menu_open(self._menu_act_sel)
            else:
                await self.menu_close()
        else:
            self._menu_restart_timer()

    # ---------------------------------------------------------------- mapa de la foto (verde en Fotos)
    async def map_open(self, fotos: activities_mod.PhotosActivity, path: str, gps: tuple[float, float]) -> None:
        """Dónde se sacó la foto: el mapa en el panel (la presentación se pausa; Atrás la sigue)."""
        resume = not fotos.paused
        if resume:
            await fotos.toggle_pause()
        self._map = {"path": path, "lat": gps[0], "lon": gps[1], "zoom": photomap.START_ZOOM, "resume": resume,
                     "n": 0, "date": await asyncio.to_thread(photodates.photo_date, path),
                     "where": fotos.describe_photo({"path": path}).split("\n")[0]}
        self._menu_mode, self._menu_open = "map", True
        await self.overlay.busy("Buscando el mapa…")
        await self._map_render()

    async def _map_render(self) -> None:
        m = self._map
        m["n"] += 1
        out = LOG_DIR / f"mapa-foto-{m['n'] % 2}.png"  # dos nombres: el panel siempre lee la imagen nueva
        maker = photomap.MapMaker(tiles=str(self.activities["fotos"].cfg.get("map_tiles") or photomap.TILES))
        try:
            await asyncio.to_thread(maker.render, m["lat"], m["lon"], m["zoom"], out)
        except Exception:  # noqa: BLE001
            log.exception("Mapa: no pude armarlo")
            await self.menu_close()
            await self.overlay.toast("No se pudo armar el mapa", 3000)
            return
        if self._menu_mode != "map":  # se cerró mientras se armaba
            return
        d = m["date"]
        lines = [f"Sacada el {int(d[6:8])} de {photodates.MONTHS[int(d[4:6]) - 1]} de {d[:4]}" if d else "",
                 m["where"], f"{abs(m['lat']):.5f}° {'S' if m['lat'] < 0 else 'N'} · "
                 f"{abs(m['lon']):.5f}° {'O' if m['lon'] < 0 else 'E'}",
                 f"Zoom {m['zoom']} de {photomap.MAX_ZOOM}"]
        status = "Sin conexión: faltan partes del mapa" if maker.failed else ""
        await self.overlay.image(f"Dónde se sacó · {Path(m['path']).name}", str(out), [x for x in lines if x],
                                 status=status, hint=MAP_HINT, size=MAP_SIZE)
        self._menu_restart_timer()

    async def _map_key(self, sub: str) -> None:
        m = self._map
        zoom = m["zoom"] + {"up": 1, "ok": 1, "right": 1, "zoom_in": 1, "down": -1, "left": -1,
                            "zoom_out": -1}.get(sub, 0)
        if sub in ("back", "close", "", "next", "toggle"):
            await self.menu_close()
            return
        zoom = max(photomap.MIN_ZOOM, min(photomap.MAX_ZOOM, zoom))
        if zoom != m["zoom"]:
            m["zoom"] = zoom
            await self._map_render()
        else:
            self._menu_restart_timer()

    # ---------------------------------------------------------------- «Por fecha» (Fotos): desde y hasta
    async def dates_open(self, root: Path, fotos: activities_mod.PhotosActivity | None = None,
                         base: activities_mod.photos.Filter | None = None) -> None:
        """El selector de fechas: desde (día, mes y año) y, si se quiere, hasta. Desde Carpetas ▸ «Por fecha» o, con
        `fotos` (3 mientras se mira), sobre la presentación (que se pausa; Atrás la sigue)."""
        act = self.activities["fotos"]
        assert isinstance(act, activities_mod.PhotosActivity)
        years = await asyncio.to_thread(act.date_years, root)
        if years is not None:   # hasta hoy, como mucho (una foto con la fecha mal puesta no lleva al futuro)
            this_year = datetime.date.today().year
            years = (min(years[0], this_year), min(years[1], this_year))
        if years is None:
            buckets = await asyncio.to_thread(act.date_buckets, root)
            await self.overlay.toast("Todavía no se recorrió esta carpeta: abrí la presentación una vez"
                                     if buckets is None else "No se encontraron fechas en estas fotos", 3000)
            self._menu_restart_timer()
            return
        old = self._dates if self._dates.get("root") == root else {}
        start, end = old.get("start"), old.get("end")
        d1, d2 = old.get("d1r", 0), old.get("d2r", 0)
        if fotos is not None:
            dm = activities_mod.photos.parse_filter(fotos.mode)
            if dm and dm.dated:
                start, end, d1, d2 = dm.start, dm.end, dm.d1, dm.d2  # lo que se está mirando
            else:  # la fecha de la foto que se ve
                info = await fotos.photo_info()
                full = await asyncio.to_thread(photodates.dates().date_of, info["path"]) if info else None
                parts = photodates.date_parts(info["path"], full) if info else None
                if parts and not parts[3]:
                    start, end = (parts[0], parts[1] or 1), (parts[0], parts[1] or 12)
                    d1 = d2 = 0
        if base is not None and base.dated:   # desde la pantalla de filtros: las fechas que ya tiene
            start, end, d1, d2 = base.start, base.end, base.d1, base.d2
        if start is None:
            start, end, d1, d2 = (years[1], 1), (years[1], 12), 0, 0
        m1 = start[1] if d1 or not (start[1] == 1 and end[1] == 12) else 0
        st = {"root": root, "years": years, "field": DATE_MONTH1, "typed": "", "resume": False,
              "over_show": fotos is not None, "y1": start[0], "m1": m1, "d1": d1 if m1 else 0, "y2": None, "m2": 0,
              "d2": 0}
        if end != (st["y1"], st["m1"] or 12) or d2 != st["d1"]:  # no es solo ese día, mes o año: con «hasta»
            st["y2"] = end[0]
            st["m2"] = end[1] if d2 or end[1] != 12 else 0
            st["d2"] = d2 if st["m2"] else 0
        if fotos is not None:  # lo que se estaba mirando (lo buscado, solo videos…) sigue igual con otras fechas
            flt = activities_mod.photos.parse_filter(fotos.mode)
            st["base"] = fotos.base_filter()  # lo demás del filtro (texto, lugar…) queda
            st["kind"] = st["base"].kind
            st["q"] = st["base"].q
            st["had_dates"] = bool(flt and (flt.dated or flt.days))
            st["resume"] = not fotos.paused
            if st["resume"]:
                await fotos.toggle_pause()
        if base is not None:  # desde la pantalla de filtros: con lo demás que tiene elegido
            st.update(kind=base.kind, base=base, q=base.q, had_dates=bool(base.dated or base.days))
        self._dates = st
        self._menu_mode, self._menu_open = "dates", True
        await self._dates_render()
        log.info("Menú: Fotos · Por fecha")

    @staticmethod
    def _dates_range(st: dict) -> tuple[tuple[int, int], tuple[int, int], int, int]:
        """((año, mes), (año, mes), día, día) de lo elegido: sin «hasta», solo ese día, mes o año (día 0: el mes
        entero; «todo el año»: sin día)."""
        start, d1 = (st["y1"], st["m1"] or 1), st["d1"] if st["m1"] else 0
        if st["y2"] is None:
            return start, (st["y1"], st["m1"] or 12), d1, d1
        return start, (st["y2"], st["m2"] or 12), d1, st["d2"] if st["m2"] else 0

    async def _dates_render(self, note: str = "") -> None:
        st = self._dates
        months = photodates.MONTHS
        lo, hi = st["years"]

        def month(m: int, first: bool) -> str:
            return months[m - 1] if m else ("todo el año" if first or st["y2"] is not None else "—")

        def cell(value: str, prev: str = "", nxt: str = "", off: bool = False) -> dict:
            return {"value": value, "prev": prev, "next": nxt, "off": off}

        typed, f = st["typed"], st["field"]

        def typing(field: int, n: int) -> str:
            return (typed + "_" * (n - len(typed))) if typed and f == field else ""
        y1 = typing(DATE_YEAR1, 4) or str(st["y1"])
        y2 = typing(DATE_YEAR2, 4) or (str(st["y2"]) if st["y2"] is not None else "—")
        m_prev = lambda m, y: month((m - 1) % (_max_month(y) + 1), True)   # noqa: E731
        m_next = lambda m, y: month((m + 1) % (_max_month(y) + 1), True)   # noqa: E731

        def day_cell(field: int, d: int, y: int | None, m: int) -> dict:
            if y is None or not m:   # sin «hasta», o «todo el año»: no hay día que elegir
                return cell("—", off=True)
            # (en «hasta», solo desde el día de «desde»)
            vals = _d2_values(st) if field == DATE_DAY2 else [0] + list(range(1, _max_day(y, m) + 1))
            name = lambda x: str(x) if x else "todo el mes"   # noqa: E731
            return cell(typing(field, 2) or name(d), name(_step(vals, d, -1)), name(_step(vals, d, 1)))
        fields = [
            day_cell(DATE_DAY1, st["d1"], st["y1"], st["m1"]),
            cell(month(st["m1"], True), m_prev(st["m1"], st["y1"]), m_next(st["m1"], st["y1"])),
            cell(y1, str(st["y1"] - 1) if st["y1"] > lo else "", str(st["y1"] + 1) if st["y1"] < hi else ""),
            day_cell(DATE_DAY2, st["d2"], st["y2"], st["m2"]),
            cell(month(st["m2"], False) if st["y2"] is not None else "—", "", "", off=st["y2"] is None),
            cell(y2, str(st["y2"] - 1) if st["y2"] is not None and st["y2"] > st["y1"] else
                 ("—" if st["y2"] is not None else ""),
                 str((st["y2"] or st["y1"] - 1) + 1) if (st["y2"] or 0) < hi else "", off=st["y2"] is None),
        ]
        if st["y2"] is not None:
            vals = _m2_values(st)   # (solo desde el mes de «desde»)
            fields[DATE_MONTH2]["prev"], fields[DATE_MONTH2]["next"] = (month(_step(vals, st["m2"], -1), False),
                                                                          month(_step(vals, st["m2"], 1), False))
        for c, cap in zip(fields, ("día", "mes", "año") * 2):
            c["cap"] = cap
        act = self.activities["fotos"]
        st["start"], st["end"], st["d1r"], st["d2r"] = self._dates_range(st)  # lo elegido: queda para la próxima vez
        what, count, total = await asyncio.to_thread(dates_summary, act, st["root"], st["start"], st["end"],
                                                     st.get("kind", "mixed"), st["d1r"], st["d2r"])
        st["total"] = total
        base = st.get("base")
        others = base.replace(start=None, end=None, days=None, trip="").parts_text(kind=False) if base else []
        if others and total:
            count = f"{count} · y además: {' · '.join(others)}"
        hint = "◀ ▶ elegir · ▲ ▼ cambiar · números: el día o el año · OK ver"
        hint += " · Azul sacar las fechas" if self._dates_can_clear() else " · Atrás volver"
        title = f"Fotos · {activities_mod.photos.DATES_DIR}" + (f" · con {' · '.join(others)}" if others else "")
        await self.overlay.dates(title, fields, st["field"], what, count, note or hint, bool(total), bool(note))
        self._menu_restart_timer()

    def _dates_fix(self) -> None:
        """Que «hasta» no quede antes de «desde», y que los días existan en su mes (sin mes, sin día)."""
        st = self._dates
        if st["y2"] is not None:
            if st["y2"] < st["y1"]:
                st["y2"] = st["y1"]
            if st["y2"] == st["y1"] and st["m1"] and st["m2"] and st["m2"] < st["m1"]:
                st["m2"] = st["m1"]
            if (st["y2"], st["m2"]) == (st["y1"], st["m1"]) and st["m1"] and st["d1"] and st["d2"] and st["d2"] < st["d1"]:
                st["d2"] = st["d1"]
        for d, y, m in (("d1", "y1", "m1"), ("d2", "y2", "m2")):   # y nada después de hoy
            if st[y] is not None:
                st[m] = min(st[m], _max_month(st[y]))
            st[d] = min(st[d], _max_day(st[y], st[m])) if st[y] is not None and st[m] else 0

    def _dates_can_clear(self) -> bool:
        """Azul saca las fechas: sobre una presentación con fechas o con una búsqueda (queda la búsqueda sola)."""
        st = self._dates
        return bool(st.get("over_show") and st.get("base") is not None and not st["base"].empty)

    async def _dates_key(self, sub: str, rest: str = "") -> None:
        st = self._dates
        if sub == "delete":
            if not self._dates_can_clear():
                self._menu_restart_timer()
                return
            rest = st["base"].replace(start=None, end=None, days=None, trip="")  # sin fechas: lo demás, o todo
            await self._fotos_reopen(str(st["root"]), self._filter_mode(rest), "Sin fechas…")
            return
        lo, hi = st["years"]
        f = st["field"]
        note = ""
        if sub == "pick" and rest.isdigit():
            if f == DATE_GO:   # sobre «▶ Ver»: el año de «desde»
                st["field"], st["typed"] = DATE_YEAR1, ""
            f = st["field"]
            if f in (DATE_DAY1, DATE_DAY2):   # el día: dos cifras (o una que ya no puede seguir: 4 a 9)
                y, m = (st["y1"], st["m1"]) if f == DATE_DAY1 else (st["y2"], st["m2"])
                if y is None or not m:
                    await self._dates_render("Para elegir el día, primero elegí el mes")
                    return
                st["typed"] = (st["typed"] + rest)[-2:]
                if len(st["typed"]) == 2 or int(st["typed"]) > 3:
                    d = int(st["typed"])
                    st["typed"] = ""
                    n = _max_day(y, m)
                    if not 1 <= d <= n:
                        note = (f"{photodates.MONTHS[m - 1].capitalize()} tiene {n} días" if n == _month_days(y, m)
                                else "Como mucho, hoy")
                        d = max(1, min(n, d))
                    st["d1" if f == DATE_DAY1 else "d2"] = d
                    self._dates_fix()
                await self._dates_render(note)
                return
            st["typed"] = (st["typed"] + rest)[-4:]   # en el mes o el año: el año de ese lado
            if len(st["typed"]) == 4:
                y = int(st["typed"])
                st["typed"] = ""
                if not lo <= y <= hi:
                    note = f"Hay fotos de {lo} a {hi}"
                    y = max(lo, min(hi, y))
                if f < DATE_DAY2:
                    st["y1"] = y
                else:
                    st["y2"] = max(y, st["y1"])
                self._dates_fix()
            await self._dates_render(note)
            return
        if st["typed"] and sub not in ("ok",):
            st["typed"] = ""  # a medio escribir: otra tecla lo descarta
        if sub in ("left", "right"):
            st["field"] = max(0, min(DATE_GO, f + (1 if sub == "right" else -1)))
            if sub == "left" and f == 0:
                await self._dates_back()
                return
        elif sub in ("up", "down") and f < DATE_GO:
            d = 1 if sub == "up" else -1
            if f in (DATE_DAY1, DATE_DAY2):
                if f == DATE_DAY2 and st["y2"] is None:   # «hasta» empieza en el mismo mes que «desde»
                    st["y2"], st["m2"], st["d2"] = st["y1"], st["m1"], st["d1"]
                y, m, key = (st["y1"], st["m1"], "d1") if f == DATE_DAY1 else (st["y2"], st["m2"], "d2")
                if not m:
                    note = "Para elegir el día, primero elegí el mes"
                elif f == DATE_DAY2:   # «hasta»: no antes del día de «desde»
                    st[key] = _step(_d2_values(st), st[key], d)
                else:
                    st[key] = (st[key] + d) % (_max_day(y, m) + 1)   # 0 = todo el mes (y hasta hoy)
            elif f == DATE_MONTH1:
                st["m1"] = (st["m1"] + d) % (_max_month(st["y1"]) + 1)
            elif f == DATE_YEAR1:
                st["y1"] = max(lo, min(hi, st["y1"] + d))
            elif f == DATE_MONTH2:
                if st["y2"] is None:
                    st["y2"], st["m2"] = st["y1"], 0
                st["m2"] = _step(_m2_values(st), st["m2"], d)   # no antes del mes de «desde»
            else:
                if st["y2"] is None:
                    st["y2"] = st["y1"] if d > 0 else None
                elif st["y2"] + d < st["y1"]:
                    st["y2"], st["m2"], st["d2"] = None, 0, 0  # más atrás que «desde»: sin «hasta»
                else:
                    st["y2"] = min(hi, st["y2"] + d)
            self._dates_fix()
        elif sub == "ok":
            await self._dates_go()
            return
        elif sub in ("back", "close", "", "next", "toggle"):
            if sub == "close":
                await self.menu_close()
            else:
                await self._dates_back()
            return
        await self._dates_render(note)

    async def _dates_back(self) -> None:
        if await self._filters_back():
            return
        if self._dates.get("over_show"):
            await self.menu_close()  # sobre la presentación: sigue (si se había pausado)
            return
        await self._picker_show("fotos", self._picker_path, self._menu_sel)  # a Carpetas, en «Por fecha»

    async def _dates_go(self) -> None:
        st = self._dates
        if st["typed"]:
            st["typed"] = ""
        if not st.get("total"):
            await self._dates_render("No hay fotos de esas fechas: cambialas con ▲ ▼")
            return
        start, end, d1, d2 = self._dates_range(st)
        base = st.get("base") or activities_mod.photos.Filter(st.get("kind", "mixed"))
        mode = base.replace(start=start, end=end, d1=d1, d2=d2, days=None, trip="").mode()  # fechas nuevas, lo demás igual
        log.info("Menú: Fotos de %s", activities_mod.photos.mode_name(mode))
        await self._fotos_reopen(str(st["root"]), mode, f"Buscando «{st['q']}»…" if st.get("q") else "Abriendo Fotos…")

    @staticmethod
    def _filter_mode(flt) -> str:
        """El modo de un filtro; si ya no filtra nada, solo qué se ve (toda la carpeta)."""
        return flt.kind if flt.empty else flt.mode()

    async def _fotos_reopen(self, folder: str, mode: str, busy: str, ask: bool = True) -> None:
        """Abre Fotos de nuevo con otro filtro (desde el selector de fechas o el de buscar). Si se eligió desde la
        pantalla de filtros (un elector abierto desde ella), no abre nada: vuelve a ella con eso cambiado. Antes
        pregunta qué ver (solo fotos, fotos y videos o solo videos: _play_kind_ask), salvo con ask=False."""
        if self._filters.get("child") and self._menu_mode != "filters":
            await self._filters_child_done(mode)
            return
        if ask and await self._play_kind_ask(folder, mode, busy):
            return
        act = self.activities["fotos"]
        if self._menu_timer:
            self._menu_timer.cancel()
            self._menu_timer = None
        for st_ in (self._dates, self._search, self._pmap_info, self._trips, self._people, self._faces, self._filters):
            st_["resume"] = False  # otra presentación: no hay que seguir la de antes
        self._switching = True
        await self.overlay.busy(busy)
        self._macro_task = asyncio.create_task(
            self._menu_switch({"id": "fotos", "name": act.name, "folder": folder, "mode": mode}))

    # ---------------------------------------------------------------- ¿qué ver? (antes de cualquier ▶ de Fotos)
    async def _play_kind_ask(self, folder: str, mode: str, busy: str) -> bool:
        """«¿Qué ver?»: solo fotos, fotos y videos o solo videos, con cuántas hay de cada una (sin texto buscado:
        con texto no se cuentan, tardaría), la de la última vez marcada. Atrás vuelve a la pantalla de antes. False si
        no hace falta preguntar: ya se eligió solo fotos o solo videos (pregunta sin nada elegido o con «fotos y
        videos»), no es un modo de los que se filtran así, o hay de una sola clase: se abre directo."""
        P = activities_mod.photos
        act = self.activities["fotos"]
        flt = P.parse_filter(mode) or (P.Filter(mode) if mode in P.MODES else None)
        if flt is None or flt.kind != "mixed" or not isinstance(act, activities_mod.PhotosActivity) or act.command:
            return False
        counts: tuple[int, int] | None = None
        if not flt.q:
            await self.overlay.busy("Contando…")
            if flt.empty:
                files = await asyncio.to_thread(act.mode_files, Path(folder), "mixed")
            else:
                files = await act.filter_files(Path(folder), flt.replace(kind="mixed"))
            if files is not None:
                v = sum(1 for f in files if P.is_video(f))
                counts = (len(files) - v, v)
                if not (counts[0] and counts[1]):
                    return False   # de una sola clase (o nada: lo dice al abrir): no hay qué elegir
        pn, vn = counts if counts else (None, None)
        subs = {"photos": _plural(pn, act.unit) if counts else "",
                "mixed": _count_text(pn, vn, act.unit) if counts else "",
                "videos": _plural(vn, ("video", "videos")) if counts else ""}
        items = [{"kind": "play", "path": folder, "icon": "media-playback-start", "enabled": True,
                  "name": "▶ " + P.MODE_NAMES[m][:1].upper() + P.MODE_NAMES[m][1:], "sub": subs[m],
                  "playkind": m} for m in P.MODES]
        items.append(_order_item(act, mode))   # elegir el orden antes de empezar
        self._playask = {"folder": folder, "mode": mode, "busy": busy, "prev": self._menu_mode}
        self._menu_mode = "playkind"
        last = await asyncio.to_thread(act.last_kind)   # la de la última vez, marcada
        sel = P.MODES.index(last) if last in P.MODES else 1
        self._menu_items, self._menu_sel = items, sel
        what = flt.replace(kind="mixed").name() if not flt.empty else "toda la carpeta"
        self._order_view = (f"Fotos · {what} · ¿Qué ver?", "▲ ▼ elegir · OK empezar · Atrás volver")
        await self.overlay.show(items, sel, title=self._order_view[0], numbers=False, hint=self._order_view[1])
        log.info("Menú: Fotos · ¿qué ver? (%s)", what)
        self._menu_restart_timer()
        return True

    async def _playkind_key(self, sub: str) -> None:
        pa = self._playask
        items = self._menu_items
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        if sub in ("up", "previous", "prev", "down"):
            self._menu_sel = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
            await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub == "ok" and item.get("kind") == "order":
            await self._order_row_ok(self.activities["fotos"])
        elif sub == "ok" and item.get("playkind"):
            P = activities_mod.photos
            kind = item["playkind"]
            mode = kind if pa["mode"] in P.MODES else P.with_kind(pa["mode"], kind)
            await asyncio.to_thread(self.activities["fotos"].set_last_kind, kind)   # (marcada la próxima vez)
            self._menu_mode = pa["prev"]
            await self._fotos_reopen(pa["folder"], mode, pa["busy"], ask=False)
        elif sub == "close":
            self._menu_mode = pa["prev"]   # (para que siga la presentación que estaba en pausa)
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            await self._playkind_back()
        else:
            self._menu_restart_timer()

    async def _playkind_back(self) -> None:
        """Atrás en «¿Qué ver?»: la pantalla de donde se vino, como estaba."""
        prev = self._playask["prev"]
        self._menu_mode = prev
        act = self.activities["fotos"]
        if prev == "trips":
            entries = await asyncio.to_thread(act.trip_list, self._trips["root"])
            await self._trips_render(act, entries)
            return
        again = {"dates": self._dates_render, "search": self._search_render, "people": self._people_render,
                 "photomap": self._pmap_render, "facename": self._facename_render, "faces": self._faces_render,
                 "filters": self._filters_render}.get(prev)
        if again is not None:
            await again()
        else:
            await self.menu_close()

    # ---------------------------------------------------------------- los viajes
    async def trips_open(self, root: Path, fotos: activities_mod.PhotosActivity | None = None,
                         base_flt: activities_mod.photos.Filter | None = None) -> None:
        """Los viajes armados solos (ver apps/trips.py), del más nuevo al más viejo: OK mira las fotos de esos días.
        Desde Carpetas ▸ «Viajes» o, con `fotos` (7 mientras se mira), sobre la presentación: lo buscado y qué se ve
        siguen igual (el viaje reemplaza las fechas y el lugar)."""
        act = self.activities["fotos"]
        assert isinstance(act, activities_mod.PhotosActivity)
        P = activities_mod.photos
        base = P.Filter()
        st = {"root": root, "resume": False, "over_show": fotos is not None, "sel": 0}
        if fotos is not None:
            base = fotos.base_filter()
            st["resume"] = not fotos.paused
            if st["resume"]:
                await fotos.toggle_pause()
        if base_flt is not None:  # desde la pantalla de filtros
            base = base_flt
        st["base"] = base
        self._trips = st
        self._menu_mode, self._menu_open = "trips", True
        await self.overlay.busy("Buscando los viajes…")
        entries = await asyncio.to_thread(act.trip_list, root)
        if self._menu_mode != "trips" or self._trips is not st:
            return
        await self._trips_render(act, entries)

    async def _trips_render(self, act: activities_mod.PhotosActivity, entries: list[dict]) -> None:
        st = self._trips
        root, base = st["root"], st["base"]
        rows, hidden = split_hidden(act, trip_rows(act, entries))
        items: list[dict] = []
        if base.days:  # sobre un viaje: sacarlo
            items.append({"kind": "play", "path": str(root), "name": f"✕ Sin el viaje ({base.trip or 'estos días'})",
                          "icon": "viajes.svg", "enabled": True, "current": False, "clear": True,
                          "sub": "Volver a " + (base.replace(days=None, trip="").name() if not base.replace(
                              days=None, trip="").empty else "toda la carpeta")})
        done, total = await asyncio.to_thread(lambda: photoplaces.places().coverage(act.mode_files(root, "mixed")))
        reading = "" if done >= total else f" · todavía se está leyendo dónde se sacó cada foto ({100 * done // max(1, total)} %)"
        for place, n in hidden:  # lo oculto, arriba de todo: OK lo vuelve a mostrar
            items.append({"kind": "play", "path": str(root), "name": f"Mostrar otra vez: {place}", "icon": "viajes.svg",
                          "enabled": True, "current": False, "unhide": place,
                          "sub": f"Oculto ({_trips_word(n)}) · OK para volver a mostrarlo"})
        for r in rows:
            items.append({"kind": "play", "path": str(root), "name": r["name"], "sub": r["sub"],
                          "icon": "viajes.svg", "enabled": True, "current": base.days == (r["first"], r["last"]),
                          "trip": r})
        if not rows and hidden:
            items.append({"kind": "empty", "path": str(root), "name": "Todos los viajes están ocultos",
                          "icon": "viajes.svg", "enabled": False, "current": False, "sub": "Arriba se vuelven a mostrar"})
        elif not rows:
            items.append({"kind": "empty", "path": str(root), "name": "Todavía no se encontraron viajes", "icon": "viajes.svg",
                          "enabled": False, "current": False,
                          "sub": "Hacen falta fotos con GPS y con fecha lejos de casa" + reading})
        st["items"] = items
        # resaltado: el viaje en el que se estaba (después de ocultar o mostrar), si no el primero (o «✕ Sin el viaje»)
        trip_at = [i for i, it in enumerate(items) if it.get("trip")]
        keep = st.pop("keep_trip", None)
        sel = 0 if (keep is None and base.days) or not trip_at else trip_at[min(keep or 0, len(trip_at) - 1)]
        self._menu_items, self._menu_sel = items, sel
        ocultos = f" · {len(hidden)} lugar{'es' if len(hidden) != 1 else ''} oculto{'s' if len(hidden) != 1 else ''}" if hidden else ""
        title = f"Fotos · Viajes ({len(rows)})" + ocultos + (f" · con {' · '.join(base.parts_text(kind=True))}"
                                                            if base.q or base.kind != "mixed" else "")
        hint = "▲ ▼ elegir · OK ver las fotos de esos días" + (" · Azul ocultar ese lugar" if rows else "")
        await self.overlay.show(items, sel, title=title, numbers=False, hint=hint + " · Atrás volver" + reading)
        self._menu_restart_timer()
        log.info("Menú: Fotos · Viajes (%d)", len(rows))

    async def _trips_key(self, sub: str, rest: str = "") -> None:
        st = self._trips
        items = st.get("items") or []
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        if sub == "delete" and item.get("trip") and item["trip"].get("place"):  # Azul: ocultar todos los de ese lugar
            act = self.activities["fotos"]
            place = item["trip"]["place"]
            if await asyncio.to_thread(act.set_place_hidden, place, True):
                await self._trips_refresh(f"Se ocultaron los viajes a {place} (arriba se pueden volver a mostrar)")
            else:
                await self.overlay.toast("No se pudo ocultar", 3000)
            return
        if sub == "ok" and item.get("unhide"):
            act = self.activities["fotos"]
            if await asyncio.to_thread(act.set_place_hidden, item["unhide"], False):
                await self._trips_refresh(f"Se volvieron a mostrar los viajes a {item['unhide']}")
            else:
                await self.overlay.toast("No se pudo mostrar otra vez", 3000)
            return
        if sub in ("zoom_in", "zoom_out"):
            await self._menu_page(sub)
        elif sub in ("up", "previous", "prev", "down"):
            if items:
                self._menu_sel = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub == "ok":
            item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
            base = st["base"]
            if item.get("clear"):
                await self._fotos_reopen(str(st["root"]), self._filter_mode(base.replace(days=None, trip="")),
                                         "Sin el viaje…")
            elif item.get("trip"):
                r = item["trip"]
                flt = base.replace(start=None, end=None, near=None, where="", days=(r["first"], r["last"]),
                                   trip=r["title"])
                log.info("Menú: Fotos, viaje %s", r["title"])
                await self._fotos_reopen(str(st["root"]), flt.mode(), f"Abriendo {r['title']}…")
            else:
                self._menu_restart_timer()
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            if await self._filters_back():
                return
            if st.get("over_show"):
                await self.menu_close()
            else:
                await self._picker_show("fotos", self._picker_path, self._menu_act_sel_kind("trips"))
        else:
            self._menu_restart_timer()

    async def _trips_refresh(self, msg: str) -> None:
        """La lista otra vez (después de ocultar o mostrar un lugar), cerca de donde estaba, con un aviso."""
        st = self._trips
        act = self.activities["fotos"]
        entries = await asyncio.to_thread(act.trip_list, st["root"])  # ya armada: no tarda
        if self._menu_mode != "trips" or self._trips is not st:
            return
        items = st.get("items") or []
        st["keep_trip"] = sum(1 for it in items[:self._menu_sel] if it.get("trip"))
        await self._trips_render(act, entries)
        await self.overlay.toast(msg, 3500)

    # ---------------------------------------------------------------- las personas
    def warm_people(self) -> None:
        """De fondo, lo que tarda la primera vez en Fotos: la lista de personas con sus caras: la primera vez (o si cambiaron las caras) tarda unos segundos
        en la Pi, y así «Personas» abre al instante. Queda guardada en la base de caras (FaceDB.people). También las
        ubicaciones de las fotos y la lista de ciudades, para los lugares (~1,2 s la primera vez; después, en memoria)."""
        act = self.activities.get("fotos")
        if not isinstance(act, activities_mod.PhotosActivity) or getattr(self, "_people_warming", False):
            return
        faces_on, places_on = act.faces_on(), bool(act.cfg.get("places", True))
        if not (faces_on or places_on):
            return
        self._people_warming = True

        def work() -> None:
            for root in act.roots():   # la lista ordenada de cada carpeta (la usan todos los filtros) y de qué años
                act.mode_files(root, "mixed")   # hay fotos (~1 s cada una la primera vez; quedan en memoria)
                act.date_years(root)
            if places_on:
                photoplaces.places().known([])   # (las carga del disco, una vez)
                names = placenames.names()
                if names.available():
                    names.nearest(0.0, 0.0)       # (la lista de ciudades, una vez)
            if faces_on:
                people_rows(act)
                act.faces.guesses()   # las caras sin nombre parecidas a alguien (~1 s si cambió la base; las usa el filtro)

        async def go() -> None:
            t0 = time.monotonic()
            try:
                await asyncio.to_thread(work)
                log.info("Fotos: listas de fondo las personas, los lugares y los años (%.1f s)", time.monotonic() - t0)
            except Exception as exc:  # noqa: BLE001 (de fondo: si falla, se arma al abrir, como antes)
                log.warning("Fotos: no se pudo preparar de fondo lo de los filtros (%s)", exc)
            finally:
                self._people_warming = False
        asyncio.get_running_loop().create_task(go())

    async def warm_people_later(self, delay: float = 30.0) -> None:
        """Al arrancar el servicio, un rato después (para no competir con lo demás que arranca)."""
        await asyncio.sleep(delay)
        self.warm_people()

    async def people_open(self, root: Path, fotos: activities_mod.PhotosActivity | None = None,
                          base_flt: activities_mod.photos.Filter | None = None) -> None:
        """Las personas (ver apps/faces.py), de la que está en más fotos a la que está en menos: OK marca la
        resaltada (antes pregunta «¿Cuáles fotos?»: solo las caras confirmadas o también las parecidas, Filter.matches)
        y OK en una marcada cambia eso o la desmarca. Con alguna marcada, arriba aparecen «▶ Ver…» (las fotos donde
        están todas juntas) y «Sin nadie más» (Filter.alone: ninguna otra cara, para todas).
        2–9 buscan un nombre (T9) y el 0 borra la última letra. Desde Carpetas ▸ «Personas» o, con `fotos` (0 mientras se
        mira), sobre la presentación: lo buscado, las fechas y lo demás siguen igual."""
        act = self.activities["fotos"]
        assert isinstance(act, activities_mod.PhotosActivity)
        P = activities_mod.photos
        base = P.Filter()
        st: dict = {"root": root, "resume": False, "over_show": fotos is not None, "t9": ""}
        if fotos is not None:
            base = fotos.base_filter()
            st["resume"] = not fotos.paused
            if st["resume"]:
                await fotos.toggle_pause()
        if base_flt is not None:  # desde la pantalla de filtros
            base = base_flt
        st["base"] = base
        st["marked"] = list(base.people)   # las del filtro, ya marcadas (para sumar o sacar alguna)
        st["levels"] = dict(zip(base.people, base.levels()))   # qué caras cuentan de cada una (se elige al marcarla)
        st["alone"] = base.alone           # «Sin nadie más», para todas
        self._people = st
        self._menu_mode, self._menu_open = "people", True
        await self.overlay.busy("Buscando las personas…")
        rows = await asyncio.to_thread(people_rows, act)
        if self._menu_mode != "people" or self._people is not st:
            return
        st["rows"] = rows
        await self._people_render()

    async def _people_render(self, keep_id: int | None = None, hint_extra: str = "", keep_alone: bool = False) -> None:
        st = self._people
        root, base, marked = st["root"], st["base"], st["marked"]
        rows = st.get("rows") or []
        seq = st["t9"]
        levels = st["levels"]
        if st.get("matchask"):   # «¿Cuáles fotos?» de una persona: qué caras cuentan (solo ✓, o también parecidas)
            ask = st["matchask"]
            prow = next((r for r in rows if r["id"] == ask["id"]), {})
            now = levels.get(ask["id"], base.match)
            items = [{"kind": "play", "path": str(root), "icon": prow.get("icon") or "personas.svg", "enabled": True,
                      "name": ("✓ " if i == now else "") + name, "current": i == now, "match": i,
                      "sub": sub} for i, (name, sub) in enumerate(zip(faces_mod.MATCH_NAMES, (
                          "Las que tienen el nombre puesto", "También las sin nombre que se le parecen mucho",
                          "Y las que quizás sean", "Y las que se le parecen un poco")))]
            marked_now = ask["id"] in marked
            if marked_now:   # ya marcada: también desmarcarla
                items.append({"kind": "play", "path": str(root), "icon": "personas.svg", "enabled": True,
                              "name": "✕ Desmarcarla", "current": False, "unmark": True, "sub": ""})
            st["items"] = items
            self._menu_items, self._menu_sel = items, now
            await self.overlay.show(items, now, title=f"Fotos · {prow.get('name', '')} · ¿Cuáles fotos?",
                                    numbers=False, hint="▲ ▼ elegir · OK " + ("cambiarlo" if marked_now else "marcarla")
                                    + " · Atrás volver")
            self._menu_restart_timer()
            return
        shown = [r for r in rows if not seq or seq in t9_digits(r["name"])]
        items: list[dict] = []
        alone = bool(st["alone"])
        names = [r["name"] for r in rows if r["id"] in marked]
        # Desde la pantalla de filtros, lo elegido vuelve allá (no se ve nada todavía): «Usar», no «Ver»
        child = bool(self._filters.get("child"))
        if names and not seq:   # arriba: ver las fotos de las marcadas, y «Sin nadie más» para todas
            rest = base.replace(people=(), who="")
            extra = ([faces_mod.ALONE_SHORT] if alone else []) + (rest.parts_text(kind=True) if not rest.empty else [])
            items.append({"kind": "play", "path": str(root), "icon": "personas.svg", "enabled": True,
                          "current": False, "show": True,   # (los nombres abajo: el panel no se ensancha)
                          "name": (("✓ Usar estas personas" if len(names) > 1 else "✓ Usar esta persona") if child
                                   else "▶ Ver donde están juntas" if len(names) > 1 else "▶ Ver sus fotos"),
                          "sub": " · ".join([faces_mod.people_text(names)] + extra)})
            items.append({"kind": "toggle", "path": str(root), "icon": "personas.svg", "enabled": True,
                          "current": False, "alone": True, "name": "Sin nadie más", "badge": "sí" if alone else "no",
                          "sub": ("Solo donde " + ("están ellas" if len(names) > 1 else "está esa persona")
                                  + ", sin otras caras · OK cambia")})
        if base.people and not seq:  # sobre unas personas: sacarlas
            rest = base.replace(people=(), who="")
            items.append({"kind": "play", "path": str(root), "name": f"✕ Sin personas ({base.who or 'las elegidas'})",
                          "icon": "personas.svg", "enabled": True, "current": False, "clear": True,
                          "sub": "Volver a " + (rest.name() if not rest.empty else "toda la carpeta")})
        for r in shown:
            on = r["id"] in marked
            sub = r["sub"] + (f" · {LEVEL_SHORT[levels.get(r['id'], base.match)]}" if on else "")
            items.append({"kind": "play", "path": str(root), "name": ("✓ " if on else "") + r["name"],
                          "sub": sub, "icon": r.get("icon") or "personas.svg", "enabled": True, "current": on,
                          "badge": "marcada" if on else "", "person": r})
        if not rows:
            items.append({"kind": "empty", "path": str(root), "name": "Todavía no hay personas con nombre",
                          "icon": "personas.svg", "enabled": False, "current": False,
                          "sub": "Se les pone nombre con 9 mientras se miran las fotos, o desde el celular"})
        elif not shown:
            items.append({"kind": "empty", "path": str(root), "name": "Nadie con esas letras", "icon": "personas.svg",
                          "enabled": False, "current": False, "sub": "0 borra la última"})
        st["items"] = items
        at = [i for i, it in enumerate(items) if it.get("person")]
        sel = next((i for i in at if items[i]["person"]["id"] == keep_id), None)
        if keep_alone:
            sel = next((i for i, it in enumerate(items) if it.get("alone")), sel)
        if sel is None:   # con marcadas, en «▶ Ver…»; si no, en la primera persona
            sel = at[0] if at and not (marked and not seq and keep_id is None) else 0
        self._menu_items, self._menu_sel = items, sel
        title = f"Fotos · Personas ({len(rows)})"
        if names:
            title += f" · marcadas: {faces_mod.people_text(names)}"
        if alone:
            title += f" · {faces_mod.ALONE_SHORT}"
        rest = base.replace(people=(), who="")
        if not rest.empty or base.kind != "mixed":
            title += f" · con {' · '.join(rest.parts_text(kind=True))}"
        if seq:
            title = self._t9_title(title, seq)
        hint = (("0 borra una letra" if seq else "2–9 buscar un nombre") + " · OK marcar o cambiar"
                + ((" · arriba ✓ Usar" if child else " · arriba ▶ Ver") if names else "") + " · Atrás volver")
        await self.overlay.show(items, sel, title=title, numbers=False, hint=hint_extra or hint)
        self._menu_restart_timer()
        log.info("Menú: Fotos · Personas (%d)%s", len(rows), f" · T9 «{seq}»" if seq else "")

    async def _people_key(self, sub: str, rest: str = "") -> None:
        st = self._people
        items = st.get("items") or []
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        cur = item.get("person", {}).get("id")
        if st.get("matchask"):
            ask = st["matchask"]
            if sub in ("up", "previous", "prev", "down"):
                self._menu_sel = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
                self._menu_restart_timer()
            elif sub == "ok" and item.get("unmark"):
                st["matchask"] = None
                if ask["id"] in st["marked"]:
                    st["marked"].remove(ask["id"])
                st["levels"].pop(ask["id"], None)
                await self._people_render(keep_id=ask["id"])
            elif sub == "ok" and "match" in item:   # queda marcada con ese nivel (sin abrir nada)
                st["matchask"] = None
                if ask["id"] not in st["marked"]:
                    st["marked"].append(ask["id"])
                st["levels"][ask["id"]] = item["match"]
                if st["t9"]:   # buscada por nombre: vuelve a la lista entera (arriba está «▶ Ver…»)
                    st["t9"] = ""
                await self._people_render(keep_id=ask["id"])
            elif sub == "close":
                await self.menu_close()
            elif sub in ("back", "left", "", "next", "toggle"):
                st["matchask"] = None
                await self._people_render(keep_id=ask["id"])
            else:
                self._menu_restart_timer()
            return
        if sub == "pick":
            seq = st["t9"]
            new = seq[:-1] if rest == "0" else seq + rest if rest in T9_KEYS else seq
            if new != seq:
                st["t9"] = new
                await self._people_render(keep_id=cur)
            else:
                self._menu_restart_timer()
        elif sub in ("zoom_in", "zoom_out"):
            await self._menu_page(sub)
        elif sub in ("up", "previous", "prev", "down"):
            if items:
                self._menu_sel = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub == "ok":
            base = st["base"]
            if item.get("clear"):
                await self._fotos_reopen(str(st["root"]), self._filter_mode(base.replace(people=(), who="")),
                                         "Sin personas…")
                return
            if item.get("alone"):   # «Sin nadie más»: se prende o se apaga
                st["alone"] = not st["alone"]
                await self._people_render(keep_alone=True)
                return
            if item.get("show"):   # «▶ Ver…»: las marcadas, cada una con su nivel
                ids = [i for i in st["marked"] if any(r["id"] == i for r in st.get("rows") or [])]
                if ids:
                    await self._people_open_photos(ids)
                return
            if cur is None:
                self._menu_restart_timer()
            elif cur not in st["marked"] and len(st["marked"]) >= faces_mod.MAX_PEOPLE:
                await self.overlay.toast(f"Como mucho {faces_mod.MAX_PEOPLE} personas juntas", 2500)
            else:   # marcarla (antes, ¿cuáles fotos?) o, si ya está, cambiar eso o desmarcarla
                st["matchask"] = {"id": cur}
                await self._people_render()
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            if st["t9"] and sub == "back":
                st["t9"] = ""
                await self._people_render(keep_id=cur)
            elif await self._filters_back():
                return
            elif st.get("over_show"):
                await self.menu_close()
            else:
                await self._picker_show("fotos", self._picker_path, self._menu_act_sel_kind("people"))
        else:
            self._menu_restart_timer()

    async def _people_open_photos(self, ids: list[int]) -> None:
        """Abre las fotos donde están esas personas (cada una con su nivel, y «sin nadie más» si está prendido)."""
        st = self._people
        names = {r["id"]: r["name"] for r in st.get("rows") or []}
        people = [(i, names.get(i, "?"), st["levels"].get(i, st["base"].match)) for i in ids]
        flt = activities_mod.photos.people_filter(st["base"], people, alone=bool(st["alone"]))
        log.info("Menú: Fotos de %s%s", flt.who, f" ({faces_mod.ALONE_SHORT})" if flt.alone else "")
        await self._fotos_reopen(str(st["root"]), flt.mode(),
                                 f"Buscando «{flt.q}»…" if flt.q else f"Abriendo las fotos de {flt.who}…")

    def _menu_act_sel_kind(self, kind: str) -> int:
        return next((i for i, it in enumerate(self._picker_all) if it.get("kind") == kind), 0)

    # ---------------------------------------------------------------- el mapa de las fotos
    async def photo_map_open(self, root: Path, fotos: activities_mod.PhotosActivity | None = None,
                             base_flt: activities_mod.photos.Filter | None = None) -> None:
        """Dónde hay fotos, en un mapa: círculos con cuántas, una zona en el medio y los lugares con más. Desde
        Carpetas ▸ «Mapa» o, con `fotos` (6 mientras se mira), sobre la presentación: muestra lo que se estaba
        mirando (fechas, texto…) y arranca donde se sacó la foto que se ve, si se sabe."""
        act = self.activities["fotos"]
        assert isinstance(act, activities_mod.PhotosActivity)
        if not photomap.available():
            await self.overlay.toast("Para el mapa falta instalar Pillow", 3500)
            self._menu_restart_timer()
            return
        base, here, info = None, None, {"resume": False, "over_show": fotos is not None}
        if fotos is not None:
            base = fotos.base_filter().replace(near=None, where="")
            base = None if base.empty and base.kind == "mixed" else base
            photo = await fotos.photo_info()
            if photo:
                here = await asyncio.to_thread(photoplaces.places().gps, photo["path"])
            info["resume"] = not fotos.paused
            if info["resume"]:
                await fotos.toggle_pause()
        if base_flt is not None:  # desde la pantalla de filtros: con lo demás elegido, y donde está el lugar elegido
            base = base_flt.replace(near=None, where="")
            if base_flt.near:
                here = base_flt.near[:2]
        self._pmap_info = info
        self._menu_mode, self._menu_open = "photomap", True
        old, self._pmap = self._pmap, None  # mientras se arma, las teclas no mueven el mapa de antes
        await self.overlay.busy("Armando el mapa de las fotos…")
        st = await mapview.load(act, root, base)
        note = ""
        if not st.points and base is not None and self._menu_mode == "photomap":
            # Lo que se miraba no tiene ninguna con ubicación (todavía): el mapa de toda la carpeta, avisando.
            st = await mapview.load(act, root, None)
            note = f"Ninguna de «{base.name()}» tiene ubicación (todavía): se muestran todas"
        if self._menu_mode != "photomap":
            return  # se cerró mientras se armaba
        if not st.points:
            await self.menu_close() if fotos is not None else await self._picker_show(
                "fotos", self._picker_path, self._menu_sel)
            await self.overlay.toast("Todavía no se sabe dónde se sacó ninguna foto" + (f" ({st.reading})" if st.reading
                                                                                 else ""), 4000)
            return
        if here:
            st.lat, st.lon, st.zoom = here[0], here[1], mapview.PHOTO_ZOOM
        elif old is not None and old.root == root:
            st.lat, st.lon, st.zoom = old.lat, old.lon, old.zoom  # donde había quedado
        self._pmap = st
        await self._pmap_render(note)
        log.info("Menú: Fotos · Mapa%s", f" ({note})" if note else "")

    async def _pmap_render(self, note: str = "") -> None:
        st = self._pmap
        assert st is not None
        act = self.activities["fotos"]
        tiles = str(act.cfg.get("map_tiles") or photomap.TILES)
        try:
            out, failed = await asyncio.to_thread(mapview.render, st, LOG_DIR, tiles)
        except Exception:  # noqa: BLE001
            log.exception("Mapa de fotos: no pude armarlo")
            await self.menu_close()
            await self.overlay.toast("No se pudo armar el mapa", 3000)
            return
        if self._menu_mode != "photomap" or self._pmap is not st:
            return
        n = await asyncio.to_thread(mapview.inside, st)
        name = await asyncio.to_thread(mapview.where, st)
        km = mapview.km_text(mapview.radius_km(st))
        lines = [f"{'Cerca de ' + name if name else 'En el círculo'}: "
                 + (_plural(n, act.unit) if n else "ninguna foto") + f" (a {km})"]
        if st.base is not None and st.base.parts_text():
            lines.append("Con: " + " · ".join(st.base.parts_text()))
        lines.append("")
        lines += [f"{i} · {place} ({count:,})".replace(",", ".") for i, (place, _la, _lo, count)
                  in enumerate(st.places, 1)]
        status = note or ("Sin conexión: faltan partes del mapa" if failed else st.reading)
        await self.overlay.image(f"Fotos en el mapa · zoom {st.zoom}", str(out), lines, status=status,
                                 hint=PMAP_HINT, size=MAP_SIZE)
        self._menu_restart_timer()

    async def _pmap_key(self, sub: str, rest: str = "") -> None:
        st = self._pmap
        if st is None:
            await self.menu_close()
            return
        moves = {"left": (-0.25, 0), "right": (0.25, 0), "up": (0, -0.25), "down": (0, 0.25)}
        if sub in moves:
            mapview.pan(st, *moves[sub])
            await self._pmap_render()
        elif sub in ("zoom_in", "zoom_out"):
            if mapview.zoom(st, 1 if sub == "zoom_in" else -1):
                await self._pmap_render()
            else:
                self._menu_restart_timer()
        elif sub == "pick" and rest.isdigit():
            if mapview.go(st, int(rest) - 1):
                await self._pmap_render()
            else:
                self._menu_restart_timer()
        elif sub == "ok":
            if not await asyncio.to_thread(mapview.inside, st):
                await self._pmap_render("No hay fotos en el círculo: movelo o alejá el mapa")
                return
            flt = mapview.view_filter(st)
            log.info("Menú: Fotos en el mapa: %s", flt.name())
            await self._fotos_reopen(str(st.root), flt.mode(), "Abriendo las fotos de esa zona…")
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "", "next", "toggle"):
            if await self._filters_back():
                return
            if self._pmap_info.get("over_show"):
                await self.menu_close()  # sobre la presentación: sigue
            else:
                await self._picker_show("fotos", self._picker_path, self._menu_sel)
        else:
            self._menu_restart_timer()

    # ---------------------------------------------------------------- Buscar (Fotos): por texto
    async def search_open(self, root: Path, fotos: activities_mod.PhotosActivity | None = None,
                          base: activities_mod.photos.Filter | None = None) -> None:
        """Escribir qué buscar con los números (como en un celular viejo) y OK. Desde Carpetas ▸ «Buscar» o, con
        `fotos` (4 mientras se mira), sobre la presentación (que se pausa; Atrás la sigue). El buscador se empieza
        a cargar ya, mientras se escribe."""
        act = self.activities["fotos"]
        assert isinstance(act, activities_mod.PhotosActivity)
        if not act.searcher.installed():
            await self.overlay.toast(act.searcher.missing_text(), 4000)
            self._menu_restart_timer()
            return
        act.searcher.warm()
        st = {"root": root, "text": "", "t9": T9(), "sel": 0, "over_show": fotos is not None, "resume": False,
              "kind": "mixed"}
        if fotos is not None:  # lo que se estaba mirando (las fechas, solo videos…) sigue igual con otro texto
            st["base"] = fotos.base_filter()  # lo demás del filtro (fechas, lugar, viaje…) queda
            st["kind"] = st["base"].kind
            st["had_q"] = st["base"].q
            st["resume"] = not fotos.paused
            if st["resume"]:
                await fotos.toggle_pause()
        if base is not None:  # desde la pantalla de filtros
            st.update(kind=base.kind, base=base, had_q=base.q, text=base.q)
        self._search = st
        self._menu_mode, self._menu_open = "search", True
        await self._search_render()
        log.info("Menú: Fotos · Buscar")
        if act.searcher.status() != "listo":
            asyncio.create_task(self._search_when_ready(st))

    async def _search_when_ready(self, st: dict) -> None:
        """Cuando el buscador termina de cargar, la pantalla lo dice (si sigue abierta)."""
        await self.activities["fotos"].searcher.start()
        if self._menu_open and self._menu_mode == "search" and self._search is st:
            await self._search_render()

    def _search_items(self) -> list[dict]:
        st = self._search
        searcher = self.activities["fotos"].searcher
        text = st["text"].strip()
        index = self.activities["fotos"].indexer.status_text()
        status = {"listo": index,
                  "preparando": "Preparando el buscador (tarda hasta un minuto)…"
                  }.get(searcher.status(), searcher.error or "Preparando el buscador…")
        items = [{"kind": "play", "path": str(st["root"]), "icon": "buscar.svg", "current": False,
                  "name": f"▶ Buscar «{text}»" if text else "Escribí con los números o el teclado", "enabled": bool(text),
                  "sub": status if text else "2 = a b c · 3 = d e f … · 0 = espacio (seguido: la letra siguiente)"}]
        act = self.activities["fotos"]
        n = act.search_results()
        items.append({"kind": "play", "path": str(st["root"]), "icon": "buscar.svg", "current": False,
                      "name": f"Cuántas fotos: {n}", "enabled": True, "count": True,
                      "sub": "OK para cambiar: " + " → ".join(str(c) for c in activities_mod.photos.SEARCH_COUNTS)
                      + " (queda para las próximas)"})
        if st.get("had_q"):  # sobre una búsqueda: sacarla (quedan las fechas, o toda la carpeta)
            others = st["base"].replace(q="")
            items.append({"kind": "play", "path": str(st["root"]), "icon": "buscar.svg", "current": False,
                          "name": f"✕ Sin buscar «{st['had_q']}»", "enabled": True, "clear": True,
                          "sub": "Volver a " + (others.name() if not others.empty else
                                                "toda la carpeta" + ("" if others.kind == "mixed"
                                                                     else ", " + others.name()))})
        for q in photosearch_mod.matching(text, photosearch_mod.history()):  # las que coinciden con lo escrito
            items.append({"kind": "play", "path": str(st["root"]), "icon": "buscar.svg", "current": False,
                          "name": f"«{q}»", "enabled": True, "sub": "búsqueda anterior", "query": q})
        return items

    async def _search_render(self, note: str = "") -> None:
        st = self._search
        self._menu_items = self._search_items()
        st["sel"] = max(0, min(st["sel"], len(self._menu_items) - 1))
        self._menu_sel = st["sel"]
        others = (st.get("base") or activities_mod.photos.Filter(st.get("kind", "mixed"))).replace(q="").parts_text()
        title = f"Fotos · Buscar{' (' + ' · '.join(others) + ')' if others else ''}: {st['text']}▏"
        on_old = bool(self._menu_items and self._menu_items[st["sel"]].get("query"))
        hint = note or ("Azul dos veces: sacar esta búsqueda · OK buscarla · Atrás volver" if on_old else
                        "Números o teclado escribir · ◀ borrar · Azul borrar todo · OK buscar · Atrás volver")
        await self.overlay.show(self._menu_items, st["sel"], title=title, hint=hint, numbers=False, typing=True)
        self._menu_restart_timer()

    async def menu_char(self, ch: str) -> None:
        """Una letra escrita con el teclado de la Pi en el buscador o en el nombre de una cara («\b» borra una)."""
        if self._menu_open and self._menu_mode == "facename" and self._faces:
            await self.faces_char(ch)
            return
        if self._menu_open and self._menu_mode == "filters":
            await self.filters_char(ch)
            return
        st = self._search
        if not (self._menu_open and self._menu_mode == "search" and st):
            return
        st["text"] = st["text"][:-1] if ch == "\b" else (st["text"] + ch)[:80]
        st["t9"].reset()  # (lo que sigue con los números es una letra nueva)
        st["sel"] = 0
        st["forget"] = None
        await self._search_render()

    async def _search_key(self, sub: str, rest: str = "") -> None:
        st = self._search
        if sub in ("zoom_in", "zoom_out"):
            await self._menu_page(sub)
        elif sub == "pick" and rest.isdigit():
            ch, replace, _letters, _i = st["t9"].press(rest)
            if ch:
                text = st["text"][:-1] + ch if replace and st["text"] else st["text"] + ch
                st["text"] = text[:80]
                st["sel"] = 0
            await self._search_render()
        elif sub == "delete" and self._menu_items and self._menu_items[st["sel"]].get("query"):
            q = self._menu_items[st["sel"]]["query"]
            asked = st.get("forget")
            if asked and asked[0] == q and time.monotonic() - asked[1] < FORGET_S:
                st["forget"] = None
                await asyncio.to_thread(photosearch_mod.forget, q)
                await self._search_render(f"Se sacó «{q}» de las búsquedas anteriores")
            else:
                st["forget"] = (q, time.monotonic())
                await self._search_render(f"Azul otra vez: sacar «{q}» de las búsquedas anteriores")
        elif sub == "left" and st["text"]:
            st["text"] = st["text"][:-1]
            st["t9"].reset()
            await self._search_render()
        elif sub == "delete":
            st["text"] = ""
            st["t9"].reset()
            await self._search_render()
        elif sub in ("up", "previous", "prev", "down"):
            st["sel"] = max(0, min(len(self._menu_items) - 1, st["sel"] + (1 if sub == "down" else -1)))
            self._menu_sel = st["sel"]
            st["forget"] = None
            await self._search_render()  # (la ayuda de abajo cambia: sobre una búsqueda anterior, el azul la borra)
        elif sub == "ok":
            item = self._menu_items[st["sel"]] if self._menu_items else {}
            if item.get("count"):
                act = self.activities["fotos"]
                await asyncio.to_thread(act.set_search_results, act.next_search_results())
                await self._search_render(f"Las búsquedas muestran hasta {act.search_results()} fotos")
                return
            if item.get("clear"):
                await self._fotos_reopen(str(st["root"]), self._filter_mode(st["base"].replace(q="")),
                                         "Sin la búsqueda…")
                return
            q = item.get("query") or st["text"].strip()
            if not q:
                await self._search_render("Primero escribí qué buscar con los números")
                return
            await self._search_go(q)
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            if await self._filters_back():
                return
            if st.get("over_show"):
                await self.menu_close()  # sobre la presentación: sigue (si se había pausado)
            else:
                await self._picker_show("fotos", self._picker_path, self._menu_act_sel_picker())
        else:
            self._menu_restart_timer()

    def _menu_act_sel_picker(self) -> int:
        """En Carpetas, la fila «Buscar» (para volver a ella)."""
        return next((i for i, it in enumerate(self._picker_all) if it.get("kind") == "search"), 0)

    async def _search_go(self, q: str) -> None:
        st = self._search
        act = self.activities["fotos"]
        await asyncio.to_thread(photosearch_mod.remember, q)
        mode = (st.get("base") or activities_mod.photos.Filter(st.get("kind", "mixed"))).replace(q=q).mode()
        log.info("Menú: Fotos, buscar «%s»", q)
        ready = act.searcher.status() == "listo"
        await self._fotos_reopen(str(st["root"]), mode,
                                 f"Buscando «{q}»…" if ready else "Preparando el buscador y buscando…")

    async def a_help(self, arg: str) -> None:
        """Ayuda: qué hace cada tecla del control en cada app (empieza por la que está abierta; sin
        ninguna, por la del menú)."""
        if self._switching:
            return
        await self.help_open(from_menu=False)
