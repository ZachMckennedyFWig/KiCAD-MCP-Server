### New Tools

- **`drop_plane_vias`: close leftover plane-net gaps with a stub and a via.** For each pad
  or track end (`items`: `REF.PAD`, uuids or 8-character uuid prefixes, and/or `fromDrc`:
  the DRC's unconnected items of the given `nets`) it searches a spiral of via spots within
  `maxDistanceMm` (default 2): net-class clearance to other-net copper on every layer,
  hole-to-hole spacing to every drill, no via-in-pad on any SMD pad, outside via-forbidding
  rule areas, and inside a filled zone of the same net on another layer. Then it adds the
  via and a straight stub on the item's own layer (B.Cu for a flipped part). Items whose
  copper already reaches a same-net zone on another layer are skipped instead of getting a
  redundant via. The reply lists closed and unclosed items, with the main reason each
  unclosed one failed. Ported from the BC_Player `drop_vias.py` script.
- **`merge_close_vias`: collapse same-net via pairs that violate hole-to-hole spacing.** It
  keeps the locked (else the better-connected) via, moves the other via's track ends onto
  it and deletes it; pairs with both vias locked, an arc on the dropped via, or a kept via
  that does not span the moved tracks' layers are skipped and listed.
- **`merge_routes`: bring the routing of a region back from a routed board copy, keeping
  UUIDs.** Tracks, arcs and vias (and with `includeZones`, copper zones wholly inside the
  region) replace what the region holds, re-netted by name. Identical copper that stays is
  not duplicated, nets missing from the board are skipped and listed, a UUID already in use
  gets a fresh one (`uuidConflicts`), and footprints placed differently in the source are
  reported. A text merge used to drop the UUIDs and break every uuid-based follow-up.
- **`escape_audit`: can each power/GND pin of a fine-pitch part still get out?** Read-only.
  A pin escapes when it is already connected (track, via or pour), when a corridor runs
  outward along the pad axis, when a corridor under the body ends in a legal via spot, or
  when an adjacent same-net pin has one of these. Boxed pins are reported with the nets
  and items that block them (`U103.6 boxed by BST_EN, BST_SW`: R113 and the BST_EN track,
  the case that cut the +5V rail off on BC_Player).
- **`check_decap_orientation`: flag decoupling caps fitted the wrong way round.** Read-only.
  For each pair of adjacent IC pins (one on a supply or ground net) that a nearby 2-pin cap
  connects, it flags caps lying along the pin row with their pads swapped relative to the
  pins, so each pin's link has to cross the other pin's exit (the C203 case). Fix: rotate
  the cap by 180 degrees.

### New Features

- **`unroute` rips up by region, by DRC result and around boxed-in pads, not only by net.**
  `region` (box or polygon, `regionMode` inside/touch, `layers`), `fromDrc` (violation
  types, or `true` for every copper type: saves the board and runs DRC, or reads
  `drcReport`, then removes every track/via a matching error names) and `nearPads` +
  `radius` (other nets' copper around pins such as `U101.7`; `rippedNets` lists what to
  re-route). Selectors combine; `keepLocked` (default true) and `keepNets` protect copper;
  `dryRun` reports first. The reply is summary-first (counts by net and kind, first 10
  items). Ported from the BC_Player `drc_ripup.py` and `ripup_near.py` scripts.
- **`delete_trace` accepts a uuid prefix**, such as the 8-character ids `query_region`
  returns. A prefix that matches more than one track or via is refused, never guessed.
- **`fanout_to_planes` takes `exclude: {refs, regions}`** so a re-run leaves parts and
  areas (an antenna keep-out) alone.

### Bug Fixes

- **`fanout_to_planes` put the stubs of B.Cu pads on F.Cu.** `PAD.GetLayer()` reports F.Cu
  for the pads of a flipped footprint on KiCad 10; the pad's layer is now read with
  `IsOnLayer`.
- **Rule areas inside footprints were ignored by the via placers.** `BOARD.Zones()` does
  not list footprint zones, so `fanout_to_planes` (and the new `drop_plane_vias`) placed
  vias inside a module's own keep-out, such as the BT antenna keep-out of an RF module.
  Footprint rule areas are now included.
