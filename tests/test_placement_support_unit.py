"""Support-part ownership, supply-pin choice, decap coverage, schematic pin roles and
panel seams on a joined contour (BC_Player MCP_ISSUES #33, #37, #41 and wishlist), on
plain data with pcbnew stubbed. Real-board behaviour: test_placement_real.py."""

import pytest

pytestmark = pytest.mark.unit

from commands import placement_geom as pg  # noqa: E402


def _part(ref, pads, sheet="s", pad_count=None):
    out = {
        "ref": ref,
        "sheet": sheet,
        "side": "F",
        "pads": [],
        "padCount": pad_count or len(pads),
    }
    for pad in pads:
        num, net, x, y = pad[:4]
        extra = pad[4] if len(pad) > 4 else {}
        out["pads"].append({"num": str(num), "net": net, "x": x, "y": y, **extra})
    return out


def _tca(ref="U803", x=0.0, y=0.0, types=True, names=True):
    """TCA9555-like: pin 21 (A0 strap) and pin 24 (VCC) both on +3V3_UI, pin 12 GND."""

    def meta(t, n):
        d = {}
        if types:
            d["pinType"] = t
        if names:
            d["pinName"] = n
        return d

    pads = [
        (21, "+3V3_UI", x - 3, y, meta("input", "A0")),
        (24, "+3V3_UI", x + 3, y - 4, meta("power_in", "VCC")),
        (12, "GND", x - 3, y + 4, meta("power_in", "VSS")),
        (22, "SCL", x + 3, y + 1, meta("input", "SCL")),
        (23, "SDA", x + 3, y + 2, meta("bidirectional", "SDA")),
        (1, "INT", x - 3, y - 4, meta("open_collector", "~{INT}")),
        (2, "A1", x - 3, y - 3, meta("input", "A1")),
        (3, "A2", x - 3, y - 2, meta("input", "A2")),
    ]
    return _part(ref, pads)


# ---------------------------------------------------------------- supply pins (#33)


def test_supply_pins_prefers_power_in_over_strap():
    ic = _tca()
    assert [p["num"] for p in pg.supply_pins(ic, "+3V3_UI")] == ["24"]


def test_supply_pins_falls_back_to_names_then_everything():
    by_name = _tca(types=False)
    assert [p["num"] for p in pg.supply_pins(by_name, "+3V3_UI")] == ["24"]
    bare = _tca(types=False, names=False)
    assert sorted(p["num"] for p in pg.supply_pins(bare, "+3V3_UI")) == ["21", "24"]


def test_pin_role_rank_names():
    for name in ("VCC", "VDD", "AVDD", "DVDD", "VIN", "VBAT", "VDDIO", "IOVDD", "PVIN", "VIO"):
        assert pg.pin_role_rank({"pinName": name}) == 1, name
    for name in ("VSS", "VOUT", "A0", "SDA", "VREF", "~{RESET}"):
        assert pg.pin_role_rank({"pinName": name}) == 3, name
    assert pg.pin_role_rank({"pinType": "power_in", "pinName": "A0"}) == 0
    assert pg.pin_role_rank({"pinType": "passive", "pinName": "VCC"}) == 3
    assert pg.pin_role_rank({}) == 2


def test_measure_link_uses_supply_pin_not_strap():
    ic = _tca()
    cap = _part("C801", [(1, "+3V3_UI", -4, 0), (2, "GND", -5, 0)])  # right at the A0 pin
    parts = [ic, cap]
    link = pg.support_links(parts)[0]
    m = pg.measure_link(link, {p["ref"]: p for p in parts}, "U803")
    assert m["pin"] == "24"
    assert m["distanceMm"] == pytest.approx(((3 + 4) ** 2 + 4**2) ** 0.5, abs=1e-3)


# ---------------------------------------------------------------- ownership (#41)


def _rail_board(cap_xy, cap_ref="C125"):
    """U103 (big, 40 pins) and U104 (8 pins) share +5V; one cap on +5V."""
    big = _part(
        "U103",
        [(1, "+5V", 0, 0, {"pinType": "power_in"}), (2, "GND", 0, 1)]
        + [(n, f"S{n}", 0, n) for n in range(3, 41)],
    )
    small = _part(
        "U104",
        [(1, "+5V", 30, 0, {"pinType": "power_in"}), (2, "GND", 30, 1)]
        + [(n, f"T{n}", 30, n) for n in range(3, 9)],
    )
    cx, cy = cap_xy
    cap = _part(cap_ref, [(1, "+5V", cx, cy), (2, "GND", cx + 1, cy)])
    parts = [big, small, cap]
    links = pg.support_links(parts)
    return parts, {p["ref"]: p for p in parts}, links


def test_cap_next_to_small_ic_stays_with_it():
    parts, by_ref, links = _rail_board((28, 0))  # 2 mm from U104 pin 1
    owners = pg.assign_owners(links, by_ref, 4.0)
    assert owners["C125"] == {"ic": "U104", "basis": "withinLimit"}
    # even with respectCurrentOwner false, a cap within the limit is never taken
    owners = pg.assign_owners(links, by_ref, 4.0, respect_current=False)
    assert owners["C125"]["ic"] == "U104"
    assert pg.held_by_other(links[0], by_ref, "U103", 4.0)["ic"] == "U104"


def test_nearest_ic_at_call_time_then_reference_numbering():
    parts, by_ref, links = _rail_board((8, 0))  # 8 mm from U103, 22 mm from U104
    assert pg.assign_owners(links, by_ref, 4.0)["C125"] == {"ic": "U103", "basis": "nearest"}
    # numbering: C125 is closer to U104 than to U103
    no = pg.assign_owners(links, by_ref, 4.0, respect_current=False)
    assert no["C125"] == {"ic": "U104", "basis": "reference"}
    # dumped far from both: numbering decides even with respectCurrentOwner
    parts, by_ref, links = _rail_board((15, 40))
    assert pg.assign_owners(links, by_ref, 4.0)["C125"] == {"ic": "U104", "basis": "reference"}


def test_reference_affinity_blocks_and_numbers():
    u101 = {"ref": "U101", "sheet": "p"}
    u102 = {"ref": "U102", "sheet": "p"}
    u201 = {"ref": "U201", "sheet": "p"}
    assert pg.reference_affinity("C144", u102, "p") < pg.reference_affinity("C144", u101, "p")
    assert pg.reference_affinity("C199", u101, "p") < pg.reference_affinity("C199", u201, "p")
    assert pg.reference_affinity("C5", {"ref": "U1", "sheet": "q"}, "p")[0] == 1


def test_audit_measures_to_owner_not_nearest_candidate():
    # C125 dumped near U103 (nearest, 3 mm) but owner override says U104: audit flags it.
    parts, by_ref, links = _rail_board((3, 0))
    owners = {"C125": {"ic": "U104", "basis": "reference"}}
    res = pg.audit_support(parts, 4.0, owners=owners)
    assert res["tooFar"] and res["tooFar"][0]["ic"] == "U104"
    assert res["tooFar"][0]["ownerBasis"] == "reference"
    # default ownership: within the limit of U103 -> fine, measured to U103
    res = pg.audit_support(parts, 4.0)
    assert not res["tooFar"] and res["checked"][0]["ic"] == "U103"
    # refs = an IC selects the parts it owns
    assert pg.audit_support(parts, 4.0, refs=["U104"])["checked"] == []


# ---------------------------------------------------------------- decap coverage


def test_decap_coverage_finds_ic_whose_cap_sits_elsewhere():
    u803 = _tca("U803", 0, 0)
    u804 = _tca("U804", 50, 0)
    u805 = _tca("U805", 100, 0)
    parts = [
        u803,
        u804,
        u805,
        _part("C808", [(1, "+3V3_UI", 4, -4), (2, "GND", 5, -4)]),  # U803's VCC cap
        _part("C809", [(1, "+3V3_UI", 2, -5), (2, "GND", 1, -5)]),  # meant for U804
        _part("C900", [(1, "SCL", 60, 0), (2, "GND", 61, 0)]),  # not on a supply net
    ]
    for p in (u805,):
        for pad in p["pads"]:
            if pad["net"] == "+3V3_UI":
                pad["net"] = "+1V8"  # U805 has no cap at all
    rows = pg.decap_coverage(parts)
    assert [(r["ic"], r["pin"]) for r in rows] == [("U805", "24"), ("U804", "24"), ("U803", "24")]
    assert rows[0]["cap"] is None and rows[0]["distanceMm"] is None
    u804_row = rows[1]
    assert u804_row["cap"] in ("C808", "C809")
    assert u804_row["distanceMm"] > 40
    assert u804_row["capNearerTo"] == "U803"
    assert rows[2]["distanceMm"] < 2 and "capNearerTo" not in rows[2]
    assert rows[2]["pinName"] == "VCC"
    only = pg.decap_coverage(parts, refs=["U804"])
    assert [r["ic"] for r in only] == ["U804"]


def test_decap_coverage_without_pin_data_uses_net_names():
    ic = _tca(types=False, names=False)
    parts = [ic, _part("C1", [(1, "+3V3_UI", 0, 0), (2, "GND", 1, 0)])]
    rows = pg.decap_coverage(parts)
    assert sorted(r["pin"] for r in rows) == ["21", "24"]  # both +3V3_UI pins


# ---------------------------------------------------------------- schematic pin roles

_SCH = """(kicad_sch (version 20250114) (generator "eeschema")
  (lib_symbols
    (symbol "Interface_Expansion:TCA9555PWR"
      (symbol "TCA9555PWR_0_1" (rectangle (start 0 0) (end 1 1)))
      (symbol "TCA9555PWR_1_1"
        (pin input line (at 0 0 0) (length 2.54) (name "A0" (effects)) (number "21" (effects)))
        (pin power_in line (at 0 0 0) (length 2.54) (name "VCC" (effects)) (number "24" (effects)))
      )
    )
    (symbol "Device:C"
      (symbol "C_1_1"
        (pin passive line (at 0 0 0) (length 1) (name "~" (effects)) (number "1" (effects)))
        (pin passive line (at 0 0 0) (length 1) (name "~" (effects)) (number "2" (effects)))
      )
    )
  )
  (symbol (lib_id "Interface_Expansion:TCA9555PWR") (at 10 10 0) (unit 1)
    (property "Reference" "U?" (at 0 0 0))
    (pin "21" (uuid "a")) (pin "24" (uuid "b"))
    (instances (project "P" (path "/root/sheet1" (reference "U803") (unit 1))
                            (path "/root/sheet2" (reference "U903") (unit 1))))
  )
  (symbol (lib_id "Device:C") (at 20 10 0) (unit 1)
    (property "Reference" "C801" (at 0 0 0))
  )
  (symbol (lib_id "power:+3V3") (at 30 10 0) (unit 1)
    (property "Reference" "#PWR01" (at 0 0 0))
  )
)
"""


def test_parse_sheet_reads_pin_types_per_reference():
    import sexpdata
    from commands.schematic_pin_roles import parse_sheet

    roles = parse_sheet(sexpdata.loads(_SCH))
    assert roles["U803"]["24"] == {"type": "power_in", "name": "VCC"}
    assert roles["U803"]["21"]["type"] == "input"
    assert roles["U903"]["24"]["type"] == "power_in"  # second instance of the sheet
    assert roles["C801"]["1"]["type"] == "passive"
    assert not any(r.startswith("#") for r in roles) and "U?" not in roles


def test_annotate_parts_from_sibling_schematic(tmp_path):
    from commands.schematic_pin_roles import annotate_parts, root_schematic_for

    board = tmp_path / "p.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    (tmp_path / "p.kicad_sch").write_bytes(_SCH.encode("utf-8"))
    assert root_schematic_for(str(board)) == tmp_path / "p.kicad_sch"
    ic = _tca(types=False, names=False)
    src = annotate_parts([ic], str(board))
    assert src == "schematic"
    pads = {p["num"]: p for p in ic["pads"]}
    assert pads["24"]["pinType"] == "power_in" and pads["24"]["pinName"] == "VCC"
    assert pads["21"]["pinType"] == "input"
    assert [p["num"] for p in pg.supply_pins(ic, "+3V3_UI")] == ["24"]
    typed = _tca()
    assert annotate_parts([typed], str(board)) == "board"
    assert annotate_parts([_tca(types=False)], str(tmp_path / "missing.kicad_pcb")) == "none"


# ---------------------------------------------------------------- panel seams (#37, ignoreNets)

# Two 50 x 30 boards, 2 mm apart, already joined by tabs at x 10..14 and 36..40: one outer
# contour plus the enclosed slot between the tabs as a hole.
_OUTER = [
    (0, 0), (50, 0), (50, 30), (40, 30), (40, 32), (50, 32), (50, 62), (0, 62), (0, 32),
    (10, 32), (10, 30), (0, 30),
]  # fmt: skip
_SLOT = [(14, 30), (36, 30), (36, 32), (14, 32)]


def test_seams_in_joined_outline_and_existing_tabs():
    from commands.panelize import seams_between, seams_in_outline

    contours = [(_OUTER, [_SLOT])]
    assert seams_between([_OUTER]) == []  # one piece: the bbox method finds nothing
    seams = seams_in_outline(contours, 10.0, 4.0)
    assert len(seams) == 1
    s = seams[0]
    assert (s["axis"], s["c0"], s["c1"], s["s0"], s["s1"]) == ("h", 30, 32, 0, 50)
    assert s["bridges"] == [(10, 14), (36, 40)]


def test_seams_in_outline_separate_boards_matches_bbox_method():
    from commands.panelize import seams_between, seams_in_outline

    top = [(0, 0), (100, 0), (100, 40), (0, 40)]
    bottom = [(0, 42), (60, 42), (60, 80), (0, 80)]
    a = seams_in_outline([(top, []), (bottom, [])])
    b = seams_between([top, bottom])
    assert [(s["axis"], s["c0"], s["c1"], s["s0"], s["s1"]) for s in a] == [
        (s["axis"], s["c0"], s["c1"], s["s0"], s["s1"]) for s in b
    ]
    assert a[0]["bridges"] == []
    # a vertical seam between side-by-side boards
    left = [(0, 0), (20, 0), (20, 30), (0, 30)]
    right = [(23, 5), (40, 5), (40, 30), (23, 30)]
    v = seams_in_outline([(left, []), (right, [])], 10.0, 4.0)
    assert [(s["axis"], s["c0"], s["c1"], s["s0"], s["s1"]) for s in v] == [("v", 20, 23, 5, 30)]


def test_analyze_seam_existing_tabs_ignored_nets():
    from commands.panelize import analyze_seam, seams_in_outline, tab_opts

    contours = [(_OUTER, [_SLOT])]
    seam = seams_in_outline(contours)[0]
    opts = tab_opts({})
    obstacles = [
        # GND stitching via right at the second tab, ignored -> reported in wouldRemove
        {"label": "via GND", "kind": "copper", "bbox": (37.7, 29.3, 38.3, 29.9),
         "ignored": True, "uuid": "v-1", "net": "GND", "at": [38.0, 29.6]},
        # a part courtyard over the first tab
        {"label": "J1 courtyard", "kind": "courtyard", "bbox": (9, 26, 13, 29.8)},
    ]  # fmt: skip
    rep = analyze_seam(seam, [_OUTER, _SLOT], obstacles, opts)
    tabs = {t["centreMm"]: t for t in rep["existingTabs"]}
    assert tabs[12.0]["clear"] is False and tabs[12.0]["blockedBy"] == ["J1 courtyard"]
    assert tabs[38.0]["clear"] is True  # the ignored via does not block
    assert rep["edgeCoverageMm"] == pytest.approx(50.0)  # tabs count as edge
    assert any(abs(t - 38.0) < 1.0 for t in rep["tabs"])  # a tab over the ignored via
    assert rep["wouldRemove"][0]["uuid"] == "v-1"
    rep2 = analyze_seam(seam, [_OUTER, _SLOT], [dict(obstacles[0], ignored=False)], opts)
    assert any(b["item"] == "via GND" for b in rep2["blockers"])
    assert all(abs(t - 38.0) >= 2.0 for t in rep2["tabs"])


def test_wouldremove_lists_ignored_items_under_suggested_tabs():
    from commands.panelize import analyze_seam, tab_opts

    seam = {"axis": "h", "c0": 40, "c1": 42, "s0": 0, "s1": 20}
    top = [(0, 0), (20, 0), (20, 40), (0, 40)]
    bottom = [(0, 42), (20, 42), (20, 80), (0, 80)]
    vias = [
        {"label": "via GND", "kind": "copper", "bbox": (x - 0.3, 39.2, x + 0.3, 39.8),
         "ignored": True, "uuid": f"v{x}", "net": "GND"}
        for x in (2, 6, 10, 14, 18)
    ]  # fmt: skip
    opts = tab_opts({"tabsPerSeam": 1})
    rep = analyze_seam(seam, [top, bottom], vias, opts)
    assert rep["tabs"] == [10.0]
    assert [e["uuid"] for e in rep["wouldRemove"]] == ["v10"]
    assert rep["wouldRemove"][0]["tabs"] == [10.0]
    blocked = analyze_seam(seam, [top, bottom], [dict(v, ignored=False) for v in vias], opts)
    assert blocked["tabs"] == []


def test_mouse_bite_and_ignored_net_matching(monkeypatch):
    from commands import panelize

    hole = {"npth": True, "w": 0.5, "h": 0.5}
    mb = {"ref": "MB3", "pads": [hole, hole]}
    named = {"ref": "X1", "fpName": "MouseBite_3mm", "pads": [hole]}
    anon = {"ref": "H9", "pads": [hole, hole, hole], "basis": "pads", "attributes": 8}
    real_hole = {"ref": "H1", "pads": [dict(hole, w=3.2, h=3.2)], "basis": "courtyard"}
    monkeypatch.setattr(panelize.pb, "excluded_from_bom", lambda p: bool(p.get("attributes")))
    assert panelize.is_mouse_bite(mb) and panelize.is_mouse_bite(named)
    assert panelize.is_mouse_bite(anon)
    assert not panelize.is_mouse_bite(real_hole)
    assert not panelize.is_mouse_bite(dict(anon, attributes=0))
    assert panelize.net_ignored("GND", ["GND"])
    assert panelize.net_ignored("/sub/GND", ["GND"])
    assert panelize.net_ignored("B2_GND", ["GND"])
    assert panelize.net_ignored("AGND", ["*GND"])
    assert not panelize.net_ignored("HP_GND", ["GND"])
    assert not panelize.net_ignored("GND", [])


def test_slot_between_neighbouring_tabs_is_not_a_seam():
    from commands.panelize import seams_in_outline

    outer = [
        (0, 0), (50, 0), (50, 30), (22, 30), (22, 36), (50, 36), (50, 66), (0, 66), (0, 36),
        (10, 36), (10, 30), (0, 30),
    ]  # fmt: skip
    slot = [(14, 30), (18, 30), (18, 36), (14, 36)]  # 4 x 6 mm between tabs 10-14, 18-22
    seams = seams_in_outline([(outer, [slot])], 10.0, 4.0)
    assert [(s["axis"], s["c0"], s["c1"]) for s in seams] == [("h", 30, 36)]
    assert seams[0]["bridges"] == [(10, 14), (18, 22)]
