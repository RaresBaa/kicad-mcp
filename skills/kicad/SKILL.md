---
name: kicad
description: KiCad 10 file formats (.kicad_sch, .kicad_pcb, .kicad_sym, .kicad_mod, lib tables, .kicad_pro, .kicad_dru) and the pitfalls of editing them by hand. Use before reading or changing a KiCad file directly, when no kicad MCP tool does the job.
---

# Editing KiCad 10 files by hand

The kicad MCP tools edit these files safely: they check KiCad's netlist after
every schematic edit, work on the live board in the PCB editor, and keep the
layout KiCad writes. Use a tool when one fits. Edit by hand only when none does,
and follow these rules.

## Before and after

- **Never edit a file that is open in KiCad.**
  - A `~<file>.lck` next to it means it is open (or KiCad crashed and left the lock).
  - KiCad 10 never reloads a changed schematic, symbol or footprint. Its next save
    silently overwrites your edit.
  - A board open in the PCB editor has to be closed, or changed through the
    editor's API (the `pcb_*` tools).
- Keep a copy, change as little as possible, and keep KiCad's layout: tabs, one
  item per line. KiCad accepts other layouts but rewrites them on save, which makes
  the next diff noisy.
- Check the result:
  - `LC_ALL=C kicad-cli sch export netlist -o /tmp/x.net file.kicad_sch` fails if the
    schematic doesn't load, and shows what connects.
  - Then run `kicad-cli sch erc` / `kicad-cli pcb drc`, or the `sch_erc` / `pcb_drc`
    tools, and look at a render (`screenshot`).
  - Use `LC_ALL=C` because otherwise reports are localized.

## S-expression basics

- `(head item item …)`. Strings are double-quoted, with `\"`, `\\` and `\n` escapes.
  Keywords are bare. Booleans are `yes` / `no`, as in `(hide yes)`.
- Numbers are in **mm**, angles in **degrees**, with a `.` decimal point and no
  exponents.
- The format versions KiCad 10.0 writes:
  - schematic `(version 20260101)`
  - board and footprint `20260206`
  - symbol library `20251024`

  Leave the version as it is. KiCad refuses a file whose version is newer than
  itself.
- **Every object has a `(uuid "…")`, and it must be unique.** When you copy
  anything, give the copy new uuid4s, including the nested ones (symbol pins, sheet
  pins, footprint pads and graphics). Duplicate uuids corrupt the connectivity and
  the links between schematic and board.

## Coordinates

- **Sheets and boards:** X right, **Y down**. Rotation is counter-clockwise, in
  degrees: `(at x y angle)`.
- **Symbol libraries: Y up.** A pin at `(at 0 3.81 …)` in the library is *above* the
  anchor, at sheet y − 3.81 for an unrotated symbol.
- **Mirror:** `(mirror x)` flips top to bottom, `(mirror y)` flips left to right.
  The mirror applies after the rotation, along the sheet axes.
- **Pins:** a pin's `(at x y angle)` is its connection point. The angle points from
  there into the body; R pin 1 is `(at 0 3.81 270)`.
- **Grid:** schematic connection points sit on the **1.27 mm grid**. An off-grid
  wire end does not connect.
- **Pads:** in a board file, a pad's `(at x y angle)` is relative to the footprint
  for x and y. The angle is absolute (footprint rotation plus pad rotation).

## Schematic (.kicad_sch)

Order: `version`, `generator`, `generator_version`, `uuid`, `paper`, `title_block`,
`lib_symbols`, then junctions, no_connects, wires, buses, labels, symbols and sheets,
then `sheet_instances` and `embedded_fonts`.

- **`lib_symbols`:**
  - The file's own copy of every symbol it uses, named by lib_id, e.g.
    `(symbol "Device:R" …)`.
  - The sub-symbols inside keep the bare name: `"R_0_1"`, `"R_1_1"`, which is
    `<name>_<unit>_<body style>`.
  - A placed symbol whose lib_id has no entry here is drawn as `??`, with no pins.
  - Derived (`extends`) library symbols are stored flattened: the parent's graphics
    and pins, plus the child's properties.
- **Placed symbol:**
  ```
  (symbol (lib_id "Device:R") (at 100.33 50.8 0) (unit 1) (body_style 1)
    (exclude_from_sim no) (in_bom yes) (on_board yes) (in_pos_files yes) (dnp no)
    (uuid "…")
    (property "Reference" "R1" (at …) (effects …)) (property "Value" "10k" …)
    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" …) (property "Datasheet" "" …)
    (property "Description" "" …)
    (pin "1" (uuid "…")) (pin "2" (uuid "…"))
    (instances (project "<project name>"
      (path "/<root sheet uuid>[/<sheet symbol uuid>…]" (reference "R1") (unit 1)))))
  ```
  - **The reference KiCad uses comes from `instances`**, one path per place the
    sheet is used. The `Reference` property only matters for the first one.
  - The project name in `instances` must match the `.kicad_pro` file name.
  - When you copy a symbol to another sheet or project, rewrite the paths.
  - Unannotated references end in `?` (`R?`).
- **Connectivity:**
  - Wires connect at their **ends**: to pin ends, to other wire ends, and to labels
    placed exactly on them.
  - **A wire ending on the middle of another wire does not connect unless a
    `(junction (at x y) …)` is at that point.** KiCad 10's netlist proves it. It is
    safer to split the crossed wire there as well.
  - Local labels with the same text connect within one sheet; `global_label`s
    connect across all sheets.
  - A `hierarchical_label` in a child sheet connects to the sheet symbol's
    `(pin "name" …)` of the same name in the parent.
  - A power symbol (a library symbol with `(power)`, Reference `#PWR…`) is a global
    net named by its Value.
  - `no_connect` marks a pin as intentionally open. Labels such as `D[0..7]` or
    `{SDA SCL}` are buses.
- **Net names in netlists:**
  - Local labels get the sheet path, as in `/MID` or `/sub/CLK`. Global and power
    nets keep the bare name.
  - Unnamed nets are `Net-(R1-Pad1)`, and a single unconnected pin gives
    `unconnected-(…)`.
  - A `/` inside a label is written `{slash}` in the net name.
- **Sheets:**
  - `(sheet (at) (size) … (property "Sheetname" "x") (property "Sheetfile" "x.kicad_sch") (pin "NAME" input (at …) (uuid …)) (instances (project "p" (path "/<root uuid>" (page "2")))))`.
  - The child file has its own `uuid`. Each sheet use gives its symbols one more
    instance path.

## Symbol library (.kicad_sym)

```
(kicad_symbol_lib (version 20251024) (generator "kicad_symbol_editor") (generator_version "10.0")
  (symbol "NAME" [(extends "PARENT")] (pin_names (offset 0.508)) (exclude_from_sim no)
    (in_bom yes) (on_board yes) (in_pos_files yes)
    (property "Reference" "U" …) (property "Value" "NAME" …) (property "Footprint" "" …)
    (property "Datasheet" "" …) (property "Description" "" …)
    (property "ki_keywords" "…" …) (property "ki_fp_filters" "SOIC*" …)
    (symbol "NAME_0_1" <graphics common to all units>)
    (symbol "NAME_1_1" (pin input line (at -7.62 2.54 0) (length 2.54)
                          (name "IN" (effects …)) (number "1" (effects …))) …)))
```
- Unit 0 holds what all units share. Body style 2 is the De Morgan alternative.
- A derived symbol (`extends`) holds only properties.
- Pin electrical types: `input output bidirectional tri_state passive free
  unspecified power_in power_out open_collector open_emitter no_connect`.
- Pin graphic styles: `line inverted clock inverted_clock input_low clock_low
  output_low edge_clock_high non_logic`.
- Pin numbers are strings, unique per symbol.
- **A hidden `power_in` pin joins a global net named after the pin**, on every
  placed copy, with no wire (old 74xx-style VCC/GND). Make power pins visible unless
  that is wanted.

## Footprint (Lib.pretty/NAME.kicad_mod)

```
(footprint "NAME" (version 20260206) (generator "…") (layer "F.Cu") (descr "…") (tags "…")
  (property "Reference" "REF**" (at 0 -1.43 0) (layer "F.SilkS") …)
  (property "Value" "NAME" (at 0 1.43 0) (layer "F.Fab") …)
  (attr smd)                      ; or through_hole; add exclude_from_bom / exclude_from_pos_files
  (fp_line (start …) (end …) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid …))
  (fp_rect … (layer "F.CrtYd"))   ; courtyard: 0.05 wide, around pads and body
  (pad "1" smd roundrect (at -0.825 0) (size 0.8 0.95) (layers "F.Cu" "F.Mask" "F.Paste")
       (roundrect_rratio 0.25))
  (pad "2" thru_hole circle (at 2.54 0) (size 1.7 1.7) (drill 1) (layers "*.Cu" "*.Mask"))
  (model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step"
         (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0))))
```
- Pad types: `smd thru_hole np_thru_hole connect`.
- Pad shapes: `rect roundrect circle oval trapezoid custom`.
- Pad numbers must match the symbol's pin numbers.
- Files use the canonical layer names, which differ from the UI names:
  - `F.SilkS` (F.Silkscreen), `F.CrtYd` (F.Courtyard), `F.Adhes`
  - `Cmts.User` (User.Comments), `Dwgs.User` (User.Drawings)
  - `Edge.Cuts`, `F.Fab`

## Board (.kicad_pcb)

- `layers` maps ids to names: `F.Cu` is 0, `B.Cu` is 2, `In1.Cu` 4, `In2.Cu` 6, and so
  on. Technical layers have odd ids. `setup` holds the stackup and the plot settings.
- **Nets are referenced by name.** `(net "GND")` appears on pads, segments, vias and
  zones, and KiCad 10 has no numbered net table.
  - Pad nets come from the schematic. Update PCB from Schematic (or
    `pcb_update_from_schematic`) overwrites hand-set ones.
- Footprints are full copies of the library footprint. `(path "/<sheet uuids>/<symbol uuid>")`
  links each one to its schematic symbol; there are also `(sheetname)` and
  `(sheetfile)`.
  - A wrong path breaks the link: parity errors, and duplicates after an update.
- Tracks:
  - `(segment (start) (end) (width) (layer) (net "…") (uuid))` and `arc`.
  - `(via (at) (size) (drill) (layers "F.Cu" "B.Cu") (net "…") …)`.
- Zones:
  - `(zone (net "…") (layer …) … (polygon (pts …)) (filled_polygon …))`.
  - `filled_polygon` is a cached fill. It is stale after any change near it; refill
    in KiCad (B) before trusting DRC or plots.
- Board outline: `gr_line` / `gr_arc` / `gr_rect` / `gr_poly` on `Edge.Cuts`. It
  must form closed loops.

## Libraries, project and rules

- **Library tables** (`sym-lib-table`, `fp-lib-table`):
  ```
  (sym_lib_table (version 7)
    (lib (name "mylib") (type "KiCad") (uri "${KIPRJMOD}/mylib.kicad_sym") (options "") (descr "")))
  ```
  - The global tables live in KiCad's settings folder (`~/.config/kicad/10.0/` on
    Linux).
  - In KiCad 10, the stock libraries are a single nested `(type "Table")` entry.
  - The project tables sit next to the `.kicad_pro`; project nicknames win.
  - A lib_id is `<nickname>:<name>`, where the nickname is the table name, not the
    file name.
- **Path variables:** `${KIPRJMOD}` (the project folder), `${KICAD10_SYMBOL_DIR}`,
  `${KICAD10_FOOTPRINT_DIR}`, `${KICAD10_3DMODEL_DIR}`, `${KICAD10_3RD_PARTY}`. Use
  `${KIPRJMOD}` for files that travel with the project.
- **`.kicad_pro`** is JSON:
  - `net_settings.classes` lists `{name, clearance, track_width, via_diameter,
    via_drill, diff_pair_width, diff_pair_gap, …}` in mm.
  - `net_settings.netclass_patterns` lists `{netclass, pattern}`.
  - `text_variables` holds the project's text variables.
  - `board.design_settings.rules` holds the minimum clearances and sizes.
  - KiCad rewrites the whole file, so edit it only with the project closed.
  - `.kicad_prl` is per-user view state and is not needed.
- **Custom rules, `<project>.kicad_dru`:**
  ```
  (version 1)
  (rule "hv" (constraint clearance (min 1.5mm)) (condition "A.NetClass == 'HV'"))
  ```
  Units are written out (`0.2mm`). A layer is selected with `(layer outer)` or
  `(layer "F.Cu")`.

## Common mistakes

- Copying a symbol or footprint and keeping its uuids.
- Using library Y-up coordinates on the sheet (or the other way round). Every pin
  then lands mirrored.
- A label or wire end a few hundredths of a millimetre off the pin. It looks
  connected and isn't.
- A T-joint with no junction.
- A placed symbol with no `lib_symbols` entry, or an `instances` path from another
  sheet or project.
- Duplicate references after copying (annotate again).
- Editing pad nets on the board instead of the schematic.
- Trusting zone fills after moving things.
