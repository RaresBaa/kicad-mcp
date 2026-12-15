import json
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


def kicad_share() -> Path | None:
    """KiCad's share/kicad (demos, templates), found through the kicad-cli wrapper."""
    if env := os.environ.get("KICAD_MCP_TEST_SHARE"):
        return Path(env)
    exe = shutil.which("kicad-cli")
    if not exe:
        return None
    real = Path(os.path.realpath(exe))
    candidates = [real.parent.parent / "share" / "kicad"]
    try:
        head = real.read_bytes()[:65536].decode("utf-8", "replace")
        candidates += [Path(m) / "share" / "kicad"
                       for m in re.findall(r"(/nix/store/[a-z0-9]+-kicad-base-[^/'\"\s]+)", head)]
    except OSError:
        pass
    for c in candidates:
        if (c / "demos").is_dir():
            return c
    return None


@pytest.fixture
def demo(tmp_path):
    """Copy a KiCad demo project into tmp_path and return its folder."""
    share = kicad_share()
    if share is None:
        pytest.skip("KiCad demos not found (needs kicad-cli on PATH)")

    def copy(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(share / "demos" / name, dst)
        for p in [dst, *dst.rglob("*")]:
            p.chmod(p.stat().st_mode | stat.S_IWUSR)
        return dst
    return copy


@contextmanager
def headless_pcbnew(root: Path, board: Path):
    """pcbnew on board under Xvfb with the API on; yields (socket URL, DISPLAY).

    It gets its own config folder and TMPDIR (its socket), so a KiCad the user is
    running is never touched. Skips the test when it does not start.
    """
    cfg = root / "cfg" / "10.0"
    cfg.mkdir(parents=True)
    (cfg / "kicad_common.json").write_text(json.dumps(
        {"api": {"enable_server": True},
         "do_not_show_again": {"data_collection_prompt": True, "update_check_prompt": True}}))
    # Without both prompts answered and the library tables, KiCad opens its setup wizard.
    from kicad_mcp import paths
    template = paths.path_vars(None).get(f"KICAD{paths.KICAD_MAJOR}_TEMPLATE_DIR")
    for table in ("sym-lib-table", "fp-lib-table", "design-block-lib-table"):
        src = Path(template or "") / table
        name = table.split("-lib")[0].replace("-", "_")
        (cfg / table).write_text(src.read_text() if src.is_file() else
                                 f"({name}_lib_table\n  (version 7)\n)\n")
    tmp = root / "tmp"
    tmp.mkdir()
    env = {**os.environ, "KICAD_CONFIG_HOME": str(root / "cfg"), "TMPDIR": str(tmp),
           "GDK_BACKEND": "x11"}  # on Wayland, stay inside Xvfb instead of the user's desktop
    env.pop("WAYLAND_DISPLAY", None)
    display = root / "display"
    proc = subprocess.Popen(["xvfb-run", "-a", "-s", "-screen 0 1600x1000x24", "sh", "-c",
                             'echo "$DISPLAY" > "$0"; exec pcbnew "$1"', str(display), str(board)],
                            env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    sock = tmp / "kicad" / "api.sock"
    try:
        from kipy import KiCad
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if sock.exists():
                try:
                    KiCad(socket_path=f"ipc://{sock}", client_name="t", timeout_ms=3000).get_board()
                    break
                except Exception:  # noqa: BLE001 - still starting
                    pass
            time.sleep(0.5)
        else:
            pytest.skip("headless pcbnew did not start")
        yield f"ipc://{sock}", display.read_text().strip()
    finally:
        os.killpg(proc.pid, 15)
        proc.wait(10)
