"""Unit tests (no pcbnew) for the repair2 workstream's pure helpers: collinear fragment
grouping and merge planning (dedupe_tracks), the per-pair clearance model with
.kicad_dru condition evaluation (widen_tracks), the pad MST (detour_report), the
duplicate-UUID file scan, net speed classification and DRC item positions."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit


def _seg(a, b, w=0.2):
    return {"a": a, "b": b, "w": w}


# ------------------------------------------------------------------ dedupe planning


def test_identical_fragments_form_one_group_and_one_piece():
    from commands.track_cleanup import collinear_groups, plan_group

    segs = [_seg((1, 1), (1.075, 1), w) for w in (0.1874, 0.125, 0.15)]
    groups = collinear_groups(segs)
    assert groups == [[0, 1, 2]]
    pieces = plan_group(segs, groups[0], [])
    assert len(pieces) == 1
    assert {pieces[0]["a"], pieces[0]["b"]} == {(1, 1), (1.075, 1)}
    assert sorted(pieces[0]["covers"]) == [0, 1, 2]


def test_chain_of_tiny_pieces_merges_into_one_segment():
    from commands.track_cleanup import collinear_groups, plan_group

    xs = [0.0, 0.03, 0.1, 0.17, 0.2, 0.3]
    segs = [_seg((x0, 5), (x1, 5)) for x0, x1 in zip(xs, xs[1:])]
    segs.append(_seg((0.25, 5), (0.1, 5)))  # overlapping, reversed
    groups = collinear_groups(segs)
    assert len(groups) == 1 and len(groups[0]) == len(segs)
    pieces = plan_group(segs, groups[0], [])
    assert len(pieces) == 1
    assert {pieces[0]["a"], pieces[0]["b"]} == {(0.0, 5), (0.3, 5)}


def test_split_kept_at_a_junction_but_not_inside_a_fragment():
    from commands.track_cleanup import collinear_groups, plan_group

    segs = [_seg((0, 0), (1, 0)), _seg((1, 0), (2, 0)), _seg((0.5, 0), (0.7, 0))]
    groups = collinear_groups(segs)
    # a T-junction at x=1 (a joint of two fragments): the split stays there
    pieces = plan_group(segs, groups[0], [(1.0, 0.0), (1.5, 0.0)])
    assert [(p["a"], p["b"]) for p in pieces] == [((0, 0), (1, 0)), ((1, 0), (2, 0))]
    # x=1.5 lies inside the second fragment: no new split was made there


def test_nothing_to_do_for_a_plain_two_segment_route_at_a_junction():
    from commands.track_cleanup import collinear_groups, plan_group

    segs = [_seg((0, 0), (1, 1)), _seg((1, 1), (2, 2))]
    groups = collinear_groups(segs)
    assert groups == [[0, 1]]
    assert plan_group(segs, groups[0], [(1, 1)]) is None  # a via sits at the joint
    assert len(plan_group(segs, groups[0], [])) == 1  # a bare joint merges


def test_parallel_and_disjoint_segments_are_not_grouped():
    from commands.track_cleanup import collinear_groups

    segs = [
        _seg((0, 0), (1, 0)),
        _seg((0, 0.2), (1, 0.2)),  # parallel, offset
        _seg((1.5, 0), (2, 0)),  # collinear, 0.5 mm gap
        _seg((0, 0), (0, 1)),  # perpendicular
    ]
    assert collinear_groups(segs) == []


def test_near_vertical_lines_across_the_angle_wrap_group():
    from commands.track_cleanup import collinear_groups

    segs = [_seg((3, 0), (3, 2)), _seg((3.000001, 1.5), (3, 4)), _seg((3, 4), (3, 3.5))]
    assert collinear_groups(segs) == [[0, 1, 2]]


def test_zero_length_segment_on_a_body_joins_the_group():
    from commands.track_cleanup import collinear_groups, plan_group

    segs = [_seg((0, 0), (2, 0)), _seg((1, 0), (1, 0))]
    groups = collinear_groups(segs)
    assert groups == [[0, 1]]
    assert len(plan_group(segs, groups[0], [])) == 1


# ------------------------------------------------------------------ clearance model


class _Rules:
    def __init__(self, classes=None, assign=None):
        self.classes = classes or {"Default": 0.2}
        self.assign = assign or {}
        self.min_clearance = 0.0

    def class_of(self, net):
        return self.assign.get(net, "Default")

    def clearance(self, a, b):
        return max(self.classes[self.class_of(a)], self.classes[self.class_of(b)])


DRU = """(version 1)
(rule hv_to_sig
  (constraint clearance (min 0.6mm))
  (condition "A.hasNetclass('PWR_HI') && B.NetClass == 'Default'"))
(rule gnd_any (constraint clearance (min 0.3mm)) (condition "A.NetName == 'GND*'"))
(rule odd (constraint clearance (min 0.9mm)) (condition "A.insideArea('X')"))
(rule bad (constraint clearance (min 1.5mm)) (condition "A.NetName == 'never'"))
(rule outer_only (layer outer) (constraint clearance (min 0.4mm)) (condition "A.Type == 'Via'"))
"""


def test_pairwise_dru_rule_applies_both_ways_round():
    from utils.clearance_model import ClearanceModel, parse_clearance_rules

    rules = _Rules({"Default": 0.2, "PWR_HI": 0.25}, {"VIN": "PWR_HI"})
    dru = [r for r in parse_clearance_rules(DRU) if r.name != "odd"]
    cm = ClearanceModel(rules, dru)
    assert cm.pair("SIG", "track", "VIN", "track", "F.Cu") == pytest.approx(0.6)
    assert cm.pair("VIN", "track", "SIG", "pad", "F.Cu") == pytest.approx(0.6)
    assert cm.pair("SIG", "track", "OTHER", "track", "F.Cu") == pytest.approx(0.2)
    assert cm.pair("SIG", "track", "GND", "track", "F.Cu") == pytest.approx(0.3)  # wildcard
    # layer-limited rule: vias on outer layers only
    assert cm.pair("SIG", "track", "OTHER", "via", "F.Cu") == pytest.approx(0.4)
    assert cm.pair("SIG", "track", "OTHER", "via", "In1.Cu") == pytest.approx(0.2)
    # an item's own clearance (KiCad's rule engine) raises it further
    assert cm.pair("SIG", "track", "OTHER", "pad", "In1.Cu", own_b=0.35) == pytest.approx(0.35)


def test_unknown_condition_terms_make_the_rule_apply():
    from utils.clearance_model import ClearanceModel, parse_clearance_rules

    cm = ClearanceModel(_Rules(), parse_clearance_rules(DRU))
    # insideArea() cannot be evaluated: the 0.9 mm rule is assumed to apply (conservative)
    assert cm.pair("SIG", "track", "OTHER", "track", "In1.Cu") == pytest.approx(0.9)


def test_condition_logic():
    from utils.clearance_model import compile_condition

    a = {"net": "/USB/D+", "classes": ["USB"], "type": "Track", "layer": "F.Cu"}
    b = {"net": "GND", "classes": ["Default"], "type": "Pad", "layer": "F.Cu"}
    assert compile_condition("A.NetName == '/USB/*' && B.Type == 'pad'")(a, b) is True
    assert compile_condition("!(A.NetClass == 'USB') || B.NetName != 'GND'")(a, b) is False
    assert compile_condition("A.isPlated() && B.NetName == 'X'")(a, b) is False
    assert compile_condition("A.isPlated() || B.NetName == 'X'")(a, b) is None
    assert compile_condition("A.NetName == B.NetName")(a, b) is False
    assert compile_condition("")(a, b) is True
    assert compile_condition("A.NetName == (")(a, b) is None  # unreadable -> unknown


def test_parse_length_units():
    from utils.clearance_model import parse_length_mm

    assert parse_length_mm("0.3mm") == pytest.approx(0.3)
    assert parse_length_mm("10mil") == pytest.approx(0.254)
    assert parse_length_mm("0.5") == pytest.approx(0.5)
    assert parse_length_mm("abc") is None
    assert parse_length_mm("9" * 400 + "mm") is None  # overflows to inf


# ------------------------------------------------------------------ detour report


def test_mst_length():
    from commands.copper_reports import mst_length

    assert mst_length([(0, 0), (10, 0)]) == pytest.approx(10)
    assert mst_length([(0, 0), (3, 0), (3, 4), (0, 0)]) == pytest.approx(7)
    assert mst_length([(1, 1)]) == 0.0


# ------------------------------------------------------------------ duplicate UUIDs

BOARD = """(kicad_pcb (version 20250000)
  (footprint "MountingHole" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111")
    (property "Reference" "H1" (at 0 0) (uuid "22222222-2222-2222-2222-222222222222"))
    (pad "1" np_thru_hole circle (uuid "33333333-3333-3333-3333-333333333333")))
  (footprint "MountingHole" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111")
    (property "Reference" "H2" (at 0 0) (uuid "22222222-2222-2222-2222-222222222222"))
    (pad "1" np_thru_hole circle (uuid "33333333-3333-3333-3333-333333333333")))
  (footprint "R" (layer "F.Cu") (uuid "44444444-4444-4444-4444-444444444444")
    (property "Reference" "R1" (at 0 0) (uuid "55555555-5555-5555-5555-555555555555")))
  (segment (start 0 0) (end 1 0) (uuid "66666666-6666-6666-6666-666666666666"))
  (segment (start 0 0) (end 1 0) (uuid "66666666-6666-6666-6666-666666666666"))
)
"""


def test_uuid_scan_groups_cloned_footprints():
    from utils.uuid_audit import duplicate_counts, scan_text

    assert len(duplicate_counts(BOARD)) == 4
    rep = scan_text(BOARD)
    assert rep["count"] == 4 and rep["items"] == 8
    kinds = {g["kind"]: g for g in rep["groups"]}
    assert kinds["footprint"]["refs"] == ["H1", "H2"] and kinds["footprint"]["copies"] == 2
    assert "segment" in kinds
    assert rep["childUuidsFolded"] == 2  # the property and the pad of the clones
    assert "fix_duplicate_uuids" in rep["message"]


def test_uuid_scan_clean_board_is_none():
    from utils.uuid_audit import scan_text

    assert scan_text('(kicad_pcb (segment (uuid "66666666-6666-6666-6666-666666666666")))') is None


class _Item:
    def __init__(self, u, cls="PCB_TRACK"):
        self.u = u
        self.cls = cls
        self.m_Uuid = self

    def AsString(self):
        return self.u

    def ResetUuidDirect(self):
        import uuid

        self.u = str(uuid.uuid4())

    def GetClass(self):
        return self.cls


class _Board:
    def __init__(self, tracks):
        self.tracks = tracks
        self.modified = False

    def GetFootprints(self):
        return []

    def GetTracks(self):
        return self.tracks

    def Zones(self):
        return []

    def GetDrawings(self):
        return []

    def Groups(self):
        return []

    def SetModified(self):
        self.modified = True


def test_fix_board_keeps_the_first_holder():
    from utils.uuid_audit import fix_board

    a, b, c = _Item("aaaa"), _Item("aaaa"), _Item("bbbb")
    board = _Board([a, b, c])
    dry = fix_board(board, dry_run=True)
    assert dry["reassigned"] == 1 and b.u == "aaaa"
    res = fix_board(board)
    assert res["reassigned"] == 1 and a.u == "aaaa" and b.u != "aaaa" and c.u == "bbbb"
    assert board.modified
    assert fix_board(board)["reassigned"] == 0


# ------------------------------------------------------------------ net speed classes


@pytest.mark.parametrize(
    "net,speed,label",
    [
        ("/USB/D+", "fast", "usb/ethernet"),
        ("USB_DP", "fast", "usb/ethernet"),
        ("/Audio/I2S_BCLK", "fast", "clock"),
        ("I2S_SDOUT", "fast", "audio/serial bus"),
        ("SPI1_MOSI", "fast", "audio/serial bus"),
        ("SATA_TX_P", "fast", "serdes"),
        ("I2C_SCL", "low", "low-speed"),
        ("/Sensors/SDA", "low", "low-speed"),
        ("GPIO12", "low", "low-speed"),
        ("SWCLK", "low", "low-speed"),
        ("BT_RTS", "low", "low-speed"),
        ("NET_42", "unknown", None),
    ],
)
def test_default_speed_classes(net, speed, label):
    from utils.net_speed import build_classes, classify

    got = classify(net, None, build_classes({}))
    assert (got["speed"], got["speedClass"]) == (speed, label), got


def test_speed_ranks_and_overrides():
    from utils.net_speed import build_classes, classify

    classes = build_classes({})
    assert (
        classify("SATA_RX_N", None, classes)["edgeRank"]
        < classify("MCLK", None, classes)["edgeRank"]
        < classify("I2S_SDIN", None, classes)["edgeRank"]
    )
    # a non-default net class is the designer's tag and wins over the name
    got = classify("LED_DRV", "USB", classes)
    assert got["speed"] == "fast" and got["speedReason"] == "net class matches *USB*"
    custom = build_classes({"speedPatterns": {"low": ["*CLK_SLOW*"], "fast": ["LED_*"]}})
    assert classify("CLK_SLOW_1HZ", None, custom)["speed"] == "low"
    assert classify("LED_PWM", None, custom)["speedClass"] == "user fast"
    only = build_classes({"speedPatterns": {"fast": ["X*"]}, "replaceSpeedDefaults": True})
    assert classify("USB_DP", None, only)["speed"] == "unknown"
    with pytest.raises(ValueError):
        build_classes({"speedPatterns": {"fast": "x", "low": [1]}})


# ------------------------------------------------------------------ widen/dedupe guards


def test_allowed_width_survives_an_unbounded_half_width():
    """MCP_ISSUES #43: max_half_width is inf with nothing in reach; floor(inf) raised."""
    import math

    from commands.track_cleanup import _allowed_width

    assert _allowed_width(math.inf, 0.3, 0.005) == 0.3
    assert _allowed_width(float("nan"), 0.3, 0.005) == 0.0
    assert _allowed_width(-math.inf, 0.3, 0.005) == 0.0
    assert _allowed_width(0.1234, 0.3, 0.005) == pytest.approx(0.245)
    assert _allowed_width(1.0, 0.3, 0.005) == 0.3


def test_footprint_pitch_and_keep_if_mode():
    from commands.cleanup_guards import footprint_pitch, keep_if_mode

    lqfp = [(0.5 * i, 0.0) for i in range(5)] + [(0.5, 0.0)]  # a stacked pad is ignored
    assert footprint_pitch(lqfp) == pytest.approx(0.5)
    assert footprint_pitch([(0, 0)]) is None
    assert footprint_pitch([(0, 0), (0, 0)]) is None
    assert keep_if_mode({}) == "noNewUnconnected"
    assert keep_if_mode({"dryRun": True}) is None
    assert keep_if_mode({"dryRun": True, "keepIf": "noNewUnconnected"}) == "noNewUnconnected"
    assert keep_if_mode({"keepIf": "none"}) is None
    with pytest.raises(ValueError):
        keep_if_mode({"keepIf": "fewerUnconnected"})


def test_guard_params_are_validated():
    from commands.cleanup_guards import fine_pitch_guard

    for bad in ({"skipNearFinePitchMm": -1}, {"finePitchMm": "x"}, {"skipNearFinePitchMm": True}):
        with pytest.raises(ValueError):
            fine_pitch_guard(None, None, {}, bad, None)
    # 0 turns the guard off before the board is looked at
    assert fine_pitch_guard(None, None, {}, {"skipNearFinePitchMm": 0}, None) is None
    assert fine_pitch_guard(None, None, {}, {"finePitchMm": 0}, None) is None


def _clusters(net, groups):
    where, info = {}, {}
    for cid, pads in enumerate(groups):
        for label, pos in pads:
            where[label] = cid
            info[label] = (label, pos)
    return {net: {"where": where, "info": info, "unconnected": max(0, len(groups) - 1)}}


def test_newly_unconnected_names_the_pads_that_split_off():
    from commands.cleanup_guards import newly_unconnected, segments_near

    a, b, c = ("U1.19", (0, 0)), ("C1.2", (5, 0)), ("C2.2", (9, 0))
    before = _clusters("GND", [[a, b, c]])
    assert newly_unconnected(before, _clusters("GND", [[a, b, c]])) == []
    lost = newly_unconnected(before, _clusters("GND", [[b, c], [a]]))
    assert lost == [("GND", "U1.19", (0, 0))]
    # a net that was already split and stays so loses nothing new
    split = _clusters("GND", [[a], [b, c]])
    assert newly_unconnected(split, _clusters("GND", [[b, c], [a]])) == []
    changes = [
        {"group": 0, "a": (0.5, 1), "b": (3, 1)},
        {"group": 1, "a": (20, 0), "b": (30, 0)},
    ]
    assert segments_near(changes, [(0, 0)], 2.0) == {0}
    assert segments_near(changes, [(0, 0)], 0.5) == set()


def test_keep_decision_no_new_unconnected():
    from commands.astar_router import keep_decision

    m = {"GND": {"unconnected": 1, "lengthMm": 0.0}}
    worse = {"GND": {"unconnected": 2, "lengthMm": 0.0}}
    assert keep_decision("noNewUnconnected", m, m)[0] is True
    assert keep_decision("noNewUnconnected", m, worse)[0] is False


# ------------------------------------------------------------------ dedupe after SES import


def _iface(monkeypatch, counts):
    from commands import track_cleanup
    from kicad_interface import KiCADInterface

    iface = KiCADInterface.__new__(KiCADInterface)
    iface.board = object()
    iface.session_backend = "swig"
    iface._last_auto_save_status = None
    saves = []
    monkeypatch.setattr(iface, "_current_board_path", lambda: "C:/b/x.kicad_pcb", raising=False)
    monkeypatch.setattr(
        iface, "_auto_save_board", lambda: saves.append(1) or {"saved": True}, raising=False
    )
    calls = []

    def fake(board, params):
        calls.append(params)
        return {"counts": counts}

    monkeypatch.setattr(track_cleanup, "dedupe_tracks", fake)
    return iface, calls, saves


def test_import_ses_merges_debris_and_saves(monkeypatch):
    iface, calls, saves = _iface(
        monkeypatch, {"groups": 3, "segmentsRemoved": 7, "duplicateVias": 1, "clearanceLimited": 0}
    )
    result = {"success": True}
    iface._dedupe_after_route_import(
        "import_ses", {}, result, {"mode": "memory", "path": "C:/b/x.kicad_pcb"}
    )
    assert result["dedupeTracks"] == {
        "groupsMerged": 3,
        "segmentsRemoved": 7,
        "duplicateVias": 1,
        "clearanceLimited": 0,
    }
    assert len(calls) == 1 and saves == [1]


def test_dedupe_hook_skips_what_it_should(monkeypatch):
    iface, calls, saves = _iface(monkeypatch, {"groups": 0})
    for command, params, result, written in [
        ("import_ses", {}, {"success": False}, "memory"),
        ("route_trace", {}, {"success": True}, "memory"),
        ("import_ses", {}, {"success": True}, {"mode": "disk", "path": "C:/other.kicad_pcb"}),
        ("job_apply", {"jobId": "no-such-job"}, {"success": True}, "disk"),
    ]:
        iface._dedupe_after_route_import(command, params, result, written)
        assert "dedupeTracks" not in result
    assert calls == []
    # nothing merged: reported, not saved
    result = {"success": True}
    iface._dedupe_after_route_import("autoroute", {}, result, "memory")
    assert result["dedupeTracks"]["groupsMerged"] == 0 and saves == []


def test_handlers_pass_the_dedupe_flag(monkeypatch):
    from commands.freerouting import _mark_dedupe

    assert _mark_dedupe({"success": True}, {})["_dedupeAfterImport"] is True
    assert _mark_dedupe({"success": True}, {"dedupeTracks": False})["_dedupeAfterImport"] is False
    assert _mark_dedupe(None, {}) is None
