"""pcb_ tools (read side): live over IPC when the board is open, else from the file."""

from __future__ import annotations

import fnmatch
from typing import Annotated, Any

from pydantic import Field

from ..services.sources import board_file_for_cli, board_model, resolve_board

BoardPath = Annotated[str | None, Field(
    description=".kicad_pcb, project file or folder; omit for the board open in KiCad")]


def register(app) -> None:
    def load(board: str | None):
        src = resolve_board(app.ipc, board)
        return src, board_model(app.ipc, src)

    @app.tool(title="Board overview")
    def pcb_overview(board: BoardPath = None) -> dict[str, Any]:
        """Board size, copper layers, stackup, item counts and net count. Reads the
        live board from KiCad when it is open (including unsaved edits)."""
        src, b = load(board)
        return {**b.overview(), **src.describe()}

    @app.tool(title="List footprints")
    def pcb_list_footprints(board: BoardPath = None,
                            ref: Annotated[str | None, Field(description="Reference glob, e.g. 'C*'")] = None,
                            value: Annotated[str | None, Field(description="Value glob")] = None,
                            side: Annotated[str | None, Field(description="top or bottom")] = None,
                            ) -> dict[str, Any]:
        """Footprints with reference, value, library footprint, position (mm), rotation
        and side."""
        src, b = load(board)
        rows = []
        for fp in b.footprints():
            s = fp.summary()
            if ref and not fnmatch.fnmatchcase(fp.reference, ref):
                continue
            if value and not fnmatch.fnmatch(fp.value, value):
                continue
            if side and s["side"] != side:
                continue
            rows.append(s)
        return {"count": len(rows), "footprints": rows, **src.describe()}

    @app.tool(title="Get footprint")
    def pcb_get_footprint(ref: str, board: BoardPath = None) -> dict[str, Any]:
        """One footprint with all fields and its pads: number, board position (mm),
        size, drill, layers and net."""
        src, b = load(board)
        fp = b.footprint(ref)
        return {**fp.summary(), "fields": fp.fields, "uuid": fp.uuid, "pads": [
            {"number": p.number, "type": p.type, "shape": p.shape, "at": p.at, "size": p.size,
             **({"drill": p.drill} if p.drill else {}), "net": p.net,
             **({"pin_function": p.pin_function} if p.pin_function else {})} for p in fp.pads],
            **src.describe()}

    @app.tool(title="Board nets")
    def pcb_nets(board: BoardPath = None,
                 name: Annotated[str | None, Field(description="Net name glob")] = None,
                 ) -> dict[str, Any]:
        """Nets on the board with pad count, routed track length (mm), track widths and
        via count per net."""
        src, b = load(board)
        stats: dict[str, dict[str, Any]] = {}

        def entry(n: str) -> dict[str, Any]:
            return stats.setdefault(n, {"net": n, "pads": 0, "track_length_mm": 0.0,
                                        "widths_mm": set(), "vias": 0})
        for fp in b.footprints():
            for p in fp.pads:
                if p.net:
                    entry(p.net)["pads"] += 1
        for t in b.tracks():
            if t["net"]:
                e = entry(t["net"])
                e["track_length_mm"] += t["length"]
                e["widths_mm"].add(t["width"])
        for v in b.vias():
            if v["net"]:
                entry(v["net"])["vias"] += 1
        rows = []
        for e in sorted(stats.values(), key=lambda e: e["net"]):
            if name and not fnmatch.fnmatch(e["net"], name):
                continue
            if e["net"].startswith("unconnected-") and not name:
                continue
            rows.append({**e, "track_length_mm": round(e["track_length_mm"], 3),
                         "widths_mm": sorted(e["widths_mm"])})
        return {"count": len(rows), "nets": rows, **src.describe()}

    @app.tool(title="Board stackup")
    def pcb_stackup(board: BoardPath = None) -> dict[str, Any]:
        """Physical stackup: copper, dielectric (thickness, εr, loss tangent), mask and
        silk layers. Feeds the impedance and current calculators."""
        src, b = load(board)
        return {"thickness_mm": b.thickness(), "layers": b.stackup(), **src.describe()}

    @app.tool(title="Run DRC")
    def pcb_drc(board: BoardPath = None,
                schematic_parity: Annotated[bool, Field(
                    description="Also compare the board with the schematic")] = True,
                refill_zones: bool = False,
                severity: Annotated[str, Field(description="error, warning or all")] = "all",
                ) -> dict[str, Any]:
        """Design rules check with kicad-cli. For a board open in KiCad it runs on a
        copy of the live board, so unsaved edits are checked and the file is untouched.
        Violations are grouped by type, with positions (mm) and item UUIDs."""
        src = resolve_board(app.ipc, board)
        with board_file_for_cli(app.ipc, src) as path:
            report = app.cli.drc(path, schematic_parity=schematic_parity,
                                 refill_zones=refill_zones)
        return {**summarise_drc(report, severity), **src.describe()}


def summarise_drc(report: dict[str, Any], severity: str = "all") -> dict[str, Any]:
    def group(items: list[dict]) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for v in items:
            if severity != "all" and v.get("severity") != severity:
                continue
            g = groups.setdefault(v.get("type", "?"), {
                "type": v.get("type"), "severity": v.get("severity"),
                "description": v.get("description"), "count": 0, "items": []})
            g["count"] += 1
            if len(g["items"]) < 15:
                g["items"].append([{"description": i.get("description"),
                                    "pos_mm": [i["pos"]["x"], i["pos"]["y"]] if i.get("pos") else None,
                                    "uuid": i.get("uuid")} for i in v.get("items", [])])
        return sorted(groups.values(), key=lambda g: (g["severity"] != "error", -g["count"]))

    out = {
        "violations": group(report.get("violations", [])),
        "unconnected": group(report.get("unconnected_items", [])),
        "schematic_parity": group(report.get("schematic_parity", [])),
    }
    counts = {k: sum(g["count"] for g in v) for k, v in out.items()}
    errors_n = sum(g["count"] for v in out.values() for g in v if g["severity"] == "error")
    return {"counts": counts, "errors": errors_n, **out}

