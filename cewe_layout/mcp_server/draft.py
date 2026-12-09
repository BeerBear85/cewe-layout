"""Create a draft photo book from a CEWE template project and a folder of photos.

A *template* is any project saved by the CEWE editor for the product you want (size, cover type,
paper, page count). Product and price information (article ids, cover geometry, spine width) are
product specific and only CEWE can create them correctly, so we never invent them: we copy the
template and fill its pages.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from .book import Book, BookError, scan_photo_folder
from . import project_io


def _chunk_by_date(photos: list[dict], per_page: int, gap_hours: float = 6.0) -> list[list[dict]]:
    """Group chronologically; start a new page after a time gap or when the page is full."""
    from datetime import datetime
    groups: list[list[dict]] = []
    cur: list[dict] = []
    last = None
    for p in photos:
        d = datetime.fromisoformat(p["date"]) if p.get("date") else None
        gap = d is not None and last is not None and (d - last).total_seconds() > gap_hours * 3600
        if cur and (len(cur) >= per_page or (gap and len(cur) >= max(1, per_page // 2))):
            groups.append(cur)
            cur = []
        cur.append(p)
        last = d or last
    if cur:
        groups.append(cur)
    return groups


def create_draft_book(template_path: str, photo_folder: str, output_path: Optional[str] = None,
                      photos_per_page: int = 4, title: Optional[str] = None, recursive: bool = False,
                      algorithm: str = "fan", seed: Optional[int] = 1,
                      start_page: int = 1, edge_gap_mm: float = 10.0, internal_gap_mm: float = 4.0) -> tuple[Book, dict]:
    if photos_per_page < 1 or photos_per_page > 20:
        raise BookError("photos_per_page must be between 1 and 20")
    photos = scan_photo_folder(photo_folder, recursive=recursive)
    if not photos:
        raise BookError(f"No photos found in {photo_folder}")
    loc = project_io.prepare_project(template_path, work_on_copy=True, copy_path=output_path)
    book = Book(loc)
    removed = book.remove_empty_placeholders()
    n = book.content_page_count()
    pages = [p for p in range(max(1, start_page), n + 1)]
    # Only use pages that are still empty
    empty_pages = [p for p in pages if not book._areas_of(book.geom(p))]   # system areas don't count
    groups = _chunk_by_date(photos, photos_per_page)
    used_pages = []
    leftovers: list[dict] = []
    for i, group in enumerate(groups):
        if i >= len(empty_pages):
            leftovers += group
            continue
        page = empty_pages[i]
        for p in group:
            book.add_photo(page, p["path"], weight=p["suggested_weight"], _snapshot=False)
        book.auto_layout(page, algorithm=algorithm, seed=seed, edge_gap_mm=edge_gap_mm,
                         internal_gap_mm=internal_gap_mm)
        used_pages.append(page)
    if title and "F" in book.page_ids():
        g = book.geom("F")
        book.add_text("F", title, x_mm=g.width / 10 * 0.1, y_mm=g.height / 10 * 0.75,
                      width_mm=g.width / 10 * 0.8, font_size_pt=28, align="center")
    book._undo.clear()
    save = book.save(allow_while_cewe_running=True)
    summary = {
        "project": loc.describe(),
        "photos_found": len(photos),
        "pages_filled": used_pages,
        "empty_placeholders_removed": removed,
        "photos_not_placed": len(leftovers),
        "save": save,
    }
    if leftovers:
        need = len(_chunk_by_date(leftovers, photos_per_page))
        summary["advice"] = (f"{len(leftovers)} photos did not fit. Add about {need} pages in CEWE "
                             f"(or raise photos_per_page) and run fill_pages_from_folder again.")
    return book, summary
