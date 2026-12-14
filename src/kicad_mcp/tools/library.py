"""sym_ and fp_ tools (read side): symbol and footprint libraries."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from ..model.library import FootprintLibrary, SymbolLibrary, find_lib, split_lib_id
from ..model.project import find_project

LibRef = Annotated[str, Field(description="Library nickname from the lib tables, or a path "
                                          "to a .kicad_sym file / .pretty folder")]
Project = Annotated[str | None, Field(description="Project, to see its own libraries")]


def _project_dir(project: str | None) -> Path | None:
    return find_project(project).dir if project else None


def symbol_lib(lib: str, project: str | None) -> SymbolLibrary:
    p = Path(lib).expanduser()
    if p.suffix == ".kicad_sym":
        return SymbolLibrary(p.resolve())
    return SymbolLibrary(Path(find_lib("sym", lib, _project_dir(project)).path))


def footprint_lib(lib: str, project: str | None) -> FootprintLibrary:
    p = Path(lib).expanduser()
    if p.suffix == ".pretty":
        return FootprintLibrary(p.resolve())
    return FootprintLibrary(Path(find_lib("fp", lib, _project_dir(project)).path))


def register(app) -> None:
    @app.tool(title="List symbols in a library")
    def sym_list(lib: LibRef, filter: Annotated[str | None, Field(description="Name glob")] = None,
                 project: Project = None) -> dict[str, Any]:
        """Symbols in one library with description, pin count and unit count."""
        library = symbol_lib(lib, project)
        rows = [s.summary() for s in library.symbols()
                if not filter or fnmatch.fnmatch(s.name, filter)]
        return {"library": str(library.path), "count": len(rows), "symbols": rows}

    @app.tool(title="Get symbol")
    def sym_get(lib_id: Annotated[str, Field(description="Library:Symbol, e.g. Device:R")],
                project: Project = None) -> dict[str, Any]:
        """A library symbol in detail: fields, units, and every pin with number, name,
        electrical type, unit and position (mm, relative to the symbol origin)."""
        lib, name = split_lib_id(lib_id)
        info = symbol_lib(lib, project).get(name)
        return {"lib_id": lib_id, **info.summary(), "properties": info.properties,
                "pins": info.pins}

    @app.tool(title="List footprints in a library")
    def fp_list(lib: LibRef, filter: Annotated[str | None, Field(description="Name glob")] = None,
                project: Project = None) -> dict[str, Any]:
        """Footprint names in one .pretty library."""
        library = footprint_lib(lib, project)
        names = [n for n in library.names() if not filter or fnmatch.fnmatch(n, filter)]
        return {"library": str(library.path), "count": len(names), "footprints": names}

    @app.tool(title="Get footprint from library")
    def fp_get(lib_id: Annotated[str, Field(description="Library:Footprint, e.g. "
                                                        "Resistor_SMD:R_0603_1608Metric")],
               project: Project = None) -> dict[str, Any]:
        """A library footprint in detail: pads (position, size, drill, layers),
        attributes, courtyard extent and 3D models."""
        lib, name = split_lib_id(lib_id)
        info = footprint_lib(lib, project).get(name)
        return {"lib_id": lib_id, **info.summary(), "pads": info.pads,
                "courtyard_bbox_mm": info.courtyard_bbox, "models": info.models}
