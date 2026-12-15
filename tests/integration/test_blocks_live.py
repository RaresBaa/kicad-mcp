"""Design block layouts against KiCad's multichannel demo: a block saved from CH1 lays
out CH2 exactly as the demo has it."""

import asyncio
import json
import os
import shutil
from dataclasses import replace

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(
    not (shutil.which("pcbnew") and shutil.which("xvfb-run")), reason="needs pcbnew and xvfb-run")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from conftest import headless_pcbnew, kicad_share
    share = kicad_share()
    if share is None or not (share / "demos" / "multichannel").is_dir():
        pytest.skip("KiCad multichannel demo not found")
    root = tmp_path_factory.mktemp("blocks")
    proj = root / "multichannel"
    shutil.copytree(share / "demos" / "multichannel", proj)
    for p in [proj, *proj.rglob("*")]:
        p.chmod(p.stat().st_mode | 0o200)
    old = os.environ.get("KICAD_CONFIG_HOME")
    os.environ["KICAD_CONFIG_HOME"] = str(root / "mcp-cfg")
    try:
        with headless_pcbnew(root, proj / "multichannel_mixer.kicad_pcb") as (sock, _):
            yield build_app(replace(Config.from_env("full"), api_socket=sock)), root, proj
    finally:
        if old is None:
            os.environ.pop("KICAD_CONFIG_HOME", None)
        else:
            os.environ["KICAD_CONFIG_HOME"] = old


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    return json.loads(result.content[0].text)


def layout(app, sheet):
    from kicad_mcp.services import live
    b = app.ipc.board()
    with app.ipc.mapped():
        return {fp.proto.symbol_path.path[-1].value: (
            live.ref_of(fp), fp.position.x, fp.position.y, fp.orientation.degrees, fp.layer,
            fp.proto.reference_field.text.text.position.x_nm,
            fp.proto.reference_field.text.text.position.y_nm,
            fp.proto.reference_field.text.text.attributes.angle.value_degrees)
            for fp in b.get_footprints() if fp.proto.symbol_sheet_name == sheet}


def routing(app):
    b = app.ipc.board()
    with app.ipc.mapped():
        return len(b.get_tracks()) + len(b.get_vias())


def turn(a, b):
    return min((a - b) % 360, (b - a) % 360)


def test_block_lays_out_a_disturbed_channel(env):
    app, root, proj = env
    saved = call(app, "block_save", schematic=str(proj), sheet="CH1", name="strip",
                 library=str(root / "lib" / "mine.kicad_blocks"), link=False)
    assert saved["layout"]["footprints"] == 26 and saved["layout"]["tracks"] > 50
    status = call(app, "block_list")
    assert [b["block"] for b in status["blocks"]] == ["mine:strip"]

    ch2 = layout(app, "/CH2/")
    count = routing(app)
    dry = call(app, "block_place_layout", sheet="CH2", block="mine:strip", dry_run=True)
    assert dry["footprints"] == 26 and dry["routing_items"] > 50 and not dry["changed"]
    anchor = dry["anchor"]
    moved = sorted(v[0] for v in ch2.values() if v[0] != anchor)
    steps = call(app, "pcb_move", refs=moved[:8], by=[3, 7])["undo_steps"]
    for v in ch2.values():
        if v[0] in moved[8:10]:
            steps += call(app, "pcb_move", refs=[v[0]],
                          side="top" if v[4] == 34 else "bottom")["undo_steps"]

    out = call(app, "block_place_layout", sheet="CH2", block="mine:strip")
    assert out["footprints"] == 26 and out["replaced_items"] > 0
    after = layout(app, "/CH2/")
    for key, (ref, x, y, deg, layer, fx, fy, fdeg) in ch2.items():
        r2, x2, y2, deg2, layer2, fx2, fy2, fdeg2 = after[key]
        assert abs(x2 - x) <= 1000 and abs(y2 - y) <= 1000, ref
        assert turn(deg2, deg) < 0.01, ref
        assert layer2 == layer, ref
        assert abs(fx2 - fx) <= 1000 and abs(fy2 - fy) <= 1000, f"{ref} reference text"
        assert turn(fdeg2, fdeg) < 0.01, f"{ref} reference text angle"
    assert routing(app) == count
    call(app, "pcb_undo", steps=out["undo_steps"] + steps)
    assert layout(app, "/CH2/") == ch2


def test_block_moved_and_turned(env):
    app, root, proj = env
    if not (root / "lib" / "mine.kicad_blocks" / "strip.kicad_block").exists():
        call(app, "block_save", schematic=str(proj), sheet="CH1", name="strip",
             library=str(root / "lib" / "mine.kicad_blocks"), link=False)
    ch1, ch2 = layout(app, "/CH1/"), layout(app, "/CH2/")
    out = call(app, "block_place_layout", sheet="CH2", block="mine:strip", at=[100, 240],
               rotation=90)
    anchor_key = next(k for k, v in ch2.items() if v[0] == out["anchor"])
    after = layout(app, "/CH2/")
    ox, oy = ch1[anchor_key][1], ch1[anchor_key][2]
    for k, v in ch1.items():
        dx, dy = v[1] - ox, v[2] - oy
        want = (100_000_000 + dy, 240_000_000 - dx)
        assert abs(after[k][1] - want[0]) <= 1000 and abs(after[k][2] - want[1]) <= 1000, v[0]
        assert turn(after[k][3], v[3] + 90) < 0.01, v[0]
    assert out["drc"]["unconnected"] < 100
    call(app, "pcb_undo", steps=out["undo_steps"])
    assert layout(app, "/CH2/") == ch2


def test_block_zones(env):
    """Copper zones and keepouts in a block arrive with their settings."""
    app, root, proj = env
    lib = root / "lib" / "zones.kicad_blocks"
    call(app, "block_save", schematic=str(proj), sheet="CH1", name="z", library=str(lib),
         link=False)
    pcb = lib / "z.kicad_block" / "z.kicad_pcb"
    from kicad_mcp.services import blocks
    lay = blocks.read_layout(pcb.read_text())
    own = sorted({lay.nets.of(n) for n in lay.items if lay.nets.of(n)})[0]
    a = lay.parts[0]
    x, y = a.at[0] / 1e6, a.at[1] / 1e6
    square = " ".join(f"(xy {x + dx} {y + dy})" for dx, dy in ((-2, -2), (2, -2), (2, 2), (-2, 2)))
    zones = (
        f'\t(zone (net_name "{own}") (layers "F.Cu" "B.Cu") (uuid "11111111-2222-3333-4444-555555555555")'
        f' (name "pour") (hatch edge 0.5) (priority 3) (connect_pads yes (clearance 0.3))'
        f' (min_thickness 0.2) (fill yes (thermal_gap 0.4) (thermal_bridge_width 0.35))'
        f' (polygon (pts {square})))\n'
        f'\t(zone (net 0) (net_name "") (layer "F.Cu") (uuid "11111111-2222-3333-4444-666666666666")'
        f' (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25)'
        f' (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed)'
        f' (footprints allowed)) (polygon (pts {square})))\n')
    text = pcb.read_text()
    cut = text.rstrip().rindex(")")
    pcb.write_text(text[:cut] + zones + ")\n")
    before = _zone_ids(app)
    out = call(app, "block_place_layout", sheet="CH2", block="zones:z", check=False)
    assert "not_copied" not in out
    new = [z for z in _zones(app) if z.id.value not in before]
    from kipy.proto.board import board_types_pb2 as t
    pour = next(z for z in new if z.proto.type == t.ZT_COPPER)
    keep = next(z for z in new if z.proto.type == t.ZT_RULE_AREA)
    cs = pour.proto.copper_settings
    assert pour.proto.name == "pour" and pour.proto.priority == 3
    assert sorted(pour.proto.layers) == [3, 34]
    assert cs.connection.zone_connection == t.ZCS_FULL
    assert cs.clearance.value_nm == 300_000 and cs.min_thickness.value_nm == 200_000
    assert cs.connection.thermal_spokes.gap.value_nm == 400_000
    assert cs.net.name and cs.net.name != own
    ra = keep.proto.rule_area_settings
    assert ra.keepout_tracks and ra.keepout_vias and not ra.keepout_pads
    assert len(pour.proto.outline.polygons[0].outline.nodes) == 4
    call(app, "pcb_undo", steps=out["undo_steps"])
    assert _zone_ids(app) == before


def _zones(app):
    b = app.ipc.board()
    with app.ipc.mapped():
        return list(b.get_zones())


def _zone_ids(app):
    return {z.id.value for z in _zones(app)}
