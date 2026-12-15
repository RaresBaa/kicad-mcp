"""Structured errors with stable codes.

Tools raise :class:`KicadError`; the server turns it into
``{"error": {"code", "message", "hint"}}`` so agents can branch on the code.
"""

from __future__ import annotations

from typing import Any

# Stable codes. Add new ones here; never rename existing ones.
KICAD_NOT_RUNNING = "kicad_not_running"
API_DISABLED = "api_disabled"
NO_BOARD_OPEN = "no_board_open"
FILE_OPEN_IN_EDITOR = "file_open_in_editor"
BUSY = "busy"
TIMEOUT = "timeout"
NOT_FOUND = "not_found"
INVALID_ARGUMENT = "invalid_argument"
VERIFY_FAILED = "verify_failed"
UNSUPPORTED = "unsupported_in_kicad10"
CLI_FAILED = "cli_failed"
CLI_MISSING = "cli_missing"
PARSE_FAILED = "parse_failed"
VERSION_MISMATCH = "version_mismatch"
NO_SIM_MODEL = "no_sim_model"


class KicadError(Exception):
    def __init__(self, code: str, message: str, hint: str | None = None, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        if self.details:
            err["details"] = self.details
        return {"error": err}

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}" + (f" (hint: {self.hint})" if self.hint else "")
