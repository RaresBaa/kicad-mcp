"""lib_, sym_ and fp_ tools (write side): library files, lib tables, symbols, footprints.

Every write is loaded and re-saved by kicad-cli on a temporary copy first; the
library is only changed when KiCad read back the pins or pads that were meant.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors, paths
from ..backends import sexpr
from ..backends.sexpr import Sym
from ..generators import footprints as fpgen
from ..generators import symbols as symgen
from ..model.library import (FootprintLibrary, SymbolLibrary, find_lib, footprint_info,
                             symbol_info)
from ..model.project import find_project
from ..model.schematic import Schematic
from ..services.libedit import FootprintLibEdit, SymbolLibEdit, table_add, table_remove
from ..services.schedit import _flatten
from .schematic import root_schematic

Kind = Annotated[Literal["sym", "fp"], Field(description="sym (symbols) or fp (footprints)")]
Scope = Annotated[Literal["project", "global"], Field(
    description="project: the project's own table; global: the user's KiCad-wide table")]
Project = Annotated[str | None, Field(description="Project, to see (and write) its own libraries")]
SymLib = Annotated[str, Field(description="Symbol library: nickname or .kicad_sym path")]
FpLib = Annotated[str, Field(description="Footprint library: nickname or .pretty folder path")]
SymId = Annotated[str, Field(description="Library:Symbol (library nickname or .kicad_sym path)")]
FpId = Annotated[str, Field(description="Library:Footprint (nickname or .pretty path)")]

NOTE = ("checked by loading it in kicad-cli, then written; if a KiCad editor already has "
        "this library loaded, it may need reopening to show the change")

FIELD_ALIASES = {"keywords": "ki_keywords", "fp_filters": "ki_fp_filters",
                 "footprint filters": "ki_fp_filters", "footprint_filters": "ki_fp_filters",
                 "description": "Description", "datasheet": "Datasheet",
                 "footprint": "Footprint", "value": "Value", "reference": "Reference"}
MANDATORY = ("Reference", "Value", "Footprint", "Datasheet", "Description")

PIN_DOC = ("Pins: [{number, name, type, side?, unit?, shape?, hidden?}]. type is one of "
           + ", ".join(symgen.PIN_TYPES) + " (or I, O, I/O, OD, PWR, GND, NC); side is left, "
           "right, top, bottom or auto (inputs left, outputs right, supplies top, grounds "
           "bottom).")


def _project_dir(project: str | None) -> Path | None:
    return find_project(project).dir if project else None


def _split(lib_id: str, ext: str) -> tuple[str, str]:
    """'Lib:Name', or a path ending in ext followed by ':Name'."""
    marker = ext + ":"
    if marker in lib_id:
        i = lib_id.rindex(marker) + len(ext)
        return lib_id[:i], lib_id[i + 1:]
    if ":" not in lib_id:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"expected 'Library:Name', got {lib_id!r}")
    lib, name = lib_id.split(":", 1)
    return lib, name


def _lib_path(kind: str, lib: str, project: str | None) -> Path:
    ext = ".kicad_sym" if kind == "sym" else ".pretty"
    p = Path(lib).expanduser()
    if p.suffix == ext:
        return p.resolve()
    return Path(find_lib(kind, lib, _project_dir(project)).path)


def _stock(path: Path) -> bool:
    v = paths.path_vars()
    roots = [v.get(f"KICAD{paths.KICAD_MAJOR}_{k}_DIR") for k in ("SYMBOL", "FOOTPRINT")]
    return any(r and (path == Path(r) or Path(r) in path.parents) for r in roots)


def _writable(kind: str, lib: str, project: str | None) -> Path:
    path = _lib_path(kind, lib, project)
    if _stock(path):
        raise errors.KicadError(
            errors.INVALID_ARGUMENT, f"{path.name} is one of KiCad's stock libraries",
            hint=f"KiCad updates replace those; {kind}_copy the part into your own library "
                 "(lib_create makes one) and edit it there")
    return path


def _field_name(name: str) -> str:
    return FIELD_ALIASES.get(name.lower(), name)


def _set_sym_field(node: sexpr.SList, name: str, value: str | None) -> str:
    """Set, add (hidden) or remove a property of a library symbol."""
    name = _field_name(name)
    props = {p.value(0): p for p in node.lists("property")}
    old = props.get(name)
    if value is None:
        if name in MANDATORY:
            value = ""
        elif old is None:
            return "absent"
        else:
            node.remove(old)
            return "removed"
    if old is not None:
        old.items[2].set(str(value))
        return "set"
    new = sexpr.build(symgen.prop_spec(name, str(value), hide=True))
    last = list(node.lists("property"))
    if last:
        node.insert_after(last[-1], new)
    else:
        node.insert(2, new)
    return "added"


def _rename_symbol(node: sexpr.SList, name: str) -> None:
    node.items[1] = sexpr.Atom(sexpr.quote(name), " ")
    for sub in node.lists("symbol"):
        parts = (sub.value(0, "") or "").rsplit("_", 2)
        if len(parts) == 3:
            sub.items[1] = sexpr.Atom(sexpr.quote(f"{name}_{parts[1]}_{parts[2]}"), " ")


def _pins_out(info) -> list[dict[str, Any]]:
    return [{"number": p["number"], "name": p["name"], "type": p["type"], "unit": p["unit"],
             "at": p["at"], **({"hidden": True} if p["hidden"] else {})} for p in info.pins]


def _pad_from_dict(d: dict[str, Any]) -> fpgen.Pad:
    try:
        at = [float(v) for v in d["at"]]
        size = d.get("size")
        if size is None:
            raise KeyError("size")
        size = [float(size)] * 2 if isinstance(size, (int, float)) else [float(v) for v in size]
        if len(size) == 1:
            size = size * 2
    except (KeyError, TypeError, ValueError) as e:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"pad {d}: needs at [x, y] and size "
                                f"([w, h] or a diameter) ({e})") from None
    drill = d.get("drill")
    if isinstance(drill, list):
        drill = tuple(float(v) for v in drill) if len(drill) == 2 else float(drill[0])
    kind = d.get("type") or ("thru_hole" if drill else "smd")
    if kind not in ("smd", "thru_hole", "np_thru_hole", "connect"):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"pad type {kind!r}: use smd, "
                                "thru_hole, np_thru_hole or connect")
    if kind in ("thru_hole", "np_thru_hole") and not drill:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"pad {d.get('number')}: {kind} needs drill")
    shape = d.get("shape") or ("roundrect" if kind == "smd" else "circle")
    if shape not in ("roundrect", "rect", "circle", "oval", "trapezoid"):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"pad shape {shape!r}")
    return fpgen.Pad(str(d.get("number", "")), kind, shape, (at[0], at[1]),
                     (size[0], size[1]), drill=drill, layers=d.get("layers"),
                     angle=at[2] if len(at) > 2 else 0.0, rratio=d.get("rratio"))


def register(app) -> None:
    def sym_edit(lib: str, project: str | None, create: bool = False) -> SymbolLibEdit:
        return SymbolLibEdit(_writable("sym", lib, project), app.cli, create=create)

    def fp_edit(lib: str, project: str | None) -> FootprintLibEdit:
        return FootprintLibEdit(_writable("fp", lib, project), app.cli)

    # --- library files and tables --------------------------------------------------

    @app.tool("edit", idempotent=False, title="Create a library")
    def lib_create(kind: Kind,
                   path: Annotated[str, Field(description="New .kicad_sym file or .pretty folder")],
                   nickname: Annotated[str | None, Field(
                       description="Register it under this name; default the file name")] = None,
                   scope: Annotated[Literal["project", "global", "none"], Field(
                       description="Which lib table to add it to (none: don't register)")] = "project",
                   project: Project = None, description: str = "") -> dict[str, Any]:
        """Create an empty symbol library (.kicad_sym) or footprint library (.pretty)
        and add it to the project's or the global lib table. A project library inside
        the project folder is registered as ${KIPRJMOD}/…, so the project stays portable."""
        ext = ".kicad_sym" if kind == "sym" else ".pretty"
        p = Path(path).expanduser()
        if p.suffix != ext:
            p = p.with_name(p.name + ext)
        pdir = _project_dir(project)
        if not p.is_absolute():
            p = (pdir or Path.cwd()) / p
        if p.exists():
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{p} already exists",
                                    hint="lib_add registers an existing library")
        if scope == "project" and pdir is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "scope=project needs project",
                                    hint="pass project, or scope=global / none")
        if kind == "sym":
            SymbolLibEdit(p, app.cli, create=True).save()
        else:
            p.mkdir(parents=True)
        out: dict[str, Any] = {"created": str(p)}
        if scope != "none":
            out["registered"] = table_add(kind, scope, pdir, nickname or p.stem, p, description)
            if scope == "project":
                out["note"] = "reopen the project in KiCad to see the new library"
        return out

    @app.tool("edit", title="Add a library to a lib table")
    def lib_add(kind: Kind,
                path: Annotated[str, Field(description=".kicad_sym file or .pretty folder")],
                nickname: str, scope: Scope = "project", project: Project = None,
                description: str = "") -> dict[str, Any]:
        """Register an existing library in the project's or the global lib table."""
        p = Path(path).expanduser().resolve()
        if not p.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"{p} does not exist")
        if kind == "sym":
            SymbolLibEdit(p, app.cli)  # refuses anything that isn't a symbol library
        else:
            FootprintLibrary(p)
        out = table_add(kind, scope, _project_dir(project), nickname, p, description)
        out["note"] = ("KiCad keeps the global table in memory: restart KiCad, or the next "
                       "change in its library manager may drop this entry"
                       if scope == "global" else "reopen the project in KiCad to see it")
        return out

    @app.tool("edit", destructive=True, title="Remove a library from a lib table")
    def lib_remove(kind: Kind, nickname: str, scope: Scope = "project",
                   project: Project = None) -> dict[str, Any]:
        """Remove a library from a lib table. The library files stay where they are."""
        return table_remove(kind, scope, _project_dir(project), nickname)

    @app.tool("edit", title="Upgrade a library to the KiCad 10 format")
    def lib_upgrade(kind: Kind, lib: Annotated[str, Field(
                        description="Nickname, .kicad_sym file or .pretty folder")],
                    project: Project = None) -> dict[str, Any]:
        """Re-save a symbol or footprint library in the current KiCad format (kicad-cli
        upgrade); also converts legacy .lib files."""
        p = _writable(kind, lib, project)
        res = app.cli.run(kind, "upgrade", "--force", str(p))
        return {"library": str(p), "output": (res.stdout or "").strip()[-400:]}

    # --- symbols ---------------------------------------------------------------------

    @app.tool("edit", idempotent=False, title="Create a symbol")
    def sym_create(
            lib: SymLib, name: str,
            pins: Annotated[list[dict[str, Any]] | None, Field(description=PIN_DOC)] = None,
            pin_table: Annotated[str | None, Field(
                description="Instead of pins: a pin table pasted from a datasheet (CSV, "
                            "TSV, | or space separated; header optional), e.g. "
                            "'Pin Name Type\\n1 VDD PWR\\n2 SDA I/O'")] = None,
            reference: Annotated[str, Field(description="Reference prefix: U, J, Q, …")] = "U",
            footprint: Annotated[str | None, Field(description="Default Library:Footprint")] = None,
            datasheet: str | None = None, description: str | None = None,
            keywords: str | None = None,
            fp_filters: Annotated[str | None, Field(
                description="Footprint name globs, space separated, e.g. 'SOIC*3.9x4.9mm*'")] = None,
            fields: Annotated[dict[str, str] | None, Field(
                description="Extra fields, e.g. {'MPN': '…', 'LCSC': '…'}")] = None,
            stack_power: Annotated[bool, Field(
                description="Stack supply pins of the same name into one")] = True,
            replace: bool = False, project: Project = None) -> dict[str, Any]:
        """Create a box symbol from a pin list or a datasheet pin table, laid out on the
        2.54 mm grid (inputs left, outputs right, supplies top, grounds bottom; per unit
        for multi-unit parts). Look at it with screenshot target=symbol afterwards."""
        notes: list[str] = []
        if pins and pin_table:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give pins or pin_table, not both")
        try:
            if pin_table:
                specs, notes = symgen.parse_pin_table(pin_table)
            elif pins:
                specs = [symgen.pin_from_dict(p) for p in pins]
            else:
                raise ValueError("give pins or pin_table")
        except ValueError as e:
            raise errors.KicadError(errors.INVALID_ARGUMENT, str(e)) from None
        dup = {(p.number, p.unit) for p in specs if sum(1 for q in specs
                                                        if (q.number, q.unit) == (p.number, p.unit)) > 1}
        if dup:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"duplicate pin numbers: {sorted(n for n, _ in dup)}")
        ed = sym_edit(lib, project)
        f = dict(fields or {})
        for k, v in (("Footprint", footprint), ("Datasheet", datasheet),
                     ("Description", description), ("ki_keywords", keywords),
                     ("ki_fp_filters", fp_filters)):
            if v is not None:
                f[k] = v
        units = symgen.layout(specs, stack_power)
        node = symgen.symbol_node(name, specs, units, f, reference,
                                  hide_pin_numbers=False, hide_pin_names=False)
        ed.add(node, replace=replace)
        back = ed.save()[name]
        stacked = [p.number for p in specs if p.stacked]
        out = {"lib_id": f"{lib}:{name}", "file": str(ed.path), "pins": len(back.pins),
               "units": back.units,
               "body_mm": [[round(u.box[2] - u.box[0], 2), round(u.box[1] - u.box[3], 2)]
                           for u in units],
               "sides": {s: [p.number for p in specs if p.at and not p.stacked and
                             p.at[2] == {"left": 0, "right": 180, "top": 270, "bottom": 90}[s]]
                         for s in symgen.SIDES},
               "note": NOTE}
        if stacked:
            out["stacked_hidden_pins"] = stacked
        if notes:
            out["notes"] = notes
        return out

    @app.tool("edit", idempotent=False, title="Edit symbol pins")
    def sym_edit_pins(
            lib_id: SymId,
            set: Annotated[list[dict[str, Any]] | None, Field(
                description="Changes by pin number: [{number, name?, type?, shape?, hidden?, "
                            "new_number?, unit?}]")] = None,
            add: Annotated[list[dict[str, Any]] | None, Field(
                description="New pins, as for sym_create (placed by a relayout)")] = None,
            remove: Annotated[list[str] | None, Field(description="Pin numbers to delete")] = None,
            relayout: Annotated[bool | None, Field(
                description="Redraw the body and lay the pins out again (keeps each pin's "
                            "side); default only when pins are added")] = None,
            project: Project = None) -> dict[str, Any]:
        """Rename, retype, renumber, hide, add or remove pins of a library symbol. A
        relayout replaces the body with a box, so leave it off for hand-drawn symbols."""
        lib, name = _split(lib_id, ".kicad_sym")
        ed = sym_edit(lib, project)
        node = ed.get(name)
        if node.get("extends"):
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{name} is derived from {node.get('extends')}",
                                    hint="edit the parent symbol's pins")
        pin_nodes = [(sub, p) for sub in node.lists("symbol") for p in sub.lists("pin")]

        def number(p):
            n = p.find("number")
            return n.value(0, "") if n else ""
        by_num: dict[str, list] = {}
        for sub, p in pin_nodes:
            by_num.setdefault(number(p), []).append((sub, p))
        changed: list[str] = []
        for ch in set or []:
            num = str(ch.get("number", ""))
            if num not in by_num:
                raise errors.KicadError(errors.NOT_FOUND, f"{name} has no pin {num!r}")
            for _sub, p in by_num[num]:
                if "name" in ch:
                    p.find("name").items[1].set(str(ch["name"]) or "~")
                if "type" in ch:
                    t = symgen.pin_type_from_word(str(ch["type"]))
                    if t is None:
                        raise errors.KicadError(errors.INVALID_ARGUMENT, f"pin type {ch['type']!r}")
                    p.items[1].set(Sym(t))
                if "shape" in ch:
                    if ch["shape"] not in symgen.PIN_SHAPES:
                        raise errors.KicadError(errors.INVALID_ARGUMENT, f"pin shape {ch['shape']!r}")
                    p.items[2].set(Sym(ch["shape"]))
                if "hidden" in ch:
                    old = p.find("hide")
                    if old is not None:
                        p.remove(old)
                    for a in [i for i in p.items[3:] if isinstance(i, sexpr.Atom) and i.raw == "hide"]:
                        p.items.remove(a)
                    if ch["hidden"]:
                        p.insert(p.items.index(p.find("name")), sexpr.build(["hide", Sym("yes")]))
                if "new_number" in ch:
                    p.find("number").items[1].set(str(ch["new_number"]))
            changed.append(num)
        removed: list[str] = []
        for num in remove or []:
            num = str(num)
            if num not in by_num:
                raise errors.KicadError(errors.NOT_FOUND, f"{name} has no pin {num!r}")
            for sub, p in by_num.pop(num):
                sub.remove(p)
            removed.append(num)
        try:
            new = [symgen.pin_from_dict(p) for p in add or []]
        except ValueError as e:
            raise errors.KicadError(errors.INVALID_ARGUMENT, str(e)) from None
        if relayout is None:
            relayout = bool(new)
        if new and not relayout:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "added pins need relayout=true")
        if relayout:
            _relayout(node, name, new)
        ed.touched.add(name)
        back = ed.save()[name]
        return {"lib_id": lib_id, "changed": changed, "removed": removed,
                "added": [p.number for p in new], "relayout": relayout,
                "pins": _pins_out(back), "note": NOTE}

    def _relayout(node: sexpr.SList, name: str, new: list[symgen.PinSpec]) -> None:
        info = symbol_info(node)
        side_of = {0: "left", 180: "right", 270: "top", 90: "bottom"}
        specs = []
        for p in info.pins:
            if p["body_style"] != 1:
                continue
            ang = int(round(p["at"][2])) % 360 if len(p["at"]) > 2 else 0
            spec = symgen.PinSpec(p["number"], p["name"] or "~", p["type"],
                                  side_of.get(ang), max(p["unit"], 1), p["shape"] or "line",
                                  p["hidden"])
            specs.append(spec)
        nums = {(s.number, s.unit) for s in specs}
        for p in new:
            if (p.number, p.unit) in nums:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"pin {p.number} already exists")
            specs.append(p)
        units = symgen.layout(specs, stack_power=False)
        fresh = symgen.symbol_node(name, specs, units, {})
        for sub in list(node.lists("symbol")):
            node.remove(sub)
        anchor = list(node.lists("property"))[-1]
        for sub in reversed(list(fresh.lists("symbol"))):
            node.insert_after(anchor, sexpr.copy(sub))
        fresh_props = {p.value(0): p for p in fresh.lists("property")}
        for p in node.lists("property"):
            if p.value(0) in ("Reference", "Value"):
                at = fresh_props[p.value(0)].find("at")
                p.set("at", *at.nums())

    @app.tool("edit", title="Set symbol fields")
    def sym_set_fields(lib_id: SymId,
                       fields: Annotated[dict[str, str | None], Field(
                           description="Field: value; null removes a custom field. Value, "
                                       "Footprint, Datasheet, Description, Keywords, "
                                       "Footprint filters or any custom name")],
                       project: Project = None) -> dict[str, Any]:
        """Set, add or remove fields of a library symbol (new custom fields are hidden)."""
        lib, name = _split(lib_id, ".kicad_sym")
        ed = sym_edit(lib, project)
        node = ed.get(name)
        done = {k: _set_sym_field(node, k, v) for k, v in fields.items()}
        ed.touched.add(name)
        back = ed.save()[name]
        return {"lib_id": lib_id, "fields": done, "properties": back.properties, "note": NOTE}

    @app.tool("edit", idempotent=False, title="Derive a symbol")
    def sym_derive(parent: Annotated[SymId, Field(description="Library:Symbol to derive from")],
                   name: str,
                   fields: Annotated[dict[str, str] | None, Field(
                       description="Fields that differ from the parent (Value defaults to name)")] = None,
                   project: Project = None) -> dict[str, Any]:
        """Add a derived symbol (an alias sharing the parent's pins and body, with its own
        fields, e.g. another part number) to the parent's library."""
        lib, pname = _split(parent, ".kicad_sym")
        ed = sym_edit(lib, project)
        ed.get(pname)
        f = {"Value": name, **{_field_name(k): v for k, v in (fields or {}).items()}}
        props = [symgen.prop_spec(k, v, hide=k not in ("Reference", "Value"))
                 for k, v in f.items()]
        node = sexpr.build(["symbol", name, ["extends", pname], *props,
                            ["embedded_fonts", Sym("no")]])
        ed.add(node)
        back = ed.save()[name]
        return {"lib_id": f"{lib}:{name}", "extends": pname, "pins": len(back.pins),
                "properties": back.properties, "note": NOTE}

    @app.tool("edit", idempotent=False, title="Copy a symbol into a library")
    def sym_copy(source: Annotated[SymId, Field(description="Library:Symbol to copy, e.g. a stock one")],
                 lib: Annotated[str, Field(description="Destination library (nickname or path)")],
                 name: Annotated[str | None, Field(description="New name; default the same")] = None,
                 replace: bool = False, project: Project = None) -> dict[str, Any]:
        """Copy a symbol into another (your own) library to change it there. A derived
        symbol is copied with its parent merged in."""
        slib, sname = _split(source, ".kicad_sym")
        nodes = SymbolLibrary(_lib_path("sym", slib, project)).nodes()
        if sname not in nodes:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbol {sname!r} in {slib}")
        node = _flatten(nodes, sname, 0)
        node.items[1] = sexpr.Atom(sexpr.quote(sname), " ")
        new = name or sname
        _rename_symbol(node, new)
        ed = sym_edit(lib, project)
        ed.add(node, replace=replace)
        back = ed.save()[new]
        return {"lib_id": f"{lib}:{new}", "copied_from": source, "pins": len(back.pins),
                "note": NOTE}

    @app.tool("edit", destructive=True, title="Delete a symbol")
    def sym_delete(lib_id: SymId, project: Project = None) -> dict[str, Any]:
        """Delete a symbol from its library. Refused while other symbols derive from it.
        Schematics keep their own copy, so placed parts are not affected."""
        lib, name = _split(lib_id, ".kicad_sym")
        ed = sym_edit(lib, project)
        kids = ed.children(name)
        if kids:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{', '.join(kids)} derive from {name}",
                                    hint="delete those first")
        ed.remove(name)
        ed.save()
        return {"deleted": lib_id, "file": str(ed.path)}

    # --- footprints ------------------------------------------------------------------

    @app.tool("edit", idempotent=False, title="Generate a footprint (IPC-7351B)")
    def fp_generate(
            lib: FpLib,
            kind: Annotated[Literal[tuple(fpgen.KINDS)], Field(  # type: ignore[valid-type]
                description="chip, molded (SOD/SMA/tantalum), melf, gullwing "
                            "(SOIC/SOP/SSOP/TSSOP/MSOP), jlead (SOJ, or PLCC with quad=true), "
                            "sot23, qfp, qfn (or DFN with dual=true), bga, pin_header, "
                            "tht_axial, tht_radial, test_point or mounting_hole")],
            params: Annotated[dict[str, Any], Field(description=(
                "mm; a dimension is a number or [min, max] from the datasheet. "
                "chip: size ('0603' or '1608') or body_length, body_width, terminal_length; "
                "prefix R/C/L. "
                "molded: body_length (with leads), body_width, terminal_length, "
                "terminal_width?, polarized, prefix D/CP/L. "
                "melf: body_length, diameter, terminal_length (end cap), polarized, prefix. "
                "jlead: pins, pitch, span (outside the J bends), lead_length, lead_width, "
                "body, quad?, span_y?, pins_x?. "
                "gullwing: pins, pitch, span (lead tip to tip), lead_length, lead_width, "
                "body [w, l], ep [w, l]?, prefix. "
                "sot23: pins 3/5/6. "
                "qfp: pins, pitch, span, lead_length, lead_width, body, span_y?, pins_x?, ep?. "
                "qfn: pins, pitch, body [x, y], terminal_length, terminal_width, ep?, dual?, "
                "ep_vias [rows, cols]?. "
                "bga: rows, cols, pitch, ball, pad?, body?, depopulate ['A1', …]?. "
                "pin_header: pins_per_row, rows 1/2, pitch, drill, pad, prefix PinHeader/"
                "PinSocket. tht_axial: pitch, drill, pad, body_length, body_diameter. "
                "tht_radial: pitch, drill, pad, diameter, polarized. test_point: pad, drill?. "
                "mounting_hole: drill, pad? (plated ring), screw ('M3')."))],
            density: Annotated[Literal["most", "nominal", "least"], Field(
                description="IPC-7351B density level for SMD lands")] = "nominal",
            name: Annotated[str | None, Field(description="Default: KiCad-style name")] = None,
            model: Annotated[str | None, Field(description="3D model path, e.g. "
                                                           "${KICAD10_3DMODEL_DIR}/…step")] = None,
            replace: bool = False, project: Project = None) -> dict[str, Any]:
        """Generate a footprint with IPC-7351B land patterns (pads from the datasheet's
        min/max dimensions), fab outline, silkscreen kept clear of pads, courtyard and
        pin 1 marks, into a .pretty library. Returns the land calculation. Look at it
        with screenshot target=footprint and compare with the datasheet's land pattern."""
        gen = fpgen.KINDS[kind]
        args = {k: (tuple(v) if isinstance(v, list) and k in ("span", "span_y") else v)
                for k, v in params.items()}
        accepted = inspect.signature(gen).parameters
        unknown = [k for k in args if k not in accepted]
        if unknown:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{kind} does not take {', '.join(unknown)}",
                                    hint=f"{kind} takes {', '.join(accepted)}")
        if "density" in accepted:
            args["density"] = density
        if name:
            args["name"] = name
        try:
            fp = gen(**args)
        except (TypeError, ValueError) as e:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{kind}: {e}") from None
        if model:
            fp.model = model
        ed = fp_edit(lib, project)
        written = ed.write(fp.name, fp.text(), replace=replace)
        return {"lib_id": f"{lib}:{fp.name}", **written, **fp.report, "note": NOTE}

    @app.tool("edit", idempotent=False, title="Create a footprint from pads")
    def fp_create(lib: FpLib, name: str,
                  pads: Annotated[list[dict[str, Any]], Field(description=(
                      "[{number, at [x, y(, angle)], size [w, h] or d, type smd|thru_hole|"
                      "np_thru_hole, shape roundrect|rect|circle|oval, drill (d or [w, h] "
                      "oval), layers?}] in mm, y down"))],
                  body: Annotated[list[float] | None, Field(
                      description="Body [w, l] centred on the origin: fab and silk outline")] = None,
                  description: str = "", tags: str = "",
                  courtyard: Annotated[float, Field(description="Courtyard margin (mm)")] = 0.25,
                  model: str | None = None, replace: bool = False,
                  project: Project = None) -> dict[str, Any]:
        """Create a footprint from explicit pads (for parts no generator covers); the
        courtyard, fab outline, silkscreen and texts are added."""
        fp = fpgen.from_pads(name, [_pad_from_dict(p) for p in pads], description, tags,
                             body, courtyard)
        fp.model = model
        ed = fp_edit(lib, project)
        return {"lib_id": f"{lib}:{name}", **ed.write(name, fp.text(), replace=replace),
                "note": NOTE}

    @app.tool("edit", idempotent=False, title="Edit footprint pads")
    def fp_edit_pads(
            lib_id: FpId,
            set: Annotated[list[dict[str, Any]] | None, Field(
                description="Changes by pad number (all pads with it): [{number, at?, size?, "
                            "shape?, drill?, type?, layers?, new_number?}]")] = None,
            add: Annotated[list[dict[str, Any]] | None, Field(
                description="New pads, as for fp_create")] = None,
            remove: Annotated[list[str] | None, Field(description="Pad numbers to delete")] = None,
            update_courtyard: Annotated[bool, Field(
                description="Redraw the courtyard around pads and body")] = True,
            project: Project = None) -> dict[str, Any]:
        """Move, resize, renumber, add or remove pads of a library footprint."""
        lib, name = _split(lib_id, ".pretty")
        ed = fp_edit(lib, project)
        doc = ed.read(name)
        root = doc.root
        pads: dict[str, list[sexpr.SList]] = {}
        for p in root.lists("pad"):
            pads.setdefault(p.value(0, ""), []).append(p)
        for ch in set or []:
            num = str(ch.get("number", ""))
            if num not in pads:
                raise errors.KicadError(errors.NOT_FOUND, f"{name} has no pad {num!r}")
            for p in pads[num]:
                if "at" in ch:
                    p.set("at", *[float(v) for v in ch["at"]])
                if "size" in ch:
                    s = ch["size"]
                    s = [s, s] if isinstance(s, (int, float)) else s
                    p.set("size", *[float(v) for v in s])
                if "type" in ch:
                    p.items[2].set(Sym(ch["type"]))
                if "shape" in ch:
                    p.items[3].set(Sym(ch["shape"]))
                    if ch["shape"] == "roundrect" and p.find("roundrect_rratio") is None:
                        size = p.find("size").nums()
                        p.set("roundrect_rratio", fpgen.rratio(*size))
                if "drill" in ch:
                    d = ch["drill"]
                    if d is None:
                        old = p.find("drill")
                        if old is not None:
                            p.remove(old)
                    elif isinstance(d, list) and len(d) == 2:
                        old = p.find("drill")
                        new = sexpr.build(["drill", Sym("oval"), float(d[0]), float(d[1])])
                        if old is not None:
                            p.items[p.items.index(old)] = new
                            new.pre = old.pre
                        else:
                            p.insert(p.items.index(p.find("layers")), new)
                    else:
                        d = float(d[0] if isinstance(d, list) else d)
                        old = p.find("drill")
                        if old is not None:
                            new = sexpr.build(["drill", d])
                            p.items[p.items.index(old)] = new
                            new.pre = old.pre
                        else:
                            p.insert(p.items.index(p.find("layers")), sexpr.build(["drill", d]))
                if "layers" in ch:
                    p.set("layers", *[str(v) for v in ch["layers"]])
                if "new_number" in ch:
                    p.items[1].set(str(ch["new_number"]))
        for num in remove or []:
            num = str(num)
            if num not in pads:
                raise errors.KicadError(errors.NOT_FOUND, f"{name} has no pad {num!r}")
            for p in pads.pop(num):
                root.remove(p)
        last = list(root.lists("pad"))
        for d in add or []:
            node = _pad_from_dict(d).node()
            if last:
                root.insert_after(last[-1], node)
            else:
                root.append(node)
            last = [node]
        if update_courtyard:
            _redraw_courtyard(root)
        written = ed.write(name, doc.to_str(), replace=True)
        info = footprint_info(sexpr.parse(doc.to_str()).root)
        return {"lib_id": lib_id, **written, "pad_list": info.pads, "note": NOTE}

    def _redraw_courtyard(root: sexpr.SList) -> None:
        info = footprint_info(root)
        boxes = []
        for p in info.pads:
            if not p["size"] or not p["at"]:
                continue
            w, h = p["size"][:2]
            if len(p["at"]) > 2 and int(round(p["at"][2])) % 180 == 90:
                w, h = h, w
            x, y = p["at"][:2]
            boxes.append([x - w / 2, y - h / 2, x + w / 2, y + h / 2])
        for g in root.lists():
            if g.head and g.head.startswith("fp_") and g.get("layer") == "F.Fab":
                for key in ("start", "end"):
                    pt = g.find(key)
                    if pt is not None and g.head in ("fp_line", "fp_rect"):
                        x, y = pt.nums()[:2]
                        boxes.append([x, y, x, y])
        old = [g for g in root.lists() if g.head and g.head.startswith("fp_")
               and g.get("layer") in ("F.CrtYd", "B.CrtYd")]
        if not boxes:
            return
        tmp = fpgen.Footprint("x")
        tmp.pads = []
        tmp.courtyard(0.25, boxes)
        anchor = old[0] if old else next((g for g in root.lists() if g.head and
                                          g.head.startswith("fp_")), None)
        node = sexpr.build(tmp.graphics[-1])
        if anchor is not None:
            root.insert(root.items.index(anchor), node)
        else:
            last = list(root.lists("pad"))
            root.insert(root.items.index(last[0]) if last else len(root.items), node)
        for g in old:
            root.remove(g)

    @app.tool("edit", title="Set footprint fields, attributes and 3D model")
    def fp_set_fields(
            lib_id: FpId, description: str | None = None, tags: str | None = None,
            fields: Annotated[dict[str, str | None] | None, Field(
                description="Properties to set (null removes a custom one)")] = None,
            attributes: Annotated[list[str] | None, Field(
                description="Replace the attributes: smd or through_hole, plus board_only, "
                            "exclude_from_pos_files, exclude_from_bom, allow_missing_courtyard, "
                            "dnp")] = None,
            model: Annotated[str | None, Field(
                description="3D model path ('' removes the models)")] = None,
            model_offset: Annotated[list[float] | None, Field(description="[x, y, z] mm")] = None,
            model_rotate: Annotated[list[float] | None, Field(description="[x, y, z] degrees")] = None,
            model_scale: list[float] | None = None,
            project: Project = None) -> dict[str, Any]:
        """Change a library footprint's description, tags, fields, attributes or 3D
        model (offset, rotation and scale apply to the model given here or to the
        existing one)."""
        lib, name = _split(lib_id, ".pretty")
        ed = fp_edit(lib, project)
        doc = ed.read(name)
        root = doc.root
        anchor = root.find("layer")

        def set_top(key, value):
            node = root.find(key)
            if node is not None:
                node.items[1].set(value)
            else:
                new = sexpr.build([key, value])
                after = root.find("descr") if key == "tags" and root.find("descr") else anchor
                root.insert_after(after, new)
        if description is not None:
            set_top("descr", description)
            desc = next((p for p in root.lists("property") if p.value(0) == "Description"), None)
            if desc is not None:
                desc.items[2].set(description)
        if tags is not None:
            set_top("tags", tags)
        for k, v in (fields or {}).items():
            props = {p.value(0): p for p in root.lists("property")}
            if v is None:
                if k in props and k not in ("Reference", "Value", "Datasheet", "Description"):
                    root.remove(props[k])
                continue
            if k in props:
                props[k].items[2].set(str(v))
            else:
                new = sexpr.build(["property", k, str(v), ["at", 0, 0, 0], ["layer", "F.Fab"],
                                   ["hide", Sym("yes")],
                                   ["effects", ["font", ["size", 1, 1], ["thickness", 0.15]]]])
                root.insert_after(list(root.lists("property"))[-1], new)
        if attributes is not None:
            bad = [a for a in attributes if a not in (
                "smd", "through_hole", "board_only", "exclude_from_pos_files",
                "exclude_from_bom", "allow_missing_courtyard", "dnp", "allow_soldermask_bridges")]
            if bad:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown attributes {bad}")
            old = root.find("attr")
            new = sexpr.build(["attr", *[Sym(a) for a in attributes]])
            if old is not None:
                root.items[root.items.index(old)] = new
                new.pre = old.pre
            else:
                root.insert_after(list(root.lists("property"))[-1], new)
        models = list(root.lists("model"))
        if model is not None:
            for m in models:
                root.remove(m)
            models = []
            if model:
                new = sexpr.build(["model", model, ["offset", ["xyz", 0, 0, 0]],
                                   ["scale", ["xyz", 1, 1, 1]], ["rotate", ["xyz", 0, 0, 0]]])
                root.append(new)
                models = [new]
        for key, vals in (("offset", model_offset), ("rotate", model_rotate),
                          ("scale", model_scale)):
            if vals is None:
                continue
            if not models:
                raise errors.KicadError(errors.INVALID_ARGUMENT, "the footprint has no 3D model")
            for m in models:
                m.find(key).set("xyz", *[float(v) for v in vals])
        ed.write(name, doc.to_str(), replace=True)
        info = footprint_info(root)
        return {"lib_id": lib_id, **info.summary(), "models": info.models, "note": NOTE}

    @app.tool("edit", idempotent=False, title="Copy a footprint into a library")
    def fp_copy(source: Annotated[FpId, Field(description="Library:Footprint to copy")],
                lib: Annotated[str, Field(description="Destination library (nickname or path)")],
                name: Annotated[str | None, Field(description="New name; default the same")] = None,
                replace: bool = False, project: Project = None) -> dict[str, Any]:
        """Copy a footprint (e.g. a stock one) into your own library to change it there."""
        slib, sname = _split(source, ".pretty")
        text = FootprintLibrary(_lib_path("fp", slib, project)).file(sname).read_text(encoding="utf-8")
        new = name or sname
        doc = sexpr.parse(text)
        if new != sname:
            val = next((p for p in doc.root.lists("property") if p.value(0) == "Value"), None)
            if val is not None and val.value(1) == sname:
                val.items[2].set(new)
        ed = fp_edit(lib, project)
        return {"lib_id": f"{lib}:{new}", "copied_from": source,
                **ed.write(new, doc.to_str(), replace=replace), "note": NOTE}

    @app.tool("edit", destructive=True, title="Delete a footprint")
    def fp_delete(lib_id: FpId, project: Project = None) -> dict[str, Any]:
        """Delete a footprint from its library. Boards keep their own copy."""
        lib, name = _split(lib_id, ".pretty")
        return {"deleted": lib_id, "file": fp_edit(lib, project).delete(name)}

    # --- cross-check ------------------------------------------------------------------

    @app.tool(title="Check symbol pins against footprint pads")
    def sym_check(
            lib_id: Annotated[str | None, Field(description="Library:Symbol to check")] = None,
            footprint: Annotated[str | None, Field(
                description="Library:Footprint; default the symbol's Footprint field")] = None,
            schematic: Annotated[str | None, Field(
                description="Instead: check every placed part of this schematic")] = None,
            project: Project = None) -> dict[str, Any]:
        """Compare a symbol's pin numbers with its footprint's pad numbers: pins with no
        pad (they would end up unconnected on the board) and numbered pads with no pin
        (an unconnected copper pad). With schematic, every placed part with a footprint
        is checked against its symbol as placed."""
        if schematic:
            return _check_schematic(schematic)
        if not lib_id:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "give lib_id or schematic")
        lib, name = _split(lib_id, ".kicad_sym")
        info = SymbolLibrary(_lib_path("sym", lib, project)).get(name)
        fp_id = footprint or info.properties.get("Footprint", "")
        if not fp_id:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{name} has no Footprint field",
                                    hint="pass footprint")
        flib, fname = _split(fp_id, ".pretty")
        fpi = FootprintLibrary(_lib_path("fp", flib, project)).get(fname)
        return {"symbol": lib_id, "footprint": fp_id, **_compare(info.pins, fpi.pads)}

    def _check_schematic(schematic: str) -> dict[str, Any]:
        root = root_schematic(schematic)
        sch = Schematic(root)
        pdir = root.parent
        parts: dict[str, Any] = {}
        for s in sch.symbols(include_power=False):
            if not s.on_board or s.reference in parts:
                continue
            parts[s.reference] = s
        rows, problems = [], 0
        fp_cache: dict[str, Any] = {}
        for ref, s in sorted(parts.items()):
            sheet = next(sh for sh in sch.sheets if sh.path == s.sheet_path)
            lib = sch.lib_symbol(sheet.root, s.lib_id)
            if not s.footprint:
                rows.append({"ref": ref, "issue": "no footprint"})
                problems += 1
                continue
            if lib is None:
                rows.append({"ref": ref, "issue": f"symbol {s.lib_id} missing from the schematic"})
                problems += 1
                continue
            if s.footprint not in fp_cache:
                try:
                    flib, fname = _split(s.footprint, ".pretty")
                    fp_cache[s.footprint] = FootprintLibrary(
                        Path(find_lib("fp", flib, pdir).path)).get(fname)
                except errors.KicadError as e:
                    fp_cache[s.footprint] = e
            fpi = fp_cache[s.footprint]
            if isinstance(fpi, errors.KicadError):
                rows.append({"ref": ref, "footprint": s.footprint, "issue": fpi.message})
                problems += 1
                continue
            res = _compare(symbol_info(lib).pins, fpi.pads)
            if not res["ok"]:
                problems += 1
                rows.append({"ref": ref, "lib_id": s.lib_id, "footprint": s.footprint, **res})
        return {"checked": len(parts), "with_problems": problems, "problems": rows}

    def _compare(pins, pads) -> dict[str, Any]:
        pin_nums = {p["number"] for p in pins if p["number"]}
        nc = {p["number"] for p in pins if p["type"] == "no_connect"}
        pad_nums = {p["number"] for p in pads if p["number"]}
        no_pad = sorted(pin_nums - pad_nums, key=symgen._num_key)
        no_pin = sorted(pad_nums - pin_nums, key=symgen._num_key)
        out: dict[str, Any] = {"pins": len(pin_nums), "pads": len(pad_nums)}
        real = [n for n in no_pad if n not in nc]
        out["ok"] = not real and not no_pin
        if real:
            out["pins_without_pad"] = real
        if no_pin:
            out["pads_without_pin"] = no_pin
        if set(no_pad) & nc:
            out["nc_pins_without_pad"] = sorted(set(no_pad) & nc, key=symgen._num_key)
        return out
