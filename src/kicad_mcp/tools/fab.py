"""fab_ tools: fabrication and mechanical exports via kicad-cli."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors, paths
from ..model.board_file import BoardFile
from ..model.netlist import parse_netlist
from ..model.project import find_project
from ..services import datasheet as ds
from ..services import fabpack, fabrules, ibom, panel
from ..services.sources import board_file_for_cli, resolve_board

Fab = Literal["jlcpcb", "pcbway", "oshpark", "generic"]

# kind -> (kicad-cli subcommand, output is a folder, extra args)
EXPORTS: dict[str, tuple[str, bool, list[str]]] = {
    "gerbers": ("gerbers", True, []),
    "drill": ("drill", True, ["--generate-map", "--map-format", "gerberx2"]),
    "pos": ("pos", False, ["--format", "csv", "--units", "mm"]),
    "ipc2581": ("ipc2581", False, []),
    "odb": ("odb", False, []),
    "ipcd356": ("ipcd356", False, []),
    "step": ("step", False, ["--subst-models"]),
    "stpz": ("stpz", False, ["--subst-models"]),
    "glb": ("glb", False, []),
    "stl": ("stl", False, []),
    "vrml": ("vrml", False, []),
    "pdf": ("pdf", False, ["--mode-single"]),
    "svg": ("svg", False, ["--mode-single"]),
    "dxf": ("dxf", True, []),
    "gencad": ("gencad", False, []),
    "stats": ("stats", False, ["--format", "json"]),
}


def register(app) -> None:
    @app.tool(title="Export board")
    def fab_export(kind: Annotated[str, Field(description=", ".join(EXPORTS))],
                   output: Annotated[str, Field(
                       description="Output folder for gerbers/drill/dxf, else the output file")],
                   board: Annotated[str | None, Field(
                       description=".kicad_pcb or project; omit for the board open in KiCad")] = None,
                   layers: Annotated[list[str] | None, Field(
                       description="Layers for gerbers/pdf/svg/dxf, e.g. ['F.Cu','B.Cu','Edge.Cuts']")] = None,
                   ) -> dict[str, Any]:
        """Run one kicad-cli board export and check its output exists. A board open in
        KiCad is exported from a copy of the live board (unsaved edits included)."""
        if kind not in EXPORTS:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown export {kind}",
                                    hint=f"one of: {', '.join(EXPORTS)}")
        sub, is_dir, extra = EXPORTS[kind]
        out = Path(output).expanduser().resolve()
        if is_dir:
            out.mkdir(parents=True, exist_ok=True)
        args = list(extra)
        if layers:
            args += ["--layers", ",".join(layers)]
        elif kind in ("pdf", "svg", "dxf"):
            args += ["--layers", "F.Cu,B.Cu,F.SilkS,B.SilkS,Edge.Cuts"]
        src = resolve_board(app.ipc, board)
        with board_file_for_cli(app.ipc, src) as path:
            files = app.cli.export("pcb", sub, path, out, *args)
        return {"files": [str(f) for f in files], **src.describe()}

    @app.tool(idempotent=True, read_only=False, title="Make an interactive HTML BOM")
    def fab_ibom(
            board: Annotated[str | None, Field(
                description=".kicad_pcb or project; omit for the board open in KiCad")] = None,
            output: Annotated[str | None, Field(
                description="HTML file to write; default <board folder>/bom/<name>-ibom.html")
            ] = None,
            fields: Annotated[list[str] | None, Field(
                description="BOM columns; default Value, Footprint and up to two part-number "
                            "fields the board has (MPN, LCSC…)")] = None,
            layer_view: Annotated[Literal["F", "FB", "B"], Field(
                description="Board sides shown at first")] = "FB",
            dark: bool = False,
            include_tracks: Annotated[bool, Field(
                description="Draw tracks and zones (a larger file)")] = True,
            include_nets: Annotated[bool, Field(
                description="Net names, so clicking a pad highlights its net")] = True,
            rotation: Annotated[float, Field(description="Board rotation (degrees, "
                                                         "rounded to 5)")] = 0,
            exclude: Annotated[list[str] | None, Field(
                description="References or prefixes to leave out, e.g. ['TP*', 'H1']")] = None,
            open: Annotated[bool, Field(description="Open it in the user's browser")] = False,
            ) -> dict[str, Any]:
        """Generate an interactive HTML BOM (InteractiveHtmlBom): one self-contained page
        with the board drawing and a BOM table, where hovering a line highlights its
        parts. Made for hand assembly (with Sourced/Placed checkboxes) and for showing
        the user where parts are. DNP and excluded-from-BOM parts are left out (listed in
        left_out). A board open in KiCad is read with its unsaved edits."""
        src = resolve_board(app.ipc, board)
        out = Path(output).expanduser().resolve() if output else \
            src.path.parent / "bom" / f"{src.path.stem}-ibom.html"
        if out.suffix.lower() != ".html":
            raise errors.KicadError(errors.INVALID_ARGUMENT, "output must be an .html file")
        result: dict[str, Any] = src.describe()
        warnings: list[str] = list(result.pop("warnings", []))
        with board_file_for_cli(app.ipc, src) as path:
            names = ibom.board_fields(path.read_text(encoding="utf-8"))
            cols = fields or ["Value", "Footprint", *ibom.part_number_fields(names)]
            unknown = [f for f in cols if f not in names and f not in ("Value", "Footprint")]
            if unknown:
                warnings.append("no footprint on the board has the field(s) " +
                                ", ".join(unknown) + ": run pcb_update_from_schematic "
                                "if they were added in the schematic")
            run = ibom.run(path, out, fields=cols, group=cols, dark=dark,
                           layer_view=layer_view, include_tracks=include_tracks,
                           include_nets=include_nets, rotation=rotation,
                           blacklist=exclude or [])
        made: Path = run["file"]
        warnings += run["warnings"]
        result.update({"html": str(made), "size_kb": round(made.stat().st_size / 1024),
                       "columns": cols, **ibom.summary(made)})
        if open:
            try:
                result["shown"] = ds.open_for_user(made)
            except errors.KicadError as e:
                warnings.append(f"not opened: {e.message}")
        if warnings:
            result["warnings"] = warnings
        return result

    @app.tool(idempotent=True, read_only=False, title="Panelize a board")
    def fab_panelize(
            board: Annotated[str | None, Field(
                description=".kicad_pcb or project; omit for the board open in KiCad")] = None,
            output: Annotated[str | None, Field(
                description="Panel .kicad_pcb to write; default <board folder>/panel/"
                            "<name>-panel.kicad_pcb")] = None,
            rows: int = 2,
            cols: int = 2,
            separation: Annotated[Literal["mousebites", "vcuts"], Field(
                description="mousebites: tabs with perforations, for any outline; vcuts: "
                            "scored straight lines, rectangular boards only")] = "mousebites",
            spacing_mm: Annotated[float | None, Field(
                description="Gap between boards; default 2 for mousebites, 0 for vcuts")
            ] = None,
            tabs_per_side: Annotated[int, Field(description="Mousebite tabs per board edge")] = 2,
            tab_width_mm: float = 3,
            frame: Annotated[Literal["rails_tb", "rails_lr", "frame", "none"], Field(
                description="Rails on top and bottom, on left and right, a full frame, or "
                            "nothing (assembly lines need rails)")] = "rails_tb",
            rail_mm: Annotated[float, Field(description="Rail or frame width")] = 5,
            fiducials: Annotated[bool, Field(description="3 fiducials on the rails")] = True,
            tooling_holes: Annotated[bool, Field(
                description="3 tooling holes (1.152 mm) on the rails")] = True,
            mill_radius_mm: Annotated[float, Field(
                description="Round inner corners to the fab's router bit (mousebites)")] = 1,
            rotation: Annotated[float, Field(description="Rotate each board (degrees)")] = 0,
            label: Annotated[str | None, Field(
                description="Text on the rail; KiKit variables like {boardTitle}, {date}")
            ] = None,
            preset: Annotated[str | None, Field(
                description="A KiKit preset JSON to start from (these options apply on top)")
            ] = None,
            kikit: Annotated[dict[str, dict[str, Any]] | None, Field(
                description="Raw KiKit options applied last, by section, e.g. {'cuts': "
                            "{'drill': '0.6mm'}, 'layout': {'alternation': 'rows'}}")] = None,
            check: Annotated[bool, Field(
                description="Run DRC on the panel and compare with the single board")] = True,
            ) -> dict[str, Any]:
        """Panelize a board with KiKit: a grid of copies joined by mousebite tabs or
        V-cuts, with rails, fiducials and tooling holes for assembly. Writes the panel
        as its own .kicad_pcb (plus the complete KiKit preset as .kikit.json, to repeat
        or tweak it) and leaves the board itself untouched. Then fab_package or
        fab_export work on the panel file. With check, DRC errors that the single
        board doesn't have are listed (parts hanging over the edge collide in a panel)."""
        src = resolve_board(app.ipc, board)
        out = Path(output).expanduser().resolve() if output else \
            src.path.parent / "panel" / f"{src.path.stem}-panel.kicad_pcb"
        if out.suffix != ".kicad_pcb":
            raise errors.KicadError(errors.INVALID_ARGUMENT, "output must be a .kicad_pcb")
        if out == src.path:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "output would replace the board")
        if paths.open_in_editor(out):
            raise errors.KicadError(errors.FILE_OPEN_IN_EDITOR, f"{out.name} is open in KiCad",
                                    hint="close the panel in KiCad first")
        base = None
        if preset:
            try:
                base = json.loads(Path(preset).expanduser().read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"cannot read the preset: {e}") from None
        spec = panel.preset(rows=rows, cols=cols, spacing=spacing_mm, separation=separation,
                            tabs_per_side=tabs_per_side, tab_width=tab_width_mm, frame=frame,
                            rail=rail_mm, fiducials=fiducials, tooling=tooling_holes,
                            mill_radius=mill_radius_mm, rotation=rotation, label=label,
                            base=base, overrides=kikit)
        result: dict[str, Any] = src.describe()
        warnings: list[str] = list(result.pop("warnings", []))
        with board_file_for_cli(app.ipc, src) as path:
            made = panel.run(path, out, spec)
            single = app.cli.drc(path, schematic_parity=False) if check else None
        result.update({"panel": str(made["panel"]), "preset": str(made["preset"]),
                       "boards": rows * cols})
        warnings += made["log"]
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-panel-") as tmp:
            stats = Path(tmp) / "stats.json"
            app.cli.export("pcb", "stats", out, stats, "--format", "json")
            info = json.loads(stats.read_text(encoding="utf-8"))
        b = info.get("board", {})
        try:
            result["size_mm"] = [round(float(b["width"].split()[0]), 2),
                                 round(float(b["height"].split()[0]), 2)]
        except (KeyError, ValueError, AttributeError):
            pass
        result["components"] = (info.get("components", {}).get("total") or {}).get("total")
        if frame == "none" and (fiducials or tooling_holes):
            warnings.append("no rails, so no fiducials or tooling holes were added")
        if separation == "vcuts":
            warnings.append("V-cut lines are drawn on Cmts.User: tell the fab that layer "
                            "holds them (or move them with kikit={'cuts': {'layer': …}})")
        if check and single is not None:
            def by_type(report: dict[str, Any]) -> dict[str, int]:
                counts: dict[str, int] = {}
                for v in report.get("violations", []):
                    if v.get("severity") == "error":
                        counts[v.get("type", "?")] = counts.get(v.get("type", "?"), 0) + 1
                return counts
            one, many = by_type(single), by_type(app.cli.drc(out, schematic_parity=False))
            new = {k: n for k, n in many.items() if n > one.get(k, 0) * rows * cols}
            result["drc"] = {"panel_errors": many, "board_errors": one,
                             "new_in_panel": new}
            if new.get("courtyards_overlap"):
                warnings.append("courtyards overlap between copies: parts hang over the "
                                "board edge; raise spacing_mm or rotate/alternate the boards")
        if warnings:
            result["warnings"] = warnings
        return result

    @app.tool("edit", title="Apply a fab's design rules")
    def prj_fab_rules(
            project: Annotated[str, Field(description="Project (.kicad_pro or folder)")],
            fab: Annotated[Literal[tuple(fabrules.PRESETS)], Field(  # type: ignore[valid-type]
                description="Fab whose published standard-service limits to use")],
            layers: Annotated[int | None, Field(
                description="Copper layers; default from the board (2 without one)")] = None,
            ) -> dict[str, Any]:
        """Make DRC check against what a fab can build: minimum track, clearance, via,
        hole, annular ring, hole spacing, edge clearance and silkscreen text go into the
        project's board constraints, the rest into <project>.kicad_dru as 'fab: …' rules
        (your own rules there are kept). The rules file is test-loaded in KiCad first.
        Needs the board and project closed in KiCad. Run pcb_drc afterwards."""
        prj = find_project(project)
        if layers is None:
            layers = len(BoardFile.load(prj.board).copper_layers()) if prj.board.exists() else 2
        lim = fabrules.limits(fab, layers)
        out = fabrules.apply(app.cli, prj.pro, lim, fab)
        warn = fabrules.netclass_warnings(prj.settings(), lim)
        return {"fab": fab, "layers": layers, "source": lim.source, **out,
                **({"warnings": warn} if warn else {}),
                "note": "minimums of the standard service; tighter values often cost extra"}

    @app.tool(idempotent=False, read_only=False, title="Make a fabrication package")
    def fab_package(
            output: Annotated[str, Field(description="Output folder (created)")],
            board: Annotated[str | None, Field(
                description=".kicad_pcb or project; omit for the board open in KiCad")] = None,
            fab: Annotated[Fab, Field(description="Format the files for this fab")] = "generic",
            assembly: Annotated[bool, Field(
                description="Also a BOM and a placement (CPL) file for assembly")] = False,
            force: Annotated[bool, Field(description="Package even with DRC errors")] = False,
            ) -> dict[str, Any]:
        """Run DRC, then export Gerbers and drill files (with map) into one zip ready to
        upload; with assembly, also the BOM and placement file in the fab's columns
        (JLCPCB: Comment/Designator/Footprint/JLCPCB Part #, and Designator/Mid X/Mid
        Y/Layer/Rotation). Refuses on DRC errors unless force."""
        out = Path(output).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        src = resolve_board(app.ipc, board)
        name = src.path.stem
        sch = src.path.with_suffix(".kicad_sch")
        result: dict[str, Any] = {"fab": fab, **src.describe()}
        warnings: list[str] = list(result.pop("warnings", []))
        with board_file_for_cli(app.ipc, src) as path:
            report = app.cli.drc(path, schematic_parity=sch.exists())
            errs = [v for v in report.get("violations", []) if v.get("severity") == "error"]
            unrouted = len(report.get("unconnected_items", []))
            parity = len(report.get("schematic_parity", []))
            result["drc"] = {"errors": len(errs), "unconnected": unrouted,
                             "schematic_parity": parity,
                             "warnings": sum(1 for v in report.get("violations", [])
                                             if v.get("severity") == "warning")}
            if (errs or unrouted) and not force:
                kinds: dict[str, int] = {}
                for v in errs:
                    kinds[v.get("type", "?")] = kinds.get(v.get("type", "?"), 0) + 1
                raise errors.KicadError(
                    errors.VERIFY_FAILED, f"DRC: {len(errs)} errors, {unrouted} unconnected "
                    "items; nothing packaged", hint="fix them (pcb_drc lists them), or pass "
                    "force=true", by_type=kinds)
            copper = BoardFile.load(path).copper_layers()
            gerbers = out / "gerbers"
            gerbers.mkdir(exist_ok=True)
            for old in gerbers.iterdir():
                if old.is_file():
                    old.unlink()
            app.cli.export("pcb", "gerbers", path, gerbers, "--layers",
                           ",".join(copper + fabpack.FAB_LAYERS))
            app.cli.export("pcb", "drill", path, gerbers, "--generate-map",
                           "--map-format", "gerberx2", "--excellon-separate-th")
            files = sorted(f for f in gerbers.iterdir() if f.is_file())
            pos_text = None
            if assembly:
                with tempfile.TemporaryDirectory(prefix="kicad-mcp-pos-") as tmp:
                    pos_file = Path(tmp) / "pos.csv"
                    app.cli.export("pcb", "pos", path, pos_file, "--format", "csv",
                                   "--units", "mm", "--exclude-dnp")
                    pos_text = pos_file.read_text(encoding="utf-8")
        zipped = fabpack.zip_files(out / f"{name}-{fab}-gerbers.zip", files)
        result["zip"] = str(zipped)
        result["gerber_files"] = sorted(f.name for f in files)
        if assembly:
            if not sch.exists():
                raise errors.KicadError(errors.NOT_FOUND, f"no {sch.name} for the BOM")
            rows, skipped = fabpack.bom_rows(parse_netlist(app.cli.netlist(sch)))
            fitted = {r for row in rows for r in row["refs"]}
            pos = fabpack.read_pos(pos_text or "")
            if fab == "jlcpcb":
                bom, cpl = out / f"{name}-jlcpcb-bom.csv", out / f"{name}-jlcpcb-cpl.csv"
                paths.write_atomic(bom, fabpack.jlcpcb_bom(rows))
                paths.write_atomic(cpl, fabpack.jlcpcb_cpl(pos, fitted))
                missing = [",".join(r["refs"]) for r in rows if not r["lcsc"]]
                if missing:
                    warnings.append("no JLCPCB/LCSC part number (field LCSC or JLCPCB Part "
                                    "#) for: " + "; ".join(missing))
                warnings.append("check part rotations in JLCPCB's placement preview: their "
                                "zero orientation differs from KiCad's for some packages")
            else:
                bom, cpl = out / f"{name}-bom.csv", out / f"{name}-pos.csv"
                paths.write_atomic(bom, fabpack.generic_bom(rows))
                paths.write_atomic(cpl, pos_text or "")
            placed = {p["Ref"] for p in pos}
            not_placed = sorted(fitted - placed, key=fabpack._ref_key)
            if not_placed:
                warnings.append("in the BOM but not in the placement file (through-hole, "
                                "or missing on the board): " + ", ".join(not_placed))
            result.update({"bom": str(bom), "placement": str(cpl), "bom_lines": len(rows),
                           "parts": len(fitted),
                           **({"not_fitted": skipped} if skipped else {})})
        if warnings:
            result["warnings"] = warnings
        return result
