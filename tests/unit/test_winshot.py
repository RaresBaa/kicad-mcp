import shutil
import struct
import zlib

import pytest

from kicad_mcp.services import winshot

TREE = '''
xwininfo: Window id: 0x1e9 (the root window) (has no name)

  Root window id: 0x1e9 (the root window) (has no name)
  Parent window id: 0x0 (none)
     4 children:
     0x20003a "pic_programmer — PCB Editor": ("pcbnew" "pcbnew")  1280x900+0+0  +40+30
     0x200050 "KiCad": ("kicad" "kicad")  30x20+0+0  +5+5
     0x200004 "pcbnew": ("pcbnew" "pcbnew")  200x200+0+0  +0+0
        1 child:
        0x200005 (has no name): ()  1x1+-1+-1  +-1+-1
'''


def test_x11_window_list(monkeypatch):
    monkeypatch.setattr(winshot.shutil, "which", lambda _t: "/bin/true")
    monkeypatch.setattr(winshot, "_run", lambda cmd, timeout=20: TREE.encode())
    wins = winshot.x11_windows()
    assert wins[0] == {"id": "0x20003a", "title": "pic_programmer — PCB Editor",
                       "x": 40, "y": 30, "w": 1280, "h": 900}
    monkeypatch.setattr(winshot, "_viewable", lambda _w: True)
    # The tiny "KiCad" window is ignored; the PCB editor matches.
    assert winshot._x11_find([winshot.ANY_KICAD])["id"] == "0x20003a"


def test_backends_follow_the_session(monkeypatch):
    for var in ("WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DISPLAY",
                "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK"):
        monkeypatch.delenv(var, raising=False)
    assert winshot.backends() == []
    monkeypatch.setenv("DISPLAY", ":0")
    assert winshot.backends() == ["x11"]
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert winshot.backends() == ["kde", "xwayland"]


def _png(w, h):
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.mark.skipif(not shutil.which("rsvg-convert"), reason="needs rsvg-convert")
def test_crop_and_scale():
    big = _png(400, 300)
    assert winshot.png_size(big) == (400, 300)
    assert winshot.png_size(winshot.crop(big, (100, 50, 200, 100), 1000, "rsvg-convert")) == (200, 100)
    assert winshot.png_size(winshot.crop(big, (100, 50, 200, 100), 50, "rsvg-convert")) == (50, 25)
    with pytest.raises(winshot.Unavailable):
        winshot.crop(big, (500, 0, 10, 10), 100, "rsvg-convert")
