import pytest

from kicad_mcp import errors
from kicad_mcp.services import panel

BASE = dict(rows=2, cols=3, spacing=None, separation="mousebites", tabs_per_side=2,
            tab_width=3, frame="rails_tb", rail=5, fiducials=True, tooling=True,
            mill_radius=1, rotation=0, label=None)


def test_mousebites_with_rails():
    p = panel.preset(**BASE)
    assert p["layout"] == {"type": "grid", "rows": 2, "cols": 3, "space": "2mm",
                           "rotation": "0deg"}
    assert p["tabs"]["type"] == "fixed" and p["tabs"]["width"] == "3mm"
    assert p["cuts"]["type"] == "mousebites"
    assert p["framing"] == {"type": "railstb", "width": "5mm", "space": "2mm"}
    # Holes and fiducials sit in the middle of the rail, apart from each other.
    assert p["tooling"]["voffset"] == p["fiducials"]["voffset"] == "2.5mm"
    assert p["tooling"]["hoffset"] == "2.5mm" and p["fiducials"]["hoffset"] == "7.5mm"
    assert p["post"]["millradius"] == "1mm"
    assert "text" not in p


def test_vcuts_side_rails_and_label():
    p = panel.preset(**{**BASE, "separation": "vcuts", "frame": "rails_lr", "rail": 8,
                        "label": "{boardTitle}"})
    assert p["layout"]["space"] == "0mm" and p["tabs"] == {"type": "full"}
    assert p["cuts"]["type"] == "vcuts" and p["post"]["millradius"] == "0mm"
    assert p["framing"]["type"] == "railslr"
    assert p["tooling"]["hoffset"] == "4mm" and p["fiducials"]["voffset"] == "9mm"
    assert p["text"]["text"] == "{boardTitle}" and p["text"]["orientation"] == "90deg"


def test_no_frame_and_overrides():
    p = panel.preset(**{**BASE, "frame": "none", "spacing": 4},
                     base={"layout": {"alternation": "rows"}, "cuts": {"drill": "0.3mm"}},
                     overrides={"cuts": {"drill": "0.6mm"}})
    assert "tooling" not in p and "fiducials" not in p
    assert p["layout"]["alternation"] == "rows" and p["layout"]["space"] == "4mm"
    assert p["cuts"]["drill"] == "0.6mm"
    with pytest.raises(errors.KicadError):
        panel.preset(**BASE, overrides={"tab": {}})
    with pytest.raises(errors.KicadError):
        panel.preset(**{**BASE, "rows": 0})
