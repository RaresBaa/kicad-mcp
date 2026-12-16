"""IPC-7351B land math, footprint generators, pin tables and symbol layout."""

import pytest

from kicad_mcp.backends import sexpr
from kicad_mcp.generators import footprints as g
from kicad_mcp.generators import symbols as s
from kicad_mcp.generators.ipc7351 import land


# KiCad's stock pads for these bodies (Resistor_SMD, Package_SO), which its generator
# derives with the same equations.
@pytest.mark.parametrize("L,W,T,family,pad,center", [
    ((1.0, 1.1), (0.48, 0.6), (0.1, 0.3), "chip_small", [0.54, 0.64], 0.51),
    ((1.5, 1.7), (0.7, 0.95), (0.15, 0.4), "chip", [0.8, 0.95], 0.825),
    ((1.85, 2.15), (1.1, 1.4), (0.15, 0.65), "chip", [1.025, 1.4], 0.9125),
    ((3.05, 3.35), (1.45, 1.75), (0.25, 0.75), "chip", [1.125, 1.75], 1.4625),
    ((5.8, 6.2), (0.31, 0.51), (0.4, 1.27), "gullwing", [1.95, 0.6], 2.475),
])
def test_land_matches_kicad_library(L, W, T, family, pad, center):
    ld = land(L, T, W, family)
    assert [ld.pad_length, ld.x] == pad
    assert ld.center == center


# KiCad's Capacitor_Tantalum_SMD Kemet-A and -B, from the body sizes in its generator.
@pytest.mark.parametrize("L,T,TW,pad,center", [
    ((3.0, 3.4), (0.5, 1.0), (1.1, 1.3), [1.415, 1.39], 1.3525),
    ((3.3, 3.7), (0.5, 0.9), (2.1, 2.3), [1.34, 2.39], 1.54),
])
def test_molded_matches_kicad_tantalum(L, T, TW, pad, center):
    fp = g.molded(L, (1.4, 1.8), T, TW, prefix="CP")
    p1, p2 = fp.pads
    assert (p1.number, list(p1.size), p1.at) == ("1", pad, (-center, 0))
    assert p2.at == (center, 0)


def test_molded_and_melf_marks():
    fp = g.molded((3.55, 3.85), (1.4, 1.8), (0.25, 0.4), (0.5, 0.7))
    root = sexpr.parse(fp.text()).root
    silk = [n for n in root.lists("fp_line") if n.get("layer") == "F.SilkS"]
    # the silkscreen wraps round pin 1's end only
    xs = [n.find(k).nums()[0] for n in silk for k in ("start", "end")]
    pad1 = fp.pads[0]
    assert min(xs) < pad1.at[0] - pad1.size[0] / 2 and max(xs) < fp.pads[1].at[0]
    m = g.melf((3.3, 3.7), (1.5, 1.7), (0.25, 0.5), polarized=True, prefix="D")
    assert m.name == "D_MELF_L3.5mm_D1.6mm" and m.report["land"]["family"] == "melf"
    assert m.pads[0].size[1] > 1.6  # side fillet on the cylinder


def test_plcc_pin_one_is_top_middle():
    fp = g.jlead(44, 1.27, (17.4, 17.65), (0.5, 0.8), (0.33, 0.53), quad=True,
                 body=(16.5, 16.5))
    by = {p.number: p.at for p in fp.pads}
    assert by["1"][0] == 0 and by["1"][1] < 0
    assert by["2"][0] < 0 and by["2"][1] == by["1"][1]      # going left along the top
    assert by["7"][0] < 0 and by["7"][1] < 0 and by["17"][1] > 0   # down the left side
    assert by["44"][0] > 0 and by["44"][1] == by["1"][1]
    assert fp.report["land_x"]["family"] == "jlead" and fp.name.startswith("PLCC-44")
    soj = g.jlead(26, 1.27, (8.3, 8.6), (0.5, 0.8), (0.38, 0.51))
    assert soj.name.startswith("SOJ-26") and soj.report["land"]["family"] == "jlead"


def test_density_changes_toe():
    most = land((1.5, 1.7), (0.15, 0.4), (0.7, 0.95), "chip", "most")
    least = land((1.5, 1.7), (0.15, 0.4), (0.7, 0.95), "chip", "least")
    assert most.z > least.z


def test_chip_footprint_text_parses():
    fp = g.chip("0603")
    assert fp.name == "R_0603_1608Metric"
    root = sexpr.parse(fp.text()).root
    pads = list(root.lists("pad"))
    assert [p.value(0) for p in pads] == ["1", "2"]
    # silkscreen stays off the pads
    for line in root.lists("fp_line"):
        if line.get("layer") == "F.SilkS":
            x0, x1 = line.find("start").nums()[0], line.find("end").nums()[0]
            assert max(abs(x0), abs(x1)) < 0.825 - 0.4


def test_clip_segment():
    parts = g.clip_segment((-2, 0), (2, 0), [[-0.5, -1, 0.5, 1]])
    assert [(round(a[0], 3), round(b[0], 3)) for a, b in parts] == [(-2, -0.5), (0.5, 2)]
    assert g.clip_segment((0, 0), (1, 0), [[-1, -1, 2, 1]]) == []


def test_qfp_numbering_is_anticlockwise():
    fp = g.qfp(32, 0.8, (8.8, 9.2), (0.45, 0.75), (0.3, 0.45), body=(7, 7))
    by = {p.number: p.at for p in fp.pads}
    assert by["1"][0] < 0 and by["1"][1] < 0            # top of the left side
    assert by["9"][1] > 0 and by["9"][0] < 0             # left end of the bottom side
    assert by["17"][0] > 0 and by["17"][1] > 0           # bottom of the right side
    assert by["25"][1] < 0 and by["25"][0] > 0           # right end of the top side


def test_qfn_keeps_clear_of_exposed_pad():
    fp = g.qfn(16, 0.5, [3, 3], (0.3, 0.5), (0.18, 0.3), ep=(1.7, 1.7))
    ep = next(p for p in fp.pads if p.number == "17" and p.kind == "smd")
    for p in fp.pads:
        if p.number.isdigit() and int(p.number) <= 16:
            b = p.bbox()
            gap = max(b[0] - ep.bbox()[2], ep.bbox()[0] - b[2], b[1] - ep.bbox()[3],
                      ep.bbox()[1] - b[3])
            assert gap >= 0.2 - 1e-6
    assert any(p.layers == ["F.Paste"] for p in fp.pads)


def test_bga_rows_skip_letters():
    assert [g.bga_row(i) for i in range(9)] == list("ABCDEFGHJ")
    fp = g.bga(3, 3, 0.8, 0.4, depopulate=["B2"])
    assert {p.number for p in fp.pads} == {"A1", "A2", "A3", "B1", "B3", "C1", "C2", "C3"}


def test_pin_header_numbers_across():
    fp = g.pin_header(3, 2)
    by = {p.number: p.at for p in fp.pads}
    assert by["1"] == (0, 0) and by["2"] == (2.54, 0) and by["3"] == (0, 2.54)


def test_pin_table_with_header_and_ranges():
    pins, notes = s.parse_pin_table(
        "Pin\tName\tType\tDescription\n"
        "1\tVDD\tP\tSupply\n"
        "2\tSDA\tI/O\tData\n"
        "3\tSCL\tI\tClock\n"
        "4, 11\tGND\tG\tGround\n"
        "5-6\tNC\t\tNot connected\n")
    got = {(p.number, p.name, p.type) for p in pins}
    assert ("1", "VDD", "power_in") in got and ("2", "SDA", "bidirectional") in got
    assert ("3", "SCL", "input") in got
    assert ("4", "GND", "power_in") in got and ("11", "GND", "power_in") in got
    assert ("5", "NC", "no_connect") in got and ("6", "NC", "no_connect") in got
    assert any("guessed" in n for n in notes)


def test_pin_table_whitespace_without_header():
    pins, _ = s.parse_pin_table("1 EN input\n2 OUT output\n3 GND power\n")
    assert [(p.number, p.name, p.type) for p in pins] == [
        ("1", "EN", "input"), ("2", "OUT", "output"), ("3", "GND", "power_in")]


def test_layout_sides_grid_and_stacking():
    pins = [s.pin_from_dict(d) for d in [
        {"number": "1", "name": "IN", "type": "input"},
        {"number": "2", "name": "OUT", "type": "output"},
        {"number": "3", "name": "VCC", "type": "power_in"},
        {"number": "4", "name": "GND", "type": "power_in"},
        {"number": "5", "name": "GND", "type": "power_in"},
    ]]
    (unit,) = s.layout(pins)
    by = {p.number: p for p in pins}
    assert by["1"].at[2] == 0 and by["2"].at[2] == 180
    assert by["3"].at[2] == 270 and by["4"].at[2] == 90
    assert by["5"].stacked and by["5"].hidden and by["5"].at == by["4"].at
    for p in pins:
        assert all(abs(v / 1.27 - round(v / 1.27)) < 1e-6 for v in p.at[:2])
    x0, top, x1, bottom = unit.box
    assert x0 < by["1"].at[0] + 2.54 + 1e-6 and top > bottom


def test_symbol_node_round_trips():
    pins = [s.pin_from_dict({"number": str(i), "name": f"P{i}", "type": "input"})
            for i in range(1, 5)]
    node = s.symbol_node("X", pins, s.layout(pins), {"Footprint": "A:B"})
    text = node.to_str()
    assert sexpr.parse(text).to_str() == text
    assert '"Footprint" "A:B"' in text
