"""Symbol generation: box layout from a pin list, and pin tables pasted from datasheets.

Layout follows KiCad's library conventions: 2.54 mm grid, 2.54 mm pins, inputs on the
left, outputs on the right, supplies on top, grounds at the bottom. Pins of one
supply net are stacked: the first stays visible and keeps its type, the others are
hidden passive pins at the same spot.
"""

from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..backends import sexpr
from ..backends.sexpr import Sym

GRID = 2.54
PIN_LEN = 2.54
CHAR_W = 1.27 * 0.8  # rough width of one character at the default 1.27 mm font

PIN_TYPES = ("input", "output", "bidirectional", "tri_state", "passive", "free",
             "unspecified", "power_in", "power_out", "open_collector", "open_emitter",
             "no_connect")
PIN_SHAPES = ("line", "inverted", "clock", "inverted_clock", "input_low", "clock_low",
              "output_low", "edge_clock_high", "non_logic")
SIDES = ("left", "right", "top", "bottom")

_GROUND = re.compile(r"^(A|D|P|S)?(GND|VSS|VEE|EP|PAD|EPAD|0V|COM)\w*$|^V-$|^AGND|^DGND", re.I)
_SUPPLY = re.compile(r"^(A|D|P|IO)?(VCC|VDD|VBAT|VIN|VBUS|VPP|V\+|VREF|VIO|VS|VCORE|V\d)\w*$"
                     r"|^\+\d", re.I)
_NC = re.compile(r"^(N/?C|DNC|NU|RSVD|RESERVED)$", re.I)

_TYPE_WORDS = [
    (re.compile(r"^(i/o|io|bi|bidir\w*|in/out|inout)$", re.I), "bidirectional"),
    (re.compile(r"^(i|in|input|di|ai|digital input|analog input)$", re.I), "input"),
    (re.compile(r"^(o|out|output|do|ao|digital output|analog output)$", re.I), "output"),
    (re.compile(r"^(od|oc|open[ -]?drain|open[ -]?collector|o/d)$", re.I), "open_collector"),
    (re.compile(r"^(oe|open[ -]?emitter|open[ -]?source)$", re.I), "open_emitter"),
    (re.compile(r"^(t|tri|tristate|tri[ -]?state|3[ -]?state|z)$", re.I), "tri_state"),
    (re.compile(r"^(p|pwr|power|supply|s|power in|gnd|ground|g)$", re.I), "power_in"),
    (re.compile(r"^(po|power out|power output|regulator output)$", re.I), "power_out"),
    (re.compile(r"^(nc|n/c|dnc|no connect|not connected)$", re.I), "no_connect"),
    (re.compile(r"^(a|analog|passive|pas)$", re.I), "passive"),
]


def pin_type_from_word(word: str) -> str | None:
    w = word.strip().rstrip(".")
    if w.lower().replace(" ", "_") in PIN_TYPES:
        return w.lower().replace(" ", "_")
    for rx, t in _TYPE_WORDS:
        if rx.match(w):
            return t
    return None


def guess_type(name: str) -> str | None:
    if _NC.match(name):
        return "no_connect"
    if _GROUND.match(name) or _SUPPLY.match(name):
        return "power_in"
    return None


@dataclass
class PinSpec:
    number: str
    name: str = "~"
    type: str = "passive"
    side: str | None = None
    unit: int = 1
    shape: str = "line"
    hidden: bool = False
    stacked: bool = False   # placed on another pin of the same name
    at: tuple[float, float, float] | None = None  # set by the layout: x, y, angle
    length: float = PIN_LEN

    @property
    def is_ground(self) -> bool:
        return bool(_GROUND.match(self.name))


def pin_from_dict(d: dict[str, Any]) -> PinSpec:
    num = str(d.get("number", "")).strip()
    if not num:
        raise ValueError(f"pin without a number: {d}")
    typ = d.get("type") or "passive"
    t = typ if typ in PIN_TYPES else pin_type_from_word(str(typ))
    if t is None:
        raise ValueError(f"pin {num}: unknown type {typ!r}; use one of {', '.join(PIN_TYPES)}")
    side = d.get("side")
    if side in ("auto", ""):
        side = None
    if side is not None and side not in SIDES:
        raise ValueError(f"pin {num}: side must be one of {', '.join(SIDES)} or auto")
    shape = d.get("shape") or "line"
    if shape not in PIN_SHAPES:
        raise ValueError(f"pin {num}: shape must be one of {', '.join(PIN_SHAPES)}")
    name = str(d.get("name") or "~")
    return PinSpec(num, name, t, side, int(d.get("unit") or 1), shape, bool(d.get("hidden")))


# --- pin tables -------------------------------------------------------------------------

_HEAD_NUM = re.compile(r"^(pin|pin ?no\.?|pin ?#|no\.?|number|num|#|pins?|ball|pad|pin number)$", re.I)
_HEAD_NAME = re.compile(r"^(name|pin ?name|signal|symbol|function|mnemonic|net)$", re.I)
_HEAD_TYPE = re.compile(r"^(type|i/o|io|dir|direction|pin ?type|kind|electrical ?type)$", re.I)
_HEAD_DESC = re.compile(r"^(desc\w*|function\w*|comment)$", re.I)
_NUMBER = re.compile(r"^[A-Z]{0,2}\d{1,3}$", re.I)


def _split_rows(text: str) -> list[list[str]]:
    lines = [ln for ln in text.splitlines() if ln.strip() and not set(ln.strip()) <= set("-=|+ ")]
    if not lines:
        return []
    sample = "\n".join(lines[:20])
    if "\t" in sample:
        return [[c.strip() for c in ln.split("\t")] for ln in lines]
    if sample.count("|") >= len(lines[:20]):
        return [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines]
    if sample.count(";") >= len(lines[:20]):
        return [[c.strip() for c in row] for row in csv.reader(io.StringIO("\n".join(lines)),
                                                                delimiter=";")]
    if sample.count(",") >= len(lines[:20]) and not re.search(r"\d, \d", sample):
        return [[c.strip() for c in row] for row in csv.reader(io.StringIO("\n".join(lines)))]
    # whitespace: two or more spaces separate columns when present, else any space
    if re.search(r"\S {2,}\S", sample):
        return [re.split(r" {2,}", ln.strip()) for ln in lines]
    return [ln.split(None, 2) for ln in lines]


def _numbers(cell: str) -> list[str]:
    """'4, 11' or '4/11' or '17-20' or 'A1 B2' → pin numbers."""
    out: list[str] = []
    for part in re.split(r"[,/ ]+", cell.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m and int(m.group(2)) > int(m.group(1)) and int(m.group(2)) - int(m.group(1)) < 64:
            out += [str(i) for i in range(int(m.group(1)), int(m.group(2)) + 1)]
        elif _NUMBER.match(part):
            out.append(part)
        else:
            return []
    return out


def parse_pin_table(text: str) -> tuple[list[PinSpec], list[str]]:
    """Pins from a pasted table (CSV, TSV, | or whitespace columns, header optional).
    Returns the pins and notes about what was guessed."""
    rows = _split_rows(text)
    notes: list[str] = []
    if not rows:
        raise ValueError("empty pin table")
    cols: dict[str, int] = {}
    head = rows[0]
    if not any(_numbers(c) for c in head[:1]):
        for i, c in enumerate(head):
            c = c.strip()
            for key, rx in (("number", _HEAD_NUM), ("name", _HEAD_NAME), ("type", _HEAD_TYPE),
                            ("desc", _HEAD_DESC)):
                if key not in cols and rx.match(c):
                    cols[key] = i
                    break
        rows = rows[1:]
    if "number" not in cols:
        cols.setdefault("number", 0)
    if "name" not in cols:
        cols["name"] = next(i for i in range(len(head) + 1) if i not in cols.values())
    if "type" not in cols:
        # a column whose cells mostly read as pin types
        width = max(len(r) for r in rows)
        for i in range(width):
            if i in cols.values():
                continue
            cells = [r[i] for r in rows if len(r) > i and r[i]]
            if cells and sum(pin_type_from_word(c) is not None for c in cells) >= 0.6 * len(cells):
                cols["type"] = i
                break
    pins: list[PinSpec] = []
    guessed: list[str] = []
    for r in rows:
        def cell(key):
            i = cols.get(key)
            return r[i].strip() if i is not None and i < len(r) else ""
        nums = _numbers(cell("number"))
        if not nums:
            notes.append(f"skipped row {' | '.join(r)!r}: no pin number")
            continue
        name = cell("name") or "~"
        typ = pin_type_from_word(cell("type")) if cell("type") else None
        if typ is None:
            typ = guess_type(name)
            if typ is None:
                typ = "passive"
            guessed.append(f"{nums[0]} {name}→{typ}")
        for n in nums:
            pins.append(PinSpec(n, name, typ))
    if guessed:
        notes.append("types guessed from names (check them): " + ", ".join(guessed[:40])
                     + (" …" if len(guessed) > 40 else ""))
    return pins, notes


# --- layout ----------------------------------------------------------------------------

def _auto_side(p: PinSpec) -> str:
    if p.type in ("power_in", "power_out") and (p.is_ground or p.name.upper() in ("EP", "PAD")):
        return "bottom"
    if p.type == "power_in":
        return "top"
    if p.type in ("output", "power_out", "tri_state", "open_collector", "open_emitter"):
        return "right"
    if p.type == "input":
        return "left"
    return ""  # balanced later


def _num_key(n: str):
    m = re.match(r"([A-Za-z]*)(\d*)(.*)", n)
    return (m.group(1), int(m.group(2)) if m.group(2) else 0, m.group(3)) if m else (n, 0, "")


@dataclass
class UnitLayout:
    unit: int
    box: tuple[float, float, float, float]  # x0, y0 (top), x1, y1 (bottom) in lib coords (y up)
    pins: list[PinSpec] = field(default_factory=list)


def layout(pins: list[PinSpec], stack_power: bool = True) -> list[UnitLayout]:
    """Assign every pin a position per unit; returns the body box of each unit."""
    out = []
    for unit in sorted({p.unit for p in pins}):
        out.append(_layout_unit(unit, [p for p in pins if p.unit == unit], stack_power))
    return out


def _layout_unit(unit: int, pins: list[PinSpec], stack_power: bool) -> UnitLayout:
    sides: dict[str, list[PinSpec]] = {s: [] for s in SIDES}
    loose: list[PinSpec] = []
    primary: dict[tuple[str, str], PinSpec] = {}
    stacked_on: dict[int, PinSpec] = {}
    for p in sorted(pins, key=lambda p: _num_key(p.number)):
        if stack_power and p.type in ("power_in", "power_out") and p.name not in ("~", ""):
            key = (p.side or _auto_side(p), p.name)
            if key in primary:
                p.stacked, p.hidden, p.type = True, True, "passive"
                stacked_on[id(p)] = primary[key]
                continue
            primary[key] = p
        side = p.side or _auto_side(p)
        (sides[side] if side else loose).append(p)
    for p in loose:  # balance the rest between left and right
        target = "left" if len(sides["left"]) <= len(sides["right"]) else "right"
        sides[target].append(p)

    def name_len(ps):
        return max((len(p.name) for p in ps if p.name != "~"), default=0)

    def up(v):
        return math.ceil(v / GRID - 1e-9) * GRID
    rows = max(len(sides["left"]), len(sides["right"]), 1)
    cols = max(len(sides["top"]), len(sides["bottom"]), 0)
    text_w = (name_len(sides["left"]) + name_len(sides["right"])) * CHAR_W + 2 * GRID
    half_w = up(max(text_w, (cols + 1) * GRID, 4 * GRID) / 2)
    # top-down from the body's top edge at 0, then shifted to centre on the grid
    top_room = up(name_len(sides["top"]) * CHAR_W) if sides["top"] else 0
    bot_room = up(name_len(sides["bottom"]) * CHAR_W) if sides["bottom"] else 0
    first = -GRID - top_room
    bottom = first - (rows - 1) * GRID - GRID - bot_room
    shift = round(-(bottom / 2) / GRID) * GRID
    top_y, bottom_y = shift, bottom + shift
    for side, x, ang in (("left", -half_w - PIN_LEN, 0), ("right", half_w + PIN_LEN, 180)):
        for i, p in enumerate(sides[side]):
            p.at = (round(x, 4), round(first + shift - i * GRID, 4), ang)
    for side, y, ang in (("top", top_y + PIN_LEN, 270), ("bottom", bottom_y - PIN_LEN, 90)):
        n = len(sides[side])
        x0 = -math.floor((n - 1) / 2) * GRID
        for i, p in enumerate(sides[side]):
            p.at = (round(x0 + i * GRID, 4), round(y, 4), ang)
    for p in pins:
        if p.stacked:
            p.at = stacked_on[id(p)].at
    return UnitLayout(unit, (-half_w, round(top_y, 4), half_w, round(bottom_y, 4)), pins)


# --- S-expression ------------------------------------------------------------------------

def _effects(size: float = 1.27, justify: str | None = None, hide: bool = False) -> list:
    out: list[Any] = ["effects", ["font", ["size", size, size]]]
    if justify:
        out.append(["justify", Sym(justify)])
    return out


def prop_spec(name: str, value: str, at=(0, 0, 0), hide: bool = False,
              justify: str | None = None) -> list:
    spec: list[Any] = ["property", name, value, ["at", *at], ["show_name", Sym("no")],
                       ["do_not_autoplace", Sym("no")]]
    if hide:
        spec.append(["hide", Sym("yes")])
    spec.append(_effects(justify=justify))
    return spec


def pin_spec(p: PinSpec) -> list:
    x, y, a = p.at or (0, 0, 0)
    spec: list[Any] = ["pin", Sym(p.type), Sym(p.shape), ["at", x, y, a], ["length", p.length]]
    if p.hidden:
        spec.append(["hide", Sym("yes")])
    spec += [["name", p.name, _effects()], ["number", p.number, _effects()]]
    return spec


def symbol_node(name: str, pins: list[PinSpec], units: list[UnitLayout],
                fields: dict[str, str], reference: str = "U", hide_pin_numbers: bool = False,
                hide_pin_names: bool = False) -> sexpr.SList:
    x0 = min(u.box[0] for u in units)
    top = max(u.box[1] for u in units)
    bottom = min(u.box[3] for u in units)
    top_pins = any(p.at and p.at[2] == 270 for p in pins)
    bottom_pins = any(p.at and p.at[2] == 90 for p in pins)
    ref_y = top + (PIN_LEN + 1.27 if top_pins else 1.27)
    val_y = bottom - (PIN_LEN + 1.27 if bottom_pins else 1.27)
    spec: list[Any] = ["symbol", name]
    if hide_pin_numbers:
        spec.append(["pin_numbers", ["hide", Sym("yes")]])
    spec.append(["pin_names", ["offset", 1.016]] + ([["hide", Sym("yes")]] if hide_pin_names else []))
    spec += [["exclude_from_sim", Sym("no")], ["in_bom", Sym("yes")], ["on_board", Sym("yes")],
             ["in_pos_files", Sym("yes")], ["duplicate_pin_numbers_are_jumpers", Sym("no")]]
    order = ["Reference", "Value", "Footprint", "Datasheet", "Description",
             "ki_keywords", "ki_fp_filters"]
    vals = {"Reference": reference, "Value": name, "Footprint": "", "Datasheet": "",
            "Description": "", **fields}
    spec.append(prop_spec("Reference", vals.pop("Reference"), (_r(x0), _r(ref_y), 0), justify="left"))
    spec.append(prop_spec("Value", vals.pop("Value"), (_r(x0), _r(val_y), 0), justify="left"))
    for k in order[2:]:
        if k in vals:
            v = vals.pop(k)
            if k.startswith("ki_") and not v:
                continue
            spec.append(prop_spec(k, v, hide=True))
    for k, v in vals.items():
        spec.append(prop_spec(k, v, hide=True))
    for u in units:
        bx0, by0, bx1, by1 = u.box
        spec.append(["symbol", f"{name}_{u.unit}_1",
                     ["rectangle", ["start", _r(bx0), _r(by0)], ["end", _r(bx1), _r(by1)],
                      ["stroke", ["width", 0.254], ["type", Sym("default")]],
                      ["fill", ["type", Sym("background")]]],
                     *[pin_spec(p) for p in sorted(u.pins, key=lambda p: _num_key(p.number))]])
    spec.append(["embedded_fonts", Sym("no")])
    return sexpr.build(spec)


def _r(v: float) -> float:
    v = round(v, 4)
    return 0.0 if v == 0 else v
