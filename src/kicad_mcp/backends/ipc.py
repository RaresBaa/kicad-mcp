"""IPC backend: a running KiCad PCB editor, through kicad-python.

KiCad 10 behaviour this relies on:
- Only the PCB editor answers; other editors reply "no handler available".
- An action that opens a modal dialog blocks the whole API until a human closes it.
- After a timeout kipy's socket is unusable, so we reconnect on the next call.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from .. import errors, paths
from ..config import Config

T = TypeVar("T")

CLIENT_NAME = f"kicad-mcp-{os.getpid()}"


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve() or os.path.samefile(a, b)
    except OSError:
        return False


class Ipc:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._kicad: Any = None
        self._socket: str | None = None

    # --- connection ----------------------------------------------------------------

    def _candidates(self) -> list[str]:
        if self.config.api_socket:
            return [self.config.api_socket]
        return paths.socket_candidates()

    def connect(self) -> Any:
        if self._kicad is not None:
            return self._kicad
        try:
            from kipy import KiCad
        except ImportError as e:  # pragma: no cover - packaging problem
            raise errors.KicadError(errors.KICAD_NOT_RUNNING,
                                    f"kicad-python is not installed: {e}") from None
        candidates = self._candidates()
        if not candidates:
            raise self._not_running()
        last: Exception | None = None
        for sock in candidates:
            try:
                kicad = KiCad(socket_path=sock, client_name=CLIENT_NAME,
                              timeout_ms=self.config.api_timeout_ms)
                kicad.ping()
            except Exception as e:  # noqa: BLE001 - try the next socket
                last = e
                continue
            self._kicad, self._socket = kicad, sock
            return kicad
        raise self._not_running(str(last) if last else None)

    def _not_running(self, detail: str | None = None) -> errors.KicadError:
        enabled = paths.api_enabled_in_config()
        if enabled is False:
            return errors.KicadError(
                errors.API_DISABLED, "KiCad's IPC API is turned off",
                hint="Enable Preferences > Plugins > 'Enable KiCad API' (or set "
                     "programs.kicad-mcp.enableKicadApi in Home Manager), then restart KiCad")
        return errors.KicadError(
            errors.KICAD_NOT_RUNNING,
            "No running KiCad with the IPC API was found" + (f" ({detail})" if detail else ""),
            hint="Open the board in the PCB editor. File-based tools work without KiCad running.")

    def reset(self) -> None:
        self._kicad = None
        self._socket = None

    @property
    def socket(self) -> str | None:
        return self._socket

    # --- calls -----------------------------------------------------------------------

    def call(self, fn: Callable[[Any], T], retries: int = 4) -> T:
        """Run ``fn(kicad)``, retrying while KiCad is busy or starting, and mapping
        kipy errors. Only for reads: a retried edit could be applied twice."""
        from kipy.errors import ApiError
        from kipy.proto.common import ApiStatusCode

        delay = 0.1
        for attempt in range(retries + 1):
            kicad = self.connect()
            with self.mapped():
                try:
                    return fn(kicad)
                except ApiError as e:
                    code = getattr(e, "_code", None)
                    if code in (ApiStatusCode.AS_BUSY, ApiStatusCode.AS_NOT_READY) \
                            and attempt < retries:
                        time.sleep(delay)
                        delay *= 2
                        continue
                    raise
        raise AssertionError("unreachable")

    @contextlib.contextmanager
    def mapped(self) -> Iterator[None]:
        """Turn kipy exceptions raised inside the block into KicadError."""
        from kipy.errors import ApiError, ConnectionError as KipyConnectionError
        from kipy.proto.common import ApiStatusCode

        try:
            yield
        except KipyConnectionError as e:
            self.reset()
            if "Timed out" in str(e):
                raise errors.KicadError(
                    errors.TIMEOUT, "KiCad did not answer in time",
                    hint="KiCad may be showing a modal dialog, which blocks the API; "
                         "close it and retry") from None
            raise errors.KicadError(errors.KICAD_NOT_RUNNING, str(e)) from None
        except ApiError as e:
            code = getattr(e, "_code", None)
            raw = getattr(e, "_raw_message", "") or str(e)
            if code in (ApiStatusCode.AS_BUSY, ApiStatusCode.AS_NOT_READY):
                raise errors.KicadError(
                    errors.BUSY, "KiCad is busy or still starting",
                    hint="Finish the interactive tool in KiCad (press Esc there) and retry") from None
            if "no handler available" in raw:
                raise errors.KicadError(
                    errors.UNSUPPORTED, "KiCad 10 has no API for this editor",
                    hint="Only the PCB editor is scriptable in KiCad 10; schematic and "
                         "library tools work on the files instead") from None
            if "none of the requested IDs" in raw:
                raise errors.KicadError(errors.NOT_FOUND, "No items with those IDs") from None
            if "already has a commit in progress" in raw:
                raise errors.KicadError(errors.BUSY, raw) from None
            if "no board" in raw.lower() or "no document" in raw.lower():
                raise errors.KicadError(errors.NO_BOARD_OPEN, raw,
                                        hint="Open a board in the PCB editor") from None
            raise errors.KicadError(errors.INVALID_ARGUMENT, raw) from None

    def find_board(self, path: Path | None) -> Any | None:
        """The kipy Board for ``path`` (any board when None), switching to whichever
        running KiCad has it open."""
        from kipy.proto.common.types import DocumentType

        def has(kicad: Any) -> bool:
            for d in kicad.get_open_documents(DocumentType.DOCTYPE_PCB):
                doc = Path(d.project.path) / d.board_filename
                if path is None or _same_file(doc, path):
                    return True
            return False

        try:
            if self.call(has):
                return self.board()
        except errors.KicadError as e:
            if e.code not in (errors.KICAD_NOT_RUNNING, errors.UNSUPPORTED):
                raise
        from kipy import KiCad
        for sock in self._candidates():
            if sock == self._socket:
                continue
            try:
                kicad = KiCad(socket_path=sock, client_name=CLIENT_NAME,
                              timeout_ms=self.config.api_timeout_ms)
                if not has(kicad):
                    continue
            except Exception:  # noqa: BLE001 - not a PCB editor, or gone
                continue
            self._kicad, self._socket = kicad, sock
            return self.board()
        return None

    # --- common queries --------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """Connection summary for kicad_status; never raises."""
        try:
            kicad = self.connect()
        except errors.KicadError as e:
            return {"connected": False, **e.to_dict()}
        out: dict[str, Any] = {"connected": True, "socket": self._socket}
        try:
            from kipy.proto.common.types import DocumentType
            out["kicad_version"] = str(kicad.get_version())
            try:
                out["version_ok"] = bool(kicad.check_version())
            except Exception as e:  # noqa: BLE001
                out["version_ok"] = False
                out["version_warning"] = str(e)
            docs = self.call(lambda k: k.get_open_documents(DocumentType.DOCTYPE_PCB))
            out["open_boards"] = [
                {"file": d.board_filename, "project_dir": d.project.path} for d in docs]
        except errors.KicadError as e:
            out.update(e.to_dict())
        return out

    def board(self) -> Any:
        return self.call(lambda k: k.get_board())
