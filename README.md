# kicad-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI agent work with
**KiCad 10**: read and edit schematics and boards, build symbols and footprints,
run ERC/DRC, export fabrication files, render images, and work out traces, vias and
impedance.

It talks to the PCB editor live over KiCad's IPC API, so it sees unsaved edits and
every change is one undo step. When nothing is open, it works on the files through
`kicad-cli` and a lossless s-expression editor. Every edit is checked afterwards:
schematic edits against KiCad's own netlist (and undone if that fails), board edits
by reading the result back.

## What it can do

| Area | Tools |
|---|---|
| Projects | status, project info and settings, create, portability check and fix, archive |
| Schematic | read symbols, nets and pins; place, connect (net labels), power, wires, sheets, fields, annotate, replace; ERC, BOM, export; simulate with ngspice; draw a whole circuit from [SKiDL](https://github.com/devbisme/skidl) code |
| Board | overview, footprints, nets, items, stackup; move, align, route, vias, zones, outline, text; DRC with markers in KiCad; update from schematic; update or swap footprints from their library; replicate a layout across channels; autoroute with Freerouting; current-capacity and impedance checks |
| Libraries | search; create and edit symbols (including from a datasheet pin table); IPC-7351B footprint generators (chip, molded, MELF, gull-wing, J-lead, QFN, BGA and more); import LCSC parts and SnapEDA/Ultra Librarian zips; library tables |
| Reuse | design blocks: save a sheet with its layout, place it in another project, keep copies in sync |
| Fabrication | Gerbers, drill, positions, IPC-2581, ODB++, STEP, PDF; design-rule presets and order packages for JLCPCB, PCBWay, OSH Park or generic; KiKit panels; interactive HTML BOM |
| Review | power tree, decoupling, missing data, ESD on connectors, silkscreen, and one combined report |
| Datasheets | fetch, read text, find pages, open them for you |
| Calculators | 17: trace width and current, vias, impedance, clearance, fusing, E-series, dividers, filters, LED resistors, crystal caps, I²C pull-ups, thermal |
| Images | `screenshot` renders the board, schematic, symbol, footprint or 3D view (with a mm grid on request), or grabs KiCad's real window |

There are 143 tools in the `full` profile.

## Requirements

- **KiCad 10** (its `kicad-cli` is required). For live board work, KiCad's API must
  be on: Preferences → Plugins → *Enable KiCad API*, then restart KiCad.
- Python 3.11+.
- Optional, each enables some tools:
  - `rsvg-convert` (librsvg): images
  - poppler: datasheet text and pages
  - Freerouting with Java 25: autorouting
  - ngspice: simulation
  - easyeda2kicad: LCSC import
  - KiKit: panels
  - InteractiveHtmlBom
  - a Python with `skidl`: `sch_from_skidl`

  The Nix package brings all of them.

The code is developed and tested on Linux. The Nix package is Linux-only.

## Install

### Nix

```sh
nix run github:RaresBaa/kicad-mcp -- --profile edit
```

The tools are added to the end of `PATH`, so a KiCad you have installed yourself
takes precedence. `kicad-cli` must match the version of the KiCad you run.

#### Home Manager

```nix
{
  inputs.kicad-mcp.url = "github:RaresBaa/kicad-mcp";
  # …
  imports = [ inputs.kicad-mcp.homeManagerModules.default ];
  programs.kicad-mcp = {
    enable = true;
    profile = "edit";
    userLibrary = "~/kicad-libs";        # imports, generated parts and design blocks
    claudeCode.registerMcp = true;      # adds the server to ~/.claude.json
    claudeCode.installSkill = true;     # the kicad skill, for hand edits of KiCad files
  };
}
```

The module also turns KiCad's API on (`enableKicadApi`, default on). It does this
by merging the setting into `kicad_common.json`, so your other settings are kept.

A NixOS module (`nixosModules.default`) installs the package system-wide.

### pip / uv

```sh
uv tool install git+https://github.com/RaresBaa/kicad-mcp
# or: pip install git+https://github.com/RaresBaa/kicad-mcp
```

Install KiCad 10 and any optional tools you want yourself.

## Connect a client

Claude Code:

```sh
claude mcp add kicad -- kicad-mcp --profile edit
```

Any other MCP client (stdio):

```json
{ "mcpServers": { "kicad": { "command": "kicad-mcp", "args": ["--profile", "edit"] } } }
```

Then ask the agent to start with `kicad_status`. It reports what is running and
what is missing, with the fix for each.

The server also offers MCP resources, for clients that show them:

| URI | Content |
|---|---|
| `kicad://status` | the same report as `kicad_status` |
| `kicad://projects` | KiCad projects under the server's working folder |
| `kicad://project/{name}` | one of those projects: files, text variables, net classes, sheets, open files |
| `kicad://guide` | the KiCad 10 file-format guide from the kicad skill below |

### Profiles

| Profile | Tools | Gives |
|---|---|---|
| `read` (default) | 76 | reading, checks, exports, renders, calculators |
| `edit` | 141 | plus editing schematics, boards and libraries |
| `full` | 143 | plus the autorouter and reverting the board to its saved file |

## How it treats your files

- **Boards:**
  - A board open in the PCB editor is read and changed live.
  - Nothing is saved until you (or `pcb_save`) save, and each tool call is one
    undo step.
  - A few edits (move, lock, delete) also work on a closed board file.
- **Schematics and libraries:**
  - KiCad 10 has no API for these, so they are edited as files, and only while
    KiCad does not have them open. The server refuses when it sees KiCad's lock
    file. Close the schematic editor first.
  - After every schematic edit, KiCad's netlist must show the intended
    connections, or the old files are put back.
- **Stock libraries** are never written. Parts are copied into a project or
  personal library first.
- **Downloads** (datasheets, LCSC parts, reference designs) are cached locally.
  `KICAD_MCP_OFFLINE=1` stops all network access. Text from datasheets and
  downloaded projects is labelled as third-party data in results.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `KICAD_MCP_PROFILE` | `read` | tool profile (or `--profile`) |
| `KICAD_MCP_USER_LIB` | unset | personal library folder for imports, generated parts and blocks |
| `KICAD_MCP_OFFLINE` | unset | `1` disables downloads |
| `KICAD_MCP_KICAD_CLI` | `kicad-cli` | kicad-cli to use |
| `KICAD_MCP_CLI_TIMEOUT_S` | `600` | kicad-cli timeout |
| `KICAD_MCP_API_TIMEOUT_MS` | `10000` | KiCad API timeout |
| `KICAD_MCP_PCBNEW_PYTHON` | searched | a Python that can `import pcbnew` (Specctra export for autorouting) |
| `KICAD_MCP_SKIDL_PYTHON` | searched | a Python that can `import skidl` |
| `KICAD_MCP_FREEROUTING_JAR` | `freerouting` on PATH | Freerouting jar |
| `KICAD_MCP_NGSPICE`, `KICAD_MCP_EASYEDA2KICAD`, `KICAD_MCP_KIKIT`, `KICAD_MCP_IBOM`, `KICAD_MCP_RSVG_CONVERT` | on PATH | paths to the other tools |
| `KICAD_MCP_PDF_VIEWER` | okular, evince or zathura | viewer for datasheets shown to you |

## The kicad skill

`skills/kicad/SKILL.md` describes the KiCad 10 file formats and the mistakes that
break them: uuids, the Y axis of symbol libraries, junctions, instance paths, nets
by name on boards, and lib tables. An agent can then edit a file correctly by hand
when no tool fits. Copy the folder to `~/.claude/skills/kicad`, or use the Home
Manager option above. Clients without skills can read the same text as the
`kicad://guide` resource.

## Development

```sh
nix develop                          # Python, KiCad, all optional tools
nix develop -c python -m pytest -q   # unit and integration tests (kicad-cli, KiCad's demos)
nix build                            # the package (runs unit tests)
nix flake check                      # plus integration, Home Manager and NixOS VM tests
```

The VM test starts a Sway session with the PCB editor and drives the installed
server over stdio. It needs KVM.

## License

GPL-3.0-or-later.
