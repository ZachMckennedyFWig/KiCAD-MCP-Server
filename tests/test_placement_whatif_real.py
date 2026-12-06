"""Real-pcbnew tests for the what-if placement tools (commands/placement_whatif.py),
check_crystal (commands/crystal_check.py) and swap_pins (commands/pin_swap_direct.py).

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_placement_whatif_real.py
"""

import os
import sys
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))
sys.path.insert(0, str(Path(__file__).parent))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _lib(lib: str) -> Path:
    for base in (
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    ):
        if base and (Path(base) / f"{lib}.pretty").is_dir():
            return Path(base) / f"{lib}.pretty"
    pytest.skip(f"KiCad footprint library {lib} not found")


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _outline(pcbnew, board, pts):
    for a, b in zip(pts, pts[1:] + pts[:1]):
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(_v(pcbnew, *a))
        s.SetEnd(_v(pcbnew, *b))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(pcbnew.FromMM(0.1))
        board.Add(s)


def _nets(pcbnew, board, names):
    out = {}
    for n in names:
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        out[n] = item
    return out


def _fp(pcbnew, board, lib, name, ref, x, y, nets=None, rot=0.0):
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(str(_lib(lib)), name)
    fp.SetReference(ref)
    fp.SetPosition(_v(pcbnew, x, y))
    board.Add(fp)
    if rot:
        fp.SetOrientationDegrees(rot)
    for pad in fp.Pads():
        net = (nets or {}).get(str(pad.GetNumber()))
        if net is not None:
            pad.SetNet(net)
    return fp


def _track(pcbnew, board, net, a, b, width=0.25):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(net)
    board.Add(t)
    return t


def _iface(path):
    from unittest.mock import patch

    from kicad_interface import KiCADInterface
    from utils import hidden_windows

    hidden_windows.install()
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        iface = KiCADInterface()
    opened = iface.handle_command("open_board", {"boardPath": str(path)})
    assert opened.get("success"), opened
    return iface


def _routed_board(pcbnew, tmp_path, with_r3=False):
    """U1 (SOIC-8 at 20, 20); R1 / R2 right of it. A: U1.8 - R1.1, B: U1.5 - R2.1,
    GND: R1.2 - R2.2, all routed straight on F.Cu. With ``with_r3``: R3 far away, its
    pad 1 on net C (to U1.1) unrouted."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, [(0, 0), (60, 0), (60, 40), (0, 40)])
    n = _nets(pcbnew, board, ["A", "B", "C", "GND"])
    _fp(pcbnew, board, "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", "U1", 20, 20,
        {"8": n["A"], "5": n["B"], "1": n["C"]})  # fmt: skip
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 30, 18.095,
        {"1": n["A"], "2": n["GND"]})  # fmt: skip
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R2", 30, 21.905,
        {"1": n["B"], "2": n["GND"]})  # fmt: skip
    u1 = board.FindFootprintByReference("U1")
    pads = {p.GetNumber(): p.GetPosition() for p in u1.Pads()}
    r1 = {p.GetNumber(): p.GetPosition() for p in board.FindFootprintByReference("R1").Pads()}
    r2 = {p.GetNumber(): p.GetPosition() for p in board.FindFootprintByReference("R2").Pads()}

    def mm(p):
        return (p.x / 1e6, p.y / 1e6)

    _track(pcbnew, board, n["A"], mm(pads["8"]), mm(r1["1"]))
    _track(pcbnew, board, n["B"], mm(pads["5"]), mm(r2["1"]))
    _track(pcbnew, board, n["GND"], mm(r1["2"]), mm(r2["2"]))
    if with_r3:
        _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R3", 45, 32, {"1": n["C"]})
    path = tmp_path / "w.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    (tmp_path / "w.kicad_pro").write_text("{}\n", encoding="utf-8")
    return path


def _pos(board, ref):
    p = board.FindFootprintByReference(ref).GetPosition()
    return round(p.x / 1e6, 3), round(p.y / 1e6, 3)


# ------------------------------------------------------------------ placement_probe


def test_probe_ranks_a_legal_move_above_an_overlapping_one(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path))
    tracks = len(iface.board.GetTracks())
    res = iface.handle_command(
        "placement_probe",
        {"moves": [{"ref": "R1", "x": 21.0, "y": 18.0, "label": "on U1"},
                   {"ref": "R1", "dx": 1.0, "label": "right"}]},
    )  # fmt: skip
    assert res["success"], res
    cands = res["candidates"]
    on_u1, right = cands[0], cands[1]
    assert on_u1["ok"] is False and "U1" in on_u1["parts"][0]["courtyard"]
    assert right["ok"] is True, right
    assert right["rank"] == 1 and res["best"] == 1
    assert right["airwireMm"]["after"] > right["airwireMm"]["before"]
    esc = right["parts"][0]["escapes"]
    assert esc["pads"] == 2 and esc["minFree"] >= 1
    assert "congestion" in right["parts"][0]
    # nothing written
    assert _pos(iface.board, "R1") == (30.0, 18.095)
    assert len(iface.board.GetTracks()) == tracks


def test_probe_flags_a_pad_on_foreign_copper(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path))
    # R1 pad 2 (GND) lands on track B (y 21.905): a short
    res = iface.handle_command("placement_probe", {"moves": [{"ref": "R1", "x": 25.0,
                                                              "y": 21.905}]})  # fmt: skip
    assert res["success"], res
    part = res["candidates"][0]["parts"][0]
    assert part["copperConflicts"] >= 1 and res["candidates"][0]["ok"] is False


# ------------------------------------------------------------------ nudge


def test_nudge_keeps_a_move_that_reroutes_cleanly(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path))
    res = iface.handle_command("nudge", {"refs": ["R1"], "dx": 2.0, "maxSeconds": 10})
    assert res["success"], res
    assert res["kept"] is True, res
    assert res["after"]["opens"] == 0 and res["after"]["errors"] == 0, res
    assert _pos(iface.board, "R1") == (32.0, 18.095)
    assert res["ripped"] >= 2 and res["added"] >= 2


def test_nudge_reverts_a_move_that_adds_errors(pcbnew, tmp_path):
    path = _routed_board(pcbnew, tmp_path)
    iface = _iface(path)
    before = sorted(
        (t.GetNetname(), t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
        for t in iface.board.GetTracks()
    )
    mtime = path.stat().st_mtime_ns
    res = iface.handle_command("nudge", {"refs": ["R1"], "dx": -8.5, "maxSeconds": 5})
    assert res["success"], res
    assert res["kept"] is False and "errors rose" in res["message"], res
    assert _pos(iface.board, "R1") == (30.0, 18.095)
    after = sorted(
        (t.GetNetname(), t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
        for t in iface.board.GetTracks()
    )
    assert after == before
    assert path.stat().st_mtime_ns == mtime  # reverted: no save


def test_nudge_dry_run_restores_the_board(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path))
    n = len(iface.board.GetTracks())
    res = iface.handle_command("nudge", {"refs": ["R1"], "dx": 2.0, "dryRun": True,
                                         "maxSeconds": 10})  # fmt: skip
    assert res["success"] and res["kept"] is False and res["dryRun"] is True, res
    assert res["message"].startswith("Would keep"), res
    assert _pos(iface.board, "R1") == (30.0, 18.095)
    assert len(iface.board.GetTracks()) == n


def test_nudge_validates(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path))
    assert iface.handle_command("nudge", {"refs": ["R1"]})["success"] is False
    assert iface.handle_command("nudge", {"refs": ["NOPE"], "dx": 1})["success"] is False
    bad = iface.handle_command("nudge", {"refs": ["R1"], "dx": 1, "keepIf": "x"})
    assert bad["success"] is False


# ------------------------------------------------------------------ relocate_part


def test_relocate_part_moves_a_part_where_it_routes(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path, with_r3=True))
    res = iface.handle_command(
        "relocate_part",
        {"ref": "R3", "near": "U1.1", "radius": 4.0, "step": 0.5, "top": 2,
         "maxSeconds": 10},
    )  # fmt: skip
    assert res["success"], res
    assert res["kept"] is True, res
    assert res["before"]["opens"] == 1 and res["after"]["opens"] == 0, res
    x, y = _pos(iface.board, "R3")
    assert abs(x - 17.525) < 5 and abs(y - 18.095) < 5
    # its courtyard is clear of U1
    chk = iface.handle_command("check_courtyard_overlaps", {"refs": ["R3"]})
    assert chk["overlaps"] == [], chk


def test_relocate_part_dry_run_changes_nothing(pcbnew, tmp_path):
    iface = _iface(_routed_board(pcbnew, tmp_path, with_r3=True))
    n = len(iface.board.GetTracks())
    res = iface.handle_command(
        "relocate_part",
        {"ref": "R3", "near": "U1.1", "radius": 4.0, "step": 0.5, "top": 1, "dryRun": True,
         "maxSeconds": 10},
    )  # fmt: skip
    assert res["success"] and res["kept"] is False, res
    assert res["best"]["opens"] == 0
    assert _pos(iface.board, "R3") == (45.0, 32.0)
    assert len(iface.board.GetTracks()) == n


# ------------------------------------------------------------------ check_crystal


def _crystal_board(pcbnew, rot=0.0):
    """U1's XI (pin 8, top right) and XO (pin 5, bottom right) go to Y1 pads 1 (bottom
    left) and 3 (top right): the links cross until Y1 turns 180."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, [(0, 0), (60, 0), (60, 40), (0, 40)])
    n = _nets(pcbnew, board, ["XI", "XO", "GND"])
    _fp(pcbnew, board, "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", "U1", 20, 20,
        {"8": n["XI"], "5": n["XO"], "4": n["GND"]})  # fmt: skip
    _fp(pcbnew, board, "Crystal", "Crystal_SMD_3225-4Pin_3.2x2.5mm", "Y1", 28, 20,
        {"1": n["XI"], "3": n["XO"], "2": n["GND"], "4": n["GND"]}, rot=rot)  # fmt: skip
    _fp(pcbnew, board, "Capacitor_SMD", "C_0402_1005Metric", "C1", 28, 24,
        {"1": n["XI"], "2": n["GND"]})  # fmt: skip
    return board


def test_check_crystal_flags_crossed_links_and_suggests_the_turn(pcbnew):
    from commands.crystal_check import check_crystal

    res = check_crystal(_crystal_board(pcbnew), {})
    assert res["success"], res
    assert res["counts"]["checked"] == 1 and res["counts"]["crossed"] == 1
    row = res["crystals"][0]
    assert row["ic"] == "U1" and row["crossed"] is True
    best = next(r for r in row["rotations"] if r["rotation"] == row["suggestedRotation"])
    assert best["crossed"] is False and best["turnBy"] != 0
    assert next(r for r in row["rotations"] if r["turnBy"] == 180.0)["crossed"] is False
    assert any("cross" in p for p in row["problems"])
    assert {c["ref"] for c in row["loadCaps"]} == {"C1"}
    # turned the right way: no crossing
    ok = check_crystal(_crystal_board(pcbnew, rot=180.0), {})
    assert ok["counts"]["crossed"] == 0
    assert ok["crystals"][0]["crossed"] is False


# ------------------------------------------------------------------ swap_pins

ALTS = {"5": "TIM2_CH1", "6": "TIM2_CH2", "7": "USART2_TX", "8": "TIM2_CH4"}


def _alt_project(tmp_path):
    """The plan_pin_swaps project with alternate functions on U1's pins 5-8; pins 5, 7
    and 8 have their alternate selected on the placed symbol."""
    from test_stage_placement_real import FONT, _swap_project, _uuid

    board, path = _swap_project(tmp_path / "p")
    sch = path.with_suffix(".kicad_sch")
    text = sch.read_text(encoding="utf-8")
    for num, alt in ALTS.items():
        old = f'(number "{num}" {FONT}))'
        assert old in text
        text = text.replace(old, f'(number "{num}" {FONT}) (alternate "{alt}" output line))')
        if num != "6":
            u = _uuid(100 + int(num))
            text = text.replace(f'(pin "{num}" (uuid "{u}"))',
                                f'(pin "{num}" (uuid "{u}") (alternate "{alt}"))')  # fmt: skip
    sch.write_bytes(text.encode("utf-8"))
    return board, path


def _pad_nets(board):
    return {p.GetNumber(): p.GetNetname() for p in board.FindFootprintByReference("U1").Pads()}


def test_swap_pins_symbol_alternates(pcbnew, tmp_path):
    from commands.pin_swap_direct import symbol_pins

    _board, path = _alt_project(tmp_path)
    pins = symbol_pins(path.with_suffix(".kicad_sch"), "U1")
    assert pins["5"]["alternates"] == ["TIM2_CH1"] and pins["5"]["selected"] == "TIM2_CH1"
    assert pins["6"]["name"] == "CS2" and "selected" not in pins["6"]


def test_swap_pins_refuses_a_pin_without_the_function(pcbnew, tmp_path):
    from commands.pin_swap_direct import swap_pins

    board, path = _alt_project(tmp_path)
    sch = path.with_suffix(".kicad_sch")
    before = sch.read_bytes()
    nets = _pad_nets(board)
    res = swap_pins(board, {"ref": "U1", "a": "5", "b": "7"})
    assert res["success"] is False and "TIM2_CH1" in res["message"], res
    assert sch.read_bytes() == before and _pad_nets(board) == nets


def test_swap_pins_dry_run_reports_invalid_routes(pcbnew, tmp_path):
    from commands.pin_swap_direct import swap_pins

    board, path = _alt_project(tmp_path)
    u1 = board.FindFootprintByReference("U1")
    pad8 = next(p for p in u1.Pads() if p.GetNumber() == "8")
    q = pad8.GetPosition()
    _track(pcbnew, board, pad8.GetNet(), (q.x / 1e6, q.y / 1e6), (q.x / 1e6 + 3, q.y / 1e6))
    nets = _pad_nets(board)
    res = swap_pins(board, {"ref": "U1", "a": "CS1", "b": "CS4", "dryRun": True})
    assert res["success"], res
    assert [c["ok"] for c in res["checks"]] == [True, True]
    assert res["invalidRoutes"]["count"] == 1
    assert _pad_nets(board) == nets


def test_swap_pins_swaps_board_and_schematic(pcbnew, tmp_path):
    from commands.pin_swap_direct import swap_pins
    from utils.kicad_cli import resolve_kicad_cli

    board, path = _alt_project(tmp_path)
    res = swap_pins(board, {"ref": "U1", "a": "5", "b": "8",
                            "verify": bool(resolve_kicad_cli())})  # fmt: skip
    assert res["success"], res
    nets = _pad_nets(board)
    assert nets["5"] == "/LED_CS4" and nets["8"] == "/LED_CS1"
    assert res["schematic"]["labelsRenamed"] == 2
    if resolve_kicad_cli():
        assert res["schematic"]["netlistCheck"]["ok"] is True, res["schematic"]


def test_swap_pins_needs_something_to_check_or_force(pcbnew, tmp_path):
    from commands.pin_swap_direct import swap_pins

    board, path = _alt_project(tmp_path)
    text = path.with_suffix(".kicad_sch").read_text(encoding="utf-8")
    path.with_suffix(".kicad_sch").write_text(
        text.replace('(alternate "TIM2_CH1"))', "))").replace('(alternate "USART2_TX"))', "))"),
        encoding="utf-8",
    )
    # pin 6 has nothing selected and pin 5 no longer: nothing to check
    res = swap_pins(board, {"ref": "U1", "a": "5", "b": "6", "writeBack": "none"})
    assert res["success"] is False and "force" in res["message"], res
    # a caller table
    res = swap_pins(board, {"ref": "U1", "a": "5", "b": "6", "writeBack": "none",
                            "need": {"5": "SPI1_SCK"}, "table": {"6": ["SPI1_SCK"]}})  # fmt: skip
    assert res["success"], res
    assert _pad_nets(board)["6"] == "/LED_CS1"
