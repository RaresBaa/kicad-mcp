"""IEC 60063 preferred values, nearest-value lookup, colour codes and dividers."""

from __future__ import annotations

import math
from typing import Any

from . import bad, positive, result

E24 = (1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
       3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1)
# E192 is 10^(i/192) to three digits, except 9.20 where the formula gives 9.19.
E192 = tuple(9.20 if i == 185 else round(10 ** (i / 192), 2) for i in range(192))
SERIES = {
    "E3": E24[::8], "E6": E24[::4], "E12": E24[::2], "E24": E24,
    "E48": E192[::4], "E96": E192[::2], "E192": E192,
}
TOLERANCE = {"E3": 40, "E6": 20, "E12": 10, "E24": 5, "E48": 2, "E96": 1, "E192": 0.5}
COLOURS = ("black", "brown", "red", "orange", "yellow", "green", "blue", "violet",
           "grey", "white")
TOL_COLOUR = {20: "none", 10: "silver", 5: "gold", 2: "red", 1: "brown", 0.5: "green",
              0.25: "blue", 0.1: "violet"}
MULT_COLOUR = {-2: "silver", -1: "gold"}


def _series(name: str) -> tuple[float, ...]:
    s = SERIES.get(name.upper())
    if s is None:
        raise bad(f"unknown series {name!r}", hint=", ".join(SERIES))
    return s


def values_between(series: str, lo: float, hi: float) -> list[float]:
    out = []
    for dec in range(math.floor(math.log10(lo)) - 1, math.ceil(math.log10(hi)) + 1):
        for m in _series(series):
            v = float(f"{m * 10.0 ** dec:.6g}")
            if lo * (1 - 1e-9) <= v <= hi * (1 + 1e-9):
                out.append(v)
    return out


def neighbours(value: float, series: str) -> tuple[float, float]:
    vals = values_between(series, value / 10.1, value * 10.1)
    below = max(v for v in vals if v <= value * (1 + 1e-9))
    above = min(v for v in vals if v >= value * (1 - 1e-9))
    return below, above


def eng(value: float, unit: str = "") -> str:
    """4700 -> '4.7k', 1e-7 -> '100n'."""
    if value == 0:
        return f"0{unit}"
    prefixes = {-12: "p", -9: "n", -6: "µ", -3: "m", 0: "", 3: "k", 6: "M", 9: "G"}
    exp = max(-12, min(9, 3 * math.floor(math.log10(abs(value)) / 3)))
    return f"{value / 10 ** exp:.4g}{prefixes[exp]}{unit}"


def colour_bands(value: float, tolerance: float | None = None) -> dict[str, Any]:
    """Resistor bands: 4 bands if two digits are exact, otherwise 5."""
    positive(value=value)
    exp = math.floor(math.log10(value) + 1e-9)
    for digits in (2, 3):
        mant = round(value / 10 ** (exp - digits + 1))
        if abs(mant * 10 ** (exp - digits + 1) - value) <= value * 1e-6:
            break
    else:
        raise bad(f"{value:g} needs more than three significant digits")
    mult = exp - digits + 1
    if mult < -2 or mult > 9:
        raise bad(f"{value:g} Ω cannot be colour coded")
    tol = tolerance if tolerance is not None else (5 if digits == 2 else 1)
    if tol not in TOL_COLOUR:
        raise bad(f"no colour for ±{tol}%", hint=", ".join(map(str, TOL_COLOUR)))
    bands = [COLOURS[int(d)] for d in str(mant).zfill(digits)]
    bands.append(MULT_COLOUR.get(mult) or COLOURS[mult])
    if TOL_COLOUR[tol] != "none":
        bands.append(TOL_COLOUR[tol])
    return {"bands": bands, "tolerance_pct": tol}


def decode_bands(bands: list[str]) -> dict[str, Any]:
    b = [x.strip().lower().replace("gray", "grey") for x in bands]
    tol_by_colour = {v: k for k, v in TOL_COLOUR.items()}
    if len(b) == 3:
        b.append("none")
    if len(b) not in (4, 5, 6):
        raise bad("give 3 to 6 colour bands")
    n_digits = 2 if len(b) == 4 else 3
    try:
        digits = "".join(str(COLOURS.index(c)) for c in b[:n_digits])
        mult_colour = b[n_digits]
        mult = {v: k for k, v in MULT_COLOUR.items()}.get(mult_colour)
        if mult is None:
            mult = COLOURS.index(mult_colour)
        tol = tol_by_colour[b[n_digits + 1]]
    except (ValueError, KeyError) as e:
        raise bad(f"unknown colour in {bands}", hint=", ".join(COLOURS)) from e
    value = float(f"{int(digits) * 10.0 ** mult:.6g}")
    out = {"value_ohm": value, "value": eng(value, "Ω"), "tolerance_pct": tol}
    if len(b) == 6:
        out["tempco_band"] = b[5]
    return out


def nearest(value: float, series: str = "E24") -> dict[str, Any]:
    positive(value=value)
    below, above = neighbours(value, series)
    best = below if value / below <= above / value else above
    return result(
        f"IEC 60063 {series.upper()} (±{TOLERANCE[series.upper()]}% series)",
        value=value, nearest=best, nearest_error_pct=(best / value - 1) * 100,
        below=below, above=above, label=eng(best))


def divider(series: str = "E96", ratio: float | None = None, vout: float | None = None,
            vref: float | None = None, vin: float | None = None,
            r_min: float = 1e3, r_max: float = 1e6, count: int = 5) -> dict[str, Any]:
    """Best resistor pairs for a ratio. Feedback (vout, vref): vout = vref·(1 + Rtop/Rbottom).
    Divider (vin, vout) or ratio: vout/vin = Rbottom/(Rtop + Rbottom)."""
    if ratio is None:
        if vout is not None and vref is not None:
            positive(vout=vout, vref=vref)
            if vout <= vref:
                raise bad("vout must exceed vref for a feedback divider")
            ratio = vref / vout
        elif vout is not None and vin is not None:
            positive(vout=vout, vin=vin)
            ratio = vout / vin
        else:
            raise bad("give ratio, vout + vref (feedback) or vin + vout (divider)")
    if not 0 < ratio < 1:
        raise bad("ratio Rbottom/(Rtop + Rbottom) must be between 0 and 1")
    positive(r_min=r_min, r_max=r_max)
    vals = values_between(series, r_min, r_max)
    if len(vals) > 1000:
        raise bad("range too wide", hint="narrow r_min…r_max to at most ~3 decades")
    pairs = []
    for top in vals:
        for bottom in vals:
            got = bottom / (top + bottom)
            pairs.append((abs(got / ratio - 1), top + bottom, top, bottom, got))
    pairs.sort()
    rows, seen = [], set()
    for err, _, top, bottom, got in pairs:
        if len(rows) >= max(1, count):
            break
        if round(got, 9) in seen:  # same ratio one decade up or down
            continue
        seen.add(round(got, 9))
        row = {"r_top": top, "r_bottom": bottom, "label": f"{eng(top)} / {eng(bottom)}",
               "ratio": round(got, 6), "error_pct": round((got / ratio - 1) * 100, 4)}
        if vref is not None:
            row["vout"] = round(vref / got, 5)
        elif vin is not None:
            row["vout"] = round(vin * got, 5)
        rows.append(row)
    return result(
        "ratio = Rbottom/(Rtop + Rbottom); feedback vout = vref/ratio",
        assumptions=[f"{series.upper()} values from {eng(r_min)} to {eng(r_max)}",
                     "ignores the feedback pin's bias current and resistor tolerance"],
        target_ratio=ratio, pairs=rows)
