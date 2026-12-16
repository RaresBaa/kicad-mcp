"""pcb_update_from_schematic: KiCad's Update PCB from Schematic (F8), over the API."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..model.netlist import parse_netlist
from ..services import live, pcbsync
from ..services.live import commit, layer_id, verify
from ..units import mm_to_nm, nm_to_mm

BoardPath = Annotated[str | None, Field(
    description=".kicad_pcb or project open in KiCad; omit for the open board")]


def _have(fp: Any) -> pcbsync.Have:
    from kipy.proto.board import board_types_pb2 as t
    p = fp.proto
    fields = {}
    for a in p.definition.items:
        if a.type_url.endswith(".Field"):
            f = t.Field()
            a.Unpack(f)
            fields[f.name] = f.text.text.text
    lid = p.definition.id
    return pcbsync.Have(
        uuid=fp.id.value, ref=live.ref_of(fp),
        fpid=f"{lid.library_nickname}:{lid.entry_name}",
        value=p.value_field.text.text.text, datasheet=p.datasheet_field.text.text.text,
        description=p.description_field.text.text.text,
        path=[k.value for k in p.symbol_path.path],
        dnp=p.attributes.do_not_populate, exclude_bom=p.attributes.exclude_from_bill_of_materials,
        board_only=p.attributes.not_in_schematic, locked=fp.locked,
        pads=[(pad.number, pad.net.name) for pad in fp.definition.pads],
        fields=fields, obj=fp)


def _custom_field(fp: Any, name: str, value: str) -> Any:
    from google.protobuf import any_pb2
    from kipy.proto.board import board_types_pb2 as t
    f = t.Field()
    f.name, f.visible = name, False
    f.text.layer = t.BL_F_Fab
    f.text.text.text = value
    f.text.text.position.CopyFrom(fp.position)
    attrs = f.text.text.attributes
    attrs.size.x_nm = attrs.size.y_nm = mm_to_nm(1.0)
    attrs.stroke_width.value_nm = mm_to_nm(0.15)
    attrs.visible = False
    a = any_pb2.Any()
    a.Pack(f)
    return a


def _symbol_data(p: Any, c: Any) -> None:
    """Copy what the schematic decides into a footprint proto (new or existing)."""
    p.reference_field.text.text.text = c.ref
    p.value_field.text.text.text = c.value
    p.datasheet_field.text.text.text = c.fields.get("Datasheet", "") or ""
    p.description_field.text.text.text = c.fields.get("Description", "") or ""
    p.attributes.do_not_populate = c.dnp
    p.attributes.exclude_from_bill_of_materials = c.exclude_from_bom
    del p.symbol_path.path[:]
    for u in c.path:
        p.symbol_path.path.add().value = u


def register(app) -> None:
    @app.tool("edit", title="Update PCB from Schematic", idempotent=True)
    def pcb_update_from_schematic(
            board: BoardPath = None,
            dry_run: Annotated[bool, Field(
                description="Only list what would change")] = False,
            delete_extra: Annotated[bool, Field(
                description="Delete footprints whose symbol is gone from the schematic "
                            "(board-only and locked footprints are never deleted)")] = False,
            replace_footprints: Annotated[bool, Field(
                description="Swap footprints whose schematic Footprint field changed, "
                            "keeping position, rotation and side")] = True,
            check: Annotated[bool, Field(
                description="Run KiCad's schematic parity check afterwards")] = True,
            ) -> dict[str, Any]:
        """Bring the open board in line with its schematic, like KiCad's Update PCB from
        Schematic (F8): adds missing footprints (in rows below the board), swaps changed
        footprints, updates references, values, Datasheet, Description, DNP and pad nets,
        and lists or deletes footprints whose symbol is gone. Footprints are matched by
        symbol, then by reference. One undo step in KiCad (plus one per swapped footprint
        on the bottom side); nothing is saved until pcb_save. The schematic is read from
        the file, so unsaved schematic edits are not seen."""
        src = live.require_live(app, board)
        b = src.board
        sch = src.path.with_suffix(".kicad_sch")
        if not sch.is_file():
            raise errors.KicadError(errors.NOT_FOUND, f"no schematic {sch.name} next to the board")
        nl = parse_netlist(app.cli.netlist(sch))
        with app.ipc.mapped():
            haves = [_have(fp) for fp in b.get_footprints()]
        plan = pcbsync.plan(nl, haves)
        if not replace_footprints:
            plan.problems += [f"{c.ref}: footprint is {h.fpid}, the schematic says "
                              f"{c.footprint} (not swapped: replace_footprints=false)"
                              for h, c in plan.replace]
            plan.replace = []
        report = pcbsync.describe(plan)
        if dry_run or plan.empty:
            return {**report, "dry_run": dry_run, "changed": False, **src.describe(),
                    "saved": False, "undo_steps": 0}

        builds: list[tuple[Any, Any, pcbsync.Have | None]] = []
        boxes = []
        for c in plan.add:
            try:
                nick, root = pcbsync.load_footprint(c.footprint, src.path.parent)
            except errors.KicadError as e:
                plan.problems.append(f"{c.ref}: {e.message}")
                continue
            builds.append((c, (nick, root), None))
            boxes.append(pcbsync.extent(root))
        for h, c in plan.replace:
            try:
                nick, root = pcbsync.load_footprint(c.footprint, src.path.parent)
            except errors.KicadError as e:
                plan.problems.append(f"{c.ref}: {e.message}")
                continue
            builds.append((c, (nick, root), h))
        spots = iter(pcbsync.shelf(boxes, *_free_area(b, app)))

        from kipy.board_types import FootprintInstance

        from ..services import fpbuild
        protos, flips = [], []
        for c, (nick, root), old in builds:
            if old is None:
                at, deg = next(spots), 0.0
                at_nm = (mm_to_nm(at[0]), mm_to_nm(at[1]))
            else:
                at_nm = (old.obj.position.x, old.obj.position.y)
                deg = old.obj.orientation.degrees
                if _bottom(old.obj):
                    flips.append((c.ref, deg))
                    deg = 180 - deg  # undone by the flip that follows
            pins = {k: v for k, v in nl.pins_of(c.ref).items() if v}
            pads = {p.value(0) for p in root.lists("pad")}
            unknown = sorted(set(pins) - pads, key=pcbsync.natural)
            if unknown:
                plan.problems.append(f"{c.ref}: footprint {c.footprint} has no pad "
                                     f"{', '.join(unknown)} for the symbol's pins")
            with app.ipc.mapped():
                proto, skipped = fpbuild.build(
                    root, nick, at_nm, deg, c.ref, c.value,
                    {k: v for k, v in pins.items() if k in pads}, lambda n: layer_id(b, n))
            if skipped:
                plan.problems.append(f"{c.ref}: left out of the footprint: "
                                     f"{', '.join(sorted(set(skipped)))}")
            _symbol_data(proto, c)
            proto.symbol_sheet_name = c.sheet
            proto.symbol_sheet_filename = c.sheet_file
            for name, value in pcbsync.custom_fields(c).items():
                proto.definition.items.append(_custom_field(proto, name, value))
            protos.append(FootprintInstance(proto))

        steps = 0
        deleted = []
        with commit(app, b, "update from schematic"):
            changed = []
            for u in plan.update:
                fp = u.have.obj
                _symbol_data(fp.proto, u.comp)
                for pad in fp.definition.pads:
                    if pad.number in u.pad_nets:
                        pad.proto.net.Clear()
                        if u.pad_nets[pad.number]:
                            pad.proto.net.name = u.pad_nets[pad.number]
                changed.append(fp)
            if changed:
                b.update_items(changed)
            gone = [h.obj for _, _, h in builds if h is not None]
            if delete_extra:
                deleted = [h for h in plan.extra if not h.locked]
                gone += [h.obj for h in deleted]
            if gone:
                b.remove_items(gone)
            created = b.create_items(protos) if protos else []
        steps += 1
        verify(len(created) == len(protos), "footprints created")
        with app.ipc.mapped():
            by_ref = {live.ref_of(fp): fp for fp in b.get_footprints()}
            bottom = [by_ref[r] for r, _ in flips if r in by_ref]
            if bottom:
                b.flip_items(bottom)
                steps += 1
                by_ref = {live.ref_of(fp): fp for fp in b.get_footprints()}
        fix = [(by_ref[r], deg) for r, deg in flips
               if r in by_ref and not live.same_angle(by_ref[r].orientation.degrees, deg)]
        if fix:
            with commit(app, b, "rotate swapped footprints"):  # KiCad set to flip left-right
                for fp, deg in fix:
                    fp.orientation = live.angle(deg)
                b.update_items([fp for fp, _ in fix])
            steps += 1

        with app.ipc.mapped():
            after = pcbsync.plan(nl, [_have(fp) for fp in b.get_footprints()])
        failed = {p.split(":")[0] for p in plan.problems}
        left = ([c.ref for c in after.add if c.ref not in failed]
                + [u.comp.ref for u in after.update]
                + [c.ref for _, c in after.replace if c.ref not in failed])
        verify(not left, f"update of {', '.join(left)}")

        out: dict[str, Any] = {**pcbsync.describe(plan), "changed": True}
        if deleted:
            out["deleted"] = [h.ref for h in deleted]
            out["extra"] = [e for e in out.get("extra", []) if e["ref"] not in out["deleted"]]
            if not out["extra"]:
                out.pop("extra")
        if plan.add:
            out["note"] = ("new footprints are in rows below the board: place them "
                           "(pcb_place, pcb_move) before routing")
        if check:
            from ..services.sources import board_file_for_cli
            with board_file_for_cli(app.ipc, src) as path:
                parity = app.cli.drc(path, schematic_parity=True).get("schematic_parity", [])
            out["parity_issues"] = len(parity)
            if parity:
                out["parity"] = [v.get("description", "") + ": " + "; ".join(
                    i.get("description", "") for i in v.get("items", []))
                    for v in parity[:20]]
        return {**out, **src.describe(), "saved": False, "undo_steps": steps}

    @app.tool("edit", title="Update footprints from library", idempotent=True)
    def pcb_update_footprint_from_lib(
            refs: Annotated[list[str] | None, Field(
                description="References to update; default every footprint that differs "
                            "from its library copy")] = None,
            footprint: Annotated[str | None, Field(
                description="Library footprint (lib:name) to switch them to instead, like "
                            "KiCad's Change Footprint; needs refs")] = None,
            reset_text: Annotated[bool, Field(
                description="Place reference and value text as in the library instead of "
                            "keeping their board placement")] = False,
            board: BoardPath = None,
            dry_run: Annotated[bool, Field(
                description="Only list what would change")] = False,
            check: Annotated[bool, Field(
                description="Compare the updated footprints with the library again "
                            "afterwards")] = True,
            ) -> dict[str, Any]:
        """Reload footprints on the open board from their library, like KiCad's Update
        Footprints from Library, or swap them for another library footprint (Change
        Footprint). Position, rotation, side, lock, pad nets, fields, DNP/BOM/position-file
        flags, overrides set on the board and the schematic link are kept; pads, graphics,
        3D models and the other attributes come from the library. Which footprints differ
        is decided by KiCad's own library check. One undo step (plus up to two for
        bottom-side footprints); nothing is saved until pcb_save. Tracks stay where they
        were: run pcb_drc afterwards."""
        from ..services.sources import board_file_for_cli
        if footprint and not refs:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "footprint needs refs",
                                    hint="name the references to switch to it")
        src = live.require_live(app, board)
        b = src.board
        with app.ipc.mapped():
            haves = {h.ref: h for h in (_have(fp) for fp in b.get_footprints())}
        unknown = [r for r in refs or [] if r not in haves]
        if unknown:
            raise errors.KicadError(errors.NOT_FOUND, f"not on the board: {', '.join(unknown)}")

        def lib_check() -> tuple[dict[str, str], list[str]]:
            with board_file_for_cli(app.ipc, src) as path:
                return pcbsync.library_check(app.cli, path, src.path.parent)

        problems: list[str] = []
        up_to_date: list[str] = []
        if footprint:
            targets = list(dict.fromkeys(refs or []))
        else:
            differ, problems = lib_check()
            if refs:
                targets = [r for r in dict.fromkeys(refs) if r in differ]
                up_to_date = [r for r in refs if r not in differ
                              and not any(p.startswith(f"{r}:") for p in problems)]
            else:
                targets = sorted(differ, key=pcbsync.natural)
        plan = [{"ref": r, "from": haves[r].fpid, "to": footprint or haves[r].fpid}
                for r in targets]
        base: dict[str, Any] = {"updated": plan}
        if up_to_date:
            base["up_to_date"] = up_to_date
        if dry_run or not targets:
            out = {**base, "dry_run": dry_run, "changed": False}
            if problems:
                out["problems"] = problems
            return {**out, **src.describe(), "saved": False, "undo_steps": 0}

        from kipy.board_types import FootprintInstance
        from kipy.proto.board import board_types_pb2 as t

        from ..services import fpbuild
        protos, kept, lost = [], [], {}
        for r in targets:
            h = haves[r]
            try:
                nick, root = pcbsync.load_footprint(footprint or h.fpid, src.path.parent)
            except errors.KicadError as e:
                problems.append(f"{r}: {e.message}")
                continue
            old = h.obj.proto
            bottom = _bottom(h.obj)
            deg = h.obj.orientation.degrees
            pads = {p.value(0) for p in root.lists("pad")}
            nets = {n: net for n, net in h.pads if n and net and n in pads}
            gone = sorted({f"{n} ({net})" for n, net in h.pads if n and net and n not in pads},
                          key=pcbsync.natural)
            if gone:
                lost[r] = gone
            with app.ipc.mapped():
                proto, skipped = fpbuild.build(
                    root, nick, (old.position.x_nm, old.position.y_nm),
                    180 - deg if bottom else deg,  # the flip that follows turns it back
                    h.ref, h.value, nets, lambda n: layer_id(b, n))
            if skipped:
                problems.append(f"{r}: left out of the footprint: "
                                f"{', '.join(sorted(set(skipped)))}")
            _keep_board_data(proto, old)
            for a in old.definition.items:
                if a.type_url.endswith(".Field"):
                    f = t.Field()
                    a.Unpack(f)
                    f.ClearField("id")
                    f.text.ClearField("id")
                    if bottom:
                        _unflip_text(f.text, old.position.x_nm, b)
                    a2 = type(a)()
                    a2.Pack(f)
                    proto.definition.items.append(a2)
            if not reset_text and not bottom:
                for name in ("reference_field", "value_field"):
                    _keep_placement(getattr(proto, name), getattr(old, name))
            protos.append(FootprintInstance(proto))
            kept.append((h, bottom, deg))

        steps = 0
        with commit(app, b, "update footprints from library"):
            b.remove_items([h.obj for h, _, _ in kept])
            created = b.create_items(protos) if protos else []
        steps += 1
        verify(len(created) == len(protos), "footprints created")
        flips = [h.ref for h, bottom, _ in kept if bottom]
        with app.ipc.mapped():
            by_ref = {live.ref_of(fp): fp for fp in b.get_footprints()}
            if flips:
                b.flip_items([by_ref[r] for r in flips if r in by_ref])
                steps += 1
                by_ref = {live.ref_of(fp): fp for fp in b.get_footprints()}
        fix = []
        for h, bottom, deg in kept:
            fp = by_ref.get(h.ref)
            if fp is None or not bottom:
                continue
            turn = not live.same_angle(fp.orientation.degrees, deg)
            if turn:
                fp.orientation = live.angle(deg)
            if not reset_text:
                for name in ("reference_field", "value_field"):
                    _keep_placement(getattr(fp.proto, name), getattr(h.obj.proto, name))
            if turn or not reset_text:
                fix.append(fp)
        if fix:
            with commit(app, b, "update footprints from library"):
                b.update_items(fix)
            steps += 1

        with app.ipc.mapped():
            after = {h.ref: h for h in (_have(fp) for fp in b.get_footprints())}
        for h, bottom, deg in kept:
            a = after.get(h.ref)
            verify(a is not None, f"{h.ref} on the board")
            p = a.obj
            verify(live.same_point(p.position, h.obj.position), f"{h.ref} position")
            verify(live.same_angle(p.orientation.degrees, deg), f"{h.ref} rotation")
            verify(_bottom(p) == bottom, f"{h.ref} side")
            want = {n: net for n, net in h.pads if n and net}
            got = {n: net for n, net in a.pads if n in want}
            verify(all(got.get(n) == net for n, net in want.items() if n in got),
                   f"{h.ref} pad nets")

        out: dict[str, Any] = {**base, "changed": True}
        out["updated"] = [e for e in plan if e["ref"] in {h.ref for h, _, _ in kept}]
        if lost:
            out["pads_gone"] = lost
        if check:
            differ, _ = lib_check()
            still = [h.ref for h, _, _ in kept if h.ref in differ]
            if still:
                out["still_differ"] = still
        if problems:
            out["problems"] = problems
        return {**out, **src.describe(), "saved": False, "undo_steps": steps}

    def _free_area(b: Any, app) -> tuple[tuple[float, float], float]:
        """Where new footprints go: rows starting 5 mm below the board outline."""
        from kipy.proto.board.board_types_pb2 import BL_Edge_Cuts
        with app.ipc.mapped():
            items = [s for s in b.get_shapes() if s.layer == BL_Edge_Cuts]
            items = items or list(b.get_footprints())
            boxes = b.get_item_bounding_box(items) if items else []
        if not isinstance(boxes, list):
            boxes = [boxes]
        boxes = [x for x in boxes if x is not None]
        if not boxes:
            return (100.0, 100.0), 100.0
        x0 = min(x.pos.x for x in boxes)
        x1 = max(x.pos.x + x.size.x for x in boxes)
        y1 = max(x.pos.y + x.size.y for x in boxes)
        return (nm_to_mm(x0), nm_to_mm(y1) + 5.0), max(nm_to_mm(x1 - x0), 50.0)


def _bottom(fp: Any) -> bool:
    return live.layer_name(fp.layer).startswith("B.")


def _keep_board_data(new: Any, old: Any) -> None:
    """What the board decides rather than the library: schematic link, BOM and DNP flags,
    lock, the overrides set on the board, field contents."""
    from kipy.proto.board import board_types_pb2 as t
    for name in ("datasheet_field", "description_field"):
        getattr(new, name).text.text.text = getattr(old, name).text.text.text
    for o in (new.overrides, new.definition.overrides):
        for f, v in old.overrides.ListFields():
            if f.name == "zone_connection":
                if v not in (t.ZCS_UNKNOWN, t.ZCS_INHERITED):
                    o.zone_connection = v
            else:
                getattr(o, f.name).CopyFrom(v)
    for name in ("symbol_path", "variants", "symbol_sheet_name",
                 "symbol_sheet_filename", "symbol_footprint_filters", "symbol_units", "locked"):
        new.ClearField(name)
        if old.DESCRIPTOR.fields_by_name[name].message_type is None:
            setattr(new, name, getattr(old, name))
        elif isinstance(getattr(old, name), Sequence):
            getattr(new, name).extend(getattr(old, name))
        else:
            getattr(new, name).CopyFrom(getattr(old, name))
    for attrs in (new.attributes, new.definition.attributes):
        for flag in ("not_in_schematic", "exclude_from_position_files",
                     "exclude_from_bill_of_materials", "do_not_populate"):
            setattr(attrs, flag, getattr(old.attributes, flag))


def _keep_placement(dst: Any, src: Any) -> None:
    text = dst.text.text.text
    dst.text.text.CopyFrom(src.text.text)
    dst.text.text.text = text
    dst.text.layer = src.text.layer
    dst.visible = src.visible


def _unflip_text(text: Any, px: int, b: Any) -> None:
    """Where a bottom-side text goes on the front copy, so KiCad's flip (mirror across
    the footprint's x, angle negated) puts it back where it was."""
    pos = text.text.position
    pos.x_nm = 2 * px - pos.x_nm
    a = text.text.attributes
    a.angle.value_degrees = -a.angle.value_degrees % 360
    a.mirrored = False
    name = live.layer_name(text.layer)
    if name.startswith("B."):
        text.layer = layer_id(b, "F." + name[2:])
