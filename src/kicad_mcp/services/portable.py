"""Project portability: find what a project needs from outside its folder, and pull it in.

KiCad's own archive leaves out global libraries and 3D models, so a project that opens
fine here shows missing symbols, footprints and models elsewhere. Portable means: every
library is a project library inside the folder or one of KiCad's stock libraries, and
every 3D model is stock, inside the folder or embedded.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr
from ..model.board_file import BoardFile
from ..model.library import FootprintLibrary, split_lib_id
from ..model.project import Project
from ..model.schematic import Schematic

_VAR = re.compile(r"\$\{([A-Za-z0-9_]+)\}|\$\(([A-Za-z0-9_]+)\)")
STOCK_VARS = {"sym": "SYMBOL", "fp": "FOOTPRINT", "3d": "3DMODEL"}
EXCLUDE_DIRS = ("-backups", ".history", "__pycache__")


def _stock_dir(kind: str, variables: dict[str, str]) -> Path | None:
    v = variables.get(f"KICAD{paths.KICAD_MAJOR}_{STOCK_VARS[kind]}_DIR")
    return Path(v) if v else None


def _inside(path: Path, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _vars_in(text: str) -> list[str]:
    return [a or b for a, b in _VAR.findall(text)]


def _uses_only_known_vars(text: str) -> bool:
    return all(v == "KIPRJMOD" or v.startswith(f"KICAD{paths.KICAD_MAJOR}_")
               for v in _vars_in(text))


class Usage:
    """Where a project uses library parts and models."""

    def __init__(self, prj: Project) -> None:
        self.prj = prj
        self.dir = prj.dir
        self.variables = paths.path_vars(self.dir)
        self.sch = Schematic(prj.schematic) if prj.schematic.exists() else None
        self.board = BoardFile.load(prj.board) if prj.board.exists() else None
        # lib_id -> refs
        self.symbols: dict[str, set[str]] = {}
        self.footprints: dict[str, set[str]] = {}
        self.models: dict[str, set[str]] = {}
        if self.sch:
            for s in self.sch.symbols():
                self.symbols.setdefault(s.lib_id, set()).add(s.reference)
                if s.footprint:
                    self.footprints.setdefault(s.footprint, set()).add(s.reference)
        if self.board:
            for fp in self.board.footprints():
                if fp.lib_id:
                    self.footprints.setdefault(fp.lib_id, set()).add(fp.reference)
                for m in fp.node.lists("model"):
                    self.models.setdefault(m.value(0, "") or "", set()).add(fp.reference)

    def classify_lib(self, kind: str, nickname: str) -> tuple[str, str | None]:
        """(status, path): project, stock, custom (global, not stock) or missing."""
        entry = next((e for e in paths.lib_tables(kind, self.dir) if e.name == nickname), None)
        if entry is None:
            return "missing", None
        p = Path(entry.path)
        if entry.scope == "project" and (_inside(p, self.dir) or "${KIPRJMOD}" in entry.uri):
            return "project", entry.path
        if _inside(p, _stock_dir(kind, self.variables)):
            return "stock", entry.path
        return "custom", entry.path

    def classify_model(self, raw: str) -> tuple[str, Path | None]:
        if raw.startswith("kicad-embed://"):
            return "embedded", None
        expanded = paths.expand(raw, self.variables)
        p = Path(expanded)
        if not p.is_absolute():
            p = self.dir / p
        if "${KIPRJMOD}" in raw or not Path(expanded).is_absolute():
            return ("project" if p.exists() else "missing"), p
        stock = _stock_dir("3d", self.variables)
        if _inside(p, stock):
            # Stock models are often not installed: KiCad still finds them elsewhere.
            return "stock", p
        if not _uses_only_known_vars(raw):
            return "unknown_variable", p
        return ("custom" if p.exists() else "missing"), p


def check(prj: Project) -> dict[str, Any]:
    u = Usage(prj)
    issues: list[dict[str, Any]] = []
    summary = {"symbols": {}, "footprints": {}, "models": {}}

    def refs(s: set[str]) -> list[str]:
        return sorted(r for r in s if not r.startswith("#"))[:20]

    for kind, used, key in (("sym", u.symbols, "symbols"), ("fp", u.footprints, "footprints")):
        libs: dict[str, list[str]] = {}
        for lib_id in used:
            if ":" not in lib_id:
                continue
            libs.setdefault(lib_id.split(":", 1)[0], []).append(lib_id)
        for nick, ids in sorted(libs.items()):
            status, path = u.classify_lib(kind, nick)
            summary[key][status] = summary[key].get(status, 0) + len(ids)
            if status in ("custom", "missing"):
                issues.append({
                    "kind": key[:-1] + "_library", "library": nick, "status": status,
                    "path": path, "items": sorted(ids),
                    "used_by": refs(set().union(*(used[i] for i in ids))),
                    "why": ("a library outside the project that other machines won't have"
                            if status == "custom" else "not in any lib table here")
                    + ("; the schematic keeps its own copy of each symbol, so it still "
                       "opens, but updates and edits need the library" if kind == "sym" else "")})
    for raw, users in sorted(u.models.items()):
        status, p = u.classify_model(raw)
        summary["models"][status] = summary["models"].get(status, 0) + 1
        if status in ("custom", "missing", "unknown_variable"):
            issues.append({"kind": "3d_model", "model": raw, "status": status,
                           "path": str(p) if p else None, "used_by": refs(users)})
    settings = prj.settings()
    for section in ("schematic", "pcbnew"):
        sheet = (settings.get(section) or {}).get("page_layout_descr_file") or ""
        if sheet and not sheet.startswith("${KIPRJMOD}") and Path(paths.expand(sheet, u.variables)).is_absolute():
            issues.append({"kind": "drawing_sheet", "path": sheet, "status": "custom",
                           "used_by": [section]})
    return {"project": str(prj.pro), "portable": not issues, "issues": issues,
            "summary": summary}


# --- making it portable ---------------------------------------------------------------

def _set_atom(node: sexpr.SList, index: int, value: str) -> None:
    node.atoms()[index].set(value)


class _Files:
    """Original texts of everything touched, to put back on failure."""

    def __init__(self) -> None:
        self.saved: dict[Path, str | None] = {}
        self.created_dirs: list[Path] = []

    def remember(self, path: Path) -> None:
        if path not in self.saved:
            self.saved[path] = path.read_text(encoding="utf-8") if path.exists() else None

    def write(self, path: Path, text: str) -> None:
        self.remember(path)
        paths.write_atomic(path, text)

    def mkdir(self, path: Path) -> None:
        if not path.exists():
            path.mkdir(parents=True)
            self.created_dirs.append(path)

    def restore(self) -> None:
        for p, text in self.saved.items():
            if text is None:
                p.unlink(missing_ok=True)
            else:
                paths.write_atomic(p, text)
        for d in reversed(self.created_dirs):
            shutil.rmtree(d, ignore_errors=True)


def make_portable(prj: Project, cli, lib_name: str | None = None) -> dict[str, Any]:
    from ..model.netlist import parse_netlist
    from .libedit import table_add

    locked = [f.name for f in [prj.pro, prj.board, *(_sheet_files(prj))]
              if f.exists() and paths.open_in_editor(f)]
    if locked:
        raise errors.KicadError(errors.FILE_OPEN_IN_EDITOR, f"open in KiCad: {', '.join(locked)}",
                                hint="close the project in KiCad first")
    before = check(prj)
    if before["portable"]:
        return {"changed": False, "portable": True, "note": "already portable"}
    u = Usage(prj)
    name = lib_name or f"{prj.name}-lib"
    sym_lib = prj.dir / f"{name}.kicad_sym"
    fp_lib = prj.dir / f"{name}.pretty"
    model_dir = prj.dir / f"{name}.3dshapes"
    files = _Files()
    moved_sym: dict[str, str] = {}
    moved_fp: dict[str, str] = {}
    moved_models: dict[str, str] = {}
    unresolved: list[str] = []

    nl_before = parse_netlist(cli.netlist(prj.schematic)) if u.sch else None
    parity_before = (len(cli.drc(prj.board, schematic_parity=True).get("schematic_parity", []))
                     if u.board and u.sch else None)
    try:
        # symbols: copies of the schematic's cached symbols
        bad_sym = {i["library"] for i in before["issues"] if i["kind"] == "symbol_library"}
        if bad_sym and u.sch:
            from .libedit import SymbolLibEdit
            ed = SymbolLibEdit(sym_lib, cli, create=True)
            taken = set(ed.nodes())
            for lib_id in sorted(u.symbols):
                nick, sname = lib_id.split(":", 1) if ":" in lib_id else ("", lib_id)
                if nick not in bad_sym:
                    continue
                cached = _cached_symbol(u.sch, lib_id)
                if cached is None:
                    unresolved.append(f"symbol {lib_id}: not in the schematic's cache")
                    continue
                new = sname if sname not in taken else f"{sname}_{nick}"
                taken.add(new)
                node = sexpr.copy(cached)
                _rename_lib_symbol(node, new)
                ed.add(node, replace=new in ed.nodes())
                moved_sym[lib_id] = f"{name}:{new}"
            if moved_sym:
                files.remember(sym_lib)
                ed.save()
        # footprints: from their library files
        bad_fp = {i["library"] for i in before["issues"] if i["kind"] == "footprint_library"}
        fp_texts: dict[str, str] = {}
        for lib_id in sorted(u.footprints):
            if ":" not in lib_id or lib_id.split(":", 1)[0] not in bad_fp:
                continue
            nick, fname = split_lib_id(lib_id)
            status, path = u.classify_lib("fp", nick)
            src = Path(path) / f"{fname}.kicad_mod" if path else None
            if src is None or not src.exists():
                unresolved.append(f"footprint {lib_id}: library file not found")
                continue
            fp_texts[fname] = src.read_text(encoding="utf-8")
            moved_fp[lib_id] = f"{name}:{fname}"
        # 3D models: copied next to the project
        for raw in sorted(u.models):
            status, p = u.classify_model(raw)
            if status != "custom" or p is None:
                if status in ("missing", "unknown_variable"):
                    unresolved.append(f"3D model {raw}: {status.replace('_', ' ')}")
                continue
            files.mkdir(model_dir)
            target = model_dir / p.name
            if target.exists() and target.read_bytes() != p.read_bytes():
                target = model_dir / f"{p.stem}-{hashlib.sha1(str(p).encode()).hexdigest()[:6]}{p.suffix}"
            if not target.exists():
                shutil.copy2(p, target)
            moved_models[raw] = "${KIPRJMOD}/" + target.relative_to(prj.dir).as_posix()
        if fp_texts:
            files.mkdir(fp_lib)
            for fname, text in fp_texts.items():
                doc = sexpr.parse(text)
                for m in doc.root.lists("model"):
                    if m.value(0, "") in moved_models:
                        _set_atom(m, 0, moved_models[m.value(0, "")])
                target = fp_lib / f"{fname}.kicad_mod"
                files.write(target, doc.to_str())
        # rewrite the schematic sheets
        if u.sch and (moved_sym or moved_fp):
            for sheet_file, doc in u.sch._docs.items():
                changed = False
                for sym in doc.root.lists("symbol"):
                    lid = sym.find("lib_id")
                    if lid is not None and lid.value(0) in moved_sym:
                        _set_atom(lid, 0, moved_sym[lid.value(0)])
                        lname = sym.find("lib_name")
                        if lname is not None:
                            sym.remove(lname)
                        changed = True
                    for p in sym.lists("property"):
                        if p.value(0) == "Footprint" and p.value(1) in moved_fp:
                            _set_atom(p, 1, moved_fp[p.value(1)])
                            changed = True
                libs = doc.root.find("lib_symbols")
                for cached in list(libs.lists("symbol")) if libs is not None else []:
                    key = cached.value(0, "")
                    if key in moved_sym:
                        _rename_lib_symbol(cached, moved_sym[key].split(":", 1)[1])
                        _set_atom(cached, 0, moved_sym[key])
                        changed = True
                if changed:
                    files.write(Path(sheet_file), doc.to_str())
        # rewrite the board
        if u.board and (moved_fp or moved_models):
            board_doc = sexpr.parse(prj.board.read_text(encoding="utf-8"))
            for fp in board_doc.root.lists("footprint"):
                if fp.value(0, "") in moved_fp:
                    _set_atom(fp, 0, moved_fp[fp.value(0, "")])
                for m in fp.lists("model"):
                    if m.value(0, "") in moved_models:
                        _set_atom(m, 0, moved_models[m.value(0, "")])
            files.write(prj.board, board_doc.to_str())
        # register the libraries
        for kind, lib, moved in (("sym", sym_lib, moved_sym), ("fp", fp_lib, moved_fp)):
            if moved:
                table = prj.dir / f"{kind}-lib-table"
                files.remember(table)
                table_add(kind, "project", prj.dir, name, lib,
                          f"{prj.name}: parts from outside the project")
        # verify with KiCad
        if nl_before is not None:
            nl_after = parse_netlist(cli.netlist(prj.schematic))
            if _connectivity(nl_before) != _connectivity(nl_after):
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "the netlist changed; everything was put back")
        if parity_before is not None:
            after = len(cli.drc(prj.board, schematic_parity=True).get("schematic_parity", []))
            if after > parity_before:
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        f"schematic/board parity got worse ({parity_before} → "
                                        f"{after} issues); everything was put back")
    except BaseException:
        files.restore()
        raise
    result = check(prj)
    out = {"changed": True, "library": name, "symbols": moved_sym, "footprints": moved_fp,
           "models": moved_models, "portable": result["portable"],
           "files_written": sorted(str(p) for p in files.saved)}
    if result["issues"]:
        out["remaining_issues"] = result["issues"]
    if unresolved:
        out["unresolved"] = unresolved
    return out


def _sheet_files(prj: Project) -> list[Path]:
    try:
        return [s.file for s in Schematic(prj.schematic).sheets] if prj.schematic.exists() else []
    except errors.KicadError:
        return [prj.schematic]


def _cached_symbol(sch: Schematic, lib_id: str) -> sexpr.SList | None:
    for sheet in sch.sheets:
        node = sch.lib_symbol(sheet.root, lib_id)
        if node is not None:
            return node
    return None


def _rename_lib_symbol(node: sexpr.SList, name: str) -> None:
    """Rename a symbol and its unit sub-symbols (<name>_<unit>_<style>)."""
    _set_atom(node, 0, name)
    for sub in node.lists("symbol"):
        parts = (sub.value(0, "") or "").rsplit("_", 2)
        if len(parts) == 3:
            _set_atom(sub, 0, f"{name}_{parts[1]}_{parts[2]}")


def _connectivity(nl) -> tuple:
    nets = frozenset(frozenset((n.ref, n.pin) for n in net.nodes) for net in nl.nets.values())
    comps = frozenset((c.ref, c.value) for c in nl.components.values())
    return nets, comps


# --- archive ----------------------------------------------------------------------------

def archive(prj: Project, target: Path) -> dict[str, Any]:
    import zipfile
    count = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(prj.dir.rglob("*")):
            rel = f.relative_to(prj.dir)
            if f.is_dir() or f == target:
                continue
            if any(part.endswith(EXCLUDE_DIRS) or part.startswith(".") for part in rel.parts[:-1]):
                continue
            n = f.name
            if (n.startswith("~") and n.endswith(".lck")) or n.startswith("_autosave-") \
                    or n == "fp-info-cache" or n.startswith(".") or f.suffix == ".zip":
                continue
            z.write(f, Path(prj.name) / rel)
            count += 1
    return {"archive": str(target), "files": count, "bytes": target.stat().st_size}
