"""Fab rules, fab packages and project portability through the MCP layer."""

import asyncio
import csv
import json
import shutil
import uuid
import zipfile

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


def test_fab_rules(app, demo):
    d = demo("pic_programmer")
    pro = str(d / "pic_programmer.kicad_pro")
    (d / "pic_programmer.kicad_dru").write_text(
        '(version 1)\n(rule "mine" (constraint clearance (min 0.3mm)) (condition "A.NetClass == \'HV\'"))\n')
    out = call(app, "prj_fab_rules", project=pro, fab="jlcpcb")
    assert out["layers"] == 2 and out["board_rules"]["min_track_width"]["now"] == 0.1
    rules = json.loads((d / "pic_programmer.kicad_pro").read_text())["board"]["design_settings"]["rules"]
    assert rules["min_via_diameter"] == 0.25 and rules["min_copper_edge_clearance"] == 0.2
    dru = (d / "pic_programmer.kicad_dru").read_text()
    assert '"mine"' in dru and "fab: jlcpcb PTH annular ring" in dru
    # switching fabs replaces the fab rules and keeps the user's
    call(app, "prj_fab_rules", project=pro, fab="oshpark")
    dru = (d / "pic_programmer.kicad_dru").read_text()
    assert "fab: jlcpcb" not in dru and "fab: oshpark" in dru and '"mine"' in dru
    assert call(app, "pcb_drc", board=pro)["errors"] == 0

    # KiCad would ignore a broken rules file without a word: refused, nothing written
    before = (d / "pic_programmer.kicad_pro").read_text()
    (d / "pic_programmer.kicad_dru").write_text('(version 1)\n(rule "bad" (constraint wat (min 1mm)))\n')
    err = error(app, "prj_fab_rules", project=pro, fab="pcbway")
    assert err["code"] == "verify_failed"
    assert (d / "pic_programmer.kicad_pro").read_text() == before


def test_fab_package(app, demo, tmp_path):
    d = demo("pic_programmer")
    pro = str(d / "pic_programmer.kicad_pro")
    out = call(app, "fab_package", output=str(tmp_path / "jlc"), board=pro, fab="jlcpcb",
               assembly=True)
    assert out["drc"]["errors"] == 0
    names = zipfile.ZipFile(out["zip"]).namelist()
    assert len(names) == len(set(names))
    assert any(n.endswith(".gtl") for n in names) and any(n.endswith("PTH.drl") for n in names)
    assert any(n.endswith("Edge_Cuts.gm1") for n in names)
    bom = list(csv.reader(open(out["bom"])))
    assert bom[0] == ["Comment", "Designator", "Footprint", "JLCPCB Part #"]
    cpl = list(csv.DictReader(open(out["placement"])))
    assert set(cpl[0]) == {"Designator", "Mid X", "Mid Y", "Layer", "Rotation"}
    assert cpl[0]["Mid X"].endswith("mm") and cpl[0]["Layer"] in ("Top", "Bottom")
    assert "JP1" in out["not_fitted"]  # DNP parts stay out
    assert all(r["Designator"] != "JP1" for r in cpl)
    assert any("JLCPCB/LCSC" in w for w in out["warnings"])


BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "test")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(9 "F.Adhes" user "F.Adhesive")
\t\t(11 "B.Adhes" user "B.Adhesive")
\t\t(13 "F.Paste" user)
\t\t(15 "B.Paste" user)
\t\t(5 "F.SilkS" user "F.Silkscreen")
\t\t(7 "B.SilkS" user "B.Silkscreen")
\t\t(1 "F.Mask" user)
\t\t(3 "B.Mask" user)
\t\t(25 "Edge.Cuts" user)
\t\t(31 "F.CrtYd" user "F.Courtyard")
\t\t(29 "B.CrtYd" user "B.Courtyard")
\t\t(35 "F.Fab" user)
\t\t(33 "B.Fab" user)
\t)
\t(setup)
\t(net 0 "")
%s)
"""


def _board_footprint(lib_text: str, lib_id: str, ref: str, sym_uuid: str, x: float) -> str:
    from kicad_mcp.backends import sexpr
    node = sexpr.parse(lib_text).root
    node.atoms()[0].set(lib_id)
    for p in node.lists("property"):
        if p.value(0) == "Reference":
            p.items[2].set(ref)
    for key in ("version", "generator", "generator_version"):
        child = node.find(key)
        if child is not None:
            node.remove(child)
    text = node.to_str()
    head = f'(footprint "{lib_id}"'
    return text.replace(head, f'{head}\n\t(layer "F.Cu")\n\t(uuid "{uuid.uuid4()}")\n'
                              f'\t(at {x} 50)\n\t(path "/{sym_uuid}")', 1)


def test_make_portable(app, tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    ext = tmp_path / "elsewhere"
    ext.mkdir()
    (ext / "part.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n")
    call(app, "lib_create", kind="sym", path=str(ext / "ext.kicad_sym"), scope="global",
         nickname="ext")
    call(app, "lib_create", kind="fp", path=str(ext / "ext.pretty"), scope="global",
         nickname="extfp")
    call(app, "sym_create", lib="ext", name="WIDGET", reference="U",
         pins=[{"number": "1", "name": "A", "type": "input"},
               {"number": "2", "name": "B", "type": "output"}])
    call(app, "fp_generate", lib="extfp", kind="chip", params={"size": "0603"},
         model=str(ext / "part.step"))

    made = call(app, "prj_create", folder=str(tmp_path / "proj"), name="proj")
    sch, pro = made["schematic"], made["project"]
    u1 = call(app, "sch_place_symbol", schematic=sch, lib_id="ext:WIDGET",
              footprint="extfp:R_0603_1608Metric")
    r1 = call(app, "sch_place_symbol", schematic=sch, lib_id="Device:R",
              footprint="Resistor_SMD:R_0603_1608Metric")
    call(app, "sch_connect", schematic=sch, pins=["U1.2", "R1.1"], net="SIG")
    lib_text = (ext / "ext.pretty" / "R_0603_1608Metric.kicad_mod").read_text()
    fps = (_board_footprint(lib_text, "extfp:R_0603_1608Metric", "U1", u1["uuid"], 50)
           + _board_footprint(lib_text, "Resistor_SMD:R_0603_1608Metric", "R1", r1["uuid"], 60))
    (tmp_path / "proj" / "proj.kicad_pcb").write_text(BOARD % fps)

    chk = call(app, "prj_check_portable", project=pro)
    assert not chk["portable"]
    kinds = {(i["kind"], i.get("library") or i.get("model")) for i in chk["issues"]}
    assert ("symbol_library", "ext") in kinds and ("footprint_library", "extfp") in kinds
    assert ("3d_model", str(ext / "part.step")) in kinds
    assert error(app, "prj_archive", project=pro)["code"] == "invalid_argument"

    nets_before = {n["name"]: sorted(n["pins"]) for n in
                   call(app, "sch_nets", schematic=sch)["nets"]}
    out = call(app, "prj_make_portable", project=pro)
    assert out["portable"], out
    assert out["symbols"] == {"ext:WIDGET": "proj-lib:WIDGET"}
    assert out["footprints"] == {"extfp:R_0603_1608Metric": "proj-lib:R_0603_1608Metric"}
    assert list(out["models"].values()) == ["${KIPRJMOD}/proj-lib.3dshapes/part.step"]
    assert (tmp_path / "proj" / "proj-lib.3dshapes" / "part.step").exists()
    nets_after = {n["name"]: sorted(n["pins"]) for n in
                  call(app, "sch_nets", schematic=sch)["nets"]}
    assert nets_after == nets_before
    sym = call(app, "sch_get_symbol", schematic=sch, ref="U1")
    assert sym["lib_id"] == "proj-lib:WIDGET"
    board = (tmp_path / "proj" / "proj.kicad_pcb").read_text()
    assert '"proj-lib:R_0603_1608Metric"' in board and "${KIPRJMOD}/proj-lib.3dshapes" in board

    # the copies are what other machines see: drop the global libraries
    call(app, "lib_remove", kind="sym", nickname="ext", scope="global")
    call(app, "lib_remove", kind="fp", nickname="extfp", scope="global")
    assert call(app, "prj_check_portable", project=pro)["portable"]
    arc = call(app, "prj_archive", project=pro)
    names = zipfile.ZipFile(arc["archive"]).namelist()
    assert "proj/proj-lib.pretty/R_0603_1608Metric.kicad_mod" in names
    assert "proj/proj-lib.3dshapes/part.step" in names
    assert not any(n.endswith(".lck") for n in names)


SKIDL = """
from skidl import *
vin, gnd, v33, mid = Net("VIN"), Net("GND"), Net("+3V3"), Net("MID")
u = Part("Regulator_Linear", "AMS1117-3.3")
cin = Part("Device", "C", value="10u")
vin += u["VI"], cin[1]
gnd += u["GND"], cin[2]
v33 += u["VO"]
op = Part("Amplifier_Operational", "LM358")
r1, r2 = Part("Device", "R", value="10k"), Part("Device", "R", value="10k")
r1[1] += v33
mid += r1[2], r2[1], op[3]
r2[2] += gnd
op[1] += op[2]
op[8] += v33
op[4] += gnd
op[5] += NC; op[6] += NC; op[7] += NC
print("parts", len(default_circuit.parts))
"""


def test_sch_from_skidl(app, tmp_path):
    from kicad_mcp import errors
    from kicad_mcp.services import skidlimport
    try:
        skidlimport.python()
    except errors.KicadError:
        pytest.skip("no Python with SKiDL")
    sch = call(app, "prj_create", folder=str(tmp_path / "p"), name="p")["schematic"]
    r = call(app, "sch_from_skidl", schematic=sch, code=SKIDL)
    # LM358 is three symbols (two amplifiers and the power unit).
    assert r["parts"] == 5 and r["symbols"] == 7 and r["no_connects"] == 3
    assert r["power_nets"] == ["+3V3", "GND"] and r["unconnected_count"] == 0
    assert r["output"] == ["parts 5"]
    nets = {n["name"]: sorted(n["pins"]) for n in call(app, "sch_nets", schematic=sch)["nets"]}
    assert nets["/MID"] == ["R1.2", "R2.1", "U2.3"]
    assert nets["+3V3"] == ["R1.1", "U1.2", "U2.8"]
    assert sorted(n for k, n in nets.items() if "U2.1" in n) == [["U2.1", "U2.2"]]

    again = call(app, "sch_from_skidl", schematic=sch, code=SKIDL)
    assert again["renamed"]["U2"] == "U4" and again["renamed"]["R1"] == "R3"
    assert again["renamed_nets"] == {"N$1": "N$2"}
    assert "MID" in again["joined_existing_nets"]
    nets = {n["name"]: sorted(n["pins"]) for n in call(app, "sch_nets", schematic=sch)["nets"]}
    assert nets["/MID"] == ["R1.2", "R2.1", "R3.2", "R4.1", "U2.3", "U4.3"]

    bad = error(app, "sch_from_skidl", schematic=sch, code="from skidl import *\n1/0\n")
    assert "ZeroDivisionError" in bad["message"] and bad["details"]["line"] == 2
