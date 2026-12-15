"""SPICE simulation with ngspice: deck preparation, raw-file parsing, summaries, plots."""

from __future__ import annotations

import bisect
import cmath
import fnmatch
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

from .. import errors

ANALYSES = ("op", "tran", "ac", "dc")
_DOT_ANALYSIS = re.compile(r"^\s*\.(op|tran|ac|dc|noise|tf|sens|pz|disto|sp|pss)\b", re.I)
_INCLUDE = re.compile(r"""^\s*\.(?:include|inc|lib)\s+(?:"([^"]+)"|'([^']+)'|(\S+))""", re.I)
_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)(e[+-]?\d+)?[a-z]*$", re.I)
_MEAS_OUT = re.compile(r"^\s*(\w+)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)", re.I)
_PROBE_I = re.compile(r"^(i|ic|ib|ie|id)\((\w+)\)$", re.I)
_PROBE_V = re.compile(r"^v\(([^,()]+)(?:,([^,()]+))?\)$", re.I)

# KiCad's simulator compatibility setting (model_mode in the project) as ngbehavior.
COMPAT = {2: "psa", 3: "lta", 4: "ltpsa", 5: "hsa"}

# The ngspice instance parameter that holds a device's current.
_CURRENT_PARAM = {"r": "i", "c": "i", "l": "i", "v": "i", "i": "current", "d": "id",
                  "b": "i", "e": "i", "f": "i", "g": "i", "h": "i", "j": "id", "m": "id"}
_BJT = {"i": "ic", "ic": "ic", "ib": "ib", "ie": "ie"}


def ngspice() -> str:
    exe = os.environ.get("KICAD_MCP_NGSPICE") or shutil.which("ngspice")
    if not exe:
        raise errors.KicadError(errors.CLI_MISSING, "ngspice not found",
                                hint="Install ngspice (the Nix package adds it) or set "
                                     "KICAD_MCP_NGSPICE")
    return exe


def spice_value(v: str | float | int, what: str) -> str:
    """A SPICE number from a float or a string like '10m' or '1Meg', checked so
    nothing else reaches the deck."""
    s = f"{v:g}" if isinstance(v, (int, float)) else str(v).strip()
    if not _NUMBER.match(s):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"{what}: {v!r} is not a SPICE number",
                                hint="Use a number or SPICE suffixes: 10m, 2.2u, 1k, 1Meg")
    return s


def suffix_warning(values: dict[str, Any]) -> list[str]:
    """SPICE reads 1M as milli; people usually mean mega."""
    out = []
    for name, v in values.items():
        if isinstance(v, str) and re.search(r"\dM$", v.strip()):
            out.append(f"{name}={v} means milli in SPICE; write {v.strip()[:-1]}Meg for mega")
    return out


@dataclass
class Deck:
    lines: list[str]
    analyses: list[str]
    dropped_control: int
    includes: list[Path]
    unmodelled: list[str]
    elements: dict[str, str]          # lower-case instance name -> as written
    subckts: set[str]                 # lower-case X instance names
    nets: dict[str, str]              # lower-case net -> as written
    has_meas: bool = False
    skipped: list[str] = field(default_factory=list)


def _ref(name: str, refs: set[str]) -> str:
    """KiCad prefixes X to a subcircuit instance whose reference starts otherwise."""
    if name not in refs and name[:1].upper() == "X" and name[1:] in refs:
        return name[1:]
    return name


def parse_deck(text: str, refs: set[str] | None = None, skip: list[str] | None = None) -> Deck:
    out: list[str] = []
    analyses: list[str] = []
    includes: list[Path] = []
    unmodelled: list[str] = []
    skipped: list[str] = []
    elements: dict[str, str] = {}
    nets: dict[str, str] = {}
    dropped = 0
    in_control = False
    last = "kept"
    has_meas = False
    lines = text.splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        low = s.lower()
        if in_control:
            if low.startswith(".endc"):
                in_control = False
            continue
        if low.startswith(".control"):
            in_control = True
            dropped += 1
            continue
        if s.startswith("+"):
            if last == "kept":
                out.append(line)
            elif last == "analysis":
                analyses[-1] += " " + s[1:].strip()
            continue
        last = "kept"
        if low == ".end":
            continue
        if _DOT_ANALYSIS.match(s):
            analyses.append(s)
            last = "analysis"
            continue
        if m := _INCLUDE.match(s):
            includes.append(Path(next(g for g in m.groups() if g)))
        if low.startswith((".meas", ".measure")):
            has_meas = True
        if i > 0 and s and s[0].isalpha():
            toks = s.split()
            name = toks[0]
            ref = _ref(name, refs or set())
            if skip and any(fnmatch.fnmatchcase(ref.upper(), g.upper()) for g in skip):
                skipped.append(ref)
                last = "skipped"
                continue
            if len(toks) == 2 and toks[1].lower() == f"__{name.lower()}":
                unmodelled.append(ref)
            elements[name.lower()] = name
            for t in toks[1:]:
                if "=" in t or "(" in t:
                    break
                nets.setdefault(t.lower(), t)
        out.append(line)
    subckts = {n for n in elements if n.startswith("x")}
    return Deck(out, analyses, dropped, includes, sorted(unmodelled), elements, subckts, nets,
                has_meas, sorted(skipped))


def unsafe_includes(includes: list[Path], depth: int = 0) -> list[str]:
    """Model files that would run commands: a .control block can call shell."""
    bad: list[str] = []
    for p in includes:
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        if re.search(r"^\s*\.control\b", text, re.I | re.M):
            bad.append(str(p))
        if depth < 4:
            nested = []
            for line in text.splitlines():
                if m := _INCLUDE.match(line):
                    q = Path(next(g for g in m.groups() if g))
                    nested.append(q if q.is_absolute() else p.parent / q)
            bad += unsafe_includes(nested, depth + 1)
    return bad


def probe_saves(probes: list[str], deck: Deck) -> tuple[list[str], dict[str, str]]:
    """`.save` targets for current probes and the vector name each probe reads."""
    saves: list[str] = []
    vectors: dict[str, str] = {}
    for p in probes:
        m = _PROBE_I.match(p.replace(" ", ""))
        if not m:
            continue
        kind, ref = m.group(1).lower(), m.group(2)
        name = deck.elements.get(ref.lower()) or deck.elements.get(f"x{ref.lower()}")
        if not name:
            raise errors.KicadError(errors.NOT_FOUND, f"{ref} is not in the simulation netlist",
                                    hint="Probe a reference of a simulated part, e.g. I(R1)")
        letter = name[0].lower()
        if letter == "x":
            raise errors.KicadError(
                errors.UNSUPPORTED, f"{ref} is a subcircuit; its current is not available",
                hint="Probe a net voltage, or put a 0 V source in series and probe I(Vn)")
        if letter == "q":
            param = _BJT.get(kind if kind != "id" else "i", "ic")
        else:
            param = _CURRENT_PARAM.get(letter)
        if not param:
            raise errors.KicadError(errors.UNSUPPORTED, f"no current probe for {name}")
        vec = f"@{name.lower()}[{param}]"
        saves.append(vec)
        vectors[p] = f"i({vec})"
    return saves, vectors


def control_command(analysis: str, start: str | None, stop: str | None, step: str | None,
                    source: str | None, per_decade: int, deck: Deck) -> str:
    if analysis == "op":
        return "op"
    if analysis == "tran":
        if stop is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "tran needs stop (the end time)")
        tstop = spice_value(stop, "stop")
        tstep = spice_value(step, "step") if step is not None else f"{_float(tstop) / 1000:g}"
        cmd = f"tran {tstep} {tstop}"
        if start is not None:
            cmd += f" {spice_value(start, 'start')}"
        return cmd
    if analysis == "ac":
        f0 = spice_value(start if start is not None else 1, "start")
        f1 = spice_value(stop if stop is not None else "1Meg", "stop")
        return f"ac dec {int(per_decade)} {f0} {f1}"
    if analysis == "dc":
        if not source or start is None or stop is None or step is None:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    "dc needs source, start, stop and step",
                                    hint="e.g. source='V1', start=0, stop=5, step=0.05")
        name = deck.elements.get(source.lower())
        if not name or name[0].lower() not in "vi":
            srcs = [n for n in deck.elements.values() if n[0].lower() in "vi"]
            raise errors.KicadError(errors.NOT_FOUND, f"no independent source {source}",
                                    hint=f"Sources in the netlist: {', '.join(srcs) or 'none'}")
        return (f"dc {name} {spice_value(start, 'start')} {spice_value(stop, 'stop')} "
                f"{spice_value(step, 'step')}")
    raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown analysis {analysis!r}",
                            hint="op, tran, ac or dc")


def directive(line: str, deck: Deck) -> tuple[str, str]:
    """('tran', 'tran 1u 10m') from a '.tran 1u 10m' directive. The directive comes from
    the project, so every word is checked before it reaches ngspice's control block."""
    words = line.strip().splitlines()[0].lstrip(".").split() if line.strip() else []
    kind = words[0].lower() if words else ""
    if kind not in ANALYSES:
        raise errors.KicadError(errors.UNSUPPORTED,
                                f"the project's analysis .{kind} is not supported here",
                                hint="Pass analysis=op, tran, ac or dc")
    for k, w in enumerate(words[1:], 1):
        ok = (_NUMBER.match(w) or w.lower() in ("uic", "dec", "oct", "lin")
              or (kind == "dc" and k == 1 and w.lower() in deck.elements))
        if not ok:
            raise errors.KicadError(errors.INVALID_ARGUMENT,
                                    f"cannot use the project's directive {line.strip()!r}",
                                    hint="Pass the analysis and its values as arguments")
    return kind, " ".join([kind] + words[1:])


def workbook(project_dir: Path, name: str) -> list[tuple[str, str, list[str]]]:
    """(analysis, directive, plotted signals) per tab of KiCad's simulator workbook."""
    if not name:
        return []
    try:
        wb = json.loads((project_dir / name).read_text())
    except (OSError, ValueError):
        return []
    tabs = []
    for tab in wb.get("tabs", []):
        cmds = [c for c in tab.get("commands", []) if _DOT_ANALYSIS.match(c or "")]
        sigs = [t.get("signal", "") for t in tab.get("traces", [])]
        tabs.append((str(tab.get("analysis", "")).lower(), cmds[0] if cmds else "", sigs))
    return tabs


def has_ac_source(deck: Deck) -> bool:
    return any(re.search(r"\bac\b|\bac=", ln, re.I) for ln in deck.lines
               if ln.strip()[:1].lower() in "vi")


def build(deck: Deck, command: str, saves: list[str], raw: str) -> str:
    body = list(deck.lines)
    body.append(".save all" + "".join(f" {s}" for s in saves))
    body += [".control", "set filetype=ascii", command, f"write {raw} all", ".endc", ".end"]
    return "\n".join(body) + "\n"


@dataclass
class RunResult:
    plots: list[Plot]
    measurements: dict[str, float]
    messages: list[str]


def _mirror(project_dir: Path, work: Path) -> None:
    """Models open data files (state tables, PWL sources) relative to the working
    folder, which KiCad sets to the project; links stand in for it so the project's
    own .spiceinit, a script that can run commands, is never read."""
    try:
        entries = list(project_dir.iterdir())
    except OSError:
        return
    for e in entries:
        if e.name.lower() in (".spiceinit", "spinit", "circuit.cir", "out.raw"):
            continue
        try:
            (work / e.name).symlink_to(e)
        except OSError:
            pass


def run(deck_text: str, compat: str | None, timeout: int, has_meas: bool,
        project_dir: Path | None = None) -> RunResult:
    exe = ngspice()
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-sim-") as tmp:
        work = Path(tmp)
        if project_dir:
            _mirror(project_dir, work)
        (work / "circuit.cir").write_text(deck_text)
        # Read before the netlist loads, so the compatibility mode applies to it.
        (work / ".spiceinit").write_text(f"set ngbehavior={compat}\n" if compat else "*\n")
        env = dict(os.environ, LC_ALL="C", LANG="C")
        try:
            proc = subprocess.run([exe, "-b", "circuit.cir"], cwd=work, env=env,
                                  capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise errors.KicadError(errors.TIMEOUT, f"ngspice ran longer than {timeout} s",
                                    hint="Shorten the analysis or use a larger step")
        output = proc.stdout + "\n" + proc.stderr
        raw = work / "out.raw"
        messages = _messages(output)
        if not raw.exists():
            raise errors.KicadError(errors.CLI_FAILED, "ngspice did not finish the analysis",
                                    hint="Fix the errors in ngspice_output (model files, "
                                         "values SPICE cannot read, unconnected nodes)",
                                    ngspice_output=messages or output.strip().splitlines()[-15:])
        plots = parse_raw(raw.read_text(errors="replace"))
    meas = {}
    if has_meas:
        for line in proc.stdout.splitlines():
            if m := _MEAS_OUT.match(line):
                meas[m.group(1).lower()] = float(m.group(2))
    return RunResult(plots, meas, messages)


def _messages(output: str) -> list[str]:
    keep = [ln.strip() for ln in output.splitlines()
            if re.search(r"\berror\b|\bwarning\b|singular|timestep too small|abort", ln, re.I)]
    seen: list[str] = []
    for ln in keep:
        if ln not in seen:
            seen.append(ln)
    return seen[:20]


@dataclass
class Plot:
    name: str
    complex: bool
    names: list[str]
    kinds: list[str]
    columns: list[list]


def parse_raw(text: str) -> list[Plot]:
    plots: list[Plot] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        head: dict[str, str] = {}
        while i < len(lines) and not lines[i].startswith("Variables:"):
            if ":" in lines[i]:
                k, v = lines[i].split(":", 1)
                head[k.strip().lower()] = v.strip()
            i += 1
        if i >= len(lines):
            break
        nvars = int(head.get("no. variables", "0"))
        npts = int(head.get("no. points", "0"))
        cplx = "complex" in head.get("flags", "")
        names, kinds = [], []
        for ln in lines[i + 1:i + 1 + nvars]:
            parts = ln.split()
            names.append(parts[1])
            kinds.append(parts[2] if len(parts) > 2 else "")
        i += 1 + nvars
        if i >= len(lines) or not lines[i].startswith("Values:"):
            raise errors.KicadError(errors.PARSE_FAILED, "ngspice raw file: no Values section")
        i += 1
        tokens: list[str] = []
        need = npts * (nvars + 1)
        while i < len(lines) and len(tokens) < need:
            tokens += lines[i].split()
            i += 1
        cols: list[list] = [[] for _ in range(nvars)]
        for p in range(npts):
            row = tokens[p * (nvars + 1) + 1:(p + 1) * (nvars + 1)]
            for k, tok in enumerate(row):
                if cplx:
                    re_, _, im = tok.partition(",")
                    cols[k].append(complex(float(re_), float(im or 0)))
                else:
                    cols[k].append(float(tok))
        plots.append(Plot(head.get("plotname", ""), cplx, names, kinds, cols))
    return plots


def _float(s: str) -> float:
    m = re.match(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)([a-z]*)$", s, re.I)
    if not m:
        return float("nan")
    mult = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "mil": 25.4e-6, "m": 1e-3, "u": 1e-6,
            "n": 1e-9, "p": 1e-12, "f": 1e-15}
    suf = m.group(2).lower()
    for k in ("meg", "mil", "t", "g", "k", "m", "u", "n", "p", "f"):
        if suf.startswith(k):
            return float(m.group(1)) * mult[k]
    return float(m.group(1))


# --- vectors --------------------------------------------------------------------

def inner(vec: str) -> str:
    m = re.match(r"^[vi]\((.*)\)$", vec, re.I)
    return m.group(1) if m else vec


def top_level(vec: str, deck: Deck) -> bool:
    name = inner(vec).lower()
    if name.startswith("@"):
        name = name[1:].split("[")[0]
    segs = set(name.split("."))
    return not (len(segs) > 1 and (segs & deck.subckts or "x" in {s[:1] for s in segs}))


def display(vec: str, deck: Deck) -> str:
    v = vec.lower()
    if v.startswith("v("):
        n = inner(vec)
        return f"V({deck.nets.get(n.lower(), n)})"
    if v.startswith("i(@"):
        m = re.match(r"i\(@([^\[]+)\[(\w+)\]\)", v)
        if m:
            name = deck.elements.get(m.group(1), m.group(1).upper())
            pre = {"ic": "Ic", "ib": "Ib", "ie": "Ie"}.get(m.group(2), "I")
            return f"{pre}({name})"
    if v.startswith("i("):
        n = inner(vec)
        return f"I({deck.elements.get(n.lower(), n.upper())})"
    return vec


def unit_of(vec: str) -> str:
    return "A" if vec.lower().startswith("i(") else "V"


def _sig(v: float) -> float:
    return float(f"{v:.6g}")


def resolve_probe(p: str, cols: dict[str, list], current_vectors: dict[str, str],
                  deck: Deck) -> tuple[str, str, list]:
    """(label, unit, values) of one probe."""
    if p in current_vectors:
        vec = current_vectors[p]
        if vec not in cols:
            raise errors.KicadError(errors.NOT_FOUND, f"ngspice gave no current for {p}")
        return display(vec, deck), "A", cols[vec]
    s = p.strip()
    m = _PROBE_V.match(s)
    a, b = (m.group(1), m.group(2)) if m else (s, None)
    va, vb = _volts(a, cols, deck), _volts(b, cols, deck) if b else None
    n = len(next(iter(cols.values())))
    xa = va if va is not None else [0.0] * n
    if b is None:
        label = f"V({deck.nets.get(a.strip().lower(), a.strip())})"
        return label, "V", xa
    xb = vb if vb is not None else [0.0] * n
    label = f"V({deck.nets.get(a.strip().lower(), a.strip())},{deck.nets.get(b.strip().lower(), b.strip())})"
    return label, "V", [x - y for x, y in zip(xa, xb)]


def resolve_saved(probes: list[str], cols: dict[str, list], current_vectors: dict[str, str],
                  deck: Deck) -> tuple[list[tuple[str, str, list]], list[str]]:
    """Signals from KiCad's workbook, which may name nets as they were before a
    rename or use expressions; those that don't resolve are returned apart."""
    found, missing = [], []
    for p in probes:
        tries = [p]
        if m := _PROBE_V.match(p.strip()):
            if not m.group(2) and not m.group(1).startswith("/"):
                tries.append(f"V(/{m.group(1)})")
        for t in tries:
            try:
                found.append(resolve_probe(t, cols, current_vectors, deck))
                break
            except errors.KicadError:
                continue
        else:
            missing.append(p)
    return found, missing


def _volts(name: str, cols: dict[str, list], deck: Deck) -> list | None:
    n = name.strip().lower()
    if n in ("0", "gnd"):
        return None
    if f"v({n})" in cols:
        return cols[f"v({n})"]
    nets = sorted(deck.nets.get(v[2:-1], v[2:-1]) for v in cols
                  if v.startswith("v(") and top_level(v, deck))
    close = [x for x in nets if n in x.lower()][:10] or nets[:15]
    raise errors.KicadError(errors.NOT_FOUND, f"no net {name} in the simulation",
                            hint=f"Nets: {', '.join(close)}")


def default_probes(cols: dict[str, list], deck: Deck, limit: int = 8) -> tuple[list[str], list[str]]:
    """Nets that change, named ones first (KiCad's Net-(...) names are autogenerated),
    and the rest; supply rails and other constant nets would only flatten the plot."""
    def varies(vals: list) -> bool:
        if not vals:
            return False
        if isinstance(vals[0], complex):
            return max(abs(v) for v in vals) > 1e-12
        return max(vals) - min(vals) > 1e-9 * max(1.0, max(abs(v) for v in vals))

    nets = [(deck.nets.get(v[2:-1], v[2:-1]), varies(c)) for v, c in cols.items()
            if v.startswith("v(") and top_level(v, deck)]
    nets.sort(key=lambda n: (not n[1], n[0].lower().startswith("net-"), n[0].lower()))
    shown = [n for n, v in nets if v][:limit] or [n for n, _ in nets][:limit]
    return shown, [n for n, _ in nets if n not in shown]


# --- summaries --------------------------------------------------------------------

def sample(xs: list[float], ys: list, n: int, log: bool) -> list[list]:
    if n <= 0 or not xs:
        return []
    lo, hi = xs[0], xs[-1]
    out = []
    for k in range(n):
        t = k / (n - 1) if n > 1 else 0
        x = (lo * (hi / lo) ** t) if log and lo > 0 else lo + (hi - lo) * t
        if abs(x) < 1e-9 * abs(hi - lo):
            x = 0.0
        out.append([_sig(x), _interp(xs, ys, x)])
    return out


def envelope(xs: list[float], ys: list[float], n: int) -> list[list[float]]:
    """[start, min, max] over n equal time windows: plain samples alias on
    periodic signals."""
    if n <= 0 or not xs:
        return []
    lo, hi = xs[0], xs[-1]
    width = (hi - lo) / n or 1.0
    out = []
    for k in range(n):
        a, b = lo + k * width, lo + (k + 1) * width
        i0 = bisect.bisect_left(xs, a)
        i1 = bisect.bisect_right(xs, b) if k < n - 1 else len(xs)
        seg = ys[i0:i1] or [_interp(xs, ys, (a + b) / 2)]
        out.append([_sig(a), _sig(min(seg)), _sig(max(seg))])
    return out


def _interp(xs: list[float], ys: list, x: float):
    j = bisect.bisect_left(xs, x)
    if j <= 0:
        y = ys[0]
    elif j >= len(xs):
        y = ys[-1]
    else:
        x0, x1 = xs[j - 1], xs[j]
        f = (x - x0) / (x1 - x0) if x1 != x0 else 0
        y = ys[j - 1] + (ys[j] - ys[j - 1]) * f
    return _sig(y) if not isinstance(y, complex) else y


def tran_stats(xs: list[float], ys: list[float]) -> dict[str, float]:
    i_min = min(range(len(ys)), key=ys.__getitem__)
    i_max = max(range(len(ys)), key=ys.__getitem__)
    span = xs[-1] - xs[0]
    if span > 0 and len(xs) > 1:
        area = sq = 0.0
        for k in range(1, len(xs)):
            dt = xs[k] - xs[k - 1]
            area += (ys[k] + ys[k - 1]) / 2 * dt
            sq += (ys[k] ** 2 + ys[k - 1] ** 2) / 2 * dt
        mean, rms = area / span, math.sqrt(sq / span)
    else:
        mean = sum(ys) / len(ys)
        rms = math.sqrt(sum(y * y for y in ys) / len(ys))
    return {"min": _sig(ys[i_min]), "t_min": _sig(xs[i_min]), "max": _sig(ys[i_max]),
            "t_max": _sig(xs[i_max]), "pk_pk": _sig(ys[i_max] - ys[i_min]),
            "mean": _sig(mean), "rms": _sig(rms), "final": _sig(ys[-1])}


def db(z: complex) -> float:
    return 20 * math.log10(abs(z)) if abs(z) > 0 else -400.0


def unwrap(zs: list[complex]) -> list[float]:
    out: list[float] = []
    off = 0.0
    for z in zs:
        p = math.degrees(cmath.phase(z))
        if out:
            d = p + off - out[-1]
            if d > 180:
                off -= 360
            elif d < -180:
                off += 360
        out.append(p + off)
    return out


def _crossings(xs: list[float], ys: list[float], level: float) -> list[float]:
    out = []
    for k in range(1, len(xs)):
        a, b = ys[k - 1] - level, ys[k] - level
        if a == 0:
            out.append(xs[k - 1])
        elif a * b < 0:
            f = a / (a - b)
            if xs[k - 1] > 0 and xs[k] > 0:
                out.append(xs[k - 1] * (xs[k] / xs[k - 1]) ** f)
            else:
                out.append(xs[k - 1] + (xs[k] - xs[k - 1]) * f)
    return [_sig(x) for x in out[:4]]


def ac_stats(fs: list[float], zs: list[complex]) -> dict[str, Any]:
    mags = [db(z) for z in zs]
    ph = unwrap(zs)
    k = max(range(len(mags)), key=mags.__getitem__)
    out: dict[str, Any] = {
        "start_db": _sig(mags[0]), "start_phase_deg": _sig(ph[0]),
        "end_db": _sig(mags[-1]), "end_phase_deg": _sig(ph[-1]),
        "peak_db": _sig(mags[k]), "peak_hz": _sig(fs[k]),
        "minus_3db_hz": _crossings(fs, mags, mags[k] - 3),
    }
    unity = _crossings(fs, mags, 0.0)
    if unity:
        out["unity_gain_hz"] = unity
        out["phase_at_unity_deg"] = [_sig(_interp(fs, ph, f)) for f in unity]
    return out


def dc_stats(xs: list[float], ys: list[float]) -> dict[str, float]:
    return {"at_start": _sig(ys[0]), "at_end": _sig(ys[-1]), "min": _sig(min(ys)),
            "max": _sig(max(ys))}


# --- plot ---------------------------------------------------------------------------

COLORS = ("#1f77b4", "#d62728", "#2ca02c", "#ff7f0e", "#9467bd", "#8c564b", "#e377c2",
          "#17becf", "#7f7f7f", "#bcbd22")
_PREFIX = ((1e12, "T"), (1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"),
           (1e-9, "n"), (1e-12, "p"), (1e-15, "f"))


def eng(v: float, unit: str = "") -> str:
    if v == 0 or not math.isfinite(v):
        return f"0{unit}" if v == 0 else str(v)
    for mult, p in _PREFIX:
        if abs(v) >= mult * 0.9995:
            return f"{v / mult:.3g}{p}{unit}"
    return f"{v:.3g}{unit}"


def _ticks(lo: float, hi: float, n: int = 6) -> list[float]:
    if hi <= lo:
        return [lo]
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    first = math.ceil(lo / step - 1e-9) * step
    out = []
    v = first
    while v <= hi + step * 1e-9:
        out.append(0.0 if abs(v) < step * 1e-9 else v)
        v += step
    return out


def _decimate(xs: list[float], ys: list[float], px: list[float], width: int) -> list[tuple]:
    if len(xs) <= 2 * width:
        return list(zip(px, ys))
    buckets: dict[int, list[tuple]] = {}
    for p, y in zip(px, ys):
        buckets.setdefault(int(p), []).append((p, y))
    pts: list[tuple] = []
    for _, b in sorted(buckets.items()):
        lo = min(b, key=lambda t: t[1])
        hi = max(b, key=lambda t: t[1])
        pts += sorted({lo, hi, b[0], b[-1]}, key=lambda t: t[0])
    return pts


def plot_svg(title: str, x_label: str, x_unit: str, log_x: bool,
             panels: list[dict[str, Any]], width: int = 1100) -> str:
    """panels: {label, unit, series: [(name, xs, ys)]}, stacked, sharing the x axis."""
    left, right, top, gap, ph = 80, 30, 40, 50, 300
    names = list(dict.fromkeys(s[0] for p in panels for s in p["series"]))
    legend_h = 18 * len(names)
    height = top + len(panels) * (ph + gap) + legend_h + 20
    w = width - left - right
    xs_all = [x for p in panels for s in p["series"] for x in s[1]]
    x0, x1 = min(xs_all), max(xs_all)
    if log_x and x0 <= 0:
        log_x = False

    def fx(x: float) -> float:
        if x1 == x0:
            return left
        if log_x:
            return left + w * (math.log10(x) - math.log10(x0)) / (math.log10(x1) - math.log10(x0))
        return left + w * (x - x0) / (x1 - x0)

    if log_x:
        xticks = [10.0 ** d for d in range(math.ceil(math.log10(x0) - 1e-9),
                                           math.floor(math.log10(x1) + 1e-9) + 1)]
    else:
        xticks = _ticks(x0, x1)
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}" font-family="sans-serif" font-size="13">',
           f'<rect width="{width}" height="{height}" fill="white"/>',
           f'<text x="{width / 2}" y="24" text-anchor="middle" font-size="16">{escape(title)}</text>']
    for pi, panel in enumerate(panels):
        ptop = top + pi * (ph + gap)
        ys_all = [y for s in panel["series"] for y in s[2] if math.isfinite(y)]
        y0, y1 = (min(ys_all), max(ys_all)) if ys_all else (0.0, 1.0)
        if y1 - y0 < 1e-15 * max(1.0, abs(y0)):
            y0, y1 = y0 - 1, y1 + 1
        pad = (y1 - y0) * 0.05
        y0, y1 = y0 - pad, y1 + pad

        def fy(y: float, y0=y0, y1=y1, ptop=ptop) -> float:
            return ptop + ph - ph * (y - y0) / (y1 - y0)

        svg.append(f'<rect x="{left}" y="{ptop}" width="{w}" height="{ph}" fill="none" stroke="#444"/>')
        for t in _ticks(y0, y1):
            y = fy(t)
            svg.append(f'<line x1="{left}" x2="{left + w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e4e4e4"/>')
            svg.append(f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{escape(eng(t, panel["unit"]))}</text>')
        for t in xticks:
            x = fx(t)
            svg.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{ptop}" y2="{ptop + ph}" stroke="#e4e4e4"/>')
            svg.append(f'<text x="{x:.1f}" y="{ptop + ph + 16}" text-anchor="middle">{escape(eng(t, x_unit))}</text>')
        svg.append(f'<text x="18" y="{ptop + ph / 2}" text-anchor="middle" '
                   f'transform="rotate(-90 18 {ptop + ph / 2})">{escape(panel["label"])}</text>')
        for name, xs, ys in panel["series"]:
            px = [fx(x) for x in xs]
            pts = _decimate(xs, ys, px, w)
            path = " ".join(f"{p:.1f},{fy(y):.1f}" for p, y in pts if math.isfinite(y))
            color = COLORS[names.index(name) % len(COLORS)]
            svg.append(f'<polyline fill="none" stroke="{color}" '
                       f'stroke-width="1.6" points="{path}"/>')
    ly = top + len(panels) * (ph + gap) - gap + 36
    svg.append(f'<text x="{left + w / 2}" y="{ly - 4}" text-anchor="middle">{escape(x_label)}</text>')
    for k, name in enumerate(names):
        y = ly + 14 + 18 * k
        svg.append(f'<line x1="{left}" x2="{left + 24}" y1="{y - 4}" y2="{y - 4}" '
                   f'stroke="{COLORS[k % len(COLORS)]}" stroke-width="3"/>')
        svg.append(f'<text x="{left + 32}" y="{y}">{escape(name)}</text>')
    svg.append("</svg>")
    return "\n".join(svg)
