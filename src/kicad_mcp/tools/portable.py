"""prj_ tools for moving projects between machines: check, make portable, archive."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..model.project import find_project
from ..services import portable

ProjectPath = Annotated[str, Field(description="Project: .kicad_pro, a project file or its folder")]


def register(app) -> None:
    @app.tool(title="Check that a project is portable")
    def prj_check_portable(project: ProjectPath) -> dict[str, Any]:
        """What the project needs from outside its folder and KiCad's stock libraries:
        symbols and footprints from global custom libraries, 3D models by absolute path
        or unknown variables, missing libraries or models, drawing sheets. Another
        machine would see these as missing."""
        return portable.check(find_project(project))

    @app.tool("edit", idempotent=False, title="Make a project portable")
    def prj_make_portable(
            project: ProjectPath,
            lib_name: Annotated[str | None, Field(
                description="Name of the project library; default <project>-lib")] = None,
            ) -> dict[str, Any]:
        """Copy what prj_check_portable flags into the project: symbols (as the
        schematic uses them) into <name>.kicad_sym, footprints into <name>.pretty, 3D
        models into <name>.3dshapes; register the libraries in the project's lib tables
        as ${KIPRJMOD}/…; and point the schematic and board at the copies. Checked
        against KiCad's netlist and schematic/board parity, and undone if either gets
        worse. Needs the project closed in KiCad."""
        return portable.make_portable(find_project(project), app.cli, lib_name)

    @app.tool(idempotent=False, read_only=False, title="Archive a project")
    def prj_archive(project: ProjectPath,
                    output: Annotated[str | None, Field(
                        description="Zip file; default <project>.zip next to the project folder")] = None,
                    force: Annotated[bool, Field(
                        description="Archive even if the project is not portable")] = False,
                    ) -> dict[str, Any]:
        """Zip the project folder (without backups, autosaves, lock files and caches).
        Refuses if prj_check_portable finds issues, unless force."""
        prj = find_project(project)
        result = portable.check(prj)
        if not result["portable"] and not force:
            raise errors.KicadError(
                errors.INVALID_ARGUMENT,
                f"not portable: {len(result['issues'])} issues", issues=result["issues"],
                hint="prj_make_portable pulls the parts in; or pass force=true")
        target = Path(output).expanduser().resolve() if output else prj.dir.parent / f"{prj.name}.zip"
        target.parent.mkdir(parents=True, exist_ok=True)
        out = portable.archive(prj, target)
        if not result["portable"]:
            out["issues"] = result["issues"]
        return out
