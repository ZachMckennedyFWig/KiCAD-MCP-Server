/**
 * Placement tools (BC_Player wishlist #5, #8 and the Placement / Verification sections):
 * group transforms that carry their copper, supporting-part placement around an IC,
 * overlap resolution, a support-part proximity audit, a free-space query, connector
 * orientation, mechanical checks, justified DRC exclusions, a mixed-design panel builder,
 * a panel tab finder, a per-pin decap coverage audit and a region restore from a reference
 * board copy (python/commands/restore_region.py). Python side: python/commands/placement.py,
 * python/commands/drc_exclusions.py and python/commands/panelize.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox, RECT_SPELLINGS } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

const point = z.object({ x: z.number(), y: z.number() }).describe("Point in mm");

const polygonOrBox = z
  .union([rectBox, z.array(point)])
  .describe(`Box ${RECT_SPELLINGS} or polygon [{x,y},...] in mm`);

const refsParam = z
  .array(z.string())
  .describe("Footprint references; fnmatch wildcards allowed (e.g. C1*)");

const summaryParams = {
  limit: z.number().optional().describe("Items per list in the reply (default 10)"),
  detail: z.enum(["summary", "full"]).optional().describe("full: every item of every list"),
};

const supportParams = {
  maxDecapDistanceMm: z
    .number()
    .optional()
    .describe(
      "Largest allowed pad-to-pin distance for decoupling and flying (charge-pump) caps in mm (default 4)",
    ),
  maxSupportDistanceMm: z
    .number()
    .optional()
    .describe(
      "Limit for other support parts on an IC-only net, in mm (default 2 x maxDecapDistanceMm)",
    ),
  kinds: z
    .array(z.enum(["decoupling", "flying", "local"]))
    .optional()
    .describe(
      "decoupling: cap from GND to an IC net; flying: cap between two nets of one IC (charge pump, bootstrap); local: R/L/C on a net that only reaches the part and one IC (series/strap resistors; default decoupling + flying)",
    ),
  icPrefixes: z.array(z.string()).optional().describe("Reference prefixes of ICs (default U, IC)"),
  supportPrefixes: z
    .array(z.string())
    .optional()
    .describe("Reference prefixes of support parts (default C, R, L, FB)"),
  groundNets: z
    .array(z.string())
    .optional()
    .describe("Extra ground net names (GND/AGND/VSS... are recognised already)"),
  respectCurrentOwner: z
    .boolean()
    .optional()
    .describe(
      "Which IC a cap on a rail shared by several ICs serves: true (default) = the IC nearest the cap now (within ownerRadiusMm), as the designer placed it; false = by schematic numbering only (same sheet, same 1xx block, closest number: C125 -> U104). Either way a cap already within the limit of an IC's supply pin is that IC's",
    ),
  ownerByNumbering: z
    .boolean()
    .optional()
    .describe(
      "Let unambiguous schematic numbering decide which IC a shared-rail decap serves, before position (default true): per net and sheet instance, the one IC numbered in the cap's 1xx block, or the caps numbered in clear runs matched to the ICs in order (+VA C528 C529 | C534 C535 -> U504, U505). It may take a cap from the IC it sits at only when no other cap of its run is in place there. false = position first, as before",
    ),
  ownerRadiusMm: z
    .number()
    .optional()
    .describe(
      "With respectCurrentOwner: the nearest IC owns a shared-rail cap only within this distance (default 3 x the limit); farther caps go by schematic numbering",
    ),
  useSchematic: z
    .boolean()
    .optional()
    .describe(
      "Read pin types (power_in) and names from the project's schematic when the board pads do not carry them (default true)",
    ),
};

const tabParams = {
  tabWidthMm: z.number().optional().describe("Tab width along the seam in mm (default 4)"),
  holeDiameterMm: z.number().optional().describe("Mouse-bite hole diameter in mm (default 0.5)"),
  holePitchMm: z.number().optional().describe("Mouse-bite hole pitch in mm (default 0.8)"),
  holeOffsetMm: z
    .number()
    .optional()
    .describe(
      "Hole centres' distance from the board edge into the gap in mm (default 0.1; negative = into the board)",
    ),
  courtyardClearanceMm: z
    .number()
    .optional()
    .describe("Courtyards must stay this far from a tab, in mm (default 0.5)"),
  copperClearanceMm: z
    .number()
    .optional()
    .describe(
      "Copper must stay this far beyond the mouse-bite holes (hole diameter + this, into the board), in mm (default 0.5)",
    ),
  tabsPerSeam: z
    .number()
    .optional()
    .describe("Tabs wanted per seam (default max(2, length/50 mm))"),
  tabSpacingMm: z.number().optional().describe("One tab per this many mm of seam (default 50)"),
};

const boardPlacement = z.object({
  path: z.string().optional().describe("A .kicad_pcb file (or outline, in split mode)"),
  outline: z
    .union([z.number().int(), z.string()])
    .optional()
    .describe("Split mode: the piece of split.source to place (index from 1, or its name)"),
  x: z
    .number()
    .optional()
    .describe(
      "Panel X (mm) of the rotated board's bbox top-left corner (default: board 1 stays put, later boards stack below)",
    ),
  y: z.number().optional().describe("Panel Y (mm) of the rotated board's bbox top-left corner"),
  rotation: z
    .number()
    .optional()
    .describe("Rotation in degrees (CCW on screen) about the board's bbox centre"),
  netPrefix: z
    .string()
    .optional()
    .describe("Prefix for this board's nets that collide with an earlier board's (default B<n>_)"),
  refPrefix: z.string().optional().describe("Prefix for this board's references (default none)"),
});

export function registerPlacementTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "transform_group",
    "Rotate and/or move a group of footprints (refs, or every footprint whose position lies in region) as one rigid body together with its copper: tracks/vias whose connected cluster touches only the group's pads are carried; track ends sitting on group pads of clusters that also reach other parts are dragged. Rotation is about 'centroid' (group courtyard bbox centre, default), 'ref:<REF>' (e.g. rotate an IC with its decaps about the IC centre) or {x,y}. Then reports what the move created: new courtyard overlaps with parts outside the group, parts now outside the board (allowOverhang rules from check_mechanical respected), copper clearance hits of the moved copper against other-net copper (net-class clearances; pads as boxes, zone fills ignored), zones to refill, and a support-proximity audit of the group. dryRun measures and puts everything back; rejectOnCollision undoes the move when anything new collides.",
    {
      refs: refsParam.optional(),
      region: polygonOrBox
        .optional()
        .describe("Instead of refs: every footprint whose origin is inside"),
      rotate: z.number().optional().describe("Degrees, positive = counter-clockwise on screen"),
      translate: z
        .object({ dx: z.number().optional(), dy: z.number().optional() })
        .optional()
        .describe("Move in mm after the rotation"),
      about: z
        .union([z.string(), point])
        .optional()
        .describe("'centroid' (default), 'ref:<REF>' or {x,y} in mm"),
      includeTracks: z
        .boolean()
        .optional()
        .describe("Carry/drag the group's copper (default true)"),
      checkClearance: z
        .boolean()
        .optional()
        .describe("Check copper clearance after (default true)"),
      clearanceMm: z
        .number()
        .optional()
        .describe("Clearance for the copper check in mm (default: the nets' net-class clearances)"),
      rejectOnCollision: z.boolean().optional().describe("Undo when anything new collides"),
      dryRun: z.boolean().optional().describe("Measure only; change nothing"),
      ...supportParams,
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("transform_group", args)),
  );

  server.tool(
    "place_supporting_parts",
    "Place passives next to the IC pin they serve (BC_Player tools/place.py + fix_support.py). For each part: find the IC net it serves (decoupling: cap from GND to an IC net; flying: cap across two nets of the IC; local: part on a net only it and the IC share), pick the IC pin on that net -- for a flying/bootstrap cap the midpoint of its two pins; for a decap a supply pin (pin type power_in from the board pads or the schematic, else a VCC/VDD/VIN/AVDD/VBAT-like pin name), not an address strap tied to the same rail; one decap per supply pin, round-robin, counting caps already in place; or the pin you pass -- then spiral-search outward from the pin for the nearest spot whose courtyard clears every other courtyard on that side, inside zone (or the board outline), trying rotations 0/90/180/270 and keeping the one whose pad lands closest to the pin. A 2-pad part is turned 180 degrees in its spot when its links to the pin and the pin's neighbour (within 1.3 mm on a fine-pitch part, exposed pads excluded) would cross (or are shorter turned), so check_decap_orientation finds none (turned180). Escape lanes (keepEscapeLanes, default true): no part sits in the 1.2 mm strip in front of a fine-pitch IC pin (pitch <= 0.65 mm) unless it carries that pin's net. Order: 100 nF-class decaps, flying caps, bulk decaps, crystals, load caps, the rest; a listed part with no rule tying it to the IC is anchored to an IC pin on a net it shares, or (kind chain, with owner) to a listed crystal / support part it shares a net with and placed after it (a crystal's load cap, an LED behind its resistor); a part with neither is listed in skipped, the others are still placed. refs: 'auto' (default) = the 2-pad support parts this IC owns that are farther than the limit. Owner of a cap on a rail shared by several ICs: the IC that unambiguous schematic numbering names (ownerByNumbering), else the IC whose supply pin it is already within the limit of (never taken away otherwise), else the nearest IC (respectCurrentOwner, default), else the closest reference number (C125 -> U104); a list of refs skips parts already within the limit of another IC unless respectCurrentOwner is false or the numbering names this IC. Parts that find no spot are listed in failed with a reason (reasonCode zoneTooSmall with both sizes, zoneOutOfReach, outsideZone/outsideBoard, courtyard, escapeLane, copper) and bestRejectedSpot, the least-bad candidate (x, y, rotation, side, blockedBy, overlapMm2 or copperItems or outsideMm); a zone that falls between grid points is searched off-grid. Moved parts leave their old copper behind (reported as danglingTrackEnds: run cleanup_dangling). Ends with a support-proximity audit of the IC (ownership as at call time).",
    {
      ic: z.string().describe("Reference of the IC, e.g. U201"),
      refs: z
        .union([z.literal("auto"), z.array(z.string())])
        .optional()
        .describe("'auto' (default) or the parts to place (wildcards allowed)"),
      pin: z
        .union([z.string(), z.number()])
        .optional()
        .describe(
          "Anchor every part to this IC pin number (e.g. '24', a TCA9555's VCC) instead of the automatic supply-pin choice; with 'auto' only parts on that pin's net are placed, and listed refs on its net are anchored even when the net is shared",
        ),
      zone: polygonOrBox
        .optional()
        .describe("Keep the parts inside this box/polygon (default: board outline)"),
      zones: z
        .array(polygonOrBox)
        .optional()
        .describe(
          "The owner's block as several boxes/polygons; each part must fit inside one of them (with zone: zone is one more)",
        ),
      keepouts: z
        .array(polygonOrBox)
        .optional()
        .describe(
          "Boxes/polygons no placed courtyard may enter (keep-outs, panel tab spans); board rule areas that forbid footprints always count",
        ),
      keepEscapeLanes: z
        .boolean()
        .optional()
        .describe(
          "Keep the strip in front of each fine-pitch IC pin free of parts that do not carry its net (default true)",
        ),
      escapeLaneMm: z.number().optional().describe("Escape lane depth in mm (default 1.2)"),
      escapeLanePitchMm: z
        .number()
        .optional()
        .describe("ICs with a pin pitch up to this get escape lanes (default 0.65 mm)"),
      side: z
        .enum(["same", "top", "bottom"])
        .optional()
        .describe("same (as the IC, default), top or bottom; parts are flipped as needed"),
      maxDistanceMm: z
        .number()
        .optional()
        .describe("Search radius around the pin in mm (default 10)"),
      clearanceMm: z.number().optional().describe("Courtyard-to-courtyard gap in mm (default 0.1)"),
      gridMm: z.number().optional().describe("Placement grid in mm (default 0.25)"),
      rotations: z
        .array(z.number())
        .optional()
        .describe("Rotations to try (default 0, 90, 180, 270)"),
      avoidCopper: z
        .boolean()
        .optional()
        .describe(
          "Reject spots where the part's pads would touch other-net tracks, vias or pads (default true; false on an unrouted board or when you will rip up)",
        ),
      copperClearanceMm: z
        .number()
        .optional()
        .describe("Pad-to-other-copper gap for avoidCopper in mm (default 0.15)"),
      onlyFar: z
        .boolean()
        .optional()
        .describe("With refs 'auto': only parts farther than the limit (default true)"),
      dryRun: z.boolean().optional().describe("Plan only; change nothing"),
      ...supportParams,
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("place_supporting_parts", args)),
  );

  server.tool(
    "resolve_overlaps",
    "Resolve courtyard overlaps (BC_Player tools/resolve_overlaps.py): for each overlapping pair on the same side, the smaller movable part (not locked, not in fixed, not a mounting hole/fiducial) moves to the nearest spot within maxMoveMm where it clears every courtyard and stays inside the board (and the region). Support parts (decaps etc.) only take spots that keep them within the proximity limit of their IC pin, if one exists. Repeats until nothing changes. Always ends with a support-proximity audit of the moved parts (an overlap resolver once pushed decaps 10-59 mm away unnoticed). Moved parts leave their old copper behind (danglingTrackEnds).",
    {
      refs: refsParam.optional().describe("Parts to resolve (default: all, or those in region)"),
      region: polygonOrBox.optional().describe("Only parts whose origin is inside"),
      stayInRegion: z
        .boolean()
        .optional()
        .describe("Moved parts must stay in region (default true)"),
      fixed: refsParam.optional().describe("Parts that must not move"),
      maxMoveMm: z.number().optional().describe("Largest move in mm (default 5)"),
      clearanceMm: z.number().optional().describe("Required courtyard gap in mm (default 0)"),
      gridMm: z.number().optional().describe("Search step in mm (default 0.25)"),
      maxPasses: z.number().optional().describe("Passes over all overlaps (default 5)"),
      avoidCopper: z
        .boolean()
        .optional()
        .describe(
          "Reject spots where the part's pads would touch other-net tracks, vias or pads (default true; false on an unrouted board or when you will rip up)",
        ),
      copperClearanceMm: z
        .number()
        .optional()
        .describe("Pad-to-other-copper gap for avoidCopper in mm (default 0.15)"),
      dryRun: z.boolean().optional().describe("Plan only; change nothing"),
      ...supportParams,
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("resolve_overlaps", args)),
  );

  server.tool(
    "check_support_proximity",
    "Audit: decoupling caps, charge-pump/bootstrap (flying) caps and other support parts that are too far from the IC pin they serve. Lists (part, IC, net, pin, distance, ownerBasis) worst first, plus counts per IC. The IC is inferred from the nets (same schematic sheet preferred); on a rail shared by several ICs the owner is the IC that unambiguous schematic numbering names (ownerByNumbering, with ownerEvidence), else the IC whose supply pin the cap is within the limit of, else the nearest IC (respectCurrentOwner), else the closest reference number. Distance is from the part's pad to the owner's nearest supply pin on the same net (power_in or VCC-like pins; for a flying cap, the worse leg). It is per cap: decap_coverage finds IC supply pins with no cap of their own. suggestedMoves names each too-far part with intendedIc, pin, net, currentDistanceMm, nearestIcNow (a cap meant for one IC sitting at another) and reason; placeSupportingParts holds ready place_supporting_parts params ({ic, refs}) per IC to apply them. Runs automatically at the end of place_supporting_parts, resolve_overlaps and transform_group.",
    {
      refs: refsParam
        .optional()
        .describe("Only these support parts, or the support parts of these ICs (default: all)"),
      ...supportParams,
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("check_support_proximity", args)),
  );

  server.tool(
    "decap_coverage",
    "Read-only audit per IC supply pin: the nearest capacitor on the same net (one pad on the net, the other on ground) and its distance, worst first (pins with no cap on their net at all first). Supply pins: pin type power_in (board pads, else the project's schematic), else a VCC/VDD/VIN/AVDD/VBAT-like pin name, else a power-like net name. capNearerTo names another IC whose supply pin is nearer that cap: an IC whose only cap sits in another IC's cluster, which check_support_proximity (per cap) does not flag. For an uncovered pin, intendedCaps and suggestedMoves name the caps meant for it (owner by schematic numbering, see check_support_proximity) that sit elsewhere, and placeSupportingParts holds ready place_supporting_parts params ({ic, refs}) per IC.",
    {
      refs: refsParam.optional().describe("Only these ICs (default: every IC)"),
      maxDecapDistanceMm: z
        .number()
        .optional()
        .describe(
          "A pin is uncovered when its nearest cap is farther than this, in mm (default 4)",
        ),
      onlyUncovered: z.boolean().optional().describe("List only the uncovered pins"),
      icPrefixes: z
        .array(z.string())
        .optional()
        .describe("Reference prefixes of ICs (default U, IC)"),
      capPrefixes: z
        .array(z.string())
        .optional()
        .describe("Reference prefixes of capacitors (default C)"),
      groundNets: z
        .array(z.string())
        .optional()
        .describe("Extra ground net names (GND/AGND/VSS... are recognised already)"),
      useSchematic: z
        .boolean()
        .optional()
        .describe(
          "Read pin types and names from the project's schematic when the pads lack them (default true)",
        ),
      respectCurrentOwner: z
        .boolean()
        .optional()
        .describe(
          "For suggestedMoves: a shared-rail cap without numbering evidence belongs to the IC nearest it now (default true)",
        ),
      ownerByNumbering: z
        .boolean()
        .optional()
        .describe(
          "Let unambiguous schematic numbering decide which IC a shared-rail decap serves, before position (default true): per net and sheet instance, the one IC numbered in the cap's 1xx block, or the caps numbered in clear runs matched to the ICs in order (+VA C528 C529 | C534 C535 -> U504, U505). It may take a cap from the IC it sits at only when no other cap of its run is in place there. false = position first, as before",
        ),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("decap_coverage", args)),
  );

  server.tool(
    "restore_region",
    "Put a region back the way a reference board copy has it, in one step (what move_components + merge_routes from a pre-resize copy did by hand): every footprint whose position in fromBoard lies inside region moves back to its position, rotation and side there (collisions reported as move_components does), then the region's copper is replaced with fromBoard's (merge_routes: UUIDs kept, nets matched by name, footprints untouched). Locked parts stay put unless includeLocked. Reports moved parts, parts already in place, merged copper counts (removed/added by kind) and track ends the moves left outside the region. dryRun reports the plan and changes nothing; if the merge fails the moves are undone.",
    {
      fromBoard: z
        .string()
        .describe("Reference .kicad_pcb (e.g. the copy saved before the resize)"),
      region: polygonOrBox.describe("Area to restore (board coordinates, mm)"),
      refs: refsParam
        .optional()
        .describe(
          "Only these footprints (wildcards allowed; default every footprint in the region)",
        ),
      moveParts: z.boolean().optional().describe("Move the footprints back (default true)"),
      mergeRouting: z
        .boolean()
        .optional()
        .describe("Replace the region's tracks/vias with fromBoard's (default true)"),
      includeLocked: z.boolean().optional().describe("Also move locked footprints (default false)"),
      checkCollisions: z
        .boolean()
        .optional()
        .describe("Report courtyard collisions of the moved parts (default true)"),
      regionMode: z
        .enum(["inside", "touching"])
        .optional()
        .describe(
          "Copper selection as in merge_routes: wholly inside (default) or touching the region",
        ),
      nets: z.array(z.string()).optional().describe("Merge only these nets (wildcards allowed)"),
      layers: z.array(z.string()).optional().describe("Merge only these copper layers"),
      kinds: z
        .array(z.enum(["track", "arc", "via"]))
        .optional()
        .describe("Merge only these item kinds"),
      includeZones: z
        .boolean()
        .optional()
        .describe("Also replace copper zones wholly inside the region (default false)"),
      keepLocked: z
        .boolean()
        .optional()
        .describe("Keep locked tracks/vias of this board in the region (default false)"),
      dryRun: z.boolean().optional().describe("Report the plan only; change nothing"),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("restore_region", args)),
  );

  server.tool(
    "find_free_space",
    "Nearest spot for a width x height rectangle that clears every courtyard on the chosen side by clearanceMm and lies inside zone (or the board outline). Searched on a grid outward from near (a point or a footprint reference; default the zone/board centre). Returns the centre and bbox; allowRotate also tries height x width; count > 1 returns more non-overlapping spots. Exact mode (ref, avoidCopper, keepouts, routableTo or exact): a footprint's own courtyard and pads at each rotation (or the rectangle as a bare pad), clear of courtyards, rule-area keepouts, caller keepouts (panel tab spans) and, with avoidCopper, other-net copper at the net-class clearance (a pad on another net's track is a short); routableTo keeps spots with a relaxed A* path to a pad. Returns spot {x, y, rotation, side, distanceMm, slackMm?, route?}, alternatives and search stats.",
    {
      width: z.number().optional().describe("Width in mm (X); not needed with ref"),
      height: z.number().optional().describe("Height in mm (Y); not needed with ref"),
      ref: z
        .string()
        .optional()
        .describe("Find a spot for this footprint (its exact courtyard and pads)"),
      near: z
        .union([z.string(), point])
        .optional()
        .describe("Footprint reference, 'REF.PAD' or {x,y} in mm"),
      rotations: z
        .array(z.number())
        .optional()
        .describe("Rotations to try for ref (default: the four quarter turns)"),
      keepouts: z
        .array(polygonOrBox)
        .optional()
        .describe("Extra keep-out areas (e.g. panel tab spans); exact mode"),
      avoidCopper: z
        .boolean()
        .optional()
        .describe("Keep the pads clear of other-net tracks, vias and pads (exact mode)"),
      copperClearanceMm: z
        .number()
        .optional()
        .describe("Copper clearance for avoidCopper (default: the net-class clearance)"),
      net: z
        .string()
        .optional()
        .describe("Net of the bare pad (width x height), or the net routableTo routes"),
      routableTo: z
        .union([z.string(), z.object({ ref: z.string(), pad: z.string() })])
        .optional()
        .describe("'REF.PAD': keep spots with a relaxed A* path to it (no other-net copper)"),
      routeSeconds: z.number().optional().describe("A* time per spot (default 5)"),
      requireRoutable: z
        .boolean()
        .optional()
        .describe("Drop unroutable spots (default true; false lists them after)"),
      spreadMm: z.number().optional().describe("Minimum distance between returned spots"),
      maxSeconds: z.number().optional().describe("Search time limit in seconds (default 20)"),
      exact: z.boolean().optional().describe("Use the exact model for a plain rectangle too"),
      zone: polygonOrBox.optional().describe("Search area (default: board outline)"),
      side: z
        .enum(["top", "bottom", "both"])
        .optional()
        .describe("Courtyards of which side (default top)"),
      clearanceMm: z.number().optional().describe("Gap to courtyards in mm (default 0.25)"),
      maxDistanceMm: z
        .number()
        .optional()
        .describe("Search radius from near in mm (default: whole area)"),
      gridMm: z.number().optional().describe("Search grid in mm (default 0.25)"),
      allowRotate: z
        .boolean()
        .optional()
        .describe("Also try the rectangle turned 90 degrees (default true)"),
      count: z.number().optional().describe("Number of spots (default 1)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("find_free_space", args)),
  );

  server.tool(
    "footprint_orientation",
    "Which way a connector's mouth / cable entry, a switch's actuator or a jack's opening faces, now and at rotation 0, inferred from the footprint geometry: a 'PCB edge' marker text if the footprint has one, else the side where the F.Fab body (or courtyard) reaches farthest beyond the signal pads (shield/mounting pads ignored). Directions are on screen: up = -y. Also reports the distance from the courtyard to the board edge in the facing direction (negative = overhang) and whether that is the nearest edge. Default refs: every J*/P*/SW*/CN*/USB* footprint.",
    {
      refs: refsParam.optional(),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("footprint_orientation", args)),
  );

  const mechRule = z.object({
    refs: z.array(z.string()).describe("References (wildcards allowed)"),
    mustBeWithinMmOfEdge: z
      .object({
        edge: z.enum(["left", "right", "top", "bottom", "nearest"]).optional(),
        mm: z.number(),
      })
      .optional()
      .describe(
        "Courtyard at most mm from that board edge (left/right/top/bottom = outline bbox sides; nearest = nearest outline segment; negative distance = overhang)",
      ),
    allowOverhang: z
      .boolean()
      .optional()
      .describe("These parts may cross the board edge on purpose (thumbwheel, jack mouth)"),
    mustFace: z
      .enum(["edge", "left", "right", "up", "down"])
      .optional()
      .describe("The mouth/actuator must face the nearest edge or this direction"),
  });

  server.tool(
    "check_mechanical",
    "Mechanical placement checks. Rules: {refs, mustBeWithinMmOfEdge:{edge, mm}}, {refs, allowOverhang:true} for intentional overhangs, {refs, mustFace:'edge'|direction}. Rules passed are stored in the project's <project>.kicad_mcp.json (key mechanical; save:false to only check) and used when rules is omitted; allowOverhang parts are also not flagged as outside the board by transform_group / resolve_overlaps. Every courtyard that crosses the board edge without an allowOverhang rule is a violation. overhangMm is the depth of the courtyard outside the board polygon (notches and cutouts count as outside, a part in a notch is measured to the notch edge) and outsideAreaMm2 its area.",
    {
      rules: z.array(mechRule).optional().describe("Rules to check (default: the stored ones)"),
      save: z.boolean().optional().describe("Store the given rules in the project (default true)"),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("check_mechanical", args)),
  );

  server.tool(
    "add_drc_exclusion",
    "Accept a DRC finding with a reason, using KiCad's own exclusion list in the .kicad_pro (drc_exclusions, the reason becomes KiCad's exclusion comment) and mirrored in <project>.kicad_mcp.json (drcExclusions). Runs kicad-cli DRC on the saved board, picks the violations of type that involve all given refs (or uuids), computes KiCad's marker key (for courtyards_overlap the exact courtyard collision point) and verifies with a second DRC run that KiCad now reports them as excluded; only verified keys are kept, and stale entries for the same items are replaced. Example: {type:'courtyards_overlap', refs:['J802','SW819'], reason:'jack body sits under the keycap, bodies do not touch'}. fab_package lists the accepted exclusions. Long-running on big boards (two DRC runs).",
    {
      type: z
        .string()
        .describe("DRC violation type, e.g. courtyards_overlap, silk_overlap, clearance"),
      refs: z
        .array(z.string())
        .optional()
        .describe("References that must all appear in the violation"),
      uuids: z.array(z.string()).optional().describe("Item UUIDs instead of / in addition to refs"),
      reason: z.string().describe("Why the finding is acceptable (required)"),
      all: z.boolean().optional().describe("Allow more than maxViolations matches"),
      maxViolations: z.number().optional().describe("Refuse when more match (default 20)"),
      dryRun: z.boolean().optional().describe("Only report how many violations match"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("add_drc_exclusion", args)),
  );

  server.tool(
    "list_drc_exclusions",
    "List the project's DRC exclusions (from the .kicad_pro, with refs and reasons, grouped by type). verify:true runs DRC and marks entries that no longer match a marker (stale: the parts moved) so they can be re-added with add_drc_exclusion.",
    {
      verify: z.boolean().optional().describe("Run DRC to find stale entries"),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("list_drc_exclusions", args)),
  );

  server.tool(
    "panelize",
    "Build a fabrication panel from several board files (mixed designs; BC_Player tools/panelize.py), or from one design file holding several outlines (split: each closed Edge.Cuts outline becomes its own board file with only its parts, tracks and zones; boards then place pieces by {outline}; splitOnly writes the pieces and stops). Each board is rotated about its outline bbox centre and placed so its rotated bbox's top-left corner is at (x, y). Footprints, tracks, zones and drawings are copied (nets that collide with an earlier board's get netPrefix, default B<n>_), the outlines and optional rails are united with mouse-bite tabs into one Edge.Cuts contour, and NPTH mouse-bite holes, fiducials and tooling holes are added. Seams are found automatically between the facing outline edges, so a tab or notch past a board's main edge is not mistaken for the seam (bbox seams only as a fallback; seamSource says which), or given as lines; ignoreNets lets tabs cross those nets' tracks/vias (e.g. GND stitching) and removes the ones the chosen tabs hit (removedForTabs); tab spots are chosen per seam clear of courtyards and copper near the holes on both sides (as find_panel_tabs), or given explicitly. The first board's .kicad_pro is the panel's; other boards' net classes and .kicad_dru rules are merged in. The loaded board is not changed. The sources (paths, sha256, part/copper signature) and the recipe are recorded under panel in <panel>.kicad_mcp.json: fab_package and order_check flag a panel older than its sources, rebuild_panel replays it. Refill zones and run DRC on the panel afterwards.",
    {
      boards: z
        .array(boardPlacement)
        .optional()
        .describe("Boards in placement order (split mode: default every piece, stacked)"),
      output: z
        .string()
        .optional()
        .describe("Panel .kicad_pcb path to write (.kicad_pro/.kicad_dru alongside)"),
      split: z
        .object({
          source: z.string().describe("Design .kicad_pcb with several closed outlines"),
          outputDir: z
            .string()
            .optional()
            .describe("Folder for the pieces (default: the panel's, or the source's)"),
          names: z
            .array(z.string())
            .optional()
            .describe("Piece names in outline order (default <source>_1, _2, ...)"),
        })
        .optional()
        .describe("Split one design file into its boards first (MCP_ISSUES #133)"),
      splitOnly: z.boolean().optional().describe("Write the split pieces and stop"),
      ignoreNets: z
        .array(z.string())
        .optional()
        .describe(
          "Nets whose tracks/vias may be crossed by tabs (e.g. ['GND'] stitching vias); the ones the chosen tabs hit are removed",
        ),
      overwrite: z.boolean().optional().describe("Replace an existing output file"),
      spacingMm: z
        .number()
        .optional()
        .describe("Gap when boards are stacked automatically (default 2)"),
      renameCollidingNets: z
        .boolean()
        .optional()
        .describe("Prefix colliding net names (default true)"),
      mouseBites: z
        .object({
          ...tabParams,
          seams: z
            .union([
              z.literal("auto"),
              z.array(
                z.object({
                  x1: z.number(),
                  y1: z.number(),
                  x2: z.number(),
                  y2: z.number(),
                  gapMm: z.number().optional(),
                }),
              ),
            ])
            .optional()
            .describe(
              "'auto' (default: facing edges up to maxSeamGapMm apart) or lines in the gaps",
            ),
          maxSeamGapMm: z.number().optional().describe("Widest gap counted as a seam (default 10)"),
          tabs: z
            .array(z.object({ seam: z.number(), at: z.array(z.number()) }))
            .optional()
            .describe("Explicit tab centres along a seam (X for horizontal seams, Y for vertical)"),
        })
        .optional()
        .describe("Mouse-bite tab settings"),
      rails: z
        .object({
          edges: z.array(z.enum(["top", "bottom", "left", "right"])).optional(),
          widthMm: z.number().optional().describe("Rail width (default 5)"),
          gapMm: z
            .number()
            .optional()
            .describe("Gap to the boards (default 0 = rail joined to the boards; > 0 = tabs)"),
        })
        .optional()
        .describe("Frame rails (default none)"),
      fiducials: z
        .object({
          positions: z.array(point).optional(),
          count: z.number().optional().describe("On the rails when no positions (default 3)"),
          diameterMm: z.number().optional().describe("Copper dot (default 1)"),
          maskDiameterMm: z.number().optional().describe("Mask opening (default 2)"),
          bothSides: z.boolean().optional(),
        })
        .optional(),
      toolingHoles: z
        .object({
          positions: z.array(point).optional(),
          count: z.number().optional().describe("On the rails when no positions (default 4)"),
          diameterMm: z.number().optional().describe("Default 1.152 (JLC)"),
        })
        .optional(),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("panelize", args)),
  );

  server.tool(
    "rebuild_panel",
    "Rebuild a panel from the recipe panelize recorded in <panel>.kicad_mcp.json (MCP_ISSUES #139): re-splits the design file if it was split, then replays the placement, tabs, rails and fiducials into the same file. dryRun reports the staleness (which source changed: part fields, parts added/removed/moved, copper per net) and the recipe without writing. Refill zones and rerun fab_package afterwards.",
    {
      boardPath: z.string().describe("The panel .kicad_pcb"),
      dryRun: z.boolean().optional().describe("Only report staleness and the recipe"),
      limit: z.number().optional().describe("Items per list in the reply (default 10)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("rebuild_panel", args)),
  );

  server.tool(
    "find_panel_tabs",
    "Panel tab finder: list the spans along a seam where a mouse-bite tab of tabWidthMm fits, i.e. where both board edges are present and nothing lies within courtyardClearanceMm (courtyards: parts, mounting holes, overhanging dials) or within hole diameter + copperClearanceMm of the edge (tracks, vias, pads) on either side; also suggests evenly spread tab centres and lists the blocking items. Works on the loaded board, on panelPath, or on boards [{path,x,y,rotation}] merged in memory as panelize would (nothing is written). seam: a horizontal/vertical line in the gap {x1,y1,x2,y2}; default: every pair of facing outline edges up to maxSeamGapMm apart with an empty gap between them, also on a finished panel whose boards are already joined into one Edge.Cuts contour by tabs. Existing tabs are listed per seam (existingTabs: clear, or blockedBy) and count as edge; the panel's own mouse-bite footprints (MB*, MouseBite footprints, BOM-excluded rows of small NPTH holes) are not obstacles. ignoreNets: tracks and vias of those nets (e.g. GND stitching vias near the edge) do not block, and the ones a suggested tab would hit are listed in wouldRemove with their uuids (pads always block).",
    {
      seam: z
        .object({ x1: z.number(), y1: z.number(), x2: z.number(), y2: z.number() })
        .optional()
        .describe("A line in the gap between the boards (mm)"),
      gapMm: z.number().optional().describe("Gap width when the edges cannot be found"),
      boards: z.array(boardPlacement).optional().describe("Boards to merge in memory first"),
      panelPath: z
        .string()
        .optional()
        .describe("Analyse this .kicad_pcb instead of the loaded board"),
      ...tabParams,
      maxSeamGapMm: z.number().optional().describe("Widest gap counted as a seam (default 10)"),
      ignoreNets: z
        .array(z.string())
        .optional()
        .describe(
          "Nets whose tracks/vias do not block a tab (e.g. ['GND'] for stitching vias; wildcards allowed; a panel's B<n>_ prefixed copies match too); the ones in the way are listed in wouldRemove",
        ),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("find_panel_tabs", args)),
  );
}
