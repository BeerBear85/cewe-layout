# CEWE photo book MCP server

A local [Model Context Protocol](https://modelcontextprotocol.io) server (stdio transport) that lets an
AI assistant open, inspect, preview, edit and create CEWE photo book projects on your own computer.
It reuses QLayout's parser, layout algorithms and file-writing helpers; the QLayout GUI is unchanged.

You describe changes in natural language, for example *"make the photo of the children larger on page 8"*;
the assistant looks at the page (`render_page`), finds the item id, and calls the edit tools.

> **Status (December 2026):** automated tests on synthetic projects (Linux + Windows) plus a first manual
> check with **CEWE.DK Fotoprogram 8.1.3 on Windows**: copies of a real `.mcf` and `.mcfx` project edited
> by the server open correctly in CEWE. See [Compatibility](#compatibility-what-is-verified-and-what-is-not).

## How it works with CEWE

| Step | Where |
|---|---|
| Create the product (size, cover, paper, page count) | **CEWE app** – save it once as a template project |
| Import photos, place/resize/move photos, captions, layouts, reorder spreads | **MCP server** (edits the project file) |
| Fine-tuning: zoom/crop by hand, clipart, backgrounds, adding pages, checking print warnings | **CEWE app** |
| Ordering and payment | **CEWE app** (always manual) |

The server only touches project files. CEWE keeps an open book in memory and overwrites the whole file
when it saves, and it does not notice external changes.

**Working with CEWE open in parallel** (supported, e.g. with *CEWE Fotobog*):

1. The assistant edits the book and saves (`save_book`).
2. In CEWE, close that book **without saving** and reopen it to see the changes.
3. If you edit in CEWE instead, save there; the assistant's next tool result then reports
   `warning_file_changed_on_disk` and it should `reload_book` before continuing.

Never edit the *same* book in both at the same time: whichever saves last wins (the other version stays in
`.cewe-mcp-backups/`). The server protects you as follows:

- **Works on a copy by default.** `open_book` copies the project to `<name>-mcp…` next to the original.
- **Lost-update protection.** The file is fingerprinted (SHA-256) when opened; `save_book` refuses if the
  file was changed by another program in the meantime (e.g. CEWE saved it). Use `reload_book`, or
  `force=true` to overwrite.
- **File held open.** On Windows `save_book` refuses when another program holds the project file open
  (checked with an exclusive, non-destructive open).
- **CEWE running check.** While a CEWE editor process is running, `save_book` saves but returns a warning
  telling you to reopen the book in CEWE. Set `CEWE_MCP_WHEN_CEWE_RUNNING=refuse` to block saving instead
  (`allow_while_cewe_running=true` then overrides it per save). Process names are matched by substrings
  (`cewe`, `fotowelt`, `fotobuch`, `fotobog`, …); add others with `CEWE_PROCESS_PATTERNS` (comma separated).
- **Detects CEWE overwriting.** After every tool call the server checks the file's fingerprint; if it
  changed on disk, the result contains `warning_file_changed_on_disk`.
- **Atomic saves and backups.** Each save writes a temp file and renames it, after copying the previous
  version to `.cewe-mcp-backups/` (last 20 kept). `undo` reverts up to 30 in-memory steps.
- **Minimal changes.** The XML is edited in place: only the position/size/crop of items you change, and
  the items you add/remove, are touched. Unknown elements, colours, fonts, borders, image corrections and
  manual crops are preserved. A pure resize scales the existing crop, so manual zoom/crop is kept; when the
  frame's aspect ratio changes the crop is re-centred (cover-fit).

## Project formats

| Format | What it is | Read | Write |
|---|---|---|---|
| `.mcf` + image folder (`imagedir`) | XML file, photos in a sibling folder | yes | yes |
| `.xmcf` folder / folder with `data.mcf` | XML + photos in one folder | yes | yes |
| `.mcfx` | SQLite container (`Files` table: `Filename`, `Data`, `LastModified`) holding the `.mcf` XML and photos. Default in newer CEWE versions. | yes | **experimental** |

For `.mcfx` the server extracts the container to `<name>.mcfx.mcp-extracted/`, edits the XML there, and on
save writes a new container: the XML row is replaced and new photos are inserted as rows; the existing
rows are copied unchanged. This is based on the observed container layout, not on a CEWE specification.
**Recommended until verified:** in CEWE use *File → Save as* and pick the older `.mcf` format, then work on
that file. Use `inspect_project_file` to see which format and CEWE version a project has.

## Installation on Windows

Requirements: Windows 10/11, Python 3.10+ (3.12 recommended, from python.org or `winget install Python.Python.3.12`), Git.

```powershell
cd D:\Repositories
git clone -b feature/mcp-server https://github.com/BeerBear85/cewe-layout.git cewe_mcp
cd cewe_mcp
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[mcp,test]"
```

Check the installation (runs the automated tests, about 10 seconds):

```powershell
.\.venv\Scripts\python.exe -m pytest tests\mcp -q
```

### Start command

MCP clients start the server themselves; you do not need to keep a window open. The command is:

```powershell
D:\Repositories\cewe_mcp\.venv\Scripts\python.exe -m cewe_layout.mcp_server
```

(equivalently `D:\Repositories\cewe_mcp\.venv\Scripts\cewe-mcp.exe`). Started by hand it waits silently
for MCP messages on stdin; stop it with Ctrl+C. Logs go to stderr; set `CEWE_MCP_LOGLEVEL=INFO` for more.

To try the tools interactively: `npx @modelcontextprotocol/inspector D:\Repositories\cewe_mcp\.venv\Scripts\cewe-mcp.exe`.

## Client configuration

Adjust the path if you cloned elsewhere. In JSON, backslashes must be doubled.

### Claude Desktop

File: `%APPDATA%\Claude\claude_desktop_config.json` (Claude Desktop → Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "cewe-photobook": {
      "command": "D:\\Repositories\\cewe_mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "cewe_layout.mcp_server"],
      "env": { "CEWE_MCP_WHEN_CEWE_RUNNING": "warn" }
    }
  }
}
```

Restart Claude Desktop completely (also from the system tray) after editing.

### Codex CLI

Either run once:

```powershell
codex mcp add cewe-photobook -- D:\Repositories\cewe_mcp\.venv\Scripts\python.exe -m cewe_layout.mcp_server
```

or add to `%USERPROFILE%\.codex\config.toml`:

```toml
[mcp_servers.cewe-photobook]
command = 'D:\Repositories\cewe_mcp\.venv\Scripts\python.exe'
args = ["-m", "cewe_layout.mcp_server"]
startup_timeout_sec = 30
tool_timeout_sec = 300     # layouts of large pages and draft books can take a while
```

### ChatGPT

ChatGPT cannot start local stdio servers. The options are:

1. **ChatGPT developer mode with a remote/tunnelled server** (web, plans that offer developer mode). ChatGPT
   connects to MCP servers over SSE / streamable HTTP by URL. You would run the server in HTTP mode on your PC
   and expose it through an HTTPS tunnel (e.g. a secure MCP tunnel, Cloudflare Tunnel or ngrok). This needs
   authentication in front of it, because the server can read and write files on your disk. Not included in
   this first version (only stdio is implemented); it is a small change (`mcp.run("streamable-http")`) plus
   an auth layer.
2. **Use the Codex CLI or Codex app** (also OpenAI, same ChatGPT account) with the stdio configuration above.
   This is the recommended route for ChatGPT users today.
3. **Use another local MCP client** (Claude Desktop, VS Code / GitHub Copilot agent mode, etc.).

## Tools

| Tool | Purpose |
|---|---|
| `open_book(path, work_on_copy=true)` | Open `.mcf`, `.xmcf`/folder or `.mcfx` (copy by default) |
| `book_overview`, `get_page(page)` | Pages, items with ids, positions (mm), files, text, weights |
| `render_page(page, width_px, show_labels, spread)` | PNG preview with item ids for the assistant to look at |
| `scan_photo_folder(folder)` | Photos with date, orientation, star rating, suggested weight |
| `add_photos(page, paths, auto_layout)`, `add_photo(...)`, `replace_photo` | Import photos (copied into the project) |
| `set_item_geometry`, `scale_item`, `move_item_to_page`, `bring_to_front`, `remove_item` | Edit items |
| `add_text`, `edit_text` | Captions and titles (Qt rich text as CEWE stores it) |
| `set_weight`, `auto_layout(page, algorithm, weights, …)`, `list_layout_algorithms` | QLayout layout algorithms with importance weights |
| `move_spread`, `swap_pages`, `clear_page` | Reorder spreads / pages |
| `undo`, `save_book`, `reload_book`, `check_status` | Safety and persistence |
| `create_book_from_template`, `create_draft_book` | New books from a CEWE template project |
| `inspect_project_file` | Format / CEWE version report |

Pages: `F` front cover, `B` back cover, `0` inside front cover, `1..N` content pages, `N+1` inside back
cover. Coordinates are millimetres from the page's top-left corner. Weights: 1 normal, 2–3 larger,
4–6 hero photo (photos tagged "4 star"/"5 star" in IPTC keywords get 3/5 automatically). Weights are
stored next to the project in `<project>.cewe-mcp.json` (never inside it, so CEWE does not see them).
`auto_layout` without a seed runs the algorithm several times (`attempts`, default 8) and keeps the
layout with the lowest QLayout cost (empty space + weight mismatch); it reports the seed so a layout can be
reproduced.

### Creating a new book

Product data (article number, cover and spine geometry, allowed page counts, prices) is product specific
and can only be created correctly by CEWE. So:

1. In CEWE, create an empty book of the desired product with enough pages and save it
   (as `.mcf` until `.mcfx` writing is verified), e.g. `Documents\CEWE\Templates\A4-portrait-48p.mcf`.
2. Ask the assistant: *"Create a draft holiday photo book from `D:\Photos\Crete 2026` using the template
   `…\A4-portrait-48p.mcf`, title 'Crete 2026'."* (`create_draft_book`).
3. Open the result in CEWE, check it, add pages if the server reports photos that did not fit.

## Example prompts

- "Open `C:\Users\me\Documents\CEWE\Crete.mcf` and give me an overview of the book."
- "Create a draft holiday photo book from `D:\Photos\Crete` with the template `…\A4-48p.mcf`, about 4 photos per page, title 'Crete 2026'."
- "Show me page 8." → "Make the photo of the children larger on page 8 and re-layout the rest of the page."
- "On page 12, make the sunset photo the hero photo (weight 5) and generate two alternative layouts; keep the better one."
- "Add the caption 'Day 3 – Balos lagoon' at the bottom of page 14, centred, 16 pt."
- "Change the cover title to 'Crete 2026' and make it bigger."
- "Move the spread with pages 20–21 before pages 16–17."
- "Put photos IMG_2041 to IMG_2048 from `D:\Photos\Crete` on page 22 with a 5 mm gap and full-bleed edges."
- "Undo that." / "Save the book." / "Is CEWE still running?"

## Compatibility: what is verified and what is not

Tested installation: **CEWE.DK Fotoprogram 8.1.3** (build 20261103), Windows 11, product
"CEWE FOTOBOG stor Hardcover" (`productname="ALB15"`, page 205 × 270 mm, 26 pages). Default save format
is `.mcfx`; *Save as* `.mcf` writes `<name>.mcf` + `<name>_mcf-Dateien\`.

| Area | Automated tests (synthetic) | Checked in CEWE 8.1.3 |
|---|---|---|
| Read `.mcf` / `.mcfx` written by CEWE | yes | yes (real example project) |
| Copies edited by the server open in CEWE: 3 new photos + weighted auto layout, positioned photo, 2-line caption, edited cover text, enlarged back-cover photo (crop kept), spread move | yes | **yes, both `.mcf` and `.mcfx`** (opened, pages displayed correctly) |
| `.mcfx` container layout (4 MiB document row, CRLF, `data.mcf~`, `folderid.xml`) | yes | yes (format observed; written copy opens) |
| Saving in CEWE after server edits, then continuing with the server (round trip) | yes (simulated) | **not yet** |
| Ordering a book made with the server | n/a | **not tested** (manual, at your own discretion) |
| CEWE holds `.mcfx` open while the book is open → `save_book` refuses | yes (Windows) | yes |
| CEWE does **not** hold `.mcf` open → only process + fingerprint checks protect it | yes | yes |

CEWE 8.1.3 projects contain *smart layout* areas on every page and spine text/logo areas on the cover.
The server leaves them untouched and does not list them. Whether CEWE's smart layout ever re-arranges
photos placed by the server has not been observed so far (it did not on opening).

### Verification checklist with the CEWE application

1. Install CEWE, create a small test book (e.g. 26 pages, 5 non-private photos), save once as `.mcfx`
   and once via *Save as* as `.mcf`. Close CEWE.
2. `inspect_project_file` on both files; note `programversion`.
3. With the assistant: open the `.mcf`, add photos, auto-layout a page, enlarge a photo, add/edit a caption,
   move a spread, save.
4. Open `<name>-mcp.mcf` in CEWE: check pages, photos, crops, captions, fonts, order; check that CEWE shows
   no warnings; save in CEWE; close.
5. `reload_book`, make another change, save, reopen in CEWE (round trip in both directions).
6. Repeat 3–4 with the `.mcfx` copy (experimental write).
7. Record results in the table above.

## Known limitations

- Not yet verified with the CEWE application (see above); `.mcfx` writing is experimental.
- The preview is approximate: real photos and crops, plain text in a generic font; CEWE backgrounds,
  clipart, masks and frames are not drawn.
- Adding/removing pages is not supported (page counts are product rules); add pages in CEWE.
- Rotated items keep their rotation but cannot be rotated; rotated canvas pages cannot be edited.
- New text uses font "CEWE Head" by default; fonts must exist in CEWE.
- Photos are matched by item ids, not by content: the assistant uses `render_page` to see which photo
  shows the children.
- The upstream *collage* algorithm can produce layouts outside the page; such results are rejected and
  nothing changes (use `fan`).
- Only stdio transport (no HTTP / ChatGPT web yet).

## Code structure

```
cewe_layout/mcp_server/
  project_io.py   formats, working copies, fingerprints, backups, atomic save, .mcfx, CEWE process check
  book.py         editable book model (lxml) on top of mcf_parser / mcf_layout_change / collage_wrapper
  render.py       PNG previews
  draft.py        draft book from template + photo folder
  server.py       MCP tools (stdio)
tests/mcp/        synthetic fixtures, unit tests and a stdio end-to-end test
```
