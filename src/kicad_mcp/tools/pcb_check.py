"""pcb_check_*: current capacity and impedance of the routed board."""

from __future__ import annotations

import contextlib
import fnmatch
import json
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors
from ..services import pcbcheck
from ..services.sources import BoardSource, board_model, resolve_board
from ..units import nm_to_mm
from .pcb import BoardPath

CURRENT_VAR = "CURRENT_"


def _settings(src: BoardSource) -> dict[str, Any]:
    pro = src.path.with_suffix(".kicad_pro")
    with contextlib.suppress(OSError, json.JSONDecodeError):
        return json.loads(pro.read_text(encoding="utf-8"))
    return {}


def _rules(c: dict[str, Any]) -> dict[str, float]:
    return {k: c[k] for k in ("track_width", "diff_pair_width", "diff_pair_gap")
            if isinstance(c.get(k), (int, float))}


def net_classes(app, src: BoardSource, nets: set[str]
                ) -> tuple[dict[str, list[str]], dict[str, dict[str, float]]]:
    """Each net's classes and each class's widths. A live board answers itself
    (it knows classes set by schematic directive labels); a file is matched
    against the project's patterns and assignments."""
    if src.live:
        with contextlib.suppress(errors.KicadError):
            def read(_k):
                b = src.board
                found = b.get_netclass_for_nets(list(b.get_nets()))
                defs = b.get_project().get_net_classes()
                return found, defs
            found, defs = app.ipc.call(read)
            classes = {n: (nc.constituents or [nc.name]) for n, nc in found.items()}
            rules = {}
            for nc in defs:
                r = {k: nm_to_mm(getattr(nc, a)) for k, a in (
                    ("track_width", "track_width"), ("diff_pair_width", "diff_pair_track_width"),
                    ("diff_pair_gap", "diff_pair_gap")) if getattr(nc, a, None)}
                rules[nc.name] = r
            return classes, rules
    ns = _settings(src).get("net_settings", {}) or {}
    rules = {c.get("name", ""): _rules(c) for c in ns.get("classes", []) or []}
    assigned = ns.get("netclass_assignments") or {}
    patterns = ns.get("netclass_patterns") or []
    classes = {}
    for n in nets:
        cs = list(assigned.get(n) or [])
        for p in patterns:
            if fnmatch.fnmatchcase(n, p.get("pattern", "")) and p.get("netclass") not in cs:
                cs.append(p.get("netclass"))
        classes[n] = cs or ["Default"]
    return classes, rules


def text_variables(app, src: BoardSource) -> dict[str, str]:
    if src.live:
        with contextlib.suppress(errors.KicadError):
            return app.ipc.call(lambda _k: src.board.get_project().get_text_variables().variables)
    return _settings(src).get("text_variables", {}) or {}


def register(app) -> None:
    @app.tool(title="Check current capacity")
    def pcb_check_current_capacity(
            currents: Annotated[dict[str, float | str] | None, Field(
                description="Amps per net, net glob or net class, e.g. {'+5V': 2, "
                            "'/motor/*': '1.5A', 'Power': '500mA'}. Adds to (and "
                            "overrides) project text variables named CURRENT_<net, "
                            "glob or class>")] = None,
            board: BoardPath = None,
            temp_rise: Annotated[float, Field(description="Allowed rise, °C", gt=0)] = 10.0,
            standard: Literal["ipc2152", "ipc2221"] = "ipc2152",
            modifier: Annotated[float, Field(
                description="IPC-2152 modifier: below 1 when planes or a thicker board "
                            "cool the tracks", gt=0)] = 1.0,
            plating_um: Annotated[float, Field(description="Via barrel plating, µm",
                                               gt=0)] = 25.0,
    ) -> dict[str, Any]:
        """Flags tracks and vias too thin for the current each net carries. Copper
        thickness comes from the board's stackup per layer. Tracks are grouped by
        layer and width (with the width needed and UUIDs of undersized segments, for
        pcb_select); nearby vias form groups that share the current. Pours are listed,
        not checked. Live board when it is open."""
        src = resolve_board(app.ipc, board)
        b = board_model(app.ipc, src)
        given: dict[str, float] = {}
        sources: dict[str, str] = {}
        for name, value in text_variables(app, src).items():
            if name.startswith(CURRENT_VAR) and len(name) > len(CURRENT_VAR):
                key = name[len(CURRENT_VAR):]
                given[key] = pcbcheck.parse_current(value)
                sources[key] = f"text variable {name}"
        for key, value in (currents or {}).items():
            given[key] = pcbcheck.parse_current(value)
            sources[key] = "argument"
        if not given:
            raise errors.KicadError(
                errors.INVALID_ARGUMENT, "no currents given",
                hint="pass currents={'+5V': 2, ...}, or add project text variables such as "
                     "CURRENT_+5V = 2A (net, net glob or net class after CURRENT_)")
        nets = set(b.nets())
        classes, rules = net_classes(app, src, nets)
        per_net, unmatched = pcbcheck.resolve_keys(given, nets, classes)
        result = pcbcheck.current_capacity(
            b, {n: v for n, (v, _) in per_net.items()}, temp_rise=temp_rise,
            standard=standard, modifier=modifier, plating_um=plating_um)
        for e in result["nets"]:
            key = per_net[e["net"]][1]
            e["from"] = key if key == e["net"] else f"{key} ({sources[key]})"
        empty = sorted(k for k in unmatched if k in rules)
        unknown = sorted(k for k in unmatched if k not in rules)
        if empty:
            result["warnings"].append("net class with no nets: " + ", ".join(empty))
        if unknown:
            result["warnings"].append("matched no net or net class: " + ", ".join(unknown))
        return {**result, **src.describe()}

    @app.tool(title="Check impedance")
    def pcb_check_impedance(
            net_class: Annotated[str | None, Field(
                description="Check the nets of this net class")] = None,
            nets: Annotated[list[str] | None, Field(
                description="Net names or globs (a pair is found from either net)")] = None,
            board: BoardPath = None,
            target_ohm: Annotated[float | None, Field(
                description="Single-ended Z0 target; default: a number in the net "
                            "class name such as '50ohm'", gt=0)] = None,
            target_diff_ohm: Annotated[float | None, Field(
                description="Differential target; default: from the class name such as "
                            "'90ohm' or 'USB_90R'", gt=0)] = None,
            tolerance_pct: Annotated[float, Field(gt=0)] = 10.0,
    ) -> dict[str, Any]:
        """Z0 of routed tracks per layer and width, and Zdiff of differential pairs
        (nets ending +/- or P/N) from their routed width and edge gap, using the
        board's stackup. Reports coupled and uncoupled length per pair and where
        width or gap differs from the net class. With no nets or class given, checks
        every net in a class named for an impedance (e.g. '90ohm'), else every pair."""
        src = resolve_board(app.ipc, board)
        b = board_model(app.ipc, src)
        routed = {t["net"] for t in b.tracks() if t["net"]}
        all_nets = set(b.nets())
        classes, rules = net_classes(app, src, all_nets)
        chosen: set[str] = set()
        if net_class is not None:
            known = {c for cs in classes.values() for c in cs} | set(rules)
            if net_class not in known:
                raise errors.KicadError(errors.NOT_FOUND, f"no net class {net_class!r}",
                                        hint="classes: " + ", ".join(sorted(known)))
            chosen |= {n for n, cs in classes.items() if net_class in cs}
        for pat in nets or []:
            hit = pcbcheck.net_lookup(pat, all_nets)
            found = {hit} if hit else {n for n in all_nets if fnmatch.fnmatchcase(n, pat)}
            if not found:
                raise errors.KicadError(errors.NOT_FOUND, f"no net matches {pat!r}",
                                        hint="pcb_nets lists the nets")
            chosen |= found
        if net_class is None and not nets:
            chosen = {n for n, cs in classes.items()
                      if any(pcbcheck.target_from_class(c) is not None for c in cs)}
            if not chosen:
                chosen = {n for n in routed if pcbcheck.pair_of(n, all_nets)}
            if not chosen:
                raise errors.KicadError(
                    errors.INVALID_ARGUMENT, "nothing to check: no net class is named for an "
                    "impedance and the board has no routed differential pairs",
                    hint="pass nets=[...] or net_class=..., with target_ohm")
        result = pcbcheck.impedance_check(
            b, sorted(chosen), classes, rules, target=target_ohm,
            target_diff=target_diff_ohm, tolerance_pct=tolerance_pct)
        return {**result, **src.describe()}
