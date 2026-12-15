import pytest

from kicad_mcp.backends import sexpr
from kicad_mcp.errors import KicadError
from kicad_mcp.services import blocks


def sym(uid, ref, value, at=(10, 10), inst=None):
    i = (f' (instances (project "p" (path "{inst}" (reference "{ref}") (unit 1))))'
         if inst else "")
    return (f'\t(symbol (lib_id "Device:R") (at {at[0]} {at[1]} 0) (unit 1) (uuid "{uid}")'
            f' (property "Reference" "{ref}" (at 0 0 0))'
            f' (property "Value" "{value}" (at 0 0 0)){i})\n')


def sheet(*items, extra=""):
    return ('(kicad_sch (version 20250114) (generator "eeschema") (uuid "f")\n'
            '\t(lib_symbols (symbol "Device:R"))\n' + "".join(items) + extra + ")\n")


def test_block_schematic_drops_instances_and_refuses_sub_sheets():
    text = sheet(sym("u1", "R7", "10k", inst="/root/s1"),
                 extra='\t(sheet_instances (path "/" (page "1")))\n')
    out = blocks.block_schematic(text)
    assert "instances" not in out and '"R7"' in out
    with pytest.raises(KicadError):
        blocks.block_schematic(sheet(extra='\t(sheet (at 0 0) (uuid "s"))\n'))


def test_sheet_pins_from_hierarchical_labels():
    root = sexpr.parse(sheet(extra=(
        '\t(hierarchical_label "OUT" (shape output) (at 50 20 0))\n'
        '\t(hierarchical_label "IN" (shape input) (at 10 10 0))\n'
        '\t(hierarchical_label "IN" (shape input) (at 10 40 0))\n'
        '\t(hierarchical_label "EN" (shape weird) (at 10 30 0))\n'))).root
    assert blocks.sheet_pins(root) == [
        {"name": "IN", "type": "input", "side": "left"},
        {"name": "OUT", "type": "output", "side": "right"},
        {"name": "EN", "type": "passive", "side": "left"}]


def test_compare_ignores_references_and_instances():
    copy = sheet(sym("u1", "R12", "10k", inst="/r/s"), sym("u2", "R13", "1k", inst="/r/s"),
                 extra='\t(wire (pts (xy 0 0) (xy 5 0)) (uuid "w1"))\n')
    block = sheet(sym("u1", "R1", "10k"), sym("u2", "R2", "1k"),
                  extra='\t(wire (pts (xy 0 0) (xy 5 0)) (uuid "w1"))\n')
    assert blocks.compare(copy, block) == {"same": True}
    changed = sheet(sym("u1", "R1", "22k", at=(20, 10)), sym("u3", "R3", "4k7"),
                    extra='\t(wire (pts (xy 0 0) (xy 5 0)) (uuid "w1"))\n'
                          '\t(wire (pts (xy 5 0) (xy 5 5)) (uuid "w2"))\n')
    d = blocks.compare(copy, changed)
    assert d["same"] is False
    assert d["symbols_added"] == ["R3 (4k7)"] and d["symbols_removed"] == ["R13 (1k)"]
    assert d["symbols_changed"] == [{"symbol": "R12 (10k)", "changed": ["Value", "position"]}]
    assert d["items_added"] == {"wire": 1} and "items_removed" not in d


def test_merged_copy_keeps_instances_of_kept_symbols():
    copy = sheet(sym("u1", "R12", "10k", inst="/r/s"))
    block = blocks.block_schematic(sheet(sym("u1", "R1", "22k"), sym("u9", "R2", "1k")))
    doc, fresh = blocks.merged_copy(copy, block)
    kept = next(s for s in doc.root.lists("symbol") if s.get("uuid") == "u1")
    assert kept.find_path("instances", "project", "path").get("reference") == "R12"
    assert [s.get("uuid") for s in fresh] == ["u9"]
    assert blocks.ref_prefix(fresh[0]) == "R"


BOARD = """(kicad_pcb (version 20250000) (generator "pcbnew")
\t(general (thickness 1.6))
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(net 0 "")
\t(net 1 "GND")
\t(net 2 "/CH1/A")
\t(net 3 "/CH2/A")
\t(net 4 "SHARED")
\t(footprint "R" (layer "F.Cu") (at 10 10 90) (property "Reference" "R1" (at 0 -1.5 90))
\t\t(path "/s1/r") (sheetname "/CH1/") (sheetfile "ch.kicad_sch")
\t\t(pad "1" smd rect (at 0 0) (net 2 "/CH1/A")) (pad "2" smd rect (at 1 0) (net 4 "SHARED")))
\t(footprint "R" (layer "B.Cu") (at 14 10 0) (property "Reference" "R2" (at 0 0 0))
\t\t(path "/s1/q") (sheetname "/CH1/") (sheetfile "ch.kicad_sch")
\t\t(pad "1" smd rect (at 0 0) (net 2 "/CH1/A")) (pad "2" smd rect (at 1 0) (net 1 "GND")))
\t(footprint "R" (layer "F.Cu") (at 50 10 0) (property "Reference" "R3" (at 0 0 0))
\t\t(path "/s2/r") (sheetname "/CH2/") (sheetfile "ch.kicad_sch")
\t\t(pad "1" smd rect (at 0 0) (net 3 "/CH2/A")) (pad "2" smd rect (at 1 0) (net 4 "SHARED")))
\t(segment (start 10 10) (end 14 10) (width 0.25) (layer "F.Cu") (net 2) (uuid "t1"))
\t(segment (start 10 11) (end 50 11) (width 0.25) (layer "F.Cu") (net 4) (uuid "t2"))
\t(segment (start 50 10) (end 52 10) (width 0.25) (layer "F.Cu") (net "/CH2/A") (uuid "t3"))
\t(via (at 12 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "v1"))
\t(zone (net 0) (net_name "") (layer "F.Cu") (uuid "k1") (keepout (tracks not_allowed))
\t\t(polygon (pts (xy 11 9) (xy 13 9) (xy 13 11) (xy 11 11))))
\t(zone (net 0) (net_name "") (layer "F.Cu") (uuid "k2") (placement (enabled yes) (sheetname "/CH1/"))
\t\t(keepout (tracks allowed)) (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
\t(zone (net 2) (net_name "/CH1/A") (layer "B.Cu") (uuid "z1")
\t\t(polygon (pts (xy 9 9) (xy 15 9) (xy 15 12) (xy 9 12)))
\t\t(filled_polygon (layer "B.Cu") (pts (xy 9 9) (xy 15 9) (xy 15 12))))
\t(gr_line (start 0 0) (end 100 0) (layer "Edge.Cuts"))
)
"""


def test_extract_layout_keeps_the_sheet_and_its_own_routing():
    text, info = blocks.extract_layout(BOARD, ("s1",))
    assert info == {"footprints": 2, "tracks": 1, "vias": 1, "zones": 2, "own_nets": 2}
    lay = blocks.read_layout(text)
    assert sorted((p.ref, p.path) for p in lay.parts) == [("R1", ("r",)), ("R2", ("q",))]
    assert all(p.obj.get("sheetname") == "/" for p in lay.parts)
    assert next(p for p in lay.parts if p.ref == "R2").bottom
    uuids = sorted(n.get("uuid") for n in lay.items)
    assert uuids == ["k1", "t1", "v1", "z1"]
    assert "filled_polygon" not in text and "gr_line" not in text
    assert '"/CH2/A"' not in text and '"SHARED"' in text
    assert {lay.nets.of(n) for n in lay.items} == {"/CH1/A", ""}
    with pytest.raises(KicadError):
        blocks.extract_layout(BOARD, ("nope",))


def test_net_table_reads_both_styles():
    root = sexpr.parse(BOARD).root
    nets = blocks.NetTable(root)
    segs = {s.get("uuid"): s for s in root.lists("segment")}
    assert nets.of(segs["t1"]) == "/CH1/A" and nets.of(segs["t3"]) == "/CH2/A"


def test_field_pose_turns_with_the_footprint():
    lay = blocks.read_layout(blocks.extract_layout(BOARD, ("s1",))[0])
    r1 = next(p for p in lay.parts if p.ref == "R1")
    ref = next(p for p in r1.obj.lists("property") if p.value(0) == "Reference")
    pos, deg = blocks.field_pose(r1, ref)
    # (0, -1.5) turned 90 degrees counter-clockwise on screen, y down
    assert pos == (8_500_000, 10_000_000) and deg == 90


def test_block_names():
    assert blocks.valid_name("Buck 5V_v2") == "Buck 5V_v2"
    for bad in ("", "a/b", "a:b", ".hidden"):
        with pytest.raises(KicadError):
            blocks.valid_name(bad)
