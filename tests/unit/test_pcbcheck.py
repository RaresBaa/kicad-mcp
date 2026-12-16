import math

import pytest

from kicad_mcp.calc import impedance as zcalc
from kicad_mcp.calc.trace import trace_current
from kicad_mcp.calc.via import via
from kicad_mcp.errors import KicadError
from kicad_mcp.model.board_file import BoardFile
from kicad_mcp.services import pcbcheck

STACKUP = '''\t(setup
\t\t(stackup
\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.2) (epsilon_r 4.4))
\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.0175))
\t\t\t(layer "dielectric 2" (type "core") (thickness 1.0) (epsilon_r 4.6))
\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.0175))
\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.2) (epsilon_r 4.4))
\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))
\t\t)
\t)
'''
LAYERS = '''\t(layers
\t\t(0 "F.Cu" signal)
\t\t(4 "In1.Cu" signal)
\t\t(6 "In2.Cu" signal)
\t\t(2 "B.Cu" signal)
\t)
'''


def seg(x1, y1, x2, y2, w, layer, net, uid, old=False):
    n = f"(net {net})" if old else f'(net "{net}")'
    return (f'\t(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") '
            f'{n} (uuid "{uid}"))\n')


def board(items: str, stackup: bool = True, nets: str = "") -> BoardFile:
    return BoardFile("(kicad_pcb\n\t(version 20250114)\n" + LAYERS +
                     (STACKUP if stackup else "") + nets + items + ")\n")


def test_old_files_name_track_nets_by_code():
    b = board(seg(0, 0, 5, 0, 0.2, "F.Cu", 1, "t1", old=True) +
              '\t(via (at 5 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) '
              '(uuid "v1"))\n'
              '\t(zone (net 1) (net_name "GND") (layers "B.Cu") (uuid "z1"))\n',
              nets='\t(net 0 "")\n\t(net 1 "GND")\n\t(net 2 "+5V")\n')
    assert b.tracks()[0]["net"] == "GND"
    assert b.vias()[0]["net"] == "+5V"
    assert b.zones()[0]["net"] == "GND"
    assert b.nets() == ["+5V", "GND"]


def test_parse_current():
    assert pcbcheck.parse_current(2) == 2
    assert pcbcheck.parse_current("2.5 A") == 2.5
    assert pcbcheck.parse_current("500mA") == 0.5
    for bad in ("fast", "-1", "0A"):
        with pytest.raises(KicadError, match="current"):
            pcbcheck.parse_current(bad)


def test_keys_resolve_most_specific_first():
    nets = {"/VIN", "/VOUT", "GND", "/motor/A", "/motor/B"}
    classes = {"/VIN": ["Power"], "/VOUT": ["Power"], "GND": ["Default"],
               "/motor/A": ["Default"], "/motor/B": ["Default"]}
    got, unmatched = pcbcheck.resolve_keys(
        {"Power": 1.0, "VIN": 3.0, "motor/*": 0.5, "nothing": 1.0}, nets, classes)
    assert got["/VIN"] == (3.0, "VIN")  # a named net beats its class
    assert got["/VOUT"] == (1.0, "Power")
    assert got["/motor/A"] == (0.5, "motor/*")
    assert "GND" not in got and unmatched == ["nothing"]


def test_current_capacity_matches_the_calculators():
    b = board(seg(0, 0, 10, 0, 0.25, "F.Cu", "+5V", "a") +
              seg(10, 0, 20, 0, 2.0, "F.Cu", "+5V", "b") +
              seg(0, 5, 10, 5, 1.0, "In1.Cu", "+5V", "c") +
              '\t(via (at 20 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "+5V") '
              '(uuid "v1"))\n'
              '\t(via (at 20.8 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "+5V") '
              '(uuid "v2"))\n'
              '\t(via (at 40 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "+5V") '
              '(uuid "v3"))\n')
    r = pcbcheck.current_capacity(b, {"+5V": 2.0}, temp_rise=10, standard="ipc2152",
                                  modifier=1.0, plating_um=25)
    net = r["nets"][0]
    rows = {(t["layer"], t["width_mm"]): t for t in net["tracks"]}
    thin = rows[("F.Cu", 0.25)]
    assert thin["status"] == "undersized" and thin["uuids"] == ["a"]
    assert thin["capacity_a"] == pytest.approx(
        trace_current(0.25, 10, 35, "external")["current_a"], rel=1e-3)
    assert rows[("F.Cu", 2.0)]["status"] == "ok"
    inner = rows[("In1.Cu", 1.0)]
    assert inner["copper_um"] == 17.5 and inner["status"] == "undersized"
    # Two vias 0.8 mm apart share the current; the lone one does not suffice.
    one = via(0.3, current=2.0)["max_current_a"]
    assert net["via_groups"] == 2 and net["status"] == "undersized"
    lone = net["vias"][0]
    assert lone["vias"] == 1 and lone["uuids"] == ["v3"]
    assert lone["vias_needed"] == math.ceil(2.0 / one)
    assert not r["warnings"]


def test_current_capacity_without_stackup_assumes_one_ounce():
    b = board(seg(0, 0, 10, 0, 2.0, "F.Cu", "VBUS", "a"), stackup=False)
    r = pcbcheck.current_capacity(b, {"VBUS": 1.0, "/NC": 1.0}, temp_rise=10,
                                  standard="ipc2221", modifier=1.0, plating_um=25)
    assert {e["net"]: e["status"] for e in r["nets"]} == {"VBUS": "ok", "/NC": "no_copper"}
    assert "assumed 35 µm" in r["warnings"][0]


def test_pairs_and_class_targets():
    nets = {"/USB_D+", "/USB_D-", "/ETH_P", "/ETH_N", "/RESET_N", "/A"}
    assert pcbcheck.pair_of("/USB_D-", nets) == ("/USB_D+", "/USB_D-")
    assert pcbcheck.pair_of("/ETH_N", nets) == ("/ETH_P", "/ETH_N")
    assert pcbcheck.pair_of("/RESET_N", nets) is None
    assert pcbcheck.target_from_class("90ohm") == 90
    assert pcbcheck.target_from_class("USB_90R") == 90
    assert pcbcheck.target_from_class("Z 50 Ω") == 50
    assert pcbcheck.target_from_class("USB_DIFF") is None
    assert pcbcheck.target_from_class("Power") is None


def pair_board(gap: float, w: float = 0.2) -> BoardFile:
    pitch = gap + w
    return board(
        seg(0, 0, 20, 0, w, "F.Cu", "/D+", "p1") +
        seg(20, 0, 22, 2, w, "F.Cu", "/D+", "p2") +
        seg(0, pitch, 20, pitch, w, "F.Cu", "/D-", "n1") +
        # breakout: short and wider apart
        seg(-0.5, 0.6 + pitch, 0, pitch, w, "F.Cu", "/D-", "n2") +
        seg(0, 3, 30, 3, 0.15, "In1.Cu", "/CLK", "c1"))


def test_impedance_of_a_routed_pair_and_a_stripline():
    b = pair_board(0.15)
    classes = {"/D+": ["90ohm"], "/D-": ["90ohm"], "/CLK": ["50ohm"]}
    rules = {"90ohm": {"diff_pair_width": 0.2, "diff_pair_gap": 0.15},
             "50ohm": {"track_width": 0.2}}
    r = pcbcheck.impedance_check(b, ["/D+", "/CLK"], classes, rules, target=None,
                                 target_diff=None, tolerance_pct=10)
    rows = {r_.get("net") or tuple(r_["pair"]): r_ for r_ in r["results"]}
    pair = rows[("/D+", "/D-")]
    assert pair["target_zdiff_ohm"] == 90
    main = pair["segments"][0]
    assert main["gap_mm"] == 0.15 and main["coupled_mm"] == 20
    assert main["zdiff_ohm"] == pytest.approx(
        zcalc.diff_microstrip(0.2, 0.15, 0.2, 4.4, 0.035)[0], rel=1e-3)
    assert pair["uncoupled_mm"] == pytest.approx(math.hypot(2, 2), rel=1e-3)
    assert "class_mismatch" not in pair
    clk = rows["/CLK"]
    assert clk["target_z0_ohm"] == 50
    g = r["layers"]["In1.Cu"]
    assert g["kind"] == "stripline" and g["h1"] == 0.2 and g["h2"] == 1.0
    assert clk["segments"][0]["z0_ohm"] == pytest.approx(
        zcalc.asym_stripline(0.15, 0.2, 1.0, g["er"], 0.0175)[0], rel=1e-3)
    assert clk["class_mismatch"] == ["In1.Cu width 0.15 mm (class 0.2)"]
    assert clk["status"] in ("high", "low", "mismatch")


def test_pair_gap_off_class_is_reported():
    b = pair_board(0.3)
    classes = {"/D+": ["90ohm"], "/D-": ["90ohm"], "/RST": ["90ohm"]}
    rules = {"90ohm": {"diff_pair_width": 0.2, "diff_pair_gap": 0.15, "track_width": 0.2}}
    r = pcbcheck.impedance_check(b, ["/D-"], classes, rules, target=None, target_diff=None,
                                 tolerance_pct=10)
    pair = r["results"][0]
    assert pair["class_mismatch"] == ["F.Cu gap 0.3 mm (class 0.15)"]
    # an explicit target overrides the class name
    r = pcbcheck.impedance_check(b, ["/D+"], classes, rules, target=None, target_diff=200,
                                 tolerance_pct=10)
    assert r["results"][0]["status"] == "low"


def test_single_net_in_a_pair_class_has_no_target():
    b = pair_board(0.15)
    b2 = board(seg(0, 10, 5, 10, 0.3, "F.Cu", "/RST", "r") + "".join(
        seg(*t["start"], *t["end"], t["width"], t["layer"], t["net"], t["uuid"])
        for t in b.tracks()))
    classes = {"/D+": ["90ohm"], "/D-": ["90ohm"], "/RST": ["90ohm"]}
    r = pcbcheck.impedance_check(b2, ["/RST"], classes, {"90ohm": {"track_width": 0.2}},
                                 target=None, target_diff=None, tolerance_pct=10)
    assert r["results"][0]["status"] == "no_target"


def test_board_without_stackup():
    b = board(seg(0, 0, 10, 0, 2.9, "F.Cu", "RF", "a"), stackup=False)
    b.copper_layers = lambda: ["F.Cu", "B.Cu"]
    r = pcbcheck.impedance_check(b, ["RF"], {}, {}, target=50, target_diff=None,
                                 tolerance_pct=10)
    assert r["results"][0]["status"] == "ok" and "default 1.6 mm" in r["warnings"][0]
    b.copper_layers = lambda: ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    with pytest.raises(KicadError, match="no stackup"):
        pcbcheck.impedance_check(b, ["RF"], {}, {}, target=50, target_diff=None,
                                 tolerance_pct=10)
