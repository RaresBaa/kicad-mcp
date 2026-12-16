"""prj_ and lib_ tools: projects, lib tables, library search."""

from __future__ import annotations

import json
import uuid
from urllib.parse import quote as quote_uri
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors, paths
from ..backends.sexpr import quote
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

    @app.tool("edit", idempotent=False, title="Create a project")
    def prj_create(folder: Annotated[str, Field(description="Folder for the project (created)")],
                   name: Annotated[str, Field(description="Project name, without extension")],
                   title: str | None = None,
                   paper: Annotated[str, Field(description="A4, A3, USLetter, …")] = "A4",
                   ) -> dict[str, Any]:
        """Start a new KiCad project: a .kicad_pro and an empty root schematic, ready
        for sch_place_symbol. Refuses to overwrite anything."""
        if not name or any(c in name for c in '/\\:'):
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"bad project name {name!r}")
        d = Path(folder).expanduser().resolve()
        pro, sch = d / f"{name}.kicad_pro", d / f"{name}.kicad_sch"
        existing = [p.name for p in (pro, sch) if p.exists()]
        if existing:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"{', '.join(existing)} exists")
        d.mkdir(parents=True, exist_ok=True)
        paths.write_atomic(pro, json.dumps(_project_json(name), indent=2) + "\n")
        tb = f'\t(title_block\n\t\t(title {quote(title)})\n\t)\n' if title else ""
        paths.write_atomic(sch, (
            f'(kicad_sch\n\t(version 20260101)\n\t(generator "eeschema")\n'
            f'\t(generator_version "10.0")\n\t(uuid "{uuid.uuid4()}")\n'
            f'\t(paper {quote(paper)})\n{tb}\t(lib_symbols)\n'
            f'\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n'
            f'\t(embedded_fonts no)\n)\n'))
        app.cli.netlist(sch)  # KiCad must be able to load it
        return {"project": str(pro), "schematic": str(sch)}

    @app.tool(title="Project info")
    def prj_info(project: ProjectPath) -> dict[str, Any]:
        """Project summary: files, text variables, net classes, sheets, and which files
        are currently open in KiCad (lock files)."""
        return find_project(project).info()

    @app.resource("kicad://projects", "projects", "KiCad projects",
                  "KiCad projects under the server's working folder, each with the URI "
                  "of its summary")
    def projects_resource() -> dict[str, Any]:
        found = list_projects(Path.cwd(), 4)
        for p in found:
            p["uri"] = f"kicad://project/{quote_uri(p['name'], safe='')}"
        return {"root": str(Path.cwd()), "projects": found}

    @app.resource("kicad://project/{name}", "project", "KiCad project summary",
                  "Files, text variables, net classes, sheets and open files of a project "
                  "under the working folder, by name")
    def project_resource(name: str) -> dict[str, Any]:
        found = [p for p in list_projects(Path.cwd(), 4) if p["name"] == name]
        if len(found) != 1:
            raise errors.KicadError(
                errors.NOT_FOUND if not found else errors.INVALID_ARGUMENT,
                f"{len(found) or 'no'} projects named {name!r} under {Path.cwd()}",
                hint="use prj_info with the project's path")
        return find_project(found[0]["project"]).info()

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


def _project_json(name: str) -> dict[str, Any]:
    # KiCad's own project template; KiCad fills in every other setting on first save.
    return {
        "board": {"design_settings": {"defaults": {}, "diff_pair_dimensions": [],
                                      "drc_exclusions": [], "rules": {}, "track_widths": [],
                                      "via_dimensions": []}},
        "boards": [],
        "libraries": {"pinned_footprint_libs": [], "pinned_symbol_libs": []},
        "meta": {"filename": f"{name}.kicad_pro", "version": 1},
        "net_settings": {"classes": [], "meta": {"version": 0}},
        "pcbnew": {"page_layout_descr_file": ""},
        "sheets": [],
        "text_variables": {},
    }
