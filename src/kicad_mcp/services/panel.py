"""Panelization with KiKit: a preset built from a few plain options, run in a child
process (KiKit drives KiCad's SWIG pcbnew module, which must not load in this one)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .. import errors

SECTIONS = ("layout", "source", "tabs", "cuts", "framing", "tooling", "fiducials", "text",
            "text2", "text3", "text4", "copperfill", "page", "post", "debug")


def mm(v: float) -> str:
    return f"{round(v, 4):g}mm"


def preset(*, rows: int, cols: int, spacing: float | None, separation: str,
           tabs_per_side: int, tab_width: float, frame: str, rail: float,
           fiducials: bool, tooling: bool, mill_radius: float, rotation: float,
           label: str | None, base: dict[str, dict[str, Any]] | None = None,
           overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """A KiKit preset (section -> options). Values from ``base`` (a preset file) come
    first, then these options, then ``overrides`` verbatim."""
    if rows < 1 or cols < 1:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "rows and cols must be at least 1")
    vcuts = separation == "vcuts"
    gap = (0.0 if vcuts else 2.0) if spacing is None else spacing
    p: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (base or {}).items()}

    def put(section: str, **opts: Any) -> None:
        p.setdefault(section, {}).update(opts)

    put("layout", type="grid", rows=rows, cols=cols, space=mm(gap),
        rotation=f"{rotation:g}deg")
    if vcuts:
        # Full-width tabs: the boards stay joined along the whole edge, scored by the V-cut.
        put("tabs", type="full")
        put("cuts", type="vcuts", clearance="0.5mm")
    else:
        put("tabs", type="fixed", hcount=tabs_per_side, vcount=tabs_per_side,
            width=mm(tab_width))
        # Holes reach slightly into the board so the break leaves no stub.
        put("cuts", type="mousebites", drill="0.5mm", spacing="0.8mm", offset="0.25mm",
            prolong="0.5mm")
    kinds = {"rails_tb": "railstb", "rails_lr": "railslr", "frame": "frame", "none": "none"}
    put("framing", type=kinds[frame], width=mm(rail), space=mm(gap if not vcuts else 0),
        **({"cuts": "both"} if frame == "frame" else {}))
    if frame != "none":
        # Centred in the rail; fiducials further in than the tooling holes so they never meet.
        across = mm(rail / 2)
        along_hole, along_fid = mm(max(rail / 2, 2.5)), mm(max(rail / 2, 2.5) + 5)
        h, v = (along_hole, across) if frame != "rails_lr" else (across, along_hole)
        if tooling:
            put("tooling", type="3hole", hoffset=h, voffset=v, size="1.152mm")
        fh, fv = (along_fid, across) if frame != "rails_lr" else (across, along_fid)
        if fiducials:
            put("fiducials", type="3fid", hoffset=fh, voffset=fv, coppersize="1mm",
                opening="2mm")
        if label:
            put("text", type="simple", text=label, anchor="mt" if frame != "rails_lr" else "ml",
                voffset=across if frame != "rails_lr" else "0mm",
                hoffset="0mm" if frame != "rails_lr" else across,
                orientation="0deg" if frame != "rails_lr" else "90deg",
                width="1.5mm", height="1.5mm", thickness="0.3mm", layer="F_SilkS")
    put("post", millradius=mm(mill_radius if not vcuts else 0))
    for section, opts in (overrides or {}).items():
        if section not in SECTIONS:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown KiKit section {section}",
                                    hint="one of: " + ", ".join(SECTIONS))
        put(section, **opts)
    return p


def command() -> list[str]:
    """kikit itself, or KiKit installed into KiCad's Python (KiCad's plugin manager
    installs only the GUI part)."""
    if exe := os.environ.get("KICAD_MCP_KIKIT") or shutil.which("kikit"):
        return [exe]
    from ..backends.router import pcbnew_python
    try:
        cmd, extra = pcbnew_python()
        r = subprocess.run([*cmd, "-c", "import kikit.ui"], env={**os.environ, **dict(extra)},
                           capture_output=True, timeout=60)
        if r.returncode == 0:
            return [*cmd, "-m", "kikit.ui"]
    except (errors.KicadError, OSError, subprocess.TimeoutExpired):
        pass
    raise errors.KicadError(
        errors.CLI_MISSING, "KiKit is not installed",
        hint="pip install kikit into the Python that has KiCad's pcbnew module (the Nix "
             "package includes it), or set KICAD_MCP_KIKIT to the kikit command")


def run(board: Path, out: Path, spec: dict[str, Any], timeout_s: int = 600) -> dict[str, Any]:
    cmd = command()
    out.parent.mkdir(parents=True, exist_ok=True)
    preset_file = out.with_suffix(".kikit.json")
    preset_file.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    lock = out.parent / f"~{out.stem}.kicad_pro.lck"
    had_lock = lock.exists()
    extra = {}
    if len(cmd) > 1:
        from ..backends.router import pcbnew_python
        extra = dict(pcbnew_python()[1])
    env = {**os.environ, "LC_ALL": "C", **extra}
    try:
        r = subprocess.run([*cmd, "panelize", "-p", str(preset_file), "-d",
                            str(preset_file), str(board), str(out)], env=env,
                           capture_output=True, text=True, timeout=timeout_s, cwd=out.parent)
    except subprocess.TimeoutExpired:
        raise errors.KicadError(errors.TIMEOUT, f"KiKit took over {timeout_s // 60} "
                                "minutes") from None
    finally:
        # KiKit saves the panel's project through pcbnew, which leaves its lock behind.
        if not had_lock:
            lock.unlink(missing_ok=True)
    log = "\n".join(line for line in (r.stderr + r.stdout).splitlines()
                    if "Debug:" not in line and line.strip())
    if r.returncode != 0 or not out.is_file():
        hint = log.strip()[-800:] or None
        if hint and "outline" in hint.lower():
            hint += " (the board needs one closed outline on Edge.Cuts)"
        raise errors.KicadError(errors.CLI_FAILED, "KiKit could not make the panel", hint=hint)
    return {"panel": out, "preset": preset_file,
            "log": [line for line in log.splitlines() if "warning" in line.lower()][:10]}
