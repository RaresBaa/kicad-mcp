"""The KiCad file-format guide (the kicad skill) as an MCP resource."""

from __future__ import annotations

import re
from pathlib import Path

from .. import errors

_PACKAGED = Path(__file__).resolve().parent.parent / "guide.md"
_SOURCE = Path(__file__).resolve().parents[3] / "skills" / "kicad" / "SKILL.md"


def text() -> str:
    for p in (_PACKAGED, _SOURCE):
        if p.is_file():
            # The skill's front matter is for skill loaders, not readers.
            return re.sub(r"\A---\n.*?\n---\n+", "", p.read_text(encoding="utf-8"), flags=re.S)
    raise errors.KicadError(errors.NOT_FOUND, "the KiCad guide is not installed")


def register(app) -> None:
    @app.resource("kicad://guide", "guide", "KiCad 10 file formats and pitfalls",
                  "How to read and hand-edit KiCad 10 schematic, symbol, footprint and board "
                  "files when no tool fits: s-expression rules, coordinates, connectivity, "
                  "and common mistakes", mime_type="text/markdown")
    def guide_resource() -> str:
        return text()
