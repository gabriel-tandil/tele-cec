"""El etiquetado completo de caras desde el celular (la página /caras): lo que responde cada pedido de la página.

Pestañas de la página:
- Grupos: las caras sin nombre agrupadas por parecido (ver facegroups.py), ordenadas por «¿Es Fulano?» de mayor a
  menor (o por tamaño, o por lo unidos que están: el parecido promedio entre sus caras); se pueden dejar solo los
  parecidos a una persona; nombrar todo el grupo, solo las marcadas o el resto.
- Por persona: para cada persona, tandas de caras sin nombre que se le parecen («seguras»: parecido ≥ 0,50 y 0,10
  más que con la segunda; «dudosas»: el resto). Se confirman todas menos las marcadas, que quedan como «no es».
- Personas: las personas con sus caras (cambiar el nombre, pasar o quitar las marcadas) y buscar varias juntas.
- Revisar: nombres sospechosos (ver facegroups.review).
Todo escribe en la misma base que la TV (faces.FaceDB), con el mismo «deshacer».
"""

from __future__ import annotations

import json
import os
from typing import Any

from .faces import NOT_FACE, SPECIAL, FaceDB

PAGE = 15          # grupos por página
SAMPLE = 40        # caras que se muestran de cada grupo (repartidas)
FLOOR_ALL = 0.42   # por debajo no se sugiere a nadie en Grupos
FLOOR_VIEW = 0.35  # ni en el visor
SURE, MARGIN, BATCH = 0.5, 0.1, 60   # «Por persona»: seguras, ventaja sobre la segunda, de a cuántas
REVIEW_FILE = "revisar.json"
PER_PERSON_FILE = "por_persona.npz"
ORDER_FILE = "orden_grupos.npz"   # (lo arma facegroups.order)
MAX_SUG_FILE = 40   # las caras de una foto o video a las que se les busca a quién se parecen (of_file)


def _shown(name: str) -> str:
    """Cómo se muestra un nombre: las dos marcas que no son personas, con el mismo texto que en las páginas."""
    return {SPECIAL[0]: "Desconocido", SPECIAL[1]: "No es una cara"}.get(name, name)


class FaceLabeler:
    def __init__(self, db: FaceDB):
        self.db = db
        self._order: dict[int, dict[int, float]] = {}   # último orden por parecido (se recalcula al pedirlo)
        self._pp: dict[str, Any] = {}                   # por_persona.npz leído
        self._order_t = 0                                # orden_grupos.npz leído (mtime)
        self._close: tuple[int, dict[int, float]] = (0, {})   # lo unidos que están los grupos (ver _closeness)

    # ------------------------------------------------------------ ayudas
    def _c(self):
        c = self.db._c()
        c.execute("CREATE TABLE IF NOT EXISTS grupos(cara INTEGER PRIMARY KEY REFERENCES caras(id) ON DELETE CASCADE, "
                  "grupo INT)")
        c.execute("CREATE TABLE IF NOT EXISTS revisados(clave TEXT PRIMARY KEY)")
        c.execute("CREATE TABLE IF NOT EXISTS noes(cara INTEGER REFERENCES caras(id) ON DELETE CASCADE, persona INTEGER, "
                  "PRIMARY KEY(cara, persona))")
        return c

    @staticmethod
    def _vec(b: bytes):
        import numpy as np  # noqa: PLC0415
        return np.frombuffer(b, np.float32)

    def people(self) -> list[list]:
        """[[id, nombre, caras, la cara que la muestra]] de las personas con caras, de la que tiene más a la que tiene
        menos (la cara: la elegida o una que se ve bien, ver FaceDB.portraits; None en «(ignorar)»)."""
        faces = self.db.portraits()
        return [list(r) + [faces.get(r[0])] for r in self._c().execute(
            "SELECT p.id, p.nombre, count(c.id) n FROM personas p LEFT JOIN caras c ON c.persona = p.id "
            "GROUP BY p.id HAVING n > 0 ORDER BY n DESC").fetchall()]

    def _named(self):
        """(vectores, personas, archivos, ids, {persona: nombre}) de las caras con nombre (sin «(ignorar)»)."""
        ids, arch, per, vec, _cuts = self.db._named_vectors()
        names = dict(self._c().execute("SELECT id, nombre FROM personas WHERE nombre NOT IN (?, ?)", SPECIAL).fetchall())
        return vec, per, arch, ids, {int(p): names[int(p)] for p in set(per.tolist()) if int(p) in names}

    def _order_faces(self, rows: list, mode: str) -> list[int]:
        """rows: (id, vector) por fecha. «sim»: por la dirección en que más difieren (las parecidas quedan juntas);
        «nueva»: al revés (las más nuevas primero)."""
        import numpy as np  # noqa: PLC0415
        if mode == "nueva":
            rows = rows[::-1]
        if mode == "sim" and len(rows) > 2:
            V = np.stack([self._vec(x[1]) for x in rows])
            V = V - V.mean(0)
            o = np.argsort(V @ np.linalg.eigh(V.T @ V)[1][:, -1])
            rows = [rows[k] for k in o]
        return [x[0] for x in rows]

    def group_faces(self, g: int, top: int | None = None, mode: str = "fecha") -> list[int]:
        ids = self._order_faces(self._c().execute(
            "SELECT c.id, c.vector FROM caras c JOIN grupos g ON g.cara = c.id JOIN archivos a ON a.id = c.archivo "
            "WHERE g.grupo = ? AND c.persona IS NULL ORDER BY a.rel", (g,)).fetchall(), mode)
        return ids if not top or len(ids) <= top else [ids[int(k * len(ids) / top)] for k in range(top)]

    # ------------------------------------------------------------ Grupos
    def _suggest_groups(self, groups: list[int]) -> dict[int, list]:
        import numpy as np  # noqa: PLC0415
        V, P, _A, _I, N = self._named()
        out: dict[int, list] = {}
        if not len(V):
            return out
        for g in groups:
            rows = self._c().execute("SELECT vector FROM caras c JOIN grupos g ON g.cara = c.id WHERE g.grupo = ? "
                                     "AND persona IS NULL LIMIT 300", (g,)).fetchall()
            if not rows:
                continue
            m = np.stack([self._vec(x[0]) for x in rows]).mean(0)
            s = V @ (m / np.linalg.norm(m))
            best = max(((float(np.sort(s[P == p])[-10:].mean()), N[p]) for p in N), default=(0, None))
            if best[1] and best[0] >= FLOOR_ALL:
                out[g] = [best[1], round(best[0], 2)]
        return out

    def order_file(self):
        return self.db.dir / ORDER_FILE

    def _load_order(self) -> bool:
        """El orden calculado de fondo (orden_grupos.npz), si hay uno más nuevo que el leído."""
        import numpy as np  # noqa: PLC0415
        try:
            t = os.stat(self.order_file()).st_mtime_ns
        except OSError:
            return False
        if t == self._order_t and self._order:
            return True
        try:
            with np.load(self.order_file()) as z:
                gr, ps, S = z["grupos"].tolist(), z["personas"].tolist(), z["sim"].astype(np.float32)
        except (OSError, ValueError, KeyError):
            return False
        self._order = {int(p): dict(zip(gr, S[:, j].tolist())) for j, p in enumerate(ps)}
        self._order_t = t
        return True

    def _similarities(self) -> None:
        """El parecido de cada grupo con cada persona: el promedio de sus 10 caras más parecidas al promedio del grupo
        (aquí mismo: solo si no está el calculado de fondo, que es lo mismo pero no traba)."""
        import numpy as np  # noqa: PLC0415
        rows = self._c().execute("SELECT g.grupo, c.vector FROM grupos g JOIN caras c ON c.id = g.cara "
                                 "WHERE c.persona IS NULL").fetchall()
        self._order.clear()
        V, P, _A, _I, N = self._named()
        if not rows or not len(V):
            return
        gr, inv = np.unique([x[0] for x in rows], return_inverse=True)
        M = np.zeros((len(gr), V.shape[1]), np.float32)
        np.add.at(M, inv, np.stack([self._vec(x[1]) for x in rows]))
        M /= np.linalg.norm(M, axis=1, keepdims=True)
        for p in N:
            W = V[P == p]
            k = min(10, len(W))
            t = np.empty(len(gr), np.float32)
            for a in range(0, len(gr), 1000):
                t[a:a + 1000] = np.partition(M[a:a + 1000] @ W.T, len(W) - k, axis=1)[:, -k:].mean(1)
            self._order[int(p)] = dict(zip(gr.tolist(), t.tolist()))

    def groups(self, start: int, mode: str, reorder: bool, faces_mode: str, near: int = 0) -> dict[str, Any]:
        """Una página de grupos en el orden pedido (mode: «todos», «tam», «cerca» o el id de una persona); con near,
        solo los parecidos a esa persona (parecido ≥ FLOOR_ALL), y en «todos», del más al menos parecido a ella."""
        with self.db._lock:
            c = self._c()
            g = c.execute("SELECT g.grupo, count(*) n FROM grupos g JOIN caras c ON c.id = g.cara WHERE c.persona IS NULL "
                          "GROUP BY g.grupo HAVING n > 1 ORDER BY n DESC, g.grupo").fetchall()
            people = self.people()
            names = {x[0]: x[1] for x in people}
            if near and near in names:
                if not self._load_order() and (reorder or not self._order):
                    self._similarities()
                sim = self._order.get(near, {})
                g = [x for x in g if sim.get(x[0], 0) >= FLOOR_ALL]
                if mode == "todos":
                    mode = str(near)
            sug = None
            close = None
            if mode == "cerca":   # los más unidos primero (en un empate, el más grande)
                close = self._closeness(c, g)
                g.sort(key=lambda x: (-close.get(x[0], 0), -x[1], x[0]))
            elif mode != "tam":  # «todos» o el id de una persona
                if not self._load_order() and (reorder or not self._order):
                    self._similarities()
                ps = [p for p in self._order if p in names and (mode == "todos" or str(p) == str(mode))]
                best = {k: max(((self._order[p].get(k, 0), p) for p in ps), default=(0, None)) for k, _ in g}
                floor = FLOOR_ALL if mode == "todos" else 0
                g.sort(key=lambda x: -best[x[0]][0] if best[x[0]][0] >= floor else 1)
                sug = {k: [names[v[1]], round(v[0], 2)] for k, v in best.items() if v[1] and v[0] >= floor and v[0] > 0}
            sel = g[start:start + PAGE]
            if sug is None:
                sug = self._suggest_groups([x[0] for x in sel])
            return {"total": len(g), "personas": people, "faltan": sum(x[1] for x in g),
                    "hechas": c.execute("SELECT count(*) FROM caras WHERE persona IS NOT NULL").fetchone()[0],
                    "grupos": [{"g": k, "n": n, "caras": self.group_faces(k, SAMPLE, faces_mode), "sug": sug.get(k),
                                **({"cerca": round(close.get(k, 0), 2)} if close is not None else {})}
                               for k, n in sel]}

    def _closeness(self, c, g: list) -> dict[int, float]:
        """{grupo: parecido promedio entre cada par de sus caras sin nombre} (con los vectores normalizados, el
        promedio de los pares sale de la suma: (|Σv|² − n) / (n(n − 1))). Se guarda mientras los grupos no cambien
        (se pide de nuevo en cada página)."""
        import numpy as np  # noqa: PLC0415
        key = hash(tuple(map(tuple, g)))
        if self._close[0] == key:
            return self._close[1]
        rows = c.execute("SELECT g.grupo, c.vector FROM grupos g JOIN caras c ON c.id = g.cara "
                         "WHERE c.persona IS NULL ORDER BY g.grupo").fetchall()
        out: dict[int, float] = {}
        if rows:
            ks = np.array([r[0] for r in rows])
            V = np.stack([self._vec(r[1]) for r in rows]).astype(np.float32)
            V /= np.maximum(np.linalg.norm(V, axis=1, keepdims=True), 1e-9)
            starts = np.flatnonzero(np.r_[True, ks[1:] != ks[:-1]])
            S = np.add.reduceat(V, starts, axis=0)
            n = np.diff(np.r_[starts, len(ks)]).astype(np.float64)
            sq = (S.astype(np.float64) ** 2).sum(1)
            with np.errstate(divide="ignore", invalid="ignore"):
                m = np.where(n > 1, (sq - n) / (n * (n - 1)), 0.0)
            out = {int(k): float(v) for k, v in zip(ks[starts], m)}
        self._close = (key, out)
        return out

    def group(self, g: int, faces_mode: str) -> list[int]:
        with self.db._lock:
            return self.group_faces(g, None, faces_mode)

    # ------------------------------------------------------------ Personas
    def person(self, p: int, faces_mode: str) -> list[int]:
        """Las caras de una persona: por fecha (la de la foto, como «Por fecha» en la TV; las sin fecha, al final), de la
        más vieja a la más nueva o al revés («nueva»), o las parecidas juntas («sim»)."""
        with self.db._lock:
            rows = self._c().execute(
                "SELECT c.id, c.vector, a.tipo, a.rel FROM caras c JOIN archivos a ON a.id = c.archivo WHERE persona = ? "
                "ORDER BY a.rel", (p,)).fetchall()
        if faces_mode != "sim":
            rows = self._by_date(rows, newest=faces_mode == "nueva")
        return self._order_faces([(r[0], r[1]) for r in rows], "sim" if faces_mode == "sim" else "fecha")

    def _by_date(self, rows: list, newest: bool) -> list:
        """rows (id, vector, tipo, rel) por la fecha que se sepa de cada archivo (sin leerlos: la guardada, la del
        nombre o la de las carpetas); las que no tienen ninguna, al final en el orden de las carpetas."""
        from . import photodates  # noqa: PLC0415
        paths = [self.db.real_path(t, rel) for _i, _v, t, rel in rows]
        try:
            known = photodates.dates().known(list(dict.fromkeys(paths)))
        except Exception:  # noqa: BLE001  (sin las fechas guardadas: las del nombre y las carpetas igual sirven)
            known = {}
        dated, undated = [], []
        for row, path in zip(rows, paths):
            parts = photodates.date_parts(path, known.get(path))
            if parts is None:
                undated.append(row)
            else:
                dated.append(((parts[0], parts[1] or 0, parts[2] or 0, path), row))
        dated.sort(key=lambda kr: kr[0], reverse=newest)
        return [r for _k, r in dated] + undated

    def together(self, ps: list[int]) -> list[list[int]]:
        """Archivos donde están todas esas personas: una cara de cada una (los cuadros de un video, como uno)."""
        with self.db._lock:
            per = []
            for p in ps:
                d: dict[str, int] = {}
                for i, t, rel in self._c().execute(
                        "SELECT c.id, a.tipo, a.rel FROM caras c JOIN archivos a ON a.id = c.archivo WHERE c.persona = ? "
                        "ORDER BY a.rel", (p,)):
                    d.setdefault(rel.rsplit("__", 1)[0] if t == "video" else rel, i)
                per.append(d)
        if not per:
            return []
        return [[d[k] for d in per] for k in sorted(set.intersection(*map(set, per)))]

    def candidates(self, ids: list[int], g: int) -> list[list]:
        """[[nombre, parecido, su cara más parecida, cuántas caras]]: las personas de más a menos parecidas al
        promedio de esas caras (o del grupo g)."""
        import numpy as np  # noqa: PLC0415
        with self.db._lock:
            c = self._c()
            rows = (c.execute("SELECT c.archivo, c.vector FROM caras c JOIN grupos g ON g.cara = c.id WHERE g.grupo = ? "
                              "AND c.persona IS NULL", (g,)).fetchall() if g else
                    c.execute(f"SELECT archivo, vector FROM caras WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
                    if ids else [])
            V, P, A, I, N = self._named()
        if not rows or not len(V):
            return []
        m = np.stack([self._vec(x[1]) for x in rows]).mean(0)
        m /= np.linalg.norm(m)
        s = V @ m
        s[np.isin(A, [x[0] for x in rows])] = -1
        out = []
        for p, n in N.items():
            q = np.where(P == p)[0]
            v = np.sort(s[q])[-10:]
            v = v[v > -1]
            out.append([n, round(float(v.mean()), 2) if len(v) else 0, int(I[q[s[q].argmax()]]), len(q)])
        return sorted(out, key=lambda x: -x[1])

    def suggested(self, i: int, arch: int, current: str | None) -> list | None:
        """La persona más parecida a esa cara, distinta de la que tiene, sin contar las del mismo archivo ni los
        «no es»."""
        import numpy as np  # noqa: PLC0415
        V, P, A, _I, N = self._named()
        if not len(V):
            return None
        s = V @ self._vec(self._c().execute("SELECT vector FROM caras WHERE id = ?", (i,)).fetchone()[0])
        ok = A != arch
        no = {x[0] for x in self._c().execute("SELECT persona FROM noes WHERE cara = ?", (i,))}
        best = None
        for p, n in N.items():
            if p in no or n == current:
                continue
            q = s[(P == p) & ok]
            if len(q):
                v = float(np.sort(q)[-10:].mean())
                if best is None or v > best[1]:
                    best = [n, v]
        return [best[0], round(best[1], 2)] if best and best[1] >= FLOOR_VIEW else None

    def info(self, i: int, with_sug: bool) -> dict[str, Any]:
        """El archivo de una cara, quiénes más están y (con with_sug) a quién se parece."""
        with self.db._lock:
            c = self._c()
            x = c.execute("SELECT a.id, a.tipo, a.rel, p.nombre FROM caras c JOIN archivos a ON a.id = c.archivo "
                          "LEFT JOIN personas p ON p.id = c.persona WHERE c.id = ?", (i,)).fetchone()
            if not x:
                return {"error": "Esa cara ya no está"}
            who = [y[0] for y in c.execute("SELECT DISTINCT p.nombre FROM caras c JOIN personas p ON p.id = c.persona "
                                           "WHERE c.archivo = ? AND p.nombre NOT IN (?, ?) ORDER BY 1", (x[0], *SPECIAL))]
            sug = self.suggested(i, x[0], x[3]) if with_sug else None
        return {"rel": x[2].rsplit("__", 1)[0] if x[1] == "video" else x[2], "video": x[1] == "video", "quienes": who,
                "nombre": x[3], "sug": sug}

    def of_file(self, path: str) -> dict[str, Any]:
        """Las caras de una foto (o de los cuadros de un video), para etiquetarlas desde la presentación del celular:
        {"video", "caras": [{"id", "nombre", "box", "cuadro", "sug"}]}, de izquierda a derecha y por cuadro. box en
        píxeles de /api/caras/foto/ID (la foto como la vio el indexador, o el cuadro del video); sug: [nombre,
        parecido] de la persona más parecida (distinta de la que tiene), o None."""
        faces = self.db.faces_of(path)
        video = any(f["frame"] for f in faces)
        out = []
        with self.db._lock:
            c = self._c()
            for k, f in enumerate(faces):
                sug = None
                if k < MAX_SUG_FILE and f["name"] not in SPECIAL:
                    arch = c.execute("SELECT archivo FROM caras WHERE id = ?", (f["id"],)).fetchone()
                    try:
                        sug = self.suggested(f["id"], arch[0], f["name"] or None) if arch else None
                    except ImportError:
                        sug = None
                out.append({"id": f["id"], "nombre": f["name"] or None, "box": [round(v, 1) for v in f["box"]],
                            "cuadro": f["frame"], "sug": sug})
        return {"video": video, "caras": out}

    def of_face(self, i: int) -> dict[str, Any]:
        """Las caras de la foto (o video) donde está esa cara (ver of_file)."""
        where = self.photo_of(i)
        return self.of_file(where[1]) if where else {"error": "Esa cara ya no está"}

    def photo_of(self, i: int) -> tuple[str, str, tuple] | None:
        """(tipo, ruta, caja) de una cara (un cuadro de video: la ruta del video)."""
        with self.db._lock:
            x = self._c().execute("SELECT a.tipo, a.rel, c.x1, c.y1, c.x2, c.y2 FROM caras c JOIN archivos a "
                                  "ON a.id = c.archivo WHERE c.id = ?", (i,)).fetchone()
        return (x[0], self.db.real_path(x[0], x[1]), tuple(x[2:])) if x else None

    # ------------------------------------------------------------ Revisar y Por persona
    def review(self) -> list[dict]:
        """Los casos de revisar.json que siguen pendientes, solo con las caras que conservan ese nombre."""
        try:
            with open(self.db.dir / REVIEW_FILE, encoding="utf-8") as fh:
                cases = json.load(fh)
        except (OSError, ValueError):
            return []
        with self.db._lock:
            c = self._c()
            ok = {x[0] for x in c.execute("SELECT clave FROM revisados")}
            out = []
            for d in cases:
                if not isinstance(d, dict) or "clave" not in d or d["clave"] in ok:
                    continue
                ids = [i for i in d["ids"] if c.execute("SELECT 1 FROM caras c JOIN personas p ON p.id = c.persona "
                                                        "WHERE c.id = ? AND p.nombre = ?", (i, d["nombre"])).fetchone()]
                if d["tipo"] == "pares":
                    ids = [i for i in ids if f"c{i}-{d['nombre']}" not in ok]
                if len(ids) >= (2 if d["tipo"] == "repetida" else 1):
                    out.append({**d, "ids": ids})
        return out

    def per_person(self) -> dict | None:
        """{persona: {"seguras": [(cara, parecido, segunda, parecido2, repetida)], "dudosas": [...]}} de las caras que
        siguen sin nombre (sin los «no es»). None si todavía no se calculó."""
        import numpy as np  # noqa: PLC0415
        f = self.db.dir / PER_PERSON_FILE
        try:
            t = os.stat(f).st_mtime_ns
        except OSError:
            return None
        if self._pp.get("t") != t:
            with np.load(f) as z:
                self._pp.update(t=t, rows=list(zip(*(z[k].tolist() for k in ("ids", "arch", "per", "sim")))))
        with self.db._lock:
            c = self._c()
            free = {x[0] for x in c.execute("SELECT id FROM caras WHERE persona IS NULL")}
            noes = set(c.execute("SELECT cara, persona FROM noes"))
            alive = {x[0]: x[1] for x in self.people()}
            have = set(c.execute("SELECT archivo, persona FROM caras WHERE persona IS NOT NULL"))
        out: dict[int, Any] = {}
        for i, a, per, sim in self._pp["rows"]:
            if i not in free:
                continue
            v = [(p, s) for p, s in zip(per, sim) if p in alive and (i, p) not in noes and s > -1]
            if not v or v[0][1] < SURE:
                continue
            p, s = v[0]
            p2, s2 = v[1] if len(v) > 1 else (None, 0)
            out.setdefault(p, []).append((i, a, s, alive.get(p2, ""), s2))
        for p, lst in out.items():
            lst.sort(key=lambda x: -x[2])
            seen: set = set()
            d: dict[str, list] = {"seguras": [], "dudosas": []}
            for i, a, s, n2, s2 in lst:
                rep = (a, p) in have or a in seen   # la misma persona dos veces en una foto es raro: al final
                d["seguras" if s - s2 >= MARGIN and not rep else "dudosas"].append(
                    (i, round(s, 2), n2, round(s2, 2), rep))
                seen.add(a)
            d["dudosas"].sort(key=lambda x: (x[4], x[3] - x[1]))
            out[p] = d
        return out

    def per_person_page(self, p: int | None, kind: str) -> dict[str, Any]:
        r = self.per_person()
        with self.db._lock:
            people = self.people()
        names = {x[0]: x[1] for x in people}
        if r is None:
            return {"falta": True}
        if p is not None:
            d = r.get(p, {"seguras": [], "dudosas": []})
            t = "dudosas" if kind == "dudosas" else "seguras"
            return {"nombre": names.get(p, "?"), "seguras": len(d["seguras"]), "dudosas": len(d["dudosas"]),
                    "caras": d[t][:BATCH], "personas": people}
        return {"personas": people, "hora": int(self._pp["t"] / 1e9),
                "lista": sorted(([q, names[q], len(d["seguras"]), len(d["dudosas"]), (d["seguras"] or d["dudosas"])[0][0]]
                                 for q, d in r.items() if q in names and (d["seguras"] or d["dudosas"])),
                                key=lambda x: (-x[2], -x[3]))}

    # ------------------------------------------------------------ acciones
    def _pid(self, name: str) -> int:
        pid = self.db.person_id(name)
        if pid is None:
            raise ValueError("falta el nombre")
        return pid

    def action(self, d: dict) -> str:
        """Una acción de la página (nombrar, soltar, noes, quitar, renombrar, bien, tanda, deshacer): el texto para
        mostrar. ValueError si el pedido está mal."""
        q = d.get("que")
        if q == "deshacer":
            return "Deshecho" if self.db.undo() else "No hay nada para deshacer"
        with self.db._lock:
            c = self._c()
            n = len(self.db._undo)
            try:
                msg = self._action(c, q, d)
                c.commit()
            except Exception:
                c.rollback()
                del self.db._undo[n:]   # lo que no se hizo no se deshace
                raise
            self.db.changed()
            return msg

    def _action(self, c, q: str, d: dict) -> str:
        name = " ".join(str(d.get("nombre") or "").split())[:80]
        if q == "nombrar":  # todo el grupo menos las sacadas, que quedan sueltas
            if not name:
                raise ValueError("falta el nombre")
            out = {int(x) for x in d.get("fuera") or []}
            allf = self.group_faces(int(d["g"]))
            self.db.push_undo(self.db.snapshot(allf))
            p = self._pid(name)
            for i in allf:
                if i in out:
                    c.execute("DELETE FROM grupos WHERE cara = ?", (i,))
                else:
                    c.execute("UPDATE caras SET persona = ? WHERE id = ?", (p, i))
            return f"{len(allf) - len(out & set(allf))} caras → {_shown(name)}"
        if q == "nombrar_ids":  # solo las marcadas
            ids = [int(x) for x in d.get("ids") or []]
            if not name or not ids:
                raise ValueError("falta el nombre o marcar caras")
            self.db.push_undo(self.db.snapshot(ids))
            p = self._pid(name)
            c.executemany("UPDATE caras SET persona = ? WHERE id = ?", [(p, i) for i in ids])
            return f"{len(ids)} caras → {_shown(name)}"
        if q == "soltar":  # sin nombre, pero conservan su grupo
            ids = [int(x) for x in d.get("ids") or []]
            self.db.push_undo(self.db.snapshot(ids))
            c.executemany("UPDATE caras SET persona = NULL WHERE id = ?", [(i,) for i in ids])
            return f"{len(ids)} caras sin nombre"
        if q == "noes":  # el nombre que tiene esa cara está mal: sin nombre, y no se lo vuelve a proponer
            i = int(d["i"])
            x = c.execute("SELECT c.persona, p.nombre FROM caras c JOIN personas p ON p.id = c.persona WHERE c.id = ?",
                          (i,)).fetchone()
            if not x or x[1] in SPECIAL:
                raise ValueError("esa cara no tiene nombre")
            known = c.execute("SELECT 1 FROM noes WHERE cara = ? AND persona = ?", (i, x[0])).fetchone()
            self.db.push_undo(self.db.snapshot([i]), [] if known else [(i, x[0])])
            c.execute("UPDATE caras SET persona = NULL WHERE id = ?", (i,))
            if not known:
                c.execute("INSERT INTO noes VALUES (?, ?)", (i, x[0]))
            return f"No es {x[1]}: quedó sin nombre"
        if q == "quitar":  # sin nombre y fuera de su grupo
            ids = [int(x) for x in d.get("ids") or []]
            self.db.push_undo(self.db.snapshot(ids))
            for i in ids:
                c.execute("UPDATE caras SET persona = NULL WHERE id = ?", (i,))
                c.execute("DELETE FROM grupos WHERE cara = ?", (i,))
            return f"{len(ids)} caras sin nombre, fuera de su grupo"
        if q == "renombrar":  # si el nombre ya existe, las une
            if not name:
                raise ValueError("falta el nombre")
            ids = [x[0] for x in c.execute("SELECT id FROM caras WHERE persona = ?", (int(d["p"]),))]
            self.db.push_undo(self.db.snapshot(ids))
            c.execute("UPDATE caras SET persona = ? WHERE persona = ?", (self._pid(name), int(d["p"])))
            return f"Ahora es {_shown(name)}"
        if q == "retrato":  # la cara que muestra a esa persona
            p, i = int(d["p"]), int(d["cara"])
            if not c.execute("SELECT 1 FROM caras WHERE id = ? AND persona = ?", (i, p)).fetchone():
                raise ValueError("esa cara no es de esa persona")
            c.execute("INSERT OR REPLACE INTO retratos VALUES (?, ?)", (p, i))
            return "Listo: se muestra con esa cara"
        if q == "bien":  # un caso entero, o caras sueltas de un par
            keys = [f"c{int(i)}-{d['nombre']}" for i in d["ids"]] if d.get("ids") else [str(d["clave"])]
            c.executemany("INSERT OR IGNORE INTO revisados VALUES (?)", [(x,) for x in keys])
            return f"{len(keys)} marcadas como correctas"
        if q == "tanda":  # «Por persona»: las «si» se nombran y las «no» no se vuelven a proponer para esa persona
            p = int(d["p"])
            n = c.execute("SELECT nombre FROM personas WHERE id = ?", (p,)).fetchone()
            if not n:
                raise ValueError("esa persona ya no existe: recargá")

            def free(i: int) -> bool:
                return bool(c.execute("SELECT 1 FROM caras WHERE id = ? AND persona IS NULL", (i,)).fetchone())
            no = [i for i in map(int, d.get("no") or []) if free(i)]
            yes = [i for i in map(int, d.get("si") or []) if free(i) and i not in no]
            if not yes and not no:
                raise ValueError("no hay caras para confirmar")
            new = [(i, p) for i in no if not c.execute("SELECT 1 FROM noes WHERE cara = ? AND persona = ?",
                                                       (i, p)).fetchone()]
            self.db.push_undo(self.db.snapshot(yes), new)
            c.executemany("INSERT INTO noes VALUES (?, ?)", new)
            c.executemany("UPDATE caras SET persona = ? WHERE id = ?", [(p, i) for i in yes])
            return f"{len(yes)} → {n[0]}" + (f" · {len(no)} no son" if no else "")
        raise ValueError("acción desconocida")
