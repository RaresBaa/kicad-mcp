import os
import re
import shutil
import stat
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
