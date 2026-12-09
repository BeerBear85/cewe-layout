"""Tests against a real project saved by CEWE.DK Fotoprogram 8.1.3 (.mcfx).

tests/mcp/data/cewe813-minimal.mcfx.gz is a real CEWE file (product ALB15, one photo on the back
cover) where the private photo was replaced by a generated test image and local paths were removed.
It is stored gzipped because the 4 MiB data.mcf padding compresses to almost nothing.
"""
import gzip
import shutil
import sqlite3
from pathlib import Path

import pytest

from cewe_layout.mcp_server import project_io
from cewe_layout.mcp_server.book import Book, MCP_ID_ATTR

from .fixtures import make_photo

FIXTURE = Path(__file__).parent / "data" / "cewe813-minimal.mcfx.gz"


@pytest.fixture(autouse=True)
def no_cewe(monkeypatch):
    monkeypatch.setattr(project_io, "running_cewe_processes", lambda: [])


@pytest.fixture
def real_mcfx(tmp_path):
    dst = tmp_path / "Real.mcfx"
    with gzip.open(FIXTURE, "rb") as fi, open(dst, "wb") as fo:
        shutil.copyfileobj(fi, fo)
    return dst


def members(path):
    con = sqlite3.connect(str(path))
    rows = {r[0]: (r[1], r[2]) for r in con.execute("SELECT Filename, Data, LastModified FROM Files")}
    con.close()
    return rows


def photos(book, page):
    return [i for i in book.page_info(page)["items"] if i["type"] == "photo"]


def test_real_fixture_overview(real_mcfx):
    book = Book(project_io.prepare_project(real_mcfx, work_on_copy=True))
    ov = book.overview()
    assert ov["product"] == "ALB15"
    assert ov["cewe_program_version"].startswith("8.1.3")
    assert ov["content_pages"] == 26 and ov["page_size_mm"] == [205.0, 270.0]
    assert book.crlf
    back = photos(book, "B")
    assert len(back) == 1 and back[0]["file_found"]


def test_real_fixture_edit_save_reopen(real_mcfx, tmp_path):
    before = members(real_mcfx)
    book = Book(project_io.prepare_project(real_mcfx, work_on_copy=True))
    book.add_text(1, "Fixture caption\nline two", align="center")
    book.add_photo(2, str(make_photo(tmp_path / "extra.jpg")))
    photo_id = photos(book, "B")[0]["id"]
    book.scale_item(photo_id, 0.8)
    res = book.save()
    assert res["mcfx_added_members"] == ["extra.jpg"]

    after = members(book.loc.project_path)
    # Every original member is kept; only data.mcf changed and the new photo was added
    assert set(before) | {"extra.jpg"} == set(after)
    for name, (data, lm) in before.items():
        if name != "data.mcf":
            assert after[name] == (data, lm), name
    doc, lm = after["data.mcf"]
    assert lm == 0 and len(doc) == len(before["data.mcf"][0]) == 4 * 1024 * 1024
    end = doc.find(b"</fotobook>")
    assert doc[end:end + 14] == b"</fotobook>\r\n\x00" and set(doc[end + 14:]) == {0xFB}
    xml = doc[:end]
    assert MCP_ID_ATTR.encode() not in xml and b"\n" not in xml.replace(b"\r\n", b"")
    con = sqlite3.connect(str(book.loc.project_path))
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    con.close()

    again = Book(project_io.prepare_project(book.loc.project_path, work_on_copy=False))
    texts = [i["text"] for i in again.page_info(1)["items"] if i["type"] == "text"]
    assert "Fixture caption\nline two" in texts
    assert len(photos(again, 2)) == 1 and photos(again, 2)[0]["file_found"]
    assert members(real_mcfx) == before  # original untouched
