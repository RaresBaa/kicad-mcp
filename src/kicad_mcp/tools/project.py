"""prj_ and lib_ tools: projects, lib tables, library search."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import paths
from ..model.project import find_project, list_projects
from ..services import libsearch

ProjectPath = Annotated[str, Field(description="Project: .kicad_pro, .kicad_sch/.kicad_pcb, or its folder")]


def register(app) -> None:
    @app.tool(title="Find projects")
    def prj_list(root: Annotated[str, Field(description="Folder to search")] = ".",
                 max_depth: int = 4) -> dict[str, Any]:
        """Find KiCad projects (.kicad_pro) under a folder."""
        found = list_projects(root, max_depth)
        return {"count": len(found), "projects": found}

    @app.tool(title="Project info")
    def prj_info(project: ProjectPath) -> dict[str, Any]:
        """Project summary: files, text variables, net classes, sheets, and which files
        are currently open in KiCad (lock files)."""
        return find_project(project).info()

    @app.tool(title="Project settings")
    def prj_settings(project: ProjectPath,
                     section: Annotated[str, Field(
                         description="text_variables, net_classes or design_rules")] = "design_rules",
                     ) -> dict[str, Any]:
        """Read project settings from the .kicad_pro: text variables, net classes (with
        pattern assignments) or board design rules (constraints, preset track widths,
        via sizes, diff pairs)."""
        prj = find_project(project)
        return {"text_variables": prj.text_variables, "net_classes": prj.net_classes,
                "design_rules": prj.design_rules}[section]()

    @app.tool(title="Library tables")
    def lib_tables_get(kind: Annotated[str, Field(description="sym or fp")] = "sym",
                       project: Annotated[str | None, Field(
                           description="Include this project's own table")] = None,
                       ) -> dict[str, Any]:
        """List the symbol or footprint libraries visible to a project (global table
        plus project table; KiCad 10 nested tables are followed)."""
        pdir = find_project(project).dir if project else None
        entries = paths.lib_tables(kind, pdir)
        return {"count": len(entries), "libraries": [
            {"name": e.name, "scope": e.scope, "type": e.type, "path": e.path,
             "exists": Path(e.path).exists(), **({"disabled": True} if e.disabled else {}),
             **({"description": e.descr} if e.descr else {})} for e in entries]}

    @app.tool(title="Search symbols")
    def lib_search_symbols(query: Annotated[str, Field(
                               description="Words matched against name, description, keywords "
                                           "and library, e.g. 'ldo 3.3' or 'opamp dual'")],
                           project: str | None = None, limit: int = 30) -> dict[str, Any]:
        """Search all symbol libraries. Returns lib_id values usable for placement."""
        pdir = find_project(project).dir if project else None
        return {"results": libsearch.search_symbols(query, pdir, limit)}

    @app.tool(title="Search footprints")
    def lib_search_footprints(query: Annotated[str, Field(
                                  description="e.g. 'SOIC-8', '0603 resistor', 'USB C receptacle'")],
                              project: str | None = None, limit: int = 30) -> dict[str, Any]:
        """Search all footprint libraries by name, description and tags."""
        pdir = find_project(project).dir if project else None
        return {"results": libsearch.search_footprints(query, pdir, limit)}
