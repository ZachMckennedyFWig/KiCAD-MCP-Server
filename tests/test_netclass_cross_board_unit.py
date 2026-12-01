"""Unit tests (no pcbnew) for KiCad-style netclass resolution (MCP_ISSUES #72), cross-board
(cable) nets (#70), the post-route audit (spec 2.8) and the keep rule (spec 1).

Real-pcbnew counterparts: tests/test_netclass_cross_board_real.py.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from utils import copper_geometry as cg  # noqa: E402
from utils import keep_rule, route_audit  # noqa: E402
from utils.board_outlines import (  # noqa: E402
    Outline,
    OutlineIndex,
    split_cross_board,
    unconnected_counts,
    violation_crosses_boards,
)
from utils.drc_summary import summarize_unconnected  # noqa: E402
from utils.netclass_match import NetclassResolver, kicad_pattern_matches  # noqa: E402

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- matching

# (pattern, net, KiCad 10.0.8's answer): every row was checked against
# NET_SETTINGS.GetEffectiveNetClass (tests/test_netclass_cross_board_real.py re-checks them).
KICAD_CASES = [
    (r"\+3V3", "+3V3", True),
    ("+3V3", "+3V3", True),  # invalid regex: the wildcard matches it literally
    ("+3V3", "3V3", False),
    ("VCC*", "VCC_A", True),
    ("VCC*", "VCCC", True),
    ("vcc", "VCC", False),  # case-sensitive
    ("HV+", "HV", True),  # regex: H then one or more V
    ("HV+", "HVV", True),
    ("3V3", "+3V3", False),  # anchored
    ("GND", "GND1", False),
    ("FOO$", "FOO", True),
    ("FOO$", "FOO$X", False),
    ("^FOO", "FOO", True),
    ("/SPI.CLK", "/SPIxCLK", True),
    ("Net-(R1-Pad1)", "Net-R1-Pad1", True),
    ("~{RESET}", "~{RESET}", True),
    ("a?c", "abc", True),
    ("a?c", "ac", True),
    ("[AB]X", "AX", True),
    ("[AB]X", "[AB]X", True),
    ("D(P|N)", "DP", True),
    ("x{2}", "xx", False),  # braces are literal
    ("x{2}", "x{2}", True),
    (r"\{A\}", "{A}", False),
    ("x[{]2[}]", "x{2}", True),
    ("a|b", "axyz", True),  # the first match must start at 0
    ("a|b", "zzb", False),
    (r"\d+V", "33V", True),
    ("*", "anything", True),
    ("(", "(", True),
    ("A\\B", "A\\B", True),
    ("A\\B", "AB", False),
    (".*_UI", "+5V_UI", True),
    ("*_UI", "+5V_UI", True),
    ("FOO", " FOO", False),
]


@pytest.mark.parametrize("pattern,net,expected", KICAD_CASES)
def test_kicad_pattern_semantics(pattern, net, expected):
    assert kicad_pattern_matches(pattern, net) is expected


def _settings(classes, patterns=(), assignments=None):
    return {
        "classes": classes,
        "patterns": list(patterns),
        "assignments": dict(assignments or {}),
    }


BC_CLASSES = [
    {"name": "Default", "track_width": 0.15, "via_diameter": 0.5, "via_drill": 0.25,
     "clearance": 0.15, "priority": 2147483647},
    {"name": "LED", "track_width": 0.1, "via_diameter": 0.45, "via_drill": 0.2, "priority": 10},
    {"name": "PWR", "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3, "priority": 0},
    {"name": "PWR_HI", "track_width": 0.3, "via_diameter": 0.8, "via_drill": 0.4, "priority": 0},
    {"name": "USB90", "track_width": 0.2, "via_diameter": 0.5, "via_drill": 0.25, "priority": 0},
]  # fmt: skip
BC_PATTERNS = [(r"\+3V3", "PWR"), (r"\+5V", "PWR_HI"), ("USB_*", "USB90")]


def test_resolver_regex_pattern_gives_the_class():
    r = NetclassResolver(settings=_settings(BC_CLASSES, BC_PATTERNS))
    assert r.class_of("+3V3") == "PWR"
    assert r.class_of("+5V") == "PWR_HI"
    assert r.class_of("+5V_UI") == "Default"  # anchored: \+5V is not a prefix match
    assert r.class_of("GND") == "Default"
    rules = r.rules_for("+3V3")
    assert rules["track_width"] == 0.2 and rules["via_diameter"] == 0.6
    assert rules["via_drill"] == 0.3
    assert rules["clearance"] == 0.15  # PWR sets none: Default's


def test_resolver_merges_every_matching_class_by_priority():
    classes = [
        {"name": "Default", "track_width": 0.15, "clearance": 0.2},
        {"name": "A", "track_width": 0.5, "priority": 5},
        {"name": "B", "track_width": 0.1, "via_diameter": 0.9, "priority": 1},
        {"name": "C", "clearance": 0.4, "priority": 3},
    ]
    r = NetclassResolver(settings=_settings(classes, [("P*", "A"), ("PW*", "B"), ("PWR", "C")]))
    assert r.class_names("PWR") == ["B", "C", "A"]
    assert r.effective_name("PWR") == "B,C,A"  # KiCad's composite name
    assert r.class_of("PWR") == "B"
    rules = r.rules_for("PWR")
    assert rules == {"track_width": 0.1, "via_diameter": 0.9, "clearance": 0.4}
    assert r.class_names("PX") == ["A"]


def test_resolver_ties_break_by_name_and_assignments_join_patterns():
    classes = [{"name": n, "priority": 0} for n in ("Zed", "Alpha", "Mid")]
    r = NetclassResolver(
        settings=_settings(classes, [("N*", "Zed"), ("NE*", "Alpha")], {"NET": ["Mid"]})
    )
    assert r.class_names("NET") == ["Alpha", "Mid", "Zed"]


def test_resolver_ignores_a_stub_board():
    class _Stub:
        def GetDesignSettings(self):  # noqa: N802
            raise AttributeError("stub")

    r = NetclassResolver(board=_Stub(), settings=_settings(BC_CLASSES, BC_PATTERNS))
    assert r.source != "pcbnew" and r.class_of("+3V3") == "PWR"


def _project(tmp_path, classes=BC_CLASSES, patterns=BC_PATTERNS):
    pro = tmp_path / "p.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "net_settings": {
                    "classes": classes,
                    "netclass_patterns": [{"pattern": p, "netclass": c} for p, c in patterns],
                }
            }
        ),
        encoding="utf-8",
    )
    return tmp_path / "p.kicad_pcb"


class _DS:
    def __getattr__(self, name):
        raise AttributeError(name)


class _Board:
    def __init__(self, path):
        self.path = str(path)

    def GetDesignSettings(self):  # noqa: N802
        return _DS()

    def GetFileName(self):  # noqa: N802
        return self.path


def test_copper_rules_use_kicad_matching(tmp_path):
    """#72: the A* tools' rules (width, via size) come from a `\\+3V3` pattern's class."""
    rules = cg.Rules(_Board(_project(tmp_path)))
    assert rules.class_of("+3V3") == "PWR"
    r = rules.for_net("+3V3")
    assert (r["track_width"], r["via_diameter"], r["via_drill"]) == (0.2, 0.6, 0.3)
    assert rules.for_net("GND")["track_width"] == 0.15
    assert rules.classes_of("+5V") == ["PWR_HI"]


def test_astar_options_pick_the_class_width_and_via(tmp_path):
    from commands.astar_router import RouterCommands

    ctx = {"rules": cg.Rules(_Board(_project(tmp_path))), "cu": ["F.Cu", "B.Cu"]}
    opts = RouterCommands()._options(ctx, "+3V3", {})
    assert (opts["width"], opts["viaSize"], opts["viaDrill"]) == (0.2, 0.6, 0.3)
    opts = RouterCommands()._options(ctx, "+5V", {"via": {"size": 0.7}})
    assert opts["width"] == 0.3 and opts["viaSize"] == 0.7 and opts["viaDrill"] == 0.4


# --------------------------------------------------------------------------- outlines

TWO_BOARDS = OutlineIndex(
    [
        Outline(0, [(0, 0), (40, 0), (40, 30), (0, 30)]),
        Outline(1, [(0, 50), (40, 50), (40, 80), (0, 80)]),
    ]
)


def _unc(net, a, b, desc_a="Pad 1 [{n}] of R1 on F.Cu", desc_b="Pad 2 [{n}] of R2 on F.Cu"):
    return {
        "type": "unconnected_items",
        "severity": "error",
        "category": "unconnected_items",
        "items": [
            {"description": desc_a.format(n=net), "pos": {"x": a[0], "y": a[1]}},
            {"description": desc_b.format(n=net), "pos": {"x": b[0], "y": b[1]}},
        ],
    }


def test_outline_lookup_with_tolerance():
    assert TWO_BOARDS.outline_of(10, 10) == 0
    assert TWO_BOARDS.outline_of(10, 60) == 1
    assert TWO_BOARDS.outline_of(10, 31.5) == 0  # an overhanging pad: nearest within 2 mm
    assert TWO_BOARDS.outline_of(10, 40) is None
    assert TWO_BOARDS.crosses((5, 5), (5, 55)) and not TWO_BOARDS.crosses((5, 5), (6, 6))


def test_cross_board_violation_split_and_counts():
    cable = _unc("UI_SCL", (5, 25), (5, 55))
    local = _unc("UI_SCL", (5, 5), (10, 5))
    other = {"type": "clearance", "severity": "error", "items": []}
    assert violation_crosses_boards(cable, TWO_BOARDS)
    assert not violation_crosses_boards(local, TWO_BOARDS)
    cross, rest = split_cross_board([cable, local, other], index=TWO_BOARDS)
    assert cross == [cable] and rest == [local, other]
    counts = unconnected_counts([cable, local, other], index=TWO_BOARDS)
    assert counts == {
        "unconnected": 2,
        "crossesBoards": 1,
        "realOpens": 1,
        "crossNets": {"UI_SCL": 1},
    }


def test_single_outline_uses_the_configured_cable_nets():
    one = OutlineIndex([Outline(0, [(0, 0), (40, 0), (40, 80), (0, 80)])])
    v = _unc("RIBBON_1", (5, 5), (5, 70))
    assert not violation_crosses_boards(v, one)
    assert violation_crosses_boards(v, one, configured=["RIBBON_1"])
    assert not violation_crosses_boards(_unc("X", (5, 5), (5, 70)), one, configured=["RIBBON_1"])


def test_drc_summary_reports_cross_board_items_apart():
    cable = _unc("GND", (5, 25), (5, 55))
    local = _unc("SDA", (5, 5), (10, 5))
    u = summarize_unconnected(
        [cable, local], is_cross=lambda v: violation_crosses_boards(v, TWO_BOARDS)
    )
    assert u["total"] == 2 and u["realOpens"] == 1
    assert u["crossesBoards"]["count"] == 1 and u["crossesBoards"]["byNet"] == {"GND": 1}
    assert u["real"]["count"] + u["pourDependent"]["count"] == 1
    plain = summarize_unconnected([cable, local])
    assert plain["realOpens"] == 2 and plain["crossesBoards"] == {"count": 0}


def test_route_audit_real_opens_counts():
    cable = _unc("GND", (5, 25), (5, 55))
    local = _unc("SDA", (5, 5), (10, 5))

    class _B:
        pass

    import utils.board_outlines as bo

    orig = bo.OutlineIndex.for_board
    bo.OutlineIndex.for_board = classmethod(lambda cls, board, pcbnew=None, tol_mm=2.0: TWO_BOARDS)
    try:
        ro = route_audit.real_opens([cable, local], board=_B())
    finally:
        bo.OutlineIndex.for_board = orig
    assert ro["unconnected"] == 2 and ro["crossesBoards"] == 1 and ro["realOpens"] == 1
    assert ro["byNet"] == {"SDA": 1}


# --------------------------------------------------------------------------- route_nets


def test_route_nets_routes_each_board_piece_and_skips_the_gap():
    pytest.importorskip("numpy")
    from commands.astar_router import RouterCommands
    from commands.route_nets import Negotiator, Task

    class _Rules:
        edge_clearance = hole_clearance = hole_to_hole = 0.2

        def for_net(self, net):
            return {"clearance": 0.2, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3}

        def clearance(self, a, b):
            return 0.2

        def class_of(self, net):
            return "Default"

    ctx = {
        "shapes": [],
        "keepouts": [],
        "outlines": [[(0, 0), (40, 0), (40, 30), (0, 30)], [(0, 50), (40, 50), (40, 80), (0, 80)]],
        "rules": _Rules(),
        "cu": ["F.Cu", "B.Cu"],
        "cu_ids": {"F.Cu": 0, "B.Cu": 2},
        "aliases": {"F.Cu": "F.Cu", "B.Cu": "B.Cu"},
    }
    opts = {
        "layers": ["F.Cu"],
        "width": 0.2,
        "viaSize": 0.6,
        "viaDrill": 0.3,
        "clearance": None,
        "viaCost": 2.0,
        "gridStep": 0.2,
        "layerCost": {"F.Cu": 1.0},
        "avoid": [],
        "searchMargin": 3.0,
        "refine": False,
        "deadline": None,
        "allowViaInPad": False,
    }
    clusters = [[(5, 10, "F.Cu")], [(30, 10, "F.Cu")], [(5, 60, "F.Cu")]]
    task = Task("CAB", opts, clusters, ["R1.1", "R2.1", "R5.1"], [[0, 1], [2]])
    assert task.connections == 1 and task.cross_boards == 1
    out = Negotiator(RouterCommands(), ctx, [task], ["F.Cu"], 3.0, board_fallback=False).run(3)
    plans = out["best"]["plans"]["CAB"]
    assert len(plans) == 1 and out["stopReason"] == "converged"
    assert all(p[1] < 31 for p in plans[0].points)  # never towards the other board
    assert Task("X", opts, clusters, ["a", "b", "c"]).connections == 2


# --------------------------------------------------------------------------- audit


class _Track:
    def __init__(self, net, width, length, cls="PCB_TRACK", layer=0):
        self.net, self.width, self.length, self.cls, self.layer = net, width, length, cls, layer

    def GetClass(self):  # noqa: N802
        return self.cls

    def GetNetname(self):  # noqa: N802
        return self.net

    def GetWidth(self):  # noqa: N802
        return int(self.width * 1e6)

    def GetLength(self):  # noqa: N802
        return int(self.length * 1e6)

    def GetLayer(self):  # noqa: N802
        return self.layer


class _AuditBoard:
    def __init__(self, tracks):
        self.tracks = tracks

    def GetTracks(self):  # noqa: N802
        return self.tracks

    def GetLayerName(self, lid):  # noqa: N802
        return {0: "F.Cu", 31: "B.Cu"}[lid]


def test_under_width_counts_power_classes_only():
    res = NetclassResolver(settings=_settings(BC_CLASSES, BC_PATTERNS))
    assert route_audit.power_classes(res) == ["PWR", "PWR_HI"]  # USB90 is an impedance class
    board = _AuditBoard(
        [
            _Track("+3V3", 0.15, 10.0),  # under (0.2 needed)
            _Track("+3V3", 0.2, 5.0),  # at width
            _Track("+3V3", 0.1, 0.4),  # a pad neck-down
            _Track("+5V", 0.2, 3.0, layer=31),  # under (0.3 needed)
            _Track("USB_DP", 0.1, 8.0),  # not a power class
            _Track("GND", 0.1, 8.0),
            _Track("+3V3", 0.6, 0.0, cls="PCB_VIA"),
        ]
    )
    uw = route_audit.under_width(board, resolver=res)
    assert uw["mm"] == 13.0 and uw["segments"] == 2 and uw["nets"] == 2
    assert list(uw["byNet"]) == ["+3V3", "+5V"]
    row = uw["byNet"]["+3V3"]
    assert row["class"] == "PWR" and row["classWidth"] == 0.2 and row["neckMm"] == 0.4
    only = route_audit.under_width(board, nets=["+5V"], resolver=res)
    assert only["mm"] == 3.0
    forced = route_audit.under_width(board, classes=["USB90"], resolver=res)
    assert list(forced["byNet"]) == ["USB_DP"] and forced["mm"] == 8.0
    tl = route_audit.track_per_layer(board)
    assert tl["vias"] == 1 and tl["byLayer"]["B.Cu"] == 3.0


# --------------------------------------------------------------------------- keep rule


def _m(opens, errors, **kw):
    return {"realOpens": opens, "drcErrors": errors, **kw}


def test_keep_rule_completion_and_quality():
    before = _m(4, {"clearance": 1})
    assert keep_rule.better(_m(3, {"clearance": 1}), before)
    assert not keep_rule.better(_m(4, {"clearance": 1}), before)  # completion needs fewer opens
    assert not keep_rule.better(_m(2, {"clearance": 2}), before)  # more DRC errors
    assert keep_rule.better(_m(4, {}), before, kind="quality")
    assert not keep_rule.better(_m(5, {}), before, kind="quality")
    q0 = _m(4, {"clearance": 1}, underWidthMm=30.0)
    assert keep_rule.better(
        _m(4, {"clearance": 1}, underWidthMm=10.0), q0, "quality", "underWidthMm"
    )
    v = keep_rule.verdict(_m(4, {"clearance": 1}, underWidthMm=30.0), q0, "quality", "underWidthMm")
    assert v["kept"] is False and "nothing improved" in v["reason"]
    assert not keep_rule.better(
        _m(4, {"clearance": 1}, underWidthMm=31.0), q0, "quality", "underWidthMm"
    )
    assert not keep_rule.better({"realOpens": None, "drcErrors": None}, before)
    with pytest.raises(ValueError):
        keep_rule.better(before, before, kind="bogus")
    with pytest.raises(ValueError):
        keep_rule.better(before, before, kind="quality", secondary="nope")
