"""Importing parts (symbol, footprint, 3D model) from outside sources into a library:
LCSC parts through easyeda2kicad, and vendor zips (SnapEDA, Ultra Librarian, SamacSys).

Everything is first upgraded to the current format by kicad-cli in a temporary folder;
the target library is only written once all conflicts are known.
"""

from __future__ import annotations

import filecmp
import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .. import errors
from ..backends import sexpr
from ..backends.cli import KicadCli
from ..model.library import footprint_info
from .libedit import FootprintLibEdit, SymbolLibEdit
from .refdesign import extract

MODEL_EXTS = (".step", ".stp", ".wrl", ".wrz")
MAX_ZIP = 200 * 1024 * 1024


@dataclass
class Target:
    nickname: str
    sym: Path
    pretty: Path
    shapes: Path


@dataclass
class Parts:
    """Upgraded parts waiting to be installed."""
    symbols: list[sexpr.SList] = field(default_factory=list)
    footprints: dict[str, str] = field(default_factory=dict)
    models: list[Path] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    d = Path(base) / "kicad-mcp" / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _junk(p: Path, root: Path) -> bool:
    rel = p.relative_to(root).parts
    return "__MACOSX" in rel or p.name.startswith(".")


def upgrade_symbols(cli: KicadCli, files: list[Path], tmp: Path, parts: Parts) -> None:
    seen = {s.value(0, "") for s in parts.symbols}
    for i, f in enumerate(files):
        out = tmp / f"sym{i}.kicad_sym"
        res = cli.run("sym", "upgrade", "--force", "-o", str(out), str(f), check=False)
        if res.returncode != 0 or not out.exists():
            parts.skipped.append(f"{f.name}: KiCad could not read it")
            continue
        for node in sexpr.parse(out.read_text(encoding="utf-8")).root.lists("symbol"):
            name = node.value(0, "") or ""
            if name in seen:
                continue
            seen.add(name)
            parts.symbols.append(node)


def upgrade_footprints(cli: KicadCli, files: list[Path], tmp: Path, parts: Parts) -> None:
    src, out = tmp / "fp-in.pretty", tmp / "fp-out.pretty"
    src.mkdir(exist_ok=True)
    for f in files:
        if f.stem not in parts.footprints and not (src / f.name).exists():
            shutil.copyfile(f, src / f.name)
    if not any(src.iterdir()):
        return
    res = cli.run("fp", "upgrade", "--force", "-o", str(out), str(src), check=False)
    for f in sorted(src.iterdir()):
        done = out / f.name
        if res.returncode != 0 or not done.exists():
            parts.skipped.append(f"{f.name}: KiCad could not read it")
            continue
        text = done.read_text(encoding="utf-8")
        parts.footprints[sexpr.parse(text).root.value(0, "") or f.stem] = text


def _model_name(ref: str) -> str:
    return PurePosixPath(ref.replace("\\", "/")).name.lower()


def _set_models(text: str, models: dict[str, Path], single: Path | None,
                name: str) -> tuple[str, list[str]]:
    """Point a footprint's model references at the installed files: by file name, or
    by stem with another extension; with no reference, add the only model there is."""
    doc = sexpr.parse(text)
    root, used = doc.root, []
    by_stem = {Path(k).stem: v for k, v in models.items()}
    nodes = list(root.lists("model"))
    for m in nodes:
        ref = m.value(0, "") or ""
        hit = models.get(_model_name(ref)) or by_stem.get(Path(_model_name(ref)).stem)
        if hit is not None:
            m.atoms()[0].set(str(hit))
            used.append(hit.name)
    if not nodes and single is not None:
        root.append(sexpr.build(["model", str(single), ["offset", ["xyz", 0, 0, 0]],
                                 ["scale", ["xyz", 1, 1, 1]], ["rotate", ["xyz", 0, 0, 0]]]))
        used.append(single.name)
    if doc.root.value(0) != name:
        doc.root.atoms()[0].set(name)
    return doc.to_str(), used


def _set_prop(node: sexpr.SList, name: str, value: str) -> None:
    for p in node.lists("property"):
        if p.value(0) == name:
            p.items[2].set(value)
            return
    node.insert_after(list(node.lists("property"))[-1], sexpr.build(
        ["property", name, value, ["at", 0, 0, 0], ["hide", sexpr.Sym("yes")],
         ["effects", ["font", ["size", 1.27, 1.27]]]]))



def prop(node: sexpr.SList, name: str) -> str:
    return next((p.value(1, "") or "" for p in node.lists("property") if p.value(0) == name), "")


def conflicts(target: Target, parts: Parts) -> list[str]:
    have: set[str] = set()
    if target.sym.exists():
        have = {s.value(0, "") for s in sexpr.parse(
            target.sym.read_text(encoding="utf-8")).root.lists("symbol")}
    out = [f"symbol {s.value(0)}" for s in parts.symbols if s.value(0) in have]
    out += [f"footprint {n}" for n in parts.footprints
            if (target.pretty / f"{n}.kicad_mod").exists()]
    out += [f"3D model {m.name}" for m in parts.models
            if (target.shapes / m.name).exists()
            and not filecmp.cmp(m, target.shapes / m.name, shallow=False)]
    return out


def install(cli: KicadCli, target: Target, parts: Parts, overwrite: bool,
            fields: dict[str, str] | None = None) -> dict[str, Any]:
    if not parts.symbols and not parts.footprints:
        raise errors.KicadError(errors.NOT_FOUND, "no KiCad symbol or footprint found",
                                hint="the download must contain KiCad files (.kicad_sym, "
                                     ".lib, .kicad_mod); pick the KiCad format on the site",
                                skipped=parts.skipped)
    clash = conflicts(target, parts)
    if clash and not overwrite:
        raise errors.KicadError(errors.INVALID_ARGUMENT,
                                f"already in {target.nickname}: {', '.join(clash)}",
                                hint="pass overwrite=true to replace them")
    target.pretty.mkdir(parents=True, exist_ok=True)
    installed: dict[str, Path] = {}
    for m in parts.models:
        dest = target.shapes / m.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists() or not filecmp.cmp(m, dest, shallow=False):
            shutil.copyfile(m, dest)
        installed[m.name.lower()] = dest
    # A footprint without a model reference gets the model only when nothing is ambiguous.
    single = None
    if len(parts.footprints) == 1 and installed:
        stepish = sorted(installed.values(), key=lambda p: p.suffix.lower() not in (".step", ".stp"))
        if len({p.stem for p in stepish}) == 1:
            single = stepish[0]
    fps = []
    fp_edit = FootprintLibEdit(target.pretty, cli)
    for name, text in parts.footprints.items():
        text, used = _set_models(text, installed, single, name)
        res = fp_edit.write(name, text, replace=overwrite)
        info = footprint_info(sexpr.parse(text).root)
        entry = {"lib_id": f"{target.nickname}:{name}", "pads": res["pads"],
                 "models": used}
        if res["courtyard_bbox_mm"] is None:
            entry["warning"] = "no courtyard: add one (F.CrtYd) before placing"
        if info.models and not used:
            entry["warning_model"] = "its 3D model reference points outside the download"
        fps.append(entry)
    syms = []
    if parts.symbols:
        ed = SymbolLibEdit(target.sym, cli, create=True)
        only_fp = next(iter(parts.footprints)) if len(parts.footprints) == 1 else None
        for node in parts.symbols:
            fp = prop(node, "Footprint").split(":")[-1]
            if fp in parts.footprints:
                _set_prop(node, "Footprint", f"{target.nickname}:{fp}")
            elif only_fp and not fp and node.get("extends") is None:
                _set_prop(node, "Footprint", f"{target.nickname}:{only_fp}")
            for k, v in (fields or {}).items():
                if v:
                    _set_prop(node, k, v)
            ed.add(node, replace=overwrite)
        back = ed.save()
        for name, info in back.items():
            entry = {"lib_id": f"{target.nickname}:{name}", "pins": len(info.pins),
                     "footprint": info.properties.get("Footprint", "")}
            if info.pins and all(p["type"] == "unspecified" for p in info.pins):
                entry["warning"] = ("every pin type is unspecified, so ERC cannot check it: "
                                    "set power, input and output types with sym_edit_pins")
            syms.append(entry)
    out: dict[str, Any] = {"library": target.nickname, "symbols": syms, "footprints": fps,
                           "models": sorted(p.name for p in installed.values())}
    if parts.skipped:
        out["skipped"] = parts.skipped
    if clash:
        out["replaced"] = clash
    return out


# --- sources ---------------------------------------------------------------------------

def from_folder(cli: KicadCli, root: Path, tmp: Path) -> Parts:
    files = [p for p in sorted(root.rglob("*")) if p.is_file() and not _junk(p, root)]
    parts = Parts()
    syms = [p for p in files if p.suffix == ".kicad_sym"]
    # Vendors often ship the legacy .lib beside the new file: use it only on its own.
    legacy = [p for p in files if p.suffix == ".lib" and not syms]
    upgrade_symbols(cli, syms + legacy, tmp, parts)
    upgrade_footprints(cli, [p for p in files if p.suffix == ".kicad_mod"], tmp, parts)
    names: set[str] = set()
    for p in files:
        if p.suffix.lower() in MODEL_EXTS and p.name.lower() not in names:
            names.add(p.name.lower())
            parts.models.append(p)
    if not parts.footprints and any(p.suffix == ".mod" for p in files):
        parts.skipped.append("legacy .mod footprint libraries are not read: use the "
                             "KiCad 6+ download")
    return parts


def unpack(archive: Path) -> Path:
    """Unpack a vendor zip into the import cache (never next to the download)."""
    if archive.stat().st_size > MAX_ZIP:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"{archive.name} is too large")
    data = archive.read_bytes()
    dest = cache_dir() / hashlib.sha256(data).hexdigest()[:16]
    if not (dest / ".complete").exists():
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        try:
            extract(data, dest / "src")
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        (dest / ".complete").write_text(str(archive))
    return dest / "src"


def easyeda2kicad() -> str:
    exe = os.environ.get("KICAD_MCP_EASYEDA2KICAD") or shutil.which("easyeda2kicad")
    if not exe:
        raise errors.KicadError(errors.CLI_MISSING, "easyeda2kicad not found",
                                hint="install easyeda2kicad (the Nix package includes it) or "
                                     "set KICAD_MCP_EASYEDA2KICAD to its path")
    return exe


def fetch_lcsc(code: str, tmp: Path, offline: bool) -> Path:
    """Run easyeda2kicad for one part; returns the folder with its output."""
    if offline:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "downloads are disabled (offline)",
                                hint="unset KICAD_MCP_OFFLINE to import LCSC parts")
    out = tmp / "easyeda"
    out.mkdir()
    # Its HOME and working folder are the temporary folder, so nothing lands elsewhere.
    env = {**os.environ, "HOME": str(tmp)}
    try:
        res = subprocess.run([easyeda2kicad(), "--full", "--lcsc_id", code,
                              "--output", str(out / "part")], cwd=tmp, env=env,
                             capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise errors.KicadError(errors.TIMEOUT, "easyeda2kicad took too long") from None
    if not (out / "part.kicad_sym").exists() and not (out / "part.pretty").is_dir():
        text = (res.stderr + res.stdout).strip()
        if "API request failed" in text or "HTTP Error" in text:
            raise errors.KicadError(errors.NOT_FOUND, "EasyEDA refused or failed the request",
                                    output=text[-600:],
                                    hint="it limits repeated requests: try again in a while")
        raise errors.KicadError(errors.NOT_FOUND, f"easyeda2kicad made nothing for {code}",
                                output=text[-600:],
                                hint="the part may have no EasyEDA symbol/footprint; "
                                     "parts_lcsc shows what is known about it")
    return out


def personal(user_lib: Path) -> Target:
    n = user_lib.name
    return Target(n, user_lib / f"{n}.kicad_sym", user_lib / f"{n}.pretty",
                  user_lib / f"{n}.3dshapes")
