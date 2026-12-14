"""sch_ tools (read side): overview, symbols, nets, ERC, exports."""

from __future__ import annotations

import fnmatch
import tempfile
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors, paths
from ..model.library import symbol_info
from ..model.netlist import parse_netlist
from ..model.project import find_project
from ..model.schematic import Schematic
from ..services.schedit import symbol_pins

SchPath = Annotated[str, Field(description="Root .kicad_sch, its .kicad_pro, or the project folder")]


def root_schematic(path: str) -> Path:
    p = Path(path).expanduser().resolve()
    if p.suffix == ".kicad_sch":
        if not p.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"{p} does not exist")
        return p
    sch = find_project(p).schematic
    if not sch.exists():
        raise errors.KicadError(errors.NOT_FOUND, f"project has no schematic {sch.name}")
    return sch


def _open_warning(sch: Schematic) -> list[str]:
    open_files = [s.file.name for s in sch.sheets if paths.open_in_editor(s.file)]
    if not open_files:
        return []
    return [f"open in KiCad: {', '.join(sorted(set(open_files)))}; unsaved edits there are "
            "not visible to file-based tools"]


def register(app) -> None:
    def netlist(sch_path: Path):
        return parse_netlist(app.cli.netlist(sch_path))

    @app.tool(title="Schematic overview")
    def sch_overview(schematic: SchPath) -> dict[str, Any]:
        """Hierarchy, symbol counts, and common problems: unannotated references,
        missing footprints or values, DNP parts."""
        sch = Schematic(root_schematic(schematic))
        out = sch.overview()
        if w := _open_warning(sch):
            out["warnings"] = w
        return out

    @app.tool(title="List schematic symbols")
    def sch_list_symbols(schematic: SchPath,
                         ref: Annotated[str | None, Field(description="Reference glob, e.g. 'R*' or 'U?'")] = None,
                         value: Annotated[str | None, Field(description="Value glob, e.g. '10k' or '*uF'")] = None,
                         lib_id: Annotated[str | None, Field(description="lib_id glob, e.g. 'Device:C*'")] = None,
                         include_power: bool = False,
                         fields: Annotated[bool, Field(description="Include all fields")] = False,
                         ) -> dict[str, Any]:
        """List placed symbols with reference, value, footprint, lib_id, position and
        flags. Multi-unit parts appear once per placed unit."""
        sch = Schematic(root_schematic(schematic))
        out = []
        for s in sch.symbols(include_power=include_power):
            if ref and not fnmatch.fnmatchcase(s.reference, ref):
                continue
            if value and not fnmatch.fnmatch(s.value, value):
                continue
            if lib_id and not fnmatch.fnmatch(s.lib_id, lib_id):
                continue
            d = s.summary()
            if fields:
                d["fields"] = s.fields
            out.append(d)
        rows = sorted(out, key=lambda d: _ref_key(d["ref"]))
        return {"count": len(rows), "symbols": rows}

    @app.tool(title="Get schematic symbol")
    def sch_get_symbol(schematic: SchPath, ref: str) -> dict[str, Any]:
        """One symbol in detail: all fields, every unit, and each pin with its name,
        electrical type, the net it is on (from KiCad's netlist) and, for placed units,
        its end point in mm and the direction it points away from the part (degrees,
        0 right, 90 up)."""
        root = root_schematic(schematic)
        sch = Schematic(root)
        units = sch.find_symbol(ref)
        if not units:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbol {ref}",
                                    hint="sch_list_symbols shows the references")
        first = units[0]
        pin_nets = netlist(root).pins_of(ref)
        pins = []
        sheet = next(s for s in sch.sheets if s.path == first.sheet_path)
        lib_sym = sch.lib_symbol(sheet.root, first.lib_id)
        if lib_sym is not None:
            placed = {}
            for u in units:
                sh = next(s for s in sch.sheets if s.path == u.sheet_path)
                node = next(n for n in sh.root.lists("symbol") if n.get("uuid") == u.uuid)
                for p in symbol_pins(node, lib_sym):
                    placed.setdefault(p.number, p)
            for p in symbol_info(lib_sym).pins:
                if p["body_style"] not in (0, 1) or any(x["number"] == p["number"] for x in pins):
                    continue
                pl = placed.get(p["number"])
                pins.append({**{k: p[k] for k in ("number", "name", "type", "unit")},
                             "net": pin_nets.get(p["number"]),
                             **({"at": [pl.x, pl.y], "points": pl.out} if pl else {})})
        return {**first.summary(), "fields": first.fields, "uuid": first.uuid,
                "units_placed": [{"unit": u.unit, "at": u.at, "sheet": u.sheet_path} for u in units],
                "pins": pins or [{"number": k, "net": v} for k, v in sorted(pin_nets.items())]}

    @app.tool(title="Find in the schematic")
    def sch_find(schematic: SchPath,
                 text: Annotated[str, Field(description="Text or glob, case-insensitive")],
                 ) -> dict[str, Any]:
        """Search references, field values, labels and text notes on every sheet;
        returns what matched, where (sheet and mm position)."""
        sch = Schematic(root_schematic(schematic))
        pat = text.lower() if any(c in text for c in "*?[") else f"*{text.lower()}*"
        hits = []
        for s in sch.symbols():
            for name, value in s.fields.items():
                shown = s.reference if name == "Reference" else value
                if shown and fnmatch.fnmatch(shown.lower(), pat):
                    hits.append({"kind": "field", "ref": s.reference, "field": name,
                                 "value": shown, "sheet": s.sheet_path, "at": s.at[:2]})
        for lab in sch.labels():
            if fnmatch.fnmatch(lab["text"].lower(), pat):
                hits.append({"kind": lab["kind"], "value": lab["text"], "sheet": lab["sheet"],
                             "at": lab["at"]})
        for sheet in sch.sheets:
            for kind in ("text", "text_box"):
                for node in sheet.root.lists(kind):
                    if fnmatch.fnmatch((node.value(0) or "").lower(), pat):
                        at = node.find("at") or node.find("start")
                        hits.append({"kind": kind, "value": node.value(0), "sheet": sheet.path,
                                     "at": at.nums()[:2] if at else None})
        return {"count": len(hits), "matches": hits[:200]}

    @app.tool(title="Schematic nets")
    def sch_nets(schematic: SchPath,
                 name: Annotated[str | None, Field(description="Net name glob, e.g. '/SDA' or '*GND*'")] = None,
                 include_unconnected: bool = False) -> dict[str, Any]:
        """Nets from KiCad's own netlist (authoritative connectivity), with the pins on
        each net as REF.PIN."""
        nl = netlist(root_schematic(schematic))
        out = []
        for net in nl.nets.values():
            if name and not fnmatch.fnmatch(net.name, name):
                continue
            if not include_unconnected and net.name.startswith("unconnected-"):
                continue
            out.append(nl.net_summary(net))
        return {"count": len(out), "nets": out}

    @app.tool(title="Pin net")
    def sch_pin_net(schematic: SchPath,
                    pin: Annotated[str, Field(description="REF.PIN, e.g. U3.7")]) -> dict[str, Any]:
        """Which net a pin is on, and the other pins on that net."""
        if "." not in pin:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "use REF.PIN, e.g. U3.7")
        ref, num = pin.rsplit(".", 1)
        net = netlist(root_schematic(schematic)).pin_net(ref, num)
        if net is None:
            raise errors.KicadError(errors.NOT_FOUND, f"{pin} is not in the netlist")
        return {"pin": pin, "net": net.name,
                "connected_to": [f"{n.ref}.{n.pin}" for n in net.nodes
                                 if (n.ref, n.pin) != (ref, num)]}

    @app.tool(title="Run ERC")
    def sch_erc(schematic: SchPath,
                severity: Annotated[str, Field(description="error, warning or all")] = "all",
                ) -> dict[str, Any]:
        """Electrical rules check with kicad-cli, on the saved files. Violations are
        grouped by type with positions in mm."""
        sch = root_schematic(schematic)
        report = app.cli.erc(sch)
        groups: dict[str, dict[str, Any]] = {}
        for sheet in report.get("sheets", []):
            for v in sheet.get("violations", []):
                if severity != "all" and v.get("severity") != severity:
                    continue
                g = groups.setdefault(v.get("type", "?"), {
                    "type": v.get("type"), "severity": v.get("severity"),
                    "description": v.get("description"), "count": 0, "items": []})
                g["count"] += 1
                if len(g["items"]) < 20:
                    g["items"].append({"sheet": sheet.get("path"), "items": [
                        {"description": i.get("description"), "pos_mm": _pos(i)}
                        for i in v.get("items", [])]})
        counts = {"error": 0, "warning": 0}
        for g in groups.values():
            counts[g["severity"]] = counts.get(g["severity"], 0) + g["count"]
        return {"schematic": str(sch), "counts": counts,
                "violations": sorted(groups.values(), key=lambda g: (g["severity"] != "error", -g["count"])),
                "warnings": _open_warning(Schematic(sch))}

    @app.tool(title="Export schematic", idempotent=True)
    def sch_export(schematic: SchPath,
                   format: Annotated[str, Field(description="pdf, svg, dxf, netlist, bom or python-bom")],
                   output: Annotated[str, Field(description="Output file (pdf, netlist, bom) or folder (svg, dxf)")],
                   netlist_format: Annotated[str, Field(
                       description="For netlist: kicadsexpr, kicadxml, cadstar, orcadpcb2, spice, "
                                   "spicemodel, pads, allegro")] = "kicadsexpr",
                   ) -> dict[str, Any]:
        """Export the schematic with kicad-cli; checks that the output exists."""
        sch = root_schematic(schematic)
        out = Path(output).expanduser().resolve()
        extra: list[str] = []
        if format == "netlist":
            extra = ["--format", netlist_format]
        elif format in ("svg", "dxf"):
            out.mkdir(parents=True, exist_ok=True)
        elif format not in ("pdf", "bom", "python-bom"):
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown format {format}")
        files = app.cli.export("sch", format, sch, out, *extra)
        return {"files": [str(f) for f in files]}

    @app.tool(title="Bill of materials")
    def sch_bom(schematic: SchPath,
                group: Annotated[bool, Field(description="Group identical parts (value+footprint+fields)")] = True,
                fields: Annotated[list[str] | None, Field(
                    description="Extra fields to include, e.g. ['MPN', 'LCSC']")] = None,
                include_dnp: bool = False) -> dict[str, Any]:
        """Structured BOM from the netlist: references, value, footprint and fields."""
        nl = netlist(root_schematic(schematic))
        extra = fields or []
        rows: dict[tuple, dict[str, Any]] = {}
        for c in sorted(nl.components.values(), key=lambda c: _ref_key(c.ref)):
            if c.dnp and not include_dnp:
                continue
            vals = tuple(c.fields.get(f, "") for f in extra)
            key = (c.value, c.footprint, vals) if group else (c.ref,)
            row = rows.setdefault(key, {"refs": [], "value": c.value, "footprint": c.footprint,
                                        **dict(zip(extra, vals)), **({"dnp": True} if c.dnp else {})})
            row["refs"].append(c.ref)
        out = list(rows.values())
        for r in out:
            r["qty"] = len(r["refs"])
        return {"lines": len(out), "parts": sum(r["qty"] for r in out), "rows": out}


def _pos(item: dict) -> list[float] | None:
    p = item.get("pos")
    return [round(p["x"], 4), round(p["y"], 4)] if p else None


def _ref_key(ref: str) -> tuple:
    import re
    m = re.match(r"([^\d]*)(\d*)(.*)", ref)
    prefix, num, rest = m.groups() if m else (ref, "", "")
    return (prefix, int(num) if num else -1, rest)
