"""End-to-end test: start the real server over stdio and call tools like an MCP client does."""
import json
import os
import sys
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .fixtures import make_xmcf, make_photo

REPO = Path(__file__).resolve().parents[2]


def _payload(result):
    sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if sc:
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    for c in result.content:
        if getattr(c, "type", "") == "text":
            return json.loads(c.text)


def test_stdio_server_end_to_end(tmp_path):
    book = make_xmcf(tmp_path / "Holiday.xmcf")
    photo = make_photo(tmp_path / "in" / "children.jpg", (900, 1200))
    env = dict(os.environ, PYTHONPATH=str(REPO), CEWE_PROCESS_PATTERNS="")
    params = StdioServerParameters(command=sys.executable, args=["-m", "cewe_layout.mcp_server"], env=env)

    async def run():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = {t.name for t in (await s.list_tools()).tools}
                assert {"open_book", "render_page", "auto_layout", "save_book", "move_spread",
                        "add_text", "edit_text", "scan_photo_folder", "create_draft_book"} <= tools
                ov = _payload(await s.call_tool("open_book", {"path": str(book)}))
                assert ov["project"]["working_on_copy"] is True
                added = _payload(await s.call_tool("add_photos", {"page": "4", "paths": [str(photo)],
                                                                 "weights": [4]}))
                assert added["added"][0]["weight"] == 4
                img = await s.call_tool("render_page", {"page": "4", "width_px": 400})
                kinds = [c.type for c in img.content]
                assert "image" in kinds
                err = await s.call_tool("get_page", {"page": "99"})
                assert getattr(err, "is_error", None) or getattr(err, "isError", None)
                assert "does not exist" in err.content[0].text
                saved = _payload(await s.call_tool("save_book", {"allow_while_cewe_running": True}))
                assert saved["saved"].endswith("Holiday-mcp.xmcf")
                # Simulate CEWE saving the same file: the next tool result carries a warning
                mcf = Path(saved["saved"]) / "data.mcf"
                mcf.write_text(mcf.read_text(encoding="utf-8").replace("TEST_A4", "CEWE_A4"), encoding="utf-8")
                page = _payload(await s.call_tool("get_page", {"page": "4"}))
                assert "warning_file_changed_on_disk" in page

    anyio.run(run)
