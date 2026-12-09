"""Approximate page previews (PNG) so an AI assistant can look at a page.

This is a preview, not a print-accurate render: photos are drawn with their crop (cutout), text is
drawn as plain text in a generic font, and CEWE backgrounds/clipart are shown as placeholders.
"""
from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .book import Book, MCP_ID_ATTR, _f, is_photo_area, is_text_area

try:  # HEIC support if available
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:  # pragma: no cover
    pass


@lru_cache(maxsize=64)
def _load_image(path: str, max_side: int) -> Optional[Image.Image]:
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im = im.convert("RGB")
            full = im.size
            im.thumbnail((max_side, max_side))
            im.info["full_size"] = full
            return im
    except Exception:
        return None


def _font(size_px: int):
    for name in ("arial.ttf", "DejaVuSans.ttf", "Arial.ttf", "LiberationSans-Regular.ttf"):
        try:
            return ImageFont.truetype(name, max(8, size_px))
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap(draw, text, font, width):
    lines = []
    for para in text.split("\n"):
        words, cur = para.split(" "), ""
        for w in words:
            trial = (cur + " " + w).strip()
            if draw.textlength(trial, font=font) <= width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
    return lines


def _background_color(book: Book, g) -> tuple:
    # Colour backgrounds are stored as <background ... color="#ffRRGGBB"> in some versions.
    for bg in g.elem.findall("background"):
        col = bg.get("color") or bg.get("backgroundColor")
        if col and col.startswith("#") and len(col) in (7, 9):
            h = col[-6:]
            return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    return (255, 255, 255)


def render_page(book: Book, page, width_px: int = 1000, show_labels: bool = True,
                spread: bool = False) -> bytes:
    g = book.geom(page)
    if spread and not book.single_page_mode:
        x0, page_w = 0.0, g.half * 2
        gs = [book.geom(g.left_owner), book.geom(g.right_owner)]
    else:
        x0, page_w = g.origin_left, g.width
        gs = [g]
    s = width_px / page_w
    h_px = max(1, int(round(g.height * s)))
    canvas = Image.new("RGB", (width_px, h_px), _background_color(book, g))
    draw = ImageDraw.Draw(canvas)

    areas = []
    for gg in gs:
        areas += book._areas_of(gg)
    areas.sort(key=lambda a: _f(a.find("position").get("zposition"), 0))

    label_font = _font(max(12, width_px // 60))
    for a in areas:
        pos = a.find("position")
        l = (_f(pos.get("left")) - x0) * s
        t = _f(pos.get("top")) * s
        w = _f(pos.get("width")) * s
        h = _f(pos.get("height")) * s
        box = [int(l), int(t), int(l + w), int(t + h)]
        img_el = a.find("image")
        if is_photo_area(a):
            fn = img_el.get("filename") or ""
            path = book.image_path(fn) if fn else None
            im = _load_image(str(path), 2400) if path else None
            if im is not None and w >= 1 and h >= 1:
                full_w, full_h = im.info.get("full_size", im.size)
                cut = img_el.find("cutout")
                scale = _f(cut.get("scale"), 0) if cut is not None else 0
                cl = _f(cut.get("left"), 0) if cut is not None else 0
                ct = _f(cut.get("top"), 0) if cut is not None else 0
                if scale <= 0:
                    scale = max(_f(pos.get("width")) / full_w, _f(pos.get("height")) / full_h)
                # Image drawn at (cl, ct) relative to area, size full*scale (MCF units)
                img_w_px = full_w * scale * s
                img_h_px = full_h * scale * s
                scaled = im.resize((max(1, int(img_w_px)), max(1, int(img_h_px))))
                tile = Image.new("RGB", (max(1, int(w)), max(1, int(h))), (230, 230, 230))
                tile.paste(scaled, (int(cl * s), int(ct * s)))
                rot = _f(pos.get("rotation"))
                if abs(rot) > 0.01:
                    tile = tile.rotate(-rot, expand=False)
                canvas.paste(tile, (box[0], box[1]))
            else:
                draw.rectangle(box, fill=(210, 210, 210), outline=(150, 150, 150))
                draw.line([box[0], box[1], box[2], box[3]], fill=(160, 160, 160))
                draw.line([box[0], box[3], box[2], box[1]], fill=(160, 160, 160))
        elif is_text_area(a):
            from .book import plain_text
            from cewe_layout.mcf_io.mcf_parser import _parseTextArea
            info = _parseTextArea(a, 0, 0, 0, 0, 0, g.ui)
            text = plain_text(info.get("raw_html", ""))
            size_px = int(info.get("font_size", 12) * 0.3528 * 10 * s)
            font = _font(size_px)
            draw.rectangle(box, outline=(120, 160, 220))
            fg = info.get("foreground_color") or "#000000"
            try:
                color = tuple(int(fg[i:i + 2], 16) for i in (1, 3, 5))
            except Exception:
                color = (0, 0, 0)
            y = box[1] + 2
            for line in _wrap(draw, text, font, max(10, w - 4)):
                lw = draw.textlength(line, font=font)
                x = box[0] + 2
                if info.get("h_align") == "center":
                    x = box[0] + (w - lw) / 2
                elif info.get("h_align") == "right":
                    x = box[2] - lw - 2
                if y + size_px > box[3] + size_px:
                    break
                draw.text((x, y), line, fill=color, font=font)
                y += int(size_px * 1.2)
        else:
            draw.rectangle(box, outline=(200, 120, 200))
        if show_labels:
            lab = a.get(MCP_ID_ATTR) or ""
            tb = draw.textbbox((box[0] + 3, box[1] + 3), lab, font=label_font)
            draw.rectangle([tb[0] - 2, tb[1] - 2, tb[2] + 2, tb[3] + 2], fill=(255, 255, 0))
            draw.text((box[0] + 3, box[1] + 3), lab, fill=(0, 0, 0), font=label_font)

    if spread and not book.single_page_mode:
        draw.line([width_px // 2, 0, width_px // 2, h_px], fill=(255, 0, 0), width=1)
    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
