"""KiCad project discovery and .kicad_pro settings."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import errors, paths


@dataclass
class Project:
    pro: Path

    @property
    def dir(self) -> Path:
        return self.pro.parent

    @property
    def name(self) -> str:
        return self.pro.stem

    @property
    def schematic(self) -> Path:
        return self.dir / f"{self.name}.kicad_sch"

    @property
    def board(self) -> Path:
        return self.dir / f"{self.name}.kicad_pcb"

    def settings(self) -> dict[str, Any]:
        try:
            return json.loads(self.pro.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise errors.KicadError(errors.PARSE_FAILED, f"{self.pro.name}: {e}") from None

    def text_variables(self) -> dict[str, str]:
        return self.settings().get("text_variables", {}) or {}

    def net_classes(self) -> dict[str, Any]:
        ns = self.settings().get("net_settings", {}) or {}
        return {"classes": ns.get("classes", []),
                "assignments": ns.get("netclass_patterns", []) or [],
                "net_colors": ns.get("net_colors")}

    def design_rules(self) -> dict[str, Any]:
        ds = self.settings().get("board", {}).get("design_settings", {}) or {}
        return {"rules": ds.get("rules", {}), "track_widths": ds.get("track_widths", []),
                "via_dimensions": ds.get("via_dimensions", []),
                "diff_pair_dimensions": ds.get("diff_pair_dimensions", [])}

    def files(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for f in sorted(self.dir.iterdir()):
            if f.name.startswith(("~", ".")) or f.is_dir() and not f.suffix == ".pretty":
                continue
            kind = {".kicad_sch": "schematics", ".kicad_pcb": "boards", ".kicad_sym": "symbol_libs",
                    ".pretty": "footprint_libs", ".kicad_dru": "rules", ".kicad_jobset": "jobsets",
                    }.get(f.suffix)
            if kind:
                groups.setdefault(kind, []).append(f.name)
        return groups

    def info(self) -> dict[str, Any]:
        locks = {}
        for f in (self.schematic, self.board, self.pro):
            lock = paths.open_in_editor(f)
            if lock:
                locks[f.name] = lock
        settings = self.settings()
        return {
            "project": str(self.pro), "name": self.name, "files": self.files(),
            "schematic": self.schematic.name if self.schematic.exists() else None,
            "board": self.board.name if self.board.exists() else None,
            "text_variables": self.text_variables(),
            "net_classes": [c.get("name") for c in self.net_classes()["classes"]],
            "sheets": settings.get("sheets", []),
            "open_in_kicad": locks,
        }


def find_project(path: str | Path) -> Project:
    """Accept a .kicad_pro, any project file (.kicad_sch/.kicad_pcb) or a directory."""
    p = Path(path).expanduser().resolve()
    if p.is_dir():
        pros = sorted(p.glob("*.kicad_pro"))
        if not pros:
            raise errors.KicadError(errors.NOT_FOUND, f"no .kicad_pro in {p}")
        if len(pros) > 1:
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"several projects in {p}",
                                    hint="pass the .kicad_pro path", projects=[x.name for x in pros])
        return Project(pros[0])
    if p.suffix == ".kicad_pro":
        if not p.exists():
            raise errors.KicadError(errors.NOT_FOUND, f"{p} does not exist")
        return Project(p)
    if p.suffix in (".kicad_sch", ".kicad_pcb"):
        pro = p.with_suffix(".kicad_pro")
        if pro.exists():
            return Project(pro)
        raise errors.KicadError(errors.NOT_FOUND, f"no project file next to {p.name}")
    raise errors.KicadError(errors.INVALID_ARGUMENT, f"not a KiCad project path: {p}")


def list_projects(root: str | Path, max_depth: int = 4) -> list[dict[str, Any]]:
    root = Path(root).expanduser().resolve()
    out = []

    def walk(d: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return
        for e in entries:
            if e.name.startswith(".") or e.name in ("node_modules", "__pycache__"):
                continue
            if e.is_file() and e.suffix == ".kicad_pro":
                out.append({"project": str(e), "name": e.stem,
                            "has_schematic": e.with_suffix(".kicad_sch").exists(),
                            "has_board": e.with_suffix(".kicad_pcb").exists(),
                            "modified": e.stat().st_mtime})
            elif e.is_dir() and not e.name.endswith((".pretty", "-backups")):
                walk(e, depth + 1)

    walk(root, 0)
    return out
