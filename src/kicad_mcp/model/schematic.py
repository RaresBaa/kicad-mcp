"""Read-only model of a (hierarchical) schematic, from the files.

Hierarchy: the root sheet's instance path is "/<root uuid>"; each sub-sheet appends
"/<sheet uuid>". A symbol's reference and unit live in its (instances (project …
(path "<sheet path>" (reference …) (unit …)))) entry for the sheet path it is shown
under, so a sheet file used twice yields two sets of references.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import errors
from ..backends import sexpr

STANDARD_FIELDS = ("Reference", "Value", "Footprint", "Datasheet", "Description")


@dataclass
class SheetInstance:
    path: str                 # instance path, "/root-uuid/sheet-uuid"
    file: Path
    name: str                 # sheet name ("Root" for the top)
    page: str | None
    parent: str | None        # parent instance path
    root: sexpr.SList = field(repr=False)


@dataclass
class SymbolInstance:
    reference: str
    unit: int
    lib_id: str
    value: str
    footprint: str
    fields: dict[str, str]
    at: list[float]           # x, y, rotation (mm, degrees)
    mirror: str | None
    uuid: str
    sheet_path: str
    sheet_file: str
    in_bom: bool
    on_board: bool
    dnp: bool
    exclude_from_sim: bool
    is_power: bool

    def summary(self) -> dict[str, Any]:
        return {
            "ref": self.reference, "unit": self.unit, "value": self.value,
            "footprint": self.footprint, "lib_id": self.lib_id,
            "at": self.at, "sheet": self.sheet_path, "dnp": self.dnp,
            "in_bom": self.in_bom, "on_board": self.on_board,
        }


def _bool(node: sexpr.SList, name: str, default: bool) -> bool:
    v = node.get(name)
    return default if v is None else v == "yes"


def _properties(node: sexpr.SList) -> dict[str, str]:
    return {p.value(0, ""): p.value(1, "") for p in node.lists("property")}


class Schematic:
    def __init__(self, root_file: Path) -> None:
        self.root_file = root_file.resolve()
        self.project_name = self.root_file.stem
        self.sheets: list[SheetInstance] = []
        self._docs: dict[Path, sexpr.Document] = {}
        self._load()

    def doc(self, file: Path) -> sexpr.Document:
        file = file.resolve()
        if file not in self._docs:
            try:
                text = file.read_text(encoding="utf-8")
            except OSError as e:
                raise errors.KicadError(errors.NOT_FOUND, f"cannot read {file}: {e}") from None
            try:
                self._docs[file] = sexpr.parse(text)
            except sexpr.SexprError as e:
                raise errors.KicadError(errors.PARSE_FAILED, f"{file.name}: {e}") from None
        return self._docs[file]

    def _load(self) -> None:
        root = self.doc(self.root_file).root
        if root.head != "kicad_sch":
            raise errors.KicadError(errors.PARSE_FAILED, f"{self.root_file} is not a schematic")
        root_path = "/" + (root.get("uuid") or "")
        stack = [(self.root_file, root_path, "Root", "1", None, 0)]
        while stack:
            file, path, name, page, parent, depth = stack.pop()
            if depth > 32:
                raise errors.KicadError(errors.PARSE_FAILED, "sheet recursion deeper than 32")
            node = self.doc(file).root
            self.sheets.append(SheetInstance(path, file, name, page, parent, node))
            children = []
            for sheet in node.lists("sheet"):
                props = _properties(sheet)
                sub = props.get("Sheetfile") or props.get("Sheet file") or ""
                sub_path = f"{path}/{sheet.get('uuid')}"
                sub_page = None
                # The sheet's page is stored under the *parent's* instance path.
                for inst in sheet.walk("path"):
                    if inst.value(0) == path:
                        sub_page = inst.get("page")
                children.append((file.parent / sub, sub_path,
                                 props.get("Sheetname") or props.get("Sheet name") or sub,
                                 sub_page, path, depth + 1))
            stack.extend(reversed(children))

    # --- symbols ---------------------------------------------------------------------

    def symbols(self, include_power: bool = True) -> list[SymbolInstance]:
        lib_power = self._power_lib_ids()
        out: list[SymbolInstance] = []
        for sheet in self.sheets:
            for sym in sheet.root.lists("symbol"):
                out.append(self._symbol(sym, sheet, lib_power))
        if not include_power:
            out = [s for s in out if not s.is_power]
        return out

    def _power_lib_ids(self) -> set[str]:
        power: set[str] = set()
        for sheet in self.sheets:
            libs = sheet.root.find("lib_symbols")
            if libs is None:
                continue
            for s in libs.lists("symbol"):
                if s.find("power") is not None:
                    power.add(s.value(0, ""))
        return power

    def _symbol(self, sym: sexpr.SList, sheet: SheetInstance, power: set[str]) -> SymbolInstance:
        props = _properties(sym)
        ref, unit = props.get("Reference", "?"), int(sym.get_num("unit", 1) or 1)
        for p in sym.walk("path"):
            if p.value(0) == sheet.path:
                ref = p.get("reference", ref) or ref
                unit = int(p.get_num("unit", unit) or unit)
                break
        at = sym.find("at")
        lib_id = sym.get("lib_id", "") or ""
        return SymbolInstance(
            reference=ref, unit=unit, lib_id=lib_id,
            value=props.get("Value", ""), footprint=props.get("Footprint", ""),
            fields=props, at=at.nums() if at else [0, 0, 0],
            mirror=sym.get("mirror"), uuid=sym.get("uuid", "") or "",
            sheet_path=sheet.path, sheet_file=sheet.file.name,
            in_bom=_bool(sym, "in_bom", True), on_board=_bool(sym, "on_board", True),
            dnp=_bool(sym, "dnp", False), exclude_from_sim=_bool(sym, "exclude_from_sim", False),
            is_power=lib_id in power or ref.startswith("#"),
        )

    def find_symbol(self, ref: str) -> list[SymbolInstance]:
        return [s for s in self.symbols() if s.reference == ref]

    def lib_symbol(self, sheet_root: sexpr.SList, lib_id: str) -> sexpr.SList | None:
        libs = sheet_root.find("lib_symbols")
        if libs is None:
            return None
        return next((s for s in libs.lists("symbol") if s.value(0) == lib_id), None)

    def symbol_lib(self, sheet_root: sexpr.SList, sym: sexpr.SList) -> sexpr.SList | None:
        """A placed symbol's cached library symbol. One that differs from its library
        is cached under its (lib_name …) instead of its lib_id."""
        return self.lib_symbol(sheet_root, sym.get("lib_name") or sym.get("lib_id", "") or "")

    # --- overview --------------------------------------------------------------------

    def counts(self) -> dict[str, int]:
        keys = ("wire", "junction", "label", "global_label", "hierarchical_label",
                "no_connect", "bus", "text", "text_box")
        out = {k: 0 for k in keys}
        for sheet in self.sheets:
            for node in sheet.root.lists():
                if node.head in out:
                    out[node.head] += 1
        return out

    def labels(self) -> list[dict[str, Any]]:
        out = []
        for sheet in self.sheets:
            for kind in ("label", "global_label", "hierarchical_label"):
                for lab in sheet.root.lists(kind):
                    at = lab.find("at")
                    out.append({"kind": kind, "text": lab.value(0, ""),
                                "at": at.nums()[:2] if at else None, "sheet": sheet.path})
        return out

    def overview(self) -> dict[str, Any]:
        syms = self.symbols()
        parts = [s for s in syms if not s.is_power]
        unannotated = sorted({s.reference for s in parts if s.reference.endswith("?")})
        root = self.sheets[0].root
        title = root.find("title_block")
        return {
            "root": str(self.root_file),
            "title": title.get("title") if title else None,
            "sheets": [{"path": s.path, "name": s.name, "file": s.file.name, "page": s.page}
                       for s in self.sheets],
            "symbols": len({(s.sheet_path, s.uuid) for s in parts}),
            "references": len({s.reference for s in parts}),
            "power_symbols": len(syms) - len(parts),
            "unannotated": unannotated,
            "missing_footprint": sorted({s.reference for s in parts
                                         if not s.footprint and s.on_board}),
            "missing_value": sorted({s.reference for s in parts if not s.value}),
            "dnp": sorted({s.reference for s in parts if s.dnp}),
            "counts": self.counts(),
        }
