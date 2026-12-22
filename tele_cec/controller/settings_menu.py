"""Configuración, en la TV: las opciones elegidas de settings.py.

Para mantenimiento: se abre con Rojo desde el menú principal o la Ayuda.

  Archivo completo: ~/.config/tele-cec/config.toml     (OK: dónde está y dónde se guarda lo de acá)
  ↻ Reiniciar para aplicar: Reposo automático          (solo si hay alguna así cambiada)
  Fotos · Segundos por foto                 8 s        (◀ ▶ cambian; OK: la siguiente, o sí/no)
  …

Rojo saca el cambio de la fila (vuelve lo del archivo). Atrás vuelve a donde se abrió.
"""

from __future__ import annotations

import asyncio
import logging

from .. import settings as settings_mod

log = logging.getLogger("tele")

SETTINGS_HINT = "▲ ▼ mover · ◀ ▶ cambiar · Rojo sacar el cambio · Atrás volver"


class SettingsMenuMixin:
    async def settings_open(self, key: str = "") -> None:
        if self._menu_mode != "settings":
            self._maint_from = self._menu_mode
        data = await asyncio.to_thread(settings_mod.listing, self.cfg)
        home = self._short_path(data["file"])
        items: list[dict] = [{
            "id": "_file", "icon": "ayuda.svg", "enabled": True, "current": False,
            "name": "Archivo completo: " + home,
            "sub": ("Con todas las opciones" if data["file_exists"] else "Todavía no existe")
                   + " · lo de acá se guarda aparte y tiene prioridad · OK más detalle",
            "detail": data}]
        if data["restart"]:
            items.append({"id": "_restart", "icon": "ayuda.svg", "enabled": True, "current": False,
                          "name": "↻ Reiniciar para aplicar", "sub": ", ".join(data["restart"]) + " · OK reiniciar"})
        for it in data["items"]:
            note = ("Se aplica al reiniciar · " if it["pending"] else "") + (
                f"Cambiado acá ({'en el archivo' if it['base_from'] == 'archivo' else 'por defecto'}: {it['base']}) · "
                if it["source"] == "aquí" else "")
            items.append({"id": "_set", "key": it["key"], "icon": "ayuda.svg", "enabled": True, "current": False,
                          "name": f"{it['group']} · {it['name']}", "sub": note + it["help"], "badge": it["text"],
                          "setting": it, "key_dots": True})
        sel = next((i for i, x in enumerate(items) if key and x.get("key") == key), None)
        if sel is None:
            sel = min(self._menu_sel, len(items) - 1) if self._menu_mode == "settings" else 0
        self._menu_mode, self._menu_open = "settings", True
        self._menu_items, self._menu_sel = items, sel
        await self.overlay.show(items, sel, title="Configuración", hint=SETTINGS_HINT, numbers=False)
        self._menu_restart_timer()

    @staticmethod
    def _short_path(p: str) -> str:
        import os  # noqa: PLC0415
        home = os.path.expanduser("~")
        return "~" + p[len(home):] if p.startswith(home + "/") else p

    async def _settings_change(self, item: dict, step: int, clear: bool = False) -> None:
        it = item["setting"]
        if clear:
            if it["source"] != "aquí":
                await self.overlay.toast("No está cambiado desde acá", 2500)
                self._menu_restart_timer()
                return
            r = await asyncio.to_thread(settings_mod.change, self, it["key"], None, True)
        elif it["choices"] is None:
            r = await asyncio.to_thread(settings_mod.change, self, it["key"], not it["value"])
        else:
            vals = [c["value"] for c in it["choices"]]
            i = vals.index(it["value"]) if it["value"] in vals else 0
            if not (0 <= i + step < len(vals)):   # en los extremos no da la vuelta (salvo con OK)
                if step != 2:
                    self._menu_restart_timer()
                    return
            nxt = vals[(i + 1) % len(vals)] if step == 2 else vals[i + step]
            r = await asyncio.to_thread(settings_mod.change, self, it["key"], nxt)
        await self.settings_open(it["key"])
        await self.overlay.toast(r["message"], 2500)

    async def _settings_key(self, sub: str, rest: str = "") -> None:
        items = self._menu_items
        item = items[self._menu_sel] if 0 <= self._menu_sel < len(items) else {}
        if item.get("id") == "_set" and sub in ("left", "right", "ok"):
            await self._settings_change(item, {"left": -1, "right": 1, "ok": 2}[sub])
        elif item.get("id") == "_set" and sub == "delete":
            await self._settings_change(item, 0, clear=True)
        elif item.get("id") == "_file" and sub == "ok":
            d = item["detail"]
            await self.overlay.toast(f"Archivo completo: {d['file']} · lo cambiado acá: {d['mine']} · todas las "
                                     f"opciones explicadas: {d['defaults']}", 10000)
            self._menu_restart_timer()
        elif item.get("id") == "_restart" and sub == "ok":
            await self.overlay.toast("Reiniciando… (unos segundos)", 5000)
            await asyncio.to_thread(settings_mod.restart_service)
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
            await self._maint_back()
        else:
            self._menu_restart_timer()
