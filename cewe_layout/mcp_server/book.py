"""In-memory editable model of a CEWE photo book, built on the existing QLayout parser/writer code.

The XML tree is edited in place with lxml so that everything we do not deliberately change
(CEWE settings, crops, colours, fonts, decorations, unknown elements) is preserved.

Coordinates exposed to callers are millimetres relative to the top-left corner of the logical
page (so x=0 is the left edge of a right-hand page as well). Internally the .mcf stores 0.1 mm
units relative to the two-page spread.
"""
from __future__ import annotations

import copy
import html as html_lib
import logging
import random
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from lxml import etree

from cewe_layout.mcf_io.mcf_parser import (
    is_canvas_format, is_calendar_format, _parseImageArea, _parseTextArea,
)
from cewe_layout.mcf_io.mcf_layout_change import _calculate_cutout, _getXmlPageForUiPage
from cewe_layout.utils.page_utils import determine_page_owner_of_area
from cewe_layout.utils.gap_utils import make_uniform_edge_gap
from cewe_layout.utils.photo_utils import resolve_photo_path, get_image_dimensions

from . import project_io
from .project_io import ProjectLocation, FORMAT_MCFX

logger = logging.getLogger(__name__)

MCP_ID_ATTR = "mcp_id"      # temporary in-memory attribute; always stripped before saving
UNITS_PER_MM = 10.0
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".bmp", ".webp"}
MAX_UNDO = 30

ALGORITHMS = {
    "fan": "Genetic algorithm (Fan) - best for new layouts with weights",
    "collage": "Collage generator (Wu & Aizawa) - fast, content preserving",
    "gridify": "Snap an existing layout to a regular grid",
    "gap_perfecter": "Make gaps in an almost-good layout exactly equal",
    "long_gap_perfecter": "Straighten long lines in an almost-good layout",
    "tree_builder": "Rebuild an existing layout as a slicing tree",
}


# CEWE "system" areas: smart-layout containers and spine elements. They are kept exactly as they are:
# never listed as editable items, never moved by layouts, never removed by clear_page.
SYSTEM_AREATYPES = {"smartlayoutarea", "spinelogoarea", "spinetextarea"}


def is_system_area(area) -> bool:
    return (area.get("areatype") or "") in SYSTEM_AREATYPES


def is_photo_area(area) -> bool:
    return not is_system_area(area) and area.find("image") is not None


def is_text_area(area) -> bool:
    return area.get("areatype") == "textarea"


class BookError(ValueError):
    """User-facing error (bad page id, unknown item, unsupported operation)."""


def plain_text(qt_html: str) -> str:
    """Plain text of CEWE/Qt rich text, keeping paragraph breaks."""
    if not qt_html:
        return ""
    body = re.search(r"<body[^>]*>(.*)</body>", qt_html, re.S)
    s = body.group(1) if body else qt_html
    s = re.sub(r"<br\s*/?>\s*</p\s*>", "</p>", s)
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"</p\s*>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_lib.unescape(s)
    lines = s.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return "\n".join(lines)


def mm(units: float) -> float:
    return round(float(units) / UNITS_PER_MM, 2)


def units(mm_value: float) -> float:
    return float(mm_value) * UNITS_PER_MM


def _f(value: Optional[str], default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    return float(str(value).replace(",", "."))


def _fmt(v: float) -> str:
    return f"{v:.2f}"


def parse_page_id(page: Any) -> Any:
    """Accept 'F'/'B'/'front'/'back' or an integer-like value."""
    if isinstance(page, int):
        return page
    s = str(page).strip().lower()
    if s in ("f", "front", "front cover", "cover"):
        return "F"
    if s in ("b", "back", "back cover"):
        return "B"
    try:
        return int(s)
    except ValueError:
        raise BookError(f"Unknown page id {page!r}. Use 'F', 'B' or a page number.")


@dataclass
class PageGeom:
    ui: Any
    elem: Any                 # primary <page> element holding the areas
    origin_left: float        # x offset of this logical page within the spread (MCF units)
    width: float              # logical page width (MCF units)
    height: float
    half: float               # boundary used for ownership
    left_owner: Any
    right_owner: Any
    is_cover: bool
    rotation: float


# -----------------------------------------------------------------------------------------------
# Qt rich text helpers (CEWE stores text as Qt "qrichtext" HTML)
# -----------------------------------------------------------------------------------------------

_HTML_HEAD = ('<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.0//EN" "http://www.w3.org/TR/REC-html40/strict.dtd">'
              '<html><head><meta name="qrichtext" content="1" /><meta charset="utf-8" />'
              '<style type="text/css">\np, li { white-space: pre-wrap; }\nhr { height: 1px; border-width: 0; }\n'
              'li.unchecked::marker { content: "\\2610"; }\nli.checked::marker { content: "\\2612"; }\n'
              '</style></head>')
_P_STYLE = ("margin-top:0px; margin-bottom:0px; margin-left:0px; margin-right:0px; "
            "-qt-block-indent:0; text-indent:0px;")


def build_qt_html(text: str, font_family: str = "CEWE Head", font_size_pt: float = 12,
                  color: Optional[str] = None, align: str = "left", bold: bool = False,
                  italic: bool = False, body_style: Optional[str] = None,
                  p_style: Optional[str] = None, span_style: Optional[str] = None) -> str:
    if body_style is None:
        body_style = (f" font-family:'{font_family}'; font-size:{font_size_pt:g}pt; "
                      f"font-weight:{700 if bold else 400}; font-style:{'italic' if italic else 'normal'};")
    if span_style is None:
        parts = [f"font-family:'{font_family}'", f"font-size:{font_size_pt:g}pt"]
        if bold:
            parts.append("font-weight:700")
        if italic:
            parts.append("font-style:italic")
        if color:
            parts.append(f"color:{color}")
        span_style = " " + "; ".join(parts) + ";"
    p_style = p_style or _P_STYLE
    align_attr = "" if align in (None, "left") else f' align="{"center" if align == "center" else "right" if align == "right" else "justify"}"'
    paras = []
    for line in text.split("\n"):
        if line == "":
            paras.append(f'<p{align_attr} style="-qt-paragraph-type:empty; {p_style}"><br /></p>')
        else:
            paras.append(f'<p{align_attr} style="{p_style}"><span style="{span_style}">'
                         f'{html_lib.escape(line, quote=False)}</span></p>')
    return f'{_HTML_HEAD}<body style="{body_style}">' + "".join(paras) + "</body></html>"


def rewrite_qt_html(old_html: str, text: Optional[str] = None, font_size_pt: Optional[float] = None,
                    color: Optional[str] = None, align: Optional[str] = None) -> str:
    """Change text/size/colour/alignment while keeping the existing styling where possible."""
    body_m = re.search(r'<body([^>]*)>', old_html or "")
    body_style = None
    if body_m:
        sm = re.search(r'style="([^"]*)"', body_m.group(1))
        body_style = sm.group(1) if sm else None
    p_m = re.search(r'<p([^>]*)>', old_html or "")
    old_align = "left"
    p_style = None
    if p_m:
        am = re.search(r'align="([^"]*)"', p_m.group(1))
        if am:
            old_align = am.group(1)
        sm = re.search(r'style="([^"]*)"', p_m.group(1))
        if sm:
            p_style = sm.group(1).replace("-qt-paragraph-type:empty;", "").strip()
    span_m = re.search(r'<span style="([^"]*)"', old_html or "")
    span_style = span_m.group(1) if span_m else None
    if text is None:
        text = plain_text(old_html or "")
    if font_size_pt is not None:
        repl = f"font-size:{font_size_pt:g}pt"
        if body_style:
            body_style = re.sub(r"font-size:\s*[\d.]+pt", repl, body_style)
        if span_style:
            if "font-size" in span_style:
                span_style = re.sub(r"font-size:\s*[\d.]+pt", repl, span_style)
            else:
                span_style = span_style.rstrip("; ") + f"; {repl};"
        else:
            span_style = f" {repl};"
    if color is not None:
        if span_style and "color:" in span_style:
            span_style = re.sub(r"(?<![-\w])color:\s*#[0-9a-fA-F]{6}", f"color:{color}", span_style)
        else:
            span_style = (span_style or "").rstrip("; ") + f"; color:{color};"
    if body_style is None:
        body_style = " font-family:'CEWE Head'; font-size:12pt; font-weight:400; font-style:normal;"
    if span_style is None:
        span_style = ""
    return build_qt_html(text, align=align or old_align, body_style=body_style, p_style=p_style,
                         span_style=span_style)


# -----------------------------------------------------------------------------------------------
# The book
# -----------------------------------------------------------------------------------------------

class Book:
    def __init__(self, loc: ProjectLocation):
        self.loc = loc
        parser = etree.XMLParser(remove_blank_text=False, huge_tree=True)
        with open(loc.mcf_path, "rb") as fh:
            head = fh.read(4096)
        self.crlf = b"\r\n" in head
        self.tree = etree.parse(str(loc.mcf_path), parser)
        self.root = self.tree.getroot()
        if self.root.tag != "fotobook":
            raise BookError(f"{loc.mcf_path} is not a CEWE project (root element <{self.root.tag}>)")
        self.canvas_mode = is_canvas_format(self.root)
        self.calendar_mode = is_calendar_format(self.root)
        self.single_page_mode = self.canvas_mode or self.calendar_mode
        self.imagedir = self.root.get("imagedir") or ""
        self.weights: dict[str, float] = {}       # item id -> preferred size (layout weight)
        self.file_weights: dict[str, float] = self._load_sidecar().get("photo_weights", {})
        self.dirty = False
        self._undo: list[bytes] = []
        self._next_id = 1
        self._assign_ids()

    # ------------------------------------------------------------------ sidecar (weights)
    @property
    def sidecar_path(self) -> Path:
        """Weights are kept next to the project (never inside it, so CEWE never sees them)."""
        pp = self.loc.project_path
        return pp.with_name(pp.name + ".cewe-mcp.json")

    def _load_sidecar(self) -> dict:
        import json
        candidates = [self.sidecar_path]
        if self.loc.is_copy:   # a fresh working copy inherits the original's weights
            src = self.loc.source_path
            candidates.append(src.with_name(src.name + ".cewe-mcp.json"))
        for c in candidates:
            try:
                return json.loads(c.read_text(encoding="utf-8"))
            except Exception:
                continue
        return {}

    def _save_sidecar(self):
        import json
        if self.file_weights:
            self.sidecar_path.write_text(json.dumps({"photo_weights": self.file_weights}, indent=1),
                                         encoding="utf-8")

    # ------------------------------------------------------------------ ids / snapshots
    def _assign_ids(self):
        used = []
        for area in self.root.iter("area"):
            aid = area.get(MCP_ID_ATTR)
            if aid:
                used.append(int(re.sub(r"\D", "", aid) or 0))
        self._next_id = max(used, default=0) + 1
        for area in self.root.iter("area"):
            if not area.get(MCP_ID_ATTR):
                area.set(MCP_ID_ATTR, self._new_id(area))

    def _new_id(self, area) -> str:
        t = area.get("areatype", "")
        prefix = "img" if area.find("image") is not None else "txt" if t == "textarea" else "obj"
        nid = f"{prefix}{self._next_id}"
        self._next_id += 1
        return nid

    def _snapshot(self):
        self._undo.append(etree.tostring(self.root))
        if len(self._undo) > MAX_UNDO:
            self._undo.pop(0)
        self.dirty = True

    def undo(self) -> int:
        if not self._undo:
            raise BookError("Nothing to undo")
        data = self._undo.pop()
        parser = etree.XMLParser(remove_blank_text=False, huge_tree=True)
        new_root = etree.fromstring(data, parser)
        self.tree._setroot(new_root)
        self.root = new_root
        self.dirty = True
        return len(self._undo)

    def serialize(self) -> bytes:
        """XML bytes for saving, without our temporary attributes."""
        clone = copy.deepcopy(self.root)
        for area in clone.iter("area"):
            if MCP_ID_ATTR in area.attrib:
                del area.attrib[MCP_ID_ATTR]
        enc = self.tree.docinfo.encoding or "UTF-8"
        body = etree.tostring(clone, encoding=enc, xml_declaration=False)
        decl = f'<?xml version="1.0" encoding="{enc}"?>\n'.encode(enc)
        out = decl + body
        if self.crlf:
            # XML parsing normalises CRLF to LF; CEWE writes CRLF, so restore it
            out = out.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n") + b"\r\n"
        return out

    # ------------------------------------------------------------------ pages
    def content_page_count(self) -> int:
        nums = []
        for p in self.root.findall(".//page"):
            try:
                n = int(p.get("pagenr", "0"))
            except ValueError:
                continue
            if n >= 1:
                nums.append(n)
        return max(nums, default=0)

    def has_covers(self) -> bool:
        return any(p.get("type") == "fullcover" for p in self.root.findall(".//page"))

    def page_ids(self) -> list:
        n = self.content_page_count()
        if self.single_page_mode:
            ids = list(range(1, n + 1))
            if any(p.get("type") == "calendarcoverfront" for p in self.root.findall(".//page")):
                ids = [0] + ids
            return ids
        ids: list = []
        if self.has_covers():
            ids.append("F")
        ids += list(range(0, n + 2))
        if self.has_covers():
            ids.append("B")
        return ids

    def page_label(self, ui) -> str:
        if ui == "F":
            return "front cover"
        if ui == "B":
            return "back cover"
        if self.single_page_mode:
            return f"page {ui}"
        if ui == 0:
            return "inside front cover"
        if ui == self.content_page_count() + 1:
            return "inside back cover"
        return f"page {ui}"

    def geom(self, page) -> PageGeom:
        ui = parse_page_id(page)
        if ui not in self.page_ids():
            raise BookError(f"Page {page!r} does not exist. Pages: {self._page_range_text()}")
        lookup = 1 if (ui == 0 and not self.single_page_mode) else ui
        elem, is_right, left_owner, right_owner = _getXmlPageForUiPage(self.root, lookup, self.single_page_mode)
        if elem is None:
            raise BookError(f"Could not locate page {ui} in the project XML")
        if ui == 0 and not self.single_page_mode:
            is_right = False
        bs = elem.find("./bundlesize")
        spread_w, spread_h = _f(bs.get("width")), _f(bs.get("height"))
        rotation = _f(elem.get("rotation"), 0.0)
        if rotation in (90.0, 270.0):
            spread_w, spread_h = spread_h, spread_w
        if self.single_page_mode:
            return PageGeom(ui, elem, 0.0, spread_w, spread_h, spread_w, left_owner, right_owner, False, rotation)
        half = spread_w / 2.0
        return PageGeom(ui, elem, half if is_right else 0.0, half, spread_h, half, left_owner, right_owner,
                        ui in ("F", "B"), rotation)

    def _page_range_text(self) -> str:
        ids = self.page_ids()
        nums = [i for i in ids if isinstance(i, int)]
        covers = [i for i in ids if not isinstance(i, int)]
        rng = f"{min(nums)}..{max(nums)}" if nums else "none"
        return f"{rng}" + (f" plus covers {', '.join(covers)}" if covers else "")

    def _areas_of(self, g: PageGeom, include_system: bool = False) -> list:
        out = []
        for area in g.elem.findall(".//area"):
            pos = area.find("position")
            if pos is None:
                continue
            if not include_system and is_system_area(area):
                continue
            owner = determine_page_owner_of_area(_f(pos.get("left")), g.half, g.left_owner, g.right_owner)
            if owner == g.ui:
                out.append(area)
        return out

    # ------------------------------------------------------------------ item lookup
    def find_item(self, item_id: str):
        for area in self.root.iter("area"):
            if area.get(MCP_ID_ATTR) == item_id:
                return area
        raise BookError(f"Unknown item id {item_id!r}. Call get_page to list item ids.")

    def page_of_item(self, area):
        page_elem = area
        while page_elem is not None and page_elem.tag != "page":
            page_elem = page_elem.getparent()
        for ui in self.page_ids():
            g = self.geom(ui)
            if g.elem is page_elem and area in self._areas_of(g):
                return g
        raise BookError("Item is not on any page")

    def image_path(self, filename: str) -> Optional[Path]:
        return resolve_photo_path(filename, self.loc.base_dir, self.imagedir)

    def image_dims(self, filename: str) -> Optional[tuple[int, int]]:
        p = self.image_path(filename)
        return get_image_dimensions(p) if p else None

    def describe_item(self, area, g: PageGeom) -> dict:
        pos = area.find("position")
        left, top = _f(pos.get("left")), _f(pos.get("top"))
        w, h = _f(pos.get("width")), _f(pos.get("height"))
        aid = area.get(MCP_ID_ATTR)
        d: dict[str, Any] = {
            "id": aid,
            "x_mm": mm(left - g.origin_left), "y_mm": mm(top),
            "width_mm": mm(w), "height_mm": mm(h),
            "rotation": _f(pos.get("rotation")),
            "z": int(_f(pos.get("zposition"), 0)),
        }
        image = area.find("image")
        if is_photo_area(area):
            fn = image.get("filename", "")
            d["type"] = "photo"
            d["filename"] = fn
            path = self.image_path(fn) if fn else None
            d["file_found"] = bool(path)
            if not fn:
                d["note"] = "empty photo placeholder"
            cut = image.find("cutout")
            if cut is not None:
                d["crop"] = {"left": _f(cut.get("left")), "top": _f(cut.get("top")), "scale": _f(cut.get("scale"), 0)}
            if aid in self.weights or fn in self.file_weights:
                d["weight"] = self.weights.get(aid, self.file_weights.get(fn))
        elif is_text_area(area):
            info = _parseTextArea(area, w, h, left, top, _f(pos.get("rotation")), g.ui)
            d["type"] = "text"
            d["text"] = plain_text(info.get("raw_html", ""))
            d["font_size_pt"] = info.get("font_size")
            d["align"] = info.get("h_align")
            if aid in self.weights:
                d["weight"] = self.weights[aid]
        else:
            d["type"] = area.get("areatype") or "other"
            d["note"] = "decoration/clipart; can be moved or removed but not otherwise edited"
        return d

    def page_info(self, page) -> dict:
        g = self.geom(page)
        items = [self.describe_item(a, g) for a in self._areas_of(g)]
        items.sort(key=lambda d: d["z"])
        return {
            "page": g.ui, "label": self.page_label(g.ui),
            "width_mm": mm(g.width), "height_mm": mm(g.height),
            "side": "single" if self.single_page_mode else ("right" if g.origin_left > 0 else "left"),
            "items": items,
        }

    def overview(self) -> dict:
        pages = []
        for ui in self.page_ids():
            g = self.geom(ui)
            areas = self._areas_of(g)
            photos = sum(1 for a in areas if is_photo_area(a) and a.find("image").get("filename"))
            texts = [a for a in areas if a.get("areatype") == "textarea"]
            snippet = ""
            for t in texts:
                info = _parseTextArea(t, 0, 0, 0, 0, 0, ui)
                txt = plain_text(info.get("raw_html", "")).strip()
                if txt:
                    snippet = txt[:60]
                    break
            pages.append({"page": ui, "label": self.page_label(ui), "photos": photos, "texts": len(texts),
                          **({"first_text": snippet} if snippet else {})})
        g1 = self.geom(1 if 1 in self.page_ids() else self.page_ids()[0])
        return {
            "project": self.loc.describe(),
            "product": self.root.get("productname") or self.root.get("article_name") or "",
            "cewe_program_version": self._program_version(),
            "kind": "canvas" if self.canvas_mode else "calendar" if self.calendar_mode else "photobook",
            "content_pages": self.content_page_count(),
            "page_size_mm": [mm(g1.width), mm(g1.height)],
            "unsaved_changes": self.dirty,
            "pages": pages,
        }

    def _program_version(self) -> str:
        sv = self.root.find("savingVersion")
        if sv is not None:
            return f"{sv.get('programversion', '')} (build {sv.get('programversionBuild', '?')})"
        return self.root.get("programversion", "") or "unknown"

    # ------------------------------------------------------------------ geometry edits
    def _check_editable(self, g: PageGeom):
        if g.rotation not in (0.0,):
            raise BookError("Editing pages with rotated coordinates (portrait canvases) is not supported yet")

    def _set_position(self, area, left, top, w, h):
        """Set area geometry (spread units), keeping the user's crop when only the size changes."""
        pos = area.find("position")
        old_w, old_h = _f(pos.get("width")), _f(pos.get("height"))
        pos.set("left", _fmt(left))
        pos.set("top", _fmt(top))
        pos.set("width", _fmt(w))
        pos.set("height", _fmt(h))
        image = area.find("image")
        if image is None or not image.get("filename"):
            return
        cut = image.find("cutout")
        same_aspect = old_w > 0 and old_h > 0 and abs((w / h) - (old_w / old_h)) / (old_w / old_h) < 0.005
        if cut is not None and cut.get("scale") and same_aspect:
            f = w / old_w
            if abs(f - 1.0) > 1e-9:
                cut.set("scale", f"{_f(cut.get('scale')) * f:.6f}")
                cut.set("left", f"{_f(cut.get('left')) * f:.6f}")
                cut.set("top", f"{_f(cut.get('top')) * f:.6f}")
            return
        dims = self.image_dims(image.get("filename"))
        if not dims:
            logger.warning(f"Cannot recompute crop for {image.get('filename')}: image file not found")
            return
        scale, cl, ct = _calculate_cutout(w, h, dims[0], dims[1])
        if cut is None:
            cut = etree.SubElement(image, "cutout")
        cut.set("left", f"{cl:.6f}")
        cut.set("scale", f"{scale:.6f}")
        cut.set("top", f"{ct:.6f}")

    def set_geometry(self, item_id: str, x_mm=None, y_mm=None, width_mm=None, height_mm=None,
                     keep_aspect: bool = True) -> dict:
        area = self.find_item(item_id)
        g = self.page_of_item(area)
        self._check_editable(g)
        pos = area.find("position")
        left, top = _f(pos.get("left")), _f(pos.get("top"))
        w, h = _f(pos.get("width")), _f(pos.get("height"))
        nw = units(width_mm) if width_mm is not None else None
        nh = units(height_mm) if height_mm is not None else None
        if keep_aspect and (nw is None) != (nh is None) and w > 0 and h > 0:
            if nw is not None:
                nh = nw * h / w
            else:
                nw = nh * w / h
        nw = nw if nw is not None else w
        nh = nh if nh is not None else h
        nl = g.origin_left + units(x_mm) if x_mm is not None else left
        nt = units(y_mm) if y_mm is not None else top
        if nw <= 0 or nh <= 0:
            raise BookError("Width and height must be positive")
        self._snapshot()
        self._set_position(area, nl, nt, nw, nh)
        return self.describe_item(area, g)

    def scale_item(self, item_id: str, factor: float, anchor: str = "center") -> dict:
        if factor <= 0:
            raise BookError("factor must be positive")
        area = self.find_item(item_id)
        g = self.page_of_item(area)
        self._check_editable(g)
        pos = area.find("position")
        left, top = _f(pos.get("left")), _f(pos.get("top"))
        w, h = _f(pos.get("width")), _f(pos.get("height"))
        nw, nh = w * factor, h * factor
        if anchor == "center":
            nl, nt = left - (nw - w) / 2, top - (nh - h) / 2
        elif anchor in ("top-left", "topleft"):
            nl, nt = left, top
        else:
            raise BookError("anchor must be 'center' or 'top-left'")
        # keep inside the page (bleed allowed up to 3 mm)
        nl = min(max(nl, g.origin_left - 30), g.origin_left + g.width + 30 - nw)
        nt = min(max(nt, -30), g.height + 30 - nh)
        self._snapshot()
        self._set_position(area, nl, nt, nw, nh)
        return self.describe_item(area, g)

    def bring_to_front(self, item_id: str) -> dict:
        area = self.find_item(item_id)
        g = self.page_of_item(area)
        zs = [_f(a.find("position").get("zposition"), 0) for a in self._areas_of(g)]
        self._snapshot()
        area.find("position").set("zposition", str(int(max(zs, default=0)) + 1))
        return self.describe_item(area, g)

    def remove_item(self, item_id: str) -> dict:
        area = self.find_item(item_id)
        g = self.page_of_item(area)
        desc = self.describe_item(area, g)
        self._snapshot()
        area.getparent().remove(area)
        self.weights.pop(item_id, None)
        return {"removed": desc, "page": g.ui}

    def move_item_to_page(self, item_id: str, page, x_mm=None, y_mm=None) -> dict:
        area = self.find_item(item_id)
        src = self.page_of_item(area)
        dst = self.geom(page)
        self._check_editable(dst)
        pos = area.find("position")
        rel_left = _f(pos.get("left")) - src.origin_left
        top = _f(pos.get("top"))
        w, h = _f(pos.get("width")), _f(pos.get("height"))
        # scale down if it does not fit the destination page
        f = min(1.0, dst.width / w if w else 1.0, dst.height / h if h else 1.0)
        nw, nh = w * f, h * f
        nl = dst.origin_left + (units(x_mm) if x_mm is not None else min(max(rel_left, 0), dst.width - nw))
        nt = units(y_mm) if y_mm is not None else min(max(top, 0), dst.height - nh)
        self._snapshot()
        area.getparent().remove(area)
        self._insert_area(dst, area)
        self._set_position(area, nl, nt, nw, nh)
        return self.describe_item(area, dst)

    def _insert_area(self, g: PageGeom, area):
        parent = g.elem
        existing = g.elem.findall(".//area")
        if existing:
            parent = existing[-1].getparent()
            idx = list(parent).index(existing[-1]) + 1
            parent.insert(idx, area)
        else:
            parent.append(area)
        if area.tail is None:
            area.tail = "\n"

    def _next_z(self, g: PageGeom, base: int) -> int:
        zs = [int(_f(a.find("position").get("zposition"), 0)) for a in g.elem.findall(".//area")
              if a.find("position") is not None]
        return max(zs + [base - 1]) + 1

    # ------------------------------------------------------------------ photos
    def image_folder(self) -> Path:
        if self.imagedir:
            p = Path(self.imagedir)
            folder = p if p.is_absolute() else self.loc.base_dir / p
        else:
            folder = self.loc.base_dir
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _filename_prefix(self) -> str:
        for img in self.root.iter("image"):
            fn = img.get("filename") or ""
            if fn:
                return "safecontainer:/" if fn.startswith("safecontainer:/") else ""
        return "safecontainer:/"

    def _copy_photo_in(self, source: Path) -> tuple[str, tuple[int, int]]:
        source = Path(source).expanduser().resolve()
        if not source.is_file():
            raise BookError(f"Photo not found: {source}")
        if source.suffix.lower() not in IMAGE_EXTENSIONS:
            raise BookError(f"Unsupported image type: {source.name}")
        dims = get_image_dimensions(source)
        if not dims:
            raise BookError(f"Could not read image dimensions of {source}")
        folder = self.image_folder()
        safe = re.sub(r"[^\w.\-]", "_", source.name)
        dst = folder / safe
        n = 1
        while dst.exists():
            # same content already in the project? reuse it
            if dst.stat().st_size == source.stat().st_size and project_io.sha256_file(dst) == project_io.sha256_file(source):
                break
            dst = folder / f"{Path(safe).stem}_{n}{Path(safe).suffix}"
            n += 1
        if not dst.exists():
            shutil.copy2(source, dst)
        return self._filename_prefix() + dst.name, dims

    def add_photo(self, page, source_path: str, x_mm=None, y_mm=None, width_mm=None, height_mm=None,
                  weight: Optional[float] = None, _snapshot: bool = True) -> dict:
        g = self.geom(page)
        self._check_editable(g)
        filename, (iw, ih) = self._copy_photo_in(Path(source_path))
        ar = iw / ih
        if width_mm is None and height_mm is None:
            w = g.width / 3.0
            h = w / ar
            if h > g.height / 2:
                h = g.height / 2
                w = h * ar
        elif width_mm is None:
            h = units(height_mm)
            w = h * ar
        elif height_mm is None:
            w = units(width_mm)
            h = w / ar
        else:
            w, h = units(width_mm), units(height_mm)
        left = g.origin_left + (units(x_mm) if x_mm is not None else (g.width - w) / 2)
        top = units(y_mm) if y_mm is not None else (g.height - h) / 2
        if _snapshot:
            self._snapshot()
        scale, cl, ct = _calculate_cutout(w, h, iw, ih)
        area = etree.Element("area", areatype="imagearea")
        pos = etree.SubElement(area, "position")
        pos.set("height", _fmt(h))
        pos.set("left", _fmt(left))
        pos.set("rotation", "0.00")
        pos.set("top", _fmt(top))
        pos.set("width", _fmt(w))
        pos.set("zposition", str(self._next_z(g, 7500 if self.single_page_mode else 100)))
        etree.SubElement(area, "decoration")
        image = etree.SubElement(area, "image")
        image.set("filename", filename)
        image.set("useABK", "1")
        cut = etree.SubElement(image, "cutout")
        cut.set("left", f"{cl:.6f}")
        cut.set("scale", f"{scale:.6f}")
        cut.set("top", f"{ct:.6f}")
        q = etree.SubElement(image, "quality")
        q.set("noise", "100")
        q.set("sharpness", "100")
        q.set("texture", "100")
        area.set(MCP_ID_ATTR, self._new_id(area))
        self._insert_area(g, area)
        if weight is None:
            weight = photo_weight_from_metadata(Path(source_path))
        self.weights[area.get(MCP_ID_ATTR)] = float(weight)
        self.file_weights[filename] = float(weight)
        return self.describe_item(area, g)

    def replace_photo(self, item_id: str, source_path: str) -> dict:
        area = self.find_item(item_id)
        image = area.find("image")
        if image is None:
            raise BookError(f"{item_id} is not a photo")
        g = self.page_of_item(area)
        filename, (iw, ih) = self._copy_photo_in(Path(source_path))
        self._snapshot()
        image.set("filename", filename)
        pos = area.find("position")
        scale, cl, ct = _calculate_cutout(_f(pos.get("width")), _f(pos.get("height")), iw, ih)
        cut = image.find("cutout")
        if cut is None:
            cut = etree.SubElement(image, "cutout")
        cut.set("left", f"{cl:.6f}")
        cut.set("scale", f"{scale:.6f}")
        cut.set("top", f"{ct:.6f}")
        return self.describe_item(area, g)

    # ------------------------------------------------------------------ text
    def add_text(self, page, text: str, x_mm=None, y_mm=None, width_mm=None, height_mm=None,
                 font_size_pt: float = 14, font_family: str = "CEWE Head", align: str = "left",
                 color: Optional[str] = None, bold: bool = False, italic: bool = False) -> dict:
        g = self.geom(page)
        self._check_editable(g)
        w = units(width_mm) if width_mm is not None else g.width * 0.6
        lines = max(1, text.count("\n") + 1)
        h = units(height_mm) if height_mm is not None else max(units(font_size_pt * 0.3528 * 1.6 * lines + 4), 80)
        left = g.origin_left + (units(x_mm) if x_mm is not None else (g.width - w) / 2)
        top = units(y_mm) if y_mm is not None else g.height - h - g.height * 0.05
        self._snapshot()
        area = etree.Element("area", areatype="textarea")
        pos = etree.SubElement(area, "position")
        pos.set("height", _fmt(h))
        pos.set("left", _fmt(left))
        pos.set("rotation", "0.00")
        pos.set("top", _fmt(top))
        pos.set("width", _fmt(w))
        pos.set("zposition", str(self._next_z(g, 7000)))
        etree.SubElement(area, "decoration")
        t = etree.SubElement(area, "text")
        t.set("applySpotColor", "0")
        t.set("areaTextType", "content")
        t.text = build_qt_html(text, font_family, font_size_pt, color, align, bold, italic)
        outline = etree.SubElement(t, "outline")
        outline.set("width", "0")
        tf = etree.SubElement(t, "textFormat")
        tf.set("Alignment", "ALIGNTOP," + {"center": "ALIGNHCENTER", "right": "ALIGNRIGHT"}.get(align, "ALIGNLEFT"))
        tf.set("IndentMargin", "4")
        tf.set("VerticalIndentMargin", "50")
        tf.set("backgroundColor", "#00000000")
        tf.set("font", f"{font_family},{int(round(font_size_pt))},-1,5,{700 if bold else 400},{1 if italic else 0},0,0,0,0,0,1,0,0,0,1")
        tf.set("foregroundColor", "#ff" + (color or "#000000").lstrip("#")[-6:])
        tf.set("hasOutline", "0")
        tf.set("hyphenation", "0")
        tf.set("letterSpacing", "0")
        tf.set("lineHeight", "100")
        area.set(MCP_ID_ATTR, self._new_id(area))
        self._insert_area(g, area)
        return self.describe_item(area, g)

    def edit_text(self, item_id: str, text: Optional[str] = None, font_size_pt: Optional[float] = None,
                  color: Optional[str] = None, align: Optional[str] = None) -> dict:
        area = self.find_item(item_id)
        t = area.find("text")
        if t is None:
            raise BookError(f"{item_id} is not a text box")
        g = self.page_of_item(area)
        self._snapshot()
        t.text = rewrite_qt_html(t.text or "", text, font_size_pt, color, align)
        tf = t.find("textFormat")
        if tf is not None:
            if font_size_pt is not None and tf.get("font"):
                parts = tf.get("font").split(",")
                if len(parts) > 1:
                    parts[1] = str(int(round(font_size_pt)))
                    tf.set("font", ",".join(parts))
            if align is not None:
                old = [p for p in (tf.get("Alignment") or "ALIGNTOP").split(",")
                       if p not in ("ALIGNLEFT", "ALIGNRIGHT", "ALIGNHCENTER", "ALIGNLEADING", "ALIGNTRAILING", "ALIGNJUSTIFY")]
                old.append({"center": "ALIGNHCENTER", "right": "ALIGNRIGHT", "justify": "ALIGNJUSTIFY"}.get(align, "ALIGNLEFT"))
                tf.set("Alignment", ",".join(old))
            if color is not None:
                tf.set("foregroundColor", "#ff" + color.lstrip("#")[-6:])
        return self.describe_item(area, g)

    # ------------------------------------------------------------------ weights & layout
    def set_weight(self, item_id: str, weight: float) -> dict:
        area = self.find_item(item_id)
        if weight <= 0:
            raise BookError("weight must be positive (1 = normal, 3-6 = important)")
        self.weights[item_id] = float(weight)
        img = area.find("image")
        if img is not None and img.get("filename"):
            self.file_weights[img.get("filename")] = float(weight)
        return {"id": item_id, "weight": float(weight)}

    def _default_weight(self, area) -> float:
        aid = area.get(MCP_ID_ATTR)
        if aid in self.weights:
            return self.weights[aid]
        image = area.find("image")
        if image is not None and image.get("filename") in self.file_weights:
            return self.file_weights[image.get("filename")]
        if image is not None and image.get("filename"):
            from cewe_layout.utils.file_utils import extract_metadata_from_filename
            try:
                _, size, _ = extract_metadata_from_filename(image.get("filename"))
                if size:
                    return float(size)
            except Exception:
                pass
        return 1.0

    def auto_layout(self, page, algorithm: str = "fan", weights: Optional[dict] = None,
                    edge_gap_mm: Optional[float] = None, internal_gap_mm: float = 4.0,
                    include_texts: bool = True, seed: Optional[int] = None, spread: bool = False,
                    attempts: int = 8, **algo_kwargs) -> dict:
        from cewe_layout.collage_wrapper import generate_layout_for_page
        from cewe_layout.algorithms import fan_layout, collage_generator, gridify, gap_perfecter, \
            long_gap_perfecter, tree_builder
        algos = {
            "fan": fan_layout.FanLayoutAlgorithm, "collage": collage_generator.CollageGeneratorAlgorithm,
            "gridify": gridify.GridifyAlgorithm, "gap_perfecter": gap_perfecter.GapPerfecterAlgorithm,
            "long_gap_perfecter": long_gap_perfecter.LongGapPerfecterAlgorithm,
            "tree_builder": tree_builder.TreeBuilderAlgorithm,
        }
        if algorithm not in algos:
            raise BookError(f"Unknown algorithm {algorithm!r}. Choose one of {sorted(algos)}")
        for k, v in (weights or {}).items():
            self.set_weight(k, v)

        g = self.geom(page)
        self._check_editable(g)
        if spread:
            if self.single_page_mode:
                raise BookError("spread layout is only available for photo books")
            other = g.right_owner if g.ui == g.left_owner else g.left_owner
            areas = self._areas_of(g) + self._areas_of(self.geom(other))
            page_w, origin, full_bleed = g.half * 2, 0.0, True
        else:
            areas = self._areas_of(g)
            page_w, origin, full_bleed = g.width, g.origin_left, g.is_cover

        photos, photo_areas, texts, text_areas = [], [], [], []
        dims: dict[str, tuple] = {}
        use_slot_aspect: dict[int, bool] = {}
        for a in areas:
            pos = a.find("position")
            img = a.find("image")
            l, t, w, h, r = (_f(pos.get(k)) for k in ("left", "top", "width", "height", "rotation"))
            if is_photo_area(a) and img.get("filename"):
                key = f"{img.get('filename')}#{a.get(MCP_ID_ATTR)}"   # unique per item
                info = _parseImageArea(img, w, h, l, t, r, a)
                info["filename"] = key
                d = self.image_dims(img.get("filename"))
                if d:
                    dims[key] = d
                else:
                    dims[key] = (max(w, 1), max(h, 1))
                    use_slot_aspect[len(photos)] = True
                photos.append(info)
                photo_areas.append(a)
            elif include_texts and is_text_area(a):
                info = _parseTextArea(a, w, h, l, t, r, g.ui)
                texts.append(info)
                text_areas.append(a)
        if not photos and not texts:
            raise BookError(f"Page {g.ui} has nothing to lay out")
        preferred = {p["filename"]: self._default_weight(a) for p, a in zip(photos, photo_areas)}
        for i, a in enumerate(text_areas):
            preferred[f"TEXT_{i}"] = self._default_weight(a)

        if edge_gap_mm is None:
            edge_gap_mm = -3.0 if full_bleed and not spread else 10.0
        edge_gap = make_uniform_edge_gap(units(edge_gap_mm))
        from cewe_layout.utils.layout_utils import evaluate_layout_from_photos_texts
        refine = algorithm in ("gridify", "gap_perfecter", "long_gap_perfecter", "tree_builder")
        if seed is not None or refine:
            seeds = [seed]
        else:
            seeds = [random.randrange(1_000_000) for _ in range(max(1, int(attempts)))]
        best = None
        last_err = ""
        tol = 35.0   # allow up to 3 mm bleed plus rounding
        for sd in seeds:
            if sd is not None:
                random.seed(sd)
                try:
                    import numpy as np
                    np.random.seed(sd)
                except Exception:
                    pass
            algo = algos[algorithm](**algo_kwargs)
            ok, cand_p, cand_t, err = generate_layout_for_page(
                photos, page_w, g.height, dims, algorithm=algo, preferred_sizes=preferred,
                edge_gap=edge_gap, internal_gap=units(internal_gap_mm), texts=texts,
                use_slot_aspect=use_slot_aspect, origin_left=origin, pageno=g.ui, has_full_bleed=full_bleed,
            )
            if not ok:
                last_err = err
                continue
            if any(r["area_left"] < -tol or r["area_top"] < -tol or r["area_left"] + r["area_width"] > page_w + tol
                   or r["area_top"] + r["area_height"] > g.height + tol for r in list(cand_p) + list(cand_t)):
                last_err = (f"The '{algorithm}' algorithm produced a layout outside the page; nothing was "
                            f"changed. Try algorithm='fan' or another seed.")
                continue
            shift = lambda lst: [dict(r, area_left=r["area_left"] + origin) for r in lst]
            cost = evaluate_layout_from_photos_texts(
                shift(cand_p), shift(cand_t), page_w, g.height, origin, preferred, edge_gap,
                units(internal_gap_mm), is_spread=full_bleed)
            if best is None or cost.total_cost < best[0].total_cost:
                best = (cost, cand_p, cand_t, sd)
        if best is None:
            raise BookError(last_err or "Layout failed")
        cost, new_photos, new_texts, used_seed = best
        self._snapshot()
        for a, p in zip(photo_areas, new_photos):
            self._set_position(a, origin + p["area_left"], p["area_top"], p["area_width"], p["area_height"])
        for a, t in zip(text_areas, new_texts):
            self._set_position(a, origin + t["area_left"], t["area_top"], t["area_width"], t["area_height"])
        res = self.page_info(g.ui)
        res["algorithm"] = algorithm
        res["seed"] = used_seed
        res["empty_space_percent"] = round(cost.empty_space_fraction * 100, 1)
        res["layout_cost"] = round(cost.total_cost, 2)
        res["weights_used"] = {a.get(MCP_ID_ATTR): preferred[p["filename"]] for p, a in zip(photos, photo_areas)}
        return res

    # ------------------------------------------------------------------ page / spread order
    def _movable_spreads(self) -> list[int]:
        """Left page numbers of content spreads whose both pages are normal content pages."""
        if self.single_page_mode:
            return []
        n = self.content_page_count()
        return [e for e in range(2, n, 2) if e + 1 <= n]

    def _spread_elems(self, left_page: int):
        g = self.geom(left_page)
        secondary = None
        for p in self.root.findall(".//page"):
            if p.get("pagenr") == str(left_page + 1):
                secondary = p
                break
        return g.elem, secondary

    def move_spread(self, spread_page: int, before_page: Optional[int] = None) -> dict:
        """Move the spread containing spread_page so it starts where before_page's spread starts.

        before_page=None moves the spread to the end. Moves photos, texts, decorations and the
        backgrounds of both pages. Page 1 (shares a spread with the inside cover) and the last
        page (if it shares a spread with the inside back cover) cannot be moved.
        """
        spreads = self._movable_spreads()

        def left_of(p):
            p = int(p)
            e = p - (p % 2)
            if e not in spreads:
                raise BookError(f"Page {p} is not part of a movable spread. Movable spreads start at pages {spreads}")
            return e
        src = left_of(spread_page)
        order = [s for s in spreads if s != src]
        if before_page is None:
            order.append(src)
        else:
            dst = left_of(before_page)
            if dst == src:
                return {"moved": False, "reason": "spread already at that position"}
            order.insert(order.index(dst), src)
        self._snapshot()
        # Collect movable content of every spread (detach first, then reattach in new order)
        contents = {}
        for s in spreads:
            prim, sec = self._spread_elems(s)
            prim_items = [c for c in prim if c.tag in ("area", "background", "designElementIDs")]
            sec_items = [c for c in sec if c.tag in ("background", "designElementIDs")] if sec is not None else []
            for c in prim_items:
                prim.remove(c)
            for c in sec_items:
                sec.remove(c)
            contents[s] = (prim_items, sec_items)
        for target, source in zip(spreads, order):
            prim, sec = self._spread_elems(target)
            for c in contents[source][0]:
                prim.append(c)
            if sec is not None:
                for c in contents[source][1]:
                    sec.append(c)
        mapping = {f"{s}-{s + 1}": f"{t}-{t + 1}" for t, s in zip(spreads, order) if t != s}
        return {"moved": True, "new_positions": mapping}

    def swap_pages(self, page_a, page_b) -> dict:
        """Swap all items (photos, texts, decorations) between two pages. Backgrounds stay."""
        ga, gb = self.geom(page_a), self.geom(page_b)
        self._check_editable(ga)
        self._check_editable(gb)
        if ga.ui == gb.ui:
            raise BookError("Pages are identical")
        if abs(ga.width - gb.width) > 1 or abs(ga.height - gb.height) > 1:
            raise BookError("Pages have different sizes (e.g. cover vs. inner page); swap not supported")
        a_items, b_items = self._areas_of(ga), self._areas_of(gb)
        self._snapshot()
        for area in a_items + b_items:
            area.getparent().remove(area)
        for area, src, dst in [(x, ga, gb) for x in a_items] + [(x, gb, ga) for x in b_items]:
            pos = area.find("position")
            pos.set("left", _fmt(_f(pos.get("left")) - src.origin_left + dst.origin_left))
            self._insert_area(dst, area)
        return {"swapped": [ga.ui, gb.ui], "items_moved": len(a_items) + len(b_items)}

    def clear_page(self, page, keep_texts: bool = False) -> dict:
        g = self.geom(page)
        areas = [a for a in self._areas_of(g) if not (keep_texts and is_text_area(a))]
        self._snapshot()
        for a in areas:
            a.getparent().remove(a)
        return {"page": g.ui, "removed": len(areas)}

    def remove_empty_placeholders(self) -> int:
        n = 0
        for area in list(self.root.iter("area")):
            img = area.find("image")
            if is_photo_area(area) and not img.get("filename"):
                area.getparent().remove(area)
                n += 1
        if n:
            self.dirty = True
        return n

    # ------------------------------------------------------------------ saving
    def save(self, force: bool = False, allow_while_cewe_running: bool = False) -> dict:
        warnings = []
        target = Path(self.loc.fingerprint["path"])
        if project_io.file_in_use(target):
            raise project_io.CeweRunningError(
                f"{target.name} is open in another program (probably CEWE). Close the book in CEWE "
                "(File > Close, or open another book), then save again.")
        running = project_io.running_cewe_processes()
        if running and project_io.when_cewe_running_policy() == "refuse" and not allow_while_cewe_running:
            raise project_io.CeweRunningError(
                "The CEWE editor seems to be running (" + ", ".join(running) + "). CEWE keeps the whole book in "
                "memory and overwrites the file when it saves, so changes could be lost. Close the book in CEWE "
                "first, or call save again with allow_while_cewe_running=true if this book is not open there.")
        if running:
            warnings.append(
                "CEWE is running. If this book is open in CEWE: close it there WITHOUT saving and reopen it to "
                "see these changes. Saving the old version in CEWE would overwrite them (the assistant will "
                "notice and tell you).")
        conflict = project_io.check_unchanged(self.loc)
        if conflict and not force:
            raise project_io.ProjectConflictError(
                conflict + " Reload the book (reload_book) to pick up those changes, or save with force=true "
                "to overwrite them (a backup is kept).")
        backup = project_io.make_backup(self.loc)
        data = self.serialize()
        # Validate that we produce well-formed XML that our own parser accepts
        etree.fromstring(data)
        project_io.atomic_write_bytes(self.loc.mcf_path, data)
        result = {"saved": str(self.loc.project_path), "backup": str(backup) if backup else None}
        if self.loc.fmt == FORMAT_MCFX:
            r = project_io.mcfx_write(self.loc.project_path, self.loc.project_path, self.loc.mcfx_member,
                                      data, self.loc.base_dir)
            result["mcfx_added_members"] = r["added_members"]
            warnings.append("Writing .mcfx is EXPERIMENTAL. Open the result in CEWE before relying on it.")
        missing = [img.get("filename") for img in self.root.iter("image")
                   if img.get("filename") and not self.image_path(img.get("filename"))]
        if missing:
            warnings.append(f"{len(missing)} referenced photo file(s) not found: {missing[:5]}")
        self.loc.fingerprint = project_io.fingerprint(self.loc)
        self._save_sidecar()
        self.dirty = False
        result["warnings"] = warnings
        return result


def photo_weight_from_metadata(path: Path) -> float:
    """Layout weight from IPTC '4 star'/'5 star' keywords (existing QLayout convention)."""
    try:
        from cewe_layout.utils.photo_utils import get_photo_preferred_size
        return float(get_photo_preferred_size(Path(path)))
    except Exception:
        return 1.0


def scan_photo_folder(folder: str, recursive: bool = False) -> list[dict]:
    from cewe_layout.utils.photo_utils import get_photo_creation_date, get_photo_star_rating
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise BookError(f"Folder not found: {root}")
    files: Iterable[Path] = root.rglob("*") if recursive else root.iterdir()
    out = []
    for f in sorted(files):
        if not f.is_file() or f.suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        dims = get_image_dimensions(f)
        date = get_photo_creation_date(f)
        try:
            stars = get_photo_star_rating(f)
        except Exception:
            stars = 0
        out.append({
            "path": str(f), "name": f.name,
            "width_px": dims[0] if dims else None, "height_px": dims[1] if dims else None,
            "orientation": (None if not dims else "landscape" if dims[0] > dims[1] * 1.05
                            else "portrait" if dims[1] > dims[0] * 1.05 else "square"),
            "date": date.isoformat(timespec="seconds") if date else None,
            "stars": stars,
            "suggested_weight": photo_weight_from_metadata(f),
        })
    out.sort(key=lambda d: (d["date"] or "9999", d["name"]))
    return out
