"""Build a schematic from a SKiDL script.

The script runs in a separate Python that has skidl (it is arbitrary code and skidl
is large); it reports the parts and nets, and the parts are then placed and joined
with net labels and power symbols the same way sch_place_symbol and sch_connect do.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..model.library import symbol_info
from .schedit import PAPER, SchematicEdit, load_lib_symbol, symbol_pins

RUNNER = Path(__file__).with_name("skidl_runner.py")
PAPER_STEPS = ["A4", "A3", "A2", "A1", "A0"]


def _probe(cmd: list[str]) -> bool:
    # Importing skidl writes log files into the working folder.
    try:
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-skidl-") as tmp:
            return subprocess.run([*cmd, "-c", "import skidl"], capture_output=True,
                                  cwd=tmp, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@lru_cache(maxsize=1)
def python() -> str:
    """A Python that can import skidl."""
    if cmd := os.environ.get("KICAD_MCP_SKIDL_PYTHON"):
        if _probe([cmd]):
            return cmd
    for c in (sys.executable, shutil.which("python3")):
        if c and _probe([c]):
            return c
    raise errors.KicadError(errors.CLI_MISSING, "no Python with SKiDL was found",
                            hint="pip install skidl, or set KICAD_MCP_SKIDL_PYTHON to a "
                                 "Python that can 'import skidl'")


def symbol_dirs(project_dir: Path | None) -> tuple[str, list[str], dict[str, str]]:
    """The stock symbol folder, every folder holding a library the project can see,
    and library file -> nickname."""
    stock = paths.path_vars().get("KICAD10_SYMBOL_DIR", "")
    dirs, nick = [], {}
    for e in paths.lib_tables("sym", project_dir):
        p = Path(e.path)
        if p.suffix != ".kicad_sym":
            continue
        nick.setdefault(str(p.resolve()), e.name)
        if str(p.parent) not in dirs:
            dirs.append(str(p.parent))
    return stock, dirs, nick


def run(code: str, project_dir: Path | None, timeout: float) -> dict[str, Any]:
    stock, dirs, nick = symbol_dirs(project_dir)
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-skidl-") as tmp:
        script = Path(tmp) / "circuit.py"
        script.write_text(code, encoding="utf-8")
        out = Path(tmp) / "out.json"
        args = Path(tmp) / "args.json"
        args.write_text(json.dumps({"script": str(script), "out": str(out),
                                    "stock_dir": stock, "lib_dirs": dirs}))
        env = {**os.environ, "LC_ALL": "C"}
        if project_dir:
            env["KIPRJMOD"] = str(project_dir)
        try:
            proc = subprocess.run([python(), str(RUNNER), str(args)], cwd=tmp, env=env,
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise errors.KicadError(errors.TIMEOUT, f"the SKiDL script ran over {timeout:g} s",
                                    hint="raise timeout for a big circuit") from None
        if not out.is_file():
            raise errors.KicadError(errors.CLI_FAILED, "the SKiDL runner failed",
                                    detail=(proc.stderr or proc.stdout)[-2000:])
        data = json.loads(out.read_text(encoding="utf-8"))
    data["nicknames"] = nick
    return data


def output_lines(text: str) -> list[str]:
    """The script's own output and SKiDL's warnings, minus SKiDL's start-up noise."""
    noise = ("fp-lib-table file was not found", "environment variable is missing")
    return [ln for ln in text.splitlines() if ln.strip() and not any(n in ln for n in noise)]


AUTO_NET = re.compile(r"N\$\d+")


def rename_auto_nets(data: dict[str, Any], existing: set[str]) -> dict[str, str]:
    """Give SKiDL's own net names (N$1, …) a number not used in the schematic, so they
    don't join nets of an earlier import; named nets join on purpose."""
    there = {n.rsplit("/", 1)[-1] for n in existing}
    taken = there | {n["name"] for n in data["nets"]}
    out, k = {}, 1
    for net in data["nets"]:
        if AUTO_NET.fullmatch(net["name"]) and net["name"] in there:
            while f"N${k}" in taken:
                k += 1
            out[net["name"]] = net["name"] = f"N${k}"
            taken.add(net["name"])
    return out


@dataclass
class Plan:
    """What to place: lib_id and units per part, refs after renaming."""
    lib_ids: dict[str, str] = field(default_factory=dict)
    units: dict[str, list[int]] = field(default_factory=dict)
    pin_unit: dict[tuple[str, str], int] = field(default_factory=dict)
    renamed: dict[str, str] = field(default_factory=dict)
    fields: dict[str, dict[str, str]] = field(default_factory=dict)


def lib_id_of(part: dict[str, Any], nicknames: dict[str, str]) -> str | None:
    path = part.get("lib_path")
    if not path:
        return None
    nick = nicknames.get(str(Path(path).resolve()))
    if nick is None:
        nick = Path(path).stem
    return f"{nick}:{part['name']}"


def plan(data: dict[str, Any], ed: SchematicEdit, project_dir: Path | None) -> Plan:
    pl = Plan()
    used: dict[str, set[str]] = {}
    for net in data["nets"]:
        for ref, num in net["pins"]:
            used.setdefault(ref, set()).add(num)
    for ref, num in data["nc"]:
        used.setdefault(ref, set()).add(num)
    bad, taken = [], set(ed.all_refs())
    infos: dict[str, Any] = {}
    for part in data["parts"]:
        ref = part["ref"]
        lib_id = lib_id_of(part, data["nicknames"])
        if lib_id is None:
            bad.append(f"{ref} ({part['name']}) is not from a KiCad symbol library")
            continue
        if lib_id not in infos:
            try:
                infos[lib_id] = symbol_info(load_lib_symbol(lib_id, project_dir))
            except errors.KicadError as e:
                infos[lib_id] = e
        info = infos[lib_id]
        if isinstance(info, errors.KicadError):
            bad.append(f"{ref}: {info.message}")
            continue
        pl.lib_ids[ref] = lib_id
        units_of: dict[str, set[int]] = {}
        for p in info.pins:
            units_of.setdefault(p["number"], set()).add(p["unit"])
        units: list[int] = []
        for num in sorted(used.get(ref, ())):
            us = units_of.get(num)
            if not us:
                bad.append(f"{ref} ({lib_id}) has no pin {num}")
                continue
            u = min(us - {0}) if us - {0} else (units[0] if units else 1)
            pl.pin_unit[(ref, num)] = u
            if u not in units:
                units.append(u)
        pl.units[ref] = sorted(units) or [1]
        for (r, num), u in list(pl.pin_unit.items()):
            if r == ref and 0 in units_of.get(num, ()) and u not in pl.units[ref]:
                pl.pin_unit[(r, num)] = pl.units[ref][0]
        if ref in taken or not ref[-1:].isdigit():
            prefix = ref.rstrip("0123456789?") or "U"
            new = ed.next_ref(prefix, taken)
            pl.renamed[ref] = new
            taken.add(new)
        else:
            taken.add(ref)
        f = {k: v for k, v in part["fields"].items()
             if k not in ("Reference", "Value", "Footprint") and v != info.properties.get(k)}
        if part["value"]:
            f["Value"] = part["value"]
        if part["footprint"]:
            f["Footprint"] = part["footprint"]
        pl.fields[ref] = f
    if bad:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "; ".join(bad[:20]),
                                hint="use parts from KiCad libraries (Part('Device', 'R')); "
                                     "sym_create makes a missing symbol")
    return pl


def order(data: dict[str, Any], big: int = 8) -> list[str]:
    """Parts in an order that keeps connected ones together: breadth-first over nets
    with fewer than ``big`` pins (rails would tie everything together)."""
    nbrs: dict[str, set[str]] = {p["ref"]: set() for p in data["parts"]}
    for net in data["nets"]:
        refs = {r for r, _ in net["pins"]}
        if len(net["pins"]) < big:
            for r in refs:
                nbrs.setdefault(r, set()).update(refs - {r})
    size = {p["ref"]: len(p["pins"]) for p in data["parts"]}
    out, seen = [], set()
    for start in sorted(nbrs, key=lambda r: -size.get(r, 0)):
        if start in seen:
            continue
        q = deque([start])
        seen.add(start)
        while q:
            r = q.popleft()
            out.append(r)
            for n in sorted(nbrs[r], key=lambda x: -size.get(x, 0)):
                if n not in seen:
                    seen.add(n)
                    q.append(n)
    return out


def power_lib_id(net: str, project_dir: Path | None, cache: dict[str, str | None]) -> str | None:
    if net not in cache:
        cache[net] = None
        try:
            lib = load_lib_symbol(f"power:{net}", project_dir)
            if symbol_info(lib).power:
                cache[net] = f"power:{net}"
        except errors.KicadError:
            pass
    return cache[net]


def set_paper(ed: SchematicEdit, sheet, size: str) -> None:
    paper = sheet.root.find("paper")
    paper.atoms()[0].set(size)
    ed.touch(sheet)


def build(ed: SchematicEdit, sheet, data: dict[str, Any], pl: Plan, project_dir: Path | None,
          power: bool, stub: float) -> dict[str, Any]:
    """Place every part and connect every net; returns what was done."""
    ed.bulk()
    placed: dict[tuple[str, int], Any] = {}
    for ref in order(data):
        if ref not in pl.lib_ids:
            continue
        new = pl.renamed.get(ref, ref)
        for u in pl.units[ref]:
            node, _ = ed.place_symbol(sheet, pl.lib_ids[ref], None, 0, None, u, new, pl.fields[ref])
            placed[(ref, u)] = node

    def pin_of(ref: str, num: str):
        node = placed[(ref, pl.pin_unit[(ref, num)])]
        lib = ed.lib_of(sheet.root, node)
        for p in symbol_pins(node, lib, ed.info(lib)):
            if p.number == num:
                return p
        raise errors.KicadError(errors.VERIFY_FAILED, f"{ref}.{num} was not placed")

    cache: dict[str, str | None] = {}
    labels = powers = 0
    for net in data["nets"]:
        lib_id = power_lib_id(net["name"], project_dir, cache) if power else None
        for ref, num in net["pins"]:
            pin = pin_of(ref, num)
            if lib_id:
                ed.power_pin(sheet, pin, lib_id, stub)
                powers += 1
            else:
                ed.label_pin(sheet, pin, "label", net["name"], stub)
                labels += 1
    for ref, num in data["nc"]:
        ed.add_no_connect(sheet, pin_of(ref, num).xy)
    return {"labels": labels, "power_symbols": powers, "no_connects": len(data["nc"]),
            "power_nets": sorted(n for n, v in cache.items() if v)}


def build_fitting(root: Path, which: str | None, data: dict[str, Any], project_dir: Path | None,
                  power: bool, stub: float) -> tuple[SchematicEdit, Any, Plan, dict[str, Any]]:
    """build() on a fresh editor, on bigger paper each time the parts don't fit."""
    size = None
    while True:
        ed = SchematicEdit(root)
        sheet = ed.sheet(which)
        paper = sheet.root.find("paper")
        start = paper.value(0, "A4") if paper is not None else "A4"
        pl = plan(data, ed, project_dir)
        if size and size != start:
            set_paper(ed, sheet, size)
        try:
            stats = build(ed, sheet, data, pl, project_dir, power, stub)
        except errors.KicadError as e:
            if "no free space" not in e.message or paper is None or start == "User" \
                    or not (size := _bigger(size or start)):
                raise
            continue
        if size and size != start:
            stats["paper"] = f"{start} -> {size}"
        return ed, sheet, pl, stats


def _bigger(size: str) -> str | None:
    if size in PAPER_STEPS:
        i = PAPER_STEPS.index(size)
        return PAPER_STEPS[i + 1] if i + 1 < len(PAPER_STEPS) else None
    area = PAPER.get(size, PAPER["A4"])
    for s in PAPER_STEPS:
        if PAPER[s][0] * PAPER[s][1] > area[0] * area[1]:
            return s
    return None
