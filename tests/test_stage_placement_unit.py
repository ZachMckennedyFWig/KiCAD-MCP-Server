"""Unit tests for the Stage A placement models (no pcbnew): fan-out geometry, the
power-stage objective and search, the geodesic pin assignment, the schematic label
rename and the firmware map."""

import itertools
import math
from pathlib import Path

import pytest
from commands import fanout_geom as fg
from commands import pin_swap_model as psm
from commands import pin_swap_schematic as pss
from commands import placement_geom as pg
from commands import power_stage_model as psp

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# fanout_geom
# --------------------------------------------------------------------------- #


def test_hungarian_matches_brute_force():
    import random

    rnd = random.Random(5)
    for n in (1, 2, 3, 5, 6):
        for _ in range(5):
            m = [[rnd.uniform(0, 10) for _ in range(n)] for _ in range(n)]
            sol = fg.hungarian(m)
            assert sorted(sol) == list(range(n))
            best = min(sum(m[i][p[i]] for i in range(n)) for p in itertools.permutations(range(n)))
            assert sum(m[i][sol[i]] for i in range(n)) == pytest.approx(best)


def test_assign_pads_rectangular_matrices():
    # 3 pins, 2 nets: one pin stays without a net
    sol = psm.assign([[1, 9], [9, 1], [5, 5]])
    assert sol[:2] == [0, 1] and sol[2] == -1


def test_seg_cross_ignores_shared_ends():
    assert fg.seg_cross((0, 0), (2, 2), (0, 2), (2, 0))
    assert not fg.seg_cross((0, 0), (2, 2), (2, 2), (4, 0))
    assert not fg.seg_cross((0, 0), (1, 0), (0, 1), (1, 1))


def test_hull_area_and_rect_gap():
    assert fg.hull_area([(0, 0), (2, 0), (2, 1), (0, 1)]) == pytest.approx(2.0)
    assert fg.hull_area([(0, 0), (2, 1), (2, 0), (0, 1)]) == pytest.approx(2.0)  # bow-tie
    assert fg.hull_area([(0, 0), (1, 1), (2, 2)]) == 0.0
    assert fg.rect_gap((0, 0, 1, 1), (2, 0, 3, 1)) == pytest.approx(1.0)
    assert fg.rect_gap((0, 0, 1, 1), (2, 2, 3, 3)) == pytest.approx(math.sqrt(2))
    assert fg.rect_gap((0, 0, 2, 2), (1, 1, 3, 3)) == 0.0


def _pad(num, x, y, w, h, net=""):
    return {"num": num, "net": net, "x": x, "y": y, "w": w, "h": h,
            "bbox": (x - w / 2, y - h / 2, x + w / 2, y + h / 2)}  # fmt: skip


def test_escape_dir_follows_the_long_axis_and_skips_the_centre_pad():
    pads = [
        _pad("1", -2.5, -1, 1.5, 0.6),  # left row: long in x
        _pad("2", 2.5, 1, 1.5, 0.6),
        _pad("3", 0.5, 2.5, 0.3, 0.8),  # bottom row: long in y
        _pad("4", -0.5, -2.5, 0.3, 0.8),
        _pad("5", 0, 0, 2.0, 2.0),  # exposed pad
    ]
    c = fg.pad_centre(pads)
    assert fg.escape_dir(pads[0], c, pads) == (-1.0, 0.0)
    assert fg.escape_dir(pads[1], c, pads) == (1.0, 0.0)
    assert fg.escape_dir(pads[2], c, pads) == (0.0, 1.0)
    assert fg.escape_dir(pads[3], c, pads) == (0.0, -1.0)
    assert fg.escape_dir(pads[4], c, pads) is None


def test_wrap_score_counts_pins_whose_load_is_behind():
    pads = [dict(_pad("1", 2.5, 0, 1.5, 0.6, "A"), esc=(1.0, 0.0))]
    ahead = fg.wrap_score(pads, {"A": [(10.0, 0.0)]}, (0, 0))
    behind = fg.wrap_score(pads, {"A": [(-10.0, 0.0)]}, (0, 0))
    side = fg.wrap_score(pads, {"A": [(0.0, 10.0)]}, (0, 0))
    assert ahead["wrapTravel"] == 0.0
    assert behind["wrapTravel"] == pytest.approx(1.5)
    assert 0 < side["wrapTravel"] < behind["wrapTravel"]
    assert behind["wrapPins"][0]["pin"] == "1"


# --------------------------------------------------------------------------- #
# power_stage_model
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "net, pins, role",
    [
        ("CHG_SW", [], "sw"),
        ("BST_SW", [], "sw"),
        ("/PWR/LX1", [], "sw"),
        ("CHG_BTST", [], "boot"),
        ("CHG_PMID", [], "pmid"),
        ("CHG_REGN", [], "regn"),
        ("SYS", [], "sys"),
        ("VBUS_MAIN", [], "vin"),
        ("+5V", ["VOUT"], "vout"),
        ("Net-(U1-Pad3)", ["FB"], "fb"),
        ("Net-(U1-Pad1)", ["SW"], "sw"),
        ("GND", ["PGND"], "gnd"),
        ("SDA", [], "other"),
    ],
)
def test_role_of(net, pins, role):
    assert psp.role_of(net, pins) == role


def test_net_weights_defaults_and_overrides():
    roles = {"SW": "sw", "PMID": "pmid", "SYS": "sys", "BT": "boot", "X": "other"}
    w = psp.net_weights(roles, "charger")
    assert (w["SW"], w["PMID"], w["SYS"], w["BT"], w["X"]) == (6, 5, 3, 2, 1)
    w = psp.net_weights(roles, "charger", {"SYS": 4, "boot": 3})
    assert w["SYS"] == 4 and w["BT"] == 3
    assert psp.net_weights({"VIN": "vin"}, "buck")["VIN"] == 5
    assert psp.net_weights({"VIN": "vin"}, "boost")["VIN"] == 3


def _part(ref, x, y, pads, w=1.0, h=0.6, rot=0.0, side="F"):
    """A 2-pad part at (x, y): pads [(num, net, dx, dy)], courtyard around the pads."""
    ps = [_pad(num, x + dx, y + dy, w, h, net) for num, net, dx, dy in pads]
    x0 = min(p["bbox"][0] for p in ps) - 0.25
    y0 = min(p["bbox"][1] for p in ps) - 0.25
    x1 = max(p["bbox"][2] for p in ps) + 0.25
    y1 = max(p["bbox"][3] for p in ps) + 0.25
    shape = pg.Shape.rect(x0, y0, x1, y1)
    return {"ref": ref, "x": x, "y": y, "rot": rot, "side": side, "pads": ps,
            "shape": shape, "shapes": {side: shape}, "locked": False, "padCount": len(ps)}  # fmt: skip


def _buck():
    """IC at the origin: SW pin on the right (x=+2), VIN on the left, GND at the bottom;
    the inductor sits on the left (wrong side), the input cap on the right."""
    ic = _part("U1", 0, 0, [("1", "SW", 2.0, 0.0), ("2", "VIN", -2.0, 0.0),
                            ("3", "GND", 0.0, 2.0), ("4", "VOUT", 0.0, -2.0)])  # fmt: skip
    for p in ic["pads"]:
        p["pinName"] = {"1": "SW", "2": "VIN", "3": "GND", "4": "FB"}[p["num"]]
    ic["shape"] = pg.Shape.rect(-1.5, -1.5, 1.5, 1.5)
    ic["shapes"] = {"F": ic["shape"]}
    lind = _part("L1", -6, 0, [("1", "SW", -1.0, 0.0), ("2", "VOUT", 1.0, 0.0)], w=1.2, h=2.0)
    cin = _part("C1", 6, 0, [("1", "VIN", -0.5, 0.0), ("2", "GND", 0.5, 0.0)])
    return ic, [lind, cin]


def test_stage_problem_infers_buck_and_untangles():
    ic, mov = _buck()
    prob = psp.StageProblem(ic, mov, [], region=(-10, -6, 10, 6))
    assert prob.topology == "buck"
    assert prob.roles["SW"] == "sw" and prob.weights["SW"] == 6
    before = prob.evaluate(prob.start, detail=True)
    out = prob.anneal(iterations=4000, restarts=2, seed=1, max_seconds=30)
    after = prob.evaluate(out["best"], detail=True)
    assert after["cost"] < before["cost"]
    assert after["crossings"] == 0
    assert prob.legal(out["best"])
    # the inductor moved to the SW side, the input cap to the VIN side
    assert out["best"]["L1"][0] > 0 and out["best"]["C1"][0] < 0
    # same seed, same answer
    again = prob.anneal(iterations=4000, restarts=2, seed=1, max_seconds=30)
    assert again["best"] == out["best"]


def test_stage_problem_respects_obstacles_and_region():
    ic, mov = _buck()
    wall = _part("J1", 4, 0, [("1", "X", 0, 0)], w=1.0, h=1.0)
    wall["shape"] = pg.Shape.rect(2.5, -6, 5.5, 6)
    wall["shapes"] = {"F": wall["shape"]}
    prob = psp.StageProblem(ic, mov, [wall], region=(-10, -6, 10, 6))
    out = prob.anneal(iterations=3000, restarts=1, seed=2, max_seconds=30)
    for r in prob.mov:
        bx = prob.box_of(r, out["best"][r], 0.0)
        assert not (bx[0] < 5.5 and bx[2] > 2.5) or out["best"][r] == prob.start[r]
        assert bx[0] >= -10 and bx[2] <= 10
    assert prob.blockers(out["best"]) == []


def test_stage_problem_time_budget_stops_the_search():
    ic, mov = _buck()
    prob = psp.StageProblem(ic, mov, [], region=(-10, -6, 10, 6))
    out = prob.anneal(iterations=10**7, restarts=1, seed=1, max_seconds=0.2)
    assert out["stoppedBy"] == "time" and out["seconds"] < 5


def test_part_templates_rotate_about_the_origin():
    p = _part("C1", 10, 10, [("1", "A", -0.5, 0.0), ("2", "B", 0.5, 0.0)])
    t = psp.part_templates(p)
    assert set(t) == {0.0, 90.0, 180.0, 270.0}
    pads90 = {num: (dx, dy) for num, _n, dx, dy, _w, _h in t[90.0]["pads"]}
    # KiCad: +90 turns counter-clockwise on screen (Y down): (-0.5, 0) -> (0, +0.5)
    assert pads90["1"] == pytest.approx((0.0, 0.5), abs=1e-9)
    assert t[90.0]["pads"][0][4] == pytest.approx(0.3)  # half sizes swap


def test_stage_candidates_skip_other_ics_parts():
    ic, mov = _buck()
    other = _part("U2", 20, 0, [("1", "VIN", 0, 0), ("2", "GND", 0, 1)])
    other["padCount"] = 8
    c9 = _part("C9", 21, 0, [("1", "VIN", -0.5, 0.0), ("2", "GND", 0.5, 0.0)])
    parts = [ic, other, c9] + mov
    links = pg.support_links(parts, ic_prefixes=("U",))
    owners = pg.assign_owners(links, {p["ref"]: p for p in parts}, 4.0)
    refs, skipped = psp.stage_candidates(ic, parts, owners, radius_mm=30)
    assert "L1" in refs and "C1" in refs and "C9" not in refs
    assert any(s["ref"] == "C9" for s in skipped)


# --------------------------------------------------------------------------- #
# pin_swap_model
# --------------------------------------------------------------------------- #


def test_grid_geodesic_goes_round_an_obstacle():
    grid = psm.Grid((0, 0, 20, 20), 0.5)
    grid.block_polygon([(9, 2), (11, 2), (11, 20), (9, 20)])  # a wall open at the top
    d = grid.dijkstra(grid.cell((5, 15)))
    straight = 10.0
    i, j = grid.cell((15, 15))
    assert d[i, j] > straight + 10  # has to go round the wall's open end
    ts = psm.TargetSet(grid, (15, 15), 1.0)
    assert ts.cost(d) == pytest.approx(d[i, j], abs=1.0)


def test_grid_keep_inside_blocks_outside_cells():
    grid = psm.Grid((0, 0, 10, 10), 1.0)
    grid.keep_inside([[(0, 0), (5, 0), (5, 10), (0, 10)]])
    assert grid.blocked[5, 8] and not grid.blocked[5, 2]
    assert grid.nearest_free(grid.cell((7, 5))) == grid.cell((4.5, 5))


def test_count_crossings():
    lines = [((0, 0), (10, 10)), ((0, 10), (10, 0))]
    assert psm.count_crossings(lines, []) == (1, 0)
    assert psm.count_crossings(lines, [((5, -1), (5, 11))]) == (1, 2)


# --------------------------------------------------------------------------- #
# schematic write-back helpers
# --------------------------------------------------------------------------- #

SHEET = """(kicad_sch (version 20231120)
  (label "LED_CS1" (at 10 20 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "a"))
  (global_label "LED_CS2" (shape output) (at 10 22.54 0) (effects (font (size 1.27 1.27))) (uuid "b"))
  (label "LED_CS1" (at 50 20 0) (effects (font (size 1.27 1.27))) (uuid "c"))
)
"""


def test_rename_labels_swaps_texts_at_positions_only(tmp_path):
    f = tmp_path / "s.kicad_sch"
    f.write_bytes(SHEET.replace("\n", "\r\n").encode("utf-8"))
    n = pss.rename_labels(
        f,
        [
            ("label", "LED_CS1", (10.0, 20.0), "LED_CS2"),
            ("global_label", "LED_CS2", (10.0, 22.54), "LED_CS1"),
        ],
    )
    assert n == 2
    raw = f.read_bytes()
    assert b"\r\n" in raw  # newline style kept
    text = raw.decode("utf-8")
    assert '(label "LED_CS2" (at 10 20 0)' in text
    assert '(global_label "LED_CS1" (shape output) (at 10 22.54 0)' in text
    assert '(label "LED_CS1" (at 50 20 0)' in text  # the other pin's label is untouched


def test_rename_labels_refuses_a_missing_label_and_writes_nothing(tmp_path):
    f = tmp_path / "s.kicad_sch"
    f.write_bytes(SHEET.encode("utf-8"))
    with pytest.raises(ValueError):
        pss.rename_labels(
            f,
            [
                ("label", "LED_CS1", (10.0, 20.0), "X"),
                ("label", "NOPE", (1.0, 1.0), "Y"),
            ],
        )
    assert f.read_bytes() == SHEET.encode("utf-8")


def test_firmware_map_formats():
    groups = [
        {
            "name": "LED_CS",
            "rows": [
                {"net": "LED_CS10", "pin": "3", "pinName": "CS1"},
                {"net": "LED_CS2", "pin": "12", "pinName": "CS9"},
                {"net": "LED_CS1", "pin": "7", "pinName": "CS4"},
            ],
        }
    ]
    h = pss.firmware_map("U901", groups, "c_header", "led_map.h")
    assert "#ifndef LED_MAP_H" in h
    # natural order: LED_CS1, LED_CS2, LED_CS10
    assert "static const uint16_t U901_LED_CS_PIN[3] = {7, 12, 3};" in h
    assert "U901_LED_CS_CHANNEL[3] = {4, 9, 1};" in h
    js = pss.firmware_map("U901", groups, "json", "m.json")
    assert '"index": 0' in js and '"net": "LED_CS1"' in js
    csv = pss.firmware_map("U901", groups, "csv", "m.csv").splitlines()
    assert csv[0] == "group,index,net,pin,pinName" and csv[1] == "LED_CS,0,LED_CS1,7,CS4"
    assert pss.map_format("x/led_map.h", None) == "c_header"
    assert pss.map_format("x/map.JSON", None) == "json"
    with pytest.raises(ValueError):
        pss.map_format("x", "yaml")


def test_firmware_map_with_named_pins_without_numbers():
    groups = [{"name": "GPIO", "rows": [{"net": "B", "pin": "A3", "pinName": ""},
                                        {"net": "A", "pin": "B1", "pinName": ""}]}]  # fmt: skip
    h = pss.firmware_map("J1", groups, "c_header", Path("gpio.h").name)
    assert 'static const char *const J1_GPIO_PIN[2] = {"B1", "A3"};' in h
    assert "CHANNEL" not in h


def test_names_only_boost_fed_from_a_switch_rail():
    """TPS61089 on BC_Player v2 without pin names: the inductor joins SYS_SW (the boost
    input, one IC pin) and BST_SW (the switch node, two IC pins). Both look like a switch
    node by name; the one with more IC pins is, and the stage is a boost."""
    ic = _part("U3", 0, 0, [("9", "SYS_SW", -2, 0), ("11", "BST_SW", 2, 0), ("12", "BST_SW", 2, 1),
                            ("5", "GND", 0, 2), ("6", "+5V", 0, -2)])  # fmt: skip
    lind = _part("L2", 5, 0, [("1", "SYS_SW", -1, 0), ("2", "BST_SW", 1, 0)])
    roles = psp.ic_roles(ic)
    assert roles["SYS_SW"] == roles["BST_SW"] == "sw"
    psp.settle_switch_nets(roles, ic, [lind])
    assert roles["BST_SW"] == "sw" and roles["SYS_SW"] == "sys"
    assert psp.infer_topology(roles, [lind], set(roles)) == "boost"
    prob = psp.StageProblem(ic, [lind], [], region=(-10, -6, 10, 6))
    assert prob.topology == "boost"


def test_buck_with_an_output_sense_pin_stays_a_buck():
    ic = _part("U4", 0, 0, [("1", "SW", 2, 0), ("2", "VIN", -2, 0), ("3", "OUT", 0, -2)])
    for p, name in zip(ic["pads"], ("SW", "VIN", "VOS")):
        p["pinName"] = name
    lind = _part("L4", 5, 0, [("1", "SW", -1, 0), ("2", "OUT", 1, 0)])
    roles = psp.ic_roles(ic)
    assert psp.infer_topology(roles, [lind], set(roles)) == "buck"


def _buck_with_en_on_vin():
    """MCP_ISSUES #77 (U105 TLV62569, SOT-23-5): EN (pin 1) and VIN (pin 4) share SYS_SW;
    the input cap C1 sits 4 mm right of VIN, collinear with VIN and the GND pin."""
    ic = _part("U1", 0, 0, [("1", "SYS_SW", -2.0, -1.0), ("2", "GND", 2.0, 0.0),
                            ("3", "LX", -2.0, 1.0), ("4", "SYS_SW", 2.0, -1.0),
                            ("5", "FB", -2.0, 0.0)])  # fmt: skip
    for p in ic["pads"]:
        p["pinName"] = {"1": "EN", "2": "GND", "3": "SW", "4": "VIN", "5": "FB"}[p["num"]]
    ic["shape"] = pg.Shape.rect(-1.5, -1.5, 1.5, 1.5)
    ic["shapes"] = {"F": ic["shape"]}
    lind = _part("L1", -6, 1, [("1", "LX", 1.0, 0.0), ("2", "VOUT", -1.0, 0.0)], w=1.2, h=2.0)
    cin = _part("C1", 7.0, -1.0, [("1", "SYS_SW", -0.5, 0.0), ("2", "GND", 0.5, 0.0)])
    return ic, [lind, cin]


def test_hot_loop_uses_the_vin_pin_and_never_scores_a_far_cap_zero():
    ic, mov = _buck_with_en_on_vin()
    prob = psp.StageProblem(ic, mov, [], region=(-10, -6, 10, 6), topology="buck")
    assert prob.roles["SYS_SW"] == "vin"
    # the loop is measured to VIN (pin 4 at x=+2), never to EN (x=-2)
    assert prob.anchors_of("SYS_SW") == [(2.0, -1.0)]
    before = prob.evaluate(prob.start, detail=True)
    assert before["hotLoopCap"] == "C1"
    # C1 is 4.5 mm from VIN on a straight line: not a zero loop
    assert before["hotLoopAreaMm2"] >= 2.0
    assert before["rules"].get("hotCapAtPin", 0) > 0
    out = prob.anneal(iterations=6000, restarts=2, seed=1, max_seconds=30)
    after = prob.evaluate(out["best"], detail=True)
    cap = dict((num, xy) for num, _n, xy, _r in prob.pads_of("C1", out["best"]["C1"]))
    vin_gap = math.dist(cap["1"], (2.0, -1.0))
    assert vin_gap < 2.5, (out["best"]["C1"], after)
    assert after["hotLoopAreaMm2"] < before["hotLoopAreaMm2"]
