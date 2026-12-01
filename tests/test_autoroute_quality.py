"""Routing-quality defaults and DSN/SES rewrites of autoroute (spec 2.1-2.11; MCP_ISSUES #56,
#58, #59, #67, #69, #70, #71, #73, #74). Pure text / logic tests: no KiCad, no Java."""

import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import autoroute_pipeline as ap  # noqa: E402
from commands import autoroute_quality as aq  # noqa: E402
from commands import freerouting as fr  # noqa: E402
from utils import mcp_project_settings as mps  # noqa: E402

pytestmark = pytest.mark.unit


def make_jar(path: Path, version: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "META-INF/MANIFEST.MF",
            f"Manifest-Version: 1.0\nImplementation-Version: {version}\n",
        )
    return path


# --------------------------------------------------------------------------- 2.1 / 2.3 defaults


def test_fast_level_and_thread_shares(monkeypatch):
    assert aq.fast_level("2.6.1-fast.2") == 2 and aq.fast_level("2.6.1-fast.1") == 1
    assert aq.fast_level("2.6.0") == 0 and aq.fast_level(None) == 0
    assert aq.default_attempts(False, 16) == 4 and aq.default_attempts(True, 16) == 2
    assert aq.default_attempts(False, 4) == 1 and aq.default_attempts(False, 64) == 4
    assert aq.attempt_threads(16, 4) == 4 and aq.attempt_threads(3, 4) == 1
    monkeypatch.setenv("KICAD_MCP_WORKER_THREADS", "6")
    assert aq.thread_budget() == 6


def test_neck_widths_are_per_class_not_the_minimum():
    classes = [
        {"name": "Default", "track_width": 0.15},
        {"name": "LED", "track_width": 0.1},
        {"name": "PWR_HI", "track_width": 0.3},
        {"name": "USB90", "track_width": 0.2},
        {"name": "bad,name", "track_width": 0.2},
    ]
    neck = aq.neck_widths_by_class(classes, {"USB90": {"width": 0.15}}, min_track_mm=0.1)
    # configured class: its setting; others: half their width, not below the board minimum
    assert neck == {"kicad_default": 100, "LED": 100, "PWR_HI": 150, "USB90": 150}
    assert neck["PWR_HI"] > min(neck.values())


def test_router_defaults_by_build_and_caller_overrides():
    args, applied = aq.router_defaults("2.6.1-fast.2", [], {"PWR_HI": 150, "LED": 100})
    assert "--router.autorouter.start_necked=false" in args
    assert "--router.autorouter.via_in_pad=false" in args
    assert "--router.autorouter.via_touching_pad=false" in args
    assert "--router.neck_width_by_class=LED:100,PWR_HI:150" in args
    assert applied["autorouter.start_necked"] is False
    # fast.1 has no per-class neck width; other builds get no fork-only settings
    args1, _ = aq.router_defaults("2.6.1-fast.1", [], {"LED": 100})
    assert not any("neck_width_by_class" in a for a in args1)
    assert aq.router_defaults("2.6.0", [], {"LED": 100}) == ([], {})
    # the caller's routerSettings win
    own, applied = aq.router_defaults(
        "2.6.1-fast.2",
        ["autorouter.start_necked", "autorouter.via_in_pad", "neck_width_by_class"],
        {"LED": 100},
    )
    assert own == [] and applied == {}
    assert aq.via_in_pad_allowed({"autorouter.via_in_pad": True})
    assert not aq.via_in_pad_allowed({"autorouter.via_in_pad": False})


def test_quality_router_args_reads_the_project(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    (tmp_path / "b.kicad_pro").write_text(
        json.dumps(
            {
                "board": {"design_settings": {"rules": {"min_track_width": 0.1}}},
                "net_settings": {
                    "classes": [
                        {"name": "Default", "track_width": 0.2},
                        {"name": "PWR", "track_width": 0.4},
                    ]
                },
            }
        )
    )
    mps.update(str(pcb), "neckDown", {"PWR": {"width": 0.25}})
    jar2 = make_jar(tmp_path / "f2.jar", "2.6.1-fast.2")
    args, applied, notes = fr.quality_router_args({}, str(pcb), str(jar2))
    assert "--router.neck_width_by_class=PWR:250,kicad_default:100" in args
    assert not notes
    jar1 = make_jar(tmp_path / "f1.jar", "2.6.1-fast.1")
    args, _, notes = fr.quality_router_args({}, str(pcb), str(jar1))
    assert "--router.autorouter.start_necked=false" in args
    assert any("neck_width_by_class needs" in n for n in notes)
    old = make_jar(tmp_path / "old.jar", "2.5.0")
    args, _, notes = fr.quality_router_args({}, str(pcb), str(old))
    assert args == [] and "not the fast build" in notes[0]


def test_strip_neckdown_rules_keeps_the_others():
    dru = (
        "(version 1)\n"
        '(rule "mcp_neckdown_PWR"\n  (condition "A.hasNetclass(\'PWR\')")\n'
        "  (constraint track_width (min 0.15mm))\n  (constraint clearance (min 0.1mm)))\n"
        '(rule "isolation"\n  (constraint clearance (min 0.5mm)))\n'
    )
    text, removed = aq.strip_neckdown_rules(dru)
    assert removed == ["mcp_neckdown_PWR"]
    assert "mcp_neckdown" not in text and '(rule "isolation"' in text
    assert aq.dru_clearance_minimums(text) == [0.5]
    assert aq.dru_clearance_minimums(dru) == [0.1, 0.5]


DSN = """(pcb test.dsn
  (resolution um 10)
  (unit um)
  (structure
    (layer F.Cu (type signal))
    (layer B.Cu (type signal))
    (plane GND (polygon B.Cu 0  0 0  30000 0  30000 -20000  0 -20000  0 0))
    (plane CAB (polygon B.Cu 0  0 -30000  30000 -30000  30000 -50000  0 -50000  0 -30000))
    (rule
      (width 150)
      (clearance 150)
      (clearance 37.5 (type smd_smd))
    )
  )
  (library
    (padstack "Via[0-1]_500:250_um"
      (shape (circle F.Cu 500))
      (shape (circle B.Cu 500))
      (attach off)
    )
    (padstack "Via[0-1]_800:400_um"
      (shape (circle F.Cu 800))
      (shape (circle B.Cu 800))
      (attach off)
    )
    (padstack Cust[T]Pad_300x1300_um_ABC
      (shape (polygon F.Cu 0  -300 650  300 650  300 -650  -300 -650  -300 650))
      (attach off)
    )
  )
  (network
    (net CAB
      (pins R1-1 R2-1 R3-1 R4-1 R1-1@1)
    )
    (net SIG
      (pins R1-2 R2-2)
    )
    (class kicad_default "" CAB SIG
      (circuit
        (use_via "Via[0-1]_500:250_um")
      )
      (rule
        (width 150)
        (clearance 100)
      )
    )
  )
  (wiring
    (wire (path F.Cu 150  1000 -1000  5000 -1000)(net CAB)(type route))
    (wire (path F.Cu 150  1000 -35000  5000 -35000)(net CAB)(type route))
    (via "Via[0-1]_500:250_um"  2000 -40000 (net CAB)(type route))
    (via "Via[0-1]_500:250_um"  12000 -12000 (net GND)(type route))
    (wire (path F.Cu 150  12000 -12000  12500 -12000)(net GND)(type route))
    (wire (path F.Cu 150  12000 -12000  19000 -12000)(net GND)(type route))
  )
)
"""

OUTLINES = [
    [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)],
    [(0.0, 30.0), (30.0, 30.0), (30.0, 50.0), (0.0, 50.0)],
]
PIN_OUTLINE = {"R1-1": 0, "R2-1": 0, "R3-1": 1, "R4-1": 1}


def test_via_at_smd_written_into_the_structure():
    out, changed = aq.set_via_at_smd(DSN)
    assert changed and "(control (via_at_smd off))" in out
    blk = ap._find_block(out, "structure")
    assert out.index("(control (via_at_smd off))") < blk[1]
    again, changed = aq.set_via_at_smd(out)
    assert not changed and again == out
    on, changed = aq.set_via_at_smd(out, allowed=True)
    assert changed and "(via_at_smd on)" in on


def test_hole_clearance_inflates_vias_and_the_ses_gets_the_real_size_back():
    assert aq.min_copper_clearance_um(DSN) == 100.0
    # 0.5/0.25 via, 0.1 mm copper clearance: 0.1 + 0.125 = 0.225 mm from the drill < 0.25
    out, changed, rep = aq.inflate_via_padstacks(DSN, 0.25, 0.1)
    assert changed == {"Via[0-1]_500:250_um": (500.0, 550.0)}  # 25 um short each side
    assert "(circle F.Cu 550)" in out and "(circle F.Cu 800)" in out  # 0.8/0.4 is fine
    assert rep["padstacks"]["Via[0-1]_500:250_um"]["exportedUm"] == 550.0
    ses = (
        "(session s (routes (resolution um 10)\n"
        '  (library_out (padstack "Via[0-1]_500:250_um" (shape (circle F.Cu 5500 0 0))'
        " (shape (circle B.Cu 5500 0 0))))\n"
        '  (network_out (net CAB (via "Via[0-1]_500:250_um" 100 200)))))\n'
    )
    back = aq.restore_ses_padstacks(ses, changed)
    assert "(circle F.Cu 5000 0 0)" in back and "(circle B.Cu 5000 0 0)" in back
    # clearance large enough: nothing changes
    same, none, _ = aq.inflate_via_padstacks(DSN, 0.25, 0.15)
    assert none == {} and same == DSN


def test_custom_pads_grow_outward():
    out, n = aq.grow_custom_pads(DSN, 5.0)
    assert n == 1
    blk = out[out.index("(padstack Cust") :]
    nums = [float(v) for v in blk[blk.index("(polygon F.Cu 0") + 15 : blk.index(")")].split()]
    xs, ys = nums[0::2], nums[1::2]
    assert max(xs) == pytest.approx(305) and min(ys) == pytest.approx(-655)
    assert "(circle F.Cu 500)" in out  # via padstacks untouched


def test_cable_net_split_per_board_and_mapped_back():
    out, mapping, rep = aq.split_cable_nets(DSN, PIN_OUTLINE, ["CAB"], OUTLINES)
    sub = aq.subnet_name("CAB", 1)
    assert mapping == {sub: "CAB"}
    net_blocks = {ap._unquote(m): None for m in __import__("re").findall(r"\(net\s+(\S+)\n", out)}
    assert "CAB" in net_blocks and sub in net_blocks
    cab = out[out.index("(net CAB\n") :]
    assert "R1-1 R2-1" in cab[: cab.index(")")] and "R3-1" not in cab[: cab.index(")")]
    assert "(pins R3-1 R4-1)" in out
    # class membership, wiring and the board-B plane follow
    assert f"CAB {sub} SIG" in out
    assert f"(wire (path F.Cu 150  1000 -35000  5000 -35000)(net {sub})" in out
    assert f'(via "Via[0-1]_500:250_um"  2000 -40000 (net {sub})' in out
    assert "(wire (path F.Cu 150  1000 -1000  5000 -1000)(net CAB)" in out
    assert f"(plane {sub} (polygon B.Cu 0  0 -30000" in out
    assert rep["moved"] == {"wires": 1, "vias": 1, "planes": 1}
    assert rep["nets"]["CAB"]["pieces"] == 2
    # the session renames them back
    ses = f'(session s (routes (network_out (net "CAB" (wire)) (net "{sub}" (wire)))))'
    back, n = aq.map_ses_subnets(ses, mapping)
    assert n == 1 and back.count('(net "CAB"') == 2 and sub not in back
    bare, n = aq.map_ses_subnets(f"(net {sub} (wire))", mapping)
    assert bare == "(net CAB (wire))"


def test_cable_net_on_one_board_is_left_alone():
    out, mapping, _ = aq.split_cable_nets(DSN, {"R1-1": 0, "R2-1": 0}, ["CAB"], OUTLINES)
    assert mapping == {} and out == DSN


def test_region_plane_fanout_is_fixed():
    region = [(10.0, 10.0), (20.0, 10.0), (20.0, 14.0), (10.0, 14.0)]
    out, n = aq.fix_region_plane_fanout(DSN, region, ["GND"])
    assert n == 2  # the via and the 0.5 mm stub; the 7 mm GND track stays movable
    assert '(via "Via[0-1]_500:250_um"  12000 -12000 (net GND)(type fix))' in out
    assert "12000 -12000  12500 -12000)(net GND)(type fix)" in out
    assert "12000 -12000  19000 -12000)(net GND)(type route)" in out
    assert aq.fix_region_plane_fanout(DSN, region, [])[1] == 0


def test_prepare_dsn_and_fix_ses_round_trip():
    info = {
        "holeClearanceMm": 0.25,
        "minClearanceMm": 0.1,
        "cableNets": {"CAB": [0, 1]},
        "pinOutline": PIN_OUTLINE,
        "outlines": OUTLINES,
        "planeNets": ["GND"],
    }
    out, report, fixups = aq.prepare_dsn(DSN, info, region=OUTLINES[0])
    assert report["viaAtSmd"] == "off" and "(via_at_smd off)" in out
    assert "Via[0-1]_500:250_um" in report["holeClearance"]["padstacks"]
    assert report["customPadsGrown"] == 1
    assert report["cableNets"]["split"] == ["CAB"]
    assert set(fixups) == {"padstacks", "subnets"}
    ses = (
        '(session s (routes (library_out (padstack "Via[0-1]_500:250_um" '
        "(shape (circle F.Cu 5500))))"
        f' (network_out (net "{aq.subnet_name("CAB", 1)}" (wire)))))'
    )
    fixed, rep = aq.fix_ses(ses, json.loads(json.dumps(fixups)))
    assert "(circle F.Cu 5000)" in fixed and '(net "CAB"' in fixed
    assert rep == {"subNetBlocksRenamed": 1}
    # only the routed nets are split
    _, _, fx = aq.prepare_dsn(DSN, info, routed_nets=["SIG"])
    assert "subnets" not in fx


# --------------------------------------------------------------------------- 2.2 layers


def test_auto_signal_layers_leave_inner_planes_off():
    layers = ["F.Cu", "In1.Cu.GND", "In2.Cu", "B.Cu"]
    cov = {"F.Cu": 0.9, "In1.Cu.GND": 0.95, "In2.Cu": 0.6, "B.Cu": 0.8}
    assert aq.auto_signal_layers(layers, cov) == (["F.Cu", "B.Cu"], ["In1.Cu.GND", "In2.Cu"])
    assert aq.auto_signal_layers(layers, {"In2.Cu": 0.3}) == ([], [])
    # two-layer board with full pours: outer layers always stay
    assert aq.auto_signal_layers(["F.Cu", "B.Cu"], {"F.Cu": 1.0, "B.Cu": 1.0}) == ([], [])
    warns = aq.pour_track_warnings(cov, {"In2.Cu": 120.0, "F.Cu": 900.0}, layers)
    assert len(warns) == 1 and warns[0].startswith("In2.Cu carries both pours")


# --------------------------------------------------------------------------- 2.5 grading


def test_attempt_ranking_real_opens_then_drc_then_under_width():
    rows = [
        {"attempt": 1, "grade": {"realOpens": 5, "drcErrors": 0, "underWidthMm": 1.0}},
        {"attempt": 2, "grade": {"realOpens": 3, "drcErrors": 2, "underWidthMm": 50.0}},
        {"attempt": 3, "grade": {"realOpens": 3, "drcErrors": 1, "underWidthMm": 80.0}},
        {"attempt": 4, "grade": {"realOpens": 3, "drcErrors": 1, "underWidthMm": 20.0}},
        {"attempt": 5, "ok": True, "unroutedReportedByFreerouting": 0, "score": 9},
    ]
    order = [r["attempt"] for r in sorted(rows, key=aq.attempt_rank)]
    assert order == [4, 3, 2, 1, 5]  # an unmeasured attempt ranks last
    ungraded = [
        {"attempt": 1, "unroutedReportedByFreerouting": 4, "score": 10},
        {"attempt": 2, "unroutedReportedByFreerouting": 2, "score": 5},
        {"attempt": 3, "unroutedReportedByFreerouting": 2, "score": 8},
    ]
    assert [r["attempt"] for r in sorted(ungraded, key=aq.attempt_rank)] == [3, 2, 1]


def test_attempt_rows_are_never_empty():
    rows = ap._attempt_rows(
        [
            {"attempt": 1, "ok": True, "grade": {"realOpens": 2, "drcErrors": 0}},
            {"attempt": 2, "ok": False, "error": "timed out"},
        ],
        1,
    )
    assert rows[0]["best"] is True and rows[0]["realOpens"] == 2
    assert rows[1] == {"attempt": 2, "ok": False, "error": "timed out"}


def _drc(unconnected):
    return {
        "violations": [{"type": "clearance", "severity": "error", "description": "c", "items": []}],
        "unconnected_items": [
            {
                "type": "unconnected_items",
                "severity": "error",
                "description": "u",
                "items": [
                    {"description": f"Pad [{net}]", "pos": {"x": a[0], "y": a[1]}},
                    {"description": f"Pad [{net}]", "pos": {"x": b[0], "y": b[1]}},
                ],
            }
            for net, a, b in unconnected
        ],
    }


def test_grade_summary_takes_cable_gaps_out_and_counts_region_opens():
    index = aq.outline_index({"outlines": OUTLINES})
    data = _drc([("CAB", (5, 5), (5, 40)), ("SIG", (5, 5), (12, 12)), ("X", (25, 45), (26, 45))])
    region = [(0.0, 0.0), (15.0, 0.0), (15.0, 15.0), (0.0, 15.0)]
    s = ap.grade_summary(data, index, region)
    assert s["unconnected"] == 3 and s["crossesBoards"] == 1 and s["realOpens"] == 2
    assert s["regionOpens"] == 2 and s["errors"] == 1
    assert ap._brief(s)["realOpens"] == 2


def test_import_decision_uses_real_opens():
    b = {"unconnected": 10, "realOpens": 4, "errors": 1}
    assert (
        ap.import_decision("if_better", b, {"unconnected": 9, "realOpens": 4, "errors": 1})[0]
        is False
    )
    ok, why = ap.import_decision("if_better", b, {"unconnected": 11, "realOpens": 3, "errors": 1})
    assert ok and "real opens 4 -> 3" in why
    # without realOpens on both sides the unconnected count decides, as before
    assert ap.import_decision(
        "if_better", {"unconnected": 5, "errors": 0}, {"unconnected": 4, "errors": 0}
    )[0]


def test_region_report_says_what_was_removed_and_rerouted():
    rep = ap._region_report(
        {"A": {"mm": 10.0, "vias": 2}, "B": {"mm": 4.0, "vias": 0}},
        {"A": {"mm": 2.0, "vias": 1}, "C": {"mm": 6.0, "vias": 1}},
        {"regionOpens": 1},
        {"regionOpens": 3},
        {"removed": {"items": 5}},
    )
    assert rep["copperBefore"] == {"mm": 14.0, "vias": 2}
    assert rep["netsWithLessCopper"] == {"A": 8.0, "B": 4.0}
    assert rep["netsRerouted"] == {"C": 6.0}
    assert rep["opensBefore"] == 1 and rep["opensAfter"] == 3
    assert rep["ripped"] == {"items": 5}


def test_keep_step_quality_rule():
    before = {"realOpens": 2, "errors": 3}
    a_before = {"viaInPad": {"count": 40}}
    # fewer vias in pads, nothing worse: kept
    v = ap._keep_step(
        before, {"realOpens": 2, "errors": 3}, "viaInPad", a_before, {"viaInPad": {"count": 10}}
    )
    assert v["kept"]
    # one more DRC error: reverted
    v = ap._keep_step(
        before, {"realOpens": 2, "errors": 4}, "viaInPad", a_before, {"viaInPad": {"count": 0}}
    )
    assert not v["kept"]
    # repairDrc: errors fall, opens equal: kept; no change: reverted
    assert ap._keep_step(before, {"realOpens": 2, "errors": 0}, None, {}, {})["kept"]
    assert not ap._keep_step(before, {"realOpens": 2, "errors": 3}, None, {}, {})["kept"]


def test_new_options_are_orchestration_keys():
    for key in ("ripUpNets", "ripUpRegion", "repairDrc", "postImport"):
        assert ap.wants_orchestration({key: ["x"]})


def test_schema_probe(monkeypatch):
    assert ap._schema_has("autoroute")
    assert ap._schema_has("unroute", "fromDrc")
    assert not ap._schema_has("no_such_tool")
    assert not ap._schema_has("autoroute", "noSuchParam")
