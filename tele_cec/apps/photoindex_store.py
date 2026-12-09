"""El índice de la búsqueda por texto en el disco: un vector CLIP (512 números) por foto o por cuadro de video.

Lo leen y escriben los procesos con el Python del buscador (photosearch_worker.py y photoindex_worker.py, con
numpy); no importa nada de tele_cec. Archivos, en la carpeta del buscador:

- indice.npy y rutas.txt: la base (la que vino de rclip, y después las juntadas). float16, una fila por ruta.
- nuevos.npy y nuevos.txt: lo que se agregó después (chicos: se reescriben seguido sin gastar la tarjeta).
- borrados.txt: rutas que ya no van (sus filas de la base no cuentan).

Al terminar una tanda se juntan en la base (compact). Mientras tanto, quien busca ve todo junto (load).
"""

from __future__ import annotations

import os

BASE_NPY, BASE_TXT = "indice.npy", "rutas.txt"
NEW_NPY, NEW_TXT = "nuevos.npy", "nuevos.txt"
GONE_TXT = "borrados.txt"
DIM = 512


def _read_lines(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
    except FileNotFoundError:
        return []
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _write_atomic(path: str, write) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    write(tmp)
    os.replace(tmp, path)


def _write_lines(path: str, lines: list[str]) -> None:
    def w(tmp: str) -> None:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("".join(f"{x}\n" for x in lines))
    _write_atomic(path, w)


def _save_npy(path: str, arr) -> None:
    import numpy as np

    def w(tmp: str) -> None:
        with open(tmp, "wb") as fh:
            np.save(fh, arr)
    _write_atomic(path, w)


def stamp(folder: str) -> tuple:
    """Para saber si algo cambió en el disco."""
    out = []
    for name in (BASE_NPY, BASE_TXT, NEW_NPY, NEW_TXT, GONE_TXT):
        try:
            out.append(os.stat(os.path.join(folder, name)).st_mtime_ns)
        except FileNotFoundError:
            out.append(0)
    return tuple(out)


class Store:
    def __init__(self, folder: str):
        self.folder = folder
        self.base = None            # float16 (n, 512)
        self.base_paths: list[str] = []
        self.new_rows: list = []    # float16 (512,) cada una
        self.new_paths: list[str] = []
        self.gone: set[str] = set()

    def _p(self, name: str) -> str:
        return os.path.join(self.folder, name)

    def read(self, tolerant: bool = False) -> None:
        """Lee los cinco archivos (si no coinciden filas y rutas, ValueError: se estaba escribiendo). tolerant: lo
        nuevo que quedó a medias por un corte se recorta a lo que está completo (para el indexador, al seguir)."""
        import numpy as np
        base = np.load(self._p(BASE_NPY)) if os.path.exists(self._p(BASE_NPY)) else np.zeros((0, DIM), np.float16)
        paths = _read_lines(self._p(BASE_TXT))
        if len(paths) != base.shape[0]:
            raise ValueError(f"el índice tiene {base.shape[0]} filas y {len(paths)} rutas")
        new = np.load(self._p(NEW_NPY)) if os.path.exists(self._p(NEW_NPY)) else np.zeros((0, DIM), np.float16)
        new_paths = _read_lines(self._p(NEW_TXT))
        if len(new_paths) != new.shape[0]:
            if not tolerant:
                raise ValueError(f"lo nuevo tiene {new.shape[0]} filas y {len(new_paths)} rutas")
            # Lo cortaron entre los dos archivos (se agrega al final): vale lo que está en los dos.
            k = min(len(new_paths), new.shape[0])
            new, new_paths = new[:k], new_paths[:k]
        self.base, self.base_paths = base.astype(np.float16), paths
        self.new_rows, self.new_paths = list(new.astype(np.float16)), new_paths
        self.gone = set(_read_lines(self._p(GONE_TXT)))

    def matrix(self):
        """(float32 (n, 512), rutas): todo lo que vale, para buscar."""
        import numpy as np
        keep = [i for i, p in enumerate(self.base_paths) if p not in self.gone]
        parts = [self.base[keep].astype(np.float32)] if keep else []
        if self.new_rows:
            parts.append(np.stack(self.new_rows).astype(np.float32))
        mat = np.concatenate(parts) if parts else np.zeros((0, DIM), np.float32)
        return mat, [self.base_paths[i] for i in keep] + list(self.new_paths)

    def paths(self) -> set[str]:
        return {p for p in self.base_paths if p not in self.gone} | set(self.new_paths)

    def rows_of(self, path: str) -> list:
        """Las filas guardadas de una ruta (para comparar al revisar)."""
        out = [self.base[i] for i, p in enumerate(self.base_paths) if p == path and p not in self.gone]
        return out + [r for r, p in zip(self.new_rows, self.new_paths) if p == path]

    def remove(self, paths: set[str]) -> None:
        """Ya no van: de la base se marcan (borrados.txt); de lo nuevo se sacan."""
        in_base = {p for p in self.base_paths}
        self.gone |= {p for p in paths if p in in_base}
        keep = [i for i, p in enumerate(self.new_paths) if p not in paths]
        self.new_rows = [self.new_rows[i] for i in keep]
        self.new_paths = [self.new_paths[i] for i in keep]

    def add(self, path: str, rows) -> None:
        import numpy as np
        for r in rows:
            self.new_rows.append(np.asarray(r, dtype=np.float16))
            self.new_paths.append(path)

    def save_new(self) -> None:
        """Guarda lo nuevo y los borrados (archivos chicos)."""
        import numpy as np
        arr = np.stack(self.new_rows).astype(np.float16) if self.new_rows else np.zeros((0, DIM), np.float16)
        _write_lines(self._p(NEW_TXT), self.new_paths)   # (quien lee ve filas ≠ rutas y espera: ver read)
        _save_npy(self._p(NEW_NPY), arr)
        _write_lines(self._p(GONE_TXT), sorted(self.gone))

    def compact(self) -> None:
        """Junta todo en la base (una vez por tanda: la base es grande)."""
        import numpy as np
        mat, paths = self.matrix()
        _write_lines(self._p(BASE_TXT), paths)
        _save_npy(self._p(BASE_NPY), mat.astype(np.float16))
        self.base, self.base_paths = mat.astype(np.float16), paths
        self.new_rows, self.new_paths, self.gone = [], [], set()
        for name in (NEW_NPY, NEW_TXT, GONE_TXT):
            try:
                os.remove(self._p(name))
            except FileNotFoundError:
                pass


def rename_paths(folder: str, mapping: dict[str, str]) -> int:
    """Fotos que se movieron o se renombraron (el mismo archivo): sus filas pasan a la ruta nueva sin recalcular
    nada. Solo se reescriben las rutas (las filas quedan en su lugar). No toca las que ya no valen (borrados.txt) ni
    las que pasarían a una ruta que ya está. Cuántas filas cambiaron. Sin numpy (para tele-cec)."""
    gone = set(_read_lines(os.path.join(folder, GONE_TXT)))
    have = (set(_read_lines(os.path.join(folder, BASE_TXT))) - gone) | set(_read_lines(os.path.join(folder, NEW_TXT)))
    mapping = {o: n for o, n in mapping.items() if o in have and o not in gone and n not in have}
    if not mapping:
        return 0
    changed = 0
    for name in (BASE_TXT, NEW_TXT):
        lines = _read_lines(os.path.join(folder, name))
        out = [mapping.get(x, x) for x in lines]
        k = sum(1 for x, y in zip(lines, out) if x != y)
        if k:
            _write_lines(os.path.join(folder, name), out)
            changed += k
    return changed


def indexed_paths(folder: str) -> set[str] | None:
    """Las rutas que están en el índice, sin numpy (para tele-cec): None si todavía no hay índice."""
    if not os.path.exists(os.path.join(folder, BASE_TXT)):
        return None
    gone = set(_read_lines(os.path.join(folder, GONE_TXT)))
    base = {p for p in _read_lines(os.path.join(folder, BASE_TXT)) if p not in gone}
    return base | set(_read_lines(os.path.join(folder, NEW_TXT)))
