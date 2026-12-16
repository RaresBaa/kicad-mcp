"""Interactive HTML BOM (InteractiveHtmlBom): a single HTML file with the board drawing
and a BOM table that highlights parts, for hand assembly and review."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .. import errors, paths

PLUGIN_DIR = "org_openscopeproject_InteractiveHtmlBom"
SCRIPT = "generate_interactive_bom.py"
_PROPERTY = re.compile(r'\(property\s+"((?:[^"\\]|\\.)*)"')


def _plugin_dirs() -> list[Path]:
    dirs = []
    if third := paths.path_vars().get("KICAD10_3RD_PARTY"):
        dirs.append(Path(third))
    home = Path.home()
    dirs += [home / ".local/share/kicad/10.0/3rdparty", home / "Documents/KiCad/10.0/3rdparty"]
    return [d / "plugins" / PLUGIN_DIR / SCRIPT for d in dirs]


def command() -> tuple[list[str], dict[str, str]]:
    """How to run InteractiveHtmlBom: its own launcher, or the plugin installed through
    KiCad's Plugin and Content Manager run with KiCad's Python."""
    exe = os.environ.get("KICAD_MCP_IBOM")
    if exe and not exe.endswith(".py"):
        return [exe], {}
    script = Path(exe) if exe else None
    if script is None:
        if found := shutil.which("generate_interactive_bom"):
            return [found], {}
        script = next((p for p in _plugin_dirs() if p.is_file()), None)
    if script is None or not script.is_file():
        raise errors.KicadError(
            errors.CLI_MISSING, "InteractiveHtmlBom is not installed",
            hint="install it from KiCad's Plugin and Content Manager, or the "
                 "interactive-html-bom package (the Nix package includes it); "
                 "KICAD_MCP_IBOM may point to its launcher or generate_interactive_bom.py")
    from ..backends.router import pcbnew_python
    cmd, extra = pcbnew_python()
    return [*cmd, str(script)], dict(extra)


def board_fields(text: str) -> set[str]:
    """Footprint property names used on a board, read without parsing the whole file."""
    return {m.group(1) for m in _PROPERTY.finditer(text)}


def part_number_fields(names: set[str]) -> list[str]:
    from .review import PART_NUMBER_FIELDS
    return [f for f in PART_NUMBER_FIELDS if f in names][:2]


def run(board: Path, out: Path, *, fields: list[str], group: list[str], dark: bool,
        layer_view: str, include_tracks: bool, include_nets: bool, rotation: float,
        blacklist: list[str], timeout_s: int = 300) -> dict[str, Any]:
    cmd, extra = command()
    out.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "--no-browser", "--no-compression", "--dest-dir", str(out.parent),
        # A name format with % would be expanded (%f is the file name, %r the revision).
        "--name-format", out.stem.replace("%", "_"),
        "--dnp-field", "kicad_dnp", "--show-fields", ",".join(fields),
        "--group-fields", ",".join(group), "--layer-view", layer_view,
        "--board-rotation", str(round(rotation / 5) * 5),
        "--dark-mode" if dark else "--no-dark-mode",
        "--include-tracks" if include_tracks else "--exclude-tracks",
        "--include-nets" if include_nets else "--exclude-nets",
        "--highlight-pin1", "selected",
    ]
    if blacklist:
        args += ["--blacklist", ",".join(blacklist)]
    # Without a wx app it needs no display (a desktop-less service has none).
    env = {**os.environ, "LC_ALL": "C", "INTERACTIVE_HTML_BOM_NO_DISPLAY": "1", **extra}
    try:
        r = subprocess.run([*cmd, *args, str(board)], env=env, capture_output=True,
                           text=True, timeout=timeout_s, cwd=out.parent)
    except subprocess.TimeoutExpired:
        raise errors.KicadError(errors.TIMEOUT, "InteractiveHtmlBom took over "
                                f"{timeout_s // 60} minutes") from None
    made = out.with_suffix(".html")
    log = "\n".join(line for line in (r.stderr + r.stdout).splitlines()
                    if "Debug:" not in line and "atspi" not in line.lower())
    if r.returncode != 0 or not made.is_file():
        raise errors.KicadError(errors.CLI_FAILED, "InteractiveHtmlBom failed",
                                hint=log.strip()[-600:] or None)
    warnings = [m.group(1) for m in re.finditer(r"WARNING (.*)", log)
                if "extra data file" not in m.group(1)]
    return {"file": made, "warnings": warnings}


def summary(html: Path) -> dict[str, Any]:
    """Counts from the board data embedded in the page (it is plain JSON when
    generated uncompressed)."""
    text = html.read_text(encoding="utf-8")
    key = "var pcbdata = "
    i = text.find(key)
    try:
        if i < 0:
            raise ValueError
        data, _ = json.JSONDecoder().raw_decode(text, i + len(key))
    except ValueError:
        raise errors.KicadError(errors.VERIFY_FAILED, "no readable board data in the "
                                "generated page") from None
    bom = data.get("bom", {})
    fps = data.get("footprints", [])
    refs = [fp.get("ref", "") for fp in fps]
    groups = bom.get("both", [])
    return {
        "bom_lines": len(groups),
        "parts": sum(len(g) for g in groups),
        "top": sum(len(g) for g in bom.get("F", [])),
        "bottom": sum(len(g) for g in bom.get("B", [])),
        "left_out": sorted((refs[i] for i in bom.get("skipped", []) if i < len(refs)),
                           key=lambda r: (re.sub(r"\d+", "", r), int(re.sub(r"\D", "", r) or 0))),
        "nets": max(len(data.get("nets", [])) - 1, 0) if "nets" in data else None,
        "title": (data.get("metadata") or {}).get("title") or None,
        "ibom_version": data.get("ibom_version"),
    }
