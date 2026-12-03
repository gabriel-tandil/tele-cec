"""Los grupos de caras sin nombre y a quién se parece cada una: lo que usa el etiquetado del celular.

- Grupos (tabla grupos(cara, grupo)): las caras sin nombre que se parecen entre sí, juntas (el número de grupo es
  el id de su cara raíz). Se arma con los vecinos más parecidos de cada cara y uniendo de mayor a menor parecido si
  el promedio entre los dos grupos llega al umbral (0,487: más alto = grupos más puros y más chicos). Las caras con
  nombre conservan su grupo.
- Por persona (por_persona.npz, en la carpeta de caras): para cada cara sin nombre, las MEJORES personas más
  parecidas. El parecido con una persona es el promedio de sus 10 caras más parecidas, sin contar las del mismo
  archivo.
Se recalcula de fondo (con la TV sin usar) después de que el indexador agrega caras, o cuando se pide desde el celular.
Corre aparte, con el Python de la carpeta de caras y la prioridad más baja (se puede cortar en cualquier momento: lo
de la base se escribe en una sola transacción y el .npz se reemplaza entero). No importa nada de tele_cec:

    venv/bin/python -I facegroups.py CARPETA [grupos] [personas]
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

log = logging.getLogger("actividades")

IGNORE = "(ignorar)"   # (como en faces.py)

THRESHOLD = 0.487
NEIGHBORS = 40
MIN_NAMED = 10   # caras con nombre que necesita una persona para «Por persona»
BEST = 4
PER_PERSON_FILE = "por_persona.npz"


def _connect(folder: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(folder / "caras.sqlite"), timeout=60)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("CREATE TABLE IF NOT EXISTS grupos(cara INTEGER PRIMARY KEY REFERENCES caras(id) ON DELETE CASCADE, grupo INT)")
    c.execute("CREATE INDEX IF NOT EXISTS grupos_grupo ON grupos(grupo)")
    c.execute("CREATE TABLE IF NOT EXISTS noes(cara INTEGER REFERENCES caras(id) ON DELETE CASCADE, persona INTEGER, "
              "PRIMARY KEY(cara, persona))")
    c.execute("CREATE TABLE IF NOT EXISTS revisados(clave TEXT PRIMARY KEY)")
    return c


def _vectors(rows: list, col: int):
    import numpy as np  # noqa: PLC0415
    if not rows:
        return np.zeros((0, 128), np.float32)
    return np.frombuffer(b"".join(r[col] for r in rows), np.float32).reshape(len(rows), -1)


def _neighbors(V, u: float):
    """Aristas (parecido, i, j) con los NEIGHBORS más parecidos de cada cara."""
    import numpy as np  # noqa: PLC0415
    n = len(V)
    S, I, J = [], [], []
    for a in range(0, n, 2000):
        s = V[a:a + 2000] @ V.T
        k = min(NEIGHBORS + 1, n)
        t = np.argpartition(-s, k - 1, axis=1)[:, :k]
        v = np.take_along_axis(s, t, 1)
        f = np.repeat(np.arange(a, a + len(s)), k)
        t, v = t.ravel(), v.ravel()
        m = (v >= u) & (f != t)
        S.append(v[m])
        I.append(np.minimum(f, t)[m])
        J.append(np.maximum(f, t)[m])
    S, I, J = map(np.concatenate, (S, I, J))
    _, q = np.unique(I.astype(np.int64) * n + J, return_index=True)
    return S[q], I[q], J[q]


def cluster(V, u: float = THRESHOLD):
    """La raíz de cada cara: une de mayor a menor parecido si el promedio entre los dos grupos llega a u."""
    import numpy as np  # noqa: PLC0415
    n = len(V)
    parent = np.arange(n)
    total = V.astype(np.float32).copy()
    count = np.ones(n, int)

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    if n < 2:
        return parent
    S, I, J = _neighbors(V, u)
    o = np.argsort(-S)
    pairs = list(zip(I[o].tolist(), J[o].tolist()))
    for _ in range(4):
        joined = 0
        rest = []
        for i, j in pairs:
            a, b = root(i), root(j)
            if a == b:
                continue
            if float(total[a] @ total[b]) / (count[a] * count[b]) >= u:
                if count[a] < count[b]:
                    a, b = b, a
                parent[b] = a
                total[a] += total[b]
                count[a] += count[b]
                joined += 1
            else:
                rest.append((i, j))
        pairs = rest
        if not joined:
            break
    return np.array([root(i) for i in range(n)])


def regroup(folder: Path, u: float = THRESHOLD) -> int:
    """Rearma los grupos de las caras sin nombre: cuántos grupos (de 2 o más) quedaron."""
    import numpy as np  # noqa: PLC0415
    t0 = time.monotonic()
    c = _connect(folder)
    try:
        rows = c.execute("SELECT id, vector FROM caras WHERE persona IS NULL ORDER BY id").fetchall()
        if not rows:
            return 0
        V = _vectors(rows, 1)
        g = cluster(V, u)
        ids = np.array([r[0] for r in rows])
        _r, inv, cnt = np.unique(g, return_inverse=True, return_counts=True)
        ok = cnt[inv] > 1
        with c:
            c.execute("DELETE FROM grupos WHERE cara IN (SELECT id FROM caras WHERE persona IS NULL)")
            c.executemany("INSERT OR REPLACE INTO grupos VALUES (?, ?)",
                          [(int(i), int(ids[k])) for i, k, o in zip(ids, g, ok) if o])
        n = int((cnt > 1).sum())
        log.info("Caras: %d grupos con %d de %d caras sin nombre (%.0f s)", n, int(ok.sum()), len(rows),
                 time.monotonic() - t0)
        return n
    finally:
        c.close()


def per_person(folder: Path) -> int:
    """Para cada cara sin nombre, las BEST personas más parecidas → por_persona.npz: cuántas caras."""
    import numpy as np  # noqa: PLC0415
    t0 = time.monotonic()
    c = _connect(folder)
    try:
        named = c.execute("SELECT c.id, c.archivo, c.persona, c.vector FROM caras c JOIN personas p ON p.id = c.persona "
                          "WHERE p.nombre != ?", (IGNORE,)).fetchall()
        unnamed = c.execute("SELECT id, archivo, vector FROM caras WHERE persona IS NULL").fetchall()
    finally:
        c.close()
    An = np.array([r[1] for r in named])
    Pn = np.array([r[2] for r in named])
    Vn = _vectors(named, 3)
    ids = np.array([r[0] for r in unnamed])
    A = np.array([r[1] for r in unnamed])
    V = _vectors(unnamed, 2)
    people, k = np.unique(Pn, return_counts=True) if len(Pn) else (np.array([], int), np.array([], int))
    people = people[k >= MIN_NAMED]
    out = folder / PER_PERSON_FILE
    if len(people) < 2 or not len(ids):
        try:
            out.unlink()
        except OSError:
            pass
        return 0
    S = np.full((len(ids), len(people)), -1, np.float32)
    for j, p in enumerate(people):
        w = np.where(Pn == p)[0]
        W = Vn[w].T
        q = An[w]
        for a in range(0, len(ids), 1000):
            s = V[a:a + 1000] @ W
            s[A[a:a + 1000, None] == q[None]] = -1
            t = np.partition(s, len(w) - 10, axis=1)[:, -10:]
            ok = t > -1
            S[a:a + 1000, j] = np.where(ok.sum(1) >= 3, (t * ok).sum(1) / np.maximum(ok.sum(1), 1), -1)
    o = np.argsort(-S, axis=1)[:, :BEST]
    tmp = folder / (PER_PERSON_FILE + f".{os.getpid()}.tmp.npz")
    np.savez(tmp, ids=ids, arch=A, per=people[o], sim=np.take_along_axis(S, o, 1))
    tmp.replace(out)
    log.info("Caras: «por persona» de %d caras con %d personas (%.0f s)", len(ids), len(people), time.monotonic() - t0)
    return len(ids)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("uso: facegroups.py CARPETA [grupos] [personas]", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        os.nice(19)
    except OSError:
        pass
    folder = Path(argv[1])
    what = set(argv[2:]) or {"grupos", "personas"}
    if "grupos" in what:
        regroup(folder)
    if "personas" in what:
        per_person(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
