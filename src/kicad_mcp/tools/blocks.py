"""block_ tools: design blocks (a sheet's schematic and layout kept in a library)."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors, paths
from ..backends import sexpr
from ..backends.sexpr import Sym
from ..model.netlist import parse_netlist
from ..model.schematic import Schematic, SheetInstance
from ..services import blocks, live, replicate
from ..services.blocks import Block, Layout
from ..services.libedit import table_add
from ..services.live import commit, verify
from ..services.pcbsync import natural
from ..services.replicate import Part, Xf
from ..services.schedit import FONT, SchematicEdit, snap
from ..services.sources import board_model, drc_summary, resolve_board
from ..units import mm_to_nm, nm_to_mm
from .pcb_replicate import _net, _part, _zone_types
from .schematic import SchPath, root_schematic

BoardPath = Annotated[str | None, Field(
    description=".kicad_pcb or project open in KiCad; omit for the open board")]
Point = Annotated[list[float], Field(min_length=2, max_length=2, description="[x, y] mm")]
BlockId = Annotated[str, Field(description="library:block, or just block when unique")]

NOTE = "written to the files; KiCad must not have the schematic open (no undo here)"
LIVE_KINDS = ("KOT_PCB_TRACE", "KOT_PCB_ARC", "KOT_PCB_VIA", "KOT_PCB_ZONE")


def _project_dir(project: str | None) -> Path | None:
    if not project:
        return None
    p = Path(project).expanduser().resolve()
    return p if p.is_dir() else p.parent


def _board_prefix(sheet: SheetInstance) -> tuple[str, ...]:
    """Board symbol paths leave out the root sheet's uuid."""
    return tuple(x for x in sheet.path.split("/") if x)[1:]


def _name_path(sch: Schematic, sheet: SheetInstance) -> str:
    """'/CH1/', as footprints record their sheet."""
    names = []
    s: SheetInstance | None = sheet
    by_path = {x.path: x for x in sch.sheets}
    while s is not None and s.parent is not None:
        names.append(s.name)
        s = by_path.get(s.parent)
    return "/" + "".join(n + "/" for n in reversed(names))


def _links(sch: Schematic) -> list[tuple[SheetInstance, str]]:
    by_path = {x.path: x for x in sch.sheets}
    out = []
    for s in sch.sheets:
        if s.parent is None:
            continue
        node = blocks.sheet_node(by_path[s.parent].root, s.path.rsplit("/", 1)[-1])
        if node is not None and (link := blocks.link_of(node)):
            out.append((s, link))
    return out


def _sheet_of(sch: Schematic, which: str) -> SheetInstance:
    for s in sch.sheets:
        if s.parent is not None and which in (s.path, s.name, _name_path(sch, s),
                                              _name_path(sch, s).strip("/")):
            return s
    raise errors.KicadError(errors.NOT_FOUND, f"no sheet {which!r}",
                            hint="sch_overview lists the sheets by name and path")


def _set_prop(sheet: sexpr.SList, name: str, value: str) -> None:
    for p in sheet.lists("property"):
        if p.value(0) == name:
            p.items[2].set(value)
            return
    at = sheet.find("at").nums()
    size = sheet.find("size").nums()
    node = sexpr.build(["property", name, value, ["at", at[0], round(at[1] + size[1] + 3.0, 4), 0],
                        ["hide", Sym("yes")], ["show_name", Sym("no")],
                        ["do_not_autoplace", Sym("no")],
                        ["effects", FONT, ["justify", Sym("left"), Sym("top")]]])
    last = list(sheet.lists("property"))[-1]
    sheet.insert_after(last, node)


def _annotate_new(ed: SchematicEdit, file: Path, fresh_uuids: set[str] | None,
                  new_paths: set[str] | None) -> list[dict[str, Any]]:
    """Give the block's symbols references: 'R?' first, then the next free numbers."""
    ed.sch.sheets = []
    ed.sch._load()
    for inst in ed.instances(file):
        for sym in inst.root.lists("symbol"):
            if (fresh_uuids is not None and sym.get("uuid") in fresh_uuids) or \
                    (new_paths is not None and inst.path in new_paths):
                ed.set_ref(sym, inst, blocks.ref_prefix(sym) + "?")
    return ed.annotate("unannotated", "xy", 1)


def _validate(app, root: Path):
    def check() -> None:
        parse_netlist(app.cli.netlist(root))
    return check


def _sheet_pin_mismatch(ed: SchematicEdit, file: Path) -> list[dict[str, Any]]:
    labels = {p["name"] for p in blocks.sheet_pins(ed.sch.doc(file).root)}
    by_path = {x.path: x for x in ed.sch.sheets}
    out = []
    for inst in ed.instances(file):
        node = blocks.sheet_node(by_path[inst.parent].root, inst.path.rsplit("/", 1)[-1])
        if node is None:
            continue
        pins = {p.value(0) for p in node.lists("pin")}
        if pins != labels:
            out.append({"sheet": inst.name, "pins_without_label": sorted(pins - labels),
                        "labels_without_pin": sorted(labels - pins)})
    return out


# --- layout over IPC -------------------------------------------------------------------

class _Skip(Exception):
    pass


def _layers(node: sexpr.SList, b: Any) -> list[int]:
    names: list[str] = []
    for key in ("layer", "layers"):
        if (n := node.find(key)) is not None:
            names += n.values()
    count = None
    out = []
    for name in names:
        if name in ("*.Cu", "F&B.Cu"):
            if name == "F&B.Cu":
                expanded = ["F.Cu", "B.Cu"]
            else:
                if count is None:
                    count = b.get_copper_layer_count()
                expanded = ["F.Cu", *[f"In{i}.Cu" for i in range(1, count - 1)], "B.Cu"]
            out += [live.layer_id(b, x) for x in expanded]
        else:
            out.append(live.layer_id(b, name))
    return out


def _build(node: sexpr.SList, xf: Xf, net: Any, b: Any) -> Any:
    """A board item for the API from the block file's node, moved by xf."""
    from kipy.board_types import ArcTrack, Track, Via, Zone
    from kipy.geometry import Vector2
    from kipy.proto.board import board_types_pb2 as t

    def pt(n: sexpr.SList) -> tuple[int, int]:
        x, y = n.nums()[:2]
        return xf.pt((mm_to_nm(x), mm_to_nm(y)))

    def v(key: str) -> Any:
        return Vector2.from_xy(*pt(node.find(key)))

    head = node.head
    if head in ("segment", "arc"):
        item = Track() if head == "segment" else ArcTrack()
        item.start, item.end = v("start"), v("end")
        if head == "arc":
            item.mid = v("mid")
        item.width = mm_to_nm(node.get_num("width", 0.2) or 0.2)
        item.layer = _layers(node, b)[0]
        if net is not None:
            item.net = net
        return item
    if head == "via":
        kinds = {a.value for a in node.atoms()} | {node.get("type") or ""}
        if kinds & {"blind", "buried", "micro"}:
            raise _Skip("blind, buried or micro via")
        via = Via()
        via.position = v("at")
        via.diameter = mm_to_nm(node.get_num("size", 0.6) or 0.6)
        via.drill_diameter = mm_to_nm(node.get_num("drill", 0.3) or 0.3)
        if net is not None:
            via.net = net
        return via
    z = Zone()
    p = z.proto
    for lid in _layers(node, b):
        p.layers.append(lid)
    for poly in node.lists("polygon"):
        pts = poly.find("pts")
        if pts is None:
            continue
        pw = p.outline.polygons.add()
        pw.outline.closed = True
        for c in pts.lists():
            n = pw.outline.nodes.add()
            if c.head == "xy":
                n.point.x_nm, n.point.y_nm = pt(c)
            elif c.head == "arc":
                for key, dst in (("start", n.arc.start), ("mid", n.arc.mid), ("end", n.arc.end)):
                    dst.x_nm, dst.y_nm = pt(c.find(key))
    if not p.outline.polygons:
        raise _Skip("zone without outline")
    if name := node.get("name"):
        p.name = name
    p.priority = int(node.get_num("priority", 0) or 0)
    if (h := node.find("hatch")) is not None:
        vals = h.values()
        p.border.style = {"none": t.ZBS_INVISIBLE, "full": t.ZBS_DIAGONAL_FULL}.get(
            vals[0] if vals else "edge", t.ZBS_DIAGONAL_EDGE)
        if len(vals) > 1:
            p.border.pitch.value_nm = mm_to_nm(float(vals[1]))
    if (k := node.find("keepout")) is not None:
        p.type = t.ZT_RULE_AREA
        ra = p.rule_area_settings
        for key, attr in (("tracks", "keepout_tracks"), ("vias", "keepout_vias"),
                          ("pads", "keepout_pads"), ("copperpour", "keepout_copper"),
                          ("footprints", "keepout_footprints")):
            setattr(ra, attr, k.get(key) == "not_allowed")
        return z
    p.type = t.ZT_COPPER
    cs = p.copper_settings
    if net is not None:
        cs.net.CopyFrom(net.proto)
    conn = node.find("connect_pads")
    mode = conn.atoms()[0].value if conn is not None and conn.atoms() else ""
    cs.connection.zone_connection = {"yes": t.ZCS_FULL, "no": t.ZCS_NONE,
                                     "thru_hole_only": t.ZCS_PTH_THERMAL}.get(mode, t.ZCS_THERMAL)
    if conn is not None and (c := conn.get_num("clearance")) is not None:
        cs.clearance.value_nm = mm_to_nm(c)
    if (mt := node.get_num("min_thickness")) is not None:
        cs.min_thickness.value_nm = mm_to_nm(mt)
    fill = node.find("fill")
    cs.fill_mode = t.ZFM_SOLID
    if fill is not None:
        if (g := fill.get_num("thermal_gap")) is not None:
            cs.connection.thermal_spokes.gap.value_nm = mm_to_nm(g)
        if (w := fill.get_num("thermal_bridge_width")) is not None:
            cs.connection.thermal_spokes.width.value_nm = mm_to_nm(w)
        if fill.get("mode") == "hatch":
            cs.fill_mode = t.ZFM_HATCHED
            hs = cs.hatch_settings
            if (x := fill.get_num("hatch_thickness")) is not None:
                hs.thickness.value_nm = mm_to_nm(x)
            if (x := fill.get_num("hatch_gap")) is not None:
                hs.gap.value_nm = mm_to_nm(x)
            if (x := fill.get_num("hatch_orientation")) is not None:
                hs.orientation.value_degrees = xf.angle(x)
        irm = fill.get_num("island_removal_mode")
        if irm is not None:
            cs.island_mode = {0: t.IRM_ALWAYS, 1: t.IRM_NEVER, 2: t.IRM_AREA}.get(
                int(irm), t.IRM_ALWAYS)
        if (a := fill.get_num("island_area_min")) is not None:
            cs.min_island_area = round(a * 1e12)
    return z


def _apply_field(dst: Any, src_part: Part, prop: sexpr.SList | None, xf: Xf, b: Any) -> None:
    if prop is None or prop.find("at") is None:
        return
    pos, deg = blocks.field_pose(src_part, prop)
    p = dst.text.text.position
    p.x_nm, p.y_nm = xf.pt(pos)
    dst.text.text.attributes.angle.value_degrees = xf.angle(deg)
    dst.visible = not prop.has_flag("hide")
    if layer := prop.get("layer"):
        dst.text.layer = live.layer_id(b, layer)
    font = prop.find_path("effects", "font")
    if font is not None:
        attrs = dst.text.text.attributes
        if (size := font.find("size")) is not None and len(size.nums()) >= 2:
            attrs.size.y_nm, attrs.size.x_nm = (mm_to_nm(x) for x in size.nums()[:2])
        if (th := font.get_num("thickness")) is not None:
            attrs.stroke_width.value_nm = mm_to_nm(th)


def _layout_compare(layout: Layout, parts: list[Part], prefix: tuple[str, ...],
                    sheet: str) -> dict[str, Any]:
    """How far a copy's placement is from the block's, after the best fit on the anchor."""
    tgt = replicate.members(parts, prefix)
    cp = replicate.pair({p.path: p for p in layout.parts}, tgt, sheet, prefix)
    if not cp.pairs:
        return {"layout": "no matching footprints on the board"}
    s_anchor, t_anchor = replicate.pick_anchor(cp.pairs, None)
    xf = Xf(s_anchor.at, t_anchor.at, t_anchor.deg - s_anchor.deg)
    worst, moved, turned, flipped = 0.0, [], [], []
    for s, t in cp.pairs:
        want = xf.pt(s.at)
        d = nm_to_mm(round(((want[0] - t.at[0]) ** 2 + (want[1] - t.at[1]) ** 2) ** 0.5))
        worst = max(worst, d)
        if d > 0.01:
            moved.append(t.ref)
        if not live.same_angle(xf.angle(s.deg), t.deg):
            turned.append(t.ref)
        if s.bottom != t.bottom:
            flipped.append(t.ref)
    out: dict[str, Any] = {"anchor": t_anchor.ref, "matched": len(cp.pairs)}
    if moved:
        out["moved"] = sorted(moved, key=natural)[:20]
        out["max_offset_mm"] = round(worst, 3)
    if turned:
        out["rotated"] = sorted(turned, key=natural)[:20]
    if flipped:
        out["other_side"] = sorted(flipped, key=natural)[:20]
    if cp.missing:
        out["not_on_board"] = cp.missing
    if cp.unmatched:
        out["not_in_block"] = cp.unmatched
    out["layout"] = "matches" if not (moved or turned or flipped or cp.missing) else "differs"
    return out


def register(app) -> None:
    @app.tool("read", title="List design blocks")
    def block_list(
            project: Annotated[str | None, Field(
                description="Project folder or file, for its own block libraries too")] = None,
            library: Annotated[str | None, Field(description="Only this library")] = None,
            query: Annotated[str | None, Field(
                description="Glob or words matched against name, description, keywords")] = None,
    ) -> dict[str, Any]:
        """Design block libraries and their blocks (KiCad's design-block-lib-table,
        global and project). Each block may hold a schematic and a layout."""
        pdir = _project_dir(project)
        libs = blocks.libraries(pdir)
        out_libs, found = [], []
        for lib in libs:
            if library and lib.name != library:
                continue
            out_libs.append({"name": lib.name, "path": lib.path, "scope": lib.scope})
            for b in blocks.blocks_in(lib):
                s = b.summary()
                if query:
                    text = " ".join(str(s.get(k, "")) for k in ("block", "description",
                                                                  "keywords")).lower()
                    q = query.lower()
                    if not (fnmatch.fnmatch(b.name.lower(), q)
                            or all(w in text for w in q.split())):
                        continue
                found.append(s)
        out: dict[str, Any] = {"libraries": out_libs, "blocks": found}
        if ul := blocks.user_lib():
            out["user_library"] = str(ul)
        elif not out_libs:
            out["hint"] = ("no design block library yet: set KICAD_MCP_USER_LIB to a folder "
                           "(kept in git) and block_save creates one there")
        return out

    @app.tool("edit", title="Save a sheet as a design block")
    def block_save(
            schematic: SchPath,
            sheet: Annotated[str, Field(description="Sheet name or path to save (no sub-sheets)")],
            name: Annotated[str | None, Field(
                description="Block name; default the sheet file's name")] = None,
            library: Annotated[str | None, Field(
                description="Library nickname, or a folder path ending in .kicad_blocks "
                            "(created and added to the global table); default the "
                            "personal library in $KICAD_MCP_USER_LIB")] = None,
            description: str = "",
            keywords: str = "",
            layout: Annotated[bool, Field(
                description="Also save the sheet's placed footprints and their own "
                            "tracks, vias and zones from the board")] = True,
            board: BoardPath = None,
            overwrite: Annotated[bool, Field(
                description="Replace a block of the same name (the result lists what "
                            "changed)")] = False,
            link: Annotated[bool, Field(
                description="Mark the sheet as a copy of the block (a 'Design Block' "
                            "sheet field), so block_status tracks it")] = True,
    ) -> dict[str, Any]:
        """Save a hierarchical sheet (schematic, plus its layout from the board) as a
        design block, for reuse in other projects with block_place. Saving an
        existing block again with overwrite=true updates the library copy, after
        which block_status shows the other projects' copies as out of date."""
        root = root_schematic(schematic)
        sch = Schematic(root)
        sh = _sheet_of(sch, sheet)
        pdir = root.parent
        text = blocks.block_schematic(sh.file.read_text(encoding="utf-8"))
        bname = blocks.valid_name(name or sh.file.stem)
        nickname, lib_path, registered = _library(library, pdir)
        b = Block(nickname, bname, lib_path / f"{bname}{blocks.BLOCK_EXT}")
        changes = None
        if b.dir.exists():
            if not overwrite:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"{b.lib_id} exists",
                                        hint="pass overwrite=true to update it, or another name")
            if b.sch.exists():
                changes = blocks.compare(b.sch.read_text(encoding="utf-8"), text)
        by_path = {x.path: x for x in sch.sheets}
        node = blocks.sheet_node(by_path[sh.parent].root, sh.path.rsplit("/", 1)[-1])
        fields = {k: v for k, v in blocks._props(node).items()
                  if k not in blocks.SHEET_FIELDS and v} if node is not None else {}
        meta = {"description": description or (b.meta().get("description", "") if overwrite
                                               else ""),
                "keywords": keywords or (b.meta().get("keywords", "") if overwrite else ""),
                "fields": fields}
        pcb_text, info, warnings = None, None, []
        if layout:
            try:
                src = resolve_board(app.ipc, board or str(root.with_suffix(".kicad_pcb")))
            except errors.KicadError as e:
                if board:
                    raise
                src = None
                warnings.append(f"no layout saved: {e.message}")
            if src is not None:
                warnings += src.warnings
                bf = board_model(app.ipc, src)
                pcb_text, info = blocks.extract_layout(bf.doc.to_str(), _board_prefix(sh))
        written = blocks.write_block(b, text, pcb_text, meta)
        out: dict[str, Any] = {"block": b.lib_id, "path": str(b.dir), "written": written}
        if registered:
            out["registered"] = registered
        if info:
            out["layout"] = info
        if changes is not None:
            out["changes"] = changes
        if warnings:
            out["warnings"] = warnings
        if link and node is not None:
            if paths.open_in_editor(by_path[sh.parent].file):
                out["link"] = "not written: the schematic is open in KiCad"
            else:
                ed = SchematicEdit(root)
                parent = next(x for x in ed.sch.sheets if x.path == sh.parent)
                n2 = blocks.sheet_node(parent.root, sh.path.rsplit("/", 1)[-1])
                if blocks.link_of(n2) != b.lib_id:
                    _set_prop(n2, blocks.LINK, b.lib_id)
                    ed.touch(parent)
                    out["link"] = {"sheet": sh.name, "saved": ed.save(_validate(app, root))}
        return out

    def _library(library: str | None, pdir: Path) -> tuple[str, Path, dict | None]:
        if library is None:
            ul = blocks.user_lib()
            if ul is None:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "no library given and "
                                        "KICAD_MCP_USER_LIB is not set",
                                        hint="give library (a nickname from block_list, or "
                                             "a path ending in .kicad_blocks), or set "
                                             "KICAD_MCP_USER_LIB to your library folder")
            path = ul / f"{ul.name}{blocks.LIB_EXT}"
        elif library.endswith(blocks.LIB_EXT) or "/" in library:
            path = Path(library).expanduser().resolve()
            if path.suffix != blocks.LIB_EXT:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"a design block library folder ends in {blocks.LIB_EXT}")
        else:
            entry = next((e for e in blocks.libraries(pdir) if e.name == library), None)
            if entry is None:
                raise errors.KicadError(errors.NOT_FOUND, f"no design block library {library!r}",
                                        hint="block_list shows them; or give a folder path "
                                             f"ending in {blocks.LIB_EXT}")
            return entry.name, Path(entry.path), None
        for e in blocks.libraries(pdir):
            if Path(e.path).resolve() == path:
                path.mkdir(parents=True, exist_ok=True)
                return e.name, path, None
        path.mkdir(parents=True, exist_ok=True)
        nickname = path.stem
        reg = table_add(blocks.KIND, "global", None, nickname, path, "design blocks")
        return nickname, path, reg

    @app.tool("edit", idempotent=False, title="Place a design block")
    def block_place(
            schematic: SchPath,
            block: BlockId,
            name: Annotated[str | None, Field(
                description="Sheet name; default the block name (numbered if taken)")] = None,
            file: Annotated[str | None, Field(
                description="Sheet file for the copy, relative to the parent sheet; "
                            "default <block>.kicad_sch. An existing copy of the same block "
                            "is shared (another instance, like repeated channels)")] = None,
            at: Annotated[Point | None, Field(description="Sheet symbol position")] = None,
            parent: Annotated[str | None, Field(
                description="Parent sheet; default the root")] = None,
    ) -> dict[str, Any]:
        """Add a design block to a schematic as a hierarchical sheet: its file is a
        copy of the block, with sheet pins for its hierarchical labels and fresh
        references. Wire the pins in the parent (sch_connect). On the board: run
        pcb_update_from_schematic, then block_place_layout puts the block's placement
        and routing on the new parts."""
        root = root_schematic(schematic)
        b = blocks.find_block(block, root.parent)
        if not b.sch.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"{b.lib_id} has no schematic")
        text = blocks.block_schematic(b.sch.read_text(encoding="utf-8"))
        ed = SchematicEdit(root)
        par = ed.sheet(parent)
        fname = file or f"{b.name}.kicad_sch"
        if not fname.endswith(".kicad_sch"):
            fname += ".kicad_sch"
        target = (par.file.parent / fname).resolve()
        shared = False
        if target.exists():
            linked = [link for s, link in _links(ed.sch) if s.file == target]
            if b.lib_id not in linked:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"{fname} exists and is not a copy of {b.lib_id}",
                                        hint="pass file= for a new copy")
            diff = blocks.compare(target.read_text(encoding="utf-8"), text)
            if not diff["same"]:
                raise errors.KicadError(errors.INVALID_ARGUMENT,
                                        f"{fname} differs from {b.lib_id}",
                                        hint="block_sync the existing copy first, or pass "
                                             "file= for a separate copy")
            shared = True
        else:
            ed.sch._docs[target] = sexpr.parse(text)
            ed.original[target] = None  # type: ignore[assignment]
            ed.created.append(target)
            ed.dirty.add(target)
        child = ed.sch.doc(target).root
        pins = blocks.sheet_pins(child)
        taken = {s.name for s in ed.sch.sheets if s.parent == par.path}
        sname = name or b.name
        if name is None:
            k = 2
            while sname in taken:
                sname = f"{b.name}_{k}"
                k += 1
        longest = max((len(p["name"]) for p in pins), default=4)
        rows = max(sum(1 for p in pins if p["side"] == "left"),
                   sum(1 for p in pins if p["side"] == "right"), 3)
        size = [snap(max(25.4, 2 * 1.27 * longest + 10.16), 2.54), snap(2.54 * (rows + 2), 2.54)]
        if at is None:
            at = ed.free_spot(par, [0, -3, size[0] + 10, size[1] + 3])
        out = ed.add_sheet(par, sname, fname, at, size, pins)
        node = blocks.sheet_node(par.root, out["uuid"])
        _set_prop(node, blocks.LINK, b.lib_id)
        for k2, v2 in (b.meta().get("fields") or {}).items():
            if k2 not in blocks.SHEET_FIELDS:
                _set_prop(node, k2, str(v2))
        new_paths = {f"{inst.path}/{out['uuid']}" for inst in ed.instances(par.file)}
        refs = _annotate_new(ed, target, None, new_paths)
        files = ed.save(_validate(app, root))
        result: dict[str, Any] = {
            "block": b.lib_id, "sheet": sname, "file": str(target), "shared_file": shared,
            "pins": [p["name"] for p in pins], "references": len(refs),
            "saved": files, "note": NOTE}
        if b.pcb.exists():
            result["next"] = ("pcb_update_from_schematic, then block_place_layout "
                              f"sheet={sname!r} to lay its parts out like the block")
        if ed.notes:
            result["notes"] = ed.notes
        return result

    @app.tool("read", title="Design block status")
    def block_status(
            schematic: SchPath,
            board: Annotated[bool, Field(
                description="Also compare each copy's placement with the block layout "
                            "(live board if open, else the file)")] = True,
    ) -> dict[str, Any]:
        """The design blocks a project uses (sheets with a 'Design Block' field) and
        whether each copy still matches the library: schematic differences
        (symbols, values, wiring) and, with a board, placement differences. Update a
        copy with block_sync, or the library with block_save overwrite=true."""
        root = root_schematic(schematic)
        sch = Schematic(root)
        links = _links(sch)
        layouts: dict[str, Layout | None] = {}
        parts: list[Part] | None = None
        warnings: list[str] = []
        if board and links:
            bp = root.with_suffix(".kicad_pcb")
            if bp.exists():
                src = resolve_board(app.ipc, str(bp))
                warnings += src.warnings
                parts = blocks.read_layout(board_model(app.ipc, src).doc.to_str()).parts
        rows = []
        cache: dict[tuple[str, Path], dict[str, Any]] = {}
        for s, link in links:
            row: dict[str, Any] = {"sheet": _name_path(sch, s), "block": link,
                                   "file": s.file.name}
            try:
                b = blocks.find_block(link, root.parent)
            except errors.KicadError as e:
                row["status"] = f"block not found: {e.message}"
                rows.append(row)
                continue
            key = (link, s.file)
            if key not in cache:
                if not b.sch.exists():
                    cache[key] = {"same": None}
                else:
                    cache[key] = blocks.compare(
                        s.file.read_text(encoding="utf-8"),
                        blocks.block_schematic(b.sch.read_text(encoding="utf-8")))
            diff = cache[key]
            row["schematic"] = ("up to date" if diff.get("same") else
                                "no schematic in block" if diff.get("same") is None else
                                "differs")
            if diff.get("same") is False:
                row["differences"] = {k: v for k, v in diff.items() if k != "same"}
            if parts is not None and b.pcb.exists():
                if link not in layouts:
                    layouts[link] = blocks.read_layout(b.pcb.read_text(encoding="utf-8"))
                try:
                    row["placement"] = _layout_compare(layouts[link], parts, _board_prefix(s),
                                                       _name_path(sch, s))
                except errors.KicadError as e:
                    row["placement"] = {"layout": e.message}
            rows.append(row)
        out: dict[str, Any] = {"copies": rows}
        if not links:
            out["hint"] = "no sheet links to a design block (block_place adds them)"
        if warnings:
            out["warnings"] = warnings
        return out

    @app.tool("edit", title="Update a block copy from the library")
    def block_sync(
            schematic: SchPath,
            sheet: Annotated[str, Field(description="A sheet that is a copy of a block")],
            dry_run: Annotated[bool, Field(
                description="Only show what would change (the default: look first)")] = True,
    ) -> dict[str, Any]:
        """Bring a placed block's schematic in line with the library version. The
        sheet file is replaced by the block's; symbols that stay keep their
        references, new ones get the next free ones, removed ones go. Every instance
        sharing that file changes. Then pcb_update_from_schematic and
        block_place_layout update the board."""
        root = root_schematic(schematic)
        sch = Schematic(root)
        sh = _sheet_of(sch, sheet)
        link = next((lk for s, lk in _links(sch) if s.path == sh.path), None)
        if link is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"sheet {sheet!r} has no "
                                    f"'{blocks.LINK}' field", hint="block_status lists the copies")
        b = blocks.find_block(link, root.parent)
        if not b.sch.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"{b.lib_id} has no schematic")
        new_text = blocks.block_schematic(b.sch.read_text(encoding="utf-8"))
        old_text = sh.file.read_text(encoding="utf-8")
        diff = blocks.compare(old_text, new_text)
        instances = [_name_path(sch, s) for s in sch.sheets if s.file == sh.file]
        out: dict[str, Any] = {"block": b.lib_id, "file": sh.file.name, "instances": instances,
                               "changes": {k: v for k, v in diff.items() if k != "same"}}
        if diff["same"]:
            return {**out, "changed": False, "note": "already up to date"}
        if dry_run:
            return {**out, "dry_run": True, "changed": False}
        ed = SchematicEdit(root)
        doc, fresh = blocks.merged_copy(old_text, new_text)
        ed.sch._docs[sh.file.resolve()] = doc
        ed.dirty.add(sh.file.resolve())
        refs = _annotate_new(ed, sh.file.resolve(), {s.get("uuid") for s in fresh}, None)
        mismatch = _sheet_pin_mismatch(ed, sh.file.resolve())
        files = ed.save(_validate(app, root))
        out.update({"changed": True, "saved": files, "new_references": refs, "note": NOTE})
        if mismatch:
            out["sheet_pins"] = mismatch
            out["hint"] = "the block's hierarchical labels changed: fix the sheet pins"
        if b.pcb.exists():
            out["next"] = "pcb_update_from_schematic, then block_place_layout for each instance"
        return out

    @app.tool("edit", title="Lay out a placed block")
    def block_place_layout(
            sheet: Annotated[str, Field(
                description="The placed block's sheet, by name (Buck) or path (/Buck/)")],
            block: Annotated[str | None, Field(
                description="library:block; default the sheet's 'Design Block' field")] = None,
            at: Annotated[Point | None, Field(
                description="Where the anchor part goes; default where it is now")] = None,
            rotation: Annotated[float | None, Field(
                description="Turn the block layout by this (degrees); default the anchor's "
                            "current rotation relative to the block, or 0 with at")] = None,
            anchor: Annotated[str | None, Field(
                description="Block reference to position by; default the part with the "
                            "most pads")] = None,
            routing: Annotated[bool, Field(
                description="Also add the block's tracks, vias and zones, replacing the "
                            "copy's tracks on its own nets")] = True,
            force: Annotated[bool, Field(description="Also move locked footprints")] = False,
            dry_run: Annotated[bool, Field(description="Only report what would change")] = False,
            check: Annotated[bool, Field(description="Run DRC afterwards and summarise it")] = True,
            board: BoardPath = None,
    ) -> dict[str, Any]:
        """Give a placed block's footprints the block's saved placement, rotation,
        side and reference/value text, and (routing=true) its tracks, vias and zones
        on the copy's nets. Footprints are matched by symbol, so run
        pcb_update_from_schematic first. One or more undo steps
        (undo_steps in the result); nothing is saved until pcb_save."""
        src = live.require_live(app, board)
        b = src.board
        if block is None:
            root = src.path.with_suffix(".kicad_sch")
            if not root.exists():
                raise errors.KicadError(errors.NOT_FOUND, "no schematic next to the board",
                                        hint="give block")
            sch = Schematic(root)
            sh = _sheet_of(sch, sheet)
            block = next((lk for s, lk in _links(sch) if s.path == sh.path), None)
            if block is None:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"sheet {sheet!r} has no "
                                        f"'{blocks.LINK}' field", hint="give block")
        blk = blocks.find_block(block, src.path.parent)
        if not blk.pcb.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"{blk.lib_id} has no layout",
                                    hint="block_save it again from a placed board")
        layout = blocks.read_layout(blk.pcb.read_text(encoding="utf-8"))
        from kipy.proto.common.types import KiCadObjectType as K
        with app.ipc.mapped():
            parts = [_part(fp) for fp in b.get_footprints()]
            items = list(b.get_items([K.Value(k) for k in LIVE_KINDS])) if routing else []
            nets = live.nets(b)
        target = replicate.canonical(sheet, {p.sheet for p in parts})
        pre = replicate.prefix(parts, target)
        cp = replicate.pair({p.path: p for p in layout.parts}, replicate.members(parts, pre),
                            target, pre)
        if not cp.pairs:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"no footprint of {target} matches {blk.lib_id}",
                                    hint="is the sheet a copy of this block? run "
                                         "pcb_update_from_schematic first")
        s_anchor, t_anchor = replicate.pick_anchor(cp.pairs, anchor)
        if at is not None:
            xf = Xf(s_anchor.at, (mm_to_nm(at[0]), mm_to_nm(at[1])), rotation or 0.0)
        else:
            xf = Xf(s_anchor.at, t_anchor.at,
                    rotation if rotation is not None else t_anchor.deg - s_anchor.deg)
        r: dict[str, Any] = {"sheet": target, "block": blk.lib_id, "anchor": t_anchor.ref,
                             "at": [nm_to_mm(xf.to[0]), nm_to_mm(xf.to[1])],
                             "rotation": xf.deg}
        if cp.missing:
            r["not_on_board"] = cp.missing
        if cp.unmatched:
            r["not_in_block"] = cp.unmatched
        if cp.conflicts:
            r["net_conflicts"] = dict(list(cp.conflicts.items())[:10])
        moves, flips, locked = [], [], []
        for s, t in cp.pairs:
            if t.locked and not force:
                locked.append(t.ref)
                continue
            moves.append((s, t))
            if s.bottom != t.bottom:
                flips.append(t)
        if locked:
            r["locked_not_moved"] = locked
        r["footprints"] = len(moves)
        r["flipped"] = len(flips)
        add, remove = [], []
        if routing:
            mine = {t.obj.id.value for _, t in cp.pairs}
            owners: dict[str, set[str]] = {}
            for p in parts:
                for _, net in p.pads:
                    if net:
                        owners.setdefault(net, set()).add(p.obj.id.value)
            local = {n for n in cp.nets.values() if owners.get(n, set()) <= mine}
            kept = 0
            for i in items:
                if _net(i) in local:
                    if i.locked:
                        kept += 1
                    else:
                        remove.append(i)
            skipped: dict[str, int] = {}
            for node in layout.items:
                net = layout.nets.of(node)
                if net and (net not in cp.nets or cp.nets[net] not in nets):
                    skipped[net] = skipped.get(net, 0) + 1
                    continue
                try:
                    add.append(_build(node, xf, nets[cp.nets[net]] if net else None, b))
                except _Skip as e:
                    skipped[str(e)] = skipped.get(str(e), 0) + 1
            r["routing_items"] = len(add)
            r["replaced_items"] = len(remove)
            if kept:
                r["locked_items_kept"] = kept
            if skipped:
                r["not_copied"] = dict(sorted(skipped.items())[:10])
        if dry_run:
            return {**r, "dry_run": True, "changed": False, **src.describe(), "saved": False,
                    "undo_steps": 0}
        steps = 0
        if flips:
            with app.ipc.mapped():
                b.flip_items([t.obj for t in flips])
            steps += 1
        with app.ipc.mapped():
            ids = [t.obj.id for _, t in moves]
            fresh = {f.id.value: f for f in b.get_items_by_id(ids)} if ids else {}
        updated, want = [], []
        for s, t in moves:
            fp = fresh[t.obj.id.value]
            at_nm = xf.pt(s.at)
            deg = xf.angle(s.deg)
            fp.position = live.vec((nm_to_mm(at_nm[0]), nm_to_mm(at_nm[1])))
            fp.orientation = live.angle(deg)
            props = {p.value(0): p for p in s.obj.lists("property")}
            _apply_field(fp.proto.reference_field, s, props.get("Reference"), xf, b)
            _apply_field(fp.proto.value_field, s, props.get("Value"), xf, b)
            updated.append(fp)
            want.append((t.ref, fp.id, at_nm, deg, s.bottom))
        with commit(app, b, f"place layout of {blk.lib_id}"):
            if updated:
                b.update_items(updated)
            if remove:
                b.remove_items(remove)
            created = b.create_items(add) if add else []
        steps += 1
        verify(len(created) == len(add), "block tracks, vias and zones")
        with app.ipc.mapped():
            after = {f.id.value: f for f in b.get_items_by_id([w[1] for w in want])} if want else {}
        for ref, fid, at_nm, deg, bottom in want:
            got = after[fid.value]
            verify(abs(got.position.x - at_nm[0]) <= 1 and abs(got.position.y - at_nm[1]) <= 1,
                   f"{ref} position")
            verify(live.same_angle(got.orientation.degrees, deg), f"{ref} rotation")
            verify(live.layer_name(got.layer).startswith("B.") == bottom, f"{ref} side")
        if any(type(i).__name__ == "Zone" and i.proto.type == _zone_types()[0] for i in add):
            with app.ipc.mapped():
                b.refill_zones()
            steps += 1  # the refill is an undo step of its own
        r["changed"] = True
        if check:
            drc = drc_summary(app.cli, app.ipc, src)
            drc.pop("against_text")
            r["drc"] = drc
        return {**r, **src.describe(), "saved": False, "undo_steps": steps}
