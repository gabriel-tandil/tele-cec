#!/usr/bin/env python3
"""Pruebas de photomoves: fotos y videos movidos, renombrados o convertidos siguen con lo ya calculado (caras con
sus nombres, vectores de la búsqueda, fechas, ubicaciones y favoritas). Sin la Pi: todo en una carpeta temporal."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from tele_cec.apps import faces as faces_mod  # noqa: E402
from tele_cec.apps import photodates, photoindex_store, photomoves, photoplaces  # noqa: E402
from tele_cec.apps.photoindex import PhotoIndexer  # noqa: E402

results: list[tuple[bool, str]] = []


def check(cond: bool, text: str) -> None:
    results.append((bool(cond), text))
    print(f"  [{'OK ' if cond else 'MAL'}] {text}", flush=True)


def vec(seed: int, noise: float = 0.0, rng=np.random.default_rng(7)) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=128) + rng.normal(size=128) * noise
    return (v / np.linalg.norm(v)).astype(np.float32)


class FakeAct:
    """Lo que photomoves usa de PhotosActivity."""

    def __init__(self, fdb, indexer, fav_file: Path):
        self.faces, self.indexer, self._fav_file = fdb, indexer, fav_file
        self._favorites = None

    def faces_on(self) -> bool:
        return True

    def favorites(self) -> list[str]:
        if self._favorites is None:
            self._favorites = [x for x in self._fav_file.read_text().splitlines() if x] if self._fav_file.exists() else []
        return list(self._favorites)

    def _save_favorites(self) -> bool:
        self._fav_file.write_text("".join(p + "\n" for p in self._favorites or []))
        return True


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="nfx-moves-"))
    root = tmp / "fotos"
    for d in ("2018", "2020/04", "nueva"):
        (root / d).mkdir(parents=True)

    def make(rel: str, data: bytes, mtime: int = 1_600_000_000) -> str:
        p = root / rel
        p.write_bytes(data)
        os.utime(p, (mtime, mtime))
        return str(p)

    print("Detectar: movidos y convertidos")
    playa = make("2018/playa.jpg", b"x" * 1000)
    movida = make("nueva/playa.jpg", b"x" * 1000)
    st = os.stat(movida)
    gone = {playa: (st.st_size, int(st.st_mtime)), str(root / "2020/04/VID-1.mkv"): (5000, 1), str(root / "2018/a.jpg"): (77, 5)}
    conv = make("2020/04/VID-1.mp4", b"v" * 3000)
    make("2020/04/VID-1.jpg", b"j" * 10)   # (otra clase: una foto con el mismo nombre no cuenta)
    renamed = make("2018/b.jpg", b"y" * 77, 5)   # renombrada: mismo tamaño y fecha
    os.remove(playa)
    moved, converted = photomoves.detect(gone, [movida, renamed], [movida, conv, renamed, str(root / "2020/04/VID-1.jpg")])
    check(moved == {playa: movida, str(root / "2018/a.jpg"): renamed},
          f"el mismo archivo movido (tamaño y fecha) o renombrado: {moved}")
    check(converted == {str(root / "2020/04/VID-1.mkv"): conv}, f"el video convertido (mismo nombre, otra extensión, video): {converted}")
    twin = make("2018/c.jpg", b"y" * 77, 5)   # dos candidatas iguales: no se adivina
    m2, _c2 = photomoves.detect({str(root / "2018/a.jpg"): (77, 5)}, [renamed, twin], [renamed, twin])
    check(m2 == {}, f"con dos candidatas iguales (y otro nombre) no hace nada: {m2}")
    os.remove(twin)

    print("Seguir: caras, búsqueda, fechas, ubicaciones y favoritas")
    fdir = tmp / "caras"
    fdir.mkdir()
    fdb = faces_mod.FaceDB(fdir, str(root))
    fdb.create()
    c = fdb._c()
    c.executemany("INSERT INTO personas VALUES (?, ?)", [(1, "Persona A"), (2, "Persona B")])
    # (la foto movida: 1 cara de A; el .mkv: 2 cuadros con A y B; el .mp4 ya revisado, sin nombres, con caras casi iguales)
    c.execute("INSERT INTO archivos VALUES (1, 'foto', '2018/playa.jpg', 1000, ?, NULL)", (int(st.st_mtime),))
    c.execute("INSERT INTO archivos VALUES (2, 'video', '2020/04/VID-1.mkv__1.jpg', 5000, 1, NULL)")
    c.execute("INSERT INTO archivos VALUES (3, 'video', '2020/04/VID-1.mkv__2.jpg', 5000, 1, NULL)")
    c.execute("INSERT INTO archivos VALUES (4, 'video', '2020/04/VID-1.mp4__1.jpg', 3000, 2, NULL)")
    c.execute("INSERT INTO archivos VALUES (5, 'video', '2020/04/VID-1.mp4__2.jpg', 3000, 2, NULL)")
    faces_rows = [(1, 1, vec(1)), (2, 1, vec(1, 0.05)), (3, 2, vec(2)), (4, None, vec(1, 0.08)), (5, None, vec(2, 0.08)),
                  (5, None, vec(9))]
    for arch, who, v in faces_rows:
        c.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) "
                  "VALUES (?, 0, 0, 10, 10, 0.9, ?, NULL, ?)", (arch, v.tobytes(), who))
    face_b = c.execute("SELECT id FROM caras WHERE archivo = 3").fetchone()[0]
    c.execute("INSERT INTO retratos VALUES (2, ?)", (face_b,))
    c.commit()
    sdir = tmp / "buscador"
    sdir.mkdir()
    (sdir / photoindex_store.BASE_TXT).write_text(f"{playa}\n{conv}\n")
    np.save(sdir / photoindex_store.BASE_NPY, np.zeros((2, photoindex_store.DIM), np.float16))
    ix = PhotoIndexer(sdir)
    ix._save_json("indexado.json", {playa: [1000, int(st.st_mtime)]})
    dates = photodates.PhotoDates(tmp / "fechas.json")
    places = photoplaces.PhotoPlaces(tmp / "lugares.json")
    dates._data, places._data = {playa: "20180101", str(root / "2020/04/VID-1.mkv"): "20200405"}, {playa: [-37.3, -59.1]}
    real_d, real_p = photodates.dates, photoplaces.places
    photodates.dates, photoplaces.places = (lambda: dates), (lambda: places)  # type: ignore[assignment]
    fav = tmp / "favoritas.txt"
    fav.write_text(f"{playa}\n{root / '2020/04/VID-1.mkv'}\n")
    act = FakeAct(fdb, ix, fav)
    try:
        listed = [movida, conv, renamed]
        changed = photomoves.follow(act, listed, [str(root)])
        rows = dict(c.execute("SELECT id, rel FROM archivos").fetchall())
        check(changed and rows.get(1) == "nueva/playa.jpg", f"la foto movida: sus caras pasan a la ruta nueva: {rows}")
        check(photoindex_store.indexed_paths(str(sdir)) == {movida, conv}
              and ix._json("indexado.json") == {movida: [1000, int(st.st_mtime)]},
              f"y su vector de la búsqueda, sin recalcular: {photoindex_store.indexed_paths(str(sdir))}")
        names = dict(c.execute("SELECT id, persona FROM caras WHERE archivo IN (4, 5)").fetchall())
        check(sorted(x for x in names.values() if x) == [1, 2] and sum(1 for x in names.values() if x is None) == 1,
              f"el video convertido: sus caras casi iguales reciben los nombres (la distinta, no): {names}")
        check(2 not in rows and 3 not in rows, "pasados todos los nombres, el viejo se borra de la base")
        new_b = c.execute("SELECT cara FROM retratos WHERE persona = 2").fetchone()[0]
        check(c.execute("SELECT archivo FROM caras WHERE id = ?", (new_b,)).fetchone()[0] == 5,
              "si era la cara que muestra a la persona, ahora lo es la nueva")
        check(dates._data.get(movida) == "20180101" and playa not in dates._data and dates._data.get(conv) == "20200405"
              and places._data.get(movida) == [-37.3, -59.1], f"las fechas y ubicaciones siguen: {dates._data}")
        check(fav.read_text().splitlines() == [movida, conv], f"y las favoritas: {fav.read_text().splitlines()}")
        check(not photomoves.follow(act, listed, [str(root)]), "otra vez: ya no hay nada que hacer")
        # Un convertido con una cara con nombre que no aparece en el nuevo: no se borra el viejo
        c.execute("INSERT INTO archivos VALUES (8, 'foto', '2018/x.png', 50, 1, NULL)")
        c.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) VALUES "
                  "(8, 0, 0, 1, 1, 0.9, ?, NULL, 1)", (vec(30).tobytes(),))
        newx = make("2018/x.jpg", b"z" * 40)
        c.execute("INSERT INTO archivos VALUES (9, 'foto', '2018/x.jpg', 40, 1, NULL)")
        c.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) VALUES "
                  "(9, 0, 0, 1, 1, 0.9, ?, NULL, NULL)", (vec(31).tobytes(),))
        c.commit()
        import logging
        extra: list = []
        h = logging.Handler()
        h.emit = lambda r: extra.append((r.getMessage(), getattr(r, "caras", None)))  # type: ignore[method-assign]
        photomoves.log.addHandler(h)
        photomoves.log.setLevel(logging.INFO)
        photomoves.follow(act, listed + [newx], [str(root)])
        photomoves.log.removeHandler(h)
        oldx = str(root / "2018/x.png")
        check(any("(falta Persona A) · el viejo queda" in m and p == (oldx, newx) for m, p in extra),
              f"el aviso dice quién falta y lleva las dos rutas (para el celular): {extra}")
        check(fdb.carry_state(oldx, newx) == {"faltan": ["Persona A"], "caras": 1, "viejo": True},
              f"cómo está ese convertido: {fdb.carry_state(oldx, newx)}")
        check(c.execute("SELECT count(*) FROM archivos WHERE id = 8").fetchone()[0] == 1
              and c.execute("SELECT persona FROM caras WHERE archivo = 9").fetchone()[0] is None,
              "si la cara no es casi igual, no se pasa nada y el viejo queda")
        check(not photomoves.follow(act, listed, [str(tmp / "no-montada")]), "con la carpeta sin montar no toca nada")

        print("Videos convertidos: por persona (los cuadros no caen en el mismo momento)")

        def video(arch_id: int, rel: str, faces: list[tuple[int | None, np.ndarray]]) -> None:
            c.execute("INSERT INTO archivos VALUES (?, 'video', ?, 10, 1, NULL)", (arch_id, rel + "__1.jpg"))
            for who, v in faces:
                c.execute("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona) VALUES "
                          "(?, 0, 0, 1, 1, 0.9, ?, NULL, ?)", (arch_id, v.tobytes(), who))
        # El .mp4 ya tiene a las mismas personas (se nombraron de nuevo): el .mkv sobra
        video(20, "2020/04/V2.mkv", [(1, vec(1)), (2, vec(2))])
        video(21, "2020/04/V2.mp4", [(1, vec(1, 0.9)), (2, vec(2, 0.9)), (None, vec(40))])
        # Al .mp4 le falta B: la cara sin nombre parecida (no igual) a las de B en el .mkv la recibe; la otra, no
        video(22, "2020/04/V3.mkv", [(1, vec(1)), (2, vec(2)), (2, vec(2, 0.3))])
        video(23, "2020/04/V3.mp4", [(1, vec(1, 0.9)), (None, vec(2, 0.7)), (None, vec(41))])
        c.commit()
        v2, v3 = make("2020/04/V2.mp4", b"2"), make("2020/04/V3.mp4", b"3")
        photomoves.follow(act, listed + [v2, v3], [str(root)])
        check(c.execute("SELECT count(*) FROM archivos WHERE id = 20").fetchone()[0] == 0
              and sorted((p or 0) for (p,) in c.execute("SELECT persona FROM caras WHERE archivo = 21")) == [0, 1, 2],
              "si el nuevo ya tiene a las mismas personas, el viejo se saca de la base")
        got3 = sorted((p or 0) for (p,) in c.execute("SELECT persona FROM caras WHERE archivo = 23"))
        check(got3 == [0, 1, 2] and c.execute("SELECT count(*) FROM archivos WHERE id = 22").fetchone()[0] == 0,
              f"la persona que faltaba pasa a la cara más parecida (y a ninguna otra), y el viejo sobra: {got3}")
    finally:
        photodates.dates, photoplaces.places = real_d, real_p  # type: ignore[assignment]

    bad = [t for ok, t in results if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} verificaciones OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
