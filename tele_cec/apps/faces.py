"""Las caras de las fotos: quién está en cada una, para filtrar por personas y para ponerles nombre.

La base (caras.sqlite, en [apps.fotos] faces_dir: ~/.local/share/tele-cec/caras) la arma el indexador de caras
(YuNet para encontrarlas y SFace para reconocerlas, con OpenCV en su propio Python). Acá solo se lee y se le ponen
nombres: no hace falta OpenCV (numpy sí, para sugerir quién es).

Tablas:
  archivos(id, tipo, rel, tam, mtime, error): tipo «foto» o «video»; rel, relativa a [apps.fotos] faces_root
      (/mnt/fotosRemotas). En los videos rel es «<video>__N.jpg» (uno de sus cuadros): el video es lo de antes de «__».
  caras(id, archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona): la caja en píxeles de la foto ya girada
      (EXIF) y achicada a 1600 de lado; vector: 128 float32 normalizados; recorte: JPEG de 112×112.
  personas(id, nombre): «(ignorar)» es la de las caras que no son de nadie (desconocidos, errores).
  grupos(cara, grupo), noes(cara, persona), revisados(clave): los usa el etiquetado del celular.

Para buscar caras en las fotos nuevas (faceindex.py) hace falta, en esa carpeta:
  modelos/yunet.onnx y modelos/sface.onnx (OpenCV Zoo: face_detection_yunet y face_recognition_sface)
  venv/ con opencv-python-headless, numpy y Pillow:  python3 -m venv venv && venv/bin/pip install
      opencv-python-headless numpy pillow pillow-heif
Los nombres se respaldan una vez por día en respaldos/ (los últimos 14).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_DIR = "~/.local/share/tele-cec/caras"
DB_FILE = "caras.sqlite"
IGNORE = "(ignorar)"   # la persona de las caras que no son de nadie
TOP_K = 10             # el parecido con una persona: el promedio de sus caras más parecidas (estas)
MAX_PEOPLE = 10        # en un filtro, como mucho
UNDO_MAX = 200
BACKUPS_KEPT = 14      # respaldos diarios de los nombres que se guardan


def fold(text: str) -> str:
    """Para comparar nombres: sin mayúsculas ni tildes."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def people_text(names: list[str]) -> str:
    """«Persona A», «Persona A y Persona B», «Persona A, Persona B y Persona C»."""
    if len(names) <= 1:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + " y " + names[-1]


class FaceDB:
    """La base de caras, compartida por la TV y el celular (una conexión, con un candado: se usa desde hilos)."""

    def __init__(self, folder: str | Path | None = None, root: str = "/mnt/fotosRemotas"):
        self.dir = Path(os.path.expanduser(str(folder or DEFAULT_DIR)))
        self.root = str(root).rstrip("/") or "/"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._people: tuple | None = None      # (sello, lista) de people()
        self._named: tuple | None = None       # (sello, ids, archivos, personas, vectores, cortes) para suggest
        self._gen = 0                          # sube con cada cambio hecho desde acá
        # Deshacer (compartido por la TV y el celular): por acción, {"prev": [(cara, persona, grupo) de antes],
        # "noes": [(cara, persona) agregados]}
        self._undo: list[dict] = []
        self.touched = 0.0   # último uso del etiquetado del celular (time.time)

    # ------------------------------------------------------------ la base
    def path(self) -> Path:
        return self.dir / DB_FILE

    def available(self) -> bool:
        return self.path().is_file()

    def _c(self) -> sqlite3.Connection:
        if self._conn is None:
            c = sqlite3.connect(str(self.path()), timeout=30, check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("CREATE TABLE IF NOT EXISTS personas(id INTEGER PRIMARY KEY, nombre TEXT UNIQUE)")
            self._conn = c
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _stamp(self) -> tuple:
        """Cambia si alguien escribió en la base (desde acá o el indexador)."""
        out: list[Any] = [self._gen]
        for suffix in ("", "-wal"):
            try:
                st = os.stat(str(self.path()) + suffix)
                out += [st.st_mtime_ns, st.st_size]
            except OSError:
                out += [0, 0]
        return tuple(out)

    # ------------------------------------------------------------ rutas
    def real_path(self, tipo: str, rel: str) -> str:
        """La foto o el video de una fila de archivos (un cuadro de video: el video)."""
        if tipo == "video":
            rel = rel.rsplit("__", 1)[0]
        return self.root.rstrip("/") + "/" + rel

    def rel_of(self, path: str) -> str | None:
        prefix = self.root.rstrip("/") + "/"
        return path[len(prefix):] if path.startswith(prefix) else None

    # ------------------------------------------------------------ personas
    def people(self) -> list[dict[str, Any]]:
        """[{"id", "name", "files"}]: las personas con caras (sin «(ignorar)»), de la que está en más archivos a la
        que está en menos (los cuadros de un video cuentan como uno)."""
        if not self.available():
            return []
        with self._lock:
            st = self._stamp()
            if self._people is not None and self._people[0] == st:
                return self._people[1]
            rows = self._c().execute(
                "SELECT p.id, p.nombre, a.tipo, a.rel FROM caras c JOIN personas p ON p.id = c.persona "
                "JOIN archivos a ON a.id = c.archivo WHERE p.nombre != ?", (IGNORE,)).fetchall()
        per: dict[int, set[str]] = {}
        names: dict[int, str] = {}
        for pid, name, tipo, rel in rows:
            names[pid] = name
            per.setdefault(pid, set()).add(rel.rsplit("__", 1)[0] if tipo == "video" else rel)
        out = sorted(({"id": pid, "name": names[pid], "files": len(fs)} for pid, fs in per.items()),
                     key=lambda p: (-p["files"], fold(p["name"])))
        with self._lock:
            self._people = (st, out)
        return out

    def names_of(self, ids: list[int] | tuple[int, ...]) -> list[str]:
        """Los nombres de esas personas, en ese orden (las que ya no están, se saltean)."""
        if not self.available() or not ids:
            return []
        with self._lock:
            got = dict(self._c().execute(
                f"SELECT id, nombre FROM personas WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)).fetchall())
        return [got[i] for i in ids if i in got]

    def files_with(self, ids: list[int] | tuple[int, ...]) -> set[str]:
        """Las fotos y videos (rutas reales) donde están TODAS esas personas."""
        if not self.available() or not ids:
            return set()
        out: set[str] | None = None
        with self._lock:
            for pid in dict.fromkeys(ids):
                rows = self._c().execute(
                    "SELECT DISTINCT a.tipo, a.rel FROM caras c JOIN archivos a ON a.id = c.archivo "
                    "WHERE c.persona = ?", (int(pid),)).fetchall()
                got = {self.real_path(t, r) for t, r in rows}
                out = got if out is None else out & got
                if not out:
                    return set()
        return out or set()

    # ------------------------------------------------------------ las caras de un archivo
    def _file_rows(self, path: str) -> list[tuple[int, str, str]]:
        """[(id, tipo, rel)] de la foto, o de los cuadros del video, de esa ruta."""
        rel = self.rel_of(path)
        if rel is None:
            return []
        c = self._c()
        rows = c.execute("SELECT id, tipo, rel FROM archivos WHERE tipo = 'foto' AND rel = ?", (rel,)).fetchall()
        # los cuadros: «<video>__1.jpg», «__2.jpg»… (después de «__» van números: «:» viene después del 9)
        rows += c.execute("SELECT id, tipo, rel FROM archivos WHERE tipo = 'video' AND rel > ? AND rel < ? "
                          "ORDER BY rel", (rel + "__", rel + "__:")).fetchall()
        return rows

    def indexed(self, path: str) -> bool:
        """Si ya se buscaron caras en esa foto o video."""
        if not self.available():
            return False
        with self._lock:
            return bool(self._file_rows(path))

    def faces_of(self, path: str) -> list[dict[str, Any]]:
        """Las caras de esa foto (o de los cuadros de ese video), de izquierda a derecha: [{"id", "box": (x1, y1,
        x2, y2), "person", "name", "frame"}] (frame: «» en una foto; en un video, el cuadro). name «» sin nombre."""
        if not self.available():
            return []
        with self._lock:
            files = self._file_rows(path)
            if not files:
                return []
            ids = [f[0] for f in files]
            frames = {f[0]: (f[2] if f[1] == "video" else "") for f in files}
            rows = self._c().execute(
                "SELECT c.id, c.archivo, c.x1, c.y1, c.x2, c.y2, c.persona, p.nombre FROM caras c "
                f"LEFT JOIN personas p ON p.id = c.persona WHERE c.archivo IN ({','.join('?' * len(ids))})",
                ids).fetchall()
        out = [{"id": i, "box": (x1, y1, x2, y2), "person": pid, "name": name or "", "frame": frames[a]}
               for i, a, x1, y1, x2, y2, pid, name in rows]
        out.sort(key=lambda f: (f["frame"], f["box"][0]))
        return out

    def people_in(self, path: str) -> list[str]:
        """Los nombres de las personas de esa foto o video (sin repetir ni «(ignorar)»), de izquierda a derecha."""
        names = [f["name"] for f in self.faces_of(path) if f["name"] and f["name"] != IGNORE]
        return list(dict.fromkeys(names))

    def crop(self, face_id: int) -> bytes | None:
        """El recorte (JPEG de 112×112) de una cara."""
        if not self.available():
            return None
        with self._lock:
            row = self._c().execute("SELECT recorte FROM caras WHERE id = ?", (int(face_id),)).fetchone()
        return bytes(row[0]) if row and row[0] else None

    # ------------------------------------------------------------ quién es
    def _named_vectors(self):
        """(ids, archivos, personas, vectores, [(persona, desde, hasta)]) de las caras con nombre, ordenadas por
        persona (se vuelve a leer si la base cambió)."""
        import numpy as np  # noqa: PLC0415  (solo para sugerir: el resto anda sin numpy)
        st = self._stamp()
        if self._named is not None and self._named[0] == st:
            return self._named[1:]
        rows = self._c().execute(
            "SELECT c.id, c.archivo, c.persona, c.vector FROM caras c JOIN personas p ON p.id = c.persona "
            "WHERE p.nombre != ? ORDER BY c.persona", (IGNORE,)).fetchall()
        ids = np.array([r[0] for r in rows], np.int64)
        arch = np.array([r[1] for r in rows], np.int64)
        per = np.array([r[2] for r in rows], np.int64)
        vec = (np.frombuffer(b"".join(r[3] for r in rows), np.float32).reshape(len(rows), -1)
               if rows else np.zeros((0, 128), np.float32))
        cuts = []
        start = 0
        for i in range(1, len(rows) + 1):
            if i == len(rows) or per[i] != per[start]:
                cuts.append((int(per[start]), start, i))
                start = i
        self._named = (st, ids, arch, per, vec, cuts)
        return self._named[1:]

    def warm(self) -> None:
        """Lee de antemano las caras con nombre (la primera sugerencia tarda unos segundos en una Pi)."""
        if not self.available():
            return
        try:
            with self._lock:
                self._named_vectors()
        except Exception as exc:  # noqa: BLE001
            log.warning("Caras: no pude leer la base (%s)", exc)

    def suggest(self, face_id: int, n: int = 6) -> list[tuple[int, str, float]]:
        """[(persona, nombre, parecido)] de la más parecida a la menos: el promedio de las TOP_K caras más
        parecidas de cada persona, sin contar las del mismo archivo ni esa misma cara."""
        import numpy as np  # noqa: PLC0415
        if not self.available():
            return []
        with self._lock:
            row = self._c().execute("SELECT archivo, vector FROM caras WHERE id = ?", (int(face_id),)).fetchone()
            if not row:
                return []
            ids, arch, _per, vec, cuts = self._named_vectors()
            names = dict(self._c().execute("SELECT id, nombre FROM personas").fetchall())
        if not len(ids):
            return []
        v = np.frombuffer(row[1], np.float32)
        s = vec @ v
        s[(arch == row[0]) | (ids == int(face_id))] = -np.inf
        out = []
        for pid, a, b in cuts:
            part = s[a:b]
            part = part[np.isfinite(part)]
            if not len(part):
                continue
            k = min(TOP_K, len(part))
            out.append((pid, names.get(pid, "?"), float(np.partition(part, len(part) - k)[-k:].mean())))
        out.sort(key=lambda x: -x[2])
        return out[:n]

    # ------------------------------------------------------------ ponerles nombre
    def person_id(self, name: str, create: bool = True) -> int | None:
        """El id de esa persona (sin importar mayúsculas ni tildes); si no existe, se crea (con create)."""
        name = " ".join(name.split())[:80]
        if not name:
            return None
        c = self._c()
        for pid, other in c.execute("SELECT id, nombre FROM personas").fetchall():
            if fold(other) == fold(name):
                return pid
        if not create:
            return None
        return c.execute("INSERT INTO personas(nombre) VALUES(?)", (name,)).lastrowid

    def _has_table(self, name: str) -> bool:
        return bool(self._c().execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                                      (name,)).fetchone())

    def snapshot(self, face_ids: list[int]) -> list[tuple[int, int | None, int | None]]:
        """[(cara, persona, grupo)] como están ahora (para deshacer)."""
        c = self._c()
        ids = [int(i) for i in face_ids]
        out = []
        groups = self._has_table("grupos")
        for a in range(0, len(ids), 500):
            part = ids[a:a + 500]
            q = ("SELECT c.id, c.persona, g.grupo FROM caras c LEFT JOIN grupos g ON g.cara = c.id" if groups else
                 "SELECT c.id, c.persona, NULL FROM caras c")
            out += c.execute(f"{q} WHERE c.id IN ({','.join('?' * len(part))})", part).fetchall()
        return out

    def push_undo(self, prev: list, noes: list | None = None) -> None:
        self._undo.append({"prev": list(prev), "noes": list(noes or [])})
        del self._undo[:-UNDO_MAX]

    def changed(self) -> None:
        """Avisar que la base cambió (para volver a leer las caras con nombre)."""
        self._gen += 1

    def _set(self, face_ids: list[int], person: int | None) -> int:
        c = self._c()
        before = self.snapshot(face_ids)
        if not before:
            return 0
        c.executemany("UPDATE caras SET persona = ? WHERE id = ?", [(person, i) for i, _p, _g in before])
        c.commit()
        self.push_undo(before)
        self.changed()
        return len(before)

    def name(self, face_ids: list[int], name: str) -> int:
        """Les pone ese nombre a esas caras (la persona se crea si es nueva): cuántas cambiaron."""
        with self._lock:
            pid = self.person_id(name)
            return self._set(face_ids, pid) if pid is not None and face_ids else 0

    def name_id(self, face_ids: list[int], person: int) -> int:
        with self._lock:
            return self._set(face_ids, int(person)) if face_ids else 0

    def ignore(self, face_ids: list[int]) -> int:
        """No son de nadie (desconocidos, errores del detector)."""
        return self.name(face_ids, IGNORE)

    def unname(self, face_ids: list[int]) -> int:
        with self._lock:
            return self._set(face_ids, None) if face_ids else 0

    def undo(self) -> int:
        """Deshace la última acción (de la TV o del celular): cuántas caras volvieron a como estaban."""
        with self._lock:
            if not self._undo:
                return 0
            last = self._undo.pop()
            c = self._c()
            try:
                if last["noes"]:
                    c.executemany("DELETE FROM noes WHERE cara = ? AND persona = ?", last["noes"])
                groups = self._has_table("grupos")
                for i, p, g in last["prev"]:
                    c.execute("UPDATE caras SET persona = ? WHERE id = ?", (p, i))
                    if groups:
                        c.execute("DELETE FROM grupos WHERE cara = ?", (i,))
                        if g is not None:
                            c.execute("INSERT INTO grupos VALUES (?, ?)", (i, g))
                c.commit()
            except sqlite3.Error:
                c.rollback()
                raise
            self.changed()
            return len(last["prev"]) or len(last["noes"])

    def can_undo(self) -> bool:
        return bool(self._undo)

    # ------------------------------------------------------------ respaldo
    def backup(self, keep: int = BACKUPS_KEPT) -> Path | None:
        """Copia liviana de los nombres en respaldos/nombres-AAAAMMDD-HHMM.json.gz (como respaldar.py, formato 2:
        {"formato": 2, "nombres": [[tipo, archivo, x1, y1, x2, y2, persona]…], "noes": [...], "revisados": [...]}),
        verificada; quedan las últimas `keep`. None si no se pudo."""
        import gzip  # noqa: PLC0415
        import json  # noqa: PLC0415
        if not self.available():
            return None
        face = ("a.tipo, a.rel, round(c.x1), round(c.y1), round(c.x2), round(c.y2), p.nombre FROM caras c "
                "JOIN archivos a ON a.id = c.archivo")
        with self._lock:
            c = self._c()
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            data = {"formato": 2,
                    "nombres": [list(r) for r in c.execute(f"SELECT {face} JOIN personas p ON p.id = c.persona")],
                    "noes": [list(r) for r in c.execute(
                        f"SELECT {face} JOIN noes n ON n.cara = c.id JOIN personas p ON p.id = n.persona")]
                    if "noes" in tables else [],
                    "revisados": [r[0] for r in c.execute("SELECT clave FROM revisados")] if "revisados" in tables else []}
        out_dir = self.dir / "respaldos"
        try:
            out_dir.mkdir(mode=0o700, exist_ok=True)
            out = out_dir / time.strftime("nombres-%Y%m%d-%H%M.json.gz")
            tmp = out.with_name(out.name + ".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False))
            with gzip.open(tmp, "rt", encoding="utf-8") as fh:
                if json.load(fh) != data:
                    raise OSError("la copia no coincide")
            os.chmod(tmp, 0o600)
            tmp.replace(out)
            for old in sorted(out_dir.glob("nombres-*.json.gz"))[:-keep]:
                old.unlink()
        except (OSError, ValueError) as exc:
            log.warning("Caras: no pude respaldar los nombres (%s)", exc)
            return None
        log.info("Caras: nombres respaldados en %s (%d caras con nombre)", out.name, len(data["nombres"]))
        return out

    def last_backup(self) -> float:
        """Cuándo fue el último respaldo (time.time; 0 si nunca)."""
        found = sorted((self.dir / "respaldos").glob("nombres-*.json.gz"))
        try:
            return found[-1].stat().st_mtime if found else 0.0
        except OSError:
            return 0.0
