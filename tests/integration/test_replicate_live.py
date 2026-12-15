"""pcb_replicate_layout against KiCad's multichannel demo, whose four channels are laid out alike."""

import asyncio
import json
import shutil
from dataclasses import replace

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(
    not (shutil.which("pcbnew") and shutil.which("xvfb-run")), reason="needs pcbnew and xvfb-run")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from conftest import headless_pcbnew, kicad_share
    share = kicad_share()
    if share is None or not (share / "demos" / "multichannel").is_dir():
        pytest.skip("KiCad multichannel demo not found")
    root = tmp_path_factory.mktemp("replicate")
    proj = root / "multichannel"
    shutil.copytree(share / "demos" / "multichannel", proj)
    for p in [proj, *proj.rglob("*")]:
        p.chmod(p.stat().st_mode | 0o200)
    with headless_pcbnew(root, proj / "multichannel_mixer.kicad_pcb") as (sock, _):
        yield build_app(replace(Config.from_env("full"), api_socket=sock))


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    return json.loads(result.content[0].text)


def layout(app, sheet):
    from kicad_mcp.services import live
    b = app.ipc.board()
    with app.ipc.mapped():
        return {fp.proto.symbol_path.path[-1].value: (live.ref_of(fp), fp.position.x,
                                                      fp.position.y, fp.orientation.degrees,
                                                      fp.layer)
                for fp in b.get_footprints() if fp.proto.symbol_sheet_name == sheet}


def routing(app):
    b = app.ipc.board()
    with app.ipc.mapped():
        return len(b.get_tracks()) + len(b.get_vias())


def test_dry_run_matches_channels(app):
    out = call(app, "pcb_replicate_layout", source="CH1", dry_run=True)
    assert out["source_sheet"] == "/CH1/" and not out["changed"]
    assert [c["sheet"] for c in out["copies"]] == ["/CH2/", "/CH3/", "/CH4/"]
    for c in out["copies"]:
        assert c["footprints"] == 26 and c["routing_items"] > 50
        assert "not_in_copy" not in c and "net_conflicts" not in c


def test_restores_a_disturbed_channel(app):
    from kicad_mcp.services.live import require_live
    from kicad_mcp.services.sources import drc_summary
    ch2 = layout(app, "/CH2/")
    count = routing(app)
    before = drc_summary(app.cli, app.ipc, require_live(app, None))
    anchor = call(app, "pcb_replicate_layout", source="CH1", targets=["CH2"],
                  dry_run=True)["anchor"]
    moved = sorted(r for r, *_ in ch2.values() if r != _counterpart(app, anchor))
    steps = call(app, "pcb_move", refs=moved[:8], by=[3, 7])["undo_steps"]
    for r, *_, layer in ch2.values():
        if r in moved[8:10]:
            steps += call(app, "pcb_move", refs=[r],
                          side="top" if layer == 34 else "bottom")["undo_steps"]
    out = call(app, "pcb_replicate_layout", source="CH1", targets=["CH2"])
    c = out["copies"][0]
    assert c["footprints"] == 26 and c["replaced_items"] > 0
    after = layout(app, "/CH2/")
    for key, (ref, x, y, deg, layer) in ch2.items():
        r2, x2, y2, deg2, layer2 = after[key]
        assert abs(x2 - x) <= 1000 and abs(y2 - y) <= 1000, ref
        assert min((deg2 - deg) % 360, -(deg2 - deg) % 360) < 0.01, ref
        assert layer2 == layer, ref
    assert routing(app) == count
    assert out["drc"]["unconnected"] <= before["unconnected"]
    call(app, "pcb_undo", steps=out["undo_steps"] + steps)
    assert layout(app, "/CH2/") == ch2


def _counterpart(app, ref):
    ch1 = layout(app, "/CH1/")
    ch2 = layout(app, "/CH2/")
    key = next(k for k, v in ch1.items() if v[0] == ref)
    return ch2[key][0]


def test_moved_and_turned_copy(app):
    import math

    from kicad_mcp.services.live import require_live
    ch1, ch2 = layout(app, "/CH1/"), layout(app, "/CH2/")
    anchor = call(app, "pcb_replicate_layout", source="CH1", targets=["CH2"],
                  dry_run=True)["anchor"]
    key = next(k for k, v in ch1.items() if v[0] == anchor)
    steps = call(app, "pcb_move", refs=[ch2[key][0]], to=[100, 240],
                 rotate_by=90)["undo_steps"]
    out = call(app, "pcb_replicate_layout", source="CH1", targets=["CH2"])
    after = layout(app, "/CH2/")
    ox, oy = ch1[key][1], ch1[key][2]
    for k, (ref, x, y, deg, layer) in ch1.items():
        dx, dy = x - ox, y - oy
        # 90 degrees counter-clockwise on screen, y pointing down
        want = (100_000_000 + dy, 240_000_000 - dx)
        r2, x2, y2, deg2, layer2 = after[k]
        assert abs(x2 - want[0]) <= 1000 and abs(y2 - want[1]) <= 1000, ref
        assert min((deg2 - deg - 90) % 360, -(deg2 - deg - 90) % 360) < 0.01, ref
        assert layer2 == layer, ref
    b = app.ipc.board()
    with app.ipc.mapped():
        fps = list(b.get_footprints())
    mine = {f.id.value for f in fps if f.proto.symbol_sheet_name == "/CH2/"}
    owners: dict[str, set[str]] = {}
    for f in fps:
        for pad in f.definition.pads:
            owners.setdefault(pad.net.name, set()).add(f.id.value)
    local = {n for n, o in owners.items() if n and o <= mine}
    assert len(local) > 5
    from kicad_mcp.services.sources import board_file_for_cli
    with board_file_for_cli(app.ipc, require_live(app, None)) as path:
        report = app.cli.drc(path, schematic_parity=False)
    text = json.dumps(report.get("unconnected_items", []))
    assert not [n for n in local if f"[{n}]" in text]
    assert math.isfinite(out["drc"]["unconnected"])
    call(app, "pcb_undo", steps=out["undo_steps"] + steps)
    assert layout(app, "/CH2/") == ch2
