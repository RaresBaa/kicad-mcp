"""Editing symbol and footprint libraries, checked by KiCad before anything is written.

A change is first written to a temporary copy, which kicad-cli loads and saves again
(`sym upgrade` / `fp upgrade`). The library file is only replaced if KiCad loaded the
copy and its re-saved version has the pins or pads that were meant to be there.
"""

from __future__ import annotations

import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr
from ..backends.cli import KicadCli
from ..model.library import FootprintLibrary, SymbolLibrary, footprint_info

SYM_LIB_VERSION = 20251024
EMPTY_SYM_LIB = (f'(kicad_symbol_lib\n\t(version {SYM_LIB_VERSION})\n'
                 '\t(generator "kicad-mcp")\n)\n')


def _refuse_locked(*files: Path) -> None:
    for f in files:
        lock = paths.open_in_editor(f)
        if lock:
            raise errors.KicadError(
                errors.FILE_OPEN_IN_EDITOR, f"{f.name} is open in KiCad",
                hint="close it in the symbol/footprint editor (or delete a stale "
                     f"{Path(lock['lock_file']).name}) first", **lock)


def _pin_key(p: dict[str, Any]) -> tuple:
    return (p["number"], p["name"], p["type"], p["unit"], p["body_style"],
            tuple(round(v, 3) for v in p["at"]), p["hidden"])


def _pad_key(p: dict[str, Any]) -> tuple:
    return (p["number"], p["type"], tuple(round(v, 3) for v in p["at"][:2]),
            tuple(round(v, 3) for v in p["size"]))


class SymbolLibEdit:
    """A .kicad_sym opened for editing; nothing is written until save()."""

    def __init__(self, path: Path, cli: KicadCli, create: bool = False) -> None:
        self.path = path
        self.cli = cli
        _refuse_locked(path)
        if not path.exists():
            if not create:
                raise errors.KicadError(errors.NOT_FOUND, f"{path} does not exist",
                                        hint="lib_create makes a new library")
            self.doc = sexpr.parse(EMPTY_SYM_LIB)
        else:
            try:
                self.doc = sexpr.parse(path.read_text(encoding="utf-8"))
            except sexpr.SexprError as e:
                raise errors.KicadError(errors.PARSE_FAILED, f"{path.name}: {e}") from None
        self.root = self.doc.root
        if self.root.head != "kicad_symbol_lib":
            raise errors.KicadError(errors.PARSE_FAILED, f"{path} is not a symbol library")
        self.touched: set[str] = set()

    def nodes(self) -> dict[str, sexpr.SList]:
        return {s.value(0, "") or "": s for s in self.root.lists("symbol")}

    def get(self, name: str) -> sexpr.SList:
        node = self.nodes().get(name)
        if node is None:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbol {name!r} in {self.path.name}",
                                    hint="sym_list shows the library's symbols")
        return node

    def children(self, name: str) -> list[str]:
        return [n for n, s in self.nodes().items() if s.get("extends") == name]

    def add(self, node: sexpr.SList, replace: bool = False) -> None:
        name = node.value(0, "") or ""
        old = self.nodes().get(name)
        if old is not None and not replace:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{name!r} already exists in {self.path.name}",
                                    hint="pick another name, or pass replace=true")
        if old is not None:
            self.root.insert(self.root.items.index(old), node)
            self.root.remove(old)
        else:
            self.root.append(node)
        self.touched.add(name)

    def remove(self, name: str) -> None:
        self.root.remove(self.get(name))
        self.touched.add(name)

    def save(self) -> dict[str, Any]:
        """Check the result with KiCad, then write it. Returns what KiCad read back."""
        text = self.doc.to_str()
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-sym-") as tmp:
            src, out = Path(tmp) / "check.kicad_sym", Path(tmp) / "out.kicad_sym"
            src.write_text(text, encoding="utf-8")
            res = self.cli.run("sym", "upgrade", "--force", "-o", str(out), str(src), check=False)
            if res.returncode != 0 or not out.exists():
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "KiCad could not load the edited library; nothing written",
                                        output=(res.stderr or res.stdout).strip()[-600:])
            mine, theirs = SymbolLibrary(src), SymbolLibrary(out)
            names_theirs = set(theirs.nodes())
            back: dict[str, Any] = {}
            for name in sorted(self.touched):
                present = name in mine.nodes()
                if present != (name in names_theirs):
                    raise errors.KicadError(errors.VERIFY_FAILED,
                                            f"KiCad's copy {'lacks' if present else 'still has'} "
                                            f"{name!r}; nothing written")
                if not present:
                    continue
                a, b = mine.get(name), theirs.get(name)
                if Counter(map(_pin_key, a.pins)) != Counter(map(_pin_key, b.pins)):
                    raise errors.KicadError(errors.VERIFY_FAILED,
                                            f"KiCad read {name!r} with different pins; nothing written")
                back[name] = b
        self.path.parent.mkdir(parents=True, exist_ok=True)
        paths.write_atomic(self.path, text)
        return back


class FootprintLibEdit:
    """A .pretty folder; each footprint is its own file."""

    def __init__(self, path: Path, cli: KicadCli) -> None:
        if not path.is_dir():
            raise errors.KicadError(errors.NOT_FOUND, f"{path} is not a .pretty folder",
                                    hint="lib_create makes a new library")
        self.path = path
        self.cli = cli
        self.lib = FootprintLibrary(path)

    def file(self, name: str) -> Path:
        if not name or any(c in name for c in '/\\:'):
            raise errors.KicadError(errors.INVALID_ARGUMENT, f"bad footprint name {name!r}")
        return self.path / f"{name}.kicad_mod"

    def read(self, name: str) -> sexpr.Document:
        f = self.lib.file(name)
        try:
            return sexpr.parse(f.read_text(encoding="utf-8"))
        except sexpr.SexprError as e:
            raise errors.KicadError(errors.PARSE_FAILED, f"{f.name}: {e}") from None

    def write(self, name: str, text: str, replace: bool = False) -> dict[str, Any]:
        """Check one footprint with KiCad, then write it. Returns KiCad's reading."""
        f = self.file(name)
        _refuse_locked(f, self.path)
        if f.exists() and not replace:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{name!r} already exists in {self.path.name}",
                                    hint="pick another name, or pass replace=true")
        doc = sexpr.parse(text)
        if doc.root.value(0) != name:
            doc.root.atoms()[0].set(name)
            text = doc.to_str()
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-fp-") as tmp:
            src, out = Path(tmp) / "check.pretty", Path(tmp) / "out.pretty"
            src.mkdir()
            (src / f.name).write_text(text, encoding="utf-8")
            res = self.cli.run("fp", "upgrade", "--force", "-o", str(out), str(src), check=False)
            done = out / f.name
            if res.returncode != 0 or not done.exists():
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "KiCad could not load the footprint; nothing written",
                                        output=(res.stderr or res.stdout).strip()[-600:])
            mine = footprint_info(sexpr.parse(text).root)
            theirs = footprint_info(sexpr.parse(done.read_text(encoding="utf-8")).root)
            if Counter(map(_pad_key, mine.pads)) != Counter(map(_pad_key, theirs.pads)):
                raise errors.KicadError(errors.VERIFY_FAILED,
                                        "KiCad read the footprint with different pads; nothing written")
        paths.write_atomic(f, text)
        return {"file": str(f), "pads": len(theirs.pads),
                "courtyard_bbox_mm": theirs.courtyard_bbox}

    def delete(self, name: str) -> str:
        f = self.lib.file(name)
        _refuse_locked(f, self.path)
        f.unlink()
        return str(f)


# --- lib tables ----------------------------------------------------------------------

def table_file(kind: str, scope: str, project_dir: Path | None) -> Path:
    name = f"{kind}-lib-table"
    if scope == "project":
        if project_dir is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "scope=project needs a project")
        return project_dir / name
    if scope == "global":
        return paths.config_dir() / name
    raise errors.KicadError(errors.INVALID_ARGUMENT, "scope must be project or global")


def table_uri(path: Path, scope: str, project_dir: Path | None) -> str:
    """${KIPRJMOD}/… for a library inside the project, else the absolute path."""
    path = path.resolve()
    if scope == "project" and project_dir is not None:
        try:
            return "${KIPRJMOD}/" + path.relative_to(project_dir.resolve()).as_posix()
        except ValueError:
            pass
    return str(path)


def _load_table(file: Path, kind: str) -> sexpr.Document:
    head = f"{kind.replace('-', '_')}_lib_table"
    if not file.exists():
        if kind and file.parent == paths.config_dir():
            # A first-run global table: keep KiCad's own libraries reachable.
            default = (f'\t(lib (name "KiCad") (type "Table") (uri "${{KICAD{paths.KICAD_MAJOR}'
                       f'_TEMPLATE_DIR}}/{kind}-lib-table") (options "") '
                       '(descr "KiCad Default Libraries"))\n')
        else:
            default = ""
        return sexpr.parse(f"({head}\n\t(version 7)\n{default})\n")
    doc = sexpr.parse(file.read_text(encoding="utf-8"))
    if doc.root.head != head:
        raise errors.KicadError(errors.PARSE_FAILED, f"{file} is not a {head}")
    return doc


def table_add(kind: str, scope: str, project_dir: Path | None, nickname: str, lib_path: Path,
              description: str = "") -> dict[str, Any]:
    file = table_file(kind, scope, project_dir)
    _refuse_locked(file)
    doc = _load_table(file, kind)
    uri = table_uri(lib_path, scope, project_dir)
    for lib in doc.root.lists("lib"):
        if lib.get("name") == nickname:
            if lib.get("uri") == uri:
                return {"table": str(file), "nickname": nickname, "uri": uri,
                        "already_present": True}
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"{nickname!r} is already in {file} for {lib.get('uri')}",
                                    hint="choose another nickname or lib_remove the old one")
    q = sexpr.quote
    node = sexpr.parse_one(f'(lib (name {q(nickname)}) (type "KiCad") (uri {q(uri)}) '
                           f'(options "") (descr {q(description)}))')
    doc.root.append(node)
    file.parent.mkdir(parents=True, exist_ok=True)
    paths.write_atomic(file, doc.to_str())
    return {"table": str(file), "nickname": nickname, "uri": uri}


def table_remove(kind: str, scope: str, project_dir: Path | None, nickname: str) -> dict[str, Any]:
    file = table_file(kind, scope, project_dir)
    _refuse_locked(file)
    if not file.exists():
        raise errors.KicadError(errors.NOT_FOUND, f"{file} does not exist")
    doc = _load_table(file, kind)
    hit = next((lib for lib in doc.root.lists("lib") if lib.get("name") == nickname), None)
    if hit is None:
        raise errors.KicadError(errors.NOT_FOUND, f"no {nickname!r} in {file}",
                                hint="lib_tables_get lists the libraries and their scope")
    doc.root.remove(hit)
    paths.write_atomic(file, doc.to_str())
    return {"table": str(file), "removed": nickname, "uri": hit.get("uri")}
