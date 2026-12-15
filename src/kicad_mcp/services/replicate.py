"""Repeated channels: match the copies of a hierarchical sheet and map one's layout onto another."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .. import errors
from .pcbsync import natural

Pt = tuple[int, int]


@dataclass
class Part:
    ref: str
    path: tuple[str, ...]
    sheet: str
    sheet_file: str
    at: Pt
    deg: float
    bottom: bool
    locked: bool
    pads: list[tuple[str, str]]
    obj: Any = None


@dataclass
class Copy:
    sheet: str
    prefix: tuple[str, ...]
    pairs: list[tuple[Part, Part]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)   # source refs with no counterpart
    unmatched: list[str] = field(default_factory=list)  # target refs with no counterpart
    nets: dict[str, str] = field(default_factory=dict)
    conflicts: dict[str, list[str]] = field(default_factory=dict)


def canonical(name: str, sheets: set[str]) -> str:
    """'/CH1/', 'CH1/' or 'CH1' -> the sheet path as footprints record it."""
    full = "/" + name.strip("/") + "/" if name.strip("/") else "/"
    if full in sheets:
        return full
    leaf = [s for s in sheets if s.rstrip("/").rsplit("/", 1)[-1] == name.strip("/")]
    if len(leaf) == 1:
        return leaf[0]
    if not leaf:
        raise errors.KicadError(errors.NOT_FOUND, f"no sheet {name!r} on the board",
                                hint="sheets: " + ", ".join(sorted(sheets)))
    raise errors.KicadError(errors.INVALID_ARGUMENT, f"sheet name {name!r} is ambiguous",
                            hint="give the full path: " + ", ".join(sorted(leaf)))


def depth(sheet: str) -> int:
    return len([p for p in sheet.split("/") if p])


def prefix(parts: list[Part], sheet: str) -> tuple[str, ...]:
    """The sheet's instance path (sheet UUIDs) as footprint symbol paths start."""
    n = depth(sheet)
    found = {p.path[:n] for p in parts if p.sheet.startswith(sheet) and len(p.path) > n}
    if len(found) != 1:
        raise errors.KicadError(errors.INVALID_ARGUMENT,
                                f"sheet {sheet} has {'no' if not found else 'mixed'} "
                                "footprint paths",
                                hint="run pcb_update_from_schematic first")
    return found.pop()


def members(parts: list[Part], pre: tuple[str, ...]) -> dict[tuple[str, ...], Part]:
    n = len(pre)
    return {p.path[n:]: p for p in parts if p.path[:n] == pre and len(p.path) > n}


def default_targets(parts: list[Part], source: str) -> list[str]:
    """Other instances of the source's sheet file, in natural order of their names."""
    files = {p.sheet_file for p in parts if p.sheet == source}
    return sorted({p.sheet for p in parts if p.sheet_file in files and p.sheet != source
                   and not p.sheet.startswith(source) and not source.startswith(p.sheet)},
                  key=natural)


def match(parts: list[Part], source: str, target: str) -> Copy:
    src_pre, tgt_pre = prefix(parts, source), prefix(parts, target)
    if src_pre == tgt_pre:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"{target} is the source sheet")
    return pair(members(parts, src_pre), members(parts, tgt_pre), target, tgt_pre)


def pair(src: dict[tuple[str, ...], Part], tgt: dict[tuple[str, ...], Part], sheet: str,
         pre: tuple[str, ...]) -> Copy:
    """Match parts by their path below the sheet, and map nets through their pads."""
    cp = Copy(sheet, pre)
    for key, s in sorted(src.items(), key=lambda kv: natural(kv[1].ref)):
        if key in tgt:
            cp.pairs.append((s, tgt[key]))
        else:
            cp.missing.append(s.ref)
    cp.unmatched = sorted((t.ref for k, t in tgt.items() if k not in src), key=natural)
    seen: dict[str, set[str]] = {}
    for s, t in cp.pairs:
        tpads = dict(t.pads)
        for num, net in s.pads:
            if net and num in tpads and tpads[num]:
                seen.setdefault(net, set()).add(tpads[num])
    for net, images in seen.items():
        if len(images) == 1:
            cp.nets[net] = next(iter(images))
        else:
            cp.conflicts[net] = sorted(images)
    return cp


def pick_anchor(pairs: list[tuple[Part, Part]], ref: str | None) -> tuple[Part, Part]:
    if ref:
        for s, t in pairs:
            if s.ref == ref:
                return s, t
        raise errors.KicadError(errors.NOT_FOUND, f"anchor {ref} is not a matched part "
                                "of the source sheet")
    return min(pairs, key=lambda st: (-len(st[0].pads), natural(st[0].ref)))


@dataclass
class Xf:
    """Rotate about the source anchor by deg, then put the anchor at `to` (nm)."""
    origin: Pt
    to: Pt
    deg: float = 0.0

    def pt(self, p: Pt | tuple[float, float]) -> Pt:
        dx, dy = p[0] - self.origin[0], p[1] - self.origin[1]
        # KiCad angles turn counter-clockwise on screen, where y points down.
        c, s = math.cos(math.radians(self.deg)), math.sin(math.radians(self.deg))
        return round(self.to[0] + dx * c + dy * s), round(self.to[1] - dx * s + dy * c)

    def angle(self, a: float) -> float:
        r = (a + self.deg) % 360.0
        return r - 360.0 if r > 180.0 else r


def placement(n: int, origin: Pt, anchors: list[tuple[Pt, float, float]],
              pitch: tuple[int, int] | None, columns: int | None,
              offsets: list[tuple[int, int]] | None) -> list[Xf]:
    """One transform per target. anchors: (target anchor position, its rotation, source
    anchor rotation). Without pitch or offsets each copy goes where its anchor already is."""
    if offsets is not None:
        if len(offsets) != n:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{len(offsets)} offsets for {n} target sheets")
        return [Xf(origin, (origin[0] + dx, origin[1] + dy)) for dx, dy in offsets]
    if pitch is not None:
        cols = columns or n + 1
        return [Xf(origin, (origin[0] + (k % cols) * pitch[0], origin[1] + (k // cols) * pitch[1]))
                for k in range(1, n + 1)]
    return [Xf(origin, at, tdeg - sdeg) for at, tdeg, sdeg in anchors]


def inside(p: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    x, y = p
    hit = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def box(x0: float, y0: float, x1: float, y1: float, grow: float = 0) -> list[tuple[float, float]]:
    return [(x0 - grow, y0 - grow), (x1 + grow, y0 - grow), (x1 + grow, y1 + grow),
            (x0 - grow, y1 + grow)]

