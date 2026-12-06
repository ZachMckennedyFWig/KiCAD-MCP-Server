"""Real-pcbnew tests for the completion tools (MCP_UPGRADE_SPEC 3.4 / 3.5; MCP_ISSUES #76):
plan_escapes on a stock LQFP-48 (commit, lock, no via in an SMD pad, plane pins), the boxed-pin
test, and apply_escape_template's pinout check.

Requires KICAD_USE_REAL_PCBNEW=1, shapely and KiCad 10's stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_completion_real.py
"""

import json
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
    pytest.importorskip("shapely")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _lib(name: str) -> Path:
    for base in [
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    ]:
        if base and (Path(base) / f"{name}.pretty").is_dir():
            return Path(base) / f"{name}.pretty"
    pytest.skip(f"KiCad footprint library {name} not found")


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _track(pcbnew, board, net, a, b, layer, width=0.15, locked=False):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(layer)
    t.SetNet(board.FindNet(net))
    t.SetLocked(locked)
    board.Add(t)
    return t


PROJECT = {
    "net_settings": {
        "classes": [
            {
                "name": "Default",
                "clearance": 0.15,
                "track_width": 0.15,
                "via_diameter": 0.5,
                "via_drill": 0.25,
            }
        ]
    },
    "board": {"design_settings": {"rules": {"min_hole_clearance": 0.25, "min_hole_to_hole": 0.25}}},
}


def _pad(board, ref, num):
    return [p for p in board.FindFootprintByReference(ref).Pads() if p.GetNumber() == num][0]


def _xy(pcbnew, board, ref, num):
    p = _pad(board, ref, num).GetPosition()
    return pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)


def _make_board(pcbnew, tmp_path, name="esc", nets_override=None):
    """40 x 40 mm, 2 layers; U1 = LQFP-48 0.5 mm at (20, 20); pin n on net S<n>, pin 12 on
    +3V3 with a +3V3 zone on B.Cu (a plane pin), pins 24/36/48 on GND (no zone)."""
    from utils.footprint_swap import load_library_footprint

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, 40, 0), (40, 0, 40, 40), (40, 40, 0, 40), (0, 40, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    fp = load_library_footprint(str(_lib("Package_QFP")), "LQFP-48_7x7mm_P0.5mm")
    fp.SetReference("U1")
    fp.SetPosition(_v(pcbnew, 20, 20))
    b.Add(fp)
    nets = {}

    def net(name):
        if name not in nets:
            nets[name] = pcbnew.NETINFO_ITEM(b, name)
            b.Add(nets[name])
        return nets[name]

    for pad in fp.Pads():
        n = pad.GetNumber()
        name_ = {"12": "+3V3", "24": "GND", "36": "GND", "48": "GND"}.get(n, f"S{n}")
        if nets_override and n in nets_override:
            name_ = nets_override[n]
        pad.SetNet(net(name_))
    z = pcbnew.ZONE(b)
    z.SetLayer(pcbnew.B_Cu)
    z.SetNet(net("+3V3"))
    for x, y in [(1, 1), (39, 1), (39, 39), (1, 39)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    b.Add(z)
    path = tmp_path / f"{name}.kicad_pcb"
    (tmp_path / f"{name}.kicad_pro").write_text(json.dumps(PROJECT), encoding="utf-8")
    b.SetFileName(str(path))
    return b, path


class _Iface:
    def __init__(self, board, path):
        self.board = board
        self.path = str(path)

    def _current_board_path(self):
        return self.path

    def handle_command(self, name, params):  # no sub-steps in these tests
        return {"success": False, "message": f"{name} not available in the test"}


def _cmds(board, path):
    from commands.completion import CompletionCommands

    return CompletionCommands(_Iface(board, path))


def _smd_pad_boxes(pcbnew, board):
    out = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.GetAttribute() != pcbnew.PAD_ATTRIB_SMD:
                continue
            bb = p.GetBoundingBox()
            out.append(
                (
                    pcbnew.ToMM(bb.GetLeft()),
                    pcbnew.ToMM(bb.GetTop()),
                    pcbnew.ToMM(bb.GetRight()),
                    pcbnew.ToMM(bb.GetBottom()),
                )
            )
    return out


def test_plan_escapes_commits_locked_escapes_without_vias_in_pads(pcbnew, tmp_path):
    board, path = _make_board(pcbnew, tmp_path)
    res = _cmds(board, path).plan_escapes({"refs": ["U1"], "detail": "items", "limit": 100})
    assert res["success"], res
    assert res["planned"] >= 40, res
    assert res["written"]["segments"] >= res["planned"] - 5
    tracks = list(board.GetTracks())
    assert tracks and all(t.IsLocked() for t in tracks)
    vias = [t for t in tracks if t.GetClass() == "PCB_VIA"]
    assert len(vias) == res["vias"]
    boxes = _smd_pad_boxes(pcbnew, board)
    for v in vias:
        x, y = pcbnew.ToMM(v.GetPosition().x), pcbnew.ToMM(v.GetPosition().y)
        r = pcbnew.ToMM(v.GetWidth(pcbnew.F_Cu)) / 2
        for x0, y0, x1, y1 in boxes:
            assert not (x0 - r < x < x1 + r and y0 - r < y < y1 + r), "via in an SMD pad"
    plane = [c for c in res["commits"] if c["net"] == "+3V3"]
    assert plane and plane[0]["via"] is not None and plane[0]["plane"] is True


def test_plan_escapes_dry_run_and_only_bare(pcbnew, tmp_path):
    board, path = _make_board(pcbnew, tmp_path)
    cmds = _cmds(board, path)
    dry = cmds.plan_escapes({"pins": ["U1.1", "U1.2", "U1.3"], "dryRun": True})
    assert dry["dryRun"] and dry["planned"] == 3
    assert len(list(board.GetTracks())) == 0
    # pin 1 already has copper: with onlyBare it is not planned again
    a = _xy(pcbnew, board, "U1", "1")
    _track(pcbnew, board, "S1", a, (a[0] - 2.0, a[1]), pcbnew.F_Cu)
    res = cmds.plan_escapes({"pins": ["U1.1", "U1.2"], "dryRun": True, "detail": "items"})
    assert [c["pin"] for c in res["commits"]] == ["2"]


def test_boxed_test_tells_boxed_pins_from_free_ones(pcbnew, tmp_path):
    from commands.completion import boxed_test

    board, path = _make_board(pcbnew, tmp_path)
    pad = _pad(board, "U1", "6")
    assert boxed_test(board, pad, 2.0)["boxed"] is False
    x, y = _xy(pcbnew, board, "U1", "6")
    # wall pin 6 in on every side with a ring of other-net copper (pads stay passable)
    bb = pad.GetBoundingBox()
    x0, y0 = pcbnew.ToMM(bb.GetLeft()) - 0.55, pcbnew.ToMM(bb.GetTop()) - 0.55
    x1, y1 = pcbnew.ToMM(bb.GetRight()) + 0.55, pcbnew.ToMM(bb.GetBottom()) + 0.55
    ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    for a, b in zip(ring, ring[1:]):
        _track(pcbnew, board, "S30", a, b, pcbnew.F_Cu, 0.3)
    res = boxed_test(board, _pad(board, "U1", "6"), 2.0)
    assert res["boxed"] is True, res


def test_template_copies_matching_pinout_and_skips_a_different_one(pcbnew, tmp_path):
    src, src_path = _make_board(pcbnew, tmp_path, "src")
    a = _xy(pcbnew, src, "U1", "6")
    _track(pcbnew, src, "S6", a, (a[0] - 1.2, a[1]), pcbnew.F_Cu)
    _track(pcbnew, src, "S6", (a[0] - 1.2, a[1]), (a[0] - 1.6, a[1] + 0.4), pcbnew.F_Cu)
    pcbnew.SaveBoard(str(src_path), src)

    same, same_path = _make_board(pcbnew, tmp_path, "same")
    cmds = _cmds(same, same_path)
    ok = cmds.apply_escape_template(
        {"ref": "U1", "pad": "6", "sourceBoard": str(src_path), "nets": ["S6"]}
    )
    assert ok["success"], ok
    r = ok["results"][0]
    assert r.get("segments") == 2 and not r.get("skipped"), r
    copied = [t for t in same.GetTracks() if t.GetNetname() == "S6"]
    assert len(copied) == 2 and all(t.IsLocked() for t in copied)

    # MCP_ISSUES #76: pin 6 carries another net on the target -> skipped, nothing written
    other, other_path = _make_board(pcbnew, tmp_path, "other", nets_override={"6": "S7X"})
    cmds2 = _cmds(other, other_path)
    res = cmds2.apply_escape_template(
        {"ref": "U1", "pad": "6", "sourceBoard": str(src_path), "nets": ["S6"]}
    )
    r2 = res["results"][0]
    assert "pinout differs" in r2.get("skipped", ""), r2
    assert any("U1.6" in m for m in r2["mismatches"])
    assert not list(other.GetTracks())


# ------------------------------------------------ triage_opens (speed plan #4), #84 preflight


def test_board_opens_and_triage_classify_a_free_and_a_walled_pin(pcbnew, tmp_path):
    from commands.completion import board_opens

    board, path = _make_board(pcbnew, tmp_path, "tri", nets_override={"7": "S1"})
    opens = [o for o in board_opens(board) if o["net"] == "S1"]
    assert len(opens) == 1
    cmds = _cmds(board, path)
    free = cmds.triage_opens({"nets": ["S1"], "detail": "full"})
    assert free["success"] and free["triaged"] == 1, free
    assert free["items"][0]["class"] in ("far", "rip", "pinOrder"), free
    assert free["seconds"] < 10
    # wall pin 1 in with locked other-net copper: no router time fixes that
    pad = _pad(board, "U1", "1")
    bb = pad.GetBoundingBox()
    x0, y0 = pcbnew.ToMM(bb.GetLeft()) - 0.55, pcbnew.ToMM(bb.GetTop()) - 0.55
    x1, y1 = pcbnew.ToMM(bb.GetRight()) + 0.55, pcbnew.ToMM(bb.GetBottom()) + 0.55
    ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    for a, b in zip(ring, ring[1:]):
        _track(pcbnew, board, "S30", a, b, pcbnew.F_Cu, 0.3, locked=True)
    walled = cmds.triage_opens({"nets": ["S1"], "detail": "full"})
    row = walled["items"][0]
    assert row["class"] not in ("far", "rip"), walled
    assert walled["routable"] == 0 and row["class"] in walled["fixes"]


def test_neck_down_preflight_flags_a_class_wider_than_the_pitch(pcbnew, tmp_path):
    from utils.neck_preflight import neck_down_preflight

    board, path = _make_board(pcbnew, tmp_path, "neck")
    assert neck_down_preflight(board, str(path))["warnings"] == []
    wide = json.loads(json.dumps(PROJECT))
    wide["net_settings"]["classes"][0]["track_width"] = 0.3
    (tmp_path / "neck.kicad_pro").write_text(json.dumps(wide), encoding="utf-8")
    board2, path2 = _make_board(pcbnew, tmp_path, "neck2")
    (tmp_path / "neck2.kicad_pro").write_text(json.dumps(wide), encoding="utf-8")
    res = neck_down_preflight(board2, str(path2))
    assert res["classes"] and res["classes"][0]["class"] == "Default", res
    assert res["classes"][0]["pitchMm"] == pytest.approx(0.5, abs=0.01)
    assert "set_neck_down(netClass='Default'" in res["warnings"][0]
