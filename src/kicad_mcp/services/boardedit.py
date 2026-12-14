"""Basic edits of a .kicad_pcb file that no KiCad has open: move, rotate, lock, delete.

In the file a footprint's pads, shapes and texts are stored relative to its anchor,
but pad and text angles include the footprint's rotation, and zones inside a
footprint use board coordinates. A move or rotation keeps all of that consistent.
"""

from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path

from .. import errors, paths
from ..backends import sexpr
from ..backends.sexpr import Sym


class BoardEdit:
    """A board file opened for editing; nothing is written until save()."""

    def __init__(self, path: Path) -> None:
        if paths.open_in_editor(path):
            raise errors.KicadError(
                errors.FILE_OPEN_IN_EDITOR, f"{path.name} has a KiCad lock file",
                hint="KiCad (or a crashed one: delete the ~….lck file) has it open; edit it "
                     "live in the PCB editor instead")
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        self.doc = sexpr.parse(self.text)
        self.root = self.doc.root

    # --- lookup ------------------------------------------------------------------

    def footprints(self, refs: list[str]) -> dict[str, sexpr.SList]:
        by_ref = {}
        for fp in self.root.lists("footprint"):
            by_ref.setdefault(reference(fp), fp)
        missing = [r for r in refs if r not in by_ref]
        if missing:
            raise errors.KicadError(errors.NOT_FOUND, f"no footprint {', '.join(missing)} "
                                    "on the board")
        return {r: by_ref[r] for r in refs}

    def items_by_uuid(self, uuids: list[str]) -> list[sexpr.SList]:
        want = set(uuids)
        found = {}
        for node in self.root.lists():
            uid = node.get("uuid") or node.get("tstamp")
            if uid in want:
                found[uid] = node
        missing = [u for u in uuids if u not in found]
        if missing:
            raise errors.KicadError(errors.NOT_FOUND, f"no top-level item {', '.join(missing)}",
                                    hint="only whole items (footprints, tracks, vias, zones, "
                                         "drawings) can be deleted from the file")
        return [found[u] for u in uuids]

    # --- edits -------------------------------------------------------------------

    def place(self, fp: sexpr.SList, pos: list[float] | None, rot: float | None) -> None:
        """Move a footprint's anchor to pos and/or set its rotation (degrees)."""
        x, y, old = anchor(fp)
        nx, ny = pos if pos is not None else (x, y)
        new = old if rot is None else rot
        delta = new - old
        if any(True for _ in fp.lists("dimension")):
            raise errors.KicadError(errors.UNSUPPORTED, f"{reference(fp)} contains a dimension",
                                    hint="open the board in KiCad and move it live")
        at = fp.find("at")
        _set_angle_at(at, [nx, ny], _fp_angle(new))
        if delta:
            for kind in ("pad", "property", "fp_text", "fp_text_box"):
                for child in fp.lists(kind):
                    cat = child.find("at")
                    if cat is not None:
                        nums = cat.nums()
                        old_a = nums[2] if len(nums) > 2 else 0.0
                        _set_angle_at(cat, nums[:2], _child_angle(old_a + delta))
        for zone in fp.lists("zone"):
            for xy in zone.walk("xy"):
                px, py = xy.nums()[:2]
                dx, dy = _rotate(px - x, py - y, delta)
                atoms = xy.atoms()
                atoms[0].set(round(nx + dx, 6))
                atoms[1].set(round(ny + dy, 6))

    def set_locked(self, node: sexpr.SList, locked: bool) -> None:
        for atom in node.atoms():
            if atom.raw == "locked":  # the older bare flag
                node.items.remove(atom)
        flag = node.find("locked")
        if locked:
            if flag is None:
                anchor_node = node.find("layer") or node.find("at")
                new = sexpr.build([Sym("locked"), Sym("yes")])
                if anchor_node is not None:
                    node.insert(node.items.index(anchor_node), new)
                else:
                    node.append(new)
            else:
                flag.atoms()[0].set(Sym("yes"))
        elif flag is not None:
            node.remove(flag)

    def delete(self, node: sexpr.SList) -> None:
        self.root.remove(node)

    def save(self) -> None:
        text = self.doc.to_str()
        sexpr.parse(text)  # never write something we cannot read back
        if paths.open_in_editor(self.path):
            raise errors.KicadError(errors.FILE_OPEN_IN_EDITOR,
                                    f"{self.path.name} was opened in KiCad meanwhile")
        fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            os.chmod(tmp, self.path.stat().st_mode & 0o777)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def reference(fp: sexpr.SList) -> str:
    for p in fp.lists("property"):
        if p.value(0) == "Reference":
            return p.value(1, "") or ""
    for t in fp.lists("fp_text"):
        if t.value(0) == "reference":
            return t.value(1, "") or ""
    return ""


def anchor(fp: sexpr.SList) -> tuple[float, float, float]:
    nums = fp.find("at").nums()
    return nums[0], nums[1], nums[2] if len(nums) > 2 else 0.0


def is_locked(node: sexpr.SList) -> bool:
    flag = node.find("locked")
    return any(a.raw == "locked" for a in node.atoms()) or (
        flag is not None and flag.value(0, "yes") == "yes")


def _rotate(x: float, y: float, deg: float) -> tuple[float, float]:
    # Board y points down; positive angles turn counter-clockwise on screen.
    t = math.radians(deg)
    return x * math.cos(t) + y * math.sin(t), -x * math.sin(t) + y * math.cos(t)


def _fp_angle(a: float) -> float:
    """Footprint angles as KiCad writes them: (-180, 180]."""
    a = round(a % 360, 6)
    return a - 360 if a > 180 else a


def _child_angle(a: float) -> float:
    """Pad and text angles as KiCad writes them: [0, 360)."""
    a = round(a % 360, 6)
    return 0.0 if a == 360 else a


def _set_angle_at(at: sexpr.SList, xy: list[float], angle: float) -> None:
    atoms = at.atoms()
    atoms[0].set(round(xy[0], 6))
    atoms[1].set(round(xy[1], 6))
    if len(atoms) > 2:
        atoms[2].set(angle)
    elif angle:
        at.items.append(sexpr.Atom(sexpr.fmt_num(angle), " "))
