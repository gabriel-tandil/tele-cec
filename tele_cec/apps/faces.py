"""Las caras de las fotos: quién está en cada una, para filtrar por personas y para ponerles nombre.

La base (caras.sqlite, en [apps.fotos] faces_dir: ~/.local/share/tele-cec/caras) la arma el indexador de caras
(YuNet para encontrarlas y SFace para reconocerlas, con OpenCV en su propio Python). Acá solo se lee y se le ponen
nombres: no hace falta OpenCV (numpy sí, para sugerir quién es).

Tablas:
  archivos(id, tipo, rel, tam, mtime, error): tipo «foto» o «video»; rel, relativa a [apps.fotos] faces_root
      (/mnt/fotosRemotas). En los videos rel es «<video>__N.jpg» (uno de sus cuadros): el video es lo de antes de «__».
  caras(id, archivo, x1, y1, x2, y2, puntaje, vector, recorte, persona): la caja en píxeles de la foto ya girada
      (EXIF) y achicada a 1600 de lado; vector: 128 float32 normalizados; recorte: JPEG de 112×112.
  personas(id, nombre): «(ignorar)» es la de las caras que no son de nadie (desconocidos) y «(no es una cara)» la
  de los errores del detector (ver SPECIAL).
  grupos(cara, grupo), noes(cara, persona), revisados(clave): los usa el etiquetado del celular.
  retratos(persona, cara): la cara elegida para mostrar a esa persona (si no hay, se elige sola una que se vea bien).

Para buscar caras en las fotos nuevas (faceindex.py) hace falta, en esa carpeta (lo arma ./install.sh):
  modelos/yunet.onnx y modelos/sface.onnx (OpenCV Zoo: face_detection_yunet_2023mar y face_recognition_sface_2021dec)
  venv/ con opencv-python-headless, numpy y Pillow:  python3 -m venv venv && venv/bin/pip install
      opencv-python-headless numpy pillow pillow-heif
Si están el venv y los modelos pero no la base, se crea vacía (create) y el indexador la va llenando.
Los nombres se respaldan una vez por día en respaldos/ (los últimos 14).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_DIR = "~/.local/share/tele-cec/caras"
DB_FILE = "caras.sqlite"
CARRY_MIN_SIM = 0.85   # para pasar el nombre de una cara a la del mismo contenido en otro archivo (ver carry_names)
PEOPLE_CACHE_FILE = "personas-guardadas.json"   # people() y portraits() de la última vez (ver FaceDB._disk_load)
IGNORE = "(ignorar)"   # la persona de las caras que no son de nadie («Desconocido»)
NOT_FACE = "(no es una cara)"   # la de los errores del detector («No es una cara»: una mancha, un cuadro…)
SPECIAL = (IGNORE, NOT_FACE)    # las dos: no son personas (no se listan, no se sugieren ni enseñan a reconocer)
TOP_K = 10             # el parecido con una persona: el promedio de sus caras más parecidas (estas)
MAX_PEOPLE = 10        # en un filtro, como mucho
UNDO_MAX = 200
BACKUPS_KEPT = 14      # respaldos diarios de los nombres que se guardan
# Quién parece ser una cara sin nombre, según el parecido con la persona más parecida (medido con las caras ya
# nombradas: 9 de cada 10 dan 0,62 o más; de las marcadas «desconocido», solo 1 de cada 7):
SURE = 0.62            # desde acá: solo el nombre
MAYBE = 0.52           # desde acá: «Fulano ?»
FLOOR = 0.42           # desde acá: «Fulano ??»; menos, no se dice
# Filtrar por personas: qué caras cuentan. 0 = solo las confirmadas (✓); 1 = también las sin nombre que se le parecen
# mucho (las que dicen solo «Fulano», SURE); 2 = también «Fulano ?» (MAYBE); 3 = también «Fulano ??» (FLOOR).
# Sin nombre cuenta solo la persona más parecida (sin las de «no es»), de por_persona.npz (ver facegroups.py).
MATCH_DEFAULT = 1
MATCH_CUTS = (None, SURE, MAYBE, FLOOR)
MATCH_NAMES = ("Solo las confirmadas (✓)", "Las confirmadas y las muy parecidas", "También las de «?»",
               "También las de «?» y «??»")
MATCH_SHORT = ("solo ✓", "", "también «?»", "también «?» y «??»")   # al lado de los nombres, en el filtro
ALONE_SHORT = "sin nadie más"   # filtrar por personas, sin ninguna otra cara (Filter.alone), al lado de los nombres
PER_PERSON_FILE = "por_persona.npz"
# Todas las tablas (las mismas que crea faceindex_worker.py, que no importa tele_cec): para una base nueva o vieja.
SCHEMA = """
CREATE TABLE IF NOT EXISTS archivos(id INTEGER PRIMARY KEY, tipo TEXT, rel TEXT, tam INT, mtime INT, error TEXT,
    UNIQUE(tipo, rel));
CREATE TABLE IF NOT EXISTS personas(id INTEGER PRIMARY KEY, nombre TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS caras(id INTEGER PRIMARY KEY, archivo INT REFERENCES archivos(id) ON DELETE CASCADE,
    x1 REAL, y1 REAL, x2 REAL, y2 REAL, puntaje REAL, vector BLOB, recorte BLOB, persona INT REFERENCES personas(id));
CREATE INDEX IF NOT EXISTS caras_archivo ON caras(archivo);
CREATE INDEX IF NOT EXISTS caras_persona ON caras(persona);
-- De quién es cada cara y en qué archivo, sin leer la fila entera: cada una lleva el recorte y el vector (cientos de
-- MB en total) y, si no están en la caché, leerlas de la tarjeta para filtrar por personas tardaba varios segundos.
CREATE INDEX IF NOT EXISTS caras_persona_archivo ON caras(persona, archivo);
CREATE INDEX IF NOT EXISTS caras_archivo_persona ON caras(archivo, persona);
CREATE TABLE IF NOT EXISTS grupos(cara INTEGER PRIMARY KEY REFERENCES caras(id) ON DELETE CASCADE, grupo INT);
CREATE INDEX IF NOT EXISTS grupos_grupo ON grupos(grupo);
CREATE TABLE IF NOT EXISTS revisados(clave TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS noes(cara INTEGER REFERENCES caras(id) ON DELETE CASCADE, persona INTEGER,
    PRIMARY KEY(cara, persona));
CREATE TABLE IF NOT EXISTS retratos(persona INTEGER PRIMARY KEY, cara INTEGER);
"""


def fold(text: str) -> str:
    """Para comparar nombres: sin mayúsculas ni tildes."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def people_text(names: list[str]) -> str:
    """«Persona A», «Persona A y Persona B», «Persona A, Persona B y Persona C»."""
    if len(names) <= 1:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + " y " + names[-1]


def guess_text(name: str, score: float) -> str:
    """«Fulano», «Fulano ?» o «Fulano ??» según cuánto se parece; «» si se parece poco."""
    if score >= SURE:
        return name
    if score >= MAYBE:
        return f"{name} ?"
    return f"{name} ??" if score >= FLOOR else ""


def face_text(name: str, sug: tuple | None = None) -> str:
    """Quién es una cara: «Fulano ✓» si tiene ese nombre puesto; si no, a quién se parece (guess_text); «» si nada.
    sug: (persona, nombre, parecido) de suggest()."""
    if name in SPECIAL:
        return ""
    if name:
        return f"{name} ✓"
    return guess_text(sug[1], sug[2]) if sug else ""


def names_lines(names: list[str], width: int = 56, max_lines: int = 3) -> list[str]:
    """Los nombres para la esquina de la presentación, en renglones de hasta width letras («Persona A · Persona B»),
    a lo sumo max_lines; si no entran todos, el último termina en «y N más»."""
    lines: list[str] = []
    cur = ""
    for k, name in enumerate(names):
        add = f"{cur} · {name}" if cur else name
        if len(add) <= width or not cur:
            cur = add
            continue
        if len(lines) + 1 == max_lines:   # el último renglón: lo que falta, contado
            rest = len(names) - k
            more = f" y {rest} más"
            while " · " in cur and len(cur) + len(more) > width:
                cur, rest = cur.rsplit(" · ", 1)[0], rest + 1
                more = f" y {rest} más"
            lines.append(cur + more)
            return lines
        lines.append(cur)
        cur = name
    if cur:
        lines.append(cur)
    return lines


class FaceDB:
    """La base de caras, compartida por la TV y el celular (una conexión, con un candado: se usa desde hilos)."""

    def __init__(self, folder: str | Path | None = None, root: str = "/mnt/fotosRemotas"):
        self.dir = Path(os.path.expanduser(str(folder or DEFAULT_DIR)))
        self.root = str(root).rstrip("/") or "/"
        self._lock = threading.RLock()
        self.alone_s: float | None = None   # cuánto tardó lo de «sin nadie más» la última vez (para el registro)
        self._conn: sqlite3.Connection | None = None
        self._people: tuple | None = None      # (sello, lista) de people()
        self._named: tuple | None = None       # (sello, ids, archivos, personas, vectores, cortes) para suggest
        self._portraits: tuple | None = None   # (sello, {persona: cara}) de portraits()
        self._guess: tuple | None = None       # (sello, [(cara, archivo, persona, parecido)]) de guesses()
        self._portrait_keys: dict[int, tuple] = {}   # {persona: ((cuántas, suma de ids, primera), cara)}: sin cambios
        self._gen = 0                          # sube con cada cambio hecho desde acá
        self._disk_read = False                # si ya se leyó lo guardado de people() (ver _disk_load)
        # Deshacer (compartido por la TV y el celular): por acción, {"prev": [(cara, persona, grupo) de antes],
        # "noes": [(cara, persona) agregados]}
        self._undo: list[dict] = []
        self.touched = 0.0   # último uso del etiquetado del celular (time.time)

    # ------------------------------------------------------------ la base
    def path(self) -> Path:
        return self.dir / DB_FILE

    def available(self) -> bool:
        return self.path().is_file()

    def create(self) -> None:
        """Una base nueva y vacía (instalación de cero: el indexador de caras la va llenando)."""
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._c()

    def _c(self) -> sqlite3.Connection:
        if self._conn is None:
            c = sqlite3.connect(str(self.path()), timeout=30, check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.executescript(SCHEMA)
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
    # ------------------------------------------------------------ la lista de personas, guardada en disco
    def _disk_file(self) -> Path:
        return self.dir / PEOPLE_CACHE_FILE

    def _content_stamp(self) -> list:
        """Cambia si cambió algo de lo que usan people() y portraits() (las caras y de quién son, los nombres, los
        archivos, las caras elegidas). No sirven las fechas de los archivos de la base: con solo abrirla, SQLite toca
        el «-wal». Tarda ~0,3 s en la Pi (contra ~4 s de armar la lista)."""
        with self._lock:
            c = self._c()
            out = list(c.execute("SELECT count(*), coalesce(max(id), 0), total(coalesce(persona, 0) * id) FROM caras").fetchone())
            out += list(c.execute("SELECT count(*), coalesce(max(id), 0) FROM archivos").fetchone())
            out += list(c.execute("SELECT count(*), total(persona * cara) FROM retratos").fetchone())
            out.append(zlib.crc32("|".join(f"{i}:{n}" for i, n in c.execute(
                "SELECT id, nombre FROM personas ORDER BY id")).encode()))
        return out

    def _disk_load(self) -> None:
        """Una vez: lo de people() y portraits() que quedó guardado, si la base no cambió desde entonces (así,
        después de reiniciar el servicio, «Personas» no tarda los segundos de elegir la cara de cada una). Las caras
        elegidas por persona sirven aunque haya cambiado: se rehacen solo las de las personas con caras distintas."""
        self._disk_read = True
        try:
            data = json.loads(self._disk_file().read_text(encoding="utf-8"))
            keys = {int(pid): (tuple(k), int(face)) for pid, k, face in data.get("keys", [])}
            people = list(data["people"])
            portraits = {int(k): int(v) for k, v in data["portraits"].items()}
            stamp = list(data["stamp"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        self._portrait_keys.update(keys)
        try:
            same = stamp == self._content_stamp()
        except sqlite3.Error:
            return
        if same:
            st = self._stamp()
            self._people, self._portraits = (st, people), (st, portraits)

    def _disk_save(self, st: tuple, people: list[dict[str, Any]], portraits: dict[int, int]) -> None:
        try:
            stamp = self._content_stamp()
        except sqlite3.Error:
            return
        data = {"stamp": stamp, "people": people, "portraits": {str(k): v for k, v in portraits.items()},
                "keys": [[pid, list(k), face] for pid, (k, face) in self._portrait_keys.items()]}
        try:
            tmp = self._disk_file().with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._disk_file())
        except OSError as exc:
            log.debug("Caras: no pude guardar la lista de personas (%s)", exc)

    def people(self) -> list[dict[str, Any]]:
        """[{"id", "name", "files"}]: las personas con caras (sin «(ignorar)»), de la que está en más archivos a la
        que está en menos (los cuadros de un video cuentan como uno). Queda guardada en disco hasta que cambie la
        base (ver _disk_load)."""
        if not self.available():
            return []
        with self._lock:
            if not self._disk_read:
                self._disk_load()
            self._c()   # (abrirla crea el «-wal»: el sello, después)
            st = self._stamp()
            if self._people is not None and self._people[0] == st:
                return self._people[1]
            rows = self._c().execute(
                "SELECT p.id, p.nombre, a.tipo, a.rel FROM caras c JOIN personas p ON p.id = c.persona "
                "JOIN archivos a ON a.id = c.archivo WHERE p.nombre NOT IN (?, ?)", SPECIAL).fetchall()
        per: dict[int, set[str]] = {}
        names: dict[int, str] = {}
        for pid, name, tipo, rel in rows:
            names[pid] = name
            per.setdefault(pid, set()).add(rel.rsplit("__", 1)[0] if tipo == "video" else rel)
        out = sorted(({"id": pid, "name": names[pid], "files": len(fs)} for pid, fs in per.items()),
                     key=lambda p: (-p["files"], fold(p["name"])))
        faces = self.portraits()
        for p in out:
            p["face"] = faces.get(p["id"])
        with self._lock:
            self._people = (st, out)
            if st == self._stamp():   # (si cambió mientras tanto, no: quedaría guardada con el sello nuevo)
                self._disk_save(st, out, faces)
        return out

    # ------------------------------------------------------------ la cara de cada persona
    def portraits(self) -> dict[int, int]:
        """{persona: cara}: la que la muestra. La elegida (set_portrait) o, si no, una que se vea bien: de las más
        grandes y de foto (no de video), la más parecida al promedio de sus caras (de frente, nítida, típica)."""
        if not self.available():
            return {}
        try:
            import numpy as np  # noqa: PLC0415
        except ImportError:
            return {}
        with self._lock:
            if not self._disk_read:
                self._disk_load()
            self._c()   # (abrirla crea el «-wal»: el sello, después)
            st = self._stamp()
            if self._portraits is not None and self._portraits[0] == st:
                return self._portraits[1]
            c = self._c()
            chosen = dict(c.execute("SELECT r.persona, r.cara FROM retratos r JOIN caras c ON c.id = r.cara "
                                    "AND c.persona = r.persona").fetchall())
            ids, _arch, _per, vec, cuts = self._named_vectors()
            # Solo se recalculan las personas cuyas caras cambiaron (al poner un nombre cambia una o dos).
            keys = {pid: (b - a, int(ids[a:b].sum()), int(ids[a]) if b > a else 0) for pid, a, b in cuts}
            todo = [pid for pid, a, b in cuts if pid not in chosen and self._portrait_keys.get(pid, (None,))[0] != keys[pid]]
            info: dict[int, tuple[int, bool]] = {}
            for k in range(0, len(todo), 900):
                part = todo[k:k + 900]
                info.update({i: (side if crop else -1, tipo == "foto") for i, side, tipo, crop in c.execute(
                    "SELECT c.id, min(c.x2 - c.x1, c.y2 - c.y1), a.tipo, c.recorte IS NOT NULL FROM caras c "
                    f"JOIN archivos a ON a.id = c.archivo WHERE c.persona IN ({','.join('?' * len(part))})", part)})
        out: dict[int, int] = {}
        for pid, a, b in cuts:
            if pid in chosen:
                out[pid] = chosen[pid]
                continue
            if pid not in todo:
                out[pid] = self._portrait_keys[pid][1]
                continue
            v = vec[a:b]
            m = v.mean(0)
            m /= np.linalg.norm(m) or 1.0
            sim = v @ m
            side = np.array([info.get(int(i), (-1, False))[0] for i in ids[a:b]], np.float32)  # -1: sin recorte
            photo = np.array([info.get(int(i), (-1, False))[1] for i in ids[a:b]], bool) & (side >= 0)
            ok = photo if photo.any() else side >= 0
            if ok.any():
                ok &= side >= np.median(side[ok])   # de las más grandes (la mitad)
            else:
                ok = np.ones(len(v), bool)
            out[pid] = int(ids[a + int(np.argmax(np.where(ok, sim, -np.inf)))])
            self._portrait_keys[pid] = (keys[pid], out[pid])
        with self._lock:
            self._portraits = (st, out)
        return out

    def set_portrait(self, person: int, face: int) -> bool:
        """Esa cara (que tiene que ser de esa persona) pasa a mostrarla."""
        with self._lock:
            c = self._c()
            if not c.execute("SELECT 1 FROM caras WHERE id = ? AND persona = ?", (int(face), int(person))).fetchone():
                return False
            c.execute("INSERT OR REPLACE INTO retratos VALUES (?, ?)", (int(person), int(face)))
            c.commit()
            self.changed()
            return True

    def portrait_file(self, face: int | None) -> str:
        """El recorte de esa cara en un archivo (para el panel de la TV); «» si no hay."""
        if not face:
            return ""
        out = self.dir / "retratos" / f"{int(face)}.jpg"
        if not out.is_file():
            data = self.crop(int(face))
            if not data:
                return ""
            try:
                out.parent.mkdir(exist_ok=True)
                tmp = out.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(out)
            except OSError as exc:
                log.warning("Caras: no pude guardar el recorte %s (%s)", face, exc)
                return ""
        return str(out)

    def names_of(self, ids: list[int] | tuple[int, ...]) -> list[str]:
        """Los nombres de esas personas, en ese orden (las que ya no están, se saltean)."""
        if not self.available() or not ids:
            return []
        with self._lock:
            got = dict(self._c().execute(
                f"SELECT id, nombre FROM personas WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)).fetchall())
        return [got[i] for i in ids if i in got]

    def guesses(self) -> list[tuple[int, int, int, float]]:
        """[(cara, archivo, persona, parecido)]: las caras sin nombre con su persona más parecida (sin las de «no es»
        ni «(ignorar)»), si se parece al menos FLOOR. De por_persona.npz (lo recalcula facegroups.py de fondo): las
        caras nuevas cuentan desde que se recalcula. [] si todavía no se calculó."""
        import numpy as np  # noqa: PLC0415
        f = self.dir / PER_PERSON_FILE
        try:
            fs = f.stat()
        except OSError:
            return []
        with self._lock:
            stamp = (fs.st_mtime_ns, fs.st_size, fs.st_ino, self._stamp())   # (facegroups lo reemplaza entero)
            if self._guess is not None and self._guess[0] == stamp:
                return self._guess[1]
            try:
                with np.load(f) as z:
                    ids, arch, per, sim = (z[k].tolist() for k in ("ids", "arch", "per", "sim"))
            except (OSError, ValueError, KeyError) as exc:
                log.warning("Caras: no pude leer %s (%s)", f, exc)
                return []
            c = self._c()
            unnamed = {i for (i,) in c.execute("SELECT id FROM caras WHERE persona IS NULL")}
            alive = {i for (i,) in c.execute("SELECT id FROM personas WHERE nombre NOT IN (?, ?)", SPECIAL)}
            noes = set(c.execute("SELECT cara, persona FROM noes")) if self._has_table("noes") else set()
            out = []
            for i, a, ps, ss in zip(ids, arch, per, sim):
                if i not in unnamed:
                    continue
                for pid, sc in zip(ps, ss):
                    if pid in alive and (i, pid) not in noes and sc > -1:
                        if sc >= FLOOR:
                            out.append((i, a, pid, float(sc)))
                        break
            self._guess = (stamp, out)
            return out

    def files_with(self, ids: list[int] | tuple[int, ...], match: int | list[int] | tuple[int, ...] = MATCH_DEFAULT,
                   alone: bool = False) -> set[str]:
        """Las fotos y videos (rutas reales) donde están TODAS esas personas: con el nombre puesto y, según match
        (ver MATCH_CUTS; uno para todas o uno por persona, en el orden de ids), también las caras sin nombre que se
        les parecen. alone: y nadie más, ni siquiera una cara desconocida o «desconocido» (las «no es una cara» no
        cuentan): cada cara (de todos los cuadros, en un video) tiene que ser de una de ellas (con el nombre puesto
        o, según su match, sin nombre y parecida)."""
        if not self.available() or not ids:
            return set()
        ids = [int(p) for p in ids]
        levels = list(match) if isinstance(match, (list, tuple)) else [match] * len(ids)
        if len(levels) != len(ids):
            levels = [MATCH_DEFAULT] * len(ids)
        cuts: dict[int, float | None] = {}
        for pid, m in zip(ids, levels):
            cuts.setdefault(pid, MATCH_CUTS[m] if 0 <= m < len(MATCH_CUTS) else MATCH_CUTS[MATCH_DEFAULT])
        guessed: dict[int, set[int]] = {}
        ok_faces: set[int] = set()   # (alone) las caras sin nombre que cuentan como una de ellas
        if any(cut is not None for cut in cuts.values()):
            for i, a, pid, sc in self.guesses():
                cut = cuts.get(pid)
                if cut is not None and sc >= cut:
                    guessed.setdefault(pid, set()).add(a)
                    ok_faces.add(i)
        out: set[str] | None = None
        with self._lock:
            c = self._c()
            for pid in cuts:
                rows = c.execute(
                    "SELECT DISTINCT a.tipo, a.rel FROM caras c JOIN archivos a ON a.id = c.archivo "
                    "WHERE c.persona = ?", (pid,)).fetchall()
                extra = list(guessed.get(pid, ()))
                for k in range(0, len(extra), 500):
                    part = extra[k:k + 500]
                    rows += c.execute(f"SELECT tipo, rel FROM archivos WHERE id IN ({','.join('?' * len(part))})",
                                      part).fetchall()
                got = {self.real_path(t, r) for t, r in rows}
                out = got if out is None else out & got
                if not out:
                    return set()
            if alone and out:
                t0 = time.monotonic()
                out -= self._files_with_others(c, cuts, ok_faces, out)
                self.alone_s = time.monotonic() - t0  # (para el registro de los filtros, ver photos.filter_files)
        return out or set()

    def _files_with_others(self, c: sqlite3.Connection, ids: Any, ok_faces: set[int], among: set[str]) -> set[str]:
        """(files_with, con alone) De `among` (donde ya están todas), las que tienen alguna cara que no es de esas
        personas: con otro nombre (o «desconocido»), o sin nombre y que no está en ok_faces. Las «no es una cara»
        no cuentan. Se miran solo las caras de esas fotos (y de todos los cuadros de esos videos), no toda la base."""
        want = {int(p) for p in ids}
        want |= {p for (p,) in c.execute("SELECT id FROM personas WHERE nombre = ?", (NOT_FACE,))}
        path_of: dict[int, str] = {}   # archivo → la foto o el video
        for path in among:
            rel = self.rel_of(path)
            if rel is None:
                continue
            for (a,) in c.execute("SELECT id FROM archivos WHERE tipo = 'foto' AND rel = ?", (rel,)):
                path_of[a] = path
            for (a,) in c.execute("SELECT id FROM archivos WHERE tipo = 'video' AND rel > ? AND rel < ?",
                                  (rel + "__", rel + "__:")):   # sus cuadros (ver _file_rows)
                path_of[a] = path
        bad: set[str] = set()
        arch = list(path_of)
        for k in range(0, len(arch), 500):
            part = arch[k:k + 500]
            for i, a, pid in c.execute(f"SELECT id, archivo, persona FROM caras WHERE archivo IN "
                                       f"({','.join('?' * len(part))})", part):
                if (pid not in want) if pid is not None else (i not in ok_faces):
                    bad.add(path_of[a])
        return bad

    # ------------------------------------------------------------ fotos y videos movidos o convertidos (ver photomoves)
    def known_files(self) -> dict[str, tuple[int, int]]:
        """{ruta real: (tamaño, fecha de modificación)} de todo lo que está en la base (un video, una vez)."""
        if not self.available():
            return {}
        with self._lock:
            rows = self._c().execute("SELECT tipo, rel, tam, mtime FROM archivos").fetchall()
        return {self.real_path(t, r): (int(tam or 0), int(mt or 0)) for t, r, tam, mt in rows}

    def _rows_of(self, path: str) -> list[int]:
        return [i for i, _t, _r in self._file_rows(path)]

    def move_file(self, old: str, new: str) -> bool:
        """El mismo archivo, en otro lugar o con otro nombre: sus filas pasan a la ruta nueva tal cual (caras,
        nombres, grupos), sin volver a buscarlas. No hace nada si la nueva ya está en la base."""
        o, n = self.rel_of(old), self.rel_of(new)
        if o is None or n is None:
            return False
        with self._lock:
            c = self._c()
            if not self._rows_of(old) or self._rows_of(new):
                return False
            c.execute("UPDATE archivos SET rel = ? WHERE tipo = 'foto' AND rel = ?", (n, o))
            c.execute("UPDATE archivos SET rel = ? || substr(rel, ?) WHERE tipo = 'video' AND rel > ? AND rel < ?",
                      (n, len(o) + 1, o + "__", o + "__:"))   # los cuadros: «<video>__1.jpg»…
            c.commit()
            self.changed()
        return True

    def named_in(self, path: str) -> int:
        """Cuántas caras de ese archivo tienen nombre (o son «desconocido» / «no es una cara»)."""
        with self._lock:
            ids = self._rows_of(path)
            if not ids:
                return 0
            return int(self._c().execute(f"SELECT count(*) FROM caras WHERE persona IS NOT NULL AND archivo IN "
                                         f"({','.join('?' * len(ids))})", ids).fetchone()[0])

    def carry_names(self, old: str, new: str, min_sim: float = CARRY_MIN_SIM) -> tuple[int, int, bool]:
        """El mismo contenido en otro archivo (convertido, achicado…), ya revisado: que el nuevo tenga a las mismas
        personas que el viejo. Primero, cara por cara: la del nuevo casi idéntica (≥ min_sim, de a una) recibe el
        nombre (y los «no es», y si era la que mostraba a la persona). Después, por persona: a la que todavía no está
        en el nuevo, la cara sin nombre del nuevo que más se le parezca a sus caras del viejo, si se le parece mucho
        (SURE) y no se parece más a otra de las del viejo (en un video convertido los cuadros no caen en el mismo
        momento: no hay caras idénticas). Si el nuevo ya tiene a todas, el viejo se borra de la base; si no, queda
        (como hasta ahora con los que ya no están). (personas que faltaban y se pasaron, cuántas faltaban, si se borró
        el viejo)."""
        import numpy as np  # noqa: PLC0415
        with self._lock:
            c = self._c()
            old_ids, new_ids = self._rows_of(old), self._rows_of(new)
            if not old_ids or not new_ids:
                return 0, 0, False
            special = {p for (p,) in c.execute("SELECT id FROM personas WHERE nombre IN (?, ?)", SPECIAL)}

            def faces_of(ids: list[int]) -> list[tuple[int, int | None, Any]]:
                return [(i, p, np.frombuffer(v, np.float32)) for i, p, v in c.execute(
                    f"SELECT id, persona, vector FROM caras WHERE vector IS NOT NULL AND archivo IN "
                    f"({','.join('?' * len(ids))})", ids)]
            olds = [f for f in faces_of(old_ids) if f[1] is not None]
            news = faces_of(new_ids)
            want = {p for _i, p, _v in olds if p not in special}   # las personas del viejo
            missing = want - {p for _i, p, _v in news if p is not None}
            if not olds:
                return 0, 0, False

            def sim(a: Any, b: Any) -> float:
                return float(a @ b / ((np.linalg.norm(a) * np.linalg.norm(b)) or 1.0)) if a.shape == b.shape else -1.0
            free = {j: v for j, p, v in news if p is None}
            moved: list[tuple[int | None, int, int]] = []   # (cara vieja o None, cara nueva, persona)
            # 1) cara por cara (la misma foto: movida y ya revisada, achicada…)
            pairs = sorted(((sim(v, free[j]), k, j) for k, (_i, _p, v) in enumerate(olds) for j in free), reverse=True)
            used: set[int] = set()
            for sc, k, j in pairs:
                if sc < min_sim or k in used or j not in free:
                    continue
                used.add(k)
                del free[j]
                moved.append((olds[k][0], j, int(olds[k][1])))
            # 2) por persona: la que falta, en la cara sin nombre que más se le parece (y a nadie más del viejo)
            missing -= {p for _fo, _fn, p in moved}
            by_person: dict[int, list[Any]] = {}
            for _i, p, v in olds:
                if p not in special:
                    by_person.setdefault(int(p), []).append(v)
            best: list[tuple[float, int, int]] = []
            for j, v in free.items():
                scores = {p: max(sim(v, w) for w in vs) for p, vs in by_person.items()}
                if not scores:
                    break
                top = max(scores, key=scores.get)
                if top in missing and scores[top] >= SURE:
                    best.append((scores[top], j, top))
            for _sc, j, p in sorted(best, reverse=True):
                if p in missing:
                    missing.discard(p)
                    moved.append((None, j, p))
            for fo, fn, pid in moved:
                c.execute("UPDATE caras SET persona = ? WHERE id = ?", (pid, fn))
                if fo is not None:
                    if self._has_table("noes"):
                        c.execute("INSERT OR IGNORE INTO noes(cara, persona) SELECT ?, persona FROM noes WHERE cara = ?",
                                  (fn, fo))
                    c.execute("UPDATE retratos SET cara = ? WHERE cara = ?", (fn, fo))
            gone_people = want - {p for _i, p, _v in news if p is not None} - {p for _fo, _fn, p in moved}
            if not gone_people:   # el nuevo ya tiene a todas: el viejo sobra
                for (fo,) in c.execute(f"SELECT id FROM caras WHERE archivo IN ({','.join('?' * len(old_ids))})",
                                       old_ids).fetchall():
                    rep = next((fn for o_, fn, _p in moved if o_ == fo), None)
                    if rep is None:   # si mostraba a la persona, ahora la muestra una de sus caras del nuevo
                        pid = c.execute("SELECT persona FROM retratos WHERE cara = ?", (fo,)).fetchone()
                        if pid:
                            alt = c.execute(f"SELECT id FROM caras WHERE persona = ? AND archivo IN "
                                            f"({','.join('?' * len(new_ids))}) LIMIT 1", (pid[0], *new_ids)).fetchone()
                            if alt:
                                c.execute("UPDATE retratos SET cara = ? WHERE persona = ?", (alt[0], pid[0]))
                            else:
                                c.execute("DELETE FROM retratos WHERE persona = ?", (pid[0],))
                c.execute(f"DELETE FROM archivos WHERE id IN ({','.join('?' * len(old_ids))})", old_ids)
            c.commit()
            if moved or not gone_people:
                self.changed()
        n_missing = len(want - {p for _i, p, _v in news if p is not None})
        return n_missing - len(gone_people), n_missing, not gone_people

    def carry_state(self, old: str, new: str) -> dict[str, Any]:
        """Cómo quedó un convertido (ver carry_names): {"faltan": las personas del viejo que no están en el nuevo,
        "caras": cuántas caras tiene el nuevo, "viejo": si el viejo sigue en la base}."""
        with self._lock:
            pending = bool(self.available() and self._rows_of(old))
            there = self.people_in(new)
            missing = [n for n in self.people_in(old) if n not in there] if pending else []
            return {"faltan": missing, "caras": len(self.faces_of(new)), "viejo": pending}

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
        names = [f["name"] for f in self.faces_of(path) if f["name"] and f["name"] not in SPECIAL]
        return list(dict.fromkeys(names))

    def people_seen(self, path: str, quick: bool = True) -> list[str]:
        """Quiénes están en esa foto o video, de izquierda a derecha y sin repetir: «Fulano ✓» los que tienen el
        nombre puesto y, de las caras sin nombre, a quién se parecen («Fulano», «Fulano ?», «Fulano ??»)."""
        out: dict[str, str] = {}
        for f in self.faces_of(path):
            if f["name"]:
                if f["name"] not in SPECIAL:
                    out[f["name"]] = face_text(f["name"])
                continue
            try:
                sug = self.suggest(f["id"], 1, quick=quick)
            except ImportError:
                sug = []
            text = face_text("", sug[0]) if sug else ""
            if text and sug[0][1] not in out:
                out[sug[0][1]] = text
        return list(out.values())

    def names_seen(self, path: str, level: int = 3) -> list[str]:
        """Para la esquina de la presentación: quiénes están en esa foto o video, de izquierda a derecha y sin repetir.
        level 0: solo los que tienen el nombre puesto («Fulano»); 1 a 3: también las caras sin nombre que se parecen
        hasta ese nivel (MATCH_CUTS: muy parecidas, «?», «??»), escritas como face_text («Fulano ✓», «Fulano ?»)."""
        cut = MATCH_CUTS[max(0, min(int(level), len(MATCH_CUTS) - 1))]
        out: dict[str, str] = {}
        for f in self.faces_of(path):
            if f["name"]:
                if f["name"] not in SPECIAL:   # (si antes se lo había adivinado en otra cara, queda el confirmado)
                    out[f["name"]] = f["name"] if cut is None else face_text(f["name"])
                continue
            if cut is None:
                continue
            try:
                sug = self.suggest(f["id"], 1, quick=True)
            except ImportError:
                sug = []
            if sug and sug[0][2] >= cut and sug[0][1] not in out:
                out[sug[0][1]] = guess_text(sug[0][1], sug[0][2])
        return [t for t in out.values() if t]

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
        c = self._c()
        # Sin los vectores primero (rápido); los vectores se reusan de la vez anterior (una cara no cambia de vector:
        # al ponerle nombre a una, solo se piden las nuevas, en vez de volver a leer todas: segundos en una Pi).
        rows = c.execute("SELECT c.id, c.archivo, c.persona FROM caras c JOIN personas p ON p.id = c.persona "
                         "WHERE p.nombre NOT IN (?, ?) ORDER BY c.persona, c.id", SPECIAL).fetchall()
        ids = np.array([r[0] for r in rows], np.int64)
        arch = np.array([r[1] for r in rows], np.int64)
        per = np.array([r[2] for r in rows], np.int64)
        vec = np.zeros((len(rows), 128), np.float32)
        have = np.zeros(len(rows), bool)
        if self._named is not None and len(self._named[1]) and len(ids):
            old_ids, old_vec = self._named[1], self._named[4]
            order = np.argsort(old_ids)
            pos = np.searchsorted(old_ids[order], ids)
            pos = np.minimum(pos, len(order) - 1)
            have = old_ids[order][pos] == ids
            vec[have] = old_vec[order[pos[have]]]
        missing = ids[~have].tolist()
        got: dict[int, bytes] = {}
        for k in range(0, len(missing), 900):
            part = missing[k:k + 900]
            got.update(c.execute(f"SELECT id, vector FROM caras WHERE id IN ({','.join('?' * len(part))})",
                                 part).fetchall())
        for i in np.where(~have)[0]:
            vec[i] = np.frombuffer(got[int(ids[i])], np.float32)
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

    def suggest(self, face_id: int, n: int = 6, quick: bool = False) -> list[tuple[int, str, float]]:
        """[(persona, nombre, parecido)] de la más parecida a la menos: el promedio de las TOP_K caras más
        parecidas de cada persona, sin contar las del mismo archivo, esa misma cara ni las personas que se dijo que
        no es («no es» del celular). quick: con las caras con nombre ya leídas aunque la base haya cambiado (y nada
        si todavía no se leyeron), para no demorar un aviso."""
        import numpy as np  # noqa: PLC0415
        if not self.available():
            return []
        with self._lock:
            c = self._c()
            row = c.execute("SELECT archivo, vector FROM caras WHERE id = ?", (int(face_id),)).fetchone()
            if not row:
                return []
            if quick:
                if self._named is None:
                    return []
                ids, arch, _per, vec, cuts = self._named[1:]
            else:
                ids, arch, _per, vec, cuts = self._named_vectors()
            names = dict(c.execute("SELECT id, nombre FROM personas").fetchall())
            no = ({p for (p,) in c.execute("SELECT persona FROM noes WHERE cara = ?", (int(face_id),))}
                  if self._has_table("noes") else set())
        if not len(ids):
            return []
        v = np.frombuffer(row[1], np.float32)
        s = vec @ v
        s[(arch == row[0]) | (ids == int(face_id))] = -np.inf
        out = []
        for pid, a, b in cuts:
            if pid in no or pid not in names:
                continue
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

    def not_this(self, face_id: int, person: int) -> bool:
        """Esa cara no es esa persona: no se la vuelve a sugerir (como «no es» del celular) y, si tenía puesto ese
        nombre (estaba mal), queda sin nombre. Todo junto se deshace de una vez."""
        with self._lock:
            c = self._c()
            had = [b for b in self.snapshot([int(face_id)]) if b[1] == int(person)]
            known = bool(c.execute("SELECT 1 FROM noes WHERE cara = ? AND persona = ?",
                                   (int(face_id), int(person))).fetchone())
            if known and not had:
                return False
            if had:
                c.execute("UPDATE caras SET persona = NULL WHERE id = ?", (int(face_id),))
            if not known:
                c.execute("INSERT INTO noes VALUES (?, ?)", (int(face_id), int(person)))
            c.commit()
            self.push_undo(had, [] if known else [(int(face_id), int(person))])
            self.changed()
            return True

    def ignore(self, face_ids: list[int]) -> int:
        """No son de nadie (desconocidos, errores del detector)."""
        return self.name(face_ids, IGNORE)

    def not_face(self, face_ids: list[int]) -> int:
        """No son caras (errores del detector): no cuentan como «otra cara» al filtrar «sin nadie más»."""
        return self.name(face_ids, NOT_FACE)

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
        {"formato": 2, "nombres": [[tipo, archivo, x1, y1, x2, y2, persona]…], "noes": [...], "revisados": [...],
        "retratos": [...] (como «nombres»)}),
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
                    "revisados": [r[0] for r in c.execute("SELECT clave FROM revisados")] if "revisados" in tables else [],
                    "retratos": [list(r) for r in c.execute(
                        f"SELECT {face} JOIN retratos r ON r.cara = c.id JOIN personas p ON p.id = r.persona")]
                    if "retratos" in tables else []}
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
