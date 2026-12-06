"""panelize: outline seams, ignoreNets, split mode, provenance and rebuild_panel
(MCP_ISSUES #133, #139). Real pcbnew: KICAD_USE_REAL_PCBNEW=1."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _poly(pcbnew, board, pts):
    for a, b in zip(pts, pts[1:] + pts[:1]):
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(_v(pcbnew, *a))
        s.SetEnd(_v(pcbnew, *b))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(pcbnew.FromMM(0.1))
        board.Add(s)


def _rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _net(pcbnew, board, name):
    nets = board.GetNetsByName()
    if name in nets:
        return nets[name]
    item = pcbnew.NETINFO_ITEM(board, name)
    board.Add(item)
    return item


def _resistor(pcbnew, board, ref, x, y, value="10k"):
    from test_placement_real import _lib
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(_lib("Resistor_SMD"), "R_0603_1608Metric")
    fp.SetReference(ref)
    fp.SetValue(value)
    fp.SetPosition(_v(pcbnew, x, y))
    board.Add(fp)
    return fp


def _via(pcbnew, board, x, y, net="GND"):
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(_v(pcbnew, x, y))
    via.SetWidth(pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetNet(_net(pcbnew, board, net))
    board.Add(via)
    return via


def _track(pcbnew, board, a, b, net="SIG"):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(0.25))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(_net(pcbnew, board, net))
    board.Add(t)


def _save(pcbnew, board, path):
    pcbnew.SaveBoard(str(path), board)
    return path


def test_seam_from_facing_edges_not_bboxes(pcbnew, tmp_path):
    """Board B has a tab sticking 3.8 mm up past its main edge (#133: v3's thumbwheel)."""
    from commands.panelize import PanelCommands
    from commands import placement_board as pbm

    a = pcbnew.BOARD()
    _poly(pcbnew, a, _rect(0, 0, 50, 30))
    _resistor(pcbnew, a, "R1", 10, 10)
    pa = _save(pcbnew, a, tmp_path / "a.kicad_pcb")
    b = pcbnew.BOARD()
    # main body y 3.8..27.8, a 6 mm wide tab up to y 0 at x 20..26
    _poly(
        pcbnew,
        b,
        [(0, 3.8), (20, 3.8), (20, 0), (26, 0), (26, 3.8), (50, 3.8), (50, 27.8), (0, 27.8)],
    )
    _resistor(pcbnew, b, "R1", 10, 15)
    pb_ = _save(pcbnew, b, tmp_path / "b.kicad_pcb")
    out = tmp_path / "panel.kicad_pcb"
    res = PanelCommands(lambda: None).panelize(
        {
            "boards": [{"path": str(pa), "x": 0, "y": 0}, {"path": str(pb_), "x": 0, "y": 32.2}],
            "output": str(out),
        }
    )
    assert res["success"], res
    assert res["seamSource"] == "outline"
    edges = sorted(tuple(s["seam"]["edges"]) for s in res["seams"])
    assert (30.0, 36.0) in edges, edges
    assert res["tabs"] >= 2
    assert len(pbm.outline(pcbnew.LoadBoard(str(out)))) == 1


def test_ignore_nets_removes_stitching_vias_in_tabs(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    a = pcbnew.BOARD()
    _poly(pcbnew, a, _rect(0, 0, 50, 30))
    for x in range(3, 50, 4):  # a GND stitching row along the bottom edge
        _via(pcbnew, a, x, 29.4)
    pa = _save(pcbnew, a, tmp_path / "a.kicad_pcb")
    b = pcbnew.BOARD()
    _poly(pcbnew, b, _rect(0, 0, 50, 30))
    pb_ = _save(pcbnew, b, tmp_path / "b.kicad_pcb")
    boards = [{"path": str(pa), "x": 0, "y": 0}, {"path": str(pb_), "x": 0, "y": 32}]
    cmd = PanelCommands(lambda: None)
    blocked = cmd.panelize({"boards": boards, "output": str(tmp_path / "p1.kicad_pcb")})
    assert blocked["success"]
    assert blocked["tabs"] == 0 and "NOT JOINED" in blocked["message"]
    freed = cmd.panelize(
        {"boards": boards, "output": str(tmp_path / "p2.kicad_pcb"), "ignoreNets": ["GND"]}
    )
    assert freed["success"], freed
    assert freed["tabs"] >= 2
    assert freed["removedForTabsCount"] >= 1
    panel = pcbnew.LoadBoard(str(tmp_path / "p2.kicad_pcb"))
    vias = [t for t in panel.GetTracks() if t.GetClass() == "PCB_VIA"]
    assert len(vias) == 12 - freed["removedForTabsCount"]


def _design(pcbnew, tmp_path):
    d = pcbnew.BOARD()
    _poly(pcbnew, d, _rect(0, 0, 30, 20))
    _poly(pcbnew, d, _rect(0, 60, 30, 80))
    _resistor(pcbnew, d, "R1", 10, 10, "10k")
    _resistor(pcbnew, d, "R2", 10, 70, "1k")
    _track(pcbnew, d, (5, 5), (20, 5), "SIG")
    _track(pcbnew, d, (5, 65), (20, 65), "OTHER")
    return _save(pcbnew, d, tmp_path / "design.kicad_pcb")


def test_split_mode_provenance_staleness_and_rebuild(pcbnew, tmp_path):
    from commands.panelize import PanelCommands, panel_staleness

    design = _design(pcbnew, tmp_path)
    out = tmp_path / "panel" / "p.kicad_pcb"
    out.parent.mkdir()
    cmd = PanelCommands(lambda: None)
    res = cmd.panelize(
        {
            "split": {"source": str(design), "names": ["main", "ui"]},
            "boards": [
                {"outline": "main", "x": 0, "y": 0},
                {"outline": "ui", "x": 0, "y": 22},
            ],
            "output": str(out),
        }
    )
    assert res["success"], res
    pieces = {Path(p["path"]).stem: p for p in res["split"]["pieces"]}
    assert set(pieces) == {"main", "ui"}
    main = pcbnew.LoadBoard(pieces["main"]["path"])
    assert [f.GetReference() for f in main.GetFootprints()] == ["R1"]
    assert len(list(main.GetTracks())) == 1
    panel = pcbnew.LoadBoard(str(out))
    assert sorted(
        f.GetReference() for f in panel.GetFootprints() if f.GetReference()[:1] == "R"
    ) == [
        "R1",
        "R2",
    ]
    rec = json.loads((out.parent / "p.kicad_mcp.json").read_text())["panel"]
    assert rec["recipe"]["split"]["names"] == ["main", "ui"]
    assert [s["role"] for s in rec["sources"]] == ["design", "split piece", "split piece"]
    assert panel_staleness(str(out))["stale"] is False

    # The design board changes after panelize: R1's value -> stale, with a field diff.
    text = design.read_text(encoding="utf-8")
    design.write_text(text.replace('"Value" "10k"', '"Value" "22k"'), encoding="utf-8")
    st = panel_staleness(str(out))
    assert st["stale"] and "rebuild_panel" in st["message"]
    diff = [s for s in st["sources"] if s["role"] == "design"][0]["diff"]
    assert diff["fields"][0] == {"ref": "R1", "field": "value", "old": "10k", "new": "22k"}

    dry = cmd.rebuild_panel({"boardPath": str(out), "dryRun": True})
    assert dry["success"] and dry["staleness"]["stale"]
    again = cmd.rebuild_panel({"boardPath": str(out)})
    assert again["success"] and again["wasStale"], again
    assert panel_staleness(str(out))["stale"] is False
    values = {f.GetReference(): f.GetValue() for f in pcbnew.LoadBoard(str(out)).GetFootprints()}
    assert values["R1"] == "22k"


def test_split_only_and_errors(pcbnew, tmp_path):
    from commands.panelize import PanelCommands

    design = _design(pcbnew, tmp_path)
    cmd = PanelCommands(lambda: None)
    res = cmd.panelize({"split": {"source": str(design)}, "splitOnly": True})
    assert res["success"] and len(res["pieces"]) == 2
    assert Path(res["pieces"][0]["path"]).name == "design_1.kicad_pcb"
    again = cmd.panelize({"split": {"source": str(design)}, "splitOnly": True})
    assert not again["success"] and "exists" in again["message"]
    single = tmp_path / "single.kicad_pcb"
    b = pcbnew.BOARD()
    _poly(pcbnew, b, _rect(0, 0, 10, 10))
    _save(pcbnew, b, single)
    bad = cmd.panelize({"split": {"source": str(single)}, "splitOnly": True})
    assert not bad["success"] and "nothing to split" in bad["message"]
    assert not cmd.rebuild_panel({"boardPath": str(single)})["success"]


def test_fab_outline_check_counts_unjoined_outlines(pcbnew, tmp_path):
    """fab_package's outline check (MCP_ISSUES #132) on real boards."""
    from commands.fab_package import outline_check

    two = outline_check(_design(pcbnew, tmp_path))
    assert two["count"] == 2 and two["separate"] and "Panelize first" in two["message"]
    single = tmp_path / "single.kicad_pcb"
    b = pcbnew.BOARD()
    _poly(pcbnew, b, _rect(0, 0, 10, 10))
    _save(pcbnew, b, single)
    one = outline_check(single)
    assert one["count"] == 1 and not one["separate"]
