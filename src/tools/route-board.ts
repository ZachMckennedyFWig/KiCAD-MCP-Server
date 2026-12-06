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
  "normalize",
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
  "viaInPad=fix_via_in_pad {mode auto}; powerFinish=power_finish {powerPaths} (always last); " +
  "normalize=normalize_copper (debris, stubs, duplicates; opt-in, MCP_ISSUES #131). " +
  "Distinct attempts only: an attempt with the same copper or metrics as a better one is " +
  "dropped (notes say so; a warning when every attempt returned the same result). Window " +
  "stages keep each window's Freerouting log under <candidate>/windows/, save a state after " +
  "every kept window, end at the next window boundary on finishBudget or job_cancel (the best " +
  "state is kept), and skip windows another candidate reverted. A neck-down preflight warns " +
  "about net classes too wide for the pins they land on (MCP_ISSUES #84). A " +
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

  const tierGate = z
    .object({
      drc: z
        .boolean()
        .optional()
        .describe("No in-process DRC violation on the copper the tier added (default true)"),
      maxOpens: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe("Unjoined pad groups the tier's nets may keep (default 0)"),
      maxVias: z.number().min(0).optional().describe("Most vias on the tier's nets"),
      maxLength: z.number().min(0).optional().describe("Most track mm on the tier's nets"),
      boxed: z
        .boolean()
        .optional()
        .describe(
          "Fail when audit_escapes counts more boxed fine-pitch pins than before the tier (default true)",
        ),
    })
    .strict();

  server.tool(
    "route_tiers",
    "Route the board tier by tier, each gated before the next starts (wishlist Workflow speed #4; Long-running: use async). A tier = {name, nets | classes | globs (union; a net belongs to its first tier), tool (route_nets default; autoroute, route_connection, route_power_tree, route_diff_pair, route_bus, fanout_to_planes, complete_opens), params (that tool's own; nets / net filled in from the tier when the tool takes them, route_connection / route_power_tree once per net), gate, onFail}. Per tier: checkpoint, the tool, then the gate: drc (region DRC of the tier's new copper), maxOpens (unjoined pad groups of the tier's nets, KiCad connectivity; default 0), maxVias / maxLength, boxed (audit_escapes after the tier: more boxed pins than before fails). A failed tier is reverted and the run stops (onFail 'stop', default), reverted and the run goes on ('revert') or kept ('keep'). lockEach locks the copper of every passed tier so later tiers route around it. dryRun lists each tier's nets and how the tool is called. Returns {tiers:[{name, tool, nets, passed, kept, reverted?, failures?, gate:{opens, drc, vias, lengthMm, boxed:[before, after]}, added, locked?, reply, seconds}], passed, failed, stoppedAt?, message} or {jobId} with async.",
    {
      tiers: z
        .array(
          z
            .object({
              name: z.string().optional().describe("Tier name (default tier<N>)"),
              nets: z.array(z.string()).optional().describe("Exact net names"),
              classes: z.array(z.string()).optional().describe("Net classes"),
              globs: z
                .array(z.string())
                .optional()
                .describe("fnmatch patterns on net names, e.g. 'USB_*'"),
              tool: z
                .enum([
                  "route_nets",
                  "autoroute",
                  "route_connection",
                  "route_power_tree",
                  "route_diff_pair",
                  "route_bus",
                  "fanout_to_planes",
                  "complete_opens",
                ])
                .optional()
                .describe("Routing tool of the tier (default route_nets)"),
              params: z
                .record(z.string(), z.any())
                .optional()
                .describe("The tool's own params (async / notifyFile are ignored)"),
              gate: tierGate
                .optional()
                .describe("The tier's gate (defaults: drc, maxOpens 0, boxed)"),
              onFail: z
                .enum(["stop", "revert", "keep"])
                .optional()
                .describe("A failed gate: revert and stop (default), revert and go on, or keep"),
            })
            .strict(),
        )
        .min(1)
        .describe("The tiers, routed in order"),
      lockEach: z
        .boolean()
        .optional()
        .describe("Lock each passed tier's tracks and vias before the next tier (default false)"),
      maxSeconds: z
        .number()
        .positive()
        .optional()
        .describe(
          "No tier starts after this many seconds; tier tools' maxSeconds are capped to what is left (default 3600)",
        ),
      dryRun: z.boolean().optional().describe("List each tier's nets and call; route nothing"),
      async: z
        .boolean()
        .optional()
        .describe(
          "Run in a background job on a copy of the board: the reply is {jobId}; job_apply writes the finished board",
        ),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_tiers", args)),
  );
}
