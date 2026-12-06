"""Real-pcbnew tests for audit_copper_geometry / normalize_copper (MCP_ISSUES #131).

Requires KICAD_USE_REAL_PCBNEW=1::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_copper_normalize_real.py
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


def _track(pcbnew, board, net, a, b, width=0.2, locked=False):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(board.FindNet(net))
    t.SetLocked(locked)
    board.Add(t)
    return t


def _via(pcbnew, board, net, at, size=0.6, drill=0.3):
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(_v(pcbnew, *at))
    try:
        v.SetWidth(pcbnew.FromMM(size))
    except TypeError:
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(size))
    v.SetDrill(pcbnew.FromMM(drill))
    v.SetNet(board.FindNet(net))
    board.Add(v)
    return v


def _pad(pcbnew, board, ref, net, at, size=(1.0, 1.0)):
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    fp.SetPosition(_v(pcbnew, *at))
    board.Add(fp)
    pad = pcbnew.PAD(fp)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    pad.SetShape(pcbnew.PAD_SHAPE_RECT)
    pad.SetSize(_v(pcbnew, *size))
    ls = pcbnew.LSET()
    ls.AddLayer(pcbnew.F_Cu)
    pad.SetLayerSet(ls)
    fp.Add(pad)
    pad.SetPosition(_v(pcbnew, *at))
    pad.SetNet(board.FindNet(net))
    return fp


def _board(pcbnew, tmp_path):
    """Nets with one kind of debris each (A: duplicate, overshoot, near-zero, island; S: end
    off-centre in a via; C: near-miss ends; E: acute spike; F: free end; L: locked duplicate)."""
    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, 50, 0), (50, 0, 50, 40), (50, 40, 0, 40), (0, 40, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    for n in ["A", "S", "C", "E", "F", "L"]:
        b.Add(pcbnew.NETINFO_ITEM(b, n))
    # A
    _pad(pcbnew, b, "R1", "A", (5, 5))
    _pad(pcbnew, b, "R2", "A", (25, 5))
    _track(pcbnew, b, "A", (5, 5), (15, 5))
    _track(pcbnew, b, "A", (15, 5), (25.8, 5))  # overshoots R2's pad by 0.3 mm
    _track(pcbnew, b, "A", (8, 5), (12, 5))  # covered duplicate
    _track(pcbnew, b, "A", (15, 5), (15.004, 5))  # near-zero
    _track(pcbnew, b, "A", (30, 35), (33, 35))  # island
    _track(pcbnew, b, "A", (33, 35), (33, 37))
    # S: F track ends off-centre in a via, B track continues, via, F to the pad
    _pad(pcbnew, b, "R3", "S", (5, 15))
    _pad(pcbnew, b, "R4", "S", (25, 15))
    _track(pcbnew, b, "S", (5, 15), (14.85, 15.05))
    _via(pcbnew, b, "S", (15, 15))
    bt = _track(pcbnew, b, "S", (15, 15), (20, 15))
    bt.SetLayer(pcbnew.B_Cu)
    _via(pcbnew, b, "S", (20, 15))
    _track(pcbnew, b, "S", (20, 15), (25, 15))
    # C: two halves whose ends miss by 0.05 mm
    _pad(pcbnew, b, "R5", "C", (5, 22))
    _pad(pcbnew, b, "R6", "C", (25, 22))
    _track(pcbnew, b, "C", (5, 22), (15, 22))
    _track(pcbnew, b, "C", (15.05, 22), (25, 22))
    # E: a V spike from the pad and back
    _pad(pcbnew, b, "R7", "E", (5, 28))
    _pad(pcbnew, b, "R8", "E", (25, 28))
    _track(pcbnew, b, "E", (5, 28), (15, 28))
    _track(pcbnew, b, "E", (15, 28), (14, 28.6))  # a V spike away from pads and vias
    _track(pcbnew, b, "E", (14, 28.6), (25, 28))
    # F: a stub with a free end
    _pad(pcbnew, b, "R9", "F", (40, 10))
    _track(pcbnew, b, "F", (40, 10), (44, 10))
    # L: a locked duplicate stays
    _pad(pcbnew, b, "R10", "L", (5, 33))
    _pad(pcbnew, b, "R11", "L", (20, 33))
    _track(pcbnew, b, "L", (5, 33), (20, 33))
    _track(pcbnew, b, "L", (8, 33), (12, 33), locked=True)
    path = tmp_path / "n.kicad_pcb"
    pcbnew.SaveBoard(str(path), b)
    board = pcbnew.LoadBoard(str(path))
    board.BuildConnectivity()
    return board


def _unconnected(board):
    board.BuildConnectivity()
    return board.GetConnectivity().GetUnconnectedCount(True)


def _cmds(board):
    from commands.copper_normalize import CopperNormalizeCommands

    return CopperNormalizeCommands(lambda: board)


def _uuid(t):
    return t.m_Uuid.AsString()


def _geom(board):
    out = []
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            p = t.GetPosition()
            out.append(("V", t.GetNetname(), p.x, p.y))
        else:
            out.append(("T", t.GetNetname(), t.GetStart().x, t.GetStart().y, t.GetEnd().x))
    return sorted(out)


def test_audit_lists_every_category_with_uuids(pcbnew, tmp_path):
    board = _board(pcbnew, tmp_path)
    res = _cmds(board).audit_copper_geometry({"detail": "items", "limit": 50})
    assert res["success"], res
    c = res["counts"]
    assert c["duplicates"] >= 2  # A's and L's
    assert c["overshoots"] >= 1 and c["offCentreVia"] == 1 and c["nearZero"] == 1
    assert c["islands"] == 1 and c["freeEnds"] >= 1 and c["acuteCorners"] >= 1
    nets = {r["net"] for r in res["items"]["overshoots"]}
    assert "A" in nets
    assert res["items"]["offCentreVia"][0]["net"] == "S"
    assert all(len(r["uuid"]) == 36 for r in res["items"]["duplicates"])
    assert res["items"]["islands"][0]["items"] == 2
    assert any(r["net"] == "F" for r in res["items"]["freeEnds"])
    only = _cmds(board).audit_copper_geometry({"nets": ["C"]})
    assert set(only["topNets"]) <= {"C"}


def test_dry_run_changes_nothing(pcbnew, tmp_path):
    board = _board(pcbnew, tmp_path)
    before = _geom(board)
    res = _cmds(board).normalize_copper({"dryRun": True, "detail": "full"})
    assert res["success"] and res["dryRun"] and res["_skipAutoSave"], res
    assert res["changed"]["duplicates"] >= 1 and res["changed"]["islands"] == 2
    assert _geom(board) == before


def test_normalize_repairs_and_keeps_connectivity(pcbnew, tmp_path):
    board = _board(pcbnew, tmp_path)
    u0 = _unconnected(board)
    locked = [t for t in board.GetTracks() if t.IsLocked()]
    res = _cmds(board).normalize_copper({"detail": "full"})
    assert res["success"], res
    ch = res["changed"]
    assert ch["duplicates"] == 1  # A's; L's copy is locked
    assert ch["trimmed"] >= 1 and ch["recentred"] == 1 and ch["snapped"] >= 1
    assert ch["nearZero"] == 1 and ch["islands"] == 2
    assert not res["netsRolledBack"], res["netsRolledBack"]
    assert _unconnected(board) <= u0
    assert res["unconnected"]["after"] <= res["unconnected"]["before"]
    assert all(t.IsLocked() for t in locked) and len([t for t in board.GetTracks() if t.IsLocked()])
    # the S track now ends on the via centre, the A overshoot stops at R2's centre
    ends = {
        (round(pcbnew.ToMM(t.GetEnd().x), 3), round(pcbnew.ToMM(t.GetEnd().y), 3))
        for t in board.GetTracks()
        if t.GetClass() == "PCB_TRACK"
    }
    assert (15.0, 15.0) in ends and (25.0, 5.0) in ends and (25.8, 5.0) not in ends
    a_tracks = [t for t in board.GetTracks() if t.GetNetname() == "A"]
    assert len(a_tracks) == 2  # the route; duplicate, near-zero and island gone
    again = _cmds(board).audit_copper_geometry({})
    for k in ("duplicates", "offCentreVia", "nearZero", "islands", "overshoots"):
        assert again["counts"][k] <= (1 if k == "duplicates" else 0), (k, again["counts"])


def test_a_net_that_kicad_sees_break_is_rolled_back_alone(pcbnew, tmp_path, monkeypatch):
    from commands import copper_normalize as cn

    board = _board(pcbnew, tmp_path)
    u0 = _unconnected(board)
    a_route = [
        t
        for t in board.GetTracks()
        if t.GetNetname() == "A"
        and t.GetClass() == "PCB_TRACK"
        and round(pcbnew.ToMM(t.GetStart().x), 3) == 5.0
    ][0]
    real = cn.plan_normalize

    def broken(*a, **k):
        plan = real(*a, **k)
        plan.dels[_uuid(a_route)] = "duplicates"  # a plan bug: the route itself
        return plan

    monkeypatch.setattr(cn, "plan_normalize", broken)
    n_a = len([t for t in board.GetTracks() if t.GetNetname() == "A"])
    res = _cmds(board).normalize_copper({})
    assert res["success"], res
    assert "A" in res["netsRolledBack"]
    assert "S" not in res["netsRolledBack"] and res["changed"]["recentred"] == 1
    assert len([t for t in board.GetTracks() if t.GetNetname() == "A"]) == n_a
    assert _unconnected(board) <= u0


def test_normalize_nets_limits_to_the_given_nets(pcbnew, tmp_path):
    from commands.copper_normalize import normalize_nets

    board = _board(pcbnew, tmp_path)
    res = normalize_nets(board, ["S"])
    assert res["netsTouched"] == ["S"] and res["changed"]["recentred"] == 1
    assert res["changed"]["duplicates"] == 0
