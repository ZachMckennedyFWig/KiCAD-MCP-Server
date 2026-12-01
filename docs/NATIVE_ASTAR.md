# Native A\* (optional compiled grid search)

The A\* routing tools (`route_connection`, `route_nets`, `route_diff_pair`, `route_bus`,
`relaxed_path`, the rip-up and corridor helpers) all spend their search time in one function,
`grid_search` in `python/commands/astar_router.py`. `native/kicad_astar` is a Rust (PyO3)
version of that function. When it is built into the server's Python, every grid search runs
there; otherwise the pure-Python search runs. The heuristic map (`octile_map`, which took
longer than the compiled search itself) is compiled too. Nothing else changes.

## Same results, by construction

The Rust search is a line-for-line port of `grid_search_py`:

- the open list pops entries in the order of the Python heap key `(f, -g, state)`, compared
  like a Python tuple. Every pushed key is distinct (a state is pushed again only with a
  strictly lower cost), so any correct priority queue pops the same sequence;
- every cost is computed with the same f64 operations in the same order (no fused
  multiply-add), the 8 move directions, corner-cutting rule, turn costs (`TURN_COST`, passed in
  from Python), per-layer cost, via cost, penalty grid and border ring are the same;
- the deadline is checked every 4096 expansions, as in Python.

So the found path, every cost (`best`), every parent (`came`) and the closed set are
bit-for-bit those of the Python search. `tests/test_native_astar.py` checks this on 90 seeded
random grids (1-4 layers, walls, penalties, heuristics, floods, expansion limits, deadlines),
and `tests/test_native_astar_real.py` checks it on real boards: `route_connection` and
`route_nets` with the engine forced each way plan the same paths, and every grid
`route_connection` built is replayed through both backends and compared.

## Build

Needs Rust's `cargo` ([rustup.rs](https://rustup.rs); on Windows also the MSVC build tools,
which rustup offers to install). From the repository root:

```powershell
npm run build:native
```

This pip-installs `maturin` into the venv if it is missing, builds a release wheel of
`native/kicad_astar` (abi3: one build loads in any CPython 3.11+, so the venv and KiCad's
bundled Python 3.11 both work) and installs it into the venv the server uses (`.venv` /
`venv`, else `KICAD_PYTHON`; `-- --python <path>` picks another). Restart the MCP server (or
call `restart_worker`) to load it. Rebuilding while the server runs works on Windows, but pip
then warns that it left a `~icad_astar` folder in `site-packages`; delete it after the restart.

**Rebuild after pulling** a change under `native/`. The extension carries an API version; a
build that does not match `python/utils/native_astar.py` is ignored (the Python search runs
and the backend state says why), never used.

```powershell
npm run build:native:check    # exit 0 when a current build is installed
```

`npm run build` (TypeScript) never needs Rust, and the server works without the extension.

## Which engine ran

- `route_connection` and `route_nets` replies carry `engine: "native"` or `"python"`;
- `check_kicad_ui`, `get_backend_info` and `get_backend_state` carry `astarEngine`;
- `KICAD_MCP_NATIVE_ASTAR=0` forces the Python search (read on every search, so a test or
  a Code Mode program can switch it).

If the extension rejects a grid (it checks that the window's outer ring is blocked, so a move
can never leave the grid), that search falls back to Python and logs a warning.

## Speed

Measured on one Windows machine, BC_Player v2 lab board (`W5_RIPPED`), dry runs. Paths,
expansions and replies (apart from timings) were the same with both engines in every row.

| Case                                                                  | Python total (search) | Native total (search) | Speed-up total (search) |
| --------------------------------------------------------------------- | --------------------- | --------------------- | ----------------------- |
| `route_nets`, 31 U901 nets, 8 iterations (2416 searches, 28.5M cells) | 790.6 s (521.9 s)     | 108.1 s (26.5 s)      | 7.3x (19.7x)            |
| UI_SDA R801.1 to U901.41, 0.025 mm, margin 60 (multi-resolution)      | 3.6 s (0.53 s)        | 3.0 s (0.03 s) \*     | 1.2x (about 20x)        |
| same, margin 30, `multiRes: false` (20.7M-cell grid)                  | 7.5 s (2.44 s)        | 3.7 s (0.15 s) \*     | 2.0x (15.9x)            |
| synthetic flood of a 1000 x 1000 x 2 grid (1.7M expansions)           | 15.6 s                | 0.55 s                | 28x                     |

\* measured before `octile_map` was compiled. Single runs, so read them as approximate.

The gain follows the share of time spent searching: a call that finds an easy route spends its
time rasterising obstacles and checking the path, which stay in Python.
