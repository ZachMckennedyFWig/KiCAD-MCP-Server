### New Tools

- `kicad_search`: find KiCad operations by words (`query`) or name (`names`) and
  get them as Python signatures; `detail: "full"` documents every parameter, no
  arguments gives the categories and a short guide. New worker commands are
  picked up automatically.
- `kicad_execute`: run a short Python program in the KiCad worker that calls
  operations as `kicad.<name>(**params)` (validated against the operation's
  schema, with the signature in every validation error), uses the live
  `board`/`pcbnew`, and returns what it prints and its `result`, plus images
  from view operations. Board changes are saved once per program (and before
  DRC, exports, renders and reloads); `timeoutSec`, `save`, `maxResultChars`,
  `maxImages`. Write mode only. See docs/CODE_MODE.md.

### New Features

- Code Mode is the default tool layout (`KICAD_MCP_LAYOUT=code`): the client
  sees `kicad_search`, `kicad_execute`, the job tools, `get_board_2d_view`,
  `get_schematic_view`, `check_kicad_ui` and the toolbox controls; every other
  tool stays registered and reachable through `kicad_execute`, `open_toolbox`
  or `KICAD_MCP_TOOLBOXES`. `KICAD_MCP_LAYOUT=classic` shows every tool as
  before. Outside write mode the layout falls back to classic.
- `npm run build` writes `python/schemas/tool_categories.json` (the registry's
  categories) for `kicad_search`.
