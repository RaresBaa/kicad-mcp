"""Schematic editing through the MCP layer, checked against kicad-cli's netlist."""

import asyncio
import json
import shutil

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture(scope="module")
def app():
    return build_app(Config.from_env("full"))


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    texts = [c.text for c in result.content if c.type == "text"]
    return json.loads(texts[0]) if texts else None


def error(app, _tool, **args):
    with pytest.raises(Exception) as e:
        call(app, _tool, **args)
    text = str(e.value)
    return json.loads(text[text.index("{"):])["error"]


def nets(app, sch):
    out = {}
    for n in call(app, "sch_nets", schematic=sch, include_unconnected=True)["nets"]:
        for p in n["pins"]:
            out[p] = n["name"]
    return out


@pytest.fixture
def project(app, tmp_path):
    made = call(app, "prj_create", folder=str(tmp_path / "amp"), name="amp", title="Amp")
    return made["schematic"]


def test_build_an_amplifier(app, project):
    sch = project
    u1 = call(app, "sch_place_symbol", schematic=sch, lib_id="Amplifier_Operational:LM358",
              at=[100, 80])
    assert u1["ref"] == "U1" and {p["number"] for p in u1["pins"]} == {"1", "2", "3"}
    r1 = call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R", value="10k",
              rotation=90)
    r2 = call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R", value="100k",
              footprint="Resistor_SMD:R_0603_1608Metric")
    c1 = call(app, "sch_place_symbol", schematic=sch, lib_id="Device:C", value="100n")
    assert [r1["ref"], r2["ref"], c1["ref"]] == ["R1", "R2", "C1"]
    # auto-placement keeps parts apart
    spots = {tuple(x["at"][:2]) for x in (u1, r1, r2, c1)}
    assert len(spots) == 4

    fb = call(app, "sch_connect", schematic=sch, pins=["U1.2", "R1.2", "R2.1"], net="FB")
    assert fb["net"] == "/FB" and set(fb["pins_on_net"]) == {"U1.2", "R1.2", "R2.1"}
    call(app, "sch_connect", schematic=sch, pins=["U1.1", "R2.2"], net="OUT", kind="global")
    again = call(app, "sch_connect", schematic=sch, pins=["U1.1"], net="OUT", kind="global")
    assert again["already_connected"] == ["U1.1"] and again["saved"] == []
    err = error(app, "sch_connect", schematic=sch, pins=["R1.2"], net="OTHER")
    assert err["code"] == "invalid_argument" and "/FB" in err["message"]

    gnd = call(app, "sch_add_power", schematic=sch, symbol="GND", pins=["R1.1", "C1.2"])
    assert gnd["net"] == "GND" and len(gnd["placed"]) == 2
    call(app, "sch_add_power", schematic=sch, symbol="+5V", pins=["C1.1"])
    call(app, "sch_no_connect", schematic=sch, pins=["U1.3"])

    n = nets(app, sch)
    assert n["U1.2"] == n["R1.2"] == n["R2.1"] == "/FB"
    assert n["U1.1"] == n["R2.2"] == "OUT"
    assert n["R1.1"] == n["C1.2"] == "GND" and n["C1.1"] == "+5V"

    # fields in bulk, then a rename
    f = call(app, "sch_set_fields", schematic=sch, refs=["R*"],
             fields={"MPN": "RC0603", "Footprint": "Resistor_SMD:R_0603_1608Metric"},
             flags={"dnp": True})
    assert set(f["changed"]) == {"R1", "R2"}
    syms = {s["ref"]: s for s in call(app, "sch_list_symbols", schematic=sch,
                                      fields=True)["symbols"]}
    assert syms["R1"]["fields"]["MPN"] == "RC0603" and syms["R1"]["dnp"]
    call(app, "sch_set_fields", schematic=sch, refs=["C1"], fields={"Reference": "C10"})
    n = nets(app, sch)
    assert n["C10.1"] == "+5V" and "C1.1" not in n

    # moving and rotating drags the label stubs along: connectivity is unchanged
    mv = call(app, "sch_move", schematic=sch, ref="R1", by=[25.4, 12.7], rotation=0)
    assert mv["connectivity_changes"] == [] and mv["dragged"]["relaid"] >= 2
    mv = call(app, "sch_move", schematic=sch, ref="U1", at=[60, 60], mirror="x")
    assert mv["connectivity_changes"] == []
    assert nets(app, sch) == n

    # deleting reports what came loose
    d = call(app, "sch_delete", schematic=sch, refs=["R2"])
    assert d["connectivity_changes"] == [] or all(
        c["pin"].split(".")[0] != "R2" for c in d["connectivity_changes"])
    assert "R2.1" not in nets(app, sch)

    erc = call(app, "sch_erc", schematic=sch)
    assert "counts" in erc


def test_annotate_and_replace(app, project):
    sch = project
    for _ in range(3):
        call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R", ref="R?")
    call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R", ref="R7")
    out = call(app, "sch_annotate", schematic=sch)
    assert sorted(c["new"] for c in out["changes"]) == ["R1", "R2", "R3"]
    refs = {s["ref"] for s in call(app, "sch_list_symbols", schematic=sch)["symbols"]}
    assert refs == {"R1", "R2", "R3", "R7"}
    out = call(app, "sch_annotate", schematic=sch, scope="all")
    assert {c["new"] for c in out["changes"]} | {"R1", "R2", "R3"} >= {"R4"}

    call(app, "sch_connect", schematic=sch, pins=["R1.1", "R2.1"], net="A")
    rep = call(app, "sch_replace_symbol", schematic=sch, ref="R1", lib_id="Device:R_Small")
    assert rep["lib_id"] == "Device:R_Small"
    syms = {s["ref"]: s for s in call(app, "sch_list_symbols", schematic=sch)["symbols"]}
    assert syms["R1"]["lib_id"] == "Device:R_Small"
    # R_Small's pins are shorter, so its stubs no longer reach: reported, not hidden
    assert any(c["pin"] == "R1.1" for c in rep["connectivity_changes"])


def test_sheets_and_shared_sheet_instances(app, project):
    sch = project
    a = call(app, "sch_add_sheet", schematic=sch, name="ch_a", file="channel.kicad_sch",
             pins=[{"name": "IN", "type": "input"}, {"name": "OUT", "type": "output"}])
    assert a["created_file"] and a["page"] == "2"
    b = call(app, "sch_add_sheet", schematic=sch, name="ch_b", file="channel.kicad_sch")
    assert not b["created_file"]
    ov = call(app, "sch_overview", schematic=sch)
    assert {s["name"] for s in ov["sheets"]} == {"Root", "ch_a", "ch_b"}

    # one symbol in the shared file is two parts, one per sheet use
    call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R", sheet="channel.kicad_sch",
         ref="R?")
    out = call(app, "sch_annotate", schematic=sch)
    assert sorted(c["new"] for c in out["changes"]) == ["R1", "R2"]
    bom = call(app, "sch_bom", schematic=sch, group=False)
    assert sorted(r["refs"][0] for r in bom["rows"]) == ["R1", "R2"]
    # the new file got hierarchical labels for the sheet pins; wire both ends up
    call(app, "sch_connect", schematic=sch, pins=["R1.1"], net="IN")
    call(app, "sch_place_symbol", schematic=sch, lib_id="Device:C", ref="C1")
    call(app, "sch_connect", schematic=sch, pins=["C1.1", "ch_a.IN"], net="SIG")
    n = nets(app, sch)
    assert n["C1.1"] == n["R1.1"] == "/SIG"


def test_refuses_open_schematic(app, project, tmp_path):
    from pathlib import Path
    lock = Path(project).with_name("~amp.kicad_sch.lck")
    lock.write_text("{}")
    err = error(app, "sch_place_symbol", schematic=project, lib_id="Device:R")
    assert err["code"] == "file_open_in_editor"


def test_demo_round_trip_edit(app, demo):
    """An edit to a real hierarchical design touches only what it must."""
    p = demo("pic_programmer")
    sch = str(p / "pic_programmer.kicad_sch")
    before = (p / "pic_programmer.kicad_sch").read_text()
    sub_before = (p / "pic_sockets.kicad_sch").read_text()
    call(app, "sch_set_fields", schematic=sch, refs=["R1"], fields={"MPN": "X"})
    after = (p / "pic_programmer.kicad_sch").read_text()
    assert (p / "pic_sockets.kicad_sch").read_text() == sub_before
    assert len(after) > len(before) and after.count("\n") - before.count("\n") < 20
    pins = call(app, "sch_get_symbol", schematic=sch, ref="U6")["pins"]
    assert pins and all("at" in pin for pin in pins)
    found = call(app, "sch_find", schematic=sch, text="vpp")
    assert any(m["kind"] == "label" for m in found["matches"])
    assert any(m.get("ref") == "R1" and m["field"] == "MPN"
               for m in call(app, "sch_find", schematic=sch, text="X")["matches"])


def test_text_and_text_box(app, project, tmp_path):
    import subprocess

    from kicad_mcp.backends import sexpr
    call(app, "sch_add_text", schematic=project, text="note", at=[20, 20])
    call(app, "sch_add_text", schematic=project, text="a longer note\nin a box", at=[20, 30],
         box=[40, 12], size=1.524)
    assert error(app, "sch_add_text", schematic=project, text="x", at=[0, 0],
                 box=[0, 5])["code"] == "invalid_argument"
    # KiCad loads and saves it back unchanged.
    copy = tmp_path / "copy.kicad_sch"
    shutil.copy(project, copy)
    subprocess.run(["kicad-cli", "sch", "upgrade", "--force", str(copy)], check=True,
                   capture_output=True, env={**__import__("os").environ, "LC_ALL": "C"})
    box = sexpr.parse(copy.read_text()).root.find("text_box")
    assert box.value(0) == "a longer note\nin a box"
    assert box.find("at").nums() == [20, 30, 0] and box.find("size").nums() == [40, 12]
    assert box.find("margins").nums() == [1.143] * 4
    assert sexpr.parse(copy.read_text()).root.find("text").value(0) == "note"
