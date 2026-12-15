"""Fab capability presets, written as KiCad board constraints plus .kicad_dru rules.

KiCad drops a whole .kicad_dru that has any error, without a word, and DRC then
looks clean. So every rules file is first run through DRC on a scratch board with a
canary rule that must fire; if it doesn't, the file was not loaded and is refused.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr
from ..backends.cli import KicadCli


@dataclass(frozen=True)
class FabLimits:
    """Minimums of a fab's standard service, mm."""
    track: float
    clearance: float
    via_drill: float
    via_diameter: float
    pth_annular: float
    min_hole: float
    max_hole: float
    hole_to_hole: float          # any two drills (via to via)
    copper_edge: float
    silk_text_height: float | None   # None: not published, left as it is
    silk_text_thickness: float
    npth_min: float | None = None
    pad_hole_to_hole: float | None = None
    source: str = ""


# Published capability pages, read 2026-12-15.
_JLC = "https://jlcpcb.com/capabilities/pcb-capabilities"
_PCBWAY = "https://www.pcbway.com/capabilities.html"
_OSH = "https://docs.oshpark.com/services/"

PRESETS: dict[str, dict[str, FabLimits]] = {
    # JLCPCB: 0.15 mm vias with a 0.25 mm pad are standard; via annular rings follow
    # from that (0.05 mm), PTH rings are 0.18 (2 layers) / 0.15 (multilayer) at least.
    "jlcpcb": {
        "2": FabLimits(0.10, 0.10, 0.15, 0.25, 0.18, 0.15, 6.3, 0.2, 0.2, 1.0, 0.15,
                       npth_min=0.5, pad_hole_to_hole=0.45, source=_JLC),
        "4": FabLimits(0.09, 0.09, 0.15, 0.25, 0.15, 0.15, 6.3, 0.2, 0.2, 1.0, 0.15,
                       npth_min=0.5, pad_hole_to_hole=0.45, source=_JLC),
    },
    # PCBWay standard service: one 0.15 mm ring for vias and pads; hole spacing and
    # edge clearance from its "normal process" table.
    "pcbway": {
        "2": FabLimits(0.10, 0.10, 0.15, 0.45, 0.15, 0.15, 6.0, 0.279, 0.25, 0.8, 0.15,
                       pad_hole_to_hole=0.406, source=_PCBWAY),
    },
    # OSH Park: via pad = drill + 2 × ring (not published as such).
    "oshpark": {
        "2": FabLimits(0.1524, 0.1524, 0.254, 0.508, 0.127, 0.254, 6.35, 0.127, 0.381,
                       None, 0.127, source=_OSH + "two-layer/"),
        "4": FabLimits(0.127, 0.127, 0.254, 0.457, 0.1016, 0.254, 6.35, 0.127, 0.381,
                       None, 0.127, source=_OSH + "four-layer/"),
        "6": FabLimits(0.127, 0.127, 0.2032, 0.406, 0.1016, 0.2032, 6.35, 0.127, 0.381,
                       None, 0.127, source=_OSH + "six-layer/"),
    },
}

RULE_PREFIX = "fab: "


def limits(preset: str, layers: int) -> FabLimits:
    table = PRESETS.get(preset)
    if table is None:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown fab {preset!r}",
                                hint=f"one of {', '.join(PRESETS)}")
    keys = sorted(int(k) for k in table)
    fit = [k for k in keys if k <= max(layers, 2)]
    return table[str(fit[-1] if fit else keys[0])]


def board_rules(lim: FabLimits) -> dict[str, float]:
    """Keys of board.design_settings.rules in the .kicad_pro."""
    out = {
        "min_track_width": lim.track,
        "min_clearance": lim.clearance,
        "min_via_diameter": lim.via_diameter,
        "min_via_annular_width": round((lim.via_diameter - lim.via_drill) / 2, 4),
        "min_through_hole_diameter": lim.min_hole,
        "min_hole_to_hole": lim.hole_to_hole,
        "min_copper_edge_clearance": lim.copper_edge,
        "min_text_height": lim.silk_text_height,
        "min_text_thickness": lim.silk_text_thickness,
    }
    return {k: v for k, v in out.items() if v is not None}


def custom_rules(lim: FabLimits, name: str) -> list[str]:
    """What the board constraints can't say, as .kicad_dru rules."""
    q = sexpr.quote
    p = RULE_PREFIX + name
    out = [
        f'(rule {q(p + " PTH annular ring")}\n\t(constraint annular_width (min {lim.pth_annular}mm))\n'
        "\t(condition \"A.Type == 'Pad' && A.Pad_Type == 'Through-hole'\"))",
        f'(rule {q(p + " largest hole")}\n\t(constraint hole_size (max {lim.max_hole}mm)))',
    ]
    if lim.npth_min:
        out.append(f'(rule {q(p + " NPTH hole")}\n\t(constraint hole_size (min {lim.npth_min}mm))\n'
                   "\t(condition \"A.Pad_Type == 'NPTH, mechanical'\"))")
    if lim.pad_hole_to_hole:
        out.append(f'(rule {q(p + " pad hole to pad hole")}\n'
                   f'\t(constraint hole_to_hole (min {lim.pad_hole_to_hole}mm))\n'
                   "\t(condition \"A.Type == 'Pad' && B.Type == 'Pad'\"))")
    return out


def merge_dru(existing: str | None, rules: list[str]) -> str:
    """Replace earlier fab: rules, keep the user's own."""
    if not existing or not existing.strip():
        return "(version 1)\n\n" + "\n\n".join(rules) + "\n"
    doc = sexpr.parse(existing)
    keep = [n for n in doc.nodes if not (isinstance(n, sexpr.SList) and n.head == "rule"
                                         and (n.value(0, "") or "").startswith(RULE_PREFIX))]
    text = "".join(n.to_str() for n in keep).rstrip()
    if "(version" not in text:
        text = "(version 1)\n" + text
    return text + "\n\n" + "\n\n".join(rules) + "\n"


_CANARY = "kicad-mcp canary"
_SCRATCH_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "kicad-mcp")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(25 "Edge.Cuts" user)
\t)
\t(setup)
\t(net 0 "")
\t(segment
\t\t(start 0 0)
\t\t(end 10 0)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net 0)
\t\t(uuid "%s")
\t)
)
"""


def validate_dru(cli: KicadCli, text: str) -> None:
    """Raise unless KiCad loads ``text`` as a rules file."""
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-dru-") as tmp:
        board = Path(tmp) / "check.kicad_pcb"
        board.write_text(_SCRATCH_BOARD % uuid.uuid4(), encoding="utf-8")
        canary = f'\n(rule "{_CANARY}" (constraint track_width (min 100mm)))\n'
        (Path(tmp) / "check.kicad_dru").write_text(text + canary, encoding="utf-8")
        report = cli.drc(board, schematic_parity=False)
    fired = any(_CANARY in (v.get("description") or "") for v in report.get("violations", []))
    if not fired:
        raise errors.KicadError(
            errors.VERIFY_FAILED, "KiCad did not load the rules file (it silently ignores "
            "a .kicad_dru with any error); nothing written",
            hint="check the rule syntax: (rule \"name\" (constraint …) (condition \"…\"))")


def apply(cli: KicadCli, pro: Path, lim: FabLimits, name: str) -> dict[str, Any]:
    """Write the board constraints into the .kicad_pro and the custom rules into the
    .kicad_dru; returns what changed."""
    for f in (pro, pro.with_suffix(".kicad_pcb")):
        lock = paths.open_in_editor(f)
        if lock:
            raise errors.KicadError(errors.FILE_OPEN_IN_EDITOR, f"{f.name} is open in KiCad",
                                    hint="close the board/project first: KiCad would "
                                         "overwrite the rules when it saves", **lock)
    dru = pro.with_suffix(".kicad_dru")
    old_dru = dru.read_text(encoding="utf-8") if dru.exists() else None
    new_dru = merge_dru(old_dru, custom_rules(lim, name))
    validate_dru(cli, new_dru)
    settings = json.loads(pro.read_text(encoding="utf-8"))
    ds = settings.setdefault("board", {}).setdefault("design_settings", {})
    rules = ds.setdefault("rules", {})
    changed = {}
    for k, v in board_rules(lim).items():
        if rules.get(k) != v:
            changed[k] = {"was": rules.get(k), "now": v}
            rules[k] = v
    paths.write_atomic(pro, json.dumps(settings, indent=2) + "\n")
    paths.write_atomic(dru, new_dru)
    return {"board_rules": changed, "custom_rules_file": str(dru),
            "custom_rules": [r.split('"')[1] for r in custom_rules(lim, name)]}


def netclass_warnings(settings: dict[str, Any], lim: FabLimits) -> list[str]:
    out = []
    for c in (settings.get("net_settings", {}) or {}).get("classes", []) or []:
        for key, minimum in (("track_width", lim.track), ("clearance", lim.clearance),
                             ("via_diameter", lim.via_diameter), ("via_drill", lim.via_drill)):
            v = c.get(key)
            if isinstance(v, (int, float)) and v < minimum - 1e-9:
                out.append(f"net class {c.get('name')}: {key} {v} mm is below the fab's "
                           f"{minimum} mm")
    return out
