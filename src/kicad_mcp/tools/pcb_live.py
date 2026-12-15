"""pcb_ tools that work on the board open in the PCB editor: items, selection, view,
placement, routing, copper, outline and text, save and undo.

Each edit is one KiCad commit (one undo step) and is read back afterwards; a
mismatch raises verify_failed. For a board no KiCad has open, pcb_move (without
flipping), pcb_lock and pcb_delete edit the file instead; that has no undo.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors, paths
from ..services import live
from ..services.boardedit import BoardEdit, anchor, is_locked
from ..services.live import commit, layer_id, layer_name, summary, verify, vec, xy
from ..model.board_file import BoardFile
from ..services.sources import resolve_board
from ..units import mm_to_nm, nm_to_mm

BoardPath = Annotated[str | None, Field(
    description=".kicad_pcb or project open in KiCad; omit for the open board")]
Point = Annotated[list[float], Field(min_length=2, max_length=2, description="[x, y] in mm")]
Refs = Annotated[list[str], Field(description="Footprint references, e.g. ['C1', 'C2']")]
Uuids = Annotated[list[str] | None, Field(description="Item UUIDs")]

TYPES = {
    "footprint": "KOT_PCB_FOOTPRINT", "track": "KOT_PCB_TRACE", "arc": "KOT_PCB_ARC",
    "via": "KOT_PCB_VIA", "zone": "KOT_PCB_ZONE", "shape": "KOT_PCB_SHAPE",
    "text": "KOT_PCB_TEXT", "pad": "KOT_PCB_PAD", "dimension": "KOT_PCB_DIMENSION",
    "group": "KOT_PCB_GROUP", "marker": "KOT_PCB_MARKER",
}
ItemType = Literal["footprint", "track", "arc", "via", "zone", "shape", "text", "pad",
                   "dimension", "group", "marker"]


def _types(names: list[str]) -> list[int]:
    from kipy.proto.common.types import KiCadObjectType
    return [KiCadObjectType.Value(TYPES[n]) for n in names]


def _kind(item: Any) -> str:
    """The pcb_items type name of an item."""
    name = type(item).__name__
    return {"FootprintInstance": "footprint", "Track": "track", "ArcTrack": "arc",
            "Via": "via", "Zone": "zone", "BoardText": "text", "BoardTextBox": "text",
            "Pad": "pad", "Group": "group"}.get(
        name, "dimension" if "Dimension" in name else "shape" if name.startswith("Board")
        else name.lower())


def _file_ref(node: Any) -> str:
    from ..services.boardedit import reference
    return reference(node) if node.head == "footprint" else ""


def _side(fp: Any) -> str:
    return "bottom" if layer_name(fp.layer).startswith("B.") else "top"


def register(app) -> None:
    def board_of(board: str | None):
        src = live.require_live(app, board)
        return src, src.board

    def file_target(board: str | None):
        """The BoardSource when a board path is given that no KiCad has open, else None."""
        if board is None:
            return None
        src = resolve_board(app.ipc, board)
        return None if src.live else src

    def file_done(src, ed: BoardEdit, refs: list[str], **extra: Any) -> dict[str, Any]:
        ed.save()
        model = BoardFile.load(src.path)
        out: dict[str, Any] = dict(extra)
        if refs:
            out["items"] = [model.footprint(r).summary() for r in refs]
        return {**out, **src.describe(), "saved": True, "undo_steps": 0,
                "note": "no KiCad has this board open, so the file was edited (no undo)"}

    def done(src, items: list[Any] | None = None, **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = dict(extra)
        if items is not None:
            out["items"] = [summary(i) for i in items]
        out.setdefault("undo_steps", 1)
        return {**out, **src.describe(), "saved": False}

    # --- reading --------------------------------------------------------------------

    @app.tool(title="Board items")
    def pcb_items(board: BoardPath = None,
                  uuids: Uuids = None,
                  types: Annotated[list[ItemType] | None, Field(
                      description="Item types; default tracks, arcs, vias, zones, shapes, text")] = None,
                  net: str | None = None,
                  layer: Annotated[str | None, Field(description="e.g. F.Cu, Edge.Cuts")] = None,
                  region: Annotated[list[float] | None, Field(
                      min_length=4, max_length=4,
                      description="[x1, y1, x2, y2] mm: items whose bounding box touches it")] = None,
                  at: Annotated[Point | None, Field(
                      description="Only items under this point (hit test)")] = None,
                  tolerance: Annotated[float, Field(description="Hit-test tolerance, mm")] = 0.05,
                  limit: int = 200) -> dict[str, Any]:
        """Items on the live board with UUIDs and geometry (mm): tracks, vias, zones,
        graphics, text, footprints, pads. UUIDs feed pcb_delete, pcb_lock,
        pcb_set_track_width and pcb_select. Needs the board open in KiCad."""
        src, b = board_of(board)
        with app.ipc.mapped():
            if uuids:
                items = live.items_by_id(b, uuids)
            elif net:
                items = list(b.get_items_by_net(
                    live.net(b, net), _types(types) if types else None))
            else:
                items = list(b.get_items(_types(types or
                                                ["track", "arc", "via", "zone", "shape", "text"])))
            from kipy.board_types import to_concrete_board_shape
            items = [to_concrete_board_shape(i) if type(i).__name__ == "BoardShape" else i
                     for i in items]
            if types and (uuids or net):
                items = [i for i in items if _kind(i) in types]
            if layer:
                lid = layer_id(b, layer)
                items = [i for i in items if getattr(i, "layer", None) == lid
                         or lid in list(getattr(i, "layers", []) or [])]
            if (region or at) and items:
                boxes = b.get_item_bounding_box(items)
                boxes = boxes if isinstance(boxes, list) else [boxes]
                if region:
                    x1, y1, x2, y2 = (mm_to_nm(v) for v in region)
                    x1, x2, y1, y2 = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
                else:
                    tol = mm_to_nm(tolerance)
                    px, py = mm_to_nm(at[0]), mm_to_nm(at[1])
                    x1, x2, y1, y2 = px - tol, px + tol, py - tol, py + tol
                keep = []
                for item, box in zip(items, boxes, strict=True):
                    if box is None:
                        continue
                    bx, by = box.pos.x, box.pos.y
                    if bx <= x2 and bx + box.size.x >= x1 and by <= y2 and by + box.size.y >= y1:
                        keep.append(item)
                items = keep
                if at:
                    point = vec(at)
                    items = [i for i in items if b.hit_test(i, point, mm_to_nm(tolerance))]
        rows = [summary(i) for i in items]
        return {"count": len(rows), "items": rows[:limit],
                **({"truncated": True} if len(rows) > limit else {}), **src.describe()}

    @app.tool(title="Selection in KiCad")
    def pcb_selection(board: BoardPath = None) -> dict[str, Any]:
        """What the user has selected in the PCB editor, with UUIDs and geometry. Use it
        when the user says 'this', 'these' or 'the selected part'."""
        src, b = board_of(board)
        with app.ipc.mapped():
            items = list(b.get_selection())
        rows = [summary(i) for i in items]
        return {"count": len(rows), "items": rows,
                "refs": [r["ref"] for r in rows if r.get("type") == "footprint"],
                **src.describe()}

    # --- view (changes the editor, not the design) -----------------------------------

    @app.tool(title="Select items in KiCad", read_only=False)
    def pcb_select(board: BoardPath = None,
                   refs: Annotated[list[str] | None, Field(description="Footprint references")] = None,
                   uuids: Uuids = None,
                   add: Annotated[bool, Field(description="Keep the current selection")] = False,
                   zoom: Annotated[bool, Field(description="Zoom the view to the selection")] = True,
                   ) -> dict[str, Any]:
        """Select items in the PCB editor to point the user at them (and optionally zoom
        there). With no refs or uuids it clears the selection. Changes only the view."""
        src, b = board_of(board)
        with app.ipc.mapped():
            items = list(live.footprints(b, refs).values()) if refs else []
            if uuids:
                items += live.items_by_id(b, uuids)
            if not add:
                b.clear_selection()
            if items:
                b.add_to_selection(items)
                if zoom:
                    app.ipc.call(lambda k: k.run_action("common.Control.zoomFitSelection"))
            count = len(b.get_selection())
        return {"selected": count, **src.describe()}

    @app.tool(title="Set the PCB editor view", read_only=False)
    def pcb_view(board: BoardPath = None,
                 visible_layers: Annotated[list[str] | None, Field(
                     description="Layers to show; all others are hidden")] = None,
                 active_layer: str | None = None,
                 zoom: Annotated[Literal["fit", "objects", "selection"] | None, Field(
                     description="fit: the page, objects: everything drawn")] = None,
                 ) -> dict[str, Any]:
        """Show or hide layers, pick the active layer and zoom in the PCB editor. Changes
        only the view. Returns the visible and active layers."""
        src, b = board_of(board)
        with app.ipc.mapped():
            if visible_layers is not None:
                b.set_visible_layers([layer_id(b, n) for n in visible_layers])
            if active_layer:
                b.set_active_layer(layer_id(b, active_layer))
            if zoom:
                action = {"fit": "zoomFitScreen", "objects": "zoomFitObjects",
                          "selection": "zoomFitSelection"}[zoom]
                app.ipc.call(lambda k: k.run_action(f"common.Control.{action}"))
            return {"visible_layers": [layer_name(x) for x in b.get_visible_layers()],
                    "active_layer": layer_name(b.get_active_layer()), **src.describe()}

    # --- markers --------------------------------------------------------------------------
    # KiCad 10 cannot list markers over the API, so the ones added here are remembered
    # per board to be cleared later. Markers are never saved to the file. Injecting
    # leaves the client's commit open in KiCad unless it runs inside one we push.
    marked: dict[str, list[str]] = {}

    def clear_markers(src, b) -> int:
        from kipy.board_types import KIID
        ids = marked.pop(str(src.path), [])
        for i in ids:
            k = KIID()
            k.value = i
            try:
                b.remove_items_by_id([k])
            except Exception:  # noqa: BLE001 - already cleared, e.g. by a DRC run in KiCad
                pass
        return len(ids)

    def add_marker(src, b, at: list[float], message: str, severity: str,
                   uuids: list[str]) -> str:
        from kipy.board_types import KIID
        from kipy.proto.board import board_commands_pb2 as bc
        req = bc.InjectDrcError()
        req.board.CopyFrom(b._doc)
        req.severity = {"error": bc.DRS_ERROR, "warning": bc.DRS_WARNING}.get(
            severity, bc.DRS_INFO)
        req.message = message
        req.position.x_nm, req.position.y_nm = mm_to_nm(at[0]), mm_to_nm(at[1])
        for u in uuids:
            k = KIID()
            k.value = u
            req.items.append(k)
        with app.ipc.mapped():
            marker = b._kicad.send(req, bc.InjectDrcErrorResponse).marker.value
        marked.setdefault(str(src.path), []).append(marker)
        return marker

    @app.tool(title="Mark spots on the board", read_only=False)
    def pcb_mark(markers: Annotated[list[dict[str, Any]] | None, Field(
                     description="[{at: [x, y], message, severity: error|warning|info, "
                                 "uuids: [...]}]")] = None,
                 clear: Annotated[bool, Field(
                     description="First remove the markers added earlier")] = False,
                 board: BoardPath = None) -> dict[str, Any]:
        """Show review notes to the user as DRC markers in the PCB editor (listed in its
        DRC window, items highlighted when selected). Not saved to the file."""
        src, b = board_of(board)
        for m in markers or []:
            at = m.get("at")
            if not (isinstance(at, list) and len(at) == 2) or not m.get("message"):
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        "each marker needs at: [x, y] and message")
        cleared = clear_markers(src, b) if clear else 0
        ids = []
        if markers:
            with commit(app, b, "markers"):
                ids = [add_marker(src, b, m["at"], str(m["message"]),
                                  m.get("severity", "warning"), list(m.get("uuids") or []))
                       for m in markers]
        return {"added": len(ids), "cleared": cleared, "markers": ids, **src.describe()}

    @app.tool(title="Show DRC results in KiCad", read_only=False)
    def pcb_drc_show(board: BoardPath = None,
                     severity: Literal["error", "warning", "all"] = "all",
                     schematic_parity: bool = True) -> dict[str, Any]:
        """Run DRC on the live board (unsaved edits included) and put a marker on every
        violation and unconnected item, replacing the markers from the last call."""
        from ..services.sources import board_file_for_cli
        src, b = board_of(board)
        with board_file_for_cli(app.ipc, src) as path:
            report = app.cli.drc(path, schematic_parity=schematic_parity)
        cleared = clear_markers(src, b)
        counts: dict[str, int] = {}
        with commit(app, b, "DRC markers"):
            for v in report.get("violations", []) + report.get("unconnected_items", []):
                if severity != "all" and v.get("severity") != severity:
                    continue
                items = v.get("items", [])
                pos = next((i["pos"] for i in items if i.get("pos")), None)
                if pos is None:
                    continue
                add_marker(src, b, [pos["x"], pos["y"]],
                           f"{v.get('type')}: {v.get('description')}",
                           v.get("severity", "warning"),
                           [i["uuid"] for i in items if i.get("uuid")])
                counts[v.get("type", "?")] = counts.get(v.get("type", "?"), 0) + 1
        return {"marked": sum(counts.values()), "by_type": counts, "cleared": cleared,
                **src.describe()}

    # --- placement -------------------------------------------------------------------

    def place(src, b, targets: dict[str, tuple[Any, list[float] | None, float | None]],
              side: str | None, force: bool, message: str) -> dict[str, Any]:
        """Move footprints: targets maps ref -> (footprint, [x, y] or None, rotation or None)."""
        fps = [t[0] for t in targets.values()]
        locked = [r for r, t in targets.items() if t[0].locked]
        if locked and not force:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{', '.join(locked)} locked",
                                    hint="pass force=true to move locked footprints, or unlock "
                                         "them with pcb_lock")
        steps = 0
        with app.ipc.mapped():
            if side:
                flip = [fp for fp in fps if _side(fp) != side]
                if flip:
                    b.flip_items(flip)
                    steps += 1
                    fresh = {f.id.value: f for f in b.get_items_by_id([f.id for f in fps])}
                    targets = {r: (fresh[t[0].id.value], t[1], t[2]) for r, t in targets.items()}
        with commit(app, b, message):
            for fp, pos, rot in targets.values():
                if pos is not None:
                    fp.position = vec(pos)
                if rot is not None:
                    fp.orientation = live.angle(rot)
            b.update_items([t[0] for t in targets.values()])
        steps += 1
        with app.ipc.mapped():
            after = {f.id.value: f for f in b.get_items_by_id([t[0].id for t in targets.values()])}
        for ref, (fp, pos, rot) in targets.items():
            got = after[fp.id.value]
            if pos is not None:
                verify(live.same_point(got.position, vec(pos)), f"{ref} position")
            if rot is not None:
                verify(live.same_angle(got.orientation.degrees, rot), f"{ref} rotation")
            if side:
                verify(_side(got) == side, f"{ref} side")
        return done(src, list(after.values()), undo_steps=steps)

    @app.tool("edit", title="Move footprints", idempotent=False)
    def pcb_move(refs: Refs,
                 to: Annotated[Point | None, Field(
                     description="New position; for several refs, where their centre goes")] = None,
                 by: Annotated[Point | None, Field(description="Offset [dx, dy] mm")] = None,
                 rotation: Annotated[float | None, Field(description="Absolute rotation, degrees")] = None,
                 rotate_by: Annotated[float | None, Field(description="Relative rotation, degrees")] = None,
                 side: Literal["top", "bottom"] | None = None,
                 force: Annotated[bool, Field(description="Also move locked footprints")] = False,
                 board: BoardPath = None) -> dict[str, Any]:
        """Move, rotate or flip footprints on the live board. Several refs move as a
        group (keeping their relative layout). Positions are footprint anchors in board
        mm, as pcb_list_footprints reports them. Rotation is about each anchor."""
        if to is not None and by is not None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give to or by, not both")
        if rotation is not None and rotate_by is not None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give rotation or rotate_by, not both")
        if not (to or by) and rotation is None and rotate_by is None and not side:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "nothing to do",
                                    hint="give to, by, rotation, rotate_by or side")
        if (fsrc := file_target(board)) is not None:
            return file_move(fsrc, refs, to, by, rotation, rotate_by, side, force)
        src, b = board_of(board)
        with app.ipc.mapped():
            fps = live.footprints(b, refs)
        pts = {r: xy(fp.position) for r, fp in fps.items()}
        delta = None
        if to is not None:
            cx = sum(p[0] for p in pts.values()) / len(pts)
            cy = sum(p[1] for p in pts.values()) / len(pts)
            delta = [to[0] - cx, to[1] - cy]
        elif by is not None:
            delta = list(by)
        targets = {}
        for r, fp in fps.items():
            pos = [pts[r][0] + delta[0], pts[r][1] + delta[1]] if delta else None
            rot = rotation if rotation is not None else (
                fp.orientation.degrees + rotate_by if rotate_by is not None else None)
            targets[r] = (fp, pos, rot)
        return place(src, b, targets, side, force, f"move {', '.join(refs)}")

    def file_move(src, refs, to, by, rotation, rotate_by, side, force) -> dict[str, Any]:
        if side:
            raise errors.KicadError(errors.UNSUPPORTED, "flipping needs the board open in KiCad",
                                    hint="call pcb_open first")
        ed = BoardEdit(src.path)
        fps = ed.footprints(refs)
        locked = [r for r, fp in fps.items() if is_locked(fp)]
        if locked and not force:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{', '.join(locked)} locked",
                                    hint="pass force=true, or unlock them with pcb_lock")
        pts = {r: anchor(fp) for r, fp in fps.items()}
        delta = None
        if to is not None:
            delta = [to[0] - sum(p[0] for p in pts.values()) / len(pts),
                     to[1] - sum(p[1] for p in pts.values()) / len(pts)]
        elif by is not None:
            delta = list(by)
        want = {}
        for r, fp in fps.items():
            x, y, a = pts[r]
            pos = [round(x + delta[0], 6), round(y + delta[1], 6)] if delta else None
            rot = rotation if rotation is not None else (
                a + rotate_by if rotate_by is not None else None)
            ed.place(fp, pos, rot)
            want[r] = (pos, rot)
        out = file_done(src, ed, refs)
        for item in out["items"]:
            pos, rot = want[item["ref"]]
            if pos is not None:
                verify(all(abs(a - b) < 1e-6 for a, b in zip(item["at"], pos)),
                       f"{item['ref']} position")
            if rot is not None:
                verify(live.same_angle(item["rotation"], rot), f"{item['ref']} rotation")
        return out

    @app.tool("edit", title="Arrange footprints in a pattern", idempotent=False)
    def pcb_place(refs: Refs,
                  pattern: Literal["row", "column", "grid", "circle"],
                  origin: Annotated[Point, Field(description="First position, or the circle centre")],
                  pitch: Annotated[list[float] | float | None, Field(
                      description="Spacing in mm; [px, py] for grid")] = None,
                  columns: Annotated[int | None, Field(description="Grid columns")] = None,
                  radius: Annotated[float | None, Field(description="Circle radius, mm")] = None,
                  start_angle: Annotated[float, Field(description="Circle: angle of the first ref")] = 0,
                  rotation: Annotated[float | None, Field(
                      description="Rotation for all; on a circle it is added to each "
                                  "part's angle so they face the same way relative to the centre")] = None,
                  side: Literal["top", "bottom"] | None = None,
                  force: bool = False,
                  board: BoardPath = None) -> dict[str, Any]:
        """Place footprints in a row, column, grid or circle, in the order given (LED
        rings, connector rows, resistor banks). Angles grow counter-clockwise on screen."""
        src, b = board_of(board)
        with app.ipc.mapped():
            fps = live.footprints(b, refs)
        n = len(fps)
        p = pitch if isinstance(pitch, list) else [pitch, pitch] if pitch is not None else None
        if pattern != "circle" and p is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{pattern} needs pitch")
        if pattern == "circle" and not radius:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "circle needs radius")
        cols = columns or (n if pattern == "row" else 1 if pattern == "column"
                           else math.ceil(math.sqrt(n)))
        targets = {}
        for i, (r, fp) in enumerate(fps.items()):
            rot = rotation
            if pattern == "circle":
                a = start_angle + 360 * i / n
                # KiCad's Y axis points down: counter-clockwise on screen is -y.
                pos = [origin[0] + radius * math.cos(math.radians(a)),
                       origin[1] - radius * math.sin(math.radians(a))]
                rot = None if rotation is None else (rotation + a) % 360
            elif pattern == "column":
                pos = [origin[0], origin[1] + i * p[1 if len(p) > 1 else 0]]
            else:
                pos = [origin[0] + (i % cols) * p[0], origin[1] + (i // cols) * p[-1]]
            targets[r] = (fp, [round(pos[0], 6), round(pos[1], 6)], rot)
        return place(src, b, targets, side, force, f"place {pattern}")

    @app.tool("edit", title="Place a part next to a pin", idempotent=False)
    def pcb_place_near(ref: str,
                       pin: Annotated[str, Field(description="Anchor pin, REF.PIN (e.g. U3.7)")],
                       gap: Annotated[float, Field(description="Gap between the two parts' "
                                                           "outlines, mm")] = 0.5,
                       rotation: float | None = None,
                       force: bool = False,
                       board: BoardPath = None) -> dict[str, Any]:
        """Put a part just outside another part, level with one of its pins, on the
        side that pin faces: e.g. a decoupling capacitor next to an IC supply pin. Uses
        the parts' pad and graphic outlines (not text)."""
        src, b = board_of(board)
        with app.ipc.mapped():
            anchor, apad = live.pad(b, pin)
            fp = live.footprints(b, [ref])[ref]
            if fp.id.value == anchor.id.value:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "a part can't be placed next to itself")
            abox, pbox = b.get_item_bounding_box([anchor, fp])
        acx, acy = abox.pos.x + abox.size.x / 2, abox.pos.y + abox.size.y / 2
        pw, ph = pbox.size.x, pbox.size.y
        off = (fp.position.x - (pbox.pos.x + pw / 2), fp.position.y - (pbox.pos.y + ph / 2))
        if rotation is not None:
            turn = (rotation - fp.orientation.degrees) % 180
            if 45 < turn < 135:  # a quarter turn swaps the outline's width and height
                pw, ph = ph, pw
                off = (0, 0)
        px, py = apad.position.x, apad.position.y
        dx, dy = (px - acx) / max(abox.size.x, 1), (py - acy) / max(abox.size.y, 1)
        g = mm_to_nm(gap)
        if abs(dx) >= abs(dy):
            sign = 1 if dx >= 0 else -1
            edge = abox.pos.x + (abox.size.x if sign > 0 else 0)
            cx, cy = edge + sign * (g + pw / 2), py
        else:
            sign = 1 if dy >= 0 else -1
            edge = abox.pos.y + (abox.size.y if sign > 0 else 0)
            cx, cy = px, edge + sign * (g + ph / 2)
        pos = [nm_to_mm(cx + off[0]), nm_to_mm(cy + off[1])]
        side = _side(anchor)
        out = place(src, b, {ref: (fp, pos, rotation)}, side if _side(fp) != side else None,
                    force, f"place {ref} near {pin}")
        out["anchor_pin"] = {"pin": pin, "at": xy(apad.position),
                             "net": apad.net.name if apad.net else None}
        return out

    @app.tool("edit", title="Align footprints", idempotent=True)
    def pcb_align(refs: Refs,
                  edge: Annotated[Literal["left", "right", "top", "bottom", "center_x", "center_y"],
                                  Field(description="left/right/center_x set a common x; "
                                                    "top/bottom/center_y a common y")],
                  distribute: Annotated[bool, Field(
                      description="Also space them evenly along the other axis, between "
                                  "the outermost two")] = False,
                  force: bool = False,
                  board: BoardPath = None) -> dict[str, Any]:
        """Line footprint anchors up on a common x or y, optionally spacing them evenly."""
        src, b = board_of(board)
        with app.ipc.mapped():
            fps = live.footprints(b, refs)
        pts = {r: xy(fp.position) for r, fp in fps.items()}
        axis = 0 if edge in ("left", "right", "center_x") else 1
        vals = [p[axis] for p in pts.values()]
        common = {"left": min, "top": min, "right": max, "bottom": max}.get(
            edge, lambda v: sum(v) / len(v))(vals)
        other = 1 - axis
        order = sorted(pts, key=lambda r: pts[r][other])
        lo, hi = pts[order[0]][other], pts[order[-1]][other]
        targets = {}
        for i, r in enumerate(order):
            pos = list(pts[r])
            pos[axis] = round(common, 6)
            if distribute and len(order) > 1:
                pos[other] = round(lo + (hi - lo) * i / (len(order) - 1), 6)
            targets[r] = (fps[r], pos, None)
        return place(src, b, targets, None, force, f"align {edge}")

    @app.tool("edit", title="Lock or unlock items")
    def pcb_lock(refs: Annotated[list[str] | None, Field(description="Footprint references")] = None,
                 uuids: Uuids = None,
                 locked: bool = True,
                 board: BoardPath = None) -> dict[str, Any]:
        """Lock (or unlock) footprints and other items so they can't be moved by accident."""
        if (fsrc := file_target(board)) is not None:
            ed = BoardEdit(fsrc.path)
            nodes = list(ed.footprints(refs).values()) if refs else []
            nodes += ed.items_by_uuid(uuids) if uuids else []
            if not nodes:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "give refs or uuids")
            for n in nodes:
                ed.set_locked(n, locked)
            out = file_done(fsrc, ed, refs or [])
            check = BoardEdit(fsrc.path)
            again = list(check.footprints(refs).values()) if refs else []
            again += check.items_by_uuid(uuids) if uuids else []
            verify(all(is_locked(n) == locked for n in again), "lock state")
            return {**out, "locked": locked, "count": len(nodes)}
        src, b = board_of(board)
        with app.ipc.mapped():
            items = list(live.footprints(b, refs).values()) if refs else []
            if uuids:
                items += live.items_by_id(b, uuids)
        if not items:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give refs or uuids")
        with commit(app, b, "lock" if locked else "unlock"):
            for i in items:
                i.locked = locked
            b.update_items(items)
        with app.ipc.mapped():
            after = b.get_items_by_id([i.id for i in items])
        verify(all(i.locked == locked for i in after), "lock state")
        return done(src, list(after))

    @app.tool("edit", title="Let the user move footprints", idempotent=False)
    def pcb_interactive_move(refs: Refs, board: BoardPath = None) -> dict[str, Any]:
        """Start KiCad's move tool on these footprints so the user places them with the
        mouse. KiCad answers 'busy' until the user clicks to drop them or presses Esc."""
        src, b = board_of(board)
        with app.ipc.mapped():
            fps = live.footprints(b, refs)
            b.interactive_move([fp.id for fp in fps.values()])
        return {"moving": list(fps), "note": "the user is now placing these in KiCad; "
                "later calls return 'busy' until they finish", **src.describe()}

    @app.tool("edit", title="Add a footprint from a library", idempotent=False)
    def pcb_add_footprint(footprint: Annotated[str, Field(
                              description="Library:Footprint (e.g. Resistor_SMD:R_0603_1608Metric) "
                                          "or a .kicad_mod path")],
                          ref: Annotated[str, Field(description="Reference, e.g. H1")],
                          at: Point,
                          rotation: Annotated[float, Field(description="Degrees")] = 0,
                          side: Literal["top", "bottom"] = "top",
                          value: Annotated[str | None, Field(
                              description="Defaults to the library's value")] = None,
                          nets: Annotated[dict[str, str] | None, Field(
                              description="Pad number -> net name, e.g. {'1': 'GND'}")] = None,
                          board: BoardPath = None) -> dict[str, Any]:
        """Put a library footprint on the board, for board-only parts such as mounting
        holes, fiducials, test points and logos. Parts drawn in the schematic should come
        in with Update PCB from Schematic instead, or DRC reports them as extra."""
        from ..model.library import FootprintLibrary, find_lib, split_lib_id
        from ..services import fpbuild
        src, b = board_of(board)
        path = Path(footprint).expanduser()
        if path.suffix == ".kicad_mod":
            nickname, file = path.parent.stem, path
            if not file.is_file():
                raise errors.KicadError(errors.NOT_FOUND, f"{file} not found")
        else:
            nickname, name = split_lib_id(footprint)
            lib = FootprintLibrary(Path(find_lib("fp", nickname, src.path.parent).path))
            file = lib.file(name)
        from ..backends import sexpr
        try:
            root = sexpr.parse(file.read_text(encoding="utf-8")).root
        except (OSError, sexpr.SexprError) as e:
            raise errors.KicadError(errors.PARSE_FAILED, f"{file.name}: {e}") from None
        with app.ipc.mapped():
            if any(live.ref_of(f) == ref for f in b.get_footprints()):
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"{ref} is already on the board")
            pad_nets = {pin: live.net(b, n).name for pin, n in (nets or {}).items()}
        # KiCad's default flip (top-bottom) turns angle a into 180 - a.
        built = 180 - rotation if side == "bottom" else rotation
        proto, skipped = fpbuild.build(root, nickname, (mm_to_nm(at[0]), mm_to_nm(at[1])),
                                       built, ref, value, pad_nets,
                                       lambda n: layer_id(b, n))
        # Board-only, so schematic parity and Update PCB from Schematic leave it alone.
        proto.attributes.not_in_schematic = True
        from kipy.board_types import FootprintInstance
        with commit(app, b, f"add {ref}"):
            created = b.create_items([FootprintInstance(proto)])
        verify(len(created) == 1, f"{ref} created")
        steps = 1
        with app.ipc.mapped():
            fp = b.get_items_by_id([created[0].id])[0]
            if side == "bottom":
                b.flip_items([fp])
                steps += 1
                fp = b.get_items_by_id([created[0].id])[0]
        if side == "bottom" and not live.same_angle(fp.orientation.degrees, rotation):
            with commit(app, b, f"rotate {ref}"):  # KiCad set to flip left-right
                fp.orientation = live.angle(rotation)
                b.update_items([fp])
            steps += 1
            with app.ipc.mapped():
                fp = b.get_items_by_id([created[0].id])[0]
        verify(live.same_point(fp.position, vec(at)), f"{ref} position")
        verify(live.same_angle(fp.orientation.degrees, rotation), f"{ref} rotation")
        verify(_side(fp) == side, f"{ref} side")
        verify(len(fp.definition.pads) == len(list(root.lists("pad"))), f"{ref} pads")
        extra = {"skipped": skipped} if skipped else {}
        return done(src, [fp], undo_steps=steps, footprint=f"{nickname}:{root.value(0)}", **extra)

    # --- routing and copper ---------------------------------------------------------------

    def netclass_default(b, net_obj, attr: str, fallback: float) -> float:
        with app.ipc.mapped():
            nc = b.get_netclass_for_nets([net_obj]).get(net_obj.name) if net_obj else None
        value = getattr(nc, attr, None) if nc else None
        return nm_to_mm(value) if value else fallback

    def check_pad_layer(fp, p, layer: int, pin: str) -> None:
        if p.pad_type == 2 and layer not in list(p.padstack.layers):  # PT_SMD
            on = ", ".join(layer_name(x) for x in p.padstack.layers if live.is_copper(x))
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{pin} is an SMD pad on {on}, not {layer_name(layer)}",
                                    hint=f"route on {on}, or add a via next to the pad first")

    @app.tool("edit", title="Add a track", idempotent=False)
    def pcb_add_track(points: Annotated[list[Point] | None, Field(
                          description="Track corners in order (mm); between from_pin and "
                                      "to_pin when those are given")] = None,
                      from_pin: Annotated[str | None, Field(description="Start pad, REF.PIN")] = None,
                      to_pin: Annotated[str | None, Field(description="End pad, REF.PIN")] = None,
                      width: Annotated[float | None, Field(
                          description="mm; default: the net class track width")] = None,
                      layer: str = "F.Cu",
                      net: Annotated[str | None, Field(description="Default: the pads' net")] = None,
                      board: BoardPath = None) -> dict[str, Any]:
        """Draw a copper track through the given corners, or pad to pad. Pad to pad with
        no corners uses one 45° bend. KiCad doesn't check clearances here: run pcb_drc
        afterwards. The width defaults to the net class width."""
        src, b = board_of(board)
        with app.ipc.mapped():
            lid = layer_id(b, layer)
            if not live.is_copper(lid):
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"{layer} is not a copper layer",
                                        hint="pcb_add_graphic draws on other layers")
            path: list[Any] = [vec(p) for p in points or []]
            pad_nets = []
            for pin, at_start in ((from_pin, True), (to_pin, False)):
                if not pin:
                    continue
                fp, p = live.pad(b, pin)
                check_pad_layer(fp, p, lid, pin)
                pad_nets.append(p.net.name if p.net else "")
                path.insert(0, p.position) if at_start else path.append(p.position)
            if from_pin and to_pin and not points:
                path = _bend45(path[0], path[1])
            if len(path) < 2:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        "a track needs two points (points, from_pin, to_pin)")
            warnings = []
            named = [n for n in pad_nets if n]
            if net:
                net_obj = live.net(b, net)
                if any(n != net_obj.name for n in named):
                    warnings.append(f"pads are on {', '.join(sorted(set(named)))}, not "
                                    f"{net_obj.name}: DRC will report a short")
            elif named:
                if len(set(named)) > 1:
                    raise errors.KicadError(errors.INVALID_ARGUMENT,
                                            f"the pads are on different nets ({', '.join(named)})",
                                            hint="pass net= to choose, if a short is intended")
                net_obj = live.net(b, named[0])
            else:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "which net?",
                                        hint="pass net=, or start or end on a pad")
        w = width or netclass_default(b, net_obj, "track_width", 0.25)
        from kipy.board_types import Track
        tracks = []
        for a, c in zip(path, path[1:]):
            if live.same_point(a, c):
                continue
            t = Track()
            t.start, t.end, t.width, t.layer, t.net = a, c, mm_to_nm(w), lid, net_obj
            tracks.append(t)
        with commit(app, b, f"track on {net_obj.name}"):
            made = b.create_items(tracks)
        verify(len(made) == len(tracks), "all track segments")
        length = sum(math.dist(xy(t.start), xy(t.end)) for t in made)
        return done(src, made, net=net_obj.name, width=w, length_mm=round(length, 4),
                    **({"warnings": warnings} if warnings else {}))

    @app.tool("edit", title="Add vias", idempotent=False)
    def pcb_add_via(at: Annotated[list[Point] | Point, Field(
                        description="Via centre [x, y], or a list of them, mm")],
                    net: str,
                    diameter: Annotated[float | None, Field(
                        description="mm; default: the net class via size")] = None,
                    drill: Annotated[float | None, Field(
                        description="mm; default: the net class via drill")] = None,
                    board: BoardPath = None) -> dict[str, Any]:
        """Add through vias on a net (e.g. to drop a pad to a ground plane, or stitch).
        Run pcb_drc afterwards: clearances aren't checked here."""
        src, b = board_of(board)
        with app.ipc.mapped():
            net_obj = live.net(b, net)
        d = diameter or netclass_default(b, net_obj, "via_diameter", 0.6)
        dr = drill or netclass_default(b, net_obj, "via_drill", 0.3)
        if dr >= d:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"drill {dr} mm ≥ diameter {d} mm")
        from kipy.board_types import Via
        vias = []
        for p in ([at] if isinstance(at[0], (int, float)) else at):
            v = Via()
            v.position, v.diameter, v.drill_diameter, v.net = vec(p), mm_to_nm(d), mm_to_nm(dr), net_obj
            vias.append(v)
        with commit(app, b, f"{len(vias)} via(s) on {net_obj.name}"):
            made = b.create_items(vias)
        verify(len(made) == len(vias), "all vias")
        return done(src, made)

    @app.tool("edit", title="Set track width")
    def pcb_set_track_width(width: Annotated[float, Field(gt=0, description="mm")],
                            net: str | None = None,
                            uuids: Uuids = None,
                            layer: str | None = None,
                            board: BoardPath = None) -> dict[str, Any]:
        """Change the width of a net's tracks (optionally on one layer) or of the given
        tracks. Size power nets with calc_trace_width first."""
        src, b = board_of(board)
        with app.ipc.mapped():
            if uuids:
                items = live.items_by_id(b, uuids)
            elif net:
                items = list(b.get_items_by_net(live.net(b, net), _types(["track", "arc"])))
            else:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "give net or uuids")
            items = [i for i in items if type(i).__name__ in ("Track", "ArcTrack")]
            if layer:
                lid = layer_id(b, layer)
                items = [i for i in items if i.layer == lid]
        if not items:
            raise errors.KicadError(errors.NOT_FOUND, "no tracks matched")
        with commit(app, b, f"track width {width} mm"):
            for t in items:
                t.width = mm_to_nm(width)
            b.update_items(items)
        with app.ipc.mapped():
            after = b.get_items_by_id([t.id for t in items])
        verify(all(t.width == mm_to_nm(width) for t in after), "track width")
        return done(src, None, changed=len(after), width=width)

    @app.tool("edit", title="Add a copper zone", idempotent=False)
    def pcb_add_zone(net: str,
                     layers: Annotated[list[str], Field(description="e.g. ['B.Cu'] or ['F.Cu', 'B.Cu']")],
                     outline: Annotated[list[Point] | None, Field(
                         description="Polygon corners, mm; default: the board outline's "
                                     "bounding box (the fill stops at the board edge)")] = None,
                     clearance: Annotated[float | None, Field(description="mm")] = None,
                     min_width: Annotated[float | None, Field(description="Minimum fill width, mm")] = None,
                     priority: int = 0,
                     name: str = "",
                     fill: Annotated[bool, Field(description="Fill all zones afterwards")] = True,
                     board: BoardPath = None) -> dict[str, Any]:
        """Add a copper pour (ground or power plane) on one or more layers, then fill it."""
        src, b = board_of(board)
        with app.ipc.mapped():
            net_obj = live.net(b, net)
            lids = [layer_id(b, n) for n in layers]
            bad = [n for n, lid in zip(layers, lids, strict=True) if not live.is_copper(lid)]
            if bad:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"not copper: {', '.join(bad)}")
            corners = outline or _board_box(b)
        if len(corners) < 3:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "an outline needs three corners")
        from kipy.board_types import Zone
        from kipy.geometry import PolygonWithHoles, PolyLine, PolyLineNode
        pl = PolyLine()
        for c in corners:
            pl.append(PolyLineNode.from_point(vec(c)))
        pl.closed = True
        poly = PolygonWithHoles()
        poly.outline = pl
        z = Zone()
        z.outline, z.layers, z.net, z.priority, z.name = poly, lids, net_obj, priority, name
        if clearance is not None:
            z.clearance = mm_to_nm(clearance)
        if min_width is not None:
            z.min_thickness = mm_to_nm(min_width)
        with commit(app, b, f"zone {net_obj.name}"):
            made = b.create_items(z)
        verify(len(made) == 1, "zone")
        if fill:
            with app.ipc.mapped():
                b.refill_zones()
                made = b.get_items_by_id([made[0].id])
        return done(src, made)

    @app.tool("edit", title="Refill zones")
    def pcb_refill_zones(board: BoardPath = None) -> dict[str, Any]:
        """Refill every copper zone (after moving parts or tracks through them)."""
        src, b = board_of(board)
        t = time.monotonic()
        with app.ipc.mapped():
            b.refill_zones()
            zones = b.get_zones()
        return {"zones": len(zones), "seconds": round(time.monotonic() - t, 2),
                "unfilled": [z.name or z.id.value for z in zones if not z.filled],
                "undo_steps": 1, **src.describe(), "saved": False}

    @app.tool("edit", title="Delete items", destructive=True)
    def pcb_delete(uuids: Uuids = None,
                   refs: Annotated[list[str] | None, Field(description="Footprints to delete")] = None,
                   board: BoardPath = None) -> dict[str, Any]:
        """Delete items by UUID (from pcb_items, pcb_selection or DRC) and/or footprints
        by reference. One undo step; pcb_undo brings them back. On a board file no
        KiCad has open the items are removed from the file (no undo)."""
        if (fsrc := file_target(board)) is not None:
            ed = BoardEdit(fsrc.path)
            nodes = ed.items_by_uuid(uuids) if uuids else []
            nodes += list(ed.footprints(refs).values()) if refs else []
            nodes = list({id(n): n for n in nodes}.values())
            if not nodes:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "give uuids or refs")
            gone = [{"type": n.head, "uuid": n.get("uuid") or n.get("tstamp"),
                     **({"ref": r} if (r := _file_ref(n)) else {})} for n in nodes]
            for n in nodes:
                ed.delete(n)
            out = file_done(fsrc, ed, [])
            left = BoardEdit(fsrc.path).root
            ids = {g["uuid"] for g in gone}
            verify(not any((n.get("uuid") or n.get("tstamp")) in ids for n in left.lists()),
                   "deletion")
            return {**out, "deleted": gone}
        src, b = board_of(board)
        with app.ipc.mapped():
            items = live.items_by_id(b, uuids) if uuids else []
            if refs:
                items += list(live.footprints(b, refs).values())
        if not items:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give uuids or refs")
        gone = [summary(i) for i in items]
        with commit(app, b, f"delete {len(items)} item(s)"):
            b.remove_items_by_id([i.id for i in items])
        with app.ipc.mapped():
            try:
                left = b.get_items_by_id([i.id for i in items])
            except Exception:  # noqa: BLE001 - none of them exist any more
                left = []
        verify(not left, "deletion")
        return {"deleted": gone, "undo_steps": 1, **src.describe(), "saved": False}

    # --- outline, graphics, text ---------------------------------------------------------

    @app.tool("edit", title="Board outline", idempotent=False)
    def pcb_board_outline(size: Annotated[list[float] | None, Field(
                              min_length=2, max_length=2, description="[width, height] mm")] = None,
                          origin: Annotated[Point, Field(description="Top-left corner")] = [100, 100],  # noqa: B006
                          corner_radius: float = 0,
                          points: Annotated[list[Point] | None, Field(
                              description="Polygon corners instead of a rectangle")] = None,
                          replace: Annotated[bool, Field(
                              description="Delete the existing Edge.Cuts drawing first")] = False,
                          line_width: float = 0.1,
                          board: BoardPath = None) -> dict[str, Any]:
        """Draw the board outline on Edge.Cuts: a (rounded) rectangle or a polygon.
        Refuses if an outline exists unless replace=true."""
        if (size is None) == (points is None):
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give size or points")
        src, b = board_of(board)
        edge = layer_id(b, "Edge.Cuts")
        with app.ipc.mapped():
            old = [s for s in b.get_shapes() if s.layer == edge]
        if old and not replace:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"the board already has {len(old)} Edge.Cuts item(s)",
                                    hint="pass replace=true to redraw it")
        if points:
            shapes = _polyline(points, edge, line_width, closed=True)
        else:
            shapes = _rounded_rect(origin, size, corner_radius, edge, line_width)
        with commit(app, b, "board outline"):
            if old:
                b.remove_items(old)
            made = b.create_items(shapes)
        verify(len(made) == len(shapes), "outline")
        return done(src, made, replaced=len(old))

    @app.tool("edit", title="Draw lines", idempotent=False)
    def pcb_add_graphic(points: Annotated[list[Point], Field(min_length=2)],
                        layer: Annotated[str, Field(description="e.g. F.SilkS, F.Fab, User.1")],
                        width: float = 0.15,
                        closed: bool = False,
                        board: BoardPath = None) -> dict[str, Any]:
        """Draw a polyline (or closed polygon outline) on a non-copper layer: silkscreen
        marks, fab notes, keep-out sketches."""
        src, b = board_of(board)
        lid = layer_id(b, layer)
        shapes = _polyline(points, lid, width, closed)
        with commit(app, b, f"lines on {layer}"):
            made = b.create_items(shapes)
        verify(len(made) == len(shapes), "lines")
        return done(src, made)

    @app.tool("edit", title="Add text", idempotent=False)
    def pcb_add_text(text: str, at: Point,
                     layer: str = "F.SilkS",
                     size: Annotated[float, Field(gt=0, description="Character height, mm")] = 1.0,
                     rotation: float = 0,
                     board: BoardPath = None) -> dict[str, Any]:
        """Add text to the board (silkscreen labels, version, copper text). Text on
        bottom layers is mirrored, as KiCad expects. ${VAR} text variables work."""
        src, b = board_of(board)
        from kipy.board_types import BoardText
        from kipy.geometry import Vector2
        t = BoardText()
        t.value, t.position, t.layer = text, vec(at), layer_id(b, layer)
        a = t.attributes
        a.size = Vector2.from_xy(mm_to_nm(size), mm_to_nm(size))
        a.angle = rotation
        a.mirrored = layer.startswith("B.")
        with commit(app, b, "text"):
            made = b.create_items(t)
        verify(len(made) == 1 and made[0].value == text, "text")
        return done(src, made)

    # --- lifecycle -------------------------------------------------------------------------

    @app.tool("edit", title="Save the board")
    def pcb_save(board: BoardPath = None) -> dict[str, Any]:
        """Save the live board to its file (as Ctrl+S in KiCad)."""
        src, b = board_of(board)
        with app.ipc.mapped():
            b.save()
        return {"saved": True, "file": str(src.path)}

    def run_steps(action: str, steps: int) -> int:
        for _ in range(steps):
            app.ipc.call(lambda k: k.run_action(action))
        return steps

    @app.tool("edit", title="Undo", idempotent=False)
    def pcb_undo(steps: Annotated[int, Field(ge=1, le=50)] = 1,
                 board: BoardPath = None) -> dict[str, Any]:
        """Undo the last steps in the PCB editor (each edit tool reports its
        undo_steps). Also undoes the user's own edits if they came later."""
        src, _ = board_of(board)
        return {"undone": run_steps("common.Interactive.undo", steps), **src.describe()}

    @app.tool("edit", title="Redo", idempotent=False)
    def pcb_redo(steps: Annotated[int, Field(ge=1, le=50)] = 1,
                 board: BoardPath = None) -> dict[str, Any]:
        """Redo steps undone with pcb_undo."""
        src, _ = board_of(board)
        return {"redone": run_steps("common.Interactive.redo", steps), **src.describe()}

    @app.tool("full", title="Revert to the saved file", destructive=True)
    def pcb_revert(board: BoardPath = None) -> dict[str, Any]:
        """Throw away every unsaved change in the PCB editor (the user's too) and reload
        the file. Can't be undone."""
        src, b = board_of(board)
        with app.ipc.mapped():
            b.revert()
        return {"reverted": True, "file": str(src.path)}

    @app.tool("edit", title="Open a board in KiCad", idempotent=True)
    def pcb_open(board: Annotated[str, Field(description=".kicad_pcb, project file or folder")],
                 wait_s: Annotated[float, Field(description="How long to wait for KiCad")] = 60,
                 ) -> dict[str, Any]:
        """Open a board in the PCB editor on the user's screen, so the live tools can
        edit it. Does nothing if it is already open."""
        src = resolve_board(app.ipc, board)
        if src.live:
            return {"opened": False, "already_open": True, **src.describe()}
        if paths.open_in_editor(src.path):
            raise errors.KicadError(errors.FILE_OPEN_IN_EDITOR,
                                    f"{src.path.name} is locked by a KiCad the API can't reach",
                                    hint="enable Preferences > Plugins > 'Enable KiCad API' in "
                                         "that KiCad and restart it, or close it")
        if paths.api_enabled_in_config() is False:
            raise errors.KicadError(errors.API_DISABLED, "KiCad's IPC API is turned off",
                                    hint="Enable Preferences > Plugins > 'Enable KiCad API', "
                                         "then call pcb_open again")
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise errors.KicadError(errors.UNSUPPORTED, "no graphical session to open KiCad in")
        exe = _pcbnew_binary(app.config.kicad_cli)
        subprocess.Popen([exe, str(src.path)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            time.sleep(1)
            app.ipc.reset()
            try:
                if app.ipc.find_board(src.path) is not None:
                    return {"opened": True, "file": str(src.path)}
            except errors.KicadError:
                continue
        raise errors.KicadError(errors.TIMEOUT, f"KiCad did not open {src.path.name} "
                                f"within {wait_s:g} s",
                                hint="it may be showing a dialog; check the screen, then call "
                                     "kicad_status")


# --- geometry helpers ----------------------------------------------------------------

def _bend45(a: Any, c: Any) -> list[Any]:
    """Two segments from a to c: straight along the longer axis, then 45°."""
    from kipy.geometry import Vector2
    dx, dy = c.x - a.x, c.y - a.y
    if dx == 0 or dy == 0 or abs(dx) == abs(dy):
        return [a, c]
    if abs(dx) > abs(dy):
        mid = Vector2.from_xy(a.x + int(math.copysign(abs(dx) - abs(dy), dx)), a.y)
    else:
        mid = Vector2.from_xy(a.x, a.y + int(math.copysign(abs(dy) - abs(dx), dy)))
    return [a, mid, c]


def _board_box(b: Any) -> list[list[float]]:
    edge = layer_id(b, "Edge.Cuts")
    shapes = [s for s in b.get_shapes() if s.layer == edge]
    if not shapes:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "the board has no outline",
                                hint="give outline=, or draw one with pcb_board_outline")
    boxes = b.get_item_bounding_box(shapes)
    boxes = [x for x in (boxes if isinstance(boxes, list) else [boxes]) if x]
    x1 = min(x.pos.x for x in boxes)
    y1 = min(x.pos.y for x in boxes)
    x2 = max(x.pos.x + x.size.x for x in boxes)
    y2 = max(x.pos.y + x.size.y for x in boxes)
    return [[nm_to_mm(x1), nm_to_mm(y1)], [nm_to_mm(x2), nm_to_mm(y1)],
            [nm_to_mm(x2), nm_to_mm(y2)], [nm_to_mm(x1), nm_to_mm(y2)]]


def _stroke(shape: Any, width: float) -> Any:
    shape.attributes.stroke.width = mm_to_nm(width)
    return shape


def _polyline(points: list[list[float]], layer: int, width: float, closed: bool) -> list[Any]:
    from kipy.board_types import BoardSegment
    pts = list(points) + ([points[0]] if closed and points[0] != points[-1] else [])
    out = []
    for a, c in zip(pts, pts[1:]):
        s = BoardSegment()
        s.start, s.end, s.layer = vec(a), vec(c), layer
        out.append(_stroke(s, width))
    return out


def _rounded_rect(origin: list[float], size: list[float], r: float, layer: int,
                  width: float) -> list[Any]:
    from kipy.board_types import BoardArc, BoardRectangle
    x, y = origin
    w, h = size
    if w <= 0 or h <= 0:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "size must be positive")
    if r <= 0:
        rect = BoardRectangle()
        rect.top_left, rect.bottom_right, rect.layer = vec([x, y]), vec([x + w, y + h]), layer
        return [_stroke(rect, width)]
    r = min(r, w / 2, h / 2)
    edges = [([x + r, y], [x + w - r, y]), ([x + w, y + r], [x + w, y + h - r]),
             ([x + w - r, y + h], [x + r, y + h]), ([x, y + h - r], [x, y + r])]
    out = [s for a, c in edges if a != c for s in _polyline([a, c], layer, width, False)]
    k = r * (1 - math.sqrt(0.5))
    corners = [  # start, mid, end of each quarter circle, clockwise on screen
        ([x + w - r, y], [x + w - k, y + k], [x + w, y + r]),
        ([x + w, y + h - r], [x + w - k, y + h - k], [x + w - r, y + h]),
        ([x + r, y + h], [x + k, y + h - k], [x, y + h - r]),
        ([x, y + r], [x + k, y + k], [x + r, y]),
    ]
    for s, m, e in corners:
        arc = BoardArc()
        arc.start, arc.mid, arc.end, arc.layer = vec(s), vec(m), vec(e), layer
        out.append(_stroke(arc, width))
    return out


def _pcbnew_binary(kicad_cli: str) -> str:
    found = shutil.which("pcbnew")
    if found:
        return found
    cli = shutil.which(kicad_cli)
    if cli:
        sibling = Path(cli).resolve().parent / "pcbnew"
        if sibling.exists():
            return str(sibling)
    raise errors.KicadError(errors.CLI_MISSING, "pcbnew is not on PATH",
                            hint="ask the user to open the board in KiCad")
