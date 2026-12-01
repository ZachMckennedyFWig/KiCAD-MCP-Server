# Code Mode

Code Mode gives the assistant two tools instead of about 300: `kicad_search` to
find KiCad operations and `kicad_execute` to run a short Python program that
chains many of them in one call. The idea comes from Cloudflare's
[Code Mode](https://blog.cloudflare.com/code-mode-mcp/): models are better at
writing a few lines of code against an API than at driving long sequences of
tool calls, and only what the program prints or returns has to travel back
through the model's context.

It is the default tool layout. `KICAD_MCP_LAYOUT=classic` brings back every
tool as before.

## Why

A real routing session (8.6 hours, 764 KiCad tool calls) spent most of its
calls and context on plumbing:

- 454 `route_connection` calls, issued in parallel batches with retry loops;
  68% of their reply text echoed the inputs and path point arrays back;
- save, run DRC, fix, reopen cycles, partly through pcbnew scripts run via a
  shell because the MCP's in-memory board and the file had drifted apart;
- polling `job_status`.

With Code Mode the same work is a loop in one program: route the list of nets,
collect the failures, run DRC, summarise by net, print ten lines.

## The tools

### kicad_search

Finds operations (every command the KiCad worker has, including tools added
later, which appear automatically) and shows them as Python signatures.

| Arguments                                     | Reply                                                    |
| --------------------------------------------- | -------------------------------------------------------- |
| none                                          | the categories with operation counts, and a short guide  |
| `query: "route net"`                          | matching operations, one signature line each (default 8) |
| `names: ["route_connection"], detail: "full"` | the signature, the description and every parameter       |
| `limit: 20`                                   | more matches                                             |

A brief line looks like this:

```
route_connection(net: str, from_: {ref,pad,x,y,layer} = None, to: {ref,pad,x,y,layer} = None, width: float = None, ...)  # Route one connection of a net with a grid A* router (R3): ...
```

Matches on the operation name rank above matches on its category, which rank
above matches in its description. Default replies stay under about 2 KB.

### kicad_execute

Runs Python code inside the worker process, on the main command thread, with:

| Name                                                  | What it is                                                                                                      |
| ----------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `kicad.<operation>(**params)`                         | runs the operation exactly like a tool call (board loading, IPC routing, snapshots) and returns its result dict |
| `kicad.call(name, params, check=False)`               | the same, returning a failure dict instead of raising; `images=False` keeps image data in the result            |
| `kicad.search(query)`, `kicad.help(name)`             | `kicad_search` from inside a program                                                                            |
| `kicad.wait(jobId, timeoutSec)`                       | waits for a worker background job and returns its `job_status` reply                                            |
| `kicad.show(image)`                                   | returns an image with the reply (a result dict, a .png/.jpg path, bytes or a PIL image)                         |
| `kicad.checkpoint(label)`, `kicad.revert(label)`      | snapshot the board as it is in memory / put memory and file back to it (see [Keep if better](#keep-if-better))  |
| `kicad.measure()`, `kicad.keep_if_better(fn, kind)`   | the keep rule's metrics; checkpoint, run `fn`, measure, keep or revert                                          |
| `board`, `pcbnew`                                     | the live `pcbnew.BOARD` (refreshed when an operation reloads it) and the module                                 |
| `mm(v)`, `to_mm(v)`                                   | millimetres to internal units (nm) and back                                                                     |
| `footprint("U1")`, `save()`                           | a footprint by reference; write the board now                                                                   |
| `print`, `log`                                        | captured output (`log` adds the elapsed time)                                                                   |
| `KicadToolError`, `json`, `math`, `re`, `collections` | for convenience                                                                                                 |

Parameters:

| Parameter        | Default | Meaning                                                        |
| ---------------- | ------- | -------------------------------------------------------------- |
| `code`           |         | the program                                                    |
| `timeoutSec`     | 120     | stop the program after this long (max 1800)                    |
| `save`           | true    | save board changes at the end; false keeps them in memory only |
| `maxResultChars` | 6000    | trim stdout and the JSON result to this many characters each   |
| `maxImages`      | 4       | most images returned from view operations                      |
| `async`          |         | run as a background call; poll with `job_status`               |

The reply is a JSON summary, then the captured output and, on an error, the
traceback, then any images:

```json
{
  "success": true,
  "calls": 9,
  "mutated": false,
  "saved": false,
  "elapsedSec": 0.45,
  "operations": {
    "query_traces": 5,
    "open_board": 1,
    "get_board_extents": 1,
    "get_nets_list": 1,
    "query_region": 1
  },
  "result": {
    "nets": 79,
    "region": { "pad": 43, "via": 29, "track": 161, "zone": 1, "text": 14 },
    "tracesPerNet": { "K4": [8, 34.3] }
  }
}
```

`result` is whatever the program assigns to `result`, or the value of its last
expression. Values that are not JSON are shown with `repr`. Long output keeps
its head and tail.

### Validation

Every `kicad.<operation>()` call is checked against the operation's schema (the
same one MCP clients see) before it runs:

- an unknown parameter fails with the list of valid ones and the signature;
- a missing required parameter fails the same way;
- wrong types fail with the parameter path (when `jsonschema` is installed);
- schema defaults are applied, as the TypeScript server does;
- a parameter whose name is a Python keyword takes a trailing underscore:
  `from_=` is sent as `from`.

An unknown operation fails with the closest names. These errors are meant to
be self-correcting: the model sees the real signature and fixes the call. (An
older `execute_tool` dispatcher let the model call tools whose schemas it had
never seen, and it invented arguments; it was removed. Code Mode keeps the
indirection but never without the schema.)

A failing operation (`success: false`) raises `KicadToolError` with `.command`,
`.message` and `.result`. An uncaught exception ends the program; the reply
still carries what was printed and how many operations ran.

## Examples

Route a list of nets and report the failures:

```python
failed = {}
for net in ["SDA", "SCL", "INT_N", "RESET_N"]:
    r = kicad.call("route_connection", {"net": net}, check=False)
    if not r["success"]:
        failed[net] = r["message"]
result = {"routed": 4 - len(failed), "failed": failed}
```

Run DRC and summarise by type and net:

```python
d = kicad.run_drc(detail="items")
nets = collections.Counter(
    n for v in d["items"] for it in v.get("items", []) for n in re.findall(r"\[([^\]]+)\]", it)
)
result = {"total": d["summary"]["total"], "byType": d["summary"]["by_type"],
          "topNets": nets.most_common(8)}
```

Edit the board directly with pcbnew, then check the result:

```python
for ref in ["C1", "C2", "C3"]:
    fp = footprint(ref)
    p = fp.GetPosition()
    fp.SetPosition(pcbnew.VECTOR2I(p.x + mm(0.5), p.y))
result = kicad.check_courtyard_overlaps(refs=["C1", "C2", "C3"])
```

Render a view next to the numbers:

```python
kicad.get_board_2d_view(highlightNets=["SDA", "SCL"], region={"x0": 40, "y0": 150, "x1": 70, "y1": 175})
result = kicad.net_report(nets=["SDA", "SCL"])
```

## Saving

Normally every board-changing operation saves the board. Inside one
`kicad_execute` the per-operation save is deferred and the board is written
once, at the end, through the same guarded save (external-change check,
rotating `.mcp-backups`). The board is also saved before any operation that
reads the board file or replaces the in-memory board (`run_drc`, exports,
renders through kicad-cli, `open_*`, `reload_board`, `job_apply`, a call with a
different `boardPath`, ...), so those see the program's edits. `save()` writes
it at any point.

Changes made directly through `board` are found by comparing the board as
KiCad would serialise it before and after the program; only programs that use
`board`, `footprint` or `pcbnew` pay for that check (about 50 ms on a 1,300
track board).

If the program fails part-way, the operations that completed are still saved,
as they would have been one tool call at a time. The reply then says
`success: false` with `applied_count`, which the bridge treats as a partial
success rather than "nothing happened".

`save: false` keeps every change in memory: `is_dirty` reports it,
`save_board` writes it, `discard_or_reload` drops it. Operations that read the
board file from disk (`run_drc`, `get_drc_violations`, the kicad-cli exports,
`fab_package`, `autoroute`) would then run without those edits, so they are
refused while the program (or an earlier one) left the board unsaved. Pass
`saveFirst=True` to save the board first, or `allowStale=True` to run on the
saved file anyway (the reply warns). The same guard applies to these tools
outside Code Mode.

With `KICAD_MCP_AUTO_SNAPSHOT=1`, a program takes one snapshot per file it
changes, not one per operation.

In a realtime session (the board open in KiCad, IPC backend) operations run
over IPC exactly as tool calls do, and KiCad's own save applies; `board` is
then the server's file-based copy, not the board in the KiCad window.

## Keep if better

Finishing steps are transactional (MCP_UPGRADE_SPEC section 1): snapshot, try, measure, keep
or revert. Four helpers make that one line:

| Helper                                                                                 | What it does                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `kicad.checkpoint(label=None)`                                                         | writes the board **as it is in memory** (unsaved edits included) plus the project's `.kicad_pro` / `.kicad_dru` into `<project>/snapshots/checkpoint_<time>_<label>/` (a `snapshot_project`-style snapshot with a manifest; `list_snapshots` / `restore_snapshot` see it). About 0.4 s on a 6,500-track board. Returns `{id, label, files, seconds}`. The newest 30 are kept (`KICAD_MCP_CHECKPOINT_KEEP`).                              |
| `kicad.revert(label=None)`                                                             | puts the board back: writes the files that differ from the checkpoint and reloads the board in memory through the server's own reload path (no safety snapshot; the state being dropped is the one you asked to drop). Default: the last checkpoint of this program; a label or any snapshot id also works. `board` refers to the reloaded board afterwards. With `save=false` the board file is rewritten too (that is how it reloads). |
| `kicad.measure(nets=None, drc=True, timeoutSec=600)`                                   | `utils.keep_rule.measure`: KiCad DRC with refilled zones on a saved copy of the in-memory board, giving `realOpens` (unconnected items minus those between two board outlines of a panel), `unconnected`, `crossesBoards`, `drcErrors` (errors by type, unconnected and parity excluded), `drcErrorCount`, plus `underWidthMm`, `viaInPad`, `vias`, `trackMm`.                                                                           |
| `kicad.keep_if_better(fn, kind="completion", secondary=None, label=None, before=None)` | measure (unless `before` is given), checkpoint, `fn()`, measure, then keep or revert by the keep rule. Returns `{kept, reason, delta, before, after, checkpoint, value}`; an exception in `fn` reverts and returns `kept: false`.                                                                                                                                                                                                        |

The keep rule (`utils.keep_rule.better`):

```
completion: after.realOpens <  before.realOpens and after.drcErrors <= before.drcErrors
quality:    after.realOpens <= before.realOpens and after.drcErrors <= before.drcErrors
```

`secondary` (quality steps) names a lower-is-better metric (`underWidthMm`, `viaInPad`,
`vias`, `trackMm`) or is a callable `(after, before) -> bool`; with it the metric must not get
worse and something must improve, so a no-op step is reverted.

```python
m = kicad.measure()
for net in ["UI_INT_N", "+3V3"]:
    r = kicad.keep_if_better(lambda: kicad.call("route_connection", {"net": net}), before=m)
    m = r["after"] if r["kept"] else r["before"]
    print(net, r["kept"], r["reason"])
r = kicad.keep_if_better(lambda: kicad.widen_tracks(nets=["+5V"], targetWidth=0.3), kind="quality",
                         secondary="underWidthMm", before=m)
```

Each measure runs one kicad-cli DRC (about 50 s on BC_Player), so give the program a
`timeoutSec` to match, or run it with `async: true`.

Three finishing tools run the keep rule themselves, around one batch of changes, and revert
only what a new DRC error names (spec 3.1, 3.2, 3.8). They need no `keep_if_better` wrapper:

```python
kicad.repair_slivers()                         # sub-0.01 mm clearance slivers -> moved
kicad.widen_tracks(toClassWidth=True)          # power copper to class width, DRC-checked
kicad.fix_via_in_pad(mode="nudge")             # vias out of SMD pads, with stubs
r = kicad.fix_via_in_pad(mode="auto")          # nudge, then reroute the rest
print(r["needsPofv"]["count"], r["needsPofv"].get("fabNote", {}).get("option"))
```


### Finishing the last opens

The completion tools (category `routing_workflows`) apply the keep rule themselves, one window or job
at a time, so a program only chains them (spec section 1, stage C):

```python
kicad.plan_escapes(onlyBare=True, fixedAll=True)            # C1: escapes for bare fine-pitch pins
r = kicad.complete_opens(rounds=2, margin=3, budget=900, logFile="complete_opens.jsonl")
print(r["before"], "->", r["after"], r["kept"], "of", r["windows"])
r = kicad.resolve_boxed_pins(radius=2.0, neighbourMm=0.85)   # joint planner; or sourceBoard=...
kicad.apply_escape_template(ref="U401", pad="50", sourceBoard=src, dryRun=True)  # pinout check
kicad.resolve_hotspot(ref="U901", pad="28", orders=3)
```

Each window costs an autoroute `budget` plus two DRC measures, so call `complete_opens` and
`resolve_boxed_pins` with `async=True` (a pool worker on a copy of the board; `job_status`
shows the window being worked on; `job_apply` writes the result) unless the program's
`timeoutSec` covers them. `dryRun=True` lists the windows / boxed-pin jobs first.

## Timeouts

The program is stopped at `timeoutSec`: the clock is checked before every
`kicad.*` call and every thousand lines of program code. An operation that is
already running (a long DRC, an autoroute) finishes first. The bridge waits
`timeoutSec` plus a minute, and at least ten minutes, so `kicad_execute` also
accepts `async: true`, and `notifyFile` (an absolute path: a JSON file written
when the program ends, so a client can wait on it instead of polling
`job_status`). Inside a program, `kicad.autoroute(async_=True,
notifyFile=...)` and `kicad.route_nets(...)` take `notifyFile` too; the worker
writes the file when its job ends.

Routes with their own budget (`route_nets`, `route_connection`, `route_diff_pair`:
`maxSeconds`) are cut to what is left of `timeoutSec` minus 30 s, so their reply (the write,
the check of the written copper with the `.kicad_dru` rules, the audit) comes back before the
program's deadline; the reply then carries `budgetClamped: {param, asked, used}`. Give the
program a `timeoutSec` larger than the budget you ask for, or call it with `async_=True`.

### A* building blocks for completion windows

`kicad.route_connection(net=..., from_=..., to=..., relaxed=True)` returns a path where other
nets' unlocked tracks and vias were only a cost (`otherNetCost`, default 20 x the step), with
`relaxed.crossedNets` (`{net: [uuid, ...]}`): the copper a corridor window has to rip for a
long open (spec 3.4). Nothing is written. The same primitive is
`commands.astar_router.relaxed_path(board, net, frm, to, ...)` for server code.

```python
r = kicad.route_connection(net="UI_DATA", from_={"ref": "U1101", "pad": "28"},
                           to={"ref": "J801", "pad": "3"}, relaxed=True)
rip = [u for uuids in r["relaxed"]["crossedNets"].values() for u in uuids]
```

`route_connection(ripupRadius=2.5, rerouteWith="freerouting", rerouteSeconds=300)` rips the
copper around a boxed-in end, routes the stuck net, lets Freerouting re-route the ripped nets
and keeps the step only when the keep rule says it is better (it measures and reverts by
itself: no `keep_if_better` around it).

## Tool layouts

`KICAD_MCP_LAYOUT` picks what a client sees. Every tool stays registered either
way; the layout only flips which ones are visible, through the same mechanism
as toolboxes.

| `KICAD_MCP_LAYOUT` | Visible tools                                                                                                                                                                                                       |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| not set, or `code` | `kicad_search`, `kicad_execute`, `job_status`, `job_cancel`, `job_apply`, `get_board_2d_view`, `get_schematic_view`, `check_kicad_ui`, and the toolbox controls (`list_toolboxes`, `open_toolbox`, `close_toolbox`) |
| `classic`          | every tool, as before Code Mode; `KICAD_MCP_TOOLBOXES` works as documented in the README                                                                                                                            |

In the code layout, toolboxes named in `KICAD_MCP_TOOLBOXES` (or opened with
`open_toolbox`) add their tools as ordinary tools, for operations you want the
assistant to call directly; `KICAD_MCP_TOOLBOXES=all` shows every tool next to
the code-mode ones.

Outside write mode (`KICAD_MCP_OPERATING_MODE=readonly` or `manufacturing`)
`kicad_execute` is not available and the layout falls back to classic.

## Safety

A program runs inside the worker process with full access to pcbnew, the file
system and anything else Python can reach, like `run_pcbnew_script`. That is
why it is refused unless the server runs in write mode: the TypeScript server
hides the tool, and the Python worker checks `KICAD_MCP_OPERATING_MODE` again
before running anything. `input()` is disabled (it would read the worker's
command channel), and `exit()` only ends the program. Code that crashes the
interpreter itself (a bad SWIG call) takes the worker down; the bridge restarts
it.

### Deleting board items: `kicad.remove_items`, never `board.Remove` (MCP_ISSUES #45)

In KiCad 10, `board.Remove(item)` hands the item's ownership to Python. When the
program then drops its reference, Python frees an object KiCad still points at,
and from then on pcbnew hands back bare `SwigPyObject`s for the rest of the
process (`'SwigPyObject' object has no attribute 'NetsByName'`, `open_project`
included). Delete items with
`kicad.remove_items(uuids=[...])`: tracks, arcs, vias, zones, drawings and
footprints by uuid or a unique prefix of 4+ characters (the 8-character ids the
reports print), all or nothing unless `allowMissing=True`, locked items kept
unless `includeLocked=True`, through `BOARD.Delete`.

While a program runs, `BOARD_ITEM_CONTAINER.Remove` is replaced by a detach that
leaves ownership in KiCad (`RemoveNative` only), so `board.Remove` no longer
corrupts the worker: an item that is re-added with `board.Add` works, one that is
not is leaked rather than freed, and the reply warns and names
`kicad.remove_items`. Operations the program calls keep KiCad's own `Remove`.

The guard (`python/utils/swig_remove_guard.py`) sits on `BOARD_ITEM_CONTAINER`, the
only class whose Python wrapper hands ownership over; `BOARD`, `FOOTPRINT`,
`PCB_GROUP` and `PCB_TABLE` inherit it, so `footprint.Remove(pad)` and
`board.Remove(zone)` are covered too. It is a rewrite rather than a refusal: a
program that detaches an item and re-adds it (moving it to another container)
keeps working. `board.Delete(item)` is left alone (KiCad deletes the item and
clears the wrapper; it is what `remove_items` uses), and so is a hand-written
`RemoveNative(item)` followed by `item.thisown = 1`. `run_pcbnew_script` installs
the same guard in its child process (MCP_ISSUES #31: there a `Remove` broke the
script's own later lookups), and its reply counts the redirected removals in
`removeRedirected`.

### A broken or wedged worker

After every command the worker probes the board and the objects it hands back
(`python/utils/worker_health.py`). When it finds its SWIG state corrupted, the
reply carries `workerRestartRequired {reason, boardPath, unsavedChanges}` and a
warning; the bridge restarts the worker and re-opens the board from disk before
the next call. The failing call is not repeated. A program whose operation
reports a bare proxy is stopped (`WorkerBroken`); its board edits are saved
first, as at any program end.

`restart_worker` (always listed, also in this layout and in readonly mode)
restarts the worker by hand when it is wedged, broken or down: it re-opens the
board (`reopen`, default true), says whether in-memory edits were lost, and
refuses while worker jobs or a running call would be lost unless `force: true`.
It is a tool of the MCP server, not an operation: `kicad.restart_worker()` inside
a program would end the program, so it raises with that explanation. While the
worker cannot serve calls, `get_board_2d_view` renders the board file (`pcbPath`,
else the board the worker last held) in a short-lived helper process and says so.

## Implementation

- `python/commands/code_mode.py`: the catalog (from
  `python/schemas/generated_tool_schemas.json`, the hand-written schemas and the
  live `command_routes`), signature rendering, search, and the program runner.
- `python/schemas/tool_categories.json`: the categories of
  `src/tools/registry.ts`, written by `npm run build`
  (`scripts/generate-tool-categories.mjs`).
- `src/tools/code-mode.ts`: the two MCP tools, the layout setting and the
  visible set; `src/tools/toolboxes.ts` applies it.
- A few TypeScript handlers reshape their arguments before calling Python
  (`add_board_outline`, `add_schematic_component`, ...). `kicad.<name>()` takes
  the documented (TypeScript) shape and applies the same reshaping
  (`ARGUMENT_ADAPTERS`); `tests/test_code_mode.py` fails when a new handler
  reshapes arguments without an adapter.
