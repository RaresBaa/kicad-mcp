"""sch_simulate: SPICE simulation of a schematic with ngspice."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors
from ..model.schematic import Schematic
from ..server import Image
from ..services import simulate as sim
from ..services.render import rasterise
from .schematic import SchPath, _open_warning, root_schematic

Num = str | float
_X_NAME = {"tran": ("time", "s"), "ac": ("frequency", "Hz")}


def _project_settings(sch: Path) -> dict[str, Any]:
    try:
        pro = json.loads(sch.with_suffix(".kicad_pro").read_text())
    except (OSError, ValueError):
        return {}
    return pro.get("schematic", {}).get("ngspice", {}) or pro.get("ngspice", {}) or {}


def register(app) -> None:
    @app.tool(title="Simulate schematic (ngspice)")
    def sch_simulate(
            schematic: SchPath,
            analysis: Annotated[Literal["op", "tran", "ac", "dc"] | None, Field(
                description="op (DC operating point), tran, ac or dc sweep. Omit to run the "
                            "schematic's own simulation directive (op if it has none)")] = None,
            start: Annotated[Num | None, Field(
                description="tran: time when saving starts (s); ac: first frequency (Hz, "
                            "default 1); dc: first source value")] = None,
            stop: Annotated[Num | None, Field(
                description="tran: end time (s), required; ac: last frequency (Hz, default "
                            "1Meg); dc: last source value")] = None,
            step: Annotated[Num | None, Field(
                description="tran: time step (s, default stop/1000); dc: sweep step")] = None,
            source: Annotated[str | None, Field(
                description="dc: the independent source to sweep, e.g. V1")] = None,
            points_per_decade: Annotated[int, Field(ge=1, le=1000, description="ac")] = 20,
            probes: Annotated[list[str] | None, Field(
                description="Signals to report: net names ('/out', 'VOUT' or 'V(VOUT)'), "
                            "differential 'V(a,b)', or device currents 'I(R1)', 'Ic(Q1)'. "
                            "Default: the traces saved in KiCad's simulator, else named nets")] = None,
            skip: Annotated[list[str] | None, Field(
                description="References (globs) to leave out of this run, e.g. parts without "
                            "a SPICE model such as connectors")] = None,
            points: Annotated[int, Field(
                ge=0, le=500, description="Samples per trace in the result (the plot uses all)")] = 20,
            plot: bool = True) -> Any:
        """Simulate the saved schematic with ngspice. KiCad exports the SPICE netlist with
        the models set in its Simulation Model dialog (Sim.* fields); parts without a
        model are listed, never guessed. Values are SI units (V, A, s, Hz); numbers
        may use SPICE suffixes as strings ('10m', '1Meg'; 'M' is milli). op returns every
        node voltage and source current; tran/ac/dc return per-probe statistics (ac:
        gain in dB, phase in degrees, -3 dB and unity-gain frequencies), sampled values
        and a plot."""
        sch = root_schematic(schematic)
        settings = _project_settings(sch)
        model = Schematic(sch)
        refs = {s.reference for s in model.symbols()}
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
            out = Path(tmp) / "circuit.cir"
            try:
                app.cli.run("sch", "export", "netlist", "--format", "spice", "-o", str(out),
                            str(sch))
            except errors.KicadError as e:
                if "simulation model" in str(e.details.get("output", "")):
                    e.hint = ("KiCad could not load a part's simulation model: check its "
                              "Sim.Library file and model name in the Simulation Model dialog")
                raise
            text = out.read_text(errors="replace")
        deck = sim.parse_deck(text, refs, skip)
        warnings = _open_warning(model)
        if deck.unmodelled:
            raise errors.KicadError(
                errors.NO_SIM_MODEL, f"{len(deck.unmodelled)} part(s) have no SPICE model",
                hint="Give them a model in KiCad's Simulation Model dialog, set 'Exclude from "
                     "simulation' on them, or pass skip=[...] to leave them out of this run",
                parts=deck.unmodelled)
        if bad := sim.unsafe_includes(deck.includes):
            raise errors.KicadError(
                errors.INVALID_ARGUMENT, "a model file has a .control block, which can run "
                "commands; it is not simulated", hint="Remove the .control section from the "
                "model file if you trust it", files=bad)

        tabs = sim.workbook(sch.parent, settings.get("workbook_filename", ""))
        if analysis is None:
            if deck.analyses:
                analysis, command = sim.directive(deck.analyses[0], deck)
                origin = "schematic"
                if len(deck.analyses) > 1:
                    warnings.append(f"the schematic has {len(deck.analyses)} analysis "
                                    f"directives; ran the first ({deck.analyses[0]})")
            elif tab := next((t for t in tabs if t[0] in sim.ANALYSES and t[1]), None):
                analysis, command = sim.directive(tab[1], deck)
                origin = "simulator workbook"
            else:
                analysis, command, origin = "op", "op", "default"
        else:
            command = sim.control_command(analysis, start, stop, step, source,
                                          points_per_decade, deck)
            origin = "arguments"
        warnings += sim.suffix_warning({"start": start, "stop": stop, "step": step})
        if deck.dropped_control:
            warnings.append("the schematic's .control blocks were not run")
        if analysis == "ac" and not sim.has_ac_source(deck):
            warnings.append("no source has an AC magnitude (set 'AC 1' on the input source); "
                            "every AC result is 0")

        saved: list[str] = []
        if probes is None and analysis != "op":
            saved = next((t[2] for t in tabs if t[0] == analysis), [])
        saves, current_vectors = sim.probe_saves(probes or [], deck)
        for q in saved:
            try:
                more_saves, vecs = sim.probe_saves([q], deck)
            except errors.KicadError:
                continue
            saves += more_saves
            current_vectors.update(vecs)
        mode = settings.get("model_mode", 4)
        result = sim.run(sim.build(deck, command, saves, "out.raw"), sim.COMPAT.get(mode),
                         app.config.cli_timeout_s, deck.has_meas, sch.parent)
        if not result.plots:
            raise errors.KicadError(errors.PARSE_FAILED, "ngspice wrote no results")
        p = result.plots[-1]
        cols = {n.lower(): c for n, c in zip(p.names, p.columns)}

        res: dict[str, Any] = {"schematic": str(sch), "analysis": command, "from": origin}
        if deck.skipped:
            res["skipped"] = deck.skipped
        if deck.includes:
            res["model_files"] = [str(i) for i in deck.includes]
        if result.measurements:
            res["measurements"] = result.measurements
        if result.messages:
            res["ngspice_messages"] = result.messages

        if analysis == "op":
            volts, amps = {}, {}
            for n, c in zip(p.names, p.columns):
                if not sim.top_level(n, deck):
                    continue
                label = sim.display(n, deck)
                (amps if sim.unit_of(n) == "A" else volts)[label] = sim._sig(c[0].real if p.complex else c[0])
            res["node_voltages"] = dict(sorted(volts.items()))
            res["currents"] = dict(sorted(amps.items()))
            res["note"] = ("source currents flow into the + terminal (a supply delivering "
                           "power reads negative)")
            if probes:
                res["probes"] = {lab: sim._sig(vals[0].real if p.complex else vals[0])
                                 for lab, _, vals in (sim.resolve_probe(q, cols, current_vectors, deck)
                                                      for q in probes)}
            res["warnings"] = warnings
            return res

        if analysis == "dc":
            source = command.split()[1]
        xs = [x.real for x in p.columns[0]]
        more: list[str] = []
        traces = []
        if probes:
            traces = [sim.resolve_probe(q, cols, current_vectors, deck) for q in probes]
        elif saved:
            traces, missing = sim.resolve_saved(saved, cols, current_vectors, deck)
            if missing:
                warnings.append(f"signals plotted in KiCad's simulator not reported: "
                                f"{', '.join(missing)}")
        if not traces:
            nets, more = sim.default_probes(cols, deck)
            traces = [sim.resolve_probe(n, cols, current_vectors, deck) for n in nets]
        if not traces:
            raise errors.KicadError(errors.NOT_FOUND, "no signals to report")
        x_name, x_unit = _X_NAME.get(analysis, (f"{source or 'source'} value",
                                               "A" if (source or "v")[0].lower() == "i" else "V"))
        res["x"] = {"name": x_name, "unit": x_unit, "from": sim._sig(xs[0]),
                    "to": sim._sig(xs[-1]), "points": len(xs)}
        out_traces = []
        for label, unit, ys in traces:
            t: dict[str, Any] = {"name": label, "unit": unit}
            if analysis == "ac":
                zs = [complex(y) for y in ys]
                t["unit"] = "dB, degrees"
                t["stats"] = sim.ac_stats(xs, zs)
                mags = [sim.db(z) for z in zs]
                phase = sim.unwrap(zs)
                t["samples"] = [[f, sim._sig(m), sim._sig(ph)] for (f, m), (_, ph) in
                                zip(sim.sample(xs, mags, points, True),
                                    sim.sample(xs, phase, points, True))]
                t["sample_columns"] = ["Hz", "dB", "degrees"]
            else:
                ys = [y.real if isinstance(y, complex) else y for y in ys]
                if analysis == "tran":
                    t["stats"] = sim.tran_stats(xs, ys)
                    t["samples"] = sim.envelope(xs, ys, points)
                    t["sample_columns"] = ["window start (s)", "min", "max"]
                else:
                    t["stats"] = sim.dc_stats(xs, ys)
                    t["samples"] = sim.sample(xs, ys, points, False)
            out_traces.append(t)
        res["traces"] = out_traces
        if more:
            res["other_nets"] = more
        res["warnings"] = warnings
        if not plot:
            return res

        if analysis == "ac":
            series = [(label, xs, [complex(y) for y in ys]) for label, _, ys in traces]
            panels = [
                {"label": "gain (dB)", "unit": "", "series": [(n, x, [sim.db(z) for z in zs]) for n, x, zs in series]},
                {"label": "phase (°)", "unit": "", "series": [(n, x, sim.unwrap(zs)) for n, x, zs in series]},
            ]
        else:
            panels = []
            for unit, name in (("V", "voltage"), ("A", "current")):
                ss = [(label, xs, [y.real if isinstance(y, complex) else y for y in ys])
                      for label, u, ys in traces if u == unit]
                if ss:
                    panels.append({"label": f"{name} ({unit})", "unit": unit, "series": ss})
        svg = sim.plot_svg(f"{sch.stem}: {command}", f"{x_name} ({x_unit})", x_unit,
                           analysis == "ac", panels)
        return [Image(data=rasterise(svg, app.config.rsvg_convert), format="png"), res]
