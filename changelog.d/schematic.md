### New Tools

- **`apply_design_file`**: builds or extends a whole hierarchical schematic from a design file (JSON,
  YAML, or a Python file defining `DESIGN` or `SHEETS`/`ORDER`/`TITLES`) with the same per-sheet
  component + pin→net structure as `batch_add_and_connect`. Parts are shelf-packed, every assigned
  pin gets a label exactly on its connection point, explicit no-connects get flags, undriven power
  nets get PWR_FLAGs, new sheets are added to the root, and `assert_connectivity` checks every pin
  at the end. Modes `merge` (add missing parts) and `replace` (regenerate sheets, keeping symbol
  UUIDs). The reply is counts only. BC_Player's 8 sheets / 367 parts / 1383 pins apply in ~3 s and
  give a netlist identical to the hand-generated one.
- **`set_board_rules`**: edits the project's board constraints (min hole, min via, annular ring,
  clearances, hole-to-hole, copper-to-edge, silk/text minimums) in `.kicad_pro` and the loaded board.
- **`copy_stackup_from`**: copies a proven `(stackup …)` and the board thickness from another
  `.kicad_pcb` with the same copper layers.
- **`set_neck_down`**: per-net-class neck-down `{width, clearance, withinMm}` near pads, stored in
  `<project>.kicad_mcp.json` (`neckDown`) for the routers and written as a `.kicad_dru` rule
  (`A.hasNetclass('<class>') && (A.Type == 'Track' || A.Type == 'Arc') && A.intersectsCourtyard('*')`
  with `track_width`/`clearance` minimums) that KiCad 10 accepts.
- **`project_file_history`**: lists, diffs and restores the `.kicad_pro` snapshots kept in
  `.mcp-backups/`.

### New Features

- **`.kicad_pro` guard around every command**: the project file is snapshotted before each tool call;
  if the call changed it, the old version goes to `.mcp-backups/` (rotating, 30 kept), and net
  classes, net-class patterns/assignments, board rules, text variables and sheet lists that the call
  was not supposed to touch are restored (also in the loaded board) and reported as
  `projectFileGuard` (MCP_ISSUES Part 4 #14).
- `assert_connectivity`: `expectationsFile` (JSON `{ref: {pin: net}}` / `[{ref, pin, net}]` or CSV
  `ref,pin,net` / `REF.PIN,net`) for full pin maps from disk; problem lists are summary-first
  (`limit`, `detail`).
- `list_symbol_pins`: `symbols` (several in one call) with a compact text form `1:PA0 2:PA1 …`
  (`format`, `withTypes`); `batch_list_symbol_pins` gets the same `format: "compact"`.
- `sync_schematic_to_board`: summary-first reply (counts plus the first `limit` items of every list,
  `detail: "full"` for all; 91 KB → 3.5 KB on BC_Player), named pad mismatches listed first with
  unnamed paste/thermal/NPTH pads only counted, `pads_changed_by_net`, `boardSource`, and
  `refreshFromLibrary: true | [refs]` to re-load footprints whose library file changed under the same
  library ID (MCP_ISSUES Part 4 #1, #2, #11).
- `create_netclass`: edits the **Default** class, replies with counts only (no per-net echo), and
  takes `neckDown: {width, clearance, withinMm, footprints?}` (MCP_ISSUES Part 4 #6).

### Bug Fixes

- `sync_schematic_to_board` with `deleteUnusedFootprints: true` no longer deletes board-only
  footprints (board-only or exclude-from-BOM attribute, no symbol link, or no pad with a net:
  mounting holes, fiducials, logos); they are listed in `footprints_kept_board_only`. A list of
  references deletes exactly those (MCP_ISSUES Part 4 #10: 23 mounting holes were deleted).
- `add_drc_rule` measurement no longer reports a valid rule as rejected by KiCad when its condition
  matches more than ~200 items (the probe's assertions crowded the canary out of kicad-cli's report).
