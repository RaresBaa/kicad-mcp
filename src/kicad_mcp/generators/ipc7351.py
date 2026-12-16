"""IPC-7351B land patterns: pad size and position from component tolerances.

    Zmax = Lmin + 2·Jt + √(CL² + F² + P²)        outer pad edge to edge
    Gmin = Smax' − 2·Jh − √(CS'² + F² + P²)       inner pad edge to edge
    Xmax = Wmin + 2·Js + √(CW² + F² + P²)         pad width

L is the terminal span (toe to toe), T the terminal length, W the terminal width,
S = L − 2T the inner span. S's tolerance is taken as the RMS of its parts,
CS' = √(CL² + 2·CT²), and Smax' = Smax − (CS − CS')/2. F (fabrication) and P
(placement) are 0.1 and 0.05 mm. Results are rounded to the family's round-off,
as KiCad's library generator does.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

F_TOL = 0.1
P_TOL = 0.05

DENSITIES = ("most", "nominal", "least")

# Fillet goals (toe, heel, side, courtyard excess) per density, and the round-off.
FILLETS: dict[str, dict] = {
    "chip_small": {"round": 0.02, "most": (0.3, 0, 0.05, 0.2),
                   "nominal": (0.2, 0, 0, 0.15), "least": (0.1, 0, -0.05, 0.1)},
    "chip": {"round": 0.05, "most": (0.55, 0, 0.05, 0.5),
             "nominal": (0.35, 0, 0, 0.25), "least": (0.15, 0, -0.05, 0.1)},
    # Inward L-leads under a molded body (tantalum, SOD, SMA): IPC-7352's goals, which
    # KiCad's stock tantalum footprints use.
    "molded": {"round": 0.01, "most": (0.55, 0.1, 0.05, 0.5),
               "nominal": (0.35, 0, 0.03, 0.25), "least": (0.15, 0, 0.01, 0.1)},
    # Cylindrical end caps (MELF), IPC-7351B.
    "melf": {"round": 0.05, "most": (0.6, 0.2, 0.1, 0.5),
             "nominal": (0.4, 0.1, 0.05, 0.25), "least": (0.2, 0.02, 0.01, 0.1)},
    "gullwing": {"round": 0.05, "most": (0.55, 0.45, 0.05, 0.5),
                 "nominal": (0.35, 0.35, 0.03, 0.25), "least": (0.15, 0.25, 0.01, 0.1)},
    "gullwing_fine": {"round": 0.05, "most": (0.55, 0.45, 0.01, 0.5),
                      "nominal": (0.35, 0.35, -0.02, 0.25), "least": (0.15, 0.25, -0.04, 0.1)},
    "jlead": {"round": 0.05, "most": (0.1, 0.55, 0.05, 0.5),
              "nominal": (0.0, 0.35, 0.03, 0.25), "least": (-0.1, 0.15, 0.01, 0.1)},
    "no_lead": {"round": 0.05, "most": (0.4, 0, -0.04, 0.5),
                "nominal": (0.3, 0, -0.04, 0.25), "least": (0.2, 0, -0.04, 0.1)},
}

SOURCE = ("IPC-7351B land pattern equations; fillet goals as in KiCad's library "
          "generator (ipc_7351b.yaml; molded bodies from IPC-7352); F=0.1 mm, P=0.05 mm")


def tol(v: float | list[float] | tuple[float, ...], default: float = 0.0) -> tuple[float, float]:
    """(min, max) from a number (± default), [nominal, ±tol] given as [min, max], or
    [min, max]."""
    if isinstance(v, (int, float)):
        return (v - default, v + default)
    if len(v) == 1:
        return (v[0] - default, v[0] + default)
    lo, hi = float(v[0]), float(v[1])
    return (min(lo, hi), max(lo, hi))


def rnd(v: float, step: float) -> float:
    return round(round(v / step) * step, 4)


def ceil_to(v: float, step: float) -> float:
    return round(math.ceil(v / step - 1e-9) * step, 4)


@dataclass
class Land:
    """A row of pads facing each other: Z, G, X and the resulting pad."""
    z: float
    g: float
    x: float
    family: str
    density: str
    courtyard: float

    @property
    def pad_length(self) -> float:
        return round((self.z - self.g) / 2, 4)

    @property
    def center(self) -> float:
        """Pad centre distance from the package centre."""
        return round((self.z + self.g) / 4, 4)

    def report(self) -> dict:
        return {"Z": self.z, "G": self.g, "X": self.x, "pad": [self.pad_length, self.x],
                "pad_center": self.center, "family": self.family, "density": self.density}


def land(span: tuple[float, float], terminal: tuple[float, float],
         width: tuple[float, float], family: str, density: str = "nominal") -> Land:
    """Pads for terminals spanning ``span`` (toe to toe) with length ``terminal`` and
    width ``width``, each (min, max) in mm."""
    if family not in FILLETS:
        raise ValueError(f"unknown family {family!r}")
    if density not in DENSITIES:
        raise ValueError(f"density must be one of {', '.join(DENSITIES)}")
    spec = FILLETS[family]
    jt, jh, js, cy = spec[density]
    step = spec["round"]
    l_min, l_max = span
    t_min, t_max = terminal
    w_min, w_max = width
    cl, ct, cw = l_max - l_min, t_max - t_min, w_max - w_min
    s_min, s_max = l_min - 2 * t_max, l_max - 2 * t_min
    cs = s_max - s_min
    cs_rms = math.sqrt(cl ** 2 + 2 * ct ** 2)
    s_max_rms = s_max - (cs - cs_rms) / 2
    ft = F_TOL ** 2 + P_TOL ** 2
    z = l_min + 2 * jt + math.sqrt(cl ** 2 + ft)
    g = s_max_rms - 2 * jh - math.sqrt(cs_rms ** 2 + ft)
    x = w_min + 2 * js + math.sqrt(cw ** 2 + ft)
    z, g, x = rnd(z, step), max(rnd(g, step), 0.0), rnd(x, step)
    if g >= z:
        raise ValueError("terminal dimensions leave no room for a pad (G ≥ Z)")
    return Land(z, g, x, family, density, cy)


def courtyard_excess(family: str, density: str) -> float:
    return FILLETS[family][density][3]
