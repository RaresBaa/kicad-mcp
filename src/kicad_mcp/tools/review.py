"""review_*: design review heuristics, and one report bundling them with ERC/DRC."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..model.board_file import BoardFile
from ..model.netlist import parse_netlist
from ..model.project import find_project
from ..model.schematic import Schematic
from ..services import review
from ..services.sources import BoardSource, board_file_for_cli, board_model, resolve_board
from .schematic import _open_warning

ProjectPath = Annotated[str | None, Field(
    description="Project folder, .kicad_pro, .kicad_sch or .kicad_pcb; omit for the "
                "board open in KiCad")]
Vref = Annotated[dict[str, float] | None, Field(
    description="Feedback reference voltage per regulator, e.g. {'U3': 0.6}, from its "
                "datasheet")]
Connectors = Annotated[list[str] | None, Field(
    description="Connector references to check (default: every connector)")]


@dataclass
class Target:
    schematic: Path | None
    board: BoardSource | None
    warnings: list[str]

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.schematic:
            out["schematic"] = str(self.schematic)
        if self.board:
            out["board"] = str(self.board.path)
            out["board_source"] = self.board.describe()["source"]
        if self.warnings:
            out["warnings"] = self.warnings
        return out


def register(app) -> None:
    def target(path: str | None, need_board: bool = False) -> Target:
        warnings: list[str] = []
        if path is None:
            src = resolve_board(app.ipc, None)
            proj = find_project(src.path)
        else:
            proj = find_project(path)
            src = None
            if proj.board.exists():
                src = resolve_board(app.ipc, str(proj.board))
        if src:
            warnings += src.warnings
        sch = proj.schematic if proj.schematic.exists() else None
        if sch:
            warnings += _open_warning(Schematic(sch))
        if need_board and src is None:
            raise errors.KicadError(errors.NOT_FOUND, f"project {proj.name} has no board",
                                    hint="this check reads the .kicad_pcb")
        if not need_board and sch is None:
            raise errors.KicadError(errors.NOT_FOUND, f"project {proj.name} has no schematic",
                                    hint="the review reads the schematic's netlist")
        return Target(sch, src, warnings)

    def design(t: Target) -> review.Design:
        return review.Design.of(parse_netlist(app.cli.netlist(t.schematic)))

    def board_of(t: Target) -> BoardFile | None:
        return board_model(app.ipc, t.board) if t.board else None

    def drc(t: Target, parity: bool) -> tuple[dict[str, Any], str]:
        with board_file_for_cli(app.ipc, t.board) as path:
            report = app.cli.drc(path, schematic_parity=parity and t.schematic is not None)
        return report, "kicad-cli drc" + (" (copy of the live board)" if t.board.live else "")

    @app.tool(title="Review power tree")
    def review_power_tree(project: ProjectPath = None, vref: Vref = None) -> dict[str, Any]:
        """Regulators, load switches and the rails they make, as a tree from the
        supply connectors down to the ICs on each rail. Output voltage comes from the
        part name (7805, AMS1117-3.3) or the feedback divider; with no Vref given it
        reports the Vref the rail's name implies. Flags a regulator whose output
        disagrees with its rail's name (+3V3, 1V8, …) and a linear regulator without
        headroom. Heuristic: reads names and pin types from KiCad's netlist."""
        t = target(project)
        return {**review.power_tree(design(t), vref), **t.describe()}

    @app.tool(title="Review decoupling")
    def review_decoupling(project: ProjectPath = None,
                          max_distance_mm: Annotated[float, Field(
                              description="Farthest a pin's nearest capacitor may be",
                              gt=0)] = 5.0) -> dict[str, Any]:
        """Capacitors to ground on each IC's supply pins, from the netlist; with the
        board, the distance from each supply pad to the nearest capacitor on its net
        (live board when it is open). Also notes rails without a bulk capacitor."""
        t = target(project)
        return {**review.decoupling(design(t), board_of(t), max_distance_mm), **t.describe()}

    @app.tool(title="Review missing data")
    def review_missing(project: ProjectPath = None) -> dict[str, Any]:
        """What the design leaves unfinished: unannotated parts, parts without a
        footprint or value, BOM parts without a part number (when the design uses part
        numbers at all), pins left unconnected without a no-connect flag, and nets
        that reach a single pin (often a mistyped label)."""
        t = target(project)
        return {**review.missing(design(t), t.board is not None), **t.describe()}

    @app.tool(title="Review ESD protection")
    def review_esd(project: ProjectPath = None, connectors: Connectors = None) -> dict[str, Any]:
        """For each connector, the nets that leave the board without a TVS or ESD part
        on them (directly or behind one series resistor or ferrite). Protection parts
        are recognised by name (TVS, ESD, USBLC6, RCLAMP, TPD…, PESD…, SMAJ…)."""
        t = target(project)
        return {**review.esd(design(t), connectors), **t.describe()}

    @app.tool(title="Review silkscreen")
    def review_silkscreen(board: ProjectPath = None,
                          min_height_mm: Annotated[float, Field(gt=0)] = 0.8,
                          min_thickness_mm: Annotated[float, Field(gt=0)] = 0.15,
                          run_drc: Annotated[bool, Field(
                              description="Include KiCad's silk DRC checks (overlap, "
                                          "silk over copper, board edge)")] = True,
                          ) -> dict[str, Any]:
        """Reference designators too small or thin to print (defaults suit JLCPCB and
        PCBWay), board text below the same limits, footprints without a reference on
        silk, and KiCad's silkscreen DRC results."""
        t = target(board, need_board=True)
        report, source = drc(t, parity=False) if run_drc else (None, "")
        src = ("live board" if t.board.live else "board file") + (f" + {source}" if source else "")
        return {**review.silkscreen(board_of(t), report, min_height_mm, min_thickness_mm, src),
                **t.describe()}

    @app.tool(title="Design review report")
    def review_report(project: ProjectPath = None, vref: Vref = None,
                      connectors: Connectors = None,
                      max_distance_mm: Annotated[float, Field(gt=0)] = 5.0,
                      min_silk_height_mm: Annotated[float, Field(gt=0)] = 0.8,
                      ) -> dict[str, Any]:
        """One verdict list for the whole design: ERC, DRC, schematic/board parity,
        missing data, power tree, decoupling, ESD and silkscreen. Each check gives
        PASS, WARN, FAIL or UNVERIFIED (could not be decided, e.g. no board, or a
        regulator's Vref unknown) and names what produced it (kicad-cli, the live
        board, or a netlist heuristic). The review_* tools give each check's detail."""
        t = target(project)
        checks: list[dict[str, Any]] = []
        d = design(t) if t.schematic else None
        b = board_of(t)

        def run(name: str, fn) -> None:
            try:
                checks.append(fn())
            except errors.KicadError as e:
                checks.append({"check": name, "verdict": review.UNVERIFIED,
                               "source": "-", "findings": [review.finding(
                                   review.UNVERIFIED, f"{e.code}: {e.message}")]})

        if t.schematic:
            run("erc", lambda: review.erc_check(app.cli.erc(t.schematic)))
        if t.board:
            def board_checks() -> dict[str, Any]:
                report, source = drc(t, parity=True)
                drc_r, parity_r = review.drc_check(report, source)
                checks.append(drc_r)
                if t.schematic:
                    checks.append(parity_r)
                return review.silkscreen(b, report, min_silk_height_mm, 0.15,
                                         ("live board" if t.board.live else "board file")
                                         + f" + {source}")
            run("drc", board_checks)
        else:
            checks.append(_skipped("drc", "no board"))
            checks.append(_skipped("silkscreen", "no board"))
        if d:
            run("missing", lambda: review.missing(d, t.board is not None))
            run("power_tree", lambda: review.power_tree(d, vref))
            run("decoupling", lambda: review.decoupling(d, b, max_distance_mm))
            run("esd", lambda: review.esd(d, connectors))
        order = ["erc", "drc", "parity", "missing", "power_tree", "decoupling", "esd",
                 "silkscreen"]
        checks.sort(key=lambda c: order.index(c["check"]) if c["check"] in order else 99)
        summary = []
        for c in checks:
            top = [f["message"] for f in c.get("findings", [])
                   if f["severity"] in (review.FAIL, review.WARN, review.UNVERIFIED)][:5]
            entry = {"check": c["check"], "verdict": c["verdict"], "source": c["source"],
                     **({"counts": c["counts"]} if c.get("counts") else {}),
                     **({"top": top} if top else {})}
            if c["check"] == "power_tree" and c.get("tree"):
                entry["tree"] = c["tree"]
            summary.append(entry)
        return {"verdict": review.worst(checks), "checks": summary, **t.describe()}


def _skipped(check: str, why: str) -> dict[str, Any]:
    return {"check": check, "verdict": review.UNVERIFIED, "source": "-",
            "findings": [review.finding(review.UNVERIFIED, why)]}
