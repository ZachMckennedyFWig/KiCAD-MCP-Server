# Changelog

All notable changes to the KiCAD MCP Server project are documented here.

## [Unreleased]

### New Tools

- **`audit_escapes {refs?, region?, radius?, cuts?, onlyBare?, maxPitch?, detail?}`: read-only
  escape audit for fine-pitch ICs, meant right after placement and after each locked routing
  tier (MCP_ISSUES "New tool: audit_escapes", wishlist "Router speed plan" #8/#11).** Per bare
  pin: `out` (its free space reaches the region edge or a same-net pad), `via` (a legal via site
  whose other-layer space gets out) or `boxed`, with the parts and nets walling it in; per package
  side, lane capacity against demand at cut lines past the pad tips (`shortSides`). About 20 s for
  a whole board instead of minutes of dry-run routing; on BC_Player v3gg it found 27 of 40 boxed
  pins walled by locked tier-3 power copper (#101).
- **`project_brief` (TOKEN_AUDIT T6)**: the open design on one screen (about 1.5 KB on a
  570-part board): parts by prefix and key ICs, schematic blocks, nets and net classes with
  their values, board size/layers/tracks/vias/zones/unrouted, the rules line, the last DRC/ERC
  and unsaved state. Read-only; also `kicad.project_brief()`.
- **`net_class {net | nets}` (MCP_ISSUES #108)**: the effective class of a net and its values
  in mm (track width, clearance, via, micro-via, diff pair) plus `neckDown` from
  `set_neck_down`, read from the project net settings without touching pcbnew `NETCLASS`
  objects (bare `SwigPyObject`s in KiCad 10). Read-only.
- **`restore_state {name, boardPath?, force?, dryRun?}` (MCP_ISSUES #86)**: writes a saved
  state (a path, a file in `build/states/` or `states/`, or a snapshot) over the project board
  and reloads it, after a safety snapshot, so the project's rules stay active.
- **`job_discard {jobId}` (MCP_ISSUES #122)**: drops a job's unapplied result (cancelling it
  first if it runs); `job_cancel` on a finished, unapplied job now does the same.
- **`placement_probe`** (read-only): what-if for candidate moves without routing. Reports courtyard, keep-out and copper conflicts, free escape directions per pad, local congestion, and airwires before / after; candidates are ranked. (wishlist "Workflow speed" #1)
- **`relocate_part`**: copper-aware spots plus trial routing, ported from free_spot.py's `free_spots` / `try_spots`. Spots whose pads short or crowd other-net copper are rejected. The part is moved only when the board gets better, after a checkpoint. (wishlist "Workflow speed" #2, wishlist #17)
- **`nudge`**: move, rip, re-route (astar or route_nets), check locally (or with a full DRC), and keep only when opens and errors did not rise. Shorts count as errors; otherwise the board is restored exactly. (wishlist "Workflow speed" #1)
- **`check_crystal`** (read-only):
  - flags a crystal whose pad order is the reverse of the IC's XI/XO pin order (the links cross) and scores every quarter turn;
  - reports routed length and vias per XI/XO net and load-cap distances. (wishlist "From BC Player v3": TUSB9261 crystal)
- **`swap_pins`**: a checked swap of two pins' nets. The check uses the symbol's `alternate` functions (selected alternate, net name, or a caller `need` / `table`; `force` otherwise). It swaps the pads on the board and the labels in the schematic, verifies with kicad-cli's netlist, and reports (or with `ripStubs` removes) the copper left on the pads. (wishlist "Workflow speed" #3)
- **find_via_site** (read-only): ranked spots for one via of a net near a pad or point. Checks
  other-net clearance, holes, hole-to-hole, the board edge and no-via rule areas;
  `connectTo {layer}` keeps only spots that land in the net's copper on that layer; `avoidSmdPads`
  (default true); the via is raised to the board minimum; shapes are pre-filtered to the
  search box. Sites carry `stubClear` when `near` is a pad (wishlist #13).
- `triage_opens`: read-only, fast triage of every open into far / rip (worth router time) or
  boxedLocked / boxedCorridor / boxedPads / walled / pinOrder (no router time fixes it), each
  with its fix. `complete_opens` runs it before each round and sends only far / rip opens to
  windows (MCP_WISHLIST Router speed plan #4).
- `route_tiers`: route the board tier by tier (nets / classes / globs, routing tool, params).
  Each tier runs after a checkpoint and is gated by region DRC of its new copper, its opens
  (`maxOpens`), `maxVias` / `maxLength`, and no new boxed pins (audit_escapes). Failed tiers
  are reverted (`onFail` stop / revert / keep), `lockEach` locks passed tiers, and `async`
  is supported (MCP_WISHLIST Workflow speed #4).
- `audit_copper_geometry` / `normalize_copper`: copper debris audit and repair. Covers
  off-centre pad entries, missed anchors, near-zero and duplicate segments, overshoots and
  islands. Repair is per net, with a rollback when a net's connectivity gets worse. Acute
  corners are reported only (MCP_ISSUES #131).
- `check_region`: in-process DRC of a box or of named items, in well under a second, with no
  kicad-cli. The helper `region_violations` is used by route_tiers (MCP_WISHLIST Workflow
  speed #6).
- `return_vias`: a ground via next to every signal via that changes layers, at the nearest
  legal spot over a ground zone (MCP_WISHLIST Workflow speed #5).
- `net_topology`: driver-to-load trees, branch points, series-termination placement, and
  coupling between net groups (MCP_WISHLIST #19).
- `route_power_tree`: a power rail as a trunk plus branches, each edge sized for its current
  and routed through route_connection (MCP_WISHLIST Workflow speed #8).
- **`compare_footprints` (MCP_ISSUES #135, wishlist #21/#27).** Compares footprint `b` against `a`
  pad by pad. Each one is a `Lib:Name`, a `.kicad_mod` path or a board reference (brought back to its
  library frame). `b` is turned in 90 degree steps and shifted for the best fit; pads are matched by
  number, else by position. Pads off by more than `thresholdMm` (0.2 mm) are flagged, as are size,
  drill, shape and type differences. Silk/fab/courtyard outlines and 3D models are compared too.
  EasyEDA's EC11 encoder (C361165) against KiCad's stock footprint flags the two mounting slots,
  0.65 mm out.
- **`pin_map(reference)` (MCP_ISSUES #126).** Maps each pad number to `[pin name, pin type, net]`,
  read from kicad-cli's netlist. The loaded board's pads are checked against it: pads without a pin,
  pins without a pad, net differences and stale pad pin names.
- **`check_variant(reference, newLcsc)` (wishlist #24).** Checks a candidate part before a swap:
  - the current symbol's pins against the candidate's EasyEDA symbol, by number;
  - the candidate's EasyEDA footprint, imported into a scratch library and renumbered to the
    current symbol, against the current footprint, pad by pad;
  - stock and unit price, live when the fab tools provide a `live_stock` helper, else from the local
    JLC catalogue with its date (`stockSource`, `cacheDate`);
  - catalogue attribute differences, such as flash/RAM size.
- **`swap_part(reference, value?, lcsc?, footprint?)` (wishlist #24, MCP_ISSUES #139).** Writes one
  part change in one call to:
  - every unit of the symbol in the schematic;
  - the design board (the footprint swap keeps place, side, rotation, lock, fields and pad nets);
  - every board derived from it: split copies and panels whose `<board>.kicad_mcp.json` names the
    source board, plus `derivedBoards`.

  The reply lists what needs a rebuild (`needsRebuild`). `dryRun` previews the change on copies read
  from disk.
- `audit_jlc_preview`: checks screenshots of JLC's placement preview for rotation and
  polarity errors (pin-1 dots and polarity marks against the board's pads; Pillow + numpy),
  suggests per-LCSC and per-ref rotation overrides and records the result for `order_check`
  (MCP_ISSUES #137, wishlist #23).
- `buy_list`: the parts JLC does not fit (the last package's hand-solder CSV plus the project's
  `offBoardItems`) with qty x boards + spares, live stock and price, a verdict per line, a
  `<board>_BUY_LIST.csv` and an LCSC cart CSV (wishlist #26).
- `order_check`: one order-readiness gate, a PASS/FAIL line per condition: joined outline or
  fresh panel, package newer than the board without blockers, live stock within 48 h with
  nothing short, preview audit (or a recorded manual review), every extended line priced,
  hand-solder list sourced (wishlist #28).
- `rebuild_panel`: replays the recipe `panelize` recorded for a panel (MCP_ISSUES #139).
- `audit_imported_footprints`: pin-map review of every footprint not from KiCad's libraries
  (EasyEDA imports and project-library footprints), grouped by footprint + LCSC. With
  `datasheets:true` it renders, per part, the datasheet pages most likely to hold the outline
  drawing (scored on dimension-unit notes, drawing titles, vector and image area) beside a top
  view of our pads with numbers and nets. Verdicts (`ok` / `issue` / `bringup`, with a note) are
  stored with a hash of the pad geometry, so a footprint changed after its review counts as
  unreviewed again (MCP_ISSUES #140, wishlist #29).
- `design_audit {stage: placement|routing|preorder|order}`: one call that runs every check
  the BC_Player boards taught us, at the stage where it matters, with PASS/WARN/FAIL per check,
  a fix line and the lesson behind it. It covers:
  - session state and rules files beside every checked board;
  - ERC, parity, exact body/keep-out conflicts (silk text overlaps ignored), courtyards,
    mechanical rules, escapes, crystals and decaps;
  - pin-map reviews;
  - DRC with real opens (cross-board cable nets excluded), copper debris, current capacity,
    route quality and the standards profile;
  - 3D models, a single orderable outline, panel freshness, the bring-up list and git;
  - `order_check`.

  Counts that may legitimately be non-zero are compared with a reviewed baseline
  (`setBaseline:true`): only a rise fails. Settings, baseline and the last run are kept in
  `<board>.kicad_mcp.json` under `designAudit`; `reportPath` writes a markdown report
  (wishlist #30).
- Fixed: `datasheet_pdf` (and `datasheet_page`) for an LCSC number tried lcsc.com's datasheet
  link, which answers with a JavaScript page instead of the PDF. It now uses JLC's signed copy
  (`dataManualFileAccessIdUrl` from the parts search, `jlc_live.datasheet_urls`) first, then
  the catalog and LCSC links, and names every source it tried when all fail.

- **`route_board` (MCP_UPGRADE_SPEC 3.6 and section 1; lab `tools/finish_chain.sh`,
  `p4_audit.py`)**, with `budgetGlobal`, `attempts`, `signalLayers`, `finish`, `powerPaths`,
  `templateSource`, `finishTopK`, `skipGlobal`, `stages`, `keepStates`, `logFile`, `workDir`,
  `finishBudget`, `hotNets` and `dryRun`. The routing method of the lab as one background job
  (always async; `notifyFile` works). Stage B runs `autoroute` on the whole board (`attempts` real
  Freerouting runs side by side, `budgetGlobal` s each, graded by real opens, DRC errors and
  under-width; `stages.global` adds autoroute options). Stage C finishes the `finishTopK` best
  attempts in parallel on the worker pool (one hidden backend process per candidate, each on its own
  copy), and the candidate with the fewest real opens, then DRC errors, under-width mm and vias
  wins. Each finish stage takes a checkpoint, calls its tool through the dispatcher by name,
  measures the board once (KiCad DRC with refilled zones; the "after" is the next stage's "before")
  and is kept or reverted by the keep rule (completion stages need fewer real opens, quality stages
  no more opens or DRC errors). Stages: `slivers` (`repair_slivers`), `targeted`
  (`plan_escapes {onlyBare}` when the build has it, then `route_connection` per open net with
  `keepIf`, then `route_nets` on the rest, cable nets excluded: lab `e6.targeted_finish`),
  `cableNets` (the same A* on each board's piece of a cable net: lab `e12_cable.py`),
  `completeOpens` (`complete_opens {rounds: 2, corridor: true}`), `corridors` (the corridor windows
  for long opens; a no-op when `completeOpens` has `corridor`), `boxedPins`
  (`resolve_boxed_pins {sourceBoard: templateSource}`), `widen` (`widen_tracks {toClassWidth}`),
  `viaInPad` (`fix_via_in_pad {mode: 'auto'}`) and `powerFinish` (`power_finish {paths}`, always
  moved last: spec A9). A stage with nothing to do is skipped, a stage whose tool the build lacks is
  skipped with a note, and a stage that raises or whose tool fails is reverted and logged while the
  chain goes on. One JSONL line per stage
  `{run, candidate, stage, before, after, kept, reason, seconds}` goes to `logFile` (default
  `<board>.route_board.jsonl`) and `job_status` shows each candidate's stage; `keepStates` saves the
  board after every kept stage under `<workDir>/states/`. The reply is the 2.8 audit plus the
  section 8 metrics of the winner (real opens and DRC, vias, track mm, under-width mm and per net,
  vias in pads, track per layer, hot-loop copper of switch-node nets, current-check flags from
  `powerFinish`), a compact per-stage `[before, after]` table and one row per candidate. `job_apply`
  writes the best finished board (snapshot first; refused when the board changed since the start
  unless `importAnyway`). `job_cancel` stops between stages and keeps the best state so far (a
  candidate still busy 10 minutes later is killed with its processes); `dryRun` returns the plan
  with each stage's tool and availability.
- **`route_audit {nets?, classes?, minLen?, drc?, timeoutSec?, detail?, limit?}`: read-only
  post-route quality audit (MCP_UPGRADE_SPEC 2.8).** For the board in memory (unsaved edits
  included): `underWidth` (copper of power net classes narrower than its class width, per net mm
  and segments; power classes are those wider than Default, impedance classes named like USB90
  or SATA100 left out, or the `classes` given; segments up to `minLen` mm are pad neck-downs),
  `viaInPad`, `trackPerLayer` / `trackMm` / `vias`, and `realOpens` from KiCad DRC with refilled
  zones on a saved copy of the board (unconnected items minus those between two board outlines)
  with `drcErrors` by type. On the BC_Player v3 lab board it reports 34.0 mm under width, 0 real
  opens (8 cable gaps), 1069 vias and 11,970 mm of track, the lab's own numbers.
- **`plan_escapes`: escape planning for fine-pitch ICs, signal and plane pins jointly
  (MCP_UPGRADE_SPEC 3.4 step 2 and 3.5 part 2; wishlist `plan_escapes` / `reserve_escapes`).**
  A port of the routability lab's `plan_escapes.py` + `commit_escapes.py`: per used pin of an IC
  with pad pitch <= `maxPitch` (0.66 mm), candidates straight out of the pad end (0.2-1.6 mm,
  45-degree jogs, bare or via), a leg along the package edge to a via (also tucked back under
  the package edge), a stub inward under the body to a via, a link to a same-net pad nearby, or
  onto the IC's own exposed pad, each checked against other-net pads, the copper (`fixedAll`:
  every track/via, else locked only), net-class clearance, hole clearance / hole-to-hole, the
  board edge, and never a via in an SMD pad. Plane-net pins (a zone of the net under the pin on
  another layer) are escape demands in the same problem (`includePlanePins`), not left to
  `fanout_to_planes` afterwards. The lab's ring DP picks one exit per pin; then an exact local
  search (a small CSP, branch and bound) over each unserved pin and its competing neighbours
  within `jointMm` serves the pins one-at-a-time planning boxes in (lab E15). A bare stub keeps a
  lane free to continue from. `onlyBare` plans only pins with no copper of their net; `commit`
  writes the stubs and vias locked; `pins: ["U401.50", ...]` plans a few pins. On a copy of the
  lab board E14P4C2b_FINAL with the U401.50 box ripped it finds v2's hand answer: TUSB_VBUS out
  0.075 mm, 45 degrees, along the package edge to a via; +3V3 out and a 45-degree jog to a via
  at (-1.20, +0.15) from pin 50 (v2: (-1.23, +0.15)); +1V1 a via past the row's end.
- **`complete_opens`: escape-first completion windows (MCP_UPGRADE_SPEC 3.4; MCP_ISSUES #59).**
  The lab's E14 rounds as one tool: the real opens (kicad-cli DRC with zones refilled, cable
  gaps between board outlines left out) are clustered by endpoint (single linkage, `clusterMm`
  6), and per cluster, one window at a time, with a checkpoint: every unlocked track/via meeting
  the cluster box + `margin` is ripped (Liang-Barsky, so crossing segments go too; Freerouting
  never rips copper it did not create), the power corridors in the box are suspended, escapes
  are planned for the bare pins of fine-pitch ICs there (locked during the window), plane
  fan-out runs inside the box, `autoroute` routes the ripped nets plus the box's pad nets (F/B,
  `budget` seconds), an A* polish (`route_connection keepIf fewerUnconnected`) finishes the
  pads only A* reaches (lab E13), the corridors are rebuilt, and the window is kept only if the
  real opens fell and the DRC errors did not rise (`utils/keep_rule.py`), else reverted. Long
  opens (ends more than `clusterMm` apart, or A* "No route found" in an endpoint window) get a
  corridor window (`corridor`): a relaxed path along the connection (A* with other-net copper as
  a cost when `route_connection` offers `relaxed`, else the straight or L-shaped path that crosses
  the least copper), the unlocked copper of the nets it crosses ripped within `corridorMm`
  (1.25) of it, the stuck net and those nets window-routed, A* polish, keep rule. `attempts`
  retries a reverted window; `parallel` runs a round's windows on board copies in the worker pool
  and merges the kept ones in sequence (each measured again); windows are never batched (spec
  section 7). `async` runs it in a pool worker with the window being worked on in `job_status`;
  `logFile` writes one JSON line per window; `dryRun` lists the windows.
- **`resolve_boxed_pins` and `apply_escape_template`: joint escapes for boxed pins
  (MCP_UPGRADE_SPEC 3.5; MCP_ISSUES #61, #76; wishlist `apply_escape_template`).** Only pins that
  are really boxed in become jobs: a route out of the pad fails within `radius` but succeeds
  once the other-net copper there is ignored (a grid search on the pad's layer); other opens go
  to `complete_opens`' corridor window instead of burning a 900 s window (Phase 4 C2b). Job nets
  are the open net plus the nets of the IC's pins within `neighbourMm` (ground and locked
  critical nets left out). With `sourceBoard` the source's copper of the job nets lying wholly
  within `radius` of the pad is copied (widths, layers, via sizes, mapped through the
  footprint's placement) and locked, only after every source item's net matches the target pad
  it touches: a template from a different pinout is skipped with its mismatches listed (#76;
  V2_ROUTED at P4V3a's U901.28/.30 is refused). Without it the joint planner plans the pin and
  its neighbours, then plane fan-out, window autoroute, A* per net and the keep rule; if that is
  not kept, `route_connection {ripupRadius, rerouteWith: "freerouting"}` (#61) under the keep
  rule. `apply_escape_template` does the checked copy on its own (rip + copy, or `reroute`
  for the whole job).
- **`resolve_hotspot`** (wishlist): lists the unlocked other-net copper in a pad's escape cone,
  checkpoints, rips those nets near the pad, routes the stuck net first and the ripped nets
  after (A*, plus plane fan-out) in up to `orders` orders, and keeps the best order by the keep
  rule.
- **`repair_slivers {maxShortfall: 0.01, margin: 0.005, reroute, maxSeconds, verify, dryRun}`
  (MCP_ISSUES #74, MCP_UPGRADE_SPEC 3.8 / 5 A7).** Freerouting leaves 0.002-0.003 mm clearance
  slivers against solder-jumper pads, and keep-if-not-worse finishing never removes them. The tool
  runs KiCad DRC, takes every clearance error short by less than `maxShortfall` that names an
  unlocked straight track, and moves the segment away along the separating normal (from the pad's
  real KiCad polygon) by shortfall + `margin`, dragging the segments joined to its ends; else only
  the nearer endpoint, else the other; else (`reroute`) rips it and re-routes that connection with
  A*. Each move is checked with KiCad's own `SHAPE::Collide` and the per-pair clearance; a second
  DRC puts back fixes whose sliver remains or that a new error names, and the result is kept only
  if DRC errors dropped and real opens did not rise. Lab boards: V3a (DBG_TX vs JP201.2, 0.1481 mm)
  and C2b (I2S_LRCK vs JP402.2, 0.1474 mm) both 1 -> 0 DRC errors in about 30 s.
- **`check_current`: current-capacity check of power paths (MCP_UPGRADE_SPEC 3.3, wishlist
  "v2 audit").** DRC passes +5V routed at 0.1 mm for 78 mm at 1.5 A; this check catches it. Per
  path `{net, from, to, amps}` it finds the narrowest copper the current must pass between the
  source and sink pads, through tracks, filled pours and parallel copper, with the layers joined
  at vias, plated holes and plane islands (the BC_Player_v2 `tools/current_check.py` bottleneck
  mode: binary search on r, erode each layer's copper by r, add back pads and vias plus a 0.6 mm
  spread zone, union-find across vias, bottleneck = 2r), and where it is. It compares it with the
  IPC-2221 width for the amps (outer/inner, `deltaT` 10 C, `copperOz` outer 1 / inner 0.5), and
  lists the via group at every layer change with its capacity ("2x = 3.0 A"; parallel groups
  add up as a max flow). Flags: `narrow` (under width for more than `maxNeckMm`, default 1 mm, so
  a neck at a fine-pitch pin is reported as `shortNeck`, not flagged), `via`, `noPath`,
  `badPads`. Paths come from `paths`, a `power_paths.yaml` / `.yml` / `.json` next to the board,
  or are inferred per board (each part's `power_out` pins feed the other parts' `power_in` pins
  on the net; pin types from the pads or the schematic; `amps` per net, else `defaultAmps`).
  The zones of the checked nets are refilled in memory and the old fills put back. Read-only,
  summary-first (flagged paths first, each with a one-line hint).
- **`add_parallel_vias`** (wishlist): at each layer change on a current path whose via group
  carries too little, adds vias of the net class's size (e.g. PWR_HI 0.8/0.4, from the project's
  net classes, not hard-coded) near the group, with a class-width stub from an existing via on
  both layers. Each via and stub keeps net-class clearance to other-net copper on every layer
  and to other power nets' pours, hole-to-hole spacing, edge clearance and via keepouts, and
  never lands in an SMD pad. When there is no room the reply says so ("needs N more vias, there
  is room for M; consider re-placing"). `dryRun` plans only.
- **`power_corridors`** (wishlist): one zone per net and outer layer, the net's routed
  centrelines buffered to the IPC-2221 width for its current (or `widths`), named
  `PWR_<net>_<layer>_<i>`, priority above every other zone on the layer (distinct per net),
  minWidth 0.2, solid pad connection; the fill widens the copper wherever clearance allows.
  Rebuilding replaces the net's corridors. `remove: true` (with `region`) deletes the corridors
  touching a window: every rip-and-reroute must remove them first (spec A9: stale corridors made
  every router fail in that window). For other tools: `suspend_corridors(board, region)` /
  `rebuild_corridors(board, record)` in `commands/power_finishing.py`.
- **`power_finish`**: parallel vias, corridors, refill, DRC and current check as one
  keep-if-not-worse step. DRC runs with kicad-cli (zones refilled) on a staged copy of the
  in-memory board before and after; the change is kept only if the unconnected items and the
  DRC errors did not rise, else everything is reverted. A flag that remains is reported as a
  placement problem with a hint. On the lab's P4V3d_PIPE_FINAL it added the third VBUS_MAIN
  via the lab left open (3.0 A -> 4.5 A for 3.25 A) with opens and DRC unchanged, in 93 s.
  Long-running: `async: true`.
- **`place_power_stage` (MCP upgrade spec 4.1, wishlist `place_power_stage`, routability lab E9).**
  Parameters: `{ic, refs?, topology?, weights?, termWeights?, region?}`,
  `{iterations?, restarts?, seed?, maxSeconds?, async?, dryRun?}`. Orders a switching converter's
  parts around its IC by simulated annealing over the movable parts' positions and rotations, as the
  lab's `tools/power_stage.py` did for the BQ25890 charger. Objective: per-net minimum spanning
  trees over the IC's pins and the stage pads, weighted by current (by net role from pin names, else
  net names: SW 6, PMID or the hot input 5, SYS/VOUT 3, BOOT/REGN 2; `weights` overrides per net or
  per role), + crossings x 6 (also against the IC's other pins' connections), + each cap's GND
  return to the IC ground, + a small displacement term, plus the spec's additions: the hot-loop area
  (buck: input cap -> IC -> GND; boost: output cap; charger: PMID cap), via room beside the caps'
  GND pads, and the datasheet rules of the TPS61089 audit as soft terms (inductor edge to edge with
  the SW pins on their side, power caps inside the loop, bootstrap cap beside BOOT/SW,
  FB/compensation on the quiet side, decaps at their pin, no part in front of another pin's escape).
  Hard constraint: courtyards clear every other courtyard and footprint keep-out on that side,
  inside the region and the board outline. `topology` (`boost`/`buck`/`charger`) is inferred when
  omitted; `refs` defaults to the passives on the IC's switching, power, bootstrap, regulator and
  feedback nets that the IC owns (support parts of other ICs are skipped, by the
  `place_supporting_parts` ownership rules). Deterministic for a `seed`; `maxSeconds` (default 60)
  bounds it and `async: true` runs it as a job (`job_apply` moves the parts). The reply gives
  before/after terms (crossings, weighted length, hot-loop area, rules), the moves and any remaining
  courtyard overlaps; nothing moves unless the cost improves. On a copy of the lab's `V2_ROUTED`
  board with the lab's configuration (U101; L101, C103-C106) it reproduces the lab's starting point
  exactly (crossings 6, weighted length 177.75 mm) and ends at crossings 0, 158.3 mm in 27 s (lab
  prototype: 0, 170.5 mm); with the default objective, 6 -> 0 crossings and the PMID hot loop 7.15
  -> 1.2 mm2 in 10 s. On the TPS61089 boost U103 it finds 10 -> 0 crossings.
- **`plan_pin_swaps` (spec 4.2, lab E3).** Parameters: `{ref, groups: [{pins?, netPrefix?}]}`,
  `{apply?, writeBack?, syncBoard?, firmwareMap?: {path, format?}}`. Planar remap of swappable IC
  outputs (an LED driver's CS/SW lines, GPIO banks, connector pins): a Hungarian assignment (own
  Kuhn-Munkres, no scipy) on geodesic distances from each pin's escape point to the nearest pad of
  each net, on a grid around courtyards, the IC itself, keep-outs and the board edge. The reply
  lists the pins that change net, crossings before/after (within the groups and against the IC's
  other pins) and the geodesic length. With `apply: true` it swaps the net labels on the IC's pins
  in the schematic (each pin's own label, on the pin or at the end of its stub, found the way
  `batch_connect {replace: true}` finds it; only the label texts change), checks the result through
  KiCad's netlist (kicad-cli), optionally updates the board (`syncBoard: true`) and writes the
  firmware map (`led_map.h` C header, JSON or CSV: logical index -> physical pin, with the channel
  number from the pin name). Pins wired straight to another part or sharing a label are reported and
  nothing is written. On the lab board's U901 (LED_CS + LED_SW, 27 pins) it plans 19 swaps,
  straight-line crossings 60 -> 37, in 4 s.
- **`suggest_orientation {ref, rotations?, group?, marginQuarterTurns?}` (spec 4.2 / methodology
  A4, lab E2b).** Read-only: scores an IC's rotations by wrap travel (the lab's `congestion.py`
  score; how far each used pin's load lies behind its escape direction, in quarter turns), with
  fan-out crossings and length, and recommends keeping the current rotation unless another one saves
  clearly more wrap travel; `applyWith` holds ready `transform_group` params. The LDS
  escape-feasibility score is deliberately not used (section 7: it picked the wrong rotation). On
  U901 it ranks the rotations current < +90 < +270 < +180, the order the lab routed them in (8.2 /
  11.0 / 19.3 / 20.0 opens).
- `add_mounting_holes {positions, footprint | template | diameter, ...}` (BC_Player wishlist
  "v2 placement stage", spec section 6; also `refPrefix`, `startNumber`, `rotation`, `side`,
  `net`, `locked`, `dryRun`): places mounting holes at a list of positions as copies of one
  template: a library footprint (`MountingHole:MountingHole_3.2mm_M3_Pad_Via`), a footprint
  already on the board (`template: "H1"`) or a plain NPTH/PTH hole. Every copy gets fresh
  UUIDs for the footprint and each pad, field, drawing and zone; copies made with
  `FOOTPRINT(template)` shared one UUID, so DRC named the wrong hole (H26 instead of H21).
  The reply checks the new UUIDs against the board (`uuidsUnique`). References are numbered
  from the first free `H<n>`; the copies carry no symbol link, so `sync_schematic_to_board`
  keeps them as board-only. `dryRun` lists the refs.
- `run_parallel {boardPath?, jobs, workers?, threadsPerWorker?, keepOutputs?, rankBy?}` with
  `apply?`, `applyRegion?`, `async?`, `detail?`, `limit?` (upgrade spec 3.7, wishlist "parallel
  job workers"): a server-side worker pool. A job is
  `{label, program?, commands?, timeout?, stopOnError?, applyRegion?}`. Each job runs in its
  own hidden backend process (`python/pool_worker.py`, hosting
  `KiCADInterface().handle_command()` like the lab's `lab_host.py`) on a private copy of
  the board and project files (`.kicad_pcb` with unsaved in-memory edits, `.kicad_pro`,
  `.kicad_dru`, `.kicad_prl`, `.kicad_mcp.json`, lib tables with `${KIPRJMOD}` resolved,
  schematics), so N experiments cost one run of wall clock: try four orderings of
  `route_nets`, finish the two best global routes, route completion windows side by side. A
  job is a Code Mode program (its `result = {...}` becomes the job's metrics, what it prints is
  returned) and/or a list of commands run one at a time. The reply is one compact row per job
  (state `succeeded` / `failed` / `crashed` / `timeout` / `cancelled`, metrics, output tail,
  seconds, error); `rankBy` orders them and names the `best`. `apply` writes a job's board
  into the open board after a safety snapshot: a label, `'best'`, or a list of labels merged in
  order; without a region the board file is replaced and reloaded, with the job's (or the
  call's) `applyRegion` only the routing inside it is merged (`merge_routes`). `async: true`
  runs it as a background job (`job_status` shows per-worker progress;
  `job_apply {jobId, label?}` applies, refusing when the board changed since the run started
  unless `importAnyway`). A crashed or wedged worker is killed together with every process it
  started (Windows job object / POSIX session) and reported; nothing is left running and no window
  opens. Pool size defaults to cores / 4 (`KICAD_MCP_POOL_WORKERS`), each worker gets cores /
  workers threads (`KICAD_MCP_POOL_THREADS`; Freerouting inside a job uses that share).
  Readonly and manufacturing modes hide it; a job cannot start a nested pool. In Code Mode:
  `kicad.run_parallel(jobs=[...])`. The Python API (`utils/worker_pool.py`: `WorkerPool`,
  `PoolJob`, `PoolResult`, `apply_result`, `rank_results`) is there for other tools to reuse.
- `check_3d_alignment {refs?, tolerance?, zTolerance?}` (MCP_ISSUES #53, wishlist): checks that
  placed 3D models sit where the part is. For each footprint whose model is a STEP file, the
  model's bounds are computed in KiCad's own model transform (offset, rotation, scale; checked
  against `kicad-cli pcb export glb` to 0.05 mm) from the STEP's B-rep vertices and arcs, with
  no OCCT and no kicad-cli run. A model `floats` / `sinks` when its seat (the lowest point
  over an SMD pad, else the lowest point that is not a pin or peg standing in a hole) is more
  than `zTolerance` (0.25 mm) off the board top, with `z.suggestedOffsetZ`; it is
  `outsideCourtyard` when its XY bounds leave the courtyard by more than `tolerance`
  (0.5 mm), with the sides and a `centreOffset`. VRML-only and missing models are listed as
  unchecked. Read-only, summary first. 525 footprints of BC_Player v2 take about 11 s.
- `localize_footprint {libId, toLibrary, lcsc?, newName?}` (wishlist): copies a stock
  footprint whose STEP KiCad 10 does not ship into a project library (registered in the
  project fp-lib-table when new), attaches the LCSC part's EasyEDA model with
  `attach_lcsc_models` (pad-matched, recentred, seated; the dead stock model reference is
  replaced), repoints every board footprint using it (lib id and 3D model; the board file is
  edited and the loaded board reloaded, refused while it has unsaved edits) and the Footprint
  field of every placed schematic symbol in every sheet (not the `lib_symbols` cache). The
  LCSC number comes from `lcsc`, a board footprint or a schematic symbol. `dryRun` reports the
  plan. `check_3d_models` names it in `missing[].fix` for stock footprints.
- **`set_schematic_paper`: sheet paper size** (upstream mixelpixx #588). New schematics were
  always A4 and no tool could change it, so a design that outgrew the sheet ran off the page.
  Sets size (A5-A0, A-E, USLetter, USLegal, USLedger, any case) and orientation on an existing
  sheet, rewriting only the root `(paper ...)` token (atomic write, the file's newline style
  kept); an unknown size is an error that lists the valid ones and leaves the file unchanged.
  `create_project` and `create_schematic` take the same `paper` and `portrait` options, checked
  before any file is written. The paper sizes now live in one table
  (`commands/schematic_paper.py`), so `check_schematic_legibility` frames USLetter, USLegal and
  USLedger sheets at their own size instead of A4. In Code Mode:
  `kicad.set_schematic_paper(schematicPath=..., paper="A3")`.
- **`uninstall_gui_driver`: remove the deployed GUI-driver helper** (upstream #412). The mirror
  of `install_gui_driver`: deletes
  `<kicad-data>/<ver>/3rdparty/plugins/com_github_rossvonfange_kicad-gui-driver/` for every
  KiCad version where `install_gui_driver` deployed it (only directories carrying its
  `HELPER_VERSION` marker; a copy installed through KiCad's plugin manager is reported under
  `skipped`), clears read-only bits a read-only checkout deployed, and leaves other plugins
  alone. A helper already loaded in a running KiCad keeps running until restart.
- `restart_worker {reopen?, force?}` (MCP_ISSUES #45, BC_Player wishlist): restarts the Python
  KiCad worker from the TypeScript side, so it works when the worker is wedged on a command,
  broken (corrupted SWIG state) or down after the automatic crash-loop budget ran out. It
  re-opens the board the worker held from disk (`reopen`, default true; the worker reports its
  board on every change, including a program's `kicad.open_project`), and says whether
  in-memory edits were lost (`unsavedChanges`). It refuses, naming them, while worker jobs
  (autoroute async, background calls, a finished job not yet applied) or a running call would be
  lost; `force: true` restarts anyway. A manual restart does not count against the crash-loop
  budget and clears it, so automatic restarts work again afterwards. Always listed: code layout,
  toolbox mode and readonly mode.
- `remove_items {uuids, kinds?, includeLocked?, allowMissing?, dryRun?, detail?, limit?}`
  (MCP_ISSUES #45, wishlist): deletes tracks, arcs, vias, zones (rule areas included), drawings
  and footprints by uuid or a unique prefix of 4+ characters, through `BOARD.Delete`, so later
  SWIG calls keep working. All or nothing unless `allowMissing`; ambiguous prefixes are never
  guessed. Summary-first reply: removed counts by kind, then `notFound`, `ambiguous`,
  `tooShort`, `wrongKind`, `skippedLocked` with counts. In Code Mode:
  `kicad.remove_items(uuids=[...])`.
- **`via_in_pad`: read-only audit of vias inside SMD pads (MCP_ISSUES #48).** DRC passes a
  same-net via in a pad silently; BC_Player had 93 touching an SMD pad, 72 with the whole drill
  inside a 0402/0603/SOIC pad, left by Freerouting, fan-out and rip-up passes. Each via is
  classified against the SMD (and edge-connector) pads on its layers: `drillInside` (the whole
  drill inside the pad copper) or `touching` (the via's copper overlaps the pad), same-net or
  other-net (an other-net via in a pad is a short DRC already reports; it is listed, never
  "fixed"). Exposed/thermal pads are skipped unless `includeExposedPads`: KiCad's heatsink pad
  property, a pad named `EP`/`PAD`/`TAB`/`THERMAL`..., or a footprint's pad at least 4x its
  median pad area and half its largest (QFN exposed pad, SOT-223/DPAK tab; two-pad parts never
  qualify). `refs`, `nets` and `region` (either rectangle spelling) filter; the reply is counts
  by class, by footprint and by net, then the first `limit` vias with uuid prefix, `REF.PAD`,
  net and position. One shared detector (`python/utils/via_in_pad.py`) feeds every report below.
- **`fix_via_in_pad`: move same-net vias out of SMD pads (MCP_ISSUES #48, wishlist
  `fix_via_in_pad {refs?, nets?, dryRun}`).** One transaction per via, as the BC_Player
  `tools/fix_via_in_pad.py` script did: the via is taken off the board (kept alive, so a restored
  via keeps its UUID); if the pad stays connected the via was redundant and stays removed; if
  removing it splits the net into more than one extra island it goes straight back; otherwise
  the pad is reconnected with a stub and a via beside it into the plane (`drop_plane_vias`) when
  the net has a zone on another copper layer, else (or when no spot is found) with
  `route_connection {from: pad, keepIf: 'fewerUnconnected'}`, accepted within `maxRouteMm`
  (default 3) and `maxRouteVias` (default 1). When neither reconnects the pad, or the net ends
  up with more unconnected connections than before, everything written is deleted and the via
  restored. After a fix, the net's stubs left dangling within 5 mm of the old via (the track
  that came down to it on the other layer) are trimmed with `cleanup_dangling`'s
  connectivity-checked logic (`trimStubs: false` keeps them). `drillInside` vias by default
  (`includeTouching` for the rest); other-net vias, exposed pads, `keepLocked` and `skipNets`
  are skipped with a reason. `dryRun` reports the plan per via; `maxSeconds` per route search,
  `maxTotalSeconds` (default 540) for the call, `layersAllowed`, `maxDistanceMm`. Reports
  fixed (by method: removed / planeVia / route) / restored / skipped per via with reasons,
  summary first. Zones are not refilled: run `refill_zones` and `run_drc` afterwards.
- `import_lcsc_symbol {lcsc, library?, projectPath?}` (MCP_WISHLIST 2026-11-28 audit): writes an
  LCSC part's EasyEDA schematic symbol into a project `.kicad_sym` (default
  `<project>/LCSC.kicad_sym`, registered in the project's `sym-lib-table` like
  `import_lcsc_footprint` registers its `.pretty`). Pins keep EasyEDA's numbers, names, electrical
  types (undefined becomes passive), sides and lengths, shifted onto a 100 mil grid; the body is
  EasyEDA's rectangle, or a box around the pins and EasyEDA's drawing. Properties: Reference
  (EasyEDA's prefix mapped to KiCad's, e.g. USBC/CN to J, or `reference`), Value (part
  number), Footprint (the footprint
  `import_lcsc_footprint` wrote for the same LCSC number, found by its `LCSC` property, or
  `footprint`), Datasheet (LCSC page), Description and LCSC. Multi-unit EasyEDA symbols
  (`subparts`) become one KiCad unit each; a unit without shapes is refused. Pin numbers follow the
  footprint importer's default pad renaming (stacked `A1`/`B12` pins for a combined `A1B12` pin,
  one `MP`/`SH` pin for the mounting pins), so symbol and footprint agree; `renamePins: false`
  keeps EasyEDA's numbers. Same cache, rate limiting and list form as `import_lcsc_footprint`. New
  libraries get the project's format (KiCad 10 header and fields for a KiCad 10 project). Replaces
  parsing the cached EasyEDA JSON by hand for a pinout (GS2022CW-G).
- `check_3d_models` (read-only): audits the 3D models of the board's footprints (the loaded board
  by default, or `boardPath`/`projectPath`). Per footprint: no model, a model that resolves to a
  file the way KiCad resolves it (`${KICAD10_3DMODEL_DIR}` and the older `KICADn_3DMODEL_DIR` /
  `KISYS3DMOD` to KiCad's `3dmodels` folder, `${KIPRJMOD}`, `kicad_common.json` path variables,
  environment variables, project-relative paths; a missing `.wrl` with a `.step` of the same name
  counts), a missing model file, or an undefined variable. Summary first, grouped by model
  (`missing`, `noModel`), `detail: "full"` for every footprint. Catches the KiCad 10 stock
  footprints that reference STEP files the stock library does not ship
  (`Jack_3.5mm_PJ320D_Horizontal`, `USB_C_Receptacle_HRO_TYPE-C-31-M-12`).
- `attach_lcsc_models`: fetches the EasyEDA STEP model of a footprint's LCSC part and places it by
  matching the EasyEDA land pattern's pads to the KiCad footprint's pads by number (rotation in 90
  degree steps plus offset; the numbers break symmetric outlines such as a 2x8 header). A poor fit,
  too few common pad numbers or an ambiguous fit is reported instead of guessed. Library mode
  (`footprintPath`: a `.kicad_mod` or a `.pretty` folder) writes the model into the footprint
  files; board mode (`boardPath` + `refs`) computes offset/rotation for placed footprints without
  editing the board. `onlyMissing` (default true), `replaceExisting`, `tolerance`, `dryRun`,
  `modelDir`. Reuses the importer's cache, STEP download and rate limiting.
- `decap_coverage`: read-only audit per IC supply pin (pin type `power_in` from the board pads or
  the project's schematic, else a VCC/VDD/VIN/AVDD/VBAT-like pin name, else a power-like net
  name): the nearest capacitor on the same net and its distance, worst first, pins with no cap on
  their net first, `uncoveredByIc` counts, `onlyUncovered`, `limit`. `capNearerTo` names another
  IC whose supply pin is nearer that cap, so an IC whose only cap sits in another IC's cluster
  (BC_Player: C809 for U804, 46 mm away) is listed; `check_support_proximity` (per cap) did not
  flag it.
- `restore_region {fromBoard, region}`: put a region back the way a reference board copy has it in
  one step (the `move_components` + `merge_routes` repair after a resize): footprints whose
  position in `fromBoard` lies inside the region move back to their position, rotation and side
  there (collision feedback as `move_components`), then the region's copper is replaced from
  `fromBoard` through `merge_routes` (UUIDs kept). `refs`, `moveParts`, `mergeRouting`,
  `includeLocked`, the `merge_routes` filters, `dryRun`; reports moved parts, parts already in
  place, removed/added copper by kind and track ends the moves left outside the region. A failed
  merge undoes the moves.
- **`dedupe_tracks`: merge the track debris a Freerouting import leaves.** Exact duplicate
  and overlapping collinear fragments of one net on one layer (three identical 0.075 mm
  segments with widths 0.1874/0.125/0.15 plus a chain of 0.03-0.1 mm pieces) become the
  fewest segments covering the same path, and duplicate vias are dropped. A merged chain keeps
  a segment end wherever another track end or a via joins it; arcs are left alone; a merged
  segment stays locked if any fragment was. Width rule (`width`): `widest` (default) takes the
  widest of the replaced fragments' widths and the net-class width (each at least the board's
  minimum track width) that keeps per-pair clearance to other-net copper, else the narrowest
  (listed as `clearanceLimited`); or `netclass`, or a width in mm. `nets`, `region`, `dryRun`,
  summary-first reply. It now also runs after `import_ses`, `autoroute` and an autoroute
  `job_apply` (`dedupeTracks: false` skips it); the reply carries `dedupeTracks` counts.
- **`widen_tracks {nets, targetWidth, minWidth}`: widen segments wherever clearance allows.**
  Each other-net pad, track and via near a segment gets the clearance required for that pair:
  net classes from the `.kicad_pro`, `.kicad_dru` clearance rules whose condition matches the
  pair (`NetName`, `NetClass`, `hasNetclass()`, `Type`, `Layer`, wildcards; a term it cannot
  evaluate counts as matching), and KiCad's own per-item clearance, plus hole and board-edge
  clearance and track keepouts. One clearance for every class is what caused PWR_HI
  clearance errors. Reports widened / limited (with `limitedBy`) / skipped (alreadyWide,
  blocked, belowMinWidth, locked, arc) counts; `layers`, `region`, `includeLocked`, `stepMm`,
  `dryRun`.
- **`detour_report`: routed length against the pad MST per net, worst first.** BT_RTS routed
  72 mm for 10 mm of pad distance shows as ratio 7.2. Plane nets (with a zone) are skipped
  unless `includeZoneNets`; counts, a ratio histogram, `ratioThreshold`, `limit`. Read-only.
- **`fix_duplicate_uuids`: fresh UUIDs for items that share one.** A footprint cloned with
  `FOOTPRINT(src)` keeps the source's UUIDs for itself and its pads and graphics (23 mounting
  holes shared six UUIDs), so DRC messages named the wrong hole. The first holder keeps its
  UUID; `dryRun`.
- `kicad_search`: find KiCad operations by words (`query`) or name (`names`) and
  get them as Python signatures; `detail: "full"` documents every parameter, no
  arguments gives the categories and a short guide. New worker commands are
  picked up automatically.
- `kicad_execute`: run a short Python program in the KiCad worker that calls
  operations as `kicad.<name>(**params)` (validated against the operation's
  schema, with the signature in every validation error), uses the live
  `board`/`pcbnew`, and returns what it prints and its `result`, plus images
  from view operations. Board changes are saved once per program (and before
  DRC, exports, renders and reloads); `timeoutSec`, `save`, `maxResultChars`,
  `maxImages`. Write mode only. See docs/CODE_MODE.md.
- `route_nets {nets, iterations, patience, maxSeconds, async}`: negotiated-congestion (PathFinder)
  rip-up and reroute of a set of nets on the A* grid. Existing copper is a hard obstacle, the other
  nets' new routes are a soft present-congestion cost (growing x2 per iteration) plus a history
  cost on cells that keep colliding; every iteration reroutes every net, so later nets push earlier
  ones. Stops on convergence, `patience` iterations without improvement, `iterations` or
  `maxSeconds`. The best iteration is re-checked exactly against the live board and written; nets
  that still collide are reported, not written. `async: true` runs the search as a Python job
  (`job_status`, then `job_apply` writes and saves). Summary-first reply (per-iteration and
  per-net rows, limited by `limit`).
- `route_diff_pair` (`positiveNet`, `negativeNet`, optional `from: {positive, negative}`, `to`,
  `width`, `gap`, `targetImpedance`, `layer`, `allowCrossingVia`): routes a differential pair as one coupled object
  (one A* centreline with the pair's width, P/N offset at +-(gap+width)/2, A* fan-in/out legs, the
  gap as the P-to-N clearance in the exact check, all-or-nothing write). Reports both lengths, the
  skew, the coupled fraction and the estimated impedance. Retries on a 0.05 mm grid when the
  default grid cannot escape connector pins.
- `transform_group`: rotate/move a group of footprints (refs or region) as one body about its centroid, a footprint (`ref:U1`) or a point, carrying the tracks/vias that only connect inside the group and dragging track ends on group pads; reports new courtyard overlaps, parts pushed off the board, new copper clearance hits, zones to refill and a support-proximity audit. `dryRun` and `rejectOnCollision` restore everything exactly.
- `place_supporting_parts`: place decoupling, charge-pump (flying) and IC-private support parts next to the IC pin they serve (one decap per power pin, round-robin), spiral search with courtyard (and optional other-net copper) collision checks, all four rotations, optional zone polygon and side; ends with a support-proximity audit.
- `resolve_overlaps`: move the smaller movable part of each courtyard overlap to the nearest free spot within `maxMoveMm` (both courtyard layers, locked/fixed parts stay, support parts keep their proximity limit, parts never pushed farther off the board, `avoidCopper`); ends with a support-proximity audit.
- `check_support_proximity`: list (part, IC, net, pin, distance) of decoupling / flying caps (and optionally IC-private R/L/C) farther than `maxDecapDistanceMm` from their IC pin, worst first, with counts per IC.
- `find_free_space`: nearest W x H spot clear of courtyards by a clearance inside a zone or the board outline, near a point or footprint (raster search, fast on 400-part boards).
- `footprint_orientation`: which way a connector's mouth / switch actuator / jack opening faces now and at rotation 0 (PCB-edge marker or F.Fab body extension past the signal pads), with the distance to the board edge in that direction.
- `check_mechanical`: edge-distance rules, `mustFace` rules and intentional overhangs (`allowOverhang`), stored in `<project>.kicad_mcp.json` (`mechanical`); unexpected overhangs are violations, and the placement tools honour the allowed ones.
- `add_drc_exclusion` / `list_drc_exclusions`: justified DRC exclusions in KiCad's own `.kicad_pro` `drc_exclusions` (reason = KiCad exclusion comment), with the marker key computed (courtyard / shape collision points) and verified by a second kicad-cli DRC run; mirrored in `drcExclusions`; `verify` finds stale entries. `fab_package` now lists them as `acceptedExclusions`.
- `panelize`: panel builder for mixed designs: several board files placed with rotation, colliding nets prefixed, outlines + rails united with mouse-bite tabs into one Edge.Cuts contour, NPTH mouse-bite holes, fiducials and tooling holes, net classes and `.kicad_dru` rules merged; warns about parts overhanging the other board.
- `find_panel_tabs`: spans along a seam where a tab fits (both edges present, clear of courtyards and of copper within the mouse-bite hole clearance on both sides), suggested tab centres and the blocking items; on the loaded board, a panel file or boards merged in memory.
- **`drop_plane_vias`: close leftover plane-net gaps with a stub and a via.** For each pad
  or track end (`items`: `REF.PAD`, uuids or 8-character uuid prefixes, and/or `fromDrc`:
  the DRC's unconnected items of the given `nets`) it searches a spiral of via spots within
  `maxDistanceMm` (default 2): net-class clearance to other-net copper on every layer,
  hole-to-hole spacing to every drill, no via-in-pad on any SMD pad, outside via-forbidding
  rule areas, and inside a filled zone of the same net on another layer. Then it adds the
  via and a straight stub on the item's own layer (B.Cu for a flipped part). Items whose
  copper already reaches a same-net zone on another layer are skipped instead of getting a
  redundant via. The reply lists closed and unclosed items, with the main reason each
  unclosed one failed. Ported from the BC_Player `drop_vias.py` script.
- **`merge_close_vias`: collapse same-net via pairs that violate hole-to-hole spacing.** It
  keeps the locked (else the better-connected) via, moves the other via's track ends onto
  it and deletes it; pairs with both vias locked, an arc on the dropped via, or a kept via
  that does not span the moved tracks' layers are skipped and listed.
- **`merge_routes`: bring the routing of a region back from a routed board copy, keeping
  UUIDs.** Tracks, arcs and vias (and with `includeZones`, copper zones wholly inside the
  region) replace what the region holds, re-netted by name. Identical copper that stays is
  not duplicated, nets missing from the board are skipped and listed, a UUID already in use
  gets a fresh one (`uuidConflicts`), and footprints placed differently in the source are
  reported. A text merge used to drop the UUIDs and break every uuid-based follow-up.
- **`escape_audit`: can each power/GND pin of a fine-pitch part still get out?** Read-only.
  A pin escapes when it is already connected (track, via or pour), when a corridor runs
  outward along the pad axis, when a corridor under the body ends in a legal via spot, or
  when an adjacent same-net pin has one of these. Boxed pins are reported with the nets
  and items that block them (`U103.6 boxed by BST_EN, BST_SW`: R113 and the BST_EN track,
  the case that cut the +5V rail off on BC_Player).
- **`check_decap_orientation`: flag decoupling caps fitted the wrong way round.** Read-only.
  For each pair of adjacent IC pins (one on a supply or ground net) that a nearby 2-pin cap
  connects, it flags caps lying along the pin row with their pads swapped relative to the
  pins, so each pin's link has to cross the other pin's exit (the C203 case). Fix: rotate
  the cap by 180 degrees.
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
- **`assign_lcsc`: JLC part numbers for the generic parts of a schematic.**
  Picks parts from the local JLC catalog for resistors, MLCCs, chip
  inductors, ferrite beads, indicator LEDs, and diodes given by part number
  (`SS14`) or zener voltage (`5V1`). The value comes from the Value field
  (`4k7`, `100n`, `10uF 25V`, `600R@100MHz 2A`), the package from the
  footprint name. A capacitor's voltage rating comes from the nets it
  connects (`+3V3`, `+12V_IN`, `VBUS`; `netVoltages` overrides), times
  `voltageDerating` (default 1.5), at least `minCapVoltage` (default 10 V).
  C0G/NP0 is forced at or below `c0gBelowPf` (default 1 nF) and on
  `audioNets` signal nets. `strategy` is `basic-first` (default),
  `preferred` or `cheapest` (price plus the extended loading fee). Parts with
  the same requirement share one LCSC number. `dryRun` defaults to true;
  with `dryRun: false` the LCSC field is written to every sheet at once
  through `apply_property_map`. The reply gives counts by library type and
  category, the estimated loading fee, the first assignments, and each
  unresolved part with its reason and the closest catalog part.
  - On BC_Player (287 generic parts) it matched the hand-made
    `lcsc_map.json` on 267 of 282 parts. The rest differ by design: 2.2 nF
    caps (C0G only at 1 nF and below by default; `c0gBelowPf: 4700` matches
    them), and `600R@100MHz` ferrites, where it matches the 600 ohm value
    instead of a 120 ohm Basic part.
- **`suggest_divider`: resistor pairs for a divider.** Takes a `ratio`,
  `vout` + `vref` (regulator feedback) or `vin` + `vout` (sense divider).
  Pairs come from the catalog's Basic resistors in one package (default
  0402) or from an E6/E12/E24/E96 series, and are ranked by ratio error.
  Each pair lists its error, the worst-case output range at the given
  tolerance, the divider current and the LCSC numbers. It reproduces the
  five BC_Player dividers (47k/15k, 100k/22k, 10k/12k, 33k/12k, 2:1) as the
  first suggestion.
- **`import_lcsc_footprint`: EasyEDA land patterns as KiCad footprints.**
  Converts rect, oval, round and polygon pads (polygon pads become KiCad
  custom pads), top and bottom SMD pads, plated and non-plated holes, slots,
  pad rotation, silkscreen/fab/document lines, circles, arcs and regions. It
  adds a courtyard and, with `model3d`, a STEP model. EasyEDA's repeated pad
  numbers (`1`, and `1` with a trailing backtick) become one KiCad pad number. The footprint goes into
  `<project>/LCSC.pretty` (or `library`), and the library is registered in
  the project's fp-lib-table. Requests use a plain `kicad-mcp` user agent,
  because browser and Python-urllib agents get HTTP 403. Answers are cached
  in `cache/easyeda`. After 6 requests a minute, later requests wait, and a
  403 pauses requests for 2 minutes. Each footprint names the JLCEDA/EasyEDA
  library as its source.
- **`datasheet_find` / `datasheet_page`: read datasheets without mangled
  tables.** `datasheet_find {pdf, text}` returns the pages with a snippet
  each (matches may span line breaks; `regex` optional).
  `datasheet_page {pdf, page, dpi?, crop?}` returns the page as an MCP image,
  rendered with PyMuPDF (already a dependency), so multi-column pin tables
  stay readable. `crop` takes page fractions; `outputPath` saves the image
  to a file. `pdf` can be a path, a URL (downloaded once into
  `cache/datasheets`) or an LCSC number.

- **`create_footprint_from_image`** converts a PNG or JPEG logo into a reusable
  silkscreen footprint with a specified width in millimetres. It preserves
  holes and excludes the logo from the BOM and position files (#230).

### New Features

- **`set_board_origin` and `get_board_origin`** now use IPC on the board open
  in KiCad. Save the board to persist changes. For offline boards, both tools
  use the `.kicad_pcb` setup section directly instead of loading it with pcbnew.

- **`route_connection {ripupRadius, ripupLocked: true}`** also rips locked other-net copper
  (never plane-net copper) for a pin boxed in by an earlier routing tier; ripped nets are
  re-routed at their original width and re-locked (MCP_ISSUES #98).
- **`route_nets` pays the pin-escape corridor cost** of other nets' unrouted pins (as
  route_connection does, `avoidPinEscapes`, default true), and both routers take
  `escapeReachMm` so the corridor reaches that far past the pad end; power tiers should use
  1-1.5 mm. On the BC v3gg power tier: 27 newly boxed signal pins without, 9 with, at +24 % run
  time (MCP_ISSUES #101).
- **`route_nets {writePartial}`** writes the clean connections of a net whose other connections
  collide and reports it partial with `rejectedConnections`, instead of dropping the whole net
  (MCP_ISSUES #116).
- **`complete_opens` stops a stalled Freerouting window** after `stallSeconds` (default 150)
  without a better pass, and leaves plane nets (a zone on an inner layer) out of window
  autoroutes unless `planeNetsInAutoroute` (MCP_ISSUES #93, #94): windows took 841-847 s each
  with the score unchanged after pass 1.
- **Power corridors leave bare-pin escapes free**: every corridor polygon is cut by the escape
  capsules of other nets' unrouted pads (MCP_ISSUES #103).
- **`kicad_execute {file, args}` (TOKEN_AUDIT T1)**: runs a `.py` program from disk (a
  relative path is also tried next to the loaded board); the program sees `args` and
  `__file__`. `code` is now optional; exactly one of them is required.
- **`kicad.report(name, data, summary)` (T2)**: writes `<project>/.mcp-reports/<name>.json`
  under a fixed name and returns `{summary, path}`.
- **Check envelope (MCP_ISSUES #78)**: inside a program every check reply carries `check`,
  with `ok`, `errors`, `warnings` and `top` (ref, text, x, y), made by per-tool adapters
  (`python/utils/check_envelope.py`). DRC gives errors by type, opens and warnings as one
  number. `kicad.check(name)` returns only the envelope.
- **`kicad.gates([...])` (T3)**: runs several checks (aliases `drc`, `erc`, `courtyard`,
  `placement`, `mechanical`, `decap`, `route`, `escapes`, `current`, `vias`, `connectivity`)
  and gives one PASS/FAIL line each with the error count by type and the worst item.
- **`kicad_search {names, detail: "shape"}` (T9)**: the reply shape of an operation, learned
  from its replies inside programs (persisted in `~/.kicad-mcp/reply_shapes.json`) and the
  documented `Returns {...}`.
- **`kicad_search {since}`**: changelog entries newer than a version or a date, one line each,
  from `python/schemas/changelog_index.json`, which `npm run build` generates
  (`scripts/generate-changelog-index.mjs`). `query: "guide"` gives the rest of the guide.
- `detail: "full"` folds the common parameters (`async`, `notifyFile`, `limit`, `detail`,
  `allowStale`, `saveFirst`) into one `common:` line.
- `board_stackup` is an alias of `get_stackup` in Code Mode (MCP_ISSUES #138).
- **Rules visible (MCP_ISSUES #86, T8)**: `open_board` replies with a `rules` line (board, min
  track/via/drill/clearance, class count, `.kicad_dru` rule count and hash, source project) and
  warns in capitals when the board has no `.kicad_pro` (KiCad defaults) or its rules differ
  from the project the session was on. Worker jobs log the same line first and keep it as
  `rules` in `job_status`.
- One exact courtyard / body / pad model (`utils/part_geometry.py`), used by `move_components`, `check_courtyard_overlaps`, `check_placement_clearance`, `find_free_space` and `place_power_stage`:
  - courtyard polygons per side as KiCad's DRC sees them (no line width), F.Fab/B.Fab bodies, and exact pad copper per layer;
  - read from the board in memory; touching is not an overlap;
  - through-hole pins are the obstacle on the other side. (MCP_ISSUES #91, #124, #134, #63)
- `check_courtyard_overlaps` / `check_placement_clearance`:
  - `refs` now reports only those parts but keeps every part as an obstacle; `onlyAmong` restores the old filter (MCP_ISSUES #92);
  - `check_placement_clearance` names the outline it used for body overlaps (`outlines`) and checks pad clearance on exact pad copper between different nets.
- `move_components` and `find_free_space` take `avoidCopper` / `copperClearanceMm`: pads are kept clear of other-net tracks, vias and pads (a pad on another net's track is a short). (MCP_ISSUES #96)
- `find_free_space` exact mode: `ref` (a footprint's own courtyard and pads at each rotation), `keepouts` (panel tab spans), rule-area keep-outs, `near: "REF.PAD"`, and `routableTo` (relaxed A\* path to a pad). (wishlist "free-spot finder that knows keepouts and the copper channel")
- `place_power_stage` hot loop (MCP_ISSUES #77):
  - measured from the VIN/PVIN-named pin;
  - a cap more than ~2 mm away is never scored as a zero loop;
  - new decap-to-power-pin rule term;
  - courtyards are checked and repaired on the exact model after the optimisation (`courtyardModel: "exact"`, `courtyardRepair`).
- `place_supporting_parts`: after placing, `check_decap_orientation` is run on the placed caps and a swapped one is turned 180 degrees when legal, so the audit finds 0 by construction (`decapOrientation` in the reply).
- **route_connection**:
  - `unlockRadius` / `unlockNets` rip locked other-net copper near a boxed end (never plane
    nets). Failure diagnostics name the locked blockers (`blockedByLocked {nets, items}`, plus
    `byKind`) and suggest unlockRadius (MCP_ISSUES #83, #98).
  - Ripped nets are re-routed at their original widths. `rerouteLayers` gives per-net layer
    hints.
  - `ripCrossed` rips exactly the unlocked copper a relaxed path crosses.
  - `keepIf` gains `noNewUnconnected`. A keepIf / rip attempt no longer writes a rotating file
    backup (MCP_ISSUES #99).
  - `gap` takes a why_unconnected gap object. A point `from` never targets its own island
    (#85, #119).
  - `direct` makes a straight any-angle link checked exactly (#89).
  - Vias are raised to the board minimum drill, via and annular ring (#90).
  - Plane targets run a start-side probe first and fail fast with the blockers (`probe`).
    ripupRadius works in plane mode, and `maxSeconds` is checked before rip-up.
  - A plane-net pad with `from` alone tries its inner plane first (`toPlane`) (#105, #125).
  - The plane-via goal mask skips fill rings and edges that cannot cross the search window
    (7 s to 2 s on a 4-layer board).
  - A stuck detector (`stuckAfter`, default 3) reports the blockers seen on repeated failures
    of the same pin and what to try.
- **route_nets**:
  - `restore` reverts the whole write when a listed net ends less connected (#102).
  - `maxLengthFactor` (#102).
  - New vias count in the collision map.
  - `sequentialFallback` (default true) re-routes a net that the exact check rejected, or
    that was too long or failed, with the accepted routes as hard obstacles (#128).
  - `groupSize` (auto above 16 nets) negotiates in groups with earlier groups frozen (#118).
  - `ripRegion` / `ripNets` / `keepEqual` rip and re-route a box, kept only when the opens
    fall (wishlist #18).
- **fanout_to_planes**: a small exposed pad gets one centre via, and a pad that the grid
  cannot serve falls back to one. Vias are raised to the board minimum (#115, #90).
- **plan_escapes**: `proveLanes` (default true). An escape counts as planned only if its end
  reaches a free lane; otherwise it is unplanned, and `byRef.noLane` names the blocker (#100).
- **unroute**: with `nearPads` and no `keepNets`, plane nets are kept, so their drops are not
  ripped (#100).
- **audit_escapes**: `smallParts` (default true) also audits pads of parts with up to 3 pads
  (ESD diodes, decaps) in an IC's or fine-pitch connector's escape region. The reply adds
  `neighbourPadsBoxed` (#109, wishlist #14).
- **route_diff_pair**: `usbCJumper` joins each B-row USB-C data pin to its A-row partner.
  Adjacent pins get a direct track. Otherwise the jumper drops through a via straight out of
  the B pad, crosses on the other layer, and comes back up in front of the A pin. When the
  outer side is taken, it uses the inner side. It never wraps round another pin (#109).
- `route_board`:
  - finishTopK drops global attempts whose copper or metrics duplicate a better attempt, and
    says so in `notes`. A warning is given when every attempt returned the same result
    (MCP_ISSUES #80).
  - Window stages keep each window's Freerouting log under
    `<workDir>/candidates/<c>/windows/` and save a state after every kept window.
  - finishBudget and job_cancel end a stage at the next window boundary, and a stopped
    candidate adopts its best window state (MCP_ISSUES #95).
  - Windows one candidate reverted are skipped by the others.
  - New optional `normalize` stage (MCP_ISSUES #131).
- `complete_opens`:
  - The per-window Freerouting time scales with the window's nets (`budgetPerNet`,
    `minWindowBudget`). Each window reports before / after / kept in the job progress
    (MCP_ISSUES #81).
  - The A* polish stops a net after one "no route", and only polishes the window's open nets
    (`polishScope`; Router speed plan #10).
  - A reverted window is retried wider, with `unlockRadius` for the polish, instead of being
    replayed. `skipWindowsFile` shares reverted windows between runs (MCP_ISSUES #93).
  - New options `windowLogDir`, `stateDir` / `statePrefix` and `stopFile` (MCP_ISSUES #95).
  - Window nets are normalized before the keep measure (`normalize`; MCP_ISSUES #131).
  - The local patch options `stallSeconds` and `planeNetsInAutoroute` are now in the tool
    schema (MCP_ISSUES #93 / #94).
- `complete_opens` / `resolve_boxed_pins` pass `unlockRadius` to route_connection when the
  build's route_connection offers it.
- `route_board` and `complete_opens` run a neck-down preflight: they warn about a net class
  whose width + 2 x clearance exceeds the pitch of the pins it lands on, with the
  `set_neck_down` call that would fix it (MCP_ISSUES #84).
- `power_corridors` / `power_finish` (`pathsOnly`, default true; `escapeReachMm`) and
  `widen_tracks` (`pathsOnly`, `paths`, `pathsFile`, `escapeReachMm`) follow the power paths
  only and do not grow into bare-pin escape corridors (`offPath`, `escapeLimited` in the
  reply; MCP_ISSUES #97, MCP_WISHLIST Router speed plan #12).
- `merge_routes` checks the merged copper for clashes first (`onClash`: skip (default) /
  refuse / report; reply `clashes`). `restore_region` therefore skips clashing nets
  (MCP_ISSUES #88).
- **`sync_schematic_to_board` `refreshFootprints: true | [refs]` (MCP_ISSUES #79).** Alias of
  `refreshFromLibrary`. It compares each board footprint with its library footprint. Only footprints
  that differ are replaced (a pad drill 0.2 -> 0.3 under the same library ID), keeping position,
  side, rotation, lock, fields, nets, symbol link and UUID. `footprints_refreshed[].changes` says
  what changed, for example `drill 0.2 -> 0.3 on 4 pads (1, 2, 3, 4)`.
  `footprints_refresh_unchanged_count` counts the footprints that already match.
- **`sync_schematic_to_board` orphans (MCP_ISSUES #82).** An orphan is a footprint that still
  carries a symbol link while its reference and symbol are gone from the whole schematic (JP201
  replaced by SW203). Orphans are listed in `orphans` and deleted by default. Default deletion is
  skipped for locked footprints, while the board is open in KiCad, and when more than half of the
  linked footprints look orphaned. `deleteOrphans: false` only reports them, `true` also deletes
  locked ones, and a list deletes only those. Board-only items (mounting holes, fiducials, logos)
  are never orphans. Orphan pads no longer show up as `unmatched_pads`.
- **`sync_schematic_to_board` copies pin names and types to the pads (MCP_ISSUES #126).** It sets
  `pinfunction`/`pintype` from kicad-cli's netlist, as KiCad's Update PCB does (`copyPinNames`,
  default true).
- **`sync_schematic_to_board` reply (TOKEN_AUDIT).** A `summary` holds only the non-zero
  counters, and the message lists only non-zero counts. The new keys (`orphans`,
  `pad_pin_names_set`, `footprints_refresh_unchanged_count`) appear only when non-zero. Existing
  keys are unchanged.
- **`import_lcsc_footprint` (wishlist #21/#27, MCP_ISSUES #135).**
  - An existing footprint is no longer a failure. Without `overwrite` the file is left alone and the
    new import is compared with it (`written: false`, `existing`).
  - `compareTo: <Lib:Name | .kicad_mod>` compares the import with a given footprint.
  - Without `compareTo`, the import is compared with an obvious KiCad stock equivalent with the same
    pad count (`stockComparison`; `compareStock: false` turns this off). The equivalent is found by
    package family (R0603, SOT-23, SOIC-8, ...) or by a stock footprint named after the part number.
  - `courtyard: 'body'` writes a courtyard polygon around the body outline, the pad rows and the
    tabs, plus the margin. For the EC11 this is 194 mm² instead of a 265 mm² rectangle.
    `courtyard: 'keep'` (the default) keeps the rectangle and says when the body courtyard would be
    much smaller.
- `jlc_bom_report` / `fab_package` `liveStock:true`: stock, price and library type from JLC's
  live parts search (polite, cached 1 h, offline-safe). Every stock verdict names its source and
  date; a catalog older than 3 days is never reported as a plain "0 short" (MCP_ISSUES #136,
  wishlist #22).
- Fee report: every extended line gets a priced fee-free swap (delta per unit and total, net
  saving after the fee) matched on package, value and class, or a reason there is none; extended
  parts used 1-4 times per board are listed as hand-solder candidates (MCP_ISSUES #136,
  wishlist #22).
- `fab_package` blocks when Edge.Cuts holds several closed outlines that nothing joins
  (`options.allowSeparateOutlines` makes it a warning), and when the board is a panel whose
  sources changed since `panelize`, with a part-field / copper-per-net diff (MCP_ISSUES #132,
  #139).
- `fab_package` saves and reuses `handSolder`, `excludeFromAssembly`, `boards` and
  `offBoardItems` with the other options in `<board>.kicad_mcp.json`, and says which saved
  options it reused; each run is recorded under `jlcLastPackage` (wishlist #25, #28).
- `panelize`: seams from the facing outline edges (a tab or notch past a board's main edge no
  longer misplaces the seam), `ignoreNets` removes those nets' vias/tracks under the chosen
  tabs, `split` / `splitOnly` turn one design file with several outlines into boards, and the
  sources (sha256 + part/copper signature) and recipe are recorded under `panel` in
  `<panel>.kicad_mcp.json` (MCP_ISSUES #133, #139).
- Seven LCSC parts checked in JLC's preview added to the built-in rotation table (C7519
  SOT-23-6 -90, C130451, C471871, C140577, C128396, C473398 -90, C506251 QFN-48 0)
  (MCP_ISSUES #137).

- `complete_opens`: a window that was tried and reverted is retried wider in a later round (the
  corridor 40 % wider and the box 1 mm further out per retry, reported as `widened`) instead of
  being replayed unchanged with the same result.
- **Optional compiled A* (spec item 18 / section 6 "Compiled A*").** The grid search behind
  `route_connection`, `route_nets`, `route_diff_pair`, `route_bus` and `relaxed_path` runs in a
  Rust extension (`native/kicad_astar`, PyO3, abi3 for CPython 3.11+) when it is built, and in
  the pure-Python search otherwise. Both give bit-for-bit the same result (same open-list pop
  order, same float operations: identical paths, costs and parents), checked on random grids and
  on the grids of real boards by `tests/test_native_astar.py` / `test_native_astar_real.py`.
  Build or rebuild after pulling with `npm run build:native` (needs Rust's cargo; installs
  maturin and the wheel into the venv; `npm run build` never needs Rust). A stale build is
  ignored, not used; `KICAD_MCP_NATIVE_ASTAR=0` turns it off. Replies report the backend:
  `route_connection` / `route_nets` carry `engine: "native" | "python"`, and `check_kicad_ui`,
  `get_backend_info` and `get_backend_state` carry `astarEngine`. The heuristic map is compiled
  too. Measured on the lab board: `route_nets` over 31 U901 nets 790 s -> 108 s (searches 20x
  faster), the same reply apart from timings; easy single routes gain little. See
  docs/NATIVE_ASTAR.md.
- **`autoroute {keepAttemptBoards: N}` (orchestrated)** returns the routed board copies of the N
  best graded attempts (`attemptBoards: [{attempt, rank, board, grade}]`, best first), so several
  global routes can be finished (`route_board` `finishTopK`, spec 3.6).
- **`utils.keep_rule.measure(open_nets_limit=...)`** lists every net with real opens when asked (0),
  not only the first 10.
- **Code Mode keep-if-better helpers (MCP_UPGRADE_SPEC section 1, wishlist
  `kicad.checkpoint()` / `kicad.revert()`).** `kicad.checkpoint(label)` snapshots the board as it
  is in memory (plus `.kicad_pro` / `.kicad_dru`) as a `checkpoint` snapshot that
  `list_snapshots` / `restore_snapshot` also see (about 0.4 s on a 6,500-track board; the newest
  30 are kept, `KICAD_MCP_CHECKPOINT_KEEP`); `kicad.revert(label)` writes back what differs and
  reloads the board through the server's own reload path; `kicad.measure()` returns the keep
  rule's metrics (`realOpens`, `drcErrors` by type, `underWidthMm`, `viaInPad`, `vias`,
  `trackMm`); `kicad.keep_if_better(fn, kind="completion"|"quality", secondary=None)` runs a step
  as a transaction and keeps it only by the spec's rule. Documented in `docs/CODE_MODE.md`.
- **Cable / multi-board nets (MCP_ISSUES #70, wishlist "crossesBoards").** A missing connection
  whose ends lie in two different Edge.Cuts outlines of a panel is open by design.
  `route_connection` never picks such a pair when it chooses the next missing connection (it
  routes each board's own piece and answers `crossesBoards` when only the gap is left);
  `route_nets` routes a cable net as one tree per board outline and reports the gap as
  `crossesBoards`; `run_drc` reports `unconnected.crossesBoards` and `realOpens` (= unconnected
  minus cross-board), `get_drc_violations` flags those items `crossesBoards: true`, and
  `project_status` says how many unrouted connections cross boards. On a single-outline board
  the `fabPackage.crossBoardNets` setting `fab_package` already saves names the cable nets for
  the DRC counts. Shared helpers for the other tools in `python/utils/board_outlines.py`
  (`cross_board_nets(board) -> {net: [outline ids]}`, `pads_by_outline(board, net)`).
- **Post-route audits in routing replies (MCP_UPGRADE_SPEC 2.8).** `route_nets` replies carry a
  compact `audit` of the requested nets (power copper below class width, vias in pads, track
  per layer, connections still missing within each board); `route_connection` adds `audit` when
  the routed net has under-width copper or vias in pads (`audit: true` always).
- `autoroute {ripUpNets, ripUpRegion, keepPlaneFanout}` (upgrade spec 2.11, MCP_ISSUES #59):
  Freerouting never rips wiring it did not create in its own run, so a completion pass now deletes
  the copper to re-plan first. The rip happens on the staged board copy (every selector given must
  match, as in `unroute`), so the board is unchanged unless the result is accepted, and the
  decision compares with the board as it was before the rip. The plane fan-out of other nets and
  locked copper stay; power corridor zones (`PWR_*`) touching the region are suspended and rebuilt
  after the import (spec A9). Reply: `ripUp {removed, keptPlaneFanout, corridorsSuspended}`.
- `autoroute {repairDrc, repairSeconds}` (spec 2.9, MCP_ISSUES #56): after the import, rip the
  copper KiCad's DRC flags (`repair_slivers` first when the build has it, then
  `unroute {fromDrc}`) and re-route those nets with `route_nets` in a worker process, on a copy
  of the routed board, kept only when real opens and DRC errors do not rise and one of them
  falls.
- `autoroute {postImport: ["viaInPadNudge"]}` (spec 2.3, MCP_ISSUES #73): runs
  `fix_via_in_pad {mode: 'nudge'}` on the routed copy under the same keep rule; skipped with a
  note on a build whose `fix_via_in_pad` has no nudge mode.
- Every `autoroute` reply, and `job_apply` of an autoroute job, carries the compact post-route
  audit (spec 2.8):
  `audit {underWidth {mm, segments, byNet}, viaInPad {count, first}, trackPerLayer, realOpens, crossesBoards}`.
- Cable nets (MCP_ISSUES #70, spec 2.7): a net with pads in different Edge.Cuts outlines of a
  panel is split into one DSN net per board (its wiring and planes follow by position) and the
  session is renamed back before KiCad imports it, so Freerouting no longer chases the gap
  between the boards. KiCad's unconnected count is reported with the cable gaps taken out
  (`realOpens`, `crossesBoards`), and `importMode: if_better` decides on real opens.
- Region mode (MCP_ISSUES #58): the plane fan-out inside the region is exported fixed; the
  reply's `region` reports the copper per net inside the region before and after (what was
  removed versus re-routed) and the opens inside the region; `if_better` refuses a result whose
  opens inside the region rose.
- **`route_connection {ripupRadius, rerouteWith: 'freerouting'}` (MCP_ISSUES #61, spec 5).** The A*
  rip-up ripped 15 nets, re-routed 9 and was reverted every time. With `rerouteWith: 'freerouting'`
  the whole step is one transaction judged by the keep rule: measure (KiCad DRC with refilled
  zones, real opens), checkpoint, rip every unlocked other-net track/via within `ripupRadius` of
  the ends (deleted, so Freerouting may use the room), route the stuck net with A*, re-drop the
  fan-out vias of the ripped plane nets with `fanout_to_planes`, give the other ripped nets to
  `autoroute` (`rerouteSeconds`, default 300), measure again and keep only when real opens dropped
  without new DRC errors, else revert to the checkpoint. Reply
  `keep: {kept | wouldKeep, before, after, reason}`; `dryRun` always reverts. The bridge timeout
  covers both budgets plus the two DRC runs.
- **Relaxed A* path for corridor windows (spec 3.4 "Long opens").**
  `route_connection {relaxed: true, otherNetCost?}` (Code Mode
  `kicad.route_connection(relaxed=True)`) and the Python primitive
  `commands.astar_router.relaxed_path(board, net, frm, to, other_net_cost=20, layers=None, grid_step=0.1, ...)`:
  A* where other nets' unlocked tracks and vias cost `otherNetCost` x the step instead of blocking
  (pads, locked copper, holes, keepouts and the edge stay hard). Returns the path and
  `crossedNets: {net: [uuid, ...]}`, the copper to rip for a corridor window. Never written.
- **Off-grid escape channels and a multi-resolution grid (MCP_ISSUES #60, spec 5).** When the
  grid finds no exit from an end pad, escape stubs are snapped to the exact centreline of a
  DRC-legal channel narrower than the grid (or just beside the pad edge, as U901.28: legal
  window 95.606-95.621) and joined to the first free grid point beyond it (`channelEscapes`,
  default true). A fine `gridStep` over a long span or the whole board is searched as fine
  patches around the ends joined by a coarse grid (`multiRes: 'auto'` when the fine grid would
  exceed 4M cells; `true` / `false`), instead of "search grid too large (6721 x 9433 x 2)".
- **Power corridors around rip-ups (spec A9).** The `PWR_*` corridor zones touching a rip window
  are suspended and rebuilt from the new routes by `route_connection {ripupRadius}` (both
  re-route modes) and by `route_nets {includeLocked}`; a revert puts the old ones back.
- **Code Mode keeps long route replies.** Inside `kicad_execute`, the `maxSeconds` of
  `route_nets` / `route_connection` / `route_diff_pair` is cut to the program's remaining
  `timeoutSec` (minus 30 s) and the reply says so (`budgetClamped`).
- **Measured on copies of the lab boards** (900 s window budget, F/B, no hand input):
  `complete_opens` on P4C2b_PIPE_FINAL closed LED_CS7 (40 mm) with a corridor window, real opens
  2 -> 1, DRC 1 -> 1, in 49 min (UI_DATA, 74 mm, was reverted twice: the straight-line
  fallback corridor, without the relaxed A* path, went 1 -> 2). `resolve_boxed_pins` on
  E14P4C2b_FINAL closed U401.50 (TUSB_VBUS) both with the joint planner and no template (3 -> 2,
  15 min) and with V2_ROUTED as the template (3 -> 2). On P4V3a_PIPE_FINAL U901.28 stays open:
  the joint plan (2 -> 2), its via-forced variant (2 -> 5) and the #61 fallback (2 -> 6) were
  all reverted by the keep rule; V2_ROUTED is refused there as a template (#76).
- **`widen_tracks {toClassWidth: true}` (MCP_UPGRADE_SPEC 3.1)**, with `revertOnDrc`,
  `retryFactors: [1.0, 0.75]`, `minLen: 0.6`, `classes` and `drcRounds`. Power-class segments
  (classes wider than Default, impedance classes left out, or `classes`) longer than `minLen` and
  below their net-class width go up to it, still clipped by the per-neighbour clearance model and
  the #44 fine-pitch guard and `keepIf`. One KiCad DRC (staged copy, zones refilled) then reverts
  every segment named in a new clearance / short / crossing / edge / hole / dangling error or
  within 1.5 mm of a new open, the reverted ones retry at the next factor (old + f x (class -
  old)), and the step is kept only if real opens and DRC errors did not rise. Segments are looked
  up by UUID after every DRC (the lab's stale-handle trap). The reply gives under-width mm before
  and after, `widenedByFactor` and the reverts with reasons. BC_Player P0N: 199.5 -> 56.9 mm under
  width in 26 s, DRC 0 -> 0 (24 segments kept narrow by the fine-pitch guard).
- **`fix_via_in_pad {mode: 'nudge' | 'reroute' | 'auto'}` (MCP_ISSUES #66, #73; MCP_UPGRADE_SPEC
  3.2).** `nudge` moves each same-net via just out of its SMD pad to the shortest legal spot
  (clearance on every layer it spans, hole-to-hole, off every SMD pad, via keepouts), with a stub
  on the pad layer and stubs back to the old spot on the layers where tracks ended there, so the
  existing routing still lands; pads on B.Cu work too. The via is moved in place (it keeps its
  UUID). One DRC then puts back each move a new error names or that lies within 1.5 mm of a new
  open (cable gaps excluded), and a verify DRC keeps the rest only if opens and DRC errors did not
  rise. `auto` nudges, then re-routes what is left (the old behaviour, still the default
  `reroute`). High-speed nets are skipped (`skipNetsRegex`, default
  `^(SATA_|HSE_|TUSB_X|TUSB_D[PM]|USB_|MAIN_D[PM])`; `skipClasses`, default the impedance-named
  classes), as are pads over `largePadMm` (1.6) and, in these modes, locked vias. What stays is
  listed under `needsPofv` with a fab note. BC_Player P0N: 175 drill-in-pad vias -> 31 (144 nudged,
  none put back), DRC and opens unchanged.
- **Fab-options note (wishlist).** `utils.via_in_pad.fab_option` proposes POFV (via-in-pad filled
  and capped) for the vias that must stay in pads; `fab_package`'s via-in-pad check and
  `fix_via_in_pad` nudge/auto replies carry it.
- **`place_supporting_parts`: the v2 placement rules (spec 4.3, wishlist "v2 placement stage",
  MCP_ISSUES #65; ported from BC_Player_v2 `tools/place_v2.py`).**
  - Crossed-link rule: a 2-pad part is turned 180 degrees in its spot when its links to the
    owner pin and that pin's neighbour (within 1.3 mm on a fine-pitch part, exposed pads
    excluded) would cross, or are shorter turned round, so `check_decap_orientation` finds no
    swapped cap by construction (`turned180` in the reply).
  - Escape lanes (`keepEscapeLanes`, default true; `escapeLaneMm` 1.2, `escapeLanePitchMm`
    0.65): no part sits in the strip in front of a fine-pitch IC pin unless it carries that
    pin's net, so a cap can no longer box in a neighbouring pin (C116 in front of VIN pin 9).
    A part that finds no spot because of a lane fails with `reasonCode: escapeLane`.
  - Flying / bootstrap caps are searched from the midpoint of their two pins and scored on that
    pin pair (C116, BOOT-SW, went 5.8 mm away on the far side of U103).
  - `zones`: an owner's block as several boxes/polygons; `keepouts`: boxes/polygons no part may
    enter (keep-outs, panel tab spans), plus every board rule area that forbids footprints.
  - Order: 100 nF-class decaps, flying caps, bulk decaps, crystals, crystal load caps, the rest.
    A listed part that no rule ties to the IC is anchored to an IC pin on a net it shares, or
    (`kind: chain`, with `owner`) to a listed crystal or support part it shares a net with and
    placed after it (a load cap at its crystal, an LED behind its resistor).
  - The ownership rules (`ownerByNumbering`, `respectCurrentOwner`), `failed` reasons and the
    audit's `suggestedMoves` are unchanged.
- `cleanup_dangling {drcDelta: true}` saves, runs KiCad DRC and reports the new and resolved
  items (`drc.new`); every reply now also carries `clearanceNew`, the tracks the run moved that
  are now closer to other-net copper than allowed (MCP_ISSUES #64).
- `attach_lcsc_models` and `import_lcsc_footprint {model3d}` place EasyEDA STEP models like
  EasyEDA does (MCP_ISSUES #53). EasyEDA puts the centre of the STEP's XY bounding box at its
  model offset, not the STEP origin; the offset is now applied to that centre (`recentre`,
  default true), which reproduces the hand-measured offsets of nine BC_Player parts (PJ-320D
  jack -7.9 mm, slim SATA -8.995 mm, USB-C, JST PH/SH, RK09K, EVQP7C01P ...) to 0.005 mm.
  The z offset is measured from the STEP too (`seat`, default true): the lowest model point
  over an SMD pad rests on the board top, pins and pegs in drilled holes go below. The SATA
  housing that floated 2.9 mm is seated (z -2.68 vs the hand fix -2.78), the jack and the
  QFN-48 that sat too low are raised (2.55 / 0.86 vs 2.42 / 0.78). The reply carries
  `seat{z, by, pinsBelow, zFrom}` and `recentred`; EasyEDA's z is kept when the STEP cannot
  be read.
- `check_3d_models {alignment: true, tolerance?, zTolerance?}` adds the `check_3d_alignment`
  summary to the audit (wishlist, MCP_ISSUES #53).
- `fab_package` rotation corrections per LCSC part (MCP_ISSUES #9).
  `options.lcscRotationOverrides {LCSC: degrees}` is the project's own table (saved in
  `<project>.kicad_mcp.json` like `rotationOverrides`, which still wins for a ref). A small
  built-in table holds the parts checked in JLC's preview on CD_Mainboard (C131941 +180,
  C205990 / C7519 / C42415655 0 on their footprints, C7420330 / C19077412 +180), applied only
  on the footprint they were checked on. A diode or polarised capacitor whose cached EasyEDA
  symbol numbers the cathode / + pin 2 gets a `suggest: 180` hint in `rotationVerify`
  (`options.easyedaPolarity: 'apply'` applies it; read from the local EasyEDA cache only).
  Every part the footprint-name table turned is now listed in `rotationVerify` too (three
  SOT-23-6 parts on one board needed 0, 0 and +180), and each listed part carries
  `applied{degrees, rule}`.
- Fab-options note for vias left in SMD pads (wishlist, MCP_ISSUES #48): `via_in_pad` and
  `fab_package` (`checks.viaInPad.fabOption`, and the warning) list the same-net leftovers and
  propose JLC's POFV (epoxy filled & capped) with its cost impact for the board's layer count
  (an extra charge on 4-layer boards, included on 6+, possibly not offered on 1-2 layers),
  next to `fix_via_in_pad` as the alternative.
- The board file changed on disk since it was loaded (MCP_ISSUES #5n): the replies of tools
  that read or write the board (and `kicad_execute`) carry
  `boardFileChanged{boardPath, loadedMtime, diskMtime}` and a warning naming
  `discard_or_reload` / `save_board`. One `stat`
  per call; the file is hashed only when its mtime or size moved, a content-identical touch is
  absorbed, and a reported change is not hashed again.
- **A worker whose SWIG state is corrupted is restarted automatically** (MCP_ISSUES #45). After
  every command the worker probes the board and the objects it hands back (net list, a
  footprint and its pads, a track) and the reply text (a bare `SwigPyObject` named in an
  error). When the process is damaged, the reply carries `workerRestartRequired` (reason,
  boardPath, unsavedChanges) and a warning that says what happened; the bridge restarts the
  worker and re-opens the board from disk before the next call. The failing call is not
  repeated. Before, every later call failed, `open_project` included, until the MCP server was
  restarted by hand.
- **`get_board_2d_view` no longer depends on the worker** (wishlist). While the worker is down,
  starting, restarting, wedged or broken, the board file (`pcbPath`, else the board the worker
  last held) is rendered by a short-lived hidden helper process (`python/board_view_helper.py`,
  the worker's own renderer) and the reply says it came from the file on disk. The worker
  stays the primary path when it is healthy.
- **`widen_tracks` / `dedupe_tracks` no longer starve neighbouring pins' thermal spokes
  (MCP_ISSUES #44, wishlist "keepIf: noNewUnconnected ... skipNearFinePitchMm").** Both tools
  kept clearance to other-net copper, yet on BC_Player U201.19 (GND, LQFP-100, 0.5 mm pitch) lost
  its F.Cu pour when the +3V3A_MCU segments beside it were widened (or merged 0.2/0.25 mm fragments
  became one 0.25 mm segment): the fill could no longer fit the thermal spoke. Two guards
  (`commands/cleanup_guards.py`):
  - `skipNearFinePitchMm` (default: the project's neck-down `withinMm` for the net class, else
    1.2 mm; 0 turns it off) and `finePitchMm` (default 0.8 mm): within that distance of a pad of a
    footprint whose pad pitch is below `finePitchMm`, `widen_tracks` leaves the segment as it is
    (skipped, reason `nearFinePitch`) and `dedupe_tracks` makes no merged segment wider than the
    narrowest fragment it covers: there its default `width: "widest"` becomes `"narrowest"`
    (elsewhere `"widest"` stays the default). Replies count them (`nearFinePitch.keptNarrow`,
    `counts.keptNarrow`). `dedupe_tracks` also takes `width: "narrowest"` everywhere.
  - `keepIf: "noNewUnconnected"` (the default unless `dryRun`; `"none"` skips it): the width
    changes are tried on the board, the copper zones next to them refilled in memory, and every
    affected net's pad clusters compared with the board before (both on fresh fills, with the
    routers' `keepIf` measurement). Changes that cut a pad off are reverted, first those within
    2 mm of a newly unconnected pad, then within 5 mm, then all. The reply's `keepIf` says
    `{checked, before, after, kept, reverted, newlyUnconnected, revertRadiusMm}`; reverted
    `widen_tracks` segments are skipped with reason `costsConnection`, reverted `dedupe_tracks`
    groups are listed under `reverted` and left as they were. On a dry run with `keepIf` the
    verdict is `wouldKeep` and the board (fills included) is unchanged. The automatic dedupe after
    `import_ses` / `autoroute` runs without it (the fine-pitch guard applies there too).
- **`run_drc` counts vias in SMD pads (MCP_ISSUES #48).** When the checked board is the one in
  memory, `summary.viaInPad` carries the counts (flagged, drillInside, touching, sameNet,
  otherNet, exposedSkipped) and the message names the count; existing fields are unchanged.
- **`fab_package` warns about vias in SMD pads (MCP_ISSUES #48).** `counts.viaInPad`,
  `checks.viaInPad` and a warning (unfilled, they wick solder at reflow; fabs charge for
  via-in-pad filling) read from the packaged board file. Not a blocker.
- **`check_standards`: `checks: {no_via_in_pad: true}`** flags vias whose drill lies inside an
  SMD pad (`{touching: true}` adds touching vias as warnings, `include_exposed`, `severity`).
- `check_support_proximity` and `decap_coverage` name the misplaced cap that is meant for an IC:
  `suggestedMoves` lists `{cap, intendedIc, pin, net, currentDistanceMm, nearestIcNow, reason}`
  and `placeSupportingParts` holds a ready `place_supporting_parts` call (`{ic, refs}`) per IC.
  `decap_coverage` adds `intendedCaps` to each uncovered supply pin. On BC_Player the audits now
  say that C534/C535 (U505's +VA decaps) sit at U504 and C419 (U402's VCC cap) at U401, where they
  used to report only "U505 pin 8: nearest cap 25 mm" (wishlist, 2026-11-28 audit).
- Support-part ownership uses the schematic numbering where it is unambiguous
  (`ownerByNumbering`, default true, on the placement tools and `decap_coverage`): per supply net
  and schematic sheet instance, the one IC numbered in the cap's 1xx block, or the net's caps
  split at clear gaps into as many runs as there are ICs and matched in order (+VA: C528 C529 |
  C534 C535 for U504, U505, although C534's number is about as close to U504's). Nets driven by an
  IC on the sheet (a `power_out`/VOUT pin), strap-only ICs and ambiguous numbering give no
  evidence. Only this rule may take a cap from the IC it sits at, and only when no other cap of
  its run is in place there, so a shared bulk cap (C503 at the ferrite bead beside U502 while C504
  serves U501) stays put (MCP_ISSUES #41). The owner carries `ownerEvidence`; a listed ref the
  numbering assigns to the IC is no longer skipped by `respectCurrentOwner`.
- Parts read from the board carry their hierarchical sheet instance (`sheetPath`, from the
  footprint's symbol path), so two instances of one sheet no longer share caps.
- `apply_design_file {sheetDir: "sch"}` (also a design-file key) writes the sheet files to a
  project subfolder and references them from the root as `sch/<name>.kicad_sch`, keeping the
  project root clean. Re-runs update the files there in place; sheets an earlier run wrote next
  to the root are moved in (same sheet and symbol UUIDs, old files backed up and removed).
  Backups keep the folder layout. Verified with kicad-cli: the netlist check passes and ERC finds
  the same hierarchy and results as the flat layout (wishlist, 2026-11-28 audit).
- `import_lcsc_footprint` names pads so KiCad symbols can map them (MCP_ISSUES #51). By default
  combined pads such as USB-C `A1B12`, `B1A12`, `A4B9`, `B4A9` become stacked pads (`A1` + `B12`,
  same geometry) and mounting/shell pads become `MP` (`SH` on a USB-C receptacle, as KiCad's
  `USB_C_Receptacle*` symbols use; `mountPadName` overrides). A pad is a mounting pad when
  EasyEDA's symbol names its pin `EH` (or MP/SH/SHIELD/SHELL...), when it is pad `0`, when its
  number is above the pin count in the package name (`_4P-` with pads 5/6, `_16P-` with 17/18), or
  when the highest-numbered pads are the only pins named by their number on an otherwise named
  symbol and share one size (SKRHABE010 7/8). Checked against 29 cached parts: JST PH/SH, FFC,
  RK09K, RK10J11, SKRHABE010 and TYPE-C-31-M-12 are renamed, ICs and the rest untouched.
  `renamePads: false` keeps EasyEDA's numbers. The reply's `pads` lists the mapping and why each
  pad counted as a mounting pad.
- `import_lcsc_footprint {symbol: 'Lib:Name'}` renumbers the pads to that KiCad symbol's pins
  (read with the repo's symbol loader, `extends` included): by unique pin name, else by number,
  else by position against KiCad's stock footprint of the part (`stockFootprint`, the symbol's
  Footprint property, or footprints named after the manufacturer part number, filtered by
  `ki_fp_filters`; rotation in 90 degree steps plus offset within `matchTolerance`, default 0.6
  mm). 4-pad tactile switches pair onto `Switch:SW_Push` 1/2 by KiCad's KSC6xxJ / TS-1187A
  footprints, the PJ-320D jack onto `AudioJack4` S/R2/R1/T by `Jack_3.5mm_PJ320D_Horizontal`, the
  USB-C receptacle onto `USB_C_Receptacle_USB2.0_16P` by number (name differences such as DP1 vs
  D+ are reported). Pads no method maps, stock pads that are not pins of the symbol and fits in
  several orientations that pair the pads differently refuse the import with the proposed mapping
  (`unmappedPads`, `pinsWithoutPad`, `stockCandidates`); `padMap` sets any pad explicitly.
  Replaces the hand-written `fix_lcsc_footprints.py` rename table.
- `fab_package`: the JLC BOM has one row per LCSC number (designators joined; parts without an LCSC
  number keep the value/footprint grouping). A number split over several rows ("100nF" vs
  "100nF50V", two footprint variants) showed up on JLC with quantity 0 and was not placed; such
  value/footprint differences are now a warning (`counts.lcscConflicts`).
- `fab_package` / `jlc_bom_report`: parts JLC Economic PCBA refuses are flagged with the suggestion
  to hand-solder them or order Standard PCBA: SMD aluminium electrolytic capacitors (JLC refused
  C72478) and through-hole parts, from a small documented table (`jlc_assembly_class.py`) matched
  against the catalog row or, without one, the footprint. `jlc_bom_report` gives these lines the
  status `standard_only` (`totals.standardOnlyLines`); `fab_package` also warns when parts are
  assembled on both sides (Economic PCBA places one side).
- `jlc_bom_report` warns when one LCSC number appears under different values or footprints
  (`lcscConflicts`, `totals.lcscConflicts`, per-line `variants` in `detail: "full"`).
- `fab_package` rotation corrections: footprints imported from EasyEDA/LCSC (the new
  `EasyEDA Footprint` property written by `import_lcsc_footprint`, its description, or the
  easyeda2kicad library/3D folder) are already in JLC orientation and get no table correction
  (the table rotated EasyEDA QFNs by 90 degrees). Every QFN/DFN/BGA/QFP/LGA part and every
  polarised two-pin part (diodes, LEDs, polarised capacitors, marked inductors) is listed under
  `rotationVerify` with one "verify in JLC's placement preview" warning.
- `fab_package` `rotationOverrides` are saved in `<project>.kicad_mcp.json`
  (`jlcRotationOverrides`) and reused on later runs; a `null` value removes one, `persist: false`
  does not save.
- `fab_package` panels joined by a cable: `expectedUnconnected` (net names/globs) and
  `crossBoardNets` (nets, or connector groups such as `["J701", "J801"]`: every net reaching two of
  them) make DRC unconnected items on those nets accepted (`checks.drc.accepted`) instead of
  blockers, so `readyToOrder` can be true. Footprints with `exclude_from_bom` and
  `exclude_from_pos_files` (holes, mouse bites) and refs with a `parityIgnorePrefixes` prefix no
  longer fail the schematic parity check (`parity.ignoredMechanical`, accepted DRC parity
  findings). These options are saved with the rotation overrides.
- `check_standards` waivers: `standards.yaml` takes `waivers: [{rule, ref, pin, net, reason}]`
  (`rule`/`ref`/`net` are globs, at least `rule` or `ref`). Waived findings are reported under
  `waived` (count, per rule, items with the reason, `unusedWaivers`) and are not counted as
  warnings, in `check_standards` and in `run_drc`'s standards summary. `addWaiver` appends a
  waiver to the profile file (YAML edited as text, comments kept; JSON rewritten).
- `import_lcsc_footprint` accepts a list (`lcsc: ["C1", "C2", ...]`) and imports the parts one
  after another with the rate-limit pacing, reporting each part (`imported`, `failed`, `results`).
- **Async jobs announce their end in a file (`notifyFile`).** The only way to learn that an
  async job had finished was to call `job_status` again and again; each call waited at most
  20 s, so a 20-minute route cost about 60 tool calls. Every tool with `async` (the long
  tools, `kicad_execute`, and `autoroute` / `route_nets` with their own Python jobs) now takes
  `notifyFile`, an absolute path whose folder must exist (checked before anything runs). When
  the work ends (succeeded, failed or cancelled) the server writes a small JSON file there:
  `{jobId, tool, state, elapsedSeconds, finishedAt, message, result | resultFile, next}`, with a
  result over 4 KB in `<name>.result.json` beside it. The file is written atomically (temp file
  in the same folder + rename) with LF line endings, so a shell watcher can block on it. Node
  writes it for its background calls (also for a call that finished inline or was deferred over
  HTTP); the Python worker writes it for its own jobs (`utils/notify_file.py`). `job_status` and
  `job_list` show `notifyFile` / `notified`.
- **`job_status {waitSeconds}` now accepts up to 600 s.** For clients that allow long calls one
  `job_status` can wait for a whole route. Over HTTP every call must still answer before the
  deferral threshold (`KICAD_MCP_DEFER_AFTER_MS`, 20 s by default, below Executor's 30 s call
  limit), so the wait is capped there and the reply carries
  `waitCapped {requestedSeconds, waitedUpToSeconds, reason}`. The tool description, the started/running messages and the
  server instructions give the limit that applies.
- **Progress notifications for jobs.** When the request carries `_meta.progressToken`,
  `job_status` sends `notifications/progress` while it waits: a Python job's own fraction
  (`total: 1`) and message (`autoroute: running: pass 3`), or elapsed seconds for a background
  call; a long call running inline sends elapsed-seconds heartbeats until it answers or is
  deferred. Best-effort; progress for an `async: true` call is reported through `job_status`
  (the starting request has already been answered).
- `place_supporting_parts`: `pin` anchors the parts to that IC pin (a listed part on a shared rail
  that support inference ties to no IC is anchored too); `respectCurrentOwner` (default true) and
  `ownerRadiusMm`; replies carry `pinName` per placed part, `pinRoles` (board / schematic / none)
  and `skipped` (listed parts already serving another IC).
- `find_panel_tabs`: `ignoreNets` (e.g. `["GND"]`): tracks and vias of those nets (stitching vias
  along the edge) no longer block a tab; the ones under a suggested tab are listed per seam in
  `wouldRemove` with their uuids (a panel's `B<n>_` net copies match too). Each seam lists the
  panel's `existingTabs` (clear, or `blockedBy`), and the reply carries `seamSource` and
  `mouseBitesIgnored`.
- Pads read by the placement tools carry the schematic pin type and name (`pinType` / `pinName`
  from the pads of a synced board, else from the symbols of the board's sibling `.kicad_sch`
  hierarchy; `useSchematic: false` turns the schematic read off).
- `cleanup_dangling` replaces vias connected on one layer only (DRC `via_dangling`: the tracks
  enter and leave on the same layer, no pad, no same-net zone) with a direct track joint
  (`replaceCornerVias`, default true: nothing changes electrically, the via only cost a hole).
- `cleanup_dangling` finds stale fan-out copper (`staleFanout`): tracks and vias, often locked,
  that overlap another net's pad and touch no pad of their own net because their pad moved
  away. KiCad does not call them dangling (the end sits in pad copper), yet they are a short.
  Listed by default (`report`), `remove` deletes the fan-out ones, `ignore` skips the check.
- `unroute` reports locked copper it kept per net (`keptLockedByNet`, and "N item(s) kept
  because locked (GND: 12, ...)" in the message); `includeLocked: true` rips it too.
- `net_report` tags every net with plane-split crossings by edge rate: `speed` fast (serdes,
  USB/Ethernet, clocks, memory buses, I2S/SPI) / low (I2C, UART, GPIO, resets, LEDs) / unknown,
  `edgeRank`, `speedClass`, `speedReason`, from name patterns and the net class;
  `speedPatterns {fast, low}` and `replaceSpeedDefaults` override them. The reply adds
  `crossingNetsBySpeed` and `splitCrossingsBySpeed` (fastest first).
- `run_drc` and `project_status` warn when items share a UUID (`duplicateUuids`).
- `delete_trace {position}` takes `tolerance` (mm to the copper edge, default 0.5) and `layer`.
- **`route_connection` accepts `from` alone (MCP_ISSUES #19).** `from` without `to` used to
  answer "Invalid request". It now routes to the nearest copper of the same net that is not on
  the start's own connectivity island: another pad, a track (sampled every 0.5 mm), a via, or a
  filled zone of the net (on its own layer, without a via; on another layer through a via). The
  reply's `to` names what was reached (`R2.1`, `track (14.000, 12.500) F.Cu`,
  `GND zone on B.Cu`) and carries `nearest: true`; when everything of the net is already connected to the
  start it answers `alreadyConnected`. `to` alone is still an error.
- **`keepIf: "fewerUnconnected" | "shorter"` on `route_connection` and `route_nets`.** A
  transactional write: the affected nets (the routed net plus any ripped by `ripupRadius`; the
  requested nets for `route_nets`) are measured before and after (unconnected connections = pad
  clusters - 1, total routed track length), and the change is reverted unless it is better.
  `fewerUnconnected` keeps fewer unconnected connections (a tie is decided by a shorter length);
  `shorter` keeps a shorter total length without more unconnected connections. The reply's
  `keepIf {mode, before, after, kept}` says what happened; a revert answers `success: false` with
  the board unchanged. With `dryRun` the change is written, measured and always reverted
  (`keepIf.wouldKeep`).
- **`route_nets`: `includeLocked` (alias `ripLocked`), `first`, every net in the reply.**
  `includeLocked: true` rips the locked tracks/vias of the requested nets and routes those nets
  again in the same call; a net that does not end up completely routed gets its locked copper
  back (the other nets' new routes are checked against that copper first, `lockedRestored`).
  `first: ["SWCLK", ...]` routes those nets before the rest in every iteration; their routes cost
  the other nets 4x the congestion and, once complete without collisions, are not ripped up
  again. With `async: true` the locked copper is ripped at `job_apply`.
- **`route_diff_pair` takes `neckDown`.** Same semantics as `route_connection`'s
  (`{width, withinMm, clearance?, mode?}`, the project's per-class setting by default, `false`
  disables): the fan-in/fan-out legs may narrow within `withinMm` of their pads. A pair on
  0.4 mm-pitch pins (0.25 mm pads) that failed with every leg at full width now routes; the reply
  reports `neckDown {width, withinMm, nets}`.
- Code Mode is the default tool layout (`KICAD_MCP_LAYOUT=code`): the client
  sees `kicad_search`, `kicad_execute`, the job tools, `get_board_2d_view`,
  `get_schematic_view`, `check_kicad_ui` and the toolbox controls; every other
  tool stays registered and reachable through `kicad_execute`, `open_toolbox`
  or `KICAD_MCP_TOOLBOXES`. `KICAD_MCP_LAYOUT=classic` shows every tool as
  before. Outside write mode the layout falls back to classic.
- `npm run build` writes `python/schemas/tool_categories.json` (the registry's
  categories) for `kicad_search`.
- **Fast Freerouting build, installed and kept up to date automatically.** The recommended build
  (`config/freerouting.json`: Freerouting 2.6.1-fast.1 from
  github.com/ZachMckennedyFWig/freerouting) is installed to `~/.kicad-mcp/freerouting.jar` by the
  setup scripts (`npm run freerouting:install`), on the first autoroute when no JAR is present, and
  in the background at server start-up for existing installs. The previous JAR is kept as a backup.
  `FREEROUTING_JAR` (user-managed JAR) and `KICAD_MCP_FREEROUTING_AUTO_UPDATE=0` opt out;
  `check_freerouting {update: true}` installs on demand and reports installed vs recommended
  versions and the Java requirement (25+, with a Docker fallback).
- **Faster Freerouting runs.** Freerouting 2.6+ gets the long-form options with analytics and the
  API server off, its own user-data directory per run (no more settings leaking between runs or
  racing between parallel attempts), ParallelGC, compact object headers and an AOT cache (JDK 25+;
  the first run trains it, later runs start faster).
- **Best-of-N without the waste.** With the fast build, attempts that differ only in max passes run
  as one run with the highest pass count: Freerouting is deterministic and keeps the best board it
  has seen, so the result is the best of those attempts, using every core instead of N runs
  competing for them. The optimizer also uses every core in best-of-N (it is deterministic on any
  thread count in this build).
- **autoroute region:** `region` (rectangle or polygon) routes only the nets whose pads lie inside
  it (`includePartialNets` for nets that leave it), keeps the board outside it as a keepout, keeps
  existing wiring that leaves the region fixed (`lockOutside`, default true) and applies the result
  atomically.
- **Cancel keeps the best result.** `job_cancel` on an orchestrated autoroute asks Freerouting to
  stop (stop file) instead of killing it: it writes the best board it has, which is evaluated and
  can be applied with `job_apply`. Timeouts and stalls stop the same way.
- **Freerouting's violations, itemised.** Results include `freerouting.violations`
  (`freeroutingViolations` in direct mode): total, category counts and the most severe violations
  with their position (KiCad mm), layer, clearance and the two items (e.g. a fixed via inside a
  footprint keepout), instead of an unexplained count.
- **autoroute options:** `signalLayers`, `layerTraceCosts`, `routerSettings` and `jobTimeout` now
  work in orchestrated/async mode too; `stopWhenUnroutedStallsFor: N` stops routing after N passes
  without improvement; net classes with a `neckDown` width (project `.kicad_mcp.json`) pass the
  narrowest one to Freerouting (`neck_width_um`) so fine-pitch pins are reached instead of skipped.
- `route_connection` replies are lean by default (success, net, from/to, length, segments, vias,
  layers, warnings): the path, per-attempt stats and the options echo only with `detail: "full"`
  (68% of the reply text in the BC_Player session was echo).
- `route_connection`, `route_bus`, `route_nets`, `route_diff_pair` accept canonical copper layer
  names and the board's own names everywhere (`In1.Cu` and `"In1.Cu.GND"`), in `layersAllowed`,
  `preferLayer`, endpoint layers, `avoidRegions[].layers`, `layer`, `stubLayer` and `to.plane`.
- `route_connection` `maxSeconds` (default 60, max 1500): a hard limit checked inside the
  rasterisation and the search loop; the bridge timeout is `maxSeconds + 60 s` (at least 120 s),
  so the worker is never left running after the caller timed out. `searchMargin` is now a hard
  bound when given (no whole-board fallback unless `boardFallback: true`).
- `route_connection` failures carry diagnostics: the explored point closest to the goal, which end
  is boxed in (`boxedEnd`), and the obstacles walling the explored region grouped by net and by
  footprint, overall and near each end (`blockers.nearStart` / `nearGoal`).
- `route_connection` `ripupRadius` (mm): when no path is found, rips up unlocked other-net
  tracks/vias near the ends, routes, then re-routes every ripped net and reports which succeeded;
  restores everything if the route still fails (and after a dry run). `ripupProtect` lists net
  prefixes never ripped.
- `route_connection` `prefer` when from/to are omitted: `"easiest"` (closest pair, default),
  `"hardest"` (the most crowded pad first) or a pad `"U7.44"`.
- `route_connection` `neckDown: {width, withinMm, clearance?, mode?}`: narrower track (and
  optionally clearance) within `withinMm` of the end pads when the full width finds no path;
  defaults to the project's `neckDown` setting for the net's class (`<project>.kicad_mcp.json`).
- `route_connection` length sanity: `maxLengthFactor` (route length / straight distance) refuses
  absurd routes; net tags `keepShort` (2.0) and `switching` (1.5, vias warned) from the new
  `netTags` project setting set a limit; without a limit, detours > 3x and > 10 mm longer, or more
  than 4 vias, produce warnings.
- `route_connection` `avoidPinEscapes` (default true): the escape corridor in front of every
  unrouted pad of multi-pin footprints costs extra, so routes no longer hug pin rows and wall in
  neighbouring pins.
- `route_connection` `to: {plane: "In1.Cu"}`: routes from a pad to the nearest spot where a via
  lands inside the net's zone on that layer (never on an SMD pad) and places the via.
- `route_connection` warns when the route cuts another net's filled pour into islands (local
  connectivity check before/after on every affected zone; unfilled zones are listed as unchecked).
- `route_bus` `mode: "corridor"` (default when `corridor` is given): matrix/display buses in lanes
  inside a corridor band, one lane per net, a stub on `stubLayer` (+ via) per pin and the trunk
  along the lane on `layer`; lanes follow the pins' side or `order`; exact check and
  all-or-nothing write (port of BC_Player `tools/display_bus.py`).
- Project settings: `netTags` (`{"<net or class>": ["switching", "keepShort"]}`) read support
  (`utils/mcp_project_settings.net_tags`).
- **`unroute` rips up by region, by DRC result and around boxed-in pads, not only by net.**
  `region` (box or polygon, `regionMode` inside/touch, `layers`), `fromDrc` (violation
  types, or `true` for every copper type: saves the board and runs DRC, or reads
  `drcReport`, then removes every track/via a matching error names) and `nearPads` +
  `radius` (other nets' copper around pins such as `U101.7`; `rippedNets` lists what to
  re-route). Selectors combine; `keepLocked` (default true) and `keepNets` protect copper;
  `dryRun` reports first. The reply is summary-first (counts by net and kind, first 10
  items). Ported from the BC_Player `drc_ripup.py` and `ripup_near.py` scripts.
- **`delete_trace` accepts a uuid prefix**, such as the 8-character ids `query_region`
  returns. A prefix that matches more than one track or via is refused, never guessed.
- **`fanout_to_planes` takes `exclude: {refs, regions}`** so a re-run leaves parts and
  areas (an antenna keep-out) alone.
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
- **`run_drc`: a per-type, per-net, per-region summary (the BC_Player
  `drc_sum.py` as tool options).** The default `detail: "summary"` reply now
  carries `byType` (count, severity, message and the first items of each
  violation type, with item descriptions; `limit` examples in all, handed out
  round-robin, `perType` caps each type) instead of one-line items that only
  said "Missing connection between items", and `unconnected`: missing
  connections by net (`{GND: 55, +5V: 16, ...}`), split into **real
  leftovers** and **pour-dependent** gaps, plus the first `listPairs` real ones
  as `NET: item (x, y) -> item (x, y)` lines (signal nets first).
  - Pour-dependent means: a ground or zone net (or one of `pourNets`), both
    ends on a shared outer layer, at most `pourBridgeMm` (5 mm) apart, one end
    a fine-pitch pad (nearest pad of its footprint at most `finePitchMm`,
    0.65 mm), and that net has no filled pour on that outer layer. These gaps
    close once the outer pours are poured; they no longer hide the real
    leftovers. On the BC_Player top board: 132 unconnected = 90 real + 42
    pour-dependent (fine-pitch GND pins of QFNs next to their GND vias).
  - `region` also takes a half-plane such as `"y<100"` or `"x>=50, y<100"`
    (one board of a panel) and `{x0,y0,x1,y1}`; `groupUnconnectedByNet`
    switches the net grouping on for `detail: "items"`/`"full"`.
  - The summary's delta lists are shorter (3 entries, `{type, at, items}`);
    `detail: "items"` keeps them all. On the BC_Player top board (467
    violations) `limit: 40` went from 10.5 KB to 7.0 KB and a region call with
    10 pairs from 10.7 KB to 5.2 KB, with net grouping and pairs added.
  - The parsing lives in `python/utils/drc_summary.py` (DRC JSON to per
    type/net/region summaries, pour classification, region expressions) so
    other tools can reuse it.
- **`job_status`: summary-first results.** A finished job's result (Python jobs
  and background calls alike) has every list cut to `limit` (default 10) items,
  with `truncatedLists` giving each cut list's full length by path; a result
  over ~20 KB is also written to `<project>/.mcp-reports/` (or
  `~/.kicad-mcp/reports/`) and returned as `fullResultFile`. `detail: "full"`
  returns the whole result while it is small enough. A 1420-entry
  `sync_schematic_to_board` result (117 KB) now comes back in under 3 KB. The
  default view no longer echoes the job's input params.
- **`get_board_2d_view`: small inline images by default.** The longer side is
  capped at `maxPx` (default 1200 px), PNGs are quantised to `colors` (default
  64) and JPEGs use `jpegQuality` (default 80); `fullResolution: true` restores
  the old output. On the BC_Player top board the inline whole-board PNG went
  from 720 KB to 85 KB of base64, a highlighted-net render from 577 KB to
  97 KB and a 60 px/mm region crop from 1.0 MB to 152 KB (capped, with a
  warning naming `maxPx`). The kicad-cli path also keeps the board's aspect
  ratio instead of stretching it to width x height.
- **`fab_package`, `jlc_bom_report`: summary-first replies.** `fab_package`
  returns the verdict, blockers, files, counts and the first `limit` items of
  each list (rotation corrections, fee lines, check summaries, parity refs);
  the whole report stays in `files.report` and `detail: "full"` returns it
  inline. `jlc_bom_report`'s summary lists the first `limit` lines needing
  attention, worst first (not in catalog, stock, extended), with `byStatus`
  counts, refs capped and alternatives without attributes; the full report is
  written to a file when lines were cut.
- **`list_tool_categories` is compact** (one `name (count): description` line
  per category, unindented: 6.7 KB to 2.7 KB); `detail: "full"` keeps the old
  objects.
- **`autoroute` runs best-of-N attempts in parallel (`parallelAttempts`).**
  Freerouting routes on a single thread (its log says "autorouter pass is
  single-threaded"; only its optimizer has a thread pool), so `attempts: N`
  used one core for N times as long. The attempts now run side by side, by
  default one per physical core (`KICAD_MCP_AUTOROUTE_PARALLEL`, or
  `parallelAttempts` on the call; `1` runs them one after another as
  before). Each writes its own SES, results are still scored in attempt
  order, and each stays single-threaded (`-mt 1`), so N attempts never
  oversubscribe the CPU.
  - Both paths: the in-process autoroute and the orchestrated (`async`)
    pipeline. In the pipeline the job's progress is the mean of the running
    attempts, and each attempt's log lines are prefixed `[n]`.
  - A best-of-N attempt that times out is now one failed attempt; it no longer
    discards the attempts that finished.
  - The orchestrated pipeline's kept SES (`keepArtifacts`) is the winning
    attempt's, not the last one's.
- **`autoroute` names the optimizer thread count on every run.** Freerouting
  writes each run's settings back to its user settings file
  (`%APPDATA%\freerouting\freerouting.json`, `~/.config/freerouting` on
  Linux) and reads them at the next start. One best-of-N run's `-mt 1` was
  saved there, and every later single-attempt run optimised on one thread
  instead of all but one of the logical processors. A single attempt now
  passes `-mt N --router.optimizer.max_threads=N` (N = logical processors
  minus 1) unless `routerSettings` names a thread count.
- **Freerouting no longer opens console windows through Oracle's Java
  launcher.** The Oracle installer puts
  `Common Files\Oracle\Java\javapath\java.exe` on PATH: not Java but a small
  launcher that starts the real
  `java.exe` as a child. Started without a console window, as the server
  starts every program, the launcher has no console, so that child opened a
  console window of its own: one per Freerouting attempt (and per version
  check), many at once with parallel attempts. `autoroute`, `check_freerouting`
  and the orchestrated pipeline now resolve the launcher to the JDK the
  installer recorded in the registry (`HKLM\SOFTWARE\JavaSoft\JDK`, current
  version first) without running it, and use the launcher only when no JDK is
  recorded.
- **No console windows on Windows.** Under an MCP client every command-line
  program the server started got its own console window, which flashed up and
  took the focus: the Python worker, `kicad-cli` for DRC and exports, Java for
  Freerouting, and helper Python processes. They now all start without one.
  `KICAD_MCP_HIDE_CONSOLE_WINDOWS=0` shows them again, for debugging.
  - The Node bridge starts the worker with `windowsHide`.
  - The worker, and the helper process behind `run_pcbnew_script`, patch
    `subprocess.Popen` to pass `CREATE_NO_WINDOW`, so nothing further down gets
    a window either.
  - KiCad's own windows (`launch_kicad_ui`, the GUI driver) are unaffected,
    since the flag only applies to console programs.
  - The test suites hide their own windows too: `tests/conftest.py` forces the
    setting on for pytest and every process it starts, vitest runs its workers
    as threads instead of child processes, and the schema generator builds the
    server in-process instead of starting it.
  - A test checks the flags handed to the Windows `CreateProcess` call, and
    another fails if any script or test starts a process without `windowsHide`.
  - See "Console windows" in the README and Issue 9 in
    `docs/WINDOWS_TROUBLESHOOTING.md`.
- **HTTP mode: MCP over Streamable HTTP** (`--http`, or
  `KICAD_MCP_TRANSPORT=http`), for clients that cannot start a local process,
  such as Executor. It serves `http://127.0.0.1:8808/mcp` and `/health`.
  Each MCP session gets its own server (tool visibility is per session), and
  all of them drive the one KiCad worker. Idle sessions are closed, and a
  session cap drops the least recently used. It binds to loopback by default
  and checks the `Host` header against DNS rebinding. It refuses another
  address without `KICAD_MCP_HTTP_TOKEN`, which it then requires as a bearer
  token. Over stdio, nothing changes.
- **Long-running tools answer with a job id.** The 82 tools whose command
  timeout is the long allowance or more (DRC, ERC, zone refill, exports,
  `fab_package`, sync, the batch schematic tools and others) take
  `async: true`. They return `{jobId}` at once, and `job_status` returns the
  tool's own reply, images included, when it finishes. Over HTTP, a call still
  running after 20 s (`KICAD_MCP_DEFER_AFTER_MS`) is answered the same way and
  keeps running, below Executor's 30 s call timeout. `job_status` takes
  `waitSeconds` (up to 20), so an agent can wait for a job without polling in a
  loop. For autoroute's own jobs it polls Python until the job ends.
  - `job_list` lists background calls with autoroute jobs. `job_cancel` and
    `job_apply` refuse background calls, which run to completion and need no
    apply.
  - The server's MCP instructions tell agents to use `async: true` and
    `job_status`, and every long tool's description says the same.
  - On a copy of CD_Mainboard over HTTP, `run_drc` with `async: true` answered
    in 11 ms and finished in 8 s on a single `job_status` wait. With a 3 s
    threshold, a plain 15 s DRC was deferred and its result arrived through
    `job_status`.
- **`assert_connectivity`** checks design intent against the netlist that
  `kicad-cli` exports: `{ref: {pin: net}}` in, only mismatches, single-pin nets
  and unexpected no-connects out. Net names match with or without the
  hierarchical prefix. Expectation sets can be stored in the project
  (`.kicad-mcp/connectivity.json`) and re-run.
- **`relabel_net`** renames a net's local, global and hierarchical labels
  across the hierarchy, with `dryRun` and `sheetOnly`.
- **`project_status`** reports sheet, part and footprint counts, unrouted
  count, schematic/board parity, the last DRC/ERC counts, dirty flags and the
  last snapshot in about ten lines, without re-running any check.
- **Compact DRC/ERC output.** `run_drc` and `run_erc` take `detail`
  (`summary` by default, `items`, `full`), `limit`, `ignore` (type globs),
  `nets`, `refs` and `region`. Every run also returns a `delta` (new and
  resolved violations) against the previous run of the same file. The full
  violation list is now returned only with `detail="full"`.
- **`run_drc` uses the project's own rules** (`.kicad_pro` / `.kicad_dru` and
  library tables), also for a copied or renamed board.
- **`replace_component`** and **`add_zone`** are now implemented for the SWIG
  backend. `add_zone` and `add_copper_pour` take priority, clearance, minimum
  width, pad connection, thermal gap/spoke and island mode.
- **Per-tool command timeouts.** Batch schematic tools, exports and syncs get
  600 s, checks (DRC, ERC, zone refill) 900 s. `KICAD_MCP_TOOL_TIMEOUTS` sets
  a tool's timeout outright, `KICAD_MCP_COMMAND_TIMEOUT_MS` raises the floor
  for every command (it never shortens one), and `KICAD_MCP_TIMEOUT_GRACE_MS`
  sets how long a timed-out command may keep running.
- **Board inspection** (new `inspection` category): `query_region` lists the
  pads, tracks, vias, zones and text in a window; `net_report` gives length
  per layer, vias, widths, islands and plane-split crossings per net;
  `connected_items` and `why_unconnected` show a net's islands and the
  nearest gap between them. `get_board_2d_view` takes `region`, `scale`,
  `highlightNets`, `showRatsnest` and `showDrcMarkers`.
- **Board editing:** `add_copper`, `remove_copper`, `unroute` (with
  `includeLocked`), `move_components` and `place_relative` with collision and
  airwire feedback, `add_rule_area`, `edit_zone`, `set_pad_zone_connection`
  and `split_plane`. Each takes `dryRun`, and `drcDelta` returns the new and
  resolved DRC violations.
- **DRC rules with feedback:** `add_drc_rule`, `list_drc_rules` and
  `remove_drc_rule`. A rule is checked with kicad-cli before it is written,
  because KiCad 10 silently ignores the whole `.kicad_dru` when one rule is
  malformed (for example a clearance without a unit).
- **Standards profile:** `check_standards` reads `standards.yaml` (or JSON)
  from the project: fab minimums, regions with allowed nets, plane-split
  crossings, net-class widths and layers, GND vias, exposed-pad via arrays
  and decoupling distance. `run_drc` appends its findings when a profile
  exists.
- **Routing workflows:** `fanout_to_planes`, `route_connection` (grid A*
  router with 45° moves), `route_bus` and `length_match`.
- **Orchestrated `autoroute`:** `nets`, `lockExisting`, `stripRuleAreas`,
  `forbidRegionsForNets`, `passes`, `stallTimeout`, `importMode: "if_better"`.
  Unrouted connections are reported as KiCad counts them, with a DRC delta
  and the log tail. `async: true` returns a job id. These options switch to a
  separate pipeline; it refuses upstream's direct-run options (`routeNets`,
  `excludeNets`, `signalLayers`, `layerTraceCosts`, `routerSettings`,
  `jobTimeout`) instead of ignoring them.
- **Background jobs:** `job_status`, `job_list`, `job_cancel` and
  `job_apply`. Board changes from a job are applied only by `job_apply`.
- **Finishing** (new `finishing` category): `stitch_ground`,
  `tidy_silkscreen` (stroke-geometry collisions), `add_pin_labels`,
  `cleanup_dangling` (rolls back if connectivity gets worse) and
  `transplant_layout` (copies routing from a reference board after checking
  every pad).
- **BOM and fab output:** `apply_property_map` sets LCSC numbers and flags by
  rule across the hierarchy; `jlc_bom_report` gives the loading fee, stock
  and fee-free alternatives; `jlc_find_alternative` searches by parameters;
  `fab_package` writes Gerbers, drill, BOM, CPL (with JLC rotation
  corrections), a hand-solder list and check reports in one call.
- **Snapshots** (new `snapshots` category): `list_snapshots`,
  `diff_snapshots` and `restore_snapshot`. `KICAD_MCP_AUTO_SNAPSHOT=1`
  snapshots the files a tool can change before every mutation.
- **`run_pcbnew_script`** runs Python against a fresh load of the board in a
  separate process, with helpers for KiCad 10's SWIG pitfalls. It is hidden
  in the readonly and manufacturing modes.
- **`calculate_impedance`** (read-only) gives single-ended or differential
  impedance for a copper layer from the board's stackup, or solves the width
  (or gap) for a target. It uses Hammerstad–Jensen for microstrip, Wheeler for
  stripline, Kirschning–Jansen for coupled microstrip and Cohn for coupled
  stripline. Against a 2D field solver they agree within about 2%. Two cases
  are worse: very asymmetric stripline (up to about 7%, flagged in the
  result) and coupled-microstrip Zeven. Boards without a stackup use a
  stated default. **`route_differential_pair` takes `targetImpedance`**
  (differential ohms). It solves the width, or the gap when only the width is
  given, starting from the net class's diff-pair gap. Every result reports the
  impedance of the width and gap actually used.
- **`tune_length`** adds serpentine meanders to reach a target length, match
  another net, or remove diff-pair skew:
  - styles: trombone, accordion or rounded; corners chamfered by default;
  - the amplitude is solved so the added length is exact;
  - each bump is checked for clearance against other copper, pads, the board
    edge and keepouts, and shrinks near obstacles;
  - the write is all-or-nothing;
  - nets that run out of room are reported as partial.

  `length_match` stays read-only and points to it.
- **`route_bus` routes true parallel bundles** (`mode: "parallel"`, the new
  default):
  - it routes a guide path through a corridor wide enough for the whole bus;
  - it offsets the guide by lane × pitch with exact miter joins;
  - it connects the pads with short A* legs and checks everything before
    writing.

  It falls back to the old one-at-a-time routing (`mode: "sequential"`) and
  says why. Results report per-member lengths, the length spread, and how much
  of each route runs at the pitch. Its timeout grows with `timeBudget`.
- **`transplant_layout` was tested on Raspberry Pi's RP2350B minimal design**
  and fixed where it fell short:
  - pads split differently by different footprint libraries now match;
  - reversed parts are named (with a rotate-180° hint) instead of reported as
    net merges;
  - `nets` limits the copy;
  - `include: pad_vias` recreates exposed-pad vias;
  - `fitVias` grows copied vias to the board minimum;
  - re-runs skip items already present, and `replaceExisting` also replaces
    zones and rule areas;
  - shorts are no longer hidden by connectivity re-netting;
  - copied copper is clearance-checked, and `skipConflicting` drops offenders;
  - orphans say why they dangle.

  On CD_Mainboard the scoped transplant matched all 134 pads and finished
  with 0 DRC errors.
- **`group_components`** is implemented with `PCB_GROUP`.
- **`sync_schematic_to_board` accepts `removeExtra` and `updateFootprints`**,
  the names this fork used before the upstream merge, as aliases of
  `deleteUnusedFootprints` and `replaceFootprints`. The upstream sync (above)
  replaced the fork's own version; footprint swaps are now opt-in, as in
  KiCad's F8.
- **Label `scope: "auto"`** on `batch_connect`, `batch_add_and_connect` and
  `connect_to_net` places a global label when the net already exists on
  another sheet.

- **`add_gnd_stitching_vias`: `verifyWithDrc`.** The placement check knows the
  net-class clearance only, so custom `.kicad_dru` rules (a 0.6 mm
  field-I/O separation, say) were broken by two vias on a real 4-layer board.
  With `verifyWithDrc: true` the tool writes a copy of the board with its
  `.kicad_pro` and `.kicad_dru` to a temporary folder, runs
  `kicad-cli pcb drc --refill-zones` on it and takes back every placed via
  that a clearance-type violation names; `summary.drc_rejected` lists them with the rule. kicad-cli
  lists at most 199 violations of one type, so while a via-related type comes
  back at that limit DRC runs again without the vias already taken back
  (`summary.drc_runs`); a limit filled by older violations is named in
  `summary.drc_note`. On a kicad-cli without `--refill-zones` (before KiCad
  10, probed as `run_drc` does) violations against zone fills are skipped and
  the note says so. A run that writes no report puts kicad-cli's own message
  in the note. The DRC runs get 480 s together; past that the vias still on
  the board stay and the note says to run `run_drc`. The rules come from the
  `.kicad_pro` and `.kicad_dru` on disk, so save the project first if they
  changed in this session. The tool now has the long command timeout on the
  Node side. Default off.
- **`add_gnd_stitching_vias` refuses a via below the board's minimums.** A
  `viaSize`, `viaDrill` or annular ring under Board Setup > Constraints breaks
  a rule at every via at once, so the call fails before placing anything and
  names the minimums. The 0.6/0.3 mm default is refused the same way on a
  board that asks for more.

- **`summarize_vias` and `summarize_net_copper` work over IPC.** With KiCad
  running and the board open, both read the board from KiCad through the IPC
  API and return the same results as the `pcbnew` path. `analysis_geom.py`
  no longer imports `pcbnew` when it loads, one step towards KiCad 11, which
  has no SWIG bindings (#681).

- **`audit_via_nets` no longer needs `pcbnew`.** It compares two saved board
  snapshots, the file on disk and another file or a Git revision, by reading
  the board files directly instead of loading them with `pcbnew.LoadBoard`.
  Boards in KiCad 9's net-code format and KiCad 10's net-by-name format are
  both read; KiCad 5 boards are refused with an error (#681).

### Removed

- `add_component_annotation` (use `add_board_text`). It had no
  implementation. (`export_position_file` and `export_vrml`, removed here at
  first, are kept as the working wrappers upstream added.)
- MCP resources whose commands did not exist: component groups and
  visualization, board and component 3D views, library component details,
  project properties and project files. The other component, library and
  project resources now call existing commands.
- A test now fails if TypeScript calls a command Python does not route.

### Bug Fixes

- The exact clearance check accepts a gap exactly on the rule (KiCad's DRC epsilon) and prints
  five decimals: "gap 0.15 < 0.15 mm" rejections are gone (MCP_ISSUES #110).
- `route_nets` congestion on the refined half-step grid samples the coarse congestion map
  instead of ignoring other nets' new routes, and the route footprint margin is 0.3 x grid +
  5 um (MCP_ISSUES #121).
- **`via.GetWidth()` without a layer no longer wedges the worker (MCP_ISSUES #112)**: the
  worker disables wx assertions (the invisible modal assert dialog was the hang) and
  `PCB_VIA.GetWidth()` without a layer returns the top-layer width; the program's reply says
  to pass a layer.
- **Reloads inside a program (MCP_ISSUES #113)**: `reload_board`, `discard_or_reload` and
  re-opening the same board drop the program's unsaved edits instead of saving them first,
  clear `mutated` and rebind `board`. A program also starts with every operation on the loaded
  board, and reloads a board whose file changed on disk while memory had no unsaved edits.
- **`save: false` is honoured (MCP_ISSUES #114, #123, #107)**: an operation that writes the
  board file inside a `save: false` program gets the file put back (`boardFileRestored`);
  operation replies say `saved: false` with `savePending` while the save is deferred; a dry run
  that rips up and restores no longer counts as a board edit.
- **`remove_items` is loud about skipped items (MCP_ISSUES #87, #111, #129)**: `skipped` with
  `locked`, `wrongKind` and `notFound` counts and reasons, `success: false` when nothing was
  removed, and a program warning.
- **`restart_worker` refusals are loud (MCP_ISSUES #122)**: the message starts with
  `NOT RESTARTED:`, the reply has `notRestarted: true` and the unsaved edits, and the next
  reply of any tool repeats it for 30 minutes.
- **Rule changes reach the clearance checks (MCP_ISSUES #120)**: after `create_netclass`,
  `set_board_rules`, `set_neck_down` and the other rule tools the net-class caches are cleared
  and resynchronised; KiCad's DRC engine keeps the old rules until a reload, so own-clearance
  lookups use only local overrides and the project files from then on.
- **Real opens past the 499 cap (MCP_ISSUES #104)**: when kicad-cli stops at 499 unconnected
  items, `realOpens` falls back to the board's connectivity count with `capped: true`, and
  `run_drc` reports `unconnectedCapped` and `boardUnconnected`.
- `move_components`: a move with only `x` (or only `y`) now moves the part along that axis, and `dx`/`dy` add to a given `x`/`y`. A move with nothing to change is an error instead of a silent no-op. (MCP_ISSUES #96)
- `check_courtyard_overlaps`, `move_components(dryRun)` and the real move no longer disagree about rotated parts: bounding boxes are no longer used. (MCP_ISSUES #91, #134)
- `place_power_stage` no longer leaves 0.1 mm courtyard overlaps.
- `cleanup_dangling`:
  - Removes stale fan-out chains (`staleFanout.chains`).
  - Rolls back a net whose connectivity gets worse (`netsSkipped`).
  - `dryRun` always succeeds.
  - An unsaved result is reported as `saved: false` / `saveDeferred: true` (MCP_ISSUES #127,
    #106, #123).
- `power_corridors`: the cut around escape pins is widened by the escape reach. Before this
  fix, corridors still covered the escapes (MCP_ISSUES #103 review).
- `search_jlcpcb_parts` / `get_jlcpcb_part` fall back to the jlcparts cache when the server's
  parts database is empty (C114409 and C9006 were "not found" because the database was empty
  and the cache keys LCSC numbers as integers), and a database download whose swap is blocked
  by another server process copies into the live database instead of leaving it empty
  (MCP_ISSUES #130).

- Schematic field angles that are not a multiple of 90 degrees are rejected (fields are only drawn
  horizontal or vertical) instead of being stored; the reply is the full JSON object.
- **Orchestrated `autoroute` with `forbidRegionsForNets` raised a NameError** while sorting the
  regions into hard and soft keepouts (it read an undefined `entry`); it now reads the region's
  own nets.
- **A* tools resolve netclass patterns the way KiCad does (MCP_ISSUES #72).** `route_connection`,
  `route_nets`, `fanout_to_planes`, the escape tools, `drop_plane_vias` and every other user of
  the copper rules matched `netclass_patterns` with `fnmatch` only, so regex patterns such as
  `\+3V3` never matched and power nets were routed at the Default width (0.15 mm instead of 0.2
  / 0.3 mm) with Default vias. One resolver (`python/utils/netclass_match.py`) now asks pcbnew
  (`NET_SETTINGS.GetEffectiveNetClass`) when the board carries the project's classes and
  otherwise matches like KiCad 10: an anchored regex (literal braces, the match must start at
  0) or an anchored wildcard, case-sensitive, every matching class merged by priority. Router
  vias on power nets now come at the class via size and drill. The diff-pair gap lookup of the
  impedance tools uses the same resolver.
- `autoroute {attempts: N}` runs N real Freerouting processes again (MCP_ISSUES #71, spec 2.5).
  `collapse_pass_only_attempts` merged attempts on the fast build into one run on the
  assumption that Freerouting is deterministic; runs bounded by time are not. Each attempt now
  gets the thread budget (cores, or `KICAD_MCP_WORKER_THREADS` in a pool job) divided by the
  attempts running at once and its own outputs (one shared read-only DSN); without
  `passes`/`maxPasses` the orchestrated attempts are bounded by the time budget. Orchestrated attempts are each imported into their
  own board copy and graded by real opens, then DRC errors, then under-width power copper;
  `attempts[]` lists every score (also for a single attempt; it was `None`) and `job_status`
  reports each grade as it finishes. Orchestrated runs default to cores / 4 attempts (at most
  4) for a whole board, cores / 6 (at most 3) for a region or net subset.
- `autoroute` no longer routes whole power nets at the neck width (MCP_ISSUES #69, spec 2.1):
  `autorouter.start_necked` defaults to false, and with Freerouting 2.6.1-fast.2 each net class
  necks to its own width (`neck_width_by_class`: its `neckDown` setting, else half its track
  width, not below the board minimum) instead of the narrowest width of the design. The
  `set_neck_down` rules are left out of the `.kicad_dru` copy Freerouting reads, which applied
  their minimums everywhere (#56). `routerSettings` override every default.
- No vias in SMD pads from `autoroute` (MCP_ISSUES #73, spec 2.3): the fast build gets
  `autorouter.via_in_pad=false` and `via_touching_pad=false` (it took them from the board's own
  vias), and the DSN carries `(control (via_at_smd off))`.
- `autoroute` keeps tracks off inner plane layers by default (MCP_ISSUES #67, spec 2.2): without
  `signalLayers`, inner layers whose filled zones cover at least 50 % of the board are left off
  (`layers.leftOff`; `autoSignalLayers: false` keeps every layer), and a plane layer that still
  carries track is reported.
- Hole clearance in Freerouting results (MCP_ISSUES #56, spec 2.9): via padstacks whose ring is
  too narrow for `min_hole_clearance` at the smallest copper clearance are exported larger by the
  shortfall and scaled back in the session before the import.
- Clearance slivers at solder-jumper pads (MCP_ISSUES #74): custom pad polygons are exported
  5 um larger, covering the chords KiCad's DSN export cuts into their arcs.
- `autoroute`'s command timeout follows the job budget: orchestrated runs add the default
  attempts, the grading of each attempt, `repairDrc` and `postImport`; `async` calls return at
  once.
- `routerSettings` keys starting with `autorouter.` were not recognised as the caller's own
  (the `router.` prefix strip also hit `autorouter.`), so `stopWhenUnroutedStallsFor` could
  override an explicit `autorouter.stagnation_pass_limit`.
- **`route_nets` / `route_connection` copper that failed KiCad DRC (MCP_ISSUES #57, spec 2.10).**
  A new via's own drill now keeps `min_hole_clearance` from other-net copper (a 0.5/0.25 via
  with a 0.12 mm class clearance sat 0.245 mm from tracks against a 0.25 mm rule); the exact
  check demands 1 um more than every rule; the copper as written is re-checked with the
  project's `.kicad_dru` clearance rules and the pads' own clearances, and reverted
  (`route_connection`: `drcCheck`) or rejected per net (`route_nets`) when it fails. The
  neck-down is the net's own class's (`neckDown` of Default no longer narrows a USB90 net) and
  applies only within `withinMm` of the net's pads. The `route_nets` bridge timeout adds 180 s
  for the write, checks and audit after `maxSeconds`.
- **`route_connection` IndexError (MCP_ISSUES #25).** Copper of the start ending right on the
  search window's edge put a start anchor on the blocked border ring, and expanding it stepped
  off the grid (`IndexError: index out of range` on the last layer). Such anchors are now
  outside the window and the core search skips border starts.
- **Via-in-pad detector: rounded-rect pads were taken as their bounding rectangle**, so vias beside
  a rounded corner were reported as touching the pad (60 false positives on one lab board).
  Rounded-rect, chamfered, custom and trapezoid pads now use KiCad's exact copper polygon, and a
  via counts as touching only when it overlaps the pad by more than 1 um. This affects
  `via_in_pad`, `fix_via_in_pad`, the run_drc / fab_package counts and route audits.
- **`check_current` no longer reports NO PATH when a track crosses a same-net pad without ending
  on it (MCP_ISSUES #75).** The lab checker joined tracks to pads only at track ends, so
  CHG_PMID U101.23 -> C103.1 read "NO PATH" on two boards where DRC said connected. The copper is
  now a union, so any overlap joins.
- **`add_via` takes `size` / `drill` and defaults to the net class via of its net (MCP_ISSUES
  #62).** It used the board's current via size, so a PWR_HI net got 0.5/0.25 instead of the
  class's 0.8/0.4, and code that passed `size` / `drill` failed. The class is resolved through
  `copper_geometry.Rules` (the project's net classes and patterns); the reply's `sizedBy` says
  which.
- **`move_component`, `place_component`, `place_component_array`, `add_mounting_hole`,
  `add_board_text`, `add_board_outline` and `set_board_size`: `position.unit` / `unit` is
  optional and defaults to mm (MCP_ISSUES #62).** `move_component(position={x, y})` failed
  with "'unit' is a required property" although every other tool defaults to mm.
- **`place_supporting_parts` no longer refuses the whole call when one listed part has no net it
  can anchor to (MCP_ISSUES #65).** R116-R118 and C118/C119 of a compensation network stopped
  the converter block; such parts are listed in `skipped` with the reason and the others are
  placed. A listed part off the `pin` override's net is skipped the same way.
- **Overlap checks compare courtyards on the same board side only; through-hole pins count on
  both sides (MCP_ISSUES #63).** Bottom FFC connectors were reported overlapping 27 top-side
  parts, and `check_placement_clearance` reported body and pad clearance between F.Cu and B.Cu
  pads. Fixed in `check_courtyard_overlaps` and `check_placement_clearance` (an opposite-side
  pair is reported only when a through-hole pin meets the other courtyard or pads, with
  `throughHole: true`), in the collision feedback of `move_components`, and in the placement
  tools (`resolve_overlaps`, `place_supporting_parts`, `transform_group`), which now treat a
  through-hole part's pins as obstacles on the other side too.
- **`check_mechanical` measures an overhang as the depth of the courtyard outside the board
  polygon (MCP_ISSUES #55).** J401 in a board notch was given 90.955 mm (a bounding-box ray
  across the board); on BC_Player_v2 it now gets 7.595 mm, J1101 still 3.25 mm. Notches and
  cutouts count as outside, and each overhang also reports `outsideAreaMm2`.
  `resolve_overlaps` uses the same measure.
- **`sync_schematic_to_board {deleteUnusedFootprints: true}` deletes footprints whose symbol was
  deleted (MCP_ISSUES #54).** A footprint that still carries a symbol path whose symbol no
  longer exists is deleted, even when its pads just lost their nets in the same sync (20
  orphans were kept as "no pad with a net") or it is excluded from the BOM. Board-only now
  means the board-only attribute or no symbol link at all; mounting holes placed on the board
  (no symbol path) are still never deleted (Part 4 #10).
- **`cleanup_dangling {replaceCornerVias}` no longer writes joints that short other nets
  (MCP_ISSUES #64).** Each track the joint moves is checked against other-net copper with the
  exact clearance model (net-class, `.kicad_dru` and own clearances, holes, board edge; the one
  `dedupe_tracks` / `widen_tracks` use); when a joint would come closer than allowed and the
  track was not already that close, the via is kept and listed in `cornerViasKept` (with the
  copper it would clash with and the shortfall); `keptCornerVias` counts them.
- **Python helper processes get the server's `sys.path` explicitly (MCP_ISSUES #68).** Hosted
  under KiCad 10's bundled `python.exe`, which ignores `PYTHONPATH`, `autoroute`'s SES import
  worker failed with `ModuleNotFoundError: sexpdata` after the whole Freerouting run. Every
  Python child the server starts (the autoroute export/import worker, the `run_pcbnew_script`
  child, the isolated zone refill, the Python design-file loader, the `run_parallel` workers)
  now goes through `utils/py_subprocess.py`: a `-c` bootstrap puts the parent's `sys.path`
  (with the directory of the pcbnew the server loaded first) in front of the child's own before
  running the script, instead of relying on `PYTHONPATH` alone. The autoroute worker's first
  step (DSN export) now imports everything the SES import needs and the job fails at once,
  before Freerouting starts, with a clear message if the child environment cannot.
- `run_pcbnew_script`: `board.Remove(item)` in a script no longer breaks the script's later
  SWIG calls (MCP_ISSUES #31, #5r). The child process now uses the same guard as
  `kicad_execute` (moved to `utils/swig_remove_guard.py`): `Remove` on any container (board,
  footprint, group) detaches the item with its ownership left in KiCad; the reply
  counts them in `removeRedirected` with a warning naming `board.Delete(item)`.
- **Windows: every `subprocess` call also hides its console window itself** (upstream #577).
  The worker already patched `subprocess.Popen` process-wide (`utils.hidden_windows`), so the
  flashes upstream fixed were not seen here; upstream's per-call helper
  `utils.subprocess_flags.windows_no_console_flags` is now a second layer on every call in
  `python/`, so code that runs in a process that never installed the patch (a standalone script,
  a test) starts its children hidden too. The helper follows the fork's rules:
  `KICAD_MCP_HIDE_CONSOLE_WINDOWS=0` turns it off, and an explicit `CREATE_NEW_CONSOLE` /
  `DETACHED_PROCESS` request is honoured. `tests/test_subprocess_flags.py` checks every call site
  (and that no `from subprocess import ...` hides one) on every OS. The Node side keeps
  `windowsHideOption()`, which already covered every `spawn`/`exec`/`execSync`.
- **GUI driver: the destructive-label seed list ships with the Python code** (upstream #412). The
  list was duplicated between `gui_driver.py` and `docs/gui_destructive_seed.txt`; it now lives
  only in `python/resources/gui_destructive_seed.txt` and is read at runtime (a UTF-8 BOM is
  ignored). A missing or unreadable file no longer stops the worker at startup: the error is
  logged and `kicad_gui_tree` replies with a warning that destructive flagging is unavailable.
- The symbol-library warm-up thread no longer slows down real work: it parses the next library
  only while no command or async job is running (`utils/foreground.py`). Before, it held the
  Python GIL for the first minutes of a fresh worker and geometry-heavy tools (completion
  windows, escape planning, power checks) ran about 50 times slower.
- `fab_option` in `utils/via_in_pad.py` is one function for both callers: the via-in-pad audit
  and `fab_package` pass the counts and hits, `fix_via_in_pad` passes the number of vias left in
  pads; the reply always carries the POFV option, the cost note by layer count and a short note.
- **`board.Remove()` in a `kicad_execute` program no longer breaks the worker for the rest of
  the session** (MCP_ISSUES #45). While a program runs, `Remove` detaches the item with its
  ownership left in KiCad (KiCad's own `Remove` hands it to Python, which frees it); re-adding
  works, and the reply warns and points at `kicad.remove_items`. A program whose operation
  reports a bare SWIG proxy is stopped instead of editing on in a damaged process; its edits are
  saved first, then the worker is restarted. `kicad.restart_worker()` inside a program explains
  that it is a server tool.
- **`widen_tracks` crashed with `OverflowError: cannot convert float infinity to integer`
  (MCP_ISSUES #43).** A segment with no other-net copper, hole or board edge within reach got an
  unbounded half-width (`inf`), and rounding it down to `stepMm` raised, killing the whole call
  (`widen_tracks {nets: ['+3V3'], ...}` on BC_Player). Such a segment now goes to `targetWidth`;
  a NaN counts as blocked. `.kicad_dru` clearances that overflow to `inf` are ignored.
- **`route_connection {from: pad, to: {plane}}` answered "already reaches the plane" for a pad in
  an unstitched pour island (MCP_ISSUES #46).** It trusted the existing zone fills: C534.2, moved
  into a small F.Cu GND island with no via, still touched the island's stale fill that once
  reached a stitching via. Before answering `alreadyConnected` it now refills the net's zones in
  memory and checks KiCad's connectivity the way `why_unconnected` does (the pad's island must
  hold zone copper on the plane layer); if not, it routes to the plane and places the via (a note
  says a stale fill joined them). The fills are put back afterwards, so a dry run leaves the
  board unchanged.
- **`fab_package` ignored `boardPath` when `projectPath` was also given (MCP_ISSUES #49).** It
  built the whole package (Gerbers, BOM, CPL, report) from the project's own board, e.g. the
  unpanelised design instead of `panel/BC_Panel.kicad_pcb`, and still answered
  `readyToOrder: true`. An explicit `boardPath` now always wins (`resolve_project_files`); the
  schematic still comes from `schematicPath` or the project, and the reply's message starts with
  the packaged board's file name. `project_status` and `check_3d_models` already preferred an
  explicit board.
- **`fab_package` zipped every file in `outputDir/gerbers/`, stale ones included (MCP_ISSUES
  #50).** After a panel run, the next run's zip held both boards' Gerbers (32 files) and
  `counts.gerberFiles` counted them all. Each run now plots into a fresh staging folder, removes
  from `gerbers/` only the files earlier runs of this tool wrote there (listed in
  `gerbers/.fab_package_files.json`, plus the board's own `<board>-*` plot files), moves its own
  files in, and zips and counts only those. Any other file left in `gerbers/` is named in a
  warning, never deleted or zipped.
- `place_supporting_parts` said only "Would place 0 of 1" when nothing fit. It now returns
  `failed: [{ref, pin, reasonCode, reason, bestRejectedSpot}]` and puts the first reason in the
  message: `zoneTooSmall` (zone and courtyard sizes per rotation), `zoneOutOfReach`,
  `outsideZone`/`outsideBoard`, `courtyard` (the blocking refs) or `copper` (the other-net items,
  `avoidCopper`). `bestRejectedSpot` is the least-bad candidate (`x`, `y`, `rotation`, `side`,
  `blockedBy`, `overlapMm2`, `copperItems` or `outsideMm`). The BC_Player repro (`C534` into a
  1.75 x 2.1 mm zone at U505) now reports a U505_OA track under every courtyard-clear spot. A zone
  whose free range falls between grid points is now searched off-grid instead of failing. The
  `unplaced` key stays (ref and reason only) for programs that read it (MCP_ISSUES #47).
- `move_components` / `place_relative` name the parts that gained a collision in the message
  (`C3 overlaps U1`, `leaves the board`, `enters a keepout`), also when `rejectOnCollision` undid
  the batch.
- `import_lcsc_footprint` says whether the STEP model was written (MCP_ISSUES #52): every reply
  carries `model: written | none | failed | notRequested` (`modelError` for a failed download)
  and the message says it ("no 3D model (EasyEDA has none for this part)"); a list reply counts
  them in `models` and names the parts without one ("3D models: 3 written, 1 none (C19271988)").
  C19271988 used to report "Wrote ... (4 pads)" like the parts that got a model.
- `attach_lcsc_models` reports a part EasyEDA has no 3D model for as skipped with `model: "none"`
  (counted in `counts.noModel` and named in the message), not as a failure; every result carries
  `model: written | computed | none | failed`. A footprint `import_lcsc_footprint` wrote whose pads
  were renumbered (MP/SH, stacked pads, symbol pins) no longer fails the number match: it is
  matched by position (`match.method: "position"`).
- **Every rectangle parameter takes both spellings (MCP_ISSUES #34).** `run_drc {region}`,
  `unroute`, `cleanup_dangling`, `place_supporting_parts {zone}` and the other region tools took
  `{x1, y1, x2, y2}`, while `query_region`, `net_report` regions and `get_board_2d_view` took
  `{x0, y0, x1, y1}`: `x1` was the left edge in one tool and the right edge in another. All of
  them now accept either (`utils/rect_params.py`, `src/tools/rect-schema.ts`): the spelling is
  told apart by `x2`/`y2` versus `x0`/`y0`, corners may come in any order, and a mix of the two
  is refused with both spellings named instead of being guessed.
- `import_lcsc_footprint` rate limit: after 6 requests in a minute further requests now wait for a
  free slot (up to `maxWaitSeconds`, default 65 s: one window) instead of failing with "retry in
  44 s"; in a loop of 20 parts 19 used to fail. The MCP timeout of `import_lcsc_footprint` and
  `attach_lcsc_models` grows with the number of parts.
- `import_lcsc_footprint` canvas coordinates: an EasyEDA package whose origin lies outside its pads
  (C122837, TPS22965 UDFN-8, had its pads ~(914, -685) mm from the origin while the STEP model sat
  at the origin) is re-centred on the pad bounding box, with pads, holes, graphics and the 3D model
  moved together (`origin` in the reply). An origin inside the pads (JLC's centroid) is kept. Pads
  more than 50 mm from the origin are warned about; a 3D model that far away is reset to the
  footprint origin.
- `fab_package {handSolder}`: refs listed in `handSolder` always appear in the hand-solder file;
  DNP refs are marked DNP (and refs excluded from the BOM are noted) instead of being dropped, and
  listed refs that are not in the design are warned about. The hand-solder file has a `Note`
  column.
- **`kicad_execute {save:false}` followed by `autoroute` (or DRC, an export) ran on the stale
  file (MCP_ISSUES #36, #5n).** The program's rip-up stayed in memory, the job read the saved
  board, and only a warning said so afterwards. Commands that read the board file from disk
  (`autoroute`, `run_drc`, `get_drc_violations`, `fab_package` and the kicad-cli exports) are
  now refused while the loaded board has unsaved edits: inside a `save:false` program, or after
  such a program or a refused auto-save left `memChangesUnsaved` (what `is_dirty` reports). The
  call can pass `saveFirst: true` (save first through the guarded auto-save, then run; refused
  if the file changed on disk) or `allowStale: true` (run on the saved file, with a warning).
  The guard sits in the dispatcher (`utils/stale_board.py`), so classic tool calls and the calls
  a `kicad_execute` program makes are both covered; the TypeScript tools take the two
  parameters and pass them to the worker even when their handler builds its own parameters.
  A `save:false` program that saved explicitly and changed nothing afterwards no longer leaves
  the board marked unsaved.
- `place_supporting_parts` anchored a decap to the wrong pin when a strap shared the rail: U803
  (TCA9555) got pin 21 (A0, tied to +3V3_UI) instead of pin 24 (VCC). Decaps now go to the IC's
  supply pins on the net (`power_in`, else supply-like pin names; every pin on the net only when
  nothing is known), and `check_support_proximity` measures to those pins (BC_Player MCP_ISSUES
  #33).
- `place_supporting_parts {refs: "auto"}` gave every cap on a rail shared by several ICs to the
  biggest IC (signal net > same sheet > larger part): U103 took the buck's input caps C125/C129
  and U106's C134, U101 took U102's C144, U502 took U501's and U503's decaps, moved them away,
  and its closing audit (same rule) passed them. Ownership is now: the IC whose supply pin the
  cap is already within the limit of (never taken away), else the IC nearest the cap at call time
  (within `ownerRadiusMm`, default 3 x the limit; `respectCurrentOwner`), else the schematic
  numbering (same sheet, same 1xx block, closest number: C125 -> U104). `check_support_proximity`,
  `resolve_overlaps` and the closing audits use the same ownership (as at call time) and report
  `ownerBasis` (MCP_ISSUES #41).
- `find_panel_tabs` on a finished panel: seams are found from the outline itself (facing edges
  across an empty gap, the slots between tabs included), so a panel whose boards are already
  joined into one Edge.Cuts contour no longer needs `seam`; its tabs count as edge, and the
  panel's own mouse-bite footprints (MB*, MouseBite footprints, BOM-excluded rows of small NPTH
  holes) are no longer courtyard obstacles that blocked every existing tab span (MCP_ISSUES #37).
- `escape_audit` reported pins as boxed although the pad touched a filled same-net zone on its
  own layer; a pad whose edge meets the fill (thermal spokes, a pour edge across the pad) now
  counts as connected, not only one whose centre lies in the fill.
- `delete_trace {position}` deleted the nearest track without saying which, and raised on a
  position without `unit`. It now names the deleted item (uuid, kind, net, layer, endpoints),
  refuses when the nearest copper is farther than `tolerance`, and refuses ties (a joint, a
  duplicate) with the candidates. Same over IPC.
- `run_drc` refused with "No board is loaded" although it checks the saved file with
  kicad-cli: `boardPath` (or `projectPath`) now names the file, with no board in memory.
- `run_drc` placed `starved_thermal` (and other zone/pad violations) at the zone's first
  corner, often (0, 0); they are now placed at the pad.
- **`route_connection` ignored hole clearance (MCP_ISSUES #20).** Paths kept the copper
  clearance but ran tracks 0.07-0.2 mm from other nets' via drills, while DRC requires
  `min_hole_clearance` (0.25 mm). The A* grid and the exact check now treat every via and plated
  pad drill as a hole: tracks and new vias keep `min_hole_clearance` from other nets' drills, and
  a new via keeps `min_hole_to_hole` from every drill (any net). The values come from the
  `.kicad_pro` design rules (else the board's design settings), raised by unconditional
  `hole_clearance` / `hole_to_hole` rules of the `.kicad_dru`. This applies to every A* user
  (`route_connection`, `route_bus`, `route_nets`, `route_diff_pair`).
- **The router put a via in the middle of a 0402 pad (MCP_ISSUES #17).** When the path changed
  layers at an endpoint, the via could be centred in the SMD pad. A via annulus may no longer
  overlap an SMD pad of the net being routed: the path fans out to just outside the pad first.
  `allowViaInPad: true` (route_connection, route_nets, route_diff_pair) restores via-in-pad.
- **`route_nets` left out nets with nothing to route (MCP_ISSUES #35).** The reply now has a row
  for every requested net: `routed` / `partial` / `rejected` / `failed` (with a `reason`),
  `alreadyConnected`, or `nothingToRoute` (a single pad, no pads, or connected only through
  locked copper, with a hint to pass `includeLocked`), plus `netsByStatus` naming every net per
  status.
- The A* path straightening no longer cuts back through cells the search avoided because of a
  soft cost (it only treated hard obstacles as blocked).
- `route_connection` no longer reports "the start side is boxed in" for a whole-board search
  (the window border is never reachable there).
- **`fanout_to_planes` put the stubs of B.Cu pads on F.Cu.** `PAD.GetLayer()` reports F.Cu
  for the pads of a flipped footprint on KiCad 10; the pad's layer is now read with
  `IsOnLayer`.
- **Rule areas inside footprints were ignored by the via placers.** `BOARD.Zones()` does
  not list footprint zones, so `fanout_to_planes` (and the new `drop_plane_vias`) placed
  vias inside a module's own keep-out, such as the BT antenna keep-out of an RF module.
  Footprint rule areas are now included.
- `sync_schematic_to_board` with `deleteUnusedFootprints: true` no longer deletes board-only
  footprints (board-only or exclude-from-BOM attribute, no symbol link, or no pad with a net:
  mounting holes, fiducials, logos); they are listed in `footprints_kept_board_only`. A list of
  references deletes exactly those (MCP_ISSUES Part 4 #10: 23 mounting holes were deleted).
- `add_drc_rule` measurement no longer reports a valid rule as rejected by KiCad when its condition
  matches more than ~200 items (the probe's assertions crowded the canary out of kicad-cli's report).
- **`tidy_silkscreen` honours `limit` on every list.** It listed 130 hidden
  references even with `limit: 3`; `hidden` and `unresolved` are now cut to
  `limit` (default 10, was 50 for moves only) with `hiddenCount` /
  `unresolvedCount`.
- **`query_region` default limit 30 (was 60).** A truncated table adds `byNet`
  counts of everything in the window, so the omitted rows are still accounted
  for.
- **`edit_component` is auto-saved like other board edits.** It was missing
  from `_BOARD_MUTATING_COMMANDS`, so a footprint swap or value change
  reported success but reached the board file
  only on an explicit `save_project`, unlike `place_component` or
  `delete_component`.
- **`group_components`: a footprint moved out of an unnamed group is named
  by its uuid** (from upstream #407). This fork already had its own
  `group_components` (it extends an existing group of the same name and moves
  footprints out of another group), so upstream's narrower implementation was
  not taken; only its uuid labelling for unnamed groups, including KiCad 10's
  `EDA_GROUP`, was folded into `movedFromOtherGroup`.
- **`replace_component` treats a blank or whitespace-only `newFootprint` or
  `newValue` as absent** (from upstream). Upstream turned `replace_component`
  into an alias of `edit_component`; this fork keeps its own command, which
  also keeps pad nets, custom fields, side and schematic link, so only the
  blank-field handling was taken.
- **Symbols were taken from an older KiCad install.** KiCad 10's global
  `sym-lib-table` is a single `Table` row; the loader did not follow it and
  fell back to a KiCad 8 table. Sheets got KiCad 8 symbols, with different pin
  positions (TPS22917 QOD on the CT row, a shorter solder jumper), renamed
  pins (USB-C `SH` became `S1`), `lib_symbol_mismatch` on every symbol, and
  "not found" for symbols new in KiCad 10 (RP2350B, TPS22810DBV). The loader
  now reads the newest global table and follows nested tables.
- **Embedded symbols are copied verbatim** from the library, and pin
  positions are computed from that text.
- **`extends` chains of any depth are flattened** the way KiCad does on save.
  Two-level chains (APS6404L-3SQRx-SN, THVD1450D) used to embed flat, without
  unit sub-symbols, and broke every later call on the sheet.
- **A failed placement leaves the sheet byte-identical.** Failed placements
  used to write orphan instances.
- **`batch_add_and_connect` reports why each component failed.**
- **KiCad files are read as UTF-8 on Windows**, including inside kicad-skip.
  Non-ASCII library text no longer raises `UnicodeDecodeError`.
- **Schematic writes are atomic** (temp file and `os.replace`) and keep the
  file's line endings.
- **A command timeout no longer kills the Python worker mid-write.** The
  worker finishes, its late reply is discarded, and only a worker still busy
  after the grace period is restarted. A timeout used to leave a
  `.kicad_sch` at 0 bytes.
- **`batch_connect(replace=true)` removes global and hierarchical labels**,
  not just local ones, and the old auto-drawn wire to another pin's label.
- **`relabel_net` no longer renames unrelated local labels** with the same
  name on other sheets.
- **Deleting a component removes the wires left dangling** on its pins
  (`deleteAttachedWires`), trimming back to the nearest junction.
- **The PWR_FLAG warning only names nets that need one**: a `power_in` pin and
  no `power_out` pin anywhere in the hierarchy.
- **Auto-wiring never draws diagonal wires.** It uses a straight or Z-shaped
  route, or places a label, and moves labels off reference/value text on
  two-pin parts.
- **Tools no longer refuse to save their own board writes.**
  `sync_schematic_to_board`, `refill_zones`, `import_svg_logo`, `autoroute`,
  `import_ses`, `set_board_origin` and `hierarchical_place` refresh the
  in-memory board and its file hash after writing the `.kicad_pcb`.
- **`create_netclass` takes wildcard `patterns`** besides `nets`, refuses a
  via whose drill is not smaller than its diameter, and reports which board
  nets each name or pattern matched, warning with the hierarchical name
  (`+5V` -> `/Power/+5V`) when one matches nothing. `nets` are written as
  upstream writes them (literal patterns plus assignments).
- **`export_dsn` falls back to the saved board** when the in-memory export
  fails, and reports a reason. The rule-area outlines KiCad's exporter drops
  are appended on either path, and by the orchestrated autoroute's worker.
- **`download_jlcpcb_database` no longer fails with `WinError 32`.** The new
  database is built in a temp file and swapped in with retries. If another
  process holds the file, the new database is parked and installed on the
  next open, and the error names the holder.

- **`add_sheet_pin` puts the pin name inside the sheet box.** It wrote the
  text justification the wrong way round for pins on the right, left and
  bottom edges. KiCad then drew those names outside the box, on top of the
  wire that connects to the pin. KiCad itself writes right-edge (angle 0)
  and top-edge (angle 90) pins with `justify right`, and left-edge (angle
  of 180) and bottom-edge (angle 270) pins with `justify left`, so the text
  runs from the pin into the box. The tool now does the same. Connectivity
  is unchanged. Pins written before this fix keep the old justification
  until they are edited in KiCad or added again.

- **`add_gnd_stitching_vias`: no via on top of an existing drill.** A GND via
  is no copper obstacle for a GND stitching via, but its drill is: a new via
  could land on an existing GND fan-out via, two drills 0 mm apart. New vias
  now keep the board's hole-to-hole minimum from every existing hole, same-net
  vias and through-hole pads included.

- **`export_bom` leaves out footprints marked "Exclude from bill of
  materials".** Mounting holes, logos, test points and other footprints with
  that attribute were listed in every format, while KiCad's own BOM leaves them
  out. They are now skipped before grouping, and the reply's
  `excludedFromBom` lists their references. On the KiCad 10 demo boards the
  BOM now matches `kicad-cli sch export bom`.
- **`export_bom` writes a grouped row's references as text.** With
  `groupByValue` (the default), the CSV, XML and HTML files held Python list
  syntax such as `['C2', 'C3']`, which a spreadsheet or a fab-house BOM upload
  reads as one designator. They now read `C2, C3`. HTML cells are escaped, so a
  value such as `<1R` no longer breaks the table. JSON keeps `references` as a
  list.
- **`set_design_rules` keeps the default track width and via size after a
  save.** They were written only to the editor's custom track and via size,
  which KiCad never saves, so a reopened board was back to its old defaults.
  They now also go to the Default net class, both in the open board and in
  the `.kicad_pro`, which is what a reopen in KiCad, kicad-cli or a new server
  process reads. If either half can't be applied, the reply says so in a new
  `warnings` list.
- **Board tools refuse layers the board doesn't have.** `add_copper_pour`,
  `route_trace`, `route_arc_trace`, `route_differential_pair`, `add_board_text`
  and `set_active_layer` accepted any layer name KiCad knows, so on a
  two-layer board a pour, track or text on `In1.Cu` reported success and was
  saved on a layer the board doesn't have. They now refuse a layer that isn't
  enabled on the board, user layers such as `User.1` included, with an error
  that says so.
- **`add_mounting_hole` keeps holes out of the BOM and position files.** Its
  holes were listed as parts in pick-and-place files and BOMs. They now carry
  the same "exclude from BOM" and "exclude from position files" attributes
  as every footprint in KiCad's `MountingHole` library.
- **`check_courtyard_overlaps`: virtual rotations turned the wrong way.** A
  `[x, y, rot]` placement rotated the courtyard clockwise on screen, but KiCad
  turns footprints counter-clockwise, so a courtyard that is not centred on its
  anchor (a connector with pin 1 at the origin, a fuse clip, an axial part)
  was checked on the wrong side of the anchor: real overlaps were missed and
  false ones reported. The comment claimed the direction did not matter.
- **`create_netclass` / `assign_net_to_class`: bare names find root-sheet
  nets.** A local label on the root sheet (the `batch_connect` default) gives
  the board net `/NAME`, so `nets: ["GND"]` assigned nothing ("nets not on the
  board"). A name that is not on the board now resolves to `/NAME` when that
  exists; the result lists the board names, each once even when both `GND`
  and `/GND` were passed.
- **`autoroute`: tracks along the board edge kept the copper-to-edge
  clearance.** The exported DSN grew hole keepouts by the board's
  copper-to-edge clearance but left the outer boundary as is, so Freerouting
  routed tracks within the track clearance of the outline and DRC reported
  `copper_edge_clearance`. A convex outline (rectangle, rounded rectangle) is
  now inset by the difference; a concave one (an L-shaped board), or one with
  a pad inside that band (card-edge fingers, castellated holes), is left to
  the DRC as before.
- **`add_gnd_stitching_vias`: vias next to pad corners and in rounded board
  corners.** Pads were modelled as a circle of half their longer side, which
  leaves the corners of a rectangular pad outside it, so vias were placed
  0.1 mm from them. They now use half the diagonal. The edge guard used only
  the outline's bounding box, so a via could land inside a rounded corner;
  candidates are now also checked against the real Edge.Cuts outline.
  `edgeMargin` is now the gap from the via's copper to the edge (it was
  measured to the via centre), so both checks use the same distance and the
  outer grid row is kept on a real outline.
- **`batch_connect`: PWR_FLAG warning on flagged rails and on signals.** The
  warning matched flags only against labels of the current batch, so a rail
  flagged in an earlier batch (or through a stub wire) was reported again by
  every later batch. A flag now counts wherever it sits on the sheet, joined
  by wires end to end or through a T-junction. Rails are recognised by name
  shape (`+12V`, `+3V3_A`, `+5VA`, `GND_ISO`, `VDD_IO`, `VIN`) instead of a
  substring test that also caught `LED_PWR` or `VIN_SENSE`; a rail name
  followed by a signal word (`GND_SENSE`, `VCC_EN`, `+5V_PG`) is a signal.
- **`batch_add_components`: placed power symbols showed their `#PWRnn`.** Field
  auto-placement moved Reference/Value with `visible=True`, which removed the
  library's `(hide yes)`; every power symbol's reference appeared on the
  sheet (79 on one board). Moving a field now keeps its visibility, and power
  symbols keep the library's field layout.
- **`add_gnd_stitching_vias`: vias renamed to +12V / +3V3 on a 4-layer board.**
  A via with no track takes the net of the zone fill it sits in when KiCad
  rebuilds connectivity, unless it is a "free" via. Placed into the existing
  fill of an inner power plane, a GND stitching via became a +12V via on the
  next save (81 of 199 on one board). Stitching vias are now free, as KiCad's
  own via stitching makes them.
- **`add_gnd_stitching_vias`: vias inside keep-outs.** Rule areas that forbid
  vias (antenna or module keep-outs) were ignored, and DRC reported "items not
  allowed". Candidates inside such an area are skipped, including the rule
  areas that come with a footprint (such as `RF_Module:ESP-12E`'s antenna
  keep-out).
- **`move_component` accepts the flat `x`/`y` its schema declares.** The tool
  schema sends `x` and `y` at the top level, but the handler only read a
  nested `position`, so every move made that way was refused, and a `position`
  without a `unit` failed with `KeyError: 'unit'`. Both forms now work, with
  `unit` defaulting to millimetres. With KiCad running, a move that gave no
  position no longer lands the part at (0, 0) and reports success: it is
  refused.
- **`export_bom` writes CSV and HTML for a board with nothing to list.** A board
  whose footprints are all excluded from the BOM, or that has none, failed with
  "list index out of range". The file is now written with the same column
  headers a non-empty export has.
- **`export_pdf` reports a plot that produced nothing.** Asking only for layers
  that don't exist returned success with an empty PDF. It now fails with "No
  layer was plotted", and a failed plot step is reported instead of ignored.
  An output name such as `board.PDF` is no longer turned into `board_PDF.pdf`.
- **`run_drc` fails when the text report can't be written.** The report step's
  result was ignored, so a `reportPath` that couldn't be written still came
  back as success with no report. It now fails with the reason, and the
  report's folder is created if it doesn't exist.
- **`connect_to_net` connects a sub-sheet pin to a global net.** It always
  placed a local label, so a pin on a sub-sheet connected to a net that the
  project names with a global label ended up alone on a sheet-local net (for
  example `/RP2040/in2`), and KiCad's ERC reported `same_local_global_label`.
  When any schematic in the project folder already has a global label of that
  name, it now places a global label. The reply's new `label_type` field says
  which kind was used.
- **`rotate_component`'s JSON-RPC description says the angle is absolute.** It
  said the rotation was added to the current one, while both backends set the
  angle outright: a part at 90° with `angle: 45` ends at 45°, not 135°.
- **`add_board_text` and `place_component` accept the flat `x`/`y` their
  JSON-RPC schemas declare.** Both handlers only read a nested `position`, so a
  call with `x` and `y` was refused. `place_component` also reads the
  `footprint` parameter, and over IPC `componentId` is now the footprint to
  load, as the tool schema says, instead of being used as the reference. The
  IPC `add_board_text` refuses an unknown unit instead of reading it as mm.
- **A `boundingBox` in mil is read as mil.** `query_zones` read any unit other
  than mm as inch, and the IPC `query_traces` read mil as mm, so the box was
  1000 or 39.37 times too large.
- **`set_active_layer` works over IPC and explains itself on SWIG.** The SWIG
  board has no active layer, so the call always failed with an attribute
  error. It is now sent to the PCB editor over IPC, and without the editor it
  says that the board has to be open in KiCad with the IPC API enabled.
- **The IPC `add_mounting_hole` reads `position: {x, y, unit}`.** It ignored
  the position's unit and its nested form.
- **Routing between pads finds the pads.** Pad-based route points called
  `FindPadByName`, which KiCad's footprints don't have, so they always failed.
  A missing component or pad is now named in the error.
- **kipy loads on Linux systems with their own Python packages installed.**
  The server put `/usr/lib/python3/dist-packages` ahead of its own packages,
  so on Ubuntu with `python3-zstandard` installed, kipy picked up the system's
  copy and failed with "No module named 'zstandard.backend_c'", and the IPC
  backend couldn't load. The system's shared package folders now come last;
  pcbnew is still found there.
- **`create_project` with a `template` works, and copies the design
  rules.** It called `BOARD.SetLayerStack`, which pcbnew doesn't have, so
  every call with a template failed. MCP clients also couldn't send `template`,
  because the tool schema didn't declare it. The copper layers, layer names and
  layer types are now copied from the template board. The design rules and net
  classes are copied from the `.kicad_pro` next to it, where KiCad keeps them;
  DRC exclusions and a `.kicad_dru` are not copied.
- **Symbol search reads folder libraries.** `search_symbols`,
  `list_library_symbols` and `get_symbol_info` found nothing in a library that
  is a folder of `.kicad_sym` files (KiCad 10's unpacked `.kicad_symdir`
  format), because the folder was opened as a file. Each file in the folder is
  now read, and editing one is picked up on the next call.
- **The IPC `modify_trace` can pick a trace by `position`.** With KiCad running,
  only `traceUuid` was accepted, although the JSON-RPC schema also declares
  `position`. It now takes the nearest track or via within 1 mm, the same as
  the SWIG handler and `delete_trace`.
- **The IPC `route_arc_trace` reads each point's unit and draws on the
  requested layer.** With KiCad running, every point was read as mm, so a
  point in mil landed 39.37 times too far out. A missing point became (0, 0)
  and the call still reported success. Any layer other than F.Cu, B.Cu, In1.Cu
  and In2.Cu was drawn on F.Cu. Points now use their own unit, a missing point
  or an unknown unit is refused, and In3.Cu to In30.Cu are drawn where asked; a
  non-copper or unknown layer is refused.
- **`place_component` and `move_component` work on boards with renamed copper
  layers.** Both decided the side by comparing names with "F.Cu" and "B.Cu",
  but a board can rename them (KiCad's `pic_programmer` demo uses `top_layer`
  and `bottom_layer`). Placing on `bottom_layer` marked the footprint as back
  but left its pads and silkscreen on the front. Moving a part to `F.Cu` on such
  a board flipped it to the back, and moving it to `B.Cu` twice flipped it
  twice. The side is now resolved by layer ID, so either name works. A layer
  other than the front or back copper is refused, and a refused move leaves
  the part where it was.
- **The JLCPCB catalog import reads a table whose name contains `]`.** When
  choosing which table of a downloaded catalog to import, the name went into
  the query inside `[...]` without escaping. A table with `]` in its name failed
  to count and was skipped, and a crafted name could change which table was
  chosen, though it could not write to the catalog or run a second statement.
  Table names are now quoted and escaped.
- **`batch_move_components` works on boards with renamed copper layers.** It
  had the bug `move_component` had before: it decided the side by comparing
  layer names with "F.Cu" and "B.Cu". On KiCad's `pic_programmer` demo, which
  names them `top_layer` and `bottom_layer`, a batch move of a front part to
  `F.Cu` flipped it to the back, and moving a part to `B.Cu` twice flipped it
  twice. Any other layer, including the board's own names, was silently
  ignored. The side is now resolved by layer ID, so either name works. A layer
  other than the front or back copper refuses the whole batch, `dryRun`
  included, before anything moves. When a batch fails after a part was flipped,
  the rollback now restores its rotation too; before, it came back mirrored (30
  degrees became 150).
- **The IPC `route_trace` reads each point's unit and draws on the requested
  layer.** With KiCad running, every point was read as mm, and a missing point
  or coordinate became 0 while the trace was still drawn. Any layer other than
  F.Cu, B.Cu, In1.Cu and In2.Cu was drawn on F.Cu. Points now use their own
  unit, and a missing point or an unknown unit is refused. Any copper layer the
  board has is drawn where asked, by KiCad's name or the board's own (KiCad
  10.0.6+). A non-copper layer or one the board doesn't have is refused.

- **The IPC `route_arc_trace` checks the layer against the board, like
  `route_trace`.** With KiCad running, it only accepted KiCad's own copper
  layer names, so it refused the board's own name for a layer (for example
  `top_layer`), and it drew on an inner layer the board doesn't have. The
  board's own names now work (KiCad 10.0.6+), and a layer the board doesn't
  have is refused before anything is drawn.

- **`connect_to_net` uses a power symbol for a power net.** When the project
  names a net only with power symbols (`+3V3`, `GND`), a pin on a sub-sheet
  still got a local label and ended up alone on a sheet-local net. That power
  symbol is now placed, with its definition copied from a sheet that has it when
  the library isn't available, and the reply's `label_type` is `power_symbol`.
  If it still can't be placed, the call falls back to a local label with a
  warning and leaves no stray wire. Local power symbols (`(power local)`) are
  not reused on other sheets (#634).

- **`route_pad_to_pad` adds the via between a front and a back pad on boards
  with renamed copper layers.** It compared the pads' layer names with `F.Cu`
  and `B.Cu`, so on a board that calls them, say, `top_layer` and
  `bottom_layer`, it drew one front-side trace with no via, the pads stayed
  unconnected, and it still reported success. The sides are now compared by
  layer ID.

- **`get_component_geometry` returns `silk_bbox`, so `check_placement_clearance`
  reports silkscreen overlaps.** The silkscreen drawings were looked up by the
  names `F.SilkS` and `B.SilkS`, but KiCad names those layers `F.Silkscreen`
  and `B.Silkscreen`, so `silk_bbox` was always empty and `silk_overlap` was
  never reported. Silkscreen and fab drawings are now found by layer ID, which
  also covers boards that rename those layers; there, `fab_bbox` and so
  `body_bbox` now come from the fab outline.

- **The IPC `add_copper_pour` pours on the requested layer.** With KiCad
  running, any layer other than F.Cu, B.Cu and In1.Cu to In4.Cu was poured on
  F.Cu while the reply still named the requested layer. Any copper layer the
  board has is now used, by KiCad's name or the board's own (KiCad 10.0.6+). A
  non-copper layer or one the board doesn't have is refused before anything is
  added. `add_zone` runs `add_copper_pour`, so it is fixed too.

- **The IPC `move_component` flips the part when `layer` names the other
  side.** It ignored `layer` and still reported success. It now flips with
  KiCad's flip command, as the SWIG handler does. That command needs KiCad
  10.0.6 or later; on older versions the move is refused and the part stays
  where it was. A layer other than the front or back copper is refused before
  anything moves.
- **The IPC `place_component` puts a part on the back when given the board's
  own name for the back copper.** It compared the layer with "B.Cu", so
  `bottom_layer` on KiCad's `pic_programmer` demo placed the part on the front.
  A layer other than the front or back copper is now refused. The placeholder
  footprint used when the library footprint can't be loaded also failed every
  time; it now builds the kind of footprint a board holds.

- **After `create_project` with a `template`, the template's design rules stay
  in effect for the rest of the session.** Once the project was opened again,
  `get_design_rules` returned KiCad's defaults (minimum clearance 0, minimum
  via 0.5 mm) and the template's net classes were missing, although the
  `.kicad_pro` on disk was correct. pcbnew keeps one project per path for the
  whole process. `create_project` saved the board before writing the project
  file, so that in-memory project was built from defaults. The project file is
  now written first and the board is created from it. The files
  `create_project` writes are unchanged (#655).

- **`import_svg_logo` reads compact arc flags and draws smooth curves right.**
  SVG lets an arc's two flags run into the next number (`a6 6 0 0112 0`), as
  minified files often write them, and the import refused such paths. `S`
  after `C` and `T` after `Q` started from the current point instead of the
  reflection of the previous control point, so the curve had a different
  shape while the import reported success. Both now follow the SVG path
  grammar.

- **Project footprint libraries are found after `open_project`,
  `create_project` and `open_board`.** Only symbol libraries were refreshed,
  so `place_component`, `get_footprint_info`, `search_footprints` and
  `list_library_footprints` answered "Footprint not found" for parts in the
  project's own `.pretty` libraries.

- **`add_layer` keeps the copper layer count even.** Enabling `In3.Cu` on a
  4-layer board left 5 copper layers, and KiCad and kicad-cli then refused the
  saved file ("5 is not a valid layer count"). The paired inner layer is now
  enabled too, and the reply says so.

- **`place_component_array` accepts the parameters its schema sends.** The
  schema sends `rows`, `columns`, `rowSpacing`, `columnSpacing` and
  `startReference`, but the handler required other names, so every call
  failed. Both sets of names now work.

- **`duplicate_component` works on KiCad 10.** It failed with "'PAD' object
  has no attribute 'Copy'" and ignored `offset` and `count`. Copies now get
  fresh UUIDs and no schematic link, are moved by `offset`, and are named
  after `newReference` or the next free reference.

- **PCB plot exports work without `layers`.** `export_pcb_pdf`,
  `export_pcb_svg` and `export_pcb_dxf` failed with "At least one layer must
  be specified"; they now plot copper, silkscreen and `Edge.Cuts` by default.
  kicad-cli failures report kicad-cli's own message, which it writes to
  stdout, instead of an empty one.

- **`export_gerber_single` works on KiCad 10.** kicad-cli 10 has no
  `pcb export gerber`, so the tool now runs `pcb export gerbers` with the
  first layer as the plotted layer and the others as common layers, which
  puts all requested layers in the one file it writes to `outputPath`.

### Tooling

- **uv virtual environments on Linux and macOS.** `setup-linux.sh` and
  `setup-macos.sh` take `--apply --use-uv`, like `setup-windows.ps1 -UseUv`.
  It builds `.venv` from the Python that imports `pcbnew`, with
  `--system-site-packages`, and runs `uv sync --no-dev`. If `pcbnew` is
  outside that interpreter's site-packages, its directory is added through a
  `.pth` file, which (unlike `PYTHONPATH`) keeps it behind the locked
  packages. For a uv-managed `.venv` both scripts write an MCP entry without
  `KICAD_PYTHON` or `PYTHONPATH` (the server finds `.venv` itself), suggest
  `uv sync` instead of `pip` (uv venvs have no pip), and print the
  `claude mcp add` command. The macOS script now also finds `.venv` (not only
  `venv/`) and checks for PyMuPDF. The README describes doing the same by hand
  on each platform, including why `--python` must be given explicitly.
- **Every tool has a schema in the Python server's `tools/list`.** 149
  commands had no entry in `python/schemas/tool_schemas.py` and were listed
  with an empty input schema. `npm run schemas:python` now saves the TypeScript
  server's own tool schemas to `python/schemas/generated_tool_schemas.json`,
  and `tool_schemas.py` uses them for every tool it does not describe itself.
  A test fails when that file's tool list differs from `src/tools/*.ts`.
  Internal commands such as `_warmup` are no longer listed as tools.

## [2.10.0] - 2026-12-02

### New Tools

- **KiCad 10 assembly variants: a `variants` toolbox.** No tool could work
  with KiCad 10's named design variants. Five new tools:
  - `list_variants` reads the variants named in the `.kicad_pro`;
    `create_variant` registers one, optionally with a description.
  - `get_component_variant` shows one reference's override in one variant;
    `set_component_variant` sets its DNP status or field overrides for that
    variant only, leaving the base component and other variants alone. A
    `null` field value removes that override; `reset: true` removes the
    reference's whole override.
  - `export_variant_bom` has kicad-cli write a variant's BOM to CSV;
    `excludeDnp` leaves out unfitted parts.
  - Overrides belong to the placed instance. The tools edit saved files, so
    close the schematic in KiCad before an edit and reopen it after; re-save
    an older schematic in KiCad 10 first. The PCB is not touched (no
    footprint swaps or per-variant fabrication files). The project-settings
    guard keeps the variants stored in the `.kicad_pro`. `list_variants` and
    `get_component_variant` are available in `readonly` mode, and
    `export_variant_bom` in manufacturing mode. See
    `docs/DESIGN_VARIANTS.md`.

- **`set_schematic_paper`: sheet paper size.** New schematics were always A4
  and no tool could change it, so a design that outgrew the sheet ran off the
  page. Sets size (A5-A0, A-E, USLetter, USLegal, USLedger, any case) and
  orientation on an existing sheet, rewriting only the root `(paper ...)`
  token; an unknown size is an error that lists the valid ones and leaves the
  file unchanged. `create_project` and `create_schematic` take the same
  `paper` and `portrait` options, checked before any file is written. The
  paper sizes now live in one table, so `check_schematic_legibility` frames
  USLetter, USLegal and USLedger sheets at their own size instead of A4.

- **`uninstall_gui_driver`: remove the deployed GUI-driver helper.** The
  mirror of `install_gui_driver` — deletes
  `<kicad-data>/<ver>/3rdparty/plugins/com_github_rossvonfange_kicad-gui-driver/`
  for every KiCad version found where `install_gui_driver` deployed it, and
  leaves other plugins alone (a copy installed through KiCad's plugin manager,
  which has no `HELPER_VERSION` marker, is reported as skipped); a helper
  already loaded in a running KiCad keeps running until restart (#412).

- **`check_schematic_legibility`: what a reader trips over.** ERC and a
  netlist prove a sheet is connected; they say nothing about whether a person
  can read it. This boxes every symbol body, visible reference and value,
  label and free text, and reports: text over text (a symbol's own fields
  included); text across a drawn line of another symbol (its outline or a
  pin stub) or in the middle of its outline; a symbol's own field across a
  drawn line of its body (inside an IC's rectangle or beside a capacitor's
  plates is fine, as KiCad's own `Device:R` places its value); bodies on top
  of each other (their drawn lines cross, or one lies inside the other; pin
  stubs left out, including a stub drawn as a line, as `power:GND` draws
  it); a wire through a text (a label's own wire only touches its edge);
  items on KiCad's default title block or outside the frame; and a field
  stored upside down (at 180 degrees; KiCad draws free text upright at any
  angle). A free text is boxed along its angle (a note at 90 degrees runs
  bottom to top). Each problem comes with its box in sheet mm.
  - Calibrated against renders of a released three-sheet design: text
    advance 0.95 x size per character; a field's angle and justification are
    in the symbol's frame and go through its rotation, then its mirror. On
    that design it reports 16 problems and each was confirmed on the render
    (a value printed over a label, values struck by body outlines, a riser
    through a resistor value, a note over a diode);
    `find_overlapping_elements` reports 0 on the same sheets, since it
    compares positions, not the space text takes.
  - Text is measured as KiCad draws it: escapes such as `{slash}` are decoded
    and `~{...}` overbar, `^{...}` and `_{...}` markup is stripped first
    (`VPP{slash}MCLR` is 8 characters wide, not 14).
  - The text-size model (`schematic_text_metrics`) is now shared with
    `suggest_schematic_declutter` and `autoplace_schematic_fields`, so the
    three tools agree on how much room a label takes. **Their output
    changes:** field boxes are about 60 % wider than those tools assumed
    before, and label boxes taller, so they move fields and labels further
    apart than they used to.
  - Read-only; available in `readonly` mode.

### New Features

- **Batch labelling tools point to `autoplace_schematic_fields`.** Labels that
  `batch_add_and_connect` and `batch_connect` put on pins can cover the
  Reference/Value text placed earlier; both descriptions now say to run
  `autoplace_schematic_fields` afterwards.

- **`autoroute` passes the board's KiCad rules to Freerouting: `kicadRules`.**
  A DSN carries only net-class clearances; the board's `.kicad_dru` (custom
  rules such as isolation between voltage domains) and the `.kicad_pro`'s
  minimum track width were lost, so the KiCad DRC rejected copper Freerouting
  thought was legal. Freerouting master after 2.5.0 reads both files given in
  `-de` (freerouting #1121, #1130). `autoroute` now stages copies beside the
  DSN and passes them (default on; `kicadRules: false` leaves them out). The
  reply's `kicad_rules` lists the files `applied`, `ignored` (2.2.0 to 2.5.0
  log them as unknown and route on) and `unconfirmed` (2.0.x and 2.1.0 skip
  them without a word, so the log does not mention them), and the rules
  Freerouting could only approximate. A failed run, single or best-of-N,
  names the files and how to leave them out, and each failed attempt carries
  `rules_log`: the first log line naming a rule file. An explicit
  `routerSettings: {"neck_width_um": ...}` overrides the `.kicad_pro`
  minimum track width.

- **`autoroute` passes Freerouting settings: `routerSettings`.** An object of
  setting name to value, by the names in Freerouting's `docs/settings.md` under
  `router`. Each is passed as `--router.<name>=<value>`; a list is joined with
  commas. This reaches what the router already offers and `autoroute` had no
  parameter for, e.g. `autorouter.priority_net_classes` (classes routed first
  and not ripped by other nets), `autorouter.plane_as_priority` (one via per
  plane pad into its plane) and `autorouter.ignore_net_classes`; the first two
  are on Freerouting master only (merged 2026-11-07), not in a v2 release. Keys
  must be plain setting names; `max_passes` and `job_timeout` are refused in
  favour of `maxPasses` and `jobTimeout`, and with `attempts` above 1 the thread
  count (`max_threads`, `autorouter.max_threads`, `optimizer.max_threads`) is
  refused, since best-of-N runs single-threaded. Freerouting does not refuse a setting
  it cannot apply (a typo, or one the installed jar lacks): it logs a warning
  and keeps routing. The result lists the options passed as `router_settings`
  and the ones Freerouting reported it could not apply as
  `router_settings_rejected`.

- **`autoroute` keeps what Freerouting routed when time runs out.** Freerouting
  writes its session file only when it ends, so a run that reached `timeout`
  was killed and returned nothing, however much it had routed. `autoroute` now
  passes `--router.job_timeout`, by default `timeout` minus a tenth of it (at
  least 60 s, at most 120 s; Freerouting waits up to 30 s for the router to stop), and none
  when `timeout` is under 120 s: the router stops by itself, writes the partial
  result, and it is imported as usual. The result reports
  `job_timeout_seconds` and `time_budget_reached`. New parameter `jobTimeout`
  sets the budget in seconds; `0` passes none. Needs Freerouting 2.4 or later:
  older versions stop at the budget but write no session file.

- **`add_copper_keepout` creates a copper-fill rule area through live KiCad IPC.**
  It requires the board to be open in KiCad with the IPC API enabled, keeps
  zone fills out while allowing tracks, vias, pads, and footprints, and refills
  the zones after creation. Save the board afterwards with `save_project`.
- **`sync_schematic_to_board` can replace changed footprints and delete
  removed ones** (`replaceFootprints`, `deleteUnusedFootprints`), KiCad F8's
  two opt-in options. Until now a footprint whose library ID changed in the
  schematic was only reported, and a part deleted from the schematic stayed
  on the board, so revising an existing board meant finishing the job by
  hand.
  - `replaceFootprints` loads the new footprint and keeps the old one's
    reference, value, fields, symbol link, position, rotation, side and
    lock, and the board's text layout: each field keeps its position, size,
    layer and visibility, as KiCad's F8 does (replacing 53 parts on a real
    board without this reset every reference to the library spot and put
    every MPN on the silkscreen: 199 silk violations). The new pads get
    their nets in the same sync.
  - `deleteUnusedFootprints` removes footprints with no symbol. Board-only
    footprints (mounting holes, logos) are kept, as KiCad keeps them, and so
    are locked ones, which are reported.
  - Footprints are matched to symbols by symbol path (UUID) before
    reference, as KiCad does: after a re-annotation (R203 renamed to R299,
    same symbol) the footprint is renamed in place and listed in
    `footprints_renamed`, instead of being reported missing and, with
    `deleteUnusedFootprints`, deleted. A footprint whose symbol path is a
    schematic symbol's is never deleted, nor one whose symbol UUID matches a
    symbol with no footprint at its own path. The UUID alone is not enough:
    every instance of a reused sheet shares it, so a deleted instance's
    footprints are deleted, not kept as the live instance's parts.
  - Both options are refused while the board is open in KiCad (session
    pinned to IPC), except under `dryRun`: the tool writes the board file
    underneath the GUI, and KiCad's next save would overwrite the swaps and
    deletions.
  - Both work with `dryRun`, and the reply lists `footprints_replaced` and
    `footprints_deleted`.

- **`sync_schematic_to_board` can preview (`dryRun: true`).** The sync
  overwrites board values and fields with the schematic's and moves pads to
  the schematic's nets, as KiCad's F8 does. On a board edited after its last
  sync that discards data, and until now the list of changes came back only
  after they were saved. With `dryRun` the same list comes back and nothing
  is written (the board file is byte-identical afterwards). The auto-save
  that follows every board-mutating command is skipped for a preview: it
  used to write the loaded board, unsaved edits and all, and leave a
  backup, under a reply that said nothing was saved. A preview of a loaded
  board that has no file name is refused (save it first, or pass
  `boardPath`) instead of running the sync on it in memory.
  - New in every reply: `pads_changed`, only the pads whose net actually
    changes (for example `U6/1: 'Net-(U6-A)' -> 'unconnected-(U6-NC-Pad1)'`),
    plus `pads_changed_count` and `dryRun`. `pads_assigned` still
    counts every matched pad, so an up-to-date board reports many assigned
    and 0 changed.
  - On a real 107-part board, the preview showed 39 value changes, 107
    field updates and one pad that the sync would disconnect from a routed
    net. The pad came from a symbol that defines pin 1 differently in two
    units.

- **`find_wires_crossing_symbols`** (#522) — the reply now also lists symbol pins
  that lie on the middle of a wire without being connected to it, under
  `pinsOnWireInterior` with `pinsOnWireInteriorCount`. KiCad joins a pin to a
  wire only where the wire ends or where a junction sits on the pin, so a wire
  drawn through a pin leaves it unconnected while the drawing suggests
  otherwise. A label or no-connect flag on the pin does not connect it to the
  wire and is still reported. Power pins are included. `collisions` and `count`
  keep their meaning.

- **Schematic rectangles: `list_schematic_rectangles` and
  `set_schematic_rectangle`** (#525). A titled box around a group of parts is
  a `(rectangle ...)` on the sheet, and until now the only way to add, move or
  resize one was editing the file by hand. `list_schematic_rectangles` returns
  each rectangle's uuid, corners, stroke and fill, and skips the rectangles
  inside symbol bodies. `set_schematic_rectangle` creates one when no `uuid` is
  given and returns its uuid, changes only the given fields of an existing one,
  and with `delete: true` removes it. An unknown uuid is an error that lists the
  rectangles on the sheet. Edits rewrite only the changed fields, so the rest of
  the file, including a uuid KiCad left unquoted, keeps its bytes. The corner
  radius that KiCad 10 can write is read and kept but never written, because
  KiCad 9 cannot load it. The list tool stays available in read-only mode.

### Bug Fixes

- **Through-hole pads list only the board's copper layers.** KiCad gives a
  through-hole pad every copper layer it supports, so `get_pads`,
  `get_net_pads` and `get_ratsnest` listed `In1.Cu` to `In30.Cu` for it even
  on a two-layer board. Pad layers are now limited to the layers the board
  has enabled, as `get_layer_list` and the exporters already did. SMD pads
  are unchanged.

- **`check_courtyard_overlaps` agrees with KiCad's DRC on touching
  courtyards.** Courtyard boxes included the courtyard's line width
  (0.05 mm in the stock libraries) on every side, while KiCad's DRC tests the
  outline itself. Two courtyards 0.05 mm apart were reported as overlapping,
  and real overlaps came out 0.1 mm too large. The boxes now follow the
  outline, so stock footprints at the same gaps give the same answer as
  `kicad-cli pcb drc`. `suggest_placement` uses the same boxes, so it packs
  parts up to 0.05 mm per side closer. Courtyards that are not rectangles are
  still compared as boxes.

- **`find_wires_crossing_symbols` no longer reports a wire that leaves a pin
  away from the body.** KiCad 10's `Device:LED` draws its emission arrows
  past pin 1, so its bounding box reached beyond the pin and an LED wired
  the usual way was reported as crossed, at any rotation or mirroring. A wire
  that leaves a pin straight away from the symbol body is now treated as a
  connection; a wire that runs through the body is still reported.

- **`batch_connect` explains PWR_FLAG instead of recommending one (#523).**
  For a power net with no `PWR_FLAG`, the warning told the caller to add one.
  On a sheet where a rail is left undriven on purpose, that hides the "power
  pin not driven" ERC finding the sheet is meant to keep. The warning, and the
  `batch_connect` description, now say a `PWR_FLAG` belongs only where the
  rail really comes from off the sheet (a connector or a battery), and that
  tying a pin to an existing rail takes that rail's power symbol. This also
  applies to `batch_add_and_connect`.

- **The GUI-driver listener bounds its connections (#412).** A client that
  connected and sent nothing held a listener thread for as long as KiCad ran,
  and the number of connections had no limit. Each connection now closes
  after 300 s idle, and at most 16 are open at once (one more gets
  `too many simultaneous connections`); both are parameters of `start()`. A
  rejected token is logged with the peer address only, never the token, and
  the token file and socket are released when KiCad's Python exits. Normal
  use by `kicad_gui_*` tools is unchanged.

- **`dirty` is `null`, not `false`, for a live board that was never opened
  with `open_project` (#606).** With the board open in KiCad and IPC
  connected but no `open_project` call, the session is not pinned, so
  `get_backend_state` and `is_dirty` skipped the "live IPC-owned board" case
  and reported `dirty: false` ("No board is loaded") while KiCad held unsaved
  edits made over IPC. An agent could read that as safe to close or reload.
  The dirty check now uses the same "IPC owns the live board" test as the
  board-command guard, so that state reports `dirty: null` with the existing
  reason, as a pinned session does. `is_dirty` first connects to a KiCad
  started after the server, as `get_backend_state` already did.

- **Board commands with no IPC route no longer report success on a board
  KiCad does not show (#606).** While IPC owned the live board, a board
  command with no entry in `IPC_CAPABLE_COMMANDS` ran its SWIG handler on the
  server's own copy of the board (or wrote the board file underneath KiCad)
  and replied `success: true`, with nothing to say the editor never got the
  change and KiCad's next save would overwrite it (#553 and #597 were two
  such commands). IPC owns the live board when the session is pinned to IPC,
  or when IPC is connected and KiCad has the board open without an
  `open_project`; unless the session is pinned to SWIG, such a command first
  connects to a KiCad started after the server, as IPC-capable commands do.
  In that state such an **edit** is now refused before it runs, so neither
  the server's copy nor the file changes and no auto-save runs; the reply
  names the IPC-capable tool for the same job where there is one
  (`move_component`, `place_component`, `route_trace`), and otherwise says to
  save the board, close it in KiCad and call `open_project` to work on the
  file. A preview (`dryRun`, or `suggest_placement` without `apply`) still
  runs. Such a **read**, exports included, still answers, with a
  `_backend_note` saying it reflects the board file (or the server's copy of
  it), not the editor, and that `save_board` first includes the editor's
  changes. Commands that do not work on the board (schematic, libraries,
  parts catalogues, project open/save/close, the GUI driver) are unaffected,
  and so is every command when KiCad is not running or the session is pinned
  to SWIG. A test fails when a new command is not classified.
  `sync_schematic_to_board` without `dryRun` is now refused as a whole in that
  state, not only with `replaceFootprints` or `deleteUnusedFootprints`.

- **`setup-windows-opencode.ps1` no longer stops on a Python check's stderr
  (#600).** The script runs with `$ErrorActionPreference = 'Stop'`, and in
  Windows PowerShell 5.1 `& python ... 2>&1` turns each stderr line into an
  error record, so the first one ended setup with `NativeCommandError`. The
  IPC connection test prints a traceback whenever KiCad is closed or its API
  server is off, so setup stopped there instead of warning and carrying on.
  The five Python checks (pcbnew, user site, dependencies, kipy, IPC) now run
  through `Invoke-NativeCapture`, which makes the call with `Continue` and
  returns the exit code and output as plain text.

- **`suggest_placement` rotates parts the way KiCad does (#607).** The
  optimizer predicted pad and courtyard positions after a rotation with a
  y-up formula, while KiCad's board Y points down and a positive orientation
  turns a part counter-clockwise on screen. 180 degrees came out right, but
  90 and 270 were swapped: a part the optimizer meant to turn toward its
  partner could be applied facing away, and the overlap check after a
  quarter turn used a mirrored courtyard centre. Rotation now uses the same
  sense as KiCad's `RotatePoint`, and the test stub's pad positions match it.

- **IPC component, zone and selection lists return bare UUIDs (#599).**
  Over IPC, `get_component_list` returned each footprint's `id` as protobuf
  text (`value: "<uuid>"\n`), since `str()` of a KIID message prints the
  message, so an agent could not match or pass the id on. The zone list and
  the selection list did the same. All three now return `id.value`, as tracks
  and vias have since #515.

- **`save_board` over IPC no longer lets the stale SWIG copy overwrite the
  saved file (#598).** After a plain (not Save As) IPC save, `save_board`
  recorded the new file's signature without reloading the server's own SWIG
  copy of the board, which still held the pre-IPC state. The overwrite guard
  then passed, and the next SWIG-path mutation's auto-save wrote that stale
  copy over the file KiCad had just saved, dropping the IPC edits. The SWIG
  copy is now reloaded from the saved file before the signature is recorded,
  as Save As already did; if it cannot be reloaded it is cleared and the
  reply carries a warning. `save_project` and `ipc_save_board` did not reset
  the signature after an IPC save and are unchanged.

- **`route_pad_to_pad` and `get_component_pads` use the live KiCad board in
  realtime mode (#597).** Neither was IPC-capable, so with IPC live they read
  the server's own SWIG copy of the board: `get_component_pads` returned pad
  positions from before a `move_component`, and `route_pad_to_pad` drew its
  track from those positions on that copy only, where KiCad never showed it,
  while replying `success: true`. Both now read the pads from the live board
  over IPC, and `route_pad_to_pad` adds its tracks and via through the IPC
  `route_trace` and `add_via` handlers, with the same parameters and reply
  fields as before. A cross-layer route whose via or either track KiCad does
  not add is now an error that names the missing part (the SWIG version
  ignored the via result). Without a `width` the IPC route uses `route_trace`'s
  IPC default of 0.25 mm, not the board's current track width. Over IPC a
  pad's `netCode` is `null` when KiCad does not send one (KiCad 10 deprecates
  net codes in its API). With no board open in KiCad, `get_component_pads`
  answers from the board file, as `get_component_properties` does.

- **Windows: no console window flashes when the server runs a console program**
  (#577). The server is started by an MCP client with piped stdio, so neither
  the Node process nor the Python worker owns a console, and Windows opened a
  new, visible console window for every child process — most visibly
  `kicad-cli` during `run_drc`, `run_erc` and the export tools. Python
  subprocess calls now pass `CREATE_NO_WINDOW` through the new
  `utils.subprocess_flags.windows_no_console_flags` helper (a no-op off
  Windows, guarded by a source-scan test), and the Node `spawn`/`exec`/
  `execSync` calls pass `windowsHide: true`.

- **Destructive-label seed list is now read from its file, not duplicated in
  code** (#412, item 7). `DESTRUCTIVE_SEED_LABELS` in `gui_driver.py`
  duplicated `docs/gui_destructive_seed.txt` and the two could drift; the file
  now lives at `python/resources/gui_destructive_seed.txt`, next to the code,
  and the list is loaded from it at runtime, so the file is the single source.
  A test fails if the runtime list and the file ever disagree. A missing or
  unreadable file no longer stops the Python worker at startup: the error is
  logged and `kicad_gui_tree` replies with a warning that destructive flagging
  is unavailable. A UTF-8 BOM in the file is ignored.

- **`export_gerber` reads the `includeDrillFiles` its JSON-RPC schema
  declares** (#407). The handler read only `generateDrillFiles`, so a
  JSON-RPC client could not turn the drill files off. `generateDrillFiles`
  still wins when both are sent.

- **macOS: KiCad is found when installed as `/Applications/KiCad.app`** (#543).
  Every lookup hard-coded the DMG layout (`/Applications/KiCad/KiCad.app`),
  so dragging the app straight into `/Applications` broke `kicad-cli`
  discovery and hid the stock footprint and symbol libraries. A new
  `macos_kicad_apps()` helper in `utils/kicad_roots.py` returns the installed
  bundles — the one holding the running interpreter first, then the DMG
  layout, `/Applications/KiCad.app` and the `~/Applications` variants — and
  all the call sites use it. Table URIs pointing into a moved bundle are
  re-rooted onto the installed one, so the global stock tables keep working
  after the app moves.

- **The test suite no longer runs against a KiCad you have open.** With KiCad
  running, the interface's runtime IPC switch connected to it and tests ran
  against the live session; two failed on macOS. `tests/conftest.py` now
  defaults `KICAD_BACKEND` to `swig`; tests that exercise IPC already patch it.

- **`export_pdf` reads the `colorMode` its JSON-RPC schema declares**
  (#407). The handler read only `blackAndWhite`, so a JSON-RPC client always
  got a colour PDF. `colorMode: "black_white"` now plots black and white,
  any value other than `color` or `black_white` is refused, and
  `blackAndWhite` still wins when both are sent.

- **`batch_add_components` and `batch_add_and_connect` resolve references like
  `add_schematic_component`.** After #570 the single tool numbered power
  symbols and refused a non-power symbol without a reference, but the batch
  tools still wrote `#PWR?` literally and placed a missing reference as `X?`.
  Both now share `utils/power_reference.py`: a power symbol without a
  reference, or with `#PWR?`, gets the next free `#PWRnn` (`PWR_FLAG`:
  `#FLGnn`), each one in a batch its own number, and a non-power symbol
  without one is a per-component error. `batch_add_and_connect` wires each
  component's nets to the reference it was placed as (by list position), so
  two power symbols sent as `#PWR?` no longer share one entry, and the nets of
  a multi-unit part's units are merged instead of the last unit's replacing
  the others. Both replies now list the placed references.

- **`validate_schematic` names items nested inside `(sheet_instances ...)` (#524).**
  A symbol pasted into the block -- the reproduction is a copy of a power
  symbol hand-edited in -- is syntactically balanced, so the structure scan
  passed it, and kicad-cli refused the file with a bare
  `Failed to load schematic` and no position. `validate_schematic` now reports
  each such item as an error with its line number, and warns when a placed
  symbol's Reference property matches none of the references on the instance
  paths its own project's hierarchy reaches for it -- only the current
  project's `(project ...)` block counts, and only on paths the hierarchy
  reaches, so a sheet used twice (a reference per use by design) or another
  project's instance block no longer warns. Both checks have regression
  tests: the nested-symbol fixture is built exactly as the maintainer
  reproduced it, and a stale-Reference fixture covers the warning.

- **`add_schematic_component` auto-picks the next free `#PWR` reference for power symbols (#524).**
  Placing a power symbol (`power:GND`, …) without a reference, or with the
  `#PWR?` placeholder, wrote the literal placeholder into the schematic,
  so every power symbol placed that way ended up with the same unannotated
  reference `#PWR?` — cloning a power symbol by hand was the only
  workaround. (A lone `#PWR?` loads in KiCad; the duplicate references are
  the problem.) The tool now allocates the next unused `#PWRnn` in the
  project, counting every sheet and every instance path, writes it on the
  Reference property and every instance entry, and reports it as
  `component_reference`. `power:PWR_FLAG` gets the next free `#FLGnn`
  instead. A non-power symbol placed without a reference is now an error:
  the optional reference exists only so power symbols can omit it. An
  explicit reference other than the placeholder behaves exactly as before.

- **IPC tools that rewrite a footprint warn that KiCad drops data from it**
  (#569). `move_component`, `rotate_component`, `set_footprint_type` and
  `add_component_3d_model` send each footprint back to KiCad with
  `UpdateItems`, and KiCad rebuilds it from the message, losing what the
  message does not carry: the `(units ...)` map before KiCad 10.0.8
  (kicad#25859), pad fabrication properties such as a heatsink pad, and the
  stroke type `default`, which becomes `solid` (kicad#26112). The next save
  wrote the loss to the file with no sign of it. The loss happens inside
  KiCad, so the server cannot restore it; these replies now carry a
  `warnings` entry naming the rewritten footprints and what can be lost, and
  name the units map only on the KiCad versions that drop it. The version is
  read from the running KiCad: the IPC backend's reported version is the one
  kicad-python was built against.

- **Windows: files keep LF line endings, `KICAD_CONFIG_HOME` is the only
  config root when set, the board file keeps its on-disk name, and no child
  process gets the server's stdin.** Found on Windows 11 / KiCad 10.0.1 by
  Tristan Lewis.
  - Text-mode writes (`open`, `os.fdopen`, `NamedTemporaryFile`) pass
    `newline=""`, so an edit no longer turns a whole `.kicad_sch`,
    `.kicad_dru` or `.kicad_pro` into CRLF. `tests/test_lf_writes.py` scans
    the source for all three forms.
  - Every `subprocess` call under `python/` passes `stdin=subprocess.DEVNULL`.
    The Python half reads its JSON-RPC commands on stdin, so a child that
    inherits it can read the server's input, and on Windows it fails with
    WinError 6 (netlist export, DRC, via audit, the Eagle import check).
    `tests/test_subprocess_stdin.py` keeps it that way.
  - Tests that use `kicad-cli` as an oracle find it the way the server does
    (PATH, then the install directories) and warn when it is missing, instead
    of skipping silently.

- **`delete_schematic_wire` says why a delete missed** (#521). A delete removes
  one wire segment whose stored end points are both within 0.5 mm of `start`
  and `end`; a run that KiCad split at a junction or a T is not matched as a
  whole, and the reply was a bare "No matching wire found". It now lists the
  segments that end at or pass through each point, with their stored
  coordinates (`wiresAtStart`, `wiresAtEnd`), and the tool description
  documents the tolerance and the per-segment match.
  `get_schematic_pin_locations` rounds to 0.0001 mm, so `439.42` no longer
  reads as `439.41999999999996`.

- **`set_voltage_clearance_rules` loads in Codex CLI** (#566). Its `[min, max]`
  voltages (`classes[].voltage`, `otherNetsVoltage`) were zod tuples, which
  reach `tools/list` as a JSON Schema `items` array with one schema per
  position. Codex CLI reads `items` as a single schema, so it left the tool out
  of every turn and logged "failed to build tool spec: invalid type: map,
  expected a string". They are now arrays of two numbers (`minItems` and
  `maxItems` 2), which accept the same input.

- **An SES import keeps each via's drill.** KiCad's `ImportSpecctraSES`
  keeps a via padstack's drill, except when it equals the Default netclass's
  via drill: `makeVIA` stores that one as undefined, and it then resolves
  through the via's net's own class. So on a board whose Default via drill is
  0.3 mm, a 0.5/0.3 mm via (`Via[0-5]_500:300_um`) on a net whose class asks
  for 0.8/0.4 mm vias came back as 0.5 mm with a 0.4 mm drill: a 0.05 mm
  annular ring, below any fab's minimum. On a 6-layer board this left 22 such
  vias after every Freerouting pass. `autoroute` and `import_ses` now give
  every via the import created the drill its padstack's name gives (KiCad
  names them `Via[a-b]_<diameter>:<drill>_um`), and report what they changed
  in `viaDrillsRestored`. Vias KiCad kept right, vias that were on the board
  before the import, and diameters that two padstacks give different drills
  are left alone.

- **`set_schematic_property_position`, `batch_set_schematic_property_positions`,
  and `autoplace_schematic_fields` handle symbol rotation and mirror correctly
  (#520).** KiCad stores a field's angle and justification in the symbol's own
  frame, swapping horizontal and vertical on 90°/270° symbols and flipping
  justification on 180° or mirrored symbols. Previously `angle` was written
  verbatim (and defaulted to `0` when omitted, turning horizontal labels on
  rotated symbols vertical), and `autoplace_schematic_fields` always wrote
  stored angle `0` (and crashed on a missing `text_height` reference).
  `set_schematic_property_position` and `batch_set_schematic_property_positions`
  now interpret `angle` as a sheet-absolute drawn angle (`0` = horizontal,
  `90` = vertical), reject values that are not multiples of 90° (fields are
  only drawn horizontal or vertical), convert valid angles into the symbol's
  local frame, preserve the existing stored angle when `angle` is omitted
  (removing the Zod `.default(0)` override too), and return the full JSON
  object with `stored_angle`, `drawn_angle`, `effective_justify`,
  `stored_justify`, `symbol_rotation`, and `symbol_mirror` instead of a
  single-line message.
  `autoplace_schematic_fields` now converts its horizontal target (`0°`) per
  symbol rotation so 90°/270° parts store `90` and render horizontally.

- **`delete_trace` deletes from the live KiCad board in realtime mode (#553).**
  Its IPC handler called the SWIG `delete_trace`, which removed the track from
  the server's own copy of the board while KiCad kept it, and the reply still
  said `success: true`, `_backend: "ipc"`, `_realtime: true`. A move done as
  delete + `route_trace` (which does go over IPC) left the old copper in place
  and shorted nets on the live board. `delete_trace` now removes the items
  through kicad-python in one undo step, with the same parameters as the SWIG
  tool (`traceUuid` for a track, arc or via, `position` for the nearest one
  within 1 mm, `net` with `layer` / `includeVias` for bulk delete), and takes
  the UUIDs `query_traces` returns. kicad-python does not report whether
  KiCad deleted each item, so the board is read back afterwards and anything
  still there is an error instead of a success. The dispatcher also no longer
  stamps `_realtime: true` on an IPC handler's reply that the handler tagged
  `_backend: "swig"`: `set_footprint_type`'s SWIG fallback already tagged
  itself and was relabelled, and a rectangle `add_board_outline` (delegated to
  SWIG) now reports `_realtime: false` with a `_backend_note`. In a realtime
  session `run_drc` now warns that kicad-cli checked the board file on disk,
  not the board open in KiCad (`checkedSource: "file"`), because a clean
  report said nothing about unsaved live edits.

- **`autoroute` works on the board named by `boardPath`.** The path was
  accepted and then ignored: with nothing loaded the call refused with "No
  board is loaded", and with a different board loaded it routed that board
  and saved it over `boardPath`. A `boardPath` given to `autoroute`,
  `export_dsn` or `import_ses` that is not the loaded board is now loaded
  first, through `open_board`'s steps (every command handler, the disk
  signature, the project path and symbol libraries, the session pin), so the
  whole session moves to that board; the reply says so (`sessionBoardPath`,
  `boardSwitchWarning`). A path that only differs in spelling (case on
  Windows, `..` segments) is the same board and does not reload. The switch
  is refused while the loaded board holds changes that are not on disk (save
  them first, or reload to discard them), and a session pinned to the board
  open in KiCad refuses a different `boardPath` and asks for `open_project`
  first.

- **New `.kicad_sym` libraries match the project's schematic format (#420).**
  `create_symbol`, `export_symbol` and the Eagle importer wrote a hardcoded
  KiCad 9 header (`20241209` / `"9.0"`) into every new library, which KiCad 10
  reports as an older format and prompts to migrate on every open. All three
  writers now share `symbol_lib_header(project_dir)`: the KiCad 10 header
  (`20251024` / `"10.0"`) is written only when the project's root schematic
  declares a KiCad 10 format (`(version 20260101)` or later, the same
  threshold as `dynamic_symbol_loader`), and the KiCad 9 header — which loads
  everywhere the server supports — is the fallback for KiCad 9 projects,
  global libraries and projects without a schematic. Which KiCad is
  installed plays no part, so several versions side by side cannot force the
  newest format on a project still on an older one. Existing libraries keep
  their header untouched.

- **`find_orphaned_wires` recognizes bus entries and no-connect flags**
  (#506). The tool previously reported live wires as orphaned on the KiCad demo
  designs (e.g. 171 to 135 on `interf_u` where the remaining 135 are real
  unconnected endpoints per KiCad ERC, 110 to 0 on `expansion_connector`,
  50 to 0 on `csi`, and 13 to 0 on `usb` where 3 wires end on no-connect
  flags). Wire endpoints meeting `bus_entry` anchors or `no_connect` flags
  were not included in connection points. Both `bus_entry` and `no_connect`
  endpoints are now counted as connection anchors.

- **Schematic text edits preserve line endings and are atomic.** Component,
  label, and wire edits now avoid truncated files after an interrupted write
  and avoid rewriting LF schematics as CRLF on Windows. Finding the end of
  the `lib_symbols` block now skips parentheses inside quoted strings, so a
  property value containing `(` or `)` no longer cuts the block in the wrong
  place.

- **The Windows setup scripts no longer stop at "Detecting KiCAD Installation"**
  (#534). `setup-windows-opencode.ps1` runs under `Set-StrictMode`, and it read
  `DisplayName` from every program's uninstall entry in the registry. Many
  entries have no `DisplayName`, so PowerShell stopped with "The property
  'DisplayName' cannot be found on this object" on most machines. Both setup
  scripts now look the value up, and do the same for `InstallLocation` and
  `DisplayIcon`, which are also often missing.

- **Net classes and their nets reach KiCad, and the replies say what was
  written.** Checked with KiCad's own DRC on 9.0.9 and 10.0.8.
  - `create_netclass` with `nets` replied with the requested nets and
    `persisted: true` while assigning none of them. The in-memory call was
    `SetClass`, which KiCad 8 renamed to `SetNetClass`, and membership was
    never written to the project. It now writes membership to the
    `.kicad_pro` like `assign_net_to_class` does. It replies with
    `netsAssigned` (written) and `netsNotAssigned` (not on the board, or not
    writable), and `netClass.nets` lists only the assigned nets.
  - On KiCad 9, `pcbnew.SaveBoard` rewrites the `.kicad_pro` from the board's
    in-memory settings, so the next board save erased every class and
    assignment the server had written to the file. Classes and memberships
    are now also registered in those in-memory settings (`SetNetclass`, plus a
    pattern assignment on the net name made literal for KiCad's matcher (see
    #517), since KiCad reads a pattern as a regular expression and a raw `D+`
    would also claim `D` and `DD`).
    `SetNetclassPatternAssignment` appends, so the in-memory list is rebuilt
    from the project file on each assignment; moving a net from class A to B
    leaves it in B, not in the composite `A,B`.
  - KiCad 8 has no `SetNetclassPatternAssignment`, and its `SaveBoard` also
    rewrites the `.kicad_pro` from memory, which Python cannot reach there.
    The membership is written to the project file, but the next board save
    on KiCad 8 overwrites it; the reply says so in a `warning`.
  - `assign_net_to_class` right after `create_netclass` in the same session
    failed with "Net class not found", because the class was added to a copy
    of the class map. It now finds it.
  - `add_net` with `netClass` reported "Failed to add net" after adding the
    net (the same `SetClass` error). It now applies and persists the class,
    reports `classPersisted`, and warns about an unknown class instead of
    claiming it.
- **`assign_net_to_class` membership now survives Update PCB from Schematic**
  (#517). The tool wrote only `net_settings.netclass_assignments`, which KiCad
  derives from the schematic's net-class directives and rewrites on a sync; a
  schematic without directives emptied it, every rule keyed on those classes
  stopped matching, and DRC passed (a pour 0.21 mm from a 600 V net on a real
  board). The tool now also records the net in `netclass_patterns`, which a
  sync leaves alone. The pattern is the name with KiCad's regex characters
  made literal (`\` before `\ . ^ | ? * + ( ) [ ]`, and `{`, `}`, `$` as
  `[{]`, `[}]`, `[$]`), because KiCad reads a pattern as an anchored regular
  expression: a raw `HV+` also put `HV` and `HVV` in the class. (`re.escape`
  is not usable: KiCad's engine does not read `\{...\}` as literal braces, so
  an overbar name such as `~{RESET}` matched nothing.) The project loader behind `export_dsn` and
  `autoroute` had the same gap and now escapes the names from
  `netclass_assignments` too. Assignments made with an earlier version were
  lost on the first sync after they were made, so redo them (call
  `assign_net_to_class` again for each net) after upgrading.

- **Backend failures reach the client as MCP errors.** Most tools return the
  backend's JSON as it is, so a `{"success": false, ...}` reply went out as a
  normal result and an agent carried on as if the call had worked. Every
  tool registration is now wrapped once: a reply whose JSON says
  `success: false` is sent with `isError: true`. Replies that already set
  `isError`, and non-JSON content, are unchanged. A partial success is not
  flagged: when a batch tool (`batch_add_components`, `batch_connect`,
  `batch_add_no_connects`, `connect_passthrough`, `backannotate_footprints`,
  ...) reports applied work, an added, connected, placed or updated count
  above zero or a non-empty list of applied items, the reply stays a normal
  result with its list of failures, so `isError` means nothing happened and
  the call is safe to retry. `batch_connect` and `batch_add_no_connects`,
  which build their own reply text, follow the same rule.

- **Schematic batch edits no longer time out half-written.** `batch_connect`
  (and `batch_add_and_connect`, which uses it) wrote the file once per pin,
  re-parsing and re-serialising the whole sheet two or three times per
  label. On a real 11,000-line sheet that was about 2.4 s per label, so a
  12-pin part ran past the bridge's 30 s timeout. The bridge then restarted
  the worker mid-batch: only some of the labels were written, and the caller
  was told the call had failed, so a retry would duplicate the ones that
  landed.
  - Every pin is now resolved first, while the file is unchanged, and all
    labels and wires are written in one read-modify-write. Four labels on
    that sheet went from 9.6 s to 4.2 s, and the cost no longer grows with
    the number of labels.
  - Facing pins in the same batch are still joined by a wire, under the same
    straight-ahead rule as a label already in the file: a planned label off
    the pin's axis gets no diagonal wire.
  - With `replace`, the old labels are removed in the same write that adds
    the new ones, so a failed write leaves the sheet as it was instead of
    with the old labels gone. `replace` also clears the net's label at the
    stub end, and a stub wire already in the file is not added twice, so
    re-running a `stubLength` batch does not stack a second label and wire.
    A label this batch replaces is never the wiring target for another pin:
    the facing-label lookup reads the file before the write, and re-netting
    R1.2 from X to Y while R2.1 asked for X used to wire R2.1 onto Y.
  - `replace` also removes an earlier run's stub, whatever its length: the
    wire from the pin to a local label, and that label when no other wire
    uses it. A run with `stubLength` followed by a `replace` run without one
    (or with another length) left the old stub and label, and the pin on
    both nets. A wire that ends on another pin, or on a global or
    hierarchical label, is kept, and the reply warns when that leaves the
    pin on a second net. The "cleared by this batch" check now uses the
    clear's 0.5 mm tolerance, so a label a little off a pin is not both
    removed and used as a wiring target. A pin wired to another pin's label
    loses its own old label too, instead of joining the two nets.
  - `batch_move_components` and `batch_set_schematic_property_positions` also
    get the long timeout, so a very large sheet can't be cut off part-way.

- **`run_drc` reads the `includeWarnings` its JSON-RPC schema declares**
  (#407). It was never read, so warnings were always reported. With
  `includeWarnings: false`, kicad-cli is run with `--severity-error`, so the
  counts, the violations file and the text report hold errors only. The
  default is unchanged.

- **`list_library_footprints` reads the `filter` and `limit` its schema
  declares** (#407). Both were ignored, so a client asking for the first 10
  QFN footprints got the whole library. `filter` keeps names containing the
  text, case-insensitively, with `*` as a wildcard and every other character
  literal. `limit` caps the list after filtering and must be a positive
  integer. The list is now sorted by name, ignoring case, and the reply adds
  `total`, the number of matches before the cap, next to `count`. The
  JSON-RPC schema declares both parameters too. Node clients get the zod
  default of 100 when they pass no `limit`; when the list was cut, the reply
  says "showing N of M" and how to get the rest.

- **`add_component_annotation` is removed** (#407). It was registered but no
  Python command answered it, so every call failed with "unknown command",
  and KiCad has no per-component annotation it could map to. Text on the
  board is `add_board_text`.

- **`edit_component` is auto-saved like other board edits.** It was missing
  from `_BOARD_MUTATING_COMMANDS`, so a footprint swap or value change (also
  through `replace_component`) reported success but reached the board file
  only on an explicit `save_project`, unlike `place_component` or
  `delete_component`.

- **`add_board_text` applies its `style`** (#407). The schema offers
  `normal` / `italic` / `bold` and the Node tool sends it, but neither the
  SWIG nor the IPC handler read it, so every text came out regular. It now
  sets bold or italic on both paths, and any other value is refused.

- **`get_footprint_info` reads the library and footprint both schemas
  declare** (#407). The Node tool sends `library_name` and `footprint_name`,
  the JSON-RPC schema declares `library` and `footprint`, and the handler
  read only `footprint_name`. So the library was ignored (a name in two
  libraries came back from whichever was listed first), and a JSON-RPC call
  always failed with "Missing footprint parameter". A footprint that wasn't
  found now says "Footprint not found: ..." instead of failing with a Python
  error, and a `Library:Footprint` name in another library than `library` is
  refused.

- **`group_components` works: it creates a PCB group** (#407). The tool was
  registered but no Python command answered it, so every call failed with
  "unknown command". It now creates a `PCB_GROUP` named `groupName` holding
  the given footprints, and the board is auto-saved like other board edits.
  Nothing is created when a reference isn't found (the reply names it) or a
  footprint is already in a group, since KiCad allows only one (an unnamed
  group is named by its uuid).

- **`search_footprints` reads `+`, `.`, `(` and other characters literally,
  like `list_library_footprints`.** It only turned `*` into a wildcard and
  read the rest of the pattern as a regex, so `3x14+6` found nothing (`+`
  meant "one or more 4"), `.` matched any character, and an unbalanced `(`
  failed with "missing ), unterminated subpattern". Both tools now share one
  helper: substring, case-insensitive, `*` as a wildcard, everything else
  literal. The "did you mean" suggestions in `place_component` use it too.

- **`search_footprints` reads the `query` its JSON-RPC schema declares**
  (#407). The handler only read `pattern` (sent by the Node tool) and
  `search_term`, so a JSON-RPC client that sent the required `query` searched
  for `*` and got the first 20 footprints, whatever it asked for. `pattern`
  still takes precedence, then `query`, then `search_term`.

- **`replace_component` works: it is now an alias of `edit_component`**
  (#407). The tool was registered but no Python command answered it, so every
  call failed with "unknown command". It now sends `edit_component`: the
  footprint is `newFootprint`, or `newComponentId` when that is in
  `Library:Footprint` form, and `newValue` becomes the value. Any other
  `newComponentId` without `newFootprint` is refused with a message instead
  of being guessed at. A blank `newFootprint` or `newValue` counts as absent.

- **`add_library_symbol_property` no longer breaks the schematic when it
  updates a property** (#379). The update matched the old property with a
  pattern that stopped at the first `)`, the one closing `(at x y angle)`, so
  the old `(effects ...)` lines and one closing paren were left behind and
  the file no longer parsed. The tool now uses the `add_symbol_property`
  write path from #362: it replaces the whole property block, keeps the
  field's position, font, justification and hidden state unless the call
  sets them, ignores same-named properties inside units, adds a new property
  before the symbol's units in every layout, and refuses to write when the
  edit would unbalance the file or leave the property outside the symbol.

- **macOS: KiCad process detection no longer matches this server.** The server
  runs on KiCad's bundled Python inside `KiCad.app`, so `pgrep -f "KiCad|pcbnew"`
  always found the server itself and `is_running()` was True with KiCad
  closed. It now matches the `kicad`, `pcbnew` and `eeschema` processes by
  exact name, as the Linux branch does.

## [2.9.0] - 2026-11-11

### New MCP Prompt

- `pdn_dc_review` — Checklist for a DC power-distribution review using
  `get_stackup`, `summarize_vias`, `summarize_net_copper`, `query_traces`, and
  `query_zones`. It does not ask for a copper solve or an impedance curve this
  server cannot produce. Target impedance is the allowed ripple divided by the
  load's transient step.
- `emc_shield_review` — Checklist for a shield review from the board geometry
  (`get_component_list`, `get_stackup`, `summarize_vias`). It does not assume a
  near-field solver. A caller may paste a comparison; the prompt does not
  invent one.

### New Tools

- **`set_voltage_clearance_rules`** (#490, @dp-web4) — clearance and creepage rules graded by
  the working voltage between net classes, written as a managed block at the
  end of the board's `.kicad_dru` (a re-run replaces the block; hand-written
  rules stay). Each class gets its potential against a shared reference, a
  number for a fixed node or `[min, max]` for one that swings; the working
  voltage of a pair is the largest difference their ranges can show, and
  `pairs` sets it directly for classes in separate domains. The `spacing`
  table (working voltage to clearance and optional creepage) comes from the
  user's standard; the tool supplies no values, refuses a table whose spacing
  falls as voltage rises or that drops creepage in a higher row, and refuses a
  working voltage above the table's last row. The write is refused when the
  rest of the `.kicad_dru` does not parse, because KiCad silently ignores
  every rule in a file it cannot parse. `excludeUnconnectedNets` (default
  off) leaves KiCad's `unconnected-(...)` nets out of the "other nets" rules.
  Needs KiCad 9 or newer (`creepage`, `hasNetclass()`); on KiCad 8 the tool
  refuses and writes nothing.

- **`get_stackup`** (#457, #462, @karu2003) reads the stackup from the saved
  board file: every copper, dielectric, mask and silk row with its thickness in
  millimetres, a thickness locked in the stackup editor, and the board's own
  layer names beside the canonical ones. Pass `expected` to compare the rows
  with a recipe in the same call (tolerances 0.001 mm and 0.01 for
  permittivity by default).
- **`set_stackup_layer`** (#461, @karu2003) sets one stackup row's thickness,
  and for a dielectric its material, relative permittivity and loss tangent.
  The row is named by index or layer name, and only the fields passed change.
- **`summarize_vias`** (#458, @karu2003) counts vias without listing them: the
  total, how many run F.Cu to B.Cu, a drill histogram and the layer spans,
  filtered by net, rectangle, drill or layer. A stitched ground net can hold
  thousands of vias, too many to list in a reply.
- **`summarize_net_copper`** (#460, @karu2003) summarizes one net's copper
  without listing it: the track, via and zone counts, the layers, the bounding
  box, and a shape (`vias_only`, `tracks_only`, `zones_only`, `empty` or
  `mixed`). An unknown net is an error rather than an empty result.

### New Features

- **`audit_via_nets`: compare every via's net with a reference board**
  (#493, @dp-web4). KiCad can change a via's net when it saves a board, with
  no error. DRC doesn't flag it, because the board stays self-consistent,
  just wrong. Seen on KiCad 10 on a real board: a via inside a zone of
  another net took the zone's net, and after an autorouter import a GND via
  came back on ISENSE_ADC and two VBAT vias came back as GND. The reliable
  check is a via-by-via comparison with a known-good version.
  - The reference is a `.kicad_pcb` file or a git revision of the same file
    (`HEAD`, `HEAD~1`, a sha). The board compared is the saved file, since
    the change happens on save. A revision is resolved to a commit with
    `git rev-parse --verify --end-of-options` before anything is read, and
    one starting with `-` is refused, so the tool never hands git an option
    (`--output=X` would have made `git show` write a file).
  - Vias are matched by UUID, then by position and layer pair, since an
    import can give vias new UUIDs.
  - The reply lists each via whose net changed (position, layers, old and
    new net, how it was matched), plus a count per transition such as
    `"VBAT -> GND": 2`, and the vias added, removed and moved.
  - Read-only, so it is available in `readonly` mode.
- **`autoroute` can route a chosen set of nets** (`routeNets`, `excludeNets`,
  names or globs such as `/HV PWR/*`). Freerouting routes every net in the
  DSN; the selection is applied to the DSN copy, so nets left out keep their
  pads and copper on the board as obstacles but get no routing. That lets an
  isolated high-voltage board be routed one domain at a time (pack-side nets
  inside their region, then the logic nets) and leaves high-current nets for
  hand-drawn pours. The left-out nets' existing tracks, arcs and vias become
  keepouts in the DSN (Freerouting drops the wires of nets it does not know)
  and are locked for the session import, which KiCad keeps locked tracks
  through, so routing in passes keeps the earlier passes with the same
  objects, UUIDs and groups. The reply lists `netsLeftOut`.
- **`autoroute` keeps tracks off plane layers: `signalLayers` and
  `layerTraceCosts`.** KiCad exports every copper layer as `(type signal)`,
  so Freerouting ran tracks across the inner planes of a 4-layer board and cut
  one into seven islands. `signalLayers` (e.g. `["F.Cu", "In2.Cu", "B.Cu"]`)
  marks the other copper layers `(active off)` in a Freerouting rules file
  passed with `-dr`: no tracks there, vias still pass through.
  `layerTraceCosts` (e.g. `{"In1.Cu": 5}`) keeps a layer usable but prices
  tracks on it, for a plane that may carry the odd track where nothing else
  fits. Names may be canonical or the board's own (a renamed F.Cu is found
  either way, since the DSN uses the board's names); a name the board lacks
  is refused rather than ignored. The file holds only what was asked for, so
  Freerouting's own per-layer defaults stay in force elsewhere. The reply
  lists the restricted layers by the board's names in `tracksKeptOffLayers`.
  A board-sized wire keepout was tried first and is the wrong tool: Freerouting
  then places no vias at all (0 vias, 111 unrouted against fanout escaping
  244/304 pins on the same DSN).

- **Operating modes: a readonly mode for review agents, and a manufacturing
  mode** (#443 and #444, @b0gdaniy). `KICAD_MCP_OPERATING_MODE=readonly`
  leaves only the tools that cannot change the design, the project, libraries
  or KiCad's settings, nor drive its GUI. `manufacturing` adds the export
  tools. Unset, or `write`, nothing changes.
  - The mode names and the idea are from #443. The implementation differs in
    two ways. Each read-only tool is on an explicit list, checked against its
    handler, instead of being picked out by a `get_`/`list_`/`find_` name
    prefix, so a new tool stays hidden until someone reviews it. And
    disallowed tools are removed from the tool list through the same switch
    toolboxes use, instead of being listed and then refused.
  - A value the server doesn't recognise counts as `readonly`.
  - The mode combines with `KICAD_MCP_TOOLBOXES`, and read-only tools carry
    MCP's `readOnlyHint` annotation in every mode.

- **`get_component_list` filters by region** (#459, @karu2003).
  `boundingBox` keeps the footprints whose anchor lies inside a rectangle;
  `matchPadCenter` also keeps one when any pad centre is inside, and
  `includePads` adds each pad's number, net and position.

### Bug Fixes

- **`autoroute`, `import_ses` and `refill_zones` no longer make the next
  auto-save refuse.** All three write the board file themselves but did not
  record that write, so the session still held the file's signature from
  before the command. The auto-save after the next board edit (and
  `refill_zones`' own) then found the file changed, reported "the on-disk PCB
  file's contents changed externally", and left the edit only in memory, as
  it did for every later edit until the project was reopened. They now record
  the file after a successful save of the session's own board. A save that
  fails, or that goes to a different file, records nothing, so a real external
  edit is still refused.

- **A sheet with exactly one hierarchical label no longer breaks board
  creation.** kicad-skip returns a collection for two or more hierarchical
  labels (or no-connects), but the bare element when there is exactly one.
  `getattr(sch, kind, None) or []` then raised "`__bool__` should return bool,
  returned str", so `create_board_from_schematic` and
  `sync_schematic_to_board` failed on such a project. Iterating the bare
  element would also have walked its children instead of the items. A new
  `utils.skip_items.skip_items(sch, kind)` always returns a list of items.
- **`batch_connect` no longer draws diagonal wires to a "facing" label.** A pin
  was joined by a wire to any label of its net within 14 mm whose orientation
  was opposite its own, wherever that label was. A label 9 mm across and 10 mm
  down got a diagonal wire, and a label behind the pin got a wire back across
  the symbol body. A label now counts as facing only when it lies straight out
  in front of the pin, on the pin's axis; otherwise the pin gets its own label.
- **Library listing and search find KiCad's global tables wherever KiCad
  keeps them, and on a fresh install.** `list_symbol_libraries`,
  `list_libraries`, `search_symbols` and the loader behind
  `add_schematic_component` each had their own list of `~/.config/kicad/<ver>`
  paths, so with `KICAD_CONFIG_HOME` set (KiCad's own override, and how a
  user-space or CI install keeps its configuration), or with `XDG_CONFIG_HOME`
  or `%APPDATA%` elsewhere, they reported 0 libraries while
  `list_library_table` showed the table. They now share the table editor's
  discovery, and before KiCad has created a user table they read KiCad's
  stock `template/sym-lib-table` and `fp-lib-table`, so the bundled libraries
  are listed on a fresh install too. The writers still only use a table the
  user already has. One behaviour change: the symbol loader used to read
  every `8.0`, `9.0` and `10.0` global table it found; it now reads only the
  newest version's table, as KiCad does, so a library registered only in an
  older version's table has to be added to the current one.
- **`add_via` keeps the net it was given inside another net's zone.** It
  created a non-free via, and KiCad 10 gives a non-free via the net of the
  copper it touches when the board is saved. A via placed inside a filled
  zone of another net, before anything of its own net reached it, was written
  to the file on the zone's net, while the reply named the requested one: on a
  battery board with a plane in every cell, a CMGND via came back as the
  cell's supply net and shorted. `add_via` now makes a free via, as KiCad's
  Add Free-Standing Via does, and reports the net the via has.
- **STM32 and other symbols with parentheses in pin names load again.** KiCad
  writes a `(` inside a quoted string as is, so the stock STM32 libraries have
  pin names like `"PA13(JTMS"`. Twenty block scanners counted every `(` and
  `)`, including those inside strings, so a single quoted `(` threw them off
  to the end of the file. `list_symbol_pins`, `add_schematic_component` and
  `import_symbol` failed on every `MCU_ST_STM32H5` symbol. Once such a symbol
  was in a schematic, adding any other symbol type failed with "No
  lib_symbols section found". The same miscount affected datasheet
  enrichment, library property edits, symbol removal, `replace_instance_lib_ids`,
  sheet lookups, `add_sheet_pin`, footprint pad and 3D-model edits, the
  footprint parser and `.kicad_dru` rule lookup. They all use the string-aware
  `match_paren` now, plus a new `paren_delta` for the scanners that read line
  by line. (The matcher in `schematic_handlers` was already string-aware;
  this brings every other scanner in line with it.)
- **Every schematic tool that takes a `position` accepts `[x, y]` and
  `{"x": .., "y": ..}`.** `add_schematic_text`, `add_schematic_hierarchical_label`
  and `add_sheet_pin` took a list; a dict passed their length check and then
  failed with "Failed to add text annotation". `delete_schematic_net_label`
  took a dict; a list raised. Either shape now works everywhere, in the MCP
  schemas as well as the Python handlers, and a malformed one is refused with
  a message naming both shapes. `delete_schematic_net_label` refuses a
  position that is present but malformed instead of treating it as absent,
  which would have deleted the only label of that name.
- **`search_footprints` with `library` searches that library.** The filter was
  applied after a search of every library that stopped at `limit * 10`
  matches, so a library listed late in the table returned nothing once earlier
  libraries had used up that budget. With the stock tables, `P2.54mm` in
  `Connector_PinSocket_2.54mm` came back empty although the library has 278
  matches, and a user library added after the `KiCad` row was hardly ever
  reached. The search now scans only the requested library.
- **`sync_schematic_to_board` and `create_board_from_schematic` take nets from
  KiCad's own netlist.**
  - **Before.** Pad nets came from a built-in walker that followed wires and
    labels geometrically. It disagreed with KiCad whenever a net changed name
    across a sheet boundary or a label sat mid-wire, and it wrote flat names
    (`SWDIO`, not `/MCU/SWDIO`). On a real 77-part, 9-sheet board, 304 of 333
    pads ended up on a net KiCad disagrees with, and KiCad's parity check
    reported 349 issues, while the tool said success.
  - **Now.** Nets come from `kicad-cli sch export netlist`, read in the
    S-expression format because the XML writer unescapes names (`ADC7/PB6`
    instead of KiCad's `ADC7{slash}PB6`). Each footprint is linked to its
    symbol by path, and symbol values, fields and the BOM/DNP flags are carried
    over, as KiCad's Update PCB does. The same board now has 0 pads that
    disagree with KiCad and 3 parity issues, all in the design itself.
  - **Also reported.** The reply says `netSource`. Pads that aren't pins of
    their symbol have their net cleared (`pads_cleared`). Footprints that
    differ from the symbol's, in name or in library, are listed in
    `footprint_changes_pending`, not swapped; only a footprint with no
    library nickname at all (what older versions of this tool wrote) gets
    the symbol's nickname. New fields are created hidden on the Fab layer,
    as KiCad does. Field values with line breaks come through intact: the
    netlist reader maps KiCad's `\n`, `\r` and `\t` escapes back.
  - **Fallback.** Without kicad-cli the built-in walker is still used, with a
    warning.
- **`autoroute` keeps every outline of a keepout.** KiCad's Specctra export
  writes only the first outline of a rule area, so a keepout drawn as several
  polygons reached Freerouting as one. On a real high-voltage board a keepout
  built from many voltage halos lost all but one, and Freerouting put logic
  vias 0.4 mm from 400 V pads that needed 1.5 mm. The missing outlines are
  now appended to the DSN in the form KiCad writes the first (`keepout`,
  `wire_keepout` or `via_keepout` per the area's flags). Holes are still not
  exported, which keeps copper out rather than letting it in.

- **`import_eagle_project` no longer replaces a schematic that is open in
  KiCad.** It writes `<output_dir>/<project_name>.kicad_sch` without checking
  whether that file exists, so re-importing into an open project overwrote it
  the way `create_project` did before #473. It is now refused like the other
  schematic writers. The test that keeps the guarded list current scans every
  tool file instead of only the schematic ones, so a writer added elsewhere
  fails it until it is guarded or listed as not writing a schematic.
- **Saves after `sync_schematic_to_board` are no longer refused as an
  external change.** The sync writes the board file itself but did not record
  that write, so the auto-save that follows it, and every later one in the
  session, reported the file as "changed externally" and kept the change in
  memory only. `create_board_from_schematic` followed by another sync hit the
  same refusal.
- **`add_zone`, `export_position_file` and `export_vrml` work.** They were
  listed and documented, but every call failed with "Unknown command". They
  now run `add_copper_pour`, `export_pos` and `export_3d_cli` with translated
  parameters.
- **`add_copper_pour`** reports an unknown net as an error instead of adding a
  zone with no net, exposes `priority`, `fillType`, `minWidth` and a new
  `padConnection` (`thermal`/`solid`/`none`), and works over IPC: that handler
  read `points` while the tool sends `outline`. The IPC path now applies the
  same checks as SWIG: point units are converted to mm, an unknown net is an
  error, and `padConnection` is written to the zone.
- **Schematic batches no longer time out on large symbols.** Placing one STM32
  symbol took longer than the 30 s default, and the abandoned batch left a
  schematic that would not load. The batch schematic commands,
  `create_board_from_schematic` and `run_erc` get the long allowance, and
  `KICAD_MCP_COMMAND_TIMEOUT_MS` raises the floor for every command.

- **A wire ending on the middle of another wire now gets its junction, and
  keeps one it already has.** KiCad connects such a T only with a junction at
  the meeting point. KiCad's editor splits the through-wire there, but wires
  written by a tool usually aren't split. `sync_junctions` counted wire ends
  only, so it added no junction (KiCad left the T open, and ERC reports
  `unconnected_wire_endpoint`). Worse, it deleted a junction that was
  already there, cutting a working connection. It runs on every `add_wire`,
  `delete_wire`, move and rotate, so one edit anywhere on a sheet could
  disconnect a T elsewhere on it.
  - The through-wire now counts as two connections, as its halves would
    if split.
  - A pin sitting mid-wire is still not dotted: KiCad treats it as
    unconnected, and a junction would change the netlist.
  - A plain crossing is still not dotted.
- **No-connect flags and junctions now work on hierarchical child sheets.**
  A child sheet has no `(sheet_instances)` block. `add_no_connect` returned
  False there ("No sheet_instances section found"), so
  `batch_add_no_connects` failed for every pin of every part below the root
  sheet. `sync_junctions` skipped its insert, so no junction a child sheet
  needed was ever written, and a tool-drawn T on a child sheet stayed open.
  Both now append at the end of the sheet, as `add_label` and `add_wire`
  already did. KiCad's ERC confirms a no-connect placed on a child sheet
  clears that pin's `pin_not_connected`.
- **`find_orphaned_wires` no longer reports wires to sheet pins as orphaned.**
  On a real 3-sheet design whose ERC shows no dangling wire, the root sheet
  came back with 38 "orphaned" wires: every wire to a hierarchical sheet pin.
  Pruning them, the natural next step, deleted live wires back through
  whole nets (93 on that sheet before nothing was left to remove). Sheet pins
  and hierarchical labels now count as connections, as does a wire end on
  another wire's interior at a junction (KiCad connects such an unsplit T).
  The same design now reports 0 on every sheet, matching ERC.

- **`add_via` reads the parameters its schemas declare** (#407). The SWIG
  handler indexed `position["unit"]`, so a call without the optional `unit`
  failed with `'unit'`. JSON-RPC calls (`x`, `y`, `diameter`, `netName`) were
  refused as `Missing position`, and the IPC handler took `x`/`y` as mm
  whatever their unit. Both handlers now share one parameter reader: `unit`
  defaults to mm, the JSON-RPC names are accepted, a net that does not exist
  is reported instead of leaving the via unconnected, and a `viaType` other
  than `through` is refused instead of quietly adding a through via.
- **Autoroute with several attempts no longer crashes with `PermissionError`
  on a rootful Docker engine** (#477). The best-of-N restore step copied the
  winning SES over the existing file with `shutil.copy2`, which needs write
  permission on that file; on a rootful Docker engine the file is still
  owned by the container. It now writes to a sibling path and renames over
  the existing file instead, which only needs write permission on the
  directory.
- **Schematic edits are refused while the schematic is open in KiCad** (#472).
  KiCad keeps its own copy of an open schematic and does not reload it when
  the file changes on disk, so saving there silently overwrote what the
  schematic tools wrote. Commands that edit a schematic now ask KiCad over IPC
  which schematic is open and refuse if it belongs to the same project. Tools
  that write only on request (`lint_offgrid` with `fix`, `dryRun: false`,
  `apply`) are refused only then, and previews (`dryRun`/`dry_run`) pass.
  Every file `update_symbol_from_library` would write is checked,
  `backannotate_footprints` without `schematicPath` checks the board's
  schematic, and `create_schematic` and `create_project` no longer replace an
  open schematic with an empty one. Set
  `KICAD_ALLOW_OPEN_SCHEMATIC_EDITS=true` to allow them anyway; the opt-in
  Windows reload (`KICAD_INTERACTIVE_SCHEMATIC`) is unaffected.
- **`run_drc` reports unconnected items and schematic-parity issues, and
  refills zones first on KiCad 10.** kicad-cli's JSON report keeps three
  lists, and only `violations` was read, so missing connections
  (`unconnected_items`) and schematic mismatches (`schematic_parity`) were
  never reported: a board with unrouted nets could come back with no errors.
  All three are read now, the summary counts them `by_category`, and each
  violation in the saved file keeps its `category` and the `items` it names
  (description, uuid, position). `get_drc_violations` uses `run_drc`, so its
  counts now include unconnected items too.
  - With KiCad 10 kicad-cli, DRC refills zones before checking, as the DRC
    dialog does by default; on a 13-cell battery board with stale fills,
    about 400 of 584 reported violations were clearance errors against old
    fill copper. The refill is not saved: the reply says
    `zonesRefilled: true` and notes that exports plot the saved fills.
    `refillZones` set to false turns it off. KiCad 8 and 9 have no
    `--refill-zones`, so there the check runs on the saved fills and says so
    (`zonesRefilled: false`).
  - `schematicParity` set to true adds the schematic check, with a warning
    when kicad-cli could not load the schematic.
  - A failed kicad-cli run reports stdout's last lines when stderr is empty.
- **`export_svg` writes the SVG it reports** (#467). It plotted without
  opening a plot file first, the same mistake #456 fixed in `export_gerber`,
  so no file was written while the reply said success. It now writes one SVG
  with the requested layers and returns the file KiCad actually wrote, which
  is named `<board>-<name>.svg` like the PDF export. Both `export_svg` and
  `export_pdf` now take that name from KiCad and fail if the file is missing,
  instead of reporting a path nobody checked.
- **Board tools keep working after an image render** (#479).
  `get_board_2d_view` and the schematic view rasterize with pymupdf, which,
  like pcbnew, is a SWIG module. On builds where both use the same SWIG
  runtime version, they share one type table, and pymupdf loading after pcbnew
  replaced pcbnew's iterator class. Every later loop over board drawings,
  tracks or footprint graphics then failed with
  `'SwigPyIterator' object has no attribute 'next'` until the server
  restarted; `list_graphics` was the most visible casualty. If you never saw
  that error, your build keeps the tables separate and was not affected (seen
  with KiCad 9.0.8 from Ubuntu 26.04 and pymupdf 2.1). The server now imports
  pymupdf before pcbnew, and both view tools re-register pcbnew's iterator
  class after loading pymupdf, so the import order no longer matters.
- **Prompts include the arguments you pass** (found while reviewing #470).
  Every prompt's text marks its arguments with `{{name}}`, but no handler
  filled them in, so the model received the literal `{{requirements}}` and the
  user's text was dropped. All 18 prompts now substitute their arguments; an
  optional one left out reads "(not provided)".

- **`modify_trace` applies its changes on the IPC backend** (#515, @rmskkn).
  It compared track ids in protobuf text form (`value: "..."`) with plain
  UUIDs, so it never found the track, and it accepted only F.Cu and B.Cu. It
  now matches on the UUID, accepts all 32 copper layers, and changes a via's
  diameter too. `query_traces` ids now feed straight into it.
- **Project libraries survive a move** (#488, @dp-web4).
  `register_symbol_library` and `register_footprint_library` with
  `scope="project"` wrote absolute paths, so a project broke when it was moved
  or cloned. A library inside the project is now written as
  `${KIPRJMOD}/...`, as KiCad's own library manager does. One outside it stays
  absolute, and an existing absolute row still counts as registered.

### Tooling

- **CI jobs time out instead of hanging for six hours.** No job in
  `ci.yml` set `timeout-minutes`, so GitHub's 360-minute default applied. On
  2026-11-06 a KiCad 10 integration leg on the #505 merge train sat in the
  KiCad PPA install step for over 25 minutes (normally under 2) until it was
  cancelled by hand, and the required `CI passed` check stayed pending the
  whole time. Every job now has a limit of about 3x its slowest successful run
  on `main` (10 minutes at least; 35 for the integration tests). The KiCad
  install step also has its own 25-minute limit, apt drops a connection that
  sends nothing for 60 seconds and retries the file, and each apt command is
  retried up to 3 times. A timed-out job counts as failed, so `CI passed`
  fails with it.

- **MCP SDK 1.32.1, and `npm audit` clean again** (#463, @rmskkn). Clearing
  the remaining advisories also dropped the unused `@types/glob`
  devDependency, whose old `@types/minimatch` broke `tsc` (the error in #15).
- **Vitest 4** for the TypeScript tests (#512, @TimChild).

## [2.8.3] - 2026-10-25

### New Features

- **Linux setup helper**: `setup-linux.sh` detects KiCad's Python bindings,
  verifies runtime dependencies, previews Claude Desktop configuration, and
  merges its server entry while preserving unrelated settings and backing up
  the original file. Generated paths keep virtual-environment packages ahead
  of system modules to avoid mixed CFFI versions. `--verify` and `--apply`
  reject missing or broken dependencies in the generated environment.
- **Toolboxes: start with a core of tools and open the rest by category**
  (#446). The server offers 247 tools, every definition a client loads costs
  context, and VS Code Copilot refuses more than 128. With
  `KICAD_MCP_TOOLBOXES=core`, a client starts with 37 tools: the 33 core tools,
  `search_tools`, and three new controls, `list_toolboxes`, `open_toolbox` and
  `close_toolbox`. Each tool category is a toolbox. Naming toolboxes instead,
  as in `KICAD_MCP_TOOLBOXES=schematic,drc`, opens them from the start. Without
  the setting nothing changes.
  - Opened tools are ordinary tools with their real schemas. The server
    enables them and sends one `notifications/tools/list_changed`, and the
    client reads the list again; nothing is called indirectly. The
    `execute_tool` dispatcher of the first design was removed because the
    model invented arguments for tools it had never been shown.
  - Claude Code and VS Code Copilot can use opened tools from the user's next
    message. Claude Desktop does not re-read the tool list until it restarts,
    so there the toolboxes go in the setting.
  - The 60 tools that were in no category now have one, so `search_tools`
    finds every tool and every tool belongs to a toolbox (#345). Three new
    categories hold some of them: `footprint` (footprint creation and 3D
    models), `import` (Eagle and other vendor formats; `import_pcb` moves
    here from `board`) and `jlcpcb` (the JLCPCB catalog and LCSC datasheets).
    `save_as` joins the core tools.

### Bug Fixes

- **Tool calls during server start-up wait instead of failing** (#453,
  reported by @ToThePointTechDev). The server connects the MCP transport first
  and then checks that pcbnew imports, which takes from 100 ms to a few
  seconds, before it starts the Python worker. A tool call in that window found
  no worker and no restart in progress, and failed with "Python process for
  KiCAD scripting is not running". supergateway sends its first call right
  after initializing and hit this every time. Calls now queue from the moment
  start-up begins and run once the worker is ready; if start-up fails, they are
  rejected with the start-up error instead of waiting forever.
- **`download_jlcpcb_database` completes, and says why when it doesn't**
  (#454, reported by @ToThePointTechDev). Both sources download and convert
  fine; three things around them failed.
  - The command ran under the 30-second default timeout, which a catalog
    download always exceeds, so the worker was restarted part way through and
    the files were cut short. It now has an hour.
  - The failure message was fixed text ("install a 7z CLI…"), even when 7z was
    installed; the real exception went only to the worker log. The message now
    leads with each source's error, mentions 7z only when it is missing, and
    the tool reports an error instead of a normal result.
  - yaqwsx republishes its split archive daily with volumes of identical size,
    and the cache kept any volume over 1000 bytes. Volumes from an older or
    interrupted download mixed with a new `cache.zip` gave an archive 7z
    rejected. The cache now records which build it holds and starts over when
    upstream has rebuilt, and keeps a volume only at its published size,
    resuming a shorter one.
  - The size hints were corrected: CDFER is about 400 MB, yaqwsx about 230 MB.
- **`export_gerber` writes the Gerber files it reports** (#455 and #456,
  @cornellana). On the SWIG backend it plotted each layer without opening a
  plot file first, so no file was written, and it still listed every layer as
  exported. Each layer now gets its own file, closed properly, with the names
  `kicad-cli pcb export gerbers` uses. A KiCad demo board went from 0 files to 20. `export_gerbers` and `export_gerber_single` use kicad-cli and were not
  affected.
- **Courtyard checks see multi-outline courtyards** (#406 reported by
  @joseluu, #452 by @YORROY123). A footprint whose courtyard is several
  separate outlines, such as an M.2 or MCU header module, was tested as one
  box around all of them, so `check_courtyard_overlaps` and placement saw
  collisions in the gaps between the outlines. Each outline is now tested as
  its own box.
- **`route_differential_pair` works from Node, and its gap is the gap** (#407,
  #450 by @YORROY123). The zod schema declared `positivePad`, `negativePad`, `positiveNet` and
  `negativeNet`; the handler read `startPos`, `endPos`, `netPos` and `netNeg`,
  so every call from a Node-fronted client answered "Missing parameters". The
  JSON-RPC schema declared a third set (`positiveName`, `negativeName`,
  `points`). Two pads cannot describe a segment anyway, so both schemas now
  declare what the handler routes, a centreline from `startPos` to `endPos`,
  and the handler reads `positiveNet` / `negativeNet`, keeping `netPos` /
  `netNeg` for existing callers. Once calls got through, a second fault showed:
  each trace was offset by `gap / 2`, which spaces the centrelines by `gap` and
  leaves only `gap - width` of copper between them. With the README's own
  example (0.2 mm width, 0.15 mm gap) the two traces overlapped by 0.05 mm,
  shorting the pair. The offset is now `(gap + width) / 2`, so `gap` is the
  edge-to-edge spacing KiCad's differential pair rules mean by it.
- **`get_nets_list` returns the statistics it advertises, and `get_net_pads`
  answers in the unit asked for** (#407, #451 by @YORROY123). `get_nets_list`
  declared `includeStats` and `unit`, and this reference documented the track count,
  via count and total length they would add, but the handler read neither and
  never returned statistics. With `includeStats` each net now carries
  `stats` (`trackCount`, `trackLength`, `viaCount`) with lengths in `unit`.
  The IPC handler reports the same fields from the live board. `get_net_pads`
  declared `unit` and always answered in mm. Positions, sizes, drill sizes and
  bounding boxes now follow it. Both tools reject an unknown unit instead of
  quietly using mm. Calls without these parameters return exactly what they
  did before.

### Tooling

- **Release runs for the same tag no longer race.** Pushing the v2.8.2 tag
  started two identical Release runs a second apart. The second found the
  release already published and `stable` already moved, so nothing went wrong.
  If the two had overlapped, both would have tried to create the release;
  GitHub accepts only one, so the other run would have failed on a good
  release. Runs for the same tag now wait for each other.
- **MCP SDK 1.31.0, and `npm audit` is clean for production dependencies.**
  The SDK moves from 1.29.0 to 1.31.0, the newest release of the 1.x line.
  For a stdio server like this one, the changes are clearer messages when a
  tool call's arguments fail validation, a fix for zod 3.25 literals, and a
  10 MB limit on a single incoming message (the largest batch requests are far
  below it). `npm audit fix` then updated ten packages within their allowed
  ranges, which clears all six advisories in production dependencies. Those
  were in the SDK's HTTP server support and in Express, none of which this
  server runs. The development-only packages with non-breaking fixes were
  updated the same way. The five advisories left are in the test toolchain and
  need a vitest major upgrade, so they wait for a change of their own.

## [2.8.2] - 2026-09-25

### Bug Fixes

- **KiCad 10: the stock symbol and footprint libraries were not found** (#438
  and #439, @zerthimon). KiCad 10's global `sym-lib-table` and `fp-lib-table`
  hold a single `(type "Table")` row that points to a second table listing
  every stock library. The loaders followed that row only when its URI was
  already an absolute path. KiCad can also write it as
  `${KICAD10_TEMPLATE_DIR}/sym-lib-table`, a variable KiCad defines internally,
  and then `search_symbols` found none of the stock libraries,
  `list_library_symbols` failed for `Device`, and the warning before removing
  the row said it stood for 0 libraries. The row's URI is now resolved like
  any other, the template directory is found from the KiCad install, and a
  table already read is skipped, so a table that includes itself cannot loop.
  The 223 stock symbol and 155 footprint libraries are found on KiCad 10.0.6
  on Linux and on KiCad 10.0.5 on Windows. The path variables are now built
  once per table load instead of once per row, which took a table load from
  about 460 ms to 4 ms.
- **`add_hierarchical_sheet` wrote a sheet block KiCad rewrites** (#436 and
  #437, @zerthimon). The block used the property names `Sheet name` and
  `Sheet file`, where KiCad writes `Sheetname` and `Sheetfile`, and the page
  number went into the root's `(sheet_instances ...)`, where KiCad keeps only
  page 1. KiCad 10 flagged the block when the project was opened and rewrote
  it on save. The block now carries its own `(instances ...)` entry under the
  project name, with one path and page for each use of the parent sheet, and
  page numbers are unique across the project instead of within the parent
  file. The parent's uuid is read when quoted, as KiCad writes it. A parent
  without `(sheet_instances ...)`, which is every sub-sheet KiCad saves, no
  longer fails with "Could not find (sheet_instances in schematic". Files
  with either spelling are still read.
- **A line break in a value made KiCad drop the whole sheet** (found through
  @zerthimon's report in #423). Values the server writes into a quoted token
  went through `escape_sexpr_string`, which escaped only the backslash and the
  quote. KiCad writes a line break as `\n` and reads a file line by line, so a
  raw line break left the token unterminated. A multi-line Description set
  with `edit_schematic_component`, a sheet property or a library symbol
  property made a root schematic fail to load. In a sub-sheet it left the
  whole sheet out of the design without an error: on KiCad's
  complex_hierarchy demo, one such value took the netlist from 68 components
  to 10 while kicad-cli still exited 0. Line feeds and carriage returns are
  now escaped the way KiCad writes them and decoded the way KiCad reads them.
  - Hierarchical label and sheet pin names, and the name and value
    `add_library_symbol_property` writes, were not escaped at all.
  - `get_schematic_component` read field values with a pattern that stopped
    at an escaped quote, so a field such as `power:GND`'s Description went
    missing from its result. It now returns every field, decoded.

### Tooling

- **Release staging: protected `main`, a `stable` branch, and release
  automation.** Changes were merged by pushing to `main`, which had no branch
  protection. Every install path in the README cloned `main`, so each merge
  reached users as soon as it landed. Releases were cut by hand, and the version
  number lives in nine places that drifted (the README citation said 2.3.0 for
  five releases).
  - `main` now requires a pull request whose `CI passed` check succeeds and
    which is up to date with `main`. `CI passed` is a new CI job that succeeds
    only when every other job did, so the rule survives matrix changes.
  - A new `stable` branch holds the latest release, and the README install
    steps clone it.
  - `npm run release -- <version>` writes the version everywhere, sets the
    citation year and cuts the CHANGELOG.
  - Pushing a `v*` tag runs a Release workflow. It checks the tag, publishes
    the GitHub release with notes from the README's "What's New" section
    (`npm run release:notes`) and moves `stable`.
  - `tests-ts/release-tooling.test.ts` fails CI when a version string disagrees
    with `package.json`.

  The process is described in `docs/RELEASING.md`.

## [2.8.1] - 2026-09-23

### Bug Fixes

- **KiCad 10: global library tables and PCM paths** (#425). Three lookups still
  assumed KiCad 9's configuration directory, and on a machine with only KiCad 10
  they failed without an error:
  - `register_footprint_library` and `register_symbol_library` with
    `scope: "global"` searched only `kicad/9.0`. With no table there they created
    one and reported success, but KiCad 10 never reads it. With `APPDATA` unset,
    as on Linux and macOS, the first candidate was even a relative `kicad/9.0`
    under the server's working directory. Both now add to the newest KiCad
    version's existing table, and fail when there is none. KiCad sets up its
    stock libraries on first start only when that table is missing, so a
    created table holding one row would hide all of them.
  - `${KICAD10_3RD_PARTY}` (libraries installed by the Plugin and Content
    Manager) did not resolve at its default location unless it was set in the
    shell, because the footprint side read only the 9.0 configuration and
    defaulted to 9.0. The symbol and footprint managers now share one lookup:
    the shell, then the newest configuration's own variable, then that version's
    default location. The symbol side also gains the Linux default,
    `~/.local/share/kicad/<version>/3rdparty`.
  - The Windows `cairo-2.dll` preload looked only in `Program Files\KiCad\9.0`
    and `8.0`. It now tries the `bin` directory of every discovered KiCad
    install, newest first, so a server running from a venv finds KiCad 10's
    DLL.

  `KICAD_CONFIG_HOME` is honoured when set. The "Could not find KiCad 3rd party
  directory" message is now debug-level. It was logged four times for every
  footprint-table row, 85,568 times in one worker log on the machine this was
  tested on.

- **Parts on a sheet used more than once, or kept in a subdirectory, get
  KiCad's instance paths** (#428). A placed symbol records its reference once
  per use of its sheet, each under a path from the root sheet. Three cases were
  still wrong after #424:
  - A sheet used more than once got one entry, for its first use only. With
    KiCad 10.0.5 the netlist then lists the part twice and `kicad-cli` warns
    about annotation errors, while ERC reports nothing. Each use now gets its
    own entry and its own reference: the requested one in the first use, the
    first free number with the same prefix in each other use, shared by all
    units of one part. `add_schematic_component` and `batch_add_components`
    list them under `instances` so the caller does not reuse them.
  - A sheet in a subdirectory of the project never found the root and got a
    one-level path. The root is now looked for up to three directories up; KiCad's
    royalblue54L_feather demo keeps every sub-sheet in `sch/`.
  - `fix_subsheet_instances`, which runs when `add_hierarchical_sheet` links a
    sheet, matched only the `Sheet file` spelling and not the `Sheetfile` KiCad
    writes. It built its path from the parent alone, which is wrong below the
    second level, copied the existing reference into a second use of a sheet,
    and skipped the sheets below the one linked. It now uses the same path
    logic as placement.

  The paths were checked against KiCad's own demo projects: for all 111 demo
  sheets that hold symbols, they are the paths KiCad wrote. When one directory
  holds two projects, the project name recorded with them is now the project
  whose root reaches the sheet.

- **`annotate_schematic` gave duplicate references in a hierarchy** (#432). It
  wrote one number into every use of a sheet placed more than once, and it took
  the used numbers from the one file being annotated, so it reused numbers taken
  on other sheets. On KiCad's complex_hierarchy demo, `kicad-cli` then listed
  the part two or three times and warned about annotation errors. Each use now
  gets its own number, and numbers are unique across the project. The units of a
  multi-unit part share one number, where each unit used to get its own. Power
  symbols get KiCad's leading zero (#PWR01). A use with no instance entry yet
  gets one. The file is edited in place instead of being rewritten by
  kicad-skip, which also crashed on a symbol without instance data. The tool's
  output lists the reference in each use of the sheet.

## [2.8.0] - 2026-09-23

### New Tools

- **GUI driver: drive the live KiCad GUI** (#333, @rossvonfange) — eleven tools
  that reach what the IPC and file APIs cannot: menus, AUI toolbars, dialogs and
  action-plugin buttons. `kicad_gui_tree` lists menus and toolbar tools by name,
  `kicad_gui_click` activates one, `kicad_run_action_plugin` triggers an
  External Plugins entry, `kicad_gui_wait_for` waits for a window,
  `kicad_gui_screenshot` captures a frame, and three playbooks build on them
  (`kicad_pcb_snapshot`, `kicad_reload_and_open_plugin`, `kicad_run_drc`, which
  scrapes the DRC dialog's results). On Linux, `kicad_gui_tree_atspi` and
  `kicad_gui_click_atspi` read the accessibility bus with no code inside KiCad.

  It is opt-in twice: `install_gui_driver` deploys a small helper plugin into
  KiCad's plugin directory (nothing is installed as a side effect), and the
  helper opens its channel only when `KICAD_GUI_DRIVER_ENABLE=1` is set in
  KiCad's environment. The channel is TCP on 127.0.0.1 only, and every request
  must carry a per-session token the helper writes to a file in the user's
  KiCad configuration directory (mode 0600 on POSIX; on Windows the file is
  under `%APPDATA%`, whose profile ACL keeps other users out). Request lines are
  capped at 64 KiB before the token is checked, and a screenshot path must be an
  absolute `.png` in an existing directory. `kicad_gui_tree` marks destructive
  menu items, but `kicad_gui_click` does not gate them: it runs whatever it is
  asked to. Hardening follow-ups are tracked in #412.

- **Digi-Key Product Information V4 integration** (#368, @karu2003) — `digikey_search_parts`,
  `digikey_check_library_availability` and `digikey_test_connection`. The server
  had six JLCPCB tools and nothing for Digi-Key, so every stock check, lifecycle
  check and replacement hunt happened in one-off scripts outside it.

  `digikey_search_parts` searches by part number, MPN, or a parametric phrase and
  returns stock, price, lifecycle status, every packaging variation and the
  parametric table. `digikey_check_library_availability` sweeps a `.kicad_sym`
  and reports which parts are obsolete, out of stock, unfindable, not orderable,
  or carry no part number at all — searching by distributor number first and MPN
  second, because retired Digi-Key numbers are the common failure and the MPN
  usually still resolves. Part numbers are read under any of the property
  spellings real libraries use. A symbol whose lookup fails is marked
  `state: "error"` and the sweep continues, so one transient 500 does not throw
  away the lookups already paid for; five consecutive failures stop it, because a
  revoked key fails identically for every remaining symbol. The sweep costs up to
  two rate-limited requests per symbol, so `maxSymbols` defaults to 25 and the
  command is granted the extended Node-side timeout in `src/command-timeout.ts` —
  on the 30 s default the timer fires mid-sweep and the caller loses every lookup
  the sweep had already paid for.

  Three things the API makes easy to get wrong:
  - The locale headers are mandatory. Without `X-DIGIKEY-Locale-Site` and its two
    companions a search returns **404**, which reads like a wrong URL. The client
    always sends them; the values are configurable.
  - The Digi-Key part number is not on the product. It lives on each entry of
    `ProductVariations`, so the reel and the cut tape have different numbers.
    `preferPackaging` picks which one is quoted and matches localized packaging
    names. A product with no variations at all is reported as `not_orderable`
    rather than available, since there is no number to put on an order.
  - `ProductStatus.Status` is localized, so comparing it against `"Active"`
    reports every part as a problem once the account is not set to English.
    Lifecycle is read from `ProductStatus.Id`.

  **Credentials never enter the source tree.** They are read from
  `DIGIKEY_CLIENT_ID` and `DIGIKEY_CLIENT_SECRET` in the environment, optionally
  via the already-gitignored `.env`, and are deliberately absent from every tool
  schema — a key passed as a tool argument would be recorded in the conversation,
  in the MCP log, and in anything replaying the call. Absent from the schema means
  such an argument is _ignored_, not rejected: the MCP layer strips unknown keys,
  so the tools now return a `warnings` entry naming the argument and telling the
  caller to rotate the value, which is the honest description of what happened.
  Everything leaving the module passes through a redaction step, and a non-JSON
  response body or a hostile `Retry-After` is converted into a redacted error
  rather than escaping as an unfiltered traceback. Tests assert all of it,
  including that the schemas contain no credential-shaped field, that `.env` is
  gitignored, and that `.env.example` carries names without values.

  Nothing here has been exercised against the live Digi-Key service: there were no
  working credentials available (the token endpoint answers
  `401 invalid_client`), so every test drives a mocked transport and the
  German-language strings in the fixtures are constructed illustrations of the
  localization hazard rather than captured responses. `ACTIVE_STATUS_ID = 0` is
  documented in the source as an assumption to confirm on first real use.

### New Features

- **`set_net_color`** (#375, @JMcordobamendez): set or clear an individual net's display color
  override — the PCB editor's "Net colors" panel, previously not reachable
  by any tool. `net_settings.net_colors` has no SWIG counterpart
  (`NETINFO_ITEM` has no color getter/setter), so this is pure `.kicad_pro`
  JSON persistence, same read/modify/write-atomically shape already used by
  `assign_net_to_class`. Accepts a `#RRGGBB` hex color, or `clear: true` to
  remove the override and revert to the automatic/class color. Cosmetic
  only — does not affect routing or design rules.

- **`batch_add_components` accepts `unit`** (#391, @komar3456). `add_schematic_component` had it,
  the batch did not, so a five-unit FPGA had to be placed one call per unit —
  the round-trips the batch exists to avoid. Each entry now names its unit;
  entries sharing a reference are the units of one part.

### Bug Fixes

- **IPC `place_component` places the library footprint again on KiCad 10**
  (takes over #378 by @AlloyPlane). With the KiCad GUI open, placement went
  through two calls that no longer exist in the form the code used:
  `pcbnew.GetGlobalFootprintLib()`, which KiCad 10 removed, and
  `get_open_documents()` without a document type, which kipy rejects. Both
  failures were caught and logged, and the component fell through to the
  placeholder path instead. Footprints are now resolved through the same
  fp-lib-table parsing the file-based path uses, including the project's own
  table, and the board file comes from the kipy board the call is bound to.
  #378's hard-coded `D:\kicad` search paths, its extra command timeouts and its
  `ping()` replacement were not carried over.
- **`connect_to_net` and `connect_passthrough` no longer place labels where a
  moved pin used to be** (#427). Both use one PinLocator kept for the life of the
  worker, and PinLocator cached the parsed schematic, its S-expression and the
  pin definitions by file path alone, never refreshing them. After a component
  was moved or rotated (or its library symbol updated) in the same session,
  they kept computing pin positions from the old file, so the net label and
  wire stub landed at the old position: a floating label, reported as success.
  The caches are now dropped whenever the file's modification time or size
  changes.
- **`list_schematic_nets` and `generate_netlist` no longer take minutes on a
  large schematic** (takes over #394 by @markszente). Net connectivity was
  recomputed from scratch for every net: each per-net query re-parsed the
  schematic (dozens of `sexpdata.loads` calls per net), rebuilt the wire graph
  and re-located every component pin through a fresh `PinLocator`. On a flat
  119-component, 44-net schematic `list_schematic_nets` took over 90 seconds.
  Nets are now resolved in one pass per sheet (`get_connections_for_nets`):
  each sheet is parsed, wired and pin-located once per call and shared by every
  net, and `get_connections_for_net` is a single-net wrapper over it. That
  schematic now lists in under 3 seconds with identical results. The parse
  cache and the per-symbol pin memo live for one call only, so an edit between
  two tool calls is always seen. Netlist nets now come out sorted by name.
- **Symbols placed on a linked sub-sheet get KiCad's hierarchical instance
  path** (#423 and #424, @zerthimon). The instance-path builder treated any
  schematic carrying `(sheet_instances ...)` as the root, and
  `create_schematic` writes that block into every new file, so a part placed
  on a sub-sheet created through the server got a one-level
  `/<sub-sheet-uuid>` path instead of the `/<root-uuid>/<sheet-block-uuid>`
  path KiCad writes. Sub-sheets of a root saved by KiCad fell back to one
  level too, because the sheet-tree walk matched only the property spelling
  `Sheet file` while KiCad writes `Sheetfile`. The hierarchy is now resolved
  first, both spellings are accepted, and without a `.kicad_pro` every
  unreferenced candidate root is tried until one reaches the sheet. On KiCad
  10.0.5 a one-level path on a single-instance sheet still resolves through
  the Reference field, so the netlist loss in the report did not reproduce
  here. A sheet used more than once still gets only its first instance's
  path (#428).
- **`launch_kicad_ui` and `list_footprint_libraries` find KiCad 10 and
  relocated installs on Windows** (#416, @DieterMayerOSS). Both kept their own
  fixed Program Files lists that stopped at 9.0, so with KiCad 9 and 10 side by
  side the launcher opened the KiCad 9 GUI while the server ran on KiCad 10,
  footprint discovery read the 9.0 libraries, and an install under a custom root
  such as `C:\KiCad\10.0` was not found at all. Both now consult the shared
  install-root discovery (registry, Program Files and custom roots, from #286)
  before the fixed locations, and the library listing lets the newest install
  win a library-name clash.
- **IPC `move_component` no longer strips 3D models when a rotation is passed**
  (#422, @Putpluto). kipy's `FootprintInstance.orientation` setter
  (kicad-python 0.7.1 and 0.8.0) rotates the footprint's fields, pads, text,
  zones and shapes, then rebuilds `definition.items` from only those types —
  every `Footprint3DModel` is dropped, even when the angle is unchanged.
  `move_component` (and `rotate_component`, which goes through it over IPC)
  pushed that instance back with `update_items`, so each rotated move on a live
  board left the part with no 3D model. The orientation is now set through
  `_set_orientation_keep_models`, which re-attaches the models the setter
  removed, and an unchanged angle is no longer assigned at all. Text boxes,
  dimensions and barcodes inside a footprint are still dropped when the angle
  really changes; that needs the upstream fix (kicad-python ca8af42f, not yet
  released). A tripwire test skips with a pointer once an installed kipy
  carries it.
- **`autoroute` and `import_ses` no longer report success when nothing was
  imported** (#417, @outstanda). `ImportSpecctraSES` and `ExportSpecctraDSN`
  return `False` on failure, and the check `result is not True and result != 0`
  let that through because `False == 0` in Python. Worse, a failed import has
  already cleared the board's unlocked tracks in memory, and both tools then
  saved that board and answered `success: true`. Failures are now reported,
  nothing is saved, and the message says to reload the board before saving.
  One cause this used to hide is fixed alongside: `ImportSpecctraSES` aborts
  the whole import when the SES `(placement ...)` block names a reference that
  is not on the board, which the reporter hit on KiCad 10.0.6 when the DSN
  export renamed duplicate `REF**` references to `REF**_1`, `REF**_2`.
  `autoroute` drops the placement block, since a headless run never moves
  parts. `import_ses` drops only the entries whose reference is missing from
  the board or not unique on it, so moves made in Freerouting's GUI still
  apply.
- **Freerouting runs on the Java the JAR actually needs, and finds it on macOS
  and Windows** (#418, @outstanda).
  The runtime check accepted any Java 21+, but Freerouting 2.4.x is compiled for
  Java 25, so a Java 21 install passed `check_freerouting` and then every run died
  with `UnsupportedClassVersionError`. The required release is now read from the
  JAR's class-file version; the direct-run check, the error messages and the Docker
  fallback image (`eclipse-temurin:<version>-jre`) all follow it, and
  `check_freerouting` reports it as `java.required_version` (`java_21_ok` is kept
  and now means "meets the JAR's requirement"). Java lookup also no longer stops at
  the first `java` it sees: on macOS `/usr/bin/java` is a stub that exists without
  any JRE, and Homebrew's `openjdk` is keg-only, so a working JDK was never found.
  `JAVA_HOME`, `PATH`, Homebrew's `openjdk`, `/usr/bin/java` and `/usr/local/bin/java`
  are now tried in order, and the first one new enough wins. `JAVA_HOME` is
  resolved through PATHEXT, so `java.exe` under it is found on Windows too.
- **`autoroute` keeps tracks out of the copper-to-edge clearance around board
  holes** (#419, @outstanda).
  KiCad exports internal Edge.Cuts circles (mounting holes, round cut-outs) to the
  Specctra DSN as plain keepouts, and Freerouting clears those by the ordinary track
  clearance only — 0.2 mm against KiCad's default 0.5 mm edge clearance — so routed
  tracks ran ~0.2 mm from mounting holes and DRC flagged every one (8 violations on a
  190 x 37 mm test board; Freerouting's own `router.copper_to_edge_clearance_um` gives
  a byte-identical result). `autoroute` and `export_dsn` now grow circular keepouts
  by the difference, sized so the polygon's edges — not just its vertices — clear the
  hole; other keepouts are left alone. Same board afterwards: 0 edge violations.
  The growth is measured against the default net class's clearance, so a net
  class with a smaller clearance can still come slightly closer than the edge
  clearance.
- **`edit_component`'s footprint swap now actually replaces the footprint** (#399,
  reported by @joseluu). Passing a new `footprint` rewrote the FPID library-ID
  string via `SetFPID` and stopped there, so the pads, courtyard and silkscreen
  stayed whatever the old footprint had. KiCad then reports `lib_footprint_mismatch`
  plus unconnected pads once the pad counts differ. The handler now loads the new
  footprint from the library and exchanges it in place, matching KiCad's own
  `PCB_EDIT_FRAME::ExchangeFootprint()`: reference, value, position and orientation
  carry over, and each new pad picks up the net of the old pad with the same
  number.
- **A missing kicad-skip no longer kills every tool at startup** (#389, @AmirF194).
  Six modules imported `from skip import Schematic` at their own top level.
  Two of them sit on the import chain `kicad_interface` -> `schematic_handlers`
  -> `library_schematic`/`schematic`, which runs before the process reaches
  its own try/except import guard, so a missing kicad-skip raised an
  unhandled `ModuleNotFoundError` at startup instead of the intended clean
  JSON error. Three of the six modules never actually used the import and
  had it removed; the other three guard it now. `create_schematic` and
  `load_schematic`, the two tools that genuinely need kicad-skip, raise a
  `SchematicLoadError` naming the exact `pip install kicad-skip` command
  instead of taking the rest of the server down with them.
- **`setup-windows.ps1` / `setup-windows-opencode.ps1`** (#356, @LiJoeAllen): find
  KiCad on any drive. The registry uninstall keys (HKLM, WOW6432Node, HKCU) and the
  installer's `KICAD<ver>_*` environment variables are probed before the hard-coded
  `C:\Program Files` paths, and the version root is derived from `DisplayIcon` by
  walking up out of `bin\`, so a `D:\KiCad\10.0` install no longer ends in "KiCAD
  not found". The generated config now pins `KICAD_PYTHON` to the bundled
  interpreter, so the server runs KiCad's own Python rather than whichever one is
  first on PATH - the v10 failure mode where `pcbnew` imports in one interpreter
  and not the other. The two scripts' probing logic is kept in sync by
  cross-reference comments, since both carry a copy of `Get-KiCadInfo`.
- **`modify_trace` reachable by UUID, `add_net` honours `netClass`** (#403,
  reported by @joseluu): the tool's zod schema declares `traceUuid` but the
  handler read `uuid`, so the documented UUID path always answered "Missing
  trace identifier" and only the position fallback worked. `add_net` had the
  same shape - schema `netClass`, handler `class` - so the net class was
  silently dropped. Both handlers now read the schema's name and keep the old
  key for JSON-RPC callers. The slip had recurred often enough (#392 found five
  more in the JSON-RPC schema) that a new ratcheting test,
  `tests/test_schema_param_names.py`, compares every tool's declared parameter
  names against the keys its Python handler actually reads, on both schema
  layers, and checks that every TypeScript tool has a Python route. What it
  found on first run is frozen as known lists that may only shrink - 12 tools
  with an ignored Node-facing parameter, 16 with a stale JSON-RPC one, and six
  tools whose command has no route at all - and tracked in #407. Also fixes
  the `microViaD iameter` typo in the JSON-RPC schema for `set_design_rules`.
- **No more `PCB_VIA::GetWidth` assert dialog on KiCad 9/10, and KiCad 8 works
  again** (#398, @scorp508): KiCad 9 moved vias onto per-layer padstacks, so the
  no-argument `GetWidth()` a via inherits pops a modal wxWidgets assert, once per
  via, when listing traces or stitching a ground plane. Two earlier call sites had
  dodged the dialog with `GetWidth(pcbnew.F_Cu)`, which does not exist on KiCad 8.
  A `_via_front_width()` shim now prefers `GetFrontWidth()` where it exists and
  falls back to the bare call on KiCad 8. Also fixes a MagicMock test double that
  had the stitching-via tests running with 1 nm vias.
- **Discovery tools no longer tell clients to call the deleted `execute_tool`**
  (#397, @scorp508): `execute_tool` was removed in May, but `list_tool_categories`,
  `get_category_tools` and `search_tools` still said to use it, sending models
  after a tool that does not exist. The text now says what is true: every tool is
  callable directly by name. A test checks the runtime output for stale names.
- **KiCad launched from PATH is detected on Linux** (#401, @famez): the process
  probe required `/kicad` or `/pcbnew` with a leading slash in the `ps` line, so a
  KiCad started from a desktop launcher or a terminal (bare `argv[0]`) reported
  "not running". An exact basename match is accepted as well; the Windows branch
  is untouched.
- **Five JSON-RPC schema parameters renamed to what the handlers read** (#392,
  @karpovantonme): `set_active_layer` takes `layer`, `add_net` takes `name`,
  `add_copper_pour` takes `net`, `export_gerber` takes `outputDir`, `delete_trace`
  takes `traceUuid`. This is the schema the standalone JSON-RPC path's `tools/list`
  returns (`python/schemas/tool_schemas.py`); the zod schemas Node clients see
  already used these names. `add_net` keeps `netClass`, which the handler reads
  since #403.

- **`sync_schematic_to_board` reads only the design's own sheets, and wires an
  unlabeled net instead of dropping it** (#400 reported by @SinanTufekci; #402
  reported by @joseluu, with the fix for the unlabeled case taken from #358 by
  @davidwesternall-oss). The pad-to-net map was built from every `.kicad_sch`
  under the project directory, so KiCad's own `.history/` snapshots, this
  server's `.mcp-backups/` copies and hand-made backup folders were read as live
  sheets, and whichever sorted last silently overwrote the live nets (25 wrong
  pad nets on one real board). The map now follows `(sheet ...)` references from
  the root, through the walker `backannotate_footprints` already used, promoted
  to `python/utils/sheet_tree.py`. Separately, a net formed only by a wire
  between two pins, with no label or power symbol, was named by nothing, so its
  pads reached the board with no net at all. Such a net now gets the name KiCad
  itself would give it, `Net-(REF-PadN)`, built from the pad number and taking
  the candidate that sorts lowest as a plain string; both details were checked
  against kicad-cli 10.0.0. `PWR_FLAG` symbols no longer seed a bogus `PWR_FLAG`
  net. The response lists every unmatched pad (`unmatched_pads`, with a
  warning) and the sheets read (`sheets_scanned`) instead of a ten-entry
  sample. The unused `skip` imports in this function and in
  `get_connections_for_net` are gone, so a missing kicad-skip now surfaces the
  loader's `SchematicLoadError` message there too (#393 follow-up).
- **Placing a symbol no longer writes KiCad 10-only attributes into KiCad 8 or 9
  schematics, and `add_schematic_component` honours `angle` and `mirrorY`**
  (#351 by @Rotario, taken over; the orientation fix was also in #358 by
  @davidwesternall-oss). `create_component_instance` wrote `(body_style 1)` and
  `(in_pos_files yes)` into every placed symbol regardless of the file's
  declared format. Neither token exists in a KiCad 8 (20231120) or KiCad 9
  (20250114) file, and KiCad's parser refuses tokens it does not know, so a
  KiCad 8 or 9 user got "Failed to load schematic" from a file this server had
  just edited; four of the five shipped templates declare 20250114. Both tokens
  are now emitted only into files whose `(version ...)` is 20260101 or later,
  and a file with no version token keeps the KiCad 10 output. KiCad 10 itself
  accepts a v9 file either way (checked with kicad-cli 10.0.0). Separately, the
  TypeScript layer nests the documented `angle` and `mirrorY` inside `component`
  and the Python handler never read them, so every symbol landed unrotated and
  callers had to follow up with `rotate_schematic_component`; both are read
  now. The escaping half of #351 had already landed in #354.

- **Placed symbols lost the library's field visibility** (#391, @komar3456). `Reference` and
  `Value` were written visible unconditionally, ignoring the `(hide yes)` the
  library symbol carries. Power symbols hide `Reference` by convention — a
  `#PWR101` designator tells a reader nothing — so every ground and rail symbol
  placed through the API printed one. A sheet with 26 grounds came out with 26
  stray designators over the wiring, and the only way back was hand-editing the
  file. Visibility is now read from the injected `lib_symbols` definition
  alongside the position and effects that were already inherited. The marker is
  matched as a token, so a field whose _value_ contains the word "hide" is not
  mistaken for a hidden field.

- **Net labels snapped to a pin faced the wrong way** (#391, @komar3456). KiCad pairs label angle
  0/90 with `justify left` and 180/270 with `justify right`; a label anchored at
  a pin endpoint has to run along the pin's outward direction or its text lies
  across the symbol body. `add_schematic_net_label` defaulted to angle 0
  regardless of the pin, and `batch_connect` went further and turned the label
  around (a right-facing pin got 180), which put the net name over the body on
  every right-hand pin of every part. Since `justify` is not separately
  settable through the API, callers could not repair it without editing the
  file. Both now orient the label along the pin's outward bearing, snapped to
  the four orientations KiCad allows. An explicit `orientation` still wins.

- **Dragging a component broke its routing and left its no-connect flags
  behind** (#391, @komar3456). Moving or rotating a symbol updated only the wire endpoint touching
  each pin. A trace routed pin → corner → corner → pin is a chain of separate
  two-point segments, so the first segment came out diagonal and its bend landed
  off-grid — reported afterwards as `endpoint_off_grid` on a trace nobody
  touched. A no-connect flag on a moved pin stayed at the old coordinate,
  turning into a dangling flag plus an unconnected pin.

  `move_schematic_component` and `rotate_schematic_component` now carry the
  neighbouring bend along with the pin, cascading through the chain until the
  routing settles, and move no-connect flags with the pins they mark. A corner
  is left alone — and the segment left diagonal — when an explicit junction, a
  fork of three or more segments, or another component's pin holds it: moving
  those would drag unrelated wiring or tear a connection apart. The response
  counts both outcomes (`wiresStraightened`, `wiresLeftDiagonal`,
  `noConnectsMoved`); `straightenWires: false` opts out.

- **A single unit of a multi-unit part could not be addressed** (#391,
  @komar3456). Every unit of
  a multi-unit symbol is placed as its own `(symbol ...)` block under one shared
  reference, so `move_schematic_component`, `rotate_schematic_component` and
  `delete_schematic_component` acted on whichever block came first in the file —
  not predictable from the outside — and `delete` took the whole part. All three
  now accept an optional `unit`. Naming a unit that is not placed reports which
  ones are, rather than failing as "not found". Wire dragging follows: pins are
  filtered to the moved unit, and the part's other units count as stationary,
  so their wiring is left where it is.

- **One bad command no longer kills the Python worker for the rest of the
  session** (#405, reported by @joseluu). The worker's stdin loop caught only
  invalid JSON per request. Anything else that escaped while a response was
  being built or written (a handler result holding a value the JSON encoder
  rejects, a request whose JSON is valid but is not an object) fell through
  to the outer handler, which exited with code 1; every later tool call then
  failed with "Python process for KiCAD scripting is not running" until the
  server was restarted. The loop now answers such a request with an error
  frame that still carries its request id (a JSON-RPC error for JSON-RPC
  requests) and keeps serving.

  The same report showed log rotation failing on Windows for two days: the
  rename that `RotatingFileHandler` performs raises WinError 32 while any
  other process holds the file open, and the stock handler then drops every
  record behind a "--- Logging error ---" traceback. Per-process log files
  (2.7.0, #373) removed the collision between sibling servers; the handler
  now also treats a failed rollover as best effort, keeps writing to the
  current file, warns once on stderr, and retries a minute later.

- **The Python worker is restarted when it exits or wedges** (#390, @siddolo;
  closes the respawn half of #405). Once the worker process had died, or a
  command had hung inside pcbnew past its timeout, every later tool call
  failed with "Python process for KiCAD scripting is not running" (or timed
  out behind the wedged one) until the MCP server was restarted by hand. The
  bridge now rejects the in-flight request with the exit or timeout error,
  kills the worker if it is still there, spawns a replacement, and resumes
  the queue once the new worker reports ready. Two limits keep this from
  hiding a broken setup: a worker that dies before its ready handshake during
  the initial start fails the start instead of being respawned, and a worker
  that needs restarting more than three times in five minutes stays down,
  with the reason logged, until the server itself is restarted. A restarted
  worker starts empty, so the next board or schematic call reports that
  nothing is loaded and the project has to be opened again.
- **`add_schematic_wire` said "success" for a wire that connected nothing**
  (#404, reported by @andersresen). With `snapToPins` on (the default), an
  endpoint that was not within `snapTolerance` of any pin was left where it
  was and the response did not say so, which is how a wire drawn from a
  miscalculated pin position ends up floating next to the pin. The response
  now reports, for the start and end points, whether they snapped, the
  nearest pin and its distance, and carries a warning (also appended to the
  message) when an endpoint is outside the tolerance of every pin.

  The report's own numbers turned out to be the y-up/y-down mistake: KiCad
  library symbols are drawn y-up and sheets are y-down, so a rotation-0
  instance at (x, y) puts a library pin (px, py) at (x + px, y - py), which
  is what `get_schematic_pin_locations` returns and what kicad-cli netlists
  confirm. Two linting helpers in `schematic_analysis.py` did have that bug
  and more: `_compute_pin_positions_direct` (behind
  `find_wires_crossing_symbols` and `get_elements_in_region`) never flipped y
  and rotated the wrong way, so its pin positions were wrong at every
  rotation, and `_transform_local_point` (symbol body boxes) was wrong at 90
  and 270 degrees. Both now delegate to the netlist-verified transform in
  `WireDragger.pin_world_xy`, pinned by a test whose expected coordinates are
  the verified formulas rather than the code under test.

### Tooling

- **Documentation trued up to the shipped server, and the tool inventory is now
  generated and gated in CI** (#396, @scorp508): the inventory listed 137 tools
  while the server registers 233 (173 of them indexed by `search_tools`); other
  documents still described the tool-gating design removed a year ago, and two
  documented tools did not exist. A generator script now derives
  `docs/TOOL_INVENTORY.md` from the tool sources and the registry, preserving
  hand-written descriptions, and `npm run docs:tools:check` runs in the
  TypeScript CI job so the inventory cannot drift again. Around twenty documents
  corrected.
- **One implementation of the KiCad text-file helpers** (#395, @kkkhs, closes
  #380): the four private `_read_text` / `_write_text` copies in
  `add_symbol_property`, `backannotate_footprints`, `library_tables` and
  `set_symbol_pin_type` are replaced by `python/utils/file_io.py`
  (newline-preserving read, atomic write). Two of the four gain temp-file cleanup
  on a failed write, which the other two already had.

## [2.7.0] - 2026-08-20

### New Tools

- **`find_duplicate_symbols`** — group symbols in a `.kicad_sym` that are the
  same part stored twice under different names. Libraries collect these the
  moment more than one source feeds them: an Eagle import lands a part the
  curated library already had, a SnapEDA download arrives under the vendor's
  naming, someone re-adds a part because search did not find the existing name.
  KiCad reports nothing, because the names differ — which is also why grepping
  for the name does not find it.

  Matches on manufacturer part number, distributor part number, Value +
  Footprint, an identical drawn body, or names differing only in separators. The
  MPN match normalises property names first, because a real library holds that
  field as `MPN`, `MP`, `MANUFACTURER PART NUMBER` and `PART NUMBER` depending on
  which importer wrote it, and a plain group-by therefore finds nothing. A value
  that only marks a field as unfilled — `N/A`, `TBD`, `-`, KiCad's `~` — is never
  a key, since grouping on one collects every part the importer knew nothing
  about. Each group reports which strategy and which property produced it, and
  groups are merged by connected component, so no symbol is reported twice and
  the redundant-symbol count cannot exceed what the library holds.

  `schematicPaths` counts instances per symbol across the project's sheets,
  which turns the report into a decision: the duplicate nothing places is the
  one to retire. `suggestedKeep` names it and says why. Counting is attributed
  to _this_ library by lib_id nickname — resolved from the file name and from
  the `sym-lib-table` beside each scanned sheet, overridable with
  `libraryNicknames` — because a bare `R` or `LED` collides with `Device:` and
  `power:` constantly, and crediting another library's placements here
  recommends keeping the copy nothing uses. A sub-sheet instantiated four times
  counts four times, autosave sheets and backup/history folders are skipped
  because they duplicate sheets already being counted, and a `schematicPaths`
  entry that does not exist is reported in `missingPaths` instead of leaving the
  report to claim that nothing is used.

  `graphics` is off by default. Verified against a 489-symbol library: matching
  on the drawn body alone put 78 resistor symbols spanning 53 distinct values
  into one group, because every resistor shares one drawing. It stays available
  for hunting a custom part copied under a new name, and is documented as
  evidence rather than verdict. With the defaults, and 20 sheets of the same
  project scanned, that library reports 78 groups covering 107 redundant
  symbols, 61 of which no schematic places — including five symbols for one TI
  transceiver, of which one is in use. Nickname attribution changed the advice
  for three of those groups: each recommended keeping a symbol this library
  never places, because a same-named symbol in an Eagle-import library was being
  counted towards it, and for one of them the symbol it proposed to retire had
  the only two real placements.

- **`set_symbol_pin_type`** — set the electrical type, and optionally the
  graphic style, of pins in a `.kicad_sym` library, filtered by symbol, pin
  number, pin name, or current type. The server could read pins
  (`list_symbol_pins`, `batch_list_symbol_pins`) but not write them, so bulk
  fixes were done with `sed` over the library file.

  That is unsafe in ways that are easy to miss. A blind substitution also
  rewrites the words it matches inside symbol names, `Description` properties
  and `(alternate "SPI_CLK" output line)` pin functions; it cannot tell which
  symbol it is standing on, so "only the shield pins" is not expressible; and
  nothing validates the replacement token, which matters because KiCad refuses
  to load a library containing a pin type it does not recognise and reports the
  file rather than the pin. This tool checks the token against KiCad's sets
  before touching the file, and rewrites only the pin head.

  The usual reason to need it: symbols converted from Eagle or pulled from
  SnapEDA arrive with every pin `unspecified` or `bidirectional`, and ERC then
  reports conflicts on nets that are electrically fine, burying the real errors.
  `fromType` makes that a one-liner, and `dryRun` shows the list first.

  Nothing that can be mistyped fails silently. An unrecognised `type`, `style`
  or `fromType` is refused before the library is opened, and a `symbols`,
  `pinNumbers` or `pinNames` entry that matched nothing comes back in
  `missingSymbols`, `missingPinNumbers` or `missingPinNames`. A _derived_
  symbol is told apart from a typo: `(extends "R_Small")` means the symbol has
  no pins of its own, so it is reported in `symbolsWithoutOwnPins` with a
  pointer to the parent rather than as a name absent from the library.

  The library is replaced atomically -- the new text is built in a sibling
  temporary file that is renamed over the original, the same guarantee `sed -i`
  gives -- so a failed or interrupted write cannot leave a truncated part
  library behind. A timestamped copy also goes into a sibling `.mcp-backups/`
  directory (the convention `_auto_save_board` already uses for boards, and
  already covered by `.gitignore`) and its path is returned in `backupPath`,
  because the rename only protects against a crash: omitting `symbols` is the
  natural way to call this tool and flattens every pin in the library, and that
  edit succeeds. The backup is best effort and never blocks the edit. The
  file's existing line endings are preserved, which is what keeps a 32-pin edit
  to a 32-line diff rather than rewriting every line of a library checked out
  with LF endings on a Windows host. Because a whole-library pass changes
  thousands of pins and this is an MCP tool whose response is spent from the
  model's context window, `changes` carries at most 200 per-pin records and sets
  `changesTruncated`; `changeCount`, `alreadyCorrect` and `symbolsChanged`
  always describe the whole run. The edits are spliced into the file in one
  pass, because rebuilding it per pin copies the whole library once for every
  pin changed -- ~440 GB of copying and a 169-second call on KiCad's own 16 MB
  `MCU_ST_STM32H7` (28191 pins), against ~8 seconds spliced once.

  Verified on a 2.2 MB library: 2279 pins across 472 symbols walked correctly,
  32 pins changed, paren balance unmoved, `kicad-cli sym upgrade` accepted the
  result, and a second pass was a no-op.

### New Features

- **`list_library_table`, `remove_library_table_entry`, `set_library_table_uri`**
  — the read, delete and repoint counterparts to `register_symbol_library` and
  `register_footprint_library`. Registering a library was the only table
  operation the server could do, so cleaning up after a library migration meant
  hand-editing `sym-lib-table` / `fp-lib-table`. The obvious way to do that in
  a script — `content.replace(")", ...)` on the closing paren — corrupts a
  table whose last entry ends on the same line.

  These work on parsed `(lib ...)` spans: rows are located as the direct
  children of the table — never by scanning raw text for `(lib`, so an ordinary
  Eagle-import description like `(descr "Caps (X7R), see (lib old)")` cannot
  invent a phantom row — the edit slices exactly that span, and **the result is
  re-parsed before it is written**. A rewrite that would leave the table
  unbalanced is refused and the file is left alone. Multi-line rows (which newer
  KiCad writes) are handled, and batch removal cuts from the back so earlier
  offsets stay valid.

  `scope="global"` resolves to the machine-wide table in KiCad's user config,
  which every project on the machine loads, so writes are made through a
  temporary file and `os.replace` rather than truncating in place, keep the
  file's existing newline style instead of rewriting all 200-odd lines to CRLF,
  and copy the previous contents into a sibling `.mcp-backups/` directory first.
  Both mutating tools accept `dryRun` to report the edit without performing it.
  `tablePath` is checked against the table's root element, so it cannot be aimed
  at an unrelated `.kicad_pcb` that happens to contain a matching `(lib ...)`.

  `list_library_table` also resolves each URI through `${KIPRJMOD}`, KiCad's
  built-in library directories, the path variables configured in
  `kicad_common.json`, and the environment, then reports whether the file is
  actually there. The built-in directories matter: KiCad defines
  `KICAD10_SYMBOL_DIR` and its siblings internally, so they appear in neither
  `kicad_common.json` nor the environment, and resolving from those two sources
  alone reports every row of a stock table as pointing at a missing file — 225
  of 226 on a default install. They are resolved against the discovered KiCad
  install, reusing the same finders `commands.library_symbol` and
  `commands.library` already use. A variable that genuinely nothing defines is
  still reported as missing rather than treated as a literal path. This is what
  turns "ERC reports hundreds of `footprint_link_issues`" into "this one row
  points at a library that moved".

  KiCad 10's `(type "Table")` rows are recognised as indirections rather than
  libraries: the stock global table is a single row named `KiCad` standing for
  200+ libraries, so listing reports how many each one covers and removing one
  says how many libraries that unregisters.

### New Tools

- **`backannotate_footprints`** — copy footprint assignments from a `.kicad_pcb`
  back into the schematic's `Footprint` fields. The server had
  `sync_schematic_to_board` (F8) but nothing in the reverse direction, so after
  a layout pass — where footprints get swapped in pcbnew — the schematic kept
  stale values, and every ECO run pushed them back onto the board. Imported
  projects have the same problem from day one: the schematic-side fields never
  matched the placed parts.

  Matches by reference designator, updates all units of a multi-unit symbol, and
  skips virtual references starting with `#` (power and ground symbols carry no
  footprint). Instances with no `Footprint` field get one added unless
  `addMissing` is false; `dryRun` reports the diff without writing. The
  `lib_symbols` cache is left alone — instance fields override it, and rewriting
  the cache is a different tool.

  The designators come from each symbol's `(instances ...)` block, which is
  where KiCad 7+ keeps one per sheet instance; the `(property "Reference" ...)`
  holds only one of them. A sub-sheet placed twice therefore contributes both
  designators, and because those instances share a single `Footprint` field,
  nothing is written when the board disagrees between them — the references and
  the differing footprints go into `conflicts` instead. A reference the board
  carries on two footprints is refused the same way. Footprints placed on the
  board with no matching symbol — the mounting holes and test points added
  directly in pcbnew — are listed under `notInSchematic` rather than dropped.

  Updating a field rewrites _only_ the quoted value token, so `hide`,
  `show_name`, `unlocked`, justification, font and the field's exact layout are
  left byte-for-byte alone: the file stays what eeschema would have written. Only
  the `addMissing` insertion path builds a field from scratch, because there is
  no existing state to keep. Writes are atomic and preserve each file's existing
  line endings, so a one-field edit is a one-line diff on an LF checkout.

  Sheets are found by walking the real sheet tree from the root schematic beside
  the board, so `.history` snapshots, backup copies, unrelated projects in the
  same directory and orphaned sheets are never rewritten. Every sheet is planned
  before any is written, and a write that fails lands in `failures` with the rest
  of the report intact instead of leaving earlier sheets edited.

  Parsing is structural rather than regex-based, which matters for two real
  cases: footprint names containing parentheses (`HRS_U.FL-R-SMT-1(10)` is a
  stock Hirose connector) and board files whose indentation does not track
  nesting. Verified end to end on copies of two real projects: on a 251-footprint
  board it rewrote 263 stale fields in the one sheet of the design, left the
  `.history` copy and a second project in the same directory untouched, reported
  four board-only mounting holes, and `kicad-cli sch upgrade` accepted the
  result; on a 244-footprint hierarchical board already in sync it reported no
  changes, walked 9 of the 10 `.kicad_sch` files (the tenth is referenced by
  nothing) and flagged one genuine duplicate board reference. Both second passes
  were byte-for-byte no-ops.

  The s-expression walkers this needed (`match_paren`, `iter_child_offsets`) live
  in `utils/sexpr_format.py` so later tools can share them instead of carrying
  another private paren counter.

### New Features

- **`validate_schematic` and `validate_symbol_library`** — locate structural
  damage in `.kicad_sch` / `.kicad_sym` files. `kicad-cli` answers whether a
  file loads, but not why: one misplaced paren in a 40 000-line library
  produces `Unable to load library` and nothing else, leaving a manual bisect
  as the only way forward. These tools report the line and column of each
  fault.

  A single string-aware pass catches unbalanced parens, unterminated strings
  and trailing content — parens inside quoted values such as
  `"Ceramic (X7R) 50V"` are text, so the naive `count("(") - count(")")` check
  that gives false positives on real libraries is not used. On top of that:
  - **Orphaned fragments.** A `(property ...)`, `(effects ...)` or `(at ...)`
    sitting directly under `(kicad_sch ...)` — or, in a `.kicad_sym`, an
    `(effects ...)`, `(at ...)`, `(hide ...)`, `(font ...)` or `(justify ...)`
    directly inside a `(symbol ...)` — is what a truncated property rewrite
    leaves behind. It is balanced, so nothing that counts parens notices, and
    KiCad refuses to open the file — kicad-cli 10.0.4 answers
    `Unable to load library` for a perfectly balanced library with either
    fragment misplaced. The `.kicad_sym` rule is deliberately not applied to
    `.kicad_sch`, where `(at ...)` is a legal child of a placed `(symbol ...)`.
  - **Stale unit names.** Renaming a symbol without renaming its `NAME_0_1`
    sub-symbols makes the _whole library_ unloadable — confirmed against
    kicad-cli 10.0, which is why this is graded an error rather than a warning.
  - **Escaped units.** A dropped paren promotes a unit to the top level, where
    its name still says which symbol it came from. Graded a _warning_, because
    the library does still load (kicad-cli returns 0) — it just loads wrong:
    KiCad reads the unit as a symbol of its own, so the parent keeps none of
    those graphics or pins and `symbolCount` comes out too high.
  - **Duplicate symbol names**, where KiCad silently keeps one.

  When the paren structure is _unbalanced_, every node past the break nests one
  level too deep, so the name checks are skipped rather than reporting hundreds
  of consequences of the one real problem: on a real 487-symbol library a single
  deleted `)` went from 489 reported errors to 2. Since `unclosed_form` can only
  ever blame the outermost form (line 1), an indentation heuristic — KiCad writes
  one tab per level — points at the first line where nesting stops matching
  indentation, which is where the paren actually went missing. That heuristic
  runs on every tab-indented file, not only when something else already failed,
  because the case it is needed for most is a paren fault that _nets to zero_ —
  one dropped and a later one spare, which is what a bad slice-and-splice edit
  produces. Nothing counts its way to that fault and kicad-cli reports no
  position for it, so the indentation is the only evidence there is.

  `kicad-cli` then runs on a throwaway copy as the authoritative answer, so a
  file that passes the scan but not KiCad is still reported. The copy is not
  optional: `upgrade` rewrites in place, and a validator must not modify the
  file it is validating. Pass `runKicadCli: false` for a structure-only check
  or when KiCad is not installed.

### Bug Fixes

- **IPC sessions are no longer silently pinned to SWIG** (#369 by
  @Vikrammel). `get_open_board_path` predated kipy's DocumentSpecifier shape,
  so the IPC probe always failed and the session fell back to the SWIG
  backend without saying so. It now reads `get_open_documents(DOCTYPE_PCB)`
  and resolves the path from `board_filename` plus the project path.

- **Symbol property values containing an escaped quote were silently
  truncated** (#336). KiCad escapes a quote inside a double-quoted token as
  `\"`. Readers using the obvious `"([^"]*)"` stop at that escaped quote, so
  the value came back as a lone backslash — and emitting that back out escapes
  the closing quote, running the token on and swallowing the rest of the file.

  This was not theoretical: **419 of the 22,712 stock KiCad 10 symbol files**
  across 13 libraries have a Description wrapped in escaped quotes, including
  every `Connector_Generic` part. Reading one returned `\` rather than the
  description.

  Reading and writing now share one escape-aware implementation in
  `utils.sexpr_format` (`QUOTED_VALUE`, `escape_sexpr_string`,
  `unescape_sexpr_string`), replacing five ad-hoc readers and three writers.
  The three writers escaped quotes but not backslashes, which is a no-op on
  precisely the values that break — order matters, and they had it wrong.

- **`add_gnd_stitching_vias` treated arcs as their chord** (#192). Since
  `route_arc_trace` landed, `board.GetTracks()` can return `PCB_ARC` items. The
  obstacle loop distinguished only `PCB_VIA` from everything else, so an arc
  was recorded as the straight chord between its endpoints — under-stating the
  region it occupies. A candidate via sitting in the bulge between chord and
  arc passed the clearance check and could short the trace.

  Measured on a 10 mm-radius quarter arc against real KiCad: a point lying
  exactly on the arc read as **2.93 mm** from the chord, so any via within that
  bulge was waved through.

  Arcs are now sampled into a chain of chords. The sampling radius is inflated
  so the chain circumscribes the arc rather than cutting inside it —
  over-approximating an obstacle is safe, under-approximating is the bug.

  Thanks to @NiNjA-CodE, whose analysis in the issue identified the exact
  branch and consequence.

- **The MCP transport connects before Python starts, not up to two minutes
  after** (#377). Python + pcbnew/wxApp initialisation takes 55-125 s, and
  the transport only connected afterwards -- so every request a client sent
  in that window sat unread on the server's stdin. Clients stack one drain
  listener per unresolved send, which is exactly the reported
  `MaxListenersExceededWarning (count: 11)` crash in opencode, and is also
  why clients could hit their connect timeout outright. Tools, resources and
  prompts are registered in the constructor and need no Python, so
  `initialize`/`tools/list`/`prompts/get` now answer immediately; tool
  _calls_ queue behind a ready gate so their timeouts do not run against
  Python's own startup, and the explicit warm-up skips itself when a queued
  command is already exercising the backend.
- **`sync_schematic_to_board` no longer duplicates footprints when reference
  designators diverge** (#250, reported by @Dewieinns). Sync matched purely on
  reference strings, so a schematic re-annotated after layout made every
  component look "missing" and added a second copy of the whole board at the
  origin. Board footprints are now also matched by their schematic symbol
  UUID (the last segment of `GetPath()`, which kicad-cli's netlist reports as
  `<tstamps>` -- format verified against real KiCad 10): a comp whose UUID is
  already bound to a board footprint under a different name is skipped with
  an explanatory reason instead of duplicated. Reused-sheet instances share a
  symbol UUID; each unmatched comp claims one unclaimed footprint.
- **An unwritable JLCPCB data directory no longer crashes the whole server**
  (#264 by @fage2022). `JLCPCBPartsManager` raised `PermissionError` at
  construction -- which happens at import time, so one broken directory took
  down all tools with `ModuleNotFoundError`-adjacent startup failures. The
  manager now disables itself with a logged warning and every operation
  returns an empty result. Taken from PR #264 with credit; that PR's
  unrelated `_fix_perms.py` helper and `sys.path` change are deliberately
  not included.
- **`get_schematic_view` renders always have a working SVG-to-PNG converter**
  (#274 by @stefangordon, adjusted per review). The converter chain had no
  declared dependency, so a stock install silently fell back to the raw
  full-sheet SVG -- which ignores the requested width/height and easily
  exceeds an MCP client's inline size cap. `pymupdf` is now declared in
  requirements.txt as the first-priority converter (binary wheels on all
  three platforms; cairosvg, the PR's original choice, needs a native cairo
  runtime that stock Windows lacks), with cairosvg second and the
  Inkscape/ImageMagick fallbacks unchanged. Regression tests pin the
  stock-install invariant.
- **`autoroute` no longer litters the project directory or trusts stale
  output** (#249, scope defined by @Dewieinns' traces). Every run staged its
  `.dsn`/`.ses`/`_best.ses` in the board directory with no cleanup on any of
  its twelve failure exits -- and a leftover `.ses` from an earlier run could
  satisfy the output check and be imported as if freshly routed. Artifacts now
  stage in a per-run temporary directory removed on every exit
  (`keepArtifacts: true` copies them next to the board for debugging), each
  attempt deletes its predecessor's SES before launching so an attempt that
  exits cleanly without writing cannot re-score the previous file, a killed
  subprocess is reported as "terminated externally" instead of raw
  `exit code 4294967295`, and Freerouting's own shared DEBUG log is truncated
  past 5 MB after each run.
- **Python bridge responses are now correlated to their requests by ID**
  (#373, root cause diagnosed exactly by the reporter; implementation adapted
  from @kerby2000's #371). The Node-Python protocol was a single-slot,
  ID-free pipeline: when a request timed out and the next one dispatched, the
  late response resolved the _wrong_ handler -- command B silently received
  command A's result, and every response after that was off by one until the
  next timeout. The reported "no pending request" drops were the visible
  second-order symptom. Requests now carry a bridge-local `requestId` that
  Python echoes back as `_requestId`; stale responses are discarded with a
  log line instead of being delivered to whoever is pending. Timeout
  callbacks only abandon their own request, and partial frames left by a
  timed-out command complete and are discarded by ID rather than corrupting
  the next response.

- **Each server process writes its own log file** (#373, second finding).
  Multiple concurrent servers shared one `kicad_interface.log` through
  rotating handlers; on Windows the rotation collides with the sibling's
  open handle (`WinError 32`). Logs are now per-PID
  (`kicad_interface-<pid>.log`), with a best-effort sweep of logs older than
  seven days so the per-PID naming cannot accumulate without bound.
- **Placed schematic instances inherit the library symbol's Footprint**
  (#300, implementation by @stefangordon in #278). `create_component_instance`
  wrote the caller's `footprint` argument verbatim, defaulted to `""`, so a
  symbol with a perfectly good default footprint placed with an empty one and
  the value survived only in the `lib_symbols` cache. Datasheet and
  Description already inherited two lines above; Footprint now follows the
  same pattern, an explicit argument still wins, and the value flows through
  the escape-aware extractor (#348) and writer (#324) so a footprint
  containing a quote inherits intact.

- **`add_symbol_property` corrupted `.kicad_sym` libraries**. Every call dropped
  one closing paren, so the library stopped loading in eeschema. Eight defects,
  all in the same write path:
  - The rewritten symbol was spliced back as
    `content[:start] + block + content[end + 1:]`, but `block` was sliced
    `[start:end]` — excluding the symbol's closing paren that `end + 1` then
    skipped over. One `)` disappeared per call.
  - The insertion point was matched with `\n\t\t\t(symbol "`, a nesting level
    that does not occur in a `.kicad_sym` file (units sit at two tabs, not
    three). The match never fired, so every new property took the fallback path
    and landed **inside the last unit** instead of on the symbol.
  - Updating an existing property matched `\(property "Name".*?\)` non-greedily,
    which stops at the first `)`. On the multi-line layout eeschema writes, that
    is the `(at ...)` line — the old `(hide yes)` and `(effects ...)` lines were
    left behind as orphans under the symbol.
  - Parens inside quoted values (`"Ceramic (X7R) 50V"`) were counted as
    structure, mis-locating the end of the block.
  - Rewriting a property regenerated a template
    `(effects (font (size 1.27 1.27)))`, discarding the field's real font size,
    thickness, bold/italic and `(justify ...)`. Worse, KiCad 8 and 9 write
    `(hide yes)` _inside_ `(effects ...)`, and only the property's direct
    children were searched — so every hidden field in a KiCad 8/9 library was
    reported visible and un-hidden on the next value edit. On the bundled
    `Simulation_SPICE_minimal.kicad_sym`, updating `Footprint` took the file
    from 16 `(hide yes)` to 15 and updating `Reference` from 5 `(justify ...)`
    to 4.
  - A new property was written _outside_ the symbol when the insertion anchor
    sat on the line that opens the symbol — a compact
    `(symbol "R" (symbol "R_0_1" ...))` or a bare `(symbol "EMPTY")`. The line
    start was computed with `block.rfind("\n", 0, anchor) + 1`, which is 0 when
    there is no preceding newline, and index 0 is the symbol's own `(`. The
    property became a sibling of the symbol; the call reported success and
    `kicad-cli sym upgrade` then exited 2 with `Unable to load library`.
  - An existing property was silently moved to the origin when its `(at ...)`
    used a tab or newline separator (`(at\t5 6 90)`). The test was for the
    literal string `"(at "`, but any whitespace is legal there.
  - The library was read with `Path.read_text` and written with
    `write_text`. Both apply universal-newline translation, so on Windows a
    one-property edit rewrote every line ending in the file; and `write_text`
    truncates in place, so a failure part-way through a multi-megabyte library
    destroyed it.

  Block boundaries are now found by string-aware paren matching, properties are
  resolved and inserted at the symbol's own nesting level (so a unit's
  `Reference` is never mistaken for the symbol's), and values are escaped with
  `escape_sexpr_string`. Indentation is copied from the file being edited rather
  than hardcoded to tabs. Rewriting a property keeps every child it already had
  — its `(at ...)` verbatim, its whole `(effects ...)` block, and its hidden
  state whether that was spelled on the property, nested in `(effects ...)` as
  KiCad 8/9 do, or written as KiCad 7's bare `hide` token — unless `position` or
  `hide` is passed to override it. Writes go to a temporary file that is then
  renamed over the original, preserving the file's existing line-ending style.
  Two guards run before anything reaches disk: the file's paren balance may not
  move, and the property must re-locate as a direct child of the intended symbol
  (balance alone is blind to a well-formed insert at the wrong nesting depth).
  Verified against a 487-symbol library: before the fix, 25 calls left a paren
  balance of +12 and `kicad-cli sym upgrade` reported `Unable to load library`;
  after, the balance is 0 and the library loads. Verified per-property against
  KiCad 10.0.4: round-tripping `Simulation_SPICE_minimal.kicad_sym` through
  `kicad-cli sym upgrade` before and after an edit now yields byte-identical
  output apart from the changed value.

- **JLCPCB yaqwsx source decodes the new `source-db-v2` schema** (#352,
  fixed by @stefanobaldo in #353). Upstream changed the published
  `cache.sqlite3` layout; every part converted with `price_json '[]'` and
  `basic_parts 0`. The converter now reads `jlc_components` joined to
  `lcsc_components`, derives the Basic flag from `library_type = 'base'`,
  and parses the `qFrom-qTo:unitPrice` price encoding, including open-ended
  breaks. Pre-migration caches should be deleted and re-downloaded.

- **`setup-macos.sh --verify` now actually verifies the server can start**
  (#350, fixed by @francisrath in #370). It previously validated `pcbnew`
  but never the Python requirements, so a server that died on
  `import sexpdata` before the MCP handshake still showed all-green.
  `--verify` now import-checks all nine requirements with the same
  interpreter the generated config points at, and `--apply` offers to
  install them. Behavior change: `--verify` exits 1 on missing
  requirements where it previously always exited 0.

- **Instance property writes are now escaped too** (#324, diagnosed by
  @PaulHubiss). The escape-aware _reading_ landed in #348, but the matching
  write side did not: `dynamic_symbol_loader` emitted instance properties raw.

  The two interact badly. Before #348 the reader truncated `power:GND`'s
  Description to a lone backslash; afterwards it correctly returns the real
  value — **with a live quote in it** — which the unescaped writer then emitted
  verbatim. Reading a real stock symbol and writing it back produced **11
  s-expression atoms where there should be 3**, and the value was lost.

  `(property ...)`, `(reference ...)`, `(lib_id ...)` and `(project ...)` on
  written instances, plus the `Sheet name` / `Sheet file` properties in
  `schematic_hierarchy`, all escape through the shared helper now. The
  hierarchy's sheet lookup matches the escaped form as well, so a sheet named
  `Foo "Bar"` is still findable by its plain name.

- **`add_layer` could not add inner copper layers, and corrupted an unrelated
  layer trying** (#222). Four defects, of which the reported one — changes
  never reaching disk — was the least damaging:
  - `add_layer` was missing from the auto-save set, so it reported success and
    wrote nothing.
  - The layer was resolved as `In1_Cu + (number - 1)`, but KiCad's copper layer
    IDs step by **2** (`F.Cu`=0, `B.Cu`=2, `In1.Cu`=4, `In2.Cu`=6). Asking for
    a second inner layer resolved to id 5 — `F.SilkS` — and **renamed the front
    silkscreen layer** to `In2.Cu`. Confirmed against a real KiCad 10.0 install.
  - The copper-layer count was computed as `2 + number`, turning a request for
    two inner layers into six, then eight.
  - `tool_schemas.py` documented a different tool entirely (`layerName` /
    `layerType`) from the one that exists (`name` / `type` / `position` /
    `number`).

  Inner layers are now derived from `SetCopperLayerCount`, which enables and
  canonically names them; a custom name is stored alongside, exactly as KiCad
  writes it (`(4 "In1.Cu" signal "PWR")`). `number` is documented as the
  inner-layer ordinal (1 = In1.Cu) and the response echoes the resolved
  `canonicalName` and `id`, so the interpretation is visible at the call site.
  Non-copper `type` values are now rejected rather than silently retyping
  `F.Cu` — KiCad's technical and user layers are a fixed set.

### Tooling

- **15 symbol-library tools joined the `search_tools` registry** (#345
  progress, @AmirF194 in #359). A new `symbol_library` category registers
  `search_symbols`, `create_symbol`, `add_symbol_property` and 12 more,
  shrinking the frozen unregistered set from 75 to 60. The
  registry-completeness ratchet enforces that the set only shrinks.

## [2.6.0] - 2026-07-28

A minor bump: **10 new tools** take the registry from 136 to 146, and #343
changes how schematic tools report an unparseable sheet. The headline fix is
#247 — deleting anything from a board used to break the session.

### Breaking Changes

- **Schematic tools now fail loudly on an unparseable schematic** (#343,
  @rossvonfange). Tools that previously returned partial or empty results
  when kicad-skip could not parse a sheet now return a structured error:

```json
{
  "success": false,
  "error": "schematic_load_failed",
  "flatSymbols": ["LIB:PART"],
  "message": "Schematic load failed for ...: embedded flat lib symbols [...]"
}
```

Affected: `find_orphaned_wires`, hierarchical net traversal, and
`sync_schematic_to_board` among others. This is deliberate — silently
skipping a broken sheet produced an incomplete pad-to-net map reported as
success, which is worse than an error. `flatSymbols` names the offending
symbols, and `repair_flat_symbols` fixes the common cause. See
`docs/KNOWN_ISSUES.md` section 7.

### New Features

- **`import_pcb`**: wraps KiCad 10's native `kicad-cli pcb import` so any MCP
  consumer can convert a vendor PCB file (PADS, Altium, Eagle, CADSTAR,
  Fabmaster, P-CAD, SolidWorks PCB, or a binary Cadence Allegro `.brd`) into
  a `.kicad_pcb` file, with an optional structured import report
  (`reportFormat: "json"|"text"`). Verified against a real 10 MB binary
  Cadence Allegro `.brd` (581 footprints, thousands of net occurrences).
  Binary Allegro `.brd` files must use `format: "auto"` — the CLI's
  `--format` enum has no `"allegro"` literal, auto-detection by magic is the
  only supported path. This tool imports PCB/layout data only; kicad-cli has
  no Concept HDL / OrCAD schematic importer.

- **Hierarchical schematic tools** (#342, @rossvonfange):
  `remove_hierarchical_sheet` (the inverse of `add_hierarchical_sheet` —
  removes the `(sheet ...)` block and its `sheet_instances` page entry, but
  never deletes the sub-sheet file), `set_sheet_property` /
  `get_sheet_properties` for custom sheet metadata, and `hierarchical_place`,
  which arranges footprints by schematic hierarchy using a vendored HierPlace.

- **Schematic authoring and lint tooling** (#343, @rossvonfange):
  `repair_flat_symbols` rewrites SnapEDA/SamacSys symbols that put pins
  directly under the top-level `(symbol ...)` with no `_1_1` sub-unit — legal
  for KiCad, fatal for kicad-skip. `lint_offgrid` reports and optionally snaps
  off-grid connection geometry; a single off-grid endpoint can poison junction
  placement for a whole sheet, because KiCad's connection grid is fixed at
  50 mil and junction matching is exact. `lint_schematic_cosmetic` hides
  duplicate pin names and orients labels away from symbol bodies.

  Both writers default to reporting only (`fix` / `dryRun`), splice bytes
  rather than reformatting the file, and re-parse before writing. Verified
  against a real KiCad 10.0 install: `kicad-cli` still parses the rewritten
  schematic, line counts are unchanged, and a second pass is a no-op.

- **`set_board_origin` / `get_board_origin`** (#341, @rossvonfange) for the
  auxiliary and grid origins.

- **Global labels in batch wiring** (#343, @rossvonfange): `batch_connect` and
  `batch_add_and_connect` take `labelType: "global_label"` for nets that span
  sheets, instead of only sheet-local labels.

### Performance

- **`sync_schematic_to_board` loads each distinct footprint once** (#248).
  The footprint loop called `pcbnew.FootprintLoad` per component with no
  memoization anywhere downstream, so a board with thirteen identical
  resistors paid for thirteen identical disk reads. Each distinct
  `(library, footprint)` is now loaded once and cloned per component.

  On the reporter's measured component mix, warm cache: 29 loads to 6, and
  the loop runs roughly twice as fast. The saving is larger cold, where a
  first read of an untouched `.pretty` dominated everything else.

  Cloning is version-tolerant: `Duplicate()` gained a required argument in
  KiCad 10, and it returns a `BOARD_ITEM` that SWIG does not down-cast, so
  the result is passed through `Cast_to_FOOTPRINT`. Verified against a real
  KiCad 10.0 install.

  Thanks to @Dewieinns for the instrumented per-library timing table, which
  is what showed repeated loads into the same library costing the same as
  the first.

### Bug Fixes

- **`.kicad_pro` net settings survive a board save** (#341, @rossvonfange).
  In a long-lived backend, pcbnew reuses a stale in-memory project model:
  `LoadBoard` does not re-read a hand-edited `.kicad_pro`, and the next save
  serialized that stale model over the file, reverting custom net classes and
  `netclass_patterns` to Default-only. Board saves are now wrapped in a guard
  that restores the on-disk `net_settings` and any dropped top-level keys.
  Opening a project no longer rewrites the file at all — it is a read.

  The guard preserves KiCad's own key order rather than alphabetising, so
  #220's byte-faithful project file survives a restore.

- **`export_schematic_svg` picks the right page** (#343, @rossvonfange).
  kicad-cli emits one SVG per page named after the sheet, and the previous
  code took whichever the filesystem listed first — so a multi-sheet project
  could get an arbitrary sheet back.

- **`delete_schematic_component` can clean up its labels** (#343,
  @rossvonfange). With `deleteAttachedLabels`, net labels sitting on the
  deleted component's pins are removed too, unless still attached to a wire or
  another pin. Orphaned labels otherwise produce `label_dangling` ERC errors.
  Defaults to false, since delete-then-re-add workflows rely on labels
  surviving.

- **Deleting anything from a board no longer breaks the session** (#247).
  `delete_component` worked exactly once. The next board operation — even a
  pure read like `get_component_list` — failed with an `AttributeError`
  naming a raw `SwigPyObject`, and recovery needed a full `close_project`
  then `open_project` cycle.

  The cause was an ownership bug, not a lifetime one. KiCad's SWIG wrapper
  documents that `BOARD.Remove()` _transfers C++ ownership to the Python
  wrapper_ (`item.thisown = 1`) — it is for detaching an item you intend to
  keep or re-add. Six handlers called it to delete and then dropped the
  reference, so the interpreter ran the C++ destructor on an object KiCad
  still pointed at. Reproduced against a real KiCad 10.0 install: the damage
  is **process-wide**, corrupting SWIG's type registry so that even
  `pcbnew.FootprintLoad` degrades to a raw `SwigPyObject` — and on some
  builds the process segfaults outright.

  All deletion now goes through `utils.board_items.delete_board_item()`,
  which uses `BOARD.Delete()` (ownership stays in C++). This fixes
  `delete_component`, `delete_trace` (all three deletion paths),
  `clear_board_outline` and `delete_graphic` — the same defect was present
  in every one. A static test fails the build if bare `board.Remove()` is
  reintroduced.

  Thanks to @Dewieinns for the instrumented trace that made this findable:
  the two errors named _different_ methods (`thisown` on the board path,
  `GetPosition` on the read path), which is what pointed at child proxies
  rather than the board.

- **Board health checks can now see this class of damage** (#247). The
  `_is_board_healthy()` probe tested only BOARD-level methods, so a board
  that dispatched fine while handing back dead child items passed — which is
  precisely why the existing post-save auto-recovery never fired here. It
  now samples a child item as well.

## [2.5.0] - 2026-07-26

A minor bump rather than a patch: **20 new board-lifecycle and geometry tools**
(#311) take the surface from 124 to 143. The rest is the formatting and
tooling groundwork that #334 deliberately deferred.

### New Features

- **PCB editing interface tools** (#311): 20 tools covering board lifecycle,
  graphics editing and geometry queries — `open_board`, `reload_board`,
  `save_board`, `save_as`, `is_dirty`, `discard_or_reload`,
  `create_board_from_schematic`; `clear_board_outline`,
  `replace_board_outline`, `list_graphics`, `delete_graphic`,
  `update_graphic`, `move_footprint_text`; and `batch_move_components`,
  `get_component_geometry`, `get_pads`, `get_net_pads`, `get_ratsnest`,
  `estimate_airwire_lengths`, `check_placement_clearance`.

  All of them respect backend session pinning (#223), which took three
  rounds to get right and is the reason this landed as carefully as it did.
  `create_board_from_schematic` re-pins after swapping the board, so
  `session_board_path` can no longer point at the previous file;
  `save_board`/`save_as` route through the command dispatcher rather than
  calling the save handler directly, so the dispatcher stays the single
  owner of the pinning decision; and `save_as` additionally realigns both
  the SWIG fallback and the session pin when an IPC save changes the board's
  identity, dropping the stale board outright if that reload fails rather
  than retaining it under the new path. `batch_move_components` refuses in
  an IPC-owned session and points at `move_component`, since the IPC
  BoardAPI exposes only single-component moves.
  `tests/test_backend_session_pinning.py` grew to 32 tests covering each of
  those paths on both backends.

- **Search-tool role distinction** (#338): `search_parts_registry` and
  `search_jlcpcb_parts` now each say when to prefer the other — a verified
  existing footprint/symbol/3D bundle versus JLCPCB sourcing data (price,
  stock, assembly tier). Both were "find me a part" entry points with
  nothing to disambiguate them.

### Tooling

- **Formatting is normalized repo-wide and enforced** (#339): the deferred
  half of #334. `pre-commit run --all-files` (black, isort, prettier,
  flake8, mypy, eslint, whitespace) is now a real gate in CI, which is what
  `CONTRIBUTING.md` has always claimed while nothing checked it. The
  normalization itself touched 31 files — almost entirely `tests/` and
  `src/tools/`, which the old `black --check python/` gate never covered —
  and was verified formatting-only by AST-comparing every changed Python
  file against its predecessor: 16 identical, 5 differing only in import
  order, 0 semantic changes.

  Four latent problems surfaced in the process. The pre-commit mypy hook
  could not resolve `dotenv` (its isolated venv never listed
  `python-dotenv`). `npm run lint` ran `black` in **write** mode against
  whatever `black` was on `PATH` — a global 25.1.0 here, while pre-commit
  pins 26.3.1 — so "linting" silently rewrote the working tree with a
  formatter that disagrees with CI; it now checks only, via `python -m`, with
  `format:py` as the write path and `lint:all` delegating to pre-commit. Two
  more `|| echo`-swallowed gates in the `code-quality` job were replaced with
  real ones. And `mixed-line-ending`'s `--fix=lf` had been in permanent
  conflict with `.gitattributes`' `*.ps1 text eol=crlf` — the hook rewriting
  to LF, git checking back out as CRLF, forever; invisible on Windows because
  `core.autocrlf` masks it, and unfixable on Linux. `.gitattributes` now owns
  line endings for Windows-native scripts.

- **The README's tool count self-corrects** (#338):
  `tests-ts/readme-counts.test.ts` asserts the headline "N tools across M
  categories" matches `getRegistryStats()`. The number had already drifted
  twice. It caught #311 within the hour — `expected 124 to be 143` — which
  is exactly the point.

## [2.4.1] - 2026-07-26

Eight merges since v2.4.0. The headline is infrastructural: **CI had never
once passed in this repository's history** — 32 failed runs, 0 successes, and
GitHub Actions disabled repo-wide since January — so seven months of merges
landed with no automated gating whatsoever. That is fixed (#334), and it paid
for itself on the first real run by surfacing a live bug: every `create_zone`
call over the IPC backend had been raising `AttributeError`.

Three tools that were registered but had no backend at all now work
(`assign_net_to_class`, `check_clearance`, `set_layer_constraints`), found by
a documentation-coverage audit rather than by anyone using them. Two more
fixes remove silent failures on paths users cannot easily diagnose:
`autoroute` was being abandoned at 30 s while Freerouting was still working,
and `get_board_2d_view` produced no file at all when the caller omitted
`layers`.

Note for anyone tracking `assign_net_to_class`: it did not work on any real
project as first written, because a freshly written `.kicad_pro` carries
`"netclass_assignments": null` and the writer assumed an empty dict. Caught by
a round-trip test across the boundary it shares with #302's DSN exporter —
both sides had green suites that never crossed it.

### New Features

- **Open parts-registry lookup** (#329, closes #297): `search_parts_registry`,
  `get_registry_part` and `download_registry_part` search an open parts
  registry, inspect a part, and fetch its footprint / symbol / 3D files to
  disk — so a verified existing part can be reused instead of generating one
  from scratch with `create_footprint` / `create_symbol`. Downloads are
  host-allowlisted (the API host and its subdomains, or an explicit
  `PARTS_REGISTRY_ASSET_HOSTS` list), extension-checked against the requested
  format, and capped at 50 MB, so a hostile or compromised index cannot
  redirect a fetch to an arbitrary host or dictate an arbitrary filename.

- **Real-time JLCPCB part lookup via the Open Platform API** (#326):
  `get_jlcpcb_part` now returns live stock, tiered pricing and library type
  when `JLCPCB_APP_ID` / `JLCPCB_API_KEY` / `JLCPCB_API_SECRET` are configured
  (see `.env.example`). Credentials are optional: without them — or on any API
  error — the tool falls back to the existing local snapshot database, and the
  response carries `source: "live-api" | "local-db"` so callers can tell which
  path answered. Part _search_ remains local-only.

### Tooling

- **CI actually gates the Python suite now** (#334): the `python-tests` job had
  been a no-op in four independent ways — every gate ended in
  `|| echo "... not configured yet"`, `pytest python/` pointed at the source
  tree so it collected 7 tests instead of the ~1477 in `tests/`, no JRE was
  installed for the freerouting suites, and GitHub Actions was disabled
  repo-wide so the workflow never ran at all (32 failed runs, 0 successes,
  switched off in January). Format and type checks now run once on a pinned
  interpreter rather than once per matrix entry, because `pip install black`
  resolves a different build per Python version (black >=25.12 requires
  > =3.10, so the 3.9 runner silently got 25.1.0 and disagreed on three files).

### Bug Fixes

- **Saving to the board's own path was silently treated as a Save As, and
  failed on the IPC backend**: `save_board` accepts an optional `boardPath`, and
  callers routinely echo the currently loaded path back into it. That path was
  forwarded unconditionally as `save_params["filename"]`, so `_ipc_save_project`
  saw a `destination` and called `ipc_backend.save_project(path, overwrite=False)`
  → `board.save_as(current_path, overwrite=False)`. The KiCad IPC API separates
  `save()` from `save_as(filename, overwrite=False)`, where `save_as` targets a
  _new_ file and refuses a destination that already exists unless `overwrite` is
  set — and the board's own file always exists, so an ordinary save could fail.
  SWIG never hit this because it compared `filename` against the board's current
  path and fell through to a plain `SaveBoard`, which made the identical call
  succeed on one backend and fail on the other. The destination is now compared
  against the authoritative board path before dispatch and dropped when they
  name the same file, with the same collapse repeated defensively inside
  `_handle_save_project` and `_ipc_save_project`. Real Save As to a different
  path is unchanged, including its `overwrite` gate.
- **Save As path comparison could misjudge the same file on Windows**:
  `ProjectCommands.save_project()` compared `os.path.abspath(os.path.expanduser(...))`
  strings directly. On Windows `C:\Project\Board.kicad_pcb` and
  `c:\project\board.kicad_pcb` name one file but compare unequal, so a
  differently cased spelling of the loaded board was classified as a Save As and
  then rejected because the destination existed and `overwrite` defaulted to
  False. Comparisons now go through a new `commands.project.normalize_fs_path`
  helper (`normcase` + `realpath` + `abspath`, matching the normalization
  `KiCADInterface` already used for session paths), which also resolves symlinks
  and `..` segments. Normalization is used only for comparing; the path actually
  written is still the board's own, so symlinks stay intact. Unlikely to show up
  in Linux CI, but it affected real Windows users.

- **`assign_net_to_class` and `check_clearance` now actually work — both were
  registered MCP tools with no backend** (#315): found while auditing
  DRC/design-rule documentation coverage. Both had a full Zod schema in
  `design-rules.ts` and were listed in the router's `drc` category, but neither
  had an entry in `kicad_interface.py`'s command dispatch table, so every call
  silently returned `{"success": false, "message": "Unknown command: ..."}`.
  `assign_net_to_class` now assigns an existing net to an existing net class,
  mirroring `create_netclass`'s dual-write shape (best-effort in-memory
  `NETINFO_ITEM.SetClass` plus a durable write to the project's
  `net_settings.netclass_assignments`, since KiCad 7+ keeps net-class
  membership in `.kicad_pro`, not the board — same reasoning as #302, and the
  same key `utils/project_netclasses.py` already reads back for DSN export).
  `check_clearance` resolves two items by UUID (or reference, for components)
  and measures the gap between their bounding boxes against the board's
  minimum clearance — the same AABB approximation `check_courtyard_overlaps`
  already uses, not a substitute for a full `run_drc`. Also removed the dead
  duplicate `add_net_class` tool (it overlapped with the already-working
  `create_netclass`, which had more capability than its own TS schema exposed —
  `create_netclass` now also accepts `uviaDiameter`, `uviaDrill`,
  `diffPairWidth`, `diffPairGap`, and `nets`).

- **`set_layer_constraints` now actually works — it was a registered MCP tool
  with no backend**: found during the same DRC-tool audit as
  `assign_net_to_class`/`check_clearance`. Had a full Zod schema in
  `design-rules.ts` and was listed in the router's `drc` category, but had no
  entry in `kicad_interface.py`'s command dispatch table, so every call
  silently returned `{"success": false, "message": "Unknown command: set_layer_constraints"}`.
  Unlike the other two DRC gaps, there is no pcbnew SWIG API for per-layer
  constraints at all (confirmed against the real KiCad 10 bindings) — real
  per-layer minimums in KiCad 9+ live in a project-scoped
  `.kicad_dru` custom-rules text file (S-expression DSL), sibling to the
  `.kicad_pcb`, which `kicad-cli pcb drc` auto-discovers with no flag needed.
  New `python/utils/kicad_dru.py` does a surgical text edit — insert or
  replace a `(rule "mcp_layer_constraint_<layer>" ...)` block by name,
  leaving any other rules, comments, and formatting in the file untouched —
  rather than a full parse/reserialize. Verified against real KiCad 10
  (`kicad-cli pcb drc` on a real demo board with a deliberately strict rule):
  all four constraint types (`track_width`, `clearance`, `via_diameter`,
  `hole_size`) are recognized and enforced, with violations citing the rule
  by name.

- **IPC `create_zone` assigned a read-only property** (found by #334 on its
  first real run): kipy's `Zone.fill_mode` is a read-only property — its getter
  reads `_proto.copper_settings.fill_mode` and there is no setter — so
  `zone.fill_mode = ...` raised `AttributeError` and every `create_zone` call
  over the IPC backend failed. It stayed hidden because kipy is absent from a
  bare dev environment, where mypy types `Zone` as `Any`; CI installs
  `requirements.txt`, sees the real type, and flags it. Now writes through the
  proto, the same way the zone outline already did.

- **`autoroute` no longer times out at 30 s** (#251): `autoroute` was missing
  from the Node bridge's long-running command list, so the call was abandoned
  after the 30 s default while the Python side was still working through its
  own 300 s budget — on any board past ~20 nets the tool reported failure
  against a `.ses` that existed and was valid. Its timeout is now derived from
  the caller's own parameters (`attempts × timeout` plus overhead, floored at
  the blanket allowance) rather than a fixed ceiling, since `timeout` is
  per-attempt and best-of-N multiplies it. The policy moved to
  `src/command-timeout.ts` as a pure function so it is unit-testable.

- **`get_board_2d_view` always passes `--layers`** (#235): the flag was omitted
  entirely when the caller specified no layers, and KiCad 9+ then refuses the
  export — verified against real KiCad 10, which prints "At least one layer
  must be specified" and writes no file, so the tool silently produced nothing.
  Defaults to copper + both silkscreens + `Edge.Cuts`. (Cherry-picked from
  #277, authored by Stefan Gordon.)

- **Two Windows-only test assertions made genuinely cross-platform**: a
  `normcase` case-folding assumption and a hardcoded `\` path separator, both
  of which could never pass on Linux runners.

- **`replace_schematic_component` no longer corrupts `lib_symbols` while
  restoring fields**: the post-replace field restore ran a `count=1` regex
  substitution over the whole file, so the first matching
  `(property "<name>" ...)` in the document was rewritten — for common field
  names like `Description` that is a library symbol definition inside
  `lib_symbols`, not the replaced component (observed corrupting an unrelated
  `Conn_01x04` entry and tripping ERC library-mismatch warnings on every
  instance). Restoration now delegates to the block-scoped
  `edit_schematic_component` path, which also creates fields that the new
  symbol does not carry yet instead of silently dropping them.

- **`delete_schematic_net_label` refuses ambiguous bare-name deletes**:
  without a `position`, `WireManager.delete_label` silently removed the first
  label matching the name — dangerous when the same net name appears many
  times (and easy to trigger, since misspelled top-level `x`/`y` arguments are
  stripped by schema validation and arrive as `position=None`). A bare-name
  delete of a name that occurs more than once now fails with the full list of
  candidate positions so the caller can disambiguate; unique names and
  position-qualified deletes behave as before.

## [2.4.0] - 2026-07-22

Eighteen merges since v2.3.1. Four new tool families land — symbol library
management, symbol property editing, `lib_id` replacement for library
migration, and update-from-library refresh — alongside a process-wide caching
layer for symbol discovery that removes repeated multi-MB library re-reads.
Two fixes restore basic operation for whole classes of users: every
`.kicad_sym` and schematic write was broken on the project's declared Python
3.9 floor (#328), and JLCPCB part search could not find hyphenated MPNs
(#327). Eagle import now writes KiCad 10 headers (#330), closing the last of
the stale-format leftovers from the #221 scaffolding work.

### Performance

- **Module-level caches for symbol library discovery, resolution, and
  extraction** (#299): a fresh `DynamicSymbolLoader` is created for every
  `add_schematic_component` call and a fresh `SymbolLibraryManager` (with its
  warm-up thread) for every `KiCADInterface`, so instance-level caches never
  survived — each component add re-scanned the sym-lib-table and re-read
  multi-MB `.kicad_sym` files, and each interface construction re-parsed all
  installed libraries on its own thread (super-linear cost across the test
  suite). Library directories, resolved library paths, extracted symbol
  blocks, and parsed symbol lists are now cached process-wide. Staleness
  guards, because libraries are NOT immutable mid-session (`create_symbol`,
  `delete_symbol`, `add_symbol_property`, `register_symbol_library`):
  resolution misses are never cached, resolved paths are revalidated with
  `exists()`, block/list entries carry the source file's `mtime_ns`, and the
  mutating write paths explicitly clear the caches. Tests can skip the
  speculative warm-up via `KICAD_SKIP_SYMBOL_WARMUP=1`.

### New Features

- **Library management tools: `import_symbol`, `export_symbol`,
  `rename_symbol`** — copy a symbol between `.kicad_sym` libraries (with
  optional rename/overwrite; target created if missing), extract one symbol
  to a standalone file, and rename a symbol including its sub-symbol shards
  and any `(extends ...)` references from derived symbols in the same
  library. Deletion deliberately stays with the existing `delete_symbol`
  tool — one tool per capability. All three writes invalidate the
  module-level symbol caches, and new/exported files reuse SymbolCreator's
  header token so every `.kicad_sym` this server writes carries the same,
  oldest-supported format version.

- **`replace_instance_lib_ids` tool** — library-migration primitive: swaps
  `lib_id` references in schematic symbol instances per an explicit
  old-to-new mapping (values used verbatim, so one migration may target
  several libraries), with automatic angle correction for the Eagle
  importer's mirror-variant suffixes (`__m0`/`__m90`/`__m180`/`__m270`).
  Instances only — the `lib_symbols` section is preserved;
  `update_symbol_from_library` refreshes definitions afterwards. Matching
  logic (which symbol replaces which) deliberately stays with the caller.

- **Symbol property tools** (#308): `add_symbol_property` adds or updates a
  custom property (Manufacturer, MPN, LCSC, ...) on a symbol in a
  `.kicad_sym` library file — the durable, library-wide path for BOM fields.
  `add_library_symbol_property` does the same on a symbol definition in a
  schematic's `lib_symbols` cache; note those cache edits are overwritten by
  a later `update_symbol_from_library` refresh, so the tool descriptions
  steer callers to the library-file tool first.

- **`update_symbol_from_library` tool** (#291): refresh the cached
  `lib_symbols` definitions in one schematic, a list of schematics, or every
  project under a directory from the current `.kicad_sym` library — the
  programmatic equivalent of KiCad's Update Symbol from Library. Placed
  instances are preserved (per-pin uuids, references, `instances` blocks);
  power symbols have their `(power)` wrapper flattened to the schematic
  layout; mirror-cache symbols (`__m0`, `__m90`, ...) are skipped, with an
  optional `repairMirrorFromBackup` to restore them from a pre-update
  backup. Writes go through the canonical formatter.

### Tooling

- **pathlib migration, first slice**: `kicad_interface.py` and
  `schematic_handlers.py` now use `pathlib.Path` for file-path handling
  (`os.path.normcase` remains in `_normalize_board_path` — it has no pathlib
  equivalent). Values crossing into JSON responses and subprocess argv stay
  `str`. Also strips a stray UTF-8 BOM from `commands/export.py` and bumps
  mypy's `python_version` to 3.10 — required by current mypy, which dropped
  the 3.9 target (note: the project's declared `requires-python = ">=3.9"`
  floor is therefore no longer verified by the type checker). `export.py`
  and the remaining `os.path` call sites are follow-up slices.

- **Interface construction smoke test**: a new test constructs
  `KiCADInterface` with the stubbed pcbnew and asserts every
  `command_routes` entry is callable, every schema-listed tool has a route,
  and recently-added tools are present. A route entry referencing a renamed
  or un-imported handler function passes every module-level test but
  crashes the server at startup with `NameError` (#308 shipped exactly
  that); this makes the class unshippable.

### Bug Fixes

- **Eagle import writes KiCad 10 schematic headers** (#330, closes #321): the
  Eagle importer still stamped the KiCad 9 token `(version 20250114)` on every
  `.kicad_sch` it generated — the same stale token #221 removed from the
  project scaffolding path, left behind because the importer has its own
  writer. Generated schematics now carry the canonical KiCad 10 header,
  byte-identical to the string `python/commands/schematic.py` and
  `python/commands/project.py` already write, and the Eagle symbol-library
  writer reuses `KICAD9_SYMBOL_LIB_VERSION` from `symbol_creator.py` rather
  than a third hardcoded literal, so every `.kicad_sym` this server emits now
  tracks one constant. Verified against real `kicad-cli` 10.0 rather than
  string assertions alone: the importer's output exports to PDF and passes
  ERC. The now-unused `KICAD9_FORMAT_VERSION` constant and a broken standalone
  `ComponentManager` demo block are removed. Seed templates under
  `python/templates/` intentionally keep `20250114` — their header is
  rewritten at write time, and existing tests assert the stale token never
  reaches written output.

- **`.kicad_sym` and schematic writes work again on Python 3.9** (#328): the
  library-management (`import_symbol`/`export_symbol`/`rename_symbol`), Eagle
  prettify, and symbol-schematic writers introduced with the recent tooling
  wrote files via `Path.write_text(content, newline="\n")`, but
  `Path.write_text` did not accept the `newline` keyword until Python 3.10 —
  so on the project's declared `>=3.9` floor every one of those calls raised
  `TypeError: write_text() got an unexpected keyword argument 'newline'`. Each
  site now opens the file handle explicitly with an `open("w", ...)` call that
  passes `newline="\n"` and writes through it, preserving the forced LF line
  ending (so the files stay byte-identical on Windows rather than emitting
  CRLF) while running on 3.9.

- **JLCPCB part search finds hyphenated MPNs** (#327): `search_parts` built
  its FTS5 `MATCH` query by appending `*` to each whitespace term, so a real
  manufacturer part number like `SHT41-AD1F-R2` became `SHT41-AD1F-R2*` — and
  FTS5 reads `-` as a column/NOT operator, raising
  `sqlite3.OperationalError: no such column: AD1F`. `search_parts` wraps the
  query in a broad `except` that returns `[]`, so searching by an exact MPN
  silently found nothing instead of erroring. Each term is now emitted as a
  quoted prefix phrase (`"term"*`) with any embedded double quote doubled, so
  hyphens and other FTS punctuation are matched as literal text; plain prefix
  matching (`SHT41` still matches the full MPN) is unchanged. A regression test
  builds a tiny in-schema FTS database and pins both the pre-fix crash and the
  fixed lookup.

- **`add_schematic_component` snaps the placement origin to the 1.27 mm
  (50 mil) schematic connection grid** (#299): library pins sit at integer
  multiples of 1.27 mm from the symbol origin, so an off-grid origin leaves
  every pin off-grid — wires and net labels cannot bind electrically, ERC
  reports `endpoint_off_grid`, and the netlist comes up empty. The snap is
  always on; the handler response reports the actual `placed_at` position
  (looked up by reference, so multiple instances of the same symbol report
  correctly) plus `snapped: true` and `requested_at` when the coordinates
  were adjusted. Snapped values are written with at most two decimals —
  exact for every multiple of 1.27 — instead of raw float products.

- **`sync_schematic_to_board` no longer re-parses the fp-lib-table on every
  call** (#248): `_add_missing_footprints_from_schematic` built a fresh
  `LibraryManager` — re-parsing the global and project `fp-lib-table` files,
  recursively following any `Table` references — on every single invocation.
  In an iterative rebuild flow (call `sync_schematic_to_board`, tweak the
  schematic, call it again), that overhead was paid again each time even
  though the project hadn't changed. The interface now caches the
  `LibraryManager` via `_get_project_library_manager`, keyed on the project
  directory plus the mtimes of the fp-lib-table files it parses, so the
  cache is reused across repeat calls but rebuilds automatically when a
  table changes (e.g. `register_footprint_library`, or a KiCad GUI edit
  mid-session).

- **Fixed a test-suite state leak that caused spurious pin-position failures
  when test files ran in combination** (#287): `tests/test_rotate_schematic_mirror.py`
  installed a throwaway `MagicMock` at `sys.modules["commands.pin_locator"]`
  via `sys.modules.setdefault(...)` at module-collection time, with no
  teardown. Any later-collected file relying on the real
  `commands.pin_locator` (e.g. `WireDragger.get_pin_defs`, via
  `commands.wire_dragger`) silently got empty pin data instead of an error —
  iterating a bare `MagicMock()` is a no-op by default. A `teardown_module`
  now undoes the stub, and `test_rotate_handler_no_crash`'s stubbed
  `kicad_interface.py` exec additionally evicts any `commands.*` submodule it
  imported for the first time while `pcbnew`/`skip` were mocked, so later
  tests get a clean re-import instead of a module bound to a discarded mock.
  Test-only change; no production code touched.

- **`import_ses` no longer creates phantom slashless nets — routed tracks bind
  to the real board nets** (#246): KiCad global-label nets are named with a
  leading `/` (e.g. `/GND`), but a Specctra DSN round-trip through Freerouting
  can drop that prefix. `ImportSpecctraSES` then fails its exact-string net
  lookup and creates a _new_ slashless net (`GND`), leaving `/GND` unconnected
  and every routed track flagged by DRC. `import_ses` now reconciles the SES
  before import: a pure `_reconcile_ses_net_names` re-adds the `/` to any
  `(net "NAME" …)` token that matches a board net only when prefixed (idempotent;
  names that genuinely have no slash on the board are left untouched), and the
  repaired copy is imported. Any reconciliation error falls back to importing the
  original file unchanged; the response reports `netsRemapped`.

- **`add_sheet_pin` finds sheets regardless of line formatting; sheet/text
  insertion no longer splices mid-line** (#298): `add_hierarchical_sheet`
  and the wire/label/text insert helper located their insertion point with
  `content.rfind(...)` — a raw character offset — so on files where the
  marker does not start its own line (sexpdata-written schematics keep
  several forms on one line) the new block landed mid-line. `add_sheet_pin`
  then scanned line-by-line for `(sheet` at the start of a line and could
  never find such a sheet, failing with "sheet not found" on a sheet that
  plainly existed. Insertions now snap to a line boundary (breaking the
  line when the marker shares it), and `add_sheet_pin` scans by character
  with paren matching, so it also works on files already written with
  mid-line sheets and on fully minified single-line schematics.

- **`export_dsn`/`autoroute` no longer drop `.kicad_pro` net classes — power
  nets keep their width** (#302): net-class definitions live in the project
  file on KiCad 7+, which the headless `pcbnew.LoadBoard()` path never reads,
  so `ExportSpecctraDSN` exported every net under a single `kicad_default`
  class at Default width/clearance. The one-call `autoroute` tool re-exports
  internally, so a 2.0 mm power net was silently handed to Freerouting at
  0.2 mm signal width. Both tools now rebuild the board's `NET_SETTINGS` from
  `.kicad_pro` (`net_settings.classes`, `netclass_patterns`, and
  `netclass_assignments`, via a new `python/utils/project_netclasses.py`)
  before exporting, so KiCad's own exporter natively emits per-class
  `(class ...)` blocks, rules, and via padstacks — verified against real
  KiCad 10 to match a project-loaded GUI export. The tool result now carries
  a `netClasses` report (`applied` classes, or a `warning` when no project
  file is found or the classes cannot be applied), so a dropped class is
  loud instead of silent.

## [2.3.1] - 2026-07-05

Eight merges since v2.3.0: the entire June scaffolding cluster (#220/#221/
#242/#243) is closed, KiCad install discovery is unified across all Windows
code paths, derived symbols in `.kicad_symdir` libraries resolve correctly,
and three new feature areas land (Eagle import, 3D model tools, interactive
schematic reload). A critical compatibility fix ensures generated schematics
load on every KiCad 10.0.x build.

### New Features

- **Eagle schematic import** (#285): `import_eagle_schematic` converts Eagle
  `.sch` XML designs to KiCad `.kicad_sch` format — symbol mapping, net
  wires, labels, junctions, multi-gate parts (combined into multi-unit KiCad
  symbols). Dangling-wire pruning trims isolated stubs; a ground-truth ERC
  check via `kicad-cli` reports the real error/warning counts so callers see
  KiCad's numbers, not the importer's internal model.

- **3D model tools** (#263): `add_component_3d_model` and
  `remove_component_3d_model` attach/detach STEP/WRL 3D models to footprints
  with offset, rotation, and scale. Respects backend session pinning.

- **Opt-in interactive schematic reload on Windows** (#208): set
  `KICAD_INTERACTIVE_SCHEMATIC=1` and schematic-writing tools will
  auto-confirm KiCad's "file changed — reload?" dialog so the editor stays
  in sync. PID-scoped, title-keyword-matched (not generic "Confirmation"
  dialogs), and never clicks Discard/Unsaved buttons.

- **User environment variables from `kicad_common.json`** (#292): the
  `${VARIABLE}` placeholders KiCad users define in Preferences are now
  resolved when expanding library paths, so custom env-var-based library
  setups work out of the box.

### Bug Fixes

- **`get_wire_connections` locates pins correctly on rotated symbols**:
  `_find_pins_on_net` computed pin world coordinates with a local transform
  that applied mirror before rotation, diverging from `WireDragger.pin_world_xy`
  (the shared transform corrected in #259) for 90 and 270 degree rotations. Pins
  on rotated symbols were placed at the wrong coordinate and dropped from their
  own net's pin list (observed on an LM324 whose gates are placed rotated 90:
  eight of its pins went missing from their nets). `_find_pins_on_net` now calls
  `pin_world_xy` so pin geometry matches eeschema everywhere. Single-unit and
  unrotated parts are unaffected.

- **`get_wire_connections` no longer reports phantom cross-unit pins** (#293):
  `_find_pins_on_net` transformed every unit's pins against every placed
  instance of a multi-unit component, so a sibling unit's pin whose library
  offset matched could land on this instance's wire and be reported as a
  false member of the net (e.g. an LM358's pin 7 appearing on unit A's
  output net alongside pin 1). `_parse_symbol_instances_sexp` now records
  each instance's `(unit N)`, and `_find_pins_on_net` filters the pin
  definitions to that unit (plus unit 0, common to all units) before
  transforming them. Complements #272, which fixed the query-coordinate side
  of the same multi-unit gap; the pin `unit` tags it added are what this fix
  consumes. Single-unit parts are unaffected.

- **KiCad install discovery is unified and finds relocated Windows installs**
  (#286): `kicad-cli` resolution, symbol/python-path discovery, and footprint-dir
  lookup each independently assumed KiCad lived under `C:\Program Files\KiCad`, so
  a custom install root (the installer allows any; short roots like
  `C:\KiCad\10.0` are common) got degraded discovery in three different ways. A
  new shared helper `python/utils/kicad_roots.py` yields KiCad install roots
  newest-version first from the Windows registry uninstall keys
  (`InstallLocation`, authoritative for wherever the user installed), the
  `C:\Program Files\KiCad\*` / `(x86)` globs, and common custom roots
  (`C:\KiCad\*`), de-duplicated and cached per-process. `utils/kicad_cli.py`,
  `utils/platform_helper.py`, `commands/library.py` (footprints), and
  `commands/library_symbol.py` (symbols) now build their Windows paths from it, so
  discovery
  can no longer drift apart (the same unification #267 did for the three
  `kicad-cli` resolvers). macOS/Linux behavior is unchanged.

- **Derived symbols in KiCad 10 `.kicad_symdir` libraries now inline their parent**
  (#282): in the sharded directory format each symbol is its own
  `<Symbol>.kicad_sym` file, so a symbol using `(extends "Parent")` has its parent
  in a _sibling_ shard. `extract_symbol_from_library` handed only the child's shard
  to the inliner, so the parent was never found and the `(extends)` clause was
  stripped — producing a symbol shell with no parent pins/graphics (e.g.
  `Device:Filter_EMI_C`, which extends `C_Feedthrough`). A new
  `_resolve_symdir_extends` reads the parent shard, resolves it recursively (a
  parent may itself extend a grandparent in another shard), and merges it via the
  existing single-level inliner; a missing parent shard still degrades gracefully
  (strips + warns, keeping the file loadable). Single-file `.kicad_sym` libraries
  are unaffected.

- **New projects and schematics start blank instead of seeding `_TEMPLATE_*`
  symbols** (#221, #243): `create_project` and `create_schematic` copied
  `template_with_symbols_expanded.kicad_sch` / `template_with_symbols.kicad_sch`,
  which pre-seeded `Device:R/C/LED` `lib_symbols` and placed `_TEMPLATE_*`
  instances into every new file. Those symbols existed only as clone sources for
  the legacy `ComponentManager.add_component` path; the live
  `add_schematic_component` tool synthesizes its own `lib_symbols` via the
  dynamic loader (and the legacy fallback was removed in #288), so the seeds only
  leaked into user files. Both tools now copy a new blank KiCad 10 template
  (`python/templates/blank.kicad_sch`: `(version 20260101) (generator "eeschema")`,
  empty `lib_symbols`, no placed symbols).
  `template_with_symbols.kicad_sch` is kept unchanged in-repo as a test fixture.
  A regression test asserts a created schematic contains no `_TEMPLATE_`
  references and no seeded `lib_symbols` entries.

- **Generated schematics use format version `20260101`, not `20260306`, so
  every KiCad 10.0.x can open them**: KiCad refuses to load files that claim
  a format version newer than the running build, and `20260306` is a later
  10.0.x token — KiCad 10.0.0 (whose `kicad-cli sch upgrade` writes
  `20260101`) reported "Failed to load schematic" on our output. All
  templates, fallback writers, and test fixtures now use `20260101`, which
  loads on every 10.0.x (newer builds silently upgrade on save). This also
  makes `tests/fixtures/canonical_schematic.kicad_sch` loadable by
  `kicad-cli`, which it previously was not.

- **`create_project` writes a conformant KiCad 10 `.kicad_pro`** (#220): the
  project file was a hand-rolled 122-byte stub containing only
  `board.filename` and a `sheets` entry with the literal id `"root"`, so
  KiCad regenerated defaults on open and discarded any intended
  configuration. A new writer (`python/utils/kicad_project.py`) emits the
  full structure KiCad 10 itself produces for a new project — captured from
  pcbnew's own `SETTINGS_MANAGER.SaveProject()` output (`meta.version 3`,
  all twelve sections, the stock Default net class) — with `sheets` carrying
  the real schematic root-sheet UUID. Verified against real KiCad 10:
  `SETTINGS_MANAGER.LoadProject` opens the generated file, and project ERC
  runs clean.

## [2.3.0] - 2026-07-03

The first tagged release. Highlights: both KiCad 10 schematic-corruption
mechanisms are fixed (incomplete instance blocks and minified single-line
writes — #256), the SWIG/IPC backend is pinned per loaded project so edits
can no longer be lost to silent backend switching (#223), saves refuse to
clobber external file edits (#244), and the entire cli-tool family works on
stock Windows installs where KiCad is not on PATH.

Behavior changes to note when upgrading from 2.2.3: `rotate_component`
treats `angle` as an absolute target (previously additive over IPC);
`save_project` can now return `success: false` with
`diskChangedExternally: true` instead of overwriting (pass `force: true`
for the old behavior); and a session loaded on SWIG stays on SWIG even when
the KiCad GUI connects later (reopen the project to adopt IPC).

### Tooling

- **TypeScript test scaffolding (Vitest)**: `npm run test:ts` now runs a real
  Vitest suite instead of the placeholder echo. Starter coverage lives in
  `tests-ts/` and exercises the pure-function modules `src/tools/registry.ts`
  (categories, direct vs. routed classification, search, and stats invariants)
  and `src/tools/tool-response.ts` (`formatKicadResult` success/error shaping).
  Use `npm run test:ts:watch` for the watch-mode REPL. The CI `typescript-tests`
  job now invokes the suite directly instead of swallowing failures.

- **Version sync**: `package.json` now reports `2.2.3`, matching the released
  version documented in this changelog and in `docs/ROADMAP.md`. Previously it
  was stuck at `2.1.0-alpha`.

### Bug Fixes

- **Placed symbols get complete KiCad 10 instance blocks — no more crash on
  drag/edit** (#256, first half): `create_component_instance` was rewritten
  into a full KiCad 10 instance writer. Components placed via
  `add_schematic_component` / `batch_add_components` now carry the real
  project name (from the `.kicad_pro`), the real root-sheet uuid path instead
  of `(path "/")`, per-pin `(pin "N" (uuid ...))` entries (also fixes #241 —
  ERC can bind wires to pins), and the complete field set in canonical order.
  Verified structurally identical to eeschema's own output by round-tripping
  through `kicad-cli sch upgrade`. Previously the incomplete blocks made
  KiCad crash when a placed symbol was dragged or edited.

- **Schematic writes emit KiCad's canonical multi-line format, never a
  minified single line** (#256, second half): every schematic write tool
  serialized through `sexpdata.dumps()`, which emits the whole file as one
  line — producing unreviewable diffs, whole-file churn against eeschema
  saves, and in the worst reports unrecoverable projects. A faithful port of
  KiCad's `Prettify()` (`python/utils/sexpr_format.py`) now formats all tool
  writes byte-identically to eeschema's "Save"; every write re-parses its own
  output and falls back to the exact compact form on any mismatch, so the
  formatter can never corrupt data. `scripts/kicad_sch_reformat.py` repairs
  files minified by older versions.

- **Dragging/rotating a symbol now carries coincident net labels with the
  moved pins**: labels sitting exactly on a moved pin were left behind and
  could silently re-net onto a neighbouring signal (invisible until the
  netlist diverged). `drag_wires` gains a third pass that relocates
  `label`/`global_label`/`hierarchical_label` with the same tolerance used
  for wire endpoints; move/rotate responses report `labelsMoved`.

- **Pin positions and wire-stub angles are correct for rotated+mirrored
  symbols**: `pin_world_xy` applied mirror before rotation, and the outward
  pin angle was hand-derived in a way that was 180° wrong for horizontal
  pins. Both are fixed and locked in by a netlist oracle that validates the
  full rotation × mirror matrix against real eeschema output.

- **KiCad 10 sheet-rename compatibility**: the sheet-rename path only matched
  the KiCad 7–9 file format ("Sheetname" property, tab indentation), so it
  was a silent no-op on KiCad 10 schematics; the matcher now accepts both
  formats. NC template phantom pins are also cleaned up.

- **KiCad 10 `.kicad_symdir` sharded symbol libraries are discovered**
  (Windows/Linux/macOS): symbol search and schematic placement now resolve
  libraries stored in KiCad 10's directory-sharded format, not just
  monolithic `.kicad_sym` files.

- **`kicad-cli` is resolved robustly instead of failing when not on PATH**:
  KiCad's Windows installer does not add its `bin` to PATH, so every
  cli-backed tool (exports, ERC/DRC, netlist, board views) failed with a bare
  "kicad-cli not found in PATH". A centralized resolver
  (`python/utils/kicad_cli.py`) now tries `$KICAD_CLI` (fails loudly if set
  but invalid), the running interpreter's directory, PATH, and known per-OS
  install locations — and failures list every location tried. The three
  drifted `_find_kicad_cli` copies are unified onto it.

- **7-Zip is resolved the same way, and the yaqwsx JLCPCB download works on a
  stock install**: the split-archive volume count is auto-detected (the
  hardcoded cap of 30 silently truncated newer archives), and the 7z CLI is
  found via `$SEVEN_ZIP`/PATH/known install dirs instead of PATH-only.

- **File-answerable reads fall back to SWIG when the live KiCad has no
  document open**: `get_board_info`/`get_component_properties` routed to the
  realtime IPC backend even when the GUI had nothing loaded, returning
  misleading "not found" results or a false-success zeroed payload with an
  embedded error. Such reads are now re-served from the on-disk board and
  tagged `_backend: "swig"` with an explanatory note; genuine misses are
  distinguished from the no-document case.

- **SWIG pcbnew is imported even when IPC connects at startup**: an
  IPC-connected session that later downgraded to SWIG (GUI closed or busy)
  hit "name 'pcbnew' is not defined", surfaced as a bogus "dehydrated SWIG
  proxy" error. pcbnew is now imported whenever it isn't explicitly disabled,
  and a missing pcbnew is fatal only when there is no working IPC backend.

- **IPC connect attempts are bounded** (default 5s, `KICAD_IPC_CONNECT_TIMEOUT`):
  kipy dials with no timeout, so a busy KiCad GUI (modal dialog, library
  reload) could hang connects for minutes; they now fail fast and fall back
  to SWIG. The underlying IPC socket is also closed explicitly on disconnect,
  stopping a file-descriptor leak in long-lived reconnecting sessions.

- **`save_project` no longer silently clobbers external file edits** (#244):
  the explicit save wrote `pcbnew.SaveBoard` unconditionally, so a direct edit
  to the `.kicad_pcb` made after the MCP loaded the board (e.g. a manual
  net-name patch after a Freerouting import) was destroyed without warning —
  and the dispatcher then re-recorded the disk signature, blessing the
  clobber. The explicit path now applies the same content-hash divergence
  check the auto-save path already had: a diverged file refuses the save with
  `diskChangedExternally: true` and instructions (reload via `open_project`,
  or pass `force=true` to overwrite). Saving to a different `filename` is an
  explicit destination choice and is never blocked. `close_project`'s
  save-before-close routes through the same guard.

- **Legacy `ComponentManager.add_component` no longer silently loses
  components via dynamic template injection** (#221, part B): when no placed
  `_TEMPLATE_*` donor existed, the legacy clone path used to call
  `DynamicSymbolLoader.load_symbol_dynamically`, which wrote a template
  instance into the _file_ mid-call and cloned onto a locally reloaded
  object — so callers following the normal add-then-save pattern saved
  their stale in-memory schematic, discarding the new component and
  leaving `_TEMPLATE_*` clutter behind. That branch is removed: template
  lookup is now read-only (`find_template`), a schematic without donors
  gets a clear error pointing at the production `add_schematic_component`
  path (which works on any file), and the fixture-based clone path is
  unchanged. `add_component` is deprecated for general use; the
  remove/update/get/search helpers are unaffected.

- **Pin locations respect the owning unit of multi-unit symbols** (#239):
  `get_schematic_pin_locations` / `get_pin_location` located every pin against
  whichever placed `(symbol)` instance appeared first in file order, so for a
  multi-unit part (e.g. a dual op-amp placed as separate units at different
  positions) all pins collapsed onto that one unit's coordinates. Pins are now
  tagged with their owning unit while parsing `lib_symbols` (the
  `<name>_<unit>_<body>` sub-symbol), and each pin is located against the placed
  instance carrying the matching `(unit N)` — with rotation/mirror read from that
  same instance. Single-unit parts are unaffected (they fall back to the first
  instance as before).

- **Fallback schematic writer emits the KiCad 10 header** (#221, partial): the
  template-missing fallback in `create_schematic` and `create_project` wrote the
  stale KiCad 9 header `(version 20250114) (generator "KiCAD-MCP-Server")`. It
  now writes `(version 20260306) (generator "eeschema") (generator_version "10.0")`,
  matching what eeschema writes for a new file. This covers only the
  fallback path; the main templates (which still carry the KiCad 9 version and
  the `_TEMPLATE_*` clone-source instances used by `add_schematic_component`)
  are tracked separately because rewriting them touches the component-cloning
  system.

- **`create_project` returns paths with a single separator** (#224): the
  returned `path`/`boardPath`/`schematicPath` were built with `os.path.join`,
  which on Windows mixed separators when the caller passed a forward-slash path
  (e.g. `C:/.../EspDinIoT\EspDinIoT.kicad_pro`). The reported paths are now
  normalized to forward slashes; the on-disk writes still use OS-native paths.

- **`create_schematic` accepts a full `.kicad_sch` path in `path`** (#242):
  passing a complete file path (e.g. `path="/foo/bar/V4.kicad_sch"`) previously
  treated it as a directory and appended the name again, producing
  `/foo/bar/V4.kicad_sch/V4.kicad_sch` and failing with "No such file or
  directory". The path is now used as-is when it already ends in `.kicad_sch`,
  in both `SchematicManager.create_schematic` and the `_handle_create_schematic`
  save step; passing a directory still works as before.

- **Backend is now pinned per loaded project (SWIG vs IPC)** (#223): commands
  on a single loaded project previously ran on whichever backend happened to
  be reachable per call — `create_project`/`open_project`/`add_layer` on SWIG
  while `save_project` silently upgraded to IPC, saving the live GUI's (stale)
  board and losing the SWIG-side edits. Now `open_project` pins the session to
  IPC only when the GUI provably has the same `.kicad_pcb` open; otherwise the
  whole lifecycle (including `save_project`) stays on SWIG, with a
  `_backend_note` on responses explaining why IPC wasn't used. IPC-pinned
  sessions fall back to SWIG (reloading from disk) if the GUI connection
  drops. `get_backend_state` gains `sessionBackend`/`sessionBoardPath`, and
  its `backend` field reflects the session pin while a project is loaded.

- **`rotate_component` now treats `angle` as an absolute target rotation**,
  matching its schema description. Previously the IPC backend added the
  supplied angle to the current rotation, so two consecutive
  `rotate_component(angle=90)` calls would rotate the part to 180° instead
  of leaving it at 90°. Workflows that relied on the additive behavior will
  need to be updated.

- **Project-scope `sym-lib-table` is now visible to symbol-discovery tools**:
  `search_symbols`, `list_symbol_libraries`, `list_library_symbols`, and
  `get_symbol_info` previously only consulted the global `sym-lib-table`. A
  library registered with project scope (i.e. an entry in
  `<project>/sym-lib-table`) was therefore invisible — even right after
  `open_project` succeeded — making `add_schematic_component` the only tool
  that could see it. Two changes:
  1. `open_project` and `create_project` now rebuild the
     `SymbolLibraryManager` against the project directory so subsequent
     search/list/info calls see project-scope libraries automatically.
  2. The four discovery tools also accept an optional `projectPath`
     parameter (a project directory, `.kicad_pro`, `.kicad_pcb`, or
     `.kicad_sch` path) for stateless callers, so project libraries can be
     resolved without first calling `open_project`.

- **IPC backend runtime reconnect**: MCP no longer stays on SWIG for the
  entire process when it starts before KiCAD. IPC-capable board tools now retry
  the IPC connection when KiCAD is running, refresh the live board API when a
  board becomes available, and report `_backend: "ipc"` when they actually use
  the IPC path. `check_kicad_ui`, `launch_kicad_ui`, and `get_backend_info`
  now include live backend status instead of only reflecting startup state.

- **Windows KiCAD Python discovery**: Windows startup now scans per-user KiCAD
  installs under `%LOCALAPPDATA%\Programs\KiCad` in addition to machine-wide
  installs under `C:\Program Files\KiCad` and `C:\Program Files (x86)\KiCad`,
  so user-scope installs no longer require a manual `KICAD_PYTHON` override.

- **IPC board size on KiCAD 10**: `get_board_info` now handles KiCAD 10 IPC
  `Box2` objects that expose `pos` / `size` instead of `min` / `max`, avoiding
  a zero-size board result with an attribute error.

- **Schematic symbol lookup**: `get_schematic_component`,
  `edit_schematic_component`, `set_schematic_component_property`,
  `remove_schematic_component_property`, and `delete_schematic_component`
  no longer fail with `Component '<ref>' not found in schematic` when the
  placed symbol uses KiCad's rescued / locally-customised serialisation
  form `(symbol (lib_name "...") (lib_id "...") ...)`. The block-matching
  regex now accepts any opening paren after `(symbol`, and the
  parent-position lookup uses the first `(at ...)` inside the symbol
  block, so newly-added properties anchor to the symbol origin instead of
  silently falling back to `(0, 0)`. Added 7 regression tests reproducing
  the failure on a real-world user schematic.

### New MCP Tools

- `suggest_placement` — Connectivity-driven footprint placement optimizer for
  the PCB: clusters components by netlist affinity, legalizes overlaps, and
  proposes (or with `apply: true`, applies) positions/rotations that shorten
  the ratsnest. Dry-run by default — it never mutates the board unless asked;
  deterministic, so the preview matches the applied result. Reports
  half-perimeter wirelength before/after.

- `suggest_schematic_declutter` — Re-orients overlapping net/global labels in
  a schematic for readability, holding every label anchor fixed so
  connectivity cannot change. Dry-run by default, like `suggest_placement`.

- `close_project` (#225) — Symmetric counterpart to `open_project` /
  `create_project`. Optionally saves the board (`save`, default `true`), then
  drops the in-memory board (SWIG + IPC) and clears all per-project session
  state (session-backend pin, disk signature, project paths). Lets an agent
  hand control back so the user — or the agent itself — can edit project files
  directly without a later MCP save clobbering those changes, which previously
  required manual open/close choreography. If `save=true` and the save fails,
  the close is refused so work is never silently lost; if `save=false` on a
  board with unsaved changes, the close proceeds with a warning.

- `add_gnd_stitching_vias` — Drop GND stitching vias across the board with
  collision checking against every non-GND segment, via, and pad on every
  copper layer. PTH vias penetrate the full stackup, so an F.Cu-only check
  (the most common shortcut) silently creates shorts on inner / B.Cu
  copper — this implementation explicitly walks all layers.

  Combines three placement strategies, freely composable:
  - `grid` — regular grid across the board interior.
  - `around_refs` — densify around named footprints (good for tucking
    extra ground under MCUs, switching regulators, or RF parts).
  - `in_zones` — restrict candidates to points inside the filled
    polygons of GND copper zones, so each new via actually stitches
    real ground polygons together rather than floating on silkscreen.

  Also supports per-via geometry control (`viaSize`, `viaDrill`,
  `clearance`, `edgeMargin`), an `maxVias` cap for incremental work,
  auto-detection of the GND net (tries `GND` / `GROUND` / `VSS` /
  `/GND`), and a `dryRun` mode that returns the placements that
  _would_ be made without modifying the board — useful for previewing
  before committing.

  Returns `{ placed: [{x, y, unit}, ...], summary: {placed_count, candidates_evaluated, skipped_by_zone_membership, skipped_by_collision, ...} }`.

  Approach ported from
  [morningfire-pcb-automation](https://github.com/NiNjA-CodE/morningfire-pcb-automation)
  (`scripts/ground/add_gnd_vias.py`). The original parses the PCB
  text with regex and writes new vias by string concatenation; this
  port reads obstacles via the pcbnew API so it handles rotated
  footprints correctly, integrates with the in-memory board (two
  sequential calls see each other's placements), picks up net codes
  from the live board, and adds the `in_zones` strategy + the
  `maxVias` cap + dry-run.

- `check_courtyard_overlaps` — Detect courtyard overlaps between footprints
  and (optionally) flag courtyards that extend past the board outline.
  Returns overlap pairs with intersection extents (mm), per-component
  boundary violations, and a placement summary. Accepts a `positions` dict
  of hypothetical placements (with optional rotation) so an AI agent can
  validate a proposed `move_component` / `place_component` before
  committing it — closing the feedback loop that previously required
  writing the move, running DRC, parsing violations, and reverting.

  Approach ported from
  [morningfire-pcb-automation](https://github.com/NiNjA-CodE/morningfire-pcb-automation)
  (`scripts/placement/check_overlaps.py`). The original uses a static
  per-footprint-type courtyard lookup table; this implementation reads
  the real courtyard polygons (or pad bounding box fallback) from the
  loaded board for accuracy on custom and rotated footprints, and adds
  virtual placement + clearance margin support.

- `query_zones` — Query copper zones (filled pours) on the board with optional
  filters by net, layer, or bounding box. Returns one entry per zone with its
  net, layers, priority, fill state, min thickness, bounding box, and filled
  area. Complements `query_traces`, which only reports tracks/vias and silently
  omits power-plane and GND pours — making layer-usage audits incomplete on any
  board that uses copper zones.

- `set_schematic_component_property` — Add or update a single custom property
  (BOM / sourcing field) on a placed schematic symbol. Convenience wrapper
  around `edit_schematic_component` for the common case of attaching one MPN /
  Manufacturer / DigiKey_PN / LCSC / JLCPCB_PN / Voltage / Tolerance /
  Dielectric value at a time. Newly created properties default to hidden so
  they do not clutter the schematic canvas.

- `remove_schematic_component_property` — Delete a custom property from a
  placed schematic symbol. The four built-in fields (Reference, Value,
  Footprint, Datasheet) are protected and cannot be removed; clear them by
  setting their value to `""` via `edit_schematic_component` instead.

### Tool Enhancements

- `autoroute`: best-of-N support. New optional parameters `attempts`,
  `targetNets`, and `passSchedule`. When `attempts > 1`, Freerouting is
  invoked multiple times with varied `--max-passes` values, each result
  is scored by `(nets_routed * 1000) + segments` plus a 50,000-point
  bonus when every `targetNets` entry is routed, and the winning SES is
  imported into the board. Single-attempt behaviour is unchanged when
  `attempts` is omitted, so existing callers don't need updates.

  Motivation: on dense boards a single Freerouting run routinely leaves
  1–7 nets unrouted. Cycling through a few `-mp` values typically drives
  the unrouted count to zero. Empirically, 3 attempts is usually enough
  for 4-layer designs; 5–8 for stubborn cases.

  The scoring approach and the default `passSchedule` are ported from
  [morningfire-pcb-automation](https://github.com/NiNjA-CodE/morningfire-pcb-automation)
  (`scripts/routing/freeroute_runner.py`). The MCP version adds:
  cleaner per-attempt result reporting, automatic single-thread
  optimisation (`-mt 1`) during scored attempts so the multi-threaded
  optimiser's known clearance-violation bug doesn't distort the
  comparison, and graceful degradation when one attempt errors out
  (the run continues and the best of the remainder wins).

- `edit_schematic_component`: extended with two new optional parameters that
  promote arbitrary custom properties to first-class citizens:
  - **`properties`** — map of property name to either a string value or a full
    spec object `{ value, x?, y?, angle?, hide?, fontSize? }`. Adds the
    property if it does not yet exist on the symbol, otherwise updates the
    existing value (and optionally its label position / visibility). Lets a
    single tool call attach an entire BOM / sourcing payload to a component:
    `properties: { MPN: "RC0603FR-0710KL", Manufacturer: "Yageo", Tolerance: "1%" }`.
  - **`removeProperties`** — list of custom property names to delete in the
    same call.
  - String values written through any of the property paths are now properly
    backslash-escaped so descriptions containing `"` or `\` no longer
    corrupt the .kicad_sch file.

- `get_schematic_component`: clarified description — it already returns every
  field on the symbol (built-in + custom). The tool description now spells
  this out explicitly so agents know they can use it to inspect MPN,
  Manufacturer, Distributor PN and other BOM fields without a separate call.

- `query_traces`: added to the IPC-capable board command path so trace reads
  can use live KiCAD board data when IPC is connected.

### New MCP Prompt

- `component_sourcing_properties` — Guides the LLM through attaching BOM and
  sourcing metadata (MPN, Manufacturer, distributor part numbers, parametric
  fields like Voltage / Tolerance / Dielectric) to schematic components. Lists
  the conventional property names recognised by downstream BOM tooling and the
  recommended call sequence (`list_schematic_components` →
  `get_schematic_component` → `set_schematic_component_property` /
  `edit_schematic_component`).

### Tests

- `tests/test_schematic_component_properties.py`: 32 new tests covering custom
  property add / update / remove (single + batched), full spec dicts, position
  defaults, `(hide yes)` defaulting, protected built-in field rejection,
  no-op removal, special-character escaping, UUID preservation, and the two
  new convenience tools.

- `tests/test_backend_metadata.py`: regression coverage for backend metadata,
  runtime IPC reconnect after KiCAD starts, IPC-backed `query_traces`, and
  KiCAD 10 IPC `Box2` board-size compatibility.

### Removed

- `add_schematic_junction` MCP tool has been removed. Junctions are now
  inserted and removed automatically via `WireManager.sync_junctions` whenever
  wires are added, deleted, or moved.
- Junction placement is pin-aware: `sync_junctions` consults component pin
  positions so that T-junctions at component pins are correctly recognised.

---

## [2.2.3] - 2026-03-11

### Merged: PR #57 (Kletternaut/demo/rpiCSI-videotest → main)

This release incorporates 28 commits developed and live-tested during a full
Raspberry Pi CSI adapter PCB design session. All tools listed below were validated
end-to-end using Claude Desktop + KiCAD 9 on Windows.

### New MCP Tools

- `connect_passthrough` — Schematic-only tool that wires all pins of one connector
  directly to the matching pins of another (e.g. J1 pin N → J2 pin N). Creates nets
  named with a configurable prefix (`netPrefix`). Designed for FFC/ribbon cable
  passthrough adapters. **Schematic only — do not call for PCB routing.**

- `sync_schematic_to_board` — Imports all net/pad assignments from the schematic
  into the open PCB file. Required after `connect_passthrough` before routing can
  start. Returns `pads_assigned` count for verification.

- `snapshot_project` — Saves a named checkpoint of the entire project folder into a
  `snapshots/` subdirectory inside the project. Allows resuming from a known-good
  state without redoing earlier steps. Accepts `step`, `label`, and optional `prompt`
  parameters.

- `run_erc` — Runs KiCAD's Electrical Rules Check on the schematic and returns
  violations as structured JSON.

- `import_svg_logo` — Converts an SVG file to PCB silkscreen polygons and places
  them on a specified layer.

### Bug Fixes

- `route_pad_to_pad`: **Critical fix for B.Cu footprints in KiCAD 9.** `pad.GetLayerName()`
  always returned `F.Cu` for SMD pads on flipped footprints (KiCAD 9 SWIG bug).
  Fix: use `footprint.GetLayer()` instead, which correctly reflects the placed layer
  after `Flip()`. Without this fix, no vias were inserted for back-to-back connectors.

- `route_pad_to_pad`: Via was placed at the geometric midpoint between the two pads.
  For back-to-back mirrored connectors (J1 F.Cu / J2 B.Cu) this caused all 15 vias
  to stack at the same X coordinate (board center). Fix: via is now placed at the
  X coordinate of the start pad (`via_x = start_pos.x`), producing 15 parallel
  vertical traces.

- `place_component` (B.Cu footprints): `Flip()` was called before `board.Add()`,
  causing KiCAD 9 to hang for ~30 seconds. Fix: `board.Add()` first, then `Flip()`.

- `add_board_outline`: Three separate bugs fixed — incorrect cornerRadius fallback,
  wrong top-left origin default, and broken arc delegation for IPC rounded rectangles.

- `snapshot_project`: Snapshots were saved one level above the project directory,
  cluttering the parent folder. Fix: snapshots now go into `<project>/snapshots/`.

- MCP server log timestamp was always UTC/ISO. Fix: now uses local system time.

- `search_tools` (router pattern): direct tools like `snapshot_project` were invisible
  to the router. Fix: direct tool names added to the router's known-tool list.

### Developer Mode (`KICAD_MCP_DEV=1`)

Set the environment variable `KICAD_MCP_DEV=1` in your Claude Desktop config to
enable developer features:

```json
"env": {
  "KICAD_MCP_DEV": "1"
}
```

**What it does:**

- `export_gerber` automatically copies the current MCP session log into the project's
  `logs/` subdirectory as `mcp_log_<timestamp>.txt`.
- `snapshot_project` copies the MCP session log into `logs/` at every checkpoint as
  `mcp_log_step<N>_<timestamp>.txt`.
- If a `prompt` parameter is passed to `snapshot_project`, it is saved as
  `PROMPT_step<N>_<timestamp>.md` alongside the log.

**Purpose:** Makes it easy to include the full tool call history when filing a bug
report or GitHub issue — just attach the log file from the project's `logs/` folder.

> ⚠️ **Privacy warning:** The MCP session log contains the **complete conversation
> history** between Claude and the MCP server, including all tool parameters and
> responses. When sharing a project directory (e.g. as a ZIP attachment in a GitHub
> issue), **review or delete the `logs/` folder first** to avoid accidentally
> disclosing sensitive file paths, component names, or design details.

### Snapshot Logging (always active)

Regardless of dev mode, `snapshot_project` now always saves a copy of the current
MCP session log into `<project>/logs/` at each checkpoint. This means every project
automatically retains a traceable record of which tools were called and in what order.

> ⚠️ **Same privacy note applies:** the `logs/` directory inside your project folder
> contains tool call history. Do not share it publicly without reviewing its contents.

---

## [2.2.2-alpha] - 2026-03-01

### New MCP Tools

- `route_pad_to_pad` – Convenience wrapper around `route_trace` that looks up pad positions
  automatically. Accepts `fromRef`/`fromPad`/`toRef`/`toPad` instead of raw XY coordinates.
  Auto-detects net from pad assignment (overridable via `net` param). Saves ~2 tool calls per
  connection (~64 calls for a full TMC2209 board compared to the 3-step get_pad_position flow).
  Live tested: ESP32 ↔ TMC2209 STEP/DIR traces routed without prior coordinate lookup. ✅

- `copy_routing_pattern` – Now registered as MCP tool in TypeScript layer (`routing.ts`).
  Was previously implemented in Python but missing from the MCP tool registry.
  Parameters: `sourceRefs`, `targetRefs`, `includeVias?`, `traceWidth?`.

### Bug Fixes

- `add_schematic_component` / `DynamicSymbolLoader`: ignored project-local `sym-lib-table`.
  `find_library_file()` only searched global KiCAD install directories, causing "library not
  found" errors for any symbol in a project-local `.kicad_sym` file. Fix: added `project_path`
  parameter; reads project `sym-lib-table` first via new `_resolve_library_from_table()` helper
  before falling back to global dirs. `project_path` is auto-derived from the schematic path.

- `place_component`: ignored project-local `fp-lib-table`. `FootprintLibraryManager` was
  initialised once at server start without a project path, so self-created `.kicad_mod`
  footprints were never found. Fix: new `boardPath` parameter in TypeScript + Python;
  `_handle_place_component` wrapper recreates `FootprintLibraryManager(project_path=…)` whenever
  the active project changes (cached to avoid redundant recreation).

- `copy_routing_pattern`: copied 0 traces when pads had no net assignments. The filter
  `track.GetNetname() in source_nets` always returned empty when pads were placed without net
  assignment. Fix: geometric fallback using bounding box of source footprint pads ±5mm
  tolerance. Response includes `filterMethod` field indicating which mode was used
  (`"net-based"` or `"geometric (pads have no nets)"`).

- `template_with_symbols.kicad_sch`, `template_with_symbols_expanded.kicad_sch`: restored
  format version `20250114` (KiCAD 9) after upstream commit `2b38796` accidentally downgraded
  both files to `20240101`. KiCAD 9 rejects schematics with outdated version numbers.

- **CRITICAL: `template_with_symbols_expanded.kicad_sch`**: removed 7 invalid `;;` comment
  lines introduced by upstream commit `b98c94b`. KiCAD's S-expression parser does not support
  any comment syntax — it expects every non-empty, non-whitespace line to start with `(`.
  The comments (`;; PASSIVES`, `;; SEMICONDUCTORS`, `;; INTEGRATED CIRCUITS`, `;; CONNECTORS`,
  `;; POWER/REGULATORS`, `;; MISC`, `;; TEMPLATE INSTANCES (...)`) caused KiCAD 9 to reject
  every schematic created from this template with a hard parse error:

  > `Expecting '(' in <file>.kicad_sch, line 8, offset 5`
  > **Action required for existing projects:** delete every line beginning with `;;` from any
  > `.kicad_sch` file created between upstream commit `b98c94b` and this fix.

- `add_schematic_component` / `inject_symbol_into_schematic`: symbol definition in
  `lib_symbols` was never refreshed after editing via `create_symbol` / `edit_symbol`.
  If the symbol was already present in the schematic's embedded `lib_symbols` section,
  the function returned immediately — `delete + re-add` still pulled in the stale cached
  definition. Fix: always read the current definition from the `.kicad_sym` file; if a
  stale entry exists in `lib_symbols`, remove it first, then inject the fresh one.
  Verified live. ✅

- `template_with_symbols_expanded.kicad_sch`: removed 13 legacy `_TEMPLATE_*` offscreen
  instances (`_TEMPLATE_R`, `_TEMPLATE_C`, `_TEMPLATE_U`, etc.) that were placed at
  `x=-100` as clone-sources for the old `ComponentManager` approach. `DynamicSymbolLoader`
  (the current implementation) injects symbols directly and never needs these placeholders.
  They appeared as dangling reference designators in KiCAD's component navigator and in
  the schematic canvas when zoomed far out.

### Maintenance

- `.gitignore`: added `*.kicad_pcb.bak`, `*.kicad_pro.bak` alongside existing `-bak` variants;
  consolidated personal/local files under `myContribution/`.

---

## [2.2.1-alpha] - 2026-02-28

### New MCP Tools

- `edit_schematic_component` – Update properties of a placed symbol in-place (footprint,
  value, reference rename). More efficient than delete + re-add: preserves position and UUID.

### Bug Fixes

- `add_schematic_component`: `footprint` parameter was accepted but silently ignored – the
  value was never passed through to `DynamicSymbolLoader.add_component()` /
  `create_component_instance()`. All newly placed symbols always had an empty Footprint
  field. Fix: added `footprint: str = ""` to both functions and threaded it through every
  call site including the TypeScript tool schema.

- `delete_schematic_component`: only deleted the first matching instance when duplicate
  references existed (e.g. after an aborted add attempt). Root cause: loop used `break`
  after the first match. Fix: collect all matching blocks first, then delete them all back-
  to-front (to preserve line indices). Response now includes `deleted_count`.

- `templates/*.kicad_sch`, `project.py`, `schematic.py`: Update KiCAD schematic format
  version from `20230121` (KiCAD 7) to `20250114` (KiCAD 9). The MCP server targets
  KiCAD 9 exclusively (`pcbnew.pyd` compiled for KiCAD 9.0, Python 3.11.5) – generating
  files in an outdated format caused a spurious "This file was created with an older
  KiCAD version" warning on every newly created schematic.

- `template_with_symbols_expanded.kicad_sch`: Remove 13 corrupt `_TEMPLATE_*` placed-symbol
  blocks with `(lib_id -100)` – an integer caused by old sexpdata serializer (same bug
  PR #40 fixed for the add path). KiCAD crashed with a null-pointer when selecting these
  symbols. They appeared as grey `_TEMPLATE_R?`, `_TEMPLATE_U_REG?` etc. labels far
  outside the sheet boundary (~5000mm off-sheet).

  **Discovered via:** live testing on a real JLCPCB/KiCAD 9 project.
  **Affected users:** schematics created from this template before this fix contain the
  same corrupt blocks – remove all `(symbol (lib_id -100) ...)` blocks whose Reference
  starts with `_TEMPLATE_`.

---

---

## [2.2.0-alpha] - 2026-02-27

### New MCP Tools (TypeScript layer – previously Python-only)

**Routing tools:**

- `delete_trace` - Delete traces by UUID, position or net name
- `query_traces` - Query/filter traces on the board
- `get_nets_list` - List all nets with net code and class
- `modify_trace` - Modify trace width or layer
- `create_netclass` - Create or update a net class
- `route_differential_pair` - Route a differential pair between two points
- `refill_zones` - Refill all copper zones ⚠️ SWIG segfault risk, prefer IPC/UI

**Component tools:**

- `get_component_pads` - Get all pad data for a component
- `get_component_list` - List all components on the board
- `get_pad_position` - Get absolute position of a specific pad
- `place_component_array` - Place components in a grid array
- `align_components` - Align components along an axis
- `duplicate_component` - Duplicate a component with offset

### Bug Fixes

- `routing.py`: Fix SwigPyObject UUID comparison (`str()` → `m_Uuid.AsString()`)
- `routing.py`: Fix SWIG iterator invalidation after `board.Remove()` by snapshotting `list(board.Tracks())`
- `routing.py`: Add `board.SetModified()` + `track = None` after `Remove()` to prevent dangling SWIG pointer crashes
- `routing.py`: Per-track `try/except` in `query_traces()` to skip invalid objects after bulk delete
- `routing.py`: Add missing return statement (mypy)
- `library.py`: Fix `search_footprints` parameter mapping (`search_term` → `pattern`)
- `library.py`: Fix field access (`fp.name` → `fp.full_name`)
- `library.py`: Accept both `pattern` and `search_term` parameter names
- `library.py`: Fix loop variable shadowing `Path` object (mypy)
- `design_rules.py`: Add type annotation for `violation_counts` (mypy)

### New MCP Tools (cont.)

**Datasheet tools:**

- `get_datasheet_url` - Return LCSC datasheet PDF URL and product page URL for a given
  LCSC number (e.g. `C179739` → `https://www.lcsc.com/datasheet/C179739.pdf`).
  No API key required – URL is constructed directly from the LCSC number.
- `enrich_datasheets` - Scan a `.kicad_sch` file and write LCSC datasheet URLs into
  every symbol that has an `LCSC` property but an empty `Datasheet` field. After
  enrichment the URL appears natively in KiCAD's symbol properties, footprint browser
  and any other tool that reads the standard KiCAD `Datasheet` field.
  Supports `dry_run=true` for preview without writing.
  Implementation: `python/commands/datasheet_manager.py` (text-based, no `skip` writes)

**Schematic tools:**

- `delete_schematic_component` - Remove a placed symbol from a `.kicad_sch` file by
  reference designator (e.g. `R1`, `U3`).

### Bug Fixes (cont.)

- `schematic.ts` / `kicad_interface.py`: Fix missing `delete_schematic_component` MCP tool.

  **Root cause (two separate issues):**
  1. No MCP tool named `delete_schematic_component` existed. Claude had no way to call
     it, so any "delete schematic component" request fell through to the PCB-only
     `delete_component` tool, which searches `pcbnew.BOARD` and always returned
     "Component not found" for schematic symbols.
  2. `component_schematic.py::remove_component()` still used `skip` for writes.
     PR #40 rewrote `DynamicSymbolLoader` (add path) to avoid `skip`-induced schematic
     corruption, but `remove_component` (delete path) was not touched by that PR.

  **Fix:**
  - Added `delete_schematic_component` to the TypeScript tool layer (`schematic.ts`)
    with clear docstring distinguishing it from the PCB `delete_component`.
  - Implemented `_handle_delete_schematic_component` in `kicad_interface.py` using
    direct text manipulation (parenthesis-depth tracking, same approach as PR #40).
    Does not call `component_schematic.py::remove_component()` at all.
  - Error message explicitly guides the user when the wrong tool is used:
    _"note: this tool removes schematic symbols, use delete_component for PCB footprints"_

### Additional Bug Fixes

- `connection_schematic.py` / `kicad_interface.py`: Fix `generate_netlist` missing
  `schematic_path` parameter – without it `get_net_connections` always fell back to
  proximity matching which only returns one connection per component (first wire hit,
  then `break`). PinLocator was never invoked. Fix: added `schematic_path: Optional[Path]`
  to `generate_netlist` signature and threaded it through to `get_net_connections`,
  and updated `_handle_generate_netlist` in `kicad_interface.py` to pass `schematic_path`.
- `server.ts`: Fix KiCAD bundled Python (3.11.5) not being selected on Windows – the
  detection condition `process.env.PYTHONPATH?.includes("KiCad")` was fragile and failed
  in some environments, causing System Python 3.12 to be used instead. Since `pcbnew.pyd`
  is compiled for KiCAD's Python 3.11.5, this resulted in `No module named 'pcbnew'`.
  Fix: removed the condition, KiCAD bundled Python is now always preferred on Windows
  when it exists at `C:\Program Files\KiCad\9.0\bin\python.exe`.
  Also added `KICAD_PYTHON` to `claude_desktop_config.json` as explicit override.
- `pin_locator.py`: Fix `generate_netlist` timeout – `get_pin_location` and
  `get_all_symbol_pins` called `Schematic(schematic_path)` on every single pin lookup,
  causing O(nets × components × pins) schematic file loads (e.g. 400+ loads for a
  medium schematic). Fix: added `_schematic_cache` dict to `PinLocator.__init__`,
  schematic is now loaded once per path and reused.

---

## [2.1.0-alpha] - 2026-01-10

### Phase 1: Intelligent Schematic Wiring System - Core Infrastructure

**Major Features:**

- Automatic pin location discovery with rotation support
- Smart wire routing (direct, orthogonal horizontal/vertical)
- Net label management (local, global, hierarchical)
- S-expression-based wire creation
- Professional right-angle routing

**New Components:**

- `python/commands/wire_manager.py` - S-expression wire creation engine
- `python/commands/pin_locator.py` - Intelligent pin discovery with rotation
- Updated `python/commands/connection_schematic.py` - High-level connection API
- `docs/SCHEMATIC_WIRING_PLAN.md` - Implementation roadmap

**MCP Tools Enhanced:**

- `add_schematic_wire` - Create wires with stroke customization
- `add_schematic_connection` - Auto-connect pins with routing options (NEW)
- `add_schematic_net_label` - Add labels with type and orientation control (NEW)
- `connect_to_net` - Connect pins to named nets (ENHANCED)

**Technical Implementation:**

- Rotation transformation matrix for pin coordinates
- S-expression injection for guaranteed format compliance
- Pin definition caching for performance
- Orthogonal path generation for professional schematics

**Testing:**

- End-to-end integration test: 100% passing
- MCP handler integration test: 100% passing
- Pin discovery with rotation: Verified working
- KiCad-skip verification: All wires/labels correctly formed

---

### Phase 2: Power Nets & Wire Connectivity - COMPLETE

**Major Features:**

- Power symbol support (VCC, GND, +3V3, +5V, etc.) via dynamic loading
- Wire graph analysis for net connectivity tracking
- Geometric wire tracing with tolerance-based point matching
- Accurate netlist generation with component/pin connections
- Critical template mapping bug fixes

**Updates:**

- `connect_to_net()` - Migrated to WireManager + PinLocator
- `get_net_connections()` - Complete rewrite with geometric wire tracing
- `generate_netlist()` - Now uses wire graph analysis for connectivity
- `get_or_create_template()` - Fixed special character handling, auto-reload after dynamic loading
- `add_component()` - Fixed template lookup with symbol iteration

**Bug Fixes:**

- CRITICAL: Template mapping after dynamic symbol loading
- Special character handling in symbol names (+ prefix in +3V3, +5V)
- Schematic reload synchronization after S-expression injection
- Multi-format template reference detection

**Wire Graph Analysis Algorithm:**

1. Find all labels matching target net name
2. Trace wires connected to label positions (point coincidence)
3. Collect all wire endpoints and polyline segments
4. Match component pins at wire connection points using PinLocator
5. Return accurate component/pin connection pairs

**Technical Implementation:**

- Tolerance-based point matching (0.5mm for grid alignment)
- Multi-segment wire (polyline) support
- Rotation-aware pin location matching via PinLocator
- Fallback proximity detection (10mm threshold)
- Template existence checking via symbol iteration (handles special characters)

**Testing:**

- Power symbols: 4/4 loaded (VCC, GND, +3V3, +5V)
- Components: 4/4 placed
- Connections: 8/8 created successfully
- Net connectivity: 100% accurate (VCC: 2, GND: 4, +3V3: 1, +5V: 1)
- Netlist generation: 4 nets with accurate connections
- Comprehensive integration test: 100% PASSING

**Commits:**

- `c67f400` - Updated connect_to_net to use WireManager
- `b77f008` - Fixed template mapping bug (critical)
- `a5a542b` - Implemented wire graph analysis

**Addresses:**

- Issue #26 - Schematic workflow wiring functionality (Phase 2)

---

### Phase 2: JLCPCB Integration Complete

**Major Features:**

- ✅ Complete JLCPCB parts integration via JLCSearch public API
- ✅ Access to ~100k JLCPCB parts catalog
- ✅ Real-time stock and pricing data
- ✅ Parametric component search
- ✅ Cost optimization (Basic vs Extended library)
- ✅ KiCad footprint mapping
- ✅ Alternative part suggestions

**New Components:**

- `python/commands/jlcsearch.py` - JLCSearch API client (no auth required)
- `python/commands/jlcpcb_parts.py` - Enhanced with `import_jlcsearch_parts()`
- `docs/JLCPCB_INTEGRATION.md` - Comprehensive integration guide

**MCP Tools Available:**

- `download_jlcpcb_database` - Download full parts catalog
- `search_jlcpcb_parts` - Parametric search with filters
- `get_jlcpcb_part` - Part details + footprint suggestions
- `get_jlcpcb_database_stats` - Database statistics
- `suggest_jlcpcb_alternatives` - Find similar/cheaper parts

**Technical Improvements:**

- SQLite database with full-text search (FTS5)
- Package-to-footprint mapping for standard SMD packages
- Price comparison and cost optimization algorithms
- HMAC-SHA256 authentication support (for official JLCPCB API)

**Testing:**

- All integration tests passing
- Database operations validated
- Live API connectivity confirmed
- End-to-end MCP tool testing complete

**Documentation:**

- Complete API reference with examples
- Package mapping tables (0402, 0603, 0805, SOT-23, etc.)
- Best practices guide
- Troubleshooting section

---

## [2.1.0-alpha] - 2025-11-30

### Phase 1: Schematic Workflow Fix

**Critical Bug Fix:**

- ✅ Fixed completely broken schematic workflow (Issue #26)
- Created template-based symbol cloning approach
- All schematic tests now passing

**Root Cause:**

- kicad-skip library limitation: cannot create symbols from scratch, only clone existing ones

**Solution:**

- Template schematic with cloneable R, C, LED symbols
- Updated `create_project` to create both PCB and schematic
- Rewrote `add_schematic_component` to use `clone()` API
- Proper UUID generation and position setting

**Files Modified:**

- `python/commands/project.py` - Now creates schematic files
- `python/commands/schematic.py` - Uses template approach
- `python/commands/component_schematic.py` - Complete rewrite

**Files Created:**

- `python/templates/template_with_symbols.kicad_sch`
- `python/templates/empty.kicad_sch`
- `docs/SCHEMATIC_WORKFLOW_FIX.md`

**Testing:**

- Created comprehensive test suite
- All 7 tests passing
- KiCad CLI validation successful

---

## [2.0.0-alpha] - 2025-11-05

### Router Pattern & Tool Organization

**Major Architecture Change:**

- Implemented tool router pattern (70% context reduction)
- 12 direct tools, 47 routed tools in 7 categories
- Smart tool discovery system

**New Router Tools:**

- `list_tool_categories` - Browse available categories
- `get_category_tools` - View tools in category
- `search_tools` - Find tools by keyword
- `execute_tool` - Run any routed tool

**Benefits:**

- Dramatically reduced AI context usage
- Maintained full functionality (64 tools)
- Improved tool discoverability
- Better organization for users

---

## [2.0.0-alpha] - 2025-11-01

### IPC Backend Integration

**Experimental Feature:**

- KiCad 9.0 IPC API integration for real-time UI sync
- Changes appear immediately in KiCad (no manual reload)
- Hybrid backend: IPC + SWIG fallback
- 20+ commands with IPC support

**Implementation:**

- Routing operations (interactive push-and-shove)
- Component placement and modification
- Zone operations and fills
- DRC and verification

**Status:**

- Under active development
- Enable via KiCad: Preferences > Plugins > Enable IPC API Server
- Automatic fallback to SWIG when IPC unavailable

---

## [2.0.0-alpha] - 2025-10-26

### Initial JLCPCB Integration (Local Libraries)

**Features:**

- Local JLCPCB symbol library search
- Integration with KiCad Plugin and Content Manager
- Search by LCSC part number, manufacturer, description

**Credit:**

- Contributed by [@l3wi](https://github.com/l3wi)

**Components:**

- `python/commands/symbol_library.py`
- Basic library search functionality

---

## [1.0.0] - 2025-10-01

### Initial Release

**Core Features:**

- 64 fully-documented MCP tools
- JSON Schema validation for all tools
- 8 dynamic resources for project state
- Cross-platform support (Linux, Windows, macOS)
- Comprehensive error handling
- Detailed logging

**Tool Categories:**

- Project Management (4 tools)
- Board Operations (9 tools)
- Component Management (8 tools)
- Routing (6 tools)
- Export & Manufacturing (5 tools)
- Design Rule Checking (4 tools)
- Schematic Operations (6 tools)
- Symbol Library (3 tools)
- JLCPCB Integration (5 tools)

**Platform Support:**

- Linux (KiCad 7.x, 8.x, 9.x)
- Windows (KiCad 9.x)
- macOS (KiCad 9.x)

**Documentation:**

- Complete README with setup instructions
- Platform-specific guides
- Tool reference documentation
- Contributing guidelines

---

## Version Numbering

- **2.1.0-alpha**: Current development version with JLCPCB integration
- **2.0.0-alpha**: Router pattern and IPC backend
- **1.0.0**: Initial stable release

## Breaking Changes

### 2.1.0-alpha

- None (additive changes only)

### 2.0.0-alpha

- Tool execution now requires router for 47 tools
- Direct tool access limited to 12 high-frequency tools
- Schema validation stricter (catches errors earlier)

## Deprecations

### 2.1.0-alpha

- `docs/JLCPCB_USAGE_GUIDE.md` - Superseded by `docs/JLCPCB_INTEGRATION.md`
- `docs/JLCPCB_INTEGRATION_PLAN.md` - Implementation complete

## Migration Guide

### Upgrading to 2.1.0-alpha from 2.0.0-alpha

**New Dependencies:**

- No new system dependencies
- Python packages: `requests` (already in requirements.txt)

**Database Setup:**

1. Run `download_jlcpcb_database` tool (one-time, ~5-10 minutes)
2. Database created at `data/jlcpcb_parts.db`
3. Subsequent searches use local database (instant)

**API Changes:**

- All existing tools remain compatible
- 5 new JLCPCB tools available
- No breaking changes to existing functionality

### Upgrading to 2.0.0-alpha from 1.0.0

**Router Pattern:**

- Some tools now accessed via `execute_tool` instead of direct calls
- Use `list_tool_categories` to discover available tools
- Search with `search_tools` to find specific functionality

**IPC Backend (Optional):**

- Enable in KiCad: Preferences > Plugins > Enable IPC API Server
- Set `KICAD_BACKEND=ipc` environment variable
- Falls back to SWIG if unavailable

---

## Credits

- **JLCSearch API**: [@tscircuit](https://github.com/tscircuit/jlcsearch)
- **JLCParts Database**: [@yaqwsx](https://github.com/yaqwsx/jlcparts)
- **Local JLCPCB Search**: [@l3wi](https://github.com/l3wi)
- **KiCad**: KiCad Development Team
- **MCP Protocol**: Anthropic

## License

See LICENSE file for details.
