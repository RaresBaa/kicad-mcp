# KiCad 10 API spike results

Run on 2026-12-14 against KiCad 10.0.8 (nixpkgs build), kicad-python 0.9.3 from the
PyPI wheel, and nixpkgs pynng 0.8.1. The fixture was the `pic_programmer` demo.
pcbnew ran headless under `xvfb-run`, with a copied config dir (`KICAD_CONFIG_HOME`)
that had `api.enable_server = true` and a private `TMPDIR` for the socket.

## Packaging

| Question | Result |
|---|---|
| Can kipy 0.9.3 be packaged without a proto toolchain? | Yes: the PyPI wheel ships the compiled `_pb2` modules, so the flake installs the wheel as-is. |
| Does it need pynng 0.9? | No: nixpkgs' pynng 0.8.1 works with `pythonRelaxDeps`. |
| protobuf | `python3Packages.protobuf5` (5.29.6). |
| `kipy.proto.board.board_jobs_pb2` | **Fails to import** in 0.9.3: it references `kiapi.common.types.Units`, which the wheel doesn't define. Jobs and exports over IPC are KiCad 11 work, so use kicad-cli. |

## IPC behaviour (KiCad 10.0.8)

| Question | Result |
|---|---|
| Version check | `check_version()` is True; ping takes about 1 ms. |
| Read speed | 63 footprints in 9 ms, 112 nets in under 1 ms, 370 tracks in 2 ms. |
| `GetOpenDocuments` | Works for PCB. Schematic, symbol, footprint and project return "no handler available". |
| `SaveDocumentToString` (`board.get_as_string()`) | Works. It returns the full live `.kicad_pcb` text (634 KB), including unsaved edits, so the file parser can read the live board too. |
| `SaveCopyOfDocument` | Works. Writes `.kicad_pcb` and `.kicad_pro` to a temp path; use this before DRC, renders and exports of a live board. |
| Commit + `UpdateItems` (move a footprint) | Works and reads back correctly. |
| Commit + `CreateItems` (track) | Works and returns the new KIID. |
| Undo/redo | `RunAction("common.Interactive.undo")` returns `RAS_OK` in about 30 ms and really removes the item. |
| `GetItemsById` with only unknown IDs | Raises `ApiError` ("none of the requested IDs were found"), not an empty list. The wrapper must translate that. |
| Unknown action | `RAS_INVALID`. |
| `RefillZones` (blocking) | About 0.5 s on this board. Fine with a 15 s timeout. |
| Two clients | Client B can begin a commit while client A has one open, and can read during A's commit. |
| Nested commit, same client | Rejected: "client … already has a commit in progress". |
| **`ParseAndCreateItemsFromString`** | **A stub**: status 0 and no items, both for a bare `.kicad_mod` and wrapped in `(kicad_pcb …)`. Footprints have to be built as full `FootprintInstance` protos. |
| **`RunAction` on a modal dialog** (`common.Control.updatePcbFromSchematic`) | **Blocks the whole API** until the dialog is closed: the call and every later request time out. `pcb_run_action` must use an allowlist of non-modal actions, and the server must never trigger dialogs. |
| Lock files | pcbnew creates `~<name>.kicad_pcb.lck` and `~<name>.kicad_pro.lck` next to the files. |
| Action names | 548 `pcbnew.*` / `common.*` names can be pulled out of `_pcbnew.kiface` with `strings`. Those become the allowlist source. |

## kicad-cli on a `SaveCopyOfDocument` copy

| Command | Time | Notes |
|---|---|---|
| `pcb drc --format json --severity-all --schematic-parity` | 1.5 s | JSON keys: `violations`, `unconnected_items`, `schematic_parity`; each item has `uuid` and `pos`. |
| `sch erc --format json` | 1.1 s | Violations are listed per sheet. |
| `sch export netlist --format kicadsexpr` | 0.3 s | |
| `pcb export svg` | 0.5 s | |
| `pcb render` 800×600 | 0.8 s | |
| `sch export svg` | 0.3 s | One SVG per sheet. |

**Locale:** report descriptions use the user's locale ("10,0000 mm"). Run kicad-cli
with `LC_ALL=C` and parse positions from the JSON fields, never from the text.

## Decisions

- **S-expression backend:** our own lossless CST, tested for byte-identical
  round-trips on every demo project shipped with KiCad. askiff is not used: it is
  git-only, and the CST is small.
- **Update PCB from schematic:** option (a), our own netlist sync over IPC, because
  the dialog route blocks the API.
- **Footprint placement over IPC:** build `FootprintInstance` protos from the parsed
  library `.kicad_mod`.
- **Live board reads:** IPC for structured queries, and `get_as_string()` plus the
  CST for anything the protos don't expose.
