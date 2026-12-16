"""Read-only model of a .kicad_pcb, from the file (or from IPC's SaveDocumentToString,
which yields the same text for a live board including unsaved edits)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import errors
from ..backends import sexpr


class NetTable:
    """Item nets in either file style: (net 3) with top-level (net 3 "name")
    declarations, or KiCad 10's (net "name")."""

    def __init__(self, root: sexpr.SList) -> None:
        self.names = {int(n.atoms()[0].number()): n.value(1, "") or ""
                      for n in root.lists("net") if len(n.atoms()) >= 2}

    def of(self, node: sexpr.SList) -> str:
        if node.head == "zone" and node.get("net_name") is not None:
            return node.get("net_name") or ""
        net = node.find("net")
        if net is None:
            return ""
        atoms = net.atoms()
        if not atoms:
            return ""
        if atoms[-1].is_string or len(atoms) > 1:
            return atoms[-1].value
        try:
            return self.names.get(int(atoms[0].number()), "")
        except ValueError:
            return atoms[0].value


@dataclass
class Pad:
    number: str
    type: str
    shape: str
    at: list[float]           # board coordinates (mm)
    size: list[float]
    drill: float | None
    layers: list[str]
    net: str
    pin_function: str
    pin_type: str


@dataclass
class Footprint:
    reference: str
    value: str
    lib_id: str
    at: list[float]           # x, y, rotation
    layer: str
    attributes: list[str]
    fields: dict[str, str]
    uuid: str
    pads: list[Pad]
    node: sexpr.SList

    def summary(self) -> dict[str, Any]:
        return {"ref": self.reference, "value": self.value, "footprint": self.lib_id,
                "at": self.at[:2], "rotation": self.at[2] if len(self.at) > 2 else 0,
                "side": "bottom" if self.layer.startswith("B.") else "top",
                "attributes": self.attributes}


def _rotate(x: float, y: float, deg: float) -> tuple[float, float]:
    # KiCad's Y axis points down and rotation is counter-clockwise on screen.
    r = math.radians(-deg)
    return x * math.cos(r) - y * math.sin(r), x * math.sin(r) + y * math.cos(r)


class BoardFile:
    def __init__(self, text: str, path: Path | None = None) -> None:
        try:
            self.doc = sexpr.parse(text)
        except sexpr.SexprError as e:
            raise errors.KicadError(errors.PARSE_FAILED, f"board: {e}") from None
        self.root = self.doc.root
        if self.root.head != "kicad_pcb":
            raise errors.KicadError(errors.PARSE_FAILED, "not a .kicad_pcb file")
        self.path = path
        self.net_table = NetTable(self.root)

    def net_of(self, node: sexpr.SList) -> str:
        return self.net_table.of(node)

    @classmethod
    def load(cls, path: Path) -> BoardFile:
        try:
            return cls(path.read_text(encoding="utf-8"), path)
        except OSError as e:
            raise errors.KicadError(errors.NOT_FOUND, f"cannot read {path}: {e}") from None

    # --- layers and stackup ------------------------------------------------------------

    def layers(self) -> list[dict[str, Any]]:
        node = self.root.find("layers")
        out = []
        for layer in node.lists() if node else []:
            vals = [a.value for a in layer.items if isinstance(a, sexpr.Atom)]
            # (0 "F.Cu" signal "top_layer")
            out.append({"id": vals[0], "name": vals[1] if len(vals) > 1 else "",
                        "type": vals[2] if len(vals) > 2 else "",
                        "user_name": vals[3] if len(vals) > 3 else None})
        return out

    def copper_layers(self) -> list[str]:
        return [l["name"] for l in self.layers() if l["name"].endswith(".Cu")]

    def stackup(self) -> list[dict[str, Any]]:
        node = self.root.find_path("setup", "stackup")
        out = []
        for layer in node.lists("layer") if node else []:
            entry: dict[str, Any] = {"name": layer.value(0, "")}
            for key in ("type", "material", "color"):
                if layer.get(key) is not None:
                    entry[key] = layer.get(key)
            for key in ("thickness", "epsilon_r", "loss_tangent"):
                if layer.get(key) is not None:
                    entry[key + ("_mm" if key == "thickness" else "")] = layer.get_num(key)
            out.append(entry)
        return out

    def thickness(self) -> float | None:
        return self.root.find("general") and self.root.find("general").get_num("thickness")

    # --- footprints --------------------------------------------------------------------

    def footprints(self) -> list[Footprint]:
        return [self._footprint(fp) for fp in self.root.lists("footprint")]

    def _footprint(self, fp: sexpr.SList) -> Footprint:
        fields = {p.value(0, ""): p.value(1, "") for p in fp.lists("property")}
        # KiCad 5/6 used (fp_text reference "R1")
        for t in fp.lists("fp_text"):
            kind = t.value(0, "")
            if kind == "reference":
                fields.setdefault("Reference", t.value(1, ""))
            elif kind == "value":
                fields.setdefault("Value", t.value(1, ""))
        at = fp.find("at")
        pos = at.nums() if at else [0.0, 0.0]
        rot = pos[2] if len(pos) > 2 else 0.0
        pads = []
        for p in fp.lists("pad"):
            pat = p.find("at")
            local = pat.nums() if pat else [0.0, 0.0]
            dx, dy = _rotate(local[0], local[1], rot)
            drill = p.find("drill")
            drill_nums = [a.number() for a in drill.atoms() if a.raw not in ("oval",)] if drill else []
            size = p.find("size")
            layers = p.find("layers")
            pads.append(Pad(
                number=p.value(0, ""), type=p.value(1, ""), shape=p.value(2, ""),
                at=[round(pos[0] + dx, 6), round(pos[1] + dy, 6)],
                size=size.nums() if size else [], drill=drill_nums[0] if drill_nums else None,
                layers=layers.values() if layers else [], net=self.net_of(p),
                pin_function=p.get("pinfunction", "") or "", pin_type=p.get("pintype", "") or ""))
        attr = fp.find("attr")
        return Footprint(
            reference=fields.get("Reference", ""), value=fields.get("Value", ""),
            lib_id=fp.value(0, ""), at=[pos[0], pos[1], rot], layer=fp.get("layer", "") or "",
            attributes=attr.values() if attr else [], fields=fields,
            uuid=fp.get("uuid", "") or "", pads=pads, node=fp)

    def footprint(self, ref: str) -> Footprint:
        for fp in self.footprints():
            if fp.reference == ref:
                return fp
        raise errors.KicadError(errors.NOT_FOUND, f"no footprint {ref} on the board")

    # --- copper and outline ---------------------------------------------------------------

    def nets(self) -> list[str]:
        names: set[str] = set()
        for node in self.root.walk():
            if node.head in ("pad", "segment", "arc", "via", "zone"):
                n = self.net_of(node)
                if n:
                    names.add(n)
        return sorted(names)

    def tracks(self) -> list[dict[str, Any]]:
        out = []
        for kind in ("segment", "arc"):
            for t in self.root.lists(kind):
                start, end = t.find("start"), t.find("end")
                s, e = start.nums(), end.nums()
                length = math.dist(s, e)
                if kind == "arc" and t.find("mid") is not None:
                    length = _arc_length(s, t.find("mid").nums(), e)
                out.append({"kind": kind, "start": s, "end": e, "width": t.get_num("width"),
                            "layer": t.get("layer"), "net": self.net_of(t),
                            "length": round(length, 6), "uuid": t.get("uuid")})
        return out

    def vias(self) -> list[dict[str, Any]]:
        out = []
        for v in self.root.lists("via"):
            layers = v.find("layers")
            out.append({"at": v.find("at").nums(), "size": v.get_num("size"),
                        "drill": v.get_num("drill"), "layers": layers.values() if layers else [],
                        "net": self.net_of(v), "type": v.value(0) if v.atoms() else "through",
                        "uuid": v.get("uuid")})
        return out

    def zones(self) -> list[dict[str, Any]]:
        out = []
        for z in self.root.lists("zone"):
            layers = z.find("layers") or z.find("layer")
            out.append({"net": self.net_of(z), "layers": layers.values() if layers else [],
                        "name": z.get("name"), "priority": z.get_num("priority", 0),
                        "uuid": z.get("uuid")})
        return out

    def outline_bbox(self) -> list[float] | None:
        """[xmin, ymin, xmax, ymax] of Edge.Cuts graphics (board-level and in footprints)."""
        xs: list[float] = []
        ys: list[float] = []
        for g in self.root.lists():
            if not g.head or not g.head.startswith("gr_") or g.get("layer") != "Edge.Cuts":
                continue
            for key in ("start", "end", "mid", "center"):
                pt = g.find(key)
                if pt is not None and key != "center":
                    x, y = pt.nums()[:2]
                    xs.append(x)
                    ys.append(y)
            if g.head == "gr_circle":
                c, e = g.find("center").nums(), g.find("end").nums()
                r = math.dist(c, e)
                xs += [c[0] - r, c[0] + r]
                ys += [c[1] - r, c[1] + r]
            pts = g.find("pts")
            for xy in pts.lists("xy") if pts else []:
                x, y = xy.nums()[:2]
                xs.append(x)
                ys.append(y)
        if not xs:
            return None
        return [min(xs), min(ys), max(xs), max(ys)]

    def counts(self) -> dict[str, int]:
        heads = [n.head for n in self.root.lists()]
        return {"footprints": heads.count("footprint"), "tracks": heads.count("segment"),
                "arcs": heads.count("arc"), "vias": heads.count("via"),
                "zones": heads.count("zone"), "graphics": sum(1 for h in heads if h and h.startswith("gr_"))}

    def overview(self) -> dict[str, Any]:
        bbox = self.outline_bbox()
        return {
            "file": str(self.path) if self.path else None,
            "version": self.root.get("version"),
            "thickness_mm": self.thickness(),
            "copper_layers": self.copper_layers(),
            "size_mm": [round(bbox[2] - bbox[0], 4), round(bbox[3] - bbox[1], 4)] if bbox else None,
            "outline_bbox_mm": bbox,
            "counts": self.counts(),
            "nets": len(self.nets()),
            "stackup": self.stackup(),
        }


def _arc_length(s: list[float], m: list[float], e: list[float]) -> float:
    ax, ay = s[:2]
    bx, by = m[:2]
    cx, cy = e[:2]
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return math.dist(s, e)
    ux = ((ax**2 + ay**2) * (by - cy) + (bx**2 + by**2) * (cy - ay) + (cx**2 + cy**2) * (ay - by)) / d
    uy = ((ax**2 + ay**2) * (cx - bx) + (bx**2 + by**2) * (ax - cx) + (cx**2 + cy**2) * (bx - ax)) / d
    r = math.dist((ux, uy), (ax, ay))
    a1 = math.atan2(ay - uy, ax - ux)
    a2 = math.atan2(by - uy, bx - ux)
    a3 = math.atan2(cy - uy, cx - ux)

    def ccw(a: float, b: float) -> float:
        return (b - a) % (2 * math.pi)

    sweep = ccw(a1, a3)
    if ccw(a1, a2) > sweep:  # mid not on the CCW path: arc goes the other way
        sweep = 2 * math.pi - sweep
    return r * sweep
