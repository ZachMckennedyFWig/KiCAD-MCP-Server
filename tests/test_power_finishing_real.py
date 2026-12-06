"""Real-pcbnew tests for the power finishing tools (MCP_UPGRADE_SPEC 3.3; MCP_ISSUES #62, #75):
check_current, add_parallel_vias, power_corridors (+ suspend/rebuild), power_finish, the net
class via of add_via and move_component without position.unit.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad 10 with the stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_power_finishing_real.py
"""

import json
import math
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


def _track(pcbnew, board, net, a, b, layer, width):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(layer)
    t.SetNet(board.FindNet(net))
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


def _pad(board, ref, num):
    return [p for p in board.FindFootprintByReference(ref).Pads() if p.GetNumber() == num][0]


def _xy(pcbnew, board, ref, num):
    p = _pad(board, ref, num).GetPosition()
    return pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)


PROJECT = {
    "net_settings": {
        "classes": [
            {
                "name": "Default",
                "clearance": 0.2,
                "track_width": 0.2,
                "via_diameter": 0.5,
                "via_drill": 0.25,
            },
            {
                "name": "PWR_HI",
                "clearance": 0.2,
                "track_width": 0.3,
                "via_diameter": 0.8,
                "via_drill": 0.4,
            },
        ],
        "netclass_patterns": [{"netclass": "PWR_HI", "pattern": "VBUS"}],
    }
}


@pytest.fixture
def board(pcbnew, tmp_path):
    """80 x 40 mm, 2 layers, project file with net class PWR_HI (via 0.8/0.4) for VBUS.

    R1 (1206) at (10, 10) and R2 at (50, 10): R1.2 / R2.1 = +5V (facing each other), the
    other pads GND. R3 at (10, 30) and R4 at (50, 30): R3.2 / R4.1 = VBUS.
    R1.2 is power_out, R2.1 power_in (for path inference). No copper yet.
    """
    from utils.footprint_swap import load_library_footprint

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, 80, 0), (80, 0, 80, 40), (80, 40, 0, 40), (0, 40, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    nets = {}
    for name in ("+5V", "VBUS", "GND", "OTHER"):
        nets[name] = pcbnew.NETINFO_ITEM(b, name)
        b.Add(nets[name])
    res = str(_lib("Resistor_SMD"))
    for ref, x, y, n1, num in [
        ("R1", 10, 10, "+5V", "2"),
        ("R2", 50, 10, "+5V", "1"),
        ("R3", 10, 30, "VBUS", "2"),
        ("R4", 50, 30, "VBUS", "1"),
    ]:
        fp = load_library_footprint(res, "R_1206_3216Metric")
        fp.SetReference(ref)
        fp.SetPosition(_v(pcbnew, x, y))
        b.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(nets[n1] if pad.GetNumber() == num else nets["GND"])
    _pad(b, "R1", "2").SetPinType("power_out")
    _pad(b, "R2", "1").SetPinType("power_in")
    path = tmp_path / "pwr.kicad_pcb"
    (tmp_path / "pwr.kicad_pro").write_text(json.dumps(PROJECT), encoding="utf-8")
    b.SetFileName(str(path))
    return b


def _cmds(board, measure=None):
    from commands.power_finishing import PowerCommands

    return PowerCommands(lambda: board, measure)


def _p5v_path(amps=1.5):
    return [{"net": "+5V", "from": "R1.2", "to": "R2.1", "amps": amps}]


def _vias(board):
    return [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]


# ------------------------------------------------------------------ check_current


def test_narrow_5v_path_is_flagged(pcbnew, board):
    """The v2 finding: +5V routed at 0.1-0.15 mm for 1.5 A; DRC passes it."""
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.15)
    res = _cmds(board).check_current({"paths": _p5v_path(1.5)})
    assert res["success"], res
    assert res["summary"] == {"paths": 1, "flagged": 1, "byFlag": {"narrow": 1}}
    row = res["paths"][0]
    assert row["bottleneckMm"] == pytest.approx(0.15, abs=0.01)
    assert row["bottleneckAt"]["layer"] == "F.Cu"
    assert row["needMm"]["outer"] == pytest.approx(0.525, abs=0.005)
    assert "needs 0.525 mm" in row["hint"]


def test_wide_path_passes(pcbnew, board):
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 1.0)
    res = _cmds(board).check_current({"paths": _p5v_path(1.5), "detail": "items"})
    assert res["summary"]["flagged"] == 0
    assert res["paths"][0]["status"] == "ok"


def test_track_crossing_a_pad_counts_as_connected(pcbnew, board):
    """MCP_ISSUES #75: the track passes over R2.1 and ends 3 mm beyond it."""
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, (b[0] + 3.0, b[1]), pcbnew.F_Cu, 0.6)
    res = _cmds(board).check_current({"paths": _p5v_path(0.5)})
    assert res["summary"]["flagged"] == 0, res


def test_paths_are_inferred_from_pin_types(pcbnew, board):
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.15)
    res = _cmds(board).check_current({"amps": {"+5V": 1.5}})
    assert res["pathSource"] == "inferred"
    assert res["summary"]["paths"] == 1 and res["summary"]["flagged"] == 1
    row = res["paths"][0]
    assert row["from"] == ["R1.2"] and row["to"] == ["R2.1"] and row["amps"] == 1.5


def test_power_paths_file_is_read(pcbnew, board, tmp_path):
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.15)
    (tmp_path / "power_paths.yaml").write_text(
        "paths:\n  - from: R1.2\n    to: R2\n    amps: 0.2\n", encoding="utf-8"
    )
    res = _cmds(board).check_current({})
    assert res["pathSource"] == "power_paths.yaml"
    assert res["summary"] == {"paths": 1, "flagged": 0, "byFlag": {}}


def test_check_current_refills_in_memory_and_restores_the_fills(pcbnew, board):
    """A +5V pour (unfilled) is the only link: refilled for the check, then put back."""
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    z = pcbnew.ZONE(board)
    z.SetLayer(pcbnew.F_Cu)
    z.SetNet(board.FindNet("+5V"))
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
    for x, y in [
        (a[0] - 3, a[1] - 2),
        (b[0] + 3, a[1] - 2),
        (b[0] + 3, a[1] + 2),
        (a[0] - 3, a[1] + 2),
    ]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    board.Add(z)
    assert not z.IsFilled()
    res = _cmds(board).check_current({"paths": _p5v_path(1.5)})
    assert res["summary"]["flagged"] == 0, res
    assert not z.IsFilled()  # the board's fills are as they were
    stale = _cmds(board).check_current({"paths": _p5v_path(1.5), "refill": False})
    assert stale["paths"][0]["flags"] == ["noPath"]


# ------------------------------------------------------------------ parallel vias


def _vbus_two_layer_route(pcbnew, board):
    """R3.2 -F.Cu- via A (20,30) -B.Cu- via B (40,30) -F.Cu- R4.1, 1.5 mm wide, 0.6/0.3 vias.
    An OTHER track on B.Cu passes 1.3 mm above via A."""
    a, b = _xy(pcbnew, board, "R3", "2"), _xy(pcbnew, board, "R4", "1")
    _track(pcbnew, board, "VBUS", a, (20, 30), pcbnew.F_Cu, 1.5)
    _via(pcbnew, board, "VBUS", (20, 30))
    _track(pcbnew, board, "VBUS", (20, 30), (40, 30), pcbnew.B_Cu, 1.5)
    _via(pcbnew, board, "VBUS", (40, 30))
    _track(pcbnew, board, "VBUS", (40, 30), b, pcbnew.F_Cu, 1.5)
    other = _track(pcbnew, board, "OTHER", (15, 28.7), (25, 28.7), pcbnew.B_Cu, 0.2)
    return [{"net": "VBUS", "from": "R3.2", "to": "R4.1", "amps": 2.4}], other


def test_short_layer_change_gets_class_size_parallel_vias(pcbnew, board):
    paths, other = _vbus_two_layer_route(pcbnew, board)
    cmds = _cmds(board)
    before = cmds.check_current({"paths": paths})
    assert before["summary"]["byFlag"] == {"via": 1}
    assert before["paths"][0]["viaCapacityA"] == pytest.approx(1.0)

    dry = cmds.add_parallel_vias({"paths": paths, "dryRun": True})
    assert dry["counts"]["viasNeeded"] == 2 and dry["counts"]["viasPlaced"] == 2
    assert len(_vias(board)) == 2  # nothing written

    res = cmds.add_parallel_vias({"paths": paths})
    assert res["success"] and res["written"] == 2 + 4  # 2 vias, a stub on each layer
    new = [v for v in _vias(board) if abs(pcbnew.ToMM(v.GetDrillValue()) - 0.4) < 1e-6]
    assert len(new) == 2
    for v in new:
        assert pcbnew.ToMM(v.GetWidth(pcbnew.F_Cu)) == pytest.approx(0.8)  # PWR_HI class via
        assert v.GetNetname() == "VBUS"
        x, y = pcbnew.ToMM(v.GetPosition().x), pcbnew.ToMM(v.GetPosition().y)
        # clearance to the OTHER track (0.2 mm class clearance) and hole-to-hole to the old via
        if 15 <= x <= 25:
            assert abs(y - 28.7) - 0.4 - 0.1 >= 0.2 - 1e-6
        for old in ((20, 30), (40, 30)):
            assert math.hypot(x - old[0], y - old[1]) - 0.2 - 0.15 >= 0.25 - 1e-6
    for t in board.GetTracks():
        if t.GetClass() == "PCB_TRACK" and t.GetNetname() == "VBUS" and t.GetLayer() == pcbnew.B_Cu:
            # every VBUS stub on B.Cu keeps clearance to OTHER
            s, e = t.GetStart(), t.GetEnd()
            ys = (pcbnew.ToMM(s.y), pcbnew.ToMM(e.y))
            xs = (pcbnew.ToMM(s.x), pcbnew.ToMM(e.x))
            if min(xs) <= 25 and max(xs) >= 15:
                assert (
                    min(abs(y - 28.7) for y in ys) - pcbnew.ToMM(t.GetWidth()) / 2 - 0.1
                    >= 0.2 - 1e-6
                )
    after = cmds.check_current({"paths": paths})
    assert after["summary"]["flagged"] == 0, after
    assert other.GetNetname() == "OTHER"


def test_add_parallel_vias_reports_no_room(pcbnew, board):
    paths, _ = _vbus_two_layer_route(pcbnew, board)
    res = _cmds(board).add_parallel_vias({"paths": paths, "searchMm": 0.5, "dryRun": True})
    assert res["counts"]["viasPlaced"] == 0
    assert "consider re-placing" in res["hints"][0]


# ------------------------------------------------------------------ corridors


def _gnd_pour(pcbnew, board):
    z = pcbnew.ZONE(board)
    z.SetLayer(pcbnew.F_Cu)
    z.SetNet(board.FindNet("GND"))
    z.SetAssignedPriority(0)
    for x, y in [(1, 1), (79, 1), (79, 39), (1, 39)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    board.Add(z)
    return z


def test_corridors_built_widen_the_path_and_are_removable(pcbnew, board):
    from commands.power_finishing import corridor_zones, rebuild_corridors, suspend_corridors

    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.2)
    gnd = _gnd_pour(pcbnew, board)
    cmds = _cmds(board)
    before = cmds.check_current({"paths": _p5v_path(1.5)})
    assert before["summary"]["byFlag"] == {"narrow": 1}

    res = cmds.power_corridors({"paths": _p5v_path(1.5)})
    assert res["success"] and res["zones"] == 1, res
    zones = corridor_zones(board)
    assert [z.GetZoneName() for z in zones] == ["PWR_+5V_F.Cu_0"]
    z = zones[0]
    assert z.GetAssignedPriority() > gnd.GetAssignedPriority()
    assert pcbnew.ToMM(z.GetMinThickness()) == pytest.approx(0.2)
    assert z.GetPadConnection() == pcbnew.ZONE_CONNECTION_FULL
    assert z.IsFilled()
    after = cmds.check_current({"paths": _p5v_path(1.5), "refill": False})
    assert after["summary"]["flagged"] == 0, after
    assert after["paths"] == []

    # rebuilding replaces, it does not stack
    again = cmds.power_corridors({"paths": _p5v_path(1.5)})
    assert again["replaced"] == 1 and len(corridor_zones(board)) == 1

    # a window away from the route keeps it; one over it removes it
    far = cmds.power_corridors({"remove": True, "region": {"x1": 60, "y1": 30, "x2": 70, "y2": 38}})
    assert far["removed"] == 0 and len(corridor_zones(board)) == 1
    rec = suspend_corridors(board, (20, 5, 30, 15))
    assert [r["net"] for r in rec["removed"]] == ["+5V"] and corridor_zones(board) == []
    rebuilt = rebuild_corridors(board, rec, params={"paths": _p5v_path(1.5)})
    assert rebuilt["zones"] == 1 and len(corridor_zones(board)) == 1

    gone = cmds.power_corridors({"remove": True})
    assert gone["removed"] == 1 and corridor_zones(board) == []


# ------------------------------------------------------------------ power_finish


def _finish_board(pcbnew, board):
    paths, _ = _vbus_two_layer_route(pcbnew, board)
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.2)
    _gnd_pour(pcbnew, board)
    return paths + _p5v_path(1.5)


def test_power_finish_keeps_when_not_worse(pcbnew, board):
    paths = _finish_board(pcbnew, board)
    calls = []

    def measure(_b):
        calls.append(1)
        return {"realOpens": 3, "drcErrorCount": 0}

    res = _cmds(board, measure).power_finish({"paths": paths})
    assert res["success"] and res["kept"], res
    assert len(calls) == 2
    assert res["current"]["before"]["flagged"] == 2
    assert res["current"]["after"]["flagged"] == 0, res["flags"]
    assert res["steps"]["parallelVias"]["added"] == 2
    assert res["steps"]["corridors"]["zones"] >= 2


def test_power_finish_reverts_when_worse(pcbnew, board):
    from commands.power_finishing import corridor_zones

    paths = _finish_board(pcbnew, board)
    n_items = len(list(board.GetTracks()))
    seq = iter([{"realOpens": 3, "drcErrorCount": 0}, {"realOpens": 3, "drcErrorCount": 1}])
    res = _cmds(board, lambda _b: next(seq)).power_finish({"paths": paths})
    assert res["success"] and not res["kept"]
    assert "reverted" in res["keepRule"]
    assert len(list(board.GetTracks())) == n_items
    assert corridor_zones(board) == []
    assert res["current"]["after"]["flagged"] == 2
    assert any("consider re-placing" in (f.get("hint") or "") or f["flags"] for f in res["flags"])


def test_power_finish_dry_run_writes_nothing(pcbnew, board):
    paths = _finish_board(pcbnew, board)
    n_items = len(list(board.GetTracks()))
    res = _cmds(board, lambda _b: pytest.fail("no DRC on a dry run")).power_finish(
        {"paths": paths, "dryRun": True}
    )
    assert res["dryRun"] and res["parallelVias"]["needed"] == 2
    assert len(list(board.GetTracks())) == n_items


def test_power_finish_measures_with_kicad_cli(pcbnew, board):
    from commands.power_finishing import _measure_board
    from utils.kicad_cli import resolve_kicad_cli

    if not resolve_kicad_cli():
        pytest.skip("kicad-cli not found")
    from utils.hidden_windows import install

    install()
    paths = _finish_board(pcbnew, board)
    m = _measure_board(board)
    assert m is not None and m["realOpens"] >= 0 and m["drcErrorCount"] >= 0
    res = _cmds(board).power_finish({"paths": paths})
    assert res["success"], res
    assert res["measure"]["before"] is not None and res["measure"]["after"] is not None


# ------------------------------------------------------------------ #62


def test_add_via_defaults_to_the_net_class_via(pcbnew, board):
    from commands.routing import RoutingCommands

    rc = RoutingCommands(board)
    res = rc.add_via({"position": {"x": 30, "y": 20}, "net": "VBUS"})
    assert res["success"], res
    assert res["via"]["size"] == pytest.approx(0.8) and res["via"]["drill"] == pytest.approx(0.4)
    assert res["via"]["sizedBy"] == "net class PWR_HI"
    res = rc.add_via({"position": {"x": 32, "y": 20}, "net": "+5V"})
    assert res["via"]["size"] == pytest.approx(0.5) and res["via"]["drill"] == pytest.approx(0.25)
    res = rc.add_via({"position": {"x": 34, "y": 20}, "net": "VBUS", "size": 0.6, "drill": 0.3})
    assert res["via"]["size"] == pytest.approx(0.6) and res["via"]["sizedBy"] == "params"


def test_move_component_position_unit_defaults_to_mm(pcbnew, board):
    from commands.component import ComponentCommands

    cc = ComponentCommands(board, library_manager=object())
    res = cc.move_component({"reference": "R1", "position": {"x": 12.5, "y": 7.5}})
    assert res["success"], res
    pos = board.FindFootprintByReference("R1").GetPosition()
    assert (pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)) == (pytest.approx(12.5), pytest.approx(7.5))
    assert res["component"]["position"]["unit"] == "mm"


# ------------------------------------------------------------------ #97 / #103 / speed plan #12


def _add_res(pcbnew, board, ref, at, net1, net2="OTHER"):
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(str(_lib("Resistor_SMD")), "R_1206_3216Metric")
    fp.SetReference(ref)
    fp.SetPosition(_v(pcbnew, *at))
    board.Add(fp)
    for pad in fp.Pads():
        pad.SetNet(board.FindNet(net1 if pad.GetNumber() == "1" else net2))
    return fp


def _fine_part(pcbnew, board, ref, at, top_y, bottom_y, net="OTHER"):
    """4 pads 0.3 x 1.0 (escape along y), 0.65 mm pitch: two above, two below; all on ``net``
    and unrouted, so each top pad's escape corridor points up (-y)."""
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    fp.SetPosition(_v(pcbnew, *at))
    board.Add(fp)
    k = 0
    for y in (top_y, bottom_y):
        for dx in (-0.325, 0.325):
            k += 1
            pad = pcbnew.PAD(fp)
            pad.SetNumber(str(k))
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(_v(pcbnew, 0.3, 1.0))
            ls = pcbnew.LSET()
            ls.AddLayer(pcbnew.F_Cu)
            pad.SetLayerSet(ls)
            fp.Add(pad)
            pad.SetPosition(_v(pcbnew, at[0] + dx, y))
            pad.SetNet(board.FindNet(net))
    return fp


def _trunk_with_sense_branch(pcbnew, board):
    """+5V trunk R1.2 -> R2.1 on F.Cu (y = 10) and a 0.2 mm branch from (30, 10) to R5.1, a
    sense divider at (30, 24): not on the R1 -> R2 current path."""
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    trunk1 = _track(pcbnew, board, "+5V", a, (30, a[1]), pcbnew.F_Cu, 0.2)
    trunk2 = _track(pcbnew, board, "+5V", (30, a[1]), b, pcbnew.F_Cu, 0.2)
    _add_res(pcbnew, board, "R5", (30 + 1.475, 24), "+5V")
    s = _xy(pcbnew, board, "R5", "1")
    branch = _track(pcbnew, board, "+5V", (30, a[1]), s, pcbnew.F_Cu, 0.2)
    return trunk1, trunk2, branch


def test_path_copper_drops_a_sense_branch(pcbnew, board):
    from commands import power_paths as pp
    from commands.power_finishing import read_net_copper

    _t1, _t2, branch = _trunk_with_sense_branch(pcbnew, board)
    nc = read_net_copper(board, ["+5V"])["+5V"]
    res = pp.path_copper(nc, _p5v_path())
    assert res["found"]
    on = {nc.tracks[i].uuid for i in res["tracks"]}
    assert branch.m_Uuid.AsString() not in on and len(on) == 2
    # the ends not joined yet: nothing found
    res2 = pp.path_copper(nc, [{"net": "+5V", "from": ["R1.2"], "to": ["R5.2"], "amps": 1}])
    assert not res2["found"]


def test_corridors_follow_only_the_from_to_path(pcbnew, board):
    _trunk_with_sense_branch(pcbnew, board)
    cmds = _cmds(board)
    only = cmds.power_corridors({"paths": _p5v_path(1.5), "dryRun": True})
    assert only["success"], only
    assert only["offPath"]["+5V"]["segments"] == 1
    assert only["offPath"]["+5V"]["mm"] == pytest.approx(14.0, abs=0.6)
    every = cmds.power_corridors({"paths": _p5v_path(1.5), "dryRun": True, "pathsOnly": False})
    assert "offPath" not in every
    area = lambda r: sum(c["areaMm2"] for c in r["corridors"])  # noqa: E731
    assert area(every) - area(only) > 5.0  # the 14 mm branch at 0.525 mm
    # power_finish's dry run reports the same
    fin = cmds.power_finish({"paths": _p5v_path(1.5), "dryRun": True})
    assert fin["corridors"]["offPath"]["+5V"]["segments"] == 1


def test_corridors_cut_a_bare_pin_escape_and_escape_reach_is_a_param(pcbnew, board):
    """#103: a bare fine-pitch pin's escape lane up to the +5V trunk is cut out of the pour."""
    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.2)
    _fine_part(pcbnew, board, "U9", (30, 13.5), 12.5, 15.0)
    cmds = _cmds(board)
    off = cmds.power_corridors({"paths": _p5v_path(1.5), "dryRun": True, "escapeReachMm": 0})
    assert off["zones"] == 1
    cut = cmds.power_corridors({"paths": _p5v_path(1.5), "dryRun": True, "escapeReachMm": 3})
    assert cut["zones"] == 2, cut  # the lane splits the corridor
    assert sum(c["areaMm2"] for c in cut["corridors"]) < sum(c["areaMm2"] for c in off["corridors"])
    bad = cmds.power_corridors({"paths": _p5v_path(1.5), "dryRun": True, "escapeReachMm": -1})
    assert bad["success"] is False
    # written zones carry the cut (two zones, both filled)
    res = cmds.power_corridors({"paths": _p5v_path(1.5), "escapeReachMm": 3})
    assert res["zones"] == 2 and res["refilled"]


def test_corridor_hole_is_written_as_a_zone_hole(pcbnew, board):
    """A lane cut fully inside a wide corridor stays a hole of the zone."""
    from commands.power_finishing import corridor_zones

    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.2)
    # pads inside the 6 mm corridor band; corridor width via widths
    _fine_part(pcbnew, board, "U9", (30, 11.5), 11.0, 13.5)
    cmds = _cmds(board)
    res = cmds.power_corridors(
        {"paths": _p5v_path(1.5), "widths": {"+5V": 8.0}, "escapeReachMm": 0.5}
    )
    assert res["success"], res
    holes = sum(z.Outline().HoleCount(0) for z in corridor_zones(board))
    assert holes >= 1


def test_widen_tracks_paths_only_skips_the_branch(pcbnew, board):
    from commands.track_cleanup import widen_tracks

    _t1, _t2, branch = _trunk_with_sense_branch(pcbnew, board)
    res = widen_tracks(
        board,
        {
            "nets": ["+5V"],
            "targetWidth": 0.5,
            "pathsOnly": True,
            "paths": _p5v_path(1.5),
            "dryRun": True,
        },
    )
    assert res["success"], res
    assert res["skippedByReason"].get("offPath") == 1
    assert res["counts"]["widened"] == 2
    assert res["paths"] == {"nets": 1, "offPathSkipped": 1}
    every = widen_tracks(board, {"nets": ["+5V"], "targetWidth": 0.5, "dryRun": True})
    assert every["counts"]["widened"] == 3


def test_widen_tracks_stops_at_a_bare_pin_escape_corridor(pcbnew, board):
    from commands.track_cleanup import widen_tracks

    a, b = _xy(pcbnew, board, "R1", "2"), _xy(pcbnew, board, "R2", "1")
    _track(pcbnew, board, "+5V", a, b, pcbnew.F_Cu, 0.2)
    # top pads at y = 12 (h 1.0): escape lane reaches y = 12 - 0.5 - 1.0 = 10.5, r 0.15
    _fine_part(pcbnew, board, "U9", (30, 13.2), 12.0, 14.4)
    res = widen_tracks(board, {"nets": ["+5V"], "targetWidth": 1.0, "dryRun": True})
    assert res["counts"]["limited"] == 1, res
    assert res["limited"][0]["limitedBy"].startswith("escape U9.")
    assert res["limited"][0]["newWidth"] <= 0.7 + 1e-6
    assert res["escapeLimited"] == 1
    free = widen_tracks(
        board, {"nets": ["+5V"], "targetWidth": 1.0, "dryRun": True, "escapeReachMm": 0}
    )
    assert free["counts"]["widened"] == 1 and "escapeLimited" not in free
