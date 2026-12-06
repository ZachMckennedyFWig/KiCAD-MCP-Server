"""Unit tests for audit_copper_geometry / normalize_copper (MCP_ISSUES #131): the model, the
connectivity rules and the repair plan, on hand-built item lists (no pcbnew)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit

pytest.importorskip("shapely")

from shapely.geometry import box  # noqa: E402

from commands import copper_normalize as cn  # noqa: E402

_N = [0]


def T(net, a, b, w=0.2, layer="F.Cu", locked=False):
    _N[0] += 1
    return cn.Item("T", net, [layer], None, w / 2, a, b, f"t{_N[0]:04d}", locked, w)


def V(net, at, d=0.6):
    _N[0] += 1
    from shapely.geometry import Point

    return cn.Item("V", net, ["F.Cu", "B.Cu"], Point(at), d / 2, at, at, f"v{_N[0]:04d}", False, d)


def P(net, ref, x, y, w=1.0, h=1.0, layer="F.Cu"):
    return cn.Item(
        "P",
        net,
        [layer],
        core=box(x - w / 2, y - h / 2, x + w / 2, y + h / 2),
        r=0.0,
        a=(x, y),
        ref=ref,
        locked=True,
    )


def model(*items, zone_nets=()):
    return cn.Model(list(items), zone_nets)


def plan(m, **kw):
    return cn.plan_normalize(m, clearance=kw.pop("clearance", None), **kw)


# --------------------------------------------------------------------------- audit


def test_clean_route_has_no_findings():
    m = model(
        P("A", "R1.1#0", 0, 0),
        P("A", "R2.1#0", 10, 0),
        T("A", (0, 0), (5, 0)),
        T("A", (5, 0), (10, 0)),
    )
    rows = cn.audit_model(m)
    assert all(not v for v in rows.values()), rows


def test_audit_finds_each_category():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    over = T("A", (5, 0), (10, 0))
    stub = T("A", (5, 0), (6.5, 0))  # overshoot: body covers nothing? it lies on `over`
    free = T("A", (2, 0), (2, -2))  # T onto the trunk, far end free
    off = T("A", (0, 0), (0, 4.95))  # ends 0.05 off the via centre
    via = V("A", (0, 5.0))
    dup_a = T("A", (0, 0), (5, 0))
    dup_b = T("A", (1, 0), (3, 0), w=0.15)
    tiny = T("A", (10, 0), (10.005, 0))
    acute1 = T("A", (2, 3), (4, 3))
    acute2 = T("A", (2, 3), (4, 3.5))
    island = T("A", (20, 20), (22, 20))
    m = model(*pads, over, stub, free, off, via, dup_a, dup_b, tiny, acute1, acute2, island)
    rows = cn.audit_model(m)
    assert {r["uuid"] for r in rows["offCentreVia"]} == {off.uuid}
    assert any(r["uuid"] == dup_b.uuid and r["by"] == dup_a.uuid for r in rows["duplicates"])
    assert any(r["uuid"] == tiny.uuid for r in rows["nearZero"])
    assert any(set(r["uuids"]) == {acute1.uuid, acute2.uuid} for r in rows["acuteCorners"])
    assert any(island.uuid in r["uuids"] for r in rows["islands"])
    assert any(r["uuid"] == free.uuid for r in rows["freeEnds"])


def test_overshoot_past_a_junction_is_not_a_free_end():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 0, 10)]
    trunk = T("A", (0, 0), (5, 0))
    # the riser starts at (5, 0) and the trunk ends there; a second piece overshoots 0.5 mm
    riser = T("A", (5, 0), (5, 10))
    back = T("A", (5, 10), (0, 10))
    over = T("A", (4, 0), (5.5, 0))  # runs past the joint at (5, 0)
    m = model(*pads, trunk, riser, back, over)
    rows = cn.audit_model(m)
    assert [r["uuid"] for r in rows["overshoots"]] == [over.uuid]
    assert rows["overshoots"][0]["junction"] == [5.0, 0.0]
    assert not rows["freeEnds"]


def test_pads_with_the_same_number_are_separate_items():
    a = P("A", "SW1.1#0", 0, 0)
    b = P("A", "SW1.1#1", 6, 0)
    assert not cn.touches(a, b, "overlap")
    # one pad's two layer shapes are one item
    f = P("A", "J1.1#0", 0, 0, layer="F.Cu")
    g = P("A", "J1.1#0", 0, 0, layer="F.Cu")
    assert cn.touches(f, g, "loose")


def test_via_joins_a_pad_by_overlap_without_an_anchor_inside():
    pad = P("A", "C106.1#0", 0, 0, w=1.0, h=1.0)
    via = V("A", (0.7, 0.0), d=0.6)  # centre outside the pad, copper overlaps
    assert cn.touches(pad, via, "loose")
    assert cn.touches(pad, via, "strict")


# --------------------------------------------------------------------------- plan


def test_covered_duplicate_is_deleted_and_the_route_kept():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    main = T("A", (0, 0), (10, 0))
    dup = T("A", (2, 0), (6, 0), w=0.15)
    m = model(*pads, main, dup)
    p = plan(m)
    assert p.dels == {dup.uuid: "duplicates"}
    assert not p.rejected


def test_sub_width_router_segments_are_not_hollowed_out():
    """A route of short overlapping segments: each covers part of the next, none is a
    duplicate of a longer one, and nothing is removed."""
    pads = [P("A", "R1.1#0", 0, 0, w=0.2, h=0.2), P("A", "R2.1#0", 1.0, 0, w=0.2, h=0.2)]
    segs = [T("A", (0.1 * i, 0), (0.1 * (i + 1), 0)) for i in range(10)]
    m = model(*pads, *segs)
    p = plan(m, categories=list(cn.FIX_CATEGORIES))
    assert not p.dels and not p.mods


def test_recentre_end_on_moved_via():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 0, 10, layer="B.Cu")]
    t1 = T("A", (0, 0), (0, 4.9))
    via = V("A", (0, 5.0))
    t2 = T("A", (0, 5.0), (0, 10), layer="B.Cu")
    m = model(*pads, t1, via, t2)
    p = plan(m)
    assert p.mods[t1.uuid][1] == pytest.approx((0.0, 5.0))
    assert [a["action"] for a in p.actions] == ["recentre"]


def test_near_miss_snap_updates_geometry_as_it_goes():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    a = T("A", (0, 0), (5.0, 0))
    b = T("A", (5.05, 0), (10, 0))  # 0.05 mm short of a's end: V spike / near miss
    m = model(*pads, a, b)
    p = plan(m)
    snapped = [x for x in p.actions if x["action"] == "snap"]
    assert len(snapped) == 1  # the second end sees the first snap and is left alone
    moved = p.mods[snapped[0]["uuid"]]
    other = a if snapped[0]["uuid"] == b.uuid else b
    assert any(abs(pt[0] - x[0]) < 1e-9 for pt in moved for x in (other.a, other.b))


def test_overshoot_trimmed_to_the_junction():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 0, 10)]
    trunk = T("A", (0, 0), (5.6, 0))  # runs 0.6 mm past the riser
    riser = T("A", (5, 0), (5, 10))
    back = T("A", (5, 10), (0, 10))
    m = model(*pads, trunk, riser, back)
    p = plan(m)
    assert p.mods[trunk.uuid][1] == pytest.approx((5.0, 0.0))
    assert not p.rejected


def test_dead_island_removed_whole_but_not_on_plane_nets():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    route = T("A", (0, 0), (10, 0))
    hook = [T("A", (20, 0), (21, 0)), T("A", (21, 0), (21, 1)), V("A", (21, 1))]
    m = model(*pads, route, *hook)
    p = plan(m)
    assert set(p.dels) == {h.uuid for h in hook}
    m2 = model(*pads, route, *hook, zone_nets={"A"})
    assert not plan(m2).dels


def test_locked_items_are_left_alone():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    main = T("A", (0, 0), (10, 0))
    dup = T("A", (2, 0), (6, 0), w=0.15, locked=True)
    assert not plan(model(*pads, main, dup)).dels
    assert plan(model(*pads, main, dup), include_locked=True).dels


def test_region_limits_the_edit():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    main = T("A", (0, 0), (10, 0))
    dup = T("A", (2, 0), (6, 0), w=0.15)
    assert not plan(model(*pads, main, dup), region=(20, 20, 30, 30)).dels
    assert plan(model(*pads, main, dup), region=(1, -1, 7, 1)).dels


def test_net_whose_groups_would_change_is_rolled_back():
    """Overshoot trim on the strict model, but a pad that only the overshoot's copper overlaps
    (KiCad's overlap rule) would lose its link: the net keeps its copper."""
    pads = [
        P("A", "R1.1#0", 0, 0),
        P("A", "R2.1#0", 0, 10),
        P("A", "R3.1#0", 6.0, 0.2, w=0.3, h=0.2),
    ]
    trunk = T("A", (0, 0), (6.4, 0))  # free end; only its copper overlaps R3's pad
    riser = T("A", (5, 0), (5, 10))
    back = T("A", (5, 10), (0, 10))
    m = model(*pads, trunk, riser, back)
    p = plan(m)
    assert trunk.uuid not in p.mods
    assert "A" in p.rejected


def test_clearance_blocks_an_edit_that_comes_closer():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 0, 10, layer="B.Cu")]
    t1 = T("A", (0, 0), (0.2, 4.95))
    via = V("A", (0, 5.0))
    t2 = T("A", (0, 5.0), (0, 10), layer="B.Cu")
    other = T("B", (-0.35, 1), (-0.35, 3))  # recentring moves t1 towards B
    m = model(*pads, t1, via, t2, other)
    clr = cn.Clearance(m, lambda a, b, layer: 0.2)
    p = plan(m, clearance=clr)
    assert t1.uuid not in p.mods
    assert p.skipped.get("recentre: clearance") == 1
    assert t1.uuid in plan(m).mods  # without the check it would move


def test_redundant_parallel_route_is_pruned_only_on_request():
    pads = [P("S", "R1.1#0", 0, 0), P("S", "R2.1#0", 10, 0)]
    r1 = T("S", (0, 0), (10, 0))
    r2 = [T("S", (0, 0), (0, 2)), T("S", (0, 2), (10, 2)), T("S", (10, 2), (10, 0))]
    m = model(*pads, r1, *r2)
    assert not plan(m).dels
    p = plan(m, categories=["redundant"])
    assert len(p.dels) == 3 or set(p.dels) == {r1.uuid}


def test_near_zero_segment_removed_and_neighbour_joined():
    pads = [P("A", "R1.1#0", 0, 0), P("A", "R2.1#0", 10, 0)]
    a = T("A", (0, 0), (5.0, 0))
    z = T("A", (5.0, 0), (5.005, 0))
    b = T("A", (5.005, 0), (10, 0))
    m = model(*pads, a, z, b)
    p = plan(m)
    assert p.dels.get(z.uuid) == "nearZero"
    assert p.mods[b.uuid][0] == pytest.approx((5.0, 0.0))
    assert not p.rejected


def test_handlers_validate_and_dry_run_never_raises():
    cmds = cn.CopperNormalizeCommands(lambda: None)
    assert cmds.audit_copper_geometry({})["success"] is False
    assert cmds.normalize_copper({"dryRun": True})["success"] is False

    class _B:
        pass

    cmds = cn.CopperNormalizeCommands(lambda: _B())
    out = cmds.normalize_copper({"dryRun": True})  # read_board fails on the fake board
    assert out["success"] is False and out["dryRun"] is True and out["_skipAutoSave"] is True
    bad = cmds.normalize_copper({"dryRun": True, "categories": ["nope"]})
    assert bad["success"] is False and bad["dryRun"] is True
    assert cmds.audit_copper_geometry({"nets": "A"})["success"] is False
