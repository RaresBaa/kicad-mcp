"""Board checks built on the calculators: current capacity and impedance.

They read a BoardFile (the file, or the live board's text), so they see what KiCad
sees, and take net-class membership as a plain map because only a live board can
say which classes directive labels assigned.
"""

from __future__ import annotations

import fnmatch
import math
import re
from collections import defaultdict
from typing import Any

from .. import errors
from ..calc import impedance as zcalc, sig
from ..calc.trace import MM2_PER_MIL2, area_for_current, current_for_area
from ..model.board_file import BoardFile

DEFAULT_CU_MM = 0.035
OUTER = ("F.Cu", "B.Cu")
# KiCad's own default for a 2-layer board without a stackup section.
DEFAULT_2L_STACKUP = [
    {"name": "F.Cu", "type": "copper", "thickness_mm": 0.035},
    {"name": "dielectric 1", "type": "core", "thickness_mm": 1.51, "epsilon_r": 4.5},
    {"name": "B.Cu", "type": "copper", "thickness_mm": 0.035},
]
MAX_ITEMS = 10


# --- shared ----------------------------------------------------------------------------

def parse_current(value: float | int | str) -> float:
    """2, '2', '2A', '2.5 A', '500mA' -> amps."""
    if isinstance(value, (int, float)):
        amps = float(value)
    else:
        m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+(?:[eE][-+]?\d+)?)\s*(m?A)?\s*", value)
        if not m:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"not a current: {value!r}",
                                    hint="amps as a number, or text such as '2A' or '500mA'")
        amps = float(m.group(1)) / (1000 if m.group(2) == "mA" else 1)
    if not (amps > 0 and math.isfinite(amps)):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"current must be positive: {value!r}")
    return amps


def net_lookup(name: str, nets: set[str]) -> str | None:
    if name in nets:
        return name
    # Root-sheet nets carry a leading '/' that people leave out.
    for cand in (f"/{name}", name.lstrip("/")):
        if cand in nets:
            return cand
    return None


def is_glob(key: str) -> bool:
    return any(c in key for c in "*?[")


def resolve_keys(keys: dict[str, Any], nets: set[str],
                 classes: dict[str, list[str]]) -> tuple[dict[str, tuple[Any, str]], list[str]]:
    """Map each key (net, net glob or net class) to its nets. A net named directly
    wins over a glob, a glob over a class; ties take the larger value."""
    by_class: dict[str, set[str]] = defaultdict(set)
    for n, cs in classes.items():
        for c in cs:
            by_class[c].add(n)
    rank: dict[str, tuple[int, Any, str]] = {}
    unmatched = []
    for key, value in keys.items():
        hits: list[tuple[int, str]] = []
        if (n := net_lookup(key, nets)) is not None:
            hits = [(3, n)]
        elif is_glob(key):
            hits = [(2, n) for n in nets if fnmatch.fnmatchcase(n, key)
                    or fnmatch.fnmatchcase(n, "/" + key.lstrip("/"))]
        elif key in by_class:
            hits = [(1, n) for n in by_class[key]]
        if not hits:
            unmatched.append(key)
        for r, n in hits:
            old = rank.get(n)
            if old is None or r > old[0] or (r == old[0] and value > old[1]):
                rank[n] = (r, value, key)
    return {n: (v, k) for n, (_, v, k) in rank.items()}, unmatched


def copper_mm(stackup: list[dict[str, Any]], layer: str) -> float | None:
    for e in stackup:
        if e.get("name") == layer and e.get("type") == "copper":
            return e.get("thickness_mm")
    return None


def _items(rows: list[dict[str, Any]]) -> list[str]:
    return [r["uuid"] for r in rows if r.get("uuid")][:MAX_ITEMS]


# --- current capacity -------------------------------------------------------------------

def _via_groups(vias: list[dict[str, Any]], reach: float) -> list[list[dict[str, Any]]]:
    """Vias within ``reach`` of each other (chained) form one group: they share
    the current at one layer change."""
    groups: list[list[dict[str, Any]]] = []
    seen = [False] * len(vias)
    for i in range(len(vias)):
        if seen[i]:
            continue
        seen[i] = True
        stack, group = [i], []
        while stack:
            j = stack.pop()
            group.append(vias[j])
            for k in range(len(vias)):
                if not seen[k] and math.dist(vias[j]["at"][:2], vias[k]["at"][:2]) <= reach:
                    seen[k] = True
                    stack.append(k)
        groups.append(group)
    return groups


def current_capacity(board: BoardFile, currents: dict[str, float], *, temp_rise: float,
                     standard: str, modifier: float, plating_um: float) -> dict[str, Any]:
    stackup = board.stackup()
    warnings: list[str] = []
    tracks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in board.tracks():
        tracks[t["net"]].append(t)
    vias: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for v in board.vias():
        vias[v["net"]].append(v)
    zones: dict[str, set[str]] = defaultdict(set)
    for z in board.zones():
        zones[z["net"]].update(z["layers"])
    assumed_cu: set[str] = set()

    def thickness(layer: str) -> float:
        t = copper_mm(stackup, layer)
        if t is None:
            assumed_cu.add(layer)
            return DEFAULT_CU_MM
        return t

    nets_out = []
    t_plate = plating_um * 1e-3
    for net, amps in sorted(currents.items()):
        groups: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
        for t in tracks.get(net, []):
            groups[(t["layer"], t["width"])].append(t)
        track_rows = []
        for (layer, width), segs in sorted(groups.items(), key=lambda kv: kv[0][1]):
            t_mm = thickness(layer)
            kind = "external" if layer in OUTER else "internal"
            area = width * t_mm / MM2_PER_MIL2
            cap = current_for_area(area, temp_rise, standard, kind, modifier)
            need = area_for_current(amps, temp_rise, standard, kind, modifier) * \
                MM2_PER_MIL2 / t_mm
            row = {"layer": layer, "width_mm": width, "copper_um": sig(t_mm * 1000),
                   "segments": len(segs), "length_mm": sig(sum(s["length"] for s in segs)),
                   "capacity_a": sig(cap), "min_width_mm": sig(need),
                   "status": "ok" if cap >= amps else "undersized"}
            if cap < amps:
                row["uuids"] = _items(segs)
            track_rows.append(row)

        via_rows = []
        net_vias = [v for v in vias.get(net, []) if v.get("drill")]
        if net_vias:
            reach = max(1.0, 3 * max(v["size"] or 0 for v in net_vias))
            for group in _via_groups(net_vias, reach):
                caps = [current_for_area(math.pi * (v["drill"] + t_plate) * t_plate /
                                         MM2_PER_MIL2, temp_rise, "ipc2221", "external")
                        for v in group]
                total = sum(caps)
                need_n = math.ceil(amps / min(caps))
                row = {"at": group[0]["at"][:2], "vias": len(group),
                       "drill_mm": sorted({v["drill"] for v in group}),
                       "capacity_a": sig(total),
                       "status": "ok" if total >= amps else "undersized"}
                if total < amps:
                    row |= {"vias_needed": need_n, "uuids": _items(group)}
                via_rows.append(row)
            via_rows.sort(key=lambda r: (r["status"] == "ok", r["capacity_a"]))

        entry: dict[str, Any] = {"net": net, "current_a": sig(amps)}
        bad_tracks = [r for r in track_rows if r["status"] != "ok"]
        bad_vias = [r for r in via_rows if r["status"] != "ok"]
        entry["status"] = "undersized" if bad_tracks or bad_vias else \
            "no_copper" if not track_rows and not via_rows and not zones.get(net) else "ok"
        entry["tracks"] = track_rows
        if via_rows:
            entry["via_groups"] = len(via_rows)
            entry["vias"] = bad_vias[:MAX_ITEMS] or via_rows[:1]
        if zones.get(net):
            entry["zones_on"] = sorted(zones[net])
        nets_out.append(entry)

    if assumed_cu:
        warnings.append(f"no stackup thickness for {', '.join(sorted(assumed_cu))}: "
                        f"assumed {DEFAULT_CU_MM * 1000:g} µm (1 oz); set the stackup in "
                        "Board Setup")
    nets_out.sort(key=lambda e: (e["status"] == "ok", e["net"]))
    return {
        "summary": {s: sum(1 for e in nets_out if e["status"] == s)
                    for s in ("undersized", "no_copper", "ok")},
        "nets": nets_out,
        "assumptions": [
            "each track segment carries the whole net current (a branch to one of "
            "several loads carries less, so a flagged branch may be fine)",
            f"{'IPC-2152 generic chart' if standard == 'ipc2152' else 'IPC-2221'}, "
            f"{temp_rise:g} °C rise" + (f", modifier {modifier:g}" if modifier != 1 else ""),
            f"vias: IPC-2221 external on the barrel, {plating_um:g} µm plating; vias within "
            "3 diameters of each other share the current",
            "copper pours (zones_on) carry current too but are not checked",
        ],
        "warnings": warnings,
    }


# --- impedance --------------------------------------------------------------------------

_TARGET = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ohms?|Ω|r)(?![a-z])", re.IGNORECASE)
_PAIR = re.compile(r"^(.*?)(\+|-|P|N)$")


def target_from_class(name: str) -> float | None:
    """'90ohm', 'USB_90R', '50 Ω' -> the impedance the class is named for."""
    m = _TARGET.search(name)
    return float(m.group(1)) if m else None


def pair_of(net: str, nets: set[str]) -> tuple[str, str] | None:
    """(positive, negative) when ``net`` and its partner (+/- or P/N suffix) exist."""
    m = _PAIR.match(net)
    if not m or not m.group(1):
        return None
    partner = m.group(1) + {"+": "-", "-": "+", "P": "N", "N": "P"}[m.group(2)]
    if partner not in nets:
        return None
    return (net, partner) if m.group(2) in "+P" else (partner, net)


def _coupling(ps: list[dict[str, Any]], ns: list[dict[str, Any]]
              ) -> dict[tuple[float, float], float]:
    """Coupled length per (width, edge gap), from each positive segment's nearest
    parallel, overlapping segment of the negative net on the same layer. Arcs are
    taken by their chords, which is close for the short arcs of routed pairs."""
    out: dict[tuple[float, float], float] = defaultdict(float)
    for a in ps:
        ax, ay = a["start"][:2]
        dx, dy = a["end"][0] - ax, a["end"][1] - ay
        la = math.hypot(dx, dy)
        if la < 1e-6:
            continue
        ux, uy = dx / la, dy / la
        best: list[tuple[float, float]] = []
        for b in ns:
            bdx, bdy = b["end"][0] - b["start"][0], b["end"][1] - b["start"][1]
            lb = math.hypot(bdx, bdy)
            if lb < 1e-6 or abs(ux * bdy - uy * bdx) / lb > math.sin(math.radians(3)):
                continue
            t0 = (b["start"][0] - ax) * ux + (b["start"][1] - ay) * uy
            t1 = (b["end"][0] - ax) * ux + (b["end"][1] - ay) * uy
            overlap = min(la, max(t0, t1)) - max(0.0, min(t0, t1))
            if overlap <= 1e-3:
                continue
            mx, my = (b["start"][0] + b["end"][0]) / 2, (b["start"][1] + b["end"][1]) / 2
            d = abs((mx - ax) * uy - (my - ay) * ux)
            gap = d - (a["width"] + b["width"]) / 2
            if gap <= 0 or gap > max(4 * a["width"], 0.5):
                continue
            best.append((gap, overlap))
        if best:
            g = min(x[0] for x in best)
            length = min(la, sum(o for x, o in best if x - g < 0.005))
            out[(a["width"], round(g, 3))] += length
    return out


def _status(z: float, target: float | None, tol: float) -> str:
    if target is None:
        return "no_target"
    if abs(z - target) <= target * tol / 100:
        return "ok"
    return "high" if z > target else "low"


class Lines:
    """Z0 / Zdiff per copper layer from the stackup (neighbouring copper layers are
    the reference planes)."""

    def __init__(self, stackup: list[dict[str, Any]], copper: list[str]) -> None:
        self.warnings: list[str] = []
        if not any(e.get("type") == "copper" for e in stackup):
            if len(copper) != 2:
                raise errors.KicadError(
                    errors.INVALID_ARGUMENT, "the board has no stackup to compute impedance",
                    hint="define the stackup in Board Setup > Physical Stackup")
            stackup = DEFAULT_2L_STACKUP
            self.warnings.append("no stackup on the board: assumed KiCad's default 1.6 mm "
                                 "FR-4 (εr 4.5, 35 µm copper)")
        self.stackup = stackup
        self.geo: dict[str, dict[str, Any]] = {}

    def geometry(self, layer: str) -> dict[str, Any]:
        if layer not in self.geo:
            self.geo[layer] = zcalc.geometry_from_stackup(self.stackup, layer)
        return self.geo[layer]

    def z0(self, layer: str, w: float) -> float:
        g = self.geometry(layer)
        if g["kind"] == "microstrip":
            return zcalc.microstrip(w, g["h"], g["er"], g["t"])[0]
        return zcalc.asym_stripline(w, g["h1"], g["h2"], g["er"], g["t"])[0]

    def zdiff(self, layer: str, w: float, s: float) -> float:
        g = self.geometry(layer)
        if g["kind"] == "microstrip":
            return zcalc.diff_microstrip(w, s, g["h"], g["er"], g["t"])[0]
        return zcalc.diff_stripline(w, s, g["h1"], g["h2"], g["er"], g["t"])[0]


def impedance_check(board: BoardFile, nets: list[str], classes: dict[str, list[str]],
                    class_rules: dict[str, dict[str, float]], *, target: float | None,
                    target_diff: float | None, tolerance_pct: float,
                    limit: int = 100) -> dict[str, Any]:
    lines = Lines(board.stackup(), board.copper_layers())
    tracks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in board.tracks():
        if t["layer"] and t["layer"].endswith(".Cu"):
            tracks[t["net"]].append(t)
    all_nets = set(tracks) | set(classes)
    wanted = set(nets)
    pairs: dict[tuple[str, str], None] = {}
    singles = []
    for n in sorted(wanted):
        p = pair_of(n, all_nets)
        if p:
            pairs[p] = None
        else:
            singles.append(n)

    # A class named for an impedance that holds pairs names their Zdiff; its other
    # nets (enables, resets caught by the same pattern) get no target from it.
    pair_classes = {c for n in tracks if pair_of(n, all_nets) for c in classes.get(n, [])}

    def klass(net: str, diff: bool) -> tuple[str | None, float | None]:
        cs = [c for c in classes.get(net, []) if c != "Default"]
        for c in cs:
            if (t := target_from_class(c)) is not None:
                return c, t if (c in pair_classes) == diff else None
        return (cs[0] if cs else None), None

    rows: list[dict[str, Any]] = []
    for n in singles:
        cname, ctarget = klass(n, False)
        tgt = target if target is not None else ctarget
        groups: dict[tuple[str, float], float] = defaultdict(float)
        for t in tracks.get(n, []):
            groups[(t["layer"], t["width"])] += t["length"]
        segs = []
        for (layer, w), length in sorted(groups.items(), key=lambda kv: -kv[1]):
            z = lines.z0(layer, w)
            segs.append({"layer": layer, "width_mm": w, "length_mm": sig(length),
                         "z0_ohm": sig(z), "status": _status(z, tgt, tolerance_pct)})
        rows.append(_entry({"net": n}, cname, tgt, "z0", segs, class_rules,
                           "track_width"))

    for p, n in pairs:
        cname, ctarget = klass(p, True)
        tgt = target_diff if target_diff is not None else ctarget
        segs = []
        uncoupled = 0.0
        for layer in sorted({t["layer"] for t in tracks.get(p, [])}):
            ps = [t for t in tracks[p] if t["layer"] == layer]
            ns = [t for t in tracks.get(n, []) if t["layer"] == layer]
            coupled = _coupling(ps, ns)
            total = sum(t["length"] for t in ps)
            uncoupled += max(0.0, total - sum(coupled.values()))
            for (w, gap), length in coupled.items():
                z = lines.zdiff(layer, w, gap)
                segs.append({"layer": layer, "width_mm": w, "gap_mm": gap,
                             "coupled_mm": sig(length), "zdiff_ohm": sig(z),
                             "z0_ohm": sig(lines.z0(layer, w)),
                             "status": _status(z, tgt, tolerance_pct)})
        # Breakouts at pads are short and rarely at the pair's gap: listed, but they
        # don't decide the pair's status.
        short = max(1.0, 0.1 * sum(s["coupled_mm"] for s in segs))
        for s in segs:
            if s["coupled_mm"] < short:
                s["status"] = "short"
        segs.sort(key=lambda s: (s["status"] == "short", -s["coupled_mm"]))
        segs = segs[:6]
        e = _entry({"pair": [p, n]}, cname, tgt, "zdiff", segs, class_rules,
                   "diff_pair_width", "diff_pair_gap")
        e["uncoupled_mm"] = sig(uncoupled)
        rows.append(e)

    order = {"high": 0, "low": 0, "mismatch": 1, "no_target": 2, "unrouted": 3, "ok": 4}
    rows.sort(key=lambda r: (order.get(r["status"], 5), str(r.get("net") or r["pair"][0])))
    out: dict[str, Any] = {
        "summary": {s: sum(1 for r in rows if r["status"] == s) for s in
                    ("high", "low", "mismatch", "no_target", "unrouted", "ok")},
        "checked": {"nets": len(singles), "pairs": len(pairs)},
        "results": rows[:limit],
        "layers": lines.geo,
        "assumptions": [
            "quasi-static formulas (Hammerstad-Jensen microstrip, Wheeler stripline, "
            "empirical edge-coupled pairs: about ±5–10%)",
            "neighbouring copper layers are solid reference planes",
            "solder mask is ignored (it lowers outer-layer Z0 by a few ohms)",
            f"tolerance ±{tolerance_pct:g}%",
        ],
        "warnings": lines.warnings,
    }
    if len(rows) > limit:
        out["truncated"] = f"{len(rows) - limit} more; narrow with nets or net_class"
    return out


def _entry(head: dict[str, Any], cname: str | None, tgt: float | None, kind: str,
           segs: list[dict[str, Any]], class_rules: dict[str, dict[str, float]],
           width_key: str, gap_key: str | None = None) -> dict[str, Any]:
    e = {**head}
    if cname:
        e["net_class"] = cname
    if tgt is not None:
        e[f"target_{kind}_ohm"] = tgt
    e["segments"] = segs
    statuses = {s["status"] for s in segs}
    e["status"] = ("unrouted" if not segs else
                   next((s for s in ("high", "low") if s in statuses), None)
                   or ("no_target" if tgt is None else "ok"))
    rule = class_rules.get(cname or "", {}) if tgt is not None else {}
    want_w = rule.get(width_key)
    want_g = rule.get(gap_key) if gap_key else None
    off = []
    for s in segs:
        if s["status"] == "short":
            continue
        if want_w and abs(s["width_mm"] - want_w) > 1e-4:
            off.append(f"{s['layer']} width {s['width_mm']:g} mm (class {want_w:g})")
        if want_g and "gap_mm" in s and abs(s["gap_mm"] - want_g) > 0.002:
            off.append(f"{s['layer']} gap {s['gap_mm']:g} mm (class {want_g:g})")
    if off:
        e["class_mismatch"] = sorted(set(off))
        if e["status"] in ("ok", "no_target"):
            e["status"] = "mismatch"
    return e
