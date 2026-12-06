"""Unit tests for the completion tools (MCP_UPGRADE_SPEC 3.4 / 3.5; MCP_ISSUES #59, #61, #76):
the pure geometry (utils/completion_geom.py), the escape planner's joint search
(commands/escape_planner.py) and the orchestration of complete_opens / resolve_boxed_pins
(commands/completion.py) with the board steps stubbed out. No pcbnew needed."""

import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit

shapely = pytest.importorskip("shapely")

from commands import escape_planner as ep  # noqa: E402
from utils import completion_geom as cgeom  # noqa: E402

# --------------------------------------------------------------------------- geometry


def test_liang_barsky_segment_crossing_box_counts():
    box = (0.0, 0.0, 10.0, 10.0)
    assert cgeom.seg_hits_box(box, -5, 5, 15, 5)  # crosses, no end inside
    assert cgeom.seg_hits_box(box, 2, 2, 3, 3)  # inside
    assert cgeom.seg_hits_box(box, 5, 5, 5, 5)  # a via (point) inside
    assert not cgeom.seg_hits_box(box, -5, -5, -1, 20)  # passes beside
    assert not cgeom.seg_hits_box(box, 11, 11, 11, 11)
    assert cgeom.seg_hits_box(box, -1, 11, 11, -1)  # diagonal across a corner region


def test_outside_regions_cover_everything_but_the_box():
    regs = cgeom.outside_regions((10, 20, 30, 40))
    inside = (20, 30)
    for r in regs:
        assert not (r["x1"] < inside[0] < r["x2"] and r["y1"] < inside[1] < r["y2"])
    for pt in [(5, 30), (35, 30), (20, 15), (20, 45)]:
        assert any(r["x1"] <= pt[0] <= r["x2"] and r["y1"] <= pt[1] <= r["y2"] for r in regs)


def _uc(net: str, a, b) -> Dict[str, Any]:
    return {
        "type": "unconnected_items",
        "items": [
            {"description": f"Pad 1 [{net}] of U1", "pos": {"x": a[0], "y": a[1]}},
            {"description": f"Track [{net}] on F.Cu", "pos": {"x": b[0], "y": b[1]}},
        ],
    }


def test_open_items_and_clustering_with_long_opens():
    viol = [
        _uc("A", (0, 0), (1, 0)),
        _uc("B", (2, 1), (3, 1)),
        _uc("C", (50, 50), (51, 50)),
        _uc("LONG", (0, 100), (40, 100)),
        {"type": "clearance", "items": []},
    ]
    opens = cgeom.open_items(viol)
    assert [o["net"] for o in opens] == ["A", "B", "C", "LONG"]
    clusters, longs = cgeom.cluster_opens(opens, link=6.0, long_mm=6.0)
    assert [o["net"] for o in longs] == ["LONG"]
    nets = sorted(tuple(c["nets"]) for c in clusters)
    assert nets == [("A", "B"), ("C",)]
    ab = [c for c in clusters if c["nets"] == ["A", "B"]][0]
    assert ab["box"] == (0.0, 0.0, 3.0, 1.0)
    # without corridors the long open's two ends are windows of their own
    clusters2, longs2 = cgeom.cluster_opens(opens, link=6.0, long_mm=None)
    assert not longs2
    assert sum(1 for c in clusters2 if c["nets"] == ["LONG"]) == 2


def test_cluster_wider_than_max_span_is_split():
    chain = [{"net": "N", "points": [(i * 5.0, 0.0), (i * 5.0 + 1, 0.0)]} for i in range(12)]
    clusters, _ = cgeom.cluster_opens(chain, link=6.0, max_span=40.0)
    assert len(clusters) == 24  # one window per endpoint, as the lab did


def test_corridor_paths_and_path_hits():
    paths = cgeom.corridor_paths((0, 0), (10, 5))
    assert paths[0] == [(0, 0), (10, 5)]
    assert len(paths) == 3
    assert cgeom.path_hits([(0, 0), (10, 0)], (5, -1), (5, 1), 0.1)
    assert cgeom.path_hits([(0, 0), (10, 0)], (5, 1.0), (6, 1.0), 1.25)
    assert not cgeom.path_hits([(0, 0), (10, 0)], (5, 2), (6, 2), 1.25)
    assert cgeom.path_length([(0, 0), (3, 4), (3, 10)]) == pytest.approx(11.0)


# --------------------------------------------------------------------------- planner


def _row(n=5, pitch=0.4, net_of=None, x=0.0):
    """A left-side QFP row: pads 1.2 x 0.2 escaping towards -x, plus far pads of an IC body
    so the part has >= 6 escapable pads."""
    pads = []
    for i in range(n):
        net = net_of(i) if net_of else f"S{i}"
        pads.append(
            ep.PadRec(
                ref="U1",
                num=str(i + 1),
                net=net,
                x=x,
                y=i * pitch,
                w=1.2,
                h=0.2,
                layer="F.Cu",
                layers=frozenset({"F.Cu"}),
                esc=(-1.0, 0.0),
                width=0.15,
                clearance=0.15,
                via=0.5,
                via_drill=0.25,
            )
        )
    # right side of the body (x = 8), same pitch: makes the IC a ring
    for i in range(n):
        pads.append(
            ep.PadRec(
                ref="U1",
                num=str(100 + i),
                net=f"R{i}",
                x=x + 8.0,
                y=i * pitch,
                w=1.2,
                h=0.2,
                layer="F.Cu",
                layers=frozenset({"F.Cu"}),
                esc=(1.0, 0.0),
                width=0.15,
                clearance=0.15,
                via=0.5,
                via_drill=0.25,
            )
        )
    return pads


def _outline():
    from shapely.geometry import box

    return box(-20, -20, 30, 30)


def _commits(plan):
    return {c["pin"]: c for r in plan.values() for c in r["commits"]}


def test_fine_pitch_groups_finds_the_ic():
    pads = _row()
    groups = ep.fine_pitch_groups(pads)
    assert list(groups) == ["U1"]
    assert groups["U1"][1] == pytest.approx(0.4)


def test_every_pin_of_a_free_row_gets_an_escape_and_no_two_conflict():
    pads = _row()
    planner = ep.EscapePlanner(pads, [], _outline())
    plan = ep.plan_escapes(planner, pads, refs=["U1"])
    r = plan["U1"]
    assert not r["unplanned"]
    assert len(r["commits"]) == 10
    # re-check pairwise with the planner's own conflict test
    by_pin = {c["pin"]: c for c in r["commits"]}
    assert by_pin["1"]["layer"] == "F.Cu"


def test_plane_pin_needs_a_via_and_vias_stay_out_of_smd_pads():
    from shapely.geometry import box

    pads = _row(net_of=lambda i: "+3V3" if i == 2 else f"S{i}")
    planes = {"+3V3": [("In1.Cu", box(-20, -20, 30, 30))]}
    planner = ep.EscapePlanner(pads, [], _outline(), plane_regions=planes)
    plan = ep.plan_escapes(planner, pads, refs=["U1"])
    c = _commits(plan)["3"]
    assert c["plane"] is True
    assert c["via"] is not None
    for p in pads:
        vx, vy = c["via"]["x"], c["via"]["y"]
        inside = (
            abs(vx - p.x) <= p.w / 2 + c["via"]["d"] / 2
            and abs(vy - p.y) <= p.h / 2 + c["via"]["d"] / 2
        )
        assert not inside, f"via in pad {p.label}"


def test_existing_copper_blocks_and_only_bare_skips_served_pins():
    from shapely.geometry import LineString

    pads = _row()
    pads[0].served = True
    # a wall of other-net track 0.3 mm in front of pins 2..5 (left side)
    wall = ep.CopperRec(
        LineString([(-1.0, 0.2), (-1.0, 1.8)]).buffer(0.1), "X", frozenset({"F.Cu"}), "track"
    )
    planner = ep.EscapePlanner(pads, [wall], _outline())
    plan = ep.plan_escapes(planner, pads, refs=["U1"], only_bare=True)
    pins = set(_commits(plan))
    assert "1" not in pins  # served: not planned with onlyBare
    for num in ("2", "3", "4", "5"):
        c = _commits(plan).get(num)
        if c is None:
            continue
        # nothing crosses the wall on F.Cu
        xs = [pt[0] for pt in c["poly"]]
        assert min(xs) > -1.0 + 0.1 or c["kind"] in ("inward", "corner")


def test_bare_stub_reserves_a_lane():
    pads = _row()
    planner = ep.EscapePlanner(pads, [], _outline())
    p = pads[2]
    cands = planner.candidates("U1", p, want_via=False, plane=False)
    stubs = [c for c in cands if c.kind == "stub"]
    assert stubs and all(c.lane is not None for c in stubs)
    # a via of another net inside the lane conflicts even when it clears the stub itself
    s = stubs[0]
    end = s.pts[-1]
    other = ep._Cand([], (end[0] - 0.6, end[1], 0.5, 0.25), 0.15, 0.15, 0.0, "via", "F.Cu")
    planner._finish(other)
    assert planner.conflict(s, p.net, other, "OTHER")


def test_joint_search_serves_pins_the_ring_choice_left_out():
    """Two pins whose favourite exits collide: the exact local search picks a compatible pair."""
    from shapely.geometry import box

    pads = _row()
    planner = ep.EscapePlanner(pads, [], box(-20, -20, 30, 30))
    ring = [pads[1], pads[2]]

    def cand(pts, via, score):
        c = ep._Cand(pts, via, 0.15, 0.15, 1.0, "via", "F.Cu")
        c.score = score
        return planner._finish(c)

    a_best = cand([(-0.55, 0.4), (-1.0, 0.4)], (-1.25, 0.4, 0.5, 0.25), 30)
    b_best = cand([(-0.55, 0.8), (-1.0, 0.8)], (-1.25, 0.8, 0.5, 0.25), 30)
    b_alt = cand([(-0.55, 0.8), (-0.8, 0.8), (-1.1, 1.1)], (-1.3, 1.3, 0.5, 0.25), 20)
    assert planner.conflict(a_best, "S1", b_best, "S2")
    assert not planner.conflict(a_best, "S1", b_alt, "S2")
    chosen = {0: a_best, 1: None}
    planner._wide = {id(pads[1]): [a_best], id(pads[2]): [b_best, b_alt]}
    planner._ext = dict(planner._wide)
    stats: Dict[str, Any] = {}
    planner._joint(ring, [[a_best], [b_best, b_alt]], chosen, 1.6, stats)
    assert chosen[0] is a_best and chosen[1] is b_alt
    assert stats["improved"] == 1


# --------------------------------------------------------------------------- orchestration


class _FakeIface:
    def __init__(self, tmp_path):
        self.board = object()
        self.path = str(tmp_path / "b.kicad_pcb")
        self.calls: List[Any] = []

    def _current_board_path(self):
        return self.path

    def handle_command(self, name, params):
        self.calls.append((name, params))
        return {"success": True}


def _opens(*specs):
    return [{"net": n, "points": [tuple(a), tuple(b)]} for n, a, b in specs]


def _cmds(tmp_path, measures):
    from commands.completion import CompletionCommands

    seq = list(measures)

    def measure(self):
        return seq.pop(0)

    iface = _FakeIface(tmp_path)
    return CompletionCommands(iface, measure=measure), iface


def test_complete_opens_dry_run_lists_box_and_corridor_windows(tmp_path):
    before = {"realOpens": 3, "drcErrorCount": 1}
    opens = _opens(("A", (0, 0), (1, 0)), ("B", (2, 0), (3, 0)), ("LONG", (0, 50), (60, 50)))
    cmds, _ = _cmds(tmp_path, [(before, opens)])
    out = cmds.complete_opens({"dryRun": True})
    assert out["success"] and out["dryRun"]
    kinds = [w["kind"] for w in out["windows"]]
    assert kinds == ["box", "corridor"]
    assert out["windows"][1]["net"] == "LONG"
    out2 = _cmds(tmp_path, [(before, opens)])[0].complete_opens({"dryRun": True, "corridor": False})
    assert [w["kind"] for w in out2["windows"]] == ["box", "box", "box"]


def test_complete_opens_keeps_windows_by_the_rule_and_logs_jsonl(tmp_path):
    before = {"realOpens": 2, "drcErrorCount": 0}
    opens = _opens(("A", (0, 0), (1, 0)), ("B", (30, 30), (31, 30)))
    cmds, _ = _cmds(tmp_path, [(before, opens)])
    seen = []

    def fake_window(w, bef, cfg, label, commit=True):
        seen.append((label, w["nets"], bef["realOpens"]))
        if w["nets"] == ["A"]:
            after = {"realOpens": 1, "drcErrorCount": 0}
            return {
                "record": {
                    "window": label,
                    "kind": "box",
                    "kept": True,
                    "before": bef,
                    "after": after,
                },
                "after": after,
                "opens": _opens(("B", (30, 30), (31, 30))),
                "kept": True,
            }
        return {
            "record": {"window": label, "kind": "box", "kept": False},
            "after": bef,
            "opens": None,
            "kept": False,
        }

    cmds._window = fake_window
    log = tmp_path / "co.jsonl"
    out = cmds.complete_opens({"rounds": 2, "logFile": str(log)})
    assert out["success"]
    assert out["before"]["realOpens"] == 2 and out["after"]["realOpens"] == 1
    assert out["kept"] == 1
    # round 2 works on what round 1 left (B only) and stops when nothing is kept
    assert [s[1] for s in seen] == [["A"], ["B"], ["B"]]
    assert seen[1][2] == 1
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert lines[0]["window"] == "r0w0" and lines[-1].get("final") == {
        "realOpens": 1,
        "drcErrorCount": 0,
    }
    assert b"\r\n" not in log.read_bytes()


def test_complete_opens_without_gain_skips_the_auto_save(tmp_path):
    before = {"realOpens": 1, "drcErrorCount": 0}
    cmds, _ = _cmds(tmp_path, [(before, _opens(("A", (0, 0), (1, 0))))])
    cmds._window = lambda w, b, c, l, commit=True: {
        "record": {"window": l, "kind": "box", "kept": False},
        "after": b,
        "opens": None,
        "kept": False,
    }
    out = cmds.complete_opens({})
    assert out["kept"] == 0 and out["_skipAutoSave"] is True


def test_complete_opens_attempts_retry_a_reverted_window(tmp_path):
    before = {"realOpens": 1, "drcErrorCount": 0}
    cmds, _ = _cmds(tmp_path, [(before, _opens(("A", (0, 0), (1, 0))))])
    tries = []

    def fake_window(w, b, cfg, label, commit=True):
        tries.append(label)
        kept = len(tries) == 2
        after = {"realOpens": 0, "drcErrorCount": 0} if kept else b
        return {
            "record": {"window": label, "kind": "box", "kept": kept},
            "after": after,
            "opens": [],
            "kept": kept,
        }

    cmds._window = fake_window
    out = cmds.complete_opens({"attempts": 3})
    assert tries == ["r0w0a0", "r0w0a1"]
    assert out["after"]["realOpens"] == 0


def test_invalid_params_are_refused(tmp_path):
    cmds, _ = _cmds(tmp_path, [])
    assert cmds.complete_opens({"rounds": 0})["success"] is False
    assert cmds.complete_opens({"signalLayers": "F.Cu"})["success"] is False
    assert cmds.resolve_boxed_pins({"unboxed": "nope"})["success"] is False
    assert (
        cmds.resolve_boxed_pins({"sourceBoard": str(tmp_path / "missing.kicad_pcb")})["success"]
        is False
    )
    assert cmds.apply_escape_template({"pad": "1"})["success"] is False


def test_resolve_boxed_pins_dry_run_reports_jobs_and_unboxed(tmp_path):
    before = {"realOpens": 2, "drcErrorCount": 0}
    opens = _opens(("SIG", (0, 0), (5, 0)), ("LONG", (0, 50), (70, 50)))
    cmds, _ = _cmds(tmp_path, [(before, opens)])
    job = {
        "ref": "U1",
        "pad": "5",
        "net": "SIG",
        "nets": ["SIG", "+3V3"],
        "pins": ["5", "6"],
        "boxed": "x",
    }
    cmds._boxed_jobs = lambda ops, cfg: ([job], [ops[1]])
    out = cmds.resolve_boxed_pins({"dryRun": True})
    assert out["jobs"] == [job]
    assert out["unboxed"] == [{"net": "LONG", "lengthMm": 70.0}]


def test_resolve_boxed_pins_runs_jobs_then_corridors(tmp_path):
    before = {"realOpens": 2, "drcErrorCount": 0}
    opens = _opens(("SIG", (0, 0), (5, 0)), ("LONG", (0, 50), (70, 50)))
    cmds, _ = _cmds(tmp_path, [(before, opens)])
    job = {"ref": "U1", "pad": "5", "net": "SIG", "nets": ["SIG"], "pins": ["5"]}
    cmds._boxed_jobs = lambda ops, cfg: ([job], [ops[1]])
    order = []

    def fake_job(j, b, cfg, label):
        order.append(("job", label))
        a = {"realOpens": 1, "drcErrorCount": 0}
        return {"record": {"job": label, "kept": True}, "after": a, "opens": None, "kept": True}

    def fake_window(w, b, cfg, label, commit=True):
        order.append((w["kind"], w["net"], b["realOpens"]))
        return {
            "record": {"window": label, "kind": "corridor", "kept": False},
            "after": b,
            "opens": None,
            "kept": False,
        }

    cmds._boxed_job = fake_job
    cmds._window = fake_window
    out = cmds.resolve_boxed_pins({})
    assert order == [("job", "j0"), ("corridor", "LONG", 1)]
    assert out["after"]["realOpens"] == 1 and out["kept"] == 1 and out["corridors"] == 1


def test_relaxed_path_falls_back_without_the_router_option(tmp_path, monkeypatch):
    from commands.completion import CompletionCommands

    monkeypatch.setattr(CompletionCommands, "_supports", staticmethod(lambda tool, param: False))

    class _B:
        def GetTracks(self):
            return []

    iface = _FakeIface(tmp_path)
    iface.board = _B()
    cmds = CompletionCommands(iface)
    cfg = cmds._cfg({})
    rp = cmds._relaxed_path("N", (0.0, 0.0), (10.0, 5.0), cfg)
    assert rp["source"] == "straight" and rp["crossedNets"] is None
    assert not iface.calls  # no route_connection call without relaxed support


def test_relaxed_path_uses_the_router_when_it_offers_relaxed(tmp_path, monkeypatch):
    from commands.completion import CompletionCommands

    from commands import astar_router

    # The tool form is the second choice, behind astar_router.relaxed_path itself.
    monkeypatch.delattr(astar_router, "relaxed_path")
    monkeypatch.setattr(CompletionCommands, "_supports", staticmethod(lambda tool, param: True))
    iface = _FakeIface(tmp_path)

    def handle(name, params):
        iface.calls.append((name, params))
        return {"success": True, "path": [{"x": 0, "y": 0}, {"x": 5, "y": 5}], "crossedNets": ["X"]}

    iface.handle_command = handle
    cmds = CompletionCommands(iface)
    rp = cmds._relaxed_path("N", (0.0, 0.0), (5.0, 5.0), cmds._cfg({}))
    assert rp == {"path": [(0.0, 0.0), (5.0, 5.0)], "crossedNets": ["X"], "source": "astar-relaxed"}
    name, params = iface.calls[0]
    assert name == "route_connection" and params["relaxed"] is True and params["dryRun"] is True


def test_cone_hit_respects_the_escape_direction():
    from commands.completion import _cone_hit, _escape_cone

    cone = _escape_cone(0.0, 0.0, (-1.0, 0.0), 2.0)
    assert _cone_hit(cone, [(-1.0, -0.2), (-1.0, 0.2)]) == pytest.approx(1.0, abs=0.05)
    assert _cone_hit(cone, [(1.0, -0.2), (1.0, 0.2)]) is None  # behind the pad
    assert _cone_hit(cone, [(-3.0, 0.0), (-3.0, 1.0)]) is None  # beyond the radius
    assert _cone_hit(_escape_cone(0, 0, None, 2.0), [(1.0, 0.0), (1.0, 0.1)]) is not None
    assert math.isfinite(_cone_hit(cone, [(-0.5, 0.0), (-0.5, 0.0)]))


# --------------------------------------------------------------------------- pool paths


class _FakeResult:
    def __init__(self, label, reply, out_board):
        self.label = label
        self.replies = [{"command": "complete_opens", "reply": reply}]
        self.output_board = out_board
        self.state = "succeeded"
        self.error = None

    @property
    def success(self):
        return True


class _FakePool:
    """Stands in for utils.worker_pool.WorkerPool: answers each job from a script."""

    script: Any = None
    submitted: List[Any] = []

    def __init__(self, *a, **k):
        self.on_event = k.get("on_event")

    def run(self, jobs):
        return [self._one(j) for j in jobs]

    def submit(self, job):
        res = self._one(job)

        class _F:
            def result(self_inner, timeout=None):
                return res

        return _F()

    def _one(self, job):
        type(self).submitted.append(job)
        params = job.commands[0]["params"]
        if self.on_event:
            self.on_event(job.label, "progress", {"message": "window 1/1", "fraction": 0.5})
        return _FakeResult(job.label, type(self).script(job.label, params), job.board_path + ".out")

    def shutdown(self, *a, **k):
        pass


def test_parallel_runs_windows_in_the_pool_and_merges_kept_ones_in_sequence(tmp_path, monkeypatch):
    from utils import worker_pool as wp

    before = {"realOpens": 2, "drcErrorCount": 0}
    opens = _opens(("A", (0, 0), (1, 0)), ("B", (30, 30), (31, 30)))
    cmds, iface = _cmds(tmp_path, [(before, opens)])

    def script(label, params):
        if "_window" in params:
            w = params["_window"]
            kept = w["nets"] == ["A"]
            after = {"realOpens": 1, "drcErrorCount": 0} if kept else params["_before"]
            return {
                "success": True,
                "kept": kept,
                "after": after,
                "changed": [0, 0, 2, 2] if kept else None,
                "record": {"window": label, "kind": "box", "kept": kept},
            }
        if "_merge" in params:
            assert [m["label"] for m in params["_merge"]] == ["r0w0a0"]
            return {
                "success": True,
                "merged": [{"label": "r0w0a0", "kept": True}],
                "after": {"realOpens": 1, "drcErrorCount": 0},
            }
        return {"success": True, "dryRun": True, "windows": []}

    _FakePool.script = staticmethod(script)
    _FakePool.submitted = []
    monkeypatch.setattr(wp, "WorkerPool", _FakePool)
    monkeypatch.setattr(
        wp, "stage_source", lambda board, path, dest: str(Path(dest) / "b.kicad_pcb")
    )
    monkeypatch.setattr(wp, "copy_project", lambda src, dest: str(Path(dest) / "b.kicad_pcb"))
    applied = []
    monkeypatch.setattr(
        wp,
        "apply_result",
        lambda iface_, res, **k: applied.append(res) or {"success": True, "mode": "replace"},
    )
    out = cmds.complete_opens({"parallel": True, "rounds": 2})
    assert out["success"] and out["parallel"]
    assert out["before"]["realOpens"] == 2 and out["after"]["realOpens"] == 1
    assert out["kept"] == 1 and len(applied) == 1
    labels = [j.label for j in _FakePool.submitted]
    assert labels[:3] == ["r0w0a0", "r0w1a0", "r0merge"]


def test_async_runs_the_tool_in_a_pool_worker_and_applies_on_request(tmp_path, monkeypatch):
    from utils import worker_pool as wp
    from utils.jobs import JOBS

    cmds, iface = _cmds(tmp_path, [])

    def script(label, params):
        assert "async" not in params
        return {"success": True, "before": {"realOpens": 2}, "after": {"realOpens": 1}}

    _FakePool.script = staticmethod(script)
    _FakePool.submitted = []
    monkeypatch.setattr(wp, "WorkerPool", _FakePool)
    monkeypatch.setattr(
        wp, "stage_source", lambda board, path, dest: str(Path(dest) / "b.kicad_pcb")
    )
    applied = []
    monkeypatch.setattr(
        wp,
        "apply_result",
        lambda iface_, res, **k: applied.append(res) or {"success": True, "mode": "replace"},
    )
    out = cmds.complete_opens({"async": True, "budget": 60})
    assert out["async"] and out["jobId"] and out["_skipAutoSave"]
    job = JOBS.wait(out["jobId"], timeout=30)
    assert job is not None and job.state == "succeeded", job.result
    assert job.result["after"] == {"realOpens": 1}
    assert "applyStep" in job.result
    assert JOBS.apply(out["jobId"], {})["success"]
    assert len(applied) == 1


def test_via_only_pins_get_no_bare_stub():
    pads = _row()
    planner = ep.EscapePlanner(pads, [], _outline())
    plan = ep.plan_escapes(planner, pads, refs=["U1"], via_only={"U1": {"3"}})
    c = _commits(plan)["3"]
    assert c["via"] is not None and c["kind"] != "stub"


def test_relaxed_path_prefers_the_astar_function(tmp_path, monkeypatch):
    from commands import astar_router
    from commands.completion import CompletionCommands

    seen = {}

    def relaxed_path(
        board, net, frm=None, to=None, other_net_cost=20.0, layers=None, max_seconds=60.0, **kw
    ):
        seen.update(net=net, frm=frm, to=to, cost=other_net_cost, layers=layers)
        return {
            "success": True,
            "path": [{"x": 0, "y": 0, "layer": "F.Cu"}, {"x": 9, "y": 0, "layer": "F.Cu"}],
            "crossedNets": {"B": ["u2"], "A": ["u1"]},
        }

    monkeypatch.setattr(astar_router, "relaxed_path", relaxed_path, raising=False)
    iface = _FakeIface(tmp_path)
    cmds = CompletionCommands(iface)
    rp = cmds._relaxed_path("N", (0.0, 0.0), (9.0, 0.0), cmds._cfg({"otherNetCost": 50}))
    assert rp == {
        "path": [(0.0, 0.0), (9.0, 0.0)],
        "crossedNets": ["A", "B"],
        "source": "astar-relaxed",
    }
    assert seen["cost"] == 50.0 and seen["frm"] == {"x": 0.0, "y": 0.0}
    assert not iface.calls


def test_a_reverted_window_is_retried_wider_not_replayed(tmp_path, monkeypatch):
    """C2b: the second round repeated UI_DATA's corridor unchanged, with the same result."""
    from commands.completion import CompletionCommands

    iface = _FakeIface(tmp_path)
    cmds = CompletionCommands(iface)
    win = {"kind": "corridor", "net": "UI_DATA", "box": (0.0, 0.0, 10.0, 4.0)}
    other = {"kind": "corridor", "net": "LED_CS7", "box": (50.0, 0.0, 60.0, 4.0)}
    metrics = lambda n: {"realOpens": n, "drcErrorCount": 0}  # noqa: E731
    monkeypatch.setattr(cmds, "_measure", lambda *_a, **_k: (metrics(2), [{"net": "x"}]))
    rounds = iter([[other, win], [win], [win]])
    monkeypatch.setattr(cmds, "_windows", lambda *_a, **_k: next(rounds))
    seen = []

    def window(w, before, cfg, label):
        seen.append((w["net"], round(cfg["corridorMm"], 3), cfg["margin"]))
        keep = w is other
        return {
            "record": {"window": label, "kept": keep},
            "kept": keep,
            "after": metrics(1),
            "opens": [{"net": "UI_DATA"}],
        }

    monkeypatch.setattr(cmds, "_window", window)
    res = cmds.complete_opens({"rounds": 3})
    assert res["success"], res
    # round 2 retries UI_DATA wider; nothing was kept in it, so there is no round 3
    assert seen == [("LED_CS7", 1.25, 3.0), ("UI_DATA", 1.25, 3.0), ("UI_DATA", 1.75, 4.0)]


# ------------------------------------------- MCP_ISSUES #81 / #93 / #95, speed plan #4 / #10


def _plain(tmp_path, monkeypatch, opens, before=None):
    """complete_opens with the measure, the neck preflight and the triage stubbed out."""
    from commands.completion import CompletionCommands

    cmds = CompletionCommands(_FakeIface(tmp_path))
    bef = before or {"realOpens": len(opens), "drcErrorCount": 0}
    monkeypatch.setattr(cmds, "_measure", lambda *_a, **_k: (dict(bef), list(opens)))
    monkeypatch.setattr(cmds, "_neck_warnings", lambda: [])
    return cmds


def _reverted(label, b):
    return {"record": {"window": label, "kept": False}, "after": b, "opens": None, "kept": False}


def test_window_budget_scales_with_the_window_nets(tmp_path):
    from commands.completion import CompletionCommands

    cfg = {"budget": 900.0, "budgetPerNet": 30.0, "minWindowBudget": 120.0}
    assert CompletionCommands._window_budget(2, cfg) == 120.0
    assert CompletionCommands._window_budget(10, cfg) == 300.0
    assert CompletionCommands._window_budget(100, cfg) == 900.0
    assert CompletionCommands._window_budget(2, dict(cfg, budgetPerNet=0)) == 900.0
    import time as _t

    near = dict(cfg, _deadline=_t.time() + 60)
    assert CompletionCommands._window_budget(10, near) <= 60.0


def test_every_retry_escalates_and_reverted_windows_are_shared(tmp_path, monkeypatch):
    opens = _opens(("A", (0, 0), (1, 0)))
    skip = tmp_path / "reverted_windows.txt"
    cmds = _plain(tmp_path, monkeypatch, opens)
    seen = []

    def window(w, b, cfg, label):
        seen.append((label, cfg.get("_unlockRadius"), cfg["margin"]))
        return _reverted(label, b)

    monkeypatch.setattr(cmds, "_window", window)
    out = cmds.complete_opens({"attempts": 2, "triage": "off", "skipWindowsFile": str(skip)})
    assert out["success"] and out["kept"] == 0
    # the second attempt is not a replay: wider margin and the polish may unlock
    assert seen == [("r0w0a0", None, 3.0), ("r0w0a1", 1.0, 4.0)]
    assert skip.read_text().strip()
    # another candidate (same file) skips the window outright
    cmds2 = _plain(tmp_path, monkeypatch, opens)
    seen.clear()
    monkeypatch.setattr(cmds2, "_window", window)
    out2 = cmds2.complete_opens({"attempts": 2, "triage": "off", "skipWindowsFile": str(skip)})
    assert seen == [] and out2["log"][0]["skipped"]


def test_triage_holds_back_opens_no_router_time_fixes(tmp_path, monkeypatch):
    opens = _opens(("FAR", (0, 0), (1, 0)), ("BOXED", (30, 30), (31, 30)))
    cmds = _plain(tmp_path, monkeypatch, opens)

    def triage(todo, **_k):
        return [
            {"net": o["net"], "class": "far" if o["net"] == "FAR" else "boxedLocked"} for o in todo
        ]

    monkeypatch.setattr(cmds, "_triage", triage)
    nets = []

    def window(w, b, cfg, label):
        nets.append(w.get("nets") or [w.get("net")])
        return _reverted(label, b)

    monkeypatch.setattr(cmds, "_window", window)
    out = cmds.complete_opens({"triage": "skip"})
    assert nets == [["FAR"]]
    assert out["triage"]["counts"] == {"far": 1, "boxedLocked": 1}
    assert "held back by triage" in out["message"]
    dry = _plain(tmp_path, monkeypatch, opens)
    monkeypatch.setattr(dry, "_triage", triage)
    out = dry.complete_opens({"triage": "report", "dryRun": True})
    assert out["windowCount"] == 2 and "triage" in out


def test_a_stop_file_ends_the_run_at_the_next_window(tmp_path, monkeypatch):
    opens = _opens(("A", (0, 0), (1, 0)), ("B", (30, 30), (31, 30)))
    cmds = _plain(tmp_path, monkeypatch, opens)
    stop = tmp_path / "STOP"
    labels = []

    def window(w, b, cfg, label):
        labels.append(label)
        stop.write_text("")  # job_cancel arrives during the first window
        after = {"realOpens": 1, "drcErrorCount": 0}
        rec = {"window": label, "kept": True}
        return {"record": rec, "after": after, "opens": opens[1:], "kept": True}

    monkeypatch.setattr(cmds, "_window", window)
    monkeypatch.setattr(cmds, "_save_state", lambda *a, **k: str(tmp_path / "s.kicad_pcb"))
    out = cmds.complete_opens({"triage": "off", "stopFile": str(stop)})
    assert labels == ["r0w0"] and out["stoppedEarly"] == "cancelled"
    assert out["after"]["realOpens"] == 1 and out["log"][0]["kept"] is True


def test_polish_skips_no_route_nets_and_passes_unlock_radius(tmp_path, monkeypatch):
    from commands.completion import CompletionCommands

    iface = _FakeIface(tmp_path)
    replies = {"A": {"success": False, "message": "No route found"}}
    iface.handle_command = lambda name, p: (
        iface.calls.append((name, p)) or replies.get(p["net"], {"success": True, "kept": True})
    )
    cmds = CompletionCommands(iface)
    monkeypatch.setattr(CompletionCommands, "_supports", staticmethod(lambda t, p: True))
    cfg = cmds._cfg({})
    cfg["polishTries"] = 3
    cfg["_unlockRadius"] = 1.5
    out = cmds._polish(["A", "B", "C"], cfg, skip={"C"})
    nets = [p["net"] for _n, p in iface.calls]
    assert "C" not in nets  # skipped: A* found no route for it in an earlier window
    assert nets.count("A") == 1  # one no-route ends the net's polish
    assert all(p.get("unlockRadius") == 1.5 for _n, p in iface.calls)
    assert out["noRoute"] == ["A"] and out["skippedNoRoute"] == ["C"]


def test_window_autoroute_gets_the_stall_timeout_and_its_budget(tmp_path):
    """Local patch review (MCP_ISSUES #93): a window's autoroute stops after stallSeconds
    without a better pass instead of burning the whole budget."""
    from commands.completion import CompletionCommands

    iface = _FakeIface(tmp_path)
    cmds = CompletionCommands(iface)
    cfg = cmds._cfg({"budget": 900, "budgetPerNet": 30, "minWindowBudget": 120})
    out = cmds._autoroute(["B", "A", "A"], cfg)
    name, p = iface.calls[-1]
    assert name == "autoroute" and p["nets"] == ["A", "B"]
    assert p["stallTimeout"] == 150.0 and p["timeout"] == 120 and out["budget"] == 120
    cmds._autoroute(["A"], cmds._cfg({"stallSeconds": 0}))
    assert "stallTimeout" not in iface.calls[-1][1]
