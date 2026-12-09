"""Avisos, en la TV: el registro por importancia y por tema (ver system/avisos.py).

Desde el menú principal («Avisos», con cuántos importantes hay sin ver). Arriba, dos filas para elegir con ◀ ▶ (u OK):

  Importancia: solo los importantes        (importantes · con los normales · con el detalle)
  Tema: todos                              (los que hay con lo elegido, del que más tiene al que menos)

y abajo los avisos, del más nuevo al más viejo (OK en uno lo muestra entero). Atrás vuelve al menú.
"""

from __future__ import annotations

import asyncio
import logging
import time

from ..system import avisos as avisos_mod

log = logging.getLogger("tele")

AVISOS_HINT = "▲ ▼ mover · ◀ ▶ cambiar la importancia o el tema · OK ver entero · Atrás volver"
LEVEL_NAMES = {"importante": "solo los importantes", "normal": "importantes y normales",
               "detalle": "todos, con el detalle"}
TV_MAX = 150
ICONS = {"importante": "avisos.svg", "normal": "ayuda.svg", "detalle": "ayuda.svg"}


def menu_row() -> dict:
    """La fila «Avisos» del menú principal."""
    store = avisos_mod.avisos()
    new = store.unseen()
    last = store.last_important()
    sub = (f"{avisos_mod.when_text(last['t'])} · {last['msg']}" if last else "Lo que pasó: fotos y caras al día, errores…")
    return {"id": "_avisos", "name": "Avisos", "icon": "avisos.svg", "sub": sub, "enabled": True, "current": False,
            **({"badge": f"{new} nuevo{'s' if new != 1 else ''}"} if new else {})}


class AvisosMenuMixin:
    async def avisos_open(self, level: str = "importante", topic: str = "") -> None:
        first = self._menu_mode != "avisos"
        if first:
            self._avisos = {"level": level, "topic": topic, "seen": await asyncio.to_thread(avisos_mod.avisos().seen)}
            await asyncio.to_thread(avisos_mod.avisos().mark_seen)
        st = self._avisos
        st["level"], st["topic"] = level, topic
        data = await asyncio.to_thread(avisos_mod.avisos().query, level, topic, TV_MAX)
        st["topics"] = [""] + [t["tema"] for t in data["temas"]]
        if topic and topic not in st["topics"]:
            st["topics"].append(topic)
        now = time.time()
        items = [
            {"id": "_lvl", "name": "Importancia: " + LEVEL_NAMES[level], "icon": "avisos.svg", "enabled": True,
             "current": False, "sub": "◀ ▶ elegir"},
            {"id": "_topic", "name": "Tema: " + (topic or "todos"), "icon": "buscar.svg", "enabled": True,
             "current": False, "sub": "◀ ▶ elegir · " + ", ".join(t["tema"] for t in data["temas"][:6])},
        ]
        for a in data["items"]:
            new = a["lvl"] == "importante" and a["t"] > st["seen"]
            items.append({"id": "_aviso", "name": a["msg"], "sub": f"{avisos_mod.when_text(a['t'], now)} · {a['tema']}",
                          "icon": ICONS[a["lvl"]], "enabled": True, "current": False, "aviso": a,
                          **({"badge": "nuevo"} if new else {})})
        if not data["items"]:
            items.append({"id": "_none", "name": "No hay avisos con lo elegido", "icon": "ayuda.svg", "enabled": False,
                          "current": False, "sub": ""})
        sel = self._menu_sel if not first and self._menu_sel < 2 else 0
        self._menu_mode, self._menu_open = "avisos", True
        self._menu_items, self._menu_sel = items, sel
        title = f"Avisos · {data['total']}" if data["total"] <= TV_MAX else f"Avisos · los {TV_MAX} más nuevos de {data['total']}"
        await self.overlay.show(items, sel, title=title, hint=AVISOS_HINT, numbers=False)
        self._menu_restart_timer()

    async def _avisos_key(self, sub: str, rest: str = "") -> None:
        st = self._avisos
        items = self._menu_items
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        step = {"left": -1, "right": 1, "ok": 1}.get(sub, 0)
        if step and item.get("id") == "_lvl":
            levels = avisos_mod.LEVELS
            await self.avisos_open(levels[(levels.index(st["level"]) + step) % len(levels)], st["topic"])
        elif step and item.get("id") == "_topic":
            ts = st["topics"]
            i = ts.index(st["topic"]) if st["topic"] in ts else 0
            await self.avisos_open(st["level"], ts[(i + step) % len(ts)])
        elif sub == "ok" and item.get("aviso"):
            a = item["aviso"]
            await self.overlay.toast(f"{avisos_mod.when_text(a['t'])} · {a['msg']}", 8000)
            self._menu_restart_timer()
        elif sub in ("up", "previous", "prev", "down"):
            if items:
                self._menu_sel = max(0, min(len(items) - 1, self._menu_sel + (1 if sub == "down" else -1)))
                await self.overlay.select(self._menu_sel)
            self._menu_restart_timer()
        elif sub in ("zoom_in", "zoom_out"):
            await self._menu_page(sub)
        elif sub == "close":
            await self.menu_close()
        elif sub in ("back", "", "next", "toggle", "left"):
            await self.menu_open(group=None, select_id="_avisos")
        else:
            self._menu_restart_timer()
