"""Where KiCad keeps things: config dir, path variables, lib tables, lock files, socket."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .backends import sexpr

KICAD_MAJOR = "10"
CONFIG_VERSION = "10.0"


def config_dir() -> Path:
    """~/.config/kicad/10.0, honouring KICAD_CONFIG_HOME like KiCad does."""
    base = os.environ.get("KICAD_CONFIG_HOME")
    if base:
        return Path(base) / CONFIG_VERSION
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "kicad" / CONFIG_VERSION


def common_settings() -> dict:
    try:
        return json.loads((config_dir() / "kicad_common.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def api_enabled_in_config() -> bool | None:
    """api.enable_server from kicad_common.json; None if the file can't be read."""
    settings = common_settings()
    if not settings:
        return None
    return bool(settings.get("api", {}).get("enable_server", False))


_WRAPPER_VAR = re.compile(r"(KICAD\d+_[A-Z0-9_]+)=\$\{\w+-'([^']*)'\}")


@lru_cache(maxsize=1)
def _wrapper_vars(kicad_cli: str = "kicad-cli") -> dict[str, str]:
    """Defaults that the Nix kicad wrapper script exports (KICAD10_SYMBOL_DIR etc.)."""
    exe = shutil.which(kicad_cli)
    if not exe:
        return {}
    try:
        head = Path(os.path.realpath(exe)).read_bytes()[:65536]
    except OSError:
        return {}
    if not head.startswith(b"#!"):
        return {}
    return dict(_WRAPPER_VAR.findall(head.decode("utf-8", "replace")))


def path_vars(project_dir: Path | None = None) -> dict[str, str]:
    """KiCad path variables: wrapper defaults < kicad_common.json < environment, plus
    KIPRJMOD for the project."""
    out: dict[str, str] = dict(_wrapper_vars())
    env_settings = common_settings().get("environment", {}).get("vars") or {}
    out.update({k: v for k, v in env_settings.items() if v})
    out.update({k: v for k, v in os.environ.items() if k.startswith("KICAD")})
    if project_dir is not None:
        out["KIPRJMOD"] = str(project_dir)
    return out


_VAR = re.compile(r"\$\{([A-Za-z0-9_]+)\}|\$\(([A-Za-z0-9_]+)\)")


def expand(text: str, variables: dict[str, str]) -> str:
    return _VAR.sub(lambda m: variables.get(m.group(1) or m.group(2), m.group(0)), text)


# --- lib tables ------------------------------------------------------------------

@dataclass
class LibEntry:
    name: str
    type: str
    uri: str          # as written
    path: str         # expanded
    options: str
    descr: str
    scope: str        # "global" or "project"
    disabled: bool
    table: str        # table file it came from


def read_lib_table(path: Path, scope: str, variables: dict[str, str],
                   _seen: set[str] | None = None) -> list[LibEntry]:
    """Read a sym-lib-table / fp-lib-table, following KiCad 10's nested "Table" rows."""
    seen = _seen if _seen is not None else set()
    key = str(path.resolve()) if path.exists() else str(path)
    if key in seen or not path.exists():
        return []
    seen.add(key)
    root = sexpr.parse(path.read_text(encoding="utf-8")).root
    entries: list[LibEntry] = []
    for lib in root.lists("lib"):
        name = lib.get("name", "") or ""
        typ = lib.get("type", "") or ""
        uri = lib.get("uri", "") or ""
        expanded = expand(uri, variables)
        disabled = lib.find("disabled") is not None
        if typ.lower() == "table":
            if not disabled:
                entries.extend(read_lib_table(Path(expanded), scope, variables, seen))
            continue
        entries.append(LibEntry(name, typ, uri, expanded, lib.get("options", "") or "",
                                lib.get("descr", "") or "", scope, disabled, str(path)))
    return entries


def lib_tables(kind: str, project_dir: Path | None = None) -> list[LibEntry]:
    """All symbol ("sym"), footprint ("fp") or design block ("design-block") libraries
    visible to a project. Project entries shadow global ones with the same nickname,
    as in KiCad."""
    if kind not in ("sym", "fp", "design-block"):
        raise ValueError("kind must be 'sym', 'fp' or 'design-block'")
    variables = path_vars(project_dir)
    table = f"{kind}-lib-table"
    global_table = config_dir() / table
    if not global_table.exists():
        # Like KiCad's first run: fall back to the default table it would install.
        template = variables.get(f"KICAD{KICAD_MAJOR}_TEMPLATE_DIR")
        if template and (Path(template) / table).exists():
            global_table = Path(template) / table
    entries = read_lib_table(global_table, "global", variables)
    if project_dir is not None:
        project = read_lib_table(project_dir / table, "project", variables)
        names = {e.name for e in project}
        entries = project + [e for e in entries if e.name not in names]
    return entries


# --- lock files ------------------------------------------------------------------

def lock_file(path: Path) -> Path:
    return path.with_name(f"~{path.name}.lck")


def open_in_editor(path: Path) -> dict | None:
    """Lock info if a KiCad editor holds ``path`` open, else None."""
    lck = lock_file(path)
    if not lck.exists():
        return None
    info: dict = {"lock_file": str(lck)}
    try:
        data = json.loads(lck.read_text())
        info.update({k: data.get(k) for k in ("username", "hostname") if k in data})
    except (OSError, json.JSONDecodeError):
        pass
    return info


def write_atomic(path: Path, text: str) -> None:
    """Write through a temp file and rename, so a crash never leaves half a file."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- IPC socket ------------------------------------------------------------------

def socket_candidates() -> list[str]:
    """IPC sockets of running KiCad instances, newest first: api.sock, then api-<pid>.sock."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    found = glob.glob(os.path.join(tmp, "kicad", "api*.sock"))
    if tmp != "/tmp":
        found += glob.glob("/tmp/kicad/api*.sock")
    found = sorted(set(found), key=lambda p: os.path.getmtime(p), reverse=True)
    return ["ipc://" + p for p in found]
