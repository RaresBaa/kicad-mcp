"""Runtime settings, from the environment (the Nix wrapper and HM module set these)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

PROFILES = ("read", "edit", "full")


@dataclass(frozen=True)
class Config:
    profile: str = "read"
    kicad_cli: str = "kicad-cli"
    # Explicit socket, e.g. ipc:///tmp/kicad/api.sock. Empty means auto-discover.
    api_socket: str = ""
    api_timeout_ms: int = 10_000
    cli_timeout_s: int = 600
    rsvg_convert: str = "rsvg-convert"
    pcbnew_python: str = ""
    # No network: datasheet and reference-design downloads are refused.
    offline: bool = False
    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, profile: str | None = None) -> Config:
        env = os.environ
        prof = profile or env.get("KICAD_MCP_PROFILE", "read")
        if prof not in PROFILES:
            raise ValueError(f"unknown profile {prof!r}; use one of {', '.join(PROFILES)}")
        return cls(
            profile=prof,
            kicad_cli=env.get("KICAD_MCP_KICAD_CLI", "kicad-cli"),
            api_socket=env.get("KICAD_API_SOCKET", ""),
            api_timeout_ms=int(env.get("KICAD_MCP_API_TIMEOUT_MS", "10000")),
            cli_timeout_s=int(env.get("KICAD_MCP_CLI_TIMEOUT_S", "600")),
            rsvg_convert=env.get("KICAD_MCP_RSVG_CONVERT", "rsvg-convert"),
            pcbnew_python=env.get("KICAD_MCP_PCBNEW_PYTHON", ""),
            offline=env.get("KICAD_MCP_OFFLINE", "") not in ("", "0", "false", "no"),
        )

    def allows(self, level: str) -> bool:
        return PROFILES.index(self.profile) >= PROFILES.index(level)
