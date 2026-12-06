"""route_tiers (wishlist Workflow speed #4): tier parsing and net selection (unit), and a real
two-tier run through the interface (KICAD_USE_REAL_PCBNEW=1): a passed tier is kept and locked,
a tier that fails its gate is reverted and stops the run."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import route_tiers as rt  # noqa: E402


def test_parse_tiers_defaults_and_errors():
    tiers = rt.parse_tiers([{"nets": ["A"]}, {"name": "pwr", "classes": ["PWR"], "onFail": "keep"}])
    assert tiers[0]["name"] == "tier1" and tiers[0]["tool"] == "route_nets"
    assert tiers[0]["gate"] == {
        "drc": True,
        "maxOpens": 0,
        "maxVias": None,
        "maxLength": None,
        "boxed": True,
    }
    assert tiers[1]["onFail"] == "keep"
    for bad, why in [
        ([], "non-empty"),
        ([{"name": "x"}], "give nets"),
        ([{"nets": ["A"], "tool": "delete_trace"}], "not a routing tool"),
        ([{"nets": ["A"], "gate": {"maxVia": 3}}], "unknown gate keys"),
        ([{"nets": ["A"], "name": "t"}, {"nets": ["B"], "name": "t"}], "used twice"),
        ([{"nets": ["A"], "onFail": "ignore"}], "onFail"),
    ]:
        with pytest.raises(ValueError, match=why):
            rt.parse_tiers(bad)
    # async / notifyFile belong to route_tiers, not to the tier's tool
    t = rt.parse_tiers([{"nets": ["A"], "params": {"async": True, "maxSeconds": 9}}])[0]
    assert t["params"] == {"maxSeconds": 9}


def test_tier_nets_union_and_misses():
    tier = rt.parse_tiers(
        [{"nets": ["CLK", "NOPE"], "classes": ["USB", "HV"], "globs": ["SPI_*", "I2C_*"]}]
    )[0]
    all_nets = ["CLK", "USB_DP", "USB_DM", "SPI_MOSI", "SPI_SCK", "GND"]
    cls = {"USB_DP": "USB", "USB_DM": "USB"}
    nets, missing = rt.tier_nets(tier, all_nets, lambda n: cls.get(n, "Default"))
    assert nets == ["CLK", "SPI_MOSI", "SPI_SCK", "USB_DM", "USB_DP"]
    assert missing == ["NOPE", "class HV", "glob I2C_*"]


# --------------------------------------------------------------------------- real pcbnew


@pytest.fixture
def board_file(tmp_path):
    """50 x 30 mm, 2 layers: R1-R2 on SIG_A (y 10), R3-R4 on SIG_B (y 20), the other pads GND."""
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")
    pytest.importorskip("shapely")
    import pcbnew

    from utils.footprint_swap import load_library_footprint

    lib = None
    for base in [
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
    ]:
        if base and (Path(base) / "Resistor_SMD.pretty").is_dir():
            lib = Path(base) / "Resistor_SMD.pretty"
    if lib is None:
        pytest.skip("KiCad footprint library Resistor_SMD not found")

    def v(x, y):
        return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, 50, 0), (50, 0, 50, 30), (50, 30, 0, 30), (0, 30, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(v(x1, y1))
        seg.SetEnd(v(x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    for name in ("SIG_A", "SIG_B", "GND"):
        b.Add(pcbnew.NETINFO_ITEM(b, name))
    for ref, x, y, net in [
        ("R1", 10, 10, "SIG_A"),
        ("R2", 40, 10, "SIG_A"),
        ("R3", 10, 20, "SIG_B"),
        ("R4", 40, 20, "SIG_B"),
    ]:
        fp = load_library_footprint(str(lib), "R_0805_2012Metric")
        fp.SetReference(ref)
        fp.SetPosition(v(x, y))
        b.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(
                b.FindNet(net if pad.GetNumber() == ("2" if ref in "R1R3" else "1") else "GND")
            )
    path = tmp_path / "tiers.kicad_pcb"
    project = {
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "clearance": 0.2,
                    "track_width": 0.25,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                }
            ]
        }
    }
    (tmp_path / "tiers.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
    pcbnew.SaveBoard(str(path), b)
    return path


@pytest.mark.integration
@pytest.mark.real_pcbnew
def test_route_tiers_keeps_locks_and_reverts(board_file):
    from kicad_interface import KiCADInterface

    with patch("kicad_interface.USE_IPC_BACKEND", False):
        iface = KiCADInterface()
    assert iface.handle_command("open_board", {"boardPath": str(board_file)}).get("success")
    tiers = [
        {"name": "a", "nets": ["SIG_A"], "params": {"layersAllowed": ["F.Cu"]}},
        {
            "name": "b",
            "globs": ["SIG_B*"],
            "params": {"layersAllowed": ["F.Cu"]},
            "gate": {"maxLength": 1.0},
        },
        {"name": "never", "nets": ["GND"]},
    ]
    dry = iface.handle_command("route_tiers", {"tiers": tiers, "dryRun": True})
    assert dry["success"] and [t["nets"] for t in dry["tiers"]] == [1, 1, 1], dry
    assert dry["tiers"][0]["call"] == "once with nets"

    res = iface.handle_command("route_tiers", {"tiers": tiers, "lockEach": True})
    assert res["success"], res
    a, b = res["tiers"]
    assert a["passed"] and a["kept"] and a["gate"]["opens"] == 0 and a["locked"] > 0, a
    assert b["passed"] is False and b["reverted"] and "length" in b["failures"][0], b
    assert res["stoppedAt"].startswith("tier b") and res["passed"] == 1
    board = iface.board
    sig_a = [t for t in board.GetTracks() if t.GetNetname() == "SIG_A"]
    assert sig_a and all(t.IsLocked() for t in sig_a)
    assert not [t for t in board.GetTracks() if t.GetNetname() == "SIG_B"]
