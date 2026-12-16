"""Update PCB from Schematic, done ourselves over the IPC API.

KiCad 10 can only run its own update through a modal dialog, which blocks the API.
So the schematic's netlist is compared with the live board here: footprints are
matched by symbol path (as KiCad does), then by reference, and every change goes
in as one commit.

What the API in KiCad 10 allows and what it doesn't:
- A pad's net changes only when the whole footprint is updated, and only after its
  old net code is cleared: the code wins over the name. A new name makes a new net.
- Custom fields (MPN, LCSC, ...) can be given to a new footprint but are ignored on
  update, so existing footprints keep theirs; the differences are reported.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import errors
from ..backends import sexpr
from ..backends.sexpr import SList
from ..model.netlist import Component, Netlist

# Symbol fields that are footprint properties of their own, or never copied.
NOT_CUSTOM = {"Reference", "Value", "Footprint", "Datasheet", "Description"}


@dataclass
class Have:
    """A board footprint, reduced to what the comparison needs."""
    uuid: str
    ref: str
    fpid: str
    value: str
    datasheet: str
    description: str
    path: list[str]
    dnp: bool
    exclude_bom: bool
    board_only: bool
    locked: bool
    pads: list[tuple[str, str]]
    fields: dict[str, str] = field(default_factory=dict)
    obj: Any = None


@dataclass
class Update:
    have: Have
    comp: Component
    changes: dict[str, list[Any]]
    pad_nets: dict[str, str]


@dataclass
class Plan:
    add: list[Component] = field(default_factory=list)
    replace: list[tuple[Have, Component]] = field(default_factory=list)
    update: list[Update] = field(default_factory=list)
    extra: list[Have] = field(default_factory=list)
    relinked: list[str] = field(default_factory=list)
    fields: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.add or self.replace or self.update or self.extra)


def natural(ref: str) -> tuple:
    return tuple(int(t) if t.isdigit() else t for t in re.split(r"(\d+)", ref))


def custom_fields(c: Component) -> dict[str, str]:
    return {k: v for k, v in c.symbol_fields.items()
            if k and k not in NOT_CUSTOM and not k.startswith("ki_") and v}


def _changes(h: Have, c: Component) -> dict[str, list[Any]]:
    want = {"ref": c.ref, "value": c.value, "datasheet": c.fields.get("Datasheet", ""),
            "description": c.fields.get("Description", ""), "dnp": c.dnp,
            "exclude_from_bom": c.exclude_from_bom, "path": c.path}
    have = {"ref": h.ref, "value": h.value, "datasheet": h.datasheet,
            "description": h.description, "dnp": h.dnp, "exclude_from_bom": h.exclude_bom,
            "path": h.path}
    # KiCad leaves "~" in an empty datasheet field.
    for k in ("datasheet", "description"):
        if want[k] in ("", "~") and have[k] in ("", "~"):
            want[k] = have[k]
    return {k: [have[k], want[k]] for k in want if have[k] != want[k]}


def plan(nl: Netlist, board: list[Have]) -> Plan:
    out = Plan()
    comps = {r: c for r, c in nl.components.items() if not c.exclude_from_board}
    pins = {r: nl.pins_of(r) for r in comps}
    by_uuid: dict[str, Component] = {}
    for c in comps.values():
        for u in c.unit_uuids:
            by_uuid["/".join(c.path[:-1] + [u])] = c
    matched: dict[str, Have] = {}
    unmatched: list[Have] = []
    for h in board:
        c = by_uuid.get("/".join(h.path)) if h.path else None
        if c and c.ref not in matched:
            matched[c.ref] = h
        else:
            unmatched.append(h)
    for h in list(unmatched):
        c = comps.get(h.ref)
        if c and c.ref not in matched and not h.board_only:
            matched[c.ref] = h
            unmatched.remove(h)
            out.relinked.append(c.ref)
    out.extra = sorted((h for h in unmatched if not h.board_only), key=lambda h: natural(h.ref))
    for ref in sorted(comps, key=natural):
        c = comps[ref]
        if not c.footprint:
            out.problems.append(f"{ref} has no footprint assigned in the schematic")
            if ref in matched:
                matched.pop(ref)
            continue
        h = matched.get(ref)
        if h is None:
            out.add.append(c)
            continue
        if h.fpid != c.footprint:
            if h.locked:
                out.problems.append(f"{h.ref} is locked, so its footprint was not changed "
                                    f"from {h.fpid} to {c.footprint}")
            else:
                out.replace.append((h, c))
                continue
        numbers = {n for n, _ in h.pads}
        missing = sorted(set(pins[ref]) - numbers, key=natural)
        if missing:
            out.problems.append(f"{ref}: footprint {c.footprint} has no pad "
                                f"{', '.join(missing)} for the symbol's pins")
        pad_nets = {n: pins[ref].get(n, "") for n, net in h.pads
                    if n and net != pins[ref].get(n, "")}
        changes = _changes(h, c)
        if changes or pad_nets:
            out.update.append(Update(h, c, changes, pad_nets))
        want_fields = custom_fields(c)
        diff = {k: [h.fields.get(k), v] for k, v in want_fields.items() if h.fields.get(k) != v}
        if diff:
            out.fields.append({"ref": ref, "fields": diff})
    return out


def describe(p: Plan) -> dict[str, Any]:
    out: dict[str, Any] = {
        "added": [{"ref": c.ref, "footprint": c.footprint} for c in p.add],
        "replaced": [{"ref": c.ref, "from": h.fpid, "to": c.footprint} for h, c in p.replace],
        "updated": [{"ref": u.comp.ref, **({"changes": {k: {"from": a, "to": b} for k, (a, b)
                                                         in u.changes.items() if k != "path"}}
                                            if any(k != "path" for k in u.changes) else {}),
                     **({"relinked": True} if "path" in u.changes else {}),
                     **({"pad_nets": u.pad_nets} if u.pad_nets else {})} for u in p.update],
        "extra": [{"ref": h.ref, "footprint": h.fpid, "locked": h.locked} for h in p.extra],
    }
    if p.fields:
        out["fields_not_updated"] = p.fields
    if p.problems:
        out["problems"] = p.problems
    return {k: v for k, v in out.items() if v or k in ("added", "updated")}


# --- footprints from libraries ----------------------------------------------------------

def load_footprint(lib_id: str, project_dir: Path) -> tuple[str, SList]:
    from ..model.library import FootprintLibrary, find_lib, split_lib_id
    nickname, name = split_lib_id(lib_id)
    lib = FootprintLibrary(Path(find_lib("fp", nickname, project_dir).path))
    file = lib.file(name)
    try:
        return nickname, sexpr.parse(file.read_text(encoding="utf-8")).root
    except (OSError, sexpr.SexprError) as e:
        raise errors.KicadError(errors.PARSE_FAILED, f"{file.name}: {e}") from None


LIB_RULES = ("lib_footprint_mismatch", "lib_footprint_issues")


def library_check(cli: Any, board: Path, project_dir: Path) -> tuple[dict[str, str], list[str]]:
    """KiCad's own footprint-vs-library DRC check: the references whose footprint differs
    from the library copy, and the footprints it could not compare (library or footprint
    missing), as messages."""
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        work = Path(tmp)
        (work / board.name).write_bytes(board.read_bytes())
        pro = next((p for p in (board.with_suffix(".kicad_pro"),
                                project_dir / board.with_suffix(".kicad_pro").name)
                    if p.is_file()), None)
        data = json.loads(pro.read_text(encoding="utf-8")) if pro else {}
        # The project may ignore these rules; this check needs them on.
        sev = data.setdefault("board", {}).setdefault("design_settings", {}) \
            .setdefault("rule_severities", {})
        for rule in LIB_RULES:
            sev[rule] = "warning"
        (work / board.with_suffix(".kicad_pro").name).write_text(json.dumps(data, indent=2))
        # ${KIPRJMOD} becomes this folder, so project-relative libraries must be here too.
        for f in project_dir.iterdir():
            target = work / f.name
            if not target.exists() and not f.name.startswith("~") \
                    and f.suffix not in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
                target.symlink_to(f.resolve())
        report = cli.drc(work / board.name, schematic_parity=False)
    differ: dict[str, str] = {}
    issues: list[str] = []
    for v in report.get("violations", []):
        if v.get("type") not in LIB_RULES:
            continue
        refs = [i.get("description", "").removeprefix("Footprint ").strip()
                for i in v.get("items", [])]
        if v["type"] == "lib_footprint_mismatch":
            for r in refs:
                differ[r] = v.get("description", "")
        else:
            issues.append(f"{', '.join(refs)}: {v.get('description', '')}")
    return differ, issues


def extent(root: SList) -> tuple[float, float, float, float]:
    """Footprint box in its own mm frame: the courtyard if it has one, else everything."""
    def points(nodes: list[SList]) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        for n in nodes:
            for key in ("start", "end", "center", "mid"):
                sub = n.find(key)
                if sub is not None and len(sub.nums()) >= 2:
                    pts.append(tuple(sub.nums()[:2]))  # type: ignore[arg-type]
            if n.head == "fp_circle" and n.find("center") and n.find("end"):
                (cx, cy), (ex, ey) = n.find("center").nums()[:2], n.find("end").nums()[:2]
                r = ((ex - cx) ** 2 + (ey - cy) ** 2) ** 0.5
                pts += [(cx - r, cy - r), (cx + r, cy + r)]
            pl = n.find("pts")
            for xy in pl.lists("xy") if pl else []:
                pts.append(tuple(xy.nums()[:2]))  # type: ignore[arg-type]
        return pts

    shapes = [n for n in root.lists() if (n.head or "").startswith("fp_")]
    court = [n for n in shapes if (n.get("layer") or "").endswith("CrtYd")]
    pts = points(court)
    if not pts:
        pts = points(shapes)
        for pad in root.lists("pad"):
            at, size = pad.find("at"), pad.find("size")
            if at is None or size is None:
                continue
            (x, y), (w, h) = at.nums()[:2], size.nums()[:2]
            r = max(w, h) / 2
            pts += [(x - r, y - r), (x + r, y + r)]
    if not pts:
        return (-1.0, -1.0, 1.0, 1.0)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def shelf(boxes: list[tuple[float, float, float, float]], origin: tuple[float, float],
          width: float, gap: float = 1.0) -> list[tuple[float, float]]:
    """Anchor positions packing the boxes in rows left to right, starting at origin."""
    out = []
    x, y, row_h = origin[0], origin[1], 0.0
    for x0, y0, x1, y1 in boxes:
        w, h = x1 - x0, y1 - y0
        if x > origin[0] and x + w > origin[0] + width:
            x, y, row_h = origin[0], y + row_h + gap, 0.0
        out.append((round(x - x0, 4), round(y - y0, 4)))
        x += w + gap
        row_h = max(row_h, h)
    return out
