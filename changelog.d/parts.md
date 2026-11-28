### New Tools

- **`assign_lcsc`: JLC part numbers for the generic parts of a schematic.**
  Picks parts from the local JLC catalog for resistors, MLCCs, chip
  inductors, ferrite beads, indicator LEDs, and diodes given by part number
  (`SS14`) or zener voltage (`5V1`). The value comes from the Value field
  (`4k7`, `100n`, `10uF 25V`, `600R@100MHz 2A`), the package from the
  footprint name. A capacitor's voltage rating comes from the nets it
  connects (`+3V3`, `+12V_IN`, `VBUS`; `netVoltages` overrides), times
  `voltageDerating` (default 1.5), at least `minCapVoltage` (default 10 V).
  C0G/NP0 is forced at or below `c0gBelowPf` (default 1 nF) and on
  `audioNets` signal nets. `strategy` is `basic-first` (default),
  `preferred` or `cheapest` (price plus the extended loading fee). Parts with
  the same requirement share one LCSC number. `dryRun` defaults to true;
  with `dryRun: false` the LCSC field is written to every sheet at once
  through `apply_property_map`. The reply gives counts by library type and
  category, the estimated loading fee, the first assignments, and each
  unresolved part with its reason and the closest catalog part.
  - On BC_Player (287 generic parts) it matched the hand-made
    `lcsc_map.json` on 267 of 282 parts. The rest differ by design: 2.2 nF
    caps (C0G only at 1 nF and below by default; `c0gBelowPf: 4700` matches
    them), and `600R@100MHz` ferrites, where it matches the 600 ohm value
    instead of a 120 ohm Basic part.
- **`suggest_divider`: resistor pairs for a divider.** Takes a `ratio`,
  `vout` + `vref` (regulator feedback) or `vin` + `vout` (sense divider).
  Pairs come from the catalog's Basic resistors in one package (default
  0402) or from an E6/E12/E24/E96 series, and are ranked by ratio error.
  Each pair lists its error, the worst-case output range at the given
  tolerance, the divider current and the LCSC numbers. It reproduces the
  five BC_Player dividers (47k/15k, 100k/22k, 10k/12k, 33k/12k, 2:1) as the
  first suggestion.
- **`import_lcsc_footprint`: EasyEDA land patterns as KiCad footprints.**
  Converts rect, oval, round and polygon pads (polygon pads become KiCad
  custom pads), top and bottom SMD pads, plated and non-plated holes, slots,
  pad rotation, silkscreen/fab/document lines, circles, arcs and regions. It
  adds a courtyard and, with `model3d`, a STEP model. EasyEDA's repeated pad
  numbers (`1`, `` 1` ``) become one KiCad pad number. The footprint goes into
  `<project>/LCSC.pretty` (or `library`), and the library is registered in
  the project's fp-lib-table. Requests use a plain `kicad-mcp` user agent,
  because browser and Python-urllib agents get HTTP 403. Answers are cached
  in `cache/easyeda`. After 6 requests a minute, later requests wait, and a
  403 pauses requests for 2 minutes. Each footprint names the JLCEDA/EasyEDA
  library as its source.
- **`datasheet_find` / `datasheet_page`: read datasheets without mangled
  tables.** `datasheet_find {pdf, text}` returns the pages with a snippet
  each (matches may span line breaks; `regex` optional).
  `datasheet_page {pdf, page, dpi?, crop?}` returns the page as an MCP image,
  rendered with PyMuPDF (already a dependency), so multi-column pin tables
  stay readable. `crop` takes page fractions; `outputPath` saves the image
  to a file. `pdf` can be a path, a URL (downloaded once into
  `cache/datasheets`) or an LCSC number.
