"""Design blocks: a sheet's schematic (and optionally its placed and routed layout)
kept in a library and reused across projects.

A library is a folder `<name>.kicad_blocks` holding one `<block>.kicad_block` folder
per block with `<block>.kicad_sch`, `<block>.kicad_pcb` and `<block>.json`
(description, keywords, fields), the layout KiCad 10 itself reads and writes.

A placed block is a hierarchical sheet whose file is a copy of the block schematic;
the sheet's "Design Block" field ("library:block") links it back. The layout's
footprints carry symbol paths relative to the block sheet ("/<symbol uuid>"), so they
match any instance of the copy whatever sheet path it sits under.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr
from ..backends.sexpr import SList
from ..units import mm_to_nm
from .replicate import Part, Xf

LIB_EXT = ".kicad_blocks"
BLOCK_EXT = ".kicad_block"
KIND = "design-block"
LINK = "Design Block"
SHEET_FIELDS = ("Sheetname", "Sheet name", "Sheetfile", "Sheet file", LINK)

ROUTING = ("segment", "arc", "via", "zone")
BOARD_ITEMS = (*ROUTING, "footprint", "gr_line", "gr_arc", "gr_circle", "gr_rect", "gr_poly",
               "gr_curve", "gr_text", "gr_text_box", "dimension", "target", "group",
               "generated", "image", "table", "barcode", "point")

PIN_TYPES = {"input", "output", "bidirectional", "tri_state", "passive"}


def user_lib() -> Path | None:
    raw = os.environ.get("KICAD_MCP_USER_LIB", "")
    return Path(raw).expanduser().resolve() if raw else None


def valid_name(name: str) -> str:
    if not name or not re.fullmatch(r"[^/\\:<>\"|?*\x00-\x1f]+", name) or name.startswith("."):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"bad block name {name!r}",
                                hint="use letters, digits, spaces, '-' and '_'")
    return name


@dataclass
class Block:
    lib: str
    name: str
    dir: Path

    @property
    def lib_id(self) -> str:
        return f"{self.lib}:{self.name}"

    @property
    def sch(self) -> Path:
        return self.dir / f"{self.name}.kicad_sch"

    @property
    def pcb(self) -> Path:
        return self.dir / f"{self.name}.kicad_pcb"

    @property
    def meta_file(self) -> Path:
        return self.dir / f"{self.name}.json"

    def meta(self) -> dict[str, Any]:
        try:
            data = json.loads(self.meta_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as e:
            raise errors.KicadError(errors.PARSE_FAILED,
                                    f"{self.meta_file} could not be read: {e}") from None
        return data if isinstance(data, dict) else {}

    def summary(self) -> dict[str, Any]:
        m = self.meta()
        out: dict[str, Any] = {"block": self.lib_id, "path": str(self.dir),
                               "schematic": self.sch.exists(), "layout": self.pcb.exists()}
        if m.get("description"):
            out["description"] = m["description"]
        if m.get("keywords"):
            out["keywords"] = m["keywords"]
        if m.get("fields"):
            out["fields"] = m["fields"]
        return out


# --- libraries -------------------------------------------------------------------------

def libraries(project_dir: Path | None) -> list[paths.LibEntry]:
    return [e for e in paths.lib_tables(KIND, project_dir) if not e.disabled]


def blocks_in(lib: paths.LibEntry) -> list[Block]:
    root = Path(lib.path)
    if not root.is_dir():
        return []
    return [Block(lib.name, d.name[:-len(BLOCK_EXT)], d)
            for d in sorted(root.iterdir()) if d.is_dir() and d.name.endswith(BLOCK_EXT)]


def find_block(spec: str, project_dir: Path | None) -> Block:
    lib_name, _, name = spec.partition(":")
    libs = libraries(project_dir)
    if not name:
        hits = [b for lib in libs for b in blocks_in(lib) if b.name == lib_name]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"block {spec!r} is in several "
                                    "libraries", hint="give library:block: " +
                                    ", ".join(b.lib_id for b in hits))
        raise errors.KicadError(errors.NOT_FOUND, f"no design block {spec!r}",
                                hint="block_list shows the blocks")
    lib = next((e for e in libs if e.name == lib_name), None)
    if lib is None:
        raise errors.KicadError(errors.NOT_FOUND, f"no design block library {lib_name!r}",
                                hint="libraries: " + ", ".join(e.name for e in libs))
    b = Block(lib.name, name, Path(lib.path) / f"{name}{BLOCK_EXT}")
    if not b.dir.is_dir():
        raise errors.KicadError(errors.NOT_FOUND, f"{lib_name} has no block {name!r}",
                                hint="block_list shows the blocks")
    return b


def write_block(b: Block, sch_text: str | None, pcb_text: str | None,
                meta: dict[str, Any]) -> list[str]:
    b.dir.mkdir(parents=True, exist_ok=True)
    written = []
    if sch_text is not None:
        paths.write_atomic(b.sch, sch_text)
        written.append(str(b.sch))
    if pcb_text is not None:
        paths.write_atomic(b.pcb, pcb_text)
        written.append(str(b.pcb))
    elif b.pcb.exists():
        b.pcb.unlink()
    paths.write_atomic(b.meta_file, json.dumps(meta, indent=0, ensure_ascii=False) + "\n")
    written.append(str(b.meta_file))
    return written


# --- schematic --------------------------------------------------------------------------

def block_schematic(text: str) -> str:
    """A sheet file as a standalone block: without the instance data (references per
    sheet path) of the project it came from."""
    doc = sexpr.parse(text)
    root = doc.root
    if root.head != "kicad_sch":
        raise errors.KicadError(errors.PARSE_FAILED, "not a schematic")
    if any(True for _ in root.lists("sheet")):
        raise errors.KicadError(errors.UNSUPPORTED, "the sheet has sub-sheets",
                                hint="KiCad design blocks hold one sheet without sub-sheets")
    for sym in root.lists("symbol"):
        if (inst := sym.find("instances")) is not None:
            sym.remove(inst)
    for head in ("sheet_instances", "symbol_instances"):
        if (node := root.find(head)) is not None:
            root.remove(node)
    return doc.to_str()


def sheet_pins(root: SList) -> list[dict[str, str]]:
    """Sheet pins for a block's hierarchical labels, top to bottom; outputs on the right."""
    seen: dict[str, tuple[float, float, str]] = {}
    for lab in root.lists("hierarchical_label"):
        name = lab.value(0, "") or ""
        if name in seen:
            continue
        shape = lab.get("shape") or "passive"
        at = lab.find("at")
        xy = at.nums()[:2] if at is not None else [0.0, 0.0]
        seen[name] = (xy[1], xy[0], shape if shape in PIN_TYPES else "passive")
    out = []
    for name, (_, _, shape) in sorted(seen.items(), key=lambda kv: (kv[1][0], kv[1][1])):
        out.append({"name": name, "type": shape,
                    "side": "right" if shape == "output" else "left"})
    return out


def _flat(node: SList) -> str:
    return re.sub(r"\s+", " ", node.to_str()).strip()


def _symbol_key(sym: SList) -> str:
    """A symbol as text, without what differs between copies (instance data, the
    reference number)."""
    c = sexpr.copy(sym)
    if (inst := c.find("instances")) is not None:
        c.remove(inst)
    for p in c.lists("property"):
        if p.value(0) == "Reference" and len(p.atoms()) > 1:
            p.items[2].set(re.sub(r"(\d+|\?+)$", "", p.value(1, "") or ""))
    return _flat(c)


def _props(sym: SList) -> dict[str, str]:
    return {p.value(0, "") or "": p.value(1, "") or "" for p in sym.lists("property")}


SKIP_TOP = {"symbol", "lib_symbols", "uuid", "version", "generator", "generator_version",
            "paper", "title_block", "embedded_fonts", "sheet_instances", "symbol_instances"}


def compare(copy_text: str, block_text: str) -> dict[str, Any]:
    """What the block changes relative to the copy: symbols by uuid, library symbols
    by name, other items (wires, labels, ...) by content."""
    a, b = sexpr.parse(copy_text).root, sexpr.parse(block_text).root
    sa = {s.get("uuid"): s for s in a.lists("symbol")}
    sb = {s.get("uuid"): s for s in b.lists("symbol")}

    def label(s: SList) -> str:
        p = _props(s)
        return f"{p.get('Reference', '?')} ({p.get('Value', '')})"

    out: dict[str, Any] = {}
    added = [label(sb[u]) for u in sb if u not in sa]
    removed = [label(sa[u]) for u in sa if u not in sb]
    changed = []
    for u in sa.keys() & sb.keys():
        if _symbol_key(sa[u]) == _symbol_key(sb[u]):
            continue
        pa, pb = _props(sa[u]), _props(sb[u])
        what = [k for k in sorted(pa.keys() | pb.keys())
                if k != "Reference" and pa.get(k) != pb.get(k)]
        if sa[u].get("lib_id") != sb[u].get("lib_id"):
            what.insert(0, "lib_id")
        if _flat(sa[u].find("at")) != _flat(sb[u].find("at")):
            what.append("position")
        changed.append({"symbol": label(sa[u]), "changed": what or ["other"]})
    if added:
        out["symbols_added"] = added
    if removed:
        out["symbols_removed"] = removed
    if changed:
        out["symbols_changed"] = changed

    def libs(root: SList) -> dict[str, str]:
        ls = root.find("lib_symbols")
        return {s.value(0, "") or "": _flat(s) for s in ls.lists("symbol")} if ls else {}
    la, lb = libs(a), libs(b)
    lib_diff = sorted(k for k in la.keys() | lb.keys() if la.get(k) != lb.get(k))
    if lib_diff:
        out["library_symbols_changed"] = lib_diff

    def others(root: SList) -> Counter:
        return Counter((n.head, _flat(n)) for n in root.lists() if n.head not in SKIP_TOP)
    oa, ob = others(a), others(b)
    plus, minus = ob - oa, oa - ob
    if plus:
        out["items_added"] = dict(Counter(k for k, _ in plus.elements()))
    if minus:
        out["items_removed"] = dict(Counter(k for k, _ in minus.elements()))
    out["same"] = not out
    return out


def merged_copy(copy_text: str | None, block_text: str) -> tuple[sexpr.Document, list[SList]]:
    """The block schematic with the copy's instance data kept for symbols that are in
    both; returns the document and the symbols that are new (no references yet)."""
    doc = sexpr.parse(block_text)
    old = {}
    if copy_text is not None:
        old = {s.get("uuid"): s for s in sexpr.parse(copy_text).root.lists("symbol")}
    fresh = []
    for sym in doc.root.lists("symbol"):
        prev = old.get(sym.get("uuid"))
        inst = prev.find("instances") if prev is not None else None
        if inst is not None:
            sym.append(sexpr.copy(inst))
        else:
            fresh.append(sym)
    return doc, fresh


def ref_prefix(sym: SList) -> str:
    ref = _props(sym).get("Reference", "") or "U"
    return re.sub(r"(\d+|\?+)$", "", ref) or "U"


def sheet_node(parent_root: SList, uid: str) -> SList | None:
    return next((s for s in parent_root.lists("sheet") if s.get("uuid") == uid), None)


def link_of(sheet: SList) -> str | None:
    return _props(sheet).get(LINK) or None


# --- layout ---------------------------------------------------------------------------

def _path(fp: SList) -> tuple[str, ...]:
    return tuple(x for x in (fp.get("path") or "").split("/") if x)


class NetTable:
    """Item nets in either file style: (net 3) with top-level (net 3 "name")
    declarations, or KiCad 10's (net "name")."""

    def __init__(self, root: SList) -> None:
        self.names = {int(n.atoms()[0].number()): n.value(1, "") or ""
                      for n in root.lists("net") if len(n.atoms()) >= 2}

    def of(self, node: SList) -> str:
        if node.head == "zone" and node.get("net_name") is not None:
            return node.get("net_name") or ""
        net = node.find("net")
        if net is None:
            return ""
        atoms = net.atoms()
        if not atoms:
            return ""
        if atoms[-1].is_string or len(atoms) > 1:
            return atoms[-1].value
        try:
            return self.names.get(int(atoms[0].number()), "")
        except ValueError:
            return atoms[0].value


def item_points(node: SList) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    if node.head == "via":
        at = node.find("at")
        return [tuple(at.nums()[:2])] if at is not None else []
    if node.head in ("segment", "arc"):
        return [tuple(node.find(k).nums()[:2]) for k in ("start", "mid", "end")
                if node.find(k) is not None]
    for poly in node.lists("polygon"):
        for p in poly.walk():
            if p.head in ("xy", "start", "mid", "end") and len(p.atoms()) >= 2:
                pts.append(tuple(p.nums()[:2]))
    return pts


def _is_placement_area(zone: SList) -> bool:
    pl = zone.find("placement")
    return pl is not None and (pl.get("enabled") == "yes" or pl.find("sheetname") is not None
                               or pl.find("source") is not None)


def extract_layout(text: str, prefix: tuple[str, ...]) -> tuple[str, dict[str, Any]]:
    """The sheet's footprints and their own routing as a block board file, footprint
    paths made relative to the sheet."""
    doc = sexpr.parse(text)
    root = doc.root
    if root.head != "kicad_pcb":
        raise errors.KicadError(errors.PARSE_FAILED, "not a board")
    nets = NetTable(root)
    n = len(prefix)
    fps = list(root.lists("footprint"))
    mine = [fp for fp in fps if _path(fp)[:n] == prefix and len(_path(fp)) > n]
    if not mine:
        raise errors.KicadError(errors.NOT_FOUND, "no footprint of the sheet is on the board",
                                hint="run pcb_update_from_schematic and place the parts "
                                     "first, or save the block with layout=false")
    ids = {id(fp) for fp in mine}
    owners: dict[str, set[int]] = {}
    for fp in fps:
        for pad in fp.lists("pad"):
            if name := nets.of(pad):
                owners.setdefault(name, set()).add(id(fp))
    # A net only these parts use is the block's own; its routing comes along.
    own = {name for name, o in owners.items() if o <= ids}
    xs = [fp.find("at").nums()[0] for fp in mine]
    ys = [fp.find("at").nums()[1] for fp in mine]
    margin = 5.0
    lo, hi = (min(xs) - margin, min(ys) - margin), (max(xs) + margin, max(ys) + margin)

    def inside(p) -> bool:
        return lo[0] <= p[0] <= hi[0] and lo[1] <= p[1] <= hi[1]

    keep: list[SList] = []
    counts: Counter = Counter()
    for node in list(root.lists()):
        if node.head not in BOARD_ITEMS:
            continue
        take = False
        if node.head == "footprint":
            take = id(node) in ids
        elif node.head in ROUTING:
            net = nets.of(node)
            if net:
                take = net in own
            elif node.head == "zone" and node.find("keepout") is not None:
                pts = item_points(node)
                take = bool(pts) and not _is_placement_area(node) and all(map(inside, pts))
        if take:
            keep.append(node)
            counts[node.head] += 1
        else:
            root.remove(node)
    used = {nets.of(pad) for fp in mine for pad in fp.lists("pad")} | own
    for decl in list(root.lists("net")):
        if len(decl.atoms()) >= 2 and decl.value(1) and decl.value(1) not in used:
            root.remove(decl)
    for fp in mine:
        fp.set("path", "/" + "/".join(_path(fp)[n:]))
        if fp.find("sheetname") is not None:
            fp.set("sheetname", "/")
    for zone in root.lists("zone"):
        for filled in list(zone.lists("filled_polygon")):
            zone.remove(filled)
    info = {"footprints": counts["footprint"], "tracks": counts["segment"] + counts["arc"],
            "vias": counts["via"], "zones": counts["zone"], "own_nets": len(own)}
    return doc.to_str(), info


@dataclass
class Layout:
    parts: list[Part]
    items: list[SList]
    nets: NetTable
    fields: dict[str, dict[str, SList]] = field(default_factory=dict)  # ref -> name -> node


def _part(fp: SList, nets: NetTable) -> Part:
    at = fp.find("at").nums()
    props = {p.value(0): p for p in fp.lists("property")}
    ref = props["Reference"].value(1, "") if "Reference" in props else ""
    locked = fp.has_flag("locked") or fp.get("locked") == "yes"
    return Part(ref=ref or "", path=_path(fp), sheet=fp.get("sheetname") or "/",
                sheet_file=fp.get("sheetfile") or "",
                at=(mm_to_nm(at[0]), mm_to_nm(at[1])), deg=at[2] if len(at) > 2 else 0.0,
                bottom=(fp.get("layer") or "F.Cu").startswith("B."), locked=locked,
                pads=[(p.value(0, "") or "", nets.of(p)) for p in fp.lists("pad")], obj=fp)


def read_layout(text: str) -> Layout:
    root = sexpr.parse(text).root
    if root.head != "kicad_pcb":
        raise errors.KicadError(errors.PARSE_FAILED, "not a board")
    nets = NetTable(root)
    parts = [_part(fp, nets) for fp in root.lists("footprint")]
    items = [n for n in root.lists() if n.head in ROUTING]
    return Layout(parts, items, nets)


def field_pose(fp: Part, prop: SList) -> tuple[tuple[int, int], float]:
    """A footprint field's board position (nm) and angle; the file stores the position
    relative to the footprint, turned with it."""
    at = prop.find("at").nums()
    local = (mm_to_nm(at[0]), mm_to_nm(at[1]))
    pos = Xf((0, 0), fp.at, fp.deg).pt(local)
    return pos, at[2] if len(at) > 2 else 0.0
