"""Fotos y videos que se movieron, se renombraron o se convirtieron: lo ya calculado los sigue.

Corre antes de decidir qué indexar (PhotosActivity.plan_index), con los indexadores parados. Mira lo que está en la
base de caras o en el índice de la búsqueda, ya no existe y no está en la lista de la presentación, y le busca:

- **El mismo archivo** en otro lugar o con otro nombre: igual tamaño y fecha de modificación (mover o renombrar no
  los cambia) o, si no se sabe la fecha, el mismo nombre y tamaño. Sus caras (con los nombres), sus vectores de la
  búsqueda, su fecha, su ubicación y la favorita pasan a la ruta nueva tal cual, sin recalcular nada.
- **El mismo contenido en otro archivo**: en la misma carpeta, el mismo nombre con otra extensión y del mismo tipo
  (foto con foto, video con video), como un .mkv pasado a .mp4. El nuevo se indexa como siempre (los vectores no
  sirven: es otro archivo) y, ya con sus caras, recibe los nombres de las del viejo que sean casi idénticas
  (FaceDB.carry_names). La fecha, la ubicación y la favorita pasan también.

Ante cualquier duda (dos candidatos para el mismo, o uno para dos) no hace nada: se indexa como siempre.
"""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from typing import Any

from . import photodates, photoplaces
from .folders import VIDEO_EXT

log = logging.getLogger("actividades")

_tried: set[tuple[str, str]] = set()   # convertidos en los que no pasaron todos los nombres: no se insiste
STAT_MAX = 20000   # con más archivos nuevos que esto (una carpeta entera recién agregada), solo los de nombre conocido


def _kind(path: str) -> str:
    return "video" if os.path.splitext(path)[1].lower() in VIDEO_EXT else "foto"


def _stem(path: str) -> tuple[str, str]:
    d, name = os.path.split(path)
    return d, os.path.splitext(name)[0]


def _unique(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """{viejo: nuevo} solo con los que tienen un único candidato y no comparten candidato con otro."""
    olds: dict[str, list[str]] = defaultdict(list)
    news: dict[str, list[str]] = defaultdict(list)
    for o, n in pairs:
        olds[o].append(n)
        news[n].append(o)
    return {o: ns[0] for o, ns in olds.items() if len(ns) == 1 and len(news[ns[0]]) == 1}


def detect(gone: dict[str, tuple[int, int]], fresh: list[str], listed: list[str],
           stat=os.stat) -> tuple[dict[str, str], dict[str, str]]:
    """(movidos, convertidos): {ruta vieja: ruta nueva}. gone: {ruta que ya no está: (tamaño, fecha) guardados, 0 si
    no se sabe}; fresh: las de la lista que todavía no están en ningún lado (candidatas a movidas); listed: toda la
    lista (un convertido puede estar indexado ya)."""
    if not gone:
        return {}, {}
    names = {os.path.basename(p) for p in gone}
    if len(fresh) > STAT_MAX:
        fresh = [p for p in fresh if os.path.basename(p) in names]
    info: dict[str, tuple[int, int]] = {}
    for p in fresh:
        try:
            st = stat(p)
        except OSError:
            continue
        info[p] = (st.st_size, int(st.st_mtime))
    by_sig: dict[tuple[int, int], list[str]] = defaultdict(list)
    by_name: dict[tuple[str, int], list[str]] = defaultdict(list)
    for p, (size, mtime) in info.items():
        by_sig[(size, mtime)].append(p)
        by_name[(os.path.basename(p), size)].append(p)
    # El mismo archivo: igual tamaño y fecha (y, si hay varios, el mismo nombre); sin la fecha, el mismo nombre y tamaño
    pairs: list[tuple[str, str]] = []
    for o, (size, mtime) in gone.items():
        if not size:
            continue
        cands = by_sig.get((size, mtime), []) if mtime else []
        if len(cands) > 1:
            cands = [p for p in cands if os.path.basename(p) == os.path.basename(o)]
        if not cands:
            cands = by_name.get((os.path.basename(o), size), [])
        pairs += [(o, p) for p in cands if _kind(p) == _kind(o)]
    moved = _unique(pairs)
    # El mismo contenido en otro archivo: misma carpeta, mismo nombre, otra extensión, mismo tipo
    taken = set(moved.values())
    by_stem: dict[tuple[str, str], list[str]] = defaultdict(list)
    for p in listed:
        by_stem[_stem(p)].append(p)
    pairs = []
    for o in gone:
        if o in moved:
            continue
        pairs += [(o, p) for p in by_stem.get(_stem(o), []) if p != o and p not in taken and _kind(p) == _kind(o)
                  and os.path.splitext(p)[1].lower() != os.path.splitext(o)[1].lower()]
    return moved, _unique(pairs)


def follow(act: Any, listed: list[str], roots: list[str]) -> bool:
    """Lo de arriba, con lo que diga la lista de la presentación de esas carpetas (en un hilo). True si cambió algo.
    act: la actividad Fotos (faces, indexer, favoritas)."""
    in_roots = tuple(r.rstrip("/") + "/" for r in roots if os.path.isdir(r))   # (sin montar: no se toca)
    if not in_roots or not listed:
        return False
    fdb = act.faces if act.faces_on() else None
    in_faces = fdb.known_files() if fdb is not None else {}
    from . import photoindex_store  # noqa: PLC0415
    in_index = photoindex_store.indexed_paths(str(act.indexer.dir)) or set()
    meta = act.indexer._json("indexado.json") if in_index else {}
    listed_set = set(listed)
    gone: dict[str, tuple[int, int]] = {}
    for p in set(in_faces) | in_index:
        if p.startswith(in_roots) and p not in listed_set and not os.path.exists(p):
            sig = in_faces.get(p) or tuple(meta.get(p) or (0, 0))
            gone[p] = (int(sig[0]), int(sig[1]))
    if not gone:
        return False
    fresh = [p for p in listed if p not in in_faces and p not in in_index]
    moved, converted = detect(gone, fresh, listed)
    changed = False
    if moved:
        n_faces = 0
        for o, n in moved.items():
            if fdb is None:
                break
            if fdb.move_file(o, n):
                n_faces += 1
            elif fdb.named_in(o):   # (la nueva ya se había revisado: como con un convertido, por parecido)
                converted.setdefault(o, n)
        n_index = act.indexer.rename(moved)
        log.info("Fotos movidas o renombradas: %d (caras de %d, búsqueda %d filas)%s", len(moved), n_faces, n_index,
                 "".join(f" · {os.path.basename(o)} → {n}" for o, n in list(moved.items())[:3]))
        changed = True
    if moved or converted:
        photodates.dates().carry(moved, converted)
        photoplaces.places().carry(moved, converted)
        favs = act.favorites()
        new_favs = [moved.get(p) or converted.get(p) or p for p in favs]
        if new_favs != favs:
            act._favorites = list(dict.fromkeys(new_favs))
            act._save_favorites()
    if converted and fdb is not None:
        done = 0
        for o, n in converted.items():
            if (o, n) in _tried or not fdb.named_in(o):
                continue
            got, missing, dropped = fdb.carry_names(o, n)
            if not dropped and not got and not missing:
                continue   # (el nuevo todavía no se revisó: más adelante)
            done += 1
            if not dropped:
                _tried.add((o, n))
            left = [] if dropped else fdb.carry_state(o, n)["faltan"]
            log.info("Caras: %s → %s: %s%s", os.path.basename(o), os.path.basename(n),
                     f"{got} de {missing} personas pasadas" + (f" (falta {', '.join(left)})" if left else "") if missing else "ya tiene a las mismas personas",
                     " · el viejo se saca de la base" if dropped else " · el viejo queda en la base",
                     extra=None if dropped else {"caras": (o, n)})   # (el celular lleva a nombrarlas, ver web/server.py)
        changed = changed or bool(done)
    return changed
