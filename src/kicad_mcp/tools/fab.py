"""fab_ tools: fabrication and mechanical exports via kicad-cli."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..services.sources import board_file_for_cli, resolve_board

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
