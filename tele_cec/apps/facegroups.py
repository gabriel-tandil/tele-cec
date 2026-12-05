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

    venv/bin/python -I facegroups.py CARPETA [grupos] [orden] [personas] [revisar]

(grupos también rehace el orden; orden: solo el orden de los grupos, ver order; revisar: los nombres para
revisar, ver review.)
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
NOT_FACE = "(no es una cara)"
SPECIAL = (IGNORE, NOT_FACE)

THRESHOLD = 0.487
NEIGHBORS = 40
MIN_NAMED = 10   # caras con nombre que necesita una persona para «Por persona»
BEST = 4
PER_PERSON_FILE = "por_persona.npz"
ORDER_FILE = "orden_grupos.npz"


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
                          "WHERE p.nombre NOT IN (?, ?)", SPECIAL).fetchall()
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


def order(folder: Path) -> int:
    """El parecido de cada grupo con cada persona (el promedio de sus 10 caras más parecidas al promedio del grupo)
    → orden_grupos.npz: con eso la pestaña Grupos ordena por «¿Es Fulano?» al instante (calcularlo tarda: miles de
    grupos contra decenas de miles de caras con nombre). Cuántos grupos."""
    import numpy as np  # noqa: PLC0415
    c = _connect(folder)
    try:
        rows = c.execute("SELECT g.grupo, c.vector FROM grupos g JOIN caras c ON c.id = g.cara "
                         "WHERE c.persona IS NULL").fetchall()
        named = c.execute("SELECT c.persona, c.vector FROM caras c JOIN personas p ON p.id = c.persona "
                          "WHERE p.nombre NOT IN (?, ?) ORDER BY c.persona", SPECIAL).fetchall()
    finally:
        c.close()
    gr = np.zeros(0, np.int64)
    ps = np.zeros(0, np.int64)
    S = np.zeros((0, 0), np.float32)
    if rows and named:
        gr, inv = np.unique([x[0] for x in rows], return_inverse=True)
        M = np.zeros((len(gr), 128), np.float32)
        np.add.at(M, inv, _vectors(rows, 1))
        M /= np.linalg.norm(M, axis=1, keepdims=True)
        P = np.array([x[0] for x in named])
        V = _vectors(named, 1)
        ps = np.unique(P)
        S = np.empty((len(gr), len(ps)), np.float32)
        for j, p in enumerate(ps):
            W = V[P == p]
            k = min(10, len(W))
            for a in range(0, len(gr), 1000):
                S[a:a + 1000, j] = np.partition(M[a:a + 1000] @ W.T, len(W) - k, axis=1)[:, -k:].mean(1)
    tmp = folder / f"orden.{os.getpid()}.tmp.npz"
    np.savez(tmp, grupos=gr, personas=ps, sim=S)
    tmp.replace(folder / ORDER_FILE)
    log.info("Caras: orden de %d grupos contra %d personas", len(gr), len(ps))
    return len(gr)


def review(folder: Path) -> int:
    """Nombres para revisar → revisar.json (lo muestra la pestaña Revisar del celular): la misma persona dos veces en
    un archivo, caras más parecidas a otra persona, grupos que menos se parecen al resto de su persona, y «pares»:
    cada cara contra las demás de su persona sin las de su propio grupo (que se respaldan entre sí y tapan los
    errores). Cuántos casos."""
    import json  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    c = _connect(folder)
    try:
        r = c.execute("SELECT c.id, p.nombre, a.id, a.tipo, a.rel, c.x1, c.y1, c.x2, c.y2, c.puntaje, c.vector FROM caras c "
                      "JOIN personas p ON p.id = c.persona JOIN archivos a ON a.id = c.archivo WHERE p.nombre NOT IN (?, ?) "
                      "ORDER BY a.rel", SPECIAL).fetchall()
        groups_of = dict(c.execute("SELECT cara, grupo FROM grupos"))
    finally:
        c.close()
    if not r:
        cases: list = []
    else:
        V = _vectors(r, 10)
        N = np.array([x[1] for x in r])
        A = np.array([x[2] for x in r])
        ns = sorted(set(N.tolist()))
        S = np.full((len(r), len(ns)), -1, np.float32)
        for j, n in enumerate(ns):
            q = np.where(N == n)[0]
            W = V[q]
            k = min(10, len(q) - 1)
            if k < 1:
                continue
            for a in range(0, len(r), 2000):
                s = V[a:a + 2000] @ W.T
                s[A[a:a + 2000, None] == A[q][None]] = -1   # ni ella misma ni otra del mismo archivo
                S[a:a + 2000, j] = np.partition(s, len(q) - k, axis=1)[:, -k:].mean(1)
        ix = {n: i for i, n in enumerate(ns)}

        def face(i: int) -> dict:
            o = S[i].copy()
            p = float(o[ix[N[i]]])
            o[ix[N[i]]] = -1
            b = int(o.argmax())
            x = r[i]
            return {"id": x[0], "propia": round(p, 2), "otra": ns[b], "sotra": round(float(o[b]), 2),
                    "lado": int(min(x[7] - x[5], x[8] - x[6])), "puntaje": round(x[9], 2)}

        def iou(a, b) -> float:
            w = min(a[7], b[7]) - max(a[5], b[5])
            h = min(a[8], b[8]) - max(a[6], b[6])
            if w <= 0 or h <= 0:
                return 0
            return w * h / ((a[7] - a[5]) * (a[8] - a[6]) + (b[7] - b[5]) * (b[8] - b[6]) - w * h)
        rep: dict = {}
        for i, x in enumerate(r):
            rep.setdefault((x[1], x[2]), []).append(i)
        out = []
        for (n, _), q in rep.items():
            if len(q) >= 2:
                out.append({"motivo": "repetida", "nombre": n, "tipo": r[q[0]][3], "rel": r[q[0]][4],
                            "caras": [face(i) for i in q], "entre": round(float(V[q[0]] @ V[q[1]]), 2),
                            "iou": round(iou(r[q[0]], r[q[1]]), 2)})
        own = np.array([S[i, ix[n]] for i, n in enumerate(N)])
        T = S.copy()
        T[np.arange(len(N)), [ix[n] for n in N]] = -1
        for i in np.where(T.max(1) - own > .05)[0]:
            out.append({"motivo": "dudosa", "nombre": str(N[i]), "tipo": r[i][3], "rel": r[i][4], "caras": [face(i)]})
        cases = []
        G = np.array([groups_of.get(x[0], -1) for x in r])
        gr = []
        for n in ns:
            q = N == n
            for g in set(G[q].tolist()) - {-1}:
                d = q & (G == g)
                o = q & (G != g)
                if d.sum() < 4 or o.sum() < 20:
                    continue
                m = V[d].mean(0)
                m /= np.linalg.norm(m)
                gr.append((float(np.sort(V[o] @ m)[-10:].mean()), n, g, np.where(d)[0], len(set(A[d]) & set(A[o]))))
        for p, n, g, d, both in sorted(gr, key=lambda x: x[0])[:22]:
            cases.append({"tipo": "grupo", "clave": f"g{g}-{n}", "nombre": n, "ids": [r[i][0] for i in d],
                          "texto": f"grupo de {len(d)} caras, parecido {p:.2f} con el resto de {n}; en {both} archivos "
                                   f"hay además otra cara con ese nombre"})
        for d in sorted(out, key=lambda d: (d["motivo"], d["nombre"], d.get("entre") or 0)):
            ids = [x["id"] for x in d["caras"]]
            t = " / ".join(f"{d['nombre']} {x['propia']}, {x['otra']} {x['sotra']}" for x in d["caras"])
            cases.append({"tipo": d["motivo"], "clave": d["motivo"][0] + "-".join(map(str, ids)) + "-" + d["nombre"],
                          "nombre": d["nombre"], "ids": ids,
                          "texto": d["rel"] + (f" · entre sí {d['entre']}" if d["motivo"] == "repetida" else "")
                          + " · parecido: " + t})
        P = np.full(len(r), -1, np.float32)
        for n in ns:
            q = np.where(N == n)[0]
            for g in set(G[q].tolist()):
                d = q[G[q] == g]
                o = q[G[q] != g] if g >= 0 else q
                if len(o) < 100:  # con tan pocas de afuera no se puede comparar
                    continue
                for a in range(0, len(d), 2000):
                    e = d[a:a + 2000]
                    s = V[e] @ V[o].T
                    s[A[e][:, None] == A[o][None]] = -1
                    P[e] = np.partition(s, len(o) - 10, axis=1)[:, -10:].mean(1)
        b = T.argmax(1)
        mg = T.max(1) - P
        pairs: dict = {}
        for i in np.where((P > -.5) & (mg > .03))[0]:
            pairs.setdefault((str(N[i]), ns[b[i]]), []).append((float(mg[i]), i))
        sec = []
        for (n, o), lst in sorted(pairs.items(), key=lambda x: -len(x[1])):
            lst.sort(reverse=True)
            sec.append({"tipo": "pares", "clave": f"p-{n}-{o}", "nombre": n, "otra": o, "ids": [r[i][0] for _, i in lst[:300]],
                        "texto": f"dicen {n}, pero se parecen más a {o}: {len(lst)} caras"
                                 + (" (las 300 más dudosas)" if len(lst) > 300 else "") + ", de más a menos dudosa"})
        cases = sec + cases
    f = folder / "revisar.json"
    tmp = folder / f"revisar.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(cases, ensure_ascii=False), "utf-8")
    tmp.replace(f)
    log.info("Caras: %d casos para revisar", len(cases))
    return len(cases)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("uso: facegroups.py CARPETA [grupos] [orden] [personas] [revisar]", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        os.nice(19)
    except OSError:
        pass
    folder = Path(argv[1])
    what = set(argv[2:]) or {"grupos", "personas"}
    if "revisar" in what:
        review(folder)
    if "grupos" in what:
        regroup(folder)
    if "grupos" in what or "orden" in what:
        order(folder)
    if "personas" in what:
        per_person(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
