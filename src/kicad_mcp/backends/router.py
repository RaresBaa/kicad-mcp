"""Autorouting with Freerouting: Specctra DSN out, SES back in.

Only KiCad's SWIG `pcbnew` module writes a DSN, and it is deprecated, so it runs in
a separate interpreter and never in this process. Freerouting runs with a scratch
home folder (it keeps settings and logs there) and with analytics off.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .. import errors
from . import sexpr

_DSN_SCRIPT = (
    "import sys, pcbnew\n"
    "b = pcbnew.LoadBoard(sys.argv[1])\n"
    "sys.exit(0 if pcbnew.ExportSpecctraDSN(b, sys.argv[2]) else 3)\n")


def _wrapper_pythonpath() -> list[str]:
    """Folders the Nix kicad wrapper puts on PYTHONPATH (its pcbnew lives there)."""
    exe = shutil.which("kicad-cli")
    if not exe:
        return []
    try:
        head = Path(os.path.realpath(exe)).read_bytes()[:65536].decode("utf-8", "replace")
    except OSError:
        return []
    m = re.search(r"PYTHONPATH='([^']*)'", head)
    return [p for p in m.group(1).split(":") if p] if m else []


def _probe(cmd: list[str], env: dict[str, str]) -> bool:
    try:
        return subprocess.run([*cmd, "-c", "import pcbnew"], env=env, capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@lru_cache(maxsize=1)
def pcbnew_python() -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """A Python command that can import KiCad's pcbnew module, and extra environment."""
    env = {**os.environ, "LC_ALL": "C"}
    if cmd := os.environ.get("KICAD_MCP_PCBNEW_PYTHON"):
        if _probe([cmd], env):
            return (cmd,), ()
    extra = _wrapper_pythonpath()
    site = next((p for p in extra if (Path(p) / "pcbnew.py").is_file()), None)
    if site:
        ver = re.search(r"python(\d+\.\d+)", site)
        cands = [sys.executable] if ver and ver.group(1) == f"{sys.version_info[0]}." \
            f"{sys.version_info[1]}" else []
        cands += [c for c in (shutil.which(f"python{ver.group(1)}") if ver else None,) if c]
        pp = (("PYTHONPATH", ":".join(extra)),)
        for c in cands:
            if _probe([c], {**env, **dict(pp)}):
                return (c,), pp
    for c in ("python3", "/usr/bin/python3",
              "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/"
              "Current/bin/python3"):
        exe = shutil.which(c) or (c if Path(c).is_file() else None)
        if exe and _probe([exe], env):
            return (exe,), ()
    raise errors.KicadError(
        errors.CLI_MISSING, "KiCad's Python module (pcbnew) was not found, and only it "
        "writes the Specctra DSN file the autorouter needs",
        hint="set KICAD_MCP_PCBNEW_PYTHON to a Python that can 'import pcbnew' "
             "(KiCad's own Python on Windows and macOS)")


def export_dsn(board: Path, out: Path) -> None:
    cmd, extra = pcbnew_python()
    env = {**os.environ, "LC_ALL": "C", **dict(extra)}
    try:
        r = subprocess.run([*cmd, "-c", _DSN_SCRIPT, str(board), str(out)], env=env,
                           capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise errors.KicadError(errors.TIMEOUT, "DSN export took over 5 minutes") from None
    if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise errors.KicadError(errors.CLI_FAILED, "KiCad could not export the board for the "
                                "autorouter", hint=(r.stderr or r.stdout).strip()[-500:] or None)


def freerouting_cmd() -> list[str]:
    if jar := os.environ.get("KICAD_MCP_FREEROUTING_JAR"):
        return ["java", "-jar", jar]
    if exe := shutil.which("freerouting"):
        return [exe]
    raise errors.KicadError(errors.CLI_MISSING, "Freerouting is not installed",
                            hint="install freerouting (2.x), or set KICAD_MCP_FREEROUTING_JAR "
                                 "to its .jar")


_SCORE = re.compile(r"Auto-routing stage completed: started with (\d+) unrouted nets.*?"
                    r"\((\d+) unrouted and (\d+) violations\)")


def run_freerouting(dsn: Path, ses: Path, passes: int, timeout_s: int) -> dict:
    home = dsn.parent / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
           "XDG_STATE_HOME": str(home / ".local" / "state"),
           "JAVA_TOOL_OPTIONS": f"-Djava.awt.headless=true -Duser.home={home}"}
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    cmd = [*freerouting_cmd(), "-de", str(dsn), "-do", str(ses),
           f"--router.autorouter.max_passes={passes}", "--gui.enabled=false",
           "--usage_and_diagnostic_data.disable_analytics=true",
           "--profile.allow_telemetry=false", "--api_server.enabled=false"]
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout_s,
                           cwd=dsn.parent)
    except subprocess.TimeoutExpired:
        raise errors.KicadError(errors.TIMEOUT, f"Freerouting took over {timeout_s} s",
                                hint="raise timeout_s, or lower passes") from None
    log = (r.stdout or "") + (r.stderr or "")
    if not ses.is_file() or ses.stat().st_size == 0:
        tail = [ln for ln in log.splitlines() if "ERROR" in ln or "Exception" in ln][-5:]
        raise errors.KicadError(errors.CLI_FAILED, "Freerouting wrote no session file",
                                hint="\n".join(tail) or log.strip()[-500:] or None)
    out: dict = {}
    if m := _SCORE.search(log):
        out = {"nets_to_route": int(m.group(1)), "unrouted": int(m.group(2)),
               "router_violations": int(m.group(3))}
    return out


# --- SES ------------------------------------------------------------------------------

_UNIT_NM = {"um": 1000.0, "mil": 25400.0, "mm": 1e6, "cm": 1e7, "inch": 25.4e6, "in": 25.4e6}
_VIA = re.compile(r"\[(\d+)-(\d+)\]_(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)_um")


@dataclass
class Wire:
    net: str
    layer: str
    width_nm: int
    points: list[tuple[int, int]]
    fixed: bool = False


@dataclass
class SesVia:
    net: str
    at: tuple[int, int]
    padstack: str
    diameter_nm: int | None
    drill_nm: int | None
    layers: tuple[int, int] | None
    fixed: bool = False


@dataclass
class Session:
    wires: list[Wire] = field(default_factory=list)
    vias: list[SesVia] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)


def dsn_layers(text: str) -> list[str]:
    """Copper layer names of a DSN, in stack order (front first)."""
    # Read as text: a DSN declares (string_quote ") and so is not a KiCad S-expression.
    structure = text[text.find("(structure"):]
    return [m.group(1) if m.group(1) is not None else m.group(2) for m in re.finditer(
        r'\(layer\s+(?:"([^"]*)"|([^\s()"]+))\s*\(type\s+(?:signal|power|mixed|jumper)\)',
        structure)]


def kicad_layer(index: int, count: int) -> str:
    return "F.Cu" if index == 0 else "B.Cu" if index == count - 1 else f"In{index}.Cu"


def parse_ses(text: str) -> Session:
    root = sexpr.parse(text).root
    routes = root.find("routes")
    if routes is None:
        raise errors.KicadError(errors.PARSE_FAILED, "the session file has no routes")
    res = routes.find("resolution")
    unit, per = (res.value(0) or "um", float(res.value(1) or 1)) if res else ("um", 1.0)
    k = _UNIT_NM.get(unit.lower(), 1000.0) / per

    def pt(x: str, y: str) -> tuple[int, int]:
        return round(float(x) * k), round(-float(y) * k)

    stacks: dict[str, int] = {}
    lib = routes.find("library_out")
    for ps in lib.lists("padstack") if lib else []:
        dia = [float(c.value(1) or 0) for s in ps.lists("shape") for c in s.lists("circle")]
        if dia:
            stacks[ps.value(0) or ""] = round(max(dia) * k)
    out = Session()
    net_out = routes.find("network_out")
    for net in net_out.lists("net") if net_out else []:
        name = net.value(0) or ""
        out.nets.append(name)
        for w in net.lists("wire"):
            path = w.find("path")
            if path is None:
                continue
            vals = path.values()
            coords = vals[2:]
            pts = [pt(coords[i], coords[i + 1]) for i in range(0, len(coords) - 1, 2)]
            fixed = (w.get("type") or "") in ("protect", "fix")
            out.wires.append(Wire(name, vals[0], round(float(vals[1]) * k), pts, fixed))
        for v in net.lists("via"):
            vals = v.values()
            stack = vals[0] if vals else ""
            m = _VIA.search(stack)
            out.vias.append(SesVia(
                name, pt(vals[1], vals[2]), stack,
                round(float(m.group(3)) * 1000) if m else stacks.get(stack),
                round(float(m.group(4)) * 1000) if m else None,
                (int(m.group(1)), int(m.group(2))) if m else None,
                (v.get("type") or "") in ("protect", "fix")))
    return out
