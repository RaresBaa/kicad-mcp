"""Editing the board open in pcbnew: lookups, layers, commits and item summaries.

Every edit runs inside one KiCad commit, so a single undo in KiCad reverts the
whole tool call. Flipping a footprint is the exception: KiCad applies a flip
immediately, outside any commit, so it is its own undo step.
"""

from __future__ import annotations

import contextlib
import difflib
from collections.abc import Iterable, Iterator
from typing import Any

from .. import errors
from ..units import mm_to_nm, nm_to_mm
from .sources import BoardSource, resolve_board

# Positions read back after an edit may differ from the request by rounding.
TOLERANCE_NM = 2


def require_live(app, board: str | None) -> BoardSource:
    src = resolve_board(app.ipc, board)
    if not src.live:
        raise errors.KicadError(
            errors.NO_BOARD_OPEN, f"{src.path.name} is not open in the PCB editor",
            hint="Board edits go through the running PCB editor: call pcb_open, or ask "
                 "the user to open the board in KiCad (pcb_move, pcb_lock and pcb_delete "
                 "can also edit the closed file)")
    return src


# --- layers --------------------------------------------------------------------------

def layer_id(board: Any, name: str) -> int:
    """'F.Cu', 'In1.Cu', 'Edge.Cuts', 'User.1' (or a user-given layer name) -> BoardLayer."""
    from kipy.proto.board.board_types_pb2 import BoardLayer
    key = "BL_" + name.replace(".", "_")
    if key in BoardLayer.keys():
        return BoardLayer.Value(key)
    try:
        return board.get_layer_by_name(name)
    except Exception:  # noqa: BLE001 - unknown name
        pass
    names = [layer_name(v) for v in BoardLayer.values()]
    near = difflib.get_close_matches(name, names, n=3)
    raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown layer {name!r}",
                            hint=f"did you mean {', '.join(near)}?" if near else
                            "use KiCad layer names such as F.Cu, B.Cu, In1.Cu, Edge.Cuts")


def layer_name(layer: int) -> str:
    from kipy.proto.board.board_types_pb2 import BoardLayer
    return BoardLayer.Name(layer).removeprefix("BL_").replace("_", ".", 1)


def is_copper(layer: int) -> bool:
    return layer_name(layer).endswith(".Cu")


# --- geometry --------------------------------------------------------------------------

def vec(xy: Iterable[float]) -> Any:
    from kipy.geometry import Vector2
    x, y = xy
    return Vector2.from_xy(mm_to_nm(x), mm_to_nm(y))


def xy(v: Any) -> list[float]:
    return [nm_to_mm(v.x), nm_to_mm(v.y)]


def angle(deg: float) -> Any:
    from kipy.geometry import Angle
    return Angle.from_degrees(deg)


def same_point(a: Any, b: Any) -> bool:
    return abs(a.x - b.x) <= TOLERANCE_NM and abs(a.y - b.y) <= TOLERANCE_NM


def same_angle(a: float, b: float) -> bool:
    return abs((a - b + 180) % 360 - 180) < 0.01


# --- lookups -------------------------------------------------------------------------

def ref_of(fp: Any) -> str:
    return fp.reference_field.text.value


def footprints(board: Any, refs: Iterable[str]) -> dict[str, Any]:
    """Footprints by reference, in the order asked; NOT_FOUND names the missing ones."""
    refs = list(dict.fromkeys(refs))
    if not refs:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "no references given")
    by_ref = {ref_of(fp): fp for fp in board.get_footprints()}
    missing = [r for r in refs if r not in by_ref]
    if missing:
        near = sorted({m for r in missing for m in difflib.get_close_matches(r, by_ref, n=2)})
        raise errors.KicadError(errors.NOT_FOUND, f"no footprint {', '.join(missing)} on the board",
                                hint=f"similar: {', '.join(near)}" if near else None)
    return {r: by_ref[r] for r in refs}


def nets(board: Any) -> dict[str, Any]:
    return {n.name: n for n in board.get_nets()}


def net(board: Any, name: str) -> Any:
    table = nets(board)
    if name in table:
        return table[name]
    # Schematic nets on the root sheet are often written without the leading '/'.
    for cand in (f"/{name}", name.lstrip("/")):
        if cand in table:
            return table[cand]
    near = difflib.get_close_matches(name, table, n=4)
    raise errors.KicadError(errors.NOT_FOUND, f"no net {name!r} on the board",
                            hint=f"similar: {', '.join(near)}" if near else
                            "pcb_nets lists the nets")


def pad(board: Any, pin: str) -> tuple[Any, Any]:
    """'U3.7' -> (footprint, pad)."""
    ref, sep, number = pin.rpartition(".")
    if not sep or not ref:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"{pin!r} is not REF.PIN (e.g. U3.7)")
    fp = footprints(board, [ref])[ref]
    pads = [p for p in fp.definition.pads if p.number == number]
    if not pads:
        numbers = sorted({p.number for p in fp.definition.pads if p.number})
        raise errors.KicadError(errors.NOT_FOUND, f"{ref} has no pad {number!r}",
                                hint=f"pads: {', '.join(numbers[:40])}")
    return fp, pads[0]


def items_by_id(board: Any, ids: Iterable[str]) -> list[Any]:
    """Items for UUID strings; NOT_FOUND names the ones that don't exist."""
    from kipy.board_types import KIID, to_concrete_board_shape
    ids = list(dict.fromkeys(ids))
    found = []
    for i in ids:
        k = KIID()
        k.value = i
        try:
            found += board.get_items_by_id([k])
        except Exception:  # noqa: BLE001 - "none of the requested IDs were found"
            raise errors.KicadError(errors.NOT_FOUND, f"no item with UUID {i}",
                                    hint="UUIDs come from pcb_items, pcb_selection, DRC "
                                         "results and earlier edit results") from None
    return [to_concrete_board_shape(x) if type(x).__name__ == "BoardShape" else x
            for x in found]


# --- commits -------------------------------------------------------------------------

@contextlib.contextmanager
def commit(app, board: Any, message: str) -> Iterator[None]:
    """One undo step in KiCad; dropped if the block raises."""
    with app.ipc.mapped():
        c = board.begin_commit()
    try:
        with app.ipc.mapped():
            yield
    except BaseException:
        with contextlib.suppress(Exception):
            board.drop_commit(c)
        raise
    with app.ipc.mapped():
        board.push_commit(c, f"kicad-mcp: {message}")


def verify(ok: bool, what: str) -> None:
    if not ok:
        raise errors.KicadError(errors.VERIFY_FAILED, f"KiCad did not apply: {what}",
                                hint="read the item back (pcb_items) and check for locks "
                                     "or an interactive tool running in KiCad")


# --- summaries ---------------------------------------------------------------------

def summary(item: Any) -> dict[str, Any]:
    """A compact, JSON-friendly description of a board item (mm, degrees)."""
    kind = type(item).__name__
    out: dict[str, Any] = {"uuid": item.id.value}
    net_name = getattr(getattr(item, "net", None), "name", None)
    if kind == "FootprintInstance":
        out.update(type="footprint", ref=ref_of(item), value=item.value_field.text.value,
                   at=xy(item.position), rotation=round(item.orientation.degrees, 3),
                   side="bottom" if layer_name(item.layer).startswith("B.") else "top",
                   locked=item.locked)
    elif kind in ("Track", "ArcTrack"):
        out.update(type="arc" if kind == "ArcTrack" else "track", start=xy(item.start),
                   end=xy(item.end), width=nm_to_mm(item.width), layer=layer_name(item.layer))
        if kind == "ArcTrack":
            out["mid"] = xy(item.mid)
    elif kind == "Via":
        out.update(type="via", at=xy(item.position), diameter=nm_to_mm(item.diameter),
                   drill=nm_to_mm(item.drill_diameter),
                   via_type=_enum_name("ViaType", item.type))
    elif kind == "Zone":
        out.update(type="zone", name=item.name, layers=[layer_name(x) for x in item.layers],
                   priority=item.priority, filled=item.filled,
                   outline=[xy(n.point) for n in item.outline.outline.nodes][:64])
    elif kind in ("BoardText", "BoardTextBox"):
        out.update(type="text", text=item.value, layer=layer_name(item.layer))
        if kind == "BoardText":
            out["at"] = xy(item.position)
    elif kind == "Pad":
        out.update(type="pad", number=item.number, at=xy(item.position),
                   parent_uuid=item.parent.value if item.parent else None)
    elif kind.startswith("Board"):
        out.update(type=kind.removeprefix("Board").lower(), layer=layer_name(item.layer))
        for attr in ("start", "mid", "end", "center", "radius_point", "top_left",
                     "bottom_right"):
            if hasattr(item, attr):
                out[attr] = xy(getattr(item, attr))
        with contextlib.suppress(Exception):
            out["width"] = nm_to_mm(item.attributes.stroke.width)
    else:
        out["type"] = kind
    if net_name:
        out["net"] = net_name
    if getattr(item, "locked", False) and kind != "FootprintInstance":
        out["locked"] = True
    return out


def _enum_name(enum: str, value: int) -> str:
    import kipy.board_types as bt
    with contextlib.suppress(Exception):
        return getattr(bt, enum).Name(value).split("_", 1)[1].lower()
    return str(value)
