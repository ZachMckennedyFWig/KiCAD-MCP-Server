"""check_standards waivers (MCP_ISSUES Part 3 #4): reviewed findings stop coming back."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import standards as st  # noqa: E402

from utils import standards_profile as sp  # noqa: E402

pytestmark = pytest.mark.unit


def _v(vtype, ref, pin, net="GND", message=None):
    label = f"Pad {pin} [{net}] of {ref}"
    return {
        "key": f"{vtype}|{ref}{pin}",
        "type": vtype,
        "severity": "warning",
        "message": message or f"{label} has a problem",
        "location": {"x": 1.0, "y": 2.0},
        "category": "standards",
        "items": [{"description": label, "uuid": f"u-{ref}-{pin}", "pos": {"x": 1.0, "y": 2.0}}],
    }


def test_normalize_waivers_validates():
    w = sp.normalize_waivers([{"rule": "decoupling_too_far", "ref": "U3", "pin": 7, "reason": "x"}])
    assert w == [
        {"rule": "decoupling_too_far", "ref": "U3", "pin": "7", "net": None, "reason": "x"}
    ]
    with pytest.raises(sp.ProfileError, match="at least"):
        sp.normalize_waivers([{"pin": "3", "reason": "no rule or ref"}])
    with pytest.raises(sp.ProfileError, match="unknown key"):
        sp.normalize_waivers([{"rule": "x", "because": "typo"}])
    with pytest.raises(sp.ProfileError, match="must be a list"):
        sp.normalize_waivers({"rule": "x"})
    assert sp.normalize_profile({"waivers": [{"ref": "J1"}]})["waivers"][0]["ref"] == "J1"


def test_apply_waivers_by_rule_ref_pin_and_net():
    violations = [
        _v("decoupling_too_far", "U3", "7", "+3V3"),
        _v("decoupling_too_far", "U3", "8", "+3V3"),
        _v("gnd_pad_without_via", "J1", "S1"),
        _v("gnd_pad_without_via", "J2", "S1"),
        _v("gnd_pad_without_via", "U9", "5"),
    ]
    waivers = sp.normalize_waivers(
        [
            {"rule": "decoupling_too_far", "ref": "U3", "pin": "7", "reason": "VBAT"},
            {"rule": "gnd_pad_without_via", "ref": "J*", "reason": "shield"},
            {"rule": "fab_*", "reason": "never matches"},
            {"ref": "U9", "net": "GND", "reason": "any rule on U9 GND"},
        ]
    )
    active, waived, unused = sp.apply_waivers(violations, waivers)
    assert [(v["type"], v["items"][0]["description"]) for v in active] == [
        ("decoupling_too_far", "Pad 8 [+3V3] of U3")
    ]
    assert len(waived) == 4
    assert waived[0]["waiver"] == {
        "rule": "decoupling_too_far",
        "ref": "U3",
        "pin": "7",
        "reason": "VBAT",
    }
    assert [w["rule"] for w in unused] == ["fab_*"]


YAML = """# project rules
fab: { name: jlcpcb, min_track: 0.1 }
checks:
  decoupling_within_mm: 3
"""


@pytest.mark.parametrize("use_pyyaml", [True, False])
def test_append_waiver_yaml_keeps_comments_and_parses(tmp_path, monkeypatch, use_pyyaml):
    if not use_pyyaml:
        import builtins

        real_import = builtins.__import__

        def no_yaml(name, *a, **k):
            if name == "yaml":
                raise ImportError("no yaml")
            return real_import(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", no_yaml)
    path = tmp_path / "standards.yaml"
    path.write_bytes(YAML.encode())
    sp.append_waiver(
        str(path),
        {
            "rule": "decoupling_too_far",
            "ref": "U3",
            "pin": "7",
            "reason": 'VBAT: "bulk" cap on the cell',
        },
    )
    sp.append_waiver(str(path), {"rule": "gnd_pad_without_via", "ref": "J*", "reason": "shield"})
    text = path.read_bytes().decode()
    assert text.startswith("# project rules\n") and "\r\n" not in text
    assert text.count("waivers:") == 1
    profile = sp.load_profile(str(path))
    assert [w["ref"] for w in profile["waivers"]] == ["U3", "J*"]
    assert profile["waivers"][0]["reason"] == 'VBAT: "bulk" cap on the cell'
    assert profile["checks"] == {"decoupling_within_mm": 3}


def test_append_waiver_into_an_existing_list_before_the_next_key(tmp_path):
    path = tmp_path / "standards.yml"
    path.write_text(
        "waivers:\n- {rule: a, reason: first}\n\nchecks:\n  decoupling_within_mm: 2\n",
        encoding="utf-8",
    )
    sp.append_waiver(str(path), {"rule": "b", "reason": "second"})
    text = path.read_text(encoding="utf-8")
    assert '- {rule: "b", reason: "second"}\n' in text and text.index('rule: "b"') < text.index(
        "checks:"
    )
    assert [w["rule"] for w in sp.load_profile(str(path))["waivers"]] == ["a", "b"]
    empty = tmp_path / "standards.yaml"
    empty.write_text("waivers: []\n", encoding="utf-8")
    sp.append_waiver(str(empty), {"ref": "U1", "reason": "r"})
    assert sp.load_profile(str(empty))["waivers"][0]["ref"] == "U1"
    with pytest.raises(sp.ProfileError):
        sp.append_waiver(str(empty), {"reason": "neither rule nor ref"})


def test_append_waiver_json(tmp_path):
    path = tmp_path / "standards.json"
    path.write_text(json.dumps({"checks": {"decoupling_within_mm": 3}}), encoding="utf-8")
    sp.append_waiver(str(path), {"rule": "x", "ref": "U1", "reason": "r"})
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["waivers"] == [{"rule": "x", "ref": "U1", "reason": "r"}]


class _Board:
    def __init__(self, path):
        self.path = path

    def GetFileName(self):
        return self.path


def test_check_standards_counts_waived_separately_and_adds_waivers(tmp_path, monkeypatch):
    proj = tmp_path / "p"
    proj.mkdir()
    board = proj / "p.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    (proj / "standards.yaml").write_text(
        "checks:\n  decoupling_within_mm: 3\nwaivers:\n"
        "  - {rule: decoupling_too_far, ref: U3, pin: '7', reason: VBAT}\n",
        encoding="utf-8",
    )
    found = [_v("decoupling_too_far", "U3", "7"), _v("decoupling_too_far", "U4", "1")]
    monkeypatch.setattr(
        st,
        "evaluate",
        lambda board, profile, only=None: (list(found), ["decoupling_within_mm"], [], []),
    )
    cmd = st.StandardsCommands(_Board(str(board)))
    res = cmd.check_standards({})
    assert res["success"], res
    assert res["counts"]["total"] == 1 and res["waived"]["count"] == 1
    assert res["waived"]["items"][0]["waiver"]["reason"] == "VBAT"
    assert "1 waived" in res["message"]
    res = cmd.check_standards(
        {"addWaiver": {"rule": "decoupling_too_far", "ref": "U4", "pin": "1", "reason": "test pad"}}
    )
    assert res["success"], res
    assert res["counts"]["total"] == 0 and res["waived"]["count"] == 2
    assert res["addedWaiver"]["ref"] == "U4"
    assert "U4" in (proj / "standards.yaml").read_text(encoding="utf-8")
    bad = cmd.check_standards({"profile": {"checks": {}}, "addWaiver": {"rule": "x"}})
    assert not bad["success"] and "profile file" in bad["message"]
    bad = cmd.check_standards({"addWaiver": {"reason": "nothing"}})
    assert not bad["success"] and "Invalid waiver" in bad["message"]
