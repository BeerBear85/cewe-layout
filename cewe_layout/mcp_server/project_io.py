"""File-level handling of CEWE projects for the MCP server (no GUI code).

Responsibilities:
- Detect the project format (.mcf file, .xmcf / unpacked folder, .mcfx SQLite container).
- Create a working copy so the user's original project is never modified by default.
- Fingerprint files so we can refuse to overwrite changes made by CEWE (lost-update protection).
- Save atomically (temp file + os.replace) and keep timestamped backups.
- Read and (experimentally) write .mcfx containers.

The .mcfx layout handled here: an SQLite database with a table ``Files`` whose rows hold
``Filename``, ``Data`` (BLOB) and ``LastModified`` (epoch milliseconds). Exactly one member is
the ``.mcf`` XML document; the other members are the images it references. The document BLOB can
contain trailing padding after ``</fotobook>``. This was derived from inspecting the format and
from public descriptions; it is NOT an official CEWE specification.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional

logger = logging.getLogger(__name__)

FORMAT_MCF = "mcf"        # single .mcf XML file (images in a sibling folder, see 'imagedir')
FORMAT_XMCF = "xmcf"      # folder containing data.mcf and images (".xmcf" bundle or unpacked folder)
FORMAT_MCFX = "mcfx"      # SQLite container (CEWE's newest default format)

BACKUP_DIR_NAME = ".cewe-mcp-backups"
WORK_SUFFIX = "-mcp"

# Process names (case-insensitive substrings) that indicate CEWE's editor is running.
# The editor is white-labelled by many retailers, so this list is deliberately broad and can be
# extended with the CEWE_PROCESS_PATTERNS environment variable (comma separated).
DEFAULT_CEWE_PROCESS_PATTERNS = (
    "cewe", "fotowelt", "fotobuch", "fotobog", "fotoboek", "photobook", "hps_", "mein cewe",
)


class ProjectConflictError(RuntimeError):
    """Raised when the project on disk changed since it was loaded (e.g. CEWE saved it)."""


class CeweRunningError(RuntimeError):
    """Raised when saving while the CEWE editor appears to be running."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_format(path: Path) -> str:
    path = Path(path)
    if path.is_dir():
        return FORMAT_XMCF
    suffix = path.suffix.lower()
    if suffix == ".mcfx":
        return FORMAT_MCFX
    if suffix == ".mcf":
        if path.name.lower() == "data.mcf":
            return FORMAT_XMCF
        return FORMAT_MCF
    # Sniff: SQLite header or XML
    with open(path, "rb") as fh:
        head = fh.read(16)
    if head.startswith(b"SQLite format 3"):
        return FORMAT_MCFX
    return FORMAT_MCF


# ---------------------------------------------------------------------------------------------
# .mcfx (SQLite) support
# ---------------------------------------------------------------------------------------------

def _safe_member_path(name: str) -> Path:
    portable = name.replace("\\", "/")
    parts = portable.split("/")
    if (not portable or portable.startswith("/") or ":" in portable
            or any(p in ("", ".", "..") for p in parts)):
        raise ValueError(f"Unsafe member name in .mcfx: {name!r}")
    return Path(*PurePosixPath(portable).parts)


def mcfx_list_members(mcfx_path: Path) -> list[dict]:
    with closing(sqlite3.connect(Path(mcfx_path).resolve().as_uri() + "?mode=ro", uri=True)) as con:
        rows = con.execute("SELECT Filename, LastModified, length(Data) FROM Files").fetchall()
    return [{"name": r[0], "last_modified": r[1], "size": r[2]} for r in rows]


def mcfx_table_info(mcfx_path: Path) -> dict:
    """Describe the SQLite schema (used for compatibility reports)."""
    with closing(sqlite3.connect(Path(mcfx_path).resolve().as_uri() + "?mode=ro", uri=True)) as con:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        info = {}
        for t in tables:
            info[t] = [
                {"name": c[1], "type": c[2], "notnull": bool(c[3]), "default": c[4], "pk": bool(c[5])}
                for c in con.execute(f'PRAGMA table_info("{t}")')
            ]
    return info


def mcfx_extract(mcfx_path: Path, dest_dir: Path) -> tuple[Path, str]:
    """Extract all members of an .mcfx into dest_dir. Returns (path_to_mcf, mcf_member_name)."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    mcf_member = None
    with closing(sqlite3.connect(Path(mcfx_path).resolve().as_uri() + "?mode=ro", uri=True)) as con:
        names = [r[0] for r in con.execute("SELECT Filename FROM Files")]
        docs = [n for n in names if n.lower().endswith(".mcf")]
        if len(docs) != 1:
            raise ValueError(f".mcfx must contain exactly one .mcf document, found {docs}")
        mcf_member = docs[0]
        for name in names:
            rel = _safe_member_path(name)
            target = (dest_dir / rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            data = con.execute("SELECT Data FROM Files WHERE Filename = ?", (name,)).fetchone()[0]
            if data is None:
                data = b""
            if name == mcf_member:
                end = data.find(b"</fotobook>")
                if end == -1:
                    raise ValueError("The .mcf document inside the .mcfx has no </fotobook> end tag")
                data = data[: end + len(b"</fotobook>")]
            target.write_bytes(bytes(data))
    return dest_dir / _safe_member_path(mcf_member), mcf_member


MCFX_DOC_BLOCK = 4 * 1024 * 1024
MCFX_DOC_PAD = b"\xfb"


def document_blob(xml_bytes: bytes, reserved: int = 0) -> bytes:
    """Lay out the XML like CEWE 8.1.3 does in .mcfx: '...</fotobook>' + CRLF + NUL, then 0xFB padding
    up to the reserved size (4 MiB blocks). Observed in a project saved by CEWE.DK Fotoprogram 8.1.3."""
    end = xml_bytes.rfind(b"</fotobook>")
    if end == -1:
        raise ValueError("document has no </fotobook> end tag")
    body = xml_bytes[: end + len(b"</fotobook>")] + b"\r\n\x00"
    size = max(reserved, MCFX_DOC_BLOCK)
    while size < len(body):
        size += MCFX_DOC_BLOCK
    return body + MCFX_DOC_PAD * (size - len(body))


def mcfx_write(template_mcfx: Path, out_mcfx: Path, mcf_member: str, mcf_bytes: bytes,
               extracted_dir: Path) -> dict:
    """EXPERIMENTAL: write a new .mcfx based on template_mcfx.

    The template database is copied, the XML document row is replaced and any file in
    extracted_dir that is not yet a member (newly added photos) is inserted. Existing image rows
    are left untouched. The result is written to a temp file and atomically moved into place.
    """
    template_mcfx = Path(template_mcfx)
    out_mcfx = Path(out_mcfx)
    tmp = out_mcfx.with_name(out_mcfx.name + ".tmp")
    shutil.copy2(template_mcfx, tmp)
    now_ms = int(time.time() * 1000)
    added = []
    try:
        with closing(sqlite3.connect(str(tmp))) as con:
            cols = {c[1]: c for c in con.execute('PRAGMA table_info("Files")')}
            required = [name for name, c in cols.items()
                        if c[3] and c[4] is None and not c[5] and name not in ("Filename", "Data", "LastModified")]
            existing = {r[0] for r in con.execute("SELECT Filename FROM Files")}
            old = con.execute("SELECT length(Data) FROM Files WHERE Filename = ?", (mcf_member,)).fetchone()
            doc = document_blob(mcf_bytes, old[0] if old and old[0] else 0)
            with con:
                # LastModified of the document row is left as CEWE wrote it (CEWE 8.1.3 writes 0 there)
                con.execute("UPDATE Files SET Data = ? WHERE Filename = ?", (sqlite3.Binary(doc), mcf_member))
                for f in sorted(Path(extracted_dir).rglob("*")):
                    if not f.is_file():
                        continue
                    rel = f.relative_to(extracted_dir).as_posix()
                    if rel in existing or rel.startswith(BACKUP_DIR_NAME) or rel.lower().endswith(".mcf"):
                        continue
                    if required:
                        raise RuntimeError(
                            f"Cannot add {rel} to .mcfx: table Files has extra required columns {required}")
                    con.execute("INSERT INTO Files (Filename, Data, LastModified) VALUES (?, ?, ?)",
                                (rel, sqlite3.Binary(f.read_bytes()), now_ms))
                    added.append(rel)
            con.execute("PRAGMA integrity_check")
        os.replace(tmp, out_mcfx)
    finally:
        if tmp.exists():
            tmp.unlink()
    return {"path": str(out_mcfx), "added_members": added}


# ---------------------------------------------------------------------------------------------
# Project locations, working copies, fingerprints
# ---------------------------------------------------------------------------------------------

@dataclass
class ProjectLocation:
    """Where a project lives and how it is stored."""
    source_path: Path            # what the user passed in (original project)
    fmt: str                     # FORMAT_*
    project_path: Path           # the project we edit (original or working copy)
    mcf_path: Path               # the XML document we parse and write
    base_dir: Path               # directory image paths are resolved against
    is_copy: bool
    mcfx_member: Optional[str] = None     # for .mcfx: name of the XML member
    fingerprint: dict = field(default_factory=dict)

    def describe(self) -> dict:
        return {
            "source_path": str(self.source_path),
            "format": self.fmt,
            "project_path": str(self.project_path),
            "mcf_path": str(self.mcf_path),
            "working_on_copy": self.is_copy,
        }


def _mcf_in_folder(folder: Path) -> Path:
    cand = folder / "data.mcf"
    if cand.exists():
        return cand
    found = sorted(folder.glob("*.mcf"))
    if found:
        return found[0]
    raise FileNotFoundError(f"No .mcf file found in folder {folder}")


def _imagedir_of(mcf_path: Path) -> str:
    """Read the fotobook 'imagedir' attribute without parsing the whole file."""
    from lxml import etree
    for _event, elem in etree.iterparse(str(mcf_path), events=("start",)):
        return elem.get("imagedir") or ""
    return ""


def default_copy_path(source: Path, fmt: str) -> Path:
    source = Path(source)
    if fmt == FORMAT_XMCF:
        folder = source if source.is_dir() else source.parent
        if folder.suffix.lower() == ".xmcf":
            return folder.with_name(folder.stem + WORK_SUFFIX + ".xmcf")
        return folder.with_name(folder.name + WORK_SUFFIX)
    return source.with_name(source.stem + WORK_SUFFIX + source.suffix)


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if path.suffix:
        return path.with_name(f"{path.stem}-{stamp}{path.suffix}")
    return path.with_name(f"{path.name}-{stamp}")


def work_dir_for_mcfx(mcfx_path: Path) -> Path:
    return Path(mcfx_path).with_name(Path(mcfx_path).name + ".mcp-extracted")


def prepare_project(path: str | os.PathLike, work_on_copy: bool = True,
                    copy_path: Optional[str] = None) -> ProjectLocation:
    """Resolve a project and (by default) create a working copy of it.

    - .xmcf / folder: the whole folder is copied.
    - .mcf: the file is copied; if the file references a relative 'imagedir' folder, that folder
      is copied too and the copy keeps the same relative name (we place the copy next to the
      original under a new name and rewrite 'imagedir' on first save via the caller).
    - .mcfx: the container is copied, then extracted into '<name>.mcfx.mcp-extracted/'.
    """
    src = Path(path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Project not found: {src}")
    if src.is_file() and src.name.lower() == "data.mcf":
        src = src.parent
    fmt = detect_format(src)

    if work_on_copy:
        target = Path(copy_path).expanduser().resolve() if copy_path else _unique(default_copy_path(src, fmt))
        if target.exists():
            raise FileExistsError(f"Copy target already exists: {target}")
        if fmt == FORMAT_XMCF:
            shutil.copytree(src, target, ignore=shutil.ignore_patterns(BACKUP_DIR_NAME))
        elif fmt == FORMAT_MCF:
            shutil.copy2(src, target)
            imagedir = _imagedir_of(src)
            if imagedir and not os.path.isabs(imagedir):
                src_imgs = src.parent / imagedir
                if src_imgs.is_dir():
                    new_name = imagedir
                    # Keep the CEWE naming scheme "<stem>_<suffix>" when the folder starts with the stem
                    if imagedir.startswith(src.stem):
                        new_name = target.stem + imagedir[len(src.stem):]
                    dst_imgs = target.parent / new_name
                    if dst_imgs.exists():
                        raise FileExistsError(f"Image folder for the copy already exists: {dst_imgs}")
                    shutil.copytree(src_imgs, dst_imgs)
                    if new_name != imagedir:
                        _rewrite_imagedir(target, new_name)
        else:  # mcfx
            shutil.copy2(src, target)
        project_path = target
    else:
        project_path = src

    if fmt == FORMAT_XMCF:
        mcf_path = _mcf_in_folder(project_path)
        loc = ProjectLocation(src, fmt, project_path, mcf_path, mcf_path.parent, work_on_copy)
    elif fmt == FORMAT_MCF:
        loc = ProjectLocation(src, fmt, project_path, project_path, project_path.parent, work_on_copy)
    else:
        extract_dir = work_dir_for_mcfx(project_path)
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        mcf_path, member = mcfx_extract(project_path, extract_dir)
        loc = ProjectLocation(src, fmt, project_path, mcf_path, mcf_path.parent, work_on_copy, member)
    loc.fingerprint = fingerprint(loc)
    return loc


def _rewrite_imagedir(mcf_file: Path, new_imagedir: str) -> None:
    from lxml import etree
    tree = etree.parse(str(mcf_file))
    tree.getroot().set("imagedir", new_imagedir)
    tree.write(str(mcf_file), encoding=tree.docinfo.encoding or "UTF-8", xml_declaration=True)


def fingerprint(loc: ProjectLocation) -> dict:
    """Fingerprint of the files that CEWE could overwrite."""
    target = loc.project_path if loc.fmt == FORMAT_MCFX else loc.mcf_path
    st = target.stat()
    return {"path": str(target), "sha256": sha256_file(target), "mtime": st.st_mtime, "size": st.st_size}


def check_unchanged(loc: ProjectLocation) -> Optional[str]:
    """Return a message if the project changed on disk since it was loaded/saved, else None."""
    target = Path(loc.fingerprint["path"])
    if not target.exists():
        return f"{target} no longer exists"
    st = target.stat()
    if st.st_size == loc.fingerprint["size"] and st.st_mtime == loc.fingerprint["mtime"]:
        return None
    if sha256_file(target) != loc.fingerprint["sha256"]:
        return (f"{target} was modified by another program after it was loaded "
                f"(last modified {datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M:%S}).")
    return None


def make_backup(loc: ProjectLocation, keep: int = 20) -> Optional[Path]:
    target = Path(loc.fingerprint["path"])
    if not target.exists():
        return None
    bdir = loc.project_path.parent / BACKUP_DIR_NAME if loc.fmt != FORMAT_XMCF else loc.project_path / BACKUP_DIR_NAME
    bdir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dst = bdir / f"{target.stem}.{stamp}{target.suffix}"
    shutil.copy2(target, dst)
    backups = sorted(bdir.glob(f"{target.stem}.*{target.suffix}"))
    for old in backups[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass
    return dst


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".mcp-tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------
# CEWE process detection
# ---------------------------------------------------------------------------------------------

def _process_patterns() -> list[str]:
    extra = os.environ.get("CEWE_PROCESS_PATTERNS", "")
    pats = list(DEFAULT_CEWE_PROCESS_PATTERNS)
    pats += [p.strip().lower() for p in extra.split(",") if p.strip()]
    return pats


def running_cewe_processes() -> list[str]:
    """Best-effort list of running processes that look like the CEWE editor."""
    names: list[str] = []
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                 timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            for line in out.splitlines():
                if line.startswith('"'):
                    names.append(line.split('","')[0].strip('"'))
        else:
            out = subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True, text=True, timeout=15).stdout
            names = [os.path.basename(l.strip()) for l in out.splitlines() if l.strip()]
    except Exception as e:  # pragma: no cover - platform dependent
        logger.debug(f"Process listing failed: {e}")
        return []
    pats = _process_patterns()
    me = {"python", "python.exe", "pythonw.exe"}
    hits = sorted({n for n in names
                   if n.lower() not in me and not n.lower().startswith(("cewe-mcp", "cewe_mcp", "cewe-layout"))
                   and any(p in n.lower() for p in pats)})
    return hits


def file_in_use(path: Path) -> Optional[bool]:
    """True if another process holds the file open without sharing (Windows only, else None).

    Uses CreateFileW with share mode 0, which fails with ERROR_SHARING_VIOLATION (32) when any other
    process has the file open. Non-destructive: the handle is closed immediately.
    """
    if not sys.platform.startswith("win"):
        return None
    path = Path(path)
    if not path.is_file():
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    GENERIC_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL = 0x80000000, 3, 0x80
    h = k32.CreateFileW(str(path), GENERIC_READ, 0, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    INVALID = wintypes.HANDLE(-1).value
    if h == INVALID or h is None:
        return ctypes.get_last_error() == 32
    k32.CloseHandle(h)
    return False


def when_cewe_running_policy() -> str:
    """'warn' (default: save, but report) or 'refuse' (env CEWE_MCP_WHEN_CEWE_RUNNING)."""
    v = os.environ.get("CEWE_MCP_WHEN_CEWE_RUNNING", "warn").strip().lower()
    return v if v in ("warn", "refuse") else "warn"
