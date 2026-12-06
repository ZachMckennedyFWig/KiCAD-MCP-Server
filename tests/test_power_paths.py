"""Current-path analysis behind check_current / add_parallel_vias / power_corridors
(python/commands/power_paths.py; MCP_UPGRADE_SPEC 3.3, MCP_ISSUES #75). Pure shapely, no pcbnew."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytest.importorskip("shapely")

from shapely.geometry import box  # noqa: E402

from commands import power_paths as pp  # noqa: E402

LAYERS = ["F.Cu", "B.Cu"]


def _pad(ref, num, x, y, w=1.0, h=1.6, layers=("F.Cu",), pin_type=""):
    g = box(x - w / 2, y - h / 2, x + w / 2, y + h / 2)
    return pp.PadInfo(ref, num, {L: g for L in layers}, center=(x, y), pin_type=pin_type)


def _net(tracks=(), vias=(), pads=(), zones=None, name="+5V"):
    nc = pp.NetCopper(name, LAYERS)
    nc.tracks = [pp.TrackInfo(*t) for t in tracks]
    nc.vias = [
        pp.ViaInfo(x, y, d, dr, list(LAYERS), f"v{i}") for i, (x, y, d, dr) in enumerate(vias)
    ]
    nc.pads = list(pads)
    nc.zones = zones or {}
    return nc


def _check(nc, amps, src="R1.1", dst="R2.1", **kw):
    opts = pp.CheckOptions(**kw)
    an = pp.PathAnalyzer(nc, opts.spread)
    return pp.check_path(an, {"net": nc.net, "from": [src], "to": [dst], "amps": amps}, opts)


# ------------------------------------------------------------------ IPC-2221 / vias


def test_ipc_width_matches_the_audit_table():
    # BC_Player_v2 audit: 3 A -> 1.37 mm, 1.5 A -> 0.53 mm, 4 A -> 2.03 mm (outer, 1 oz, 10 C)
    assert pp.ipc_width(3.0) == pytest.approx(1.37, abs=0.01)
    assert pp.ipc_width(1.5) == pytest.approx(0.53, abs=0.01)
    assert pp.ipc_width(4.0) == pytest.approx(2.03, abs=0.01)
    # inner layers need more (half the k, and 0.5 oz)
    assert pp.ipc_width(1.5, oz=0.5, inner=True) > 2 * pp.ipc_width(1.5)
    assert pp.ipc_amps(pp.ipc_width(2.0)) == pytest.approx(2.0, rel=1e-6)


def test_via_amps_by_drill():
    assert pp.via_amps(0.4) == 1.5
    assert pp.via_amps(0.3) == 1.0
    assert pp.via_amps(0.25) == 0.8
    assert pp.via_amps(0.2) == 0.6
    assert pp.via_amps(0.15) == 0.4


# ------------------------------------------------------------------ path specs


def test_normalize_path_accepts_strings_lists_and_refs():
    p = pp.normalize_path({"net": "VBUS", "from": "J1.A4, J1.B4", "to": ["U1"], "amps": 3})
    assert p == {"net": "VBUS", "from": ["J1.A4", "J1.B4"], "to": ["U1"], "amps": 3.0}
    assert pp.normalize_path({"from": "R1.1", "to": "R2.1"}, default_amps=1.0)["net"] is None
    with pytest.raises(pp.PathSpecError):
        pp.normalize_path({"from": "R1.1", "to": "R2.1"})
    with pytest.raises(pp.PathSpecError):
        pp.normalize_path({"from": "R1.1", "to": "R2.1", "amps": -1})


def test_load_power_paths_yaml_subset_without_pyyaml(tmp_path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_yaml(name, *a, **kw):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_yaml)
    f = tmp_path / "power_paths.yaml"
    f.write_text(
        "defaults:\n  deltaT: 20\npaths:\n"
        "  - net: VBUS_MAIN\n    from: [J101.A4, J101.B4]\n    to: U101.1\n    amps: 3.25\n"
        "  - net: +5V\n    from: U103.6\n    to: U106\n    amps: 1.5\n",
        encoding="utf-8",
    )
    data = pp.load_power_paths(str(f))
    assert data["defaults"]["deltaT"] == 20
    assert [p["net"] for p in data["paths"]] == ["VBUS_MAIN", "+5V"]
    assert data["paths"][0]["from"] == ["J101.A4", "J101.B4"]
    assert pp.find_power_paths_file(str(tmp_path)) == str(f)


def test_load_power_paths_json_list(tmp_path):
    f = tmp_path / "power_paths.json"
    f.write_text('[{"net": "SYS", "from": "L1.2", "to": "U2.1", "amps": 2}]', encoding="utf-8")
    assert pp.load_power_paths(str(f))["paths"][0]["amps"] == 2


# ------------------------------------------------------------------ bottleneck


def test_narrow_track_is_flagged_with_its_location():
    nc = _net(
        tracks=[("F.Cu", (0, 0), (30, 0), 0.15)],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 0)],
    )
    row = _check(nc, 1.5)
    assert row["status"] == "flagged" and row["flags"] == ["narrow"]
    assert row["bottleneckMm"] == pytest.approx(0.15, abs=0.01)
    at = row["bottleneckAt"]
    assert at["layer"] == "F.Cu" and 1.0 < at["x"] < 29.0 and abs(at["y"]) < 0.2
    assert row["needMm"]["outer"] == pytest.approx(0.53, abs=0.01)
    assert "needs 0.525 mm for 1.5 A" in pp.flag_hint(row)


def test_parallel_copper_adds_up():
    # two 0.3 mm tracks side by side do not make one 0.6 mm track, but a pour around them does
    pads = [_pad("R1", "1", 0, 0, h=4), _pad("R2", "1", 30, 0, h=4)]
    nc = _net(
        tracks=[("F.Cu", (0, 0), (30, 0), 0.3)],
        pads=pads,
        zones={"F.Cu": [box(0, -1.0, 30, 1.0)]},
    )
    row = _check(nc, 1.5)
    assert row["status"] == "ok"
    assert row["bottleneckMm"] >= 1.9


def test_track_crossing_a_pad_without_ending_on_it_is_connected():
    """MCP_ISSUES #75: CHG_PMID U101.23 -> C103.1 read NO PATH although DRC said connected."""
    nc = _net(
        tracks=[("F.Cu", (0, 0), (34, 0), 0.8)],  # passes over R2.1 at x=30, ends beyond it
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 0)],
    )
    row = _check(nc, 0.5)
    assert "noPath" not in row["flags"]
    assert row["status"] == "ok"


def test_unconnected_path_reports_no_path():
    nc = _net(
        tracks=[("F.Cu", (0, 0), (12, 0), 0.8)],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 0)],
    )
    row = _check(nc, 0.5)
    assert row["flags"] == ["noPath"]


def test_unknown_pad_is_reported():
    nc = _net(tracks=[("F.Cu", (0, 0), (30, 0), 0.8)], pads=[_pad("R1", "1", 0, 0)])
    row = _check(nc, 0.5)
    assert row["flags"] == ["badPads"] and "R2.1" in row["reason"]


def test_ref_alone_means_all_its_pads_on_the_net():
    nc = _net(
        tracks=[("F.Cu", (0, 0), (30, 0), 0.8)],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 0)],
    )
    assert _check(nc, 0.5, src="R1", dst="R2")["status"] == "ok"


# ------------------------------------------------------------------ vias


def _via_net(vias_a, vias_b):
    """F.Cu R1 -> vias_a -> B.Cu -> vias_b -> F.Cu R2, 1.5 mm wide everywhere."""
    return _net(
        tracks=[
            ("F.Cu", (0, 0), (10, 0), 1.5),
            ("B.Cu", (10, 0), (20, 0), 1.5),
            ("F.Cu", (20, 0), (30, 0), 1.5),
        ],
        vias=[(10, y, 0.6, 0.3) for y in vias_a] + [(20, y, 0.6, 0.3) for y in vias_b],
        pads=[_pad("R1", "1", 0, 0, h=2), _pad("R2", "1", 30, 0, h=2)],
    )


def test_single_via_layer_change_is_flagged():
    row = _check(_via_net([0.0], [0.0]), 2.0)
    assert row["flags"] == ["via"]
    assert row["viaCapacityA"] == pytest.approx(1.0)
    assert [c["text"] for c in row["layerChanges"]] == ["1x = 1.0 A", "1x = 1.0 A"]
    assert [c["layers"] for c in row["layerChanges"]] == ["F.Cu>B.Cu", "B.Cu>F.Cu"]


def test_via_groups_sum_their_vias():
    row = _check(_via_net([0.0, 0.5], [0.0, -0.5]), 2.0)
    assert row["status"] == "ok"
    assert row["viaCapacityA"] == pytest.approx(2.0)
    assert row["layerChanges"][0]["text"] == "2x = 2.0 A"


def test_no_layer_change_needs_no_via_capacity():
    nc = _net(
        tracks=[("F.Cu", (0, 0), (30, 0), 1.5)],
        pads=[_pad("R1", "1", 0, 0, h=2), _pad("R2", "1", 30, 0, h=2)],
    )
    row = _check(nc, 2.0)
    assert "viaCapacityA" not in row and row["status"] == "ok"


def test_max_flow_counts_parallel_routes():
    adj = {"a": {"b": 1.0, "c": 1.0}, "b": {"a": 1.0, "d": 1.0}, "c": {"a": 1.0, "d": 1.0}}
    adj["d"] = {"b": 1.0, "c": 1.0}
    assert pp._max_flow(adj, {"a"}, {"d"}) == pytest.approx(2.0)
    assert pp._widest_path(adj, {"a"}, {"d"})[0] == "a"


# ------------------------------------------------------------------ corridors


def test_corridor_polygons_buffer_the_centrelines():
    nc = _net(tracks=[("F.Cu", (0, 0), (10, 0), 0.2), ("F.Cu", (10, 0), (10, 10), 0.2)])
    polys = pp.corridor_polygons(nc, "F.Cu", 1.0)
    assert len(polys) == 1
    assert polys[0].area == pytest.approx(20 * 1.0 + 3.14159 * 0.25, rel=0.03)
    assert pp.corridor_polygons(nc, "B.Cu", 1.0) == []


# ------------------------------------------------------------------ path_copper (#97)


def _spec(src="R1.1", dst="R2.1"):
    return [{"net": "+5V", "from": [src], "to": [dst], "amps": 1.0}]


def test_path_copper_prunes_a_sense_branch_at_a_junction():
    # trunk R1 (0,0) -> (10,0) -> R2 (20,0); branch (10,0) -> R5 (10,8)
    nc = _net(
        tracks=[
            ("F.Cu", (0, 0), (10, 0), 0.5),
            ("F.Cu", (10, 0), (20, 0), 0.5),
            ("F.Cu", (10, 0), (10, 8), 0.2),
        ],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 20, 0), _pad("R5", "1", 10, 8)],
    )
    res = pp.path_copper(nc, _spec())
    assert res["found"] and res["tracks"] == {0, 1}


def test_path_copper_t_junction_splits_the_trunk():
    # one trunk segment; the branch ends on its middle (a T), then to R5
    nc = _net(
        tracks=[("F.Cu", (0, 0), (20, 0), 0.5), ("F.Cu", (10, 0.1), (10, 8), 0.2)],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 20, 0), _pad("R5", "1", 10, 8)],
    )
    res = pp.path_copper(nc, _spec())
    assert res["tracks"] == {0}
    # the branch is the path when R5 is the sink
    res5 = pp.path_copper(nc, _spec(dst="R5.1"))
    assert res5["tracks"] == {0, 1}


def test_path_copper_follows_vias_and_drops_a_dead_via_stub():
    nc = _net(
        tracks=[
            ("F.Cu", (0, 0), (10, 0), 0.5),
            ("B.Cu", (10, 0), (20, 0), 0.5),
            ("F.Cu", (20, 0), (30, 0), 0.5),
            ("B.Cu", (10, 0), (10, -6), 0.2),  # stub to a stray via
        ],
        vias=[(10, 0, 0.6, 0.3), (20, 0, 0.6, 0.3), (10, -6, 0.6, 0.3)],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 0)],
    )
    res = pp.path_copper(nc, _spec())
    assert res["tracks"] == {0, 1, 2} and res["vias"] == {0, 1}


def test_path_copper_keeps_parallel_routes_and_reports_missing_pads():
    nc = _net(
        tracks=[
            ("F.Cu", (0, 0), (20, 0), 0.5),
            ("F.Cu", (0, 0), (10, 5), 0.5),
            ("F.Cu", (10, 5), (20, 0), 0.5),
        ],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 20, 0)],
    )
    res = pp.path_copper(nc, _spec())
    assert res["tracks"] == {0, 1, 2}
    miss = pp.path_copper(nc, _spec(dst="R9.1"))
    assert not miss["found"] and miss["missing"] == ["R9.1"]
    # not joined: no path
    gap = _net(
        tracks=[("F.Cu", (0, 0), (8, 0), 0.5), ("F.Cu", (12, 0), (20, 0), 0.5)],
        pads=[_pad("R1", "1", 0, 0), _pad("R2", "1", 20, 0)],
    )
    assert not pp.path_copper(gap, _spec())["found"]
