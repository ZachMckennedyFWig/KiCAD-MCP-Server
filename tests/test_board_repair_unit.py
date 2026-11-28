"""Unit tests (mocked pcbnew) for the copper repair helpers: uuid-prefix and REF.PAD
lookup, DRC report loading and filtering, unroute's selectors (fromDrc, nearPads,
keepNets, keepLocked), fanout exclusions, the pad copper layer, power-net detection
and delete_trace uuid prefixes. Geometry against real boards is covered by
test_board_repair_real.py."""

import json
import sys
from pathlib import Path
from typing import Any, List

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit

MM = 1_000_000


class V:
    def __init__(self, x: float, y: float) -> None:
        self.x, self.y = int(round(x * MM)), int(round(y * MM))


class Uuid:
    def __init__(self, s: str) -> None:
        self.s = s

    def AsString(self) -> str:
        return self.s


class FakeTrack:
    def __init__(self, uuid, net, a, b=None, cls="PCB_TRACK", locked=False, width=0.2):
        self.m_Uuid = Uuid(uuid)
        self.net, self.cls, self.locked = net, cls, locked
        self.a, self.b = V(*a), V(*(b or a))
        self.width = int(width * MM)

    def GetClass(self) -> str:
        return self.cls

    def GetNetname(self) -> str:
        return self.net

    def IsLocked(self) -> bool:
        return self.locked

    def GetStart(self):
        return self.a

    def GetEnd(self):
        return self.b

    def GetPosition(self):
        return self.a

    def GetWidth(self, *_):
        return self.width

    def GetLayer(self) -> int:
        return 0

    def TopLayer(self) -> int:
        return 0

    def BottomLayer(self) -> int:
        return 2


class FakePad:
    def __init__(self, uuid, number, net, at, layers=(0,)) -> None:
        self.m_Uuid = Uuid(uuid)
        self.number, self.net, self.at, self.layers = number, net, V(*at), set(layers)

    def GetNumber(self) -> str:
        return self.number

    def GetNetname(self) -> str:
        return self.net

    def GetPosition(self):
        return self.at

    def GetClass(self) -> str:
        return "PAD"

    def IsOnLayer(self, lid: int) -> bool:
        return lid in self.layers


class FakeFootprint:
    def __init__(self, ref: str, pads: List[FakePad]) -> None:
        self.ref, self.pads = ref, pads

    def GetReference(self) -> str:
        return self.ref

    def Pads(self):
        return self.pads


class FakeStack:
    def CuStack(self):
        return [0, 4, 6, 2]

    def Contains(self, _lid) -> bool:
        return True


class FakeBoard:
    def __init__(self, tracks: List[FakeTrack], fps: List[FakeFootprint]) -> None:
        self.tracks, self.fps = tracks, fps
        self.deleted: List[Any] = []

    def GetTracks(self):
        return list(self.tracks)

    def Tracks(self):
        return list(self.tracks)

    def GetFootprints(self):
        return self.fps

    def Zones(self):
        return []

    def FindFootprintByReference(self, ref):
        return next((f for f in self.fps if f.GetReference() == ref), None)

    def GetEnabledLayers(self):
        return FakeStack()

    def GetStandardLayerName(self, lid):
        return {0: "F.Cu", 2: "B.Cu", 4: "In1.Cu", 6: "In2.Cu"}[lid]

    def Delete(self, item):
        self.deleted.append(item)
        self.tracks.remove(item)

    def SetModified(self):
        pass


def _board() -> FakeBoard:
    tracks = [
        FakeTrack("aaaa1111-0000", "SIG", (0, 0), (5, 0)),
        FakeTrack("aaaa2222-0000", "SIG", (0, 1), (5, 1), locked=True),
        FakeTrack("bbbb3333-0000", "GND", (0, 2), (5, 2)),
        FakeTrack("cccc4444-0000", "VCC", (10, 10), cls="PCB_VIA"),
    ]
    pads = [
        FakePad("dddd5555-0000", "7", "GND", (10, 10.9)),
        FakePad("dddd6666-0000", "1", "SIG", (20, 20)),
    ]
    return FakeBoard(tracks, [FakeFootprint("U1.A", pads[:1]), FakeFootprint("R1", pads[1:])])


# ---------------------------------------------------------------- lookup


def test_item_index_resolves_exact_and_unique_prefixes():
    from commands.board_repair import ItemIndex, find_pad, resolve_item

    board = _board()
    idx = ItemIndex(board)
    assert idx.resolve("aaaa1111-0000")[0] is board.tracks[0]
    assert idx.resolve("BBBB3333")[0] is board.tracks[2]  # case-insensitive prefix
    item, err = idx.resolve("aaaa")
    assert item is None and "ambiguous" in err
    assert "too short" in idx.resolve("aa")[1]
    assert "no item" in idx.resolve("ffff")[1]
    # REF.PAD, with a dot inside the reference
    assert find_pad(board, "U1.A.7")[0].GetNumber() == "7"
    assert find_pad(board, "R1.9")[1] == "R1 has no pad '9'"
    assert resolve_item(board, idx, "R1.1")[0].GetNetname() == "SIG"
    assert resolve_item(board, idx, "dddd6666")[0].GetNumber() == "1"


def test_load_drc_report_reads_both_formats(tmp_path):
    from commands.board_repair import drc_copper_uuids, load_drc_report

    raw = {
        "violations": [
            {"type": "clearance", "severity": "error", "items": [{"uuid": "u1"}, {"uuid": "u2"}]},
            {"type": "shorting_items", "severity": "warning", "items": [{"uuid": "u3"}]},
            {"type": "silk_overlap", "severity": "error", "items": [{"uuid": "u4"}]},
        ],
        "unconnected_items": [{"type": "unconnected_items", "items": [{"uuid": "p1"}]}],
    }
    p = tmp_path / "cli.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    flat = load_drc_report(str(p))
    assert [v["category"] for v in flat] == ["violations"] * 3 + ["unconnected_items"]
    hits, by_type = drc_copper_uuids(flat, ["clearance", "shorting_items"])
    assert set(hits) == {"u1", "u2"} and by_type == {"clearance": 1}
    hits, _ = drc_copper_uuids(flat, ["shorting_items"], ("error", "warning"))
    assert set(hits) == {"u3"}
    # run_drc's flattened violations file
    p2 = tmp_path / "flat.json"
    p2.write_text(json.dumps({"violations": flat}), encoding="utf-8")
    assert load_drc_report(str(p2)) == flat


def test_expand_nets_globs_and_errors():
    from commands.board_repair import expand_nets

    class B:
        def GetNetsByName(self):
            return {"": None, "GND": 1, "+3V3": 2, "+3V3A": 3}

    assert expand_nets(B(), ["+3V3*"])[0] == ["+3V3", "+3V3A"]
    assert expand_nets(B(), ["NOPE"])[1] == "no net matches ['NOPE']"
    assert expand_nets(B(), [])[1]


# ---------------------------------------------------------------- unroute


def _edit(board, **kw):
    from commands.board_edit import BoardEditCommands

    return BoardEditCommands(board, **kw)


def test_unroute_needs_a_selector():
    res = _edit(_board()).unroute({})
    assert res["success"] is False and "nets, region, fromDrc or nearPads" in res["message"]


def test_unroute_from_drc_report_keeps_locks_and_keep_nets(tmp_path):
    board = _board()
    report = {
        "violations": [
            {
                "type": "clearance",
                "severity": "error",
                "items": [
                    {"uuid": "aaaa1111-0000"},
                    {"uuid": "aaaa2222-0000"},
                    {"uuid": "bbbb3333-0000"},
                    {"uuid": "dddd5555-0000"},  # a pad: never removed
                ],
            }
        ]
    }
    p = tmp_path / "drc.json"
    p.write_text(json.dumps(report), encoding="utf-8")
    res = _edit(board).unroute(
        {"fromDrc": ["clearance"], "drcReport": str(p), "keepNets": ["GND"], "dryRun": True}
    )
    assert res["success"], res
    assert res["removed"]["count"] == 1 and res["removed"]["byNet"] == {"SIG": 1}
    assert res["skippedLocked"] == 1 and res["keptByKeepNets"] == 1
    assert res["drc"]["itemsNamed"] == 4 and res["drc"]["source"] == "drcReport"
    res = _edit(board).unroute({"fromDrc": True, "drcReport": str(p), "keepLocked": False})
    assert res["removed"]["count"] == 3 and len(board.tracks) == 1
    missing = _edit(board).unroute({"fromDrc": True, "drcReport": str(tmp_path / "x.json")})
    assert missing["success"] is False and "not found" in missing["errorDetails"]


def test_unroute_reports_locked_copper_per_net_and_include_locked_rips_it():
    board = _board()
    board.tracks.append(FakeTrack("eeee7777-0000", "SIG", (0, 3), (5, 3), locked=True))
    board.tracks.append(FakeTrack("eeee8888-0000", "GND", (0, 4), (5, 4), locked=True))

    class NetInfo:
        def NetsByName(self):
            return {"SIG": 1, "GND": 2, "VCC": 3}

    board.GetNetInfo = NetInfo
    res = _edit(board).unroute({"nets": ["SIG", "GND"], "dryRun": True})
    assert res["success"], res
    assert res["removed"]["count"] == 2
    assert res["skippedLocked"] == 3
    assert res["keptLockedByNet"] == {"SIG": 2, "GND": 1}
    assert "3 item(s) kept because locked (SIG: 2, GND: 1)" in res["message"]
    assert "includeLocked" in res["hint"]
    res = _edit(board).unroute({"nets": ["SIG"], "includeLocked": True})
    assert res["removed"]["count"] == 3 and "keptLockedByNet" not in res
    assert "kept because locked" not in res["message"]
    assert {t.net for t in board.tracks} == {"GND", "VCC"}


def test_unroute_from_drc_without_drc_or_report_fails_cleanly():
    res = _edit(_board()).unroute({"fromDrc": True})
    assert res["success"] is False and "drcReport" in res["errorDetails"]


def test_unroute_from_drc_runs_drc_after_saving(tmp_path):
    calls = []
    vfile = tmp_path / "v.json"
    vfile.write_text(
        json.dumps(
            {
                "violations": [
                    {
                        "type": "shorting_items",
                        "severity": "error",
                        "category": "violations",
                        "items": [{"uuid": "aaaa1111-0000"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def save():
        calls.append("save")
        return {"saved": True}

    def run_drc(params):
        calls.append(("drc", params["refillZones"]))
        return {"success": True, "violationsFile": str(vfile), "summary": {"total": 1}}

    res = _edit(_board(), save_board=save, run_drc=run_drc).unroute(
        {"fromDrc": ["shorting_items"], "dryRun": True}
    )
    assert calls == ["save", ("drc", True)]
    assert res["removed"]["count"] == 1 and res["drc"]["total"] == 1

    def refuse():
        return {"saved": False, "warning": "changed on disk"}

    res = _edit(_board(), save_board=refuse, run_drc=run_drc).unroute({"fromDrc": True})
    assert res["success"] is False and "changed on disk" in res["errorDetails"]


def test_unroute_near_pads_picks_other_nets_within_radius():
    board = _board()
    # U1.A.7 (GND) sits at (10, 10.9): the VCC via at (10, 10) is 0.9 - 0.3 = 0.6 mm away
    # (edge), the GND track is the pad's own net, SIG tracks are 9+ mm away.
    board.tracks[3].width = int(0.6 * MM)
    res = _edit(board).unroute({"nearPads": ["U1.A.7"], "radius": 0.7, "dryRun": True})
    assert res["removed"]["count"] == 1 and res["rippedNets"] == ["VCC"], res
    res = _edit(board).unroute({"nearPads": ["U1.A.7"], "radius": 0.5, "dryRun": True})
    assert res["removed"]["count"] == 0
    assert _edit(board).unroute({"nearPads": ["U1.A.7"], "radius": 0})["success"] is False


# ---------------------------------------------------------------- misc helpers


def test_fanout_exclude_parsing():
    from commands.fanout import _parse_exclude

    refs, polys = _parse_exclude({"refs": "U601", "regions": {"x1": 0, "y1": 0, "x2": 2, "y2": 1}})
    assert refs == {"U601"} and len(polys) == 1 and len(polys[0]) == 4
    refs, polys = _parse_exclude({"regions": [[[0, 0], [3, 0], [0, 3]]]})
    assert refs == set() and polys[0][1] == (3.0, 0.0)
    assert _parse_exclude(None) == (set(), [])
    with pytest.raises(ValueError):
        _parse_exclude({"regions": [[[0, 0]]]})
    with pytest.raises(ValueError):
        _parse_exclude(["U1"])


def test_pad_copper_layer_reads_is_on_layer_not_get_layer():
    from utils.copper_geometry import pad_copper_layer

    cu = {0: "F.Cu", 4: "In1.Cu", 2: "B.Cu"}
    assert pad_copper_layer(FakePad("x", "1", "GND", (0, 0), layers=(2,)), cu) == "B.Cu"
    assert pad_copper_layer(FakePad("x", "1", "GND", (0, 0), layers=(0, 4, 2)), cu) == "F.Cu"
    assert pad_copper_layer(FakePad("x", "1", "GND", (0, 0), layers=(4,)), cu) == "In1.Cu"
    assert pad_copper_layer(FakePad("x", "1", "GND", (0, 0), layers=()), cu) is None


def test_power_net_detection():
    from commands.pin_audit import is_power_net

    for name in ("GND", "AGND", "/pwr/+3V3", "VDD_CORE", "+5V", "VBAT", "VSS", "VBUS_MAIN"):
        assert is_power_net(name), name
    for name in ("SDA", "BST_EN", "VBUS_MAIN_SENSE", "MAIN_DP", "SYS_SW"):
        assert not is_power_net(name), name


def test_delete_trace_uuid_prefix_unique_and_ambiguous(monkeypatch):
    from commands import routing as routing_mod

    board = _board()
    monkeypatch.setattr(routing_mod, "delete_board_item", lambda b, item: b.Delete(item))
    rc = routing_mod.RoutingCommands(board)
    amb = rc.delete_trace({"traceUuid": "aaaa"})
    assert amb["success"] is False and amb["message"] == "Ambiguous uuid prefix"
    res = rc.delete_trace({"traceUuid": "bbbb3333"})
    assert res["success"] and res["uuid"] == "bbbb3333-0000"
    assert [t.m_Uuid.AsString() for t in board.deleted] == ["bbbb3333-0000"]
    assert rc.delete_trace({"traceUuid": "aaaa1111-0000"})["success"]
    assert rc.delete_trace({"traceUuid": "zzzz"})["message"] == "Track not found"
