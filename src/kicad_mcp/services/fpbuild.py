"""A library footprint (.kicad_mod) turned into a FootprintInstance for the IPC API.

KiCad 10's API cannot place from a library or paste text, but it does create a
footprint sent in full. Pads, shapes and texts go in board coordinates, already
rotated: KiCad does not rotate children of a new footprint itself. Custom pad
primitives stay relative to their pad.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from .. import errors
from ..backends.sexpr import SList
from ..units import mm_to_nm

INNER = [f"In{i}.Cu" for i in range(1, 31)]
WILDCARDS = {"*.Cu": ["F.Cu", "B.Cu", *INNER], "F&B.Cu": ["F.Cu", "B.Cu"],
             "*.Mask": ["F.Mask", "B.Mask"], "*.Paste": ["F.Paste", "B.Paste"],
             "*.SilkS": ["F.SilkS", "B.SilkS"]}
PAD_TYPES = {"smd": "PT_SMD", "thru_hole": "PT_PTH", "np_thru_hole": "PT_NPTH",
             "connect": "PT_EDGE_CONNECTOR"}
PAD_SHAPES = {"circle": "PSS_CIRCLE", "rect": "PSS_RECTANGLE", "oval": "PSS_OVAL",
              "trapezoid": "PSS_TRAPEZOID", "roundrect": "PSS_ROUNDRECT", "custom": "PSS_CUSTOM"}
STROKES = {"solid": "SLS_SOLID", "dash": "SLS_DASH", "dot": "SLS_DOT",
           "dash_dot": "SLS_DASHDOT", "dash_dot_dot": "SLS_DASHDOTDOT", "default": "SLS_DEFAULT"}
FIELDS = {"Reference": "reference_field", "Value": "value_field",
          "Datasheet": "datasheet_field", "Description": "description_field"}
ZONE_CONNECT = {0: "ZCS_NONE", 1: "ZCS_THERMAL", 2: "ZCS_FULL", 3: "ZCS_PTH_THERMAL"}


def _zone_connection(node: SList) -> int:
    from kipy.proto.board import board_types_pb2 as t
    v = node.get_num("zone_connect", None)
    return t.ZoneConnectionStyle.Value(ZONE_CONNECT.get(int(v), "ZCS_INHERITED")
                                       if v is not None else "ZCS_INHERITED")


def _margins(node: SList, mask: Any, paste: Any) -> None:
    """Solder mask and paste overrides; only the ones the file sets."""
    if node.find("solder_mask_margin") is not None:
        mask.solder_mask_margin.value_nm = mm_to_nm(node.get_num("solder_mask_margin"))
    if node.find("solder_paste_margin") is not None:
        paste.solder_paste_margin.value_nm = mm_to_nm(node.get_num("solder_paste_margin"))
    for key in ("solder_paste_margin_ratio", "solder_paste_ratio"):
        if node.find(key) is not None:
            paste.solder_paste_margin_ratio.value = node.get_num(key)


class _Place:
    """Library mm -> board nm: rotate by the footprint angle, then move to its position."""

    def __init__(self, at_nm: tuple[int, int], deg: float) -> None:
        self.x, self.y = at_nm
        self.deg = deg
        r = math.radians(deg)
        self.c, self.s = math.cos(r), math.sin(r)

    def __call__(self, x: float, y: float) -> tuple[int, int]:
        # KiCad's y axis points down, so a positive angle turns counter-clockwise on screen.
        return (self.x + mm_to_nm(x * self.c + y * self.s),
                self.y + mm_to_nm(-x * self.s + y * self.c))

    @property
    def square(self) -> bool:
        return abs(self.deg / 90 - round(self.deg / 90)) < 1e-9


def _set(v: Any, xy: tuple[int, int]) -> None:
    v.x_nm, v.y_nm = xy


def _xy(node: SList | None, default: tuple[float, float] = (0.0, 0.0)) -> tuple[float, float]:
    n = node.nums() if node else []
    return (n[0], n[1]) if len(n) >= 2 else default


def _at(node: SList) -> tuple[float, float, float]:
    n = (node.find("at").nums() if node.find("at") else []) + [0.0, 0.0, 0.0]
    return n[0], n[1], n[2]


def _layers(names: list[str], layer: Callable[[str], int]) -> list[int]:
    out: list[int] = []
    for n in names:
        for name in WILDCARDS.get(n, [n]):
            lid = layer(name)
            if lid not in out:
                out.append(lid)
    return out


def _stroke(attrs: Any, node: SList) -> None:
    from kipy.proto.common.types import enums_pb2 as en
    stroke = node.find("stroke")
    width = (stroke.get_num("width") if stroke else None) or node.get_num("width") or 0.0
    attrs.stroke.width.value_nm = mm_to_nm(width)
    style = stroke.get("type", "solid") if stroke else "solid"
    attrs.stroke.style = en.StrokeLineStyle.Value(STROKES.get(style, "SLS_SOLID"))
    fill = node.get("fill", "no")
    attrs.fill.fill_type = 2 if fill in ("yes", "solid") else 1  # GFT_FILLED / GFT_UNFILLED


def _polygon(poly: Any, points: list[tuple[int, int]]) -> None:
    outline = poly.polygons.add().outline
    outline.closed = True
    for p in points:
        _set(outline.nodes.add().point, p)


def _shape(node: SList, kind: str, to: Callable[[float, float], tuple[int, int]],
           square: bool, shape: Any) -> bool:
    """Fill a GraphicShape from fp_*/gr_* node; False for a kind this does not convert."""
    _stroke(shape.attributes, node)
    if kind == "line":
        _set(shape.segment.start, to(*_xy(node.find("start"))))
        _set(shape.segment.end, to(*_xy(node.find("end"))))
    elif kind == "rect":
        (x0, y0), (x1, y1) = _xy(node.find("start")), _xy(node.find("end"))
        corners = [to(x0, y0), to(x1, y0), to(x1, y1), to(x0, y1)]
        if square:
            xs, ys = [c[0] for c in corners], [c[1] for c in corners]
            _set(shape.rectangle.top_left, (min(xs), min(ys)))
            _set(shape.rectangle.bottom_right, (max(xs), max(ys)))
        else:
            _polygon(shape.polygon, corners)
    elif kind == "circle":
        _set(shape.circle.center, to(*_xy(node.find("center"))))
        _set(shape.circle.radius_point, to(*_xy(node.find("end"))))
    elif kind == "arc":
        _set(shape.arc.start, to(*_xy(node.find("start"))))
        _set(shape.arc.mid, to(*_xy(node.find("mid"))))
        _set(shape.arc.end, to(*_xy(node.find("end"))))
    elif kind == "poly":
        pts = node.find("pts")
        if pts is None or any(p.head != "xy" for p in pts.lists()):
            return False
        _polygon(shape.polygon, [to(*_xy(p)) for p in pts.lists("xy")])
    else:
        return False
    return True


def _text(text: Any, node: SList, value: str, place: _Place, layer: Callable[[str], int]) -> bool:
    """Fill a BoardText; returns whether the text is visible."""
    from kipy.proto.common.types import enums_pb2 as en
    x, y, a = _at(node)
    text.layer = layer(node.get("layer", "F.SilkS"))
    t = text.text
    t.text = value
    _set(t.position, place(x, y))
    effects = node.find("effects")
    font = effects.find("font") if effects else None
    size = _xy(font.find("size") if font else None, (1.0, 1.0))
    attrs = t.attributes
    attrs.size.y_nm, attrs.size.x_nm = mm_to_nm(size[0]), mm_to_nm(size[1])
    attrs.stroke_width.value_nm = mm_to_nm((font.get_num("thickness") if font else None) or 0.15)
    attrs.bold = bool(font and font.has_flag("bold"))
    attrs.italic = bool(font and font.has_flag("italic"))
    justify = effects.find("justify").values() if effects and effects.find("justify") else []
    attrs.horizontal_alignment = (en.HA_LEFT if "left" in justify else
                                  en.HA_RIGHT if "right" in justify else en.HA_CENTER)
    attrs.vertical_alignment = (en.VA_TOP if "top" in justify else
                                en.VA_BOTTOM if "bottom" in justify else en.VA_CENTER)
    attrs.mirrored = "mirror" in justify
    attrs.angle.value_degrees = (a + place.deg) % 360
    attrs.keep_upright = True
    attrs.multiline = True
    attrs.line_spacing = 1.0
    hidden = node.has_flag("hide") or bool(effects and effects.has_flag("hide"))
    attrs.visible = not hidden
    return not hidden


def _pad(node: SList, place: _Place, layer: Callable[[str], int], net: str | None) -> Any:
    from kipy.proto.board import board_types_pb2 as t
    kind, shape = node.value(1), node.value(2)
    if kind not in PAD_TYPES or shape not in PAD_SHAPES:
        raise errors.KicadError(errors.UNSUPPORTED, f"pad {node.value(0)!r}: {kind} {shape}")
    pad = t.Pad()
    pad.number = node.value(0) or ""
    pad.type = t.PadType.Value(PAD_TYPES[kind])
    x, y, a = _at(node)
    _set(pad.position, place(x, y))
    if net:
        pad.net.name = net
    ps = pad.pad_stack
    ps.type = t.PST_NORMAL
    ps.angle.value_degrees = (a + place.deg) % 360
    layers = node.find("layers")
    ps.layers.extend(_layers(layers.values() if layers else [], layer))
    cl = ps.copper_layers.add()
    cl.layer = t.BL_F_Cu
    pss = PAD_SHAPES[shape]
    chamfer = node.find("chamfer")
    if chamfer is not None and chamfer.values() and shape in ("rect", "roundrect"):
        pss = "PSS_CHAMFEREDRECT"
        corners = chamfer.values()
        for c in ("top_left", "top_right", "bottom_left", "bottom_right"):
            setattr(cl.chamfered_corners, c, c in corners)
    cl.shape = t.PadStackShape.Value(pss)
    sx, sy = _xy(node.find("size"), (1.0, 1.0))
    cl.size.x_nm, cl.size.y_nm = mm_to_nm(sx), mm_to_nm(sy)
    cl.corner_rounding_ratio = node.get_num("roundrect_rratio", 0.25 if shape == "roundrect" else 0)
    cl.chamfer_ratio = node.get_num("chamfer_ratio", 0.2)
    dx, dy = _xy(node.find("rect_delta"))
    cl.trapezoid_delta.x_nm, cl.trapezoid_delta.y_nm = mm_to_nm(dx), mm_to_nm(dy)
    drill = node.find("drill")
    if drill is not None:
        vals = [v for v in drill.values() if v != "oval"]
        if vals:
            d = [float(v) for v in vals[:2]]
            ps.drill.diameter.x_nm = mm_to_nm(d[0])
            ps.drill.diameter.y_nm = mm_to_nm(d[1] if len(d) > 1 else d[0])
            ps.drill.shape = t.DS_OBLONG if "oval" in drill.values() else t.DS_CIRCLE
            ps.drill.start_layer, ps.drill.end_layer = t.BL_F_Cu, t.BL_B_Cu
        ox, oy = _xy(drill.find("offset"))
        cl.offset.x_nm, cl.offset.y_nm = mm_to_nm(ox), mm_to_nm(oy)
    if node.find("clearance") is not None:
        pad.copper_clearance_override.value_nm = mm_to_nm(node.get_num("clearance"))
    for outer in (ps.front_outer_layers, ps.back_outer_layers):
        _margins(node, outer.solder_mask_settings, outer.solder_paste_settings)
    zs = ps.zone_settings
    zs.zone_connection = _zone_connection(node)
    if node.find("thermal_bridge_width") is not None:
        zs.thermal_spokes.width.value_nm = mm_to_nm(node.get_num("thermal_bridge_width"))
    if node.find("thermal_gap") is not None:
        zs.thermal_spokes.gap.value_nm = mm_to_nm(node.get_num("thermal_gap"))
    if node.find("thermal_bridge_angle") is not None:
        zs.thermal_spokes.angle.value_degrees = node.get_num("thermal_bridge_angle")
    if shape == "custom":
        anchor = node.find_path("options", "anchor")
        cl.custom_anchor_shape = (t.PSS_CIRCLE if anchor and anchor.value() == "circle"
                                  else t.PSS_RECTANGLE)
        prims = node.find("primitives")
        local = _Place((0, 0), 0)
        for prim in prims.lists() if prims else []:
            gs = cl.custom_shapes.add()
            gs.layer = t.BL_F_Cu
            if not _shape(prim, prim.head.removeprefix("gr_"), local, True, gs.shape):
                raise errors.KicadError(errors.UNSUPPORTED,
                                        f"pad {pad.number!r}: primitive {prim.head}")
    return pad


def build(root: SList, lib_nickname: str, at_nm: tuple[int, int], deg: float, ref: str,
          value: str | None, nets: dict[str, str], layer: Callable[[str], int]
          ) -> tuple[Any, list[str]]:
    """The FootprintInstance proto (front side) and the parts that were left out."""
    from google.protobuf import any_pb2
    from kipy.proto.board import board_types_pb2 as t
    if root.head != "footprint":
        raise errors.KicadError(errors.PARSE_FAILED, "not a footprint file")
    place = _Place(at_nm, deg)
    fp = t.FootprintInstance()
    _set(fp.position, at_nm)
    fp.orientation.value_degrees = deg % 360
    fp.layer = t.BL_F_Cu
    d = fp.definition
    d.id.library_nickname = lib_nickname
    d.id.entry_name = root.value(0) or ""
    d.attributes.description = root.get("descr", "") or ""
    d.attributes.keywords = root.get("tags", "") or ""
    attr = root.find("attr")
    flags = attr.values() if attr else []
    d.attributes.mounting_style = (t.FMS_SMD if "smd" in flags else t.FMS_THROUGH_HOLE
                                   if "through_hole" in flags else t.FMS_UNSPECIFIED)
    d.attributes.not_in_schematic = "board_only" in flags
    d.attributes.exclude_from_position_files = "exclude_from_pos_files" in flags
    d.attributes.exclude_from_bill_of_materials = "exclude_from_bom" in flags
    d.attributes.allow_soldermask_bridges = "allow_soldermask_bridges" in flags
    d.attributes.do_not_populate = "dnp" in flags
    o = d.overrides
    if root.find("clearance") is not None:
        o.copper_clearance.value_nm = mm_to_nm(root.get_num("clearance"))
    _margins(root, o.solder_mask, o.solder_paste)
    o.zone_connection = _zone_connection(root)
    for group in root.lists("net_tie_pad_groups"):
        for text in group.values():
            d.net_ties.add().pad_number.extend(n.strip() for n in text.split(",") if n.strip())
    d.jumpers.duplicate_names_are_jumpered = (
        root.get("duplicate_pad_numbers_are_jumpers", "no") == "yes")
    for group in root.lists("jumper_pad_groups"):
        for names in group.lists():
            # A group is a bare list of quoted names; the parser takes the first as its head.
            d.jumpers.groups.add().pad_names.extend([names.head or "", *names.values()])
    # KiCad reads the instance's attributes and overrides; the definition's copies are
    # kept in step.
    fp.attributes.CopyFrom(d.attributes)
    fp.overrides.CopyFrom(o)

    def add(msg: Any) -> None:
        a = any_pb2.Any()
        a.Pack(msg)
        d.items.append(a)

    skipped: list[str] = []
    for node in root.lists():
        head = node.head or ""
        if head == "property" and node.value(0) in FIELDS:
            name = node.value(0)
            field = getattr(fp, FIELDS[name])
            field.name = name
            text = {"Reference": ref, "Value": value}.get(name) or node.value(1) or ""
            field.visible = _text(field.text, node, text, place, layer)
        elif head == "fp_text":
            role = node.value(0)
            if role in ("reference", "value"):
                field = fp.reference_field if role == "reference" else fp.value_field
                field.name = role.title()
                field.visible = _text(field.text, node, ref if role == "reference"
                                      else value or node.value(1) or "", place, layer)
            else:
                bt = t.BoardText()
                _text(bt, node, node.value(1) or "", place, layer)
                add(bt)
        elif head.startswith("fp_"):
            gs = t.BoardGraphicShape()
            gs.layer = layer(node.get("layer", "F.SilkS"))
            if _shape(node, head.removeprefix("fp_"), place, place.square, gs.shape):
                add(gs)
            else:
                skipped.append(head)
        elif head == "pad":
            add(_pad(node, place, layer, nets.get(node.value(0) or "")))
        elif head == "model":
            m = t.Footprint3DModel()
            m.filename = node.value(0) or ""
            # Offset (mm), scale and rotation (degrees) go as stored.
            for key, target in (("offset", m.offset), ("scale", m.scale), ("rotate", m.rotation)):
                n = node.find_path(key, "xyz")
                vals = n.nums() if n else ([1.0] * 3 if key == "scale" else [0.0] * 3)
                target.x_nm, target.y_nm, target.z_nm = vals[:3]
            m.visible = not node.has_flag("hide")
            m.opacity = node.get_num("opacity", 1.0)
            add(m)
        elif head in ("zone", "group", "image", "dimension"):
            skipped.append(head)
    unknown = sorted(set(nets) - {p.value(0) for p in root.lists("pad")})
    if unknown:
        raise errors.KicadError(errors.INVALID_ARGUMENT,
                                f"footprint has no pad {', '.join(unknown)}")
    return fp, skipped
