"""Library editing through the MCP layer, every write checked by kicad-cli."""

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


@pytest.fixture
def project(app, tmp_path):
    made = call(app, "prj_create", folder=str(tmp_path / "p"), name="p")
    pro = made["project"]
    call(app, "lib_create", kind="sym", path="p_sym", project=pro, nickname="mysym")
    call(app, "lib_create", kind="fp", path="p_fp", project=pro, nickname="myfp")
    return {"pro": pro, "sch": made["schematic"], "dir": tmp_path / "p"}


TABLE = """Pin  Name   Type   Function
1    VIN    PWR    Supply input
2    GND    GND    Ground
3    EN     I      Enable
4    FB     I      Feedback
5    SW     O      Switch node
6    GND    GND    Ground
"""


def test_symbol_lifecycle(app, project):
    pro = project["pro"]
    tables = call(app, "lib_tables_get", kind="sym", project=pro)
    mine = next(lib for lib in tables["libraries"] if lib["name"] == "mysym")
    assert mine["scope"] == "project" and mine["exists"]
    assert (project["dir"] / "sym-lib-table").read_text().count("${KIPRJMOD}/p_sym.kicad_sym") == 1

    made = call(app, "sym_create", lib="mysym", name="BUCK1", pin_table=TABLE,
                footprint="myfp:SOT-23-6", description="Buck converter",
                fp_filters="SOT?23*", project=pro)
    assert made["pins"] == 6
    assert set(made["sides"]["left"]) == {"3", "4"} and made["sides"]["right"] == ["5"]
    assert made["sides"]["top"] == ["1"] and made["sides"]["bottom"] == ["2"]
    assert made["stacked_hidden_pins"] == ["6"]
    got = call(app, "sym_get", lib_id="mysym:BUCK1", project=pro)
    assert got["properties"]["Footprint"] == "myfp:SOT-23-6"
    assert got["properties"]["ki_fp_filters"] == "SOT?23*"

    assert error(app, "sym_create", lib="mysym", name="BUCK1",
                 pins=[{"number": "1"}], project=pro)["code"] == "invalid_argument"

    ed = call(app, "sym_edit_pins", lib_id="mysym:BUCK1", project=pro,
              set=[{"number": "4", "name": "FB", "type": "passive"}],
              add=[{"number": "7", "name": "PG", "type": "open_collector"}])
    assert ed["relayout"] and {p["number"] for p in ed["pins"]} == {str(i) for i in range(1, 8)}
    pg = next(p for p in ed["pins"] if p["number"] == "7")
    assert pg["at"][2] == 180  # outputs go right

    f = call(app, "sym_set_fields", lib_id="mysym:BUCK1", project=pro,
             fields={"MPN": "XYZ123", "Keywords": "buck dcdc"})
    assert f["properties"]["MPN"] == "XYZ123" and f["properties"]["ki_keywords"] == "buck dcdc"

    d = call(app, "sym_derive", parent="mysym:BUCK1", name="BUCK1_ADJ", project=pro,
             fields={"MPN": "XYZ124"})
    assert d["pins"] == 7 and d["properties"]["MPN"] == "XYZ124"
    assert error(app, "sym_delete", lib_id="mysym:BUCK1", project=pro)["code"] == "invalid_argument"

    c = call(app, "sym_copy", source="Device:R", lib="mysym", name="R_mine", project=pro)
    assert c["pins"] == 2
    call(app, "sym_delete", lib_id="mysym:R_mine", project=pro)
    names = {s["name"] for s in call(app, "sym_list", lib="mysym", project=pro)["symbols"]}
    assert names == {"BUCK1", "BUCK1_ADJ"}

    shot = asyncio.run(app.mcp.call_tool("screenshot", {
        "target": "symbol", "item": "mysym:BUCK1", "path": pro}))
    assert any(c.type == "image" for c in shot.content)

    # stock libraries are left alone
    assert error(app, "sym_set_fields", lib_id="Device:R",
                 fields={"MPN": "x"})["code"] == "invalid_argument"


def test_footprints_and_check(app, project):
    pro = project["pro"]
    g = call(app, "fp_generate", lib="myfp", kind="sot23", params={"pins": 6}, project=pro)
    assert g["lib_id"] == "myfp:SOT-23-6" and g["pads"] == 6 and g["land"]["Z"] > 0
    call(app, "fp_generate", lib="myfp", kind="sot23", params={"pins": 3}, project=pro)
    ch = call(app, "fp_generate", lib="myfp", kind="chip", params={"size": "0805", "prefix": "C"},
              project=pro)
    assert ch["lib_id"] == "myfp:C_0805_2012Metric"
    assert ch["land"]["pad"] == [1.025, 1.4]
    for kind, params in [
        ("gullwing", {"pins": 8, "pitch": 1.27, "span": [5.8, 6.2], "lead_length": [0.4, 1.27],
                      "lead_width": [0.31, 0.51], "body": [3.9, 4.9]}),
        ("qfn", {"pins": 20, "pitch": 0.5, "body": [4, 4], "terminal_length": [0.3, 0.5],
                 "terminal_width": [0.18, 0.3], "ep": [2.6, 2.6], "ep_vias": [3, 3]}),
        ("bga", {"rows": 6, "cols": 6, "pitch": 0.8, "ball": 0.4}),
        ("pin_header", {"pins_per_row": 4, "rows": 2}),
        ("mounting_hole", {"drill": 3.2, "pad": 6, "screw": "M3"}),
        ("molded", {"body_length": [4.8, 5.6], "body_width": [2.3, 2.9],
                    "terminal_length": [0.75, 1.6], "terminal_width": [1.25, 1.65]}),
        ("melf", {"body_length": [3.3, 3.7], "diameter": [1.5, 1.7],
                  "terminal_length": [0.25, 0.5], "polarized": True, "prefix": "D"}),
        ("jlead", {"pins": 28, "pitch": 1.27, "span": [12.3, 12.6], "lead_length": [0.5, 0.8],
                   "lead_width": [0.33, 0.53], "quad": True, "pins_x": 7}),
    ]:
        out = call(app, "fp_generate", lib="myfp", kind=kind, params=params, project=pro)
        assert out["pads"] > 0, kind
    assert error(app, "fp_generate", lib="myfp", kind="chip", params={"size": "0805",
                 "prefix": "C"}, project=pro)["code"] == "invalid_argument"  # exists
    assert error(app, "fp_generate", lib="myfp", kind="chip", params={"pitch": 1},
                 project=pro)["code"] == "invalid_argument"

    made = call(app, "fp_create", lib="myfp", name="Pads2", body=[3, 2], project=pro,
                pads=[{"number": "1", "at": [-1.5, 0], "size": [1, 1.5]},
                      {"number": "2", "at": [1.5, 0], "size": [1, 1.5]}])
    assert made["pads"] == 2
    e = call(app, "fp_edit_pads", lib_id="myfp:Pads2", project=pro,
             set=[{"number": "2", "at": [2.5, 0]}],
             add=[{"number": "3", "at": [0, 2], "size": 1.2, "drill": 0.6}])
    assert {p["number"] for p in e["pad_list"]} == {"1", "2", "3"}
    assert e["courtyard_bbox_mm"][2] >= 3.0
    m = call(app, "fp_set_fields", lib_id="myfp:Pads2", project=pro, description="two pads",
             model="${KIPRJMOD}/x.step", model_rotate=[0, 0, 90])
    assert m["description"] == "two pads" and m["models"] == ["${KIPRJMOD}/x.step"]
    call(app, "fp_copy", source="Resistor_SMD:R_0603_1608Metric", lib="myfp",
         name="R_0603_mine", project=pro)
    call(app, "fp_delete", lib_id="myfp:Pads2", project=pro)
    names = call(app, "fp_list", lib="myfp", project=pro)["footprints"]
    assert "Pads2" not in names and "R_0603_mine" in names

    shot = asyncio.run(app.mcp.call_tool("screenshot", {
        "target": "footprint", "item": "myfp:SOT-23-6", "path": pro}))
    assert any(c.type == "image" for c in shot.content)

    # symbol ↔ footprint
    call(app, "sym_create", lib="mysym", name="BUCK1", pin_table=TABLE,
         footprint="myfp:SOT-23-6", project=pro)
    ok = call(app, "sym_check", lib_id="mysym:BUCK1", project=pro)
    assert ok["ok"]
    bad = call(app, "sym_check", lib_id="mysym:BUCK1", footprint="myfp:SOT-23", project=pro)
    assert not bad["ok"] and bad["pins_without_pad"] == ["4", "5", "6"]

    # the new parts are usable in the project's schematic
    sch = project["sch"]
    u = call(app, "sch_place_symbol", schematic=sch, lib_id="mysym:BUCK1")
    assert u["ref"] == "U1"
    call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R",
         footprint="myfp:SOT-23")
    check = call(app, "sym_check", schematic=sch)
    assert check["checked"] == 2 and check["with_problems"] == 1
    assert check["problems"][0]["ref"] == "R1"
    assert check["problems"][0]["pads_without_pin"] == ["3"]


def test_global_table(app, tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    lib = tmp_path / "shared.pretty"
    lib.mkdir()
    out = call(app, "lib_add", kind="fp", path=str(lib), nickname="shared", scope="global")
    text = (tmp_path / "cfg" / "10.0" / "fp-lib-table").read_text()
    assert '(name "KiCad") (type "Table")' in text and str(lib) in text
    assert out["uri"] == str(lib)
    again = call(app, "lib_add", kind="fp", path=str(lib), nickname="shared", scope="global")
    assert again["already_present"]
    names = {e["name"] for e in call(app, "lib_tables_get", kind="fp")["libraries"]}
    assert "shared" in names and "Resistor_SMD" in names
    call(app, "lib_remove", kind="fp", nickname="shared", scope="global")
    assert "shared" not in (tmp_path / "cfg" / "10.0" / "fp-lib-table").read_text()
