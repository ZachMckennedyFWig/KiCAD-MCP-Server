from utils import mcp_project_settings as mps
from utils.summarize import group_counts, resolve_limit, summarize_items


def test_summarize_items_counts_and_truncates():
    out = summarize_items(range(25), limit=3, key="nets")
    assert out == {"netsCount": 25, "nets": [0, 1, 2], "netsTruncated": True}


def test_resolve_limit_detail_full_is_unlimited():
    assert resolve_limit({"detail": "full"}) is None
    assert resolve_limit({"limit": 5}) == 5
    assert resolve_limit({}) == 10


def test_group_counts_largest_first():
    assert group_counts(["GND", "A", "GND"], lambda x: x) == {"GND": 2, "A": 1}


def test_project_settings_roundtrip(tmp_path):
    pcb = tmp_path / "demo.kicad_pcb"
    assert mps.load(str(pcb)) == {}
    mps.update(str(pcb), "neckDown", {"PWR": {"width": 0.2, "clearance": 0.15, "withinMm": 1.0}})
    assert (tmp_path / "demo.kicad_mcp.json").is_file()
    assert mps.neck_down(str(tmp_path / "demo.kicad_pro"))["PWR"]["width"] == 0.2
