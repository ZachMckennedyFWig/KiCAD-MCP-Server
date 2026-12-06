"""Real-pcbnew test of route_power_tree (Workflow speed #8): a 3-pad VBUS tree routed through
the interface's route_connection, trunk wider than the branch.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad 10 with the stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_power_tree_real.py
"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")
    pytest.importorskip("shapely")


def _lib(name: str) -> Path:
    for base in [
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    ]:
        if base and (Path(base) / f"{name}.pretty").is_dir():
            return Path(base) / f"{name}.pretty"
    pytest.skip(f"KiCad footprint library {name} not found")


PROJECT = {
    "net_settings": {
        "classes": [
            {
                "name": "Default",
                "clearance": 0.2,
                "track_width": 0.2,
                "via_diameter": 0.5,
                "via_drill": 0.25,
            },
            {
                "name": "PWR_HI",
                "clearance": 0.2,
                "track_width": 0.3,
                "via_diameter": 0.8,
                "via_drill": 0.4,
            },
        ],
        "netclass_patterns": [{"netclass": "PWR_HI", "pattern": "VBUS"}],
    }
}


@pytest.fixture
def board_file(tmp_path):
    """60 x 40 mm, 2 layers: R1 (source, VBUS on pad 2) at (10, 20), R2 at (45, 20) and R3 at
    (30, 32), VBUS on pad 1; the other pads GND. No copper."""
    import pcbnew

    from utils.footprint_swap import load_library_footprint

    def v(x, y):
        return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, 60, 0), (60, 0, 60, 40), (60, 40, 0, 40), (0, 40, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(v(x1, y1))
        seg.SetEnd(v(x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    for name in ("VBUS", "GND"):
        b.Add(pcbnew.NETINFO_ITEM(b, name))
    for ref, x, y, num in [("R1", 10, 20, "2"), ("R2", 45, 20, "1"), ("R3", 30, 32, "1")]:
        fp = load_library_footprint(str(_lib("Resistor_SMD")), "R_1206_3216Metric")
        fp.SetReference(ref)
        fp.SetPosition(v(x, y))
        b.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(b.FindNet("VBUS" if pad.GetNumber() == num else "GND"))
    path = tmp_path / "tree.kicad_pcb"
    (tmp_path / "tree.kicad_pro").write_text(json.dumps(PROJECT), encoding="utf-8")
    pcbnew.SaveBoard(str(path), b)
    return path


PATHS = [
    {"net": "VBUS", "from": "R1.2", "to": "R2.1", "amps": 2.0},
    {"net": "VBUS", "from": "R1.2", "to": "R3.1", "amps": 0.2},
]


def test_route_power_tree_trunk_and_branch(board_file):
    import pcbnew

    from commands.power_tree import power_tree_routes
    from kicad_interface import KiCADInterface

    with patch("kicad_interface.USE_IPC_BACKEND", False):
        iface = KiCADInterface()
    assert iface.handle_command("open_board", {"boardPath": str(board_file)}).get("success")
    run = power_tree_routes(iface)["route_power_tree"]

    dry = run({"net": "VBUS", "paths": PATHS, "dryRun": True})
    assert dry["success"] and dry["source"] == "R1.2" and dry["opens"] == 2, dry
    assert dry["minWidth"] == pytest.approx(0.3)
    assert not [t for t in iface.board.GetTracks()]

    res = run({"net": "VBUS", "paths": PATHS, "trunkWidth": 0.8, "layers": ["F.Cu"]})
    assert res["success"], res
    assert res["opens"] == {"before": 2, "after": 0}, res
    rows = {r["label"]: r for r in res["edges"]}
    assert rows["R2.1"]["role"] == "trunk" and rows["R2.1"]["status"] == "routed"
    assert rows["R2.1"]["width"] == pytest.approx(0.8)
    # R3 taps the trunk: routed to R1.2, it lands on the trunk copper ~12 mm away
    assert rows["R3.1"]["tap"] == "R2.1" and rows["R3.1"]["role"] == "branch"
    assert rows["R3.1"]["status"] == "routed" and rows["R3.1"]["routedMm"] < 16, rows["R3.1"]
    assert rows["R3.1"]["landedOn"]["layer"] == "F.Cu"
    widths = sorted({round(pcbnew.ToMM(t.GetWidth()), 3) for t in iface.board.GetTracks()})
    assert widths[-1] == pytest.approx(0.8) and widths[0] == pytest.approx(0.3), widths
