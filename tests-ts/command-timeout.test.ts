import { describe, it, expect } from "vitest";
import {
  computeCommandTimeout,
  DEFAULT_COMMAND_TIMEOUT_MS,
  LONG_COMMAND_TIMEOUT_MS,
  LONG_RUNNING_COMMANDS,
  AUTOROUTE_OVERHEAD_MS,
  AUTOROUTE_GRADE_MS,
  AUTOROUTE_DEFAULT_ATTEMPTS,
  JLCPCB_DOWNLOAD_TIMEOUT_MS,
  CHECK_COMMANDS,
  CHECK_COMMAND_TIMEOUT_MS,
  MEDIUM_COMMANDS,
  MEDIUM_COMMAND_TIMEOUT_MS,
  GUI_WAIT_OVERHEAD_MS,
  SCRIPT_OVERHEAD_MS,
  DEFAULT_TIMEOUT_GRACE_MS,
  computeTimeoutGrace,
  defaultTimeout,
  parseToolTimeoutOverrides,
  RUN_PARALLEL_OVERHEAD_MS,
  DRC_RUN_BUDGET_SECONDS,
  ROUTE_NETS_APPLY_OVERHEAD_MS,
  REROUTE_DEFAULT_SECONDS,
  REROUTE_OVERHEAD_MS,
  COMPLETION_WINDOW_OVERHEAD_MS,
} from "../src/command-timeout.js";

describe("computeCommandTimeout", () => {
  it("gives the JLCPCB catalog download an hour (#454)", () => {
    // Under the 30 s default the worker was restarted mid-download.
    expect(computeCommandTimeout("download_jlcpcb_database", {})).toBe(JLCPCB_DOWNLOAD_TIMEOUT_MS);
    expect(JLCPCB_DOWNLOAD_TIMEOUT_MS).toBeGreaterThan(LONG_COMMAND_TIMEOUT_MS);
  });

  it("gives ordinary commands the short default", () => {
    expect(computeCommandTimeout("get_board_info", {})).toBe(DEFAULT_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("place_component", { x: 1 })).toBe(DEFAULT_COMMAND_TIMEOUT_MS);
  });

  it("lets KiCad finish the variant BOM export before restarting the worker", () => {
    // The CLI subprocess can take up to 120 seconds, plus startup and cleanup.
    expect(computeCommandTimeout("export_variant_bom")).toBeGreaterThan(120_000);
  });

  it("waits for add_gnd_stitching_vias' DRC verification", () => {
    // verifyWithDrc runs kicad-cli DRC with a zone refill, budgeted at 480 s on the
    // Python side; the 30 s default restarted the worker with the vias half-added.
    expect(computeCommandTimeout("add_gnd_stitching_vias", { verifyWithDrc: true })).toBe(
      LONG_COMMAND_TIMEOUT_MS,
    );
    expect(LONG_COMMAND_TIMEOUT_MS).toBeGreaterThan(480_000);
  });

  it("gives size-bound commands the blanket long allowance", () => {
    for (const command of LONG_RUNNING_COMMANDS) {
      expect(computeCommandTimeout(command, {})).toBe(LONG_COMMAND_TIMEOUT_MS);
    }
  });

  describe("autoroute (issue #251)", () => {
    it("is never left on the 30s default", () => {
      // The regression itself: autoroute was absent from the long-running list,
      // so Node abandoned the call while Freerouting was still routing and a
      // valid .ses had been written.
      const timeout = computeCommandTimeout("autoroute", {});
      expect(timeout).toBeGreaterThan(DEFAULT_COMMAND_TIMEOUT_MS);
      expect(timeout).toBeGreaterThanOrEqual(LONG_COMMAND_TIMEOUT_MS);
    });

    it("covers the caller's own per-attempt budget plus overhead", () => {
      // 900s per attempt is well past the blanket 600s ceiling.
      expect(computeCommandTimeout("autoroute", { timeout: 900 })).toBe(
        900 * 1000 + AUTOROUTE_OVERHEAD_MS,
      );
    });

    it("multiplies the budget by attempts for best-of-N", () => {
      // Python runs `attempts` sequential passes of `timeout` seconds each.
      expect(computeCommandTimeout("autoroute", { timeout: 300, attempts: 5 })).toBe(
        300 * 1000 * 5 + AUTOROUTE_OVERHEAD_MS,
      );
    });

    it("still waits at least the blanket allowance for small budgets", () => {
      expect(computeCommandTimeout("autoroute", { timeout: 10 })).toBe(LONG_COMMAND_TIMEOUT_MS);
    });

    it("falls back to the 300s default when timeout is absent or nonsense", () => {
      const expected = 300 * 1000 * 3 + AUTOROUTE_OVERHEAD_MS;
      for (const bad of [undefined, null, 0, -5, NaN, "abc", {}]) {
        expect(computeCommandTimeout("autoroute", { timeout: bad, attempts: 3 })).toBe(expected);
      }
    });

    it("accepts numeric strings, since MCP clients stringify params", () => {
      expect(computeCommandTimeout("autoroute", { timeout: "900" })).toBe(
        900 * 1000 + AUTOROUTE_OVERHEAD_MS,
      );
    });

    it("treats bad attempts values as a single attempt", () => {
      const single = computeCommandTimeout("autoroute", { timeout: 900, attempts: 1 });
      for (const bad of [undefined, 0, -3, NaN, "xyz"]) {
        expect(computeCommandTimeout("autoroute", { timeout: 900, attempts: bad })).toBe(single);
      }
    });

    it("floors fractional attempts rather than inflating the budget", () => {
      expect(computeCommandTimeout("autoroute", { timeout: 900, attempts: 2.9 })).toBe(
        computeCommandTimeout("autoroute", { timeout: 900, attempts: 2 }),
      );
    });

    it("tolerates a missing params object", () => {
      expect(computeCommandTimeout("autoroute")).toBe(LONG_COMMAND_TIMEOUT_MS);
    });

    it("follows the orchestrated job budget: default attempts, grading, repairDrc", () => {
      const base = 900 * 1000 * AUTOROUTE_DEFAULT_ATTEMPTS + AUTOROUTE_OVERHEAD_MS;
      expect(computeCommandTimeout("autoroute", { timeout: 900, importMode: "always" })).toBe(
        base + AUTOROUTE_DEFAULT_ATTEMPTS * AUTOROUTE_GRADE_MS,
      );
      expect(
        computeCommandTimeout("autoroute", {
          timeout: 900,
          attempts: 2,
          repairDrc: true,
          repairSeconds: 100,
        }),
      ).toBe(900 * 1000 * 2 + AUTOROUTE_OVERHEAD_MS + 2 * AUTOROUTE_GRADE_MS + 1_000_000);
    });

    it("returns quickly for async runs (the job has its own budget)", () => {
      expect(computeCommandTimeout("autoroute", { async: true, timeout: 7200 })).toBe(
        MEDIUM_COMMAND_TIMEOUT_MS,
      );
    });
  });
});

describe("per-tool timeouts (MCP_ISSUES #4 / #5m)", () => {
  const env = {};

  it("gives batch schematic tools the long allowance, not 30 s", () => {
    for (const command of [
      "batch_add_components",
      "batch_add_and_connect",
      "batch_connect",
      "batch_add_no_connects",
      "batch_edit_schematic_components",
    ]) {
      expect(LONG_RUNNING_COMMANDS as readonly string[]).toContain(command);
      expect(computeCommandTimeout(command, {}, env)).toBe(LONG_COMMAND_TIMEOUT_MS);
    }
  });

  it("gives DRC/ERC and zone refill the check allowance", () => {
    for (const command of CHECK_COMMANDS) {
      expect(computeCommandTimeout(command, {}, env)).toBe(CHECK_COMMAND_TIMEOUT_MS);
    }
    expect(computeCommandTimeout("run_erc", {}, env)).toBeGreaterThan(DEFAULT_COMMAND_TIMEOUT_MS);
  });

  it("covers exports and sync", () => {
    for (const command of [
      "export_gerbers",
      "export_sch_pdf",
      "export_odb",
      "sync_schematic_to_board",
    ]) {
      expect(computeCommandTimeout(command, {}, env)).toBe(LONG_COMMAND_TIMEOUT_MS);
    }
  });

  it("gives project loading/saving a medium allowance", () => {
    for (const command of MEDIUM_COMMANDS) {
      expect(computeCommandTimeout(command, {}, env)).toBe(MEDIUM_COMMAND_TIMEOUT_MS);
    }
  });

  it("keeps the tiers disjoint", () => {
    const all = [...LONG_RUNNING_COMMANDS, ...CHECK_COMMANDS, ...MEDIUM_COMMANDS];
    expect(new Set(all).size).toBe(all.length);
  });

  it("scales route_bus with its parallel-search timeBudget", () => {
    // Default 60 s search plus a sequential fallback fits the long allowance.
    expect(computeCommandTimeout("route_bus", {}, env)).toBe(LONG_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("route_bus", { timeBudget: 600 }, env)).toBe(
      2 * 600 * 1000 + SCRIPT_OVERHEAD_MS,
    );
  });

  it("gives the A* routers their maxSeconds plus overhead, never less than MEDIUM", () => {
    // Default maxSeconds 60 (route_connection / route_diff_pair) and 120 (route_nets).
    expect(computeCommandTimeout("route_connection", {}, env)).toBe(MEDIUM_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("route_connection", { maxSeconds: 300 }, env)).toBe(
      300 * 1000 + SCRIPT_OVERHEAD_MS,
    );
    expect(computeCommandTimeout("route_diff_pair", { maxSeconds: 5 }, env)).toBe(
      MEDIUM_COMMAND_TIMEOUT_MS,
    );
    // route_nets: the search, then the checks of the written copper, audit and save
    expect(computeCommandTimeout("route_nets", {}, env)).toBe(
      120 * 1000 + ROUTE_NETS_APPLY_OVERHEAD_MS,
    );
    // Python clamps maxSeconds to 1500 s, and so does the bridge.
    expect(computeCommandTimeout("route_nets", { maxSeconds: 99999 }, env)).toBe(
      1500 * 1000 + ROUTE_NETS_APPLY_OVERHEAD_MS,
    );
    // MCP_ISSUES #57: a 600 s route_nets keeps its reply (more than 600 s + 60 s)
    expect(computeCommandTimeout("route_nets", { maxSeconds: 600 }, env)).toBeGreaterThan(
      (600 + 120) * 1000,
    );
  });

  it("gives route_connection {rerouteWith: 'freerouting'} both budgets plus two DRC runs", () => {
    expect(
      computeCommandTimeout(
        "route_connection",
        { ripupRadius: 2, rerouteWith: "freerouting", maxSeconds: 60, rerouteSeconds: 900 },
        env,
      ),
    ).toBe((60 + 900) * 1000 + REROUTE_OVERHEAD_MS);
    expect(
      computeCommandTimeout(
        "route_connection",
        { ripupRadius: 2, rerouteWith: "freerouting" },
        env,
      ),
    ).toBe(
      Math.max(
        (60 + REROUTE_DEFAULT_SECONDS) * 1000 + REROUTE_OVERHEAD_MS,
        LONG_COMMAND_TIMEOUT_MS,
      ),
    );
    // without ripupRadius the option does nothing: the plain A* budget
    expect(computeCommandTimeout("route_connection", { rerouteWith: "freerouting" }, env)).toBe(
      MEDIUM_COMMAND_TIMEOUT_MS,
    );
  });

  it("gives a synchronous run_parallel its job timeouts in waves of workers", () => {
    // No jobs: still long-running (so the bridge offers notifyFile with its own async).
    expect(computeCommandTimeout("run_parallel", {}, env)).toBe(LONG_COMMAND_TIMEOUT_MS);
    // async:true only stages the copies and starts the pool.
    expect(computeCommandTimeout("run_parallel", { async: true, jobs: [{}] }, env)).toBe(
      MEDIUM_COMMAND_TIMEOUT_MS,
    );
    // 3 jobs (default 1800 s) on 3 workers: one wave.
    expect(computeCommandTimeout("run_parallel", { jobs: [{}, {}, {}] }, env)).toBe(
      1800 * 1000 + RUN_PARALLEL_OVERHEAD_MS,
    );
    // 4 jobs on 2 workers, longest first: waves of (3000, 2000) and (1000, 600).
    const jobs = [{ timeout: 600 }, { timeout: 3000 }, { timeout: 1000 }, { timeout: 2000 }];
    expect(computeCommandTimeout("run_parallel", { jobs, workers: 2 }, env)).toBe(
      (3000 + 1000) * 1000 + RUN_PARALLEL_OVERHEAD_MS,
    );
    // Python clamps a job timeout to 6 h.
    expect(computeCommandTimeout("run_parallel", { jobs: [{ timeout: 1e9 }] }, env)).toBe(
      21_600 * 1000 + RUN_PARALLEL_OVERHEAD_MS,
    );
  });

  it("gives the completion tools maxSeconds plus one window (spec 3.4/3.5)", () => {
    // complete_opens / resolve_boxed_pins: default maxSeconds 14400 + budget 900 + overhead.
    for (const cmd of ["complete_opens", "resolve_boxed_pins"]) {
      expect(computeCommandTimeout(cmd, {}, env)).toBe(
        (14_400 + 900) * 1000 + COMPLETION_WINDOW_OVERHEAD_MS,
      );
      expect(computeCommandTimeout(cmd, { maxSeconds: 600, budget: 300 }, env)).toBe(
        (600 + 300) * 1000 + COMPLETION_WINDOW_OVERHEAD_MS,
      );
      expect(computeCommandTimeout(cmd, { async: true }, env)).toBe(MEDIUM_COMMAND_TIMEOUT_MS);
      expect(computeCommandTimeout(cmd, { dryRun: true }, env)).toBe(CHECK_COMMAND_TIMEOUT_MS);
    }
    expect(computeCommandTimeout("plan_escapes", {}, env)).toBe(LONG_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("apply_escape_template", {}, env)).toBe(
      MEDIUM_COMMAND_TIMEOUT_MS,
    );
    expect(computeCommandTimeout("apply_escape_template", { reroute: true }, env)).toBe(
      900 * 1000 + COMPLETION_WINDOW_OVERHEAD_MS,
    );
    expect(computeCommandTimeout("resolve_hotspot", { orders: 2 }, env)).toBe(
      3 * CHECK_COMMAND_TIMEOUT_MS,
    );
  });

  it("waits only for route_board's staging: it always runs as a worker job", () => {
    expect(computeCommandTimeout("route_board", {}, env)).toBe(2 * MEDIUM_COMMAND_TIMEOUT_MS);
    // the routing budgets are the job's, not the bridge's
    expect(
      computeCommandTimeout("route_board", { budgetGlobal: 7200, finishBudget: 14400 }, env),
    ).toBe(2 * MEDIUM_COMMAND_TIMEOUT_MS);
    // keepAttemptBoards alone makes autoroute orchestrated (graded attempts)
    expect(computeCommandTimeout("autoroute", { keepAttemptBoards: 2, attempts: 2 }, env)).toBe(
      Math.max(
        2 * 300 * 1000 + AUTOROUTE_OVERHEAD_MS + 2 * AUTOROUTE_GRADE_MS,
        LONG_COMMAND_TIMEOUT_MS,
      ),
    );
  });

  it("gives fix_via_in_pad its total budget plus one via search (long-running, so async)", () => {
    // Default maxTotalSeconds 540 + maxSeconds 15 + overhead.
    expect(computeCommandTimeout("fix_via_in_pad", {}, env)).toBe(
      (540 + 15) * 1000 + SCRIPT_OVERHEAD_MS,
    );
    expect(
      computeCommandTimeout("fix_via_in_pad", { maxTotalSeconds: 99999, maxSeconds: 60 }, env),
    ).toBe((1800 + 60) * 1000 + SCRIPT_OVERHEAD_MS);
    expect(computeCommandTimeout("fix_via_in_pad", { maxTotalSeconds: 5 }, env)).toBe(
      LONG_COMMAND_TIMEOUT_MS,
    );
    expect(computeCommandTimeout("via_in_pad", {}, env)).toBe(MEDIUM_COMMAND_TIMEOUT_MS);
  });

  it("budgets the DRC runs of the DRC-checked finishing tools (spec 3.1, 3.2, 3.8)", () => {
    const drc = DRC_RUN_BUDGET_SECONDS * 1000;
    // nudge: no per-via route searches, three DRC runs.
    expect(computeCommandTimeout("fix_via_in_pad", { mode: "nudge" }, env)).toBe(
      Math.max(3 * drc + SCRIPT_OVERHEAD_MS, LONG_COMMAND_TIMEOUT_MS),
    );
    expect(computeCommandTimeout("fix_via_in_pad", { mode: "auto" }, env)).toBe(
      (540 + 15) * 1000 + 3 * drc + SCRIPT_OVERHEAD_MS,
    );
    // widen_tracks is always long enough for `async`; class mode: 2 + factors x rounds DRCs.
    expect(computeCommandTimeout("widen_tracks", {}, env)).toBe(LONG_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("widen_tracks", { toClassWidth: true }, env)).toBe(
      6 * drc + SCRIPT_OVERHEAD_MS,
    );
    expect(
      computeCommandTimeout("widen_tracks", { toClassWidth: true, revertOnDrc: false }, env),
    ).toBe(LONG_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("repair_slivers", {}, env)).toBe(
      (3 * DRC_RUN_BUDGET_SECONDS + 5 * 20) * 1000 + SCRIPT_OVERHEAD_MS,
    );
  });

  it("extends GUI waits by their own seconds parameters", () => {
    // kicad_run_drc waits 15 s + 60 s by default: more than the old 30 s cap.
    expect(computeCommandTimeout("kicad_run_drc", {}, env)).toBeGreaterThanOrEqual(
      (15 + 60) * 1000,
    );
    expect(computeCommandTimeout("kicad_run_drc", { timeout: 30, runTimeout: 600 }, env)).toBe(
      630 * 1000 + GUI_WAIT_OVERHEAD_MS,
    );
    expect(computeCommandTimeout("kicad_gui_wait_for", { timeout: 120 }, env)).toBe(
      120 * 1000 + GUI_WAIT_OVERHEAD_MS,
    );
    // Default 10 s wait plus overhead.
    expect(computeCommandTimeout("kicad_gui_wait_for", {}, env)).toBe(
      10 * 1000 + GUI_WAIT_OVERHEAD_MS,
    );
  });
});

describe("environment overrides", () => {
  it("KICAD_MCP_COMMAND_TIMEOUT_MS sets the default", () => {
    const env = { KICAD_MCP_COMMAND_TIMEOUT_MS: "90000" };
    expect(defaultTimeout(env)).toBe(90_000);
    expect(computeCommandTimeout("get_board_info", {}, env)).toBe(90_000);
    // Long tiers are unaffected by a smaller default ...
    expect(computeCommandTimeout("run_drc", {}, env)).toBe(CHECK_COMMAND_TIMEOUT_MS);
    // ... and the medium tier never drops below a larger default.
    expect(
      computeCommandTimeout("open_board", {}, { KICAD_MCP_COMMAND_TIMEOUT_MS: "200000" }),
    ).toBe(200_000);
  });

  it("ignores nonsense default values", () => {
    for (const bad of ["", "abc", "-5", "0"]) {
      expect(defaultTimeout({ KICAD_MCP_COMMAND_TIMEOUT_MS: bad })).toBe(
        DEFAULT_COMMAND_TIMEOUT_MS,
      );
    }
  });

  it("KICAD_MCP_TOOL_TIMEOUTS overrides individual tools, computed ones included", () => {
    const env = {
      KICAD_MCP_TOOL_TIMEOUTS: "batch_connect=1200000, autoroute=60000;bogus, x=abc",
    };
    expect(computeCommandTimeout("batch_connect", {}, env)).toBe(1_200_000);
    expect(computeCommandTimeout("autoroute", { timeout: 900 }, env)).toBe(60_000);
    expect(computeCommandTimeout("get_board_info", {}, env)).toBe(DEFAULT_COMMAND_TIMEOUT_MS);
    expect(parseToolTimeoutOverrides(env.KICAD_MCP_TOOL_TIMEOUTS)).toEqual({
      batch_connect: 1_200_000,
      autoroute: 60_000,
    });
  });

  it("KICAD_MCP_TIMEOUT_GRACE_MS sets the wedged-worker grace period", () => {
    expect(computeTimeoutGrace({})).toBe(DEFAULT_TIMEOUT_GRACE_MS);
    expect(computeTimeoutGrace({ KICAD_MCP_TIMEOUT_GRACE_MS: "1000" })).toBe(1000);
  });
});

describe("schematic batch and board-creation commands", () => {
  it("get the long allowance", () => {
    // One STM32 symbol took longer than the 30 s default to place, and a
    // batch abandoned mid-write left a .kicad_sch that no longer loaded.
    for (const cmd of [
      "batch_add_components",
      "batch_connect",
      "batch_add_and_connect",
      "batch_add_no_connects",
      "batch_edit_schematic_components",
      "create_board_from_schematic",
    ]) {
      expect(computeCommandTimeout(cmd, {}, {})).toBe(LONG_COMMAND_TIMEOUT_MS);
    }
    // ERC is a whole-design check here, with DRC: the check allowance.
    expect(computeCommandTimeout("run_erc", {}, {})).toBe(CHECK_COMMAND_TIMEOUT_MS);
  });
});

describe("KICAD_MCP_COMMAND_TIMEOUT_MS", () => {
  it("raises the floor for every command", () => {
    const env = { KICAD_MCP_COMMAND_TIMEOUT_MS: "120000" };
    expect(computeCommandTimeout("get_board_info", {}, env)).toBe(120_000);
  });

  it("never shortens a longer policy timeout", () => {
    const env = { KICAD_MCP_COMMAND_TIMEOUT_MS: "1000" };
    expect(computeCommandTimeout("get_board_info", {}, env)).toBe(DEFAULT_COMMAND_TIMEOUT_MS);
    expect(computeCommandTimeout("run_drc", {}, env)).toBe(CHECK_COMMAND_TIMEOUT_MS);
  });

  it("ignores values that are not positive numbers", () => {
    for (const bad of ["", "abc", "-5", "0"]) {
      const env = { KICAD_MCP_COMMAND_TIMEOUT_MS: bad };
      expect(computeCommandTimeout("get_board_info", {}, env)).toBe(DEFAULT_COMMAND_TIMEOUT_MS);
    }
  });
});
