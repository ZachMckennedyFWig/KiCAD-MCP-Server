/**
 * route_board: global routing plus keep-if-better finishing as one background job
 * (MCP_UPGRADE_SPEC 3.6 and section 1; lab tools/finish_chain.sh, p4_audit.py).
 *
 * Python side: python/commands/route_board.py. Stage B runs autoroute (best-of-N, graded
 * attempts, keepAttemptBoards); Stage C finishes the finishTopK best attempts side by side on
 * the worker pool, one stage at a time (checkpoint, run, measure, keep or revert), and the
 * better finished board is written by job_apply.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

export const ROUTE_BOARD_STAGES = [
  "slivers",
  "targeted",
  "cableNets",
  "completeOpens",
  "corridors",
  "boxedPins",
  "widen",
  "viaInPad",
  "powerFinish",
] as const;

export const ROUTE_BOARD_DESCRIPTION =
  "Route the whole board as one background job (Long-running; always async): Stage B = autoroute " +
  "(attempts real Freerouting runs side by side, budgetGlobal s each, graded by real opens -> " +
  "DRC -> under-width), then Stage C = finish the finishTopK best attempts in parallel (worker " +
  "pool, one process per candidate) through the finish stages in order, each one checkpoint -> " +
  "run -> measure (KiCad DRC, zones refilled) -> keep or revert (completion stages need fewer " +
  "real opens, quality stages no more opens or DRC errors), and keep the better candidate (real " +
  "opens, DRC, under-width, vias). Stages: slivers=repair_slivers; targeted=plan_escapes " +
  "{onlyBare} when available, route_connection per open net (keepIf), route_nets on the rest, " +
  "cable nets excluded; cableNets=the same A* on each board's piece of a cable net; " +
  "completeOpens=complete_opens {rounds 2, corridor}; corridors=corridor windows for long opens " +
  "(covered by completeOpens' corridor option, else complete_opens {corridor}); boxedPins=" +
  "resolve_boxed_pins {sourceBoard: templateSource}; widen=widen_tracks {toClassWidth}; " +
  "viaInPad=fix_via_in_pad {mode auto}; powerFinish=power_finish {powerPaths} (always last). A " +
  "stage whose tool this build lacks is skipped with a note; a stage that errors is reverted " +
  "and logged. One JSONL line per stage {stage, before, after, kept, reason, seconds} goes to " +
  "logFile (default <board>.route_board.jsonl); keepStates saves the board after each kept " +
  "stage under <workDir>/states. skipGlobal finishes the current routing instead. job_status " +
  "shows the stage of each candidate; job_cancel stops between stages and keeps the best so " +
  "far; job_apply writes the best finished board (snapshot first; refused if the board changed " +
  "since the start unless importAnyway). dryRun returns the plan. Result: {message, final:" +
  "{realOpens, drcErrorCount, drcErrors, vias, trackMm, underWidthMm, viaInPad, underWidth, " +
  "trackPerLayer, hotLoops, currentFlags}, stages:[{stage, kept, opens:[before, after], drc, " +
  "...}], candidates:[...], global:{attempts}, workDir, logFile, states}.";

export function registerRouteBoardTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "route_board",
    ROUTE_BOARD_DESCRIPTION,
    {
      budgetGlobal: z
        .number()
        .positive()
        .optional()
        .describe(
          "Freerouting time per global attempt, seconds (attempts run side by side; default 7200)",
        ),
      attempts: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Global Freerouting attempts (default 4)"),
      signalLayers: z
        .union([z.literal("auto"), z.array(z.string())])
        .optional()
        .describe(
          "'auto' (default: copper layers without a board-wide pour) or the layers tracks may " +
            "use; also the A* stages' layersAllowed when given",
        ),
      finish: z
        .array(z.enum(ROUTE_BOARD_STAGES))
        .optional()
        .describe(
          "Finish stages in order (default slivers, targeted, cableNets, completeOpens, " +
            "corridors, boxedPins, slivers, widen, viaInPad, powerFinish); powerFinish is moved last",
        ),
      powerPaths: z
        .union([z.string(), z.array(z.record(z.string(), z.any()))])
        .optional()
        .describe(
          "powerFinish current paths: a power_paths.yaml path (relative to the board) or a list " +
            "of {net, from, to, amps}; default: inferred per board",
        ),
      templateSource: z
        .string()
        .optional()
        .describe(
          "boxedPins: a routed .kicad_pcb whose escapes are copied where the pinout matches",
        ),
      finishTopK: z
        .number()
        .int()
        .positive()
        .optional()
        .describe(
          "Finish this many of the best global attempts in parallel, keep the better (default 2)",
        ),
      skipGlobal: z
        .boolean()
        .optional()
        .describe("Skip Stage B: finish the board's current routing (one candidate)"),
      stages: z
        .record(z.string(), z.record(z.string(), z.any()))
        .optional()
        .describe(
          "Per-stage parameter overrides merged into the stage's tool call, e.g. {completeOpens: " +
            "{budget: 600}, widen: {retryFactors: [1, 0.75]}}; targeted/cableNets take {routeConnection, " +
            "routeNets (false: off), planEscapes (false: off), tries, budget}; 'global' adds autoroute " +
            "parameters (routerSettings, parallelAttempts, ...)",
        ),
      keepStates: z
        .boolean()
        .optional()
        .describe("Save the board after each kept stage under <workDir>/states (default true)"),
      logFile: z
        .string()
        .optional()
        .describe("Stage log (JSONL, appended; default <board>.route_board.jsonl)"),
      workDir: z
        .string()
        .optional()
        .describe("Folder for the run (default <board folder>/route_board/<board>_<time>)"),
      finishBudget: z
        .number()
        .positive()
        .optional()
        .describe(
          "Finishing time per candidate, seconds: no stage starts after it (default 14400)",
        ),
      hotNets: z
        .array(z.string())
        .optional()
        .describe(
          "Nets (globs) whose copper the final audit reports (mm, vias, mean/min width); " +
            "default: switch-node and bootstrap nets in a power class",
        ),
      dryRun: z.boolean().optional().describe("Return the plan (stages, tools, availability) only"),
      async: z
        .boolean()
        .optional()
        .describe("route_board always runs as a background job; the reply is {jobId}"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_board", args)),
  );
}
