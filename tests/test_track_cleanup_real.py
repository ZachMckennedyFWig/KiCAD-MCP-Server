"""Real-pcbnew tests for dedupe_tracks, widen_tracks, detour_report and
fix_duplicate_uuids (commands.track_cleanup / copper_reports / utils.uuid_audit).

Requires KICAD_USE_REAL_PCBNEW=1::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_track_cleanup_real.py
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _xy(pcbnew, vec):
    return round(pcbnew.ToMM(vec.x), 4), round(pcbnew.ToMM(vec.y), 4)


def _track(pcbnew, board, net, a, b, width=0.2, layer=None, locked=False):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(pcbnew.F_Cu if layer is None else layer)
    t.SetNet(board.FindNet(net))
    t.SetLocked(locked)
    board.Add(t)
    return t


def _via(pcbnew, board, net, at, size=0.6, drill=0.3, locked=False):
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(_v(pcbnew, *at))
    try:
        v.SetWidth(pcbnew.FromMM(size))
    except TypeError:
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(size))
    v.SetDrill(pcbnew.FromMM(drill))
    v.SetNet(board.FindNet(net))
    v.SetLocked(locked)
    board.Add(v)
    return v


def _smd_part(pcbnew, board, ref, at, pads):
    """A footprint with rectangular SMD pads: pads = [(number, net, dx, dy, w, h)]."""
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    fp.SetPosition(_v(pcbnew, *at))
    board.Add(fp)
    for num, net, dx, dy, w, h in pads:
        pad = pcbnew.PAD(fp)
        pad.SetNumber(num)
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(_v(pcbnew, w, h))
        ls = pcbnew.LSET()
        ls.AddLayer(pcbnew.F_Cu)
        pad.SetLayerSet(ls)
        fp.Add(pad)
        pad.SetPosition(_v(pcbnew, at[0] + dx, at[1] + dy))
        pad.SetNet(board.FindNet(net))
    return fp


def _new_board(pcbnew, tmp_path, nets, dru=None, name="t"):
    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, 40, 0), (40, 0, 40, 30), (40, 30, 0, 30), (0, 30, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    for n in nets:
        b.Add(pcbnew.NETINFO_ITEM(b, n))
    path = tmp_path / f"{name}.kicad_pcb"
    if dru:
        (tmp_path / f"{name}.kicad_dru").write_text(dru, encoding="utf-8", newline="\n")
    return b, path


def _reload(pcbnew, b, path):
    pcbnew.SaveBoard(str(path), b)
    return pcbnew.LoadBoard(str(path))


def _repair(board):
    from commands.board_repair import RepairCommands

    return RepairCommands(lambda: board)


def _tracks(board, net=None):
    return [
        t
        for t in board.GetTracks()
        if t.GetClass() == "PCB_TRACK" and (net is None or t.GetNetname() == net)
    ]


# ------------------------------------------------------------------ dedupe_tracks


def test_dedupe_merges_freerouting_debris(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["A", "B"])
    # three identical 0.075 mm pieces with odd widths, then a chain of tiny pieces
    for w in (0.1874, 0.125, 0.15):
        _track(pcbnew, b, "A", (10, 10), (10.075, 10), width=w)
    xs = [10.075, 10.105, 10.2, 10.3, 10.33, 12]
    for x0, x1 in zip(xs, xs[1:]):
        _track(pcbnew, b, "A", (x0, 10), (x1, 10), width=0.09, locked=True)
    _track(pcbnew, b, "A", (10.3, 10), (10.3, 14))  # T-junction at a chain joint
    _via(pcbnew, b, "A", (12, 10))
    _via(pcbnew, b, "A", (12, 10))  # exact duplicate via
    _track(pcbnew, b, "B", (5, 20), (8, 20))  # another net, untouched
    board = _reload(pcbnew, b, path)
    n_before = len(board.GetTracks())

    dry = _repair(board).dedupe_tracks({"dryRun": True})
    assert dry["success"] and dry["dryRun"], dry
    assert dry["counts"]["groups"] == 1 and dry["counts"]["duplicateVias"] == 1
    assert len(board.GetTracks()) == n_before

    res = _repair(board).dedupe_tracks({})
    assert res["success"], res
    row = res["merged"][0]
    assert row["fragments"] == 8 and row["segments"] == 2  # split kept at the T-junction
    a_chain = sorted(
        (_xy(pcbnew, t.GetStart()), _xy(pcbnew, t.GetEnd()), round(pcbnew.ToMM(t.GetWidth()), 4))
        for t in _tracks(board, "A")
        if t.GetStart().y == t.GetEnd().y
    )
    spans = sorted(tuple(sorted((s[0][0], s[1][0]))) for s in a_chain)
    assert spans == [(10.0, 10.3), (10.3, 12.0)]
    # widest candidate that keeps clearance (nothing near): the net-class 0.2 beats 0.1874
    assert {s[2] for s in a_chain} == {0.2}
    assert all(
        t.IsLocked()
        for t in _tracks(board, "A")
        if t.GetStart().y == t.GetEnd().y and pcbnew.ToMM(t.GetEnd().x) > 10.31
    )
    assert len([t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]) == 1
    assert len(_tracks(board, "B")) == 1
    # idempotent
    again = _repair(board).dedupe_tracks({})
    assert again["counts"]["groups"] == 0 and again["counts"]["duplicateVias"] == 0


def test_dedupe_width_falls_back_when_the_widest_breaks_clearance(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["A", "B"])
    _track(pcbnew, b, "A", (10, 10), (11, 10), width=0.4)
    _track(pcbnew, b, "A", (10.5, 10), (14, 10), width=0.15)
    # B runs parallel 0.45 mm away from x=12 on: a 0.4 wide A needs 0.2+0.2+0.1 = 0.5 > 0.45
    _track(pcbnew, b, "B", (12, 10.45), (16, 10.45), width=0.2)
    board = _reload(pcbnew, b, path)
    res = _repair(board).dedupe_tracks({"nets": ["A"]})
    assert res["counts"]["groups"] == 1, res
    a = _tracks(board, "A")
    assert len(a) == 1
    w = round(pcbnew.ToMM(a[0].GetWidth()), 4)
    assert w == pytest.approx(0.2)  # the net-class width is the widest that fits
    gap = 0.45 - w / 2 - 0.1
    assert gap >= 0.2 - 1e-6


def test_dedupe_region_and_net_filters(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["A", "B"])
    _track(pcbnew, b, "A", (5, 5), (6, 5))
    _track(pcbnew, b, "A", (5, 5), (6, 5))
    _track(pcbnew, b, "B", (25, 25), (26, 25))
    _track(pcbnew, b, "B", (25, 25), (26, 25))
    board = _reload(pcbnew, b, path)
    res = _repair(board).dedupe_tracks({"region": {"x1": 0, "y1": 0, "x2": 10, "y2": 10}})
    assert res["counts"]["groups"] == 1 and res["merged"][0]["net"] == "A"
    res = _repair(board).dedupe_tracks({"nets": ["B"], "dryRun": True})
    assert res["counts"]["groups"] == 1 and res["merged"][0]["net"] == "B"
    assert _repair(board).dedupe_tracks({"nets": ["NOPE"]})["success"] is False


# ------------------------------------------------------------------ widen_tracks

DRU = """(version 1)
(rule hv_sig
  (constraint clearance (min 0.6mm))
  (condition "A.NetName == 'HV' && B.NetName == 'SIG'"))
"""


def test_widen_tracks_uses_each_neighbours_clearance(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["SIG", "HV", "OTHER", "PAD"], dru=DRU)
    s1 = _track(pcbnew, b, "SIG", (5, 10), (15, 10), width=0.2)  # HV 1.0 mm above
    s2 = _track(pcbnew, b, "SIG", (20, 10), (30, 10), width=0.2)  # OTHER 1.0 mm above
    s3 = _track(pcbnew, b, "SIG", (5, 20), (15, 20), width=0.2)  # boxed in
    _track(pcbnew, b, "HV", (5, 9), (15, 9), width=0.2)
    _track(pcbnew, b, "OTHER", (20, 9), (30, 9), width=0.2)
    _track(pcbnew, b, "OTHER", (5, 19.6), (15, 19.6), width=0.2)
    _track(pcbnew, b, "OTHER", (5, 20.4), (15, 20.4), width=0.2)
    _track(pcbnew, b, "SIG", (5, 25), (15, 25), width=0.2, locked=True)
    board = _reload(pcbnew, b, path)
    uu = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
    s1, s2, s3 = (uu[t.m_Uuid.AsString()] for t in (s1, s2, s3))

    dry = _repair(board).widen_tracks({"nets": ["SIG"], "targetWidth": 1.0, "dryRun": True})
    assert dry["success"] and dry["counts"] == {"widened": 1, "limited": 1, "skipped": 2}, dry
    assert round(pcbnew.ToMM(s1.GetWidth()), 3) == 0.2

    res = _repair(board).widen_tracks({"nets": ["SIG"], "targetWidth": 1.0, "minWidth": 0.25})
    assert res["success"], res
    w1, w2 = pcbnew.ToMM(s1.GetWidth()), pcbnew.ToMM(s2.GetWidth())
    # HV needs 0.6 mm: 1.0 - 0.1 - 0.6 = 0.3 half-width -> 0.6 wide
    assert w1 == pytest.approx(0.6, abs=0.006)
    # OTHER needs the default 0.2 mm: 1.0 - 0.1 - 0.2 = 0.7 half-width, so the target is reached
    assert w2 == pytest.approx(1.0, abs=0.006)
    assert pcbnew.ToMM(s3.GetWidth()) == pytest.approx(0.2)  # 0.2 gap each side: blocked
    reasons = res["skippedByReason"]
    assert reasons.get("locked") == 1 and reasons.get("blocked") == 1
    assert res["counts"]["widened"] == 1 and res["counts"]["limited"] == 1


def test_widen_a_segment_with_no_neighbours(pcbnew, tmp_path):
    """MCP_ISSUES #43: nothing within reach made max_half_width inf and math.floor raise
    OverflowError, which killed the whole call."""
    b, path = _new_board(pcbnew, tmp_path, ["SIG"])
    _track(pcbnew, b, "SIG", (15, 15), (25, 15), width=0.2)
    board = _reload(pcbnew, b, path)
    res = _repair(board).widen_tracks({"nets": ["SIG"], "targetWidth": 0.3, "minWidth": 0.2})
    assert res["success"], res
    assert res["counts"]["widened"] == 1, res
    assert pcbnew.ToMM(_tracks(board, "SIG")[0].GetWidth()) == pytest.approx(0.3)


def _fine_pitch_part(pcbnew, b, ref="U1", at=(20, 25)):
    """Four 0.25 x 1.0 mm pads at 0.5 mm pitch (other nets), centred on ``at``."""
    pads = [(str(i + 1), f"P{i + 1}", -0.75 + 0.5 * i, 0, 0.25, 1.0) for i in range(4)]
    return _smd_part(pcbnew, b, ref, at, pads)


def test_widen_keeps_segments_near_fine_pitch_pads_narrow(pcbnew, tmp_path):
    """MCP_ISSUES #44: no widening within skipNearFinePitchMm (default 1.2 mm, or the
    project's neck-down withinMm) of a pad of a footprint with a pad pitch < finePitchMm."""
    from utils import mcp_project_settings

    b, path = _new_board(pcbnew, tmp_path, ["SIG", "P1", "P2", "P3", "P4"])
    _fine_pitch_part(pcbnew, b)
    _track(pcbnew, b, "SIG", (18, 26.5), (22, 26.5), width=0.2)  # 1.0 mm below the pads
    _track(pcbnew, b, "SIG", (5, 10), (15, 10), width=0.2)  # far away
    board = _reload(pcbnew, b, path)

    req = {"nets": ["SIG"], "targetWidth": 0.3, "dryRun": True}
    res = _repair(board).widen_tracks(req)
    assert res["success"], res
    assert res["counts"]["widened"] == 1 and res["skippedByReason"] == {"nearFinePitch": 1}
    assert res["nearFinePitch"]["keptNarrow"] == 1
    assert res["nearFinePitch"]["finePitchFootprints"] == 1
    assert res["skipped"][0]["nearPad"].startswith("U1.")
    # turned off, a smaller distance, or a pitch threshold below 0.5 mm: widened
    for extra in ({"skipNearFinePitchMm": 0}, {"skipNearFinePitchMm": 0.5}, {"finePitchMm": 0.4}):
        res = _repair(board).widen_tracks({**req, **extra})
        assert res["counts"]["widened"] == 2, (extra, res)
    # the project's neck-down distance is the default
    mcp_project_settings.update(str(path), "neckDown", {"Default": {"width": 0.1, "withinMm": 0.8}})
    res = _repair(board).widen_tracks(req)
    assert res["counts"]["widened"] == 2, res
    assert res["nearFinePitch"]["withinMmByClass"] == {"Default": 0.8}


def test_dedupe_merges_narrowest_near_fine_pitch_pads(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["SIG", "P1", "P2", "P3", "P4"])
    _fine_pitch_part(pcbnew, b)
    for w in (0.2, 0.25):  # near U1
        _track(pcbnew, b, "SIG", (18, 26.5), (22, 26.5), width=w)
        _track(pcbnew, b, "SIG", (5, 10), (15, 10), width=w)  # far away
    board = _reload(pcbnew, b, path)
    res = _repair(board).dedupe_tracks({})
    assert res["success"], res
    assert res["counts"]["groups"] == 2 and res["counts"]["keptNarrow"] == 1, res
    assert res["keptNarrow"][0]["nearPad"].startswith("U1.")
    widths = {
        round(pcbnew.ToMM(t.GetStart().y), 1): round(pcbnew.ToMM(t.GetWidth()), 3)
        for t in _tracks(board, "SIG")
    }
    assert widths == {26.5: 0.2, 10.0: 0.25}


def _neck_board(pcbnew, tmp_path, debris=False):
    """Two GND pads joined only by a 2 mm wide neck of an F.Cu GND pour, with a SIG
    track along each side of the neck and one far away. Widening the two neck tracks to
    1.6 mm leaves too little room for the fill: the pour splits and J1.1 / J2.1 part."""
    b, path = _new_board(pcbnew, tmp_path, ["GND", "SIG"])
    _smd_part(pcbnew, b, "J1", (9, 6), [("1", "GND", 0, 0, 1, 1)])
    _smd_part(pcbnew, b, "J2", (17, 6), [("1", "GND", 0, 0, 1, 1)])
    z = pcbnew.ZONE(b)
    z.SetLayer(pcbnew.F_Cu)
    z.SetNet(b.FindNet("GND"))
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
    poly = z.Outline()
    poly.NewOutline()
    for x, y in [
        (2, 2),
        (10, 2),
        (10, 5),
        (16, 5),
        (16, 2),
        (24, 2),
        (24, 10),
        (16, 10),
        (16, 7),
        (10, 7),
        (10, 10),
        (2, 10),
    ]:
        poly.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    b.Add(z)
    if debris:  # a short 1.6 mm fragment over each end of a 0.2 mm track
        _track(pcbnew, b, "SIG", (10.2, 7.35), (15.8, 7.35), width=0.2)
        _track(pcbnew, b, "SIG", (10.2, 7.35), (10.5, 7.35), width=1.6)
        _track(pcbnew, b, "SIG", (10.2, 4.65), (15.8, 4.65), width=0.2)
        _track(pcbnew, b, "SIG", (15.5, 4.65), (15.8, 4.65), width=1.6)
    else:
        _track(pcbnew, b, "SIG", (10.2, 7.35), (15.8, 7.35), width=0.2)
        _track(pcbnew, b, "SIG", (10.2, 4.65), (15.8, 4.65), width=0.2)
    _track(pcbnew, b, "SIG", (5, 20), (15, 20), width=0.2)
    board = _reload(pcbnew, b, path)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    return board


def _gnd_split(pcbnew, board):
    from commands.astar_router import RouterCommands

    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.BuildConnectivity()
    return RouterCommands(board)._net_metrics(["GND"])["GND"]["unconnected"]


def _sig_widths(pcbnew, board):
    return sorted(round(pcbnew.ToMM(t.GetWidth()), 3) for t in _tracks(board, "SIG"))


def test_widen_keep_if_reverts_the_segments_that_cost_a_connection(pcbnew, tmp_path):
    req = {"nets": ["SIG"], "targetWidth": 1.6}
    # without the check the pour splits
    board = _neck_board(pcbnew, tmp_path)
    assert _gnd_split(pcbnew, board) == 0
    res = _repair(board).widen_tracks({**req, "keepIf": "none"})
    assert res["counts"]["widened"] == 3 and "keepIf" not in res, res
    assert _gnd_split(pcbnew, board) == 1

    # dry run with keepIf: the verdict, nothing changed
    board = _neck_board(pcbnew, tmp_path)
    dry = _repair(board).widen_tracks({**req, "dryRun": True, "keepIf": "noNewUnconnected"})
    assert dry["keepIf"]["wouldKeep"] is True and dry["keepIf"]["reverted"] == 2, dry
    assert dry["counts"]["widened"] == 1 and dry["skippedByReason"]["costsConnection"] == 2
    assert _sig_widths(pcbnew, board) == [0.2, 0.2, 0.2]

    # default (not a dry run): the neck tracks are reverted, the far one is kept
    res = _repair(board).widen_tracks(req)
    assert res["success"], res
    rep = res["keepIf"]
    assert rep["checked"] and rep["kept"] and rep["reverted"] == 2, rep
    assert rep["revertRadiusMm"] == 2.0 and not rep.get("revertedAll")
    assert rep["before"] == 0 and rep["after"] == 0
    assert rep["newlyUnconnected"][0].split(" ")[0] in ("J1.1", "J2.1")
    assert res["counts"]["widened"] == 1
    assert res["skippedByReason"]["costsConnection"] == 2
    assert _sig_widths(pcbnew, board) == [0.2, 0.2, 1.6]
    assert _gnd_split(pcbnew, board) == 0


def test_dedupe_keep_if_reverts_a_widening_merge(pcbnew, tmp_path):
    board = _neck_board(pcbnew, tmp_path, debris=True)
    assert _gnd_split(pcbnew, board) == 0
    dry = _repair(board).dedupe_tracks({"dryRun": True})
    assert dry["counts"]["groups"] == 2 and "keepIf" not in dry, dry
    res = _repair(board).dedupe_tracks({})
    assert res["success"], res
    assert res["counts"]["groups"] == 0 and res["keepIf"]["reverted"] == 2, res
    assert res["keepIf"]["kept"] is False and len(res["reverted"]) == 2
    assert len(_tracks(board, "SIG")) == 5  # untouched
    assert _gnd_split(pcbnew, board) == 0
    # the narrowest width merges without costing anything
    res = _repair(board).dedupe_tracks({"width": "narrowest"})
    assert res["counts"]["groups"] == 2, res
    assert res["keepIf"]["checked"] is True and res["keepIf"]["reverted"] == 0
    assert _sig_widths(pcbnew, board) == [0.2, 0.2, 0.2]
    assert _gnd_split(pcbnew, board) == 0


def test_widen_requires_nets_and_target(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["SIG"])
    board = _reload(pcbnew, b, path)
    assert _repair(board).widen_tracks({"targetWidth": 0.5})["success"] is False
    assert _repair(board).widen_tracks({"nets": ["SIG"]})["success"] is False


# ------------------------------------------------------------------ detour_report


def test_detour_report_worst_first(pcbnew, tmp_path):
    b, path = _new_board(pcbnew, tmp_path, ["BT_RTS", "OK", "GND"])
    _smd_part(pcbnew, b, "U1", (10, 10), [("1", "BT_RTS", 0, 0, 1, 1), ("2", "OK", 0, 3, 1, 1)])
    _smd_part(pcbnew, b, "U2", (20, 10), [("1", "BT_RTS", 0, 0, 1, 1), ("2", "OK", 0, 3, 1, 1)])
    # BT_RTS: 10 mm apart, routed the long way round (36 mm)
    for a, c in [
        ((10, 10), (10, 2)),
        ((10, 2), (20, 2)),
        ((20, 2), (20, 10)),
        ((10, 2), (10, 1)),
        ((10, 1), (10, 2)),
    ]:
        _track(pcbnew, b, "BT_RTS", a, c)
    _track(pcbnew, b, "OK", (10, 13), (20, 13))
    board = _reload(pcbnew, b, path)
    res = _repair(board).detour_report({"ratioThreshold": 2})
    assert res["success"], res
    assert [r["net"] for r in res["nets"]] == ["BT_RTS", "OK"]
    top = res["nets"][0]
    assert top["mstMm"] == pytest.approx(10) and top["ratio"] == pytest.approx(2.8)
    assert res["counts"]["overThreshold"] == 1
    assert res["nets"][1]["ratio"] == pytest.approx(1.0)
    assert "unroutedConnections" not in top
    assert _repair(board).detour_report({"nets": ["OK"]})["counts"]["nets"] == 1


# ------------------------------------------------------------------ fix_duplicate_uuids


def test_fix_duplicate_uuids_on_cloned_footprints(pcbnew, tmp_path):
    from utils.uuid_audit import scan_file

    b, path = _new_board(pcbnew, tmp_path, ["GND"])
    src = _smd_part(pcbnew, b, "H1", (5, 5), [("1", "GND", 0, 0, 2, 2)])
    for i in range(2, 5):
        fp = pcbnew.FOOTPRINT(src)
        fp.SetReference(f"H{i}")
        fp.SetPosition(_v(pcbnew, 5 * i, 5))
        b.Add(fp)
    pcbnew.SaveBoard(str(path), b)
    rep = scan_file(str(path))
    assert rep is not None and rep["groups"][0]["kind"] == "footprint"
    assert rep["groups"][0]["copies"] == 4 and rep["groups"][0]["refs"][:2] == ["H1", "H2"]

    board = pcbnew.LoadBoard(str(path))
    dry = _repair(board).fix_duplicate_uuids({"dryRun": True})
    assert dry["reassigned"] >= 6 and dry["byKind"]["footprint"] == 3
    res = _repair(board).fix_duplicate_uuids({})
    assert res["success"] and res["reassigned"] == dry["reassigned"], res
    uuids = [fp.m_Uuid.AsString() for fp in board.GetFootprints()]
    assert len(set(uuids)) == 4
    pcbnew.SaveBoard(str(path), board)
    assert scan_file(str(path)) is None


# ------------------------------------------------------------------ run_drc (kicad-cli)


def test_run_drc_on_a_saved_file_places_starved_thermals_at_the_pad(pcbnew, tmp_path):
    """Part 3 #1 and #2, end to end with kicad-cli: no board loaded, boardPath given."""
    from commands.design_rules import DesignRuleCommands

    from tests.test_finishing_real import fill, footprint, nets, outline, zone

    b = pcbnew.BOARD()
    outline(pcbnew, b)
    n = nets(pcbnew, b, ["A", "GND"])
    footprint(
        pcbnew,
        b,
        "Resistor_SMD",
        "R_0603_1608Metric",
        "R1",
        10,
        10,
        pad_nets={"1": n["A"], "2": n["GND"]},
    )
    z = zone(pcbnew, b, n["GND"], pcbnew.F_Cu, [(5, 5), (20, 5), (20, 15), (5, 15)])
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_THERMAL)
    # fill keep-outs above and below R1.2 leave room for one thermal spoke only
    for pts in (
        [(10.3, 8), (12, 8), (12, 9.8), (10.3, 9.8)],
        [(10.3, 10.2), (12, 10.2), (12, 12), (10.3, 12)],
    ):
        zone(pcbnew, b, None, pcbnew.F_Cu, pts, rule=True).SetDoNotAllowZoneFills(True)
    fill(pcbnew, b)
    path = tmp_path / "starved.kicad_pcb"
    pcbnew.SaveBoard(str(path), b)

    cmds = DesignRuleCommands(None)
    res = cmds.run_drc({"boardPath": str(path)})
    assert res["success"], res
    starved = res["byType"].get("starved_thermal")
    assert starved, res["byType"]
    # the zone is named first and its position is its first corner (5, 5): use the pad's
    assert starved["first"][0]["at"] == [10.825, 10.0]
    assert res["checkedFile"] == str(path)
