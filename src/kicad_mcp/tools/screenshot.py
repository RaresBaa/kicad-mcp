"""screenshot: render the board, schematic, a symbol or a footprint as a PNG.

View mode renders with kicad-cli (a live board via a temp copy), crops, optionally
adds a mm scale, and returns the pixel-to-mm mapping. Window mode grabs the real
KiCad window from the desktop instead, and falls back to view mode if it cannot.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors
from ..model.board_file import BoardFile
from ..model.library import split_lib_id
from ..server import Image
from ..services import render, winshot
from ..services.sources import board_file_for_cli, board_model, resolve_board
from .library import footprint_lib, symbol_lib
from .schematic import root_schematic

DEFAULT_LAYERS = ["F.Cu", "B.Cu", "F.SilkS", "B.SilkS", "F.Mask", "B.Mask", "Edge.Cuts", "F.Fab"]

Target = Literal["pcb", "schematic", "symbol", "footprint", "3d"]


def _fp_bbox(fp) -> list[float]:
    xs, ys = [fp.at[0]], [fp.at[1]]
    for p in fp.pads:
        half = max(p.size or [0.5]) / 2
        xs += [p.at[0] - half, p.at[0] + half]
        ys += [p.at[1] - half, p.at[1] + half]
    return [min(xs), min(ys), max(xs), max(ys)]


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _live_layers(app, src) -> list[str] | None:
    """Layers visible in the PCB editor, as canonical names."""
    if not src.live:
        return None
    try:
        from kipy.util.board_layer import canonical_name
        layers = app.ipc.call(lambda _k: src.board.get_visible_layers())
        names = [canonical_name(layer) for layer in layers]
        return [n for n in names if n] or None
    except errors.KicadError:
        return None
    except Exception:  # noqa: BLE001 - layer names are a nicety
        return None


def _selection_refs(app, src, model: BoardFile) -> list[str]:
    if not src.live:
        raise errors.KicadError(errors.INVALID_ARGUMENT,
                                "selection needs the board open in KiCad")
    items = app.ipc.call(lambda _k: src.board.get_selection())
    ids = {i.id.value for i in items if hasattr(i, "id")}
    refs = [fp.reference for fp in model.footprints() if fp.uuid in ids]
    if not refs:
        raise errors.KicadError(errors.NOT_FOUND, "nothing (no footprint) is selected in KiCad")
    return refs


def register(app) -> None:
    @app.tool(title="Screenshot")
    def screenshot(
        target: Annotated[Target, Field(description="pcb, schematic, symbol, footprint or 3d")] = "pcb",
        mode: Annotated[Literal["view", "window"], Field(
            description="view: render the design; window: grab KiCad's window as on screen")] = "view",
        full_screen: Annotated[bool, Field(
            description="window: the whole desktop instead of only KiCad's window")] = False,
        path: Annotated[str | None, Field(
            description="Board/schematic/project path; omit for the board open in KiCad")] = None,
        scale: Annotated[bool, Field(
            description="Overlay a mm grid, edge coordinates and a scale bar")] = False,
        grid_mm: Annotated[float | None, Field(description="Grid step; automatic if omitted")] = None,
        region: Annotated[list[float] | None, Field(
            description="Crop to [x0, y0, x1, y1] in mm (board/schematic coordinates)")] = None,
        refs: Annotated[list[str] | None, Field(
            description="pcb: zoom to and outline these footprints")] = None,
        selection: Annotated[bool, Field(
            description="pcb: zoom to what is selected in KiCad (live board)")] = False,
        layers: Annotated[list[str] | None, Field(
            description="pcb layers; default is what the editor shows, else copper+silk+mask+edges")] = None,
        sheet: Annotated[str | None, Field(description="schematic: sheet name or file (default root)")] = None,
        item: Annotated[str | None, Field(
            description="symbol/footprint: Library:Name (or a .kicad_sym/.pretty path:Name)")] = None,
        side: Annotated[str, Field(description="3d: top, bottom, left, right, front, back")] = "top",
        width: Annotated[int, Field(description="Image width in pixels", ge=200, le=4000)] = 1400,
    ) -> list:
        """Render a picture of the design so you can see it, as a PNG.

        pcb renders the board (the live board from KiCad when open, unsaved edits
        included) cropped to the outline, a region, given refs or the current selection.
        With scale=true the image gets a grid in board millimetres and a scale bar, and
        the result includes mm_per_px and origin_mm to convert pixels to board
        coordinates exactly.

        mode=window grabs KiCad's real window (the editor for target), showing
        dialogs, zoom, ratsnest and DRC markers as the user sees them, but without a
        scale. If that is not possible it falls back to view mode and says why."""
        fallback = None
        if mode == "window":
            try:
                png, meta = winshot.capture(target, full_screen, width, app.config.rsvg_convert)
                meta.update({"mode": "window", "target": target,
                             "note": "window grab: no scale (KiCad 10 cannot report its zoom)"})
                return [Image(data=png, format="png"), meta]
            except winshot.Unavailable as e:
                fallback = str(e)
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-shot-") as tmp:
            tmpdir = Path(tmp)
            if target == "pcb":
                png, meta = _pcb(app, tmpdir, path, scale, grid_mm, region, refs, selection,
                                 layers, width)
            elif target == "3d":
                png, meta = _three_d(app, tmpdir, path, side, width)
            elif target == "schematic":
                png, meta = _schematic(app, tmpdir, path, sheet, scale, grid_mm, region, width)
            elif target in ("symbol", "footprint"):
                if not item:
                    raise errors.KicadError(errors.INVALID_ARGUMENT, f"{target} needs item=Library:Name")
                png, meta = _lib_item(app, tmpdir, target, item, path, scale, grid_mm, width)
            else:
                raise errors.KicadError(errors.INVALID_ARGUMENT, f"unknown target {target}")
        meta["mode"] = "view"
        if fallback:
            meta["window_unavailable"] = fallback
        return [Image(data=png, format="png"), meta]


def _pcb(app, tmp: Path, path, scale, grid_mm, region, refs, selection, layers, width):
    src = resolve_board(app.ipc, path)
    model = board_model(app.ipc, src)
    use_layers = layers or _live_layers(app, src) or DEFAULT_LAYERS
    if "Edge.Cuts" not in use_layers:
        use_layers = [*use_layers, "Edge.Cuts"]
    highlight: list[tuple[str, list[float]]] = []
    if selection:
        refs = _selection_refs(app, src, model)
    if refs:
        boxes = []
        for r in refs:
            fp = model.footprint(r)
            box = _fp_bbox(fp)
            boxes.append(box)
            highlight.append((r, box))
        if region is None:
            region = _union(boxes)
            span = max(region[2] - region[0], region[3] - region[1])
            pad = max(2.0, span * 0.25)
            region = [region[0] - pad, region[1] - pad, region[2] + pad, region[3] + pad]
    margin = 0.0
    if region is None:
        region = model.outline_bbox()
        margin = 2.0
    out = tmp / "board.svg"
    with board_file_for_cli(app.ipc, src) as board_path:
        app.cli.export("pcb", "svg", board_path, out, "--mode-single", "--exclude-drawing-sheet",
                       "--layers", ",".join(use_layers))
    svg = out.read_text(encoding="utf-8")
    framed, meta = render.frame_svg(svg, region, width, scale, grid_mm, dark=True, margin=margin)
    if highlight:
        extra = render.highlight_boxes(highlight, meta["mm_per_px"])
        framed = framed.replace("</svg>", extra + "</svg>")
    png = render.rasterise(framed, app.config.rsvg_convert)
    meta.update({"target": "pcb", "layers": use_layers, **src.describe()})
    if refs:
        meta["outlined"] = refs
    return png, meta


def _three_d(app, tmp: Path, path, side, width):
    src = resolve_board(app.ipc, path)
    out = tmp / "render.png"
    height = round(width * 0.75)
    with board_file_for_cli(app.ipc, src) as board_path:
        app.cli.render(board_path, out, side=side, width=width, height=height)
    return out.read_bytes(), {"target": "3d", "side": side, "width_px": width,
                              "height_px": height, **src.describe(),
                              "note": "3D render; no scale (perspective-free but auto-zoomed)"}


def _schematic(app, tmp: Path, path, sheet, scale, grid_mm, region, width):
    if path is None:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "schematic needs path")
    sch = root_schematic(path)
    files = app.cli.export("sch", "svg", sch, tmp, "--exclude-drawing-sheet")
    svgs = [f for f in files if f.suffix == ".svg"]
    chosen = svgs[0]
    if sheet:
        key = Path(sheet).stem.lower()
        matches = [f for f in svgs if f.stem.lower().endswith(key) or f.stem.lower() == key]
        if not matches:
            raise errors.KicadError(errors.NOT_FOUND, f"no sheet {sheet!r}",
                                    hint="sheets: " + ", ".join(f.stem for f in svgs))
        chosen = matches[0]
    else:
        root_svg = [f for f in svgs if f.stem == sch.stem]
        chosen = root_svg[0] if root_svg else chosen
    svg = chosen.read_text(encoding="utf-8")
    framed, meta = render.frame_svg(svg, region, width, scale, grid_mm, dark=False)
    png = render.rasterise(framed, app.config.rsvg_convert)
    meta.update({"target": "schematic", "sheet_svg": chosen.stem,
                 "sheets": [f.stem for f in svgs], "source": "file"})
    return png, meta


def _lib_item(app, tmp: Path, target, item, project, scale, grid_mm, width):
    lib, name = split_lib_id(item)
    if target == "symbol":
        library = symbol_lib(lib, project)
        library.get(name)  # clear error if missing
        files = app.cli.export("sym", "svg", library.path, tmp, "--symbol", name)
    else:
        library = footprint_lib(lib, project)
        library.file(name)
        files = app.cli.export("fp", "svg", library.path, tmp, "--footprint", name)
    svgs = sorted(f for f in files if f.suffix == ".svg")
    svg = svgs[0].read_text(encoding="utf-8")
    framed, meta = render.frame_svg(svg, None, min(width, 1000), scale, grid_mm,
                                    dark=target == "footprint", margin=0.5,
                                    relative_labels=True)
    png = render.rasterise(framed, app.config.rsvg_convert)
    meta.update({"target": target, "item": item, "source": "file"})
    if len(svgs) > 1:
        meta["note"] = f"{len(svgs)} units/views exported; showing {svgs[0].stem}"
    return png, meta
