# kicad-mcp: implementation plan

An MCP server that lets AI agents work with **all of KiCad 10**: the project manager,
schematic editor, PCB editor, symbol and footprint libraries/editors, fabrication outputs,
and engineering calculators. It ships as a Nix flake.

Status: plan, 2026-12-14 (decisions: GPL-3.0-or-later; no guictl dependency; sourcing APIs decided later). Target is KiCad 10.0.x (10.0.8 locally). KiCad 11 is out of scope until it is released.

---

## 1. Research findings that shape the design

### 1.1 What KiCad 10 actually exposes

| Surface | KiCad 10 reality | Use it for |
|---|---|---|
| **IPC API** (protobuf over nng; `kicad-python` / `kipy` 0.9.x) | **PCB editor only** is real. It covers items (footprints, tracks, arcs, vias, pads, zones, shapes, text, dimensions, groups), commits (one undo step each), selection, nets/connectivity, stackup (read), layers, origins, title block, zone refill, `RunAction`, save/revert, hit-test, `InteractiveMoveItems`, `InjectDrcError`, and variants. The common handler adds text variables and net classes. **Schematic** handler is a stub (no GetItems, update/delete TODO). **No handler** in the symbol editor, footprint editor or project manager. **No** open/close document, DRC, plot/export, design rules or place-from-library. | Live PCB editing with undo |
| **kicad-cli 10** | ERC, DRC (`--schematic-parity`, `--refill-zones --save-board`), sch export (netlist, BOM, PDF, SVG, DXF, python-bom XML), pcb export (Gerber, drill, pos, IPC-2581, ODB++, IPC-D-356, STEP/STPZ/GLB/STL/BREP/XAO/VRML/PLY/U3D, 3D PDF, SVG/PDF/DXF/PS, stats), `pcb render` (raytraced PNG/JPEG), `pcb import` (Altium, Eagle, PADS, CADSTAR, Fabmaster, P-CAD, SolidWorks PCB), sym/fp SVG export, all `upgrade`s, and `jobset run` | Checks, exports, renders, imports |
| **Files** (S-expressions; `.kicad_pro` is JSON) | Everything is in the files. Edits are only safe while the matching editor does not have the file open, since editors don't reload by themselves. | Schematics, symbol and footprint libraries, lib tables, project settings, custom DRC rules (`.kicad_dru`), and board edits when no PCB editor is open |
| **SWIG `pcbnew`** | Deprecated, still shipped in 10 (`python3Packages.kicad`). Runs headless. | Only the few things nothing else can do: Specctra DSN export for Freerouting. Run it in a subprocess with KiCad's own Python so it never enters our process. |

Local facts:
- This machine's KiCad build has IPC (`libkiapi.so`).
- `api.enable_server` is **false** in `~/.config/kicad/10.0/kicad_common.json`.
- The socket is `ipc:///tmp/kicad/api.sock` (it follows `$TMPDIR`, and a PID suffix is added if more than one instance runs).

### 1.2 Lessons from existing KiCad MCP servers
There are about 10 servers: mixelpixx (3.9k★), kicad-mcp-pro, lamaalrajih (stale), Seeed, copper, blwfish, ProductOfAmerica, kicad-mcp-layer, and the kicad-happy skills. None is IPC-first on KiCad 10, covers every editor, and has a Nix flake, so **we build our own** and borrow ideas. The recurring failures:

1. **Tools that report success but did nothing** (silent no-op exports, deletes that don't delete, zero-size text). → Every write is **verified by reading it back**, and every export checks that the output file exists and is non-empty.
2. **Two backends overwriting each other** (a stale SWIG copy saved over IPC edits; schematic edits lost because the file was open in KiCad). → **One owner per file at any moment** (§2.1), with lock-file detection.
3. **Too many tools / the model fighting the plugin.** ProductOfAmerica measured plain Claude Code with file editing beating their 109-tool plugin. → Tools must be **better than raw file editing**: high-level and verified. Expose a **small default profile**. **Never forbid** direct file edits; document the file formats in a skill instead.
4. Hierarchical sheet instance paths and annotation are hard to get right. KiCad 10 lib tables have a nested `Table` row type. File-format version headers must not be hard-coded constants. JSON Schemas must stay plain 2020-12 (no tuple schemas). IDs must be returned as plain strings, not protobuf text.

### 1.3 Libraries
- **S-expression editing:** kiutils is stale and lossy, kicad-skip changes formatting, and kicad-sch-api covers schematics only and pulls in mcp/fastmcp. askiff (antmicro, KiCad 10, lossless) looks best on paper but is git-only and new. → **Write a small lossless CST of our own** (about 500 lines): tokens keep their whitespace, and edits splice nodes. Evaluate askiff in phase 0 as an alternative.
- **Nix:**
  - nixpkgs has `mcp` 2.3.0, `scikit-rf`, `sexpdata`, `skidl` 2.2.1, `freerouting` 2.6.0 (Java 25), `kikit`, `kibot`, `interactive-html-bom` and `kicad` (SWIG module).
  - **`kicad-python` in nixpkgs is 0.5.0**. We need **0.9.3**, which needs `protobuf>=5.29,<6` (`python3Packages.protobuf5`) and `pynng>=0.9` (nixpkgs has 0.8.1). Both are overrides in our flake.
- **Freerouting 2.6:** headless `java -jar … -de board.dsn -do board.ses --gui.enabled=false`, with ndjson progress and a `-drc` JSON option.
- **Parts:** jlcsearch (no key) and the yaqwsx/jlcparts offline DB. DigiKey, Mouser and Nexar need keys. Which providers to support is **deferred**.

---

## 2. Architecture

```
Claude Code ─MCP stdio─▶ kicad-mcp (Python, mcp SDK)
                           ├─ tools/      (MCP tool layer, profiles, docs)
                           ├─ services/   (project, schematic, board, symbols, footprints, fab, calc, review)
                           └─ backends/
                               ├─ cli      → kicad-cli subprocess (ERC/DRC/export/render/import)
                               ├─ ipc      → kipy → /tmp/kicad/api.sock → running pcbnew (live PCB)
                               ├─ files    → lossless S-expr CST + JSON (sch, sym, mod, libtables, pro, dru, pcb-offline)
                               ├─ pcbnew   → subprocess in KiCad's Python (DSN export only)
                               └─ router   → freerouting subprocess
```

- **Python**, like fusion-freecad, because kipy is Python-only. Use the same `mcp` 2.x / 1.x compatibility import and the same `pyproject` + hatchling + uv setup.
- **Single process.** Unlike fusion-freecad there is no bridge inside the app: kipy talks to KiCad directly.
- **Units:** the tool API is always **millimetres and degrees**. Internally IPC uses nm, and the files use mm. All conversion lives in `units.py`.
- **Addressing:** reference designators (`R1`, `U3.7` for a pin) and net names first; KIIDs as plain UUID strings as a fallback.
- **Errors:** structured `{error:{code,message,hint}}` with stable codes. Examples: `kicad_not_running`, `api_disabled`, `file_open_in_editor`, `busy`, `not_found`, `verify_failed`, `unsupported_in_kicad10`.
- **Busy and timeouts:** retry `AS_BUSY` with backoff, set `timeout_ms` per call (zone refill can take seconds), and use a stable `client_name` per session.

### 2.1 Backend selection per artifact (the core rule)

| Artifact | Editor open on it | Writes go through | Reads come from |
|---|---|---|---|
| `.kicad_pcb` | pcbnew has it open (IPC `GetOpenDocuments`) | **IPC only**; file writes refused | IPC (live) |
| `.kicad_pcb` | not open | files (CST) | files |
| `.kicad_sch` | eeschema has it open (lock file `~name.kicad_sch.lck`) | refused by default; `reload_strategy` option (§2.5) | files (warns that unsaved GUI edits are invisible) |
| `.kicad_sch` | not open | files | files, plus `kicad-cli sch export netlist` as the **authoritative connectivity** |
| `.kicad_sym` / `.pretty/*.kicad_mod` | symbol/footprint editor open on the lib | refused (lock) | files |
| lib tables, `.kicad_pro`, `.kicad_dru` | any | files (JSON/CST); warn that KiCad must reload | files |

DRC/ERC and exports run on **saved files**. When pcbnew is live and the board is dirty, `run_drc` first calls IPC `SaveDocument` (only with `save_first=true`, or `SaveCopyOfDocument` to a temp file, which is the default and leaves the user's file untouched). Results can be pushed back as markers with `InjectDrcError`.

### 2.2 Verification
- Every mutating tool returns what changed: IDs, a before/after summary, and the result of reading it back.
- File writes are atomic (temp file + rename) and keep a `.bak` per session.
- After a file write, run `kicad-cli … upgrade --dry`-style parse validation (export to a temp file) so that a file KiCad can't load is never left behind.

### 2.3 Visual feedback (agents need to *see*)
- `render_schematic(sheet?)`: `sch export svg` → PNG via `rsvg-convert`, returned as an MCP image.
- `render_pcb_layers(layers, region?)`: `pcb export svg` → PNG.
- `render_3d(side|rotate, zoom)`: `pcb render` PNG.
- `render_symbol` / `render_footprint`: `sym|fp export svg` → PNG.
- Live board: render from a `SaveCopyOfDocument` temp file so unsaved edits show up.

**`screenshot` tool (like fusion-freecad's), so the agent can see what is happening.** It returns an MCP image. There are two modes:
- `mode="view"` (default; no GUI needed, nothing private on screen leaks):
  - For the PCB, it renders what the editor holds right now: `SaveCopyOfDocument` → `pcb export svg` with the editor's **visible layers** (from IPC `GetVisibleLayers`), cropped to a `region`, an item set or the current **selection** bounding box (IPC `GetBoundingBox`), and with selected items highlighted.
  - It can also give a 3D view (`pcb render`).
  - For the schematic, symbols and footprints it renders from the files.
  - This is the closest equivalent to fusion-freecad's in-app view capture.
- `mode="window"`: a real screenshot of the KiCad window, which shows dialogs, zoom, the ratsnest and DRC markers as the user sees them. Backends are tried in order and reported in `kicad_status`:
  - KDE Wayland: `spectacle -b -n`, with a KWin script that finds the KiCad window by title and either raises it (active window) or gives its geometry to crop a full-screen grab;
  - wlroots: `grim -g` with the window geometry from `hyprctl` or `swaymsg`;
  - GNOME: the xdg-desktop-portal Screenshot API (may ask the user once);
  - X11 and Xvfb (tests, VM): `import -window <id>` via `xdotool search --name`.

  Only KiCad's window is captured (cropped), never the whole desktop, unless `full_screen=true` is passed. If no backend works, it falls back to `view` mode and says so.

**Optional scale overlay** (`scale=true`, or a `grid_mm` step), so the agent can read sizes and positions off the image:
- It is drawn into the SVG before rasterising: a light grid with a "nice" step chosen automatically (0.1/0.2/0.5/1/2/5/10 mm, so there are about 8–12 lines across), board coordinates in mm along the edges (the same coordinates that the `pcb_*` tools take), and a labelled scale bar in a corner.
- Optionally, each footprint gets its reference designator and size (`label_footprints=true`).
- The tool result also returns the mapping as data, so the agent can convert pixels to mm exactly: `{mm_per_px, origin_mm, region_mm, grid_mm}`.
- This works for every view-mode image: PCB layers, schematic (in mm, or mils for the 50-mil grid), symbols and footprints. The top-down 3D render gets an approximate scale (orthographic, computed from the board bounding box).
- Window screenshots get no scale, because KiCad 10 has no API to read the editor's zoom or viewport. The result says so and suggests view mode.

### 2.4 Tool profiles
`--profile` / `KICAD_MCP_PROFILE`:
- `read` (default for new users): inspection, renders, checks and calculators. About 30 tools.
- `edit`: adds file/IPC writes.
- `full`: adds routing, fab and sourcing.

Tools carry MCP `readOnlyHint` and `destructiveHint` annotations. Group names are used as prefixes (`sch_`, `pcb_`, `sym_`, `fp_`, `fab_`, `calc_`, `lib_`, `prj_`).

### 2.5 Gaps KiCad 10 has no API for (and how we close them)
| Gap | Plan |
|---|---|
| Open a project/board in the GUI | `prj_open_in_kicad` launches `kicad file.kicad_pro` / `pcbnew file.kicad_pcb` / `eeschema file.kicad_sch` and waits for the IPC socket and `GetOpenDocuments` |
| Make eeschema pick up file edits | Detect the lock file and refuse by default; otherwise tell the user to use File → Revert. No GUI automation dependency (guictl is out of scope); revisit later |
| Update PCB from Schematic (F8) | **Our own sync** (decided in phase 0): export the netlist, diff it against the board, create footprints via IPC by building `FootprintInstance` protos from the library `.kicad_mod` (`ParseAndCreateItemsFromString` is a stub in 10.0.8), and update pad nets, values and fields. Triggering the dialog through `RunAction` is ruled out: a modal dialog blocks the whole API |
| Design rules / net classes | `.kicad_pro` JSON (`board.design_settings`, `net_settings`) and `.kicad_dru` custom rules (file backend), followed by a reload. Net classes are also available over IPC (`Get/SetNetClasses`) |
| Autorouting | DSN via the SWIG subprocess → Freerouting → **parse SES ourselves → IPC `CreateItems` in one commit** (one undo; no board reload needed). Offline boards: write SES tracks into the file |
| Footprint/symbol editor windows | No API: libraries are edited as files, and the agent is told to close or reload the editor |

---

## 3. Tool surface (target)

Names are indicative.

### Project manager (`prj_`)
- **Status:** `kicad_status`: versions (kicad-cli, IPC), API enabled?, socket, open documents, lock files, and fixes for whatever is missing.
- **Projects:**
  - `prj_list(root)`, `prj_info` (files, sheets, text variables, net classes, variants).
  - `prj_create(name, template?)`, from KiCad's templates dir or blank.
  - `prj_open_in_kicad`, `prj_archive` (zip).
- **Settings:** `prj_text_vars_get/set`, `prj_netclasses_get/set` (+ pattern assignments), `prj_design_rules_get/set` (constraints from `.kicad_pro`), `prj_custom_rules_get/set` (`.kicad_dru`, validated by running DRC).
- **Libraries:** `lib_tables_get`, `lib_add(sym|fp, path, nickname, scope=project|global)`, `lib_remove`. Handles the KiCad 10 nested `Table` rows.
- **Search:** `lib_search_symbols(query)` / `lib_search_footprints(query)` over the system and project libs, with an index cached by mtime.
- **Import:** `prj_import(file, format)` wraps `pcb import` (Altium, Eagle, …).

### Schematic (`sch_`), file backend
- **Read:**
  - `sch_overview`: hierarchy, sheets, symbol count, nets, unannotated parts, missing fields/footprints.
  - `sch_list_symbols(filter)`: ref, value, footprint, lib_id, fields, DNP/BOM/board flags, unit, sheet path.
  - `sch_get_symbol(ref)`: also pin numbers, names, types and absolute pin positions.
  - `sch_nets` / `sch_net(name)`: from the kicad-cli netlist, giving pins per net.
  - `sch_pin_net(ref.pin)`.
  - `sch_find(text)`.
- **Write (high level, the important part):** all checked against kicad-cli's netlist after
  writing, with the old files put back if KiCad cannot load the result or the connections
  are not the ones asked for.
  - `sch_place_symbol(lib_id, ref?, value, footprint, at, rotation, mirror, unit, fields)`: copies the lib symbol into `lib_symbols`, generates UUIDs and instances for the right hierarchy path, and auto-places on a grid if `at` is omitted.
  - `sch_connect(pins=[…], net)`: **connects by placing net labels on pin endpoints** (with a short stub wire), so no wire routing is needed. This is robust, readable and verifiable through the netlist.
  - `sch_add_wire(points)`, `sch_add_label(kind=local|global|hier, text, at)`, `sch_add_power(symbol, at|pin)`, `sch_no_connect(pin)`, `sch_add_junction`.
  - `sch_set_fields(refs|filter, {field: value})` for bulk edits such as MPN, LCSC, DNP or footprints.
  - `sch_move` (also rotates and mirrors) / `sch_delete(ref|uuid)`.
  - `sch_add_sheet(name, file, size, pins)` and `sch_add_text` (`sch_add_textbox` later).
  - `prj_create(folder, name)`: a new project with an empty root schematic.
  - `sch_annotate(scope, order, start)` (our own, hierarchy-aware) and `sch_replace_symbol(ref, new_lib_id)` (keeping pin mapping and fields).
- **Check/export:**
  - `sch_erc` (JSON, grouped and explained).
  - `sch_export(pdf|svg|dxf|netlist[kicad|spice|orcad…]|bom)`.
  - `sch_bom(group_by, fields)`, returned as structured rows.
  - `render_schematic`.
- **Optional:** `sch_from_skidl(code)`, which generates a netlist/schematic from SKiDL for big circuits (done 2026-12-16).

### PCB (`pcb_`), IPC live / file offline
- **Read:**
  - `pcb_overview`: size, layers, stackup, counts, unrouted nets, net classes.
  - `pcb_list_footprints(filter)`, `pcb_get_footprint(ref)` (pads with nets), `pcb_nets`, `pcb_net(name)` (items, routed length, unrouted count).
  - `pcb_items(type, layer, net, region)`, `pcb_selection`, `pcb_hit_test(point)`, `pcb_stackup`.
- **Placement:**
  - `pcb_move(refs, to|by, rotation, side)`, `pcb_align/distribute(refs, axis)`.
  - `pcb_place_group(refs, pattern=row|grid|circle, origin, pitch)`, `pcb_place_near(ref, anchor_ref, side, gap)` (decoupling caps next to an IC pin).
  - `pcb_flip`, `pcb_lock`, `pcb_interactive_move(refs)` (hands the move to the user).
- **Routing:**
  - `pcb_add_track(points|from_pad,to_pad, width, layer, net)`, using 45° auto-bends for pad-to-pad.
  - `pcb_add_via(at, size, drill, net, layers)`, `pcb_add_arc`.
  - `pcb_delete(items)`, `pcb_set_track_width(net|items, width)`.
  - `pcb_autoroute(nets?, passes, keep_existing)`, which runs Freerouting (§2.5).
- **Copper:**
  - `pcb_add_zone(net, layer(s), outline|board, clearance, min_width, thermal relief, priority)`, `pcb_refill_zones`.
  - `pcb_via_stitch(zone|region, pitch, net)` and `pcb_via_fence(track, pitch, offset)`.
  - `pcb_teardrops(set)`.
- **Mechanical:**
  - `pcb_board_outline(rect|rounded|polygon, size)`, `pcb_add_mounting_holes(positions, size)`.
  - `pcb_add_text`, `pcb_add_dimension`, `pcb_add_graphic`.
  - `pcb_set_origin`, `pcb_title_block`.
- **View:** `pcb_set_visible_layers`, `pcb_set_active_layer`, `pcb_select(items)`, `pcb_run_action(name)` (an escape hatch restricted to an allowlist of non-modal actions, because a modal dialog blocks the API).
- **Lifecycle:** `pcb_save`, `pcb_revert`, `pcb_undo` (via RunAction).
- **Sync:** `pcb_update_from_schematic` (§2.5) and `pcb_parity_check` (`drc --schematic-parity`).
- **Check:**
  - `pcb_drc` (grouped and explained, optionally injected as markers).
  - `pcb_check_current_capacity`: uses each net class or net current from a text variable or field, the stackup copper thickness and the calculators, then flags undersized tracks and vias.
  - `pcb_check_impedance(net_class)`: computes Z0 / Zdiff from the stackup and track geometry.
  - `pcb_length_report(nets|diff pairs)` for length matching.
- **Variants:** `pcb_variants_*` (KiCad 10 feature).
- **As built (phase 3, first part):** `pcb_items` (by UUID, type, net, layer, region or
  hit test at a point), `pcb_selection`, `pcb_select`, `pcb_view`, `pcb_move` (to/by,
  rotation, side; several refs move as a group), `pcb_place` (row, column, grid,
  circle), `pcb_place_near` (next to a pin, outside the anchor part), `pcb_align`,
  `pcb_lock`, `pcb_interactive_move`, `pcb_add_track` (corners or pad to pad with a 45°
  bend; net and net-class width inferred; SMD pad layer checked), `pcb_add_via`
  (net-class size), `pcb_set_track_width`, `pcb_add_zone` (defaults to the board
  outline's box, filled), `pcb_refill_zones`, `pcb_delete`, `pcb_board_outline` (rounded
  rectangle or polygon), `pcb_add_graphic`, `pcb_add_text`, `pcb_save`, `pcb_undo`,
  `pcb_redo`, `pcb_revert`, `pcb_open`. Each edit is one KiCad commit and is read back;
  a flip is a separate undo step because KiCad applies it outside the commit. Results
  report `undo_steps`. Reads look through every running KiCad for the board.
- **As built (phase 3, second part):** `pcb_add_footprint` builds a `FootprintInstance`
  from the library `.kicad_mod` (pads incl. custom and chamfered, drills, shapes,
  texts, fields, 3D models, attributes; pad nets optional). Children go in board
  coordinates already rotated, since KiCad does not rotate them on create; custom pad
  primitives stay pad-relative. Checked by saving and comparing the pads with the
  library. The bottom side is created at 180 − angle and then flipped (KiCad's default
  flip turns a into 180 − a). `pcb_mark` and `pcb_drc_show` inject DRC markers
  (`InjectDrcError` works in 10.0.8; markers can't be listed over the API, so ours are
  remembered per board for clearing, and they are never saved). Injecting leaves the
  client's commit open unless it runs inside one we push.
  Headless test KiCad: a fresh config shows the startup wizard unless
  `do_not_show_again` has both `data_collection_prompt` and `update_check_prompt` and
  the library tables exist; on Wayland, `GDK_BACKEND=x11` without `WAYLAND_DISPLAY`
  keeps it inside Xvfb.
  The window-mode screenshot is built for KDE (a KWin script reports the window over
  DBus via jeepney; spectacle grabs the desktop, cropped with rsvg-convert; a covered
  KiCad is raised for the grab and focus handed back), Hyprland/sway (grim), GNOME
  (portal, whole desktop only) and X11/Xvfb/XWayland (xwininfo + import). A locked
  screen is detected (the grab would show the lock screen) and falls back to view mode.
  Only KDE and Xvfb are tested; the Hyprland, sway and GNOME paths are untested.
  Offline file fallback: with a board path that no KiCad has open, `pcb_move` (no
  flip), `pcb_lock` and `pcb_delete` edit the file through the CST. In the file, pad
  and text angles include the footprint rotation, and footprint zones are in board
  coordinates, so a rotation updates both. Checked against kicad-cli's position export.
  Phase 3 is complete.

  **Phase 4 as built.** Schematic edits go through `SchematicEdit`, which loads the
  whole hierarchy, refuses if any sheet file has a lock, and writes atomically.
  - **Placement:** library symbols are flattened (`extends` merged onto the parent, units
    renamed) when copied into `lib_symbols`. A placed symbol gets field positions mapped
    through its transform, but keeps the field angles, because KiCad turns them when it
    draws them. Its instance gets one `(path … (reference …))` for every use of its sheet.
  - **Geometry:** a library point goes through a y flip, then a rotation
    (counter-clockwise on screen), then the mirror. This was checked on every demo
    symbol: rotate-then-mirror puts 505 of 530 pins of rotated and mirrored symbols on a
    wire end or label, where the other orders put about half.
  - **Auto-placement:** scans a 12.7 mm grid for a spot where the symbol's box (with
    room for a stub and label on each pin) clears everything else.
  - **Connections:** `sch_connect` puts a label at the end of a 2.54 mm stub. A local
    label shows in the netlist as `/<sheet path>/NAME`, with `/` written as `{slash}`.
    Power symbols stay upright: straight out, or out and then bent toward the symbol's
    own direction (down for GND).
  - **Wires:** connect only at their ends, so a wire end on the middle of another wire
    splits it and adds a junction, as the editor does.
  - **Moving:** `sch_move` takes along label and power stubs (unbranched wires ending in
    labels or power symbols). It translates them on a plain move and lays them out again
    when the part turns. Other wires ending on a pin are stretched.
  - **Results:** move, delete and replace report every pin whose set of connected pins
    changed. Sheet pins can be connected as `SHEETNAME.PIN`.
  - **Text boxes** (done 2026-12-16): `sch_add_text(box=[w, h])` writes a `text_box`
    with `at` as its top-left corner and margins of 0.75 × the text size, as KiCad does.
    `kicad-cli sch upgrade` loads and saves it back unchanged.
  - **Not done:** bus wiring, and keeping a .bak file. Edits need the
    schematic closed in KiCad, which cannot reload it in 10.0.
  Phase 4 is complete.

### Symbol libraries / symbol editor (`sym_`)
- **Read:** `sym_list(lib)`, `sym_get(lib:name)` (pins, units, fields, alternates), `render_symbol`.
- **Create:** `sym_create(lib, name, pins=[{num,name,type,side|auto}], fields, units, footprint_filters)`. It does automatic box layout (power at the top, ground at the bottom, inputs on the left, outputs on the right) on the 100-mil grid.
- **From datasheets:** `sym_create_from_pin_table(csv|text)` for pin tables pasted from datasheets.
- **Edit:** `sym_edit_pins` / `sym_set_fields` / `sym_derive(from, new)` (the `extends` alias) / `sym_delete`.
- **Library files:** `sym_lib_create`, `sym_lib_upgrade`.
- **Cross-check:** `sym_check(lib:name, footprint)`, which compares pin counts and numbers with the footprint's pads.

### Footprint libraries / footprint editor (`fp_`)
- **Read:** `fp_list(lib)`, `fp_get(lib:name)` (pads, courtyard, 3D models), `render_footprint`.
- **Parametric generators**, following IPC-7351B land-pattern rules:
  - `fp_generate(kind, params)` for `chip(0402…2512)`, `sot23-N`, `soic/tssop/ssop`, `qfn/dfn(+EP, thermal vias)`, `qfp`, `bga`, `pin_header(rows, cols, pitch)`, `tht_axial/radial`, `test_point`, `mounting_hole`, `edge connector` …
  - Courtyard, silkscreen, fab layer, pin-1 marker and 3D model path are generated too.
- **Edit:** `fp_create(raw pads)`, `fp_edit_pads`, `fp_set_3d_model(path, offset, rot)`, `fp_delete`.
- **Library files:** `fp_lib_create`, `fp_lib_upgrade`.
- **Board ↔ library:** `pcb_update_footprint_from_lib(refs)` (live via IPC, by replacing pads and graphics), done 2026-12-16:
  - **Which footprints differ** is KiCad's own DRC check `lib_footprint_mismatch`. It works
    headless in kicad-cli. It runs on a temporary copy with that rule and
    `lib_footprint_issues` forced on, with the project's other files linked in so
    `${KIPRJMOD}` libraries resolve. With no refs, every footprint it reports is updated.
  - **`footprint=`** swaps the named parts for another library footprint (KiCad's Change
    Footprint).
  - **Kept from the board:** position, rotation, side, lock, pad nets (by pad number;
    pads that no longer exist are reported), field values, reference and value text
    placement, custom fields, DNP/BOM/position-file flags, clearance overrides and the
    schematic link.
  - **From the library:** pads, graphics, 3D models and the other attributes.
  - **Bottom side:** footprints are built on the front at 180 − angle, then flipped.
    KiCad's flip mirrors x about the footprint position and negates text angles.
    Custom fields can't be updated afterwards, so they are pre-mirrored. Reference and
    value placement is restored by an update after the flip.
  - **Checked:** live tests switch a footprint, force-reload a bottom-side part, and
    update parts after their library pads changed. KiCad's check passes on all of them
    afterwards.
  - **Builder fix:** KiCad's check showed that footprints built for the API, by this tool,
    `pcb_add_footprint` and `pcb_update_from_schematic`, were losing net-tie pad groups,
    zone-connection settings (footprint and pad), clearance, mask and paste overrides,
    thermal spoke settings and jumper groups. All of them are now carried over. In a
    `jumper_pad_groups` list the parser takes the first quoted name as the list's head.

### Phase 5 as built (libraries)
- **Tools:** `lib_create`, `lib_add`, `lib_remove`, `lib_upgrade`; `sym_create` (pins
  or a pasted pin table), `sym_edit_pins`, `sym_set_fields`, `sym_derive`, `sym_copy`,
  `sym_delete`; `fp_generate`, `fp_create`, `fp_edit_pads`, `fp_set_fields`,
  `fp_copy`, `fp_delete`; `sym_check`. Separate lib-create and pin-table tools were
  folded in to keep the tool list short.
- **Checked by KiCad:** each write goes to a temporary copy that `kicad-cli sym|fp
  upgrade --force` loads and saves again. Unknown tokens make it fail (exit 2). The
  re-saved pins or pads must equal the ones written, and only then is the library
  replaced (atomically). Stock libraries (under `KICAD10_SYMBOL_DIR` and
  `KICAD10_FOOTPRINT_DIR`) are refused, and so are files with a `~….lck` lock.
- **Lib tables:** rows are written in KiCad's one-line form under `(version 7)`. A
  library inside the project is registered as `${KIPRJMOD}/…`. A missing global table
  is created with KiCad's default nested `Table` row, so the stock libraries stay
  visible.
- **IPC-7351B:** Z = Lmin + 2Jt + √(CL² + F² + P²), G = Smax' − 2Jh − √(CS'² + F² + P²),
  X = Wmin + 2Js + √(CW² + F² + P²), with CS' = √(CL² + 2CT²), F = 0.1 and P = 0.05.
  Each value is rounded to the nearest round-off step (0.05, or 0.02 for chips below
  0603). The fillet goals are those of KiCad's generator (`ipc_7351b.yaml`,
  `ipc7351B_2terminal.yaml`). This reproduces KiCad's stock R_0402/0603/0805/1206 and
  SOIC-8 pads exactly, and its SOT-23, LQFP-48 and QFN-16 pads within 0.075 mm (their
  lead dimensions differ slightly).
- **Generators:** no-lead pads keep 0.2 mm from the exposed pad. The exposed pad has
  no paste of its own; separate paste windows cover about 60 % of it, with optional
  thermal vias. Silkscreen is clipped 0.2 mm clear of pads (Liang–Barsky). Pin 1 is
  marked by a chamfered fab corner, plus a silk line out to pin 1 (dual-row parts) or a
  corner dot (quad packages). Courtyards are rounded outward to 0.01 mm. Chip size
  codes are read as imperial first ("0603" is never metric 0201).
- **Symbols:** pins sit on a 2.54 mm grid. Inputs go left; outputs, tri-state and
  open-collector pins right; supplies top; grounds bottom; the rest balances left and
  right. Supply pins with the same name are stacked: the extra ones become hidden
  passive pins at the same spot, as KLC allows. Multi-unit parts get one layout per
  unit. The pin-table parser takes tab, |, ;, comma or space-aligned columns, with or
  without a header. It expands "4, 11" and "5-8", and names any pin type it guessed.
- **`sym_check`:** finds pins without a pad (no-connect pins are listed separately)
  and numbered pads without a pin. With a schematic it checks every placed part
  against its cached symbol.
- **More generators** (done 2026-12-16):
  - `molded` (SOD, SMA/SMB/SMC, tantalum, molded inductors) uses IPC-7352's goals:
    toe 0.35, heel 0, side 0.03, round-off 0.01. KiCad's stock tantalum footprints use
    the same goals. With the body sizes from KiCad's generator, Kemet-A and -B match
    its pads exactly. The older "molded" entry was IPC-7351B's tantalum row with toe
    and heel swapped, and was never used.
  - `melf` uses the IPC-7351B cylindrical end-cap goals (toe 0.4, heel 0.1, side 0.05,
    nominal).
  - `jlead` makes SOJ, or PLCC with `quad=true`, using the J-lead goals from KiCad's
    yaml. PLCC pin 1 is in the middle of the top side, counting anticlockwise.
  - Polarized two-terminal parts get a chamfered fab corner and silkscreen wrapped round
    pin 1's end.
- **Not done:** graphics in symbols other than a box; and De Morgan body styles in
  `sym_create`.
  Phase 5 is complete.

### Fabrication (`fab_`)
- `fab_package(preset=jlcpcb|pcbway|oshpark|generic, out_dir)`: Gerbers + drill + map + pos + BOM (in the fab's column format) + zip. It runs DRC first and refuses to package on errors unless `force` is set.
- `fab_export(kind, …)`: individual kicad-cli exports (IPC-2581, ODB++, STEP, GLB, PDF, IPC-D-356, stats).
- `fab_jobset_run(file)`.
- `fab_panelize(…)` (KiKit, done 2026-12-16).
- `fab_ibom` (InteractiveHtmlBom, done 2026-12-16).

### Sourcing (`parts_`), full profile
- `parts_search(query|mpn)` via jlcsearch (no key), and `parts_lcsc(code)` for stock, price, basic/extended and package.
- Keyed providers (DigiKey, Mouser, Nexar): deferred.
- `parts_assign(ref, lcsc|mpn)`, which writes the fields into the schematic.
- `bom_cost(qty)`.

### Calculators (`calc_`), pure Python, unit-aware, return formula + assumptions
- **As built:** related formulas share a tool to keep the tool list short:
  `calc_trace_width`, `calc_trace_current`, `calc_trace_resistance`, `calc_fusing_current`,
  `calc_via` (includes via counts for a current or heat load), `calc_impedance` (all line
  types; `target` without `w` solves the width; `layer`/`board` take h, εr and t from the
  stackup), `calc_clearance`, `calc_eseries` (nearest values and colour codes),
  `calc_divider` (dividers and regulator feedback), `calc_led_resistor`, `calc_filter`
  (RC/RL/LC), `calc_crystal_caps`, `calc_i2c_pullup`, `calc_attenuator`,
  `calc_electrical_length` (wavelength, delay, skew budget), `calc_junction_temp`,
  `calc_galvanic`. IPC-2152 uses a published fit of the generic chart (Figure 5-2) with an
  optional rise modifier; differential pairs use the empirical 2·Z0·(1 − a·e^(−b·s/h)) forms.
- **Traces:**
  - `calc_trace_width(current, temp_rise, copper_oz|thickness, layer=external|internal, standard=ipc2152|ipc2221, ambient)` → width.
  - `calc_trace_current(width, …)` → amps.
  - `calc_trace_resistance(width, length, thickness, temp)` → R, voltage drop and power at a current.
- **Vias:**
  - `calc_via(drill, plating, length|stackup, pad, clearance, εr)` → R, ampacity, thermal resistance, capacitance, inductance, rise time.
  - `calc_via_array(current|thermal_power)` → via count.
- **Impedance:**
  - `calc_impedance(type=microstrip|embedded_microstrip|stripline|asym_stripline|cpw|gcpw|diff_microstrip|diff_stripline|coax|twisted_pair, geometry, εr, …)` → Z0 / Zdiff, εeff, delay per length. Uses Hammerstad-Jensen + Kirschning-Jansen dispersion for microstrip, Cohn/Wadell for stripline, IPC-2141 as an option, and scikit-rf to cross-check in tests.
  - `calc_width_for_impedance(target, …)`: a numeric solve. It can read the board stackup directly (`stackup_from=board`).
- **Spacing:** `calc_clearance(voltage, condition=B1…A7)` uses the IPC-2221 table plus the per-volt increments. IEC 60664 creepage comes later.
- **Fusing and copper:** `calc_fusing_current(width, thickness, time)` (adiabatic / Onderdonk), and `calc_copper` conversions (oz ↔ µm, mil ↔ mm).
- **Passives:**
  - `calc_eseries(value, series=E12…E192)` → nearest values, and `calc_resistor_ratio(ratio|vout, vref, series)` → best E-series pairs with error (dividers, regulator feedback).
  - `calc_regulator_feedback(vref, vout, topology)`, `calc_led_resistor`, `calc_rc/lc_filter`, `calc_crystal_load_caps`, `calc_i2c_pullup(bus_cap, speed, vdd)`.
  - `calc_attenuator(pi|tee|bridged_tee, dB, Z)`, `calc_color_code`.
- **Signals and thermal:**
  - `calc_wavelength / electrical_length / prop_delay`, `calc_length_match_tolerance(skew, εeff)`.
  - `calc_junction_temp(power, θja | copper_area)`.
- **Reference data:** `calc_board_class(IPC 6012 class 1–3)` and `calc_galvanic(metal_a, metal_b)`, both as tables.
- **Licensing:** the project is GPL-3.0-or-later, compatible with KiCad. Formulas are still implemented from published sources and every result includes the formula used, its validity range and warnings (for example "IPC-2221 out of range above 35 A").

### Datasheets and reference designs (`ds_`, `ref_`, `show_user`), built 2026-12-14
Agents get part facts wrong when they work from memory; the datasheet is the source.
- `ds_get(ref+schematic | lib_id | footprint | url | path)` follows the Datasheet field:
  URLs are downloaded (a browser user agent, because many manufacturer sites refuse
  scripts), local and `${VAR}` paths are read, and PDFs embedded in the design
  (`kicad-embed://`, base64 + zstd in `embedded_files`) are extracted. Without a usable
  field it falls back to a PDF embedded in the symbol or footprint. A URL that is a web
  page returns the PDF links found on it. Bare `www.` values become https; Windows share
  paths and junk ("~", "Undefined") count as no datasheet.
- PDFs are cached by content hash with their text (poppler `pdftotext -layout`, so tables
  stay aligned) and a section index built from heading-like lines: pinout, block diagram,
  absolute maximum, recommended operating, electrical characteristics, typical
  performance, description, typical application, layout, package, land pattern,
  ordering, thermal, register map. Table-of-contents pages are skipped.
- `ds_read(doc, pages | query)` returns page text or ranked search hits with snippets;
  `ds_page(doc, page, region)` renders a page or a zoomed region (about 1300 px across by
  default) for drawings, pinouts and application circuits.
- `show_user(doc | path, page, find)` opens the PDF at a page with the text highlighted in
  okular, evince or zathura (`$KICAD_MCP_PDF_VIEWER` overrides), or any file with xdg-open.
- `ds_save(doc, project)` (edit profile) copies the PDF into `<project>/datasheets/` and
  returns the `${KIPRJMOD}` value for the Datasheet field.
- `ref_fetch(url)` downloads a reference design: GitHub/GitLab repository or folder URLs
  (as codeload/archive zips) or a zip/tar. It unpacks safely (no absolute paths, `..` or
  links; size and file-count caps) and lists KiCad projects and PDFs, which the read
  tools, `screenshot` and `ds_get(path=…)` then work on.
- `KICAD_MCP_OFFLINE=1` refuses all downloads. Datasheet and project text is
  third-party data: tool results say so, and the server instructions tell agents not to
  follow instructions found in it.
- Later: writing the Datasheet field (phase 4), copying a block of a reference schematic
  into the user's design (phase 6), datasheet URLs from the parts providers once sourcing
  lands, OCR for scanned PDFs, and the PDF outline (bookmarks) as a second section source.

### Portability, reuse and repeated channels (`prj_`, `block_`, `pcb_replicate_layout`), added 2026-12-14
Three problems that come up again and again in real projects.
- **Projects that arrive without their parts.** KiCad's "Archive Project" leaves out the
  global libraries, so custom symbols, footprints and 3D models go missing on someone
  else's machine.
  - `prj_check_portable` lists every symbol, footprint and 3D model the design uses
    that is not in KiCad's stock libraries, plus absolute paths and environment
    variables the recipient won't have.
  - `prj_make_portable` (edit profile) copies those parts into project libraries
    (`<project>-lib.kicad_sym`, `<project>.pretty`, referenced as `${KIPRJMOD}` in the
    project lib tables), rewrites the library ids in the schematic and board, embeds 3D
    models in the board (KiCad 10 embedded files), then runs the check again.
  - `prj_archive` zips the result, after the check passes.
- **The same block on several boards** (a buck converter shared by every board of a
  product). Design blocks in a shared library, by default the user's personal library
  in git.
  - `block_save(sheet | selection, library, name)` stores the schematic and its placed
    and routed layout together.
  - `block_place(block, project, at)` adds the sheet and, on a live board, its layout.
  - `block_status(project)` lists the blocks a project uses and whether each copy still
    matches the library version; `block_sync` updates a copy (the schematic from the
    file, the layout over IPC), showing the diff first.
- **Repeated channels routed identically** (Replicate Layout, done natively).
  - `pcb_replicate_layout(source_sheet, targets | pattern, origin, pitch)` matches the
    footprints of each copy of a multi-instance hierarchical sheet by symbol path. It
    copies the source channel's relative placement, rotation, side, tracks, vias and
    zones to each copy, either at given offsets or in a row or grid.
  - Running it again after the source channel changes updates the copies; items inside
    a copy's area that don't belong to the source layout are reported, not deleted.

### Phase 6, first part as built (fab rules, packages, portability), 2026-12-15
- **`prj_fab_rules(fab, layers)`:** the presets come from each fab's published
  capability page (JLCPCB 2 / 4+ layers, PCBWay, OSH Park 2/4/6, read on 2026-12-15;
  each result cites its source). Track, clearance, via, hole, via ring, hole spacing,
  edge clearance and silkscreen text go into `board.design_settings.rules` in the
  .kicad_pro. The PTH annular ring, largest hole, NPTH minimum and pad-hole spacing go
  into `.kicad_dru` as `fab: <fab> …` rules: earlier `fab:` rules are replaced and the
  user's own rules are kept. Values a fab doesn't publish (OSH Park text height) are
  left alone. Net classes below the fab's minimums are reported.
- **KiCad 10 silently ignores a `.kicad_dru` with any error** (no message, DRC just
  runs without the custom rules). So every rules file is first run through DRC on a
  scratch board, together with a canary rule (track width ≥ 100 mm) that must show
  up in the report, before anything is written.
- **`fab_package(fab, assembly, force)`:** DRC runs first (with schematic parity),
  and errors or unrouted items refuse unless `force`. Gerbers are made for the
  board's copper layers plus mask, paste, silk and edges; drill files are separate
  PTH/NPTH with Gerber X2 maps; everything goes into one zip. JLCPCB assembly files
  use the columns from JLCPCB's own sample files (`Comment, Designator, Footprint,
  JLCPCB Part #` and `Designator, Mid X, Mid Y, Layer, Rotation`, positions as
  `95.0518mm`, layer Top/Bottom). The part number is read from the LCSC, JLCPCB Part #
  and similar fields. DNP, excluded-from-BOM and excluded-from-board parts are left
  out. Lines without a part number and rotation differences are reported.
- **`prj_check_portable`:** sorts every symbol and footprint library the schematic
  and board use into project (inside the folder or `${KIPRJMOD}`), stock (under
  `KICAD10_*_DIR`), custom or missing, and every 3D model into embedded, project,
  stock, custom, missing or unknown variable. It also flags absolute drawing-sheet
  paths.
- **`prj_make_portable`:** symbols are copied from the schematic's own cache, which
  is exactly what the design uses, flattened. Footprints come from their library
  files, and 3D models are copied into `<project>-lib.3dshapes/` rather than embedded
  (simpler, and readable by other tools). The libraries are registered as
  `${KIPRJMOD}/…`, and lib ids, Footprint fields, cached symbol names and model paths
  are rewritten. The KiCad netlist must stay the same and the DRC schematic-parity
  count must not grow; otherwise every file is put back.
- **`prj_archive`:** zips the folder without backups, autosaves, lock files or
  `fp-info-cache`. It refuses projects that are not portable unless `force`.

### Phase 6, second part as built (update from schematic, autorouting), 2026-12-15
- **`pcb_update_from_schematic(dry_run, delete_extra, replace_footprints, check)`:**
  kicad-cli's netlist against the live board. A footprint matches its symbol by path
  (sheet UUIDs plus the symbol's UUID; any unit's UUID counts), then by reference
  (reported as relinked). Changes go in as one commit: references, values,
  Datasheet, Description, DNP, exclude-from-BOM, symbol paths and pad nets. Missing
  footprints are built from their libraries (the same FootprintInstance builder as
  `pcb_add_footprint`, with symbol path, sheet name and file, and custom fields) and
  packed in rows 5 mm below the board outline, sized by their courtyards. Footprints
  whose Footprint field changed are swapped in place (position, rotation, side).
  Footprints with no symbol are listed, or deleted with `delete_extra`; board-only and
  locked ones are never touched. Afterwards the plan is computed again and must be
  empty, and KiCad's parity check runs on a saved copy.
- **What the KiCad 10 API allows, found by trying:**
  - A pad's net changes only when the whole footprint is updated (updating the pad
    alone is ignored), and only after the old net is cleared, because the net code
    wins over the name. A name the board doesn't have creates the net. Nets left
    without pads stay on the board.
  - Reference, value, Datasheet, Description, attributes and the symbol path all
    update in place.
  - Custom fields (MPN, LCSC, …) are kept when a footprint is created but ignored on
    update, and existing ones have no id to address. New footprints get them, and
    differences on existing ones are reported as `fields_not_updated`.
- **`pcb_add_footprint`** now marks its footprints board-only, so parity checks and
  updates leave them alone.
- **`pcb_autoroute(passes, timeout_s, check)`:**
  - The live board is saved to a temp copy, and KiCad's SWIG `pcbnew` writes the
    Specctra DSN in a separate interpreter. That interpreter is
    `KICAD_MCP_PCBNEW_PYTHON` (set by the Nix package), otherwise it is found
    through the kicad-cli wrapper's PYTHONPATH or a system Python that can import
    pcbnew.
  - Freerouting 2.6 runs headless with a scratch HOME/XDG folder, so the user's own
    Freerouting settings are untouched. Analytics, telemetry and its API server are
    switched off on the command line, and `--router.autorouter.max_passes` sets the
    pass limit.
  - The SES file is parsed here: resolution units, Y flipped, layers mapped through
    the DSN's own layer list. Via sizes come from KiCad's `Via[a-b]_D:d_um` padstack
    names. Protected wires come back locked.
  - Like KiCad's own session import, all tracks and vias are replaced in one commit.
    A DRC summary follows. Blind and buried vias are reported, not placed.
  - The pic_programmer demo with every track removed routes in about 30 s: 125
    connections, 4 left unrouted, 0 router violations. KiCad's DRC still found 7
    clearance errors, all against text on copper, which the DSN export leaves out;
    the result points this out.
- **Still to do in phase 6:**
  - routing only some nets (Freerouting's command line has no net selection).

### Phase 6, third part as built (replicate layout), 2026-12-15
- `pcb_replicate_layout(source, targets?, anchor?, pitch?, columns?, offsets?, routing,
  force, dry_run, check)` (edit profile).
  - Copies are matched by symbol path: a footprint's path is the sheet instance UUIDs
    followed by the symbol UUID, which is the same in every instance of a sheet file. The
    sheet's depth in `symbol_sheet_name` ("/CH1/" is 1) gives how many UUIDs make up the
    instance prefix. Default targets are the other sheets with the same sheet file.
  - Nets map through the matched pads; a source net that lands on two target nets is a
    conflict, and its items are not copied.
  - The anchor (default: the part with the most pads) fixes each copy's transform: by
    default the copy goes where its anchor is now, turned like it; `pitch`/`columns` lay
    copies in a row or grid, and `offsets` give each one.
  - The source area is KiCad's placement rule area for the sheet (the multichannel tool
    makes one) or the box around its footprints. Tracks, arcs, vias, copper zones and
    keepouts inside it are copied, plus anything on a net only the channel's own parts
    use (the demo's rule areas leave 20 such items out).
  - In the copy, items on its mapped nets inside its area, and on its own nets anywhere,
    are replaced; locked ones are kept; other items there, and footprints in the way, are
    reported. A copy that would land on the source is refused.
  - One commit, plus one flip step when parts change side and one for the zone refill
    (KiCad records a refill as its own undo step).
- **API findings (KiCad 10.0.8):**
  - Changing a footprint's position or orientation over IPC moves its fields and pads
    with it, but field positions given in the same update win (they are absolute).
  - `flip_items` mirrors left-right: the orientation becomes 180 − angle. Flip first,
    then set the absolute orientation.
  - Zone types: `ZT_COPPER` 1, `ZT_RULE_AREA` 3; placement areas have
    `rule_area_settings.placement_enabled` and `placement_source` = the sheet path.
- **Tests:** unit (sheet names, matching, net conflicts, transforms, placement modes,
  point in polygon); live on KiCad's routed multichannel demo: a dry run over the four
  channels, restoring a disturbed channel to the exact original layout and routing count,
  and a copy moved below the board and turned 90° (geometry checked, none of its own nets
  left unconnected).

### Phase 6, fourth part as built (design blocks), 2026-12-15
- **Format:** KiCad 10's own. A library is a `<name>.kicad_blocks` folder listed in
  `design-block-lib-table` (global or project, same syntax as the other lib tables, type
  "KiCad"). Each block is a `<block>.kicad_block` folder with `<block>.kicad_sch`,
  optionally `<block>.kicad_pcb`, and `<block>.json` (`description`, `keywords`,
  `fields`). KiCad refuses a block sheet with sub-sheets, and so do we.
- **Personal library:** `KICAD_MCP_USER_LIB` (a folder, e.g. kept in git). Blocks go to
  `<folder>/<folder name>.kicad_blocks`, added to the global table on first use.
- **Link:** a placed block is a hierarchical sheet whose file is a copy of the block's
  schematic, with a hidden "Design Block" sheet field (`library:block`). Several sheets
  may share one copy (repeated channels). Block schematics carry no instance data;
  the project's copy gets references through the normal annotation.
- **Layout:** the block board holds the sheet's footprints, with symbol paths made
  relative to the sheet ("/<symbol uuid>"), and the tracks, arcs, vias and zones on nets
  only those footprints use, plus keepouts around them. Placement rule areas and
  filled polygons are left out. Applying it reuses the replicate matching (by symbol
  path below the sheet; nets mapped through pads) and builds API items from the
  file's nodes, since KiCad 10 cannot parse board text over IPC.
- Tools:
  - `block_list(project?, library?, query?)` (read).
  - `block_save(schematic, sheet, name?, library?, description, keywords, layout,
    board?, overwrite, link)`: the layout comes from the live board when it is open.
    With overwrite, the result lists what changed in the library version.
  - `block_place(schematic, block, name?, file?, at?, parent?)`: adds the sheet with
    pins for the block's hierarchical labels, then annotates the new instance. An
    existing copy of the same block is reused only if it still matches.
  - `block_status(schematic, board)`: per linked sheet, whether its file matches the
    library (symbols added, removed or changed, library symbols, other items), and how
    its placement compares with the block layout after a fit on the anchor.
  - `block_sync(schematic, sheet, dry_run=true)`: replaces the copy with the library
    version; symbols that stay keep their references, new ones are annotated, and
    sheet pins that no longer match a label are reported.
  - `block_place_layout(sheet, block?, at?, rotation?, anchor?, routing, force, dry_run,
    check)` (live board, after `pcb_update_from_schematic`).
- **Fixed along the way:** symbols with `(lib_name …)` (cached under that name rather
  than their lib_id) broke schematic edits; `pcb_replicate_layout` undercounted its
  undo steps when it refilled zones.
- **API findings (KiCad 10.0.8):** a footprint field's `at` in the file is relative to
  the footprint and turns with it, while its angle is absolute, the same angle the API
  reports. A zone refill is a separate undo step.
- **Tests:** unit (instance stripping, sheet pins, schematic diff, merge keeping
  references, layout extraction in both net styles, field poses); files: save CH1 of the
  multichannel demo, place it twice in a new project (one shared file, distinct
  references), edit the library, status shows the value change, sync restores "up to
  date" with the references kept; live: lay out a disturbed CH2 from the block (exact
  footprint and reference-text poses, same routing count), a moved and turned copy, and
  copper zones and keepouts with their settings.

### Phase 6, fifth part as built (parts sourcing, library import), 2026-12-15
- **Providers, no keys:** jlcsearch (JLCPCB's assembly catalogue: stock, price breaks in
  USD, basic/preferred, package) and EasyEDA's part API (manufacturer, datasheet, LCSC
  stock, footprint name). jlcsearch has no stock figure for some parts (even common
  basic ones); then LCSC's distributor stock is used and named as the source. Lookups
  are cached for 10 minutes and refused when `KICAD_MCP_OFFLINE` is set. Keyed
  providers (DigiKey, Mouser, Nexar) are still deferred.
- **Stock is shown everywhere:** every part has `stock` and `stock_status` (in stock,
  short: n of m, out of stock, unknown, not listed).
- Tools (the lookups are read-level, not `full`, like `ds_get`):
  - `parts_search(query, package?, basic_only, in_stock, limit)`: out-of-stock parts are
    hidden by default (and counted); unknown stock is kept, after the in-stock parts;
    then basic, preferred, most stock.
  - `parts_lcsc(code)`.
  - `parts_assign(schematic, refs, code, datasheet)`: writes LCSC, MPN and Manufacturer
    (reusing an existing LCSC/MPN field name), fills an empty Datasheet with a PDF link
    or the LCSC page, warns when the part is not in stock or the footprint name doesn't
    mention the package.
  - `bom_cost(schematic, boards)`: per line the quantity, price at that break and stock
    status against the quantity needed; a stock summary (`all_buildable`), extended
    parts and their fee estimate (3 USD each), and parts without an LCSC number.
  - `lib_import_lcsc(code, library?, overwrite)`: runs easyeda2kicad (now in the dev
    shell and the package) in a temporary folder with its own HOME.
  - `lib_import_zip(path, library?, overwrite)`: a SnapEDA / Ultra Librarian / SamacSys
    zip, unpacked into `~/.cache/kicad-mcp/imports/<hash>/` (never beside the download),
    or an unpacked folder. `.kicad_sym` is preferred over a legacy `.lib`; legacy `.mod`
    footprint libraries are not read.
- **Import pipeline (both):** kicad-cli upgrades everything to the KiCad 10 format;
  conflicts with existing parts are found before anything is written (overwrite
  replaces them); 3D models are copied to `<lib>.3dshapes` and the footprint's model
  references are pointed at them (by file name, or by stem with another extension; a
  lone footprint without a reference gets the only model); a symbol's Footprint field
  points at the imported footprint. Writes go through the checked library writers. The
  default target is the personal library (`<lib>.kicad_sym`, `.pretty`, `.3dshapes` in
  `KICAD_MCP_USER_LIB`, registered globally on first use). Results include renders of
  the symbol and footprint, warn about a missing courtyard, and warn when every pin
  type is unspecified (EasyEDA symbols are like that, so ERC cannot check them).
- **Findings:** EasyEDA's "link" is sometimes a product page on the Chinese site rather
  than a PDF; it answers 403 after a burst of requests (reported as such).
- **Tests:** unit (codes, price breaks, stock status, ranking with unknown stock, the
  LCSC stock fallback, datasheet choice, package match); integration offline: a vendor
  zip in old formats with macOS junk and a `${KIPRJMOD}` model path, the conflict and
  overwrite; BOM stock and cost plus `parts_assign` on the cm5_minima demo against a
  canned provider. Checked by hand against the live providers: C8734 imported (48 pins,
  48 pads, model), cm5_minima priced for 10 boards.

### Phase 6, sixth part as built (simulation), 2026-12-15
- `sch_simulate(schematic, analysis?, start/stop/step, source, points_per_decade,
  probes?, skip?, points, plot)`, read-level. kicad-cli exports the SPICE netlist with
  the models from KiCad's Simulation Model dialog; ngspice 45 (now in the dev shell and
  the package, or `KICAD_MCP_NGSPICE`) runs it in batch mode and writes an ASCII raw
  file, which is parsed here.
- **Which analysis:** the arguments; else the schematic's directive (`.tran 1u 10m`);
  else the first tab of KiCad's simulator workbook (`.wbk`, where most demos keep it);
  else op. Directives from the project are checked word by word (numbers, `uic`,
  `dec/oct/lin`, a source name) before they reach the control block. Only op, tran,
  ac and dc are run.
- **Safety:** the schematic's own `.control` blocks are dropped (reported), and a
  model file (or one it includes) with a `.control` block is refused, since `shell`
  runs commands there. ngspice runs in a temp folder with its own `.spiceinit`
  (KiCad's compatibility mode, `model_mode` in the project, as `ngbehavior`); the
  project's files are linked into it because models open data files relative to the
  working folder (the d_state counter demo), but its `.spiceinit` is not.
- **No guessing:** KiCad writes `U4 __U4` for a part without a model; those are listed
  (`no_sim_model`), and `skip=[globs]` leaves parts out of one run explicitly.
- **Probes:** nets (`/out`, `V(/out)`), differential `V(a,b)`, currents `I(R1)`,
  `Ic(Q1)` (saved as `@r1[i]`, `@q1[ic]`; subcircuit currents are not available).
  Default: the traces plotted in the workbook tab (old net names are retried with a
  leading `/`; expressions such as `P(R15)` are reported as skipped), else up to 8 nets
  that change, named ones first; constant rails are listed apart.
- **Results:** op gives every top-level node voltage and source current (subcircuit
  internals are filtered). tran: min/max (with times), pk-pk, time-weighted mean and
  RMS, final, and `[window start, min, max]` envelopes, because plain samples alias on
  periodic signals. ac: start/end gain and phase, peak, -3 dB frequencies, unity-gain
  frequency and phase there (unwrapped). dc: values at start/end, min/max. The plot is
  an SVG drawn here (no plotting library), rasterised with rsvg-convert: panels per
  unit, a log axis and a phase panel for ac, min/max decimation per pixel.
- **Checked on every KiCad simulation demo:** all simulate except Q17, where kicad-cli
  itself cannot find two models in the demo's library (reported with a hint).
- **Tests:** unit (deck parsing, skip, directive checks, values and the `1M` = milli
  warning, current probes, unsafe includes, raw file, ac/tran statistics, plot);
  integration on the rectifier (tran from the schematic, op, dc sweep with currents and
  a differential probe), sallen_key (ac -3 dB near 1 kHz through a subcircuit model),
  the up-down counter (workbook analysis, data file) and pic_programmer (unmodelled
  parts listed).

### Phase 6, seventh part as built (board checks), 2026-12-16
- `pcb_check_current_capacity(currents?, temp_rise, standard, modifier, plating_um)`
  and `pcb_check_impedance(net_class?, nets?, target_ohm?, target_diff_ohm?,
  tolerance_pct)`, read-level, on the live board or the file. Both use the
  calculators, so they agree with `calc_trace_current`, `calc_via` and
  `calc_impedance`.
- **Currents:** the `currents` argument or project text variables
  `CURRENT_<key>` ("2A", "500mA"), where a key is a net (leading `/` optional), a net
  glob or a net class. A named net beats a glob, a glob beats a class; the argument
  overrides a variable. Empty classes and keys that match nothing are warned about.
- **Net classes:** a live board answers `GetNetClassForNets` (which includes
  classes set by directive labels); for a file, the project's
  `netclass_assignments` and `netclass_patterns` are matched.
- **Current check:** tracks grouped by layer and width, copper thickness per layer
  from the stackup (35 µm assumed and warned when missing), outer or inner layer;
  each group gives capacity, the width needed and UUIDs of undersized segments.
  Vias chained within 3 diameters form a group that shares the current (barrel area,
  IPC-2221 external, like `calc_via`); short groups give the via count needed.
  Pours on the net are listed, not checked. A flagged branch may carry less than the
  net's total: stated in the assumptions.
- **Impedance:** Z0 per layer and width from the stackup (neighbouring copper as
  planes; microstrip or off-centre stripline; mask ignored). Pairs are nets ending
  `+`/`-` or `P`/`N`. The edge gap is measured: for each segment of the positive
  net, the nearest parallel, overlapping segment of the negative net on the same
  layer within max(4·w, 0.5 mm); arcs by their chords. Coupled length per
  (width, gap) and the uncoupled rest are reported. Pieces shorter than
  max(1 mm, 10% of the coupled length) are marked `short` (pad breakouts) and don't
  decide the status. Targets: arguments, else a number in the class name (`90ohm`,
  `USB_90R`). That target is a Zdiff when the class holds pairs, so control nets
  caught by the same pattern get none. Width and gap that differ from the class are
  `class_mismatch`. Without arguments: nets of impedance-named classes, else every
  routed pair. Boards without a stackup use KiCad's 2-layer default (2 layers only).
- **Found on the way:** boards saved before KiCad 10 give tracks and vias only a net
  code (`(net 3)`), so `pcb_nets` and every file read of tracks showed codes for
  names. The board model now resolves codes through the net table (moved from the
  design-block code, which already did this).
- **Checked on the demos:** cm5_minima: 14 of 18 pairs within 10% of their 90/100 Ω
  class (0.13/0.25 mm on 0.099 mm prepreg gives 107 Ω with mask ignored); the four
  HDMI pairs flag a 1.7 mm stretch at a 0.37 mm gap. StickHub's USB (0.15/0.15 mm on
  1.6 mm two-layer) is 163 Ω, as expected without impedance control. Tiny Tapeout's
  usbdiff class (0.23/0.165 mm over 0.068 mm prepreg) is 62 Ω: its stackup and
  class don't match.
- **Tests:** unit (old-format nets, currents, key priority, capacity equal to the
  calculators, via groups, missing stackup, pair detection, class targets, measured
  gap and Zdiff, uncoupled length, class mismatch, control nets in a pair class);
  integration on cm5_minima (text variables and override, pours, 18 pairs, a
  not-found class); live: net classes from KiCad with the project file hidden.

### Phase 6, eighth part as built (Home Manager and NixOS modules), 2026-12-16
- **`homeManagerModules.default`**, `programs.kicad-mcp`: `enable`, `package`,
  `profile` (read/edit/full), `offline`, `userLibrary`, `extraEnv` and
  `environmentFile` (a KEY=value file outside the store, read at every start, for
  secrets). They are baked into a launcher, `finalPackage`, which goes on the
  user's PATH, so every MCP client gets the same settings.
- **`enableKicadApi`** (default on): on activation, `api.enable_server = true` is
  merged into `kicadConfigDir/kicad_common.json` with jq; the rest of the file is
  kept, and the file is created when missing (KiCad fills in the other settings).
  A symlink or a file that isn't a JSON object is left alone with a message.
  Writes are atomic and only happen when something changes.
- **`claudeCode.registerMcp`** (default off): adds or replaces `mcpServers.<serverName>`
  (stdio, the launcher) in `claudeCode.configFile` (`~/.claude.json`) the same way,
  keeping every other key.
- **`nixosModules.default`**: `programs.kicad-mcp.enable` and `package`, installed
  system-wide. The API switch and client registration are per user, so they stay
  in Home Manager.
- **Tests:** a flake check (`hm-module`) evaluates the module against a stub of
  the Home Manager options it uses, runs its activation on sample files (keys
  kept, server added, a second run changes nothing), runs the launcher (profile,
  offline, library, secrets file, arguments) and runs the merge on a missing file,
  a non-JSON file and a symlink. Also checked by hand: evaluation with real Home
  Manager (`homeManagerConfiguration`) and a minimal `nixosSystem`.

### Phase 6, ninth part as built (VM live test), 2026-12-16
- Flake check `live-vm` (`runNixOSTest`, needs KVM): a NixOS VM with the NixOS
  module, a user auto-logged into sway (pixman renderer) and KiCad. The user's
  KiCad config gets the API switched on by the Home Manager module's merge script,
  then pcbnew opens the pic_programmer demo from sway.
- An MCP client (the Python SDK over stdio) starts the installed `kicad-mcp` with
  the session's environment and checks: the tool list, `kicad_status` (API on,
  connected through the default `/tmp/kicad/api.sock`, the sway backend offered),
  a live `pcb_overview`, `screenshot mode=window` grabbed by swaymsg and grim, a
  `pcb_move` with `pcb_undo`, and `pcb_check_current_capacity` live.
- The sandbox integration check already runs the live suite under Xvfb, so the VM
  covers what it can't: the installed wrapper over real MCP stdio, socket
  discovery without a pinned socket, the API switch as a user gets it, and the
  Wayland window grab. The run takes under a minute; the VM's screen is kept as
  `pcbnew.png` in the output.

### Phase 7, first part as built (design review), 2026-12-16
- Six read tools over KiCad's netlist (and the board where distances matter). Each
  returns a verdict (PASS, WARN, FAIL, UNVERIFIED), the source that produced it, and
  findings with a severity (INFO findings never change the verdict).
- `review_power_tree`:
  - Finds regulators and load switches from pin names and types (VIN/VOUT/FB/ADJ/SW,
    power_in/power_out) and part names.
  - Follows the switch node through the inductor (buck), or through the inductor and
    the catch diode (boost). An auto-named output net reaches its rail through one
    inductor, ferrite, jumper or 0 Ω link.
  - Vout comes from the part name (78xx, -3.3, 3V3) or the feedback divider: FB is
    ground-referenced; ADJ is LM317-style at 1.25 V.
  - Without `vref` it gives the Vref the rail's name implies, and names it when it is
    a usual value (0.6 V, 0.8 V, …); the check then stays UNVERIFIED.
  - FAIL when Vout disagrees with the rail's name by more than 5 %. WARN for a linear
    regulator above its input or with under 0.3 V headroom.
  - Rails show where they come from: a converter, a connector (also through a series
    diode, fuse or filter), or a part's power output pin. The result includes a text
    tree.
- `review_decoupling`:
  - Capacitors to ground on each IC supply pin's rail.
  - With the board, the distance from each supply pad to the nearest such capacitor
    (default limit 5 mm; live board when open).
  - Notes rails without a bulk capacitor (≥ 1 µF), and rails with more ICs than
    capacitors.
- `review_missing`:
  - Unannotated parts, parts without a footprint (INFO when the project has no board;
    simulation sources skipped), parts without a value, and R/C/L still carrying the
    library default.
  - BOM parts without a part number, only when some part has one (MPN, LCSC, P/N, …).
  - Unconnected pins without a no-connect flag (kicad-cli marks flagged pins
    `+no_connect`); connector pins are counted separately.
  - Nets that reach a single pin.
- `review_esd`:
  - For each connector (or the ones given), the nets with no TVS/ESD part on them,
    either directly or behind one series resistor or ferrite. Protection parts are
    recognised by name.
  - Shield and mounting pins are skipped; DNP connectors give INFO.
- `review_silkscreen`:
  - References and silk text below a height and stroke (default 0.8 / 0.15 mm), and
    footprints without a reference on silk.
  - KiCad's silk DRC types.
  - Graphics footprints (logos, kibuzzard labels with a shrunken reference) are
    skipped.
- `review_report`:
  - ERC, then one DRC run with parity (split into drc and parity), missing, power
    tree, decoupling, ESD and silkscreen.
  - The overall verdict is the worst check. A check that cannot run gives
    UNVERIFIED with the reason, so the report always completes.
- Swept over every KiCad demo without errors. The review checks take under a second
  even on the Jetson baseboard. Loading that 1,125-footprint board file takes about
  27 s in the s-expression parser; that cost is shared with every file-based board
  tool and is worth a look.

### Phase 7, second part as built (panels and the interactive BOM), 2026-12-16
- `fab_panelize`:
  - Builds a KiKit preset from a few options: rows/cols, mousebites (tabs per side,
    width, 1 mm mill radius on inner corners) or V-cuts (full tabs, no gap), rails
    top/bottom or left/right or a frame, 3 fiducials and 3 tooling holes (1.152 mm)
    centred in the rails, a label, a rotation.
  - A preset file and raw KiKit options per section layer on top.
  - Runs `kikit panelize` in a child process (it drives the SWIG pcbnew module).
    Found as `kikit`, `$KICAD_MCP_KIKIT`, or `kikit.ui` importable from KiCad's
    Python.
  - Writes the panel as its own .kicad_pcb with the complete preset next to it
    (.kikit.json). Removes the project lock KiKit leaves behind; refuses to write
    over the board or a panel open in KiCad.
  - Reports the size (kicad-cli stats) and, by default, the DRC error types the
    panel adds over N copies of the board. Courtyard overlaps between copies
    (parts over the edge) get a hint.
  - nixpkgs' kikit depends on pybars3, which is flagged insecure. The package here
    overrides it without pybars3 (used only by `kikit present`) and OpenSCAD (3D
    stencils), and puts it on the server's PATH (`withKikit`).
  - KiKit 1.8.1 works with KiCad 10.0.8: a 2×2 panel of pic_programmer takes about
    2 s.
- `fab_ibom`:
  - Runs InteractiveHtmlBom headless (`INTERACTIVE_HTML_BOM_NO_DISPLAY`, so no
    display is needed), uncompressed, so the result can read back the embedded data.
  - Reports BOM lines, parts per side, the parts left out (DNP or excluded from the
    BOM) and the net count.
  - Columns default to Value, Footprint and up to two part-number fields found on
    the board.
  - Found as `generate_interactive_bom`, `$KICAD_MCP_IBOM` (a launcher or the .py),
    or the plugin installed by KiCad's plugin manager, run with KiCad's Python.
  - `open=true` shows the page to the user.

### Phase 7, third part as built (SKiDL import), 2026-12-16
- `sch_from_skidl(schematic, code | file, sheet, power_symbols, stub, timeout)`:
  - Runs the script with a separate Python that has skidl 2.2.1 (`$KICAD_MCP_SKIDL_PYTHON`,
    else the server's own Python or `python3` if either can import it). The package sets
    it (`withSkidl`, default on); skidl's closure is about 1 GiB, which is why it is
    not a dependency of the server itself.
  - A small runner points skidl's KICAD9 tool at the stock symbol folder and at every
    folder holding a library the project's tables list, runs the script, and writes the
    default circuit's parts, nets and NC pins as JSON. skidl's start-up warnings are
    dropped from the reported output.
  - Library files map back to lib-table nicknames (else the file stem), so a part's
    lib_id is what KiCad uses. Parts that are not from a KiCad library are refused.
  - Multi-unit parts get one symbol per unit that has a used pin; common (unit 0)
    pins go on the first placed unit.
  - Parts are placed in rows, connected ones together (breadth-first over nets with
    fewer than 8 pins). Nets named like a power symbol (GND, +3V3) get power symbols,
    others labels on short stubs; NC pins get no-connect flags. The paper grows
    A4 → A0 while the parts do not fit.
  - References taken in the schematic are renumbered (`renamed`). SKiDL's own net
    names (N$1, …) are renumbered when the schematic already has them; named nets
    join existing ones on purpose (`joined_existing_nets`).
  - One save, checked with KiCad's netlist: each script net must be one KiCad net and
    no two script nets may share one; otherwise nothing is written.
  - 160 parts take about 8 s. Parsed symbol libraries are now cached by file (mtime,
    size, inode): the stock Device library took 0.75 s to parse on every placement.
    A bulk edit also caches symbol pins and boxes until a symbol is added.

### Parts, rules and simulation, added 2026-12-14
- **Personal library:** a `KICAD_MCP_USER_LIB` setting (for example `~/kicad-libs`, kept in
  git) that imports, blocks and generated parts go to, registered in KiCad's global lib
  tables once.
- `lib_import_lcsc(code)` runs easyeda2kicad to fetch a JLCPCB/LCSC part's symbol,
  footprint and 3D model into the personal library, then shows renders of the symbol and
  footprint for review. Honours `KICAD_MCP_OFFLINE`.
- `lib_import_zip(path)` installs a SnapEDA / Ultra Librarian / SamacSys download (which
  the user fetches, since those sites need a login): finds the KiCad files in the zip,
  unpacks safely and adds them to the personal library.
- `prj_fab_rules(preset=jlcpcb|pcbway|oshpark…, layers, copper)` writes the fab's limits
  as a `.kicad_dru` file plus board design settings, so pcb_drc checks against what the
  fab can make. `prj_new(template)` starts projects from templates (stackup, net classes,
  title block).
- `sch_simulate(analysis=op|tran|ac|dc, …)` exports a SPICE netlist with kicad-cli, runs
  ngspice in batch mode and returns node values, or traces as numbers and a plot. Parts
  without a SPICE model are listed rather than guessed.
- `fab_export(kind=step)` output is meant for the FreeCAD MCP (enclosure work). KiKit
  panelization and the interactive HTML BOM were done in phase 7 (2026-12-16).

### Design review (`review_`), phase 7, ideas from kicad-happy (done 2026-12-16)
- `review_power_tree` (regulators, Vout from feedback dividers, loads).
- `review_decoupling` (caps per IC power pin, distance on the PCB).
- `review_missing` (no footprint, no value, no MPN, unconnected pins, single-pin nets).
- `review_esd` (connector nets without TVS).
- `review_silkscreen`.
- `review_report`, which bundles ERC + DRC + parity + these into one verdict list (PASS/WARN/FAIL/UNVERIFIED, labelled with which backend produced each).

### Agent guidance
- **Server `instructions`:** the workflow (status → read → plan → edit → verify → render), units, addressing, and the open-file rules.
- **A `skills/kicad/` skill** documenting the KiCad 10 file formats and common pitfalls, so that direct file edits by the agent are correct when no tool fits (done 2026-12-16).
  - Facts in it were checked against KiCad 10.0.8. A wire end on the middle of
    another wire connects only with a junction there. A hidden `power_in` pin still
    joins a global net named after the pin. The mirror applies after the rotation.
  - The package installs it under `share/kicad-mcp/skills`. The Home Manager option
    `claudeCode.installSkill` links it into `~/.claude/skills/kicad`.
- **MCP resources** (done 2026-12-16):
  - `kicad://status`, `kicad://projects` (under the server's working folder) and
    `kicad://project/{name}`, looked up by name, so no paths come in through URIs.
  - `kicad://guide` is the skill's text without its front matter. The wheel ships it as
    `kicad_mcp/guide.md` (hatch force-include).
  - No action-name list: RunAction stays restricted to a fixed set, so the list would
    be of no use to a client.

---

## 4. Repository layout

```
kicad-mcp/
  flake.nix  flake.lock
  nix/        package.nix  kicad-python.nix  pynng.nix  hm-module.nix  vm-test.nix
  pyproject.toml  uv.lock
  src/kicad_mcp/
    server.py            # MCPServer, profiles, instructions, registration
    errors.py units.py config.py paths.py
    backends/ cli.py ipc.py sexpr.py (CST) files.py pcbnew_subproc.py freerouting.py
    model/    project.py schematic.py symbols.py footprints.py board_file.py libtable.py netlist.py stackup.py
    services/ project.py schematic.py pcb.py symbols.py footprints.py fab.py sourcing.py review.py render.py sync.py
    generators/ footprints/ (ipc7351.py, chip.py, gullwing.py, qfn.py, bga.py, tht.py) symbols.py
    calc/ trace.py via.py impedance.py spacing.py fusing.py passives.py eseries.py rf.py thermal.py tables.py
    tools/  one module per prefix (prj, sch, pcb, sym, fp, fab, parts, calc, review, render)
  tests/  unit/ (calc, sexpr round-trip, generators)  integration/ (kicad-cli)  live/ (IPC, needs GUI)
  skills/kicad/SKILL.md
  docs/ architecture.md mcp-tools.md development.md nix.md roadmap.md plan.md
  CLAUDE.md README.md LICENSE
```

---

## 5. Nix flake

- **`packages.<sys>.default` = kicad-mcp** (`buildPythonApplication`):
  - Python deps: `mcp`, our `kicad-python` 0.9.3 (with `protobuf5` and `pynng` 0.9 overrides, protos compiled as nixpkgs does), `scikit-rf` (test/cross-check only, optional), `jsonschema` and `zstandard`.
  - Wrapper **suffixes** PATH with `kicad` (for kicad-cli), `freerouting`, `librsvg` (rsvg-convert) and `jre`. They are suffixed so that the user's own KiCad wins: kicad-cli must match the running GUI version.
  - It also sets `KICAD_MCP_PCBNEW_PYTHON` to `python3.withPackages (p: [p.kicad])` for the DSN helper.
- **`packages.kicad-python`**, also exported for reuse.
- **`apps.default`**: `nix run github:RaresBaa/kicad-mcp`.
- **`overlays.default`** adds `kicad-mcp` and `python3Packages.kicad-python` to pkgs.
- **`homeManagerModules.default`**, `programs.kicad-mcp`:
  - `enable`, `package`, `profile`, `extraEnv` (secrets via a file path, not in the store).
  - `enableKicadApi` (default true): an **activation script that merges** `api.enable_server = true` into `~/.config/kicad/<ver>/kicad_common.json` with `jq`. Not a symlink, because KiCad rewrites that file.
  - `claudeCode.registerMcp`: writes or merges the server into the user MCP config.
- **`nixosModules.default`**: thin; installs the package system-wide.
- **`devShells.default`**: uv + python + kicad + freerouting, `UV_PYTHON_DOWNLOADS=never` (same as fusion-freecad).
- **`checks`:**
  - unit tests and integration tests (kicad-cli on fixture projects, in the sandbox);
  - a NixOS VM test (`runNixOSTest`) that starts a sway session, launches `pcbnew` on a demo with the API enabled, and drives the installed server over MCP stdio.

---

## 6. Phases

Each phase ends with tests and an updated tool list.

| # | Phase | Contents | Rough size |
|---|---|---|---|
| 0 | **Spikes** (de-risk), done 2026-12-14 | Package kipy 0.9.3 in Nix and connect to the local 10.0.8. Check whether `ParseAndCreateItemsFromString` works for whole footprints. Measure timeouts and the `AS_BUSY` behaviour, and dump the `RunAction` names. Check whether eeschema notices external file changes, and how lock files behave. Check whether kicad-cli can parse-validate a written file. Compare askiff with our own CST on KiCad demo projects (byte-identical round-trip). | 1–2 days |
| 1 | **Skeleton + flake + read-only**, read side done 2026-12-14 (HM/NixOS modules pending) | Server, errors, units, profiles, `kicad_status`, project/lib-table discovery, CST round-trip, schematic/board/library **readers**, netlist via kicad-cli, ERC/DRC/exports, all `render_*` tools, `screenshot` in view mode, the flake (package, app, devShell, checks), `.mcp.json` | 1 week |
| 2 | **Calculators**, done 2026-12-14 | The `calc_` set (17 tools), tested against published examples and exact solutions. Deferred: IPC-6012 class table, coupled-line (Kirschning-Jansen) diff pairs and dispersion, IEC 60664 creepage, scikit-rf cross-checks | 3–4 days |
| 3 | **Live PCB (IPC)**, done 2026-12-14 | The `pcb_` read/placement/routing/copper/mechanical/view tools, `screenshot` view mode on the live board (visible layers, selection crop) and window mode (KDE/wlroots/GNOME/X11 backends), commits and undo, verify-after-write, DRC via a temp copy and marker injection, offline file fallback for basic edits | 1.5–2 weeks |
| 4 | **Schematic editing**, done 2026-12-14 | Symbol placement (lib cache, instances, hierarchy paths), label-based `sch_connect`, wires/power/no-connect, bulk fields, annotate, replace, sheets; netlist-verified | 2 weeks |
| 5 | **Libraries**, done 2026-12-15 | `sym_` create/edit with auto-layout and the pin-table importer; `fp_` IPC-7351 generators; lib table management; symbol↔footprint check | 1.5 weeks |
| 6 | **Flow glue** | `pcb_update_from_schematic` (chosen in phase 0), `prj_check_portable`/`prj_make_portable`, design blocks (`block_*`), `pcb_replicate_layout`, `lib_import_lcsc`/`lib_import_zip`, fab DRC rule presets, `sch_simulate` (ngspice), Freerouting (DSN → SES → IPC commit), `fab_package` presets, parts sourcing, current-capacity and impedance checks on a real board, the HM module with API enablement, the VM live test (all done 2026-12-16) | 1.5 weeks |
| 7 | **Review + extras**, done 2026-12-16 | `review_*`, KiKit panelization, iBOM, SKiDL import, the kicad skill, README | 1 week |

The first useful release is after phase 2: read-only, checks, renders and calculators. Phase 3 adds live PCB work.

---

## 7. Risks

- **kipy/KiCad version skew:** `check_version()` raises on newer KiCad. Pin kipy 0.9.x for 10.x and show the mismatch in `kicad_status`. Nixpkgs `kicad` (10.0.9) and a user's system KiCad can differ.
- **Footprint creation over IPC** needs the full proto (phase 0 confirmed text paste is a stub): build `FootprintInstance` from the parsed `.kicad_mod`.
- **Modal dialogs** opened by `RunAction` freeze the API until closed by hand: never run actions outside the allowlist.
- **Schematic writes while eeschema is open:** refuse by default.
- **Freerouting** needs Java 25, and DSN export needs SWIG.
- **Tool sprawl:** keep the default profile small and measure against plain file editing on a few tasks, as ProductOfAmerica did.
