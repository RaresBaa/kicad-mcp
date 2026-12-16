"""Drives the installed kicad-mcp over stdio against a pcbnew in a sway session.

Run inside the NixOS VM test as the logged-in user: python mcp_client.py BOARD
"""

import asyncio
import base64
import json
import os
import struct
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def call(session, tool, **args):
    result = await session.call_tool(tool, args)
    texts = [c.text for c in result.content if c.type == "text"]
    if result.is_error:
        raise AssertionError(f"{tool} failed: {texts}")
    return result.content, json.loads(texts[-1])


async def main(board: str) -> None:
    # The SDK passes only a few variables by default; the server needs the session's.
    params = StdioServerParameters(command="kicad-mcp", args=["--profile", "full"],
                                   env=dict(os.environ))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        names = {t.name for t in (await s.list_tools()).tools}
        assert {"kicad_status", "pcb_move", "screenshot"} <= names, names

        _, st = await call(s, "kicad_status")
        print("status:", json.dumps(st))
        assert st["api_enabled_in_config"] is True and st["api"]["connected"], st
        assert st["kicad_cli"] and st["kicad_cli"].startswith("10"), st["kicad_cli"]
        assert "sway" in st["window_screenshots"]["backends"], st["window_screenshots"]

        _, ov = await call(s, "pcb_overview")
        assert ov["source"].startswith("kicad (live"), ov["source"]
        assert ov["counts"]["footprints"] == 63, ov["counts"]

        content, meta = await call(s, "screenshot", mode="window", width=800)
        print("window:", json.dumps(meta))
        assert meta["backend"] == "sway" and "PCB Editor" in meta["window"], meta
        png = base64.b64decode(content[0].data)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        width = struct.unpack(">I", png[16:20])[0]
        assert 0 < width <= 800, width

        def c1(items):
            return next(f for f in items["items"] if f["ref"] == "C1")

        _, before = await call(s, "pcb_items", types=["footprint"])
        _, moved = await call(s, "pcb_move", refs=["C1"], by=[2, 0])
        assert abs(moved["items"][0]["at"][0] - c1(before)["at"][0] - 2) < 1e-6, moved
        await call(s, "pcb_undo")
        _, after = await call(s, "pcb_items", types=["footprint"])
        assert c1(after)["at"] == c1(before)["at"], (c1(before), c1(after))

        _, cap = await call(s, "pcb_check_current_capacity", currents={"GND": "1A"})
        assert cap["nets"] and cap["nets"][0]["net"] == "GND", cap
    print("ok")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
