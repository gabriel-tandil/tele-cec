"""Las caras de la foto que se ve, en la TV (9 mientras se mira): quién es cada una y ponerle nombre.

Primero la foto con un recuadro numerado en cada cara (en un video, los recortes de las caras de sus cuadros), con
los nombres al costado («Fulano ✓» si se lo puso; sin nombre, a quién se parece: «Fulano», «Fulano ?» o
«Fulano ??»): ◀ ▶ (o el número) eligen una y OK abre la lista de esa cara:
  ▶ Ver las fotos de Fulano (si ya tiene nombre: «esta persona», con lo demás del filtro igual)
  Mostrar a Fulano con esta cara (la que lo muestra en la lista de personas y en el celular)
  las personas más parecidas (con cuánto se parecen)
  escribir otro nombre con los números (como en un celular viejo) o el teclado: las personas con esas letras y
      «Nueva persona»
  No es Fulano (la sugerida, sin nombre: no se la vuelve a sugerir) · No es nadie conocido · No es una cara
  (un error del detector: no cuenta al filtrar «sin nadie más») · Sacar el nombre ·
  Deshacer lo último
Los nombres quedan en la base de caras (ver apps/faces.py); el celular tiene el etiquetado completo.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .. import apps as activities_mod
from ..apps import faces as faces_mod
from ..apps import facesview
from ..apps.navegador.t9 import T9
from ..system.procs import LOG_DIR

log = logging.getLogger("tele")

FACES_SIZE = 30      # la foto en el panel, en tamaños de letra (como el mapa)
SUGGEST_N = 6        # cuántas personas parecidas se ofrecen
MAX_FACES = 20       # en un video, como mucho tantas caras (sin repetir persona)


def _score(x: float) -> str:
    return f"{x:.2f}".replace(".", ",")


def _nice_name(text: str) -> str:
    """«juan perez» → «Juan Perez» (lo escrito con los números sale en minúsculas)."""
    return " ".join(w[:1].upper() + w[1:] for w in text.split())



def _special_text(name: str | None) -> str:
    """«nadie conocido» o «no es una cara» para esas dos marcas; «» para las demás."""
    return {faces_mod.IGNORE: "nadie conocido", faces_mod.NOT_FACE: "no es una cara"}.get(name or "", "")

class FacesMenuMixin:
    """Mezclado en Controller (usa overlay, activities, _menu_* de MenuMixin)."""

    _faces: dict

    # ---------------------------------------------------------------- abrir
    async def faces_open(self, fotos: activities_mod.PhotosActivity) -> None:
        if not fotos.faces_on():
            await self.overlay.toast("Todavía no se sabe quién está en las fotos", 3000)
            return
        info = await fotos.photo_info()
        if not info or not info.get("path"):
            await self.overlay.toast("No se pudo saber qué foto se ve", 2500)
            return
        path = str(info["path"])
        video = activities_mod.photos.is_video(path)
        await self.overlay.busy("Buscando las caras…")
        faces = await asyncio.to_thread(self._faces_load, fotos, path, video)
        if not faces:
            await self.overlay.hide()
            indexed = await asyncio.to_thread(fotos.faces.indexed, path)
            what = "este video" if video else "esta foto"
            await self.overlay.toast(f"No se encontraron caras en {what}" if indexed else
                                     f"Todavía no se buscaron caras en {what} (se hace de fondo, con la TV sin usar)",
                                     3500)
            return
        P = activities_mod.photos
        st = {"path": path, "video": video, "faces": faces, "sel": 0, "resume": not fotos.paused, "n": 0,
              "root": self._fotos_root(fotos),
              "base": fotos.base_filter()}
        if st["resume"]:
            await fotos.toggle_pause()
        self._menu_from_ctx = self._ctx
        self._faces = st
        self._menu_mode, self._menu_open = "faces", True
        st["sel"] = next((i for i, f in enumerate(faces) if not f["name"]), 0)  # la primera sin nombre
        await self._faces_render()
        log.info("Menú: Fotos · caras de %s (%d)", Path(path).name, len(faces))

    @staticmethod
    def _faces_load(fotos: activities_mod.PhotosActivity, path: str, video: bool) -> list[dict]:
        """Las caras de la foto (en un video, sin repetir persona), con la sugerencia de las que no tienen nombre."""
        faces = fotos.faces.faces_of(path)
        if video:
            seen: set[int] = set()
            keep = []
            for f in faces:
                if f["person"] is not None and f["person"] in seen:
                    continue
                if f["person"] is not None:
                    seen.add(f["person"])
                keep.append(f)
            faces = keep[:MAX_FACES]
            for f in faces:
                f["crop"] = fotos.faces.crop(f["id"])
        for f in faces:
            sug = fotos.faces.suggest(f["id"], 1) if not f["name"] else []
            f["sug"] = sug[0] if sug and sug[0][2] >= faces_mod.FLOOR else None
        return faces

    # ---------------------------------------------------------------- la foto con las caras
    def _faces_line(self, i: int, f: dict) -> str:
        # «Fulano ✓» con el nombre puesto; sin nombre, a quién se parece: «Fulano», «Fulano ?» o «Fulano ??»
        who = _special_text(f["name"]) or faces_mod.face_text(f["name"], f.get("sug")) or "sin nombre"
        return f"{'▸ ' if i == self._faces['sel'] else ''}{i + 1} · {who}"

    async def _faces_render(self, note: str = "") -> None:
        st = self._faces
        st["n"] += 1
        out = LOG_DIR / f"caras-{st['n'] % 2}.png"  # dos nombres: el panel vuelve a leer la imagen
        faces = st["faces"]
        try:
            if st["video"]:
                await asyncio.to_thread(facesview.render_crops, [f.get("crop") for f in faces], st["sel"], out)
            else:
                await asyncio.to_thread(facesview.render_photo, st["path"], [f["box"] for f in faces], st["sel"], out)
        except Exception:  # noqa: BLE001
            log.exception("Caras: no pude dibujar %s", st["path"])
            await self.menu_close()
            await self.overlay.toast("No se pudo mostrar la foto con las caras", 3000)
            return
        if self._menu_mode != "faces" or self._faces is not st:
            return
        lines = [self._faces_line(i, f) for i, f in enumerate(faces)]
        title = f"{'Caras de este video' if st['video'] else 'Caras de esta foto'} ({len(faces)})"
        await self.overlay.image(title, str(out), lines, status=note,
                                 hint="◀ ▶ o el número: elegir cara · OK ponerle nombre · Atrás volver", size=FACES_SIZE)
        self._menu_restart_timer()

    async def _faces_key(self, sub: str, rest: str = "") -> None:
        if self._menu_mode == "facename":
            await self._facename_key(sub, rest)
            return
        st = self._faces
        n = len(st["faces"])
        if sub in ("left", "right", "up", "down", "previous", "prev", "zoom_in", "zoom_out"):
            step = -1 if sub in ("left", "up", "previous", "prev", "zoom_out") else 1
            st["sel"] = (st["sel"] + step) % n
            await self._faces_render()
        elif sub == "pick" and rest.isdigit() and 1 <= int(rest) <= n:
            st["sel"] = int(rest) - 1
            await self._faces_render()
        elif sub == "ok":
            await self._facename_open()
        elif sub in ("back", "close", "", "next", "toggle"):
            await self.menu_close()
        else:
            self._menu_restart_timer()

    # ---------------------------------------------------------------- ponerle nombre a una cara
    async def _facename_open(self) -> None:
        st = self._faces
        face = st["faces"][st["sel"]]
        fotos = self.activities["fotos"]
        # Las más parecidas tardan unos segundos en la Pi (después de poner un nombre se vuelven a leer todas las
        # caras con nombre): la ruedita, para que se vea que no se colgó.
        await self.overlay.busy("Buscando a quién se parece…")
        st["sugs"] = await asyncio.to_thread(fotos.faces.suggest, face["id"], SUGGEST_N + 1)
        st["people"] = await asyncio.to_thread(fotos.faces.people)
        st["text"], st["t9"], st["pick"] = "", T9(), 0
        self._menu_mode = "facename"
        await self._facename_render()

    def _facename_items(self) -> list[dict]:
        st = self._faces
        face = st["faces"][st["sel"]]
        fotos = self.activities["fotos"]
        text = st["text"].strip()
        icon = "personas.svg"
        items: list[dict] = []

        def row(name: str, sub: str, **kw) -> None:
            items.append({"kind": "play", "path": "", "name": name, "sub": sub, "icon": icon, "enabled": True,
                          "current": False, **kw})
        named = face["name"] and face["name"] not in faces_mod.SPECIAL
        faces_of = {p["id"]: p.get("face") for p in st["people"]}

        def pic(pid: int) -> str:   # la cara de esa persona, de icono
            return fotos.faces.portrait_file(faces_of.get(pid)) or icon
        if text:
            want = faces_mod.fold(text)
            hits = [p for p in st["people"] if want in faces_mod.fold(p["name"])]
            hits.sort(key=lambda p: (not faces_mod.fold(p["name"]).startswith(want), -p["files"]))
            for p in hits[:8]:
                row(p["name"], f"Está en {p['files']:,} fotos y videos".replace(",", "."), person=p["id"],
                    pname=p["name"], icon=pic(p["id"]))
            if not any(faces_mod.fold(p["name"]) == want for p in hits):
                row(f"＋ Nueva persona: {_nice_name(text)}", "Crear esta persona y ponérselo a la cara", new=_nice_name(text))
        else:
            # (con nombre: primero cambiarlo, por si está mal; ver sus fotos va abajo)
            for pid, name, score in st.get("sugs") or []:
                if pid == face["person"]:
                    continue
                row(name, f"Se parece {_score(score)}", person=pid, pname=name, icon=pic(pid))
                if sum(1 for it in items if it.get("person")) >= SUGGEST_N:
                    break
            if face.get("sug") and not face["name"]:   # la que se ve al lado de la foto («Fulano ?»)
                pid, name, _s = face["sug"]
                row(f"No es {name}", "No se la vuelve a sugerir para esta cara", notthis=pid, pname=name)
            row("Otra persona…", "Escribí el nombre con los números (2 = a b c…) o el teclado", typing_hint=True)
            if named:
                row(f"No es {face['name']}", "Le saca el nombre y no se lo vuelve a sugerir para esta cara",
                    notthis=face["person"], pname=face["name"])
        if face["name"] != faces_mod.IGNORE:
            row("No es nadie conocido", "Una persona desconocida", ignore=True)
        if face["name"] != faces_mod.NOT_FACE:
            row("No es una cara", "Un error: una mancha, un dibujo, un cuadro… (no cuenta como «otra cara»)",
                notface=True)
        if face["name"]:
            row("Sacar el nombre", "Queda sin nombre", unname=True)
        if named and not text:
            row(f"▶ Ver las fotos de {face['name']}", "Con lo demás que se estaba mirando", see=True)
            if fotos.faces.portraits().get(face["person"]) != face["id"]:
                row(f"Mostrar a {face['name']} con esta cara", "En la lista de personas y en el celular",
                    portrait=True)
        if fotos.faces.can_undo():
            row("Deshacer lo último", "Vuelve atrás el último nombre puesto (acá o en el celular)", undo=True)
        return items

    async def _facename_render(self, note: str = "") -> None:
        st = self._faces
        face = st["faces"][st["sel"]]
        self._menu_items = self._facename_items()
        st["pick"] = max(0, min(st["pick"], len(self._menu_items) - 1))
        self._menu_sel = st["pick"]
        now = _special_text(face["name"]) or face["name"] or "sin nombre"
        title = f"Cara {st['sel'] + 1} ({now}) · nombre: {st['text']}▏"
        hint = note or ("▲ ▼ elegir · OK listo · números o teclado escribir · Rojo o ◀ borrar · Amarillo borrar todo"
                        " · Atrás volver")
        await self.overlay.show(self._menu_items, st["pick"], title=title, hint=hint, numbers=False, typing=True)
        self._menu_restart_timer()

    async def faces_char(self, ch: str) -> None:
        """Una letra escrita con el teclado de la Pi en el nombre («\\b» borra una)."""
        st = self._faces
        st["text"] = st["text"][:-1] if ch == "\b" else (st["text"] + ch)[:60]
        st["t9"].reset()
        st["pick"] = 0
        await self._facename_render()

    async def _facename_key(self, sub: str, rest: str = "") -> None:
        st = self._faces
        if sub == "pick" and rest.isdigit():
            ch, replace, _letters, _i = st["t9"].press(rest)
            if ch:
                st["text"] = (st["text"][:-1] + ch if replace and st["text"] else st["text"] + ch)[:60]
                st["pick"] = 0
            await self._facename_render()
        elif sub in ("delete", "left") and st["text"]:
            st["text"] = st["text"][:-1]
            st["t9"].reset()
            st["pick"] = 0
            await self._facename_render()
        elif sub == "options":
            st["text"] = ""
            st["t9"].reset()
            await self._facename_render()
        elif sub in ("zoom_in", "zoom_out"):
            await self._menu_page(sub)
            st["pick"] = self._menu_sel
        elif sub in ("up", "previous", "prev", "down"):
            st["pick"] = max(0, min(len(self._menu_items) - 1, st["pick"] + (1 if sub == "down" else -1)))
            self._menu_sel = st["pick"]
            await self.overlay.select(st["pick"])
            self._menu_restart_timer()
        elif sub == "ok":
            item = self._menu_items[st["pick"]] if self._menu_items else {}
            await self._facename_do(item)
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "left", "", "next", "toggle"):
            self._menu_mode = "faces"
            await self._faces_render()
        else:
            self._menu_restart_timer()

    async def _facename_do(self, item: dict) -> None:
        st = self._faces
        face = st["faces"][st["sel"]]
        db = self.activities["fotos"].faces
        if item.get("typing_hint"):
            await self._facename_render("Escribí el nombre con los números (2 = a b c, 3 = d e f…) o con el teclado")
            return
        if item.get("see"):
            flt = st["base"].replace(people=(face["person"],), who=face["name"])
            log.info("Caras: las fotos de esta persona")
            await self._fotos_reopen(str(st["root"]), flt.mode(), f"Abriendo las fotos de {face['name']}…")
            return
        if item.get("notthis"):
            await asyncio.to_thread(db.not_this, face["id"], item["notthis"])
            note = f"Cara {st['sel'] + 1}: no es {item['pname']}"
        elif item.get("portrait"):
            ok = await asyncio.to_thread(db.set_portrait, face["person"], face["id"])
            note = f"{face['name']} se muestra con esta cara" if ok else "No se pudo cambiar la cara"
        elif item.get("person"):
            await asyncio.to_thread(db.name_id, [face["id"]], item["person"])
            note = f"Cara {st['sel'] + 1}: {item['pname']}"
        elif item.get("new"):
            await asyncio.to_thread(db.name, [face["id"]], item["new"])
            note = f"Cara {st['sel'] + 1}: {item['new']} (persona nueva)"
        elif item.get("ignore"):
            await asyncio.to_thread(db.ignore, [face["id"]])
            note = f"Cara {st['sel'] + 1}: nadie conocido"
        elif item.get("notface"):
            await asyncio.to_thread(db.not_face, [face["id"]])
            note = f"Cara {st['sel'] + 1}: no es una cara"
        elif item.get("unname"):
            await asyncio.to_thread(db.unname, [face["id"]])
            note = f"Cara {st['sel'] + 1}: sin nombre"
        elif item.get("undo"):
            n = await asyncio.to_thread(db.undo)
            note = "Se deshizo lo último" if n else "No hay nada para deshacer"
        else:
            self._menu_restart_timer()
            return
        log.info("Caras: %s", note)
        fotos = self.activities["fotos"]
        await self.overlay.busy(f"{note}…")   # (volver a dibujar las caras con lo nuevo también tarda un poco)
        faces = await asyncio.to_thread(self._faces_load, fotos, st["path"], st["video"])
        if self._faces is not st or self._menu_mode != "facename":
            return
        if not faces:
            await self.menu_close()
            await self.overlay.toast(note, 2500)
            return
        st["faces"] = faces
        # la siguiente sin nombre (si queda alguna), si no la misma
        after = [i for i in list(range(st["sel"] + 1, len(faces))) + list(range(0, st["sel"])) if not faces[i]["name"]]
        st["sel"] = (after[0] if after and not item.get("undo") and not item.get("notthis")   # «no es»: la misma,
                     else min(st["sel"], len(faces) - 1))                                  # con la sugerencia nueva
        self._menu_mode = "faces"
        await self._faces_render(note)

