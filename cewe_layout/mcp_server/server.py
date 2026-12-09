"""Local MCP server (stdio) for creating and editing CEWE photo books.

Start with:  python -m cewe_layout.mcp_server     (or the `cewe-mcp` console script)
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any, Optional

import functools
from pathlib import Path

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server, Image
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server, Image  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

from . import project_io
from .book import Book, BookError, ALGORITHMS, scan_photo_folder
from .render import render_page as _render
from .draft import create_draft_book as _create_draft

# stdout is the MCP channel: log to stderr only
logging.basicConfig(stream=sys.stderr, level=os.environ.get("CEWE_MCP_LOGLEVEL", "WARNING"))

INSTRUCTIONS = """\
Edit CEWE photo book projects (.mcf, .xmcf folders, experimental .mcfx) on the local disk.
Workflow: open_book -> book_overview / get_page / render_page -> edit tools -> render_page to check
-> save_book. Coordinates are millimetres from the top-left corner of the page. Item ids (img12,
txt3) come from get_page and render_page labels and stay stable while the book is open.
By default open_book works on a copy named '<name>-mcp'; the original is never touched.
Layout weights: 1 = normal, 2-3 = larger, 4-6 = hero photo. auto_layout uses QLayout's algorithms.
The user must close the book in the CEWE editor before saving here, and must reopen it in CEWE
afterwards (CEWE does not reload files). Ordering and payment are done manually in CEWE.
"""

mcp = _Server("cewe-photobook", instructions=INSTRUCTIONS)

# Errors the assistant should see verbatim (the SDK hides messages of unexpected exceptions)
_USER_ERRORS = (BookError, project_io.ProjectConflictError, project_io.CeweRunningError,
                FileNotFoundError, FileExistsError, NotADirectoryError, PermissionError, ValueError)


def tool(**kwargs):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            try:
                result = fn(*a, **kw)
            except _USER_ERRORS as e:
                raise ToolError(f"{type(e).__name__}: {e}") from e
            b = _state["book"]
            if isinstance(result, dict) and b is not None and fn.__name__ not in ("save_book", "reload_book"):
                try:
                    changed = project_io.check_unchanged(b.loc)
                except OSError:
                    changed = None
                if changed:
                    result["warning_file_changed_on_disk"] = (
                        changed + " Probably saved from CEWE. Ask the user whether to reload_book (keep CEWE's "
                        "version, lose unsaved assistant edits) or save_book(force=true) (keep the assistant's "
                        "version).")
            return result
        return mcp.tool(**kwargs)(wrapper)
    return deco

_state: dict[str, Any] = {"book": None}


def _book() -> Book:
    b = _state["book"]
    if b is None:
        raise BookError("No book is open. Call open_book first.")
    return b


def _check_switch(discard_unsaved: bool):
    b = _state["book"]
    if b is not None and b.dirty and not discard_unsaved:
        raise BookError("The open book has unsaved changes. Call save_book, or pass discard_unsaved=true.")


# ------------------------------------------------------------------------------------- books
@tool()
def open_book(path: str, work_on_copy: bool = True, copy_path: Optional[str] = None,
              discard_unsaved: bool = False) -> dict:
    """Open a CEWE project: a .mcf file, a .xmcf folder (or folder containing data.mcf), or a .mcfx file.

    work_on_copy=true (default) copies the project to '<name>-mcp...' next to the original and edits
    the copy. Set false only when the user explicitly wants to edit the original.
    """
    _check_switch(discard_unsaved)
    loc = project_io.prepare_project(path, work_on_copy=work_on_copy, copy_path=copy_path)
    book = Book(loc)
    _state["book"] = book
    ov = book.overview()
    ov["pages"] = ov["pages"][:12] + ([{"more": len(ov["pages"]) - 12}] if len(ov["pages"]) > 12 else [])
    return ov


@tool()
def reload_book(discard_unsaved: bool = False) -> dict:
    """Re-read the open project from disk (e.g. after it was edited and saved in CEWE)."""
    b = _book()
    _check_switch(discard_unsaved)
    loc = b.loc
    if loc.fmt == project_io.FORMAT_MCFX:
        loc = project_io.prepare_project(loc.project_path, work_on_copy=False)
        loc.is_copy, loc.source_path = b.loc.is_copy, b.loc.source_path
    else:
        loc.fingerprint = project_io.fingerprint(loc)
    _state["book"] = Book(loc)
    return _state["book"].overview()


@tool()
def book_overview() -> dict:
    """Summary of the open book: product, CEWE version that saved it, page list with photo/text counts."""
    return _book().overview()


@tool()
def get_page(page: str) -> dict:
    """List all items on a page with ids, type, position/size in mm, file names, texts and weights.

    page: 'F' (front cover), 'B' (back cover), 0 (inside front cover), 1..N, N+1 (inside back cover).
    """
    return _book().page_info(page)


@tool()
def render_page(page: str, width_px: int = 1000, show_labels: bool = True, spread: bool = False):
    """Return a PNG preview of a page (or the whole two-page spread) with item ids drawn on it.

    The preview is approximate: real photos and crops, plain text, no CEWE backgrounds/clipart.
    """
    width_px = max(200, min(int(width_px), 2400))
    return Image(data=_render(_book(), page, width_px, show_labels, spread), format="png")


# ------------------------------------------------------------------------------------- photos
@tool(name="scan_photo_folder")
def scan_photo_folder_tool(folder: str, recursive: bool = False) -> dict:
    """List photos in a local folder (sorted by capture date) with size, orientation, star rating and
    suggested layout weight. Use the returned paths with add_photos."""
    photos = scan_photo_folder(folder, recursive)
    return {"folder": folder, "count": len(photos), "photos": photos}


@tool()
def add_photos(page: str, paths: list[str], auto_layout: bool = True,
               weights: Optional[list[float]] = None) -> dict:
    """Copy photos into the project and place them on a page. With auto_layout=true the page is then
    laid out with the Fan algorithm (existing items on the page are included)."""
    b = _book()
    added = []
    b._snapshot()
    for i, p in enumerate(paths):
        w = weights[i] if weights and i < len(weights) else None
        added.append(b.add_photo(page, p, weight=w, _snapshot=False))
    result: dict[str, Any] = {"added": added}
    if auto_layout:
        result["layout"] = b.auto_layout(page)
    return result


@tool()
def add_photo(page: str, path: str, x_mm: Optional[float] = None, y_mm: Optional[float] = None,
              width_mm: Optional[float] = None, height_mm: Optional[float] = None,
              weight: Optional[float] = None) -> dict:
    """Place one photo at an exact position (mm). Missing size keeps the photo's aspect ratio."""
    return _book().add_photo(page, path, x_mm, y_mm, width_mm, height_mm, weight)


@tool()
def replace_photo(item_id: str, path: str) -> dict:
    """Swap the image inside an existing photo frame (frame position is kept, crop is re-centred)."""
    return _book().replace_photo(item_id, path)


@tool()
def remove_item(item_id: str) -> dict:
    """Remove a photo, text box or decoration from the book (photo files stay on disk)."""
    return _book().remove_item(item_id)


@tool()
def set_item_geometry(item_id: str, x_mm: Optional[float] = None, y_mm: Optional[float] = None,
                      width_mm: Optional[float] = None, height_mm: Optional[float] = None,
                      keep_aspect: bool = True) -> dict:
    """Move and/or resize an item. Give only the values to change. When only width or height is given
    and keep_aspect=true, the other follows. Pure resizes keep the user's crop/zoom."""
    return _book().set_geometry(item_id, x_mm, y_mm, width_mm, height_mm, keep_aspect)


@tool()
def scale_item(item_id: str, factor: float, anchor: str = "center") -> dict:
    """Make an item larger (factor>1) or smaller (<1), keeping its centre (or top-left)."""
    return _book().scale_item(item_id, factor, anchor)


@tool()
def bring_to_front(item_id: str) -> dict:
    """Put an item above all other items on its page."""
    return _book().bring_to_front(item_id)


@tool()
def move_item_to_page(item_id: str, page: str, x_mm: Optional[float] = None,
                      y_mm: Optional[float] = None) -> dict:
    """Move an item to another page (keeps size, shrinks if it does not fit)."""
    return _book().move_item_to_page(item_id, page, x_mm, y_mm)


# ------------------------------------------------------------------------------------- text
@tool()
def add_text(page: str, text: str, x_mm: Optional[float] = None, y_mm: Optional[float] = None,
             width_mm: Optional[float] = None, height_mm: Optional[float] = None,
             font_size_pt: float = 14, font_family: str = "CEWE Head", align: str = "left",
             color: Optional[str] = None, bold: bool = False, italic: bool = False) -> dict:
    """Add a text box (caption, title). Without a position it goes centred near the bottom of the page.
    Use '\\n' for line breaks. color as '#RRGGBB'. align: left|center|right."""
    return _book().add_text(page, text, x_mm, y_mm, width_mm, height_mm, font_size_pt, font_family,
                            align, color, bold, italic)


@tool()
def edit_text(item_id: str, text: Optional[str] = None, font_size_pt: Optional[float] = None,
              color: Optional[str] = None, align: Optional[str] = None) -> dict:
    """Change the text and/or size/colour/alignment of a text box, keeping its other styling."""
    return _book().edit_text(item_id, text, font_size_pt, color, align)


# ------------------------------------------------------------------------------------- layout
@tool()
def set_weight(item_id: str, weight: float) -> dict:
    """Set the layout weight (importance) of a photo or text box used by auto_layout.
    1 = normal, 2-3 = larger, 4-6 = hero photo."""
    return _book().set_weight(item_id, weight)


@tool()
def auto_layout(page: str, algorithm: str = "fan", weights: Optional[dict[str, float]] = None,
                edge_gap_mm: Optional[float] = None, internal_gap_mm: float = 4.0,
                include_texts: bool = True, seed: Optional[int] = None, spread: bool = False,
                attempts: int = 8) -> dict:
    """Re-arrange all photos (and text boxes) on a page with QLayout's algorithms.

    algorithm: fan (default, genetic algorithm honouring weights), collage, gridify, gap_perfecter,
    long_gap_perfecter, tree_builder. weights: {item_id: weight}. edge_gap_mm: page margin (-3 = full
    bleed; default 10, covers -3). spread=true lays out both pages of the spread as one canvas.
    Without seed, `attempts` random runs are made and the best one (QLayout's cost function: empty space
    and weight match) is kept; the result reports the seed and empty space. Give a seed to reproduce a
    layout; call again without seed for an alternative; use undo to go back.
    """
    return _book().auto_layout(page, algorithm, weights, edge_gap_mm, internal_gap_mm, include_texts,
                               seed, spread, attempts)


@tool()
def list_layout_algorithms() -> dict:
    """Describe the available layout algorithms."""
    return ALGORITHMS


# ------------------------------------------------------------------------------------- pages
@tool()
def move_spread(spread_page: int, before_page: Optional[int] = None) -> dict:
    """Move a two-page spread (identified by any of its pages) so it comes before the spread that
    contains before_page (omit before_page to move it to the end). Moves photos, texts and backgrounds."""
    return _book().move_spread(spread_page, before_page)


@tool()
def swap_pages(page_a: str, page_b: str) -> dict:
    """Swap the photos/texts of two pages (backgrounds stay where they are)."""
    return _book().swap_pages(page_a, page_b)


@tool()
def clear_page(page: str, keep_texts: bool = False) -> dict:
    """Remove all items from a page."""
    return _book().clear_page(page, keep_texts)


@tool()
def undo() -> dict:
    """Undo the last change (up to 30 steps) of the open book."""
    left = _book().undo()
    return {"undone": True, "remaining_undo_steps": left}


# ------------------------------------------------------------------------------------- files
@tool()
def save_book(force: bool = False, allow_while_cewe_running: bool = False) -> dict:
    """Write the open book to disk (atomic write, timestamped backup in .cewe-mcp-backups).

    Refuses if the file was changed by another program since it was opened (use reload_book, or
    force=true to overwrite) or if the file is held open by CEWE. While CEWE is running it saves with a
    warning (set CEWE_MCP_WHEN_CEWE_RUNNING=refuse to block instead). Tell the user to reopen the book
    in CEWE afterwards.
    """
    return _book().save(force=force, allow_while_cewe_running=allow_while_cewe_running)


@tool()
def check_status() -> dict:
    """Show open book, unsaved changes, whether the file changed on disk and whether CEWE is running."""
    b = _state["book"]
    info: dict[str, Any] = {"cewe_processes": project_io.running_cewe_processes(),
                            "when_cewe_running": project_io.when_cewe_running_policy()}
    if b is not None:
        info["file_open_in_other_program"] = project_io.file_in_use(Path(b.loc.fingerprint["path"]))
        info["project"] = b.loc.describe()
        info["unsaved_changes"] = b.dirty
        info["changed_on_disk"] = project_io.check_unchanged(b.loc)
    return info


@tool()
def create_book_from_template(template_path: str, output_path: str, clear_content: bool = True,
                              discard_unsaved: bool = False) -> dict:
    """Start a new book by copying a project saved by CEWE (the template defines product, size, cover
    and page count). With clear_content=true all photos and texts on content pages are removed."""
    _check_switch(discard_unsaved)
    loc = project_io.prepare_project(template_path, work_on_copy=True, copy_path=output_path)
    book = Book(loc)
    removed = 0
    if clear_content:
        for p in book.page_ids():
            if isinstance(p, int):
                removed += book.clear_page(p)["removed"]
        book._undo.clear()
        book.save(allow_while_cewe_running=True)
    _state["book"] = book
    ov = book.overview()
    ov["items_removed"] = removed
    return ov


@tool()
def create_draft_book(template_path: str, photo_folder: str, output_path: Optional[str] = None,
                      photos_per_page: int = 4, title: Optional[str] = None, recursive: bool = False,
                      discard_unsaved: bool = False) -> dict:
    """Create a draft book: copy a CEWE template project, put the folder's photos chronologically on
    the empty pages (about photos_per_page each, new page after a time gap), weight 4/5-star photos
    higher, lay out every page and optionally put a title on the front cover. Saves the new project."""
    _check_switch(discard_unsaved)
    book, summary = _create_draft(template_path, photo_folder, output_path, photos_per_page, title, recursive)
    _state["book"] = book
    return summary


@tool()
def inspect_project_file(path: str) -> dict:
    """Report the format of a CEWE project file without opening it for editing (for compatibility
    checks): format, CEWE version that saved it and, for .mcfx, the container layout."""
    from pathlib import Path
    from lxml import etree
    p = Path(path).expanduser().resolve()
    fmt = project_io.detect_format(p)
    out: dict[str, Any] = {"path": str(p), "format": fmt}
    if fmt == project_io.FORMAT_MCFX:
        out["sqlite_tables"] = project_io.mcfx_table_info(p)
        members = project_io.mcfx_list_members(p)
        out["members"] = len(members)
        out["documents"] = [m for m in members if m["name"].lower().endswith(".mcf")]
        return out
    mcf = project_io._mcf_in_folder(p) if p.is_dir() else p
    root = etree.parse(str(mcf)).getroot()
    sv = root.find("savingVersion")
    out.update({
        "root": root.tag,
        "productname": root.get("productname"),
        "imagedir": root.get("imagedir"),
        "programversion": sv.get("programversion") if sv is not None else None,
        "compatibilityVersion": sv.get("compatibilityVersion") if sv is not None else None,
        "pages": len(root.findall(".//page")),
    })
    return out


def main():
    mcp.run("stdio")


if __name__ == "__main__":
    main()
