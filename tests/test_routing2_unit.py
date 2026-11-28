"""Unit tests (no pcbnew) for the routing2 workstream: hole clearance and
hole-to-hole in the A* grid and the exact check, no via in an SMD pad of the
net, per-layer goal masks (from-alone targets), keepIf decisions, the hole
rules read from .kicad_pro / .kicad_dru, route_nets parameter validation and
priority (``first``) negotiation, and neck-down marks surviving a plan merge.
"""

import json
import math
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands.astar_router import (  # noqa: E402
    RouterCommands,
    _keep_mode,
    _Plan,
    _zone_goal_fn,
    keep_decision,
)
from commands.bus_router import _merge  # noqa: E402
from commands.route_nets import (  # noqa: E402
    Negotiator,
    Task,
    _first,
    _include_locked,
    _record_shapes,
    _route_params,
)

from utils import copper_geometry as cg  # noqa: E402

pytestmark = pytest.mark.unit


class _Rules:
    edge_clearance = 0.2
    hole_clearance = 0.25
    hole_to_hole = 0.25

    def __init__(self, clearance=0.2, hole_clearance=0.25, hole_to_hole=0.25):
        self.clr = clearance
        self.hole_clearance = hole_clearance
        self.hole_to_hole = hole_to_hole

    def for_net(self, net):
        return {"clearance": self.clr, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3}

    def clearance(self, a, b):
        return self.clr

    def class_of(self, net):
        return "Default"


def _ctx(shapes=(), size=20.0, rules=None):
    return {
        "shapes": list(shapes),
        "keepouts": [],
        "outlines": [[(0, 0), (size, 0), (size, size), (0, size)]],
        "rules": rules or _Rules(),
        "cu": ["F.Cu", "B.Cu"],
        "cu_ids": {"F.Cu": 0, "B.Cu": 2},
        "aliases": {"F.Cu": "F.Cu", "B.Cu": "B.Cu"},
    }


def _opts(layers=("F.Cu",), **kw):
    o = {
        "layers": list(layers),
        "width": 0.2,
        "viaSize": 0.6,
        "viaDrill": 0.3,
        "clearance": None,
        "viaCost": 2.0,
        "gridStep": 0.05,
        "layerCost": {L: 1.0 for L in layers},
        "avoid": [],
        "searchMargin": 3.0,
        "refine": False,
        "deadline": None,
    }
    o.update(kw)
    return o


def _via(x, y, net, size=0.45, drill=0.3):
    return cg.Shape("circle", (x, y, size / 2), ["F.Cu", "B.Cu"], net, "via", meta={"drill": drill})


def _slot_ctx(rules):
    """OTHER wall at x = 10 (0.1 wide) with a slot between two 0.45/0.3 vias at
    y = 9.53 and 10.47; 0.1 copper clearance lets a 0.2 track through the slot at
    y = 10, a 0.25 hole clearance does not (0.47 - 0.15 - 0.1 = 0.22)."""
    shapes = [
        cg.Shape("capsule", (10, 0.5, 10, 9.53, 0.05), ["F.Cu"], "OTHER", "track"),
        cg.Shape("capsule", (10, 10.47, 10, 19.5, 0.05), ["F.Cu"], "OTHER", "track"),
        _via(10, 9.53, "OTHER"),
        _via(10, 10.47, "OTHER"),
    ]
    return _ctx(shapes, rules=rules)


# ------------------------------------------------------------------ holes (#20)


def test_drill_shapes_from_vias_and_plated_pads():
    pad = cg.Shape(
        "rect", (4, 4, 6, 6), ["F.Cu", "B.Cu"], "A", "pad", meta={"pth": True, "drill": 1.0}
    )
    pad_b = cg.Shape(
        "rect",
        (4.2, 4.2, 5.8, 5.8),
        ["In1.Cu"],
        "A",
        "pad",
        meta={"pth": True, "drill": 1.0, "at": (5, 5)},
    )
    smd = cg.Shape("rect", (0, 0, 1, 1), ["F.Cu"], "A", "pad", meta={"pth": False})
    drills = cg.drill_shapes([pad, pad_b, smd, _via(1, 2, "B")], ["F.Cu", "B.Cu"])
    assert [(d.geom, d.net, d.role) for d in drills] == [
        ((5.0, 5.0, 0.5), "A", "drill"),
        ((1, 2, 0.15), "B", "drill"),
    ]


def test_hole_clearance_closes_a_slot_copper_clearance_leaves_open():
    rc = RouterCommands()
    src, dst = [(3, 10, "F.Cu")], [(17, 10, "F.Cu")]
    no_holes = _slot_ctx(_Rules(clearance=0.1, hole_clearance=0.0, hole_to_hole=0.0))
    plan, _ = rc._plan(no_holes, "SIG", src, dst, _opts())
    assert plan is not None and plan.length == pytest.approx(14.0, abs=0.01)
    holes = _slot_ctx(_Rules(clearance=0.1, hole_clearance=0.25))
    plan, st = rc._plan(holes, "SIG", src, dst, _opts())
    assert plan is None, "the slot is 0.22 mm from the drills, below the 0.25 hole clearance"
    # the exact check reports the straight path against the drills
    straight = _Plan()
    straight.tracks = [("F.Cu", (3, 10), (17, 10), 0.2)]
    bad = rc._check(holes, "SIG", straight, _opts())
    assert bad and all(v["requiredMm"] == 0.25 for v in bad)
    assert {v["obstacle"] for v in bad} == {"drill [OTHER]"}
    assert rc._check(no_holes, "SIG", straight, _opts()) == []


def test_new_vias_keep_hole_to_hole_from_every_drill():
    rc = RouterCommands()
    layers = ("F.Cu", "B.Cu")
    # a same-net via 0.45 mm from where the layer change would go: the drill edges are
    # 0.15 mm apart, below the 0.25 mm hole-to-hole rule
    ctx = _ctx([_via(10.45, 10, "SIG", size=0.6)], rules=_Rules(hole_to_hole=0.25))
    o = _opts(layers=layers, gridStep=0.1, allowViaInPad=True)
    plan, _ = rc._plan(ctx, "SIG", [(10, 10, "F.Cu")], [(10, 10, "B.Cu")], o)
    assert plan is not None and len(plan.vias) == 1
    ((vx, vy),) = plan.vias
    assert math.hypot(vx - 10.45, vy - 10) - 0.15 - 0.15 >= 0.25 - 1e-6
    free = _ctx([_via(10.45, 10, "SIG", size=0.6)], rules=_Rules(hole_to_hole=0.0))
    plan, _ = rc._plan(free, "SIG", [(10, 10, "F.Cu")], [(10, 10, "B.Cu")], o)
    assert plan.vias == [(10, 10)]
    # the exact check flags a via too close to a drill
    bad_plan = _Plan()
    bad_plan.vias = [(10, 10)]
    bad = rc._check(ctx, "SIG", bad_plan, o)
    assert [v["item"] for v in bad] == ["viaHole"]


# ------------------------------------------------------------------ via in pad (#17)


def test_no_via_in_an_smd_pad_of_the_net_by_default():
    rc = RouterCommands()
    layers = ("F.Cu", "B.Cu")
    pad = cg.Shape("rect", (9.5, 9.6, 10.5, 10.4), ["F.Cu"], "SIG", "pad", meta={"pth": False})
    ctx = _ctx([pad])
    src, dst = [(10, 10, "F.Cu")], [(10, 10, "B.Cu")]
    plan, _ = rc._plan(ctx, "SIG", src, dst, _opts(layers=layers, gridStep=0.1))
    assert plan is not None and len(plan.vias) == 1
    ((vx, vy),) = plan.vias
    assert pad.distance(vx, vy) >= 0.3 - 1e-6  # the annulus stays outside the pad
    assert plan.tracks and {t[0] for t in plan.tracks} == {"F.Cu", "B.Cu"}
    allowed, _ = rc._plan(
        ctx, "SIG", src, dst, _opts(layers=layers, gridStep=0.1, allowViaInPad=True)
    )
    assert allowed.vias == [(10, 10)] and allowed.tracks == []
    in_pad = _Plan()
    in_pad.vias = [(10, 10)]
    assert [v["item"] for v in rc._check(ctx, "SIG", in_pad, _opts(layers=layers))] == ["viaInPad"]
    assert rc._check(ctx, "SIG", in_pad, _opts(layers=layers, allowViaInPad=True)) == []


def test_route_params_pass_allow_via_in_pad():
    assert _route_params({"allowViaInPad": True, "first": ["A"]}) == {"allowViaInPad": True}


# ------------------------------------------------------------------ zone goals (#19)


def test_zone_goal_ends_on_the_zone_layer_without_a_via():
    rc = RouterCommands()
    rings = {"F.Cu": [[(14, 6), (18, 6), (18, 14), (14, 14)]]}
    goal = _zone_goal_fn(rings, ["F.Cu", "B.Cu"], 0.1)
    plan, st = rc._plan(
        _ctx(), "GND", [(4, 10, "F.Cu")], [], _opts(layers=("F.Cu", "B.Cu")), goal_fn=goal
    )
    assert plan is not None and plan.vias == []
    ex, ey, layer = st["end"]
    assert layer == "F.Cu" and 14.1 <= ex <= 14.5 and "planeVia" not in st
    # anchors and a zone together: the nearer one wins
    plan, st = rc._plan(
        _ctx(),
        "GND",
        [(4, 10, "F.Cu")],
        [(6, 10, "F.Cu")],
        _opts(layers=("F.Cu", "B.Cu")),
        goal_fn=goal,
    )
    assert st["end"] == [6, 10, "F.Cu"] and plan.length == pytest.approx(2.0, abs=0.01)


# ------------------------------------------------------------------ keepIf


def test_keep_decision_modes():
    before = {"A": {"unconnected": 2, "lengthMm": 10.0}}
    better = {"A": {"unconnected": 1, "lengthMm": 30.0}}
    keep, rep = keep_decision("fewerUnconnected", before, better)
    assert keep is True and rep["before"] == {"unconnected": 2, "lengthMm": 10.0}
    keep, _ = keep_decision("shorter", before, better)
    assert keep is False  # longer
    same_shorter = {"A": {"unconnected": 2, "lengthMm": 8.0}}
    assert keep_decision("fewerUnconnected", before, same_shorter)[0] is True  # tie -> length
    assert keep_decision("shorter", before, same_shorter)[0] is True
    worse_shorter = {"A": {"unconnected": 3, "lengthMm": 1.0}}
    assert keep_decision("shorter", before, worse_shorter)[0] is False
    assert keep_decision("fewerUnconnected", before, before)[0] is False  # no change
    # nets measured only after (ripped nets) count from zero
    keep, rep = keep_decision("fewerUnconnected", None, {"B": {"unconnected": 0, "lengthMm": 0}})
    assert keep is False and rep["after"] == {"unconnected": 0, "lengthMm": 0.0}


def test_keep_mode_validation():
    assert _keep_mode({}) is None
    assert _keep_mode({"keepIf": "shorter"}) == "shorter"
    with pytest.raises(ValueError):
        _keep_mode({"keepIf": "better"})


# ------------------------------------------------------------------ hole rules


def test_hole_rules_from_project_and_unconditional_dru(tmp_path):
    pro = tmp_path / "b.kicad_pro"
    pro.write_text(
        json.dumps({"board": {"design_settings": {"rules": {"min_hole_clearance": 0.3, "x": 1}}}}),
        encoding="utf-8",
    )
    assert cg.project_hole_rules(str(pro)) == {"min_hole_clearance": 0.3}
    assert cg.project_hole_rules(str(tmp_path / "missing.kicad_pro")) == {}
    dru = tmp_path / "b.kicad_dru"
    dru.write_text(
        "(version 1)\n"
        '(rule "holes" (constraint hole_clearance (min 0.35mm)))\n'
        '(rule "h2h" (constraint hole_to_hole (min 12mil)))\n'
        '(rule "hv" (condition "A.NetClass == \'HV\'") (constraint hole_clearance (min 2mm)))\n',
        encoding="utf-8",
    )
    rules = cg.dru_hole_rules(str(dru))
    assert rules["hole_clearance"] == pytest.approx(0.35)
    assert rules["hole_to_hole"] == pytest.approx(0.3048)


def test_rules_take_hole_rules_from_the_project(tmp_path, monkeypatch):
    (tmp_path / "b.kicad_pro").write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {"min_hole_clearance": 0.3, "min_hole_to_hole": 0.4}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "b.kicad_dru").write_text(
        '(version 1)\n(rule "h" (constraint hole_clearance (min 0.5mm)))\n', encoding="utf-8"
    )

    class _DS:
        m_CopperEdgeClearance = 500000
        m_HoleClearance = 250000
        m_HoleToHoleMin = 250000
        m_MinClearance = 0

        class m_NetSettings:  # noqa: N801
            @staticmethod
            def GetDefaultNetclass():
                raise RuntimeError("no class")

    class _Board:
        def GetDesignSettings(self):
            return _DS()

        def GetFileName(self):
            return str(tmp_path / "b.kicad_pcb")

    import utils.project_netclasses as pn

    monkeypatch.setattr(pn, "load_project_net_classes", lambda path: None)
    rules = cg.Rules(_Board())
    assert rules.hole_clearance == pytest.approx(0.5)  # the .kicad_dru raises it
    assert rules.hole_to_hole == pytest.approx(0.4)


# ------------------------------------------------------------------ route_nets


def test_route_nets_first_and_include_locked_validation():
    assert _first({}, ["A"]) == []
    assert _first({"first": ["B"]}, ["A", "B"]) == ["B"]
    with pytest.raises(ValueError):
        _first({"first": ["C"]}, ["A", "B"])
    with pytest.raises(ValueError):
        _first({"first": ["A", "A"]}, ["A"])
    with pytest.raises(ValueError):
        _first({"first": "A"}, ["A"])
    assert _include_locked({}) is False
    assert _include_locked({"ripLocked": True}) is True
    assert _include_locked({"includeLocked": True, "ripLocked": False}) is True
    with pytest.raises(ValueError):
        _include_locked({"includeLocked": "yes"})


def test_record_shapes_rebuild_ripped_copper():
    class _B:
        def GetLayerName(self, lid):
            return {0: "F.Cu"}[lid]

    recs = [
        {
            "cls": "PCB_TRACK",
            "net": "A",
            "layer": 0,
            "width": 200000,
            "start": (1000000, 1000000),
            "end": (5000000, 1000000),
        },
        {"cls": "PCB_VIA", "net": "A", "pos": (5000000, 1000000), "size": 600000, "drill": 300000},
    ]
    shapes = _record_shapes(_B(), recs, ["F.Cu", "B.Cu"])
    assert shapes[0].kind == "capsule" and shapes[0].geom == (1.0, 1.0, 5.0, 1.0, 0.1)
    assert shapes[1].kind == "circle" and shapes[1].meta["drill"] == pytest.approx(0.3)
    assert shapes[1].layers == {"F.Cu", "B.Cu"}


def test_priority_net_keeps_its_straight_route():
    rc = RouterCommands()
    ctx = _ctx()
    layers = ["F.Cu", "B.Cu"]
    o = _opts(layers=layers, gridStep=0.2)
    a = Task("A", dict(o), [[(2, 10, "F.Cu")], [(18, 10, "F.Cu")]], ["a1", "a2"])
    b = Task("B", dict(o), [[(10, 2, "F.Cu")], [(10, 18, "F.Cu")]], ["b1", "b2"])
    # B first and with priority: A has to change layers to cross it
    neg = Negotiator(rc, ctx, [b, a], layers, 3.0, priority=["B"])
    out = neg.run(8)
    assert out["stopReason"] == "converged"
    plans = out["best"]["plans"]
    assert sum(len(p.vias) for p in plans["B"]) == 0
    assert sum(p.length for p in plans["B"]) < 16.5  # (nearly) straight
    assert sum(len(p.vias) for p in plans["A"]) >= 2
    assert neg.occ_p is not None and neg.clean["B"] is True
    # without the priority the first-routed net is the one pushed onto vias
    plain = Negotiator(rc, _ctx(), [b, a], layers, 3.0).run(8)["best"]["plans"]
    assert sum(len(p.vias) for p in plain["B"]) >= 2


# ------------------------------------------------------------------ neck-down merge


def test_merge_keeps_neck_down_marks():
    leg = _Plan()
    leg.tracks = [("F.Cu", (0, 0), (1, 0), 0.1), ("F.Cu", (1, 0), (2, 0), 0.2)]
    leg.neck_tracks = {0}
    leg.neck_clearance = 0.15
    trunk = _Plan()
    trunk.tracks = [("F.Cu", (2, 0), (9, 0), 0.2)]
    leg2 = _Plan()
    leg2.tracks = [("F.Cu", (9, 0), (10, 0), 0.1)]
    leg2.neck_tracks = {0}
    m = _merge([leg, trunk, None, leg2])
    assert m.neck_tracks == {0, 3} and m.neck_clearance == 0.15
    assert [t[3] for t in m.tracks] == [0.1, 0.2, 0.2, 0.1]
