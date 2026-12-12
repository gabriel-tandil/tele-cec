"""La página de caras del celular (/caras): el etiquetado completo, sobre la misma base que la TV.

GET /caras                       la página (static/caras.html)
GET /api/caras/grupos?desde=&modo=&reord=&caras=   grupos de caras sin nombre (de a 15)
GET /api/caras/grupo?g=&caras=   todas las caras de un grupo
GET /api/caras/personas          [[id, nombre, caras]]
GET /api/caras/persona?p=&caras= las caras de una persona
GET /api/caras/juntas?p=1,2      archivos donde están todas (una cara de cada una)
GET /api/caras/candidatos?ids=|g=   personas de más a menos parecidas
GET /api/caras/info?i=&sug=1     el archivo de una cara, quiénes más están, a quién se parece
GET /api/caras/dearchivo?p=|i=   las caras de una foto o video, por su ruta (desde la presentación del celular:
                                 /caras?foto=) o por una de sus caras (desde el visor de esta página: /caras?cara=)
GET /api/caras/porpersona[?p=&tipo=]   «Por persona»
GET /api/caras/revisar           los casos para revisar
GET /api/caras/cara/ID           el recorte (JPEG)
GET /api/caras/foto/ID?rec=1     la foto (o el cuadro del video) con la cara recuadrada
POST /api/caras/accion           {"que": nombrar|nombrar_ids|soltar|noes|quitar|renombrar|retrato|bien|tanda|deshacer|
                                 recalcular} (retrato: {p, cara}, la cara que muestra a esa persona; noes: {i}, el nombre de esa cara está mal)
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import TYPE_CHECKING, Any

from ..apps.facelabel import FaceLabeler

if TYPE_CHECKING:
    from ..controller import Controller

log = logging.getLogger("web")
Reply = tuple[int, bytes, str, dict[str, str]]
# Las caritas, en el navegador: son muchas y casi nunca cambian. Durante 30 días se usa la guardada sin preguntar; después
# (hasta un año) se muestra igual al instante y se renueva por detrás. No para siempre: el número de una cara borrada
# puede pasar a otra.
CROP_CACHE = f"private, max-age={30 * 86400}, stale-while-revalidate={365 * 86400}"
PHOTO_CACHE = 6   # fotos ya armadas (pasar con ← → y volver no las vuelve a leer)


def _json(obj: Any, status: int = 200) -> Reply:
    import json  # noqa: PLC0415
    return status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", \
        {"Cache-Control": "no-store"}


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class FacesWeb:
    def __init__(self, ctl: Controller):
        self.ctl = ctl
        self._lab: FaceLabeler | None = None
        self._photos: dict[tuple[int, bool], bytes] = {}
        self._recalc = asyncio.Lock()

    def _fotos(self):
        return self.ctl.activities.get("fotos")

    def labeler(self) -> FaceLabeler | None:
        f = self._fotos()
        db = getattr(f, "faces", None)
        if db is None or not f.faces_on():
            return None
        if self._lab is None or self._lab.db is not db:
            self._lab = FaceLabeler(db)
        db.touched = time.time()
        return self._lab

    # ------------------------------------------------------------ GET
    async def get(self, path: str, q: dict[str, str]) -> Reply:
        lab = self.labeler()
        if lab is None:
            return _json({"error": "No está la base de caras"}, 404)
        what = path[len("/api/caras/"):]
        try:
            if what.startswith("cara/"):
                data = await asyncio.to_thread(lab.db.crop, _int(what[5:]))
                if not data:
                    return 404, b"", "text/plain", {}
                return 200, data, "image/jpeg", {"Cache-Control": CROP_CACHE}
            if what.startswith("foto/"):
                data = await self._photo(lab, _int(what[5:]), q.get("rec") != "0")
                if not data:
                    return 404, b"", "text/plain", {}
                return 200, data, "image/jpeg", {"Cache-Control": "private, max-age=86400"}
            faces_mode = q.get("caras") if q.get("caras") in ("sim", "nueva") else "fecha"
            run = asyncio.to_thread
            if what == "grupos":
                mode = q.get("modo", "todos")
                near = _int(q.get("a"))
                if (mode not in ("tam", "cerca") or near) and (q.get("reord") == "1" or not lab.order_file().exists()):
                    await self._recalculate("orden")   # aparte: calcularlo aquí trabaría la base un minuto
                return _json(await run(lab.groups, max(0, _int(q.get("desde"))), mode, q.get("reord") == "1",
                                       faces_mode, near))
            if what == "grupo":
                return _json(await run(lab.group, _int(q.get("g")), faces_mode))
            if what == "personas":
                return _json(await run(lambda: _locked(lab, lab.people)))
            if what == "persona":
                return _json(await run(lab.person, _int(q.get("p")), faces_mode))
            if what == "juntas":
                ps = list(dict.fromkeys(_int(x) for x in q.get("p", "").split(",") if x.strip()))
                return _json(await run(lab.together, ps))
            if what == "candidatos":
                ids = [_int(x) for x in q.get("ids", "").split(",") if x.strip()][:200]
                return _json(await run(lab.candidates, ids, _int(q.get("g"))))
            if what == "info":
                return _json(await run(lab.info, _int(q.get("i")), bool(q.get("sug"))))
            if what == "dearchivo":
                if q.get("i"):
                    return _json(await run(lab.of_face, _int(q["i"])))
                return _json(await run(lab.of_file, q.get("p", "")))
            if what == "porpersona":
                p = _int(q["p"]) if q.get("p") else None
                return _json(await run(lab.per_person_page, p, q.get("tipo", "seguras")))
            if what == "revisar":
                return _json({"casos": await run(lab.review), "personas": await run(lambda: _locked(lab, lab.people))})
        except (KeyError, ValueError) as exc:
            return _json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            log.exception("Caras: error en %s", path)
            return _json({"error": f"Error: {exc}"}, 500)
        return 404, b"no existe\n", "text/plain", {}

    async def _photo(self, lab: FaceLabeler, face: int, box: bool) -> bytes | None:
        key = (face, box)
        if key in self._photos:
            return self._photos[key]
        where = await asyncio.to_thread(lab.photo_of, face)
        if where is None:
            return None
        data = await asyncio.to_thread(_draw, lab, face, *where, box)
        if data:
            self._photos[key] = data
            while len(self._photos) > PHOTO_CACHE:
                self._photos.pop(next(iter(self._photos)))
        return data

    # ------------------------------------------------------------ POST
    async def post(self, data: dict[str, Any]) -> Reply:
        lab = self.labeler()
        if lab is None:
            return _json({"error": "No está la base de caras"}, 404)
        if data.get("que") == "recalcular":
            return await self._recalculate(str(data.get("cual") or ""))
        try:
            msg = await asyncio.to_thread(lab.action, data)
        except (KeyError, ValueError, TypeError) as exc:
            return _json({"error": str(exc) or "pedido inválido"}, 400)
        except Exception as exc:  # noqa: BLE001
            log.exception("Caras: error en la acción %s", data.get("que"))
            return _json({"error": str(exc)}, 500)
        self._photos.clear()
        return _json({"ok": msg})

    async def _recalculate(self, which: str) -> Reply:
        """«Por persona» (cual=persona) o los casos para revisar: aparte, con la prioridad más baja (no traba la
        página ni la TV) y sin que lo corte el control."""
        fx = getattr(self._fotos(), "faceindexer", None)
        if fx is None or not fx.worker_ready():
            return _json({"error": "Falta el programa que calcula (la carpeta de caras no está completa)"}, 500)
        what = {"persona": ("personas",), "orden": ("orden",)}.get(which, ("revisar",))
        async with self._recalc:
            for _ in range(600):   # si estaba agrupando de fondo, que termine (o se corte) primero
                if not fx.grouping():
                    break
                if fx.killable():
                    fx.kill()
                await asyncio.sleep(1)
            if fx.indexing():
                fx.kill()
            ok = await fx.regroup(what, manual=True)
        return _json({"ok": "Listo"} if ok else {"error": "No se pudo calcular"}, 200 if ok else 500)


def _locked(lab: FaceLabeler, fn):
    with lab.db._lock:
        return fn()


def _draw(lab: FaceLabeler, face: int, kind: str, path: str, box: tuple, with_box: bool) -> bytes | None:
    """La foto (como la vio el indexador) o el cuadro del video, con la cara recuadrada en amarillo."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    from ..apps import facesview  # noqa: PLC0415
    try:
        if kind == "video":
            im = _video_frame(lab, face, path)
            if im is None:
                return None
        else:
            im = facesview.open_photo(path)
    except Exception as exc:  # noqa: BLE001
        log.info("Caras: no pude abrir %s: %s", path, exc)
        return None
    if with_box:
        d = ImageDraw.Draw(im)
        w = max(3, round(max(im.size) / 400))
        d.rectangle(tuple(map(int, box)), outline=(255, 220, 0), width=w)
    out = io.BytesIO()
    if not isinstance(im, Image.Image):
        return None
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


OLD_FRAMES = (0.1, 0.3, 0.5, 0.7, 0.9)   # los videos indexados en la notebook con cinco cuadros


def video_fracs(names: list[str]) -> tuple[float, ...]:
    """En qué parte del video está cada cuadro, según los cuadros que tiene en la base (<video>__N.jpg): con más de
    tres, los cinco de la notebook (10, 30, 50, 70 y 90 %); si no, los del indexador (15, 50 y 85 %)."""
    from ..apps import photoindex_worker as w  # noqa: PLC0415
    ns = [frame_number(x) for x in names]
    return OLD_FRAMES if max(ns, default=0) > len(w.FRAMES) else w.FRAMES


def frame_number(rel: str) -> int:
    try:
        return int(rel.rsplit("__", 1)[1].split(".")[0])
    except (IndexError, ValueError):
        return 0


def _video_frame(lab: FaceLabeler, face: int, path: str):
    """El cuadro N del video, como lo sacó quien lo indexó (ver video_fracs), a 448 px."""
    import subprocess  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    from ..apps import photoindex_worker as w  # noqa: PLC0415
    with lab.db._lock:
        c = lab.db._c()
        row = c.execute("SELECT a.rel FROM caras c JOIN archivos a ON a.id = c.archivo WHERE c.id = ?",
                        (face,)).fetchone()
        if not row:
            return None
        video = row[0].rsplit("__", 1)[0]
        names = [x[0] for x in c.execute("SELECT rel FROM archivos WHERE tipo = 'video' AND rel > ? AND rel < ?",
                                         (video + "__", video + "__:"))]
    fracs = video_fracs(names)
    n = frame_number(row[0])
    if not 1 <= n <= len(fracs):
        return None
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                                   capture_output=True, text=True, timeout=30).stdout.strip() or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if dur <= 0:
        return None
    fix: list[str] = []
    data = w._frame(path, dur * fracs[n - 1], fix)
    if not data:
        fix = w._color_fix(path)
        data = w._frame(path, dur * fracs[n - 1], fix) if fix else b""
    return Image.open(io.BytesIO(data)).convert("RGB") if data else None
