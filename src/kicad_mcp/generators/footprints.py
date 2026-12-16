"""Footprint generators: IPC-7351B SMD packages and common through-hole parts.

Each generator returns a :class:`Footprint` (pads plus fab, silkscreen and courtyard
graphics) that :meth:`Footprint.node` turns into a .kicad_mod S-expression. The origin
is the package centre for SMD parts and pin 1 for headers and axial/radial parts, as
in KiCad's library.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..backends import sexpr
from ..backends.sexpr import Sym
from . import ipc7351
from .ipc7351 import ceil_to, land, tol

FAB_W, SILK_W, CRTYD_W = 0.1, 0.12, 0.05
SILK_PAD_CLEARANCE = 0.2
SILK_OFFSET = 0.11  # silkscreen outline sits this far outside the body
FP_VERSION = 20260206

SMD_LAYERS = ["F.Cu", "F.Mask", "F.Paste"]
THT_LAYERS = ["*.Cu", "*.Mask"]


@dataclass
class Pad:
    number: str
    kind: str                       # smd, thru_hole, np_thru_hole
    shape: str                      # roundrect, rect, circle, oval
    at: tuple[float, float]
    size: tuple[float, float]
    drill: float | tuple[float, float] | None = None
    layers: list[str] | None = None
    angle: float = 0.0
    rratio: float | None = None

    def bbox(self) -> list[float]:
        w, h = self.size
        if self.angle % 180 == 90:
            w, h = h, w
        x, y = self.at
        return [x - w / 2, y - h / 2, x + w / 2, y + h / 2]

    def node(self) -> sexpr.SList:
        layers = self.layers or (SMD_LAYERS if self.kind == "smd" else THT_LAYERS)
        at: list[Any] = ["at", _r(self.at[0]), _r(self.at[1])]
        if self.angle:
            at.append(_r(self.angle))
        spec: list[Any] = ["pad", self.number, Sym(self.kind), Sym(self.shape), at,
                           ["size", _r(self.size[0]), _r(self.size[1])]]
        if self.drill is not None:
            if isinstance(self.drill, (int, float)):
                spec.append(["drill", _r(self.drill)])
            else:
                spec.append(["drill", Sym("oval"), _r(self.drill[0]), _r(self.drill[1])])
        spec.append(["layers", *layers])
        if self.shape == "roundrect":
            spec.append(["roundrect_rratio", _r(self.rratio if self.rratio is not None
                                                else rratio(*self.size))])
        return sexpr.build(spec)


def rratio(w: float, h: float) -> float:
    """KiCad library rule: 25 % of the short side, at most 0.25 mm radius."""
    return round(min(0.25, 0.25 / min(w, h)), 6)


@dataclass
class Footprint:
    name: str
    description: str = ""
    tags: str = ""
    attr: list[str] = field(default_factory=lambda: ["smd"])
    pads: list[Pad] = field(default_factory=list)
    graphics: list[list] = field(default_factory=list)   # build() specs
    texts_at: tuple[float, float] = (0.0, 0.0)           # reference above, value below
    fab_text_size: float = 1.0
    model: str | None = None
    report: dict[str, Any] = field(default_factory=dict)

    # --- graphics ------------------------------------------------------------------

    def line(self, layer: str, a, b, width: float) -> None:
        self.graphics.append(["fp_line", ["start", _r(a[0]), _r(a[1])],
                              ["end", _r(b[0]), _r(b[1])],
                              ["stroke", ["width", width], ["type", Sym("solid")]],
                              ["layer", layer]])

    def poly(self, layer: str, pts, width: float, closed: bool = True,
             fill: bool = False) -> None:
        if fill:
            self.graphics.append(["fp_poly", ["pts", *[["xy", _r(x), _r(y)] for x, y in pts]],
                                  ["stroke", ["width", width], ["type", Sym("solid")]],
                                  ["fill", Sym("yes")], ["layer", layer]])
            return
        seq = list(pts) + ([pts[0]] if closed else [])
        for a, b in zip(seq, seq[1:]):
            self.line(layer, a, b, width)

    def rect(self, layer: str, x0, y0, x1, y1, width: float) -> None:
        self.graphics.append(["fp_rect", ["start", _r(x0), _r(y0)], ["end", _r(x1), _r(y1)],
                              ["stroke", ["width", width], ["type", Sym("solid")]],
                              ["fill", Sym("no")], ["layer", layer]])

    def circle(self, layer: str, c, radius: float, width: float, fill: bool = False) -> None:
        self.graphics.append(["fp_circle", ["center", _r(c[0]), _r(c[1])],
                              ["end", _r(c[0] + radius), _r(c[1])],
                              ["stroke", ["width", width], ["type", Sym("solid")]],
                              ["fill", Sym("yes" if fill else "no")], ["layer", layer]])

    def silk_lines(self, pts, closed: bool = True) -> None:
        """Silkscreen polyline, cut back where it would come near a pad."""
        keep = [_grow(p.bbox(), SILK_PAD_CLEARANCE + SILK_W / 2) for p in self.pads]
        seq = list(pts) + ([pts[0]] if closed else [])
        for a, b in zip(seq, seq[1:]):
            for s, e in clip_segment(a, b, keep):
                if math.dist(s, e) >= 0.1:
                    self.line("F.SilkS", s, e, SILK_W)

    def silk_dot(self, c, radius: float = 0.15) -> None:
        self.circle("F.SilkS", c, radius, SILK_W, fill=True)

    def fab_body(self, w: float, h: float, chamfer: float | None = None,
                 cx: float = 0.0, cy: float = 0.0) -> None:
        """Body outline on F.Fab with pin 1 (top left) chamfered."""
        x0, y0, x1, y1 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
        c = min(1.0, 0.25 * min(w, h)) if chamfer is None else chamfer
        if c > 0:
            self.poly("F.Fab", [(x0 + c, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0 + c)], FAB_W)
        else:
            self.rect("F.Fab", x0, y0, x1, y1, FAB_W)

    def courtyard(self, excess: float, extra: list[list[float]] = ()) -> list[float]:
        boxes = [p.bbox() for p in self.pads] + list(extra)
        x0 = min(b[0] for b in boxes) - excess
        y0 = min(b[1] for b in boxes) - excess
        x1 = max(b[2] for b in boxes) + excess
        y1 = max(b[3] for b in boxes) + excess
        box = [-ceil_to(-x0, 0.01), -ceil_to(-y0, 0.01), ceil_to(x1, 0.01), ceil_to(y1, 0.01)]
        self.rect("F.CrtYd", *box, CRTYD_W)
        self.texts_at = (box[1], box[3])
        return box

    def courtyard_circle(self, c, radius: float) -> None:
        r = ceil_to(radius, 0.01)
        self.circle("F.CrtYd", c, r, CRTYD_W)
        self.texts_at = (c[1] - r, c[1] + r)

    # --- output --------------------------------------------------------------------

    def node(self) -> sexpr.SList:
        top, bottom = self.texts_at
        cx = sum(p.at[0] for p in self.pads) / len(self.pads) if self.pads else 0.0
        cx = _r(cx)

        def prop(name, value, at, layer, hide=False, size=1.0):
            spec = ["property", name, value, ["at", _r(at[0]), _r(at[1]), 0], ["layer", layer]]
            if hide:
                spec.append(["hide", Sym("yes")])
            spec.append(["effects", ["font", ["size", size, size], ["thickness", _r(size * 0.15)]]])
            return spec

        spec: list[Any] = [
            "footprint", self.name, ["version", FP_VERSION], ["generator", "kicad-mcp"],
            ["layer", "F.Cu"]]
        if self.description:
            spec.append(["descr", self.description])
        if self.tags:
            spec.append(["tags", self.tags])
        spec += [prop("Reference", "REF**", (cx, _r(top - 1)), "F.SilkS"),
                 prop("Value", self.name, (cx, _r(bottom + 1)), "F.Fab"),
                 prop("Datasheet", "", (0, 0), "F.Fab", hide=True),
                 prop("Description", self.description, (0, 0), "F.Fab", hide=True),
                 ["attr", *[Sym(a) for a in self.attr]],
                 ["duplicate_pad_numbers_are_jumpers", Sym("no")]]
        spec += self.graphics
        size = self.fab_text_size
        spec.append(["fp_text", Sym("user"), "${REFERENCE}", ["at", cx, 0, 0],
                     ["layer", "F.Fab"],
                     ["effects", ["font", ["size", size, size], ["thickness", _r(size * 0.15)]]]])
        spec += [p.node() for p in self.pads]
        spec.append(["embedded_fonts", Sym("no")])
        if self.model:
            spec.append(["model", self.model, ["offset", ["xyz", 0, 0, 0]],
                         ["scale", ["xyz", 1, 1, 1]], ["rotate", ["xyz", 0, 0, 0]]])
        return sexpr.build(spec)

    def text(self) -> str:
        return self.node().to_str() + "\n"


def _r(v: float) -> float:
    v = round(float(v), 6)
    return 0.0 if v == 0 else v


def _grow(b: list[float], d: float) -> list[float]:
    return [b[0] - d, b[1] - d, b[2] + d, b[3] + d]


def clip_segment(a, b, rects) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Parts of segment a-b outside every rectangle (Liang-Barsky per rectangle)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    cut: list[tuple[float, float]] = []
    for x0, y0, x1, y1 in rects:
        t0, t1 = 0.0, 1.0
        ok = True
        for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
            if abs(p) < 1e-12:
                if q < 0:
                    ok = False
                    break
                continue
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
        if ok and t0 < t1:
            cut.append((t0, t1))
    keep, start = [], 0.0
    for t0, t1 in sorted(cut):
        if t0 > start:
            keep.append((start, t0))
        start = max(start, t1)
    if start < 1.0:
        keep.append((start, 1.0))
    pt = lambda t: (a[0] + dx * t, a[1] + dy * t)  # noqa: E731
    return [(pt(s), pt(e)) for s, e in keep if e - s > 1e-9]


def _fmt(v: float) -> str:
    return f"{v:g}"


def _fab_size(w: float, h: float) -> float:
    return round(max(0.25, min(1.0, min(w, h) * 0.4)), 2)


# --- chips -------------------------------------------------------------------------

# Resistor bodies (IPC-SM-782): length, width, terminal length, each (min, max).
CHIP_SIZES: dict[str, tuple[str, tuple, tuple, tuple]] = {
    "0201": ("0603", (0.57, 0.63), (0.27, 0.33), (0.1, 0.2)),
    "0402": ("1005", (1.0, 1.1), (0.48, 0.6), (0.1, 0.3)),
    "0603": ("1608", (1.5, 1.7), (0.7, 0.95), (0.15, 0.4)),
    "0805": ("2012", (1.85, 2.15), (1.1, 1.4), (0.15, 0.65)),
    "1206": ("3216", (3.05, 3.35), (1.45, 1.75), (0.25, 0.75)),
    "1210": ("3225", (3.05, 3.35), (2.35, 2.65), (0.25, 0.75)),
    "2010": ("5025", (4.85, 5.15), (2.35, 2.65), (0.35, 0.85)),
    "2512": ("6332", (6.15, 6.45), (3.05, 3.35), (0.35, 0.85)),
}


def chip(size: str | None = None, body_length=None, body_width=None, terminal_length=None,
         prefix: str = "R", density: str = "nominal", name: str | None = None) -> Footprint:
    """Two-terminal chip (resistor, capacitor, inductor). ``size`` is the imperial code
    (0402, 0603, …) or the metric one (1005, 1608, …); dimensions override it."""
    metric = None
    if size:
        # "0603" is imperial 0603 and also metric 0201: imperial wins, as in KiCad's names
        code = size if size in CHIP_SIZES else next(
            (k for k, v in CHIP_SIZES.items() if size == v[0]), None)
        if code is None:
            raise ValueError(f"unknown chip size {size!r}; give body_length, body_width "
                             f"and terminal_length, or one of {', '.join(CHIP_SIZES)}")
        metric, L, W, T = CHIP_SIZES[code]
        size = code
    else:
        L = W = T = None
    L = tol(body_length, 0.1) if body_length is not None else L
    W = tol(body_width, 0.1) if body_width is not None else W
    T = tol(terminal_length, 0.1) if terminal_length is not None else T
    if None in (L, W, T):
        raise ValueError("chip needs size, or body_length, body_width and terminal_length")
    family = "chip_small" if L[1] < 1.5 else "chip"
    ld = land(L, T, W, family, density)
    bl, bw = sum(L) / 2, sum(W) / 2
    if name is None:
        name = (f"{prefix}_{size}_{metric}Metric" if size
                else f"{prefix}_{_fmt(bl)}x{_fmt(bw)}mm")
    fp = Footprint(name, f"{prefix} chip {size or ''} ({_fmt(bl)}x{_fmt(bw)} mm), IPC-7351B "
                         f"{density} land pattern, generated by kicad-mcp".replace("  ", " "),
                   tags=f"{prefix.lower()} chip {size or ''}".strip())
    pl, px, c = ld.pad_length, ld.x, ld.center
    for n, x in (("1", -c), ("2", c)):
        fp.pads.append(Pad(n, "smd", "roundrect", (x, 0), (pl, px)))
    fp.rect("F.Fab", -bl / 2, -bw / 2, bl / 2, bw / 2, FAB_W)
    # silkscreen: the two long edges, shortened clear of the pads
    y = bw / 2 + SILK_OFFSET
    fp.silk_lines([(-bl / 2, -y), (bl / 2, -y)], closed=False)
    fp.silk_lines([(-bl / 2, y), (bl / 2, y)], closed=False)
    fp.courtyard(ld.courtyard, [[-bl / 2, -bw / 2, bl / 2, bw / 2]])
    fp.fab_text_size = _fab_size(bl, bw)
    fp.report = {"land": ld.report(), "source": ipc7351.SOURCE}
    return fp


def _two_terminal(fp: Footprint, ld, bl: float, bw: float, polarized: bool) -> None:
    """Pads, body, silkscreen and courtyard of a two-terminal part along x, pin 1 left.
    Polarized parts get a chamfered fab corner and silkscreen wrapped round pin 1's end."""
    pl, px, c = ld.pad_length, ld.x, ld.center
    for n, x in (("1", -c), ("2", c)):
        fp.pads.append(Pad(n, "smd", "roundrect", (x, 0), (pl, px)))
    y = max(bw / 2 + SILK_OFFSET, px / 2 + SILK_PAD_CLEARANCE + SILK_W / 2)
    if polarized:
        fp.fab_body(bl, bw)
        x = c + pl / 2 + SILK_PAD_CLEARANCE + SILK_W / 2
        fp.silk_lines([(bl / 2, -y), (-x, -y), (-x, y), (bl / 2, y)], closed=False)
    else:
        fp.rect("F.Fab", -bl / 2, -bw / 2, bl / 2, bw / 2, FAB_W)
        fp.silk_lines([(-bl / 2, -y), (bl / 2, -y)], closed=False)
        fp.silk_lines([(-bl / 2, y), (bl / 2, y)], closed=False)
    fp.courtyard(ld.courtyard, [[-bl / 2, -bw / 2, bl / 2, bw / 2]])
    fp.fab_text_size = _fab_size(bl, bw)
    fp.report = {"land": ld.report(), "source": ipc7351.SOURCE}


def molded(body_length, body_width, terminal_length, terminal_width=None,
           polarized: bool = True, prefix: str = "D", density: str = "nominal",
           name: str | None = None) -> Footprint:
    """Two-terminal molded body with its leads folded under it: SOD-123/323, SMA/SMB/SMC,
    tantalum capacitors, molded inductors. ``body_length`` includes the leads;
    ``terminal_width`` defaults to the body width. Pin 1 (cathode, or + of a capacitor)
    is on the left."""
    L, BW, T = tol(body_length, 0.1), tol(body_width, 0.1), tol(terminal_length, 0.1)
    TW = tol(terminal_width, 0.1) if terminal_width is not None else BW
    ld = land(L, T, TW, "molded", density)
    bl, bw = sum(L) / 2, sum(BW) / 2
    fp = Footprint(name or f"{prefix}_{_fmt(bl)}x{_fmt(bw)}mm_Molded",
                   f"{prefix} molded body {_fmt(bl)}x{_fmt(bw)} mm, IPC-7351B/7352 {density} "
                   "land pattern, generated by kicad-mcp", tags=f"{prefix.lower()} molded")
    _two_terminal(fp, ld, bl, bw, polarized)
    return fp


def melf(body_length, diameter, terminal_length, polarized: bool = False,
         prefix: str = "R", density: str = "nominal", name: str | None = None) -> Footprint:
    """Cylindrical part with metal end caps (MELF, MiniMELF, MicroMELF): ``terminal_length``
    is the end cap's length. Set ``polarized`` for diodes (pin 1 is the cathode, left)."""
    L, D, T = tol(body_length, 0.1), tol(diameter, 0.1), tol(terminal_length, 0.1)
    ld = land(L, T, D, "melf", density)
    bl, d = sum(L) / 2, sum(D) / 2
    fp = Footprint(name or f"{prefix}_MELF_L{_fmt(bl)}mm_D{_fmt(d)}mm",
                   f"{prefix} MELF, {_fmt(bl)} mm long, {_fmt(d)} mm diameter, IPC-7351B "
                   f"{density} land pattern, generated by kicad-mcp", tags=f"{prefix.lower()} melf")
    _two_terminal(fp, ld, bl, d, polarized)
    return fp


def jlead(pins: int, pitch: float, span, lead_length, lead_width, body=None,
          quad: bool = False, span_y=None, pins_x: int | None = None,
          density: str = "nominal", name: str | None = None,
          prefix: str | None = None) -> Footprint:
    """J-lead package: SOJ (two rows, pins down the left and up the right) or, with
    ``quad``, PLCC (pin 1 in the middle of the top side, counting anticlockwise).
    ``span`` is across the outside of the J bends, ``lead_length`` the part of the lead
    resting on the pad."""
    if not quad:
        return _dual_row(pins, pitch, span, lead_length, lead_width, body, None, 0.6, None,
                         density, name, prefix or "SOJ", None, "jlead")
    return _quad(pins, pitch, span, lead_length, lead_width, body, span_y, pins_x, None, 0.6,
                 None, density, name, prefix or "PLCC", no_lead=False, family="jlead",
                 plcc=True)


# --- gull-wing and no-lead packages --------------------------------------------------

def _row_positions(n: int, pitch: float) -> list[float]:
    return [round((i - (n - 1) / 2) * pitch, 6) for i in range(n)]


def _edge_pads(fp: Footprint, side: str, numbers: list[str], positions: list[float],
               center: float, pad_len: float, pad_w: float) -> None:
    for n, p in zip(numbers, positions):
        if side == "left":
            fp.pads.append(Pad(n, "smd", "roundrect", (-center, p), (pad_len, pad_w)))
        elif side == "right":
            fp.pads.append(Pad(n, "smd", "roundrect", (center, p), (pad_len, pad_w)))
        elif side == "bottom":
            fp.pads.append(Pad(n, "smd", "roundrect", (p, center), (pad_w, pad_len)))
        else:
            fp.pads.append(Pad(n, "smd", "roundrect", (p, -center), (pad_w, pad_len)))


def _exposed_pad(fp: Footprint, number: str, ep, paste: float = 0.6,
                 vias: list[int] | None = None, via_drill: float = 0.3) -> None:
    """Exposed pad without paste, plus a grid of paste windows covering ``paste`` of it,
    and optional thermal vias."""
    w, h = ep
    fp.pads.append(Pad(number, "smd", "roundrect", (0, 0), (w, h), layers=["F.Cu", "F.Mask"]))
    nx = max(1, round(w / 1.2))
    ny = max(1, round(h / 1.2))
    k = math.sqrt(paste)
    cw, ch = w / nx, h / ny
    pw, ph = round(cw * k, 3), round(ch * k, 3)
    for i in range(nx):
        for j in range(ny):
            fp.pads.append(Pad("", "smd", "roundrect",
                               (round(-w / 2 + cw * (i + 0.5), 4), round(-h / 2 + ch * (j + 0.5), 4)),
                               (pw, ph), layers=["F.Paste"]))
    if vias:
        rows, cols = vias
        sx, sy = w / cols, h / rows
        for i in range(cols):
            for j in range(rows):
                fp.pads.append(Pad(number, "thru_hole", "circle",
                                   (round(-w / 2 + sx * (i + 0.5), 4),
                                    round(-h / 2 + sy * (j + 0.5), 4)),
                                   (round(via_drill + 0.3, 3),) * 2, drill=via_drill,
                                   layers=["*.Cu"]))
    fp.report["exposed_pad"] = {"size": [w, h], "paste_windows": nx * ny,
                                "paste_coverage": paste}


def _body_box(body, default) -> tuple[float, float]:
    if body is None:
        return default
    return (float(body[0]), float(body[1]))


def gullwing(pins: int, pitch: float, span, lead_length, lead_width,
             body=None, ep=None, ep_paste: float = 0.6, ep_vias=None,
             density: str = "nominal", name: str | None = None,
             prefix: str = "SOIC", layout: list[tuple[str, str, float]] | None = None,
             ) -> Footprint:
    """Dual-row gull-wing package (SOIC, SOP, SSOP, TSSOP, MSOP, SOT). ``span`` is lead
    tip to tip, ``lead_length`` the foot length; pins count down the left side and up
    the right. ``layout`` places pins explicitly as (number, left|right, y)."""
    return _dual_row(pins, pitch, span, lead_length, lead_width, body, ep, ep_paste, ep_vias,
                     density, name, prefix, layout,
                     "gullwing" if pitch > 0.625 else "gullwing_fine")


def _dual_row(pins, pitch, span, lead_length, lead_width, body, ep, ep_paste, ep_vias,
              density, name, prefix, layout, family) -> Footprint:
    L, T, W = tol(span, 0.1), tol(lead_length, 0.1), tol(lead_width, 0.05)
    ld = land(L, T, W, family, density)
    pad_w = min(ld.x, pitch - 0.2) if pitch < ld.x + 0.2 else ld.x
    if layout is None:
        if pins % 2:
            raise ValueError("a dual-row package needs an even pin count")
        half = pins // 2
        pos = _row_positions(half, pitch)
        layout = ([(str(i + 1), "left", pos[i]) for i in range(half)]
                  + [(str(half + i + 1), "right", pos[::-1][i]) for i in range(half)])
    rows = max(sum(1 for x in layout if x[1] == s) for s in ("left", "right"))
    bw, bl = _body_box(body, (round(L[0] - 2 * T[1], 2), round(rows * pitch + 0.5, 2)))
    fp = Footprint(name or f"{prefix}-{pins}_{_fmt(bw)}x{_fmt(bl)}mm_P{_fmt(pitch)}mm"
                   + ("_EP{}x{}mm".format(_fmt(ep[0]), _fmt(ep[1])) if ep else ""),
                   f"{prefix}-{pins}, {_fmt(bw)}x{_fmt(bl)} mm body, {pitch} mm pitch, "
                   f"IPC-7351B {density} land pattern, generated by kicad-mcp",
                   tags=f"{prefix.lower()} {pins} pin")
    for n, side, y in layout:
        _edge_pads(fp, side, [n], [y], ld.center, ld.pad_length, pad_w)
    if ep:
        _exposed_pad(fp, str(pins + 1), ep, ep_paste, ep_vias)
    fp.fab_body(bw, bl)
    _silk_dual(fp, bw, bl, ld)
    fp.courtyard(ld.courtyard, [[-bw / 2, -bl / 2, bw / 2, bl / 2]])
    fp.fab_text_size = _fab_size(bw, bl)
    fp.report = {"land": {**ld.report(), "pad": [ld.pad_length, pad_w]},
                 "source": ipc7351.SOURCE, **fp.report}
    return fp


def _silk_dual(fp: Footprint, bw: float, bh: float, ld) -> None:
    """Top and bottom body edges; the top one runs out to pin 1's outer end."""
    x, y = bw / 2 + SILK_OFFSET, bh / 2 + SILK_OFFSET
    pad1 = next(p for p in fp.pads if p.number == "1")
    fp.silk_lines([(min(pad1.bbox()[0], -x), -y), (x, -y)], closed=False)
    fp.silk_lines([(-x, y), (x, y)], closed=False)


def qfp(pins: int, pitch: float, span, lead_length, lead_width, body=None,
        span_y=None, pins_x: int | None = None, ep=None, ep_paste: float = 0.6,
        ep_vias=None, density: str = "nominal", name: str | None = None,
        prefix: str = "LQFP") -> Footprint:
    """Quad gull-wing package. Pin 1 is at the top of the left side; pins count
    anticlockwise. ``pins_x`` (pins on the top and bottom sides) defaults to a square
    package."""
    return _quad(pins, pitch, span, lead_length, lead_width, body, span_y, pins_x, ep,
                 ep_paste, ep_vias, density, name, prefix, no_lead=False)


def qfn(pins: int, pitch: float, body, terminal_length, terminal_width, ep=None,
        ep_paste: float = 0.6, ep_vias=None, dual: bool = False,
        pins_x: int | None = None, density: str = "nominal", name: str | None = None,
        prefix: str | None = None) -> Footprint:
    """Flat no-lead package: QFN (quad) or DFN/SON (``dual``). ``body`` is [x, y] with
    the terminals at its edges."""
    bx = tol(body[0], 0.05)
    by = tol(body[1] if len(body) > 1 else body[0], 0.05)
    if dual:
        return _dual_no_lead(pins, pitch, bx, by, terminal_length, terminal_width, ep,
                             ep_paste, ep_vias, density, name, prefix or "DFN")
    return _quad(pins, pitch, bx, terminal_length, terminal_width, None, by, pins_x, ep,
                 ep_paste, ep_vias, density, name, prefix or "QFN", no_lead=True,
                 body_box=(sum(bx) / 2, sum(by) / 2))


def _no_lead_land(L, T, W, density, ep, along_ep: float):
    ld = land(L, T, W, "no_lead", density)
    # Keep 0.2 mm between the pads and the exposed pad by trimming the heel.
    if ep:
        inner = ld.g / 2
        need = along_ep / 2 + 0.2
        if inner < need:
            g = round(2 * need, 4)
            if g >= ld.z:
                raise ValueError("exposed pad leaves no room for the terminal pads")
            ld.g = g
    return ld


def _dual_no_lead(pins, pitch, bx, by, terminal_length, terminal_width, ep, ep_paste,
                  ep_vias, density, name, prefix) -> Footprint:
    if pins % 2:
        raise ValueError("a dual-row package needs an even pin count")
    T, W = tol(terminal_length, 0.05), tol(terminal_width, 0.05)
    ld = _no_lead_land(bx, T, W, density, ep, ep[0] if ep else 0)
    pad_w = min(ld.x, pitch - 0.2)
    half = pins // 2
    pos = _row_positions(half, pitch)
    w, h = sum(bx) / 2, sum(by) / 2
    fp = Footprint(name or f"{prefix}-{pins}-1EP_{_fmt(w)}x{_fmt(h)}mm_P{_fmt(pitch)}mm"
                   + (f"_EP{_fmt(ep[0])}x{_fmt(ep[1])}mm" if ep else ""),
                   f"{prefix}-{pins}, {_fmt(w)}x{_fmt(h)} mm body, {pitch} mm pitch, "
                   f"IPC-7351B {density} land pattern, generated by kicad-mcp",
                   tags=f"{prefix.lower()} {pins} pin")
    if not ep:
        fp.name = fp.name.replace("-1EP", "")
    _edge_pads(fp, "left", [str(i + 1) for i in range(half)], pos, ld.center, ld.pad_length, pad_w)
    _edge_pads(fp, "right", [str(half + i + 1) for i in range(half)], pos[::-1], ld.center,
               ld.pad_length, pad_w)
    if ep:
        _exposed_pad(fp, str(pins + 1), ep, ep_paste, ep_vias)
    fp.fab_body(w, h)
    _silk_corners(fp, w, h)
    fp.courtyard(ld.courtyard, [[-w / 2, -h / 2, w / 2, h / 2]])
    fp.fab_text_size = _fab_size(w, h)
    fp.report = {"land": {**ld.report(), "pad": [ld.pad_length, pad_w]},
                 "source": ipc7351.SOURCE, **fp.report}
    return fp


def _quad(pins, pitch, span, lead_length, lead_width, body, span_y, pins_x, ep, ep_paste,
          ep_vias, density, name, prefix, no_lead: bool, body_box=None,
          family: str | None = None, plcc: bool = False) -> Footprint:
    if pins % 2:
        raise ValueError("a quad package needs an even pin count")
    nx = pins_x if pins_x is not None else pins // 4
    ny = pins // 2 - nx
    if ny <= 0 or nx < 0:
        raise ValueError("pins_x leaves no pins for the left and right sides")
    Lx = tol(span, 0.1) if not isinstance(span, tuple) else span
    Ly = (tol(span_y, 0.1) if not isinstance(span_y, tuple) else span_y) if span_y is not None else Lx
    T = tol(lead_length, 0.05 if no_lead else 0.1)
    W = tol(lead_width, 0.05)
    if no_lead:
        ldx = _no_lead_land(Lx, T, W, density, ep, ep[0] if ep else 0)
        ldy = _no_lead_land(Ly, T, W, density, ep, ep[1] if ep else 0)
    else:
        fam = family or ("gullwing" if pitch > 0.625 else "gullwing_fine")
        ldx, ldy = land(Lx, T, W, fam, density), land(Ly, T, W, fam, density)
    pad_w = min(ldx.x, pitch - 0.2)
    if body_box:
        bw, bl = body_box
    else:
        bw, bl = _body_box(body, (round(Lx[0] - 2 * T[1], 2), round(Ly[0] - 2 * T[1], 2)))
    label = f"{_fmt(bw)}x{_fmt(bl)}mm"
    ep_label = f"_EP{_fmt(ep[0])}x{_fmt(ep[1])}mm" if ep else ""
    fp = Footprint(name or f"{prefix}-{pins}{'-1EP' if ep else ''}_{label}_P{_fmt(pitch)}mm{ep_label}",
                   f"{prefix}-{pins}, {label} body, {pitch} mm pitch, IPC-7351B {density} land "
                   "pattern, generated by kicad-mcp", tags=f"{prefix.lower()} {pins} pin")
    n = 1
    left = _row_positions(ny, pitch)
    bottom = _row_positions(nx, pitch)

    def nums(k):
        nonlocal n
        out = [str(n + i) for i in range(k)]
        n += k
        return out
    _edge_pads(fp, "left", nums(ny), left, ldx.center, ldx.pad_length, pad_w)
    _edge_pads(fp, "bottom", nums(nx), bottom, ldy.center, ldy.pad_length, pad_w)
    _edge_pads(fp, "right", nums(ny), left[::-1], ldx.center, ldx.pad_length, pad_w)
    _edge_pads(fp, "top", nums(nx), bottom[::-1], ldy.center, ldy.pad_length, pad_w)
    if plcc:
        # Pin 1 in the middle of the top side, counting anticlockwise from there.
        first = 2 * ny + nx + nx // 2
        for k in range(pins):
            fp.pads[(first + k) % pins].number = str(k + 1)
    if ep:
        _exposed_pad(fp, str(pins + 1), ep, ep_paste, ep_vias)
    fp.fab_body(bw, bl)
    _silk_corners(fp, bw, bl, None if not plcc else
                  (fp.pads[first].at[0], -bl / 2 + min(0.8, bl / 4)))
    exc = ldx.courtyard
    fp.courtyard(exc, [[-bw / 2, -bl / 2, bw / 2, bl / 2]])
    fp.fab_text_size = _fab_size(bw, bl)
    fp.report = {"land_x": {**ldx.report(), "pad": [ldx.pad_length, pad_w]},
                 "land_y": {**ldy.report(), "pad": [ldy.pad_length, pad_w]},
                 "source": ipc7351.SOURCE, **fp.report}
    return fp


def _silk_corners(fp: Footprint, bw: float, bh: float, dot=None) -> None:
    """Body corners on the silkscreen, cut back from the pads, and a dot by pin 1
    (outside the top left corner unless placed)."""
    x, y = bw / 2 + SILK_OFFSET, bh / 2 + SILK_OFFSET
    k = min(1.0, bw / 4, bh / 4)
    for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        fp.silk_lines([(sx * x, sy * (y - k)), (sx * x, sy * y), (sx * (x - k), sy * y)],
                      closed=False)
    fp.silk_dot(dot or (-x - 0.3, -y - 0.3))


# SOT-23 family: (span, body width, body length, lead length, lead width), (min, max).
SOT23 = {
    3: ((2.1, 2.64), 1.3, 2.9, (0.3, 0.6), (0.3, 0.5)),
    5: ((2.6, 3.0), 1.6, 2.9, (0.3, 0.6), (0.3, 0.5)),
    6: ((2.6, 3.0), 1.6, 2.9, (0.3, 0.6), (0.3, 0.5)),
}


def sot23(pins: int = 3, density: str = "nominal", name: str | None = None) -> Footprint:
    if pins not in SOT23:
        raise ValueError("SOT-23 comes with 3, 5 or 6 pins")
    span, bw, bl, T, W = SOT23[pins]
    p = 0.95
    layout = {3: [("1", "left", -p), ("2", "left", p), ("3", "right", 0)],
              5: [("1", "left", -p), ("2", "left", 0), ("3", "left", p),
                  ("4", "right", p), ("5", "right", -p)],
              6: None}[pins]
    fp = gullwing(pins, p, span, T, W, body=(bw, bl), density=density, prefix="SOT-23",
                  layout=layout, name=name or ("SOT-23" if pins == 3 else f"SOT-23-{pins}"))
    fp.description = f"SOT-23{'' if pins == 3 else f'-{pins}'}, IPC-7351B {density} land " \
                     "pattern, generated by kicad-mcp"
    fp.tags = f"sot-23 {pins} pin"
    return fp


# --- BGA ------------------------------------------------------------------------------

_BGA_ROWS = "ABCDEFGHJKLMNPRTUVWY"  # JEDEC: no I, O, Q, S, X, Z


def bga_row(i: int) -> str:
    if i < len(_BGA_ROWS):
        return _BGA_ROWS[i]
    return _BGA_ROWS[i // len(_BGA_ROWS) - 1] + _BGA_ROWS[i % len(_BGA_ROWS)]


def bga(rows: int, cols: int, pitch: float, ball: float, pad: float | None = None,
        body=None, depopulate: list[str] | None = None, name: str | None = None) -> Footprint:
    """Ball grid array: A1 top left, rows lettered (JEDEC, skipping I O Q S X Z).
    Non-solder-mask-defined pads 20 % smaller than the ball (IPC-7351B) unless
    ``pad`` is given."""
    d = pad if pad is not None else round(ball * 0.8, 2)
    if d >= pitch:
        raise ValueError("pad diameter must be smaller than the pitch")
    gone = {x.upper() for x in depopulate or []}
    bw, bl = _body_box(body, (round(cols * pitch + pitch, 2), round(rows * pitch + pitch, 2)))
    count = rows * cols - len(gone)
    fp = Footprint(name or f"BGA-{count}_{rows}x{cols}_{_fmt(bw)}x{_fmt(bl)}mm_Layout{rows}x{cols}"
                   f"_P{_fmt(pitch)}mm", f"BGA-{count}, {rows}x{cols} grid, {pitch} mm pitch, "
                   f"{ball} mm balls, NSMD pads, generated by kicad-mcp", tags=f"bga {count}")
    xs, ys = _row_positions(cols, pitch), _row_positions(rows, pitch)
    for r in range(rows):
        for c in range(cols):
            num = f"{bga_row(r)}{c + 1}"
            if num in gone:
                continue
            fp.pads.append(Pad(num, "smd", "circle", (xs[c], ys[r]), (d, d)))
    fp.fab_body(bw, bl)
    _silk_corners_bga(fp, bw, bl)
    fp.courtyard(1.0 if pitch > 0.5 else 0.5, [[-bw / 2, -bl / 2, bw / 2, bl / 2]])
    fp.fab_text_size = _fab_size(bw, bl)
    fp.report = {"pad_diameter": d, "balls": count, "source": "IPC-7351B BGA land: NSMD pad "
                 "about 80 % of the ball diameter"}
    return fp


def _silk_corners_bga(fp: Footprint, bw: float, bh: float) -> None:
    """Corner marks; the A1 corner is cut diagonally."""
    x, y = bw / 2 + SILK_OFFSET, bh / 2 + SILK_OFFSET
    k = min(1.0, bw / 4, bh / 4)
    fp.silk_lines([(-x, -y + k), (-x + k, -y)], closed=False)
    for sx, sy in ((1, -1), (1, 1), (-1, 1)):
        fp.silk_lines([(sx * x, sy * (y - k)), (sx * x, sy * y), (sx * (x - k), sy * y)],
                      closed=False)


# --- through hole ---------------------------------------------------------------------

def pin_header(pins_per_row: int, rows: int = 1, pitch: float = 2.54, drill: float = 1.0,
               pad: float = 1.7, name: str | None = None, prefix: str = "PinHeader") -> Footprint:
    """Vertical pin header or socket: origin at pin 1; two rows number across
    (1, 2 on the first line), as in KiCad's library."""
    if rows not in (1, 2):
        raise ValueError("rows must be 1 or 2")
    fp = Footprint(name or f"{prefix}_{rows}x{pins_per_row:02d}_P{pitch:.2f}mm_Vertical",
                   f"Through hole {prefix.lower()}, {rows}x{pins_per_row:02d}, {pitch} mm pitch, "
                   "generated by kicad-mcp",
                   tags=f"Through hole {prefix.lower()} THT {rows}x{pins_per_row:02d} {pitch}mm",
                   attr=["through_hole"])
    n = 1
    for i in range(pins_per_row):
        for j in range(rows):
            shape = "rect" if n == 1 else "oval"
            fp.pads.append(Pad(str(n), "thru_hole", shape, (j * pitch, i * pitch), (pad, pad),
                               drill=drill))
            n += 1
    w, h = rows * pitch, pins_per_row * pitch
    x0, y0 = -pitch / 2, -pitch / 2
    c = pitch / 4
    fp.poly("F.Fab", [(x0 + c, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h),
                      (x0, y0 + c)], FAB_W)
    s = SILK_OFFSET
    fp.silk_lines([(x0 - s, y0 + pitch), (x0 - s, y0 + h + s), (x0 + w + s, y0 + h + s),
                   (x0 + w + s, y0 - s), (x0 + pitch, y0 - s)], closed=False)
    fp.silk_lines([(x0 - s, y0 - s), (x0 - s, y0 + pitch * 0.5)], closed=False)
    fp.silk_lines([(x0 - s, y0 - s), (x0 + pitch * 0.5, y0 - s)], closed=False)
    fp.courtyard(0.5, [[x0, y0, x0 + w, y0 + h]])
    fp.fab_text_size = 1.0
    return fp


def tht_axial(pitch: float, drill: float, pad: float, body_length: float,
              body_diameter: float, prefix: str = "R", name: str | None = None) -> Footprint:
    """Axial part lying flat: pins at (0, 0) and (pitch, 0)."""
    if body_length >= pitch - pad:
        raise ValueError("body_length must be shorter than pitch minus the pad size")
    fp = Footprint(name or f"{prefix}_Axial_L{_fmt(body_length)}mm_D{_fmt(body_diameter)}mm"
                   f"_P{_fmt(pitch)}mm_Horizontal",
                   f"Axial {prefix}, body {body_length} mm long, {body_diameter} mm diameter, "
                   f"{pitch} mm pitch, generated by kicad-mcp",
                   tags=f"{prefix} axial THT", attr=["through_hole"])
    fp.pads.append(Pad("1", "thru_hole", "rect", (0, 0), (pad, pad), drill=drill))
    fp.pads.append(Pad("2", "thru_hole", "oval", (pitch, 0), (pad, pad), drill=drill))
    x0 = (pitch - body_length) / 2
    r = body_diameter / 2
    fp.rect("F.Fab", x0, -r, x0 + body_length, r, FAB_W)
    fp.line("F.Fab", (0, 0), (x0, 0), FAB_W)
    fp.line("F.Fab", (x0 + body_length, 0), (pitch, 0), FAB_W)
    s = SILK_OFFSET
    fp.silk_lines([(x0 - s, -r - s), (x0 + body_length + s, -r - s),
                   (x0 + body_length + s, r + s), (x0 - s, r + s)])
    fp.silk_lines([(pad / 2, 0), (x0 - s, 0)], closed=False)
    fp.silk_lines([(x0 + body_length + s, 0), (pitch - pad / 2, 0)], closed=False)
    fp.courtyard(0.5, [[x0, -r, x0 + body_length, r]])
    fp.fab_text_size = _fab_size(body_length, body_diameter)
    return fp


def tht_radial(pitch: float, drill: float, pad: float, diameter: float,
               polarized: bool = True, prefix: str = "CP", name: str | None = None) -> Footprint:
    """Radial part standing up (electrolytic capacitor, LED): pins at (0, 0) and
    (pitch, 0), round body centred between them; pin 1 square and marked + if
    polarized."""
    fp = Footprint(name or f"{prefix}_Radial_D{_fmt(diameter)}mm_P{_fmt(pitch)}mm",
                   f"Radial {prefix}, {diameter} mm diameter, {pitch} mm pitch"
                   f"{', polarized' if polarized else ''}, generated by kicad-mcp",
                   tags=f"{prefix} radial THT", attr=["through_hole"])
    fp.pads.append(Pad("1", "thru_hole", "rect" if polarized else "circle", (0, 0),
                       (pad, pad), drill=drill))
    fp.pads.append(Pad("2", "thru_hole", "circle", (pitch, 0), (pad, pad), drill=drill))
    c = (pitch / 2, 0)
    r = diameter / 2
    fp.circle("F.Fab", c, r, FAB_W)
    fp.circle("F.SilkS", c, r + SILK_OFFSET, SILK_W)
    if polarized:
        px, py = c[0] - r * 0.75, -r * 0.55
        for a, b in (((px - 0.4, py), (px + 0.4, py)), ((px, py - 0.4), (px, py + 0.4))):
            fp.silk_lines([a, b], closed=False)
    fp.courtyard_circle(c, r + 0.5)
    fp.fab_text_size = _fab_size(diameter, diameter)
    return fp


def test_point(pad: float = 1.0, drill: float | None = None, name: str | None = None) -> Footprint:
    if drill is None:
        fp = Footprint(name or f"TestPoint_Pad_D{_fmt(pad)}mm",
                       f"SMD round test point, {pad} mm, generated by kicad-mcp",
                       tags="test point pad")
        fp.pads.append(Pad("1", "smd", "circle", (0, 0), (pad, pad),
                           layers=["F.Cu", "F.Mask"]))
    else:
        fp = Footprint(name or f"TestPoint_THTPad_D{_fmt(pad)}mm_Drill{_fmt(drill)}mm",
                       f"THT test point, {pad} mm pad, {drill} mm drill, generated by kicad-mcp",
                       tags="test point THT pad", attr=["through_hole"])
        fp.pads.append(Pad("1", "thru_hole", "circle", (0, 0), (pad, pad), drill=drill))
    fp.circle("F.SilkS", (0, 0), pad / 2 + SILK_PAD_CLEARANCE + SILK_W, SILK_W)
    fp.circle("F.Fab", (0, 0), pad / 2, FAB_W)
    fp.courtyard_circle((0, 0), pad / 2 + 0.5)
    fp.fab_text_size = 0.5
    return fp


def mounting_hole(drill: float, pad: float | None = None, screw: str | None = None,
                  name: str | None = None) -> Footprint:
    """Mounting hole: plated with an annular pad of diameter ``pad``, or unplated."""
    tag = f"_{screw}" if screw else ""
    if pad is None:
        fp = Footprint(name or f"MountingHole_{_fmt(drill)}mm{tag}",
                       f"Mounting hole {drill} mm, no annular ring, generated by kicad-mcp",
                       tags="mounting hole", attr=["exclude_from_pos_files", "exclude_from_bom"])
        fp.pads.append(Pad("", "np_thru_hole", "circle", (0, 0), (drill, drill), drill=drill))
        outer = drill
    else:
        if pad <= drill:
            raise ValueError("pad must be larger than drill")
        fp = Footprint(name or f"MountingHole_{_fmt(drill)}mm{tag}_Pad",
                       f"Mounting hole {drill} mm, {pad} mm pad, generated by kicad-mcp",
                       tags="mounting hole", attr=["exclude_from_pos_files", "exclude_from_bom"])
        fp.pads.append(Pad("1", "thru_hole", "circle", (0, 0), (pad, pad), drill=drill))
        outer = pad
    fp.circle("Cmts.User", (0, 0), outer / 2 + 0.2, 0.15)
    fp.courtyard_circle((0, 0), outer / 2 + 0.25)
    fp.fab_text_size = 1.0
    return fp


KINDS = {
    "chip": chip, "gullwing": gullwing, "sot23": sot23, "qfp": qfp, "qfn": qfn, "bga": bga,
    "pin_header": pin_header, "tht_axial": tht_axial, "tht_radial": tht_radial,
    "test_point": test_point, "mounting_hole": mounting_hole,
    "molded": molded, "melf": melf, "jlead": jlead,
}


def from_pads(name: str, pads: list[Pad], description: str = "", tags: str = "",
              body=None, courtyard: float = 0.25) -> Footprint:
    """A footprint from explicit pads: fab body (if given), courtyard and texts added."""
    tht = any(p.kind == "thru_hole" for p in pads)
    fp = Footprint(name, description, tags, attr=["through_hole" if tht else "smd"], pads=pads)
    extra = []
    if body is not None:
        bw, bl = float(body[0]), float(body[1])
        fp.fab_body(bw, bl)
        x, y = bw / 2 + SILK_OFFSET, bl / 2 + SILK_OFFSET
        fp.silk_lines([(-x, -y), (x, -y), (x, y), (-x, y)])
        extra.append([-bw / 2, -bl / 2, bw / 2, bl / 2])
        fp.fab_text_size = _fab_size(bw, bl)
    fp.courtyard(courtyard, extra)
    return fp
