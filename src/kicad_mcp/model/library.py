"""Read symbol libraries (.kicad_sym) and footprint libraries (.pretty/*.kicad_mod)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr


def _load(path: Path) -> sexpr.SList:
    try:
        return sexpr.parse(path.read_text(encoding="utf-8")).root
    except OSError as e:
        raise errors.KicadError(errors.NOT_FOUND, f"cannot read {path}: {e}") from None
    except sexpr.SexprError as e:
        raise errors.KicadError(errors.PARSE_FAILED, f"{path.name}: {e}") from None


def split_lib_id(lib_id: str) -> tuple[str, str]:
    if ":" not in lib_id:
        raise errors.KicadError(errors.INVALID_ARGUMENT,
                                f"expected 'Library:Name', got {lib_id!r}")
    lib, name = lib_id.split(":", 1)
    return lib, name


def find_lib(kind: str, nickname: str, project_dir: Path | None) -> paths.LibEntry:
    for entry in paths.lib_tables(kind, project_dir):
        if entry.name == nickname:
            return entry
    raise errors.KicadError(errors.NOT_FOUND, f"no {kind} library named {nickname!r}",
                            hint="lib_tables_get lists the libraries this project can see")


# --- symbols -------------------------------------------------------------------------

@dataclass
class SymbolInfo:
    name: str
    extends: str | None
    properties: dict[str, str]
    power: bool
    units: int
    pins: list[dict[str, Any]]
    keywords: str
    description: str

    def summary(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "keywords": self.keywords, "pins": len(self.pins), "units": self.units,
                "footprint": self.properties.get("Footprint", ""),
                **({"extends": self.extends} if self.extends else {}),
                **({"power": True} if self.power else {})}


def symbol_info(node: sexpr.SList) -> SymbolInfo:
    props = {p.value(0, ""): p.value(1, "") for p in node.lists("property")}
    pins = []
    units: set[int] = set()
    for sub in node.lists("symbol"):
        # sub-symbol names are <name>_<unit>_<body style>
        parts = (sub.value(0, "") or "").rsplit("_", 2)
        unit = int(parts[1]) if len(parts) == 3 and parts[1].isdigit() else 0
        if unit:
            units.add(unit)
        for pin in sub.lists("pin"):
            at = pin.find("at")
            name = pin.find("name")
            number = pin.find("number")
            pins.append({
                "number": number.value(0, "") if number else "",
                "name": name.value(0, "") if name else "",
                "type": pin.value(0, ""), "shape": pin.value(1, ""),
                "unit": unit, "body_style": int(parts[2]) if len(parts) == 3 and parts[2].isdigit() else 1,
                "at": at.nums() if at else [], "length": pin.get_num("length"),
                "hidden": pin.has_flag("hide"),
            })
    return SymbolInfo(
        name=node.value(0, "") or "", extends=node.get("extends"), properties=props,
        power=node.find("power") is not None, units=max(units) if units else 1, pins=pins,
        keywords=props.get("ki_keywords", ""), description=props.get("Description", "")
        or props.get("ki_description", ""))


class SymbolLibrary:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.root = _load(path)
        if self.root.head != "kicad_symbol_lib":
            raise errors.KicadError(errors.PARSE_FAILED, f"{path} is not a symbol library")

    def nodes(self) -> dict[str, sexpr.SList]:
        return {s.value(0, "") or "": s for s in self.root.lists("symbol")}

    def symbols(self) -> list[SymbolInfo]:
        return [symbol_info(s) for s in self.root.lists("symbol")]

    def get(self, name: str) -> SymbolInfo:
        node = self.nodes().get(name)
        if node is None:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbol {name!r} in {self.path.name}")
        info = symbol_info(node)
        if info.extends:  # derived symbol: pins come from the parent
            parent = self.get(info.extends)
            info.pins, info.units = parent.pins, parent.units
            info.properties = {**parent.properties, **info.properties}
        return info


# --- footprints ----------------------------------------------------------------------

@dataclass
class FootprintInfo:
    name: str
    description: str
    tags: str
    attributes: list[str]
    pads: list[dict[str, Any]]
    models: list[str]
    courtyard_bbox: list[float] | None

    def summary(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "tags": self.tags,
                "pads": len({p["number"] for p in self.pads if p["number"]}),
                "attributes": self.attributes}


def footprint_info(node: sexpr.SList) -> FootprintInfo:
    pads = []
    for p in node.lists("pad"):
        at, size, drill, layers = p.find("at"), p.find("size"), p.find("drill"), p.find("layers")
        drill_vals = [a.number() for a in drill.atoms() if a.raw != "oval"] if drill else []
        pads.append({"number": p.value(0, ""), "type": p.value(1, ""), "shape": p.value(2, ""),
                     "at": at.nums() if at else [], "size": size.nums() if size else [],
                     "drill": drill_vals or None, "layers": layers.values() if layers else []})
    xs: list[float] = []
    ys: list[float] = []
    for g in node.lists():
        if g.head and g.head.startswith("fp_") and g.get("layer") in ("F.CrtYd", "B.CrtYd"):
            for key in ("start", "end"):
                pt = g.find(key)
                if pt is not None:
                    xs.append(pt.nums()[0])
                    ys.append(pt.nums()[1])
            pts = g.find("pts")
            for xy in pts.lists("xy") if pts else []:
                xs.append(xy.nums()[0])
                ys.append(xy.nums()[1])
    attr = node.find("attr")
    return FootprintInfo(
        name=node.value(0, "") or "", description=node.get("descr", "") or "",
        tags=node.get("tags", "") or "", attributes=attr.values() if attr else [], pads=pads,
        models=[m.value(0, "") or "" for m in node.lists("model")],
        courtyard_bbox=[min(xs), min(ys), max(xs), max(ys)] if xs else None)


class FootprintLibrary:
    def __init__(self, path: Path) -> None:
        if not path.is_dir():
            raise errors.KicadError(errors.NOT_FOUND, f"{path} is not a .pretty folder")
        self.path = path

    def names(self) -> list[str]:
        return sorted(p.stem for p in self.path.glob("*.kicad_mod"))

    def file(self, name: str) -> Path:
        f = self.path / f"{name}.kicad_mod"
        if not f.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"no footprint {name!r} in {self.path.name}")
        return f

    def get(self, name: str) -> FootprintInfo:
        return footprint_info(_load(self.file(name)))
