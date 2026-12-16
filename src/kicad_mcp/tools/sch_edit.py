"""sch_ tools (write side): place, connect, wire, label, fields, move, annotate, sheets.

KiCad 10 has no schematic API, so these edit the files, and only when no KiCad has
the schematic open. Every edit is checked by loading the result with kicad-cli
(its netlist); if that fails or the connections are not what was asked for, the old
files are put back.
"""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors
from ..backends import sexpr
from ..backends.sexpr import Sym
from ..model.library import symbol_info
from ..model.netlist import Netlist, parse_netlist
from ..services import skidlimport
from ..services.schedit import SchematicEdit, load_lib_symbol, same, snap, symbol_pins
from .schematic import SchPath, root_schematic

Point = Annotated[list[float], Field(min_length=2, max_length=2, description="[x, y] in mm")]
Sheet = Annotated[str | None, Field(
    description="Sheet path, name or file; default the root sheet")]

NOTE = "written to the files; KiCad must not have the schematic open (no undo here)"


def _auto(name: str) -> bool:
    return name.startswith(("Net-(", "unconnected-("))


def _matches(net: str, text: str, kind: str) -> bool:
    esc = text.replace("/", "{slash}")
    if kind == "global":
        return net == esc
    return net == esc or net.endswith("/" + esc)


def _connections(nl: Netlist) -> dict[tuple[str, str], tuple[str, frozenset]]:
    out = {}
    for net in nl.nets.values():
        members = frozenset((n.ref, n.pin) for n in net.nodes)
        for n in net.nodes:
            out[(n.ref, n.pin)] = (net.name, members)
    return out


def _diff(before: Netlist, after: Netlist, skip: set[str] = frozenset()) -> list[dict[str, Any]]:
    """Pins whose set of connected pins changed."""
    a, b = _connections(before), _connections(after)
    out = []
    for key in sorted(set(a) | set(b)):
        if key[0] in skip:
            continue
        old, new = a.get(key), b.get(key)
        if old is None or new is None or old[1] != new[1]:
            out.append({"pin": f"{key[0]}.{key[1]}", "was": old[0] if old else None,
                        "now": new[0] if new else None})
    return out


def register(app) -> None:
    def netlist(root: Path) -> Netlist:
        return parse_netlist(app.cli.netlist(root))

    def commit(ed: SchematicEdit, root: Path, check=None) -> tuple[list[str], Netlist]:
        holder: dict[str, Netlist] = {}

        def validate() -> None:
            holder["nl"] = netlist(root)
            if check is not None:
                check(holder["nl"])
        files = ed.save(validate)
        return files, holder["nl"]

    def result(ed: SchematicEdit, files: list[str], **extra: Any) -> dict[str, Any]:
        out = {"saved": files, **extra, "note": NOTE}
        if ed.notes:
            out["notes"] = ed.notes
        return out

    @app.tool("edit", idempotent=False, title="Place a schematic symbol")
    def sch_place_symbol(
            schematic: SchPath,
            lib_id: Annotated[str, Field(description="Library:Symbol, e.g. Device:R")],
            ref: Annotated[str | None, Field(description="Reference; default the next free one")] = None,
            value: str | None = None,
            footprint: Annotated[str | None, Field(description="Library:Footprint")] = None,
            at: Annotated[list[float] | None, Field(
                description="[x, y] mm (snapped to 1.27); default the first free spot")] = None,
            rotation: Annotated[float, Field(description="0, 90, 180 or 270")] = 0,
            mirror: Annotated[Literal["x", "y"] | None, Field(
                description="x flips vertically, y horizontally")] = None,
            unit: Annotated[int, Field(description="Unit of a multi-unit part, from 1")] = 1,
            fields: Annotated[dict[str, str] | None, Field(
                description="Extra or overriding fields, e.g. {'MPN': '…', 'Datasheet': '…'}")] = None,
            sheet: Sheet = None) -> dict[str, Any]:
        """Place a library symbol: it is copied into the schematic's symbol cache and
        gets a reference for every place its sheet is used. Returns the pins with
        their positions, for wiring or sch_connect."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        sh = ed.sheet(sheet)
        if ref and ref[-1:].isdigit() and ref in ed.all_refs():
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{ref} is already used",
                                    hint="omit ref to get the next free one")
        f = dict(fields or {})
        if value is not None:
            f["Value"] = value
        if footprint is not None:
            f["Footprint"] = footprint
        node, ref = ed.place_symbol(sh, lib_id, at, rotation, mirror, unit, ref, f)
        lib = ed.lib_of(sh.root, node)

        def check(nl: Netlist) -> None:
            info = symbol_info(lib)
            if not info.power and lib.get("on_board") != "no" and ref not in nl.components:
                raise errors.KicadError(errors.VERIFY_FAILED, f"{ref} is not in KiCad's netlist")
        files, _ = commit(ed, root, check)
        return result(ed, files, ref=ref, uuid=node.get("uuid"), sheet=sh.path,
                      at=node.find("at").nums(),
                      pins=[{"number": p.number, "name": p.name, "type": p.type,
                             "at": [p.x, p.y], "points": p.out} for p in symbol_pins(node, lib)])

    @app.tool("edit", title="Connect pins with net labels")
    def sch_connect(
            schematic: SchPath,
            pins: Annotated[list[str], Field(
                description="REF.PIN (number or unique name), e.g. ['U1.3', 'R4.1']; "
                            "SHEETNAME.PIN for a pin of a hierarchical sheet")],
            net: Annotated[str, Field(description="Net name; the label text")],
            kind: Annotated[Literal["local", "global"], Field(
                description="local: within the sheet; global: across all sheets")] = "local",
            stub: Annotated[float, Field(description="Wire from the pin to the label, mm")] = 2.54,
            force: Annotated[bool, Field(
                description="Also connect pins already on another named net (merges the nets)")] = False,
            ) -> dict[str, Any]:
        """Connect pins by putting a net label on each (at the end of a short wire
        leading away from the part), so no routing is needed. KiCad's netlist is
        checked afterwards: every pin must end up on the net."""
        root = root_schematic(schematic)
        if not net.strip():
            raise errors.KicadError(errors.INVALID_ARGUMENT, "net name is empty")
        before = netlist(root)
        ed = SchematicEdit(root)
        label_kind = "global_label" if kind == "global" else "label"
        targets, skipped, conflicts = [], [], []
        for spec in pins:
            sh, sym, pin = ed.pin(spec)
            if sym.head == "sheet":
                targets.append((sh, spec.rsplit(".", 1)[0], pin))
                continue
            ref = ed.ref_of(sym, sh)
            cur = before.pin_net(ref, pin.number)
            if cur is not None and _matches(cur.name, net, kind):
                skipped.append(f"{ref}.{pin.number}")
                continue
            if cur is not None and not _auto(cur.name) and not force:
                conflicts.append(f"{ref}.{pin.number} is on {cur.name}")
            targets.append((sh, ref, pin))
        if conflicts:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "; ".join(conflicts),
                                    hint="pass force=true to merge those nets")
        placed = []
        for sh, ref, pin in targets:
            if ed.things_at(sh.root, pin.xy)["no_connect"]:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"{ref}.{pin.number} has a no-connect flag")
            uid, end = ed.label_pin(sh, pin, label_kind, net, stub)
            placed.append({"pin": f"{ref}.{pin.number}", "label": uid, "at": list(end)})
        if not targets:
            return {"saved": [], "already_connected": skipped, "note": "nothing to do"}
        want = {(ref, pin.number) for _, ref, pin in targets if ref in ed.all_refs()}
        found: dict[str, Any] = {"net": None, "pins": []}

        def check(nl: Netlist) -> None:
            if not want:
                return
            nets = {(r, n): nl.pin_net(r, n) for r, n in want}
            names = {v.name if v else None for v in nets.values()}
            if len(names) != 1 or None in names or not _matches(next(iter(names)), net, kind):
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "KiCad's netlist does not show the pins connected; "
                                        "the files were restored",
                                        nets={f"{r}.{n}": v.name if v else None
                                              for (r, n), v in nets.items()})
            found["net"] = next(iter(names))
            found["pins"] = [f"{n.ref}.{n.pin}" for n in nl.nets[found["net"]].nodes]
        files, _ = commit(ed, root, check)
        return result(ed, files, net=found["net"], connected=placed,
                      already_connected=skipped, pins_on_net=found["pins"])

    @app.tool("edit", title="Add power symbols")
    def sch_add_power(
            schematic: SchPath,
            symbol: Annotated[str, Field(description="Power symbol, e.g. GND, +3V3 or power:VCC")],
            pins: Annotated[list[str] | None, Field(description="REF.PIN to attach one to each")] = None,
            at: Annotated[list[float] | None, Field(description="[x, y] for a free-standing one")] = None,
            rotation: float = 0,
            stub: float = 2.54,
            sheet: Sheet = None) -> dict[str, Any]:
        """Put a power symbol on each pin (on a short wire, turned to point away from
        the part), or one at a point. The netlist must then show the pins on that net."""
        root = root_schematic(schematic)
        lib_id = symbol if ":" in symbol else f"power:{symbol}"
        lib = load_lib_symbol(lib_id, root.parent)
        info = symbol_info(lib)
        if not info.power or not info.pins:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{lib_id} is not a power symbol")
        net = info.properties.get("Value") or lib_id.split(":")[1]
        lp = info.pins[0]
        if not pins and at is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give pins or at")
        before = netlist(root) if pins else None
        ed = SchematicEdit(root)
        placed, skipped, want = [], [], set()

        for spec in pins or []:
            sh, sym, pin = ed.pin(spec)
            ref = ed.ref_of(sym, sh)
            cur = before.pin_net(ref, pin.number)
            if cur is not None and _matches(cur.name, net, "global"):
                skipped.append(f"{ref}.{pin.number}")
                continue
            node, pref = ed.power_pin(sh, pin, lib_id, stub)
            want.add((ref, pin.number))
            placed.append({"pin": f"{ref}.{pin.number}", "ref": pref, "uuid": node.get("uuid")})
        if at is not None:
            node, pref = ed.place_power(ed.sheet(sheet), lib_id, [snap(at[0]), snap(at[1])],
                                        (rotation + (lp["at"][2] if len(lp["at"]) > 2 else 0)) % 360)
            placed.append({"ref": pref, "uuid": node.get("uuid"), "at": node.find("at").nums()})
        if not placed:
            return {"saved": [], "already_connected": skipped, "note": "nothing to do"}

        def check(nl: Netlist) -> None:
            bad = {f"{r}.{n}": (v.name if v else None)
                   for r, n in want if not (v := nl.pin_net(r, n)) or not v.name.endswith(net)}
            if bad:
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        f"pins not on {net}; the files were restored", nets=bad)
        files, _ = commit(ed, root, check)
        return result(ed, files, net=net, placed=placed, already_connected=skipped)

    @app.tool("edit", title="Mark pins not connected")
    def sch_no_connect(schematic: SchPath,
                       pins: Annotated[list[str], Field(description="REF.PIN list")]) -> dict[str, Any]:
        """Put a no-connect flag on each pin end (pins with anything attached are refused)."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        placed = []
        for spec in pins:
            sh, sym, pin = ed.pin(spec)
            t = ed.things_at(sh.root, pin.xy)
            if t["no_connect"]:
                continue
            if sym.head == "sheet" and not t["wire_ends"] and not t["labels"]:
                t["pins"] = []
            if t["wire_ends"] or t["labels"] or len(t["pins"]) > 1:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"{spec} is connected")
            placed.append({"pin": spec, "uuid": ed.add_no_connect(sh, pin.xy)})
        if not placed:
            return {"saved": [], "note": "nothing to do"}
        files, _ = commit(ed, root)
        return result(ed, files, placed=placed)

    @app.tool("edit", idempotent=False, title="Draw schematic wires")
    def sch_add_wire(schematic: SchPath,
                     points: Annotated[list[Point], Field(min_length=2,
                                       description="Polyline [[x, y], …] in mm")],
                     sheet: Sheet = None) -> dict[str, Any]:
        """Draw wires through the points. Wires are split where they cross a pin end,
        wire end or label, and a wire ending on the middle of another splits it and
        gets a junction, so everything touching connects."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        sh = ed.sheet(sheet)
        off = [p for p in points if not same(p, (snap(p[0]), snap(p[1])))]
        if off:
            ed.notes.append(f"{len(off)} point(s) off the 1.27 mm grid; pins are on it, "
                            "so those ends may not connect")
        ids = []
        for a, b in zip(points, points[1:]):
            ids += ed.add_wire(sh, a, b)
        files, _ = commit(ed, root)
        return result(ed, files, wires=ids)

    @app.tool("edit", idempotent=False, title="Add a net label")
    def sch_add_label(schematic: SchPath, text: str, at: Point,
                      kind: Annotated[Literal["local", "global", "hierarchical"], Field()] = "local",
                      angle: Annotated[float, Field(
                          description="Direction the text runs: 0 right, 90 up, 180 left, 270 down")] = 0,
                      shape: Annotated[Literal["input", "output", "bidirectional", "tri_state",
                                               "passive"], Field(
                          description="For global and hierarchical labels")] = "bidirectional",
                      sheet: Sheet = None) -> dict[str, Any]:
        """Place a label at a point (it connects to a wire end, wire or pin there)."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        k = {"local": "label", "global": "global_label", "hierarchical": "hierarchical_label"}[kind]
        uid = ed.add_label(ed.sheet(sheet), k, text, (snap(at[0]), snap(at[1])), angle, shape)
        files, _ = commit(ed, root)
        return result(ed, files, uuid=uid)

    @app.tool("edit", idempotent=False, title="Add a junction")
    def sch_add_junction(schematic: SchPath, at: Point, sheet: Sheet = None) -> dict[str, Any]:
        """Add a junction dot, splitting a wire that passes through the point."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        sh = ed.sheet(sheet)
        pt = (snap(at[0]), snap(at[1]))
        uid = ed.add_junction(sh, pt)
        ed.attach(sh, pt)
        files, _ = commit(ed, root)
        return result(ed, files, uuid=uid)

    @app.tool("edit", idempotent=False, title="Add schematic text")
    def sch_add_text(schematic: SchPath, text: str, at: Point,
                     size: Annotated[float, Field(description="Text height, mm")] = 1.27,
                     angle: float = 0,
                     box: Annotated[list[float] | None, Field(
                         min_length=2, max_length=2,
                         description="Width and height, mm: a framed text box with `at` as "
                                     "its top-left corner, the text wrapping inside")] = None,
                     sheet: Sheet = None) -> dict[str, Any]:
        """Add a free text note or a framed text box (no electrical meaning)."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        if box is not None and min(box) <= 0:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "box needs a positive width and height")
        uid = (ed.add_text_box(ed.sheet(sheet), text, at, box, size, angle) if box
               else ed.add_text(ed.sheet(sheet), text, at, size, angle))
        files, _ = commit(ed, root)
        return result(ed, files, uuid=uid)

    @app.tool("edit", title="Set symbol fields")
    def sch_set_fields(
            schematic: SchPath,
            refs: Annotated[list[str], Field(description="References or globs, e.g. ['R*', 'C3']")],
            fields: Annotated[dict[str, str | None] | None, Field(
                description="Field values; null removes a custom field. Reference renames "
                            "(one symbol only)")] = None,
            flags: Annotated[dict[str, bool] | None, Field(
                description="dnp, in_bom, on_board, exclude_from_sim, in_pos_files")] = None,
            ) -> dict[str, Any]:
        """Bulk-edit fields (Value, Footprint, Datasheet, MPN, LCSC, …) and flags on
        symbols, all units included."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        fields, flags = dict(fields or {}), dict(flags or {})
        bad = set(flags) - {"dnp", "in_bom", "on_board", "exclude_from_sim", "in_pos_files"}
        if bad:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown flags {sorted(bad)}")
        all_refs = sorted(r for r in ed.all_refs() if r)
        chosen = [r for r in all_refs if any(fnmatch.fnmatchcase(r, g) for g in refs)]
        if not chosen:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbols match {refs}")
        rename = fields.pop("Reference", None)
        if rename is not None:
            if len(chosen) != 1:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        "Reference can be set on one symbol at a time")
            if rename in all_refs:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"{rename} is already used")
        changes: dict[str, dict[str, str]] = {}
        done: set[int] = set()
        for ref in chosen:
            for sh, sym in ed.symbols(ref):
                if id(sym) not in done:
                    done.add(id(sym))
                    for name, value in fields.items():
                        what = ed.set_field(sym, name, value)
                        if what not in ("unchanged", "absent"):
                            changes.setdefault(ref, {})[name] = what
                    for flag, on in flags.items():
                        if sym.get(flag) != ("yes" if on else "no"):
                            _set_flag(sym, flag, on)
                            changes.setdefault(ref, {})[flag] = "set"
                if rename is not None:
                    ed.set_ref(sym, sh, rename)
                    changes.setdefault(ref, {})["Reference"] = rename
                ed.touch(sh)
        if not changes:
            return {"saved": [], "matched": chosen, "note": "nothing changed"}
        files, _ = commit(ed, root)
        return result(ed, files, changed=changes)

    @app.tool("edit", title="Move a schematic symbol")
    def sch_move(
            schematic: SchPath, ref: str,
            at: Annotated[list[float] | None, Field(description="New [x, y], mm")] = None,
            by: Annotated[list[float] | None, Field(description="Offset [dx, dy], mm")] = None,
            rotation: Annotated[float | None, Field(description="New angle: 0, 90, 180, 270")] = None,
            mirror: Annotated[Literal["x", "y", "none"] | None, Field(
                description="Set the mirror; 'none' clears it")] = None,
            unit: Annotated[int | None, Field(description="Which unit, for multi-unit parts")] = None,
            drag: Annotated[bool, Field(
                description="Bring along label stubs on its pins and stretch other wires "
                            "ending on them")] = True) -> dict[str, Any]:
        """Move, rotate or mirror a placed symbol. The result lists every pin whose
        connections changed, according to KiCad's netlist."""
        root = root_schematic(schematic)
        if at is None and by is None and rotation is None and mirror is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "nothing to do")
        before = netlist(root)
        ed = SchematicEdit(root)
        hits = ed.symbols(ref)
        if unit is not None:
            hits = [h for h in hits if int(h[1].get_num("unit", 1) or 1) == unit]
        if len({id(s) for _, s in hits}) != 1:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{ref} is placed {len(hits)} times; pass unit=")
        sh, sym = hits[0]
        cur = sym.find("at").nums()
        pos = at if at is not None else ([cur[0] + by[0], cur[1] + by[1]] if by else None)
        m: Any = False if mirror is None else (None if mirror == "none" else mirror)
        stats = ed.transform_symbol(sh, sym, pos, rotation, m, drag)
        files, after = commit(ed, root)
        diff = _diff(before, after)
        return result(ed, files, ref=ref, at=sym.find("at").nums(), mirror=sym.get("mirror"),
                      dragged=stats, connectivity_changes=diff[:100])

    @app.tool("edit", destructive=True, title="Delete from the schematic")
    def sch_delete(schematic: SchPath,
                   refs: Annotated[list[str] | None, Field(description="Symbols (all units)")] = None,
                   uuids: Annotated[list[str] | None, Field(
                       description="Wires, labels, junctions, texts, symbols or sheets by uuid")] = None,
                   ) -> dict[str, Any]:
        """Delete symbols or items. Lists the pins whose connections changed."""
        root = root_schematic(schematic)
        if not refs and not uuids:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give refs or uuids")
        before = netlist(root)
        ed = SchematicEdit(root)
        gone = []
        for ref in refs or []:
            for sh, sym in ed.symbols(ref):
                if sym in sh.root.items:
                    sh.root.remove(sym)
                    ed.remove_lib_if_unused(sh, sym.get("lib_id", "") or "")
                    ed.touch(sh)
            gone.append(ref)
        for uid in uuids or []:
            sh, node = ed.item(uid)
            if node.head == "sheet":
                ed.notes.append(f"sheet {uid} removed; its file was kept")
            sh.root.remove(node)
            ed.touch(sh)
            gone.append(uid)
        files, after = commit(ed, root)
        return result(ed, files, deleted=gone,
                      connectivity_changes=_diff(before, after, set(refs or []))[:100])

    @app.tool("edit", title="Annotate the schematic")
    def sch_annotate(schematic: SchPath,
                     scope: Annotated[Literal["unannotated", "all"], Field(
                         description="unannotated fills in R? references; all renumbers")] = "unannotated",
                     order: Annotated[Literal["xy", "yx"], Field(
                         description="xy: by x then y; yx: by y then x, sheet by sheet")] = "xy",
                     start: Annotated[int, Field(ge=0)] = 1) -> dict[str, Any]:
        """Give references per prefix across the whole hierarchy (each use of a shared
        sheet gets its own). Units of a multi-unit part keep one reference."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        changes = ed.annotate(scope, order, start)
        if not changes:
            return {"saved": [], "changes": [], "note": "nothing to annotate"}
        files, _ = commit(ed, root)
        return result(ed, files, changes=changes)

    @app.tool("edit", title="Replace a schematic symbol")
    def sch_replace_symbol(
            schematic: SchPath, ref: str,
            lib_id: Annotated[str, Field(description="New Library:Symbol (or the same one to "
                                                     "refresh it from the library)")],
            keep_footprint: bool = False) -> dict[str, Any]:
        """Swap a symbol for another library symbol in place, keeping reference,
        position and user fields; pins are matched by number. Lists the pins whose
        connections changed."""
        root = root_schematic(schematic)
        before = netlist(root)
        ed = SchematicEdit(root)
        out: dict[str, Any] = {}
        for sh, sym in ed.symbols(ref):
            if not out or sym.get("lib_id") != lib_id:
                out = ed.replace_symbol(sh, sym, lib_id, keep_footprint)
        files, after = commit(ed, root)
        return result(ed, files, ref=ref, lib_id=lib_id, **out,
                      connectivity_changes=_diff(before, after)[:100])

    @app.tool("edit", idempotent=False, title="Add a hierarchical sheet")
    def sch_add_sheet(
            schematic: SchPath,
            name: str,
            file: Annotated[str, Field(description="Sheet file name, relative to the parent; "
                                                   "created if missing, reused if it exists")],
            at: Annotated[list[float] | None, Field(description="[x, y]; default a free spot")] = None,
            size: Annotated[list[float] | None, Field(description="[w, h] mm")] = None,
            pins: Annotated[list[dict[str, str]] | None, Field(
                description="[{name, type: input|output|bidirectional|tri_state|passive, "
                            "side: left|right}]; a new file gets matching hierarchical labels")] = None,
            parent: Sheet = None) -> dict[str, Any]:
        """Add a sheet symbol (and its file). Connect its pins with wires or
        sch_connect-style labels in the parent."""
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        sh = ed.sheet(parent)
        pins = pins or []
        if size is None:
            n = max(sum(1 for p in pins if p.get("side", "left") == "left"),
                    sum(1 for p in pins if p.get("side") == "right"), 3)
            size = [25.4, snap(2.54 * (n + 2), 2.54)]
        if at is None:
            at = ed.free_spot(sh, [0, -3, size[0] + 10, size[1] + 3])
        out = ed.add_sheet(sh, name, file, at, size, pins)
        files, _ = commit(ed, root)
        return result(ed, files, **out)

    @app.tool("edit", idempotent=False, title="Draw a schematic from SKiDL code")
    def sch_from_skidl(
            schematic: SchPath,
            code: Annotated[str | None, Field(
                description="SKiDL Python: from skidl import *; r = Part('Device', 'R', "
                            "value='10k'); Net('VIN') += r[1], …")] = None,
            file: Annotated[str | None, Field(description="A .py SKiDL script instead of code")] = None,
            sheet: Sheet = None,
            power_symbols: Annotated[bool, Field(
                description="Nets named like a power symbol (GND, +3V3, VCC) get power "
                            "symbols instead of labels")] = True,
            stub: Annotated[float, Field(description="Wire from each pin to its label, mm")] = 2.54,
            timeout: Annotated[float, Field(description="Seconds the script may run")] = 120,
            ) -> dict[str, Any]:
        """Describe a circuit in SKiDL (Python) and draw it: every part placed
        (multi-unit parts get a symbol per used unit), every net joined by net labels,
        NC pins flagged. Good for big or regular circuits; lay parts out afterwards with
        sch_move. Parts must come from KiCad symbol libraries (stock or the project's).
        References the script gives are kept unless taken (then renumbered: see renamed).
        The script runs as ordinary local Python in a separate process. KiCad's netlist
        must match the script's nets, otherwise nothing is written."""
        root = root_schematic(schematic)
        if (code is None) == (file is None):
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give code or file")
        if file is not None:
            try:
                code = Path(file).expanduser().read_text(encoding="utf-8")
            except OSError as e:
                raise errors.KicadError(errors.NOT_FOUND, f"cannot read {file}: {e}") from None
        data = skidlimport.run(code, root.parent, timeout)
        output = skidlimport.output_lines(data.get("output", ""))
        if "error" in data:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"the SKiDL script failed: {data['error']}",
                                    hint="fix the script; output shows what it printed",
                                    line=data.get("line"), output=output[-30:])
        if not data["parts"]:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "the script made no parts",
                                    hint="create parts with Part(lib, name) in the default "
                                         "circuit", output=output[-30:])
        before = {n.name for n in netlist(root).nets.values() if not _auto(n.name)}
        net_renames = skidlimport.rename_auto_nets(data, before)
        ed, sh, pl, stats = skidlimport.build_fitting(root, sheet, data, root.parent,
                                                      power_symbols, stub)

        def ref(r: str) -> str:
            return pl.renamed.get(r, r)

        def check(nl: Netlist) -> None:
            on = {(n.ref, n.pin): net.name for net in nl.nets.values() for n in net.nodes}
            bad, owner = {}, {}
            for net in data["nets"]:
                got = {on.get((ref(r), p)) for r, p in net["pins"]}
                name = next(iter(got))
                if len(got) != 1 or name is None:
                    bad[net["name"]] = sorted(str(g) for g in got)
                elif owner.setdefault(name, net["name"]) != net["name"]:
                    bad[net["name"]] = [f"joined with {owner[name]} as {name}"]
            if bad:
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "KiCad's netlist does not match the script; nothing "
                                        "was written", nets=dict(list(bad.items())[:20]))
        files, _ = commit(ed, root, check)
        used = {(r, p) for net in data["nets"] for r, p in net["pins"]} | \
            {tuple(x) for x in data["nc"]}
        loose = [f"{ref(p['ref'])}.{pin['num']}" for p in data["parts"]
                 for pin in p["pins"] if (p["ref"], pin["num"]) not in used]
        joined = sorted(n["name"] for n in data["nets"]
                        if any(b == n["name"] or b.endswith("/" + n["name"]) for b in before))
        return result(ed, files, sheet=sh.path, parts=len(pl.lib_ids),
                      symbols=sum(len(u) for u in pl.units.values()), nets=len(data["nets"]),
                      **stats, renamed=pl.renamed,
                      **({"renamed_nets": net_renames} if net_renames else {}),
                      **({"joined_existing_nets": joined} if joined else {}),
                      unconnected_pins=loose[:50], unconnected_count=len(loose),
                      output=output[-30:])


def _set_flag(sym, flag: str, on: bool) -> None:
    node = sym.find(flag)
    value = Sym("yes" if on else "no")
    if node is None:
        uid = sym.find("uuid")
        new = sexpr.build([flag, value])
        if uid is not None:
            sym.insert(sym.items.index(uid), new)
        else:
            sym.append(new)
    elif node.atoms():
        node.atoms()[0].set(value)
    else:
        node.items.append(sexpr.Atom(str(value), " "))
