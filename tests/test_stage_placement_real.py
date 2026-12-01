"""Real-pcbnew tests for the Stage A placement tools (spec 4.1 / 4.2):
place_power_stage, plan_pin_swaps (schematic write-back checked through KiCad's netlist)
and suggest_orientation.

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_stage_placement_real.py
"""

import os
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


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


def _v(x, y):
    import pcbnew

    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _new_board(w=40, h=30):
    import pcbnew

    board = pcbnew.BOARD()
    for a, b in (((0, 0), (w, 0)), ((w, 0), (w, h)), ((w, h), (0, h)), ((0, h), (0, 0))):
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(_v(*a))
        s.SetEnd(_v(*b))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(pcbnew.FromMM(0.1))
        board.Add(s)
    return board


def _add(board, nets, ref, lib, name, x, y, rot, padnets):
    import pcbnew
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(_lib(lib), name)
    fp.SetReference(ref)
    fp.SetPosition(_v(x, y))
    fp.SetOrientationDegrees(rot)
    board.Add(fp)
    for pad in fp.Pads():
        n = padnets.get(pad.GetNumber())
        if n:
            if n not in nets:
                item = pcbnew.NETINFO_ITEM(board, n)
                board.Add(item)
                nets[n] = item
            pad.SetNet(nets[n])
    return fp


def _routes(board, **kw):
    from commands.stage_placement import stage_placement_routes

    return stage_placement_routes(lambda: board, **kw)


# --------------------------------------------------------------------------- #
# place_power_stage
# --------------------------------------------------------------------------- #

BOOST_PINS = {
    "1": "BST_SW",
    "2": "GND",
    "3": "FB",
    "4": "EN",
    "5": "VIN",
    "6": "VOUT",
    "7": "BOOT",
    "8": "VOUT",
}


def _boost_board(tmp_path):
    """A boost stage around a SOIC-8 with its parts deliberately out of order: the
    inductor beside VIN/VOUT instead of SW, the output cap at the SW corner, the
    bootstrap cap on the far side, the FB divider spread out."""
    import pcbnew

    board = _new_board()
    nets = {}
    _add(board, nets, "U1", "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", 20, 15, 0, BOOST_PINS)
    _add(
        board,
        nets,
        "L1",
        "Inductor_SMD",
        "L_1210_3225Metric",
        27,
        18,
        90,
        {"1": "VIN", "2": "BST_SW"},
    )
    _add(
        board,
        nets,
        "C1",
        "Capacitor_SMD",
        "C_0805_2012Metric",
        13,
        13,
        90,
        {"1": "VIN", "2": "GND"},
    )
    _add(
        board,
        nets,
        "C2",
        "Capacitor_SMD",
        "C_0805_2012Metric",
        27,
        11,
        0,
        {"1": "VOUT", "2": "GND"},
    )
    _add(
        board,
        nets,
        "C3",
        "Capacitor_SMD",
        "C_0603_1608Metric",
        14,
        19,
        0,
        {"1": "BOOT", "2": "BST_SW"},
    )
    _add(
        board, nets, "R1", "Resistor_SMD", "R_0603_1608Metric", 25, 21, 0, {"1": "VOUT", "2": "FB"}
    )
    _add(board, nets, "R2", "Resistor_SMD", "R_0603_1608Metric", 15, 22, 0, {"1": "FB", "2": "GND"})
    path = tmp_path / "boost.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


def _placements(board):
    return {
        fp.GetReference(): (
            round(fp.GetPosition().x / 1e6, 4),
            round(fp.GetPosition().y / 1e6, 4),
            round(fp.GetOrientationDegrees(), 3) % 360,
        )
        for fp in board.GetFootprints()
    }


def test_power_stage_untangles_a_badly_ordered_boost(tmp_path):
    from commands import placement_board as pb

    board = _boost_board(tmp_path)
    start = _placements(board)
    res = _routes(board)["place_power_stage"]({"ic": "U1", "seed": 3, "detail": "full"})
    assert res["success"], res
    assert res["topology"] == "boost"
    assert set(res["movable"]) == {"C1", "C2", "C3", "L1", "R1", "R2"}
    assert res["netRoles"]["BST_SW"] == "sw" and res["netRoles"]["BOOT"] == "boot"
    assert res["before"]["crossings"] > 0
    assert res["after"]["crossings"] == 0
    assert res["after"]["weightedLength"] < res["before"]["weightedLength"]
    assert res["after"]["hotLoopAreaMm2"] < res["before"]["hotLoopAreaMm2"]
    assert res["applied"] and res["overlaps"] == []
    assert res["search"]["seconds"] < 60
    # the board matches the reply
    now = _placements(board)
    assert now["U1"] == start["U1"]
    for mv in res["moves"]:
        assert now[mv["ref"]][:2] == pytest.approx((mv["to"]["x"], mv["to"]["y"]), abs=1e-3)
        assert now[mv["ref"]][2] == pytest.approx(mv["to"]["rotation"] % 360, abs=1e-3)
    # real courtyards (polygons from pcbnew, not the search's boxes) do not overlap
    parts = pb.read_parts(board)
    for i, a in enumerate(parts):
        for b in parts[i + 1 :]:
            if a["side"] == b["side"]:
                assert not a["shape"].overlaps(b["shape"]), (a["ref"], b["ref"])
    # the inductor ended up on the SW side (pin 1, left column) of the IC
    l1 = board.FindFootprintByReference("L1").GetPosition().x / 1e6
    assert l1 < 20.0


def test_power_stage_template_math_matches_pcbnew(tmp_path):
    """The search predicts pad positions at each rotation by rotating the current
    geometry; KiCad must put the pads in the same place after the move."""
    from commands import placement_board as pb
    from commands import power_stage_model as psp

    board = _boost_board(tmp_path)
    fp = board.FindFootprintByReference("L1")
    part = pb.part_info(fp)
    tpl = psp.part_templates(part)
    for rot, t in tpl.items():
        fp.SetOrientationDegrees(rot)
        fp.SetPosition(_v(10, 10))
        got = {p.GetNumber(): (p.GetPosition().x / 1e6, p.GetPosition().y / 1e6) for p in fp.Pads()}
        for num, _net, dx, dy, _hw, _hh in t["pads"]:
            assert got[num] == pytest.approx((10 + dx, 10 + dy), abs=1e-4), rot


def test_power_stage_dry_run_is_deterministic_and_moves_nothing(tmp_path):
    board = _boost_board(tmp_path)
    start = _placements(board)
    r = _routes(board)["place_power_stage"]
    a = r({"ic": "U1", "dryRun": True, "seed": 7, "iterations": 3000})
    b = r({"ic": "U1", "dryRun": True, "seed": 7, "iterations": 3000})
    assert a["success"] and a["dryRun"] and not a["applied"]
    assert a["moves"] == b["moves"] and a["after"] == b["after"]
    assert _placements(board) == start
    assert a.get("_skipAutoSave") is True


def test_power_stage_async_job_applies_on_job_apply(tmp_path):
    from utils.jobs import JOBS

    board = _boost_board(tmp_path)
    start = _placements(board)
    saves = []
    r = _routes(board, save_board=lambda: saves.append(1) or {"saved": True})
    res = r["place_power_stage"]({"ic": "U1", "async": True, "seed": 2, "iterations": 4000})
    assert res["success"] and res["async"] and res["jobId"]
    deadline = time.time() + 60
    while JOBS.get(res["jobId"]).state not in ("succeeded", "failed") and time.time() < deadline:
        time.sleep(0.1)
    job = JOBS.get(res["jobId"])
    assert job.state == "succeeded", job.result
    assert job.result["after"]["crossings"] <= job.result["before"]["crossings"]
    assert _placements(board) == start  # nothing moves before job_apply
    applied = JOBS.apply(res["jobId"], {})
    assert applied["applied"] and saves == [1]
    assert _placements(board) != start


def test_power_stage_respects_other_ics_parts(tmp_path):
    """A decap that another IC owns is not pulled into the stage."""
    import pcbnew

    board = _new_board(60, 30)
    nets = {}
    _add(board, nets, "U1", "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", 20, 15, 0, BOOST_PINS)
    _add(
        board,
        nets,
        "L1",
        "Inductor_SMD",
        "L_1210_3225Metric",
        13,
        18,
        90,
        {"1": "VIN", "2": "BST_SW"},
    )
    _add(
        board,
        nets,
        "U2",
        "Package_SO",
        "SOIC-8_3.9x4.9mm_P1.27mm",
        30,
        15,
        0,
        {"8": "VIN", "4": "GND"},
    )
    # C9 is U2's decap on the shared VIN rail, sitting at U2's VIN pin
    _add(
        board, nets, "C9", "Capacitor_SMD", "C_0603_1608Metric", 34, 12, 0, {"1": "VIN", "2": "GND"}
    )
    path = tmp_path / "two.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    res = _routes(board)["place_power_stage"]({"ic": "U1", "dryRun": True, "iterations": 500})
    assert res["success"], res
    assert "C9" not in res["movable"] and "L1" in res["movable"]
    assert any(s["ref"] == "C9" for s in res.get("skipped", []))


# --------------------------------------------------------------------------- #
# suggest_orientation
# --------------------------------------------------------------------------- #


def _orientation_board(tmp_path, loads_x):
    """SOIC-8 at (20, 15); pins 5-8 (right column at rotation 0) drive four resistors
    placed in a column at x = loads_x."""
    import pcbnew

    board = _new_board(40, 30)
    nets = {}
    _add(board, nets, "U1", "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", 20, 15, 0,
         {"5": "OUT1", "6": "OUT2", "7": "OUT3", "8": "OUT4"})  # fmt: skip
    for k, y in enumerate((18, 16, 14, 12)):
        _add(board, nets, f"R{k + 1}", "Resistor_SMD", "R_0603_1608Metric", loads_x, y, 0,
             {"1": f"OUT{k + 1}"})  # fmt: skip
    path = tmp_path / "orient.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


def test_suggest_orientation_turns_an_ic_whose_pins_face_away(tmp_path):
    board = _orientation_board(tmp_path, 5.0)  # loads on the left, used pins on the right
    res = _routes(board)["suggest_orientation"]({"ref": "U1"})
    assert res["success"], res
    rows = {r["rotation"]: r for r in res["rotations"]}
    assert set(rows) == {0.0, 90.0, 180.0, 270.0}
    # facing the loads beats a quarter turn, which beats facing away
    assert rows[180.0]["wrapTravel"] < rows[90.0]["wrapTravel"] < rows[0.0]["wrapTravel"]
    assert rows[180.0]["wrapTravel"] < rows[270.0]["wrapTravel"] < rows[0.0]["wrapTravel"]
    assert res["recommendedRotation"] == 180.0 and not res["keepCurrent"]
    assert res["applyWith"]["params"] == {"refs": ["U1"], "rotate": 180.0, "about": "ref:U1"}
    assert board.FindFootprintByReference("U1").GetOrientationDegrees() == 0  # read-only


def test_suggest_orientation_keeps_a_good_rotation(tmp_path):
    board = _orientation_board(tmp_path, 35.0)  # loads on the right: already facing them
    res = _routes(board)["suggest_orientation"]({"ref": "U1"})
    assert res["success"], res
    assert res["keepCurrent"] and res["recommendedRotation"] == 0.0
    assert "applyWith" not in res
    cur = next(r for r in res["rotations"] if r.get("current"))
    assert cur["wrapTravel"] == min(r["wrapTravel"] for r in res["rotations"])


# --------------------------------------------------------------------------- #
# plan_pin_swaps
# --------------------------------------------------------------------------- #

FONT = "(effects (font (size 1.27 1.27)))"


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _swap_project(d: Path):
    """Root schematic: IC U1 (8 pins; 5-8 on the right as CS1-CS4, labelled LED_CS*)
    and four resistors R1-R4 whose pin 1 carries LED_CS1..4. On the board the loads sit
    in a column right of the SOIC so that the current assignment fully crosses: pin 8
    (top) drives LED_CS4 whose load is at the bottom, ..., pin 5 (bottom) drives
    LED_CS1 at the top."""
    import pcbnew

    lib = f"""  (lib_symbols
    (symbol "T:IC" (pin_names (offset 0)) (in_bom yes) (on_board yes)
      (property "Reference" "U" (at 0 7.62 0) {FONT})
      (property "Value" "IC" (at 0 -7.62 0) {FONT})
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "IC_1_1"
"""
    for k in range(1, 5):  # pins 1-4 on the left, unused
        lib += f"""        (pin passive line (at -7.62 {7.62 - 2.54 * k} 0) (length 2.54) (name "NC{k}" {FONT}) (number "{k}" {FONT}))
"""
    for k, num in enumerate(("5", "6", "7", "8")):  # pins 5-8 on the right: CS1..CS4
        lib += f"""        (pin output line (at 7.62 {-5.08 + 2.54 * k} 180) (length 2.54) (name "CS{k + 1}" {FONT}) (number "{num}" {FONT}))
"""
    lib += f"""      )
    )
    (symbol "T:R" (pin_names (offset 0)) (in_bom yes) (on_board yes)
      (property "Reference" "R" (at 0 2.54 0) {FONT})
      (property "Value" "R" (at 0 -2.54 0) {FONT})
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "R_1_1"
        (pin passive line (at -1.27 0 0) (length 0) (name "~" {FONT}) (number "1" {FONT}))
        (pin passive line (at 1.27 0 180) (length 0) (name "~" {FONT}) (number "2" {FONT}))
      )
    )
  )
"""
    root_uuid = _uuid(1)
    items = []
    # U1 at (100, 100): pin 5..8 ends at (107.62, 105.08 - 2.54 k) in sheet coordinates
    ic_uuid = _uuid(10)
    pins = "".join(f'    (pin "{n}" (uuid "{_uuid(100 + n)}"))\n' for n in range(1, 9))
    items.append(
        f"""  (symbol (lib_id "T:IC") (at 100 100 0) (unit 1) (in_bom yes) (on_board yes) (dnp no) (uuid "{ic_uuid}")
    (property "Reference" "U1" (at 100 90 0) {FONT})
    (property "Value" "IC" (at 100 110 0) {FONT})
    (property "Footprint" "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (at 100 100 0) (effects (font (size 1.27 1.27)) hide))
    (property "Datasheet" "" (at 100 100 0) (effects (font (size 1.27 1.27)) hide))
{pins}    (instances (project "p" (path "/{root_uuid}" (reference "U1") (unit 1))))
  )
"""
    )
    # labels on the IC pins: pin 5 LED_CS1 ... pin 8 LED_CS4 (one with a stub wire)
    for k in range(4):
        y = round(105.08 - 2.54 * k, 4)
        if k == 2:  # pin 7: a 2.54 mm stub, label at its end (batch_connect stubLength)
            items.append(
                f'  (wire (pts (xy 107.62 {y}) (xy 110.16 {y})) (stroke (width 0) (type default)) (uuid "{_uuid(300 + k)}"))\n'
            )
            at = f"110.16 {y}"
        else:
            at = f"107.62 {y}"
        items.append(
            f'  (label "LED_CS{k + 1}" (at {at} 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{_uuid(200 + k)}"))\n'
        )
    # loads R1..R4: pin 1 on LED_CSk, pin 2 on GND
    for k in range(4):
        x, y = 150, 80 + 10 * k
        ru = _uuid(20 + k)
        items.append(
            f"""  (symbol (lib_id "T:R") (at {x} {y} 0) (unit 1) (in_bom yes) (on_board yes) (dnp no) (uuid "{ru}")
    (property "Reference" "R{k + 1}" (at {x} {y - 3} 0) {FONT})
    (property "Value" "1k" (at {x} {y + 3} 0) {FONT})
    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at {x} {y} 0) (effects (font (size 1.27 1.27)) hide))
    (property "Datasheet" "" (at {x} {y} 0) (effects (font (size 1.27 1.27)) hide))
    (pin "1" (uuid "{_uuid(400 + 2 * k)}"))
    (pin "2" (uuid "{_uuid(401 + 2 * k)}"))
    (instances (project "p" (path "/{root_uuid}" (reference "R{k + 1}") (unit 1))))
  )
  (label "LED_CS{k + 1}" (at {x - 1.27} {y} 180) (effects (font (size 1.27 1.27)) (justify right bottom)) (uuid "{_uuid(500 + k)}"))
  (label "GND" (at {x + 1.27} {y} 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{_uuid(600 + k)}"))
"""
        )
    root = (
        f'(kicad_sch (version 20231120) (generator "eeschema") (generator_version "8.0")\n'
        f'  (uuid "{root_uuid}")\n  (paper "A4")\n{lib}{"".join(items)}'
        f'  (sheet_instances (path "/" (page "1")))\n)\n'
    )
    d.mkdir(parents=True, exist_ok=True)
    (d / "p.kicad_sch").write_bytes(root.encode("utf-8"))
    (d / "p.kicad_pro").write_bytes(b"{}\n")
    # the board: the SOIC's right column is pin 5 (bottom) .. pin 8 (top); the loads
    # sit top to bottom R1 (LED_CS1) .. R4, so every connection crosses the others
    board = _new_board(40, 30)
    nets = {}
    _add(board, nets, "U1", "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", 15, 15, 0,
         {"5": "/LED_CS1", "6": "/LED_CS2", "7": "/LED_CS3", "8": "/LED_CS4"})  # fmt: skip
    for k, y in enumerate((11.0, 13.5, 16.0, 18.5)):
        _add(board, nets, f"R{k + 1}", "Resistor_SMD", "R_0603_1608Metric", 30, y, 0,
             {"1": f"/LED_CS{k + 1}", "2": "GND"})  # fmt: skip
    path = d / "p.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path)), path


def _require_cli():
    from utils.kicad_cli import resolve_kicad_cli

    cli = resolve_kicad_cli()
    if not cli:
        pytest.skip("kicad-cli not found")
    return cli


def test_pin_swaps_plan_only_writes_nothing(tmp_path):
    board, path = _swap_project(tmp_path / "p")
    sch = path.with_suffix(".kicad_sch")
    before = sch.read_bytes()
    res = _routes(board)["plan_pin_swaps"](
        {"ref": "U1", "groups": [{"netPrefix": "LED_CS"}], "firmwareMap": {"path": "led_map.h"}}
    )
    assert res["success"], res
    assert res["crossings"]["before"]["withinGroups"] == 6
    assert res["crossings"]["after"]["withinGroups"] == 0
    assert res["lengthMm"]["after"] < res["lengthMm"]["before"]
    assert res["assignmentCount"] == 4
    assert res["filesWritten"] == [] and sch.read_bytes() == before
    assert not (path.parent / "led_map.h").exists()
    assert res["schematic"]["labelsToRename"] == 4
    assert any("U1_LED_CS_PIN" in line for line in res["firmwareMapPreview"])


def test_pin_swaps_crossed_fanout_becomes_planar_in_the_schematic(tmp_path):
    cli = _require_cli()
    from utils.kicad_netlist import export_netlist

    board, path = _swap_project(tmp_path / "p")
    sch = path.with_suffix(".kicad_sch")
    net0 = export_netlist(cli, str(sch))
    assert net0.pad_nets[("U1", "8")] == "/LED_CS4"
    res = _routes(board)["plan_pin_swaps"](
        {
            "ref": "U1",
            "groups": [{"pins": ["5", "6", "7", "8"], "netPrefix": "LED_CS"}],
            "apply": True,
            "firmwareMap": {"path": "led_map.h"},
        }
    )
    assert res["success"], res
    assert res["crossings"]["after"]["withinGroups"] == 0
    assert res["schematic"]["labelsRenamed"] == 4
    assert res["schematic"]["netlistCheck"]["ok"] is True, res["schematic"]
    assert str(sch) in res["filesWritten"]
    # KiCad's own netlist: pin 8 (top of the right column) now drives the top load
    net = export_netlist(cli, str(sch))
    assert net.pad_nets[("U1", "8")] == net.pad_nets[("R1", "1")] == "/LED_CS1"
    assert net.pad_nets[("U1", "7")] == net.pad_nets[("R2", "1")] == "/LED_CS2"
    assert net.pad_nets[("U1", "6")] == net.pad_nets[("R3", "1")] == "/LED_CS3"
    assert net.pad_nets[("U1", "5")] == net.pad_nets[("R4", "1")] == "/LED_CS4"
    # only label texts changed: the stub wire on pin 7 is still there
    text = sch.read_text(encoding="utf-8")
    assert "(xy 107.62 100.0) (xy 110.16 100.0)" in text
    # the firmware map: logical LED_CS1 (index 0) is now on pin 8 (CS4)
    header = (path.parent / "led_map.h").read_text(encoding="utf-8")
    assert "static const uint16_t U1_LED_CS_PIN[4] = {8, 7, 6, 5};" in header
    assert "U1_LED_CS_CHANNEL[4] = {4, 3, 2, 1};" in header
    assert b"\r\n" not in (path.parent / "led_map.h").read_bytes()


def test_pin_swaps_sync_board_updates_the_pads(tmp_path):
    _require_cli()
    from kicad_interface import KiCADInterface

    board, path = _swap_project(tmp_path / "p")
    iface = KiCADInterface()
    iface.board = board
    handlers = getattr(iface, "schematic_handlers", iface)
    routes = _routes(board, sync_board=lambda p: handlers._handle_sync_schematic_to_board(p))
    res = routes["plan_pin_swaps"](
        {"ref": "U1", "groups": [{"netPrefix": "LED_CS"}], "apply": True, "syncBoard": True}
    )
    assert res["success"], res
    assert res["boardSync"]["success"], res["boardSync"]
    pads = {p.GetNumber(): p.GetNetname() for p in board.FindFootprintByReference("U1").Pads()}
    assert pads["8"] == "/LED_CS1" and pads["5"] == "/LED_CS4"
    # planar now: the plan finds nothing left to swap
    again = routes["plan_pin_swaps"]({"ref": "U1", "groups": [{"netPrefix": "LED_CS"}]})
    assert again["assignmentCount"] == 0 and again["crossings"]["before"]["withinGroups"] == 0


def test_pin_swaps_refuses_a_pin_wired_straight_to_a_part(tmp_path):
    board, path = _swap_project(tmp_path / "p")
    sch = path.with_suffix(".kicad_sch")
    text = sch.read_text(encoding="utf-8")
    # pin 5: replace its label by a bare wire to nowhere label-less (straight to a part)
    text = text.replace('(label "LED_CS1" (at 107.62 105.08 0)', '(text "x" (at 107.62 105.08 0)')
    sch.write_bytes(text.encode("utf-8"))
    before = sch.read_bytes()
    res = _routes(board)["plan_pin_swaps"](
        {"ref": "U1", "groups": [{"netPrefix": "LED_CS"}], "apply": True}
    )
    assert res["success"] is False
    assert sch.read_bytes() == before
    assert any("write-back refused" in w for w in res["warnings"])
    assert any(p["pin"] == "5" for p in res["schematic"]["problems"])


def test_pin_swaps_validates_groups(tmp_path):
    board, _path = _swap_project(tmp_path / "p")
    r = _routes(board)["plan_pin_swaps"]
    assert not r({"ref": "U1", "groups": [{"pins": ["99"]}]})["success"]
    assert not r({"ref": "U1", "groups": [{"netPrefix": "NOPE"}]})["success"]
    assert not r({"ref": "U1", "groups": [{"pins": ["5", "6"]}, {"pins": ["6", "7"]}]})["success"]
    assert not r({"ref": "U9", "groups": [{"pins": ["5"]}]})["success"]
