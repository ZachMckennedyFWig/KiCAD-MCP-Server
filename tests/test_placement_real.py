"""Real-pcbnew tests for the placement, DRC-exclusion and panel tools.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_placement_real.py
"""

import hashlib
import json
import os
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _lib(lib: str) -> str:
    for base in (
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    ):
        if base and (Path(base) / f"{lib}.pretty").is_dir():
            return str(Path(base) / f"{lib}.pretty")
    pytest.skip(f"KiCad footprint library {lib} not found")


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _outline(pcbnew, board, x0, y0, x1, y1):
    for a, b in [
        ((x0, y0), (x1, y0)),
        ((x1, y0), (x1, y1)),
        ((x1, y1), (x0, y1)),
        ((x0, y1), (x0, y0)),
    ]:
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(_v(pcbnew, *a))
        s.SetEnd(_v(pcbnew, *b))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(pcbnew.FromMM(0.1))
        board.Add(s)


def _build(pcbnew, tmp_path, name="t.kicad_pcb", extra=()):
    """50 x 30 mm board: U1 (SOIC-8) at (15, 15); C1 decap of +3V3 far away at (40, 25);
    C2 decap already next to U1; R1 overlapping C1; a GND stub + via on U1 pin 4."""
    from utils.footprint_swap import load_library_footprint

    soic = load_library_footprint(_lib("Package_SO"), "SOIC-8_3.9x4.9mm_P1.27mm")
    cap = _lib("Capacitor_SMD")
    res = _lib("Resistor_SMD")
    board = pcbnew.BOARD()
    _outline(pcbnew, board, 0, 0, 50, 30)
    nets = {}
    for n in ("+3V3", "GND", "SIG", "OUT"):
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        nets[n] = item
    soic.SetReference("U1")
    soic.SetPosition(_v(pcbnew, 15, 15))
    board.Add(soic)
    for pad in soic.Pads():
        pad.SetNet(
            nets[{"8": "+3V3", "4": "GND", "1": "SIG", "5": "OUT"}.get(pad.GetNumber(), "OUT")]
        )
    placements = [
        ("C1", cap, "C_0603_1608Metric", 40, 25, {"1": "+3V3", "2": "GND"}),
        ("C2", cap, "C_0603_1608Metric", 18.5, 11, {"1": "+3V3", "2": "GND"}),
        ("R1", res, "R_0603_1608Metric", 40.5, 25, {"1": "SIG", "2": "OUT"}),
    ] + list(extra)
    for ref, lib, fpname, x, y, padnets in placements:
        fp = load_library_footprint(lib, fpname)
        fp.SetReference(ref)
        fp.SetPosition(_v(pcbnew, x, y))
        board.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(nets[padnets[pad.GetNumber()]])
    pin4 = [p for p in soic.Pads() if p.GetNumber() == "4"][0].GetPosition()
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(pin4)
    t.SetEnd(pcbnew.VECTOR2I(pin4.x, pin4.y + pcbnew.FromMM(2)))
    t.SetWidth(pcbnew.FromMM(0.25))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(nets["GND"])
    board.Add(t)
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(pcbnew.VECTOR2I(pin4.x, pin4.y + pcbnew.FromMM(2)))
    via.SetWidth(pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetNet(nets["GND"])
    board.Add(via)
    path = tmp_path / name
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path)), path


def _routes(board):
    from commands.placement_routes import placement_routes

    return placement_routes(lambda: board)


def _pos(board, ref):
    p = board.FindFootprintByReference(ref).GetPosition()
    return round(p.x / 1e6, 4), round(p.y / 1e6, 4)


def _sig(board):
    h = hashlib.md5()
    for f in board.GetFootprints():
        h.update(
            f"{f.GetReference()}{f.GetPosition().x},{f.GetPosition().y},{f.GetOrientationDegrees()}".encode()
        )
    for t in board.GetTracks():
        h.update(f"{t.GetStart().x},{t.GetStart().y},{t.GetEnd().x},{t.GetEnd().y}".encode())
    return h.hexdigest()


# ------------------------------------------------------------------ audit / placement


def test_support_proximity_flags_far_decap(pcbnew, tmp_path):
    board, _ = _build(pcbnew, tmp_path)
    res = _routes(board)["check_support_proximity"]({})
    assert res["success"]
    far = {m["part"]: m for m in res["tooFar"]}
    assert set(far) == {"C1"}
    assert far["C1"]["ic"] == "U1" and far["C1"]["net"] == "+3V3" and far["C1"]["pin"] == "8"


def test_place_supporting_parts_brings_decap_home(pcbnew, tmp_path):
    board, _ = _build(pcbnew, tmp_path)
    r = _routes(board)
    dry = r["place_supporting_parts"]({"ic": "U1", "dryRun": True})
    assert dry["placedCount"] == 2 and _pos(board, "C1") == (40, 25)  # C1 and R1 (local)
    res = r["place_supporting_parts"]({"ic": "U1", "kinds": ["decoupling"]})
    assert res["success"] and [p["ref"] for p in res["placed"]] == ["C1"]
    assert res["placed"][0]["padToPinMm"] < 3.0
    assert res["supportAudit"]["tooFarCount"] == 0
    # no courtyard overlap with U1 / C2 after placement
    over = r["resolve_overlaps"]({"refs": ["C1"], "dryRun": True})
    assert not [u for u in over["unresolved"] if "C1" in u["refs"]]


def test_resolve_overlaps_moves_smaller_part_and_audits(pcbnew, tmp_path):
    board, _ = _build(pcbnew, tmp_path)
    r = _routes(board)
    res = r["resolve_overlaps"]({"maxMoveMm": 5})
    assert res["success"] and res["unresolvedCount"] == 0
    assert {m["ref"] for m in res["moved"]} & {"C1", "R1"}
    assert "supportAudit" in res
    again = r["resolve_overlaps"]({"dryRun": True})
    assert again["movedCount"] == 0 and again["unresolvedCount"] == 0


def test_find_free_space_clear_of_courtyards(pcbnew, tmp_path):
    board, _ = _build(pcbnew, tmp_path)
    res = _routes(board)["find_free_space"](
        {"width": 5, "height": 5, "near": "U1", "clearanceMm": 0.5}
    )
    assert res["found"]
    from commands import placement_board as pb
    from commands import placement_geom as pg

    rect = pg.Shape.rect(*res["spot"]["bbox"])
    for p in pb.read_parts(board):
        assert not rect.overlaps(p["shape"], 0.5), p["ref"]
    assert 0 <= rect.bbox[0] and rect.bbox[2] <= 50
    none = _routes(board)["find_free_space"]({"width": 60, "height": 5})
    assert none["success"] and not none["found"]


# ------------------------------------------------------------------ transform_group


def test_transform_group_carries_fanout_and_dry_run_restores(pcbnew, tmp_path):
    board, _ = _build(pcbnew, tmp_path)
    r = _routes(board)
    before = _sig(board)
    dry = r["transform_group"](
        {"refs": ["U1", "C2"], "rotate": 90, "about": "ref:U1", "dryRun": True}
    )
    assert dry["success"] and dry["carriedCopper"] == 2
    assert _sig(board) == before
    res = r["transform_group"]({"refs": ["U1", "C2"], "rotate": 90, "about": "ref:U1"})
    assert res["success"] and res["carriedCopper"] == 2
    assert _pos(board, "U1") == (15, 15)
    assert round(board.FindFootprintByReference("U1").GetOrientationDegrees()) == 90
    # the via follows the rotated pin 4
    pin4 = [p for p in board.FindFootprintByReference("U1").Pads() if p.GetNumber() == "4"][0]
    via = [t for t in board.GetTracks() if t.Type() == pcbnew.PCB_VIA_T][0]
    track = [t for t in board.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T][0]
    assert track.GetStart() == pin4.GetPosition() or track.GetEnd() == pin4.GetPosition()
    assert via.GetPosition() in (track.GetStart(), track.GetEnd())
    back = r["transform_group"]({"refs": ["U1", "C2"], "rotate": -90, "about": "ref:U1"})
    assert back["success"] and _sig(board) == before


def test_transform_group_translate_reports_new_overlap(pcbnew, tmp_path):
    board, _ = _build(pcbnew, tmp_path)
    res = _routes(board)["transform_group"](
        {"refs": ["C2"], "translate": {"dx": 21.5, "dy": 14}, "rejectOnCollision": True}
    )
    assert not res["success"] and res["newOverlapsCount"] >= 1
    assert _pos(board, "C2") == (18.5, 11)  # undone


# ------------------------------------------------------------------ orientation / mechanical


def test_footprint_orientation_usb_c(pcbnew, tmp_path):
    from utils.footprint_swap import load_library_footprint

    board, path = _build(pcbnew, tmp_path)
    for ref, rot, x, y in (("J1", 0, 25, 25), ("J2", 180, 35, 6)):
        fp = load_library_footprint(_lib("Connector_USB"), "USB_C_Receptacle_HRO_TYPE-C-31-M-12")
        fp.SetReference(ref)
        fp.SetPosition(_v(pcbnew, x, y))
        fp.SetOrientationDegrees(rot)
        board.Add(fp)
    res = _routes(board)["footprint_orientation"]({"refs": ["J1", "J2"]})
    by = {f["ref"]: f for f in res["footprints"]}
    assert by["J1"]["facingAtRotation0"] == by["J2"]["facingAtRotation0"] == "down"
    assert by["J1"]["facing"] == "down" and by["J2"]["facing"] == "up"
    assert by["J2"]["facesNearestEdge"] is True


def test_check_mechanical_rules_and_storage(pcbnew, tmp_path):
    board, path = _build(pcbnew, tmp_path, extra=[])
    r = _routes(board)
    fp = board.FindFootprintByReference("C1")
    fp.SetPosition(_v(pcbnew, 49.9, 25))  # overhangs the right edge
    rules = [
        {"refs": ["U1"], "mustBeWithinMmOfEdge": {"edge": "left", "mm": 5}},
        {"refs": ["C2"], "mustBeWithinMmOfEdge": {"edge": "top", "mm": 20}},
    ]
    res = r["check_mechanical"]({"rules": rules})
    probs = {(v.get("ref"), v["problem"]) for v in res["violations"]}
    assert ("U1", "too far from edge") in probs
    assert ("C1", "courtyard crosses the board edge") in probs
    assert res["passedCount"] == 1
    stored = json.loads((tmp_path / "t.kicad_mcp.json").read_text())
    assert stored["mechanical"]["rules"] == rules
    res2 = r["check_mechanical"]({"rules": rules + [{"refs": ["C1"], "allowOverhang": True}]})
    assert "C1" in [o["ref"] for o in res2["acceptedOverhangs"]]
    res3 = r["check_mechanical"]({})  # uses the stored rules
    assert res3["violationsCount"] == 1


# ------------------------------------------------------------------ panel


def _panel_inputs(pcbnew, tmp_path):
    cap = ("C3", _lib("Capacitor_SMD"), "C_0603_1608Metric", 20, 29.0, {"1": "SIG", "2": "GND"})
    a, pa = _build(pcbnew, tmp_path, "a.kicad_pcb", extra=[cap])
    b, pb_ = _build(pcbnew, tmp_path, "b.kicad_pcb")
    return pa, pb_


def test_panelize_two_boards_with_tabs(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    pa, pb_ = _panel_inputs(pcbnew, tmp_path)
    out = tmp_path / "panel.kicad_pcb"
    res = PanelCommands(lambda: None).panelize(
        {
            "boards": [
                {"path": str(pa), "x": 0, "y": 0},
                {"path": str(pb_), "x": 0, "y": 32, "rotation": 180},
            ],
            "output": str(out),
            "rails": {"edges": ["top", "bottom"], "widthMm": 5, "gapMm": 2},
            "fiducials": {"count": 3},
            "toolingHoles": {"count": 4},
        }
    )
    assert res["success"], res
    assert res["panelSizeMm"] == [50.0, 76.0]
    assert res["boards"][1]["netsRenamed"] == 4
    assert len(res["seams"]) == 3 and res["tabs"] >= 6
    assert res["fiducials"] == 3 and res["toolingHoles"] == 4
    panel = pcbnew.LoadBoard(str(out))
    refs = [f.GetReference() for f in panel.GetFootprints()]
    assert refs.count("U1") == 2 and "MB1" in refs and "FID1" in refs and "TH1" in refs
    nets = set(panel.GetNetsByName().keys())
    assert {"GND", "B2_GND"} <= {str(n) for n in nets}
    from commands import placement_board as pbm

    assert len(pbm.outline(panel)) == 1  # one contour joined by the tabs


def test_find_panel_tabs_avoids_parts_near_seam(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    pa, pb_ = _panel_inputs(pcbnew, tmp_path)
    res = PanelCommands(lambda: None).find_panel_tabs(
        {
            "boards": [{"path": str(pa), "x": 0, "y": 0}, {"path": str(pb_), "x": 0, "y": 32}],
            "seam": {"x1": 0, "y1": 31, "x2": 50, "y2": 31},
        }
    )
    assert res["success"], res
    seam = res["seams"][0]
    assert seam["seam"]["edges"] == [30.0, 32.0]
    blocked = {b["item"] for b in seam["blockers"]}
    assert "C3 courtyard" in blocked
    assert seam["tabs"]
    for t in seam["tabs"]:
        assert not (16.0 < t < 24.0)  # C3 sits at x 18.5-21.5 right above the seam


# ------------------------------------------------------------------ supply pins / coverage


def _with_strap(pcbnew, tmp_path):
    """The test board with U1 pin 1 turned into an address strap tied to +3V3 (pin types
    on the pads, as a board synced from the schematic has them)."""
    board, path = _build(pcbnew, tmp_path)
    u1 = board.FindFootprintByReference("U1")
    v33 = board.GetNetsByName()["+3V3"]
    for pad in u1.Pads():
        if pad.GetNumber() == "1":
            pad.SetNet(v33)
            pad.SetPinType("input")
            pad.SetPinFunction("A0")
        elif pad.GetNumber() == "8":
            pad.SetPinType("power_in")
            pad.SetPinFunction("VCC")
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path)), path


def test_place_supporting_parts_serves_vcc_not_strap(pcbnew, tmp_path):
    board, _ = _with_strap(pcbnew, tmp_path)
    r = _routes(board)
    res = r["place_supporting_parts"]({"ic": "U1", "kinds": ["decoupling"], "dryRun": True})
    assert res["success"] and res["pinRoles"] == "board"
    # C2 already serves pin 8; the round-robin used to hand C1 the A0 strap (pin 1)
    assert [(p["ref"], p["pin"], p.get("pinName")) for p in res["placed"]] == [("C1", "8", "VCC")]
    over = r["place_supporting_parts"]({"ic": "U1", "refs": ["C1"], "pin": "1", "dryRun": True})
    assert over["success"] and over["placed"][0]["pin"] == "1"
    # MCP_ISSUES #65: a part that cannot be anchored is skipped, not the whole call.
    bad = r["place_supporting_parts"]({"ic": "U1", "refs": ["C1"], "pin": "4"})
    assert bad["success"] and not bad["placed"]
    assert bad["skipped"][0]["ref"] == "C1" and "GND" in bad["skipped"][0]["reason"]


def test_place_supporting_parts_list_skips_another_ics_cap(pcbnew, tmp_path):
    """A listed cap that already sits next to another IC's supply pin on the shared rail
    is not taken (respectCurrentOwner), unless asked."""
    from utils.footprint_swap import load_library_footprint

    board, path = _with_strap(pcbnew, tmp_path)
    u2 = load_library_footprint(_lib("Package_SO"), "SOIC-8_3.9x4.9mm_P1.27mm")
    u2.SetReference("U2")
    u2.SetPosition(_v(pcbnew, 30, 10))
    board.Add(u2)
    nets = board.GetNetsByName()
    for pad in u2.Pads():
        pad.SetNet(nets[{"8": "+3V3", "4": "GND"}.get(pad.GetNumber(), "OUT")])
    c4 = load_library_footprint(_lib("Capacitor_SMD"), "C_0603_1608Metric")
    c4.SetReference("C4")
    c4.SetPosition(_v(pcbnew, 33.5, 6.5))  # next to U2 pin 8
    board.Add(c4)
    for pad in c4.Pads():
        pad.SetNet(nets["+3V3" if pad.GetNumber() == "1" else "GND"])
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    r = _routes(board)
    res = r["place_supporting_parts"]({"ic": "U1", "refs": ["C1", "C4"], "dryRun": True})
    assert [p["ref"] for p in res["placed"]] == ["C1"]
    assert res["skipped"][0]["ref"] == "C4" and "U2" in res["skipped"][0]["reason"]
    auto = r["place_supporting_parts"]({"ic": "U1", "kinds": ["decoupling"], "dryRun": True})
    assert "C4" not in [p["ref"] for p in auto["placed"]]
    taken = r["place_supporting_parts"](
        {"ic": "U1", "refs": ["C4"], "respectCurrentOwner": False, "dryRun": True}
    )
    assert [p["ref"] for p in taken["placed"]] == ["C4"]
    audit = r["check_support_proximity"]({"refs": ["U2"]})
    assert audit["tooFarCount"] == 0 and audit["checked"] >= 1


def test_decap_coverage_lists_supply_pins(pcbnew, tmp_path):
    board, _ = _with_strap(pcbnew, tmp_path)
    res = _routes(board)["decap_coverage"]({})
    assert res["success"] and res["pinRoles"] == "board"
    rows = {(p["ic"], p["pin"]): p for p in res["pins"]}
    assert set(rows) == {("U1", "8")}  # pin 1 (A0 strap) is not a supply pin
    assert rows[("U1", "8")]["cap"] == "C2" and rows[("U1", "8")]["distanceMm"] < 4
    assert res["uncoveredCount"] == 0


def test_place_supporting_parts_zone_failure_reasons(pcbnew, tmp_path):
    """MCP_ISSUES #47: a zone that yields nothing says why, with the least-bad spot."""
    board, _ = _build(pcbnew, tmp_path)
    r = _routes(board)
    base = {"ic": "U1", "refs": ["C1"], "pin": "8", "dryRun": True}
    tiny = r["place_supporting_parts"](
        dict(base, zone={"x1": 20, "y1": 20, "x2": 20.8, "y2": 20.5})
    )
    assert tiny["success"] and tiny["placedCount"] == 0
    f = tiny["failed"][0]
    assert f["ref"] == "C1" and f["reasonCode"] == "zoneTooSmall"
    assert f["zoneSizeMm"] == [0.8, 0.5] and f["courtyardSizeMm"]["0"][0] > 2
    assert "C1 not placed" in tiny["message"] and "smaller than the courtyard" in tiny["message"]
    # a zone inside U1's courtyard: every spot collides with U1
    under = r["place_supporting_parts"](
        dict(base, zone={"x1": 13, "y1": 13.5, "x2": 17, "y2": 16.5})
    )
    f = under["failed"][0]
    assert f["reasonCode"] == "courtyard" and f["bestRejectedSpot"]["blockedBy"] == ["U1"]
    assert f["bestRejectedSpot"]["side"] == "top" and f["bestRejectedSpot"]["overlapMm2"] > 0
    assert _pos(board, "C1") == (40, 25)


def _numbered_rail(pcbnew, tmp_path):
    """U1 (15, 15) and U2 (35, 15) share +3V3 (pin 8, power_in). C1/C2 are numbered for
    U1 and sit there; C7/C8 are numbered for U2 but were dropped next to U1 as well."""
    from utils.footprint_swap import load_library_footprint

    board = pcbnew.BOARD()
    _outline(pcbnew, board, 0, 0, 50, 30)
    nets = {}
    for n in ("+3V3", "GND", "OUT"):
        nets[n] = pcbnew.NETINFO_ITEM(board, n)
        board.Add(nets[n])
    for ref, x in (("U1", 15), ("U2", 35)):
        ic = load_library_footprint(_lib("Package_SO"), "SOIC-8_3.9x4.9mm_P1.27mm")
        ic.SetReference(ref)
        ic.SetPosition(_v(pcbnew, x, 15))
        board.Add(ic)
        for pad in ic.Pads():
            num = pad.GetNumber()
            pad.SetNet(nets[{"8": "+3V3", "4": "GND"}.get(num, "OUT")])
            if num == "8":
                pad.SetPinType("power_in")
                pad.SetPinFunction("VCC")
    for ref, x, y in (("C1", 18.5, 11), ("C2", 21, 11), ("C7", 18.5, 8.5), ("C8", 21, 8.5)):
        c = load_library_footprint(_lib("Capacitor_SMD"), "C_0603_1608Metric")
        c.SetReference(ref)
        c.SetPosition(_v(pcbnew, x, y))
        board.Add(c)
        for pad in c.Pads():
            pad.SetNet(nets["+3V3" if pad.GetNumber() == "1" else "GND"])
    path = tmp_path / "rail.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


def test_audits_name_cap_meant_for_another_ic(pcbnew, tmp_path):
    """Wishlist: C7/C8 belong to U2 by numbering but sit at U1; both audits say so and
    hand back a ready place_supporting_parts call."""
    board = _numbered_rail(pcbnew, tmp_path)
    r = _routes(board)
    audit = r["check_support_proximity"]({})
    moves = {m["cap"]: m for m in audit["suggestedMoves"]}
    assert set(moves) == {"C7", "C8"}
    assert moves["C7"]["intendedIc"] == "U2" and moves["C7"]["pin"] == "8"
    assert moves["C7"]["nearestIcNow"] == "U1" and "numbering" in moves["C7"]["reason"]
    assert audit["placeSupportingParts"] == [{"ic": "U2", "refs": ["C7", "C8"]}]
    cov = r["decap_coverage"]({"onlyUncovered": True})
    rows = {(p["ic"], p["pin"]): p for p in cov["pins"]}
    assert set(rows) == {("U2", "8")} and rows[("U2", "8")]["intendedCaps"] == ["C7", "C8"]
    assert {m["cap"] for m in cov["suggestedMoves"]} == {"C7", "C8"}
    assert "suggestedMoves" in cov["message"]
    # the suggested call works as is
    res = r["place_supporting_parts"](dict(audit["placeSupportingParts"][0], dryRun=True))
    assert [p["ref"] for p in res["placed"]] == ["C7", "C8"] and not res.get("skipped")
    assert all(p["padToPinMm"] < 4 for p in res["placed"])
    # position-first ownership (the old behaviour) hands them to U1, where they sit
    old = r["check_support_proximity"]({"ownerByNumbering": False})
    assert {m["ic"] for m in old["tooFar"]} == {"U1"}
    assert not any(m.get("nearestIcNow") for m in old["suggestedMoves"])


# ------------------------------------------------------------------ panels: existing panel


def _two_board_panel(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    pa, pb_ = _panel_inputs(pcbnew, tmp_path)
    out = tmp_path / "joined.kicad_pcb"
    res = PanelCommands(lambda: None).panelize(
        {
            "boards": [{"path": str(pa), "x": 0, "y": 0}, {"path": str(pb_), "x": 0, "y": 32}],
            "output": str(out),
        }
    )
    assert res["success"] and res["tabs"] >= 2, res
    return out


def test_find_panel_tabs_on_joined_panel(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    out = _two_board_panel(pcbnew, tmp_path)
    res = PanelCommands(lambda: None).find_panel_tabs({"panelPath": str(out)})
    assert res["success"], res
    assert res["seamSource"] == "outline" and res["mouseBitesIgnored"] >= 2
    seams = [s for s in res["seams"] if s["seam"]["edges"] == [30.0, 32.0]]
    assert len(seams) == 1
    seam = seams[0]
    assert seam["existingTabs"] and all(t["clear"] for t in seam["existingTabs"])
    assert not any(b["item"].startswith("MB") for b in seam["blockers"])
    assert seam["tabs"]


def test_find_panel_tabs_ignore_nets_reports_vias(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    out = _two_board_panel(pcbnew, tmp_path)
    cmd = PanelCommands(lambda: None)
    first = cmd.find_panel_tabs({"panelPath": str(out)})
    seam = [s for s in first["seams"] if s["seam"]["edges"] == [30.0, 32.0]][0]
    t = seam["tabs"][0]
    panel = pcbnew.LoadBoard(str(out))
    via = pcbnew.PCB_VIA(panel)
    via.SetPosition(_v(pcbnew, t, 29.4))
    via.SetWidth(pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetNet(panel.GetNetsByName()["GND"])
    panel.Add(via)
    uid = via.m_Uuid.AsString()
    pcbnew.SaveBoard(str(out), panel)
    blocked = cmd.find_panel_tabs({"panelPath": str(out)})
    bseam = [s for s in blocked["seams"] if s["seam"]["edges"] == [30.0, 32.0]][0]
    assert any(b["item"] == "via GND" for b in bseam["blockers"])
    assert all(abs(x - t) >= 2.0 for x in bseam["tabs"])
    freed = cmd.find_panel_tabs({"panelPath": str(out), "ignoreNets": ["GND"]})
    fseam = [s for s in freed["seams"] if s["seam"]["edges"] == [30.0, 32.0]][0]
    assert t in fseam["tabs"]
    assert [e["uuid"] for e in fseam["wouldRemove"]] == [uid]
    assert "to remove" in freed["message"]


# ------------------------------------------------------------------ restore_region


def test_restore_region_moves_parts_back_and_merges_routing(pcbnew, tmp_path):
    import shutil

    ref_board, ref_path = _build(pcbnew, tmp_path, "ref.kicad_pcb")
    work_path = tmp_path / "work.kicad_pcb"
    shutil.copyfile(ref_path, work_path)
    work = pcbnew.LoadBoard(str(work_path))
    c2 = work.FindFootprintByReference("C2")
    c2.SetPosition(_v(pcbnew, 30, 20))
    c2.SetOrientationDegrees(90)
    for t in work.GetTracks():  # the "resize" also shifted the GND stub and its via
        t.Move(_v(pcbnew, 1, 0))
    pcbnew.SaveBoard(str(work_path), work)
    work = pcbnew.LoadBoard(str(work_path))
    r = _routes(work)
    region = {"x1": 5, "y1": 5, "x2": 25, "y2": 25}
    before = _sig(work)
    dry = r["restore_region"]({"fromBoard": str(ref_path), "region": region, "dryRun": True})
    assert dry["success"] and dry["dryRun"], dry
    assert dry["parts"]["toMove"] == 1 and dry["moves"][0]["ref"] == "C2"
    assert dry["parts"]["alreadyInPlace"] == 1  # U1
    assert dry["routing"]["added"]["count"] == 2 and dry["routing"]["removed"]["count"] == 2
    assert _sig(work) == before and dry.get("_skipAutoSave")
    res = r["restore_region"]({"fromBoard": str(ref_path), "region": region})
    assert res["success"] and not res.get("_skipAutoSave"), res
    assert _pos(work, "C2") == (18.5, 11.0)
    assert abs(work.FindFootprintByReference("C2").GetOrientationDegrees()) < 0.01
    assert _pos(work, "C1") == (40.0, 25.0)  # outside the region: untouched
    ref_tracks = sorted(
        (t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
        for t in pcbnew.LoadBoard(str(ref_path)).GetTracks()
    )
    got = sorted(
        (t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y) for t in work.GetTracks()
    )
    assert got == ref_tracks
    again = r["restore_region"]({"fromBoard": str(ref_path), "region": region, "dryRun": True})
    assert again["parts"]["toMove"] == 0 and again["parts"]["alreadyInPlace"] == 2
    bad = r["restore_region"]({"fromBoard": str(ref_path)})
    assert not bad["success"] and "region" in bad["message"]


# ------------------------------------------------------------------ DRC exclusions


def test_add_drc_exclusion_courtyard_with_kicad_cli(pcbnew, tmp_path):
    from utils.kicad_cli import resolve_kicad_cli

    if not resolve_kicad_cli():
        pytest.skip("kicad-cli not found")
    board, path = _build(pcbnew, tmp_path)
    from utils.kicad_project import write_kicad_pro

    write_kicad_pro(str(path.with_suffix(".kicad_pro")))
    board = pcbnew.LoadBoard(str(path))
    r = _routes(board)
    res = r["add_drc_exclusion"](
        {"type": "courtyards_overlap", "refs": ["C1", "R1"], "reason": "test"}
    )
    assert res["success"], res
    pro = json.loads(path.with_suffix(".kicad_pro").read_text())
    entries = pro["board"]["design_settings"]["drc_exclusions"]
    assert len(entries) == 1 and entries[0][1] == "test"
    listed = r["list_drc_exclusions"]({"verify": True})
    assert listed["activeCount"] == 1


def test_place_supporting_parts_decaps_are_never_swapped(pcbnew, tmp_path):
    """Wishlist (place_supporting_parts rules): after placing, check_decap_orientation
    finds no swapped placed cap; the post-pass turns one it calls swapped by 180."""
    from commands import placement_geom as pg
    from commands.pin_audit import check_decap_orientation

    board, _ = _build(pcbnew, tmp_path)
    u1 = board.FindFootprintByReference("U1")
    gnd = board.FindNet("GND")
    for pad in u1.Pads():
        if pad.GetNumber() == "7":
            pad.SetNet(gnd)
    r = _routes(board)
    res = r["place_supporting_parts"]({"ic": "U1", "kinds": ["decoupling"]})
    assert res["success"], res
    audit = check_decap_orientation(board, {})
    placed = {p["ref"] for p in res["placed"]}
    assert not [s for s in audit.get("swapped", []) if s["cap"] in placed], audit
    assert res["decapOrientation"]["checked"] == len(placed)
    # the post-pass on its own: C1 along pins 7 / 8 the wrong way round
    c1 = board.FindFootprintByReference("C1")
    c1.SetPosition(_v(pcbnew, 19.8, 13.73))
    c1.SetOrientationDegrees(90)
    assert [s["cap"] for s in check_decap_orientation(board, {})["swapped"]] == ["C1"]
    cmds = r["place_supporting_parts"].__self__
    entry = {"ref": "C1", "x": 19.8, "y": 13.73, "rotation": 90.0}
    out = cmds._decap_orientation_pass(
        [entry], {"C1": (cmds._local_template(c1), {"+3V3", "GND"})}, pg.SpatialIndex(),
        0.1, None, None, None,
    )  # fmt: skip
    assert out["turned"] == ["C1"] and entry["rotation"] == 270.0, out
    assert check_decap_orientation(board, {})["counts"]["swapped"] == 0
