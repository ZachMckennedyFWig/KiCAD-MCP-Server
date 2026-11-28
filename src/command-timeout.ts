/**
 * Per-command timeout policy for the Python worker bridge.
 *
 * Kept as a pure function so the policy is unit-testable without spawning a
 * worker — the same reason `tools/registry.ts` and `tools/tool-response.ts`
 * are separated out.
 *
 * What a timeout means (MCP_ISSUES #4 / #5m): when a command exceeds its
 * timeout, the bridge rejects the *caller* but does NOT kill the Python
 * worker. Killing it mid-command could interrupt a file write (a 30 s timeout
 * once left a `.kicad_sch` at 0 bytes). Instead the worker is left to finish;
 * its late response is discarded by request id (#373), and new calls fail
 * fast with a "still busy" error until it does. Only a worker that is still
 * busy `TIMEOUT_GRACE_MS` after the timeout is treated as wedged and restarted.
 *
 * Environment overrides (all values in milliseconds):
 *   KICAD_MCP_COMMAND_TIMEOUT_MS  floor for every command (slow machines, very large
 *                                 designs); it never shortens a timeout
 *   KICAD_MCP_TOOL_TIMEOUTS       per-command overrides, "name=ms,name=ms"
 *                                 (wins over everything, including computed ones)
 *   KICAD_MCP_TIMEOUT_GRACE_MS    how long a timed-out command may keep running
 *                                 before the worker is considered wedged
 */

/** Fallback for commands that should answer promptly. */
export const DEFAULT_COMMAND_TIMEOUT_MS = 30_000;

/** Loading/saving a large project, launching tools: slower than a query. */
export const MEDIUM_COMMAND_TIMEOUT_MS = 120_000;

/** Blanket allowance for operations that are slow but not caller-tunable. */
export const LONG_COMMAND_TIMEOUT_MS = 600_000;

/** Full-board checks (DRC/ERC, zone refill) on big designs. */
export const CHECK_COMMAND_TIMEOUT_MS = 900_000;

/** After a timeout, how long the worker may keep running before it is restarted. */
export const DEFAULT_TIMEOUT_GRACE_MS = 600_000;

/**
 * Commands whose cost scales with the size of the thing being worked on rather
 * than with a parameter the caller can reason about up front.
 *
 * Batch schematic tools are here because each item re-reads and rewrites the
 * sheet and resolves library symbols: ~17 symbols on a 25-component sheet took
 * longer than 30 s and the timeout killed the write mid-way (MCP_ISSUES #4).
 *
 * `digikey_check_library_availability` is here for a different reason to the
 * rest: it issues one or two rate-limited HTTP requests per symbol and
 * self-throttles between them, so even its reduced default of 25 symbols cannot
 * finish inside `DEFAULT_COMMAND_TIMEOUT_MS` once network latency is included.
 * Since #382 a late response is discarded by request id rather than mis-delivered
 * to the next call, so the cost of timing out is now confined to this command —
 * but it is still the whole sweep's results, every one of them already paid for
 * against the caller's rate limit.
 */
export const LONG_RUNNING_COMMANDS = [
  // Exports (kicad-cli / plotters)
  "export_gerber",
  "export_gerbers",
  "export_gerber_single",
  "export_drill",
  "export_variant_bom",
  "export_pdf",
  "export_svg",
  "export_3d",
  "export_3d_cli",
  "export_bom",
  "export_pos",
  "export_netlist",
  "export_dsn",
  "export_gencad",
  "export_ipc2581",
  "export_ipcd356",
  "export_odb",
  "export_pcb_dxf",
  "export_pcb_pdf",
  "export_pcb_svg",
  "export_sch_bom",
  "export_sch_dxf",
  "export_sch_hpgl",
  "export_sch_pdf",
  "export_sch_ps",
  "export_sch_python_bom",
  "export_sch_svg",
  "export_schematic_pdf",
  "export_schematic_svg",
  "generate_netlist",
  "get_board_2d_view",
  "get_schematic_view",
  "get_schematic_view_region",
  // Schematic <-> board sync and imports
  "sync_schematic_to_board",
  "create_board_from_schematic",
  "backannotate_footprints",
  "import_ses",
  "import_pcb",
  "import_eagle_project",
  "snapshot_project",
  "save_as",
  // Batch schematic edits and whole-sheet passes
  "batch_add_components",
  "batch_add_and_connect",
  "apply_design_file",
  "batch_connect",
  "batch_add_no_connects",
  "batch_edit_schematic_components",
  "batch_move_components",
  "batch_set_schematic_property_positions",
  "batch_list_symbol_pins",
  "hierarchical_place",
  "place_component_array",
  "annotate_schematic",
  "autoplace_schematic_fields",
  "update_symbol_from_library",
  "repair_flat_symbols",
  "replace_instance_lib_ids",
  "list_schematic_nets",
  "list_schematic_labels",
  "validate_schematic",
  "lint_schematic_cosmetic",
  "lint_offgrid",
  "suggest_schematic_declutter",
  "find_orphaned_wires",
  "find_wires_crossing_symbols",
  "add_gnd_stitching_vias",
  // Finishing passes: zone refills and whole-board collision/connectivity checks
  "stitch_ground",
  "cleanup_dangling",
  "transplant_layout",
  "enrich_datasheets",
  "project_status",
  // Network sweeps
  "digikey_check_library_availability",
  // Several A* routes in one call (routing workflows).
  "route_bus",
] as const;

/** Full-design checks: DRC/ERC and zone refill scale with board/sheet size. */
export const CHECK_COMMANDS = [
  "run_drc",
  "run_erc",
  "get_drc_violations",
  "check_clearance",
  "check_courtyard_overlaps",
  "refill_zones",
  // Two kicad-cli DRC runs (rules before/after) on temporary copies.
  "add_drc_rule",
  "check_standards",
  // Optional kicad-cli DRC before/after when verifyRule is set.
  "set_neck_down",
  // Two kicad-cli DRC runs (find the violation, verify the exclusion key).
  "add_drc_exclusion",
] as const;

/** Loading, saving and launching: usually quick, but a big project can exceed 30 s. */
export const MEDIUM_COMMANDS = [
  "open_project",
  "open_board",
  "reload_board",
  "discard_or_reload",
  "save_project",
  "save_board",
  "create_project",
  "close_project",
  "launch_kicad_ui",
  "install_gui_driver",
  "check_freerouting",
  "get_ratsnest",
  "estimate_airwire_lengths",
  "search_symbols",
  "search_footprints",
  "list_library_footprints",
  "list_library_symbols",
  "list_symbols_in_library",
  "validate_symbol_library",
  "find_duplicate_symbols",
  "search_jlcpcb_parts",
  "download_registry_part",
  // Whole-hierarchy rewrites, catalog scans and whole-board text diffs (S4, S5, I1)
  "apply_property_map",
  "jlc_bom_report",
  "jlc_find_alternative",
  // Parts workflows: netlist export + catalog scans, EasyEDA/datasheet downloads
  "assign_lcsc",
  "suggest_divider",
  "import_lcsc_footprint",
  "import_lcsc_symbol",
  "check_3d_models",
  "datasheet_find",
  "datasheet_page",
  "assert_connectivity",
  "copy_stackup_from",
  "diff_snapshots",
  "restore_snapshot",
  // Routing workflows: a refined-grid or whole-board search, a board-wide
  // fan-out, and job_apply's board reload can each pass 30 s on a big board.
  "route_connection",
  "fanout_to_planes",
  // Copper repair: whole-board geometry scans; merge_routes loads a second board.
  "drop_plane_vias",
  "merge_close_vias",
  "merge_routes",
  "escape_audit",
  "check_decap_orientation",
  // via_in_pad: one pass over every via and SMD pad.
  "via_in_pad",
  // Per-slot clearance searches over several segments and nets.
  "tune_length",
  "job_apply",
  "job_cancel",
  // Placement: spiral searches over every courtyard, panel merges, one DRC run.
  "place_supporting_parts",
  "resolve_overlaps",
  "transform_group",
  "find_free_space",
  "panelize",
  "find_panel_tabs",
  "list_drc_exclusions",
] as const;

/**
 * Extra wall-clock granted to `autoroute` on top of the routing budget the
 * caller asked for, covering DSN export, JVM start-up per attempt, SES import
 * and the board save.
 */
export const AUTOROUTE_OVERHEAD_MS = 120_000;

/**
 * `download_jlcpcb_database` fetches a 230-400 MB catalog and converts it to
 * SQLite: 30 s at best, many minutes on a slow link (one 50 MiB volume took
 * about 8 minutes for the reporter of #454). Under the 30 s default the bridge
 * gave up and restarted the worker mid-download, which cut the files short.
 */
export const JLCPCB_DOWNLOAD_TIMEOUT_MS = 3_600_000;

/** Slack added to GUI tools that take their own `timeout` (seconds) parameters. */
export const GUI_WAIT_OVERHEAD_MS = 30_000;

/**
 * `fab_package` runs several kicad-cli exports, a netlist export, DRC and ERC
 * back to back (MCP_ISSUES F3); on a large board that is minutes.
 */
export const FAB_PACKAGE_TIMEOUT_MS = 1_800_000;

/**
 * EasyEDA requests are limited to EASYEDA_BURST per minute, and the import tools
 * now wait for a free slot instead of failing (MCP_ISSUES #39). A list of N parts
 * (or a library of footprints for attach_lcsc_models) therefore takes about one
 * minute per EASYEDA_BURST requests, plus the conversion/download time per part.
 */
export const EASYEDA_BURST = 6;
export const EASYEDA_WINDOW_MS = 60_000;
export const EASYEDA_PER_PART_MS = 15_000;
/** Parts assumed when attach_lcsc_models is given a whole .pretty folder or board. */
export const EASYEDA_DEFAULT_BATCH = 20;

/** Process start, board load and save around a `run_pcbnew_script` body. */
export const SCRIPT_OVERHEAD_MS = 60_000;

/** Default `maxSeconds` of route_connection / route_diff_pair (python/commands/astar_router.py). */
export const ASTAR_DEFAULT_MAX_SECONDS = 60;

/** Default `maxTotalSeconds` of fix_via_in_pad (python/commands/via_in_pad.py). */
export const FIX_VIA_IN_PAD_DEFAULT_SECONDS = 540;

/** Default `maxSeconds` of route_nets (python/commands/route_nets.py). */
export const ROUTE_NETS_DEFAULT_MAX_SECONDS = 120;

type Env = Record<string, string | undefined>;

/**
 * How long the Node side waits for `command` before abandoning the request.
 *
 * `autoroute` is computed rather than fixed: its Python side takes a
 * per-attempt `timeout` (seconds, default 300) and repeats it `attempts` times
 * for best-of-N, so a flat ceiling would still cut off a caller who legitimately
 * raised either. Under-waiting here is what issue #251 reports — the Node
 * default fired at 30 s while Freerouting was still working, so the tool
 * reported failure even though a valid .ses had been written.
 *
 * The GUI tools that already take a `timeout` (and `runTimeout`) in seconds get
 * the same treatment: the per-call parameter extends the bridge timeout, so
 * `kicad_run_drc` (15 s + 60 s by default) is no longer cut off at 30 s.
 */
export function computeCommandTimeout(
  command: string,
  params?: unknown,
  env: Env = process.env,
): number {
  const override = parseToolTimeoutOverrides(env.KICAD_MCP_TOOL_TIMEOUTS)[command];
  if (override !== undefined) return override;
  // KICAD_MCP_COMMAND_TIMEOUT_MS raises the floor for every command, for slow
  // machines or very large designs. It never shortens a timeout.
  const floor = toPositiveNumber(env.KICAD_MCP_COMMAND_TIMEOUT_MS) ?? 0;
  return Math.max(policyTimeout(command, params, env), floor);
}

function policyTimeout(command: string, params: unknown, env: Env): number {
  const p = (params ?? {}) as Record<string, unknown>;

  if (command === "autoroute") {
    const perAttemptSec = toPositiveNumber(p.timeout) ?? 300;
    const attempts = Math.max(1, Math.floor(toPositiveNumber(p.attempts) ?? 1));

    const budgetMs = perAttemptSec * 1000 * attempts + AUTOROUTE_OVERHEAD_MS;
    // Never drop below the blanket long-running allowance.
    return Math.max(budgetMs, LONG_COMMAND_TIMEOUT_MS);
  }

  if (command === "kicad_gui_wait_for") {
    const waitSec = toPositiveNumber(p.timeout) ?? 10;
    return Math.max(waitSec * 1000 + GUI_WAIT_OVERHEAD_MS, defaultTimeout(env));
  }

  if (command === "kicad_run_drc") {
    const dialogSec = toPositiveNumber(p.timeout) ?? 15;
    const runSec = toPositiveNumber(p.runTimeout) ?? 60;
    return Math.max((dialogSec + runSec) * 1000 + GUI_WAIT_OVERHEAD_MS, MEDIUM_COMMAND_TIMEOUT_MS);
  }

  if (command === "download_jlcpcb_database") {
    return JLCPCB_DOWNLOAD_TIMEOUT_MS;
  }

  if (command === "fab_package") {
    return FAB_PACKAGE_TIMEOUT_MS;
  }

  // attach_lcsc_models is only here (not in MEDIUM_COMMANDS): without a list it
  // may walk a whole .pretty folder, so it gets the default batch size.
  if (
    command === "import_lcsc_footprint" ||
    command === "import_lcsc_symbol" ||
    command === "attach_lcsc_models"
  ) {
    let parts = 1;
    if (Array.isArray(p.lcsc)) {
      parts = p.lcsc.length;
    } else if (command === "attach_lcsc_models") {
      if (Array.isArray(p.refs)) parts = p.refs.length;
      else if (p.lcsc && typeof p.lcsc === "object") parts = Object.keys(p.lcsc).length;
      else if (typeof p.lcsc !== "string") parts = EASYEDA_DEFAULT_BATCH;
    }
    parts = Math.max(1, parts);
    // Footprint request plus, with a model, the STEP download.
    const perPart = command === "attach_lcsc_models" || p.model3d ? 2 : 1;
    const windows = Math.ceil((parts * perPart) / EASYEDA_BURST);
    const budgetMs = windows * EASYEDA_WINDOW_MS + parts * EASYEDA_PER_PART_MS;
    return Math.max(budgetMs, MEDIUM_COMMAND_TIMEOUT_MS);
  }

  if (command === "run_pcbnew_script") {
    // The Python side kills the script at `timeout` seconds (default 60).
    const scriptSec = Math.min(toPositiveNumber(p.timeout) ?? 60, 1800);
    return Math.max(scriptSec * 1000 + SCRIPT_OVERHEAD_MS, MEDIUM_COMMAND_TIMEOUT_MS);
  }

  if (command === "kicad_execute") {
    // The Python side stops the program at `timeoutSec` (default 120, max 1800),
    // checked between statements; an operation already running finishes first.
    // Never below the long allowance, so the tool gets the `async` parameter.
    const programSec = Math.min(toPositiveNumber(p.timeoutSec) ?? 120, 1800);
    return Math.max(programSec * 1000 + SCRIPT_OVERHEAD_MS, LONG_COMMAND_TIMEOUT_MS);
  }

  if (command === "route_bus") {
    // Parallel mode searches for up to `timeBudget` seconds (default 60), then
    // may fall back to routing each member in turn, which takes about as long
    // again on a dense board.
    const budgetSec = Math.min(toPositiveNumber(p.timeBudget) ?? 60, 1800);
    return Math.max(2 * budgetSec * 1000 + SCRIPT_OVERHEAD_MS, LONG_COMMAND_TIMEOUT_MS);
  }

  // Rip-up / plane vias driven by a fresh DRC run (fromDrc without a drcReport).
  if (
    (command === "unroute" || command === "drop_plane_vias") &&
    p.fromDrc &&
    p.fromDrc !== false &&
    !p.drcReport
  ) {
    return CHECK_COMMAND_TIMEOUT_MS;
  }
  // Grid A* routers with a hard `maxSeconds` checked inside the search (Python
  // clamps it to 1500 s). The bridge waits maxSeconds plus the overhead for the
  // board snapshot, the write and the auto-save, so the worker is never left
  // running after the caller was answered with a timeout.
  if (command === "route_connection" || command === "route_diff_pair") {
    const sec = Math.min(toPositiveNumber(p.maxSeconds) ?? ASTAR_DEFAULT_MAX_SECONDS, 1500);
    return Math.max(sec * 1000 + SCRIPT_OVERHEAD_MS, MEDIUM_COMMAND_TIMEOUT_MS);
  }
  if (command === "fix_via_in_pad") {
    // One transaction per via (route searches of up to maxSeconds each), stopped by the
    // Python side after maxTotalSeconds (default 540, max 1800); then the auto-save.
    const sec = Math.min(
      toPositiveNumber(p.maxTotalSeconds) ?? FIX_VIA_IN_PAD_DEFAULT_SECONDS,
      1800,
    );
    const perVia = Math.min(toPositiveNumber(p.maxSeconds) ?? 15, 300);
    return Math.max((sec + perVia) * 1000 + SCRIPT_OVERHEAD_MS, LONG_COMMAND_TIMEOUT_MS);
  }
  if (command === "route_nets") {
    // async:true returns a jobId at once; the synchronous search stops at maxSeconds.
    const sec = Math.min(toPositiveNumber(p.maxSeconds) ?? ROUTE_NETS_DEFAULT_MAX_SECONDS, 1500);
    return Math.max(sec * 1000 + SCRIPT_OVERHEAD_MS, MEDIUM_COMMAND_TIMEOUT_MS);
  }

  // Board edits with `drcDelta` save and run a full DRC (two when the last
  // recorded run is stale), so they get the check budget.
  if (p.drcDelta === true) {
    return CHECK_COMMAND_TIMEOUT_MS;
  }
  if ((CHECK_COMMANDS as readonly string[]).includes(command)) {
    return CHECK_COMMAND_TIMEOUT_MS;
  }
  if ((LONG_RUNNING_COMMANDS as readonly string[]).includes(command)) {
    return LONG_COMMAND_TIMEOUT_MS;
  }
  if ((MEDIUM_COMMANDS as readonly string[]).includes(command)) {
    return Math.max(MEDIUM_COMMAND_TIMEOUT_MS, defaultTimeout(env));
  }

  return defaultTimeout(env);
}

/** The default timeout, raised (never lowered) by `KICAD_MCP_COMMAND_TIMEOUT_MS`. */
export function defaultTimeout(env: Env = process.env): number {
  return Math.max(
    DEFAULT_COMMAND_TIMEOUT_MS,
    toPositiveNumber(env.KICAD_MCP_COMMAND_TIMEOUT_MS) ?? 0,
  );
}

/** Grace period after a timeout before a still-busy worker is restarted. */
export function computeTimeoutGrace(env: Env = process.env): number {
  return toPositiveNumber(env.KICAD_MCP_TIMEOUT_GRACE_MS) ?? DEFAULT_TIMEOUT_GRACE_MS;
}

/**
 * Parse `KICAD_MCP_TOOL_TIMEOUTS` ("run_drc=1200000, batch_connect=900000").
 * Malformed entries are ignored rather than failing start-up.
 */
export function parseToolTimeoutOverrides(raw: string | undefined): Record<string, number> {
  const out: Record<string, number> = {};
  if (!raw) return out;
  for (const entry of raw.split(/[,;]/)) {
    const [name, value] = entry.split("=").map((s) => s?.trim());
    const ms = toPositiveNumber(value);
    if (name && ms !== undefined) out[name] = ms;
  }
  return out;
}

/** Finite, positive numbers only; anything else falls back to the default. */
function toPositiveNumber(value: unknown): number | undefined {
  const n = typeof value === "string" && value.trim() !== "" ? Number(value) : value;
  if (typeof n !== "number" || !Number.isFinite(n) || n <= 0) return undefined;
  return n;
}
