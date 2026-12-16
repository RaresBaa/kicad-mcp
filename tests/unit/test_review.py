import pytest

from kicad_mcp.model.board_file import BoardFile
from kicad_mcp.model.netlist import Component, Net, Netlist, Node
from kicad_mcp.services import review as rv


def netlist(parts: dict, nets: dict) -> Netlist:
    comps = {}
    for ref, spec in parts.items():
        value, part = spec[:2]
        extra = spec[2] if len(spec) > 2 else {}
        comps[ref] = Component(
            ref=ref, value=value, footprint=extra.pop("footprint", "Lib:FP"), lib="Lib",
            part=part, fields=extra.pop("fields", {}), sheet="/", dnp=extra.pop("dnp", False),
            exclude_from_board=False, exclude_from_bom=extra.pop("exclude_from_bom", False))
    out = {}
    for name, nodes in nets.items():
        net = Net(code=str(len(out) + 1), name=name)
        for ref, pin, *rest in nodes:
            fn = rest[0] if rest else ""
            typ = rest[1] if len(rest) > 1 else "passive"
            net.nodes.append(Node(ref, pin, f"{fn}_{pin}" if fn else "", typ))
        out[name] = net
    return Netlist(comps, out)


def buck(top="100k", bottom="22.1k", rail="+3V3"):
    return netlist(
        {"U1": ("TPS62160", "TPS62160"), "L1": ("2.2uH", "L"), "R1": (top, "R"),
         "R2": (bottom, "R"), "C1": ("10uF", "C"), "C2": ("10uF", "C"),
         "J1": ("Conn", "Conn_01x02"),
         "U2": ("MCU", "MCU", {"footprint": "Package_QFP:LQFP-48"})},
        {"+5V": [("U1", "1", "VIN", "power_in"), ("J1", "1"), ("C2", "1")],
         "GND": [("U1", "2", "GND", "power_in"), ("R2", "2"), ("C1", "2"), ("C2", "2"),
                 ("J1", "2"),
                 ("U2", "2", "VSS", "power_in")],
         "/SW": [("U1", "3", "SW", "power_out"), ("L1", "1")],
         rail: [("L1", "2"), ("R1", "1"), ("C1", "1"), ("U2", "1", "VDD", "power_in")],
         "/FB": [("U1", "4", "FB", "input"), ("R1", "2"), ("R2", "1")]})


@pytest.mark.parametrize("name,volts", [
    ("+3V3", 3.3), ("/sub/+1V8", 1.8), ("+5V", 5.0), ("3.3V", 3.3), ("VCC_2V5", 2.5),
    ("+12V", 12.0), ("-12V", -12.0), ("HDMI_+5V", 5.0), ("VBUS", 5.0), ("VCC", None),
    ("/USB2.0_D+", None)])
def test_rail_voltage(name, volts):
    assert rv.rail_voltage(name) == volts


@pytest.mark.parametrize("text,value", [
    ("4k7", 4700), ("10K", 10e3), ("2.2uF", 2.2e-6), ("100µF/25V", 100e-6), ("5,1K", 5100),
    ("0R1", 0.1), ("1M", 1e6), ("100n", 100e-9), ("0", 0), ("R", None), ("22uF/25V", 22e-6)])
def test_parse_value(text, value):
    got = rv.parse_value(text)
    assert got == pytest.approx(value) if value is not None else got is None


def test_ground_names():
    assert all(rv.is_ground(n) for n in ("GND", "/x/AGND", "GNDA", "PGND", "VSS", "0", "GNDPWR"))
    assert not any(rv.is_ground(n) for n in ("+3V3", "VCC", "/SDA", "LED_K"))


def test_buck_divider_vout_and_implied_vref():
    d = rv.Design.of(buck())
    out = rv.power_tree(d)
    (cv,) = out["converters"]
    assert cv["input"] == "+5V" and cv["output"] == "+3V3" and cv["type"] == "switching"
    assert cv["divider"]["ratio"] == pytest.approx(1 + 100 / 22.1, rel=1e-3)
    assert cv["implied_vref"] == pytest.approx(0.597, abs=0.001) and "0.6 V" in cv["note"]
    assert out["verdict"] == rv.UNVERIFIED
    assert out["tree"][0].startswith("+5V") and "U1 TPS62160" in out["tree"][1]

    good = rv.power_tree(rv.Design.of(buck()), {"U1": 0.6})
    assert good["converters"][0]["vout"] == pytest.approx(3.315, abs=0.001)
    assert good["verdict"] == rv.PASS
    bad = rv.power_tree(rv.Design.of(buck()), {"U1": 0.8})
    assert bad["verdict"] == rv.FAIL and "+3V3" in bad["findings"][0]["message"]


def test_lm317_adj_and_fixed_ldo():
    nl = netlist(
        {"U1": ("LM317", "LM317_TO-220"), "R1": ("240", "R"), "R2": ("720", "R"),
         "U2": ("AMS1117-3.3", "AMS1117-3.3"), "C1": ("10u", "C")},
        {"+12V": [("U1", "3", "VI", "power_in"), ("U2", "3", "VI", "power_in")],
         "+5V": [("U1", "2", "VO", "power_out"), ("R1", "1")],
         "/ADJ": [("U1", "1", "ADJ", "input"), ("R1", "2"), ("R2", "1")],
         "GND": [("R2", "2"), ("U2", "1", "GND", "power_in"), ("C1", "2")],
         "+1V8": [("U2", "2", "VO", "power_out"), ("C1", "1")]})
    out = rv.power_tree(rv.Design.of(nl))
    by = {c["ref"]: c for c in out["converters"]}
    assert by["U1"]["vout"] == pytest.approx(5.0)
    assert by["U2"]["vout"] == 3.3 and by["U2"]["vout_from"] == "from the part name"
    assert out["verdict"] == rv.FAIL
    assert any("U2 makes 3.3 V" in f["message"] for f in out["findings"])


def test_decoupling_from_netlist_and_board():
    nl = buck()
    nl.components["U3"] = Component("U3", "Sensor", "Lib:FP", "Lib", "Sensor", {}, "/",
                                    False, False)
    nl.nets["+1V8"] = Net("9", "+1V8", [Node("U3", "1", "VDD_1", "power_in"),
                                         Node("U2", "5", "VDDIO_5", "power_in")])
    out = rv.decoupling(rv.Design.of(nl))
    assert out["verdict"] == rv.WARN
    msgs = [f["message"] for f in out["findings"]]
    assert any("U3" in m and "+1V8" in m for m in msgs)
    assert not any("U2" in m and "+3V3" in m for m in msgs)

    board = BoardFile("""(kicad_pcb (version 20241229) (generator "t")
      (net 0 "") (net 1 "+3V3") (net 2 "GND")
      (footprint "Lib:FP" (layer "F.Cu") (at 10 10) (property "Reference" "U2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3")))
      (footprint "Lib:FP" (layer "F.Cu") (at 30 10) (property "Reference" "C1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3"))
        (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))))""")
    out = rv.decoupling(rv.Design.of(buck()), board, max_distance_mm=5)
    (u2,) = [e for e in out["ics"] if e["ref"] == "U2"]
    assert u2["rails"][0]["nearest"] == [{"pin": "1", "cap": "C1", "distance_mm": 20.0}]
    assert any("20.0 mm" in f["message"] for f in out["findings"])
    assert rv.decoupling(rv.Design.of(buck()), board, max_distance_mm=25)["verdict"] == rv.PASS


def test_missing():
    nl = netlist(
        {"R?": ("10k", "R"), "R2": ("R", "R"), "U1": ("MCU", "MCU", {"footprint": ""}),
         "C1": ("100n", "C", {"fields": {"MPN": "CL05B104KO5NNNC"}}),
         "H1": ("~", "MountingHole", {"footprint": "MountingHole:MountingHole_3.2mm"})},
        {"/SDA": [("U1", "1", "SDA", "bidirectional")],
         "unconnected-(U1-PA0-Pad2)": [("U1", "2", "PA0", "bidirectional")],
         "unconnected-(U1-PA1-Pad3)": [("U1", "3", "PA1", "bidirectional+no_connect")],
         "GND": [("C1", "2"), ("R2", "2"), ("R?", "2")], "+3V3": [("C1", "1"), ("R2", "1"),
                                                             ("R?", "1")]})
    out = rv.missing(rv.Design.of(nl))
    msgs = " | ".join(f["message"] for f in out["findings"])
    assert out["verdict"] == rv.FAIL
    assert "R? is not annotated" in msgs and "no footprint: U1" in msgs
    assert "library default" in msgs and "R2" in msgs
    assert "net /SDA reaches only U1.1" in msgs
    assert "unconnected pins" in msgs and "2 (PA0)" in msgs and "PA1" not in msgs
    assert "no part number: R2, R?, U1" in msgs or "no part number: R?, R2, U1" in msgs
    assert "H1" not in msgs


def test_esd():
    nl = netlist(
        {"J1": ("USB_C", "USB_C_Receptacle"), "U1": ("USBLC6-2SC6", "USBLC6-2SC6"),
         "U2": ("MCU", "MCU"), "R1": ("22", "R"), "J2": ("SWD", "Conn_01x02")},
        {"/D+": [("J1", "A6"), ("U1", "1"), ("U2", "1")],
         "/D-_CONN": [("J1", "A7"), ("R1", "1")], "/D-": [("R1", "2"), ("U1", "3"), ("U2", "2")],
         "/CC1": [("J1", "A5"), ("U2", "3")], "GND": [("J1", "A1"), ("U1", "2")],
         "/SWDIO": [("J2", "1"), ("U2", "4")],
         "/SHIELD": [("J1", "S1", "SHIELD"), ("U2", "9")]})
    d = rv.Design.of(nl)
    out = rv.esd(d)
    (j1,) = [c for c in out["connectors"] if c["ref"] == "J1"]
    assert j1["unprotected"] == ["/CC1"]
    assert out["verdict"] == rv.WARN and out["protection_parts"] == ["U1"]
    only = rv.esd(d, ["J2"])
    assert [c["ref"] for c in only["connectors"]] == ["J2"]


def test_silkscreen():
    board = BoardFile("""(kicad_pcb (version 20241229) (generator "t")
      (footprint "Lib:FP" (layer "F.Cu") (at 0 0)
        (property "Reference" "R1" (at 0 0) (layer "F.SilkS")
          (effects (font (size 0.5 0.5) (thickness 0.1)))))
      (footprint "Lib:FP" (layer "F.Cu") (at 5 0)
        (property "Reference" "R2" (at 0 0) (layer "F.SilkS") (hide yes)
          (effects (font (size 1 1) (thickness 0.15)))))
      (footprint "Lib:FP" (layer "F.Cu") (at 9 0)
        (property "Reference" "R3" (at 0 0) (layer "F.SilkS")
          (effects (font (size 1 1) (thickness 0.15)))))
      (footprint "Lib:Logo" (layer "F.Cu") (at 9 0)
        (property "Reference" "kibuzzard-1" (at 0 0) (layer "F.SilkS")
          (effects (font (size 0.001 0.001) (thickness 0.15)))))
      (gr_text "v1.0" (at 1 1) (layer "F.SilkS")
        (effects (font (size 0.6 0.6) (thickness 0.12)))))""")
    drc = {"violations": [{"type": "silk_overlap", "severity": "warning"},
                          {"type": "clearance", "severity": "error"}]}
    out = rv.silkscreen(board, drc, 0.8, 0.15, "test")
    msgs = " | ".join(f["message"] for f in out["findings"])
    assert "R1 0.5/0.1 mm" in msgs and "R3" not in msgs and "kibuzzard" not in msgs
    assert "'v1.0' 0.6 mm" in msgs
    assert "without a reference on silk: R2" in msgs
    assert out["drc_silk"] == {"silk_overlap": 1} and out["verdict"] == rv.WARN


def test_report_parts():
    erc = {"sheets": [{"violations": [{"type": "pin_not_connected", "severity": "error"},
                                      {"type": "lib_symbol_mismatch", "severity": "warning"}]}]}
    assert rv.erc_check(erc)["verdict"] == rv.FAIL
    drc = {"violations": [{"type": "silk_overlap", "severity": "warning"}],
           "unconnected_items": [{}], "schematic_parity": []}
    d, p = rv.drc_check(drc, "kicad-cli drc")
    assert d["verdict"] == rv.FAIL and "1 unrouted" in d["findings"][0]["message"]
    assert p["verdict"] == rv.PASS
    assert rv.worst([d, p]) == rv.FAIL and rv.worst([p]) == rv.PASS
