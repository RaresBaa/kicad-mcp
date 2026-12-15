"""pcb_autoroute: Freerouting on the open board, its result added as one KiCad commit."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..backends import router
from ..services import live
from ..services.live import commit, layer_id, verify
from ..units import nm_to_mm

BoardPath = Annotated[str | None, Field(
    description=".kicad_pcb or project open in KiCad; omit for the open board")]


def register(app) -> None:
    @app.tool("full", title="Autoroute with Freerouting", idempotent=False)
    def pcb_autoroute(board: BoardPath = None,
                      passes: Annotated[int, Field(ge=1, le=500,
                                                   description="Most routing passes")] = 20,
                      timeout_s: Annotated[int, Field(ge=10, le=3600)] = 600,
                      check: Annotated[bool, Field(
                          description="Run DRC afterwards and summarise it")] = True,
                      ) -> dict[str, Any]:
        """Route the open board with Freerouting. Existing tracks stay and count as
        routed; locked ones are never moved. The routed tracks and vias replace the
        board's tracks in one KiCad commit (one undo), as KiCad's own session import
        does; nothing is saved until pcb_save. Place every part first, and set net class
        widths and clearances: the router follows them. Run pcb_drc afterwards."""
        src = live.require_live(app, board)
        b = src.board
        from ..services.sources import board_file_for_cli
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-route-") as tmp:
            dsn, ses = Path(tmp) / "board.dsn", Path(tmp) / "board.ses"
            with board_file_for_cli(app.ipc, src) as path:
                router.export_dsn(path, dsn)
            layers = router.dsn_layers(dsn.read_text(encoding="utf-8", errors="replace"))
            stats = router.run_freerouting(dsn, ses, passes, timeout_s)
            session = router.parse_ses(ses.read_text(encoding="utf-8", errors="replace"))
        if not layers:
            raise errors.KicadError(errors.PARSE_FAILED, "no copper layers in the DSN file")
        index = {name: i for i, name in enumerate(layers)}

        from kipy.board_types import Track, Via
        from kipy.geometry import Vector2
        from kipy.proto.common.types import KiCadObjectType as K
        with app.ipc.mapped():
            nets = live.nets(b)
            lids = {name: layer_id(b, router.kicad_layer(i, len(layers)))
                    for name, i in index.items()}
            old = list(b.get_items([K.Value("KOT_PCB_TRACE"), K.Value("KOT_PCB_ARC"),
                                    K.Value("KOT_PCB_VIA")]))
        unknown = sorted({w.net for w in session.wires} - set(nets))
        new: list[Any] = []
        skipped: list[str] = []
        for w in session.wires:
            if w.net not in nets or w.layer not in lids:
                continue
            for a, c in zip(w.points, w.points[1:]):
                if a == c:
                    continue
                t = Track()
                t.start, t.end = Vector2.from_xy(*a), Vector2.from_xy(*c)
                t.width, t.layer, t.net = w.width_nm, lids[w.layer], nets[w.net]
                t.locked = w.fixed
                new.append(t)
        n_vias = 0
        for v in session.vias:
            if v.net not in nets:
                continue
            if v.layers and v.layers != (0, len(layers) - 1):
                skipped.append(f"blind/buried via on {v.net} at "
                               f"({nm_to_mm(v.at[0])}, {nm_to_mm(v.at[1])})")
                continue
            if not v.diameter_nm or not v.drill_nm:
                skipped.append(f"via {v.padstack!r} on {v.net}: size unknown")
                continue
            via = Via()
            via.position = Vector2.from_xy(*v.at)
            via.diameter, via.drill_diameter, via.net = v.diameter_nm, v.drill_nm, nets[v.net]
            via.locked = v.fixed
            new.append(via)
            n_vias += 1
        if not new and old:
            raise errors.KicadError(errors.VERIFY_FAILED, "Freerouting returned no tracks",
                                    hint="nothing was changed on the board")
        with commit(app, b, "autoroute"):
            if old:
                b.remove_items(old)
            made = b.create_items(new) if new else []
        verify(len(made) == len(new), "all routed tracks and vias")
        length = sum(((t.end.x - t.start.x) ** 2 + (t.end.y - t.start.y) ** 2) ** 0.5
                     for t in made if type(t).__name__ == "Track")
        out: dict[str, Any] = {
            **stats, "tracks": len(made) - n_vias, "vias": n_vias,
            "track_length_mm": round(nm_to_mm(round(length)), 1),
            "replaced_items": len(old), "seconds": round(time.monotonic() - started, 1)}
        if skipped:
            out["skipped"] = skipped
        if unknown:
            out["unknown_nets"] = unknown
        if check:
            with board_file_for_cli(app.ipc, src) as path:
                report = app.cli.drc(path, schematic_parity=False)
            by_type: dict[str, int] = {}
            for v in report.get("violations", []):
                if v.get("severity") == "error":
                    by_type[v.get("type", "?")] = by_type.get(v.get("type", "?"), 0) + 1
            out["drc"] = {"errors": by_type,
                          "unconnected": len(report.get("unconnected_items", []))}
            # KiCad's DSN export leaves copper text out, so the router can't avoid it.
            text = sum(1 for v in report.get("violations", []) if v.get("severity") == "error"
                       and any(str(i.get("description", "")).startswith("PCB text")
                               for i in v.get("items", [])))
            if text:
                out["note"] = (f"{text} DRC error(s) are tracks against text on a copper "
                               "layer, which the router does not see: move the text or "
                               "reroute those tracks")
        return {**out, **src.describe(), "saved": False, "undo_steps": 1}
