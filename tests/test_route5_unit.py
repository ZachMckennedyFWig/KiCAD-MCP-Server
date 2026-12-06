"""Unit tests (no pcbnew) for the round-5 route workstream: the escape lane proof of
plan_escapes (MCP_ISSUES #100), audit_escapes on fine-pitch connectors and small parts in a
pin's escape (#109, wishlist "router speed plan" #14), and the pre-existing local patch
"refined-grid congestion" (#121)."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

shapely = pytest.importorskip("shapely")
np = pytest.importorskip("numpy")

from shapely.geometry import LineString, Polygon, box  # noqa: E402

from commands import escape_planner as ep  # noqa: E402


def _pad(ref, num, net, x, y, w=0.3, h=1.0, esc=(0.0, -1.0), layer="F.Cu"):
    return ep.PadRec(
        ref=ref,
        num=str(num),
        net=net,
        x=x,
        y=y,
        w=w,
        h=h,
        layer=layer,
        layers=frozenset({layer}),
        esc=esc,
        geom=box(x - w / 2, y - h / 2, x + w / 2, y + h / 2),
        width=0.15,
        clearance=0.15,
        via=0.45,
        via_drill=0.2,
    )


def _ring(cx, cy, half, net, layers=("F.Cu", "B.Cu")):
    outer = box(cx - half, cy - half, cx + half, cy + half)
    inner = box(cx - half + 0.1, cy - half + 0.1, cx + half - 0.1, cy + half - 0.1)
    return ep.CopperRec(outer.difference(inner), net, frozenset(layers), "track")


def _row_part(ref="J1", n=8, pitch=0.5, y=0.0):
    pads = [_pad(ref, i + 1, f"S{i}", -1.75 + i * pitch, y) for i in range(n)]
    # each signal has a far target (a test point) so it needs an escape
    pads += [_pad(f"TP{i}", 1, f"S{i}", -1.75 + i * pitch, 12.0, esc=None) for i in range(n)]
    return pads


# ------------------------------------------------------------------ lane proof (#100)


def test_lane_proof_names_the_wall_round_a_dead_end_stub():
    pads = _row_part()
    p = pads[3]
    end = (p.x, p.y - 0.5 - 0.6)
    # a U of other-net track round the stub end, open towards the pad
    u = LineString(
        [
            (p.x - 0.35, p.y - 0.55),
            (p.x - 0.35, end[1] - 0.45),
            (p.x + 0.35, end[1] - 0.45),
            (p.x + 0.35, p.y - 0.55),
        ]
    ).buffer(0.05)
    wall = ep.CopperRec(u, "GND", frozenset({"F.Cu"}), "track")
    planner = ep.EscapePlanner(pads, [wall], box(-20, -20, 20, 20))
    stub = planner._finish(ep._Cand([(p.x, p.y - 0.5), end], None, 0.15, 0.15, 0.6, "stub", "F.Cu"))
    assert planner.lane_proof(p, stub, False, []) == "track [GND]"
    free = ep.EscapePlanner(pads, [], box(-20, -20, 20, 20))
    assert free.lane_proof(p, stub, False, []) is None
    # another chosen escape in the lane is named as the blocker
    other = free._finish(
        ep._Cand(
            [(end[0], end[1] - 0.3), (end[0], end[1] - 1.5)], None, 0.15, 0.15, 1.2, "stub", "F.Cu"
        )
    )
    other_l = free._finish(
        ep._Cand(
            [(end[0] - 0.4, end[1] - 0.1), (end[0] + 0.4, end[1] - 0.1)],
            None,
            0.15,
            0.15,
            0.8,
            "stub",
            "F.Cu",
        )
    )
    assert free.lane_proof(p, stub, False, [("J1.9", "S9", other_l)]) == "escape J1.9"
    # one blocked direction is not enough: the stub may still turn 45 degrees
    assert free.lane_proof(p, stub, False, [("J1.9", "S9", other)]) is None
    assert free.lane_proof(p, stub, False, [("J1.3", "S3", other_l)]) is None  # same net


def test_lane_proof_via_needs_an_exit_on_some_layer_and_plane_vias_pass():
    pads = _row_part()
    p = pads[3]
    via = (p.x, p.y - 1.5, 0.45, 0.2)
    ring = _ring(via[0], via[1], 0.5, "GND")
    planner = ep.EscapePlanner(pads, [ring], box(-20, -20, 20, 20))
    c = planner._finish(
        ep._Cand([(p.x, p.y - 0.5), (via[0], via[1])], via, 0.15, 0.15, 1.0, "via", "F.Cu")
    )
    assert planner.lane_proof(p, c, False, []) == "track [GND]"
    assert planner.lane_proof(p, c, True, []) is None  # a plane via is a complete escape
    open_top = ep.EscapePlanner(
        pads, [_ring(via[0], via[1], 0.5, "GND", ("F.Cu",))], box(-20, -20, 20, 20)
    )
    assert open_top.lane_proof(p, c, False, []) is None  # B.Cu is free


def test_plan_escapes_counts_a_boxed_escape_unplanned_with_its_blocker(monkeypatch):
    pads = _row_part()
    p = pads[3]
    end = (p.x, p.y - 0.5 - 0.6)
    u = LineString(
        [
            (p.x - 0.35, p.y - 0.55),
            (p.x - 0.35, end[1] - 0.45),
            (p.x + 0.35, end[1] - 0.45),
            (p.x + 0.35, p.y - 0.55),
        ]
    ).buffer(0.05)
    wall = ep.CopperRec(u, "GND", frozenset({"F.Cu"}), "track")

    def plan(prove):
        planner = ep.EscapePlanner(pads, [wall], box(-20, -20, 20, 20))
        real = planner.candidates

        def only_stub(ref, q, want_via, plane):
            if q is not p:
                return real(ref, q, want_via, plane)
            c = ep._Cand([(p.x, p.y - 0.5), end], None, 0.15, 0.15, 0.6, "stub", "F.Cu")
            c.score = 30.0
            return [planner._finish(c)]

        monkeypatch.setattr(planner, "candidates", only_stub)
        monkeypatch.setattr(planner, "_extended", lambda q, j: [])
        return ep.plan_escapes(planner, pads, refs=["J1"], pins={"J1": {"4"}}, prove_lanes=prove)

    off = plan(False)["J1"]
    assert [c["pin"] for c in off["commits"]] == ["4"]
    on = plan(True)["J1"]
    assert on["commits"] == []
    assert on["unplanned"] == [
        {"pin": "4", "net": "S3", "candidates": 1, "reason": "noLane", "blocker": "track [GND]"}
    ]


# ------------------------------------------------------------------ audit_escapes (#109)


def _model(pads, copper):
    return SimpleNamespace(
        pads=pads,
        copper=copper,
        outline=box(-20, -20, 20, 20),
        plane_regions={},
        rules=SimpleNamespace(edge_clearance=0.3),
        plane_nets=lambda: set(),
    )


def test_audit_covers_a_connector_row_and_small_parts_in_its_escape():
    from commands.escape_audit import audit_escapes

    pads = _row_part()
    # an ESD diode in front of the row: D1.1 shares S2, D1.2 is another net with a target
    pads += [
        _pad("D1", 1, "S2", -0.75, -3.0, w=0.6, h=0.6, esc=None),
        _pad("D1", 2, "ESD", 0.75, -3.0, w=0.6, h=0.6, esc=None),
        _pad("TP9", 1, "ESD", 5.0, 12.0, esc=None),
    ]
    walls = [_ring(-0.75, -3.0, 0.75, "GND")]  # seals D1.1 on both layers
    res = audit_escapes(_model(pads, walls), max_pitch=0.66)
    assert list(res) == ["J1"]  # the 0.5 mm connector is audited like an IC
    r = res["J1"]
    assert r["audited"] == 8 and r["neighbours"]["pads"] == 2
    boxed = {b["pin"]: b for b in r["boxedPins"]}
    assert boxed["D1.1"]["neighbour"] is True
    assert "track:GND" in boxed["D1.1"]["blockers"]
    assert r["neighbours"]["boxed"] >= 1
    plain = audit_escapes(_model(pads, walls), max_pitch=0.66, small_parts=False)["J1"]
    assert "neighbours" not in plain
    assert all(not b.get("neighbour") for b in plain["boxedPins"])


def test_audit_reports_a_boxed_connector_pin():
    from commands.escape_audit import audit_escapes

    pads = _row_part()
    # pin 4 (S3): other-net copper all round it on both layers
    walls = [_ring(pads[3].x, pads[3].y, 0.45, "GND")]
    r = audit_escapes(_model(pads, walls), max_pitch=0.66, small_parts=False)["J1"]
    boxed = {b["pin"]: b for b in r["boxedPins"]}
    assert "J1.4" in boxed and r["boxed"] >= 1
    assert boxed["J1.4"]["fix"] == "rip neighbours (unlocked copper only)"


# ------------------------------------------------------------------ refined-grid congestion (#121)


def test_refined_grid_samples_the_coarse_congestion_map():
    from commands import route_nets as rn

    neg = object.__new__(rn.Negotiator)
    neg.res, neg.gx0, neg.gy0, neg.nx, neg.ny, neg.nl = 0.1, 0.0, 0.0, 20, 20, 2
    neg.occ = np.zeros((2, 20, 20), dtype=np.int16)
    neg.occ[0, 10, 10] = 1  # another net's new route at (1.0, 1.0) on layer 0
    neg.occ_p = None
    neg.hist = np.zeros((2, 20, 20), dtype=np.float32)
    neg.pres_fac = 1.0
    fn = neg._cost_fn()
    coarse = fn(0.0, 0.0, 20, 20, 0.1)
    assert coarse[0, 10, 10] > 0
    fine = fn(0.9, 0.9, 5, 5, 0.05)  # a refined window over the same spot
    assert fine is not None and fine.shape == (2, 5, 5)
    assert fine[0, 2, 2] == pytest.approx(coarse[0, 10, 10])  # (1.0, 1.0)
    assert fine[1].max() == 0
    assert fn(50.0, 50.0, 4, 4, 0.05) is None  # wholly off the map


# ------------------------------------------------------------------ plane goal mask (#105)


def test_even_odd_mask_pruning_matches_plain_parity():
    """The pruned mask (rings and edges that cannot cross the window skipped) equals a
    plain even-odd test over every edge."""
    import math
    import random

    from commands.astar_support import even_odd_mask
    from utils.copper_geometry import point_in_polygon

    rnd = random.Random(7)
    outline = [(0, 0), (30, 0), (30, 20), (0, 20)]
    rings = [outline]
    for _ in range(40):  # hole rings (pads/vias), some far outside the window
        cx, cy, r = rnd.uniform(-10, 40), rnd.uniform(-5, 25), rnd.uniform(0.3, 1.5)
        rings.append(
            [
                (cx + r * math.cos(k * math.pi / 6), cy + r * math.sin(k * math.pi / 6))
                for k in range(12)
            ]
        )
    gx, gy = np.meshgrid(5 + np.arange(60) * 0.25, 3 + np.arange(40) * 0.25, indexing="ij")
    got = even_odd_mask(rings, gx, gy)
    want = np.zeros_like(got)
    for i in range(gx.shape[0]):
        for j in range(gx.shape[1]):
            x, y = float(gx[i, j]), float(gy[i, j])
            want[i, j] = sum(point_in_polygon(x, y, r) for r in rings) % 2 == 1
    assert (got == want).all()
