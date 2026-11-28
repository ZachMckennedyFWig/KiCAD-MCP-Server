"""Unit tests for the grid A* router features (no pcbnew needed).

Synthetic contexts (shapes, outline, rules) drive ``RouterCommands._plan``
directly: time limits, diagnostics, plane goals, soft costs (pin escapes,
congestion), neck-down; plus the pure helpers (layer aliases, sanity check,
escape corridors, island counting, corridor lanes) and the PathFinder
negotiation of ``route_nets``.
"""

import json
import sys
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import astar_support as sup  # noqa: E402
from commands.astar_router import RouterCommands, _apply_neck, _Plan, _reply  # noqa: E402
from commands.bus_corridor import assign_lanes, corridor_box, plan_net  # noqa: E402
from commands.route_nets import Negotiator, Task, _validate  # noqa: E402
from utils import copper_geometry as cg  # noqa: E402
from utils import mcp_project_settings  # noqa: E402
from utils.zone_islands import carve_and_count, label_pieces  # noqa: E402

pytestmark = pytest.mark.unit


class _Rules:
    edge_clearance = 0.2
    hole_clearance = 0.2

    def for_net(self, net):
        return {"clearance": 0.2, "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3}

    def clearance(self, a, b):
        return 0.2

    def class_of(self, net):
        return "Default"


def _ctx(shapes=(), size=20.0):
    return {
        "shapes": list(shapes),
        "keepouts": [],
        "outlines": [[(0, 0), (size, 0), (size, size), (0, size)]],
        "rules": _Rules(),
        "cu": ["F.Cu", "B.Cu"],
        "cu_ids": {"F.Cu": 0, "B.Cu": 2},
        "aliases": {"F.Cu": "F.Cu", "B.Cu": "B.Cu"},
    }


def _opts(layers=("F.Cu",), **kw):
    o = {
        "layers": list(layers),
        "width": 0.25,
        "viaSize": 0.6,
        "viaDrill": 0.3,
        "clearance": None,
        "viaCost": 2.0,
        "gridStep": 0.2,
        "layerCost": {L: 1.0 for L in layers},
        "avoid": [],
        "searchMargin": 3.0,
        "refine": False,
        "deadline": None,
    }
    o.update(kw)
    return o


def _wall(x, y0, y1, net="OTHER", layers=("F.Cu",)):
    return cg.Shape("capsule", (x, y0, x, y1, 0.125), list(layers), net, "track")


# ------------------------------------------------------------------ helpers


def test_layer_aliases_accept_canonical_and_user_names():
    class FakePcbnew:
        class BOARD:
            @staticmethod
            def GetStandardLayerName(lid):
                return {0: "F.Cu", 4: "In1.Cu", 2: "B.Cu"}[lid]

    al = sup.layer_aliases({0: "F.Cu", 4: "In1.Cu.GND", 2: "B.Cu"}, FakePcbnew)
    assert sup.resolve_layer(al, "In1.Cu") == "In1.Cu.GND"
    assert sup.resolve_layer(al, "In1.Cu.GND") == "In1.Cu.GND"
    assert sup.resolve_layer(al, "in1.cu") == "In1.Cu.GND"
    ok, bad = sup.resolve_layers(al, ["In1.Cu", "B.Cu", "In7.Cu"])
    assert ok == ["In1.Cu.GND", "B.Cu"] and bad == ["In7.Cu"]


def test_sanity_check_limits_and_warnings():
    refusal, warns = sup.sanity_check(30.0, 10.0, 0, 2.0, [])
    assert "factor 3.00 > 2" in refusal
    refusal, warns = sup.sanity_check(16.0, 10.0, 2, None, ["switching"])
    assert "switching" in refusal and any("via" in w for w in warns)
    refusal, warns = sup.sanity_check(19.0, 10.0, 0, None, ["keepShort"])
    assert refusal is None
    refusal, warns = sup.sanity_check(200.0, 40.0, 9, None, [])
    assert refusal is None
    assert any("long detour" in w for w in warns) and any("9 vias" in w for w in warns)
    assert sup.tags_for({"PWR": ["switching"], "CP_FLY": ["keepShort"]}, "CP_FLY", "PWR") == [
        "keepShort",
        "switching",
    ]


def test_escape_capsule_points_outward_along_pad_axis():
    # pad on the right edge of a QFP, long in x: corridor goes +x
    a, b, r = sup.escape_capsule((5.0, 0.2), (0.0, 0.0), 1.2, 0.3, 0.5)
    assert b[0] > a[0] and b[1] == a[1] and r == pytest.approx(0.15)
    assert b[0] - a[0] == pytest.approx(0.6 + 0.5)
    # bottom-row pad, long in y: corridor goes +y
    a, b, r = sup.escape_capsule((0.5, 5.0), (0.0, 0.0), 0.3, 1.2, 0.5)
    assert b[1] > a[1] and b[0] == a[0]
    assert sup.escape_capsule((0.0, 0.0), (0.0, 0.0), 1, 1, 1) is None


def test_net_tags_setting(tmp_path):
    pro = tmp_path / "x.kicad_pro"
    mcp_project_settings.update(str(pro), "netTags", {"CP": ["switching"], "GPIO": "keepShort"})
    tags = mcp_project_settings.net_tags(str(tmp_path / "x.kicad_pcb"))
    assert tags == {"CP": ["switching"], "GPIO": ["keepShort"]}


def test_apply_neck_splits_tracks_at_the_radius():
    plan = _Plan()
    plan.tracks = [("F.Cu", (0.0, 0.0), (10.0, 0.0), 0.5)]
    _apply_neck(plan, {"width": 0.2, "withinMm": 1.0, "points": [(0.0, 0.0), (10.0, 0.0)]})
    widths = [round(t[3], 3) for t in plan.tracks]
    assert widths == [0.2, 0.5, 0.2]
    assert plan.tracks[0][2] == (1.0, 0.0) and plan.tracks[2][1] == (9.0, 0.0)
    assert plan.neck_tracks == {0, 2}


def test_reply_is_lean_by_default_and_full_on_request():
    out = {
        "success": True,
        "net": "A",
        "from": "R1.1",
        "to": "R2.1",
        "lengthMm": 3.0,
        "segments": 2,
        "vias": 0,
        "path": [{"x": 0, "y": 0, "layer": "F.Cu"}] * 500,
        "stats": {"attempts": [{"expanded": 1}] * 50},
        "options": {"width": 0.2},
        "plan": object(),
        "_opts": {},
    }
    lean = _reply(dict(out), {}, time.time())
    assert "path" not in lean and "stats" not in lean and "options" not in lean
    assert len(json.dumps(lean)) < 400
    full = _reply(dict(out), {"detail": "full"}, time.time())
    assert "path" in full and "stats" in full and "plan" not in full and "_opts" not in full


# ------------------------------------------------------------------ _plan


def test_plan_detours_a_wall_and_respects_deadline():
    rc = RouterCommands()
    ctx = _ctx([_wall(10, 1, 16)])
    plan, st = rc._plan(ctx, "SIG", [(3, 10, "F.Cu")], [(17, 10, "F.Cu")], _opts())
    assert plan is not None and plan.length > 14 + 4
    plan, st = rc._plan(
        ctx, "SIG", [(3, 10, "F.Cu")], [(17, 10, "F.Cu")], _opts(deadline=time.time() - 1)
    )
    assert plan is None and st["timedOut"] is True and "time limit" in st["reason"]


def test_plan_failure_reports_closest_point_and_blocking_rim():
    rc = RouterCommands()
    # a closed box of OTHER around the start
    box = [_wall(2, 8, 12), _wall(6, 8, 12)]
    box += [
        cg.Shape("capsule", (2, 8, 6, 8, 0.125), ["F.Cu"], "OTHER", "track"),
        cg.Shape("capsule", (2, 12, 6, 12, 0.125), ["F.Cu"], "OTHER", "track"),
    ]
    ctx = _ctx(box)
    plan, st = rc._plan(
        ctx, "SIG", [(4, 10, "F.Cu")], [(17, 10, "F.Cu")], _opts(), window=(1, 1, 19, 19)
    )
    assert plan is None and st["enclosed"] is True
    assert "boxed in" in st["reason"]
    assert st["closest"]["remainingMm"] > 10
    summary = sup.blocker_summary(
        ctx, "SIG", _opts(), st["_frontier"], foci=st["_foci"], focus_radius=3.0
    )
    assert summary["byNet"] == {"OTHER": summary["byNet"]["OTHER"]}
    assert "nearStart" in summary and "nearGoal" not in summary


def test_plan_goal_fn_ends_in_a_via_inside_the_plane():
    rc = RouterCommands()
    ctx = _ctx()
    rings = [[(12, 12), (18, 12), (18, 18), (12, 18)]]
    goal = sup.plane_goal_fn(rings, 0.3)
    plan, st = rc._plan(
        ctx, "GND", [(4, 4, "F.Cu")], [], _opts(layers=("F.Cu", "B.Cu")), goal_fn=goal
    )
    assert plan is not None
    vx, vy = plan.vias[-1]
    assert 12.3 <= vx <= 17.7 and 12.3 <= vy <= 17.7
    assert cg.point_in_polygon(vx, vy, rings[0])
    assert st["planeVia"] == [round(vx, 4), round(vy, 4)]


def test_cost_fn_steers_around_a_soft_region():
    rc = RouterCommands()
    ctx = _ctx()
    src, dst = [(3, 10, "F.Cu")], [(17, 10, "F.Cu")]
    straight, _ = rc._plan(ctx, "SIG", src, dst, _opts())
    corridor = cg.Shape("capsule", (10, 7, 10, 13, 0.5), ["F.Cu"], "X", "escape")
    cost = sup.penalty_cost_fn([(corridor, 0.2, 50.0)], ["F.Cu"])
    soft, _ = rc._plan(ctx, "SIG", src, dst, _opts(), cost_fn=cost)
    assert straight.length == pytest.approx(14.0, abs=0.01)
    assert soft.length > straight.length + 2  # went around the expensive corridor
    for _layer, a, b, _w in soft.tracks:
        for k in range(21):
            x = a[0] + (b[0] - a[0]) * k / 20
            y = a[1] + (b[1] - a[1]) * k / 20
            assert corridor.distance(x, y) > 0.1


def test_neck_down_passes_a_slot_the_full_width_cannot():
    rc = RouterCommands()
    # slot between two OTHER walls at x=10: edges 0.75 mm apart
    walls = [_wall(10, 0.5, 9.5), _wall(10, 10.5, 19.5)]
    ctx = _ctx(walls)
    src, dst = [(8, 10, "F.Cu")], [(12, 10, "F.Cu")]
    wide = _opts(width=0.5, gridStep=0.05)
    plan, st = rc._plan(ctx, "SIG", src, dst, wide)
    assert plan is None
    neck = {"width": 0.2, "withinMm": 3.0, "points": [(8, 10), (12, 10)]}
    plan, st = rc._plan(ctx, "SIG", src, dst, dict(wide, neck=neck))
    assert plan is not None
    assert {round(t[3], 3) for t in plan.tracks} == {0.2}
    assert rc._check(ctx, "SIG", plan, wide) == []


# ------------------------------------------------------------------ islands


def test_label_pieces_and_carved_islands():
    m = np.zeros((6, 6), dtype=bool)
    m[1:3, 1:3] = True
    m[4, 4] = True
    m[0, 5] = True
    pieces = sorted(label_pieces(m))
    assert [p[0] for p in pieces] == [1, 1, 4]
    assert sum(1 for p in pieces if p[1]) == 1  # (0, 5) touches the border
    ring = [[(0, 0), (10, 0), (10, 4), (0, 4)]]
    cut = cg.Shape("capsule", (5, -1, 5, 5, 0.1), ["F.Cu"])
    res = carve_and_count(ring, [(cut, 0.2)], (-2, -2, 12, 6))
    assert res["islandsBefore"] == 1 and res["islandsAfter"] == 2 and res["newIslands"] == 1
    graze = cg.Shape("capsule", (-1, 6, 11, 6, 0.1), ["F.Cu"])
    assert carve_and_count(ring, [(graze, 0.2)], (-2, -2, 12, 8))["newIslands"] == 0


# ------------------------------------------------------------------ corridor bus


def test_corridor_lanes_follow_pin_sides_and_plan_stubs():
    box, poly = corridor_box({"x1": 0, "y1": 10, "x2": 30, "y2": 12})
    assert poly is None and box == (0, 10, 30, 12)
    pins = {"TOP": [(2, 8), (20, 8)], "BOT": [(4, 14), (22, 14)]}
    axis, lanes = assign_lanes(box, pins, 0.5)
    assert axis == "x" and lanes["TOP"] < lanes["BOT"]
    assert lanes["TOP"] + lanes["BOT"] == pytest.approx(22.0)
    axis, lanes = assign_lanes(box, pins, 0.5, order=["BOT", "TOP"])
    assert lanes["BOT"] < lanes["TOP"]
    with pytest.raises(ValueError):
        assign_lanes(box, pins, 0.5, order=["TOP"])
    plan = plan_net("x", 10.75, pins["TOP"], 0.2, "In2.Cu", "F.Cu")
    assert len(plan.vias) == 2
    assert [t[0] for t in plan.tracks] == ["In2.Cu", "In2.Cu", "F.Cu"]
    assert plan.tracks[-1][1] == (2, 10.75) and plan.tracks[-1][2] == (20, 10.75)


# ------------------------------------------------------------------ route_nets


def test_negotiation_moves_a_crossing_net_to_another_layer():
    rc = RouterCommands()
    ctx = _ctx()
    layers = ["F.Cu", "B.Cu"]
    a = Task("A", _opts(layers=layers), [[(2, 10, "F.Cu")], [(18, 10, "F.Cu")]], ["a1", "a2"])
    b = Task("B", _opts(layers=layers), [[(10, 2, "F.Cu")], [(10, 18, "F.Cu")]], ["b1", "b2"])
    out = Negotiator(rc, ctx, [a, b], layers, 3.0).run(8)
    assert out["history"][0]["collisions"] > 0
    assert out["stopReason"] == "converged"
    best = out["best"]
    vias = sum(len(p.vias) for ps in best["plans"].values() for p in ps)
    assert vias >= 2  # one of them changed layers to cross
    # exact check: the two final routes are legal against each other
    shapes = []
    for layer, p, q, w in best["plans"]["A"][0].tracks:
        shapes.append(cg.Shape("capsule", (p[0], p[1], q[0], q[1], w / 2), [layer], "A", "track"))
    for x, y in best["plans"]["A"][0].vias:
        shapes.append(cg.Shape("circle", (x, y, 0.3), layers, "A", "via"))
    assert rc._check(ctx, "B", best["plans"]["B"][0], _opts(layers=layers), shapes) == []


def test_negotiation_tree_joins_three_clusters_and_stops_at_deadline():
    rc = RouterCommands()
    ctx = _ctx()
    t = Task(
        "N",
        _opts(),
        [[(2, 2, "F.Cu")], [(18, 2, "F.Cu")], [(10, 18, "F.Cu")]],
        ["n1", "n2", "n3"],
    )
    out = Negotiator(rc, ctx, [t], ["F.Cu"], 3.0).run(3)
    assert out["stopReason"] == "converged"
    assert len(out["best"]["plans"]["N"]) == 2
    late = Negotiator(rc, ctx, [t], ["F.Cu"], 3.0, deadline=time.time() - 1).run(3)
    assert late["stopReason"] == "maxSeconds"


def test_route_nets_validation():
    with pytest.raises(ValueError):
        _validate({"nets": []})
    with pytest.raises(ValueError):
        _validate({"nets": ["A", "A"]})
    with pytest.raises(ValueError):
        _validate({"nets": ["A"], "iterations": 0})
    nets, it, ms, pat = _validate({"nets": ["A", "B"], "maxSeconds": 1e9})
    assert nets == ["A", "B"] and it == 8 and ms == 1500.0 and pat == 4
