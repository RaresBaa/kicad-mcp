"""Edits of schematic files that no KiCad has open.

Coordinates: sheet mm with y down. Library symbols use y up; a placed symbol maps a
library point by flipping y, rotating counter-clockwise on screen by its angle, then
mirroring ((mirror x) flips vertically, (mirror y) horizontally). A pin's (at) is its
connection point and its angle points from there into the body.

Wires connect only at their ends, so a wire end landing on the middle of another
wire splits that wire and gets a junction, as the editor does.
"""

from __future__ import annotations

import math
import re
import uuid as uuidlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr
from ..backends.sexpr import SList, Sym
from ..model.library import SymbolInfo, SymbolLibrary, find_lib, split_lib_id, symbol_info
from ..model.schematic import Schematic, SheetInstance

GRID = 1.27
EPS = 1e-4
FONT = ["font", ["size", 1.27, 1.27]]

PAPER = {
    "A5": (210, 148), "A4": (297, 210), "A3": (420, 297), "A2": (594, 420),
    "A1": (841, 594), "A0": (1189, 841), "A": (279.4, 215.9), "B": (431.8, 279.4),
    "C": (558.8, 431.8), "D": (863.6, 558.8), "E": (1117.6, 863.6),
    "USLetter": (279.4, 215.9), "USLegal": (355.6, 215.9), "USLedger": (431.8, 279.4),
}

# Top-level order KiCad writes; new items go after the last one of their kind.
ORDER = ["lib_symbols", "junction", "no_connect", "bus_entry", "wire", "bus", "polyline",
         "label", "global_label", "hierarchical_label", "netclass_flag", "text",
         "text_box", "image", "symbol", "sheet", "sheet_instances", "embedded_fonts"]

LABEL_KINDS = ("label", "global_label", "hierarchical_label")


def new_uuid() -> str:
    return str(uuidlib.uuid4())


def snap(v: float, grid: float = GRID) -> float:
    return round(round(v / grid) * grid, 4)


def _r(v: float) -> float:
    return round(v, 4)


# --- geometry --------------------------------------------------------------------

def to_sheet(at: list[float], mirror: str | None, x: float, y: float) -> tuple[float, float]:
    """A library point of a symbol placed at (x, y, angle) with mirror -> sheet mm."""
    t = math.radians(at[2] if len(at) > 2 else 0)
    y = -y
    x, y = x * math.cos(t) + y * math.sin(t), -x * math.sin(t) + y * math.cos(t)
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    return _r(at[0] + x), _r(at[1] + y)


def to_lib(at: list[float], mirror: str | None, x: float, y: float) -> tuple[float, float]:
    x, y = x - at[0], y - at[1]
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    t = math.radians(-(at[2] if len(at) > 2 else 0))
    x, y = x * math.cos(t) + y * math.sin(t), -x * math.sin(t) + y * math.cos(t)
    return x, -y


def dir_to_sheet(at: list[float], mirror: str | None, angle: float) -> float:
    """A library direction (degrees, CCW, y up) -> sheet direction (same convention)."""
    x, y = to_sheet([0, 0, at[2] if len(at) > 2 else 0], mirror,
                    math.cos(math.radians(angle)), math.sin(math.radians(angle)))
    return round(math.degrees(math.atan2(-y, x))) % 360


def dir_to_lib(at: list[float], mirror: str | None, angle: float) -> float:
    x, y = math.cos(math.radians(angle)), -math.sin(math.radians(angle))
    lx, ly = to_lib([0, 0, at[2] if len(at) > 2 else 0], mirror, x, y)
    return round(math.degrees(math.atan2(ly, lx))) % 360


def step(x: float, y: float, angle: float, dist: float) -> tuple[float, float]:
    t = math.radians(angle)
    return _r(x + dist * math.cos(t)), _r(y - dist * math.sin(t))


def same(a, b) -> bool:
    return abs(a[0] - b[0]) < EPS and abs(a[1] - b[1]) < EPS


def on_segment(p, a, b) -> bool:
    """p strictly inside segment a-b."""
    if same(p, a) or same(p, b):
        return False
    cross = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    if abs(cross) > EPS * max(1.0, math.dist(a, b)):
        return False
    dot = (p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])
    return 0 < dot < (b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2


@dataclass
class Pin:
    number: str
    name: str
    type: str
    x: float
    y: float
    out: float          # direction away from the body, degrees (0 right, 90 up)
    hidden: bool

    @property
    def xy(self) -> tuple[float, float]:
        return (self.x, self.y)


def symbol_pins(sym: SList, lib: SList, info: SymbolInfo | None = None) -> list[Pin]:
    at = sym.find("at").nums()
    mirror = sym.get("mirror")
    unit = int(sym.get_num("unit", 1) or 1)
    style = int(sym.get_num("body_style", 1) or sym.get_num("convert", 1) or 1)
    out = []
    for p in (info or symbol_info(lib)).pins:
        if p["unit"] not in (0, unit) or p["body_style"] not in (0, style) or not p["at"]:
            continue
        px, py = p["at"][:2]
        a = p["at"][2] if len(p["at"]) > 2 else 0
        x, y = to_sheet(at, mirror, px, py)
        out.append(Pin(p["number"], p["name"], p["type"], x, y,
                       dir_to_sheet(at, mirror, a + 180), p["hidden"]))
    return out


def lib_points(lib: SList, unit: int, style: int = 1) -> list[tuple[float, float]]:
    """Points that outline a library symbol's body and pins (library coords)."""
    pts: list[tuple[float, float]] = []
    info = symbol_info(lib)
    for p in info.pins:
        if p["unit"] in (0, unit) and p["at"]:
            pts.append(tuple(p["at"][:2]))
    for sub in lib.lists("symbol"):
        parts = (sub.value(0, "") or "").rsplit("_", 2)
        u = int(parts[1]) if len(parts) == 3 and parts[1].isdigit() else 0
        s = int(parts[2]) if len(parts) == 3 and parts[2].isdigit() else 1
        if u not in (0, unit) or s not in (0, style):
            continue
        for g in sub.lists():
            if g.head == "circle":
                c, r = g.find("center"), g.get_num("radius", 0) or 0
                if c:
                    cx, cy = c.nums()[:2]
                    pts += [(cx - r, cy - r), (cx + r, cy + r)]
                continue
            for key in ("start", "end", "mid", "at"):
                n = g.find(key)
                if n:
                    pts.append(tuple(n.nums()[:2]))
            for xy in g.walk("xy"):
                pts.append(tuple(xy.nums()[:2]))
    return pts


def reach_box(lib: SList, unit: int, rotation: float, mirror: str | None,
              reach: float = 5.08, info: SymbolInfo | None = None) -> list[float]:
    """Sheet-oriented box of a symbol relative to its anchor, with room for a stub
    and label on every pin."""
    pts = list(lib_points(lib, unit))
    for p in (info or symbol_info(lib)).pins:
        if p["unit"] in (0, unit) and p["at"]:
            a = math.radians((p["at"][2] if len(p["at"]) > 2 else 0) + 180)
            pts.append((p["at"][0] + reach * math.cos(a), p["at"][1] + reach * math.sin(a)))
    return bbox(to_sheet([0, 0, rotation], mirror, *pt) for pt in pts) or [0, 0, 0, 0]


def bbox(points) -> list[float] | None:
    points = list(points)
    if not points:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def overlaps(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


# --- library symbols ---------------------------------------------------------------

_LIBS: dict[Path, tuple[tuple[int, int, int], SymbolLibrary]] = {}


def _library(path: Path) -> SymbolLibrary:
    """A parsed library, kept while the file is unchanged: the big stock ones take
    most of a second to parse. Callers only read it (symbols are copied out)."""
    try:
        st = path.stat()
    except OSError:
        return SymbolLibrary(path)
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _LIBS.get(path)
    if hit is None or hit[0] != key:
        if len(_LIBS) >= 16:
            _LIBS.pop(next(iter(_LIBS)))
        hit = _LIBS[path] = (key, SymbolLibrary(path))
    return hit[1]


def load_lib_symbol(lib_id: str, project_dir: Path | None) -> SList:
    """The library symbol as the schematic caches it: named lib_id, derived symbols
    flattened onto their parent."""
    nick, name = split_lib_id(lib_id)
    lib = _library(Path(find_lib("sym", nick, project_dir).path))
    nodes = lib.nodes()
    if name not in nodes:
        raise errors.KicadError(errors.NOT_FOUND, f"no symbol {name!r} in library {nick}",
                                hint="lib_search_symbols finds symbols by name or keyword")
    node = _flatten(nodes, name, 0)
    node.items[1] = sexpr.Atom(sexpr.quote(lib_id), " ")
    return node


def _flatten(nodes: dict[str, SList], name: str, depth: int) -> SList:
    src = nodes[name]
    parent = src.get("extends")
    if not parent:
        out = sexpr.copy(src)
    else:
        if depth > 8 or parent not in nodes:
            raise errors.KicadError(errors.PARSE_FAILED, f"{name} extends missing {parent}")
        out = _flatten(nodes, parent, depth + 1)
        props = {p.value(0): p for p in out.lists("property")}
        for p in src.lists("property"):
            new = sexpr.copy(p)
            old = props.get(p.value(0))
            if old is not None:
                sexpr._shift(new, out._child_indent())
                out.items[out.items.index(old)] = new
                new.pre = old.pre
            else:
                last = list(out.lists("property"))[-1]
                out.insert_after(last, new)
    bare = name.split(":")[-1]
    for sub in out.lists("symbol"):
        parts = (sub.value(0, "") or "").rsplit("_", 2)
        if len(parts) == 3:
            sub.items[1] = sexpr.Atom(sexpr.quote(f"{bare}_{parts[1]}_{parts[2]}"), " ")
    return out


# --- the editor ---------------------------------------------------------------------

class SchematicEdit:
    """A hierarchy opened for editing; nothing is written until save()."""

    def __init__(self, root_file: Path) -> None:
        self.sch = Schematic(root_file)
        locked = sorted({s.file.name for s in self.sch.sheets if paths.open_in_editor(s.file)})
        if locked:
            raise errors.KicadError(
                errors.FILE_OPEN_IN_EDITOR, f"open in KiCad: {', '.join(locked)}",
                hint="close the schematic editor (or delete a stale ~….lck file) first; "
                     "KiCad 10 cannot be edited live or told to reload a schematic")
        self.project = self.sch.project_name
        self.project_dir = self.sch.root_file.parent
        self.original = {f: d.to_str() for f, d in self.sch._docs.items()}
        self.dirty: set[Path] = set()
        self.created: list[Path] = []
        self.notes: list[str] = []
        self.cache: dict | None = None

    def bulk(self) -> None:
        """Cache symbol pins and boxes while adding many things; only safe when the
        edit adds items and never moves or deletes them."""
        self.cache = {}

    def info(self, lib: SList) -> SymbolInfo:
        if self.cache is None:
            return symbol_info(lib)
        hit = self.cache.get(("info", id(lib)))
        if hit is None or hit[0] is not lib:
            hit = self.cache[("info", id(lib))] = (lib, symbol_info(lib))
        return hit[1]

    # --- sheets --------------------------------------------------------------------

    def sheet(self, which: str | None) -> SheetInstance:
        if not which:
            return self.sch.sheets[0]
        for s in self.sch.sheets:
            if which in (s.path, s.name, s.file.name, str(s.file)):
                return s
        raise errors.KicadError(errors.NOT_FOUND, f"no sheet {which!r}",
                                hint="sch_overview lists sheets by path, name and file")

    def instances(self, file: Path) -> list[SheetInstance]:
        return [s for s in self.sch.sheets if s.file == file]

    def touch(self, sheet: SheetInstance) -> None:
        self.dirty.add(sheet.file)

    # --- lookup --------------------------------------------------------------------

    def lib_of(self, sheet_root: SList, sym: SList) -> SList:
        lib = self.sch.symbol_lib(sheet_root, sym)
        if lib is None:
            raise errors.KicadError(errors.PARSE_FAILED,
                                    f"{sym.get('lib_id')} is missing from lib_symbols")
        return lib

    def ref_of(self, sym: SList, sheet: SheetInstance) -> str:
        for p in sym.walk("path"):
            if p.value(0) == sheet.path:
                return p.get("reference", "") or ""
        for p in sym.lists("property"):
            if p.value(0) == "Reference":
                return p.value(1, "") or ""
        return ""

    def symbols(self, ref: str) -> list[tuple[SheetInstance, SList]]:
        out = []
        for sheet in self.sch.sheets:
            for sym in sheet.root.lists("symbol"):
                if self.ref_of(sym, sheet) == ref:
                    out.append((sheet, sym))
        if not out:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbol {ref}",
                                    hint="sch_list_symbols shows the references")
        return out

    def all_refs(self) -> set[str]:
        refs = set()
        for sheet in self.sch.sheets:
            for sym in sheet.root.lists("symbol"):
                refs.add(self.ref_of(sym, sheet))
        return refs

    def pin(self, spec: str) -> tuple[SheetInstance, SList, Pin]:
        if "." not in spec:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"pin {spec!r}: use REF.PIN, e.g. U3.7")
        ref, num = spec.rsplit(".", 1)
        if ref not in self.all_refs():
            hit = self.sheet_pin(ref, num)
            if hit is not None:
                return hit
        names = []
        for sheet, sym in self.symbols(ref):
            for p in symbol_pins(sym, self.lib_of(sheet.root, sym)):
                names.append(p.name)
                if p.number == num:
                    return sheet, sym, p
        by_name = [(sheet, sym, p) for sheet, sym in self.symbols(ref)
                   for p in symbol_pins(sym, self.lib_of(sheet.root, sym)) if p.name == num]
        if len(by_name) == 1:
            return by_name[0]
        raise errors.KicadError(errors.NOT_FOUND, f"{ref} has no placed pin {num}",
                                hint="sch_get_symbol lists pin numbers; the pin may be on "
                                     "a unit that is not placed")

    def sheet_pin(self, name: str, pin: str) -> tuple[SheetInstance, SList, Pin] | None:
        """A pin on the sheet symbol named name, as a Pin pointing out of the sheet."""
        for sheet in self.sch.sheets:
            for node in sheet.root.lists("sheet"):
                names = {p.value(1) for p in node.lists("property")
                         if p.value(0) in ("Sheetname", "Sheet name")}
                if name not in names:
                    continue
                for sp in node.lists("pin"):
                    if sp.value(0) == pin:
                        x, y, *a = sp.find("at").nums()
                        return sheet, node, Pin(pin, pin, sp.value(1, "") or "", x, y,
                                                (a[0] if a else 0) % 360, False)
                raise errors.KicadError(errors.NOT_FOUND, f"sheet {name} has no pin {pin}")
        return None

    def item(self, uid: str) -> tuple[SheetInstance, SList]:
        for sheet in self.sch.sheets:
            for node in sheet.root.lists():
                if node.get("uuid") == uid:
                    return sheet, node
        raise errors.KicadError(errors.NOT_FOUND, f"no item with uuid {uid}")

    # --- connection points ---------------------------------------------------------

    def wires(self, root: SList) -> list[tuple[SList, tuple, tuple]]:
        out = []
        for w in root.lists("wire"):
            pts = [tuple(xy.nums()[:2]) for xy in w.find("pts").lists("xy")]
            if len(pts) == 2:
                out.append((w, pts[0], pts[1]))
        return out

    def pin_points(self, root: SList) -> list[tuple[float, float]]:
        key = ("pins", id(root))
        if self.cache is not None and key in self.cache:
            return self.cache[key]
        pts = []
        for sym in root.lists("symbol"):
            lib = self.sch.symbol_lib(root, sym)
            if lib is not None:
                pts += [p.xy for p in symbol_pins(sym, lib, self.info(lib))]
        if self.cache is not None:
            self.cache[key] = pts
        return pts

    def things_at(self, root: SList, pt) -> dict[str, list]:
        found: dict[str, list] = {"wire_ends": [], "wire_mid": [], "labels": [],
                                  "pins": [], "no_connect": [], "junction": []}
        for w, a, b in self.wires(root):
            if same(pt, a) or same(pt, b):
                found["wire_ends"].append(w)
            elif on_segment(pt, a, b):
                found["wire_mid"].append(w)
        for kind in LABEL_KINDS:
            for lab in root.lists(kind):
                if same(lab.find("at").nums(), pt):
                    found["labels"].append(lab)
        for kind in ("no_connect", "junction"):
            for n in root.lists(kind):
                if same(n.find("at").nums(), pt):
                    found[kind].append(n)
        found["pins"] = [p for p in self.pin_points(root) if same(p, pt)]
        return found

    # --- adding items --------------------------------------------------------------

    def insert(self, root: SList, node: SList) -> SList:
        kind = node.head
        if self.cache is not None and kind == "symbol":
            self.cache.pop(("pins", id(root)), None)
            self.cache.pop(("boxes", id(root)), None)
        rank = ORDER.index(kind) if kind in ORDER else ORDER.index("symbol")
        last_same = None
        first_later = None
        for item in root.items:
            if not isinstance(item, SList):
                continue
            if item.head == kind:
                last_same = item
            elif first_later is None and item.head in ORDER and ORDER.index(item.head) > rank:
                first_later = item
        if last_same is not None:
            return root.insert_after(last_same, node)
        if first_later is not None:
            return root.insert(root.items.index(first_later), node)
        return root.append(node)

    def add_wire(self, sheet: SheetInstance, a, b) -> list[str]:
        """Add a wire a-b, split at points already on it; returns new uuids."""
        root = sheet.root
        a, b = (_r(a[0]), _r(a[1])), (_r(b[0]), _r(b[1]))
        if same(a, b):
            return []
        cuts = {a, b}
        for p in self._connection_points(root):
            if on_segment(p, a, b):
                cuts.add(p)
        pts = sorted(cuts, key=lambda p: math.dist(a, p))
        ids = []
        for p, q in zip(pts, pts[1:]):
            uid = new_uuid()
            self.insert(root, sexpr.build([
                "wire", ["pts", ["xy", p[0], p[1]], ["xy", q[0], q[1]]],
                ["stroke", ["width", 0], ["type", Sym("default")]], ["uuid", uid]]))
            ids.append(uid)
        for p in pts:
            self.attach(sheet, p)
        self.touch(sheet)
        return ids

    def _connection_points(self, root: SList) -> list[tuple]:
        pts = []
        for _, a, b in self.wires(root):
            pts += [a, b]
        pts += self.pin_points(root)
        for kind in LABEL_KINDS:
            pts += [tuple(lab.find("at").nums()[:2]) for lab in root.lists(kind)]
        for s in root.lists("sheet"):
            pts += [tuple(p.find("at").nums()[:2]) for p in s.lists("pin")]
        return pts

    def attach(self, sheet: SheetInstance, pt) -> None:
        """Split any wire whose middle is at pt; add a junction where 3+ ends meet."""
        root = sheet.root
        for w, a, b in self.wires(root):
            if on_segment(pt, a, b):
                xys = list(w.find("pts").lists("xy"))
                xys[1].atoms()[0].set(pt[0])
                xys[1].atoms()[1].set(pt[1])
                self.insert(root, sexpr.build([
                    "wire", ["pts", ["xy", pt[0], pt[1]], ["xy", b[0], b[1]]],
                    ["stroke", ["width", 0], ["type", Sym("default")]], ["uuid", new_uuid()]]))
        t = self.things_at(root, pt)
        ends = len(t["wire_ends"]) + len(t["pins"])
        if ends >= 3 and not t["junction"]:
            self.insert(root, sexpr.build([
                "junction", ["at", pt[0], pt[1]], ["diameter", 0],
                ["color", 0, 0, 0, 0], ["uuid", new_uuid()]]))

    def add_label(self, sheet: SheetInstance, kind: str, text: str, pt, angle: float,
                  shape: str = "bidirectional") -> str:
        if kind not in LABEL_KINDS:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"label kind must be one of {', '.join(LABEL_KINDS)}")
        angle = round(angle / 90) % 4 * 90
        uid = new_uuid()
        if kind == "label":
            just = ["justify", Sym("left" if angle in (0, 90) else "right"), Sym("bottom")]
        else:
            just = ["justify", Sym("left" if angle in (0, 90) else "right")]
        spec: list[Any] = [kind, text]
        if kind != "label":
            spec.append(["shape", Sym(shape)])
        spec += [["at", _r(pt[0]), _r(pt[1]), angle]]
        if kind != "label":
            spec.append(["fields_autoplaced", Sym("yes")])
        spec += [["effects", FONT, just], ["uuid", uid]]
        if kind == "global_label":
            spec.append(["property", "Intersheetrefs", "${INTERSHEET_REFS}",
                         ["at", _r(pt[0]), _r(pt[1]), 0], ["hide", Sym("yes")],
                         ["show_name", Sym("no")], ["do_not_autoplace", Sym("no")],
                         ["effects", FONT, just]])
        self.insert(sheet.root, sexpr.build(spec))
        self.touch(sheet)
        return uid

    def add_no_connect(self, sheet: SheetInstance, pt) -> str:
        uid = new_uuid()
        self.insert(sheet.root, sexpr.build(["no_connect", ["at", _r(pt[0]), _r(pt[1])],
                                             ["uuid", uid]]))
        self.touch(sheet)
        return uid

    def add_junction(self, sheet: SheetInstance, pt) -> str:
        uid = new_uuid()
        self.insert(sheet.root, sexpr.build([
            "junction", ["at", _r(pt[0]), _r(pt[1])], ["diameter", 0],
            ["color", 0, 0, 0, 0], ["uuid", uid]]))
        self.touch(sheet)
        return uid

    def add_text(self, sheet: SheetInstance, text: str, pt, size: float, angle: float) -> str:
        uid = new_uuid()
        self.insert(sheet.root, sexpr.build([
            "text", text, ["exclude_from_sim", Sym("no")], ["at", _r(pt[0]), _r(pt[1]), angle],
            ["effects", ["font", ["size", size, size]], ["justify", Sym("left"), Sym("bottom")]],
            ["uuid", uid]]))
        self.touch(sheet)
        return uid

    def add_text_box(self, sheet: SheetInstance, text: str, pt, box, size: float,
                     angle: float) -> str:
        uid = new_uuid()
        margin = _r(size * 0.75)  # KiCad's default margin for a text size
        self.insert(sheet.root, sexpr.build([
            "text_box", text, ["exclude_from_sim", Sym("no")],
            ["at", _r(pt[0]), _r(pt[1]), angle], ["size", _r(box[0]), _r(box[1])],
            ["margins", margin, margin, margin, margin],
            ["stroke", ["width", 0], ["type", Sym("default")]], ["fill", ["type", Sym("none")]],
            ["effects", ["font", ["size", size, size]], ["justify", Sym("left"), Sym("top")]],
            ["uuid", uid]]))
        self.touch(sheet)
        return uid

    # --- things hung on pins ---------------------------------------------------------

    def free(self, root: SList, pt) -> bool:
        return not any(self.things_at(root, pt).values())

    def label_spot(self, sheet: SheetInstance, pin: Pin, stub: float) -> list[tuple]:
        """Wire path from a pin to where its label goes (just the pin if a wire or
        label is already there, or nothing is free)."""
        t = self.things_at(sheet.root, pin.xy)
        if not t["wire_ends"] and not t["labels"]:
            for length in (stub, stub * 2):
                cand = step(pin.x, pin.y, pin.out, length)
                if self.free(sheet.root, cand):
                    return [pin.xy, cand]
        return [pin.xy]

    def power_spot(self, sheet: SheetInstance, pin: Pin, natural: float,
                   stub: float) -> tuple[list[tuple], float]:
        """Wire path for a power symbol and the direction its body should point:
        upright where possible, so straight out, or out and then bent toward the
        symbol's own direction (down for GND, up for supplies)."""
        t = self.things_at(sheet.root, pin.xy)
        if t["wire_ends"] or t["labels"]:
            return [pin.xy], pin.out
        a = step(pin.x, pin.y, pin.out, stub)
        path, body = [pin.xy, a], pin.out
        if pin.out == natural:
            body = natural
        elif pin.out != (natural + 180) % 360:
            path.append(step(*a, natural, stub))
            body = natural
        if all(self.free(sheet.root, q) for q in path[1:]):
            return path, body
        return [pin.xy], pin.out

    def wire_path(self, sheet: SheetInstance, path: list[tuple]) -> None:
        for a, b in zip(path, path[1:]):
            self.add_wire(sheet, a, b)

    def label_pin(self, sheet: SheetInstance, pin: Pin, kind: str, text: str,
                  stub: float, shape: str = "bidirectional") -> tuple[str, tuple]:
        path = self.label_spot(sheet, pin, stub)
        self.wire_path(sheet, path)
        return self.add_label(sheet, kind, text, path[-1], pin.out, shape), path[-1]

    def power_pin(self, sheet: SheetInstance, pin: Pin, lib_id: str,
                  stub: float) -> tuple[SList, str]:
        lib = self.ensure_lib(sheet, lib_id)
        lp = symbol_info(lib).pins[0]
        natural = (lp["at"][2] if len(lp["at"]) > 2 else 0) % 360
        path, body = self.power_spot(sheet, pin, natural, stub)
        self.wire_path(sheet, path)
        return self.place_power(sheet, lib_id, path[-1], body)

    def power_pose(self, lib: SList, end, body: float) -> list[float]:
        """Anchor and rotation that put a power symbol's pin on end, body toward body."""
        lp = symbol_info(lib).pins[0]
        rot = (body - (lp["at"][2] if len(lp["at"]) > 2 else 0)) % 360
        off = to_sheet([0, 0, rot], None, *lp["at"][:2])
        return [end[0] - off[0], end[1] - off[1], rot]

    def place_power(self, sheet: SheetInstance, lib_id: str, end, body: float) -> tuple[SList, str]:
        lib = self.ensure_lib(sheet, lib_id)
        x, y, rot = self.power_pose(lib, end, body)
        return self.place_symbol(sheet, lib_id, [x, y], rot, None, 1, self.next_ref("#PWR"), {})

    # --- symbols -------------------------------------------------------------------

    def ensure_lib(self, sheet: SheetInstance, lib_id: str, replace: bool = False) -> SList:
        root = sheet.root
        libs = root.find("lib_symbols")
        if libs is None:
            libs = self.insert(root, sexpr.build(["lib_symbols"]))
        existing = self.sch.lib_symbol(root, lib_id)
        if existing is not None and not replace:
            return existing
        node = load_lib_symbol(lib_id, self.project_dir)
        if "\n" not in libs.post and not list(libs.lists()):
            indent = root._child_indent()
            libs.post = "\n" + indent
        if existing is not None:
            libs.items[libs.items.index(existing)] = node
            node.pre = existing.pre
            sexpr._shift(node, libs._child_indent())
            return node
        later = next((s for s in libs.lists("symbol") if (s.value(0) or "") > lib_id), None)
        if later is not None:
            libs.insert(libs.items.index(later), node)
        else:
            libs.append(node)
        self.touch(sheet)
        return node

    def next_ref(self, prefix: str, taken: set[str] | None = None, start: int = 1) -> str:
        taken = taken if taken is not None else self.all_refs()
        nums = {int(m.group(1)) for r in taken
                if (m := re.fullmatch(re.escape(prefix) + r"(\d+)", r))}
        n = start
        while n in nums:
            n += 1
        return f"{prefix}{n}"

    def place_symbol(self, sheet: SheetInstance, lib_id: str, at: list[float] | None,
                     rotation: float, mirror: str | None, unit: int, ref: str | None,
                     fields: dict[str, str], body_style: int = 1) -> tuple[SList, str]:
        lib = self.ensure_lib(sheet, lib_id)
        info = symbol_info(lib)
        if unit < 1 or unit > info.units:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{lib_id} has {info.units} unit(s); got unit {unit}")
        if mirror not in (None, "x", "y"):
            raise errors.KicadError(errors.INVALID_ARGUMENT, "mirror is 'x', 'y' or null")
        rotation = round(rotation / 90) % 4 * 90
        prefix = (info.properties.get("Reference") or "U").rstrip("?")
        if not ref:
            ref = self.next_ref(prefix)
        if at is None:
            at = self.free_spot(sheet, reach_box(lib, unit, rotation, mirror))
        pos = [snap(at[0]), snap(at[1]), rotation]
        if not same(pos, at):
            self.notes.append(f"position snapped to the {GRID} mm grid: {pos[:2]}")
        values = {"Reference": ref, "Value": info.properties.get("Value") or info.name.split(":")[-1],
                  **fields}
        spec: list[Any] = ["symbol", ["lib_id", lib_id], ["at", *pos]]
        if mirror:
            spec.append(["mirror", Sym(mirror)])
        spec += [["unit", unit], ["body_style", body_style]]
        for flag, default in (("exclude_from_sim", "no"), ("in_bom", "yes"),
                              ("on_board", "yes"), ("in_pos_files", "yes")):
            spec.append([flag, Sym(lib.get(flag) or default)])
        spec += [["dnp", Sym("no")], ["uuid", new_uuid()]]
        node = sexpr.build(spec)
        seen = set()
        for p in lib.lists("property"):
            name = p.value(0, "") or ""
            if name.startswith("ki_"):
                continue
            seen.add(name)
            prop = sexpr.copy(p)
            prop.items[2].set(values.get(name, p.value(1, "") or ""))
            pat = prop.find("at")
            if pat is not None:
                nums = pat.nums()
                x, y = to_sheet(pos, mirror, nums[0], nums[1])
                pat.atoms()[0].set(x)
                pat.atoms()[1].set(y)
            for junk in list(prop.lists("id")):
                prop.remove(junk)
            node.append(prop)
        for name, value in fields.items():
            if name not in seen:
                node.append(self._new_field(name, value, pos))
        numbers = []
        for p in info.pins:
            if p["number"] not in numbers:
                numbers.append(p["number"])
        for num in numbers:
            node.append(sexpr.build(["pin", num, ["uuid", new_uuid()]]))
        node.append(sexpr.build(["instances", ["project", self.project, *[
            ["path", inst.path, ["reference", ref], ["unit", unit]]
            for inst in self.instances(sheet.file)]]]))
        self.insert(sheet.root, node)
        self.touch(sheet)
        return node, ref

    def _new_field(self, name: str, value: str, pos) -> SList:
        return sexpr.build(["property", name, value, ["at", pos[0], pos[1], 0],
                            ["hide", Sym("yes")], ["show_name", Sym("no")],
                            ["do_not_autoplace", Sym("no")], ["effects", FONT]])

    def free_spot(self, sheet: SheetInstance, box: list[float]) -> list[float]:
        """First grid spot, left to right and top to bottom, where box (relative to the
        anchor) plus a margin overlaps nothing already on the sheet."""
        root = sheet.root
        paper = root.find("paper")
        size = PAPER.get(paper.value(0, "A4") if paper else "A4", PAPER["A4"])
        if paper is not None and paper.value(0) == "User":
            size = tuple(paper.nums()[:2]) if len(paper.atoms()) >= 3 else size
        if paper is not None and "portrait" in paper.values():
            size = (size[1], size[0])
        margin = 2.54
        taken = self.occupied(root)
        step_mm = 2.54 * 5
        y = 25.4
        while y < size[1] - 45:
            x = 25.4
            while x < size[0] - 25.4:
                ax, ay = snap(x - box[0], 2.54), snap(y - box[1], 2.54)
                cand = [ax + box[0] - margin, ay + box[1] - margin,
                        ax + box[2] + margin, ay + box[3] + margin]
                if cand[2] < size[0] - 12 and cand[3] < size[1] - 40 and \
                        not any(overlaps(cand, t) for t in taken):
                    return [ax, ay]
                x += step_mm
            y += step_mm
        raise errors.KicadError(errors.INVALID_ARGUMENT, "no free space on the sheet",
                                hint="pass at=[x, y], or use a bigger paper size")

    def occupied(self, root: SList) -> list[list[float]]:
        key = ("boxes", id(root))
        if self.cache is not None and key in self.cache:
            boxes = list(self.cache[key])
        else:
            boxes = self._symbol_boxes(root)
            if self.cache is not None:
                self.cache[key] = list(boxes)
        for _, a, b in self.wires(root):
            boxes.append([min(a[0], b[0]) - 0.5, min(a[1], b[1]) - 0.5,
                          max(a[0], b[0]) + 0.5, max(a[1], b[1]) + 0.5])
        for kind in (*LABEL_KINDS, "text"):
            for lab in root.lists(kind):
                x, y = lab.find("at").nums()[:2]
                w = 1.27 * 0.7 * len(lab.value(0) or "") + 2
                boxes.append([x - w, y - 2, x + w, y + 2])
        for s in root.lists("sheet"):
            x, y = s.find("at").nums()[:2]
            w, h = s.find("size").nums()[:2]
            boxes.append([x, y - 2, x + w, y + h + 2])
        return boxes

    def _symbol_boxes(self, root: SList) -> list[list[float]]:
        boxes = []
        for sym in root.lists("symbol"):
            lib = self.sch.symbol_lib(root, sym)
            if lib is None:
                continue
            at, mirror = sym.find("at").nums(), sym.get("mirror")
            unit = int(sym.get_num("unit", 1) or 1)
            b = reach_box(lib, unit, at[2] if len(at) > 2 else 0, mirror, info=self.info(lib))
            boxes.append([at[0] + b[0], at[1] + b[1], at[0] + b[2], at[1] + b[3]])
            for p in sym.lists("property"):
                if not p.has_flag("hide") and p.find("at") is not None and p.value(1):
                    x, y = p.find("at").nums()[:2]
                    w = 1.27 * 0.6 * len(p.value(1) or "")
                    boxes.append([x - w / 2, y - 1, x + w / 2, y + 1])
        return boxes

    def set_ref(self, sym: SList, sheet: SheetInstance, ref: str) -> None:
        found = False
        for p in sym.walk("path"):
            if p.value(0) == sheet.path:
                p.set("reference", ref)
                found = True
        if not found:
            inst = sym.find("instances")
            if inst is None:
                inst = sym.append(sexpr.build(["instances", ["project", self.project]]))
            proj = inst.find("project") or inst.append(sexpr.build(["project", self.project]))
            proj.append(sexpr.build(["path", sheet.path, ["reference", ref],
                                     ["unit", int(sym.get_num("unit", 1) or 1)]]))
        if len(self.instances(sheet.file)) == 1 or sheet == self.instances(sheet.file)[0]:
            for p in sym.lists("property"):
                if p.value(0) == "Reference":
                    p.items[2].set(ref)
        self.touch(sheet)

    def set_field(self, sym: SList, name: str, value: str | None) -> str:
        """Set, add or (value None) remove a field; returns what happened."""
        props = {p.value(0): p for p in sym.lists("property")}
        if value is None:
            if name in ("Reference", "Value", "Footprint", "Datasheet", "Description"):
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"{name} is a standard field; set it to '' instead")
            if name in props:
                sym.remove(props[name])
                return "removed"
            return "absent"
        if name in props:
            if props[name].value(1) == value:
                return "unchanged"
            props[name].items[2].set(value)
            return "set"
        last = list(sym.lists("property"))[-1]
        sym.insert_after(last, self._new_field(name, value, sym.find("at").nums()))
        return "added"

    def transform_symbol(self, sheet: SheetInstance, sym: SList, pos: list[float] | None,
                         rotation: float | None, mirror: str | None | bool,
                         drag: bool = True) -> dict[str, int]:
        """Move/rotate/mirror a placed symbol. Its fields go along. With drag, stubs and
        labels hanging off its pins move rigidly and other wires ending on a pin are
        stretched to it."""
        root = sheet.root
        lib = self.lib_of(root, sym)
        old_at = sym.find("at").nums()
        while len(old_at) < 3:
            old_at.append(0.0)
        old_m = sym.get("mirror")
        new_m = old_m if mirror is False else mirror
        new_at = [snap(pos[0]) if pos else old_at[0], snap(pos[1]) if pos else old_at[1],
                  old_at[2] if rotation is None else round(rotation / 90) % 4 * 90]

        def move_pt(x, y):
            return to_sheet(new_at, new_m, *to_lib(old_at, old_m, x, y))

        def move_dir(a):
            return dir_to_sheet(new_at, new_m, dir_to_lib(old_at, old_m, a))

        old_pins = symbol_pins(sym, lib)
        turned = new_at[2] != old_at[2] or new_m != old_m
        stats = {"rigid": 0, "relaid": 0, "stretched": 0}
        groups: list[tuple[str, list[SList]]] = []
        stretch: list[SList] = []
        if drag:
            others = [p for s in root.lists("symbol") if s is not sym
                      for p in symbol_pins(s, self.lib_of(root, s))]
            groups, stretch = self._attached(root, old_pins, others)
        at = sym.find("at")
        _set_xy(at, new_at[:2])
        atoms = at.atoms()
        if len(atoms) > 2:
            atoms[2].set(new_at[2])
        else:
            at.items.append(sexpr.Atom(sexpr.fmt_num(new_at[2]), " "))
        if new_m != old_m:
            m = sym.find("mirror")
            if new_m is None and m is not None:
                sym.remove(m)
            elif m is not None:
                m.atoms()[0].set(Sym(new_m))
            else:
                sym.insert_after(at, sexpr.build(["mirror", Sym(new_m)]))
        for p in sym.lists("property"):
            pat = p.find("at")
            if pat is not None:
                _set_xy(pat, move_pt(*pat.nums()[:2]))
        for xy in stretch:
            _set_xy(xy, move_pt(*xy.nums()[:2]))
            stats["stretched"] += 1
        if not turned:
            for _, nodes in groups:
                for node in nodes:
                    self._translate(node, move_pt)
                    stats["rigid"] += 1
        else:
            # A turned part gets its labels and power symbols laid out afresh.
            new_pins = {p.number: p for p in symbol_pins(sym, lib)}
            for _, nodes in groups:
                for node in nodes:
                    if node.head == "wire":
                        root.remove(node)
            for number, nodes in groups:
                pin = new_pins[number]
                for node in nodes:
                    if node.head == "no_connect":
                        _set_xy(node.find("at"), pin.xy)
                    elif node.head in LABEL_KINDS:
                        path = self.label_spot(sheet, pin, 2.54)
                        self.wire_path(sheet, path)
                        self._pose_label(node, path[-1], pin.out)
                    elif node.head == "symbol":
                        plib = self.lib_of(root, node)
                        lp = symbol_info(plib).pins[0]
                        natural = (lp["at"][2] if len(lp["at"]) > 2 else 0) % 360
                        path, body = self.power_spot(sheet, pin, natural, 2.54)
                        self.wire_path(sheet, path)
                        x, y, rot = self.power_pose(plib, path[-1], body)
                        self.transform_symbol(sheet, node, [x, y], rot, False, drag=False)
                    else:
                        continue
                    stats["relaid"] += 1
        self.touch(sheet)
        return stats

    def _translate(self, node: SList, move_pt) -> None:
        if node.head == "wire":
            for xy in node.find("pts").lists("xy"):
                _set_xy(xy, move_pt(*xy.nums()[:2]))
            return
        _set_xy(node.find("at"), move_pt(*node.find("at").nums()[:2]))
        for p in node.lists("property"):
            if p.find("at") is not None:
                _set_xy(p.find("at"), move_pt(*p.find("at").nums()[:2]))

    def _pose_label(self, label: SList, pt, angle: float) -> None:
        old = label.find("at").nums()[:2]
        at = label.find("at")
        _set_xy(at, pt)
        a = round(angle / 90) % 4 * 90
        if len(at.atoms()) > 2:
            at.atoms()[2].set(a)
        for p in label.lists("property"):
            if p.find("at") is not None:
                q = p.find("at").nums()
                _set_xy(p.find("at"), (q[0] - old[0] + pt[0], q[1] - old[1] + pt[1]))
        self._justify(label, a)

    def _justify(self, label: SList, angle: float) -> None:
        eff = label.find("effects")
        just = eff.find("justify") if eff else None
        if just is None:
            return
        side = "left" if angle in (0, 90) else "right"
        atoms = just.atoms()
        for a in atoms:
            if a.raw in ("left", "right"):
                a.set(Sym(side))

    def _attached(self, root: SList, pins: list[Pin], others: list[Pin]):
        """What hangs off each pin: (pin number, items that go along with the part),
        and the ends of other wires on the pins, which get stretched."""
        groups: list[tuple[str, list[SList]]] = []
        stretch: list[SList] = []
        wires = self.wires(root)
        power = [(s, p) for s in root.lists("symbol")
                 if (lib := self.sch.symbol_lib(root, s)) is not None
                 and lib.find("power") is not None
                 for p in symbol_pins(s, lib)]
        power_pts = [p.xy for _, p in power]
        other_pts = [p.xy for p in others if not any(same(p.xy, q) for q in power_pts)]
        seen: set[int] = set()
        for pin in pins:
            pt = pin.xy
            if any(same(pt, o) for o in other_pts):
                continue
            group: list[SList] = []
            for kind in (*LABEL_KINDS, "no_connect"):
                group += [n for n in root.lists(kind) if same(n.find("at").nums(), pt)]
            group += [s for s, p in power if same(p.xy, pt)]
            for w, a, b in wires:
                if not (same(a, pt) or same(b, pt)):
                    continue
                chain = self._stub(w, pt, wires, other_pts, power, root)
                if chain is not None:
                    group += chain
                else:
                    xys = list(w.find("pts").lists("xy"))
                    stretch.append(xys[0] if same(a, pt) else xys[1])
            uniq = [n for n in group if id(n) not in seen and not seen.add(id(n))]
            if uniq:
                groups.append((pin.number, uniq))
        return groups, stretch

    def _stub(self, first: SList, start, wires, other_pts, power, root) -> list[SList] | None:
        """If the wires from a pin run, without branching, to labels or power symbols
        and nothing else, return all of it (to move along with the part)."""
        chain, w, pt = [], first, start
        for _ in range(8):
            a, b = next((x[1], x[2]) for x in wires if x[0] is w)
            far = b if same(a, pt) else a
            chain.append(w)
            if any(same(far, o) for o in other_pts):
                return None
            nxt = [x for x in wires if x[0] not in chain and (same(x[1], far) or same(x[2], far))]
            labels = [n for k in LABEL_KINDS for n in root.lists(k)
                      if same(n.find("at").nums(), far)]
            pw = [s for s, p in power if same(p.xy, far)]
            if not nxt:
                return chain + labels + pw if labels or pw else None
            if len(nxt) > 1 or labels or pw:
                return None
            w, pt = nxt[0][0], far
        return None

    def remove_lib_if_unused(self, sheet: SheetInstance, lib_id: str) -> None:
        root = sheet.root
        if any(s.get("lib_id") == lib_id for s in root.lists("symbol")):
            return
        lib = self.sch.lib_symbol(root, lib_id)
        if lib is not None:
            root.find("lib_symbols").remove(lib)

    def annotate(self, scope: str, order: str, start: int) -> list[dict[str, Any]]:
        """Number references per prefix across the hierarchy. scope 'unannotated' only
        fills in 'R?'-style references; 'all' renumbers everything. Units of one
        multi-unit part keep sharing a reference."""
        if scope not in ("unannotated", "all") or order not in ("xy", "yx"):
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    "scope is unannotated|all, order is xy|yx")
        items = []
        for idx, sheet in enumerate(self.sch.sheets):
            for sym in sheet.root.lists("symbol"):
                lib = self.lib_of(sheet.root, sym)
                at = sym.find("at").nums()
                items.append({"sheet": sheet, "idx": idx, "sym": sym, "lib": lib,
                              "ref": self.ref_of(sym, sheet),
                              "unit": int(sym.get_num("unit", 1) or 1),
                              "units": symbol_info(lib).units, "x": at[0], "y": at[1]})

        def todo(it) -> bool:
            return scope == "all" or not re.search(r"\d$", it["ref"])

        taken = {it["ref"] for it in items if not todo(it)}
        work = sorted((it for it in items if todo(it)),
                      key=lambda it: (it["idx"], (it["x"], it["y"]) if order == "xy"
                                      else (it["y"], it["x"])))
        renamed: dict[tuple[str, str], str] = {}
        packages: dict[tuple, list[tuple[str, set[int]]]] = {}
        changes = []
        for it in work:
            old = it["ref"]
            prefix = re.sub(r"(\d+|\?+)$", "", old) or \
                (symbol_info(it["lib"]).properties.get("Reference") or "U").rstrip("?")
            key = (it["sheet"].path, old)
            new = None
            if re.search(r"\d$", old) and key in renamed:
                new = renamed[key]
            elif it["units"] > 1:
                pk = (it["sheet"].path, it["sym"].get("lib_id"),
                      next((p.value(1) for p in it["sym"].lists("property")
                            if p.value(0) == "Value"), ""))
                for ref, used in packages.get(pk, []):
                    if it["unit"] not in used:
                        new = ref
                        used.add(it["unit"])
                        break
            if new is None:
                new = self.next_ref(prefix, taken, start)
                taken.add(new)
                if it["units"] > 1:
                    packages.setdefault(pk, []).append((new, {it["unit"]}))
            if re.search(r"\d$", old):
                renamed[key] = new
            if new != old:
                self.set_ref(it["sym"], it["sheet"], new)
                changes.append({"old": old, "new": new, "unit": it["unit"],
                                "sheet": it["sheet"].path})
        return changes

    def replace_symbol(self, sheet: SheetInstance, sym: SList, lib_id: str,
                       keep_footprint: bool) -> dict[str, Any]:
        old_id = sym.get("lib_id", "") or ""
        old_lib = self.lib_of(sheet.root, sym)
        old_info = symbol_info(old_lib)
        lib = self.ensure_lib(sheet, lib_id, replace=lib_id == old_id)
        info = symbol_info(lib)
        unit = int(sym.get_num("unit", 1) or 1)
        if unit > info.units:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{lib_id} has {info.units} unit(s); this is unit {unit}")
        sym.set("lib_id", lib_id)
        changed = {}
        props = {p.value(0): p for p in sym.lists("property")}
        for name, new in info.properties.items():
            if name.startswith("ki_") or name == "Reference":
                continue
            cur = props[name].value(1) if name in props else None
            if name == "Footprint" and (keep_footprint or not new):
                continue
            if name == "Value" and cur not in (None, "", old_info.properties.get("Value")):
                continue
            if name not in ("Footprint", "Value") and cur not in (
                    None, "", old_info.properties.get(name)):
                continue
            if cur != new:
                self.set_field(sym, name, new)
                changed[name] = new
        old_pins = {p.value(0): p for p in sym.lists("pin")}
        numbers = []
        for p in info.pins:
            if p["number"] not in numbers:
                numbers.append(p["number"])
        for num, node in old_pins.items():
            if num not in numbers:
                sym.remove(node)
        anchor = list(sym.lists("pin"))[-1] if list(sym.lists("pin")) else \
            list(sym.lists("property"))[-1]
        for num in numbers:
            if num not in old_pins:
                anchor = sym.insert_after(anchor, sexpr.build(["pin", num, ["uuid", new_uuid()]]))
            else:
                anchor = old_pins[num]
        if old_id != lib_id:
            self.remove_lib_if_unused(sheet, old_id)
        self.touch(sheet)
        return {"fields": changed,
                "pins_removed": sorted(set(old_pins) - set(numbers)),
                "pins_added": [n for n in numbers if n not in old_pins]}

    # --- sheets --------------------------------------------------------------------

    def add_sheet(self, parent: SheetInstance, name: str, file: str, at: list[float],
                  size: list[float], pins: list[dict[str, str]]) -> dict[str, Any]:
        if any(s.name == name for s in self.sch.sheets if s.parent == parent.path):
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"a sheet named {name!r} exists")
        if not file.endswith(".kicad_sch"):
            file += ".kicad_sch"
        target = (parent.file.parent / file).resolve()
        if target == self.sch.root_file:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "a sheet cannot reuse the root file")
        created = not target.exists() and target not in self.sch._docs
        if created:
            version = self.sch.sheets[0].root.get("version") or "20260101"
            text = (f'(kicad_sch\n\t(version {version})\n\t(generator "eeschema")\n'
                    f'\t(generator_version "10.0")\n\t(uuid "{new_uuid()}")\n'
                    f'\t(paper "A4")\n\t(lib_symbols)\n\t(embedded_fonts no)\n)\n')
            doc = sexpr.parse(text)
            self.sch._docs[target] = doc
            self.original[target] = None  # type: ignore[assignment]
            self.created.append(target)
        child_root = self.sch.doc(target).root
        x, y = snap(at[0]), snap(at[1])
        w, h = snap(size[0]), snap(size[1])
        uid = new_uuid()
        spec: list[Any] = [
            "sheet", ["at", x, y], ["size", w, h], ["exclude_from_sim", Sym("no")],
            ["in_bom", Sym("yes")], ["on_board", Sym("yes")], ["dnp", Sym("no")],
            ["fields_autoplaced", Sym("yes")],
            ["stroke", ["width", 0.1524], ["type", Sym("solid")]],
            ["fill", ["color", 0, 0, 0, 0.0]], ["uuid", uid],
            ["property", "Sheetname", name, ["at", x, _r(y - 0.7116), 0],
             ["show_name", Sym("no")], ["do_not_autoplace", Sym("no")],
             ["effects", FONT, ["justify", Sym("left"), Sym("bottom")]]],
            ["property", "Sheetfile", file, ["at", x, _r(y + h + 0.5754), 0],
             ["show_name", Sym("no")], ["do_not_autoplace", Sym("no")],
             ["effects", FONT, ["justify", Sym("left"), Sym("top")]]],
        ]
        sides = {"left": 0, "right": 0}
        added = []
        hier = {lab.value(0) for lab in child_root.lists("hierarchical_label")}
        for pin in pins:
            pname, ptype = pin["name"], pin.get("type", "passive")
            side = pin.get("side") or ("right" if ptype == "output" else "left")
            if side not in sides:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "pin side is left or right")
            sides[side] += 1
            py = snap(y + 2.54 * sides[side])
            if py >= y + h:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"sheet is too short for {sides[side]} pins on the {side}")
            px = x if side == "left" else _r(x + w)
            spec.append(["pin", pname, Sym(ptype), ["at", px, py, 180 if side == "left" else 0],
                         ["uuid", new_uuid()],
                         ["effects", FONT, ["justify", Sym("left" if side == "left" else "right")]]])
            added.append({"name": pname, "type": ptype, "at": [px, py]})
            if pname not in hier:
                n = len(list(child_root.lists("hierarchical_label")))
                fake = SheetInstance("", target, name, None, None, child_root)
                self.add_label(fake, "hierarchical_label", pname,
                               (50.8, snap(50.8 + 5.08 * n)), 180, ptype)
                self.dirty.add(target)
        pages = []
        for s in self.sch.sheets:
            if s.page and s.page.isdigit():
                pages.append(int(s.page))
        page = str(max(pages, default=1) + 1)
        spec.append(["instances", ["project", self.project, *[
            ["path", inst.path, ["page", page]] for inst in self.instances(parent.file)]]])
        self.insert(parent.root, sexpr.build(spec))
        self.touch(parent)
        self.dirty.add(target)
        return {"uuid": uid, "file": str(target), "created_file": created, "page": page,
                "pins": added}

    # --- saving --------------------------------------------------------------------

    def save(self, validate=None) -> list[str]:
        """Write the changed files; if validate() raises, put the old files back."""
        texts = {}
        for f in self.dirty:
            text = self.sch._docs[f].to_str()
            sexpr.parse(text)
            texts[f] = text
        for f in texts:
            if paths.open_in_editor(f):
                raise errors.KicadError(errors.FILE_OPEN_IN_EDITOR,
                                        f"{f.name} was opened in KiCad meanwhile")
        written = []
        try:
            for f, text in texts.items():
                paths.write_atomic(f, text)
                written.append(f)
            if validate is not None:
                validate()
        except BaseException as e:
            for f in written:
                if self.original.get(f) is None:
                    f.unlink(missing_ok=True)
                else:
                    paths.write_atomic(f, self.original[f])
            if isinstance(e, errors.KicadError) and e.code == errors.CLI_FAILED:
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "KiCad could not load the edited schematic; "
                                        "the files were restored",
                                        output=e.details.get("output")) from None
            raise
        return sorted(str(f) for f in written)


def _set_xy(node: SList, xy) -> None:
    atoms = node.atoms()
    atoms[0].set(_r(xy[0]))
    atoms[1].set(_r(xy[1]))
