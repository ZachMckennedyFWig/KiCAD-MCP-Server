"""utils.drc_summary: per type/net/region DRC summaries and pour-dependent classification."""

import json
from types import SimpleNamespace

import pytest

from utils import drc_summary as ds

pytestmark = pytest.mark.unit


def _item(desc, x, y, uuid=None):
    return {"description": desc, "pos": {"x": x, "y": y}, "uuid": uuid or desc}


def _v(vtype, items, desc="", severity="error"):
    return {"type": vtype, "severity": severity, "description": desc, "items": items}


UNCONNECTED = [
    # Fine-pitch GND pad next to a via: closes once an F.Cu GND pour exists.
    _v(
        "unconnected_items",
        [
            _item("Via [GND] on F.Cu - B.Cu", 57.0, 26.5),
            _item("Pad 10 [GND] of U1 on F.Cu", 58.3, 27.5),
        ],
        "Missing connection between items",
    ),
    # GND pads of a crystal (1.9 mm pitch): a real leftover.
    _v(
        "unconnected_items",
        [
            _item("Pad 4 [GND] of Y1 on F.Cu", 10.0, 40.0),
            _item("Pad 2 [GND] of Y1 on F.Cu", 11.9, 40.0),
        ],
        "Missing connection between items",
    ),
    # Signal net: always real.
    _v(
        "unconnected_items",
        [
            _item("Pad 3 [SDA] of U1 on F.Cu", 58.3, 28.0),
            _item("Pad 1 [SDA] of R7 on F.Cu", 70.0, 30.0),
        ],
        "Missing connection between items",
    ),
    # Second board of a panel (y > 100).
    _v(
        "unconnected_items",
        [
            _item("Pad 2 [+3V3] of C9 on B.Cu", 20.0, 150.0),
            _item("Track [+3V3] on B.Cu, length 2 mm", 22.0, 150.0),
        ],
        "Missing connection between items",
    ),
]

REPORT = {
    "violations": [
        _v(
            "clearance",
            [
                _item("Via [A] on F.Cu - B.Cu", 5.0, 5.0),
                _item("Track [B] on F.Cu, length 1 mm", 5.1, 5.0),
            ],
            "Clearance violation (clearance 0.2000 mm; actual 0.1750 mm)",
        ),
        _v(
            "clearance",
            [
                _item("Track [C] on In1.Cu, length 3 mm", 6.0, 160.0),
                _item("Pad 1 [D] of U9 on F.Cu", 6.1, 160.0),
            ],
            "Clearance violation (clearance 0.2000 mm; actual 0.1500 mm)",
        ),
        _v(
            "silk_over_copper",
            [_item("Reference field of R1", 1.0, 1.0)],
            "Silk over copper",
            "warning",
        ),
        _v(
            "silk_over_copper",
            [_item("Reference field of R2", 2.0, 2.0)],
            "Silk over copper",
            "warning",
        ),
        _v(
            "silk_over_copper",
            [_item("Reference field of R3", 3.0, 3.0)],
            "Silk over copper",
            "warning",
        ),
        _v(
            "track_dangling",
            [_item("Track [E] on F.Cu, length 1 mm", 4.0, 4.0)],
            "Track has an unconnected end",
            "warning",
        ),
    ],
    "unconnected_items": UNCONNECTED,
    "schematic_parity": [],
}


def _ctx(zone_layers=None, unfilled=None, refilled=False):
    return ds.PourContext(
        zone_layers=zone_layers if zone_layers is not None else {"GND": {"In1.Cu"}},
        unfilled_layers=unfilled or {},
        pad_pitch={("U1", "10"): 0.5, ("U1", "3"): 0.5, ("Y1", "4"): 1.9, ("Y1", "2"): 1.9},
        zones_refilled=refilled,
    )


def test_item_parsing():
    assert ds.item_net("Pad 10 [GND] of U1 on F.Cu") == "GND"
    assert ds.item_net("Reference field of R1") is None
    assert ds.item_layers("Via [GND] on F.Cu - B.Cu") == ["F.Cu", "B.Cu"]
    assert ds.item_layers("Track [X] on In1.Cu.GND, length 1 mm") == ["In1.Cu.GND"]
    assert ds.item_layers("PTH pad 3 [GND] of J801") is None
    assert ds.parse_pad("Pad 10 [GND] of U201 on F.Cu") == ("U201", "10")
    assert ds.parse_pad("PTH pad 3 [GND] of J801") == ("J801", "3")
    assert ds.parse_pad("NPTH pad of SW820") == ("SW820", "")
    assert ds.parse_pad("Track [GND] on F.Cu") is None


def test_region_specs():
    assert ds.parse_region_spec(None) is None
    assert ds.parse_region_spec({"x1": 10, "y1": 20, "x2": 0, "y2": 0}) == (0, 0, 10, 20)
    assert ds.parse_region_spec({"x0": 1, "y0": 2, "x1": 3, "y1": 4}) == (1, 2, 3, 4)
    assert ds.parse_region_spec([0, 0, 5, 5]) == (0, 0, 5, 5)
    box = ds.parse_region_spec("y<100")
    assert box[3] == 100 and box[1] == -ds.OPEN_BOUND
    box = ds.parse_region_spec("x>=50, y < 100")
    assert box[0] == 50 and box[3] == 100
    json.dumps(ds.region_as_dict(box))  # finite bounds stay valid JSON
    with pytest.raises(ValueError):
        ds.parse_region_spec("top half")
    with pytest.raises(ValueError):
        ds.parse_region_spec({"x1": 1})


def test_group_by_net_and_pair_lines():
    assert ds.group_unconnected_by_net(UNCONNECTED) == {"GND": 2, "+3V3": 1, "SDA": 1}
    line = ds.pair_line(UNCONNECTED[2])
    assert line.startswith("SDA: Pad 3 [SDA] of U1 on F.Cu (58.3, 28.0) -> Pad 1 [SDA] of R7")


def test_by_type_summary_round_robin_and_per_type():
    out = ds.by_type_summary(REPORT["violations"], limit=3)
    # errors first, then by count
    assert list(out) == ["clearance", "silk_over_copper", "track_dangling"]
    assert out["clearance"]["count"] == 2 and out["silk_over_copper"]["count"] == 3
    # 3 examples handed out round-robin: one per type
    assert [len(e.get("first", [])) for e in out.values()] == [1, 1, 1]
    first = out["clearance"]["first"][0]
    assert first["at"] == [5.0, 5.0] and len(first["items"]) == 2
    assert "msg" not in first  # same as the group message
    out = ds.by_type_summary(REPORT["violations"], limit=None, per_type=2)
    assert len(out["silk_over_copper"]["first"]) == 2
    second = out["clearance"]["first"][1]
    assert second["msg"].endswith("actual 0.1500 mm)")  # differs from the group's


def test_classify_pour_dependent_vs_real():
    pour, real = ds.classify_unconnected(UNCONNECTED, _ctx())
    assert [v["items"][1]["description"] for v, _ in pour] == ["Pad 10 [GND] of U1 on F.Cu"]
    assert "no GND pour on F.Cu" in pour[0][1]
    # crystal (not fine pitch), SDA (signal), +3V3 (pitch unknown) are real
    assert len(real) == 3


def test_filled_outer_pour_makes_it_real_but_unfilled_does_not():
    filled = _ctx({"GND": {"In1.Cu", "F.Cu"}})
    pour, _ = ds.classify_unconnected(UNCONNECTED, filled)
    assert pour == []
    unfilled = _ctx({"GND": {"F.Cu"}}, unfilled={"GND": {"F.Cu"}})
    pour, _ = ds.classify_unconnected(UNCONNECTED, unfilled)
    assert len(pour) == 1 and "unfilled" in pour[0][1]
    # DRC refilled the zones: the saved fill state no longer matters.
    refilled = _ctx({"GND": {"F.Cu"}}, unfilled={"GND": {"F.Cu"}}, refilled=True)
    assert ds.classify_unconnected(UNCONNECTED, refilled)[0] == []


def test_classification_options():
    # finePitchMm 0 drops the pitch condition: the crystal pads become pour-dependent too.
    pour, _ = ds.classify_unconnected(UNCONNECTED, _ctx(), fine_pitch_mm=0)
    assert len(pour) == 2
    # explicit pourNets replace the default (zone nets + ground names)
    pour, _ = ds.classify_unconnected(UNCONNECTED, _ctx(), pour_nets=["+3V3"], fine_pitch_mm=0)
    assert [ds.violation_net(v) for v, _ in pour] == ["+3V3"]
    # far-apart ends are not bridged by a local pour
    pour, _ = ds.classify_unconnected(UNCONNECTED, _ctx(), bridge_mm=0.5)
    assert pour == []
    # without board knowledge, the pitch is unknown: nothing is classified unless finePitchMm=0
    assert ds.classify_unconnected(UNCONNECTED, None)[0] == []
    pour, _ = ds.classify_unconnected(UNCONNECTED, None, fine_pitch_mm=0)
    assert all("known" in why for _, why in pour)


def test_inner_layer_gap_is_not_pour_dependent():
    v = _v(
        "unconnected_items",
        [
            _item("Track [GND] on In2.Cu, length 1 mm", 0, 0),
            _item("Via [GND] on In1.Cu - In2.Cu", 1, 0),
        ],
    )
    assert ds.classify_one(v, _ctx(), fine_pitch_mm=0) is None


def test_summarize_unconnected_shape():
    out = ds.summarize_unconnected(UNCONNECTED, _ctx(), list_pairs=1)
    assert out["total"] == 4
    assert out["byNet"]["GND"] == 2
    assert out["pourDependent"]["count"] == 1 and out["pourDependent"]["byNet"] == {"GND": 1}
    assert out["real"]["count"] == 3
    assert len(out["pairs"]) == 1 and out["pairsOmitted"] == 2
    assert out["pourDependent"]["reasons"]


def test_summarize_report_region_like_drc_sum(tmp_path):
    path = tmp_path / "drc.json"
    path.write_text(json.dumps(REPORT), encoding="utf-8")
    top = ds.summarize_report(str(path), region="y<100", list_pairs=5, ctx=_ctx())
    assert top["unconnected"]["total"] == 3  # the +3V3 gap is on the lower board
    assert top["byType"]["clearance"]["count"] == 1
    assert top["region"] == "y<100"
    bottom = ds.summarize_report(REPORT, region={"x1": 0, "y1": 100, "x2": 400, "y2": 200})
    assert bottom["unconnected"]["byNet"] == {"+3V3": 1}
    assert bottom["bySeverity"]["error"] == 2
    assert len(json.dumps(top)) < 2500


def test_nearest_pitch():
    pts = [("1", 0, 0), ("2", 0.5, 0), ("3", 1.0, 0), ("EP", 0.5, 3)]
    pitch = ds.nearest_pitch(pts)
    assert pitch["1"] == pytest.approx(0.5) and pitch["EP"] == pytest.approx(3.0)


def test_collect_pour_context_duck_typed():
    def zone(net, layers, filled=True, rule=False):
        return SimpleNamespace(
            GetIsRuleArea=lambda: rule,
            GetNetname=lambda: net,
            IsFilled=lambda: filled,
            GetLayerSet=lambda: SimpleNamespace(Seq=lambda: layers),
        )

    def pad(num, x, y):
        return SimpleNamespace(
            GetNumber=lambda: num, GetPosition=lambda: SimpleNamespace(x=x * 1e6, y=y * 1e6)
        )

    names = {0: "F.Cu", 4: "In1.Cu", 2: "B.Cu"}
    fp = SimpleNamespace(Pads=lambda: [pad("10", 0, 0), pad("11", 0.5, 0)])
    board = SimpleNamespace(
        Zones=lambda: [zone("GND", [4]), zone("+3V3", [0], filled=False), zone("", [0], rule=True)],
        GetLayerName=lambda lid: names[lid],
        FindFootprintByReference=lambda ref: fp if ref == "U1" else None,
    )
    ctx = ds.collect_pour_context(board, UNCONNECTED, zones_refilled=False)
    assert ctx.zone_layers["GND"] == {"In1.Cu"}
    assert ctx.unfilled_layers["+3V3"] == {"F.Cu"}
    assert ctx.pad_pitch[("U1", "10")] == pytest.approx(0.5)
    assert ds.collect_pour_context(None) is None
