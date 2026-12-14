"""kicad-cli subprocess backend: checks, exports, renders, netlists."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import errors
from ..config import Config


@dataclass
class CliResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str


class KicadCli:
    def __init__(self, config: Config) -> None:
        self.config = config

    @property
    def exe(self) -> str | None:
        return shutil.which(self.config.kicad_cli)

    def run(self, *args: str, check: bool = True, timeout: int | None = None,
            ok_codes: tuple[int, ...] = (0,)) -> CliResult:
        exe = self.exe
        if not exe:
            raise errors.KicadError(
                errors.CLI_MISSING, f"{self.config.kicad_cli} not found on PATH",
                hint="Install KiCad 10 or set KICAD_MCP_KICAD_CLI")
        env = dict(os.environ)
        # Report texts follow the locale ("10,0000 mm"); keep them parseable.
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        cmd = [exe, *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                                  timeout=timeout or self.config.cli_timeout_s)
        except subprocess.TimeoutExpired:
            raise errors.KicadError(errors.TIMEOUT, f"kicad-cli timed out: {' '.join(args[:3])}")
        result = CliResult(cmd, proc.returncode, proc.stdout, proc.stderr)
        if check and proc.returncode not in ok_codes:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-8:]
            raise errors.KicadError(
                errors.CLI_FAILED, f"kicad-cli {' '.join(args[:2])} failed ({proc.returncode})",
                output="\n".join(tail))
        return result

    def version(self) -> str | None:
        try:
            return self.run("version", timeout=30).stdout.strip()
        except errors.KicadError:
            return None

    # --- checks ------------------------------------------------------------------

    def drc(self, board: Path, schematic_parity: bool = True, refill_zones: bool = False,
            all_track_errors: bool = False) -> dict:
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
            out = Path(tmp) / "drc.json"
            args = ["pcb", "drc", "--format", "json", "--severity-all", "--units", "mm",
                    "-o", str(out)]
            if schematic_parity:
                args.append("--schematic-parity")
            if refill_zones:
                args.append("--refill-zones")
            if all_track_errors:
                args.append("--all-track-errors")
            # kicad-cli exits 5 when it finds violations with --exit-code-violations; we
            # don't pass that flag, but accept it to be safe.
            self.run(*args, str(board), ok_codes=(0, 5))
            return _read_json(out)

    def erc(self, schematic: Path) -> dict:
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
            out = Path(tmp) / "erc.json"
            self.run("sch", "erc", "--format", "json", "--severity-all", "--units", "mm",
                     "-o", str(out), str(schematic), ok_codes=(0, 5))
            return _read_json(out)

    def netlist(self, schematic: Path, fmt: str = "kicadsexpr") -> str:
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
            out = Path(tmp) / "netlist.net"
            self.run("sch", "export", "netlist", "--format", fmt, "-o", str(out), str(schematic))
            return _read_text(out)

    # --- exports -----------------------------------------------------------------

    def export(self, kind: str, subcommand: str, source: Path, output: Path,
               *extra: str) -> list[Path]:
        """Run ``kicad-cli <kind> export <subcommand>`` and check the output exists.

        ``output`` is a file or a directory depending on the exporter."""
        output.parent.mkdir(parents=True, exist_ok=True)
        before = set(output.iterdir()) if output.is_dir() else set()
        self.run(kind, "export", subcommand, *extra, "-o", str(output), str(source))
        return _outputs(output, before)

    def render(self, board: Path, output: Path, side: str = "top", width: int = 1600,
               height: int = 1200, quality: str = "basic", zoom: float = 1.0,
               rotate: str | None = None, perspective: bool = False) -> Path:
        args = ["pcb", "render", "--side", side, "--width", str(width),
                "--height", str(height), "--quality", quality, "--zoom", str(zoom)]
        if rotate:
            args += ["--rotate", rotate]
        if perspective:
            args.append("--perspective")
        self.run(*args, "-o", str(output), str(board))
        _check_file(output)
        return output


def _outputs(output: Path, before: set[Path]) -> list[Path]:
    if output.is_dir():
        new = sorted(p for p in output.iterdir() if p not in before or p.stat().st_size)
        files = [p for p in new if p.is_file()]
        if not files:
            raise errors.KicadError(errors.VERIFY_FAILED,
                                    f"kicad-cli reported success but wrote nothing to {output}")
        return files
    _check_file(output)
    return [output]


def _check_file(path: Path) -> None:
    if not path.exists() or path.stat().st_size == 0:
        raise errors.KicadError(errors.VERIFY_FAILED,
                                f"kicad-cli reported success but {path} is missing or empty")


def _read_text(path: Path) -> str:
    _check_file(path)
    return path.read_text(encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(_read_text(path))
