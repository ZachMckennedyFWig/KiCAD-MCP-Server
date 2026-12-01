# Freerouting Integration Guide

**Added in:** v2.2.3 (PR #68, contributor: @jflaflamme)

Freerouting is an open-source autorouter that can automatically route PCB traces. This integration lets you run Freerouting directly from MCP tools without leaving your AI-assisted design workflow.

---

## Recommended build (installed automatically)

The MCP installs and keeps up to date a fast build of Freerouting 2.6
(`config/freerouting.json`, from https://github.com/ZachMckennedyFWig/freerouting): faster
start-up and routing engine, an optimizer that applies every improvement of a pass and is
deterministic on any thread count, a stop file (cancel keeps the best result) and a list of the
clearance violations in its result. It needs Java 25+ (or Docker/Podman).

- New installs: the setup scripts run `npm run freerouting:install`.
- Existing installs: the worker updates `~/.kicad-mcp/freerouting.jar` in the background at
  start-up (the old JAR is kept as `freerouting-<version>.jar`), or run
  `check_freerouting {update: true}` / `npm run freerouting:install`.
- Opt out: set `FREEROUTING_JAR` to use your own JAR, or `KICAD_MCP_FREEROUTING_AUTO_UPDATE=0`.
- `KICAD_MCP_FREEROUTING_AOT=0` turns the JVM AOT cache off.

## How It Works

The autorouter uses the Specctra DSN/SES interchange format:

1. Export the current PCB to Specctra DSN format
2. Run Freerouting CLI on the DSN file
3. Import the routed SES result back into the PCB
4. Save the board

The `autoroute` tool performs all four steps in a single call.

---

## Prerequisites

### Freerouting JAR

Download the Freerouting executable JAR:

```bash
mkdir -p ~/.kicad-mcp
curl -L -o ~/.kicad-mcp/freerouting.jar \
  https://github.com/freerouting/freerouting/releases/download/v2.0.1/freerouting-2.0.1-executable.jar
```

The default location is `~/.kicad-mcp/freerouting.jar`. You can override this with:

- The `freeroutingJar` parameter on any tool call
- The `FREEROUTING_JAR` environment variable

### Java Runtime (Option A -- Direct Execution)

Freerouting 2.x requires Java 21 or higher, and newer releases need more — Freerouting
2.4.x is built for **Java 25**. The integration reads the required version from the JAR
itself, so `check_freerouting` reports it as `java.required_version`.

```bash
# Ubuntu/Debian (use the version check_freerouting reports)
sudo apt install openjdk-21-jre

# macOS (Homebrew's JDK is keg-only, not on PATH — it is still found automatically)
brew install openjdk

# Verify
java -version
```

### Docker or Podman (Option B -- No Java Install Needed)

If you do not have a suitable Java installed, the integration automatically falls back to Docker or Podman using the `eclipse-temurin:<required version>-jre` image (`eclipse-temurin:21-jre` for Freerouting 2.0–2.3, `eclipse-temurin:25-jre` for 2.4.x).

```bash
# Pull the image once: 25-jre for Freerouting 2.4.x, 21-jre for 2.0-2.3
docker pull eclipse-temurin:25-jre

# Or with Podman
podman pull eclipse-temurin:25-jre
```

### Automatic Runtime Detection

The autorouter checks for runtimes in this order:

1. Local Java meeting the JAR's requirement (direct execution, fastest) — checked in
   `JAVA_HOME`, `PATH`, Homebrew's `openjdk`, `/usr/bin/java`, `/usr/local/bin/java`
2. Docker (container execution)
3. Podman (container execution)

If none are available, an error is returned with installation instructions.

---

## Tools Reference

### `check_freerouting`

Verify that prerequisites are installed before running the autorouter.

**Parameters:**
| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `freeroutingJar` | string | No | Path to freerouting.jar to check |

**Returns:** Java availability, version, Docker status, JAR location

**Example:**

```
Check if Freerouting is ready on my system.
```

### `autoroute`

Run the full autorouting workflow (export DSN, route, import SES).

**Parameters:**
| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `boardPath` | string | No | Current board | Path to .kicad_pcb file |
| `freeroutingJar` | string | No | ~/.kicad-mcp/freerouting.jar | Path to freerouting.jar |
| `maxPasses` | number | No | 20 | Maximum routing passes |
| `timeout` | number | No | 300 | Seconds to wait for Freerouting. It is killed after that, and nothing it routed is kept |
| `jobTimeout` | number | No | `timeout` minus 10 % (60–120 s); none when `timeout` < 120 s | Seconds Freerouting may route before it stops by itself and writes what it has (`--router.job_timeout`). Needs Freerouting 2.4 or later (older versions stop but write no session file). `0` passes no budget |
| `routerSettings` | object | No | none | Freerouting settings for this run, e.g. `{"autorouter.priority_net_classes": ["DIFF"], "autorouter.plane_as_priority": true}`. Each is passed as `--router.<name>=<value>`. Freerouting skips a setting it does not know (a typo, or one the installed jar lacks) and keeps routing; those come back in `router_settings_rejected`. `autorouter.priority_net_classes` and `autorouter.plane_as_priority` are on Freerouting master only (merged 2026-11-07), not in a v2 release. They override autoroute's own defaults (see "Routing-quality defaults"). With a build other than the fast one and `attempts` above 1 the thread count (`max_threads`, `autorouter.max_threads`, `optimizer.max_threads`) is refused: those builds run best-of-N single-threaded |
| `kicadRules` | boolean | No | true | Pass the board's `.kicad_dru` and `.kicad_pro` to Freerouting in `-de` (see below). `false` leaves them out |
| `attempts` | number | No | 1 (direct); cores/4, at most 4, in orchestrated mode (cores/6, at most 3, with `region` or `nets`) | Best-of-N: N real Freerouting runs, each with cores/N threads, its own output and its own user-data folder (they share the read-only DSN); the best is imported and every attempt's score is in `attempts[]` (see below) |
| `parallelAttempts` | number or `"auto"` | No | `auto`: `KICAD_MCP_AUTOROUTE_PARALLEL`, else one per physical core | How many of those attempts run at the same time; each gets the thread budget divided by this number. `1` runs them one after another |
| `signalLayers` | string[] | No | every layer except inner planes | Copper layers tracks may use (the others get `(active off)`) |
| `autoSignalLayers` | boolean | No | true | Without `signalLayers`, leave off inner layers whose pours cover at least 50 % of the board |
| `ripUpNets` / `ripUpRegion` | string[] / box | No | none | Delete that unlocked copper (on the staged copy) before routing; orchestrated |
| `keepPlaneFanout` | boolean | No | true | With a rip-up: keep the vias and stubs (<= 2 mm) of plane nets not named in `ripUpNets` |
| `repairDrc` / `repairSeconds` | boolean / number | No | false / 300 | Rip the DRC-flagged copper of the result and re-route it with `route_nets`, kept only if better |
| `postImport` | string[] | No | none | `["viaInPadNudge"]`: `fix_via_in_pad {mode: 'nudge'}` on the result, kept only if better |

**KiCad custom rules.** A DSN carries only the net-class clearances. The board's custom rules
(`.kicad_dru`: isolation between voltage domains, larger or smaller clearances in an area) and
its minimum track width (`.kicad_pro`) are lost on the way, and the KiCad DRC then rejects
copper that Freerouting thought was legal. Freerouting master after 2.5.0 reads both files
itself (freerouting #1121, #1130), so `autoroute` stages copies beside the DSN and names them in
`-de`. The reply's `kicad_rules` reports `applied` and `ignored` files and the rules Freerouting
could only approximate (`warnings`: creepage applied as the same rule's clearance, a condition
it cannot evaluate applied wherever it may match, constraint types it does not translate).
Freerouting 2.2.0 to 2.5.0 log the files as unknown and route on; `kicad_rules.ignored` then
lists them. 2.0.x and 2.1.0 (the 2.0.1 jar linked above among them) read only the argument after
`-de` and skip the rest without a word; `kicad_rules.unconfirmed` lists files the log does not
mention, since without a "Using the KiCad ..." line the router did not use them. Either way the
reply carries a note to check the result with KiCad's DRC.

An explicit `routerSettings: {"neck_width_um": ...}` overrides the `.kicad_pro` minimum track
width: Freerouting ranks every user-given setting above the project file (freerouting #1130). It is
also the way around `connection_width` DRC errors from neck-downs narrower than that minimum on
Freerouting 2.5.0 and earlier. freerouting #1135 (merged 2026-11-16, not yet in a release) makes the
default neck width the larger of the minimum track width and the minimum connection width.

When Freerouting stops at its time budget, the result has `time_budget_reached: true` and the board holds
the partial routing; `run_drc` lists what is still unconnected.

#### Routing-quality defaults (upgrade spec 2.1-2.3, 2.9; MCP_ISSUES #56, #67, #69, #73, #74)

The BC_Player lab found results that pass KiCad's DRC and are still poor. `autoroute` now sends
the fast build (any `routerSettings` key of the same name wins; the reply lists what was applied
in `options.routerDefaults` / `routerDefaults`):

- `autorouter.start_necked = false`. With it on, a connection that needed a neck-down was
  routed at the neck width end to end (lab E11: power copper under its class width 640 -> 21 mm
  with it off, same opens and DRC).
- `neck_width_by_class` (2.6.1-fast.2 and later): each net class necks to its own width, not to
  the narrowest width of the design. A class with a `neckDown` setting (`set_neck_down`) uses
  it; any other class necks to half its track width, but not below the board's minimum track
  width. The `mcp_neckdown_*` rules are left out of the `.kicad_dru` copy Freerouting reads (it
  applied their courtyard-scoped minimums everywhere); KiCad's DRC still uses them.
- `autorouter.via_in_pad = false`, `autorouter.via_touching_pad = false`, and
  `(control (via_at_smd off))` in the DSN: no vias in SMD pads. Turning either setting on in
  `routerSettings` writes `(via_at_smd on)` instead.
- Hole clearance: the DSN has no `min_hole_clearance`. A via whose copper ring is narrower than
  `min_hole_clearance` minus the smallest copper clearance (net classes, board minimum,
  `.kicad_dru` minimums) is exported that much larger, so copper Freerouting keeps clear of the
  enlarged via is `min_hole_clearance` from the drill; the session's padstacks are scaled back
  before KiCad imports them (`dsn.quality.holeClearance`).
- Custom pads (solder jumpers) are exported 5 um larger: KiCad's DSN writes their arcs as chords
  up to 4.3 um inside the pad, and Freerouting left 0.002-0.003 mm clearance slivers (#74).
- Inner layers whose filled zones cover at least 50 % of the board are planes and get no
  tracks (`layers.leftOff`); outer layers always stay. A plane layer that still carries track
  is reported in `warnings`, and the audit has track length per layer.
- Cable nets (pads in different Edge.Cuts outlines of a panel) are split into one DSN net per
  board, so Freerouting does not chase the gap; their wiring and planes follow by position and
  the session is renamed back before the import (`dsn.quality.cableNets`). Real opens leave the
  cable gaps out (`realOpens`, `crossesBoards`).

#### Best-of-N (spec 2.5, #71)

`attempts: N` starts N Freerouting processes side by side (one shared read-only DSN, separate outputs), each with the
thread budget (logical cores, or `KICAD_MCP_WORKER_THREADS` inside a `run_parallel` job)
divided by the number running at once. Freerouting's passes are deterministic, but runs bounded
by time are not (fan-out and search time limits, CPU load), so with the fast build the
attempts get the same pass limit and, when `passes`/`maxPasses` are not given in orchestrated
mode, a pass limit of 1000: the time budget ends them. In orchestrated mode each attempt is
imported into its own board copy, zones refilled, and graded by real opens (KiCad's
unconnected count minus cross-board pairs), then DRC errors, then under-width power copper (mm);
the best one is imported. `attempts[]` lists every attempt's score (`realOpens`, `drcErrors`,
`underWidthMm`, `viaInPad`, `boundedBy`, `best`), and `job_status` reports each grade as it
finishes. Lab E10: best of 4 four-thread runs 52 opens, one 15-thread run 58.
`keepAttemptBoards: K` also returns the routed board copies of the K best attempts
(`attemptBoards: [{attempt, rank, board, grade}]`, best first) so a caller can finish several
global routes (`route_board`'s `finishTopK`); they live in the job's stage folder until the job
is applied or pruned.

#### Rip-up, region windows and repair (spec 2.9, 2.11; #56, #58, #59)

Freerouting never rips wiring it did not create in its own run, whatever the DSN marks it.
`ripUpNets` / `ripUpRegion` delete that unlocked copper on the staged copy first (every selector
given must match, as in `unroute`); the plane fan-out of other nets and locked copper stay, and
the power corridor zones (`PWR_*`) touching the region are suspended and rebuilt after the
import. Ripped nets are routed. The decision compares with the board as it was before the rip.
In `region` mode the plane fan-out (vias and <= 2 mm stubs of nets with a zone) inside the
region is exported fixed; the reply's `region` says what was removed and what was re-routed
(copper per net inside the region before and after, `ripped`) and the opens inside the region
before and after; `importMode: if_better` refuses a result whose opens inside the region rose.
`repairDrc: true` takes the best result, runs `repair_slivers` when the build has it, rips the
copper the DRC flags (`unroute {fromDrc}`) and re-routes those nets with `route_nets` in a worker
process, on a copy; the repair is kept only when real opens and DRC errors do not rise and one of
them falls (`postImport.repairDrc`). `postImport: ["viaInPadNudge"]` runs
`fix_via_in_pad {mode: 'nudge'}` the same way (skipped with a note on a build without that mode).

Every reply, and `job_apply` of an autoroute job, carries `audit`: `underWidth` (mm, segments,
per net), `viaInPad` (count and the first few), `trackPerLayer`, `realOpens` and
`crossesBoards`.

**Example:**

```
Autoroute the current board using Freerouting with a 5-minute timeout.
```

### `route_board`

The whole routing method of the upgrade spec (section 1, Stage B and Stage C; 3.6) as one
background job. The call stages the board and returns `{jobId}` at once (it always runs async;
pass `notifyFile` to be told when it ends).

```
route_board {budgetGlobal: 7200, attempts: 4, signalLayers: 'auto', finishTopK: 2,
             finish: ['slivers', 'targeted', 'cableNets', 'completeOpens', 'corridors',
                      'boxedPins', 'slivers', 'widen', 'viaInPad', 'powerFinish'],
             powerPaths?, templateSource?, skipGlobal?, stages?, keepStates: true, logFile?,
             workDir?, finishBudget: 14400, hotNets?, dryRun?}
```

1. **Stage B**: `autoroute` on the whole board (`attempts` real runs side by side, `budgetGlobal`
   seconds each, graded by real opens, DRC errors and under-width) with
   `keepAttemptBoards: finishTopK`. `stages.global` adds autoroute parameters (`routerSettings`,
   `parallelAttempts`, `freeroutingJar`, ...). `skipGlobal: true` finishes the current routing
   instead.
2. **Stage C**: the `finishTopK` best attempts are finished side by side on the worker pool (one
   hidden backend process per candidate, each on its own copy). Each stage takes a checkpoint, runs
   its tool through the dispatcher by name, measures the board once (KiCad DRC with refilled zones;
   the "after" is the next stage's "before") and is kept or reverted by the keep rule: completion
   stages (`targeted`, `cableNets`, `completeOpens`, `corridors`, `boxedPins`) need fewer real
   opens and no more DRC errors; quality stages (`slivers`, `widen`, `viaInPad`, `powerFinish`) no
   more of either (`widen` must also lower the under-width mm, `viaInPad` the via-in-pad count). A
   stage with nothing to do (no opens, no DRC errors, no under-width copper, no vias in pads) is
   skipped; a stage whose tool this build lacks is skipped with a note; a stage that raises or
   whose tool fails is reverted and logged, and the chain goes on; a stage that changed nothing is
   not measured.

| Stage | Tool(s) |
|---|---|
| `slivers` | `repair_slivers` |
| `targeted` | `plan_escapes {onlyBare, fixedAll, commit}` (when present), then `route_connection` per open net (`keepIf: fewerUnconnected`, up to 6 connections, 30 s, grid 0.05), then `route_nets` on the nets left; cable nets excluded (lab `e6.targeted_finish`) |
| `cableNets` | the same A* on the open cable nets: each board's own piece (cross-board pairs are skipped by the A* tools; lab `e12_cable.py`) |
| `completeOpens` | `complete_opens {rounds: 2, corridor: true}` |
| `corridors` | the corridor windows for long opens: a no-op when `completeOpens` runs with `corridor` (the default), else `complete_opens {corridor: true}`. Not the power corridors. |
| `boxedPins` | `resolve_boxed_pins {sourceBoard: templateSource}` |
| `widen` | `widen_tracks {toClassWidth: true}` |
| `viaInPad` | `fix_via_in_pad {mode: 'auto'}` |
| `powerFinish` | `power_finish {pathsFile or paths: powerPaths}`; always moved last (spec A9) |

`stages.<stage>` merges parameters into that stage's tool call (`targeted` / `cableNets` take
`{routeConnection, routeNets, planEscapes, tries, budget}`, `false` turns a sub-step off).
Inside a candidate's pool worker the window tools run synchronously
(`complete_opens {parallel: false}`: a pool worker cannot start a nested pool), with the run's `signalLayers`
and their own window log (`complete_opens.jsonl`, `resolve_boxed_pins.jsonl`) beside the
candidate's `stages.jsonl`; a default option the build's tool does not declare is dropped.

**Log and states.** One JSONL line per stage (`{run, candidate, stage, index, kind, before,
after, kept, reason, seconds, info, state?}`, plus `global` and `result` lines) is appended to
`logFile` (default `<board>.route_board.jsonl`) while the job runs; `job_status` shows each
candidate's stage. With `keepStates` (default) the board after every kept stage is saved as
`<workDir>/states/<candidate>/<NN>_<stage>.kicad_pcb` (`workDir` defaults to
`<board folder>/route_board/<board>_<time>`).

**Result** (summary first): `message`, `best`, `final` (the section 8 audit of the kept
candidate: `realOpens`, `drcErrorCount`, `drcErrors`, `vias`, `trackMm`, `underWidthMm`,
`viaInPad`, `underWidth` per net, `trackPerLayer`, `hotLoops` per switch-node / bootstrap net
(mm, vias, mean / min width; `hotNets` names others), `currentFlags` from `powerFinish`,
`openNets`), `stages` (`[{stage, kept, opens: [before, after], drc, underWidthMm?, viaInPad?,
vias?, s, reason}]`), `candidates`, `global.attempts`, `workDir`, `logFile`, `states`.
`job_apply {jobId}` writes the best finished board into the open board (snapshot first; refused
when the board changed since the start unless `importAnyway`). `job_cancel` stops between
stages: each candidate finishes the stage it is in (one still busy 10 minutes later is killed with
its processes) and the job ends with the best state so far, which `job_apply` can still write; a
cancel during Stage B keeps Freerouting's best route, unfinished. `dryRun` returns the plan with
each stage's tool and availability.

### `export_dsn`

Export the PCB to Specctra DSN format for manual routing workflows.

**Parameters:**
| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `boardPath` | string | No | Path to .kicad_pcb file (default: current board) |
| `outputPath` | string | No | Output DSN file path (default: same directory as board) |

Round holes and cut-outs on Edge.Cuts are written as keepouts enlarged to the board's
copper-to-edge clearance. Freerouting otherwise keeps tracks away from them by the ordinary
track clearance only, which puts routes inside the edge clearance around mounting holes.
`autoroute` exports the DSN the same way.

### `import_ses`

Import a routed Specctra SES file back into the PCB.

**Parameters:**
| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `sesPath` | string | Yes | Path to the .ses file to import |
| `boardPath` | string | No | Path to .kicad_pcb file (default: current board) |

KiCad aborts the whole import when the SES `(placement ...)` block names a reference that
is not on the board, for example after the DSN export renamed duplicate `REF**` references
to `REF**_1`, `REF**_2`. `import_ses` therefore drops the placement entries whose reference
is missing from the board or not unique on it, and lists them in `placementSkipped`; the
other entries still apply, so parts moved in Freerouting's GUI move on the board too.
`autoroute` drops the whole block, since its headless run never moves parts.

If KiCad still rejects the file, the tool returns `success: false`, both here and in
`autoroute`, and saves nothing. A failed import has usually already removed the board's
unlocked tracks in memory, so reopen the board from disk before saving.

**Via drills.** KiCad's SES import keeps each via padstack's drill, except when it equals the
Default netclass's via drill: KiCad stores that one as undefined, and it then resolves through the
via's net's own class. So on a board whose Default via drill is 0.3 mm, a 0.5/0.3 mm via on a net
whose class asks for 0.8/0.4 vias would come back with a 0.4 mm drill and a 0.05 mm annular ring.
Your board is affected only if some net's class has a different via drill from Default and a via
padstack's drill matches Default's. Both `import_ses` and `autoroute` put the drill back from the
padstack's name (`Via[0-5]_500:300_um` is 500 um with a 300 um drill) on every via the import
created, and report it in `viaDrillsRestored` (`{"count": 1, "changes": {"0.5/0.4 -> 0.5/0.3 mm": 1}}`).
Vias KiCad kept right are left alone.

---

## Workflows

### Automated (Recommended)

A single tool call handles everything:

```
1. Open the project
2. Check Freerouting dependencies
3. Run autoroute with max 10 passes
4. Run DRC to verify the result
5. Export Gerbers
```

### Manual DSN/SES Workflow

For advanced users or external autorouters:

```
1. Export the board to Specctra DSN format
2. (Run Freerouting GUI or another autorouter externally)
3. Import the routed SES file
```

This is useful when you want to:

- Use the Freerouting GUI for interactive routing
- Use a different autorouter that supports DSN/SES
- Route the board on a different machine

---

## Configuration

### Environment Variable

Set `FREEROUTING_JAR` in your MCP client configuration to avoid specifying the path on every call:

```json
{
  "mcpServers": {
    "kicad": {
      "command": "node",
      "args": ["/path/to/KiCAD-MCP-Server/dist/index.js"],
      "env": {
        "FREEROUTING_JAR": "/path/to/freerouting.jar"
      }
    }
  }
}
```

---

## Troubleshooting

### "Neither Java 21+ nor Docker found"

The number is the version your Freerouting JAR requires. Install that Java or Docker/Podman. See the Prerequisites section above.

### "Java found but version < 21" (or < 25)

The Freerouting JAR needs a newer Java than the one found. Either:

- Upgrade your Java installation, or point `JAVA_HOME` at a newer one
- Install Docker as a fallback

### Timeout Errors

For complex boards, increase the timeout:

```
Autoroute with timeout 600 and max passes 30.
```

### Speed

Freerouting's routing passes run on **one thread** (its log says "autorouter pass
is single-threaded"); only the optimizer that follows has a thread pool. It has
no GPU support. What helps, measured on a 208-net, 4-layer board (Ryzen 7 3700X,
routing from scratch):

- **Freerouting 2.6.0.** A routing pass took 67 s instead of 195 s on 2.5.0 and
  left about half as many connections unrouted (65 vs 118 after pass 1). The
  whole job (fanout, 20 passes, optimizer) finished in 13 minutes with 7
  unrouted; 2.5.0 still had 150 unrouted after 11 minutes. Download it from the
  [releases page](https://github.com/freerouting/freerouting/releases) and
  replace `~/.kicad-mcp/freerouting.jar` (it needs Java 25 or later).
- **Best-of-N in parallel.** `attempts: 8` runs the eight attempts side by side
  (`parallelAttempts`, default one per physical core): 2243 s of routing took
  292 s of wall time. Each attempt is a little slower than alone (shared memory
  bandwidth), so expect roughly 5-7x on eight cores rather than 8x. With the
  fast build each attempt gets cores / N threads.
- **The optimizer uses all cores again.** `autoroute` now names the optimizer
  thread count on every run; before, a count of 1 saved in Freerouting's
  settings file by an earlier best-of-N run could cap it.
- **Give it a time budget.** With the default `timeout` of 300 s, Freerouting
  gets `jobTimeout` 240 s and writes what it has routed by then. Raise
  `timeout` (or pass `async: true` and poll `job_status`) for a dense board.

### Routing Quality

If the autorouter does not route all connections:

- Increase `maxPasses` (default: 20)
- Check that your design rules allow the autorouter enough clearance
- Run DRC after autorouting to identify any violations
- Consider routing critical traces manually first, then autorouting the rest

### Docker Permission Errors

If Docker reports permission errors:

```bash
# Add your user to the docker group
sudo usermod -aG docker $USER
# Log out and back in for the change to take effect
```

---

## Source Files

- TypeScript tool definitions: `src/tools/freerouting.ts`
- Python implementation: `python/commands/freerouting.py`, `autoroute_pipeline.py`
  (orchestrated runs), `autoroute_quality.py` (defaults and DSN/SES rewrites),
  `autoroute_worker.py` (pcbnew steps on board copies)
- Tests: `tests/test_freerouting.py`
