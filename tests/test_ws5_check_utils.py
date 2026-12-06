"""Code Mode WS5 utilities: check envelope (#78), gate lines (T3), reply shapes (T9),
changelog index (kicad_search since), rule fingerprint (#86) and the rule-cache hook (#120).

Replies are synthesized in the shapes the real tools give (field names as in their handlers).
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from utils import changelog_index, check_envelope, reply_shapes, rule_fingerprint  # noqa: E402
from utils import rules_cache  # noqa: E402

# --------------------------------------------------------------------------- #
# check envelope
# --------------------------------------------------------------------------- #


def _drc_violation(type_, severity="error", desc="Pad 1 of R3 on F.Cu", x=10.0, y=20.0):
    return {
        "type": type_,
        "severity": severity,
        "message": type_,
        "location": {"x": x, "y": y},
        "items": [{"description": desc, "pos": {"x": x, "y": y}}],
    }


def test_drc_envelope_reads_the_violations_file_errors_by_type_first(tmp_path):
    violations = (
        [_drc_violation("clearance")] * 3
        + [_drc_violation("track_width")]
        + [_drc_violation("silk_overlap", "warning")] * 4
        + [_drc_violation("unconnected_items")] * 2
    )
    vfile = tmp_path / "v.json"
    vfile.write_text(json.dumps({"violations": violations}), encoding="utf-8")
    reply = {"success": True, "violationsFile": str(vfile), "summary": {"total": 10}}
    env = check_envelope.envelope("run_drc", reply)
    assert env["errors"] == 4
    assert list(env["errorsByType"]) == ["clearance", "track_width"]
    assert env["warnings"] == 4
    assert env["opens"] == 2
    assert env["ok"] is False
    assert env["top"][0]["ref"] == "R3" and env["top"][0]["x"] == 10.0


def test_drc_envelope_capped_unconnected_uses_board_count():
    reply = {
        "success": True,
        "items": [_drc_violation("unconnected_items")] * 499,
        "summary": {"unconnectedCapped": True, "boardUnconnected": 812, "crossesBoards": 12},
    }
    env = check_envelope.envelope("run_drc", reply)
    assert env["opensCapped"] is True
    assert env["opens"] == 800


def test_clean_drc_is_ok_and_failures_have_no_envelope():
    assert check_envelope.envelope("run_drc", {"success": True, "items": []})["ok"] is True
    assert check_envelope.envelope("run_drc", {"success": False, "message": "x"}) is None
    assert check_envelope.envelope("get_nets_list", {"success": True}) is None
    assert check_envelope.envelope("check_kicad_ui", {"success": True}) is None


def test_placement_text_overlap_is_a_warning():
    reply = {
        "success": True,
        "summary": {"pad_clearance": 2, "text_overlap": 5},
        "violations": [
            {
                "type": "text_overlap",
                "a": "R1",
                "b": "R2",
                "bbox": {"x1": 0, "y1": 0, "x2": 2, "y2": 2},
            },
            {
                "type": "pad_clearance",
                "a": "U1",
                "b": "C3",
                "bbox": {"min_x": 4, "min_y": 4, "max_x": 6, "max_y": 6},
            },
        ],
    }
    env = check_envelope.envelope("check_placement_clearance", reply)
    assert (env["errors"], env["warnings"]) == (2, 5)
    assert env["top"][0]["ref"] == "U1/C3" and env["top"][0]["x"] == 5.0


def test_courtyard_decap_mechanical_and_generic_envelopes():
    court = check_envelope.envelope(
        "check_courtyard_overlaps",
        {
            "success": True,
            "overlaps": [{"a": "U1", "b": "C1", "overlap_area_mm2": 0.4, "bbox": [0, 0, 1, 1]}],
            "boundary_violations": [],
            "summary": {"overlap_count": 1, "boundary_violation_count": 0},
        },
    )
    assert court["errors"] == 1 and "U1-C1" in court["top"][0]["text"]
    decap = check_envelope.envelope(
        "decap_coverage",
        {
            "success": True,
            "uncoveredCount": 1,
            "maxDecapDistanceMm": 3,
            "pins": [{"ic": "U2", "pin": "4", "net": "+3V3", "cap": None}],
        },
    )
    assert decap["errors"] == 1 and "no same-net cap within 3 mm" in decap["top"][0]["text"]
    mech = check_envelope.envelope(
        "check_mechanical",
        {"success": True, "violationsCount": 0, "violations": []},
    )
    assert mech["ok"] is True
    generic = check_envelope.envelope(
        "check_widgets", {"success": True, "violations": [{"ref": "J1", "message": "bad"}]}
    )
    assert generic["generic"] is True and generic["errors"] == 1
    assert generic["top"][0] == {"ref": "J1", "text": "bad", "x": None, "y": None} or (
        generic["top"][0]["ref"] == "J1"
    )


def test_route_audit_envelope_counts_opens_and_drc():
    env = check_envelope.envelope(
        "route_audit",
        {
            "success": True,
            "realOpens": {"realOpens": 3, "byNet": {"SDA": 2, "SCL": 1}, "capped": True},
            "drcErrors": {"clearance": 2},
            "drcErrorCount": 2,
            "viaInPad": {"count": 1, "first": []},
            "underWidth": {"segments": 4},
        },
    )
    assert env["opens"] == 3 and env["errors"] == 2 and env["warnings"] == 5
    assert env["opensCapped"] is True and env["ok"] is False


def test_gate_lines_and_aliases():
    label, op, params = check_envelope.resolve_gate("drc")
    assert (label, op, params) == ("drc", "run_drc", {})
    label, op, params = check_envelope.resolve_gate(("decap", {"maxDistanceMm": 2}))
    assert op == "decap_coverage" and params == {"maxDistanceMm": 2}
    env = {
        "ok": False,
        "errors": 3,
        "errorsByType": {"clearance": 2, "track_width": 1},
        "warnings": 7,
        "opens": 1,
        "top": [{"ref": "R3", "text": "clearance: R3", "x": 1.0, "y": 2.0}],
    }
    line = check_envelope.gate_line("drc", env)
    assert line.startswith("FAIL drc: 3 errors (clearance 2, track_width 1)")
    assert "7 warnings" in line and "R3" in line
    assert check_envelope.gate_line("erc", {"ok": True, "errors": 0, "warnings": 0, "top": []})[
        :8
    ] == ("PASS erc")
    assert check_envelope.gate_line("x", None, "boom") == "ERROR x: boom"
    assert check_envelope.summarize_gates(["PASS a", "FAIL b"]) == "1/2 gates pass, 1 fail"


# --------------------------------------------------------------------------- #
# reply shapes
# --------------------------------------------------------------------------- #


def test_shape_merge_marks_optional_keys_and_maps(tmp_path, monkeypatch):
    monkeypatch.setenv(reply_shapes.ENV, str(tmp_path / "shapes.json"))
    monkeypatch.setattr(reply_shapes, "_shapes", None)
    reply_shapes.observe("run_x", {"success": True, "items": [{"a": 1}], "extra": "s"})
    reply_shapes.observe("run_x", {"success": True, "items": [], "count": 2})
    reply_shapes.observe("run_x", {"success": False, "message": "ignored"})
    seen = reply_shapes.observed("run_x")
    assert seen["seen"] == 2
    assert seen["shape"] == {
        "success": "bool",
        "items": [{"a": "int"}],
        "extra?": "str",
        "count?": "int",
    }
    reply_shapes.flush()
    stored = json.loads((tmp_path / "shapes.json").read_text(encoding="utf-8"))
    assert "run_x" in stored["shapes"]
    by_type = {f"t{i}": {"n": i} for i in range(8)}
    assert reply_shapes.shape_of({"byType": by_type}) == {"byType": {"<key>": {"n": "int"}}}


def test_shape_description_uses_documented_returns(tmp_path, monkeypatch):
    monkeypatch.setenv(reply_shapes.ENV, str(tmp_path / "s.json"))
    monkeypatch.setattr(reply_shapes, "_shapes", None)
    lines = reply_shapes.describe("tool_y", "Does y. Returns {a, b: [{c}]}. More.")
    assert lines[0] == "tool_y reply:" and "{a, b: [{c}]}" in lines[1]
    assert "no shape known" in reply_shapes.describe("tool_z", "Nothing documented.")[1]


# --------------------------------------------------------------------------- #
# changelog index
# --------------------------------------------------------------------------- #


def test_changelog_index_since_version_and_date(tmp_path, monkeypatch):
    index = {
        "versions": [
            {"version": "Unreleased", "date": None},
            {"version": "2.10.0", "date": "2026-11-30"},
            {"version": "2.9.0", "date": "2026-11-01"},
        ],
        "entries": [
            {"version": "Unreleased", "section": "Bug Fixes", "text": "fix a", "tools": []},
            {
                "version": "Unreleased",
                "section": "New Tools",
                "text": "new route_x",
                "tools": ["route_x"],
            },
            {"version": "2.10.0", "section": "New Features", "text": "feature b", "tools": []},
            {"version": "2.9.0", "section": "New Features", "text": "old c", "tools": []},
        ],
    }
    path = tmp_path / "i.json"
    path.write_text(json.dumps(index), encoding="utf-8")
    monkeypatch.setattr(changelog_index, "INDEX_PATH", path)
    monkeypatch.setattr(
        changelog_index, "load_index", lambda p=path: json.loads(path.read_text("utf-8"))
    )
    text = changelog_index.since_text("2.9.0")
    lines = text.splitlines()
    assert lines[0].startswith("3 changelog entries newer than 2.9.0")
    assert lines[1].startswith("[Unreleased New Tools] new route_x")
    assert "old c" not in text
    assert "old c" not in changelog_index.since_text("2026-11-01")
    assert "feature b" in changelog_index.since_text("2026-11-01")
    assert changelog_index.since_text("2.9", query="route").count("\n") == 1
    assert "not 'soon'" in changelog_index.since_text("soon")
    assert "1 more" in changelog_index.since_text("2.9.0", limit=2)


def test_generated_changelog_index_is_loadable():
    data = changelog_index.load_index()
    assert data is not None and data["entries"]
    assert any(v["version"] == "Unreleased" for v in data["versions"])


# --------------------------------------------------------------------------- #
# rule fingerprint (#86) and rule-cache invalidation (#120)
# --------------------------------------------------------------------------- #


def _project(tmp_path, name="b", track=0.15, classes=3, dru=True):
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    pro = {
        "board": {
            "design_settings": {
                "rules": {
                    "min_track_width": track,
                    "min_via_diameter": 0.45,
                    "min_through_hole_diameter": 0.3,
                    "min_clearance": 0.1,
                }
            }
        },
        "net_settings": {"classes": [{"name": f"c{i}"} for i in range(classes)]},
    }
    (tmp_path / f"{name}.kicad_pro").write_text(json.dumps(pro), encoding="utf-8")
    if dru:
        (tmp_path / f"{name}.kicad_dru").write_text(
            '(version 1)\n(rule "a"\n (constraint clearance (min 0.2mm)))\n', encoding="utf-8"
        )
    return board


def test_fingerprint_line_names_board_rules_and_project(tmp_path):
    board = _project(tmp_path)
    line = rule_fingerprint.fingerprint_line(rule_fingerprint.rule_fingerprint(str(board)))
    assert line.startswith("board b.kicad_pcb | rules: track>=0.15 via>=0.45 drill>=0.3 clr>=0.1")
    assert "3 classes, dru 1 rules #" in line and line.endswith("(b.kicad_pro)")


def test_open_board_report_warns_on_defaults_and_differing_rules(tmp_path):
    project = tmp_path / "proj"
    states = tmp_path / "states"
    project.mkdir()
    states.mkdir()
    main = _project(project, "main", track=0.15)
    copy = states / "copy.kicad_pcb"
    copy.write_text("(kicad_pcb)", encoding="utf-8")
    report = rule_fingerprint.open_board_report(str(copy), str(main), None, had_project=False)
    assert any("DEFAULT rules" in w for w in report["warnings"])
    other = _project(states, "other", track=0.25, dru=False)
    report = rule_fingerprint.open_board_report(str(other), str(main), None, had_project=True)
    assert any("RULES DIFFER" in w and "min track 0.15 -> 0.25" in w for w in report["warnings"])
    same = rule_fingerprint.open_board_report(str(main), None, None, had_project=True)
    assert same["warnings"] == []


class _NetSettings:
    def __init__(self):
        self.cleared = 0

    def ClearAllCaches(self):  # noqa: N802
        self.cleared += 1


class _Board:
    def __init__(self):
        self.this = id(self)
        self.ns = _NetSettings()
        self.synced = 0

    def GetDesignSettings(self):  # noqa: N802
        return SimpleNamespace(m_NetSettings=self.ns)

    def SynchronizeNetsAndNetClasses(self, reset):  # noqa: N802
        self.synced += 1


def test_rule_change_invalidates_caches_and_marks_the_board_stale():
    rules_cache.forget()
    board = _Board()
    iface = SimpleNamespace(board=board)
    rules_cache.after_rule_change(iface, "get_nets_list", {"success": True})
    assert not rules_cache.engine_stale(board)
    rules_cache.after_rule_change(iface, "create_netclass", {"success": False})
    assert not rules_cache.engine_stale(board)
    for command in ("create_netclass", "set_board_rules", "set_neck_down"):
        rules_cache.after_rule_change(iface, command, {"success": True})
    assert rules_cache.engine_stale(board)
    assert board.ns.cleared == 3 and board.synced == 3
    assert not rules_cache.engine_stale(_Board())
    rules_cache.forget()
    assert not rules_cache.engine_stale(board)
