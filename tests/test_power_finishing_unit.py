"""Stub-level tests of python/commands/power_finishing.py: path inference from pin types, path
resolution, the keep rule and the shapely-missing guard (no pcbnew needed)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytest.importorskip("shapely")

from commands import power_finishing as pf  # noqa: E402


class _Pad:
    def __init__(self, num, net, pin_type=""):
        self.num, self.net, self.pin_type = num, net, pin_type

    def GetNumber(self):
        return self.num

    def GetNetname(self):
        return self.net

    def GetPinType(self):
        return self.pin_type


class _Fp:
    def __init__(self, ref, pads):
        self.ref, self.pads = ref, pads

    def GetReference(self):
        return self.ref

    def Pads(self):
        return self.pads


class _Board:
    def __init__(self, fps, filename=""):
        self.fps, self.filename = fps, filename

    def GetFootprints(self):
        return self.fps

    def GetFileName(self):
        return self.filename

    def FindFootprintByReference(self, ref):
        return next((f for f in self.fps if f.GetReference() == ref), None)


def _board(filename=""):
    return _Board(
        [
            _Fp("U1", [_Pad("5", "+5V", "power_out"), _Pad("3", "GND", "power_in")]),
            _Fp("U2", [_Pad("1", "+5V", "power_in"), _Pad("2", "+5V", "power_in")]),
            _Fp("C1", [_Pad("1", "+5V", "passive"), _Pad("2", "GND", "passive")]),
            _Fp("J1", [_Pad("A4", "VBUS", "passive"), _Pad("A1", "GND", "passive")]),
            _Fp("U3", [_Pad("1", "VBUS", "power_in"), _Pad("2", "GND", "power_out")]),
        ],
        filename,
    )


def test_paths_are_inferred_from_power_out_to_power_in():
    paths, skipped = pf.infer_paths(_board(), None, {"+5V": 1.5})
    assert paths == [
        {"net": "+5V", "from": ["U1.5"], "to": ["U2.1", "U2.2"], "amps": 1.5, "source": "inferred"}
    ]
    assert skipped == {}  # GND is never inferred; VBUS has no power_out and was not asked for


def test_a_listed_net_without_power_out_is_fed_from_its_connector():
    paths, _ = pf.infer_paths(_board(), ["VBUS"], 3.0)
    assert [(p["from"], p["to"], p["amps"]) for p in paths] == [(["J1.A4"], ["U3.1"], 3.0)]


def test_a_listed_net_with_no_sink_says_why():
    board = _board()
    board.fps.append(_Fp("J9", [_Pad("1", "LONE", "passive")]))
    board.fps.append(_Fp("R9", [_Pad("1", "LONE", "passive")]))
    paths, skipped = pf.infer_paths(board, ["LONE"])
    assert paths == [] and "power_in" in skipped["LONE"]


def test_resolve_paths_prefers_params_then_the_project_file(tmp_path):
    (tmp_path / "power_paths.yaml").write_text(
        "paths:\n  - from: U1.5\n    to: U2\n    amps: 2\n", encoding="utf-8"
    )
    board = _board(str(tmp_path / "b.kicad_pcb"))
    res = pf.resolve_paths(board, {})
    assert res["source"] == "power_paths.yaml"
    assert res["paths"][0]["net"] == "+5V" and res["paths"][0]["amps"] == 2.0
    res = pf.resolve_paths(board, {"paths": [{"net": "VBUS", "from": "J1", "to": "U3"}]})
    assert res["source"] == "params" and res["paths"][0]["amps"] == pf.DEFAULT_AMPS
    with pytest.raises(ValueError):
        pf.resolve_paths(board, {"pathsFile": str(tmp_path / "missing.yaml")})


def test_keep_rule_is_the_quality_rule():
    keep, why = pf._keep_or_revert(
        {"realOpens": 2, "drcErrorCount": 1}, {"realOpens": 2, "drcErrorCount": 1}
    )
    assert keep and why.startswith("kept")
    assert not pf._keep_or_revert(
        {"realOpens": 2, "drcErrorCount": 1}, {"realOpens": 3, "drcErrorCount": 0}
    )[0]
    assert not pf._keep_or_revert(
        {"realOpens": 2, "drcErrorCount": 1}, {"realOpens": 2, "drcErrorCount": 2}
    )[0]
    keep, why = pf._keep_or_revert(None, None)
    assert not keep and "not measured" in why


def test_tools_refuse_without_a_board_and_explain_missing_shapely(monkeypatch):
    cmds = pf.PowerCommands(lambda: None)
    assert cmds.check_current({})["message"] == "No board is loaded"
    monkeypatch.setattr(pf, "_SHAPELY_ERROR", "the power finishing tools need shapely")
    res = cmds.power_finish({})
    assert not res["success"] and "shapely" in res["errorDetails"]


def test_routes_cover_the_four_tools():
    assert sorted(pf.power_finishing_routes(lambda: None)) == [
        "add_parallel_vias",
        "check_current",
        "power_corridors",
        "power_finish",
    ]
