"""El buscador de fotos por texto: un proceso aparte que carga los modelos una vez y responde búsquedas.

Corre con el Python del buscador (~/.local/share/tele-cec/buscador/venv, con torch y transformers), no con el de
tele-cec, y no importa nada de tele_cec. Lo lanza photosearch.PhotoSearch:

    venv/bin/python -I photosearch_worker.py CARPETA

En CARPETA están el índice (indice.npy: un vector CLIP por foto, float16 y normalizado; rutas.txt: la ruta de cada
fila, con los cuadros de un video ya apuntando al video) y los modelos: traductor/ (castellano → inglés,
Helsinki-NLP/opus-mt-es-en) y clip-texto/ (openai/clip-vit-base-patch32, el mismo que usó rclip para el índice).

Cuando termina de cargar escribe {"ready": true, "n": filas}. Después, por cada línea de stdin
{"op": "search", "q": "perro en la playa", "n": 100} responde {"en": "dog on the beach", "results": [[ruta,
parecido], …], "ms": …}: las n rutas más parecidas, sin repetir (un video con varios cuadros cuenta una vez, con
el mejor). Si el índice cambia en el disco, lo vuelve a leer antes de buscar. {"op": "quit"} termina.
"""

from __future__ import annotations

import json
import os
import sys
import time


def _out(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class Index:
    def __init__(self, folder: str):
        self.folder = folder
        self.stamp: tuple = ()
        self.matrix = None
        self.paths: list[str] = []

    def _files(self) -> tuple[str, str]:
        return os.path.join(self.folder, "indice.npy"), os.path.join(self.folder, "rutas.txt")

    def load(self) -> None:
        """(Re)lee el índice si cambió. En float32: en ARM numpy multiplica float16 muy lento."""
        import numpy as np
        npy, txt = self._files()
        stamp = tuple(os.stat(f).st_mtime_ns for f in (npy, txt))
        if stamp == self.stamp:
            return
        matrix = np.load(npy).astype(np.float32)
        with open(txt, encoding="utf-8") as fh:
            paths = fh.read().split("\n")
        if paths and paths[-1] == "":
            paths.pop()
        if len(paths) != matrix.shape[0]:
            raise ValueError(f"el índice tiene {matrix.shape[0]} filas y {len(paths)} rutas")
        self.matrix, self.paths, self.stamp = matrix, paths, stamp

    def top(self, vec, n: int) -> list[list]:
        import numpy as np
        scores = self.matrix @ vec
        k = min(len(scores), max(n * 4, n + 50))  # con lugar para los cuadros repetidos de los videos
        best = np.argpartition(-scores, k - 1)[:k]
        best = best[np.argsort(-scores[best])]
        seen: set[str] = set()
        out: list[list] = []
        for i in best:
            path = self.paths[i]
            if path in seen:
                continue
            seen.add(path)
            out.append([path, round(float(scores[i]), 4)])
            if len(out) >= n:
                break
        return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("uso: photosearch_worker.py CARPETA", file=sys.stderr)
        return 2
    folder = argv[1]
    t0 = time.monotonic()
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")   # sin barras de progreso ni avisos en el registro
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")                # todo está en la carpeta: nunca ir a internet
    import numpy as np
    import torch
    torch.set_num_threads(int(os.environ.get("TELE_CEC_SEARCH_THREADS", "3")))
    from transformers import CLIPTextModelWithProjection, CLIPTokenizer, MarianMTModel, MarianTokenizer
    index = Index(folder)
    index.load()
    tr_tok = MarianTokenizer.from_pretrained(os.path.join(folder, "traductor"))
    tr_model = MarianMTModel.from_pretrained(os.path.join(folder, "traductor")).eval()
    clip_tok = CLIPTokenizer.from_pretrained(os.path.join(folder, "clip-texto"))
    clip_model = CLIPTextModelWithProjection.from_pretrained(os.path.join(folder, "clip-texto")).eval()

    def encode(q: str):
        with torch.no_grad():
            ids = tr_tok([q], return_tensors="pt")
            en = tr_tok.decode(tr_model.generate(**ids, max_new_tokens=60)[0], skip_special_tokens=True)
            vec = clip_model(**clip_tok([en], return_tensors="pt", truncation=True)).text_embeds[0].numpy()
        return en, (vec / np.linalg.norm(vec)).astype(np.float32)
    index.top(encode("una foto")[1], 10)  # la primera vuelta es lenta (~10 s en una Pi): que no sea la del usuario
    _out({"ready": True, "n": len(index.paths), "s": round(time.monotonic() - t0, 1)})
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if not isinstance(req, dict):
            continue
        if req.get("op") == "quit":
            break
        if req.get("op") != "search":
            _out({"error": "orden desconocida"})
            continue
        t = time.monotonic()
        try:
            q = str(req.get("q") or "").strip()[:200]
            n = max(1, min(int(req.get("n") or 100), 1000))
            index.load()
            en, vec = encode(q)
            _out({"en": en, "results": index.top(vec, n), "ms": round((time.monotonic() - t) * 1000)})
        except Exception as exc:  # noqa: BLE001
            _out({"error": f"{type(exc).__name__}: {exc}"})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
