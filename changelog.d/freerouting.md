### New Features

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
