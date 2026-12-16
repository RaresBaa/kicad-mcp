# kicad-mcp: what is left

Target is KiCad 10.0.x. KiCad 11 is out of scope until it is released.

## Project
- Open a project or schematic in KiCad (`prj_open_in_kicad`); only `pcb_open` exists.
- Write project settings: text variables, net classes with pattern assignments, and
  board design rules. `prj_settings` only reads them; `prj_fab_rules` writes only a
  fab's limits.
- `prj_create` from KiCad's templates (stackup, net classes, title block).
- `prj_import`: `kicad-cli pcb import` (Altium, Eagle, PADS, CADSTAR, …).

## Schematic
- Bus wiring.
- A `.bak` of each file before the first edit in a session.

## PCB
- `pcb_add_arc`, `pcb_add_dimension`, `pcb_set_origin`, `pcb_title_block`.
- `pcb_via_stitch` (a zone or region at a pitch) and `pcb_via_fence` (along a track).
- `pcb_teardrops`.
- `pcb_length_report` for length matching (nets and differential pairs).
- `pcb_variants_*` (KiCad 10 variants).
- `pcb_run_action`: an allowlist of actions that open no dialog.
- `pcb_autoroute` on some nets only (Freerouting's command line has no net selection).
- Loading a large board file is slow (the 1,125-footprint Jetson board takes about
  27 s in the s-expression parser), which every file-based board tool pays.

## Libraries
- Symbol graphics other than a box, and De Morgan body styles in `sym_create`.
- An edge-connector footprint generator.

## Fabrication and sourcing
- `fab_jobset_run` (`kicad-cli jobset run`).
- Keyed part providers (DigiKey, Mouser, Nexar).

## Calculators
- IEC 60664 creepage and clearance.
- IPC-6012 board class table.
- Coupled-line (Kirschning-Jansen) differential pairs and dispersion, with scikit-rf
  cross-checks in the tests.

These need the standards' tables at hand to verify, which is why they were left out.

## Datasheets and reference designs
- Copy a block of a downloaded reference schematic into the user's design.
- OCR for scanned PDFs.
- The PDF outline (bookmarks) as a second source of sections.

## Platforms
- Windows and macOS. KiCad's settings folder and the API socket are looked up only
  where Linux keeps them, about 20 file reads and writes don't name UTF-8, three
  places link files instead of copying them, and window screenshots are X11/Wayland
  only (they already fall back to a render).

## Measure
- Compare a few tasks against plain file editing, to check the tool count pays off.

## Risks
- **kipy and KiCad version skew:** `check_version()` fails on a newer KiCad; kipy is
  pinned to 0.9.x for KiCad 10. nixpkgs' KiCad and a user's own can differ.
- **Modal dialogs:** a `RunAction` that opens a dialog freezes the API until it is
  closed by hand.
- **Freerouting** needs Java 25, and the DSN export needs KiCad's SWIG module, which is
  deprecated.
