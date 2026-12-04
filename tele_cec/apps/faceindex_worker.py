"""El indexador de caras: busca las caras de las fotos y videos que faltan en la base (y saca los que ya no están).

Corre con el Python de la carpeta de caras (~/.local/share/tele-cec/caras/venv, con OpenCV), con la prioridad más
baja, y no importa nada de tele_cec. Lo lanza faceindex.FaceIndexer cuando la TV no se usa, y lo corta en el acto
(SIGKILL a todo su grupo, también ffmpeg) apenas se toca el control: cada archivo se guarda entero en una sola
transacción, así que lo cortado a la mitad no queda y se rehace la próxima vez.

    venv/bin/python -I faceindex_worker.py CARPETA TAREAS.json

TAREAS.json: {"root": carpeta de las fotos, "remove": [ids de archivos], "add": [rutas]}. Los modelos son los de
OpenCV Zoo: modelos/yunet.onnx (encuentra las caras) y modelos/sface.onnx (un vector de 128 por cara), con los mismos
parámetros con que se armó la base (la foto girada según EXIF y con 1600 de lado mayor; YuNet sobre 1280 como mucho,
puntaje 0,7; caras de menos de 32 px afuera). Cada video, tres cuadros (al 15, 50 y 85 %, a 448 px, como el
indexador de la búsqueda por texto): en la base, «<video>__1.jpg», «__2.jpg», «__3.jpg».

Escribe en stdout una línea JSON por novedad: {"ready": true}, {"saved": n, "ok": [rutas], "failed": [rutas],
"faces": caras nuevas, "total": m} cada tanto, {"done": true} al terminar o {"stopped": true} si lo cortaron.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import time

sys.path.append(os.path.dirname(os.path.abspath(__file__)))  # al final: photoindex_worker (sin pisar nada)
from photoindex_worker import VIDEO_EXT, video_frames  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS archivos(id INTEGER PRIMARY KEY, tipo TEXT, rel TEXT, tam INT, mtime INT, error TEXT,
    UNIQUE(tipo, rel));
CREATE TABLE IF NOT EXISTS personas(id INTEGER PRIMARY KEY, nombre TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS caras(id INTEGER PRIMARY KEY, archivo INT REFERENCES archivos(id) ON DELETE CASCADE,
    x1 REAL, y1 REAL, x2 REAL, y2 REAL, puntaje REAL, vector BLOB, recorte BLOB, persona INT REFERENCES personas(id));
CREATE INDEX IF NOT EXISTS caras_archivo ON caras(archivo);
CREATE INDEX IF NOT EXISTS caras_persona ON caras(persona);
"""

SAVE_EVERY = 20
SAVE_S = 90.0
SIDE, DETECT_MAX, MIN_FACE, MIN_SCORE = 1600, 1280, 32, 0.7
_stop = False


def _out(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _on_term(_sig, _frame) -> None:
    global _stop  # noqa: PLW0603
    _stop = True


def open_photo(path: str):
    """La foto en BGR (como la quiere OpenCV), girada según EXIF y con SIDE de lado mayor como mucho."""
    import numpy as np
    from PIL import Image, ImageOps
    with Image.open(path) as im:
        im.draft("RGB", (SIDE, SIDE))
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((SIDE, SIDE))
        return np.asarray(im)[:, :, ::-1].copy()


def as_bgr(pil_image):
    import numpy as np
    return np.asarray(pil_image.convert("RGB"))[:, :, ::-1].copy()


class Engine:
    def __init__(self, folder: str):
        import cv2
        self.cv2 = cv2
        models = os.path.join(folder, "modelos")
        self.d = cv2.FaceDetectorYN.create(os.path.join(models, "yunet.onnx"), "", (640, 640), MIN_SCORE, 0.3, 500)
        self.r = cv2.FaceRecognizerSF.create(os.path.join(models, "sface.onnx"), "")

    def __call__(self, img) -> list:
        """[(caja x1 y1 x2 y2, puntaje, vector float32 normalizado, recorte JPEG de 112×112)]"""
        import numpy as np
        cv2 = self.cv2
        h, w = img.shape[:2]
        f = min(1, DETECT_MAX / max(h, w))
        im = cv2.resize(img, (max(1, int(w * f)), max(1, int(h * f)))) if f < 1 else img
        self.d.setInputSize((im.shape[1], im.shape[0]))
        _, found = self.d.detect(im)
        out = []
        for x in (found if found is not None else []):
            y = x.copy()
            y[:14] /= f
            x1, y1, an, al = map(float, y[:4])
            if min(an, al) < MIN_FACE:
                continue
            v = self.r.feature(self.r.alignCrop(img, y[None]))[0].astype(np.float32)
            v /= np.linalg.norm(v)
            g = .25 * an
            c = img[max(0, int(y1 - g)):int(y1 + al + g), max(0, int(x1 - g)):int(x1 + an + g)]
            if not c.size:
                continue
            jpg = cv2.imencode(".jpg", cv2.resize(c, (112, 112)), [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
            out.append(((x1, y1, x1 + an, y1 + al), float(y[14]), v, jpg))
        return out


def save_file(c: sqlite3.Connection, tipo: str, rel: str, tam: int, mtime: int, faces: list, error: str | None) -> None:
    c.execute("DELETE FROM archivos WHERE tipo = ? AND rel = ?", (tipo, rel))
    i = c.execute("INSERT INTO archivos(tipo, rel, tam, mtime, error) VALUES (?, ?, ?, ?, ?)",
                  (tipo, rel, tam, mtime, error)).lastrowid
    c.executemany("INSERT INTO caras(archivo, x1, y1, x2, y2, puntaje, vector, recorte) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  [(i, *box, score, v.tobytes(), jpg) for box, score, v, jpg in faces])


def do_one(c: sqlite3.Connection, engine: Engine, root: str, path: str) -> tuple[bool, int]:
    """Busca las caras de un archivo y lo guarda (todo o nada): (se pudo leer, cuántas caras)."""
    st = os.stat(path)
    rel = os.path.relpath(path, root)
    tam, mtime = st.st_size, int(st.st_mtime)
    if os.path.splitext(path)[1].lower() in VIDEO_EXT:
        frames = video_frames(path)
        found = [engine(as_bgr(f)) for f in frames]
        with c:  # una transacción: los cuadros viejos afuera, los nuevos adentro
            c.execute("DELETE FROM archivos WHERE tipo = 'video' AND rel > ? AND rel < ?", (rel + "__", rel + "__:"))
            if not frames:
                save_file(c, "video", rel + "__1.jpg", tam, mtime, [], "no se pudieron sacar cuadros")
            for n, faces in enumerate(found, 1):
                save_file(c, "video", f"{rel}__{n}.jpg", tam, mtime, faces, None)
        return bool(frames), sum(len(x) for x in found)
    try:
        img = open_photo(path)
    except Exception as exc:  # noqa: BLE001
        with c:
            save_file(c, "foto", rel, tam, mtime, [], repr(exc)[:200])
        return False, 0
    faces = engine(img)
    with c:
        save_file(c, "foto", rel, tam, mtime, faces, None)
    return True, len(faces)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("uso: faceindex_worker.py CARPETA TAREAS.json", file=sys.stderr)
        return 2
    folder, jobs = argv[1], argv[2]
    signal.signal(signal.SIGTERM, _on_term)
    try:
        os.nice(19)
    except OSError:
        pass
    with open(jobs, encoding="utf-8") as fh:
        job = json.load(fh)
    root = str(job["root"])
    import cv2
    cv2.setNumThreads(int(os.environ.get("TELE_CEC_INDEX_THREADS", "3")))
    engine = Engine(folder)
    c = sqlite3.connect(os.path.join(folder, "caras.sqlite"), timeout=60)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(SCHEMA)   # (una base nueva y vacía: las tablas que se llenan acá; las demás, faces.SCHEMA)
    _out({"ready": True})
    gone = [int(i) for i in job.get("remove") or []]
    if gone:
        with c:
            c.executemany("DELETE FROM archivos WHERE id = ?", [(i,) for i in gone])
    todo = list(job.get("add") or [])
    ok: list[str] = []
    failed: list[str] = []
    nfaces = 0
    last = time.monotonic()
    for i, path in enumerate(todo, 1):
        if _stop:
            break
        try:
            read, n = do_one(c, engine, root, path)
        except Exception as exc:  # noqa: BLE001
            print(f"caras: no pude con {path}: {exc}", file=sys.stderr)
            read, n = False, 0
        (ok if read else failed).append(path)
        nfaces += n
        if len(ok) + len(failed) >= SAVE_EVERY or time.monotonic() - last >= SAVE_S:
            _out({"saved": i, "total": len(todo), "ok": ok, "failed": failed, "faces": nfaces})
            ok, failed, nfaces, last = [], [], 0, time.monotonic()
    _out({"saved": len(todo) if not _stop else -1, "total": len(todo), "ok": ok, "failed": failed, "faces": nfaces})
    c.close()
    _out({"stopped": True} if _stop else {"done": True})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
