/**
 * Board management tools for KiCAD MCP server
 *
 * These tools handle board setup, layer management, and board properties
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox } from "./rect-schema.js";
import { logger } from "../logger.js";
import { isBrokenWorkerReply, type WorkerControl } from "../worker-control.js";

// Command function type for KiCAD script calls
type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

/**
 * get_board_2d_view's reply from the worker, or, when the worker cannot serve it (down,
 * starting, restarting, wedged, broken), from a helper process that renders the board
 * FILE (board-view-helper.ts; MCP_ISSUES #45). `note` says when the file was used.
 */
async function boardViewResult(
  params: Record<string, unknown>,
  fromWorker: () => Promise<any>,
  worker?: WorkerControl,
): Promise<{ result: any; note?: string }> {
  let reason = worker?.unavailableReason();
  if (!reason) {
    try {
      const result = await fromWorker();
      if (!worker || !isBrokenWorkerReply(result) || result?.success !== false) {
        return { result };
      }
      reason = "the KiCad worker reported its SWIG state corrupted (it is being restarted)";
    } catch (error: any) {
      if (!worker) throw error;
      reason = `the KiCad worker failed (${error?.message ?? error})`;
    }
  }
  const pcbPath = (typeof params.pcbPath === "string" && params.pcbPath) || worker!.lastBoardPath();
  if (!pcbPath) {
    return {
      result: {
        success: false,
        message:
          `Cannot render: ${reason}, and no board file is known. Pass pcbPath to render ` +
          "a board file without the worker, or call restart_worker.",
      },
    };
  }
  const result = await worker!.renderBoardFile({ ...params, pcbPath });
  if (result && typeof result === "object") result.renderedFrom = "file";
  return {
    result,
    note:
      `Rendered from the board file on disk (${pcbPath}) by a helper process, because ` +
      `${reason}. Edits that were not saved to that file are not shown.`,
  };
}

/**
 * Register board management tools with the MCP server
 *
 * @param server MCP server instance
 * @param callKicadScript Function to call KiCAD script commands
 */
export function registerBoardTools(
  server: McpServer,
  callKicadScript: CommandFunction,
  worker?: WorkerControl,
): void {
  logger.info("Registering board management tools");

  // ------------------------------------------------------
  // Set Board Size Tool
  // ------------------------------------------------------
  server.tool(
    "set_board_size",
    "Set the PCB board dimensions (width and height) in the specified unit.",
    {
      width: z.number().describe("Board width"),
      height: z.number().describe("Board height"),
      unit: z.enum(["mm", "mil", "inch"]).optional().describe("Unit of measurement (default mm)"),
    },
    async ({ width, height, unit }) => {
      logger.debug(`Setting board size to ${width}x${height} ${unit}`);
      const result = await callKicadScript("set_board_size", {
        width,
        height,
        unit,
      });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Board Origin Tools (aux / grid origin)
  // ------------------------------------------------------
  server.tool(
    "set_board_origin",
    "Set the auxiliary (drill/place) origin and/or grid origin of a .kicad_pcb. " +
      "The aux origin is the datum used by export_drill's drillOrigin:'plot' option and " +
      "by pick-and-place / plot exports with useAuxOrigin. When the board is open in KiCad, " +
      "the board in the editor is changed (save it to write the file); otherwise the " +
      ".kicad_pcb file is edited directly.",
    {
      boardPath: z.string().describe("Path to the .kicad_pcb file"),
      type: z
        .enum(["aux", "grid", "both"])
        .optional()
        .describe("Which origin to set (default: aux)"),
      x: z.number().describe("Origin X coordinate"),
      y: z.number().describe("Origin Y coordinate"),
      unit: z.enum(["mm", "mil", "inch"]).optional().describe("Coordinate unit (default: mm)"),
    },
    async (args) => {
      const result = await callKicadScript("set_board_origin", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  server.tool(
    "get_board_origin",
    "Read back the auxiliary (drill/place) origin and grid origin of a .kicad_pcb in mm.",
    {
      boardPath: z.string().describe("Path to the .kicad_pcb file"),
    },
    async (args) => {
      const result = await callKicadScript("get_board_origin", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Add Layer Tool
  // ------------------------------------------------------
  server.tool(
    "add_layer",
    "Add a new copper or technical layer to the PCB stackup.",
    {
      name: z.string().describe("Layer name"),
      type: z.enum(["copper", "technical", "user", "signal"]).describe("Layer type"),
      position: z.enum(["top", "bottom", "inner"]).describe("Layer position"),
      number: z.number().optional().describe("Layer number (for inner layers)"),
    },
    async ({ name, type, position, number }) => {
      logger.debug(`Adding ${type} layer: ${name}`);
      const result = await callKicadScript("add_layer", {
        name,
        type,
        position,
        number,
      });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Set Active Layer Tool
  // ------------------------------------------------------
  server.tool(
    "set_active_layer",
    "Set the active layer of the PCB editor in a running KiCad (IPC backend) by name (e.g. F.Cu, B.Cu). Fails without a live KiCad: the active layer is editor state.",
    {
      layer: z.string().describe("Layer name to set as active"),
    },
    async ({ layer }) => {
      logger.debug(`Setting active layer to: ${layer}`);
      const result = await callKicadScript("set_active_layer", { layer });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Get Board Info Tool
  // ------------------------------------------------------
  server.tool(
    "get_board_info",
    "Retrieve general information about the current PCB board (dimensions, layer count, DRC status).",
    {},
    async () => {
      logger.debug("Getting board information");
      const result = await callKicadScript("get_board_info", {});

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Get Layer List Tool
  // ------------------------------------------------------
  server.tool(
    "get_layer_list",
    "Return the list of all layers defined in the current PCB board.",
    {},
    async () => {
      logger.debug("Getting layer list");
      const result = await callKicadScript("get_layer_list", {});

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  server.tool(
    "get_stackup",
    "Read the stackup from the saved board file, not the board open in memory. Returns each copper, dielectric, mask, and silk entry with its thickness in millimetres. A thickness the stackup editor has locked is returned as thicknessMm plus thicknessLocked. Layer names are the names stored on the board, so a renamed layer such as 'Top Side' is returned beside the canonical F.Cu name. If an earlier save was refused, the file can be older than the session. Pass expected to compare those rows with a recipe in the same call; thicknessToleranceMm defaults to 0.001 mm and epsilonTolerance defaults to 0.01.",
    {
      expected: z
        .array(
          z.object({
            index: z.number().int().nonnegative().optional().describe("Row index from get_stackup"),
            layer: z
              .string()
              .optional()
              .describe("Canonical name such as F.Cu, or the name stored on the board"),
            type: z
              .enum([
                "copper",
                "dielectric",
                "soldermask",
                "solderpaste",
                "silkscreen",
                "undefined",
              ])
              .optional()
              .describe("Expected row type"),
            thicknessMm: z.number().optional().describe("Expected thickness in millimetres"),
            epsilonR: z.number().optional().describe("Expected relative permittivity"),
          }),
        )
        .min(1)
        .optional()
        .describe("Rows to compare. Each row needs index or layer. Omit to only read the stackup"),
      thicknessToleranceMm: z
        .number()
        .nonnegative()
        .optional()
        .describe("Allowed thickness difference in millimetres. Default 0.001"),
      epsilonTolerance: z
        .number()
        .nonnegative()
        .optional()
        .describe("Allowed relative-permittivity difference. Default 0.01"),
    },
    async (args) => {
      logger.debug("Reading board stackup");
      const result = await callKicadScript("get_stackup", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  server.tool(
    "set_stackup_layer",
    "Set the thickness of one stackup row in the board file, and for a dielectric its material, relative permittivity, and loss tangent. Identify the row by index from get_stackup or by a layer name such as F.Cu or the name stored on the board. Only the fields you pass are changed. sublayer selects a dielectric piece and defaults to 0.",
    {
      index: z.number().int().nonnegative().optional().describe("Row index from get_stackup"),
      layer: z
        .string()
        .optional()
        .describe("Canonical name such as F.Cu, or the name stored on the board"),
      sublayer: z
        .number()
        .int()
        .nonnegative()
        .optional()
        .describe("Dielectric sublayer. Defaults to 0"),
      thicknessMm: z
        .number()
        .positive()
        .optional()
        .describe("Thickness of this sublayer in millimetres"),
      epsilonR: z
        .number()
        .positive()
        .optional()
        .describe("Relative permittivity. Dielectric rows only"),
      lossTangent: z
        .number()
        .nonnegative()
        .optional()
        .describe("Loss tangent. Dielectric rows only"),
      material: z.string().optional().describe("Material name. Dielectric rows only"),
    },
    async (args) => {
      logger.debug("Writing one stackup row");
      const result = await callKicadScript("set_stackup_layer", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Add Board Outline Tool
  // ------------------------------------------------------
  server.tool(
    "add_board_outline",
    "Draw the PCB board outline (Edge.Cuts layer) as a rectangle, rounded rectangle, circle or polygon.",
    {
      shape: z
        .enum(["rectangle", "circle", "polygon", "rounded_rectangle"])
        .describe("Shape of the outline"),
      params: z
        .object({
          // For rectangle / rounded_rectangle
          width: z.number().optional().describe("Width of rectangle"),
          height: z.number().optional().describe("Height of rectangle"),
          cornerRadius: z.number().optional().describe("Corner radius for rounded_rectangle (mm)"),
          // For circle
          radius: z.number().optional().describe("Radius of circle"),
          // For polygon
          points: z
            .array(
              z.object({
                x: z.number().describe("X coordinate"),
                y: z.number().describe("Y coordinate"),
              }),
            )
            .optional()
            .describe("Points of polygon"),
          // Position: top-left corner for rectangles/rounded_rectangle, center for circle
          x: z.number().describe("X coordinate of top-left corner for rectangles (default: 0)"),
          y: z.number().describe("Y coordinate of top-left corner for rectangles (default: 0)"),
          unit: z
            .enum(["mm", "mil", "inch"])
            .optional()
            .describe("Unit of measurement (default mm)"),
        })
        .describe("Parameters for the outline shape"),
    },
    async ({ shape, params }) => {
      logger.debug(`Adding ${shape} board outline`);
      // Pass x/y as-is to Python; outline.py treats them as top-left corner
      // and computes the center internally (center = x + width/2, y + height/2).
      const result = await callKicadScript("add_board_outline", {
        shape,
        ...params,
      });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  server.tool(
    "clear_board_outline",
    "Delete all Edge.Cuts graphics from the current PCB board.",
    {},
    async () => {
      logger.debug("Clearing board outline");
      const result = await callKicadScript("clear_board_outline", {});
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  server.tool(
    "replace_board_outline",
    "Replace the current Edge.Cuts board outline with a rectangle, rounded rectangle, circle or polygon.",
    {
      shape: z.enum(["rectangle", "circle", "polygon", "rounded_rectangle"]),
      params: z.object({
        width: z.number().optional(),
        height: z.number().optional(),
        cornerRadius: z.number().optional(),
        radius: z.number().optional(),
        points: z.array(z.object({ x: z.number(), y: z.number() })).optional(),
        x: z.number().optional(),
        y: z.number().optional(),
        centerX: z.number().optional(),
        centerY: z.number().optional(),
        unit: z.enum(["mm", "mil", "inch"]).optional(),
      }),
    },
    async ({ shape, params }) => {
      logger.debug(`Replacing board outline with ${shape}`);
      const result = await callKicadScript("replace_board_outline", { shape, ...params });
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  server.tool(
    "list_graphics",
    "List PCB graphic/drawing items such as gr_line, gr_arc, gr_rect, gr_text and dimensions.",
    {
      layer: z.string().optional().describe("Optional layer filter, e.g. Edge.Cuts or F.SilkS"),
    },
    async ({ layer }) => {
      const result = await callKicadScript("list_graphics", { layer });
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  server.tool(
    "delete_graphic",
    "Delete a PCB graphic/drawing item by UUID.",
    {
      uuid: z.string().describe("KiCad UUID of the graphic item"),
    },
    async ({ uuid }) => {
      const result = await callKicadScript("delete_graphic", { uuid });
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  server.tool(
    "update_graphic",
    "Update common properties of a PCB graphic/drawing item by UUID.",
    {
      uuid: z.string(),
      layer: z.string().optional(),
      width: z.number().optional(),
      unit: z.enum(["mm", "mil", "inch"]).optional(),
      start: z.object({ x: z.number(), y: z.number() }).optional(),
      end: z.object({ x: z.number(), y: z.number() }).optional(),
      center: z.object({ x: z.number(), y: z.number() }).optional(),
      position: z.object({ x: z.number(), y: z.number() }).optional(),
      text: z.string().optional(),
    },
    async (args) => {
      const result = await callKicadScript("update_graphic", args);
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  // ------------------------------------------------------
  // Add Mounting Hole Tool
  // ------------------------------------------------------
  server.tool(
    "add_mounting_hole",
    "Place a mounting hole (NPTH or PTH) at the specified position on the PCB.",
    {
      position: z
        .object({
          x: z.number().describe("X coordinate"),
          y: z.number().describe("Y coordinate"),
          unit: z
            .enum(["mm", "mil", "inch"])
            .optional()
            .describe("Unit of measurement (default mm)"),
        })
        .describe("Position of the mounting hole"),
      diameter: z.number().describe("Diameter of the hole"),
      padDiameter: z.number().optional().describe("Optional diameter of the pad around the hole"),
    },
    async ({ position, diameter, padDiameter }) => {
      logger.debug(`Adding mounting hole at (${position.x},${position.y}) ${position.unit}`);
      const result = await callKicadScript("add_mounting_hole", {
        position,
        diameter,
        padDiameter,
      });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  server.tool(
    "add_mounting_holes",
    "Place mounting holes at a list of positions as copies of one footprint template, each with fresh UUIDs " +
      "for the footprint and every pad/field/drawing (copies made with FOOTPRINT(template) share one UUID, so " +
      "DRC names the wrong hole). Template: footprint (a library footprint, e.g. " +
      "'MountingHole:MountingHole_3.2mm_M3_Pad_Via'), template (the reference of a footprint already on the board " +
      "to copy) or diameter (a plain NPTH/PTH hole, like add_mounting_hole). References are numbered from the " +
      "first free <refPrefix>N (default H1, H2, ...); copies carry no symbol link (board-only, never deleted by " +
      "sync_schematic_to_board). net ties plated pads to a net (e.g. GND). dryRun lists the refs and positions " +
      "without changing the board. Reply: placed [{ref, x, y, uuid}], uuidsUnique.",
    {
      positions: z
        .array(
          z.union([
            z.object({
              x: z.number(),
              y: z.number(),
              unit: z.enum(["mm", "mil", "inch"]).optional().describe("Default mm"),
            }),
            z.array(z.number()).length(2),
          ]),
        )
        .min(1)
        .describe("Hole centres: [{x, y}] or [[x, y]] (mm)"),
      footprint: z
        .string()
        .optional()
        .describe("Library footprint 'Lib:Name' to copy (e.g. MountingHole:MountingHole_3.2mm_M3)"),
      template: z
        .string()
        .optional()
        .describe("Reference of a footprint on the board to copy instead (e.g. H1)"),
      diameter: z
        .number()
        .optional()
        .describe("Plain hole drill (mm) when neither footprint nor template is given"),
      padDiameter: z.number().optional().describe("Plain hole: pad diameter (mm)"),
      plated: z.boolean().optional().describe("Plain hole: PTH instead of NPTH (default false)"),
      refPrefix: z.string().optional().describe("Reference prefix (default H)"),
      startNumber: z.number().int().optional().describe("First number to try (default 1)"),
      rotation: z.number().optional().describe("Rotation in degrees (default 0)"),
      side: z.enum(["top", "bottom"]).optional().describe("Board side (default top)"),
      net: z.string().optional().describe("Net for the plated pads (e.g. GND)"),
      locked: z.boolean().optional().describe("Lock the placed holes"),
      dryRun: z.boolean().optional().describe("List what would be placed; change nothing"),
      limit: z.number().int().optional().describe("Max holes listed in the reply"),
      detail: z.enum(["summary", "full"]).optional().describe("full: every placed hole"),
    },
    async (args: any) => {
      const result = await callKicadScript("add_mounting_holes", args);
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  // ------------------------------------------------------
  // Add Text Tool
  // ------------------------------------------------------
  server.tool(
    "add_board_text",
    "Add a text label to a PCB layer (e.g. silkscreen, fab, courtyard). Also the way to annotate or comment a component: place the text next to it, e.g. on F.Fab.",
    {
      text: z.string().describe("Text content"),
      position: z
        .object({
          x: z.number().describe("X coordinate"),
          y: z.number().describe("Y coordinate"),
          unit: z
            .enum(["mm", "mil", "inch"])
            .optional()
            .describe("Unit of measurement (default mm)"),
        })
        .describe("Position of the text"),
      layer: z.string().describe("Layer to place the text on"),
      size: z.number().describe("Text size"),
      thickness: z.number().optional().describe("Line thickness"),
      rotation: z.number().optional().describe("Rotation angle in degrees"),
      style: z.enum(["normal", "italic", "bold"]).optional().describe("Text style"),
    },
    async ({ text, position, layer, size, thickness, rotation, style }) => {
      logger.debug(`Adding text "${text}" at (${position.x},${position.y}) ${position.unit}`);
      const result = await callKicadScript("add_board_text", {
        text,
        position,
        layer,
        size,
        thickness,
        rotation,
        style,
      });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Add Zone Tool
  // ------------------------------------------------------
  server.tool(
    "add_zone",
    "Create a copper zone (pour) from an explicit polygon on one or more copper layers, with " +
      "priority, clearance, minimum width, pad connection (solid/thermal/none), thermal relief " +
      "and island removal. Outline points use `unit` (default mm); clearance, minWidth, " +
      "thermalGap and thermalSpokeWidth are mm, minIslandArea is mm². The zone is not filled " +
      "until refill_zones runs. Returns {success, message, zone: {uuid, net, layers, " +
      "pointCount, priority, clearance, minWidth, padConnection, ...}}.",
    {
      layer: z.string().optional().describe("Copper layer for the zone, e.g. 'F.Cu'"),
      layers: z
        .array(z.string())
        .optional()
        .describe(
          "Several copper layers for one zone (use instead of layer), e.g. ['F.Cu','B.Cu']",
        ),
      net: z
        .string()
        .optional()
        .describe("Net name, exactly as on the board (hierarchical nets look like '/Power/+5V')"),
      points: z
        .array(
          z.object({
            x: z.number().describe("X coordinate"),
            y: z.number().describe("Y coordinate"),
          }),
        )
        .describe("Zone outline vertices (at least 3), in `unit`"),
      unit: z
        .enum(["mm", "mil", "inch"])
        .optional()
        .describe("Unit of the outline points (default: mm)"),
      priority: z
        .number()
        .int()
        .optional()
        .describe("Zone priority; higher fills first (default 0)"),
      clearance: z.number().optional().describe("Zone clearance in mm"),
      minWidth: z.number().optional().describe("Minimum copper width in mm (default 0.25)"),
      padConnection: z
        .enum(["thermal", "solid", "none", "thermal_tht"])
        .optional()
        .describe("How pads connect: thermal relief, solid, none, or thermal for THT only"),
      thermalGap: z.number().optional().describe("Thermal relief gap in mm"),
      thermalSpokeWidth: z.number().optional().describe("Thermal relief spoke width in mm"),
      islandRemoval: z
        .enum(["always", "never", "area"])
        .optional()
        .describe("Island removal mode; 'area' removes islands smaller than minIslandArea"),
      minIslandArea: z
        .number()
        .optional()
        .describe("Minimum island area in mm² (islandRemoval 'area')"),
      fillType: z.enum(["solid", "hatched"]).optional().describe("Fill style (default solid)"),
      name: z.string().optional().describe("Optional zone name"),
    },
    async (args: any) => {
      logger.debug(`Adding zone on ${args.layers ?? args.layer} for net ${args.net}`);
      const result = await callKicadScript("add_zone", args);

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Copper-fill keepout tool
  // ------------------------------------------------------
  server.tool(
    "add_copper_keepout",
    "Add a live KiCad rule area that excludes copper zone fill on the selected enabled copper layers. " +
      "Tracks, vias, pads and footprints remain allowed. Requires an open PCB editor; save the board separately.",
    {
      boardPath: z.string().min(1).describe("Exact .kicad_pcb path open in the PCB editor"),
      name: z.string().min(1).describe("Name shown for the rule area"),
      layers: z
        .array(z.string())
        .min(1)
        .describe("Exact enabled copper layers, for example F.Cu, In1.Cu, B.Cu"),
      points: z
        .array(z.object({ x: z.number().finite(), y: z.number().finite() }))
        .min(3)
        .describe("Simple polygon vertices in millimetres, without a repeated closing vertex"),
    },
    async ({ boardPath, name, layers, points }) => {
      const result = await callKicadScript("add_copper_keepout", {
        boardPath,
        name,
        layers,
        points,
      });
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );

  // ------------------------------------------------------
  // Get Board Extents Tool
  // ------------------------------------------------------
  server.tool(
    "get_board_extents",
    "Return the bounding box (min/max X and Y) of all objects on the current PCB board.",
    {
      unit: z.enum(["mm", "mil", "inch"]).optional().describe("Unit of measurement for the result"),
    },
    async ({ unit }) => {
      logger.debug("Getting board extents");
      const result = await callKicadScript("get_board_extents", { unit });

      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Get Board 2D View Tool
  // ------------------------------------------------------
  server.tool(
    "get_board_2d_view",
    [
      "Render a 2D image of the PCB using kicad-cli. Returns PNG, JPG, or SVG.",
      'Use layers to filter — e.g. ["F.Cu","B.Cu","Edge.Cuts"] for copper + outline only.',
      "Use responseMode to choose delivery:",
      '  "inline" (default) — PNG/JPG rendered as an image visible to Claude; SVG returned as text.',
      '  "file" — image written next to the .kicad_pcb as <board>_2d_view.<ext>; filePath is returned.',
      "Use file mode for large boards to avoid MCP message-size limits.",
      "Inline images are kept small by default: longer side capped at maxPx (1200), PNG quantised to 64 colours;",
      "fullResolution:true restores full-size, full-colour output.",
      "Zoom and highlight: region, scale, highlightNets, showRatsnest or showDrcMarkers switch to a native renderer",
      "(png/jpg) that draws the board from pcbnew geometry, in memory (unsaved edits included) or from pcbPath.",
      "It crops to region {x0,y0,x1,y1} (mm, KiCad board coordinates), draws highlightNets in colour with everything",
      "else grey, labels a mm grid, and returns a view legend: pixel (0,0) = (x0,y0), px = (x-x0)*pxPerMm,",
      "plus highlight colours, ratsnest gap lines and DRC markers in view.",
      "When the KiCad worker is down, restarting, wedged or broken, the board FILE (pcbPath, else",
      "the board the worker last held) is rendered by a short-lived helper process instead, and",
      "the reply says so (unsaved in-memory edits are then not shown).",
    ].join(" "),
    {
      pcbPath: z
        .string()
        .optional()
        .describe(
          "Absolute path to the .kicad_pcb file. Falls back to the currently loaded board if omitted.",
        ),
      layers: z
        .array(z.string())
        .optional()
        .describe('Layer names to include, e.g. ["F.Cu","B.Cu","Edge.Cuts"]. Omit for all layers.'),
      width: z
        .number()
        .optional()
        .describe(
          "Output image width in pixels (default: maxPx, i.e. 1200; 1600 with fullResolution)",
        ),
      height: z
        .number()
        .optional()
        .describe("Output image height in pixels (default: 3/4 of the default width)"),
      format: z
        .enum(["png", "jpg", "svg"])
        .optional()
        .describe("Output format (default: png). jpg is usually smallest for zone-filled boards"),
      maxPx: z
        .number()
        .int()
        .min(64)
        .max(8192)
        .optional()
        .describe(
          "Cap on the image's longer side in pixels (default 1200); width/height/scale are reduced to fit. Use region to zoom instead of raising it",
        ),
      colors: z
        .number()
        .int()
        .min(0)
        .max(256)
        .optional()
        .describe(
          "PNG palette size (default 64; 0 = full colour). Shrinks inline PNGs several times",
        ),
      jpegQuality: z
        .number()
        .int()
        .min(10)
        .max(100)
        .optional()
        .describe("JPEG quality (default 80)"),
      fullResolution: z
        .boolean()
        .optional()
        .describe(
          "Old behaviour: 1600x1200 default, no maxPx cap, no PNG quantisation, JPEG quality 90",
        ),
      responseMode: z
        .enum(["inline", "file"])
        .optional()
        .describe(
          '"inline" (default): image returned directly; "file": written to disk, filePath returned',
        ),
      region: rectBox
        .optional()
        .describe("Crop window in mm (KiCad board coordinates). Default: board outline + 1 mm"),
      scale: z
        .number()
        .positive()
        .optional()
        .describe("Pixels per mm (e.g. 40 for a 0.4 mm-pitch QFN). Default: fit width x height"),
      highlightNets: z
        .array(z.string())
        .optional()
        .describe("Nets drawn in bright colours on top; everything else is greyed"),
      showRatsnest: z
        .union([z.boolean(), z.array(z.string())])
        .optional()
        .describe(
          "Draw the gaps between islands (unrouted connections) for highlightNets (true) or the listed nets",
        ),
      showDrcMarkers: z
        .boolean()
        .optional()
        .describe("Mark violations from the last run_drc report (<board>_drc_violations.json)"),
      grid: z.boolean().optional().describe("Label a mm grid on region renders (default true)"),
    },
    async ({
      pcbPath,
      layers,
      width,
      height,
      format,
      responseMode,
      region,
      scale,
      highlightNets,
      showRatsnest,
      showDrcMarkers,
      grid,
      maxPx,
      colors,
      jpegQuality,
      fullResolution,
    }) => {
      logger.debug("Getting 2D board view");
      const params = {
        pcbPath,
        layers,
        width,
        height,
        format,
        responseMode,
        region,
        scale,
        highlightNets,
        showRatsnest,
        showDrcMarkers,
        grid,
        maxPx,
        colors,
        jpegQuality,
        fullResolution,
      };
      const { result, note } = await boardViewResult(
        params,
        () =>
          callKicadScript("get_board_2d_view", {
            pcbPath,
            layers,
            width,
            height,
            format,
            responseMode,
            region,
            scale,
            highlightNets,
            showRatsnest,
            showDrcMarkers,
            grid,
            maxPx,
            colors,
            jpegQuality,
            fullResolution,
          }),
        worker,
      );
      const noteContent = note ? [{ type: "text" as const, text: note }] : [];
      // Native (region/highlight) renders carry a legend: pixel mapping,
      // highlight colours, ratsnest gaps, DRC markers.
      const legend =
        result.success && result.view
          ? [
              {
                type: "text" as const,
                text: JSON.stringify({ view: result.view, warnings: result.warnings }),
              },
            ]
          : [];

      if (result.success) {
        // file mode — just return the path as text
        if (responseMode === "file" || result.filePath) {
          return {
            content: [
              { type: "text" as const, text: result.message || result.filePath },
              ...legend,
              ...noteContent,
            ],
          };
        }
        // inline svg (or fallback svg) — return as text, prepend any notice
        if (result.format === "svg") {
          const parts: { type: "text"; text: string }[] = [];
          if (result.message) parts.push({ type: "text" as const, text: result.message });
          parts.push({
            type: "text" as const,
            text: Buffer.from(result.imageData, "base64").toString("utf-8"),
          });
          return { content: [...parts, ...noteContent] };
        }
        // inline png/jpg — return as renderable image
        return {
          content: [
            {
              type: "image" as const,
              data: result.imageData,
              mimeType: result.format === "jpg" ? "image/jpeg" : "image/png",
            },
            ...legend,
            ...(result.message && !result.view
              ? [{ type: "text" as const, text: String(result.message) }]
              : []),
            ...noteContent,
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to get board view: ${result.message || result.errorDetails || "Unknown error"}`,
          },
          ...noteContent,
        ],
        isError: true,
      };
    },
  );

  logger.info("Board management tools registered");

  // Import SVG logo onto PCB layer (silkscreen)
  server.tool(
    "import_svg_logo",
    "Imports an SVG file as filled graphic polygons onto a KiCAD PCB layer (default F.SilkS / front silkscreen). Curves are linearised automatically. Ideal for placing a company or project logo on the board.",
    {
      pcbPath: z.string().describe("Path to the .kicad_pcb file"),
      svgPath: z.string().describe("Path to the SVG logo file"),
      x: z.number().describe("X position of the logo top-left corner in mm"),
      y: z.number().describe("Y position of the logo top-left corner in mm"),
      width: z
        .number()
        .describe("Target width of the logo in mm (height is scaled to preserve aspect ratio)"),
      layer: z
        .string()
        .optional()
        .describe("PCB layer name, e.g. F.SilkS or B.SilkS (default: F.SilkS)"),
      strokeWidth: z
        .number()
        .optional()
        .describe("Outline stroke width in mm (0 = no outline, default 0)"),
      filled: z.boolean().optional().describe("Fill polygons with solid colour (default true)"),
    },
    async (args: {
      pcbPath: string;
      svgPath: string;
      x: number;
      y: number;
      width: number;
      layer?: string;
      strokeWidth?: number;
      filled?: boolean;
    }) => {
      const result = await callKicadScript("import_svg_logo", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: [
                result.message,
                `Polygons: ${result.polygon_count}`,
                `Size: ${result.logo_width_mm?.toFixed(2)} × ${result.logo_height_mm?.toFixed(2)} mm`,
                `Layer: ${result.layer}`,
              ].join("\n"),
            },
          ],
        };
      } else {
        return {
          content: [
            { type: "text", text: `SVG import failed: ${result.message || "Unknown error"}` },
          ],
        };
      }
    },
  );
}
