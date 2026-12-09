"""Automated tests for the CEWE MCP server core (synthetic projects only)."""
import io
import os
import sqlite3
from pathlib import Path

import pytest
from lxml import etree
from PIL import Image

from cewe_layout.mcp_server import project_io
from cewe_layout.mcp_server.book import Book, BookError, MCP_ID_ATTR
from cewe_layout.mcp_server.render import render_page
from cewe_layout.mcp_server.draft import create_draft_book
from cewe_layout.mcf_io.mcf_parser import parse_mcf_from_path, extract_pages_info

from .fixtures import make_xmcf, make_mcf, make_mcfx, make_photo


@pytest.fixture(autouse=True)
def no_cewe(monkeypatch):
    monkeypatch.setattr(project_io, "running_cewe_processes", lambda: [])


@pytest.fixture
def xmcf(tmp_path):
    return make_xmcf(tmp_path / "Holiday.xmcf")


def open_copy(path):
    return Book(project_io.prepare_project(path, work_on_copy=True))


def items(book, page, typ=None):
    its = book.page_info(page)["items"]
    return [i for i in its if typ is None or i["type"] == typ]


def test_open_works_on_copy_and_original_untouched(xmcf):
    before = project_io.sha256_file(xmcf / "data.mcf")
    book = open_copy(xmcf)
    assert book.loc.is_copy and book.loc.project_path.name == "Holiday-mcp.xmcf"
    img = items(book, 2, "photo")[0]
    book.set_geometry(img["id"], x_mm=20)
    book.save()
    assert project_io.sha256_file(xmcf / "data.mcf") == before
    assert project_io.sha256_file(book.loc.mcf_path) != before


def test_page_model(xmcf):
    book = open_copy(xmcf)
    ids = book.page_ids()
    assert ids[0] == "F" and ids[-1] == "B" and 0 in ids and 11 in ids
    p1 = book.page_info(1)
    assert p1["side"] == "right" and p1["width_mm"] == 210 and p1["height_mm"] == 297
    photo = items(book, 1, "photo")[0]
    assert photo["x_mm"] == 20 and photo["filename"] == "safecontainer:/p1.jpg" and photo["file_found"]
    assert items(book, 1, "text")[0]["text"] == "Hello page one"
    assert items(book, "F", "text")[0]["text"] == "Cover title"
    assert items(book, 0) == []


def test_save_preserves_unrelated_content_and_strips_ids(xmcf):
    book = open_copy(xmcf)
    book.set_geometry(items(book, 3, "photo")[0]["id"], x_mm=30, y_mm=40)
    book.save()
    raw = book.loc.mcf_path.read_bytes()
    assert MCP_ID_ATTR.encode() not in raw
    root = etree.fromstring(raw)
    assert root.find("customUnknownElement/nested").get("a") == "1"
    assert len(root.findall(".//imagecorrection")) == 11          # untouched photo corrections
    assert len(root.findall(".//border")) == 11
    # Existing parser (used by the GUI) still reads the result, and sees the change
    pb = extract_pages_info(parse_mcf_from_path(str(book.loc.mcf_path)))
    p3 = pb.find_page_by_ui_num(3).get_images()[0]
    assert p3["area_left"] == pytest.approx(2100 + 300) and p3["area_top"] == pytest.approx(400)


def test_resize_keeps_crop_proportionally(xmcf):
    book = open_copy(xmcf)
    pid = items(book, 2, "photo")[0]["id"]
    before = items(book, 2, "photo")[0]["crop"]
    book.scale_item(pid, 1.5)
    after = [i for i in items(book, 2, "photo") if i["id"] == pid][0]
    assert after["width_mm"] == pytest.approx(135) and after["height_mm"] == pytest.approx(90)
    assert after["crop"]["scale"] == pytest.approx(before["scale"] * 1.5)
    assert after["crop"]["left"] == pytest.approx(before["left"] * 1.5)


def test_aspect_change_recomputes_cover_crop(xmcf):
    book = open_copy(xmcf)
    pid = items(book, 2, "photo")[0]["id"]
    book.set_geometry(pid, width_mm=60, height_mm=60, keep_aspect=False)
    crop = [i for i in items(book, 2) if i["id"] == pid][0]["crop"]
    # 1200x800 image into 600x600 slot: scale = 600/800, cropped horizontally, centred
    assert crop["scale"] == pytest.approx(0.75)
    assert crop["left"] == pytest.approx(-(1200 * 0.75 - 600) / 2)
    assert crop["top"] == pytest.approx(0)


def test_add_remove_move_photo(xmcf, tmp_path):
    book = open_copy(xmcf)
    src = make_photo(tmp_path / "in" / "kids at beach.jpg", (800, 1200))
    added = book.add_photo(5, str(src), x_mm=10, y_mm=10, width_mm=80)
    assert added["height_mm"] == pytest.approx(120) and added["filename"] == "safecontainer:/kids_at_beach.jpg"
    assert (book.loc.base_dir / "kids_at_beach.jpg").exists()
    moved = book.move_item_to_page(added["id"], 4, x_mm=5, y_mm=5)
    assert moved["x_mm"] == 5
    assert added["id"] in [i["id"] for i in items(book, 4)]
    assert added["id"] not in [i["id"] for i in items(book, 5)]
    book.remove_item(added["id"])
    assert added["id"] not in [i["id"] for i in items(book, 4)]
    with pytest.raises(BookError):
        book.find_item(added["id"])


def test_mcf_with_imagedir(tmp_path):
    mcf = make_mcf(tmp_path / "books")
    book = open_copy(mcf)
    assert book.loc.project_path.name == "Holiday-mcp.mcf"
    assert book.imagedir == "Holiday-mcp_mcf-Dateien"
    assert (tmp_path / "books" / "Holiday-mcp_mcf-Dateien" / "p2.jpg").exists()
    assert items(book, 2, "photo")[0]["file_found"]
    src = make_photo(tmp_path / "x.jpg")
    book.add_photo(2, str(src))
    assert (tmp_path / "books" / "Holiday-mcp_mcf-Dateien" / "x.jpg").exists()
    book.save()
    assert etree.parse(str(mcf)).getroot().get("imagedir") == "Holiday_mcf-Dateien"   # original untouched


def test_text_add_and_edit(xmcf):
    book = open_copy(xmcf)
    t = book.add_text(4, "Sunset at the beach\nDay 3", font_size_pt=18, align="center", color="#ff0000")
    assert t["text"] == "Sunset at the beach\nDay 3" and t["font_size_pt"] == 18 and t["align"] == "center"
    existing = items(book, 1, "text")[0]
    e = book.edit_text(existing["id"], text="Welcome & enjoy <3", font_size_pt=20)
    assert e["text"] == "Welcome & enjoy <3"
    html = book.find_item(existing["id"]).find("text").text
    assert "font-family:'Arial'" in html and "color:#123456" in html and 'align="center"' in html
    assert "font-size:20pt" in html and "&lt;3" in html
    book.save()
    pb = extract_pages_info(parse_mcf_from_path(str(book.loc.mcf_path)))
    assert len(pb.find_page_by_ui_num(4).get_text_blocks()) == 1


def test_auto_layout_honours_weights(xmcf, tmp_path):
    book = open_copy(xmcf)
    ids = []
    for k in range(5):
        p = make_photo(tmp_path / "in" / f"ph{k}.jpg", (1200, 800) if k % 2 else (800, 1200))
        ids.append(book.add_photo(6, str(p))["id"])
    res = book.auto_layout(6, weights={ids[0]: 5.0}, seed=3, edge_gap_mm=10, internal_gap_mm=4)
    photos = {i["id"]: i for i in res["items"] if i["type"] == "photo"}
    area = {k: v["width_mm"] * v["height_mm"] for k, v in photos.items()}
    assert area[ids[0]] == max(area.values())
    for v in photos.values():
        assert v["x_mm"] >= 9.9 and v["y_mm"] >= 9.9
        assert v["x_mm"] + v["width_mm"] <= 210 - 9.9 + 0.2
        assert v["y_mm"] + v["height_mm"] <= 297 - 9.9 + 0.2


def test_auto_layout_right_page_and_spread(xmcf, tmp_path):
    book = open_copy(xmcf)
    for k in range(3):
        book.add_photo(7, str(make_photo(tmp_path / f"r{k}.jpg")))
    res = book.auto_layout(7, algorithm="fan", seed=1)
    for i in res["items"]:
        assert -0.1 <= i["x_mm"] <= 210 and i["x_mm"] + i["width_mm"] <= 210.2
    res = book.auto_layout(6, spread=True, seed=1)
    assert res["page"] == 6


def test_move_spread(xmcf):
    book = open_copy(xmcf)
    def fn(p):
        return items(book, p, "photo")[0]["filename"]
    assert fn(2) == "safecontainer:/p2.jpg"
    book.move_spread(8, before_page=2)            # spread 8-9 becomes 2-3
    assert [fn(p) for p in range(2, 10)] == ["safecontainer:/p%d.jpg" % k for k in (8, 9, 2, 3, 4, 5, 6, 7)]
    bgs = [p.find("background").get("designElementId") for p in book.root.findall(".//page")
           if p.get("pagenr") in ("2", "3")]
    assert bgs == ["308", "309"]
    with pytest.raises(BookError):
        book.move_spread(1, 4)                    # page 1 shares a spread with inside cover
    book.undo()
    assert fn(2) == "safecontainer:/p2.jpg"


def test_swap_pages_left_right(xmcf):
    book = open_copy(xmcf)
    a = items(book, 2, "photo")[0]
    b = items(book, 5, "photo")[0]
    book.swap_pages(2, 5)
    on5 = items(book, 5, "photo")[0]
    assert on5["id"] == a["id"] and on5["x_mm"] == a["x_mm"]
    assert items(book, 2, "photo")[0]["id"] == b["id"]


def test_lost_update_protection(xmcf):
    book = open_copy(xmcf)
    book.set_geometry(items(book, 2, "photo")[0]["id"], x_mm=1)
    # Simulate CEWE saving the same project in the meantime
    data = book.loc.mcf_path.read_text(encoding="utf-8").replace("TEST_A4_PORTRAIT", "CHANGED_BY_CEWE")
    book.loc.mcf_path.write_text(data, encoding="utf-8")
    with pytest.raises(project_io.ProjectConflictError):
        book.save()
    res = book.save(force=True)
    assert res["backup"] and Path(res["backup"]).read_text(encoding="utf-8").count("CHANGED_BY_CEWE") == 1


def test_cewe_running_policy(xmcf, monkeypatch):
    book = open_copy(xmcf)
    monkeypatch.setattr(project_io, "running_cewe_processes", lambda: ["CEWE Fotobog.exe"])
    assert "CEWE is running" in book.save()["warnings"][0]          # default: warn
    monkeypatch.setenv("CEWE_MCP_WHEN_CEWE_RUNNING", "refuse")
    with pytest.raises(project_io.CeweRunningError):
        book.save()
    assert book.save(allow_while_cewe_running=True)["warnings"]


def test_refuses_when_file_held_open(xmcf, monkeypatch):
    book = open_copy(xmcf)
    monkeypatch.setattr(project_io, "file_in_use", lambda p: True)
    with pytest.raises(project_io.CeweRunningError):
        book.save()


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing semantics")
def test_file_in_use_windows(tmp_path):
    import ctypes
    from ctypes import wintypes
    f = tmp_path / "x.mcfx"
    f.write_bytes(b"x")
    assert project_io.file_in_use(f) is False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    h = k32.CreateFileW(str(f), 0x80000000, 1, None, 3, 0x80, None)   # opened like an editor would
    try:
        assert project_io.file_in_use(f) is True
    finally:
        k32.CloseHandle(h)
    assert project_io.file_in_use(f) is False


def test_undo_restores_ids(xmcf):
    book = open_copy(xmcf)
    pid = items(book, 2, "photo")[0]["id"]
    book.set_geometry(pid, x_mm=50)
    book.undo()
    assert [i for i in items(book, 2) if i["id"] == pid][0]["x_mm"] == 15


def test_mcfx_roundtrip(tmp_path):
    src = make_mcfx(tmp_path / "Trip.mcfx")
    book = open_copy(src)
    assert book.loc.fmt == "mcfx" and book.loc.project_path.name == "Trip-mcp.mcfx"
    assert items(book, 2, "photo")[0]["file_found"]
    newp = make_photo(tmp_path / "new.jpg")
    book.add_photo(3, str(newp))
    book.add_text(3, "mcfx caption")
    res = book.save()
    assert res["mcfx_added_members"] == ["new.jpg"]
    con = sqlite3.connect(str(book.loc.project_path))
    names = {r[0] for r in con.execute("SELECT Filename FROM Files")}
    doc = con.execute("SELECT Data FROM Files WHERE Filename='data.mcf'").fetchone()[0]
    con.close()
    assert "new.jpg" in names and b"mcfx caption" in doc and MCP_ID_ATTR.encode() not in doc
    # Re-open the written container
    again = Book(project_io.prepare_project(book.loc.project_path, work_on_copy=False))
    assert any(i.get("text") == "mcfx caption" for i in items(again, 3, "text"))


def test_render_page(xmcf):
    book = open_copy(xmcf)
    png = render_page(book, 1, width_px=600)
    im = Image.open(io.BytesIO(png))
    assert im.size == (600, round(2970 * 600 / 2100))
    # photo area (20mm,20mm)-(140mm,100mm) should not be white
    px = im.getpixel((int(60 * 600 / 210), int(60 * 600 / 210)))
    assert px != (255, 255, 255)
    spread = Image.open(io.BytesIO(render_page(book, 2, width_px=800, spread=True)))
    assert spread.size[0] == 800


def test_create_draft_book(tmp_path):
    template = make_xmcf(tmp_path / "Template.xmcf", content_pages=6)
    # make the template empty like a fresh CEWE project
    book = open_copy(template)
    for p in book.page_ids():
        book.clear_page(p)
    book.save()
    folder = tmp_path / "photos"
    for k in range(9):
        make_photo(folder / f"img{k:02d}.jpg", (1200, 800) if k % 3 else (800, 1200))
    out = tmp_path / "Draft.xmcf"
    draft, summary = create_draft_book(str(book.loc.project_path), str(folder), str(out),
                                       photos_per_page=3, title="Summer 2026")
    assert summary["photos_found"] == 9 and summary["photos_not_placed"] == 0
    assert summary["pages_filled"] == [1, 2, 3]
    assert len(items(draft, 2, "photo")) == 3
    assert items(draft, "F", "text")[0]["text"] == "Summer 2026"
    assert (out / "data.mcf").exists()


def test_layout_outside_page_is_rejected(xmcf, tmp_path):
    """The upstream collage generator can overflow the page; such results must not be applied."""
    book = open_copy(xmcf)
    for k in range(3):
        book.add_photo(7, str(make_photo(tmp_path / f"r{k}.jpg")))
    before = items(book, 7)
    try:
        book.auto_layout(7, algorithm="collage", seed=1)
    except BookError as e:
        assert "outside the page" in str(e)
        assert items(book, 7) == before


def test_weights_persist_in_sidecar(xmcf):
    book = open_copy(xmcf)
    pid = items(book, 2, "photo")[0]["id"]
    book.set_weight(pid, 4)
    book.save()
    assert book.sidecar_path.exists() and book.sidecar_path.parent == book.loc.project_path.parent
    again = Book(project_io.prepare_project(book.loc.project_path, work_on_copy=False))
    assert items(again, 2, "photo")[0]["weight"] == 4


def test_cewe813_structure(tmp_path):
    """Smart-layout/spine areas are preserved and ignored; CRLF and the .mcfx document layout are kept."""
    src = make_mcfx(tmp_path / "Real.mcfx", cewe813=True)
    book = open_copy(src)
    assert book.crlf
    assert all(i["type"] in ("photo", "text") for p in book.page_ids() for i in items(book, p))
    assert [i["text"] for i in items(book, "F", "text")] == ["Cover title"]
    res = book.auto_layout("F", seed=1)                       # must not move spine areas
    spine = [a for a in book.root.iter("area") if a.get("areatype") == "spinetextarea"][0]
    assert spine.find("position").get("left") == "927.5"
    book.clear_page(4)
    assert len([a for a in book.geom(4).elem.findall("area") if a.get("areatype") == "smartlayoutarea"]) == 2
    book.move_spread(4, 2)
    book.save()
    con = sqlite3.connect(str(book.loc.project_path))
    doc, lm = con.execute("SELECT Data, LastModified FROM Files WHERE Filename='data.mcf'").fetchone()
    names = {r[0] for r in con.execute("SELECT Filename FROM Files")}
    con.close()
    assert len(doc) == 4 * 1024 * 1024 and lm == 0
    end = doc.find(b"</fotobook>")
    assert doc[end:end + 14] == b"</fotobook>\r\n\x00" and doc[end + 14:end + 20] == b"\xfb" * 6
    xml = doc[:end]
    assert b"\r\n" in xml and b"\n" not in xml.replace(b"\r\n", b"")
    assert {"data.mcf~", "folderid.xml"} <= names
