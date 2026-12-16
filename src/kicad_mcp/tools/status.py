"""kicad_status: what is installed and running, and what to fix."""

from __future__ import annotations

import shutil
from typing import Any

from .. import __version__, paths
from ..services import winshot


def register(app) -> None:
    @app.tool(title="KiCad status")
    def kicad_status() -> dict[str, Any]:
        """Check kicad-cli, the KiCad IPC API and open boards. Call this first.

        Reports versions, whether the API is enabled and reachable, which boards the PCB
        editor has open, the active tool profile, and fixes for anything missing."""
        cli_version = app.cli.version()
        api_enabled = paths.api_enabled_in_config()
        ipc = app.ipc.status()
        fixes = []
        if not cli_version:
            fixes.append("kicad-cli not found: install KiCad 10 or set KICAD_MCP_KICAD_CLI")
        if api_enabled is False:
            fixes.append("KiCad's API is off: Preferences > Plugins > 'Enable KiCad API', then "
                         "restart KiCad (or set programs.kicad-mcp.enableKicadApi in Home Manager)")
        if not shutil.which(app.config.rsvg_convert):
            fixes.append("rsvg-convert (librsvg) missing: screenshots will fail")
        return {
            "kicad_mcp": __version__,
            "profile": app.config.profile,
            "kicad_cli": cli_version,
            "config_dir": str(paths.config_dir()),
            "api_enabled_in_config": api_enabled,
            "api": ipc,
            "scriptable_live": ["pcb editor"] if ipc.get("connected") else [],
            "file_based": ["schematic", "symbol libraries", "footprint libraries",
                           "project settings", "boards not open in KiCad"],
            "window_screenshots": winshot.status(),
            "fixes": fixes,
        }

    @app.resource("kicad://status", "status", "KiCad status",
                  "What is installed and running: kicad-cli, the IPC API, open boards, "
                  "the tool profile, and fixes")
    def status_resource() -> dict[str, Any]:
        return kicad_status()
