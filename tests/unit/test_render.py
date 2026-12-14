from kicad_mcp.services.render import frame_svg, nice_step

SVG = ('<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="100mm" '
       'height="50mm" viewBox="0 0 100 50"><path d="M10 10 L20 20"/></svg>')


def test_nice_step():
    assert nice_step(100) == 10
    assert nice_step(8) == 1
    assert nice_step(1.5) == 0.2


def test_frame_maps_pixels_to_mm():
    svg, meta = frame_svg(SVG, [10, 10, 30, 20], width_px=400, scale=False, grid_mm=None, dark=True)
    assert meta["mm_per_px"] == 0.05
    assert meta["origin_mm"] == [10, 10]
    assert meta["height_px"] == 200
    assert 'viewBox="10 10 20 10"' in svg


def test_scale_overlay_reserves_label_bands():
    svg, meta = frame_svg(SVG, [0, 0, 100, 50], width_px=1046, scale=True, grid_mm=None, dark=False)
    assert meta["grid_mm"] == 5  # from the shorter side (50 mm)
    assert abs(meta["mm_per_px"] - 0.1) < 1e-9
    # 46 px label band on the left, 18 px on top
    assert meta["origin_mm"] == [-4.6, -1.8]
    assert 'id="kicad-mcp-scale"' in svg
    assert ">50<" in svg and "mm</text>" in svg
