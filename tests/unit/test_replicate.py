import pytest

from kicad_mcp.errors import KicadError
from kicad_mcp.services import replicate
from kicad_mcp.services.replicate import Part, Xf


def part(ref, path, sheet, at=(0, 0), deg=0.0, pads=(), file="ch.kicad_sch"):
    return Part(ref=ref, path=tuple(path), sheet=sheet, sheet_file=file, at=at, deg=deg,
                bottom=False, locked=False, pads=list(pads))


PARTS = [
    part("R1", ["a", "r"], "/CH1/", (10, 10), pads=[("1", "/CH1/IN"), ("2", "GND")]),
    part("U1", ["a", "u"], "/CH1/", (20, 10), pads=[("1", "/CH1/IN"), ("2", "OUT"), ("3", "x")]),
    part("C1", ["a", "c"], "/CH1/", (30, 10), pads=[("1", "x")]),
    part("R2", ["b", "r"], "/CH2/", (10, 50), pads=[("1", "/CH2/IN"), ("2", "GND")]),
    part("U2", ["b", "u"], "/CH2/", (20, 50), pads=[("1", "/CH2/IN"), ("2", "OUT"), ("3", "y")]),
    part("R9", ["b", "extra"], "/CH2/", (0, 0)),
    part("R3", ["c", "r"], "/CH3/", pads=[("1", "/CH3/IN"), ("2", "GND")]),
    part("J1", ["j"], "/", file="top.kicad_sch"),
]


def test_sheet_names_and_targets():
    sheets = {p.sheet for p in PARTS}
    assert replicate.canonical("CH1", sheets) == "/CH1/"
    assert replicate.canonical("/CH2/", sheets) == "/CH2/"
    with pytest.raises(KicadError):
        replicate.canonical("CH9", sheets)
    assert replicate.default_targets(PARTS, "/CH1/") == ["/CH2/", "/CH3/"]
    assert replicate.prefix(PARTS, "/CH2/") == ("b",)


def test_match_pairs_and_nets():
    cp = replicate.match(PARTS, "/CH1/", "/CH2/")
    assert [(s.ref, t.ref) for s, t in cp.pairs] == [("R1", "R2"), ("U1", "U2")]
    assert cp.missing == ["C1"] and cp.unmatched == ["R9"]
    assert cp.nets == {"/CH1/IN": "/CH2/IN", "GND": "GND", "OUT": "OUT", "x": "y"}
    assert replicate.pick_anchor(cp.pairs, None)[0].ref == "U1"
    assert replicate.pick_anchor(cp.pairs, "R1")[1].ref == "R2"


def test_conflicting_net_images():
    parts = [part("A1", ["a", "1"], "/A/", pads=[("1", "n"), ("2", "n")]),
             part("B1", ["b", "1"], "/B/", pads=[("1", "p"), ("2", "q")])]
    cp = replicate.match(parts, "/A/", "/B/")
    assert cp.conflicts == {"n": ["p", "q"]} and "n" not in cp.nets


def test_transform_turns_like_kicad():
    xf = Xf((0, 0), (100, 100), 90)
    # A point right of the anchor ends up above it after a 90 degree turn (y down).
    assert xf.pt((10, 0)) == (100, 90)
    assert xf.angle(270) == 0 and xf.angle(100) == -170


def test_placement_modes():
    rows = replicate.placement(3, (0, 0), [], (10, 20), 2, None)
    assert [x.to for x in rows] == [(10, 0), (0, 20), (10, 20)]
    keep = replicate.placement(1, (0, 0), [((5, 5), 90.0, 0.0)], None, None, None)
    assert keep[0].to == (5, 5) and keep[0].deg == 90
    with pytest.raises(KicadError):
        replicate.placement(2, (0, 0), [], None, None, [(1, 1)])


def test_inside_polygon():
    sq = replicate.box(0, 0, 10, 10)
    assert replicate.inside((5, 5), sq) and not replicate.inside((15, 5), sq)
    ell = [(0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10)]
    assert replicate.inside((2, 8), ell) and not replicate.inside((8, 8), ell)
