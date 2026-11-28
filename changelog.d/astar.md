### New Tools

- `route_nets {nets, iterations, patience, maxSeconds, async}`: negotiated-congestion (PathFinder)
  rip-up and reroute of a set of nets on the A* grid. Existing copper is a hard obstacle, the other
  nets' new routes are a soft present-congestion cost (growing x2 per iteration) plus a history
  cost on cells that keep colliding; every iteration reroutes every net, so later nets push earlier
  ones. Stops on convergence, `patience` iterations without improvement, `iterations` or
  `maxSeconds`. The best iteration is re-checked exactly against the live board and written; nets
  that still collide are reported, not written. `async: true` runs the search as a Python job
  (`job_status`, then `job_apply` writes and saves). Summary-first reply (per-iteration and
  per-net rows, limited by `limit`).
- `route_diff_pair {positiveNet, negativeNet, from?: {positive, negative}, to?, width?, gap?,
  targetImpedance?, layer?, allowCrossingVia?}`: routes a differential pair as one coupled object
  (one A* centreline with the pair's width, P/N offset at +-(gap+width)/2, A* fan-in/out legs, the
  gap as the P-to-N clearance in the exact check, all-or-nothing write). Reports both lengths, the
  skew, the coupled fraction and the estimated impedance. Retries on a 0.05 mm grid when the
  default grid cannot escape connector pins.

### New Features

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

### Bug Fixes

- The A* path straightening no longer cuts back through cells the search avoided because of a
  soft cost (it only treated hard obstacles as blocked).
- `route_connection` no longer reports "the start side is boxed in" for a whole-board search
  (the window border is never reachable there).
