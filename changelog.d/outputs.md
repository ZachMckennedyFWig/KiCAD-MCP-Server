### New Features

- **`run_drc`: a per-type, per-net, per-region summary (the BC_Player
  `drc_sum.py` as tool options).** The default `detail: "summary"` reply now
  carries `byType` (count, severity, message and the first items of each
  violation type, with item descriptions; `limit` examples in all, handed out
  round-robin, `perType` caps each type) instead of one-line items that only
  said "Missing connection between items", and `unconnected`: missing
  connections by net (`{GND: 55, +5V: 16, ...}`), split into **real
  leftovers** and **pour-dependent** gaps, plus the first `listPairs` real ones
  as `NET: item (x, y) -> item (x, y)` lines (signal nets first).
  - Pour-dependent means: a ground or zone net (or one of `pourNets`), both
    ends on a shared outer layer, at most `pourBridgeMm` (5 mm) apart, one end
    a fine-pitch pad (nearest pad of its footprint at most `finePitchMm`,
    0.65 mm), and that net has no filled pour on that outer layer. These gaps
    close once the outer pours are poured; they no longer hide the real
    leftovers. On the BC_Player top board: 132 unconnected = 90 real + 42
    pour-dependent (fine-pitch GND pins of QFNs next to their GND vias).
  - `region` also takes a half-plane such as `"y<100"` or `"x>=50, y<100"`
    (one board of a panel) and `{x0,y0,x1,y1}`; `groupUnconnectedByNet`
    switches the net grouping on for `detail: "items"`/`"full"`.
  - The summary's delta lists are shorter (3 entries, `{type, at, items}`);
    `detail: "items"` keeps them all. On the BC_Player top board (467
    violations) `limit: 40` went from 10.5 KB to 7.0 KB and a region call with
    10 pairs from 10.7 KB to 5.2 KB, with net grouping and pairs added.
  - The parsing lives in `python/utils/drc_summary.py` (DRC JSON to per
    type/net/region summaries, pour classification, region expressions) so
    other tools can reuse it.
- **`job_status`: summary-first results.** A finished job's result (Python jobs
  and background calls alike) has every list cut to `limit` (default 10) items,
  with `truncatedLists` giving each cut list's full length by path; a result
  over ~20 KB is also written to `<project>/.mcp-reports/` (or
  `~/.kicad-mcp/reports/`) and returned as `fullResultFile`. `detail: "full"`
  returns the whole result while it is small enough. A 1420-entry
  `sync_schematic_to_board` result (117 KB) now comes back in under 3 KB. The
  default view no longer echoes the job's input params.
- **`get_board_2d_view`: small inline images by default.** The longer side is
  capped at `maxPx` (default 1200 px), PNGs are quantised to `colors` (default
  64) and JPEGs use `jpegQuality` (default 80); `fullResolution: true` restores
  the old output. On the BC_Player top board the inline whole-board PNG went
  from 720 KB to 85 KB of base64, a highlighted-net render from 577 KB to
  97 KB and a 60 px/mm region crop from 1.0 MB to 152 KB (capped, with a
  warning naming `maxPx`). The kicad-cli path also keeps the board's aspect
  ratio instead of stretching it to width x height.
- **`fab_package`, `jlc_bom_report`: summary-first replies.** `fab_package`
  returns the verdict, blockers, files, counts and the first `limit` items of
  each list (rotation corrections, fee lines, check summaries, parity refs);
  the whole report stays in `files.report` and `detail: "full"` returns it
  inline. `jlc_bom_report`'s summary lists the first `limit` lines needing
  attention, worst first (not in catalog, stock, extended), with `byStatus`
  counts, refs capped and alternatives without attributes; the full report is
  written to a file when lines were cut.
- **`list_tool_categories` is compact** (one `name (count): description` line
  per category, unindented: 6.7 KB to 2.7 KB); `detail: "full"` keeps the old
  objects.

### Bug Fixes

- **`tidy_silkscreen` honours `limit` on every list.** It listed 130 hidden
  references even with `limit: 3`; `hidden` and `unresolved` are now cut to
  `limit` (default 10, was 50 for moves only) with `hiddenCount` /
  `unresolvedCount`.
- **`query_region` default limit 30 (was 60).** A truncated table adds `byNet`
  counts of everything in the window, so the omitted rows are still accounted
  for.
