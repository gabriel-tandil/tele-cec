"""Las caras de una foto en la TV (9 mientras se mira): la foto con un recuadro numerado en cada cara, o, en un
video, los recortes de las caras de sus cuadros. La elegida va resaltada (amarilla y más gruesa).

Las cajas de la base de caras están en píxeles de la foto girada según EXIF y achicada a 1600 de lado mayor
(ver faces.py): acá se abre igual, así coinciden.
"""

from __future__ import annotations

import io
from pathlib import Path

from .photomap import _font

SIDE = 1600              # como el indexador de caras
OUT_MAX = (1100, 700)    # la imagen que va al panel (se achica para que entre)
CROP_PX = 180            # cada recorte de un video, en la tira
CROPS_PER_ROW = 5
YELLOW, WHITE, DARK = (255, 214, 0), (255, 255, 255), (20, 20, 20)


def open_photo(path: str):
    """La foto como la ve el indexador de caras: girada según EXIF y con 1600 de lado mayor como mucho."""
    from PIL import Image, ImageOps  # noqa: PLC0415
    try:
        import pillow_heif  # noqa: PLC0415
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(path) as im:
        im.draft("RGB", (SIDE, SIDE))
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((SIDE, SIDE))
        return im


def _label(draw, xy: tuple[float, float], text: str, on: bool, px: int) -> None:
    """El número de una cara, en un cartelito arriba a la izquierda del recuadro."""
    font = _font(px)
    x, y = xy
    box = draw.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0] + px // 2, box[3] - box[1] + px // 3
    y = max(0, y - h)
    draw.rectangle([x, y, x + w, y + h], fill=YELLOW if on else WHITE)
    draw.text((x + px // 4 - box[0], y + px // 6 - box[1]), text, fill=DARK, font=font)


def render_photo(path: str, boxes: list[tuple[float, float, float, float]], sel: int, out: Path) -> Path:
    """La foto con los recuadros numerados (1, 2, 3…, en el orden de boxes); la de sel resaltada."""
    from PIL import ImageDraw  # noqa: PLC0415
    im = open_photo(path)
    f = min(OUT_MAX[0] / im.width, OUT_MAX[1] / im.height, 1.0)
    if f < 1:
        im = im.resize((max(1, round(im.width * f)), max(1, round(im.height * f))))
    draw = ImageDraw.Draw(im)
    px = max(16, round(min(im.size) * 0.045))
    order = [i for i in range(len(boxes)) if i != sel] + ([sel] if 0 <= sel < len(boxes) else [])
    for i in order:  # la elegida al final: queda encima de las otras
        x1, y1, x2, y2 = (v * f for v in boxes[i])
        on = i == sel
        width = max(3, round(px * (0.28 if on else 0.14)))
        draw.rectangle([x1, y1, x2, y2], outline=DARK, width=width + 2)
        draw.rectangle([x1, y1, x2, y2], outline=YELLOW if on else WHITE, width=width)
        _label(draw, (x1, y1), str(i + 1), on, px)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out, "PNG")
    return out


def render_crops(crops: list[bytes | None], sel: int, out: Path) -> Path:
    """Una tira con los recortes de las caras (los de un video), numerados; el de sel resaltado."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    n = max(1, len(crops))
    cols = min(CROPS_PER_ROW, n)
    rows = (n + cols - 1) // cols
    gap = 16
    im = Image.new("RGB", (cols * (CROP_PX + gap) + gap, rows * (CROP_PX + gap) + gap), (30, 30, 30))
    draw = ImageDraw.Draw(im)
    px = 26
    for i, data in enumerate(crops):
        x = gap + (i % cols) * (CROP_PX + gap)
        y = gap + (i // cols) * (CROP_PX + gap)
        try:
            with Image.open(io.BytesIO(data or b"")) as c:
                im.paste(c.convert("RGB").resize((CROP_PX, CROP_PX)), (x, y))
        except Exception:  # noqa: BLE001  (un recorte roto: el lugar queda vacío)
            draw.rectangle([x, y, x + CROP_PX, y + CROP_PX], fill=(60, 60, 60))
        on = i == sel
        draw.rectangle([x - 4, y - 4, x + CROP_PX + 4, y + CROP_PX + 4], outline=YELLOW if on else (90, 90, 90),
                       width=6 if on else 2)
        _label(draw, (x, y + px + 10), str(i + 1), on, px)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out, "PNG")
    return out
