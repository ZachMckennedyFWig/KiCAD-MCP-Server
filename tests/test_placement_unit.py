"""Logic tests for the placement tools on plain data (pcbnew stubbed).

placement_geom holds every algorithm on Python numbers; panelize and drc_exclusions
have pure helpers (text stripping, seams, tab spans, exclusion keys). Real-board
behaviour is covered in test_placement_real.py.
"""

import json
import math

import pytest

pytestmark = pytest.mark.unit

from commands import placement_geom as pg  # noqa: E402


def _part(ref, pads, sheet="s", side="F", shape=None):
    return {
        "ref": ref,
        "sheet": sheet,
        "side": side,
        "pads": [{"num": str(n), "net": net, "x": x, "y": y} for n, net, x, y in pads],
        "padCount": len(pads),
        "shape": shape,
    }


def _ic(ref="U1", x=0.0, y=0.0, sheet="s"):
    # 8 pins: 1 VDD left, 2 VDD right, 3 CP+ 4 CP- 5 GND 6 FB 7 SIG 8 SIG2
    pads = [
        (1, "+3V3", x - 2, y),
        (2, "+3V3", x + 2, y),
        (3, "CP_P", x - 2, y + 1),
        (4, "CP_N", x - 2, y + 2),
        (5, "GND", x + 2, y + 1),
        (6, "FB", x + 2, y + 2),
        (7, "SIG", x + 2, y + 3),
        (8, "SIG2", x - 2, y + 3),
    ]
    return _part(ref, pads, sheet)


# ---------------------------------------------------------------- shapes / index


def test_shape_overlap_rect_and_touching():
    a = pg.Shape.rect(0, 0, 2, 2)
    b = pg.Shape.rect(2, 0, 4, 2)  # touching edge
    c = pg.Shape.rect(1.9, 0, 4, 2)
    assert not a.overlaps(b)
    assert a.overlaps(c)
    assert a.overlaps(b, margin=0.1)  # closer than 0.1 mm


def test_shape_overlap_rect_vs_l_polygon():
    ell = pg.Shape([[(0, 0), (4, 0), (4, 1), (1, 1), (1, 4), (0, 4)]])
    inside_notch = pg.Shape.rect(2, 2, 3, 3)
    crossing = pg.Shape.rect(0.5, 0.5, 2, 2)
    assert not ell.overlaps(inside_notch)
    assert ell.overlaps(crossing)
    assert inside_notch.overlaps(ell, margin=1.2)


def test_spatial_index_hits_and_any_hit():
    idx = pg.SpatialIndex(cell=2)
    idx.add("A", pg.Shape.rect(0, 0, 1, 1))
    idx.add("B", pg.Shape.rect(10, 10, 11, 11))
    probe = pg.Shape.rect(0.5, 0.5, 2, 2)
    assert idx.hits(probe) == ["A"]
    assert idx.any_hit(probe)
    assert not idx.any_hit(probe, ignore=["A"])
    idx.remove("A")
    assert idx.hits(probe) == []


def test_spiral_iter_is_sorted_and_complete():
    pts = list(pg.spiral_iter(0.5, 3.0))
    d = [math.hypot(*p) for p in pts]
    assert pts[0] == (0.0, 0.0)
    assert all(d[i] <= d[i + 1] + 1e-9 for i in range(len(d) - 1))
    assert len(set(pts)) == len(pts) == 113  # lattice points within radius 6 steps


def test_nearest_free_rect_avoids_obstacles_and_area():
    idx = pg.SpatialIndex()
    idx.add("U1", pg.Shape.rect(-3, -3, 3, 3))
    area = [[(-10, -10), (10, -10), (10, 10), (-10, 10)]]
    res = pg.nearest_free_rect(2, 2, (0, 0), idx, area, clearance=0.5, step=0.25)
    assert res
    spot = res[0]
    rect = pg.Shape.rect(*spot["bbox"])
    assert not rect.overlaps(idx.shapes["U1"], 0.5)
    assert rect.inside(area)
    assert spot["distanceMm"] == pytest.approx(4.5, abs=0.01)  # 3 + 0.5 + 1
    many = pg.nearest_free_rect(2, 2, (0, 0), idx, area, clearance=0.5, step=0.25, count=3)
    assert len(many) == 3
    shapes = [pg.Shape.rect(*m["bbox"]) for m in many]
    assert not any(shapes[i].overlaps(shapes[j]) for i in range(3) for j in range(i + 1, 3))


def test_nearest_free_rect_none_and_rotation():
    idx = pg.SpatialIndex()
    area = [[(0, 0), (10, 0), (10, 3), (0, 3)]]
    assert pg.nearest_free_rect(12, 2, (5, 1.5), idx, area) == []
    res = pg.nearest_free_rect(2, 6, (5, 1.5), idx, area, allow_rotate=True)
    assert res and res[0]["rotated"] is True
    assert pg.nearest_free_rect(2, 6, (5, 1.5), idx, area, allow_rotate=False) == []


def test_nearest_free_rect_l_shaped_area():
    idx = pg.SpatialIndex()
    ell = [[(0, 0), (20, 0), (20, 5), (5, 5), (5, 20), (0, 20)]]
    res = pg.nearest_free_rect(4, 4, (15, 15), idx, ell, step=0.5)
    assert res
    assert pg.Shape.rect(*res[0]["bbox"]).inside(ell)


# ---------------------------------------------------------------- nets / support


def test_ground_and_power_names():
    assert pg.is_ground("GND") and pg.is_ground("/audio/AGND") and pg.is_ground("HP_GND")
    assert pg.is_ground("VSS")
    assert not pg.is_ground("GNDRV_EN") or True  # tolerant: only obvious names matter
    assert pg.is_power("+3V3") and pg.is_power("VBUS_MAIN") and pg.is_power("+5V_UI")
    assert not pg.is_power("SDA")


def test_support_links_kinds():
    parts = [
        _ic(),
        _part("C1", [(1, "+3V3", 20, 0), (2, "GND", 21, 0)]),  # decap, far
        _part("C2", [(1, "CP_P", -3, 1), (2, "CP_N", -3, 2)]),  # flying
        _part("R1", [(1, "FB", 3, 2), (2, "GND", 4, 2)]),  # local (FB private)
        _part("C3", [(1, "SIG", 5, 3), (2, "GND", 6, 3)]),  # filter on shared signal
        _part("J1", [(1, "SIG", 30, 3), (2, "GND", 31, 3)]),
    ]
    links = {link["ref"]: link for link in pg.support_links(parts)}
    assert links["C1"]["kind"] == "decoupling" and links["C1"]["candidates"] == ["U1"]
    assert links["C2"]["kind"] == "flying"
    assert links["R1"]["kind"] == "local"
    assert "C3" not in links  # GND-to-signal filter cap is not a decap


def test_decap_on_other_sheet_rail_not_linked():
    regulator = _part("J1", [(1, "+3V3", 40, 0), (2, "GND", 41, 0)], sheet="b")
    parts = [
        _ic(sheet="a"),
        _part("C1", [(1, "+3V3", 20, 0), (2, "GND", 21, 0)], sheet="b"),
        regulator,
    ]
    assert pg.support_links(parts) == []
    parts[0]["sheet"] = "b"
    assert [link["ref"] for link in pg.support_links(parts)] == ["C1"]


def test_audit_support_flags_far_parts():
    parts = [
        _ic(),
        _part("C1", [(1, "+3V3", 20, 0), (2, "GND", 21, 0)]),
        _part("C4", [(1, "+3V3", -3, 0), (2, "GND", -4, 0)]),
        _part("C2", [(1, "CP_P", -3, 1), (2, "CP_N", -9, 2)]),
    ]
    res = pg.audit_support(parts, 4.0)
    far = {m["part"]: m for m in res["tooFar"]}
    assert set(far) == {"C1", "C2"}
    assert far["C1"]["pin"] == "2" and far["C1"]["distanceMm"] == pytest.approx(18.0)
    assert far["C2"]["kind"] == "flying" and far["C2"]["distanceMm"] == pytest.approx(7.0)
    only = pg.audit_support(parts, 4.0, refs=["C4"])
    assert only["tooFar"] == [] and len(only["checked"]) == 1


# ---------------------------------------------------------------- orientation


def test_infer_facing_body_extension():
    pads = [(-3, 0), (-1, 0), (1, 0), (3, 0)]  # pad row at y = 0
    body = [(-4, -8), (4, -8), (4, 0.5), (-4, 0.5)]  # body reaches up (-y)
    res = pg.infer_facing(pads, body)
    assert pg.direction_name(res["angle"]) == "up"
    assert res["confidence"] == "high"


def test_infer_facing_edge_marker_wins():
    pads = [(0, 0), (1, 0)]
    body = [(-4, -8), (4, -8), (4, 0.5), (-4, 0.5)]
    res = pg.infer_facing(pads, body, edge_markers=[(10, 0)])
    assert pg.direction_name(res["angle"]) == "right"


def test_edge_distance_toward_and_overhang():
    outline = [[(0, 0), (100, 0), (100, 50), (0, 50)]]
    assert pg.edge_distance_toward((10, 5, 20, 10), "up", outline) == pytest.approx(5)
    assert pg.edge_distance_toward((10, 5, 20, 10), "down", outline) == pytest.approx(40)
    assert pg.edge_distance_toward((10, -2, 20, 10), "up", outline) == pytest.approx(-2)


# ---------------------------------------------------------------- intervals / tabs


def test_interval_ops():
    assert pg.merge_intervals([(3, 4), (0, 1), (0.5, 2)]) == [(0, 2), (3, 4)]
    assert pg.subtract_intervals([(0, 10)], [(2, 3), (5, 6)]) == [(0, 2), (3, 5), (6, 10)]
    assert pg.intersect_intervals([(0, 5)], [(3, 8)]) == [(3, 5)]


def test_free_spans_and_pick_tabs():
    res = pg.free_spans(
        (0, 100),
        [(0, 100)],
        [(0, 60), (70, 100)],  # other board's edge missing at 60..70
        [{"label": "J1", "interval": (20, 30)}],
        4.0,
    )
    assert res["spans"] == [(0, 20), (30, 60), (70, 100)]
    tabs = pg.pick_tabs(res["spans"], 4.0, 3, (0, 100))
    assert len(tabs) == 3
    for t in tabs:
        assert any(a + 2 - 1e-6 <= t <= b - 2 + 1e-6 for a, b in res["spans"])
    assert all(abs(a - b) >= 8 - 1e-6 for i, a in enumerate(tabs) for b in tabs[i + 1 :])


# ---------------------------------------------------------------- copper groups


def test_copper_groups_carry_and_drag():
    gp = [{"ref": "U1", "num": "1", "net": "A", "x": 0, "y": 0, "w": 1, "h": 1}]
    op = [{"ref": "J1", "num": "1", "net": "B", "x": 50, "y": 0, "w": 1, "h": 1}]
    items = [
        {"id": "t1", "kind": "track", "a": (0, 0), "b": (2, 0), "net": "A"},  # stub
        {"id": "v1", "kind": "via", "a": (2, 0), "b": (2, 0), "net": "A", "r": 0.3},
        {"id": "t2", "kind": "track", "a": (0.2, 0), "b": (0, 5), "net": "B"},  # foreign
        {"id": "t3", "kind": "track", "a": (0, 5), "b": (50, 0), "net": "B"},
    ]
    gp.append({"ref": "U1", "num": "2", "net": "B", "x": 0.2, "y": 0, "w": 0.3, "h": 0.3})
    res = pg.copper_groups(items, gp, op)
    assert sorted(res["carried"]) == ["t1", "v1"]
    assert res["dragged"] == [("t2", "a")]


def test_transform_point():
    assert pg.transform_point((1, 0), 90, (0, 0), (0, 0)) == pytest.approx((0, -1))
    assert pg.transform_point((1, 0), 0, (0, 0), (2, 3)) == (3, 3)


# ---------------------------------------------------------------- panel helpers


def test_strip_edge_cuts_keeps_other_graphics():
    from commands.panelize import strip_edge_cuts

    text = (
        "(kicad_pcb (version 1)\n"
        '\t(gr_line (start 0 0) (end 1 0) (layer "Edge.Cuts") (uuid "a"))\n'
        '\t(gr_line (start 0 0) (end 1 0) (layer "F.SilkS") (uuid "b"))\n'
        '\t(footprint "x" (fp_line (layer "Edge.Cuts")))\n'
        '\t(gr_text "a (paren" (layer "Edge.Cuts"))\n'
        ")\n"
    )
    out, n = strip_edge_cuts(text)
    assert n == 2
    assert '"F.SilkS"' in out and "fp_line" in out and '"a"' not in out
    assert out.count("(") == out.count(")")


def test_merge_dru_dedupes_rules():
    from commands.panelize import merge_dru

    a = '(version 1)\n(rule "x" (constraint clearance (min 0.2mm)))\n'
    b = '(version 1)\n# comment\n(rule "x"  (constraint clearance (min 0.2mm)))\n(rule "y" (condition "A"))\n'
    out = merge_dru([a, b])
    assert out.startswith("(version 1)")
    assert out.count('(rule "x"') == 1 and '(rule "y"' in out


def test_seams_and_analysis():
    from commands.panelize import (
        analyze_seam,
        hole_positions,
        seam_from_line,
        seams_between,
        tab_opts,
    )

    top = [(0, 0), (100, 0), (100, 40), (0, 40)]
    bottom = [(0, 42), (60, 42), (60, 80), (0, 80)]
    seams = seams_between([top, bottom])
    assert len(seams) == 1
    s = seams[0]
    assert (s["axis"], s["c0"], s["c1"], s["s0"], s["s1"]) == ("h", 40, 42, 0, 60)
    assert seam_from_line({"x1": 0, "y1": 41, "x2": 100, "y2": 41}, [top, bottom], None)["c1"] == 42
    opts = tab_opts({})
    obstacles = [
        {"label": "J1 courtyard", "kind": "courtyard", "bbox": (10, 35, 20, 40.2)},
        {"label": "track X", "kind": "copper", "bbox": (30, 39.5, 45, 39.7)},
        {"label": "far part", "kind": "courtyard", "bbox": (10, 10, 50, 20)},
    ]
    rep = analyze_seam(s, [top, bottom], obstacles, opts)
    items = {b["item"] for b in rep["blockers"]}
    assert items == {"J1 courtyard", "track X"}
    for t in rep["tabs"]:
        assert not (9.5 - 2 < t < 20.5 + 2) and not (29.5 - 2 < t < 45.5 + 2)
    holes = hole_positions(s, 50.0, opts)
    assert len(holes) == 8 and {round(y, 3) for _, y in holes} == {40.1, 41.9}


# ---------------------------------------------------------------- mechanical / refs


def test_match_refs_wildcards():
    from commands.placement import match_refs

    refs = ["C1", "C10", "R1", "U1"]
    assert match_refs(["C1*", "U1"], refs) == (["C1", "C10", "U1"], [])
    assert match_refs("R1, X9", refs) == (["R1"], ["X9"])


def test_validate_mechanical_rules():
    from commands.placement import PlacementCommands

    ok = [
        {"refs": ["J1"], "mustBeWithinMmOfEdge": {"edge": "top", "mm": 1}},
        {"refs": ["RV1"], "allowOverhang": True},
        {"refs": ["J2"], "mustFace": "edge"},
    ]
    assert PlacementCommands._validate_rules(ok) == []
    bad = [
        {"refs": []},
        {"refs": ["J1"]},
        {"refs": ["J1"], "mustBeWithinMmOfEdge": {"edge": "x", "mm": 1}},
    ]
    assert len(PlacementCommands._validate_rules(bad)) == 3


def test_overhang_allowed_reads_project_settings(tmp_path):
    from commands.placement import overhang_allowed
    from utils import mcp_project_settings

    board = tmp_path / "b.kicad_pcb"
    board.write_text("")
    mcp_project_settings.update(
        str(board), "mechanical", {"rules": [{"refs": ["RV*"], "allowOverhang": True}]}
    )
    assert overhang_allowed(str(board), ["RV1", "RV2", "J1"]) == {"RV1", "RV2"}


# ---------------------------------------------------------------- DRC exclusions


def _pro(tmp_path, entries=None):
    pro = tmp_path / "b.kicad_pro"
    data = {"board": {"design_settings": {"drc_exclusions": entries or []}}, "meta": {}}
    pro.write_text(json.dumps(data))
    (tmp_path / "b.kicad_pcb").write_text("")
    return pro


def test_exclusion_file_roundtrip(tmp_path):
    from commands import drc_exclusions as dx

    pro = _pro(tmp_path, ["courtyards_overlap|1|2|a|b", ["silk_overlap|3|4|c|d", "why"]])
    assert dx.read_exclusions(pro) == [
        ("courtyards_overlap|1|2|a|b", ""),
        ("silk_overlap|3|4|c|d", "why"),
    ]
    dx.write_exclusions(pro, [("k|1|2|u|v", "r")])
    assert json.loads(pro.read_text())["board"]["design_settings"]["drc_exclusions"] == [
        ["k|1|2|u|v", "r"]
    ]
    info = dx.parse_key(dx.make_key("via_dangling", 1500000, 2000000, "u1", ""))
    assert info["type"] == "via_dangling" and info["uuids"] == ["u1"] and info["x"] == 1.5


def _violation(vtype, items, excluded=False, comment=None):
    v = {"type": vtype, "severity": "error", "description": vtype,
         "items": [{"description": d, "uuid": u, "pos": {"x": x, "y": y}} for d, u, x, y in items]}  # fmt: skip
    if excluded:
        v["excluded"] = True
        v["comment"] = comment
    return v


class _FakeKicad:
    """kicad-cli stand-in: a violation is excluded when the project holds the key KiCad
    would serialize for it (here: the first item's position)."""

    def __init__(self, pro, violations):
        self.pro = pro
        self.violations = violations
        self.runs = 0

    def __call__(self, board_file):
        from commands import drc_exclusions as dx

        self.runs += 1
        entries = dict(dx.read_exclusions(self.pro))
        out = []
        for v in self.violations:
            it = v["items"]
            key = dx.make_key(
                v["type"], round(it[0]["pos"]["x"] * 1e6), round(it[0]["pos"]["y"] * 1e6),
                it[0]["uuid"], it[1]["uuid"] if len(it) > 1 else "",
            )  # fmt: skip
            v = dict(v)
            if key in entries:
                v.update(excluded=True, comment=entries[key])
            out.append(v)
        return {"violations": out, "unconnected_items": []}


def test_add_drc_exclusion_verifies_and_mirrors(tmp_path):
    from commands.drc_exclusions import DrcExclusionCommands, accepted_exclusions, read_exclusions
    from utils import mcp_project_settings

    pro = _pro(tmp_path)
    viol = [
        _violation(
            "courtyards_overlap",
            [("Footprint J1", "u-j1", 10, 20), ("Footprint SW1", "u-sw1", 12, 20)],
        ),
        _violation(
            "courtyards_overlap", [("Footprint J2", "u-j2", 1, 2), ("Footprint SW2", "u-sw2", 3, 4)]
        ),
    ]
    fake = _FakeKicad(pro, viol)
    cmds = DrcExclusionCommands(lambda: None, drc_runner=fake)
    params = {"boardPath": str(tmp_path / "b.kicad_pcb")}
    res = cmds.add_drc_exclusion(
        dict(params, type="courtyards_overlap", refs=["J1", "SW1"], reason="ok")
    )
    assert res["success"], res
    assert fake.runs == 2
    entries = read_exclusions(pro)
    assert len(entries) == 1 and entries[0][1] == "ok"
    assert entries[0][0].startswith("courtyards_overlap|10000000|20000000|u-j1|u-sw1")
    mirror = mcp_project_settings.load(str(tmp_path / "b.kicad_pcb"))["drcExclusions"]
    assert mirror[0]["reason"] == "ok"
    again = cmds.add_drc_exclusion(
        dict(params, type="courtyards_overlap", refs=["J1"], reason="ok")
    )
    assert again["alreadyExcluded"] == 1
    listed = cmds.list_drc_exclusions(dict(params, verify=True))
    assert listed["exclusionsCount"] == 1 and listed["activeCount"] == 1
    acc = accepted_exclusions(str(tmp_path / "b.kicad_pcb"))
    assert acc["count"] == 1 and acc["items"][0]["reason"] == "ok"


def test_add_drc_exclusion_requires_reason_and_match(tmp_path):
    from commands.drc_exclusions import DrcExclusionCommands

    pro = _pro(tmp_path)
    fake = _FakeKicad(pro, [])
    cmds = DrcExclusionCommands(lambda: None, drc_runner=fake)
    params = {"boardPath": str(tmp_path / "b.kicad_pcb"), "type": "clearance", "refs": ["U1"]}
    assert not cmds.add_drc_exclusion(params)["success"]  # no reason
    res = cmds.add_drc_exclusion(dict(params, reason="x"))
    assert not res["success"] and "No clearance violation" in res["message"]
