"""Design blocks through the MCP layer, on files: save a channel of KiCad's
multichannel demo, place it twice in a new project, change the library, sync."""

import asyncio
import json
import shutil
import stat

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("KICAD_MCP_USER_LIB", str(tmp_path / "mylibs"))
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
def demo_copy(tmp_path):
    from conftest import kicad_share
    share = kicad_share()
    if share is None or not (share / "demos" / "multichannel").is_dir():
        pytest.skip("KiCad multichannel demo not found")
    dst = tmp_path / "multichannel"
    shutil.copytree(share / "demos" / "multichannel", dst)
    for p in [dst, *dst.rglob("*")]:
        p.chmod(p.stat().st_mode | stat.S_IWUSR)
    return dst


def test_save_place_status_sync(app, demo_copy, tmp_path):
    saved = call(app, "block_save", schematic=str(demo_copy), sheet="CH1", name="channel",
                 description="mixer channel", keywords="audio opamp")
    assert saved["block"] == "mylibs:channel"
    assert saved["registered"]["nickname"] == "mylibs"
    assert saved["layout"]["footprints"] == 26
    assert saved["link"]["sheet"] == "CH1"
    found = call(app, "block_list", query="opamp")["blocks"]
    assert [b["block"] for b in found] == ["mylibs:channel"] and found[0]["layout"]
    src = call(app, "block_status", schematic=str(demo_copy))["copies"]
    assert [(c["sheet"], c["schematic"], c["placement"]["layout"]) for c in src] == [
        ("/CH1/", "up to date", "matches")]
    assert error(app, "block_save", schematic=str(demo_copy), sheet="CH1",
                 name="channel")["code"] == "invalid_argument"

    made = call(app, "prj_create", folder=str(tmp_path / "new"), name="new")
    sch = made["schematic"]
    one = call(app, "block_place", schematic=sch, block="channel")
    two = call(app, "block_place", schematic=sch, block="mylibs:channel")
    assert (one["sheet"], one["shared_file"]) == ("channel", False)
    assert (two["sheet"], two["shared_file"]) == ("channel_2", True)
    assert one["pins"] == two["pins"] and "next" in one
    syms = call(app, "sch_list_symbols", schematic=sch, include_power=True)["symbols"]
    assert syms and not [s for s in syms if "?" in s["ref"]]
    per_sheet = {}
    for s in syms:
        per_sheet.setdefault(s["sheet"], set()).add(s["ref"])
    a, b = per_sheet.values()
    assert len(a) == len(b) and not a & b
    status = call(app, "block_status", schematic=sch)["copies"]
    assert [c["schematic"] for c in status] == ["up to date", "up to date"]

    blk = tmp_path / "mylibs" / "mylibs.kicad_blocks" / "channel.kicad_block" / "channel.kicad_sch"
    text = blk.read_text()
    marker = '(property "Value" "R1206_10K_1%_0.25W_100PPM"'
    # a placed symbol's value, not the library cache's (which is indented deeper)
    i = text.index(marker, text.index("\n\t(symbol\n"))
    blk.write_text(text[:i] + marker.replace("10K", "12K") + text[i + len(marker):])
    status = call(app, "block_status", schematic=sch)["copies"]
    assert status[0]["schematic"] == "differs"
    changed = status[0]["differences"]["symbols_changed"]
    assert len(changed) == 1 and changed[0]["changed"] == ["Value"]

    dry = call(app, "block_sync", schematic=sch, sheet="channel")
    assert dry["dry_run"] and dry["instances"] == ["/channel/", "/channel_2/"]
    done = call(app, "block_sync", schematic=sch, sheet="channel", dry_run=False)
    assert done["changed"] and not done["new_references"]
    after = call(app, "sch_list_symbols", schematic=sch, include_power=True)["symbols"]
    assert sorted(s["ref"] for s in after) == sorted(s["ref"] for s in syms)
    assert sum(1 for s in after if s["value"].startswith("R1206_12K")) == 2
    status = call(app, "block_status", schematic=sch)["copies"]
    assert [c["schematic"] for c in status] == ["up to date", "up to date"]


def test_needs_a_library(app, demo_copy, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_USER_LIB")
    e = error(app, "block_save", schematic=str(demo_copy), sheet="CH1")
    assert e["code"] == "invalid_argument" and "KICAD_MCP_USER_LIB" in e["hint"]
    assert error(app, "block_save", schematic=str(demo_copy), sheet="Root")["code"] == "not_found"
