"""Fotos: presentación en pantalla completa, zoom y qué foto se está viendo.

Todo con mpv: la placa de video achica las fotos, hace el zoom y las mueve, y la foto siguiente se lee mientras se
ve la actual. feh (todo con el procesador) queda para «solo fotos» con [apps.fotos] viewer = "feh" o sin mpv.
Tres modos (▼ pasa de uno a otro mientras se mira, y se pueden elegir en «Carpetas ▸»):
- «solo fotos» (el de siempre);
- «fotos y videos»: las fotos el tiempo de siempre y los videos en el medio (ordenados por la fecha del nombre, así
  cada video cae en su lugar);
- «solo videos»: los videos de la carpeta.
Si la carpeta tiene subcarpetas con fotos o videos (los años, los viajes…), la presentación va en orden aleatorio en
los tres modos (también con [apps.fotos] shuffle = true); al cambiar de modo con ▼ sigue desde la foto que se veía.
«Un día como hoy» también va al azar (con [apps.fotos] today_shuffle = false, del año más viejo al más nuevo).
El orden (2 en el control, mientras se mira): al azar → de la más vieja a la más nueva → de la más nueva a la más vieja
→ carpeta por carpeta; sigue desde la foto que se veía y queda elegido para las próximas veces (en todos los modos).
«Por fecha» (en Carpetas ▸, o 3 mientras se mira): desde qué mes y año y, si se quiere, hasta cuál; con la fecha
que se sepa (del nombre, de la foto o de las carpetas) y también las de fecha aproximada que podrían ser de esos
meses, de la más vieja a la más nueva (salvo que se haya elegido otro orden con 2).
La fecha de cada foto en una esquina (CC en el control, con mpv): el día, o el mes, o el año, según lo que se sepa
(del nombre, de la foto o de las carpetas). Queda prendida o apagada para las próximas veces.
Favoritas (1 en el control): guarda la foto que se ve en una lista (~/.local/share/tele-cec/fotos-favoritas.txt);
otra vez la saca. En Carpetas ▸ está «★ Favoritas» para verlas (afuera, todas; adentro de una carpeta, las de ahí), y en la esquina se ve un ★ en las guardadas.
Mientras suena un video, la música de Tidal de fondo se pausa (on_video, lo pone el controlador).
"""

from __future__ import annotations

import calendar
import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import random
import re
import shutil
import signal
import threading
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..system.keyboard import xdotool_key
from ..system.procs import DATA_DIR, LOG_DIR, find_pids, run_cmd
from . import photodates
from .favorites import FavoritesMixin
from . import faces, photomoves, photoplaces, placenames, trips
from .faceindex import FaceIndexer
from .photoindex import PhotoIndexer
from .photosearch import PhotoSearch
from .folders import IMAGE_EXT, VIDEO_EXT, describe_folder, scan_media
from .media import MediaActivity
from .mpv import SCRIPTS, Mpv, base_args, mpv_pids

MODES = ("photos", "mixed", "videos")   # los que pasa ▼
TODAY = "today"                          # «Un día como hoy»: las fotos de esta fecha en otros años
FAVORITES = "favorites"                  # «★ Favoritas»: las guardadas con 1 en esta carpeta (y sus subcarpetas)
ALL_FAVORITES = "favorites_all"          # «★ Favoritas» de afuera de las carpetas: las de todas
DATE = "date"   # «Por fecha»: «date:2015» (el año), «date:2015-12» (un mes), «date:2015-0» (sin mes), «date:1990..2005»
SEARCH = "search"   # (de antes) buscar por texto: «search:mixed:perro en la playa»
FILTER = "filter"   # fechas, texto y qué se ve, juntos: ver Filter
MAX_NEAR_KM = 20040   # el radio más grande de «cerca de»: media vuelta al mundo (el mapa bien alejado llega a miles)
ALL_MODES = MODES + (TODAY, FAVORITES, ALL_FAVORITES)
DATES_DIR = "Por fecha"   # la carpeta (que no existe) de los años y los meses, adentro de cada carpeta configurada
ORDERS = ("random", "oldest", "newest", "folder")   # los que pasa 2
SEARCH_ORDERS = ("relevance",) + ORDERS   # con una búsqueda por texto, también «por parecido»
ORDER_NAMES = {"random": "al azar", "oldest": "de la más vieja a la más nueva",
               "newest": "de la más nueva a la más vieja", "folder": "carpeta por carpeta",
               "saved": "en el orden en que se guardaron",   # (Favoritas, sin elegir con 2)
               "relevance": "de la más parecida a la menos"}  # (una búsqueda por texto)
ORDER_FILE = "fotos-orden"   # en ~/.cache/tele-cec: el último elegido con 2 (sin el archivo: el de siempre)
FAVORITES_FILE = "fotos-favoritas.txt"   # en ~/.local/share/tele-cec: una ruta por línea, en el orden en que se guardaron
TODAY_SPREAD = 3        # si no hay de este día exacto: esta semana (± 3 días) en otros años
REFRESH_EVERY_S = 600   # la lista guardada se vuelve a recorrer (en segundo plano) como mucho cada 10 minutos
CORNER = "tele_cec_corner"   # el script de mpv que escribe la fecha (o el año) en la esquina
SHOW_DATE_FILE = "fotos-fecha-en-pantalla"   # en ~/.cache/tele-cec: «si» o «no» (lo último elegido con CC)
OPEN_FILE = "fotos-abierta.json"   # en ~/.cache/tele-cec: la presentación abierta (para seguir si se reinicia el servicio)
SHOW_NAMES_FILE = "fotos-nombres-en-pantalla"   # en ~/.cache/tele-cec: «si» o «no» (los nombres de las caras, CC)
SHOW_FILTER_FILE = "fotos-filtro-en-pantalla"   # en ~/.cache/tele-cec: «si» o «no» (lo último elegido con 8)
HIDDEN_PLACES_FILE = "viajes-ocultos"   # en ~/.cache/tele-cec: un lugar por línea, sacado de la lista de Viajes
MODE_NAMES = {"photos": "solo fotos", "mixed": "fotos y videos", "videos": "solo videos", TODAY: "un día como hoy",
              FAVORITES: "favoritas", ALL_FAVORITES: "favoritas"}
_DATE_RE = re.compile(r"((?:19|20)\d{6})[_-]?(\d{6})?")  # IMG_20201130_185306 · VID-20201108-WA0001


_BURST_RE = re.compile(r"[ _-]?\((\d{1,4})\)|[_-](\d{1,4})")   # 20261213_142950(0) · IMG_…_1 · 20261214_172925_001


def _date_key(path: str) -> tuple[str, int, str]:
    """Para ordenar por la fecha que traen los nombres (IMG_… y VID_… mezclados); sin fecha, por nombre. Las del
    mismo segundo (una ráfaga), por su número: primero la que no tiene (20261213_142950.jpg) y después (0), (1)…
    o _1, _2… (por nombre solo, «(» y «_» van antes o después de «.» y la primera quedaba última)."""
    name = os.path.basename(path)
    m = _DATE_RE.search(name)
    if not m:
        return "~", -1, name.lower()
    burst = -1
    if m.group(2):
        b = _BURST_RE.fullmatch(os.path.splitext(name)[0][m.end():])
        if b:
            burst = int(b.group(1) or b.group(2))
    return m.group(1) + (m.group(2) or ""), burst, name.lower()


def is_video(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in VIDEO_EXT


YM = tuple[int, int]   # (año, mes)
SEARCH_COUNTS = (40, 80, 150, 300, 600)   # cuántas fotos puede mostrar una búsqueda (se elige en Buscar)
SEARCH_COUNT_FILE = "fotos-busqueda-cuantas"   # en ~/.cache/tele-cec: la última elegida
KIND_FILE = "fotos-modo"   # en ~/.cache/tele-cec: lo último elegido con ▼ (fotos, fotos y videos, solo videos)
FILTER_CACHE_S = 120   # una búsqueda combinada queda guardada este rato (ver filter_files)
SEARCH_WIDE = 5000     # una búsqueda con fechas o solo fotos/videos: las mejores de todas, y de esas las que pasan
BUCKETS_FRESH_S = 30.0   # «Por fecha»: la lista de la carpeta se vuelve a leer como mucho cada tanto


@dataclass(frozen=True)
class Filter:
    """Lo que se mira, filtrado: qué se ve (kind: fotos y videos, solo fotos o solo videos), entre qué fechas
    (start y end: (año, mes), los dos incluidos) y lo que se buscó por texto (q). Se combinan: «perro» de 2015 a
    2018, solo fotos. ▼ cambia kind, 3 las fechas y 4 el texto; cada uno sin tocar los demás.

    Como modo de la presentación: «filter:kind=photos&date=2015-3..2018&q=perro+en+la+playa» (lo que no está, no
    filtra). También se entienden los de antes: «date:2015-3..2018[:videos]» y «search:videos:perro»."""

    kind: str = "mixed"
    start: YM | None = None
    end: YM | None = None
    q: str = ""
    near: tuple[float, float, float] | None = None   # cerca de un lugar: (latitud, longitud, a cuántos km)
    where: str = ""                                   # el nombre de ese lugar, para mostrarlo («Bariloche»)
    days: tuple[str, str] | None = None   # de un día a otro («AAAAMMDD», los dos incluidos): un viaje
    trip: str = ""                        # el nombre de ese viaje, para mostrarlo («Bariloche, enero de 2023»)
    people: tuple[int, ...] = ()          # donde están todas estas personas (ids de la base de caras)
    who: str = ""                         # sus nombres, para mostrarlo («Persona A y Persona B»)
    match: int = faces.MATCH_DEFAULT      # qué caras cuentan: solo las confirmadas, o también las parecidas (ver faces)
    alone: bool = False                   # y nadie más: ninguna otra cara, ni desconocida (ver faces.files_with)
    matches: tuple[int, ...] = ()         # qué caras cuentan, una por persona (si difieren; si no, vale match)
    d1: int = 0                           # el día de start (0: desde el principio de ese mes)
    d2: int = 0                           # el día de end (0: hasta el final de ese mes)

    @property
    def has_days(self) -> bool:
        """Si las fechas eligen un día (no solo meses o años): ahí las de fecha aproximada van al final."""
        return self.dated and bool(self.d1 or self.d2)

    def day_bounds(self) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
        """((año, mes, día), (año, mes, día)) de las fechas, los dos incluidos (sin día: el mes entero)."""
        assert self.start and self.end
        return (self.start[0], self.start[1], self.d1 or 1), (self.end[0], self.end[1], self.d2 or 31)

    def levels(self) -> list[int]:
        """Qué caras cuentan de cada persona, en el orden de people (matches, o match para todas)."""
        if len(self.matches) == len(self.people) and self.people:
            return list(self.matches)
        return [self.match] * len(self.people)

    @property
    def empty(self) -> bool:
        """Sin nada que filtre (solo qué se ve)."""
        return not (self.dated or self.q or self.near or self.days or self.people)

    @property
    def dated(self) -> bool:
        return self.start is not None and self.end is not None

    def mode(self) -> str:
        def ym(y: int, m: int, first: bool) -> str:
            return str(y) if m == (1 if first else 12) else f"{y}-{m}"
        parts: dict[str, str] = {}
        if self.kind != "mixed":
            parts["kind"] = self.kind
        if self.start and self.end and (self.d1 or self.d2):
            a = f"{self.start[0]}-{self.start[1]}" + (f"-{self.d1}" if self.d1 else "")
            b = f"{self.end[0]}-{self.end[1]}" + (f"-{self.d2}" if self.d2 else "")
            parts["date"] = a if a == b else f"{a}..{b}"
        elif self.start and self.end:
            a = ym(*self.start, True)
            b = ym(*self.end, False)
            if self.start == self.end:
                parts["date"] = f"{self.start[0]}-{self.start[1]}"
            elif self.start[0] == self.end[0] and self.start[1] == 1 and self.end[1] == 12:
                parts["date"] = str(self.start[0])
            else:
                parts["date"] = f"{a}..{b}"
        if self.q:
            parts["q"] = self.q
        if self.near:
            parts["near"] = f"{self.near[0]:.5f},{self.near[1]:.5f},{self.near[2]:g}"
            if self.where:
                parts["where"] = self.where
        if self.days:
            parts["days"] = f"{self.days[0]}..{self.days[1]}"
            if self.trip:
                parts["trip"] = self.trip
        if self.people:
            parts["people"] = ",".join(str(p) for p in self.people)
            if self.who:
                parts["who"] = self.who
            lv = self.levels()
            if len(set(lv)) > 1:
                parts["levels"] = ",".join(str(x) for x in lv)
            elif lv[0] != faces.MATCH_DEFAULT:
                parts["match"] = str(lv[0])
            if self.alone:
                parts["alone"] = "1"
        return f"{FILTER}:" + urllib.parse.urlencode(parts)

    def replace(self, **kw: Any) -> Filter:
        if "people" in kw and "matches" not in kw:   # otras personas: los niveles de las de antes no valen
            kw["matches"] = ()
        if ("start" in kw or "end" in kw) and "d1" not in kw and "d2" not in kw:   # otras fechas: sin los días de antes
            kw["d1"] = kw["d2"] = 0
        return dataclasses.replace(self, **kw)

    def parts_text(self, kind: bool = True) -> list[str]:
        """[«perro en la playa», «2015 a 2018», «solo fotos»]: lo que filtra, para mostrar."""
        out = [f"«{self.q}»"] if self.q else []
        if self.people:
            who = self.who or (f"{len(self.people)} personas" if len(self.people) > 1 else "una persona")
            lv = self.levels()
            # (con niveles distintos, who ya los dice al lado de cada nombre: ver people_filter)
            short = "" if len(set(lv)) > 1 else (faces.MATCH_SHORT[lv[0]] if 0 <= lv[0] < len(faces.MATCH_SHORT) else "")
            if self.alone:
                short = f"{short}, {faces.ALONE_SHORT}" if short else faces.ALONE_SHORT
            out.append(f"{who} ({short})" if short else who)
        if self.days:
            out.append(self.trip or days_text(*self.days))
        if self.near:
            out.append(f"cerca de {self.where}" if self.where else "este lugar")
        if self.start and self.end:
            out.append(date_range_text(self.start, self.end, self.d1, self.d2))
        if kind and self.kind != "mixed":
            out.append(MODE_NAMES[self.kind])
        return out

    def name(self) -> str:
        return " · ".join(self.parts_text()) or MODE_NAMES["mixed"]


def _parse_dates(text: str) -> tuple[YM, YM, int, int] | None:
    """((año, mes), (año, mes), día de start, día de end) de «2015», «2015-3», «2015-3..2018», «1990..2005-6» (con
    los meses completos: día 0) o con días: «2015-4-15» (ese día), «2015-4-15..2015-5-3», «2015-4-15..2015-5»."""
    ymd = r"((?:18|19|20)\d{2})(?:-(\d{1,2})(?:-(\d{1,2}))?)?"
    m = re.fullmatch(ymd + r"(?:\.\." + ymd + ")?", text or "")
    if not m:
        return None
    y1, m1, d1 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
    if m.group(4):
        y2, m2, d2 = int(m.group(4)), int(m.group(5) or 0), int(m.group(6) or 0)
    else:
        y2, m2, d2 = y1, m1, d1
    if m1 > 12 or m2 > 12 or d1 > _month_len(y1, m1 or 1) or d2 > _month_len(y2, m2 or 12):
        return None
    start, end = (y1, m1 or 1), (y2, m2 or 12)
    if (start[0], start[1], d1 or 1) > (end[0], end[1], d2 or 31):
        return None
    return start, end, d1, d2


def _month_len(y: int, m: int) -> int:
    return calendar.monthrange(y, m)[1]


def parse_filter(mode: str | None) -> Filter | None:
    """El filtro de un modo («filter:…», o los de antes «date:…» y «search:…»); None si no es un modo filtrado
    (o si está mal: fechas al revés, un tipo desconocido, nada que filtrar)."""
    mode = mode or ""
    if mode.startswith(FILTER + ":"):
        try:
            qs = urllib.parse.parse_qs(mode[len(FILTER) + 1:], keep_blank_values=False, strict_parsing=False)
        except ValueError:
            return None
        kind = (qs.get("kind") or ["mixed"])[0]
        q = " ".join((qs.get("q") or [""])[0].split())[:200]
        dates = None
        if qs.get("date"):
            dates = _parse_dates(qs["date"][0])
            if dates is None:
                return None
        near = None
        if qs.get("near"):
            try:
                lat, lon, km = (float(x) for x in qs["near"][0].split(","))
            except ValueError:
                return None
            if not (abs(lat) <= 90 and abs(lon) <= 180 and 0 < km <= MAX_NEAR_KM):
                return None
            near = (lat, lon, km)
        where = " ".join((qs.get("where") or [""])[0].split())[:80] if near else ""
        days = None
        if qs.get("days"):
            m = re.fullmatch(r"((?:18|19|20)\d{6})\.\.((?:18|19|20)\d{6})", qs["days"][0])
            if not m or m.group(1) > m.group(2):
                return None
            days = (m.group(1), m.group(2))
        trip = " ".join((qs.get("trip") or [""])[0].split())[:120] if days else ""
        people: tuple[int, ...] = ()
        if qs.get("people"):
            try:
                people = tuple(dict.fromkeys(int(x) for x in qs["people"][0].split(",")))
            except ValueError:
                return None
            if not 0 < len(people) <= faces.MAX_PEOPLE or min(people) <= 0:
                return None
        who = " ".join((qs.get("who") or [""])[0].split())[:200] if people else ""
        match = faces.MATCH_DEFAULT
        if people and qs.get("match"):
            m_ = qs["match"][0]
            if not (m_.isdigit() and int(m_) < len(faces.MATCH_CUTS)):
                return None
            match = int(m_)
        matches: tuple[int, ...] = ()
        if people and qs.get("levels"):
            lv_ = qs["levels"][0].split(",")
            if len(lv_) != len(people) or not all(x.isdigit() and int(x) < len(faces.MATCH_CUTS) for x in lv_):
                return None
            matches = tuple(int(x) for x in lv_)
            if len(set(matches)) == 1:
                match, matches = matches[0], ()
        alone = False
        if people and qs.get("alone"):
            if qs["alone"][0] not in ("0", "1"):
                return None
            alone = qs["alone"][0] == "1"
        if kind not in MODES or (dates is None and not q and near is None and days is None and not people):
            return None
        return Filter(kind, *(dates[:2] if dates else (None, None)), q=q, near=near, where=where, days=days, trip=trip,
                      people=people, who=who, match=match, alone=alone, matches=matches,
                      d1=dates[2] if dates else 0, d2=dates[3] if dates else 0)
    m = re.fullmatch(DATE + r":([0-9.\-]+)(?::(photos|mixed|videos))?", mode)
    if m:
        dates = _parse_dates(m.group(1))
        return Filter(m.group(2) or "mixed", *dates[:2], d1=dates[2], d2=dates[3]) if dates else None
    m = re.fullmatch(SEARCH + r":(photos|mixed|videos):(.+)", mode, re.S)
    if m and m.group(2).strip():
        return Filter(m.group(1), q=" ".join(m.group(2).split())[:200])
    return None


def people_filter(base: Filter, people: list[tuple[int, str, int]], alone: bool = False) -> Filter:
    """El filtro `base` con esas personas: [(id, nombre, qué caras cuentan)]. Con el mismo nivel para todas queda en
    match («Persona A y Persona B (solo ✓)»); si difieren, en matches, y cada nombre lleva el suyo al lado
    («Persona A (solo ✓) y Persona B»)."""
    ids = tuple(p[0] for p in people)
    levels = [p[2] for p in people]
    if len(set(levels)) <= 1:
        return base.replace(people=ids, who=faces.people_text([p[1] for p in people]),
                            match=levels[0] if levels else faces.MATCH_DEFAULT, matches=(), alone=alone)
    names = [f"{n} ({faces.MATCH_SHORT[m]})" if faces.MATCH_SHORT[m] else n for _i, n, m in people]
    return base.replace(people=ids, who=faces.people_text(names), match=faces.MATCH_DEFAULT,
                        matches=tuple(levels), alone=alone)


def date_mode(start: YM, end: YM | None = None, kind: str = "mixed", q: str = "") -> str:
    """El modo de «Por fecha» de `start` a `end` (sin end: solo ese mes), con qué se ve y, si hay, lo buscado."""
    return Filter(kind if kind in MODES else "mixed", start, end or start, q).mode()


def search_mode(q: str, kind: str = "mixed", start: YM | None = None, end: YM | None = None) -> str:
    """El modo de una búsqueda por texto (con qué se ve y, si hay, entre qué fechas)."""
    return Filter(kind if kind in MODES else "mixed", start, end, " ".join(q.split())[:200]).mode()


def parse_date_mode(mode: str | None) -> tuple[YM, YM] | None:
    """Las fechas del filtro de ese modo (None si no filtra por fecha)."""
    f = parse_filter(mode)
    return (f.start, f.end) if f and f.start and f.end else None


def parse_search_mode(mode: str | None) -> tuple[str, str] | None:
    """(qué se ve, lo buscado) del filtro de ese modo (None si no busca texto)."""
    f = parse_filter(mode)
    return (f.kind, f.q) if f and f.q else None


def date_kind(mode: str | None) -> str:
    f = parse_filter(mode)
    return f.kind if f else "mixed"


def mode_kind(mode: str | None) -> str | None:
    """Qué se ve en un modo filtrado (▼ lo cambia sin perder el filtro); None en los demás modos."""
    f = parse_filter(mode)
    return f.kind if f else None


def with_kind(mode: str, kind: str) -> str:
    f = parse_filter(mode)
    return f.replace(kind=kind).mode() if f else mode


def days_text(a: str, b: str) -> str:
    """«12 de enero de 2023», «del 5 al 12 de enero de 2023», «del 28 de diciembre de 2022 al 3 de enero de 2023»."""
    months = photodates.MONTHS
    y1, m1, d1 = int(a[:4]), int(a[4:6]), int(a[6:])
    y2, m2, d2 = int(b[:4]), int(b[4:6]), int(b[6:])
    if a == b:
        return f"{d1} de {months[m1 - 1]} de {y1}"
    if (y1, m1) == (y2, m2):
        return f"del {d1} al {d2} de {months[m1 - 1]} de {y1}"
    if y1 == y2:
        return f"del {d1} de {months[m1 - 1]} al {d2} de {months[m2 - 1]} de {y1}"
    return f"del {d1} de {months[m1 - 1]} de {y1} al {d2} de {months[m2 - 1]} de {y2}"


def date_range_text(start: YM, end: YM, d1: int = 0, d2: int = 0) -> str:
    """«marzo de 2015», «2015», «2015 a 2020», «marzo a junio de 2015», «marzo de 2015 a junio de 2020»; con días,
    «15 de abril de 2015», «del 15 de abril al 3 de mayo de 2015» (sin el día de una punta: el mes entero)."""
    if d1 or d2:
        a = f"{start[0]:04d}{start[1]:02d}{d1 or 1:02d}"
        b = f"{end[0]:04d}{end[1]:02d}{d2 or _month_len(*end):02d}"
        return days_text(a, b)
    months = photodates.MONTHS
    whole = start[1] == 1 and end[1] == 12
    if start == end:
        return f"{months[start[1] - 1]} de {start[0]}"
    if whole:
        return str(start[0]) if start[0] == end[0] else f"{start[0]} a {end[0]}"
    if start[0] == end[0]:
        return f"{months[start[1] - 1]} a {months[end[1] - 1]} de {start[0]}"
    return f"{months[start[1] - 1]} de {start[0]} a {months[end[1] - 1]} de {end[0]}"


def valid_mode(mode: str | None) -> bool:
    return mode in ALL_MODES or parse_filter(mode) is not None


def is_favorites(mode: str | None) -> bool:
    """Las favoritas de una carpeta o las de todas."""
    return mode in (FAVORITES, ALL_FAVORITES)


def mode_name(mode: str) -> str:
    """«solo fotos», «favoritas», «2015», ««perro» · 2015 a 2020 · solo videos»…"""
    f = parse_filter(mode)
    return MODE_NAMES.get(mode, mode) if f is None else f.name()


log = logging.getLogger("actividades")


class PhotosActivity(FavoritesMixin, MediaActivity):
    """Presentación con feh. Con ▲ se hace zoom: la presentación se pausa y las flechas recorren la foto."""

    id = "fotos"
    name = "Fotos"
    icon = "fotos.svg"
    procs = {"feh"}  # y su mpv, reconocido por su canal (pids)
    exts = IMAGE_EXT - {".heic"}  # feh (imlib2) no abre HEIC
    media_exts = exts | VIDEO_EXT  # la lista guardada tiene fotos y videos (cada modo toma lo suyo)
    empty_text = "Sin fotos: conectá un pendrive"
    play_label = "▶ Ver las fotos de esta carpeta"
    empty_in_folder = "No hay fotos en esta carpeta"
    unit = ("foto", "fotos")
    # feh pone en el título de su ventana qué foto muestra (%u = número, %l = total, %f = archivo):
    # así se puede mostrar en el panel con letra grande (azul).
    TITLE = "tele-cec fotos"
    TITLE_FORMAT = TITLE + "|%u|%l|%f"

    ZOOM_MAX = 12          # pasos de zoom (cada uno +25 % en feh): ~14 veces la foto ajustada
    ZOOM_MIN = -4          # y para alejar (Canal −): la foto más chica que la pantalla, hasta ~0,4 veces
    RENDER_DELAY = 0.6     # s sin moverse antes de redibujar suavizado
    # Atajos de feh: el teclado numérico desplaza la foto (las flechas solas cambian de foto o hacen zoom).
    SCROLL_KEYS = {"left": "KP_Left", "right": "KP_Right", "up": "KP_Up", "down": "KP_Down"}

    def __init__(self, cfg: dict[str, Any] | None = None):
        super().__init__(cfg)
        self._render_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Future | None = None
        self.current_folder: Path | None = None
        self.mode = "photos"
        self.kind_chosen = True   # (ver open: con OK sobre Fotos, lo de siempre, no se eligió qué se ve)
        self.viewer = str(self.cfg.get("viewer") or "mpv").lower()
        self.mpv = Mpv(LOG_DIR / "fotos-mpv.sock")
        self.on_video: Callable[[bool], Awaitable[None]] | None = None  # suena un video / ya no
        self._video_now = False
        self.rotation = 0
        self._mpv_dirty = False
        self.fail_text = ""
        self.searcher = PhotoSearch(self.cfg.get("search_dir") or None)  # buscar por texto (ver photosearch.py)
        # El índice de esa búsqueda, al día de fondo sin usar la TV (ver photoindex.py); [apps.fotos] search_skip:
        # carpetas que no se indexan.
        self.indexer = PhotoIndexer(self.searcher.dir, [str(x) for x in self.cfg.get("search_skip") or []])
        # Las caras (quién está en cada foto: ver faces.py), si está la base: [apps.fotos] faces, faces_dir y
        # faces_root (la carpeta a la que son relativas las rutas de la base).
        self.faces = faces.FaceDB(self.cfg.get("faces_dir") or None, self.faces_root())
        # Las caras de las fotos nuevas, de fondo sin usar la TV (ver faceindex.py)
        self.faceindexer = FaceIndexer(self.faces.dir, self.faces.root, [str(x) for x in self.cfg.get("search_skip") or []])
        self._filter_label = ""           # arriba a la izquierda: el filtro y el orden de lo que se mira
        self.show_filter = self._load_show_filter()   # mostrarlo o no (8 en el control)
        self._trips: tuple | None = None  # los viajes (ver trip_list)
        self._filter_sent: str | None = None
        self._paused_sent: bool | None = None   # el «En pausa» de arriba a la derecha (ver _send_paused)
        self.search_found: dict[str, tuple[str, int]] = {}   # {lo buscado: (en inglés, cuántas)} para los avisos
        self.random_order = False   # la presentación abierta va al azar (la lista ya se mezcló)
        self._show_year = False     # «Un día como hoy»: el año de cada foto en una esquina
        self.show_date = self._load_show_date()   # la fecha de cada foto en una esquina (CC en el control)
        self.show_names = self._load_show_names()   # quiénes están, abajo a la izquierda (también con CC)
        self._names_path = ""
        self._names_shown = False   # si quedaron nombres escritos (para no mandar a borrar lo que no está)
        self._corner_path = ""      # de qué foto es lo que dice la esquina
        self._favorites: list[str] | None = None   # las guardadas con 1 (ver favorites.py)
        self.order: str | None = self._load_order()   # el elegido con 2 (None: el de siempre, según el modo)
        self.order_now = "random"   # el que tiene la presentación abierta
        self._buckets: tuple | None = None   # «Por fecha»: (sello, por mes, rangos, cuándo, videos) (ver date_buckets)
        self.reset_view()
        self._restore_open()

    # ------------------------------------------------------------ la presentación abierta, si se reinicia el servicio
    # Al instalar una versión nueva se reinicia el servicio pero la presentación sigue: sin esto no se sabía de qué
    # carpeta ni con qué modo era, y ▼, 2, 3… decían que no había otros modos.
    def _open_file(self) -> Path:
        return LOG_DIR / OPEN_FILE

    def _save_open(self) -> None:
        state = {"pids": self.pids(fresh=True), "folder": str(self.current_folder), "mode": self.mode,
                 "random": self.random_order, "order": self.order_now}
        try:
            self._open_file().write_text(json.dumps(state, ensure_ascii=False), "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude anotar la presentación abierta (%s)", exc)

    def _restore_open(self) -> None:
        try:
            state = json.loads(self._open_file().read_text("utf-8"))
            mine = set(state["pids"]) & set(self.pids(fresh=True))  # la misma presentación (no otra abierta después)
            folder, mode = Path(state["folder"]), str(state["mode"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if not mine:
            return
        self.current_folder, self.mode = folder, mode
        self.random_order = bool(state.get("random"))
        self.order_now = str(state.get("order") or self.order_now)
        self._show_year = mode == TODAY
        self._filter_label = self.filter_text(mode)
        log.info("Fotos: sigue abierta la presentación de %s (%s)", describe_folder(folder), mode_name(mode))

    def favorites_file(self) -> Path:  # las favoritas (1 en el control): ver favorites.py
        return DATA_DIR / FAVORITES_FILE

    # ------------------------------------------------------------ la fecha en la esquina
    def _show_date_file(self) -> Path:
        return LOG_DIR / SHOW_DATE_FILE

    def _load_show_date(self) -> bool:
        """Lo último que se eligió con CC (o, si nunca se tocó, [apps.fotos] show_date)."""
        try:
            return self._show_date_file().read_text("utf-8").strip() == "si"
        except OSError:
            return bool(self.cfg.get("show_date", False))

    def _save_show_date(self) -> None:
        f = self._show_date_file()
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("si\n" if self.show_date else "no\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar si va la fecha en la esquina (%s)", exc)

    def _load_show_names(self) -> bool:
        """Lo último que se eligió con CC (o, si nunca se tocó, [apps.fotos] show_names)."""
        try:
            return (LOG_DIR / SHOW_NAMES_FILE).read_text("utf-8").strip() == "si"
        except OSError:
            return bool(self.cfg.get("show_names", False))

    def _save_show_names(self) -> None:
        f = LOG_DIR / SHOW_NAMES_FILE
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("si\n" if self.show_names else "no\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar si van los nombres en la esquina (%s)", exc)

    # ------------------------------------------------------------ el filtro y el orden arriba (8)
    def _show_filter_file(self) -> Path:
        return LOG_DIR / SHOW_FILTER_FILE

    def _load_show_filter(self) -> bool:
        """Lo último que se eligió con 8 (o, si nunca se tocó, [apps.fotos] show_filter)."""
        try:
            return self._show_filter_file().read_text("utf-8").strip() != "no"
        except OSError:
            return bool(self.cfg.get("show_filter", True))

    def filter_text(self, mode: str | None = None) -> str:
        """Arriba a la izquierda, siempre igual: qué se mira y en qué orden («Filtro: «perro» · solo fotos · Orden:
        al azar», «Sin filtro: fotos y videos · Orden: carpeta por carpeta», «Favoritas · Orden: …»)."""
        mode = self.mode if mode is None else mode
        flt = parse_filter(mode)
        if flt:
            what = "Filtro: " + flt.name()
        elif mode == TODAY:
            what = "Un día como hoy"
        elif is_favorites(mode):
            what = "★ Favoritas"
        else:
            what = "Sin filtro: " + MODE_NAMES.get(mode, mode)
        return f"{what} · Orden: {ORDER_NAMES.get(self.order_now, self.order_now)}"

    async def _send_filter(self) -> None:
        """Manda (o saca) el texto de arriba a la izquierda, si cambió."""
        want = self._filter_label if self.show_filter else ""
        if self._filter_sent != want:
            self._filter_sent = want
            await self.mpv.command("script-message-to", CORNER, "filter", want)

    async def toggle_filter(self) -> bool | None:
        """8 en el control: muestra u oculta el filtro y el orden (y lo recuerda). None: con feh no se puede."""
        if self.backend != "mpv":
            return None
        self.show_filter = not self.show_filter
        f = self._show_filter_file()
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("si\n" if self.show_filter else "no\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar si va el filtro arriba (%s)", exc)
        await self._send_filter()
        log.info("Fotos: filtro y orden arriba %s", "sí" if self.show_filter else "no")
        return self.show_filter

    # ------------------------------------------------------------ el orden (2 en el control)
    def _order_file(self) -> Path:
        return LOG_DIR / ORDER_FILE

    def _count_file(self) -> Path:
        return LOG_DIR / SEARCH_COUNT_FILE

    def _kind_file(self) -> Path:
        return LOG_DIR / KIND_FILE

    def base_filter(self) -> Filter:
        """El filtro de lo que se está mirando, para lo que se abre encima (3, 4, 0, 7, el mapa, las caras): lo
        demás sigue igual. Qué se ve, solo si se eligió (con OK sobre Fotos, lo de siempre, queda «fotos y
        videos»: el ▶ pregunta)."""
        flt = parse_filter(self.mode)
        if flt:
            return flt
        return Filter(self.mode if self.mode in MODES and getattr(self, "kind_chosen", True) else "mixed")

    def last_kind(self) -> str:
        """Con qué arranca «▶ Ver esta carpeta»: lo último que se eligió con ▼ (solo fotos si nunca)."""
        try:
            got = self._kind_file().read_text("utf-8").strip()
        except OSError:
            return "photos"
        return got if got in MODES else "photos"

    def set_last_kind(self, kind: str) -> None:
        if kind not in MODES:
            return
        try:
            self._kind_file().parent.mkdir(parents=True, exist_ok=True)
            self._kind_file().write_text(f"{kind}\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar qué se mira (%s)", exc)

    def search_results(self) -> int:
        """Cuántas fotos muestra una búsqueda por texto: lo último elegido (en Buscar, o en el celular) o, si nunca se
        eligió, [apps.fotos] search_results (80)."""
        try:
            n = int(self._count_file().read_text("utf-8").strip())
        except (OSError, ValueError):
            n = int(self.cfg.get("search_results", 80) or 80)
        return max(1, min(n, 5000))

    def set_search_results(self, n: int) -> None:
        f = self._count_file()
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"{max(1, min(int(n), 5000))}\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar cuántas fotos muestra una búsqueda (%s)", exc)

    def next_search_results(self) -> int:
        """La cantidad que sigue (40 → 80 → 150 → 300 → 600 → 40)."""
        n = self.search_results()
        return next((c for c in SEARCH_COUNTS if c > n), SEARCH_COUNTS[0])

    def _load_order(self) -> str | None:
        """Lo último que se eligió con 2 (o [apps.fotos] order; None: el de siempre)."""
        try:
            got = self._order_file().read_text("utf-8").strip()
        except OSError:
            got = str(self.cfg.get("order") or "")
        return got if got in ORDERS else None

    def set_order(self, order: str) -> None:
        self.order = order if order in SEARCH_ORDERS else None
        f = self._order_file()
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"{self.order or ''}\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar el orden (%s)", exc)

    def next_order(self, mode: str | None = None) -> str:
        """El que sigue al de la presentación abierta (2 en el control); con una búsqueda por texto, también «de
        la más parecida a la menos»."""
        f = parse_filter(self.mode if mode is None else mode)
        orders = SEARCH_ORDERS if f and f.q else ORDERS
        return orders[(orders.index(self.order_now) + 1) % len(orders)] if self.order_now in orders else orders[0]

    def planned_order(self, mode: str) -> str:
        """El orden con que va a arrancar ese modo, para avisarlo antes de abrir ("" = carpeta por carpeta o al
        azar según si hay subcarpetas: se sabe recién al armar la lista)."""
        if self.order and (self.order != "relevance" or parse_search_mode(mode)):
            return self.order
        if mode in MODES:
            return "random" if self.shuffle else ""
        return self.default_order(mode, [])

    def default_order(self, mode: str, files: list[str]) -> str:
        """El de siempre (sin elegir con 2): al azar si las fotos están en varias carpetas (o con shuffle = true),
        si no carpeta por carpeta; «Un día como hoy» al azar (o del año más viejo, con today_shuffle = false);
        «Por fecha», de la más vieja; Favoritas, en el orden en que se guardaron (al azar solo con shuffle = true)."""
        if mode == TODAY:
            return "random" if self.cfg.get("today_shuffle", True) else "oldest"
        if is_favorites(mode):
            return "random" if self.shuffle else "saved"
        f = parse_filter(mode)
        if f and f.q:
            return "relevance"  # de la más parecida a la menos
        if f:
            return "oldest"
        return "random" if self.shuffled_order(files) else "folder"

    def date_sort(self, files: list[str], newest: bool = False) -> list[str]:
        """Por la fecha que se sepa (del nombre, de la foto o de las carpetas); las que no tienen fecha, al final."""
        known = photodates.dates().known(files)
        dated, undated = [], []
        for f in files:
            parts = photodates.date_parts(f, known.get(f))
            if parts is None:
                undated.append(f)
            else:
                dated.append(((parts[0], parts[1] or 0, parts[2] or 0, _date_key(f)), f))
        dated.sort(key=lambda kf: kf[0], reverse=newest)
        return [f for _k, f in dated] + undated

    def arrange(self, files: list[str], mode: str) -> list[str]:
        """Ordena la presentación según el orden elegido (o el de siempre para ese modo): deja order_now y
        random_order (la mezcla la hace open, para empezar por la foto que se veía)."""
        order, out = self.ordered(files, mode)
        self.order_now = order
        self.random_order = order == "random" and len(files) > 1
        return out

    def ordered(self, files: list[str], mode: str) -> tuple[str, list[str]]:
        """(el orden, la lista ordenada) como la arma la presentación, sin tocar nada de la que se ve (también para
        mirar «solo en el celular»). Al azar vuelve sin mezclar: la mezcla la hace quien la usa (mix). Con fechas
        que eligen un día, las de fecha aproximada (sin ese día) van al final, en el mismo orden."""
        order = self.order or self.default_order(mode, files)
        if order == "relevance" and not parse_search_mode(mode):
            order = self.default_order(mode, files)  # «por parecido» sin una búsqueda: el de siempre de ese modo
        if len(files) < 2:
            order = self.order or "folder"
        tail = self.approx_tail(files, mode)
        if tail:
            head = [f for f in files if f not in tail]
            return order, self._ordered(head, mode, order) + self._ordered([f for f in files if f in tail], mode, order)
        return order, self._ordered(files, mode, order)

    def approx_tail(self, files: list[str], mode: str) -> set[str]:
        """Con fechas que eligen un día: las de fecha aproximada (de las que no se sabe el día), que van al final."""
        flt = parse_filter(mode)
        if flt is None or not flt.has_days:
            return set()
        known = photodates.dates().known(files)
        out = set()
        for f in files:
            parts = photodates.date_parts(f, known.get(f))
            if parts is None or not parts[2] or parts[3]:
                out.add(f)
        return out

    def mix(self, files: list[str], mode: str, rnd: random.Random | None = None) -> list[str]:
        """Al azar: mezcladas, pero las de fecha aproximada (ver approx_tail) siguen al final."""
        rnd = rnd or random.Random()
        tail = self.approx_tail(files, mode)
        head, rest = [f for f in files if f not in tail], [f for f in files if f in tail]
        rnd.shuffle(head)
        rnd.shuffle(rest)
        return head + rest

    def _ordered(self, files: list[str], mode: str, order: str) -> list[str]:
        if order in ("oldest", "newest"):
            return self.date_sort(files, newest=order == "newest")
        if order == "folder" and mode not in MODES:  # (en los otros modos mode_files ya viene carpeta por carpeta)
            out: list[str] = []
            by_dir: dict[str, list[str]] = {}
            for f in files:
                by_dir.setdefault(os.path.dirname(f), []).append(f)
            for d in sorted(by_dir):
                out += sorted(by_dir[d], key=_date_key)
            return out
        return files  # al azar (open la mezcla), carpeta por carpeta (mode_files ya viene así), como se guardaron
        #               o por parecido (la búsqueda ya viene así)

    def plan_index(self, ix: Any = None) -> bool:
        """Compara las listas guardadas de las carpetas de Fotos con el índice de la búsqueda (o con la base de caras:
        ix = self.faceindexer) (en un hilo)."""
        listed: list[str] = []
        roots: list[str] = []
        for root in self.roots():
            try:
                listed += [ln for ln in self.list_file(root).read_text(encoding="utf-8").splitlines() if ln]
            except OSError:
                continue  # todavía no se recorrió: no se toca lo de esa carpeta
            roots.append(str(root))
        if not roots:
            return False
        try:   # lo movido, renombrado o convertido sigue con lo ya calculado (antes de decidir qué indexar)
            photomoves.follow(self, listed, roots)
        except Exception:  # noqa: BLE001  (si falla, se indexa como siempre)
            log.exception("Fotos: no pude seguir las fotos movidas")
        # Solo la colección (faces_root; con index_scope = "todas", todas para la búsqueda): las otras carpetas
        # (pendrives, copias…) se miran pero no se indexan. Las caras, siempre solo la colección.
        if ix is not None or not self.index_all():
            roots = [r for r in roots if self._overlaps(r, self.faces_root())]
            prefix = self.faces_root().rstrip("/") + "/"
            listed = [f for f in listed if f.startswith(prefix)]
        if not roots:
            return False
        if ix is None and not self.index_all():   # lo que quedó de afuera de la colección se saca del índice
            return self.indexer.plan(listed, roots, keep=self.faces_root())
        return (ix or self.indexer).plan(listed, roots)

    def only_kind(self, files: list[str], kind: str) -> list[str]:
        """Solo las fotos (photos), solo los videos (videos) o todo (mixed)."""
        if kind == "photos":
            return [f for f in files if os.path.splitext(f)[1].lower() in self.exts]
        if kind == "videos":
            return [f for f in files if is_video(f)]
        return files

    # ------------------------------------------------------------ filtros: texto, fechas y qué se ve
    async def filter_files(self, folder: Path, flt: Filter) -> list[str] | None:
        """Lo que pasa el filtro (todo junto: personas, fechas, días de un viaje, lugar, texto, qué se ve). Con
        texto, las más parecidas de las que pasan lo demás; sin texto, en el orden de la primera condición. None si
        el buscador no anda. La misma búsqueda suele pedirse dos veces seguidas (contar cuántas fotos y videos hay
        para «¿Qué ver?» y después abrirla; con texto, antes del cartel y al abrir): queda guardada un rato, mientras
        no cambien la lista ni las caras. Sin texto se guarda con fotos y videos, y se elige qué ver al final."""
        key = (str(folder), flt if flt.q else flt.replace(kind="mixed"), self.search_results() if flt.q else 0)
        try:
            st = self.list_file(folder).stat()
            stamp: tuple = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = ()
        fdb = getattr(self, "faces", None)
        if flt.people and fdb is not None:
            stamp += fdb._stamp()
        cache = self.__dict__.setdefault("_filter_cache", {})
        hit = cache.get(key)
        if hit is not None and hit[0] == stamp and time.monotonic() - hit[1] < FILTER_CACHE_S:
            log.info("Filtro: el mismo de recién, ya calculado (%d)", len(hit[2]))
            files = list(hit[2])
        else:
            files = await self._filter_files(folder, key[1])
            if files is None:
                return None
            for k in [k for k, v in cache.items() if time.monotonic() - v[1] >= FILTER_CACHE_S]:
                del cache[k]
            cache[key] = (stamp, time.monotonic(), list(files))
        return files if flt.q else self.only_kind(files, flt.kind)

    async def _filter_files(self, folder: Path, flt: Filter) -> list[str] | None:
        lists: list[list[str]] = []
        # Cuánto tarda cada paso, al registro (ver PENDIENTES.md). Personas, viaje y fechas usan índices; el lugar y el
        # texto buscan solo entre lo que pasó lo demás.
        took: list[str] = []
        t_all = time.monotonic()

        async def step(name: str, fn, *args) -> None:
            t0 = time.monotonic()
            got = await asyncio.to_thread(fn, folder, *args)
            lists.append(got)
            took.append(f"{name} {time.monotonic() - t0:.2f} s ({len(got)})")
        if flt.people:
            fdb = getattr(self, "faces", None)
            if fdb is not None:
                fdb.alone_s = None
            await step("personas", self.people_files, flt.people, flt.levels(), flt.alone)
            alone_s = getattr(fdb, "alone_s", None)
            if flt.alone and isinstance(alone_s, float):
                took[-1] += f" [sin nadie más {alone_s:.2f} s]"
        if flt.days:
            await step("viaje", self.day_files, *flt.days)
        if flt.dated:
            assert flt.start and flt.end
            await step("fechas", self.date_files, flt.start, flt.end, flt.d1, flt.d2)
        if flt.near:   # entre las que dejaron los de antes (el lugar recorre una por una: con pocas, al instante)
            among: set[str] | None = None
            for lst in lists:
                among = set(lst) if among is None else among & set(lst)
            await step("lugar", self.place_files, flt.near, among)
        t0 = time.monotonic()
        allowed = None
        for lst in lists[1:] if not flt.q else lists:
            allowed = set(lst) if allowed is None else allowed & set(lst)
        if len(lists) > 1:
            took.append(f"cruzar {time.monotonic() - t0:.2f} s")

        def report(n: int | None) -> None:
            if len(took) > 1 or flt.q:
                log.info("Filtro: %s · total %.2f s (%s)", " · ".join(took), time.monotonic() - t_all,
                         "sin buscador" if n is None else f"quedan {n}")
        if flt.q:
            kind = flt.kind
            exts = self.exts

            def keep(path: str) -> bool:
                if allowed is not None and path not in allowed:
                    return False
                if kind == "photos":
                    return os.path.splitext(path)[1].lower() in exts
                return kind != "videos" or is_video(path)
            t0 = time.monotonic()
            found = await self.search_files(folder, flt.q, None if allowed is None and kind == "mixed" else keep,
                                            only=allowed)
            took.append(f"texto {time.monotonic() - t0:.2f} s" + (f" (entre {len(allowed)})" if allowed is not None else ""))
            report(None if found is None else len(found))
            return found
        files = lists[0] if lists else []
        if allowed is not None:
            files = [f for f in files if f in allowed]
        files = self.only_kind(files, flt.kind)
        report(len(files))
        return files

    def trip_list(self, folder: Path) -> list[dict[str, Any]]:
        """Los viajes (ver trips.py), del más nuevo al más viejo: [{"trip": Trip, "photos": n, "videos": n}] con
        cuántas fotos y videos hay esos días (todas, también las sin GPS). Se recuerda mientras no cambie lo que se
        sabe de las fotos."""
        files = self.mode_files(folder, "mixed")
        known = photodates.dates().known(files)
        gps = photoplaces.places().known(files)
        names = placenames.names()
        names.ensure()
        key = (str(folder), len(files), len(known), len(gps), names.available())
        if self._trips is not None and self._trips[0] == key:
            return self._trips[1]
        per_day: dict[str, list[int]] = {}
        dated_gps = []
        for f in files:
            parts = photodates.date_parts(f, known.get(f))
            if not (parts and parts[2] and not parts[3]):
                continue
            day = f"{parts[0]:04d}{parts[1]:02d}{parts[2]:02d}"
            c = per_day.setdefault(day, [0, 0])
            c[1 if is_video(f) else 0] += 1
            if f in gps:
                dated_gps.append((day, gps[f]))

        def name_of(lat: float, lon: float) -> str | None:
            found = names.nearest(lat, lon) if names.available() else None
            return found[0] if found else None
        out = []
        for t in trips.find(dated_gps, name_of, float(self.cfg.get("trip_km", 40) or 40)):
            n = [sum(c[i] for d, c in per_day.items() if t.first <= d <= t.last) for i in (0, 1)]
            out.append({"trip": t, "photos": n[0], "videos": n[1]})
        self._trips = (key, out)
        return out

    def hidden_places(self) -> list[str]:
        """Los lugares ocultos en la lista de Viajes («Mar del Plata»: los de casa de veraneo, por ejemplo)."""
        try:
            lines = (LOG_DIR / HIDDEN_PLACES_FILE).read_text("utf-8").splitlines()
        except OSError:
            return []
        return [x.strip() for x in lines if x.strip()]

    def set_place_hidden(self, place: str, hidden: bool) -> bool:
        """Oculta (o vuelve a mostrar) todos los viajes a ese lugar. False si no se pudo guardar."""
        place = place.strip()
        now = [p for p in self.hidden_places() if p != place] + ([place] if hidden and place else [])
        f = LOG_DIR / HIDDEN_PLACES_FILE
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("".join(p + "\n" for p in now), "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude guardar los lugares ocultos de Viajes (%s)", exc)
            return False
        log.info("Fotos: viajes a %s %s", place, "ocultos" if hidden else "otra vez a la vista")
        return True

    def day_files(self, folder: Path, first: str, last: str) -> list[str]:
        """Las de la lista de esa carpeta sacadas de un día a otro («AAAAMMDD»), de las que se sabe el día."""
        files = self.mode_files(folder, "mixed")
        known = photodates.dates().known(files)
        out = []
        for f in files:
            parts = photodates.date_parts(f, known.get(f))
            if parts and parts[2] and not parts[3]:
                day = f"{parts[0]:04d}{parts[1]:02d}{parts[2]:02d}"
                if first <= day <= last:
                    out.append(f)
        return out

    def faces_root(self) -> str:
        """La carpeta a la que son relativas las rutas de la base de caras: [apps.fotos] faces_root, o si no la primera
        de `folders` sin comodines (fija, esté montada o no: si cambia, la base deja de coincidir con las fotos)."""
        if self.cfg.get("faces_root"):
            return str(Path(os.path.expanduser(str(self.cfg["faces_root"]))))
        for f in self.cfg.get("folders") or []:
            if not any(ch in str(f) for ch in "*?["):
                return str(Path(os.path.expanduser(str(f))))
        return str(Path.home() / "Imágenes")

    def index_all(self) -> bool:
        """[apps.fotos] index_scope = "todas": el índice de la búsqueda y las ubicaciones, de todas las carpetas de
        Fotos; "coleccion" (lo de siempre): solo de la colección (faces_root). Las caras son siempre solo de la
        colección (las rutas de la base son relativas a ella)."""
        return str(self.cfg.get("index_scope") or "coleccion").strip().lower() in ("todas", "all")

    def in_collection(self, files: list[str]) -> list[str]:
        """Las que se indexan para buscar por texto y a las que se les lee de fondo la ubicación: las de la colección
        predeterminada (faces_root), o todas con index_scope = "todas". Las de otras carpetas se miran igual."""
        if self.index_all():
            return files
        prefix = self.faces_root().rstrip("/") + "/"
        return [f for f in files if f.startswith(prefix)]

    @staticmethod
    def _overlaps(folder: Path | str, base: str) -> bool:
        """Si la carpeta es `base`, está adentro o la contiene (en ese caso, parte de lo que se mira es de `base`)."""
        a, b = str(folder).rstrip("/"), base.rstrip("/")
        return a == b or a.startswith(b + "/") or b.startswith(a + "/")

    def heavy_in(self, folder: Path | str) -> bool:
        """Si en esa carpeta hay índice de búsqueda y ubicaciones (ver in_collection)."""
        return self.index_all() or self._overlaps(folder, self.faces_root())

    def search_in(self, folder: Path | str) -> bool:
        """Buscar por texto en esa carpeta: está el buscador y la carpeta se indexa."""
        return self.searcher.installed() and self.heavy_in(folder)

    def places_in(self, folder: Path | str) -> bool:
        """Filtrar por lugar, el mapa y los viajes en esa carpeta: se leen las ubicaciones y la carpeta se indexa."""
        return bool(self.cfg.get("places", True)) and self.heavy_in(folder)

    def faces_in(self, folder: Path | str) -> bool:
        """Elegir por personas en esa carpeta: está la base de caras y la carpeta es (o tiene parte de) la colección."""
        return self.faces_on() and self._overlaps(folder, self.faces_root())

    def can_search_in(self, folder: Path | str) -> bool:
        """Si en esa carpeta hay algo que buscar (texto, personas o lugar) además de filtrar por fechas y por fotos o
        videos: en las de afuera de la colección (pendrives, carpetas de red sueltas) no."""
        return self.search_in(folder) or self.faces_in(folder) or self.places_in(folder)

    def filter_title(self, folder: Path | str) -> str:
        """«Buscar y filtrar», o solo «Filtrar» donde no hay nada que buscar (ver can_search_in)."""
        return "Buscar y filtrar" if self.can_search_in(folder) else "Filtrar"

    def faces_on(self) -> bool:
        """Si se puede filtrar por personas (está la base de caras y no se apagó con [apps.fotos] faces = false)."""
        return bool(self.cfg.get("faces", True)) and self.faces.available()

    def people_files(self, folder: Path, people: tuple[int, ...], match: int | list[int] = faces.MATCH_DEFAULT,
                     alone: bool = False) -> list[str]:
        """Las de la lista de esa carpeta donde están todas esas personas (match: qué caras cuentan, una para todas o
        una por persona, ver faces; alone: y ninguna otra cara)."""
        files = self.mode_files(folder, "mixed")
        have = self.faces.files_with(people, match, alone) if self.faces_on() else set()
        return [f for f in files if f in have]

    def place_files(self, folder: Path, near: tuple[float, float, float], among: set[str] | None = None) -> list[str]:
        """Las de la lista de esa carpeta sacadas a menos de near[2] km de (near[0], near[1]) (de las que ya se
        sabe la ubicación: se leen de fondo, ver photoplaces). among: solo entre esas (las que pasan otros filtros)."""
        files = self.mode_files(folder, "mixed")
        if among is not None:
            files = [f for f in files if f in among]
        return photoplaces.places().near(files, (near[0], near[1]), near[2])

    def filter_fail_text(self, flt: Filter | None) -> str:
        if flt is None:
            return "No hay nada para mostrar"
        what = {"photos": "fotos", "videos": "videos"}.get(flt.kind, "nada" if flt.q else "fotos")
        if flt.q:
            return f"No hay {what} para {' · '.join(flt.parts_text(kind=False))}"
        return f"No hay {what} de {' · '.join(flt.parts_text(kind=False))}"

    async def search_files(self, folder: Path, q: str, keep: Callable[[str], bool] | None = None,
                           only: set[str] | None = None) -> list[str] | None:
        """Las fotos y videos más parecidos a lo buscado que están en la lista de esa carpeta (y que pasan `keep`,
        si se da: las fechas, solo fotos…), del más parecido al menos ([apps.fotos] search_results, 80 si no se
        dice). only: las que pasan los otros filtros (personas, fechas…): se buscan solo entre ellas, así no queda
        afuera ninguna por no estar entre las mejores de todas. None si el buscador no anda."""
        n = self.search_results()
        if only is not None:
            if not only:
                return []
            found = await self.searcher.search(q, n * 3, only=only)
        else:
            # De más: algunas pueden no estar en esta carpeta; con otro filtro, muchas más (las mejores de esas fechas).
            found = await self.searcher.search(q, n * 3 if keep is None else SEARCH_WIDE)
        if found is None:
            return None
        en, results = found

        def pick() -> list[str]:
            try:
                have = set(self.list_file(folder).read_text(encoding="utf-8").splitlines())
            except OSError:
                have = set()
            return [p for p, _s in results if p in have and (keep is None or keep(p))][:n]
        files = await asyncio.to_thread(pick)
        self.search_found[q] = (en, len(files))
        return files

    # ------------------------------------------------------------ «Por fecha»
    def date_buckets(self, folder: Path) -> dict[tuple[int, int], list[str]] | None:
        """{(año, mes): archivos} de la lista guardada (mes 0: se sabe el año pero no el mes); las de un rango de
        años («1980-2000») van aparte (date_ranges) y las sin fecha no entran. None si la carpeta todavía no se
        recorrió. Sin mpv, solo fotos."""
        lst = self.list_file(folder)
        try:
            mtime = lst.stat().st_mtime
        except OSError:
            return None
        # Una por carpeta (hay varias configuradas); self._buckets queda en la de la última pregunta (date_ranges)
        by_folder = self.__dict__.setdefault("_buckets_by", {})
        b = by_folder.get(str(folder))
        if b is not None and b[0][:2] == (str(folder), mtime) and time.monotonic() - b[3] < BUCKETS_FRESH_S:
            self._buckets = b
            return b[1]  # recién armado (el selector de fechas pregunta con cada tecla): sin volver a leer la lista
        try:
            files = [ln for ln in lst.read_text(encoding="utf-8").splitlines() if ln]
        except OSError:
            return None
        if not self.use_mpv(DATE):
            files = [f for f in files if os.path.splitext(f)[1].lower() in self.exts]
        # Se rehace si cambió la lista o se supieron más fechas (contarlas es al instante; revisar las de cada una de
        # la lista, no: ~0,7 s en la Pi con ~56.000).
        stamp = (str(folder), mtime, len(files), photodates.dates().count())
        if b is not None and b[0] == stamp:
            self._buckets = by_folder[str(folder)] = (stamp, b[1], b[2], time.monotonic(), b[4], b[5])
            return b[1]
        known = photodates.dates().known(files)
        out: dict[tuple[int, int], list[str]] = {}
        ranges: dict[tuple[int, int], list[str]] = {}
        by_day: dict[tuple[int, int], dict[int, list[str]]] = {}   # de cada mes, por día (0: no se sabe el día)
        for f in files:
            parts = photodates.date_parts(f, known.get(f))
            if parts is None:
                continue
            if parts[3]:
                ranges.setdefault((parts[0], parts[3]), []).append(f)
            else:
                out.setdefault((parts[0], parts[1] or 0), []).append(f)
                if parts[1]:
                    by_day.setdefault((parts[0], parts[1]), {}).setdefault(parts[2] or 0, []).append(f)
        videos = {k: sum(1 for f in fs if is_video(f)) for d in (out, ranges) for k, fs in d.items()}
        self._buckets = by_folder[str(folder)] = (stamp, out, ranges, time.monotonic(), videos, by_day)
        return out

    def date_ranges(self, folder: Path) -> dict[tuple[int, int], list[str]]:
        """{(desde, hasta): archivos} de las que solo se sabe que son de entre dos años («1900-1980/»)."""
        if self.date_buckets(folder) is None or self._buckets is None:
            return {}
        return self._buckets[2]

    def _edge_days(self, k: YM, start: YM, end: YM, d1: int, d2: int) -> tuple[list[str], list[str]] | None:
        """En un mes de la punta de unas fechas con día (abril, en «del 15 de abril al 3 de mayo»): (las de esos días,
        las de ese mes sin día: podrían ser de cualquiera). None si ese mes entra entero."""
        lo = d1 if k == start and d1 else 1
        hi = d2 if k == end and d2 else 31
        if lo == 1 and hi == 31:
            return None
        days = (self._buckets[5] if self._buckets is not None else {}).get(k, {})
        return [f for d, fs in sorted(days.items()) if d and lo <= d <= hi for f in fs], list(days.get(0, []))

    def date_files(self, folder: Path, start: YM, end: YM, d1: int = 0, d2: int = 0) -> list[str]:
        """Los archivos de `start` a `end` ((año, mes), los dos incluidos; d1 y d2: desde y hasta qué día de esos
        meses, 0 = el mes entero), con las de fecha aproximada que podrían ser de esas fechas: las que solo tienen el
        año (2015 entra en marzo de 2015), un rango de años («entre 1900 y 1980» entra en 1950) o, con días, el mes
        (abril de 2015 entra en el 15 de abril). Primero las aproximadas."""
        buckets = self.date_buckets(folder) or {}
        approx = [f for (r0, r1), fs in sorted(self.date_ranges(folder).items()) if r0 <= end[0] and r1 >= start[0]
                  for f in fs]
        approx += [f for (y, m), fs in sorted(buckets.items()) if not m and start[0] <= y <= end[0] for f in fs]
        exact: list[str] = []
        for k, fs in sorted(buckets.items()):
            if not k[1] or not start <= k <= end:
                continue
            edge = self._edge_days(k, start, end, d1, d2) if (d1 or d2) else None
            if edge is None:
                exact += fs
            else:
                exact += edge[0]
                approx += edge[1]
        return approx + exact

    def date_count(self, folder: Path, start: YM, end: YM, d1: int = 0, d2: int = 0) -> tuple[int, int, int]:
        """(fotos, videos, cuántas de esas con fecha aproximada) de `start` a `end` (como date_files, sin armar
        la lista: con cada tecla del selector)."""
        buckets = self.date_buckets(folder)
        if buckets is None or self._buckets is None:
            return 0, 0, 0
        ranges, videos = self._buckets[2], self._buckets[4]
        keys = [k for k in buckets if (start <= k <= end if k[1] else start[0] <= k[0] <= end[0])]
        rkeys = [r for r in ranges if r[0] <= end[0] and r[1] >= start[0]]
        total = vids = exact = 0
        for k in keys:
            edge = self._edge_days(k, start, end, d1, d2) if (k[1] and (d1 or d2)) else None
            if edge is None:
                total += len(buckets[k])
                vids += videos.get(k, 0)
                exact += len(buckets[k]) if k[1] else 0
            else:
                total += len(edge[0]) + len(edge[1])
                vids += sum(1 for f in edge[0] + edge[1] if is_video(f))
                exact += len(edge[0])
        total += sum(len(ranges[r]) for r in rkeys)
        vids += sum(videos.get(r, 0) for r in rkeys)
        return total - vids, vids, total - exact

    def date_years(self, folder: Path) -> tuple[int, int] | None:
        """(el año más viejo, el más nuevo) que se sabe de las fotos; None si no se sabe ninguno."""
        years = [y for y, _m in self.date_buckets(folder) or {}]
        years += [y for r in self.date_ranges(folder) for y in r]
        return (min(years), max(years)) if years else None

    def _corner_on(self) -> bool:
        return self.show_date or self._show_year

    async def toggle_date(self) -> tuple[bool, bool] | None:
        """CC en el control: nada → la fecha (abajo a la derecha) → la fecha y los nombres de las caras (abajo a la
        izquierda) → solo los nombres → nada (y lo recuerda). Sin la base de caras, solo prende o apaga la fecha.
        (fecha, nombres) como quedó; None: con feh no se puede."""
        if self.backend != "mpv":
            return None
        if not self.faces_on():
            date, names = not self.show_date, self.show_names
        else:
            date, names = {(False, False): (True, False), (True, False): (True, True),
                           (True, True): (False, True), (False, True): (False, False)}[(self.show_date, self.show_names)]
        if date != self.show_date:
            self.show_date = date
            self._save_show_date()
        if names != self.show_names:
            self.show_names = names
            self._save_show_names()
        path = await self.mpv.get("path")
        if path:
            await self._update_corner(str(path))
            await self._update_names(str(path))
        log.info("Fotos: fecha en la esquina %s, nombres %s", "sí" if date else "no", "sí" if names else "no")
        return date, names

    def names_level(self) -> int:
        """[apps.fotos] names_level: qué nombres van en la esquina (0 solo los puestos ✓; 1 y las muy parecidas;
        2 también «?»; 3 también «??», el de siempre)."""
        try:
            return max(0, min(3, int(self.cfg.get("names_level", 3))))
        except (TypeError, ValueError):
            return 3

    async def _update_names(self, path: str) -> None:
        """Abajo a la izquierda (tele_cec_corner.lua): quiénes están en esa foto o video, si están prendidos los
        nombres (CC) y hay base de caras."""
        self._names_path = path
        lines: list[str] = []
        if self.show_names and self.faces_on():
            try:
                names = await asyncio.to_thread(self.faces.names_seen, path, self.names_level())
            except Exception as exc:  # noqa: BLE001  (la base ocupada o rota: la presentación sigue)
                log.warning("Fotos: no pude leer las caras de %s (%s)", path, exc)
                names = []
            if self._names_path != path:
                return  # ya pasó a otra foto mientras se leía
            lines = faces.names_lines(names)
        if lines or self._names_shown:
            await self.mpv.command("script-message-to", CORNER, "names", *lines)
        self._names_shown = bool(lines)

    def use_mpv(self, mode: str) -> bool:
        """mpv para todo (la placa de video achica, hace zoom y mueve la foto); feh solo para «solo fotos» si se
        eligió ([apps.fotos] viewer = "feh") o si no está mpv."""
        if mode in (TODAY, FAVORITES, ALL_FAVORITES, DATE) or parse_filter(mode):  # con los videos (de ese día, guardados…), si hay mpv
            return bool(shutil.which("mpv"))
        if mode != "photos":
            return True
        return self.viewer != "feh" and bool(shutil.which("mpv"))

    @property
    def backend(self) -> str:
        return "mpv" if self.use_mpv(self.mode) else "feh"

    def backdrop(self) -> bool:
        """Con mpv: al pasar de una foto a un video (o al revés) cambia de salida y su ventana se cierra y se vuelve
        a abrir; sin el fondo negro se veía un instante el fondo de escritorio."""
        return not self.command and self.backend == "mpv"

    def reset_view(self) -> None:
        self.paused = False         # la presentación, según lo que le mandamos (feh arranca andando)
        self.zoom = 0               # pasos de zoom sobre la foto ajustada a la pantalla (0 = sin zoom)
        self._zoom_paused = False   # la pausó el zoom: se retoma al salir
        self._cancel_render()

    @property  # type: ignore[override]
    def context(self) -> str:
        return "fotos_zoom" if self.zoom else "fotos"

    def installed(self) -> bool:
        return self._have("feh") or (not self.command and bool(shutil.which("mpv")))

    def default_args(self, folder: Path, filelist: Path | None = None) -> list[str]:
        delay = float(self.cfg.get("delay_s", 8))
        step = int(self.cfg.get("scroll_step", 150))
        args = ["feh", "--fullscreen", "--hide-pointer", "--auto-zoom", "--quiet",
                "--image-bg", "black", "--slideshow-delay", f"{delay:g}", "--scroll-step", str(step),
                "--title", self.TITLE_FORMAT]
        if self.cfg.get("zoom_step"):
            args += ["--zoom-step", f"{float(self.cfg['zoom_step']):g}"]
        # Sin --auto-rotate: con Imlib2 ≥ 1.7.5 (Debian trixie) las fotos ya salen derechas según el EXIF.
        if filelist is None:  # con la lista: ya va en el orden elegido (o mezclada)
            args.append("--randomize" if self.shuffle else "--sort=filename")
        if filelist is not None:
            return args + ["--filelist", str(filelist)]
        return args + ["--recursive", str(folder)]

    # ------------------------------------------------------------ lista de fotos guardada
    # feh con --recursive recorre toda la carpeta antes de mostrar la primera foto: en una carpeta de red
    # con decenas de miles de fotos son 15-20 s de pantalla vacía. Por eso la lista se arma una vez (con el
    # menú mostrando «Abriendo Fotos…»), se guarda en ~/.cache/tele-cec y feh arranca con --filelist al
    # instante; después de cada apertura se actualiza en segundo plano.
    def list_file(self, folder: Path) -> Path:
        return LOG_DIR / f"fotos-{hashlib.md5(str(folder).encode()).hexdigest()[:10]}.lst"

    def write_list(self, folder: Path) -> int:
        """Guarda las fotos y los videos de la carpeta (con subcarpetas). Devuelve cuántos archivos son."""
        t0 = time.monotonic()
        files = scan_media(folder, self.media_exts)
        if not files:
            return 0
        dest = self.list_file(folder)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Un temporal propio y se reemplaza de una: quien lee la lista la ve entera (la vieja o la nueva), nunca
        # a medio escribir (antes, dos actualizaciones a la vez compartían el temporal y la dejaban cortada).
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text("\n".join(files) + "\n", encoding="utf-8")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        videos = sum(1 for f in files if is_video(f))
        log.info("Fotos: lista de %s actualizada (%d fotos, %d videos, %.1f s)", describe_folder(folder),
                 len(files) - videos, videos, time.monotonic() - t0)
        if self.cfg.get("on_this_day", True):
            dates = photodates.dates()
            dates.hold = self.running  # mientras se miran las fotos, no compite con ellas por la red
            dates.start(files)  # las fechas que falten, para «Un día como hoy» (de fondo y de a poco)
        self._start_places(files)
        return len(files)

    def _start_places(self, files: list[str]) -> bool:
        """Las ubicaciones que falten (para filtrar por lugar), de fondo y de a poco: mientras se miran las fotos o se
        leen las fechas, espera ([apps.fotos] places = false: nunca). Solo las de la colección (ver in_collection)."""
        if self.command or not self.cfg.get("places", True):
            return False
        pl = photoplaces.places()
        dates = photodates.dates()
        busy = getattr(dates, "busy", lambda: False)
        pl.hold = lambda: self.running() or busy()
        return pl.start(self.in_collection(files))   # solo las de la colección

    def today_files(self, folder: Path, today: Any = None) -> tuple[list[str], int]:
        """«Un día como hoy»: (las fotos y videos de esta fecha en otros años, de la más vieja a la más nueva; ±días).
        Si no hay de este día exacto, los de esta semana (± TODAY_SPREAD días). Sin mpv, solo las fotos."""
        try:
            files = [ln for ln in self.list_file(folder).read_text(encoding="utf-8").splitlines() if ln]
        except OSError:
            return [], 0
        if not self.use_mpv(TODAY):
            files = [f for f in files if os.path.splitext(f)[1].lower() in self.exts]
        d = photodates.dates()
        for spread in (0, TODAY_SPREAD):
            hits = d.on_this_day(files, today, spread)
            if hits:
                return hits, spread
        return [], 0

    def mode_files(self, folder: Path, mode: str) -> list[str]:
        """Los archivos de la lista guardada para ese modo, en el orden en que se muestran. Queda en memoria mientras
        la lista no cambie: ordenarla tarda ~0,3 s en la Pi (con ~56.000), y cada filtro de una búsqueda la usa."""
        lst = self.list_file(folder)
        try:
            st = lst.stat()
        except OSError:
            return []
        key, stamp = (str(lst), mode), (st.st_mtime_ns, st.st_size)
        cache = self.__dict__.setdefault("_mode_cache", {})
        hit = cache.get(key)
        if hit is not None and hit[0] == stamp:
            return list(hit[1])
        out = self._mode_files(lst, mode)
        cache[key] = (stamp, out)
        return list(out)

    def _mode_files(self, lst: Path, mode: str) -> list[str]:
        try:
            files = [ln for ln in lst.read_text(encoding="utf-8").splitlines() if ln]
        except OSError:
            return []
        if mode == "photos":
            return [f for f in files if os.path.splitext(f)[1].lower() in self.exts]
        if mode == "videos":
            files = [f for f in files if is_video(f)]
        out: list[str] = []
        by_dir: dict[str, list[str]] = {}
        for f in files:  # carpeta por carpeta (como feh), y adentro por fecha: los videos caen en su lugar
            by_dir.setdefault(os.path.dirname(f), []).append(f)
        for d in by_dir:
            out += sorted(by_dir[d], key=_date_key)
        return out

    def counts(self, folder: Path) -> tuple[int, int] | None:
        """(fotos, videos) de la lista guardada, si ya existe (None: todavía no se recorrió esa carpeta)."""
        try:
            files = self.list_file(folder).read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        videos = sum(1 for f in files if f and is_video(f))
        return sum(1 for f in files if f) - videos, videos

    async def slideshow_files(self, folder: Path, mode: str, flt: Filter | None = None) -> tuple[list[str], str]:
        """Los archivos de una presentación (sin ordenar) y, si no hay ninguno, por qué: lo que mostraría la TV con
        ese modo («photos», «mixed», «videos», «today», «favorites» o un filtro). Lo usan open y el celular."""
        flt = flt if flt is not None else parse_filter(mode)
        saved = self.list_file(folder)
        if not (saved.is_file() and saved.stat().st_size > 0):
            log.info("Fotos: armo la lista de %s (solo la primera vez tarda)", describe_folder(folder))
            if not await asyncio.to_thread(self.write_list, folder):
                return [], ""
        if mode == TODAY:
            files, _spread = await asyncio.to_thread(self.today_files, folder)
        elif is_favorites(mode):
            files = await asyncio.to_thread(self.favorite_files, folder if mode == FAVORITES else None)
        elif flt:
            found = await self.filter_files(folder, flt)
            if found is None:
                return [], self.searcher.error or "No se pudo buscar"
            files = found
        else:
            files = await asyncio.to_thread(self.mode_files, folder, mode)
        if files:
            return files, ""
        log.warning("Fotos: no hay archivos para «%s» en %s", mode_name(mode), describe_folder(folder))
        return [], {"photos": "No hay fotos en esta carpeta", "videos": "No hay videos en esta carpeta",
                    "mixed": "No hay fotos ni videos en esta carpeta",
                    TODAY: "No hay fotos de esta fecha en otros años",
                    FAVORITES: "No hay favoritas en esta carpeta: 1 guarda la foto que se está viendo",
                    ALL_FAVORITES: "Todavía no hay favoritas: 1 guarda la foto que se está viendo"
                    }.get(mode) or self.filter_fail_text(flt)

    async def open(self, folder: Path | None = None, mode: str | None = None, start: str | None = None) -> bool:
        """Abre la presentación. mode: «photos» (feh, el de siempre), «mixed» o «videos» (mpv). start: el archivo
        por el que empezar (al cambiar de modo, la foto que se estaba viendo: se sigue desde ahí)."""
        self.reset_view()
        self.fail_text = ""
        # Sin modo (OK sobre Fotos, lo de siempre): solo fotos, pero sin haberlo elegido; los ▶ de lo que se abra
        # encima (3, 4, 0, 7…) preguntan qué ver. Con un modo (▼, ▶ Ver esta carpeta, un filtro), queda elegido.
        self.kind_chosen = mode is not None
        flt = parse_filter(mode)
        if flt:
            mode = flt.mode()  # siempre igual escrito (también los de antes: «date:…», «search:…»)
        mode = mode if mode in ALL_MODES or flt else "photos"
        if self.command:
            return await super().open(folder)
        if folder is None:
            folder = await asyncio.to_thread(self.folder)
        if folder is None:
            log.warning("%s: no hay contenido en %s", self.name, ", ".join(map(str, self.folders)) or "(sin carpetas)")
            return False
        if mode in ("mixed", "videos") and not shutil.which("mpv"):
            self.fail_text = "Para ver videos falta instalar mpv"
            log.warning("Fotos: falta mpv para «%s»", mode_name(mode))
            return False
        saved = self.list_file(folder)
        had_list = saved.is_file() and saved.stat().st_size > 0   # (si se armó recién, no hace falta actualizarla)
        files, fail = await self.slideshow_files(folder, mode, flt)
        if not files:
            self.fail_text = fail
            return False
        files = await asyncio.to_thread(self.arrange, files, mode)  # el orden elegido con 2 (o el de siempre)
        self._show_year = mode == TODAY
        # Arriba a la izquierda, mientras se mira: qué filtra y en qué orden (8 lo muestra u oculta).
        self._filter_label = self.filter_text(mode)
        self._filter_sent = None
        self._paused_sent = None
        if self.random_order:
            files, start = self.shuffle_from(files, start, mode)
        ok = await (self._open_mpv(files, start) if self.use_mpv(mode) else self._open_feh(folder, files, start))
        if ok:
            self.current_folder, self.mode = folder, mode
            await asyncio.to_thread(self._save_open)
            log.info("Fotos: %s (%s, %s)", describe_folder(folder), mode_name(mode), ORDER_NAMES.get(self.order_now))
        if ok and had_list:
            self._refresh_later(folder)
        return ok

    def _refresh_later(self, folder: Path) -> None:
        """Actualiza la lista guardada en segundo plano (las fotos nuevas aparecen la vez siguiente). Una sola a la
        vez, y no si se actualizó hace poco: cambiar de modo con ▼ reabre Fotos, y en una carpeta de red grande
        recorrerla tarda medio minuto."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        try:
            age = time.time() - self.list_file(folder).stat().st_mtime
        except OSError:
            age = REFRESH_EVERY_S
        if age < REFRESH_EVERY_S:
            return
        self._refresh_task = asyncio.get_running_loop().create_task(asyncio.to_thread(self.write_list, folder))

    async def _open_feh(self, folder: Path, files: list[str], start: str | None) -> bool:
        # feh reescribe su --filelist al cerrarse: se le da una copia para que no pise la actualización.
        for_feh = self.list_file(folder).with_suffix(".feh.lst")
        try:
            await asyncio.to_thread(for_feh.write_text, "\n".join(files) + "\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude preparar la lista (%s): uso la carpeta directamente", exc)
            return await self.spawn(self.default_args(folder))
        args = self.default_args(folder, for_feh)
        first = self._start_at(files, start)
        if first:
            args[-2:-2] = ["--start-at", files[first]]
        return await self.spawn(args)

    def shuffled_order(self, files: list[str]) -> bool:
        """Al azar: si las fotos están repartidas en subcarpetas (o con shuffle = true)."""
        if self.shuffle:
            return True
        first = os.path.dirname(files[0]) if files else ""
        return any(os.path.dirname(f) != first for f in files)

    def shuffle_from(self, files: list[str], start: str | None, mode: str = "") -> tuple[list[str], str | None]:
        """La lista mezclada; si se viene de otro modo (start), primero la foto que se veía (o la más cercana). Con
        fechas que eligen un día, las de fecha aproximada quedan al final (ver mix)."""
        first = files[self._start_at(files, start)] if start else None
        out = self.mix([f for f in files if f != first], mode)
        return ([first, *out], first) if first else (out, None)

    @staticmethod
    def _start_at(files: list[str], start: str | None) -> int:
        """Dónde empezar: el archivo `start` o, si no está (otro modo), el siguiente en orden de fecha."""
        if not start:
            return 0
        if start in files:
            return files.index(start)
        key = (os.path.dirname(start), _date_key(start))
        for i, f in enumerate(files):
            if (os.path.dirname(f), _date_key(f)) >= key:
                return i
        return 0

    def pids(self, fresh: bool = False) -> list[int]:
        """feh, o el mpv de Fotos (por su canal: Videos y Música también usan mpv)."""
        if self.command:
            return super().pids(fresh)
        return find_pids(lambda argv: os.path.basename(argv[0]) == "feh", fresh) + mpv_pids(self.mpv.socket_path, fresh)

    def mpv_args(self, playlist: Path, start: int) -> list[str]:
        delay = float(self.cfg.get("delay_s", 8))
        args = base_args(self.mpv.socket_path, self.TITLE) + [
            f"--image-display-duration={delay:g}", "--loop-playlist=inf", "--background-color=#000000",
            "--prefetch-playlist=yes",  # la foto siguiente se lee mientras se ve esta: pasa en 0,2 s (12 MP, en red)
            # sin buscar subtítulos, audio ni tapas aparte: en una carpeta grande por la red tardaba 3,6 s cada video
            "--sub-auto=no", "--audio-file-auto=no", "--cover-art-auto=no",
            f"--playlist={playlist}", f"--playlist-start={start}"]  # al azar: la lista ya va mezclada
        # La esquina siempre (es liviana): así la fecha se puede prender con 1 sin volver a abrir la presentación.
        args.insert(-2, f"--script={SCRIPTS / (CORNER + '.lua')}")
        return args

    async def _open_mpv(self, files: list[str], start: str | None) -> bool:
        playlist = LOG_DIR / "fotos-mpv.lst"
        try:
            await asyncio.to_thread(playlist.write_text, "\n".join(files) + "\n", "utf-8")
        except OSError as exc:
            log.warning("Fotos: no pude armar la lista para mpv: %s", exc)
            return False
        self.mpv.socket_path.unlink(missing_ok=True)
        if not await self.spawn(self.mpv_args(playlist, self._start_at(files, start))):
            return False
        if not await self.mpv.ready():
            log.warning("Fotos: mpv no abrió su canal de control")
        self.mpv.watch(self._mpv_file)
        return True

    def rewatch(self) -> bool:
        """Vuelve a escuchar al mpv de Fotos si quedó abierto sin nadie que lo escuche (ver Mpv.lost_watch)."""
        if self.command or not self.mpv.lost_watch():
            return False
        self.mpv.watch(self._mpv_file)
        return True

    async def _mpv_file(self, path: str) -> None:
        """mpv pasó a otro archivo: sin zoom ni giro, y la música en pausa mientras suena un video."""
        await self._mpv_reset()
        if self._zoom_paused and self.paused:
            await self.mpv.set("pause", False)
            self.paused = False
        self._zoom_paused = False
        await self._set_video(is_video(path))
        await self._send_filter()  # (el script ya cargó: recién ahora se le puede pedir)
        await self._send_paused()
        await self._update_corner(path)
        await self._update_names(path)

    async def _update_corner(self, path: str) -> None:
        """La esquina de abajo a la derecha (tele_cec_corner.lua): con la fecha prendida, la de la foto con lo que se
        sepa («sábado 20 de diciembre de 2008 · hace 17 años», «diciembre de 2008», «2008»); en «Un día como hoy»,
        el año («2014 · hace 11 años»). Si la foto está en Favoritas, un ★ adelante (aunque la fecha esté apagada); con
        la fecha prendida, un globo terráqueo a la derecha si la foto o el video tiene la ubicación (GPS)."""
        self._corner_path = path
        star = "★" if self.is_favorite(path) else ""
        if not self._corner_on():
            await self._corner(star, "")
            return
        full = await asyncio.to_thread(photodates.dates().date_of, path)
        # Con la fecha prendida, un globito si la foto (o el video) dice dónde se sacó: el azul dos veces muestra el mapa.
        where = bool(self.show_date and self.cfg.get("show_location", True)
                     and await asyncio.to_thread(photodates.gps_of, path))
        if self._corner_path != path:
            return  # ya pasó a otra foto mientras se leía la fecha
        parts = photodates.date_parts(path, full)
        if not parts:
            await self._corner(star, "", where)
            return
        if not self.show_date:  # solo «Un día como hoy»: el año
            parts = (parts[0], None, None, parts[3])
        big, ago = photodates.date_text(parts)
        await self._corner(f"{star} {big}".strip(), ago, where)

    async def _corner(self, big: str, small: str, globe: bool = False) -> None:
        if big or globe:
            await self.mpv.command("script-message-to", CORNER, "show", big, small, *(("globe",) if globe else ()))
        else:
            await self.mpv.command("script-message-to", CORNER, "clear")

    async def refresh_corner(self) -> None:
        """Volver a escribir las esquinas de la foto que se ve (después de guardarla o sacarla de Favoritas, o de
        ponerle nombre a una cara)."""
        if self.backend == "mpv" and self._corner_path:
            await self._update_corner(self._corner_path)
            await self._update_names(self._corner_path)

    async def _mpv_reset(self) -> None:
        """mpv conserva zoom, corrimiento y giro entre archivos: el siguiente, entero y derecho."""
        if not self._mpv_dirty:
            return
        self._mpv_dirty = False
        self.zoom, self.rotation = 0, 0
        for prop in ("video-zoom", "video-pan-x", "video-pan-y", "video-rotate"):
            await self.mpv.set(prop, 0)

    async def _set_video(self, now: bool) -> None:
        if now != self._video_now:
            self._video_now = now
            if self.on_video is not None:
                await self.on_video(now)

    async def close(self) -> None:
        self.reset_view()
        self.mpv.stop_watch()
        await super().close()
        await self._set_video(False)  # si un video había pausado la música, que vuelva
        await asyncio.to_thread(photodates.dates().flush)  # las fechas leídas mientras se miraba
        await asyncio.to_thread(photoplaces.places().flush)  # y las ubicaciones

    def resume_dates(self) -> bool:
        """Al arrancar el servicio: sigue leyendo de fondo las fechas que falten de las listas ya guardadas (si no,
        esperaba a la próxima vez que se abriera Fotos, y cada reinicio la cortaba). True si quedó trabajando.
        Con index_scope = "coleccion", antes saca las ubicaciones guardadas de afuera de la colección."""
        if not self.index_all():
            inside = self.faces_root().rstrip("/") + "/"
            n = photoplaces.places().prune(lambda f: f.startswith(inside))
            if n:
                log.info("Fotos: saqué las ubicaciones guardadas de %d archivos de afuera de la colección", n)
        if self.command or not (self.cfg.get("on_this_day", True) or self.cfg.get("places", True)):
            return False
        files: list[str] = []
        for lst in sorted(LOG_DIR.glob("fotos-*.lst")):
            if lst.name.endswith(".feh.lst") or lst.name == "fotos-mpv.lst":
                continue
            try:
                files += [ln for ln in lst.read_text(encoding="utf-8").splitlines() if ln]
            except OSError:
                continue
        if not files:
            return False
        files = list(dict.fromkeys(files))
        dates = photodates.dates()
        dates.hold = self.running  # mientras se miran las fotos, no compite con ellas por la red
        working = dates.start(files)
        if working:
            log.info("Fotos: sigo leyendo las fechas que faltan (de fondo)")
        if self._start_places(files):
            log.info("Fotos: sigo leyendo las ubicaciones que faltan (de fondo)")
            working = True
        return working

    async def photo_info(self) -> dict[str, Any] | None:
        """Qué foto se ve: {"path", "index", "total"}, leído del título de la ventana de feh (o preguntado a mpv)."""
        if self.backend == "mpv":
            path = await self.mpv.get("path")
            if not path:
                return None
            return {"path": str(path), "index": int(await self.mpv.get("playlist-pos-1") or 0),
                    "total": int(await self.mpv.get("playlist-count") or 0)}
        rc, out = await run_cmd(["xdotool", "search", "--name", "^" + self.TITLE + r"\|", "getwindowname"], 5)
        line = next((ln for ln in out.splitlines() if ln.startswith(self.TITLE + "|")), "")
        if rc != 0 or not line:
            log.warning("Fotos: no pude leer qué foto se ve (xdotool: %s)", out.strip()[:120] or rc)
            return None
        _t, index, total, path = (line.split("|", 3) + ["", "", ""])[:4]
        return {"path": path, "index": int(index) if index.isdigit() else 0,
                "total": int(total) if total.isdigit() else 0}

    def people_line(self, path: str) -> str:
        """«Personas: Persona A ✓ y Persona B ?»: las de esa foto con el nombre puesto (✓) y a quién se parecen las
        caras sin nombre (ver faces.face_text); «» si no hay o no se sabe."""
        if not self.faces_on():
            return ""
        try:
            names = self.faces.people_seen(path)
        except Exception as exc:  # noqa: BLE001  (la base ocupada o rota: el resto del aviso igual)
            log.warning("Fotos: no pude leer las caras de %s (%s)", path, exc)
            return ""
        return f"Personas: {faces.people_text(names)}" if names else ""

    def describe_photo(self, info: dict[str, Any]) -> str:
        """Texto del aviso: dónde está (carpeta base › subcarpetas), el archivo y el número de foto."""
        path = Path(info["path"])
        # La ruta se cuenta desde la carpeta configurada que la contiene (aunque se haya elegido una subcarpeta).
        base = next((r for r in self.roots() if path.is_relative_to(r)), None) or self.current_folder
        where = describe_folder(base) if base else str(path.parent)
        try:
            rel = path.parent.relative_to(base) if base else None
        except ValueError:
            rel, where = None, str(path.parent)
        if rel is not None and str(rel) != ".":
            where += " › " + " › ".join(rel.parts)
        lines = [where, path.name]
        who = self.people_line(str(path))
        if who:
            lines.append(who)
        if info.get("total"):
            lines.append(f"Foto {info['index']:,} de {info['total']:,}".replace(",", "."))
        lines.append(self.filter_text())  # lo que se está mirando y en qué orden
        return "\n".join(lines)

    async def key(self, name: str) -> bool:
        """Un atajo de teclado de feh. feh es X11 (Xwayland): va con xdotool; con wtype le llega Escape y se cierra."""
        return await xdotool_key(name)

    async def next(self) -> bool:
        if self.backend == "mpv":
            return (await self.mpv.command("playlist-next", "force"))[0]
        return self.send_signal(signal.SIGUSR1)  # feh, en modo presentación: siguiente

    async def previous(self) -> bool:
        if self.backend == "mpv":
            return (await self.mpv.command("playlist-prev", "force"))[0]
        return self.send_signal(signal.SIGUSR2)  # anterior

    async def _pause(self, on: bool) -> bool:
        if self.backend == "mpv":
            return await self.mpv.set("pause", on)
        return await self.key("h")  # h = pausar o seguir la presentación (feh alterna)

    async def toggle_pause(self) -> bool:
        ok = await self._pause(not self.paused)
        if ok:
            self.paused = not self.paused
            self._zoom_paused = False
            await self._send_paused()
        return ok

    async def _send_paused(self) -> None:
        """«En pausa» arriba a la derecha mientras la presentación está en pausa (no la que pausó el zoom). Con mpv."""
        want = self.paused and not self._zoom_paused and self.backend == "mpv"
        if self._paused_sent != want:
            self._paused_sent = want
            await self.mpv.command("script-message-to", CORNER, "paused", "1" if want else "")

    async def rotate(self) -> bool:
        """Gira la foto (rojo)."""
        if self.backend == "mpv":
            self.rotation = (self.rotation + 90) % 360
            self._mpv_dirty = True
            return await self.mpv.set("video-rotate", self.rotation)
        return await self.key("greater")

    async def random(self) -> bool:
        """Una foto al azar (amarillo)."""
        if self.backend == "mpv":
            total = int(await self.mpv.get("playlist-count") or 0)
            return total > 0 and await self.mpv.set("playlist-pos", random.randrange(total))
        return await self.key("z")

    async def filename(self) -> bool:
        """El nombre en letra chica, del propio visor (si no se pudo leer qué foto es)."""
        if self.backend == "mpv":
            return (await self.mpv.command("show-text", "${filename}", 4000))[0]
        return await self.key("d")

    # ------------------------------------------------------------ zoom
    async def _zoom_start(self) -> bool:
        """El primer paso de zoom acercando pausa la presentación (si andaba), para que no cambie de foto. Un video no:
        la presentación no pasa al siguiente hasta que termina, y pausarlo lo congelaba (y cortaba el sonido)."""
        if not self.zoom and not self.paused and not self._video_now:
            if not await self._pause(True):
                return False
            self.paused = self._zoom_paused = True
        return True

    async def zoom_in(self) -> bool:
        """Acerca un paso (alejada con Canal −, desde el último vuelve a la foto entera)."""
        if self.zoom >= self.ZOOM_MAX:
            return False
        if self.zoom == -1:
            return await self.fit()
        if not await self._zoom_start():
            return False
        if self.backend == "mpv":  # video-zoom va en potencias de 2: 0.32 ≈ +25 %, como un paso de feh
            self._mpv_dirty = True
            ok = await self.mpv.set("video-zoom", round(0.32 * (self.zoom + 1), 2))
        else:
            ok = await self.key("Up")  # Up = zoom_in
        if not ok:
            return False
        self.zoom += 1
        return True

    async def zoom_out(self, smaller: bool = True) -> bool:
        """Aleja un paso; desde el primero vuelve a la foto entera (y sigue la presentación si el zoom la pausó).
        smaller (Canal −): sin zoom, o ya alejada, la achica más que la pantalla; sin smaller (Atrás), alejada vuelve
        a la foto entera."""
        if self.zoom == 1 or (self.zoom < 0 and not smaller):
            return await self.fit()
        if (not self.zoom and not smaller) or self.zoom <= self.ZOOM_MIN:
            return False
        # Más chica que la pantalla la presentación sigue (la próxima foto vuelve entera); con feh no se sabe cuándo
        # cambia de foto, así que ahí se pausa como al acercar.
        if self.backend != "mpv" and not await self._zoom_start():
            return False
        if self.backend == "mpv":
            self._mpv_dirty = True   # (la foto siguiente vuelve entera)
            ok = await self.mpv.set("video-zoom", round(0.32 * (self.zoom - 1), 2))
        else:
            ok = await self.key("Down")  # Down = zoom_out
        if not ok:
            return False
        self.zoom -= 1
        return True

    async def fit(self) -> bool:
        """Sale del zoom: la foto entera, ajustada a la pantalla."""
        if not self.zoom:
            return False
        if self.backend == "mpv":
            for prop in ("video-zoom", "video-pan-x", "video-pan-y"):
                await self.mpv.set(prop, 0)
        else:
            await self.key("KP_Divide")  # zoom_fit
        await self.photo_changed(new_file=False)  # la misma foto: sin zoom, pero el giro queda
        return True

    async def scroll(self, direction: str) -> bool:
        """Mueve la parte de la foto que se ve (solo con zoom)."""
        name = self.SCROLL_KEYS.get(direction)
        if not self.zoom or not name:
            return False
        if self.backend == "mpv":  # se corre la foto al revés: «izquierda» muestra lo que está a la izquierda
            prop = "video-pan-x" if direction in ("left", "right") else "video-pan-y"
            step = 0.08 if direction in ("left", "up") else -0.08
            pan = float(await self.mpv.get(prop) or 0)
            return await self.mpv.set(prop, round(max(-2.0, min(2.0, pan + step)), 3))
        ok = await self.key(name)
        # feh desplaza sin suavizado (más rápido); cuando se deja de mover, R la redibuja bien.
        self._cancel_render()
        self._render_task = asyncio.get_running_loop().create_task(self._render_later())
        return ok

    async def photo_changed(self, new_file: bool = True) -> None:
        """Otra foto (new_file) o la misma girada o ajustada: se muestra entera, así que se termina el zoom."""
        self._cancel_render()
        if self.backend == "mpv" and new_file:
            await self._mpv_reset()  # ya, sin esperar el aviso de mpv (una foto grande tarda en cargar)
        elif self.backend == "mpv" and self.zoom:  # la misma foto (girada): entera, con el giro
            for prop in ("video-zoom", "video-pan-x", "video-pan-y"):
                await self.mpv.set(prop, 0)
        if not self.zoom and not self._zoom_paused:
            return
        self.zoom = 0
        if self._zoom_paused and self.paused and await self._pause(False):
            self.paused = False
        self._zoom_paused = False

    async def _render_later(self) -> None:
        await asyncio.sleep(self.RENDER_DELAY)
        self._render_task = None
        if self.zoom and self.backend == "feh":
            await self.key("R")  # render

    def _cancel_render(self) -> None:
        if self._render_task and not self._render_task.done():
            self._render_task.cancel()
        self._render_task = None
