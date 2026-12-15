"""sch_simulate through the MCP layer on KiCad's simulation demos (needs kicad-cli
and ngspice)."""

import asyncio
import json
import shutil

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(
    shutil.which("kicad-cli") is None or shutil.which("ngspice") is None,
    reason="needs kicad-cli and ngspice")


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    texts = [c.text for c in result.content if c.type == "text"]
    out = json.loads(texts[-1])
    out["_images"] = sum(c.type == "image" for c in result.content)
    return out


def error(app, _tool, **args):
    with pytest.raises(Exception) as e:
        call(app, _tool, **args)
    text = str(e.value)
    return json.loads(text[text.index("{"):])["error"]


@pytest.fixture
def app():
    return build_app(Config(profile="read"))


def test_schematic_directive_and_workbook_traces(app, demo):
    d = demo("simulation/rectifier")
    out = call(app, "sch_simulate", schematic=str(d / "rectifier.kicad_sch"), points=5)
    assert out["analysis"] == "tran 1u 10m" and out["from"] == "schematic"
    assert out["_images"] == 1
    tr = {t["name"]: t for t in out["traces"]}
    assert set(tr) == {"V(/rect_out)", "V(/signal_in)"}
    assert tr["V(/signal_in)"]["stats"]["rms"] == pytest.approx(0.7071, rel=1e-3)
    assert 0.3 < tr["V(/rect_out)"]["stats"]["final"] < 0.45
    assert len(tr["V(/signal_in)"]["samples"]) == 5


def test_ac_with_subcircuit_model(app, demo):
    d = demo("simulation/sallen_key")
    out = call(app, "sch_simulate", schematic=str(d / "sallen_key.kicad_sch"), plot=False,
               probes=["V(/lowpass)"])
    assert out["analysis"].startswith("ac dec")
    (t,) = out["traces"]
    assert t["stats"]["minus_3db_hz"][0] == pytest.approx(1020, rel=0.05)
    assert any("control" in w for w in out["warnings"])


def test_op_and_dc_sweep_with_currents(app, demo):
    d = demo("simulation/rectifier")
    sch = str(d / "rectifier.kicad_sch")
    op = call(app, "sch_simulate", schematic=sch, analysis="op")
    assert "V(/rect_out)" in op["node_voltages"] and "I(V1)" in op["currents"]
    out = call(app, "sch_simulate", schematic=sch, analysis="dc", source="V1", start=-1,
               stop=1, step=0.01, probes=["/rect_out", "I(D1)", "V(/signal_in,/rect_out)"],
               plot=False)
    tr = {t["name"]: t for t in out["traces"]}
    assert tr["I(D1)"]["unit"] == "A" and tr["I(D1)"]["stats"]["max"] > 1e-6
    assert tr["V(/signal_in,/rect_out)"]["stats"]["at_start"] == pytest.approx(-1, abs=1e-3)
    assert error(app, "sch_simulate", schematic=sch, analysis="dc", source="R1", start=0,
                 stop=1, step=0.1)["code"] == "not_found"
    assert error(app, "sch_simulate", schematic=sch, probes=["/nope"])["code"] == "not_found"


def test_workbook_analysis_and_model_data_file(app, demo):
    d = demo("simulation/up-down-counter")
    out = call(app, "sch_simulate", schematic=str(d / "up-down-c.kicad_sch"), plot=False,
               points=0)
    assert out["from"] == "simulator workbook" and out["analysis"].startswith("tran")
    assert {t["name"] for t in out["traces"]} >= {"V(/clk)"}


def test_parts_without_model_are_listed(app, demo):
    d = demo("pic_programmer")
    err = error(app, "sch_simulate", schematic=str(d / "pic_programmer.kicad_sch"))
    assert err["code"] == "no_sim_model"
    assert {"U4", "J1", "Q1"} <= set(err["details"]["parts"])
