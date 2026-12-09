"""Synthetic CEWE projects for MCP server tests (no private photos or projects in Git).

The XML follows the structure documented in docs/PHOTOBOOK_STRUCTURE.md and the element/attribute
names used by CEWE Creator 8.x. It is NOT a byte-for-byte CEWE file; compatibility with the real
application must be verified separately (see docs/MCP_SERVER.md).
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from PIL import Image

PAGE_W, PAGE_H = 2100, 2970          # A4 portrait page in 0.1 mm
COVER_W, COVER_H = 2180, 3030


def make_photo(path: Path, size=(1200, 800), color=(200, 80, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    # draw a marker so crops are visible
    for x in range(0, size[0], 50):
        for y in range(0, size[1] // 10):
            im.putpixel((x, y), (255, 255, 255))
    im.save(path, quality=85)
    return path


def _area_img(left, top, w, h, fn, z, scale=None):
    scale = scale if scale is not None else max(w / 1200, h / 800)
    return (f'<area areatype="imagearea"><position height="{h:.2f}" left="{left:.2f}" rotation="0.00" '
            f'top="{top:.2f}" width="{w:.2f}" zposition="{z}"/>'
            f'<decoration><border color="#ff112233" enabled="true" width="5"/></decoration>'
            f'<image filename="{fn}" useABK="1"><cutout left="-10.000000" scale="{scale:.6f}" top="0.000000"/>'
            f'<quality noise="100" sharpness="100" texture="100"/><imagecorrection brightness="7"/></image></area>')


def _area_txt(left, top, w, h, text, z):
    html = ('<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.0//EN"><html><head><meta name="qrichtext" content="1" />'
            '</head><body style=" font-family:\'CEWE Head\'; font-size:12pt; font-weight:400; font-style:normal;">'
            '<p align="center" style=" margin-top:0px; margin-bottom:0px; margin-left:0px; margin-right:0px; '
            '-qt-block-indent:0; text-indent:0px;"><span style=" font-family:\'Arial\'; font-size:16pt; '
            f'color:#123456;">{text}</span></p></body></html>')
    from xml.sax.saxutils import escape
    return (f'<area areatype="textarea"><position height="{h:.2f}" left="{left:.2f}" rotation="0.00" '
            f'top="{top:.2f}" width="{w:.2f}" zposition="{z}"/><decoration/>'
            f'<text applySpotColor="0" areaTextType="content">{escape(html)}<outline width="0"/>'
            f'<textFormat Alignment="ALIGNTOP,ALIGNHCENTER" font="Arial,16,-1,5,400,0,0,0,0,0,0,1,0,0,0,1" '
            f'foregroundColor="#ff123456" backgroundColor="#00000000"/></text></area>')


def _smart(left, z):
    return (f'<area areatype="smartlayoutarea"><position height="2480" left="{left}" rotation="0" top="110" '
            f'width="1830" zposition="{z}"/><decoration/><smartlayout/></area>')


_CEWE813 = False


def _page(nr, typ, w, h, inner="", bg=None):
    b = f'<background designElementId="{bg}" alignment="4" type="1" rotation="0"/>' if bg else ""
    d = f'<designElementIDs><id value="{bg}"/></designElementIDs>' if (_CEWE813 and bg) else ""
    if _CEWE813 and typ in ("normalpage", "emptypage") and inner:
        inner = _smart(110, 97) + _smart(w + 60, 98) + inner
    if _CEWE813 and typ == "fullcover" and inner:
        inner += ('<area areatype="spinetextarea"><position height="91" left="927.5" rotation="270" top="1214.5" '
                  'width="2420" zposition="7000"/><decoration/><text>spine</text></area>'
                  '<area areatype="spinelogoarea"><position height="91" left="1997.5" rotation="270" top="2664.5" '
                  'width="280" zposition="6999"/><decoration/><clipart designElementId="1"/></area>')
    return (f'<page pagenr="{nr}" type="{typ}" rotation="0"><bundlesize width="{2 * w}" height="{h}"/>'
            f'{d}{b}{inner}</page>')


def build_book_xml(content_pages: int = 10, prefix: str = "safecontainer:/", imagedir: str = "",
                   cewe813: bool = False) -> str:
    """Pages 1..content_pages; page k (k>=2) gets one photo 'p{k}.jpg'; page 1 gets photo and text.

    cewe813=True adds what CEWE.DK Fotoprogram 8.1.3 writes in addition: smart-layout areas on every
    spread, spine text/logo areas on the cover, designElementIDs per page and CRLF line endings.
    """
    global _CEWE813
    _CEWE813 = cewe813
    parts = [f'<?xml version="1.0" encoding="UTF-8"?>\n<fotobook art_id="12345" imagedir="{imagedir}" '
             f'productname="TEST_A4_PORTRAIT" version="4.0">',
             '<project createdWithHPSVersion="8.0.5" projectID="test"/>',
             '<savingVersion compatibilityVersion="6.4.2" programversion="8.0.5" programversionBuild="20251014"/>',
             f'<articleConfig normalpages="{content_pages}" totalpages="{content_pages + 5}"/>',
             '<customUnknownElement keep="me"><nested a="1"/></customUnknownElement>']
    cover = _area_img(COVER_W + 200, 300, 1700, 1200, f"{prefix}cover.jpg", 1000) + \
        _area_txt(COVER_W + 200, 1700, 1700, 300, "Cover title", 1001)
    parts.append(_page(0, "fullcover", COVER_W, COVER_H, cover, bg="111"))
    parts.append(_page(0, "spine", COVER_W, COVER_H))
    parts.append(_page(0, "fullcover", COVER_W, COVER_H))
    p1 = _area_img(PAGE_W + 200, 200, 1200, 800, f"{prefix}p1.jpg", 1000) + \
        _area_txt(PAGE_W + 200, 2500, 1500, 300, "Hello page one", 1001)
    parts.append(_page(0, "emptypage", PAGE_W, PAGE_H, p1))
    parts.append(_page(1, "normalpage", PAGE_W, PAGE_H, bg="201"))
    for left in range(2, content_pages + 1, 2):
        inner = _area_img(150, 150, 900, 600, f"{prefix}p{left}.jpg", 1000)
        if left + 1 <= content_pages:
            inner += _area_img(PAGE_W + 150, 150, 900, 600, f"{prefix}p{left + 1}.jpg", 1001)
        parts.append(_page(left, "normalpage", PAGE_W, PAGE_H, inner, bg=str(300 + left)))
        if left + 1 <= content_pages:
            parts.append(_page(left + 1, "normalpage", PAGE_W, PAGE_H, bg=str(300 + left + 1)))
    parts.append(_page(0, "emptypage", PAGE_W, PAGE_H))
    parts.append("</fotobook>")
    _CEWE813 = False
    out = "".join(parts)
    if cewe813:
        out = out.replace("><", ">\r\n<")
    return out


def _photos(folder: Path, content_pages: int):
    make_photo(folder / "cover.jpg", (1600, 1100), (30, 90, 160))
    for k in range(1, content_pages + 1):
        make_photo(folder / f"p{k}.jpg", (1200, 800), (40 + 15 * k, 120, 200 - 10 * k))


def make_xmcf(dest: Path, content_pages: int = 10) -> Path:
    dest.mkdir(parents=True)
    (dest / "data.mcf").write_text(build_book_xml(content_pages), encoding="utf-8")
    _photos(dest, content_pages)
    return dest


def make_mcf(folder: Path, name="Holiday", content_pages: int = 10) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    imagedir = f"{name}_mcf-Dateien"
    mcf = folder / f"{name}.mcf"
    mcf.write_text(build_book_xml(content_pages, imagedir=imagedir), encoding="utf-8")
    _photos(folder / imagedir, content_pages)
    return mcf


def make_mcfx(path: Path, content_pages: int = 10, pad_document: bool = True, cewe813: bool = False) -> Path:
    tmp = path.parent / (path.stem + "_src")
    _photos(tmp, content_pages)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE Files (Filename TEXT PRIMARY KEY, Data BLOB, LastModified INTEGER)")
    xml = build_book_xml(content_pages, cewe813=cewe813).encode("utf-8")
    now = int(time.time() * 1000)
    if cewe813:   # layout observed in a CEWE 8.1.3 .mcfx
        doc = xml + b"\r\n\x00"
        doc += b"\xfb" * (4 * 1024 * 1024 - len(doc))
        con.execute("INSERT INTO Files VALUES (?,?,?)", ("data.mcf", doc, 0))
        con.execute("INSERT INTO Files VALUES (?,?,?)", ("data.mcf~", xml, now))
        con.execute("INSERT INTO Files VALUES (?,?,?)", ("folderid.xml", b"<folderid/>", now))
    else:
        if pad_document:
            xml += b"\xfb" * 1024
        con.execute("INSERT INTO Files VALUES (?,?,?)", ("data.mcf", xml, now))
    for f in sorted(tmp.iterdir()):
        con.execute("INSERT INTO Files VALUES (?,?,?)", (f.name, f.read_bytes(), now))
    con.commit()
    con.close()
    return path
