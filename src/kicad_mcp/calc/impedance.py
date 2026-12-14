"""Transmission line impedance (quasi-static) and stackup → geometry.

All lengths in mm. Each model returns (z0, eeff); differential models return the
differential impedance as z0.
"""

from __future__ import annotations

import math
from typing import Any

from . import C0, ETA0, bad, positive, result, sig, solve_decreasing


def ellip_k(k: float) -> float:
    """Complete elliptic integral of the first kind K(k), modulus k, via the AGM."""
    a, b = 1.0, math.sqrt(1 - k * k)
    while abs(a - b) > 1e-15 * a:
        a, b = (a + b) / 2, math.sqrt(a * b)
    return math.pi / (2 * a)


def k_ratio(k: float) -> float:
    """K(k)/K(k'), k' = √(1 − k²)."""
    return ellip_k(k) / ellip_k(math.sqrt(1 - k * k))


# --- microstrip: Hammerstad & Jensen (1980) with Wheeler's thickness correction ---

def _ms_z01(u: float) -> float:
    f = 6 + (2 * math.pi - 6) * math.exp(-((30.666 / u) ** 0.7528))
    return ETA0 / (2 * math.pi) * math.log(f / u + math.sqrt(1 + 4 / u ** 2))


def _ms_eeff(u: float, er: float) -> float:
    a = (1 + math.log((u ** 4 + (u / 52) ** 2) / (u ** 4 + 0.432)) / 49
         + math.log(1 + (u / 18.1) ** 3) / 18.7)
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    return (er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b)


def microstrip(w: float, h: float, er: float, t: float = 0.0) -> tuple[float, float]:
    u = w / h
    u1 = ur = u
    if t > 0:
        tn = t / h
        coth = 1 / math.tanh(math.sqrt(6.517 * u))
        du1 = tn / math.pi * math.log(1 + 4 * math.e / (tn * coth ** 2))
        u1 = u + du1
        ur = u + du1 * (1 + 1 / math.cosh(math.sqrt(er - 1))) / 2
    eeff = _ms_eeff(ur, er) * (_ms_z01(u1) / _ms_z01(ur)) ** 2
    return _ms_z01(ur) / math.sqrt(_ms_eeff(ur, er)), eeff


def embedded_microstrip(w: float, h: float, er: float, t: float, cover: float) -> tuple[float, float]:
    """Microstrip under ``cover`` mm of the same dielectric (above the trace)."""
    z, eeff = microstrip(w, h, er, t)
    blend = math.exp(-2 * cover / h)
    eeff_b = eeff * blend + er * (1 - blend)
    return z * math.sqrt(eeff / eeff_b), eeff_b


# --- stripline: Wheeler (1978), thickness included; b = plane-to-plane spacing ---

def stripline(w: float, b: float, er: float, t: float = 0.0) -> tuple[float, float]:
    if t >= b:
        raise bad("trace thickness must be below the plane spacing")
    wp = w
    if t > 0:
        x = t / b
        n = 2 / (1 + 2 * x / (3 * (1 - x)))
        dw = (x / (math.pi * (1 - x))) * (
            1 - 0.5 * math.log((x / (2 - x)) ** 2 + (0.0796 * x / (w / b + 1.1 * x)) ** n))
        wp = w + dw * (b - t)
    m = (b - t) / wp
    z = ETA0 / (4 * math.pi * math.sqrt(er)) * math.log(
        1 + 4 * m / math.pi * (8 * m / math.pi + math.sqrt((8 * m / math.pi) ** 2 + 6.27)))
    return z, er


def stripline_cohn(w: float, b: float, er: float) -> float:
    """Exact zero-thickness stripline (Cohn, conformal mapping)."""
    k = 1 / math.cosh(math.pi * w / (2 * b))
    return ETA0 / (4 * math.sqrt(er)) * k_ratio(k)


def asym_stripline(w: float, h1: float, h2: float, er: float, t: float = 0.0) -> tuple[float, float]:
    """Off-centre stripline, h1 and h2 from the trace to each plane: the parallel
    combination of the two symmetric striplines the trace sits at the centre of."""
    z1, _ = stripline(w, 2 * h1 + t, er, t)
    z2, _ = stripline(w, 2 * h2 + t, er, t)
    return 2 * z1 * z2 / (z1 + z2), er


# --- coplanar waveguide (conformal mapping, zero thickness) ---

def cpw(w: float, s: float, h: float, er: float) -> tuple[float, float]:
    k0 = w / (w + 2 * s)
    k1 = math.sinh(math.pi * w / (4 * h)) / math.sinh(math.pi * (w + 2 * s) / (4 * h))
    eeff = 1 + (er - 1) / 2 * k_ratio(k1) / k_ratio(k0)
    return 30 * math.pi / math.sqrt(eeff) / k_ratio(k0), eeff


def gcpw(w: float, s: float, h: float, er: float) -> tuple[float, float]:
    """Coplanar waveguide with a ground plane under it."""
    k0 = w / (w + 2 * s)
    k3 = math.tanh(math.pi * w / (4 * h)) / math.tanh(math.pi * (w + 2 * s) / (4 * h))
    q = k_ratio(k3) / k_ratio(k0)
    eeff = (1 + er * q) / (1 + q)
    return 60 * math.pi / math.sqrt(eeff) / (k_ratio(k0) + k_ratio(k3)), eeff


# --- differential pairs (edge coupled; empirical, ±5–10%) ---

def diff_microstrip(w: float, s: float, h: float, er: float, t: float = 0.0) -> tuple[float, float]:
    z, eeff = microstrip(w, h, er, t)
    return 2 * z * (1 - 0.48 * math.exp(-0.96 * s / h)), eeff


def diff_stripline(w: float, s: float, h1: float, h2: float, er: float,
                   t: float = 0.0) -> tuple[float, float]:
    z, _ = asym_stripline(w, h1, h2, er, t)
    b = h1 + h2 + t
    return 2 * z * (1 - 0.347 * math.exp(-2.9 * s / b)), er


# --- cables ---

def coax(d_inner: float, d_outer: float, er: float) -> tuple[float, float]:
    if d_outer <= d_inner:
        raise bad("outer diameter must exceed inner diameter")
    return ETA0 / (2 * math.pi * math.sqrt(er)) * math.log(d_outer / d_inner), er


def twisted_pair(d_wire: float, spacing: float, er: float = 1.0,
                 twists_per_m: float = 0.0) -> tuple[float, float]:
    """``spacing`` is centre to centre (two insulation radii for touching wires)."""
    if spacing <= d_wire:
        raise bad("spacing (centre to centre) must exceed the wire diameter")
    theta = math.degrees(math.atan(twists_per_m * math.pi * spacing * 1e-3))
    q = 0.25 + 0.0004 * theta ** 2
    eeff = 1 + q * (er - 1)
    return ETA0 / (math.pi * math.sqrt(eeff)) * math.acosh(spacing / d_wire), eeff


MODELS: dict[str, dict[str, Any]] = {
    "microstrip": {"needs": ("w", "h"), "fn": lambda g: microstrip(g["w"], g["h"], g["er"], g["t"]),
                   "formula": "Hammerstad-Jensen microstrip, Wheeler thickness correction",
                   "range": "0.01 ≤ w/h ≤ 100, εr ≤ 128; ~1% vs. field solvers"},
    "embedded_microstrip": {
        "needs": ("w", "h", "cover"),
        "fn": lambda g: embedded_microstrip(g["w"], g["h"], g["er"], g["t"], g["cover"]),
        "formula": "Hammerstad-Jensen microstrip; εeff' = εeff·e^(−2c/h) + εr·(1 − e^(−2c/h))",
        "range": "approximation, ±5%"},
    "stripline": {"needs": ("w", "h1", "h2"),
                  "fn": lambda g: asym_stripline(g["w"], g["h1"], g["h2"], g["er"], g["t"]),
                  "formula": "Wheeler stripline (with thickness); off-centre as the parallel "
                             "combination of two centred striplines",
                  "range": "~1% centred, ±3% off-centre"},
    "cpw": {"needs": ("w", "s", "h"), "fn": lambda g: cpw(g["w"], g["s"], g["h"], g["er"]),
            "formula": "coplanar waveguide, conformal mapping (finite substrate)",
            "range": "zero thickness: real traces read a few % lower"},
    "gcpw": {"needs": ("w", "s", "h"), "fn": lambda g: gcpw(g["w"], g["s"], g["h"], g["er"]),
             "formula": "grounded coplanar waveguide, conformal mapping",
             "range": "zero thickness; assumes ground stitching vias along the line"},
    "diff_microstrip": {
        "needs": ("w", "s", "h"),
        "fn": lambda g: diff_microstrip(g["w"], g["s"], g["h"], g["er"], g["t"]),
        "formula": "Zdiff = 2·Z0·(1 − 0.48·e^(−0.96·s/h)), Z0 Hammerstad-Jensen",
        "range": "empirical, ±5–10%; check critical pairs with a field solver"},
    "diff_stripline": {
        "needs": ("w", "s", "h1", "h2"),
        "fn": lambda g: diff_stripline(g["w"], g["s"], g["h1"], g["h2"], g["er"], g["t"]),
        "formula": "Zdiff = 2·Z0·(1 − 0.347·e^(−2.9·s/b)), b = plane spacing",
        "range": "empirical, ±5–10%"},
    "coax": {"needs": ("d_inner", "d_outer"),
             "fn": lambda g: coax(g["d_inner"], g["d_outer"], g["er"]),
             "formula": "Z0 = η0/(2π√εr)·ln(D/d)", "range": "exact (TEM)"},
    "twisted_pair": {"needs": ("d_inner", "spacing"),
                     "fn": lambda g: twisted_pair(g["d_inner"], g["spacing"], g["er"],
                                                  g.get("twists_per_m") or 0.0),
                     "formula": "Z0 = η0/(π√εeff)·acosh(D/d), εeff = 1 + q·(εr − 1)",
                     "range": "approximation"},
}


def impedance(kind: str, geometry: dict[str, float | None]) -> dict[str, Any]:
    """Z0 (or Zdiff) for ``kind`` with lengths in mm. A symmetric stripline may give
    only h1 (h2 = h1). With ``target`` in geometry and w missing, solves for w."""
    if kind not in MODELS:
        raise bad(f"unknown line type {kind!r}", hint=", ".join(MODELS))
    model = MODELS[kind]
    g = {k: v for k, v in geometry.items() if v is not None}
    g.setdefault("t", 0.0)
    g.setdefault("er", 4.5)
    if "h1" in model["needs"] and "h2" not in g and "h1" in g:
        g["h2"] = g["h1"]
    target = g.pop("target", None)
    solve = target is not None and "w" not in g and "w" in model["needs"]
    missing = [k for k in model["needs"] if k not in g and not (solve and k == "w")]
    if missing:
        raise bad(f"{kind} needs {', '.join(missing)}")
    positive(**{k: g[k] for k in model["needs"] if k in g}, er=g["er"])
    warnings = []
    if solve:
        positive(target=target)
        scale = g.get("h") or g.get("h1") or 1.0
        g["w"] = solve_decreasing(lambda w: model["fn"]({**g, "w": w})[0], target,
                                  scale * 1e-3, scale * 50)
    elif target is not None:
        warnings.append("target ignored: w was given")
    z, eeff = model["fn"](g)
    if kind == "microstrip" and not 0.01 <= g["w"] / g["h"] <= 100:
        warnings.append("w/h outside 0.01–100: Hammerstad-Jensen not fitted there")
    if kind.startswith("diff") and g["s"] < g["w"] / 2:
        warnings.append("tightly coupled (s < w/2): the empirical diff formula is weakest here")
    delay_ps_mm = math.sqrt(eeff) / C0 * 1e9
    values: dict[str, Any] = {}
    if solve:
        values["w_mm"] = g["w"]
    values |= {("zdiff_ohm" if kind.startswith("diff") else "z0_ohm"): z,
               "eeff": eeff, "delay_ps_per_mm": delay_ps_mm,
               "velocity_factor": 1 / math.sqrt(eeff)}
    used = {k: sig(g[k]) for k in (*model["needs"], "er", "t") if k in g}
    return result(model["formula"], assumptions=[
        "quasi-static (no dispersion); fine below a few GHz for typical PCBs",
        f"validity: {model['range']}"], warnings=warnings, geometry_mm=used, **values)


def geometry_from_stackup(stackup: list[dict[str, Any]], layer: str) -> dict[str, Any]:
    """h / h1, h2, εr and t for a copper layer, treating neighbouring copper layers
    as reference planes. εr is the thickness-weighted mean of the dielectrics."""
    names = [e["name"] for e in stackup]
    if layer not in names:
        raise bad(f"layer {layer!r} not in the stackup",
                  hint="copper layers: " + ", ".join(e["name"] for e in stackup
                                                       if e.get("type") == "copper"))
    i = names.index(layer)
    if stackup[i].get("type") != "copper":
        raise bad(f"{layer} is not a copper layer")

    def side(step: int) -> tuple[float, float] | None:
        h = er_h = 0.0
        j = i + step
        while 0 <= j < len(stackup):
            e = stackup[j]
            if e.get("type") == "copper":
                return h, er_h / h if h else 1.0
            if e.get("type") in ("core", "prepreg", "dielectric") or e["name"].startswith("dielectric"):
                th = e.get("thickness_mm") or 0.0
                h += th
                er_h += th * (e.get("epsilon_r") or 4.5)
            j += step
        return None

    up, down = side(-1), side(1)
    t = stackup[i].get("thickness_mm") or 0.035
    t = sig(t)
    if up and down:
        er = (up[0] * up[1] + down[0] * down[1]) / (up[0] + down[0])
        return {"kind": "stripline", "h1": sig(up[0]), "h2": sig(down[0]), "er": sig(er), "t": t}
    ref = up or down
    if not ref:
        raise bad("the stackup has no other copper layer to reference")
    return {"kind": "microstrip", "h": sig(ref[0]), "er": sig(ref[1]), "t": t}
