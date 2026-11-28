"""Support-part ownership by schematic numbering (wishlist: decap_coverage /
check_support_proximity name the misplaced cap) and place_supporting_parts failure reasons
(MCP_ISSUES #47), on plain data with pcbnew stubbed. Real boards: test_placement_real.py."""

import pytest

pytestmark = pytest.mark.unit

from commands import placement_geom as pg  # noqa: E402


def _part(ref, pads, sheet="audio", path=None):
    out = {"ref": ref, "sheet": sheet, "side": "F", "pads": [], "padCount": len(pads)}
    if path is not None:
        out["sheetPath"] = path
    for pad in pads:
        num, net, x, y = pad[:4]
        extra = pad[4] if len(pad) > 4 else {}
        out["pads"].append({"num": str(num), "net": net, "x": x, "y": y, **extra})
    return out


def _opamp(ref, x, sheet="audio", path=None, rail="+VA", vplus_type="power_in"):
    """SOIC-8 op-amp: pin 8 V+ on the rail, pin 4 on -VA, the rest private signals."""
    pads = [(8, rail, x + 2, 0, {"pinType": vplus_type, "pinName": "V+"})]
    pads.append((4, "-VA", x - 2, 3, {"pinType": "power_in", "pinName": "V-"}))
    pads += [(n, f"{ref}_S{n}", x - 2, n * 0.5, {"pinType": "input"}) for n in (1, 2, 3, 5, 6, 7)]
    return _part(ref, pads, sheet, path)


def _cap(ref, net, x, y, sheet="audio", path=None):
    return _part(ref, [(1, net, x, y), (2, "GND", x + 1, y)], sheet, path)


def _va_board(c534_at=(31.0, 0.0)):
    """U504 at x=30, U505 at x=70 share +VA on one sheet. C528/C529 sit at U504 (their IC);
    C534/C535 (numbered for U505) were dropped at U504 too -- the BC_Player case."""
    parts = [
        _opamp("U504", 30),
        _opamp("U505", 70),
        _cap("C528", "+VA", 32.5, -1.0),
        _cap("C529", "+VA", 32.5, 1.0),
        _cap("C534", "+VA", *c534_at),
        _cap("C535", "+VA", c534_at[0], c534_at[1] + 2),
    ]
    by_ref = {p["ref"]: p for p in parts}
    return parts, by_ref, pg.support_links(parts)


# ---------------------------------------------------------------- numbering intent


def test_split_by_gaps_only_when_unambiguous():
    assert pg._split_by_gaps([528, 529, 534, 535], 2) == [[528, 529], [534, 535]]
    assert pg._split_by_gaps([408, 409, 410, 419], 2) == [[408, 409, 410], [419]]
    assert pg._split_by_gaps([1, 2, 4], 2) is None  # gap 2: too small to mean anything
    assert pg._split_by_gaps([1, 2, 3, 4, 5, 6], 2) is None  # evenly spaced
    assert pg._split_by_gaps([1, 5, 9, 13], 2) is None  # tie between the cut and the rest
    assert pg._split_by_gaps([10], 2) is None  # fewer caps than ICs
    assert pg._split_by_gaps([503, 504, 511, 520], 3) == [[503, 504], [511], [520]]


def test_numbering_takes_misplaced_run_from_the_ic_it_sits_at():
    parts, by_ref, links = _va_board()
    intent = pg.numbering_intent(links, by_ref)
    assert {r: intent[r]["ic"] for r in intent} == {
        "C528": "U504", "C529": "U504", "C534": "U505", "C535": "U505",
    }  # fmt: skip
    owners = pg.assign_owners(links, by_ref, 4.0)
    assert owners["C534"]["ic"] == "U505" and owners["C534"]["basis"] == "numbering"
    assert "C528..C529 | C534..C535" in owners["C534"]["evidence"]
    assert owners["C528"]["ic"] == "U504"
    # the old behaviour: position first
    old = pg.assign_owners(links, by_ref, 4.0, by_numbering=False)
    assert old["C534"] == {"ic": "U504", "basis": "withinLimit"}
    res = pg.audit_support(parts, 4.0)
    far = {m["part"]: m for m in res["tooFar"]}
    assert set(far) == {"C534", "C535"}
    assert far["C534"]["ic"] == "U505" and far["C534"]["pin"] == "8"
    assert far["C534"]["ownerBasis"] == "numbering" and "U505's run" in far["C534"]["ownerEvidence"]
    assert not pg.audit_support(parts, 4.0, by_numbering=False)["tooFar"]


def test_numbering_does_not_steal_shared_bulk_cap_when_run_is_in_place():
    """C503 (bulk at the ferrite bead) is numbered with U501's C504, but C504 serves U501
    and C503 sits at U502: it stays U502's (MCP_ISSUES #41: never steal without clear
    evidence)."""
    parts = [
        _opamp("U501", 0, rail="+3V3_DACD"),
        _opamp("U502", 40, rail="+3V3_DACD"),
        _opamp("U503", 80, rail="+3V3_DACD"),
        _cap("C503", "+3V3_DACD", 43.0, 0.0),
        _cap("C504", "+3V3_DACD", 3.0, 0.0),
        _cap("C511", "+3V3_DACD", 42.5, 1.5),
        _cap("C520", "+3V3_DACD", 83.0, 0.0),
    ]
    by_ref = {p["ref"]: p for p in parts}
    links = pg.support_links(parts)
    assert pg.numbering_intent(links, by_ref)["C503"]["ic"] == "U501"
    owners = pg.assign_owners(links, by_ref, 4.0)
    assert owners["C503"] == {"ic": "U502", "basis": "withinLimit"}
    assert owners["C504"]["ic"] == "U501" and owners["C520"]["ic"] == "U503"
    # once C504 is gone from U501 too, the run is misplaced and C503 goes home
    by_ref["C504"]["pads"][0].update(x=60.0)
    by_ref["C504"]["pads"][1].update(x=61.0)
    links = pg.support_links(parts)
    assert pg.assign_owners(links, by_ref, 4.0)["C503"]["ic"] == "U501"


def test_numbering_ambiguous_or_driven_net_falls_back_to_position():
    parts, by_ref, links = _va_board()
    for p in parts:  # renumber the caps evenly: no clear runs
        p["ref"] = {"C528": "C1", "C529": "C2", "C534": "C3", "C535": "C4"}.get(p["ref"], p["ref"])
    by_ref = {p["ref"]: p for p in parts}
    links = pg.support_links(parts)
    assert pg.numbering_intent(links, by_ref) == {}
    assert pg.assign_owners(links, by_ref, 4.0)["C3"]["basis"] == "withinLimit"
    # a regulator output on the net (power_out): its output caps may be any of them
    parts, by_ref, links = _va_board()
    parts.append(_opamp("U506", 120, vplus_type="power_out"))
    by_ref = {p["ref"]: p for p in parts}
    links = pg.support_links(parts)
    assert pg.numbering_intent(links, by_ref) == {}


def test_numbering_block_names_the_one_ic_of_the_sheet_block():
    parts = [
        _opamp("U104", 0, sheet="power", rail="+5V"),
        _opamp("U201", 50, sheet="power", rail="+5V"),
        _cap("C125", "+5V", 52.0, 0.0, sheet="power"),  # dropped at U201
        _cap("C126", "+5V", 3.0, 0.0, sheet="power"),
        _cap("C205", "+5V", 53.0, 0.0, sheet="power"),
    ]
    by_ref = {p["ref"]: p for p in parts}
    links = pg.support_links(parts)
    intent = pg.numbering_intent(links, by_ref)
    assert intent["C125"]["ic"] == "U104" and "1xx" in intent["C125"]["evidence"]
    assert intent["C205"]["ic"] == "U201"
    # C126 (same run) is in place at U104, so C125 is not taken from U201
    assert pg.assign_owners(links, by_ref, 4.0)["C125"]["ic"] == "U201"
    by_ref["C126"]["pads"][0].update(x=90.0)
    by_ref["C126"]["pads"][1].update(x=91.0)
    links = pg.support_links(parts)
    assert pg.assign_owners(links, by_ref, 4.0)["C125"]["ic"] == "U104"


def test_sheet_instance_path_separates_two_instances_of_one_sheet():
    """Two instances of one sheet file share the sheet name in some boards; the board path
    tells them apart, so U2's cap is not offered to U1."""
    parts = [
        _opamp("U1", 0, sheet="amp", path="/a"),
        _opamp("U2", 40, sheet="amp", path="/b"),
        _cap("C1", "+VA", 3.0, 0.0, sheet="amp", path="/a"),
        _cap("C2", "+VA", 3.0, 2.0, sheet="amp", path="/b"),  # U2's, dropped at U1
    ]
    links = {lk["ref"]: lk for lk in pg.support_links(parts)}
    assert links["C1"]["candidates"] == ["U1"]
    assert links["C2"]["candidates"] == ["U2"] and links["C2"]["sameSheet"]
    res = pg.audit_support(parts, 4.0)
    assert [m["part"] for m in res["tooFar"]] == ["C2"] and res["tooFar"][0]["ic"] == "U2"
    assert pg.sheet_key({"sheet": "amp"}) == "amp"
    assert pg.sheet_key({"sheet": "amp", "sheetPath": "/x"}) == "/x"


# ---------------------------------------------------------------- suggested moves


def test_suggested_moves_and_place_calls():
    from commands.placement import PlacementCommands

    parts, by_ref, links = _va_board()
    res = pg.audit_support(parts, 4.0)
    moves = PlacementCommands._suggested_moves(
        res["tooFar"], {lk["ref"]: lk for lk in links}, by_ref
    )
    mv = {m["cap"]: m for m in moves}
    assert set(mv) == {"C534", "C535"}
    c534 = mv["C534"]
    assert (c534["intendedIc"], c534["pin"], c534["net"]) == ("U505", "8", "+VA")
    assert c534["nearestIcNow"] == "U504" and c534["nearestIcNowMm"] < 4
    assert c534["currentDistanceMm"] > 30
    assert "schematic numbering" in c534["reason"] and "U504" in c534["reason"]
    calls = PlacementCommands._place_calls(moves)
    assert calls == [{"ic": "U505", "refs": ["C534", "C535"]}]


# ---------------------------------------------------------------- #47 failure reasons


def _cmds():
    from commands.placement import PlacementCommands

    return PlacementCommands(lambda: None)


def _local(w=1.82, h=0.92, ref="C534"):
    """A 0402-like part at rotation 0: courtyard w x h, pads 1 (+VA) and 2 (GND)."""
    return {
        "ref": ref,
        "shape": pg.Shape.rect(-w / 2, -h / 2, w / 2, h / 2),
        "pads": [("+VA", (-0.5, 0.0)), ("GND", (0.5, 0.0))],
        "half": [(0.3, 0.3), (0.3, 0.3)],
    }


_LINK = {"ref": "C534", "kind": "decoupling", "net": "+VA", "nets": ["+VA"], "pads": {}}
_IC = {"ref": "U505", "pads": [{"num": "8", "net": "+VA", "x": 30.0, "y": 50.0}]}


def _search(cmds, zone, idx=None, copper=None, max_dist=10.0, rotations=(0, 90, 180, 270)):
    step = 0.25
    offsets = pg.spiral_offsets(step, max_dist)
    area = [pg.g.rect_polygon(*zone)]
    idx = idx or pg.SpatialIndex()
    args = (_local(), list(rotations), (30.0, 50.0))
    best = cmds._best_spot(*args, _LINK, _IC, offsets, step, idx, 0.1, area, copper, zone_box=zone)
    diag = None
    if best is None:
        diag = cmds._diagnose_spot(*args, offsets, step, idx, 0.1, area, copper, zone, max_dist)
    return best, diag


def test_zone_too_small_names_both_sizes():
    best, diag = _search(_cmds(), (29.0, 49.0, 30.5, 49.8))  # 1.5 x 0.8 mm
    assert best is None
    assert diag["reasonCode"] == "zoneTooSmall"
    assert diag["zoneSizeMm"] == [1.5, 0.8]
    assert diag["courtyardSizeMm"]["0"] == [1.82, 0.92]
    assert "1.50 x 0.80" in diag["reason"] and "1.82 x 0.92" in diag["reason"]


def test_zone_between_grid_points_is_searched_off_grid():
    # 0.92 x 1.82 at 90 deg in a 1.75 x 1.9 mm zone: the y range of the origin is
    # [51.76, 51.84], which holds no 0.25 mm grid position -- used to fail silently.
    zone = (29.75, 50.85, 31.5, 52.75)
    best, diag = _search(_cmds(), zone)
    assert diag is None and best is not None
    _, x, y, rot, shape = best
    assert rot in (90.0, 270.0)
    assert shape.inside([pg.g.rect_polygon(*zone)])
    assert 51.76 - 1e-6 <= y <= 51.84 + 1e-6


def test_zone_out_of_reach():
    best, diag = _search(_cmds(), (60.0, 60.0, 65.0, 65.0), max_dist=5.0)
    assert best is None and diag["reasonCode"] == "zoneOutOfReach"
    assert diag["zoneDistanceMm"] > 30


def test_courtyard_blocked_names_the_blocker():
    zone = (29.0, 49.0, 32.0, 51.5)
    idx = pg.SpatialIndex()
    idx.add("U505", pg.Shape.rect(28.0, 48.5, 33.0, 51.2))  # covers most of the zone
    best, diag = _search(_cmds(), zone, idx=idx)
    assert best is None and diag["reasonCode"] == "courtyard"
    spot = diag["bestRejectedSpot"]
    assert spot["blockedBy"] == ["U505"] and spot["overlapMm2"] > 0
    assert {"x", "y", "rotation", "pinDistanceMm"} <= set(spot)
    assert "U505" in diag["reason"]


def test_copper_blocked_names_the_net():
    class Copper:
        items = [("U505_OA", None, ("seg", (0, 0), (1, 1), 0.1), (0, 0, 1, 1))]

        def conflicts(self, part, dx, dy):
            return {0}

    zone = (29.0, 49.0, 32.0, 51.5)
    best, diag = _search(_cmds(), zone, copper=Copper())
    assert best is None and diag["reasonCode"] == "copper"
    assert diag["bestRejectedSpot"]["blockedBy"] == ["track (U505_OA)"]
    assert diag["bestRejectedSpot"]["copperItems"] == 1
    assert "U505_OA" in diag["reason"] and diag["rejected"]["copper"] > 0
