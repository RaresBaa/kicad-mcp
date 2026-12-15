"""pcb_replicate_layout: copy one channel's placement and routing to its other instances."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..services import live, replicate
from ..services.live import commit, verify
from ..services.pcbsync import natural
from ..services.replicate import Part, Xf
from ..services.sources import drc_summary
from ..units import mm_to_nm, nm_to_mm

BoardPath = Annotated[str | None, Field(
    description=".kicad_pcb or project open in KiCad; omit for the open board")]
Point = Annotated[list[float], Field(min_length=2, max_length=2, description="[x, y] mm")]

ROUTING = ("KOT_PCB_TRACE", "KOT_PCB_ARC", "KOT_PCB_VIA", "KOT_PCB_ZONE")


def _part(fp: Any) -> Part:
    p = fp.proto
    return Part(ref=live.ref_of(fp), path=tuple(k.value for k in p.symbol_path.path),
                sheet=p.symbol_sheet_name or "/", sheet_file=p.symbol_sheet_filename,
                at=(fp.position.x, fp.position.y), deg=fp.orientation.degrees,
                bottom=live.layer_name(fp.layer).startswith("B."), locked=fp.locked,
                pads=[(pad.number, pad.net.name) for pad in fp.definition.pads], obj=fp)


def _vectors(item: Any) -> list[Any]:
    """The item's coordinate protos (Vector2), which a transform rewrites in place."""
    p = item.proto
    kind = type(item).__name__
    if kind == "Track":
        return [p.start, p.end]
    if kind == "ArcTrack":
        return [p.start, p.mid, p.end]
    if kind == "Via":
        return [p.position]
    out = []
    for poly in p.outline.polygons:
        for line in [poly.outline, *poly.holes]:
            for node in line.nodes:
                out += ([node.arc.start, node.arc.mid, node.arc.end] if node.HasField("arc")
                        else [node.point])
    return out


def _net(item: Any) -> str:
    p = item.proto
    if type(item).__name__ == "Zone":
        return p.copper_settings.net.name if p.type == _zone_types()[0] else ""
    return p.net.name


def _zone_types() -> tuple[int, int]:
    from kipy.proto.board import board_types_pb2 as t
    return t.ZT_COPPER, t.ZT_RULE_AREA


def _copyable(item: Any) -> bool:
    """Copper and keepout zones belong to a layout; placement rule areas don't."""
    if type(item).__name__ != "Zone":
        return True
    copper, rule = _zone_types()
    p = item.proto
    if p.type == rule:
        return not p.rule_area_settings.placement_enabled
    return p.type == copper


def _pts(item: Any) -> list[tuple[int, int]]:
    return [(v.x_nm, v.y_nm) for v in _vectors(item)]


def _clone(item: Any, xf: Xf, net: Any) -> Any:
    cls = type(item)
    proto = type(item.proto)()
    proto.CopyFrom(item.proto)
    proto.ClearField("id")
    copy = cls(proto)
    for v in _vectors(copy):
        v.x_nm, v.y_nm = xf.pt((v.x_nm, v.y_nm))
    if cls.__name__ == "Zone":
        proto.ClearField("filled_polygons")
        proto.filled = False
        if net is not None:
            proto.copper_settings.net.CopyFrom(net.proto)
    elif net is not None:
        proto.net.CopyFrom(net.proto)
    return copy


def _copy_field(dst: Any, src: Any, xf: Xf) -> None:
    """Give a target's reference or value field the source field's look and place."""
    text = dst.text.text.text
    dst.text.text.CopyFrom(src.text.text)
    dst.text.text.text = text
    dst.text.layer = src.text.layer
    dst.visible = src.visible
    pos = dst.text.text.position
    pos.x_nm, pos.y_nm = xf.pt((pos.x_nm, pos.y_nm))
    a = dst.text.text.attributes.angle
    a.value_degrees = xf.angle(a.value_degrees)


def register(app) -> None:
    @app.tool("edit", title="Replicate a channel layout", idempotent=True)
    def pcb_replicate_layout(
            source: Annotated[str, Field(
                description="Sheet whose layout is copied, by name (CH1) or path (/CH1/)")],
            targets: Annotated[list[str] | None, Field(
                description="Sheets to lay out like the source; default every other "
                            "instance of the same sheet file")] = None,
            anchor: Annotated[str | None, Field(
                description="Source reference the copies are positioned by; default "
                            "the part with the most pads")] = None,
            pitch: Annotated[Point | None, Field(
                description="Put copy k at k × pitch from the source (a row), instead "
                            "of where each copy's anchor part is now")] = None,
            columns: Annotated[int | None, Field(
                ge=1, description="With pitch: copies per row, source included (a grid)")] = None,
            offsets: Annotated[list[Point] | None, Field(
                description="Offset of each target from the source, in targets order")] = None,
            routing: Annotated[bool, Field(
                description="Also copy tracks, vias and zones inside the source area, "
                            "replacing those of the copy")] = True,
            force: Annotated[bool, Field(description="Also move locked footprints")] = False,
            dry_run: Annotated[bool, Field(description="Only report what would change")] = False,
            check: Annotated[bool, Field(description="Run DRC afterwards and summarise it")] = True,
            board: BoardPath = None) -> dict[str, Any]:
        """Lay out repeated channels (copies of one hierarchical sheet) like the source
        one, as KiCad's Repeat Layout does. Footprints are matched by symbol; each copy
        gets the source's relative placement, rotation, side and reference/value text,
        and (routing=true) its tracks, vias and zones with the copy's nets. By default a
        copy stays where its anchor part is now, turned like it: place each copy's anchor
        first, or give pitch or offsets. Running it again after the source changes
        updates the copies: their old tracks on the copy's nets inside its area are
        replaced; anything else there is reported, not deleted. One or more undo steps
        (undo_steps in the result); nothing is saved until pcb_save."""
        if pitch is not None and offsets is not None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give pitch or offsets, not both")
        src = live.require_live(app, board)
        b = src.board
        from kipy.proto.common.types import KiCadObjectType as K
        with app.ipc.mapped():
            parts = [_part(fp) for fp in b.get_footprints()]
            items = list(b.get_items([K.Value(k) for k in ROUTING])) if routing else []
            nets = live.nets(b)
        sheets = {p.sheet for p in parts}
        source_sheet = replicate.canonical(source, sheets)
        names = ([replicate.canonical(t, sheets) for t in targets] if targets
                 else replicate.default_targets(parts, source_sheet))
        if not names:
            raise errors.KicadError(errors.NOT_FOUND, f"no other instance of {source_sheet}",
                                    hint="name the target sheets")
        copies = [replicate.match(parts, source_sheet, t) for t in names]
        for cp in copies:
            if not cp.pairs:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"no footprint of {cp.sheet} matches {source_sheet}",
                                        hint="the sheets must be instances of the same "
                                             "sheet file")
        src_anchor, _ = replicate.pick_anchor(copies[0].pairs, anchor)
        anchors = []
        for cp in copies:
            match = [t for s, t in cp.pairs if s.ref == src_anchor.ref]
            if not match and pitch is None and offsets is None:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"{cp.sheet} has no counterpart of anchor "
                                        f"{src_anchor.ref}", hint="pick another anchor")
            t = match[0] if match else src_anchor
            anchors.append((t.at, t.deg, src_anchor.deg))
        xfs = replicate.placement(
            len(copies), src_anchor.at, anchors,
            (mm_to_nm(pitch[0]), mm_to_nm(pitch[1])) if pitch else None, columns,
            [(mm_to_nm(o[0]), mm_to_nm(o[1])) for o in offsets] if offsets else None)

        src_parts = replicate.members(parts, replicate.prefix(parts, source_sheet)).values()
        src_members = {s.obj.id.value for s in src_parts}
        area = _area(b, app, source_sheet, [s.obj for s in src_parts])
        owners: dict[str, set[str]] = {}
        for p in parts:
            for _, net in p.pads:
                if net:
                    owners.setdefault(net, set()).add(p.obj.id.value)
        # A net only the channel's own parts use is its routing even outside its area.
        own = {n for n, o in owners.items() if o <= src_members}
        chosen = [i for i in items if _copyable(i) and (
            _net(i) in own or all(replicate.inside(p, area) for p in _pts(i)))]
        chosen_ids = {i.id.value for i in chosen}

        report, problems = [], []
        moves, flips, add, remove = [], [], [], []
        taken: set[str] = set()
        for cp, xf in zip(copies, xfs):
            r: dict[str, Any] = {"sheet": cp.sheet}
            if cp.missing:
                r["not_in_copy"] = cp.missing
            if cp.unmatched:
                r["not_in_source"] = cp.unmatched
            if cp.conflicts:
                r["net_conflicts"] = {k: v for k, v in list(cp.conflicts.items())[:10]}
            mine = {t.obj.id.value for _, t in cp.pairs}
            landing = [s.ref for s, _ in cp.pairs if replicate.inside(xf.pt(s.at), area)]
            if landing:
                problems.append(f"{cp.sheet} would land on the source layout "
                                f"({', '.join(landing[:5])})")
            locked = []
            for s, t in cp.pairs:
                if t.locked and not force:
                    locked.append(t.ref)
                    continue
                moves.append((s, t, xf))
                if s.bottom != t.bottom:
                    flips.append(t)
            if locked:
                r["locked_not_moved"] = locked
            r["footprints"] = len(cp.pairs) - len(locked)
            r["flipped"] = sum(1 for s, t in cp.pairs if s.bottom != t.bottom
                               and t.ref not in locked)
            tarea = [xf.pt(p) for p in area]
            others = [p.ref for p in parts if p.obj.id.value not in mine
                      and p.obj.id.value not in src_members
                      and replicate.inside(p.at, tarea)]
            if others:
                r["footprints_in_the_way"] = sorted(others, key=natural)
            if routing:
                images = set(cp.nets.values())
                # Likewise for the copy, so one that moves leaves nothing behind.
                local = {n for n in images if owners.get(n, set()) <= mine}
                skipped: dict[str, int] = {}
                made = 0
                for i in chosen:
                    net = _net(i)
                    if net and net not in cp.nets:
                        skipped[net] = skipped.get(net, 0) + 1
                        continue
                    if net and cp.nets[net] not in nets:
                        skipped[net] = skipped.get(net, 0) + 1
                        continue
                    add.append(_clone(i, xf, nets[cp.nets[net]] if net else None))
                    made += 1
                old = foreign = kept = 0
                for i in items:
                    if i.id.value in chosen_ids or i.id.value in taken or not _copyable(i):
                        continue
                    if _net(i) not in local and not all(
                            replicate.inside(p, tarea) for p in _pts(i)):
                        continue
                    if _net(i) in images or (not _net(i) and type(i).__name__ == "Zone"):
                        if i.locked:
                            kept += 1
                            continue
                        remove.append(i)
                        taken.add(i.id.value)
                        old += 1
                    else:
                        foreign += 1
                r["routing_items"] = made
                r["replaced_items"] = old
                if skipped:
                    r["not_copied_nets"] = dict(sorted(skipped.items())[:10])
                if foreign:
                    r["other_items_in_area"] = foreign
                if kept:
                    r["locked_items_kept"] = kept
            report.append(r)

        out: dict[str, Any] = {
            "source_sheet": source_sheet, "anchor": src_anchor.ref,
            "source_area_mm": [[nm_to_mm(round(x)), nm_to_mm(round(y))] for x, y in area[:8]],
            "copies": report}
        if problems:
            out["problems"] = problems
        if dry_run:
            return {**out, "dry_run": True, "changed": False, **src.describe(),
                    "saved": False, "undo_steps": 0}
        if problems:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "; ".join(problems),
                                    hint="move each copy's anchor part away from the "
                                         "source first, or give pitch or offsets")

        steps = 0
        if flips:
            with app.ipc.mapped():
                b.flip_items([t.obj for t in flips])
            steps += 1
        with app.ipc.mapped():
            ids = [t.obj.id for _, t, _ in moves]
            fresh = {f.id.value: f for f in b.get_items_by_id(ids)} if ids else {}
        updated = []
        want = []
        for s, t, xf in moves:
            fp = fresh[t.obj.id.value]
            at = xf.pt(s.at)
            deg = xf.angle(s.deg)
            fp.position = live.vec((nm_to_mm(at[0]), nm_to_mm(at[1])))
            fp.orientation = live.angle(deg)
            for name in ("reference_field", "value_field"):
                _copy_field(getattr(fp.proto, name), getattr(s.obj.proto, name), xf)
            updated.append(fp)
            want.append((t.ref, fp.id, at, deg, s.bottom))
        with commit(app, b, f"replicate {source_sheet}"):
            if updated:
                b.update_items(updated)
            if remove:
                b.remove_items(remove)
            created = b.create_items(add) if add else []
        steps += 1
        verify(len(created) == len(add), "copied tracks, vias and zones")
        with app.ipc.mapped():
            after = {f.id.value: f for f in b.get_items_by_id([w[1] for w in want])} if want else {}
        for ref, fid, at, deg, bottom in want:
            got = after[fid.value]
            verify(abs(got.position.x - at[0]) <= 1 and abs(got.position.y - at[1]) <= 1,
                   f"{ref} position")
            verify(live.same_angle(got.orientation.degrees, deg), f"{ref} rotation")
            verify(live.layer_name(got.layer).startswith("B.") == bottom, f"{ref} side")
        if any(type(i).__name__ == "Zone" and i.proto.type == _zone_types()[0] for i in add):
            with app.ipc.mapped():
                b.refill_zones()
            steps += 1  # the refill is an undo step of its own
        out["changed"] = True
        if check:
            drc = drc_summary(app.cli, app.ipc, src)
            drc.pop("against_text")
            out["drc"] = drc
        return {**out, **src.describe(), "saved": False, "undo_steps": steps}

    def _area(b: Any, app, sheet: str, fps: list[Any]) -> list[tuple[float, float]]:
        """The source channel's outline: its placement rule area, else the box around
        its footprints."""
        _, rule = _zone_types()
        with app.ipc.mapped():
            zones = list(b.get_zones())
        for z in zones:
            p = z.proto
            if (p.type == rule and p.rule_area_settings.placement_enabled
                    and p.rule_area_settings.placement_source == sheet and p.outline.polygons):
                return [(n.point.x_nm, n.point.y_nm) if not n.HasField("arc")
                        else (n.arc.mid.x_nm, n.arc.mid.y_nm)
                        for n in p.outline.polygons[0].outline.nodes]
        with app.ipc.mapped():
            boxes = b.get_item_bounding_box(fps)
        if not isinstance(boxes, list):
            boxes = [boxes]
        boxes = [x for x in boxes if x is not None]
        if not boxes:
            raise errors.KicadError(errors.VERIFY_FAILED, "no bounding box for the source parts")
        return replicate.box(min(x.pos.x for x in boxes), min(x.pos.y for x in boxes),
                             max(x.pos.x + x.size.x for x in boxes),
                             max(x.pos.y + x.size.y for x in boxes), grow=mm_to_nm(0.5))

