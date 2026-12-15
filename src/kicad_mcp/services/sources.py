"""Where a board's data comes from: the live PCB editor (IPC) or the file.

When pcbnew has the board open it may hold unsaved edits, so the editor wins:
reads use its serialized text, and kicad-cli runs on a temp copy it saves.
"""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends.ipc import Ipc
from ..model.board_file import BoardFile


@dataclass
class BoardSource:
    path: Path
    live: bool
    warnings: list[str] = field(default_factory=list)
    board: Any = None  # kipy Board when live

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"source": "kicad (live, includes unsaved edits)" if self.live
                               else "file"}
        if self.warnings:
            out["warnings"] = self.warnings
        return out


def live_board(ipc: Ipc, path: Path | None) -> Any | None:
    """The kipy Board if a running pcbnew has ``path`` (or, with path None, any board) open."""
    return ipc.find_board(path)


def resolve_board(ipc: Ipc, path: str | None) -> BoardSource:
    """Pick the source for a board. ``path`` may be a .kicad_pcb, a project, or None
    for the board open in KiCad."""
    if path is None:
        try:
            board = live_board(ipc, None)
        except errors.KicadError as e:
            raise errors.KicadError(errors.NO_BOARD_OPEN, "no board path given and no live board",
                                    hint="pass the .kicad_pcb path, or open it in KiCad") from e
        if board is None:
            raise errors.KicadError(errors.NO_BOARD_OPEN, "KiCad has no board open")
        doc = board._doc  # DocumentSpecifier
        return BoardSource(Path(doc.project.path) / doc.board_filename, True, board=board)

    p = Path(path).expanduser().resolve()
    if p.is_dir() or p.suffix in (".kicad_pro", ".kicad_sch"):
        from ..model.project import find_project
        p = find_project(p).board
    if p.suffix != ".kicad_pcb":
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"not a board file: {p}")
    if not p.exists():
        raise errors.KicadError(errors.NOT_FOUND, f"{p} does not exist")
    src = BoardSource(p, False)
    if paths.open_in_editor(p):
        try:
            board = live_board(ipc, p)
        except errors.KicadError as e:
            src.warnings.append(
                f"{p.name} looks open in KiCad but the API is unreachable ({e.code}); "
                "reading the saved file, which may miss unsaved edits")
            return src
        if board is not None:
            src.live, src.board = True, board
        else:
            src.warnings.append(f"{p.name} has a lock file but no running KiCad has it open "
                                "(stale lock?); reading the file")
    return src


def board_model(ipc: Ipc, src: BoardSource) -> BoardFile:
    if src.live:
        text = ipc.call(lambda _k: src.board.get_as_string())
        return BoardFile(text, src.path)
    return BoardFile.load(src.path)


@contextlib.contextmanager
def board_file_for_cli(ipc: Ipc, src: BoardSource) -> Iterator[Path]:
    """A path kicad-cli can read: the file itself, or a temp copy of the live board."""
    if not src.live:
        yield src.path
        return
    from google.protobuf.empty_pb2 import Empty
    from kipy.proto.common.commands import editor_commands_pb2 as ec

    with tempfile.TemporaryDirectory(prefix="kicad-mcp-live-") as tmp:
        out = Path(tmp) / src.path.name
        cmd = ec.SaveCopyOfDocument()
        cmd.document.CopyFrom(src.board._doc)
        cmd.path = str(out)
        cmd.options.overwrite = True
        cmd.options.include_project = True
        ipc.call(lambda k: k._client.send(cmd, Empty))
        if not out.exists():
            raise errors.KicadError(errors.VERIFY_FAILED, "KiCad did not write the board copy")
        # Schematic parity and text variables need the rest of the project next to it.
        for f in src.path.parent.iterdir():
            if f.suffix in (".kicad_sch", ".kicad_dru") or f.name.endswith("-lib-table"):
                target = Path(tmp) / f.name
                if not target.exists():
                    target.symlink_to(f)
        yield out


def drc_summary(cli: Any, ipc: Ipc, src: BoardSource) -> dict[str, Any]:
    """DRC errors counted by type, unconnected items, and how many errors are against
    text on copper (which routing exports leave out)."""
    with board_file_for_cli(ipc, src) as path:
        report = cli.drc(path, schematic_parity=False)
    errs = [v for v in report.get("violations", []) if v.get("severity") == "error"]
    by_type: dict[str, int] = {}
    for v in errs:
        by_type[v.get("type", "?")] = by_type.get(v.get("type", "?"), 0) + 1
    text = sum(1 for v in errs if any(str(i.get("description", "")).startswith("PCB text")
                                      for i in v.get("items", [])))
    return {"errors": by_type, "unconnected": len(report.get("unconnected_items", [])),
            "against_text": text}
