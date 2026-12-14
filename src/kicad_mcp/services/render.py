"""SVG crop, optional mm scale overlay, and PNG rasterising.

kicad-cli SVGs use page millimetres as user units (= board/schematic coordinates),
so cropping is a new viewBox and the overlay is drawn in mm.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from html import escape
from typing import Any

from .. import errors

NICE_STEPS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 500)

_SVG_TAG = re.compile(r"<svg\b[^>]*>", re.S)
_VIEWBOX = re.compile(r'viewBox="([^"]+)"')


@dataclass
class Rendered:
    png: bytes
    meta: dict[str, Any]


def nice_step(span: float, target_lines: int = 10) -> float:
    """Smallest 'nice' step giving at most ``target_lines`` grid lines across ``span``."""
    for step in NICE_STEPS:
        if span / step <= target_lines:
            return step
    return NICE_STEPS[-1] * math.ceil(span / (NICE_STEPS[-1] * target_lines))


def svg_viewbox(svg: str) -> list[float]:
    m = _VIEWBOX.search(svg)
    if not m:
        raise errors.KicadError(errors.PARSE_FAILED, "SVG has no viewBox")
    return [float(v) for v in m.group(1).replace(",", " ").split()]


def _fmt(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".")


def _label(v: float, step: float) -> str:
    decimals = max(0, -math.floor(math.log10(step))) if step < 1 else 0
    if step in (0.25, 2.5, 0.025):
        decimals += 1
    return f"{v:.{decimals}f}"


def overlay_svg(region: list[float], mm_per_px: float, grid: float, dark: bool,
                unit: str = "mm", label_origin: tuple[float, float] = (0.0, 0.0)) -> str:
    """Grid, edge coordinates and a scale bar, in region (mm) coordinates."""
    x0, y0, x1, y1 = region
    px = mm_per_px
    line = "#ffffff" if dark else "#000000"
    text = "#e8e8e8" if dark else "#202020"
    band = "#101010" if dark else "#f4f4f4"
    font = 11 * px
    left, top = 46 * px, 18 * px          # label bands outside the region
    parts = [f'<g id="kicad-mcp-scale" font-family="sans-serif" font-size="{_fmt(font)}">']
    # label bands
    parts.append(f'<rect x="{_fmt(x0 - left)}" y="{_fmt(y0 - top)}" width="{_fmt(x1 - x0 + left)}" '
                 f'height="{_fmt(top)}" fill="{band}"/>')
    parts.append(f'<rect x="{_fmt(x0 - left)}" y="{_fmt(y0)}" width="{_fmt(left)}" '
                 f'height="{_fmt(y1 - y0)}" fill="{band}"/>')
    # grid lines and labels
    ox, oy = label_origin
    gx = ox + math.ceil((x0 - ox) / grid - 1e-9) * grid
    while gx <= x1 + 1e-9:
        parts.append(f'<line x1="{_fmt(gx)}" y1="{_fmt(y0)}" x2="{_fmt(gx)}" y2="{_fmt(y1)}" '
                     f'stroke="{line}" stroke-opacity="0.22" stroke-width="{_fmt(px)}"/>')
        parts.append(f'<text x="{_fmt(gx)}" y="{_fmt(y0 - 5 * px)}" fill="{text}" '
                     f'text-anchor="middle">{_label(gx - label_origin[0], grid)}</text>')
        gx += grid
    gy = oy + math.ceil((y0 - oy) / grid - 1e-9) * grid
    while gy <= y1 + 1e-9:
        parts.append(f'<line x1="{_fmt(x0)}" y1="{_fmt(gy)}" x2="{_fmt(x1)}" y2="{_fmt(gy)}" '
                     f'stroke="{line}" stroke-opacity="0.22" stroke-width="{_fmt(px)}"/>')
        parts.append(f'<text x="{_fmt(x0 - 4 * px)}" y="{_fmt(gy + 4 * px)}" fill="{text}" '
                     f'text-anchor="end">{_label(gy - label_origin[1], grid)}</text>')
        gy += grid
    # scale bar: bottom-right, one grid step (or a multiple if the step is tiny on screen)
    bar = grid
    while bar / px < 60:
        bar *= 2
    bx1, by = x1 - 12 * px, y1 - 12 * px
    bx0 = bx1 - bar
    parts.append(f'<rect x="{_fmt(bx0 - 6 * px)}" y="{_fmt(by - 20 * px)}" '
                 f'width="{_fmt(bar + 12 * px)}" height="{_fmt(28 * px)}" fill="{band}" '
                 f'fill-opacity="0.85" rx="{_fmt(3 * px)}"/>')
    parts.append(f'<line x1="{_fmt(bx0)}" y1="{_fmt(by)}" x2="{_fmt(bx1)}" y2="{_fmt(by)}" '
                 f'stroke="{text}" stroke-width="{_fmt(3 * px)}"/>')
    for x in (bx0, bx1):
        parts.append(f'<line x1="{_fmt(x)}" y1="{_fmt(by - 5 * px)}" x2="{_fmt(x)}" '
                     f'y2="{_fmt(by + 3 * px)}" stroke="{text}" stroke-width="{_fmt(2 * px)}"/>')
    shown = bar / 0.0254 if unit == "mil" else bar
    parts.append(f'<text x="{_fmt((bx0 + bx1) / 2)}" y="{_fmt(by - 8 * px)}" fill="{text}" '
                 f'text-anchor="middle">{escape(_label(shown, grid if unit == "mm" else 1))} {unit}</text>')
    parts.append("</g>")
    return "".join(parts)


def frame_svg(svg: str, region: list[float] | None, width_px: int, scale: bool,
              grid_mm: float | None, dark: bool, margin: float = 0.0,
              extra: str = "", unit: str = "mm",
              relative_labels: bool = False) -> tuple[str, dict[str, Any]]:
    """Crop ``svg`` to ``region`` (mm, [x0, y0, x1, y1]), add a background, the optional
    scale overlay and ``extra`` SVG, and return the new SVG plus pixel mapping."""
    if region is None:
        vb = svg_viewbox(svg)
        region = [vb[0], vb[1], vb[0] + vb[2], vb[1] + vb[3]]
    x0, y0, x1, y1 = region
    x0, y0, x1, y1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
    if x1 <= x0 or y1 <= y0:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "empty render region")
    left_px, top_px = (46, 18) if scale else (0, 0)
    mm_per_px = (x1 - x0) / max(1, width_px - left_px)
    vx0, vy0 = x0 - left_px * mm_per_px, y0 - top_px * mm_per_px
    vw, vh = (x1 - vx0), (y1 - vy0)
    height_px = round(vh / mm_per_px)
    grid = grid_mm or nice_step(min(x1 - x0, y1 - y0) if scale else x1 - x0)
    if unit == "mil" and not grid_mm:
        grid = 1.27 * max(1, round(nice_step(x1 - x0) / 1.27))  # 50-mil multiples
    new_tag = (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
               f'version="1.1" width="{width_px}" height="{height_px}" '
               f'viewBox="{_fmt(vx0)} {_fmt(vy0)} {_fmt(vw)} {_fmt(vh)}">'
               f'<rect x="{_fmt(vx0)}" y="{_fmt(vy0)}" width="{_fmt(vw)}" height="{_fmt(vh)}" '
               f'fill="{"#001023" if dark else "#ffffff"}"/>')
    body = _SVG_TAG.sub(lambda _: new_tag, svg, count=1)
    origin = (x0 + margin, y0 + margin) if relative_labels else (0.0, 0.0)
    add = extra + (overlay_svg([x0, y0, x1, y1], mm_per_px, grid, dark, unit, origin)
                   if scale else "")
    body = body.replace("</svg>", add + "</svg>") if add else body
    meta: dict[str, Any] = {
        "width_px": width_px, "height_px": height_px,
        "mm_per_px": round(mm_per_px, 6),
        "origin_mm": [round(vx0, 4), round(vy0, 4)],
        "region_mm": [round(v, 4) for v in (x0, y0, x1, y1)],
        "pixel_to_mm": "x_mm = origin_mm[0] + px * mm_per_px; y_mm = origin_mm[1] + py * mm_per_px",
    }
    if scale:
        meta["grid_mm"] = grid
    if relative_labels:
        meta["coordinates"] = ("relative: edge labels count from the image's top-left; "
                               "sizes are exact")
    return body, meta


def rasterise(svg: str, rsvg_convert: str = "rsvg-convert") -> bytes:
    exe = shutil.which(rsvg_convert)
    if not exe:
        raise errors.KicadError(errors.CLI_MISSING, "rsvg-convert not found",
                                hint="Install librsvg (the Nix package adds it to PATH)")
    proc = subprocess.run([exe, "--format", "png"], input=svg.encode(), capture_output=True,
                          timeout=120)
    if proc.returncode != 0 or not proc.stdout:
        raise errors.KicadError(errors.CLI_FAILED, "rsvg-convert failed",
                                output=proc.stderr.decode(errors="replace")[-500:])
    return proc.stdout


def highlight_boxes(boxes: list[tuple[str, list[float]]], mm_per_px: float) -> str:
    """Outline boxes ([x0,y0,x1,y1] mm) with labels, e.g. selected footprints."""
    px = mm_per_px
    out = ['<g id="kicad-mcp-highlight" font-family="sans-serif" '
           f'font-size="{_fmt(11 * px)}">']
    for label, (a, b, c, d) in boxes:
        out.append(f'<rect x="{_fmt(a)}" y="{_fmt(b)}" width="{_fmt(c - a)}" height="{_fmt(d - b)}" '
                   f'fill="none" stroke="#ffd400" stroke-width="{_fmt(2 * px)}"/>')
        if label:
            out.append(f'<text x="{_fmt(a)}" y="{_fmt(b - 3 * px)}" fill="#ffd400">'
                       f'{escape(label)} {_fmt(c - a)}×{_fmt(d - b)} mm</text>')
    out.append("</g>")
    return "".join(out)
