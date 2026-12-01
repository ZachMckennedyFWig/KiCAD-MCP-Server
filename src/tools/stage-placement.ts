/**
 * Stage A placement tools of the routability methodology (MCP upgrade spec 4.1/4.2,
 * routability lab E9/E3/E2b): power-stage placement by optimisation, planar pin swaps
 * written back to the schematic, and an IC rotation check by wrap travel.
 * Python side: python/commands/stage_placement.py (+ power_stage_model.py,
 * pin_swap_model.py, pin_swap_schematic.py, fanout_geom.py).
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox, RECT_SPELLINGS } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

const point = z.object({ x: z.number(), y: z.number() }).describe("Point in mm");

const summaryParams = {
  limit: z.number().optional().describe("Items per list in the reply (default 10)"),
  detail: z
    .enum(["summary", "items", "full"])
    .optional()
    .describe("items/full: also net roles and weights (place_power_stage); full: every row"),
};

const planeNets = z
  .array(z.string())
  .optional()
  .describe(
    "Nets that drop a via to a plane instead of routing (default: ground nets plus nets with a zone on an inner layer)",
  );

export function registerStagePlacementTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "place_power_stage",
    "Place a switching converter's parts (inductor, input/output/bootstrap/REGN caps, FB parts) around its IC by optimisation (spec 4.1, lab E9: crossings 6 -> 0, routed switch node 9.9 mm/2 vias -> 4.8 mm/0 vias). Simulated annealing over the movable parts' positions and rotations, minimising: per-net minimum spanning trees over IC pins and stage pads weighted by current (default by net role: SW 6, PMID or the hot input 5, SYS/VOUT 3, BOOT/REGN 2, from pin names, else net names; weights overrides), + crossings x 6 (also against the IC's other pins' connections), + each cap's GND return to the IC ground, + hot-loop area (buck: input cap -> IC -> GND; boost: output cap; charger: PMID cap), + via room beside the caps' GND pads, + datasheet rules as soft terms (inductor edge to edge with the SW pins on their side, power caps inside the loop, bootstrap cap beside BOOT/SW, FB/compensation on the quiet side, no part in front of another pin's escape), + a small displacement term. Hard constraint: courtyards (+clearanceMm) clear every other courtyard and footprint keep-out on that side, inside region and the board outline. refs default: passives on the IC's switching/power/bootstrap/regulator/feedback nets that the IC owns (support parts of other ICs are left alone). Deterministic for a seed (unless stopped by maxSeconds). Reply: before/after terms (crossings, weightedLength, hotLoopAreaMm2, rules), moves, remaining courtyard overlaps; nothing moves unless the cost improves. Moving parts on a routed board leaves track ends (danglingTrackEnds). async:true runs it as a job (job_status, then job_apply moves the parts).",
    {
      ic: z.string().describe("Reference of the converter / charger IC, e.g. U101"),
      refs: z
        .union([z.literal("auto"), z.array(z.string())])
        .optional()
        .describe("'auto' (default) or the parts to move (wildcards allowed)"),
      topology: z
        .enum(["boost", "buck", "charger", "auto"])
        .optional()
        .describe(
          "Selects the hot loop and the role weights (default auto: charger with a PMID or SYS+BAT pin, boost when the inductor's other net is the IC's input, else buck)",
        ),
      weights: z
        .record(z.string(), z.number())
        .optional()
        .describe(
          "Weight per net name (e.g. {CHG_SW: 6}), or per role (sw, boot, pmid, regn, fb, vin, vout, sys, bat, other) to change a role's default",
        ),
      termWeights: z
        .object({
          crossings: z.number().optional(),
          gndReturn: z.number().optional(),
          displacement: z.number().optional(),
          loopArea: z.number().optional(),
          viaRoom: z.number().optional(),
          rules: z.number().optional(),
        })
        .optional()
        .describe(
          "Objective term multipliers (defaults crossings 6, gndReturn 1, displacement 0.05, loopArea 1 per mm2, viaRoom 3 per GND pad without via room, rules 1); 0 switches a term off",
        ),
      region: z
        .union([rectBox, z.array(point)])
        .optional()
        .describe(
          `Search area: box ${RECT_SPELLINGS} or polygon (its bbox) in mm (default: the IC and the parts' courtyards + marginMm)`,
        ),
      marginMm: z.number().optional().describe("Margin of the default region in mm (default 2)"),
      radiusMm: z
        .number()
        .optional()
        .describe("With refs 'auto': only parts within this distance of their IC pin (default 12)"),
      includeLocked: z
        .boolean()
        .optional()
        .describe("Move locked parts named in refs (default false: they are skipped)"),
      rotations: z
        .array(z.number())
        .optional()
        .describe("Rotations to try in degrees (default: the current one and its 90-degree turns)"),
      clearanceMm: z
        .number()
        .optional()
        .describe("Courtyard-to-courtyard gap in mm (default 0.15)"),
      gridMm: z.number().optional().describe("Position grid in mm (default 0.05)"),
      planeNets,
      iterations: z
        .number()
        .optional()
        .describe("Annealing iterations per restart (default 20000)"),
      restarts: z.number().optional().describe("Restarts from the current placement (default 3)"),
      seed: z
        .number()
        .optional()
        .describe("Random seed (default 1); the same seed gives the same result"),
      maxSeconds: z
        .number()
        .optional()
        .describe("Time budget in seconds (default 60, max 1800); the search stops there"),
      useSchematic: z
        .boolean()
        .optional()
        .describe(
          "Read pin names/types from the project's schematic when the pads lack them (default true)",
        ),
      async: z
        .boolean()
        .optional()
        .describe("Run as a background job: reply {jobId} at once; job_apply moves the parts"),
      dryRun: z.boolean().optional().describe("Plan only; move nothing"),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("place_power_stage", args)),
  );

  server.tool(
    "plan_pin_swaps",
    "Planar remap of swappable IC pins (spec 4.2, lab E3: U901 LED bus opens 8.2 -> 4.2): an LED driver's CS/SW outputs, a GPIO bank or connector pins whose order firmware can absorb. For each group, the nets now on its pins are re-assigned to the pins by a Hungarian assignment on geodesic distance: from each pin's escape point (out along the pad, past the IC courtyard) to the nearest pad of each net, on a grid around obstacles (courtyards on the IC's side, the IC itself, footprint keep-outs, off-board). Reply: assignment (pins that change net), crossings before/after (within the groups and against the IC's other pins, straight escape-to-load lines), geodesic length before/after. Write-back needs apply:true: writeBack 'schematic' (default) swaps the net labels on the IC's pins in the schematic (each pin's own label, on the pin or at the end of its stub, renamed; positions untouched), checks the result through KiCad's netlist (kicad-cli), and with syncBoard:true updates the board from the schematic. Pins wired straight to another part or sharing a label are reported and nothing is written. firmwareMap writes the logical index -> physical pin map (C header .h, .json or .csv; e.g. led_map.h). A pin swap invalidates escape templates taken from boards with the old pinout.",
    {
      ref: z.string().describe("Reference of the IC, e.g. U901"),
      groups: z
        .array(
          z.object({
            pins: z
              .array(z.string())
              .optional()
              .describe("Pin numbers that may swap nets among themselves"),
            netPrefix: z
              .string()
              .optional()
              .describe(
                "Without pins: every pin whose net name starts with this (e.g. LED_CS); also the group's name in the firmware map",
              ),
          }),
        )
        .describe("Swap groups; nets move only within their group"),
      writeBack: z
        .enum(["schematic", "none"])
        .optional()
        .describe("Where apply:true writes the swap (default schematic)"),
      apply: z
        .boolean()
        .optional()
        .describe("Write the schematic and the firmware map (default false: plan only)"),
      syncBoard: z
        .boolean()
        .optional()
        .describe(
          "After the schematic write-back, update the board from the schematic (sync_schematic_to_board)",
        ),
      verify: z
        .boolean()
        .optional()
        .describe("Check the written schematic through KiCad's netlist (default true)"),
      firmwareMap: z
        .object({
          path: z
            .string()
            .describe("Output file (relative paths: next to the board), e.g. led_map.h"),
          format: z
            .enum(["c_header", "json", "csv"])
            .optional()
            .describe("Default from the extension: .json, .csv, else a C header"),
        })
        .optional()
        .describe("Emit the logical index -> physical pin map for firmware"),
      schematicPath: z
        .string()
        .optional()
        .describe("Root schematic (default: the board's sibling .kicad_sch)"),
      gridMm: z
        .number()
        .optional()
        .describe("Geodesic grid in mm (default 0.5; coarsened on big boards)"),
      marginMm: z
        .number()
        .optional()
        .describe("Grid margin around the IC and its loads in mm (default 5)"),
      planeNets,
      useSchematic: z
        .boolean()
        .optional()
        .describe(
          "Read pin names from the project's schematic when the pads lack them (default true)",
        ),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("plan_pin_swaps", args)),
  );

  server.tool(
    "suggest_orientation",
    "Read-only: score an IC's rotations by wrap travel (spec 4.2 / methodology A4, lab E2b): for each used signal pin, how far beyond 45 degrees the direction to its nearest load turns away from the pin's escape direction, in quarter turns, summed; plus fan-out crossings and Manhattan length. Recommends keeping the current rotation unless another one saves clearly more wrap travel (>= marginQuarterTurns and >= 15 %). Wrap travel predicted the routed order of U901's four rotations; the LDS escape-feasibility score is deliberately not used (it picked the wrong rotation). The IC's own support parts (group) rotate with it, so loads on them are ignored. Per rotation: wrapTravel, crossings, lengthMm, courtyardConflicts; applyWith holds ready transform_group params when a turn is recommended.",
    {
      ref: z.string().describe("Reference of the IC, e.g. U901"),
      rotations: z
        .array(z.number())
        .optional()
        .describe(
          "Absolute rotations to score in degrees (default: the current one and its 90-degree turns)",
        ),
      group: z
        .array(z.string())
        .optional()
        .describe(
          "Parts that rotate with the IC (default: the support parts it owns within 3 mm of its courtyard; [] for none)",
        ),
      marginQuarterTurns: z
        .number()
        .optional()
        .describe("Wrap travel another rotation must save before it is recommended (default 1)"),
      planeNets,
      useSchematic: z
        .boolean()
        .optional()
        .describe(
          "Read pin names/types from the project's schematic when the pads lack them (default true)",
        ),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("suggest_orientation", args)),
  );
}
