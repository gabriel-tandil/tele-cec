"""El indexador de la búsqueda por texto: agrega al índice las fotos y videos que faltan (y saca los que ya no van).

Corre con el Python del buscador (~/.local/share/tele-cec/buscador/venv, con torch y transformers), con la prioridad
más baja, y no importa nada de tele_cec. Lo lanza photoindex.PhotoIndexer cuando la TV no se usa, y lo corta en el acto
(SIGKILL a todo su grupo, también ffmpeg) apenas se toca el control: lo no guardado se rehace la próxima vez.

    venv/bin/python -I photoindex_worker.py CARPETA TAREAS.json

TAREAS.json: {"remove": [rutas], "add": [rutas], "check": [rutas]}. Primero saca las de remove; después revisa las
de check (vuelve a calcular su vector y lo compara con el guardado: si el índice y el modelo siguen de acuerdo);
después agrega las de add, de a una. Cada foto es una fila (como rclip: la foto entera, achicada por el
procesador de CLIP); cada video, tres cuadros (al 15, 50 y 85 % de su duración, con ffmpeg). El modelo es el mismo
con el que rclip armó el índice (clip-imagen/: openai/clip-vit-base-patch32), así que todo se compara igual.

Escribe en stdout una línea JSON por novedad: {"ready": true}, {"check": ruta, "cos": parecido},
{"saved": n, "ok": [rutas], "failed": [rutas], "total": m} cada tanto, {"done": true} al terminar todo (y entonces
junta lo nuevo con la base) o {"stopped": true} si lo cortaron.
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time

sys.path.append(os.path.dirname(os.path.abspath(__file__)))  # al final: photoindex_store (sin pisar nada)
import photoindex_store  # noqa: E402

SAVE_EVERY = 20         # cada tantos archivos (o SAVE_S segundos) se guarda lo hecho
SAVE_S = 90.0
FRAMES = (0.15, 0.5, 0.85)
VIDEO_EXT = {".mp4", ".mov", ".3gp", ".avi", ".mkv", ".mpg", ".mpeg", ".wmv", ".m4v", ".webm", ".mts", ".m2ts"}
_stop = False


def _out(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _on_term(_sig, _frame) -> None:
    global _stop  # noqa: PLW0603
    _stop = True


def _frame(path: str, at: float, fix: list[str]) -> bytes:
    """Un cuadro en JPEG (b"" si ffmpeg no pudo). `fix`: opciones de entrada extra (ver _color_fix)."""
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at:.2f}", *fix, "-i", path,
                           "-frames:v", "1", "-vf", "scale=448:448:force_original_aspect_ratio=decrease",
                           "-f", "image2", "-c:v", "mjpeg", "pipe:1"], capture_output=True, timeout=120).stdout


def _color_fix(path: str) -> list[str]:
    """Algunos videos (de WhatsApp, por ejemplo) traen los datos de color en «reservado» y ffmpeg 7 no los escala
    («Invalid color space»): se pasan a «sin especificar» al leer, con el filtro de bitstream del códec. [] si el
    códec no tiene ese filtro."""
    try:
        codec = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=codec_name", "-of", "csv=p=0", path],
                               capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return []
    if codec not in ("h264", "hevc"):
        return []
    return ["-bsf:v", f"{codec}_metadata=colour_primaries=2:transfer_characteristics=2:matrix_coefficients=2"]


def video_frames(path: str) -> list:
    """Tres cuadros del video (imágenes de PIL), con ffmpeg; [] si no se puede."""
    from PIL import Image
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    path], capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if dur <= 0:
        return []
    out = []
    fix: list[str] = []   # filtro que corrige los datos de color, una vez que hizo falta (vale para todo el video)
    for frac in FRAMES:
        try:
            data = _frame(path, dur * frac, fix)
            if not data and not fix:
                fix = _color_fix(path)
                if fix:
                    data = _frame(path, dur * frac, fix)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if data:
            try:
                out.append(Image.open(io.BytesIO(data)).convert("RGB"))
            except Exception:  # noqa: BLE001
                continue
    return out


def photo_image(path: str):
    """La foto, leída ya achicada si es una JPEG grande (mucho más rápido en una Pi)."""
    from PIL import Image
    img = Image.open(path)
    img.draft("RGB", (448, 448))
    return img.convert("RGB")


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("uso: photoindex_worker.py CARPETA TAREAS.json", file=sys.stderr)
        return 2
    folder, jobs = argv[1], argv[2]
    signal.signal(signal.SIGTERM, _on_term)
    try:
        os.nice(19)  # que no le quite nada a nadie
    except OSError:
        pass
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    with open(jobs, encoding="utf-8") as fh:
        job = json.load(fh)
    import numpy as np
    import torch
    torch.set_num_threads(int(os.environ.get("TELE_CEC_INDEX_THREADS", "3")))
    from transformers import CLIPImageProcessor, CLIPVisionModelWithProjection
    proc = CLIPImageProcessor.from_pretrained(os.path.join(folder, "clip-imagen"))
    model = CLIPVisionModelWithProjection.from_pretrained(os.path.join(folder, "clip-imagen")).eval()
    store = photoindex_store.Store(folder)
    store.read(tolerant=True)  # si la vez anterior lo cortaron justo guardando, sigue con lo completo
    _out({"ready": True})

    def embed(images) -> list:
        with torch.no_grad():
            vecs = model(**proc(images=images, return_tensors="pt")).image_embeds.numpy()
        return [v / np.linalg.norm(v) for v in vecs]

    def rows_for(path: str) -> list:
        if os.path.splitext(path)[1].lower() in VIDEO_EXT:
            frames = video_frames(path)
            return embed(frames) if frames else []
        return embed([photo_image(path)])

    gone = set(job.get("remove") or [])
    if gone:
        store.remove(gone)
        store.save_new()
    for path in job.get("check") or []:
        if _stop:
            break
        saved = store.rows_of(path)
        try:
            now = rows_for(path)
        except Exception:  # noqa: BLE001
            continue
        if saved and now:
            cos = max(float(np.asarray(s, np.float32) @ v) for s in saved for v in now)
            _out({"check": path, "cos": round(cos, 4)})
    todo = list(job.get("add") or [])
    ok: list[str] = []
    failed: list[str] = []
    last = time.monotonic()
    for i, path in enumerate(todo, 1):
        if _stop:
            break
        try:
            rows = rows_for(path)
        except Exception as exc:  # noqa: BLE001
            print(f"indexador: no pude con {path}: {exc}", file=sys.stderr)
            rows = []
        if rows:
            store.remove({path})  # si estaba (cambió): las filas viejas no van más
            store.add(path, rows)
            ok.append(path)
        else:
            failed.append(path)
        if len(ok) + len(failed) >= SAVE_EVERY or time.monotonic() - last >= SAVE_S:
            store.save_new()
            _out({"saved": i, "total": len(todo), "ok": ok, "failed": failed})
            ok, failed, last = [], [], time.monotonic()
    store.save_new()
    _out({"saved": len(todo) if not _stop else -1, "total": len(todo), "ok": ok, "failed": failed})
    if _stop:
        _out({"stopped": True})
        return 0
    if store.new_paths or store.gone:
        store.compact()
    _out({"done": True})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
