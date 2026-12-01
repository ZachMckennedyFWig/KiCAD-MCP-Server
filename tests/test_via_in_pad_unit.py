"""Vias in SMD pads (MCP_ISSUES #48) and fab_package's board/gerber fixes (#49, #50),
without KiCad: the detector's geometry and exposed-pad rules, the summaries, the audit /
fix planning, the run_drc / check_standards hooks, and fab_package with a fake kicad-cli."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from utils import via_in_pad as vip  # noqa: E402
from utils.copper_geometry import Shape  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------- geometry


def test_classify_rect_pad():
    pad = Shape("rect", (0.0, 0.0, 1.0, 0.6), ["F.Cu"])
    assert vip.classify(pad, 0.5, 0.3, 0.45, 0.2) == "drillInside"
    assert vip.classify(pad, 0.05, 0.3, 0.45, 0.2) == "touching"  # drill pokes out
    assert vip.classify(pad, -0.2, 0.3, 0.45, 0.2) == "touching"  # copper overlaps only
    assert vip.classify(pad, -0.3, 0.3, 0.45, 0.2) is None


def test_classify_circle_capsule_and_polygon():
    circle = Shape("circle", (0.0, 0.0, 0.5), ["F.Cu"])
    assert vip.classify(circle, 0.3, 0.0, 0.4, 0.3) == "drillInside"  # 0.5 - 0.3 >= 0.15
    assert vip.classify(circle, 0.4, 0.0, 0.4, 0.3) == "touching"
    capsule = Shape("capsule", (0.0, 0.0, 2.0, 0.0, 0.4), ["F.Cu"])
    assert vip.classify(capsule, 1.0, 0.1, 0.45, 0.2) == "drillInside"
    assert vip.classify(capsule, 1.0, 0.35, 0.45, 0.2) == "touching"
    tri = Shape("poly", (((0.0, 0.0), (2.0, 0.0), (0.0, 2.0)),), ["F.Cu"])
    assert vip.classify(tri, 0.5, 0.5, 0.45, 0.2) == "drillInside"
    assert vip.classify(tri, 1.2, 0.75, 0.45, 0.2) == "touching"  # near the hypotenuse
    assert vip.classify(tri, 3.0, 3.0, 0.45, 0.2) is None


def _pads(*specs):
    return [{"number": n, "area": a, "heatsink": h} for n, a, h in specs]


def test_exposed_pad_rules():
    # two-pad passives never have an exposed pad
    assert vip.exposed_pad_reasons(_pads(("1", 1.0, False), ("2", 1.0, False))) == {}
    # SOIC-8: all equal
    assert vip.exposed_pad_reasons(_pads(*[(str(i), 1.0, False) for i in range(1, 9)])) == {}
    # QFN-16 + EP (pad 17, numbered like a pin)
    qfn = _pads(*[(str(i), 0.15, False) for i in range(1, 17)], ("17", 2.8, False))
    out = vip.exposed_pad_reasons(qfn)
    assert list(out) == [16] and "median" in out[16]
    # SOT-223 tab
    sot = _pads(("1", 1.05, False), ("2", 1.05, False), ("3", 1.05, False), ("4", 4.9, False))
    assert list(vip.exposed_pad_reasons(sot)) == [3]
    # KiCad's heatsink property, and an EP-named pad, whatever their size
    assert vip.exposed_pad_reasons(_pads(("1", 1.0, False), ("2", 1.0, True))) == {
        1: "heatsink pad property"
    }
    assert vip.exposed_pad_reasons(_pads(("1", 1.0, False), ("EP", 1.0, False))) == {
        1: "named like an exposed pad"
    }


def _pad(label, net, shape, exposed=None, fp="R_0603"):
    ref, number = label.split(".")
    return {
        "ref": ref,
        "number": number,
        "label": label,
        "net": net,
        "footprint": fp,
        "shapes": [shape],
        "exposed": exposed,
    }


def _via(uuid, x, y, net, layers=("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"), size=0.45, drill=0.2):
    return {
        "uuid": uuid,
        "x": x,
        "y": y,
        "size": size,
        "drill": drill,
        "net": net,
        "layers": set(layers),
        "locked": False,
    }


def test_find_hits_classes_nets_layers_and_exposed():
    pads = [
        _pad("R1.1", "A", Shape("rect", (0, 0, 1, 1), ["F.Cu"])),
        _pad("R1.2", "GND", Shape("rect", (2, 0, 3, 1), ["F.Cu"])),
        _pad("R2.1", "B", Shape("rect", (0, 5, 1, 6), ["B.Cu"])),
        _pad("U1.17", "GND", Shape("rect", (10, 10, 12, 12), ["F.Cu"]), "median", "QFN"),
    ]
    vias = [
        _via("aaaaaaaa-1", 0.5, 0.5, "A"),  # drill inside, same net
        _via("bbbbbbbb-2", 2.05, 0.5, "GND"),  # drill pokes out: touching
        _via("cccccccc-3", 0.5, 5.5, "A"),  # in a pad of B: other net
        _via("dddddddd-4", 0.5, 5.5, "B", layers=("F.Cu", "In1.Cu")),  # blind: not on B.Cu
        _via("eeeeeeee-5", 11, 11, "GND"),  # thermal via in an exposed pad
        _via("ffffffff-6", 20, 20, "A"),  # nowhere near
    ]
    hits, skipped = vip.find_hits(vias, pads)
    assert skipped == 1
    assert [(h["pad"], h["class"], h["sameNet"]) for h in hits] == [
        ("R1.1", "drillInside", True),
        ("R2.1", "drillInside", False),
        ("R1.2", "touching", True),
    ]
    assert hits[0]["layer"] == "F.Cu" and hits[1]["layer"] == "B.Cu"
    c = vip.counts(hits, skipped)
    assert c == {
        "flagged": 3,
        "drillInside": 2,
        "touching": 1,
        "sameNet": 2,
        "otherNet": 1,
        "exposedSkipped": 1,
    }
    hits_all, skipped_all = vip.find_hits(vias, pads, include_exposed=True)
    assert skipped_all == 0 and len(hits_all) == 4
    row = vip.item_row(hits[1])
    assert row["via"] == "cccccccc" and row["padNet"] == "B" and row["at"] == [0.5, 5.5]
    s = vip.summary({"hits": hits, "exposedSkipped": 1})
    assert s["flagged"] == 3 and "fix_via_in_pad" in s["hint"] and "DRC" in s["hint"]
    text = vip.warning_text(s)
    assert text.startswith("3 via(s) in SMD pads (2 with the drill inside the pad, 1 touching")
    assert "another net" in text
    assert vip.warning_text({"flagged": 0}) is None


def test_a_via_over_two_pads_is_one_via():
    pads = [
        _pad("U1.1", "A", Shape("rect", (0, 0, 1, 1), ["F.Cu"])),
        _pad("U1.2", "A", Shape("rect", (1.1, 0, 2.1, 1), ["F.Cu"])),
    ]
    hits, _ = vip.find_hits([_via("v1", 0.8, 0.5, "A", size=0.8)], pads)
    assert len(hits) == 2
    assert vip.via_class(hits) == ("drillInside", True)
    assert vip.counts(hits)["flagged"] == 1


# ---------------------------------------------------------------- audit / fix planning


def _fake_board(zones=()):
    cu = {0: "F.Cu", 1: "In1.Cu", 2: "In2.Cu", 31: "B.Cu"}
    return SimpleNamespace(
        GetEnabledLayers=lambda: SimpleNamespace(CuStack=lambda: list(cu)),
        GetLayerName=lambda lid: cu[lid],
        Zones=lambda: list(zones),
        GetTracks=lambda: [],
    )


def _zone(net, layer_ids):
    return SimpleNamespace(
        GetIsRuleArea=lambda: False,
        GetNetname=lambda: net,
        GetLayerSet=lambda: SimpleNamespace(Contains=lambda lid: lid in layer_ids),
    )


def _hit(via, pad, net, cls, same=True, locked=False, layer="F.Cu", pad_net=None):
    ref, number = pad.split(".")
    return {
        "via": via,
        "x": 1.0,
        "y": 2.0,
        "size": 0.45,
        "drill": 0.2,
        "net": net,
        "locked": locked,
        "pad": pad,
        "ref": ref,
        "number": number,
        "padNet": pad_net or net,
        "footprint": "R_0603",
        "layer": layer,
        "class": cls,
        "sameNet": same,
        "exposed": None,
    }


@pytest.fixture
def cmds(monkeypatch):
    from commands.via_in_pad import ViaInPadCommands

    hits = [
        _hit("11111111-a", "R1.2", "GND", "drillInside"),
        _hit("22222222-b", "R1.1", "SIG", "drillInside"),
        _hit("33333333-c", "R3.1", "SIG", "touching"),
        _hit("44444444-d", "R3.2", "SIG", "drillInside", same=False, pad_net="GND"),
        _hit("55555555-e", "R4.1", "LOCKED", "drillInside", locked=True),
        _hit("66666666-f", "R5.1", "USB_DP", "drillInside"),
    ]
    seen = {}

    def fake_scan(board, include_exposed=False, refs=None, nets=None, region=None, pcbnew=None):
        seen.update(include_exposed=include_exposed, refs=refs, nets=nets, region=region)
        return {"hits": list(hits), "vias": 9, "exposedSkipped": 2}

    monkeypatch.setattr(vip, "scan_board", fake_scan)
    board = _fake_board([_zone("GND", {1})])
    c = ViaInPadCommands(lambda: board)
    c.seen = seen
    return c


def test_audit_reply_is_summary_first(cmds):
    res = cmds.via_in_pad(
        {"limit": 2, "refs": ["R*"], "region": {"x1": 0, "y1": 0, "x2": 5, "y2": 5}}
    )
    assert res["success"], res
    assert cmds.seen["region"] == (0.0, 0.0, 5.0, 5.0) and cmds.seen["refs"] == ["R*"]
    assert res["counts"]["flagged"] == 6 and res["counts"]["viasScanned"] == 9
    assert res["counts"]["otherNet"] == 1 and res["counts"]["exposedSkipped"] == 2
    assert res["itemsCount"] == 6 and len(res["items"]) == 2 and res["itemsTruncated"]
    assert res["byFootprint"] == {"R_0603": 6}
    assert "another net's pad" in res["message"]
    # Wishlist fab-options note: the same-net leftovers and POFV with its cost.
    option = res["fabOption"]
    assert option["vias"] == 5 and len(option["leftovers"]) == 2
    assert option["leftoversCount"] == 5 and "POFV" in option["option"]
    bad = cmds.via_in_pad({"region": {"x1": 0, "y1": 0}})
    assert bad["success"] is False and "region" in bad["errorDetails"]


def test_fix_dry_run_plans_and_skips_with_reasons(cmds):
    res = cmds.fix_via_in_pad(
        {"dryRun": True, "keepLocked": True, "skipNets": ["USB_*"], "includeExposedPads": True}
    )
    assert res["success"] and res["dryRun"] and res["_skipAutoSave"], res
    assert cmds.seen["include_exposed"] is True
    plans = {r["pad"]: r["plan"] for r in res["planned"]}
    # GND has a zone on In1 (not the pad's layer): plane via first; SIG is routed
    assert plans == {"R1.2": "planeVia, else route", "R1.1": "route"}
    reasons = {r["pad"]: r["reason"] for r in res["skipped"]}
    assert reasons["R3.1"].startswith("touching only")
    assert reasons["R3.2"].startswith("otherNet")
    assert reasons["R4.1"] == "locked (keepLocked)"
    assert reasons["R5.1"] == "net in skipNets"
    assert res["counts"] == {"flagged": 6, "fixed": 0, "restored": 0, "skipped": 4, "planned": 2}
    # includeTouching plans the touching one too
    res = cmds.fix_via_in_pad({"dryRun": True, "includeTouching": True})
    assert {r["pad"] for r in res["planned"]} >= {"R3.1", "R4.1", "R5.1"}


def test_fix_validates_numbers(cmds):
    res = cmds.fix_via_in_pad({"maxRouteMm": -1})
    assert res["success"] is False and "maxRouteMm" in res["errorDetails"]


# ---------------------------------------------------------------- run_drc / standards hooks


def test_run_drc_adds_the_count_to_the_summary(monkeypatch):
    from commands.design_rules import DesignRuleCommands

    hits = [_hit("v1", "R1.1", "A", "drillInside"), _hit("v2", "R2.1", "A", "touching")]
    monkeypatch.setattr(vip, "scan_board", lambda board: {"hits": hits, "exposedSkipped": 0})
    cmds = DesignRuleCommands.__new__(DesignRuleCommands)
    cmds.board = object()
    response = {"message": "Found 0 DRC violations", "summary": {"total": 0}}
    cmds._add_via_in_pad(response)
    assert response["summary"]["viaInPad"]["flagged"] == 2
    assert response["summary"]["total"] == 0
    assert response["message"].endswith("; 2 via(s) in SMD pads (1 drill inside)")

    def boom(board):
        raise AttributeError("no board")

    monkeypatch.setattr(vip, "scan_board", boom)
    response = {"message": "m", "summary": {"total": 0}}
    cmds._add_via_in_pad(response)
    assert response == {"message": "m", "summary": {"total": 0}}


def test_standards_no_via_in_pad(monkeypatch):
    from commands.standards import check_via_in_pad

    hits = [
        _hit("v1", "R1.1", "A", "drillInside"),
        _hit("v2", "R2.1", "A", "touching"),
        _hit("v3", "R3.2", "A", "drillInside", same=False, pad_net="GND"),
    ]
    monkeypatch.setattr(vip, "scan_board", lambda board, include_exposed=False: {"hits": hits})
    out = check_via_in_pad(object(), True)
    assert [v["type"] for v in out] == ["via_in_pad", "via_in_pad"]
    assert "short" in out[1]["message"] and out[0]["items"][1]["description"].startswith("Pad 1")
    out = check_via_in_pad(object(), {"touching": True, "severity": "warning"})
    assert len(out) == 3 and {v["severity"] for v in out} == {"warning"}
    assert check_via_in_pad(object(), False) == []


# ---------------------------------------------------------------- fab_package #49 / #50


def _project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    for ext in (".kicad_pro", ".kicad_sch", ".kicad_pcb"):
        (proj / f"BC{ext}").write_text("{}" if ext == ".kicad_pro" else "(kicad_x)")
    (proj / "panel").mkdir()
    (proj / "panel" / "BC_Panel.kicad_pcb").write_text("(kicad_pcb)")
    return proj


def test_explicit_board_path_wins_over_the_project(tmp_path):
    from commands.fab_package import _resolve_inputs
    from commands.project_status import resolve_project_files

    proj = _project(tmp_path)
    panel = proj / "panel" / "BC_Panel.kicad_pcb"
    files = resolve_project_files(str(proj / "BC.kicad_pro"), str(panel))
    assert Path(files["board"]) == panel
    assert Path(files["schematic"]) == proj / "BC.kicad_sch"
    # without boardPath the project's own board is still found
    assert Path(resolve_project_files(str(proj), None)["board"]) == proj / "BC.kicad_pcb"
    board, root, project = _resolve_inputs(
        {"boardPath": str(panel), "projectPath": str(proj / "BC.kicad_pro")}
    )
    assert board == panel.resolve()
    assert root is not None and root.name == "BC.kicad_sch"
    assert Path(project) == proj / "BC.kicad_pro"
    with pytest.raises(FileNotFoundError, match="Board not found"):
        _resolve_inputs({"boardPath": str(proj / "nope.kicad_pcb"), "projectPath": str(proj)})


@pytest.fixture
def fake_cli(monkeypatch):
    """kicad-cli stand-in: gerbers/drill/pos write files named after the board stem."""
    import commands.fab_package as fp
    import utils.kicad_cli as kc

    monkeypatch.setattr(kc, "resolve_kicad_cli", lambda: "kicad-cli")
    calls = []

    def run(cmd, timeout):
        calls.append(cmd)
        stem = Path(cmd[-1]).stem
        out = cmd[cmd.index("--output") + 1]
        if cmd[3] == "gerbers":
            for name in (f"{stem}-F_Cu.gtl", f"{stem}-B_Cu.gbl", f"{stem}-job.gbrjob"):
                Path(out, name).write_text("G04*")
        elif cmd[3] == "drill":
            for name in (f"{stem}-PTH.drl", f"{stem}-NPTH.drl"):
                Path(out, name).write_text("M48")
        elif cmd[3] == "pos":
            Path(out).write_text("Ref,Val,Package,PosX,PosY,Rot,Side\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(fp, "_run", run)
    monkeypatch.setattr(
        fp,
        "via_in_pad_check",
        lambda board: {
            "flagged": 2,
            "drillInside": 2,
            "touching": 0,
            "warning": "2 via(s) in SMD pads (2 with the drill inside the pad): ...",
        },
    )
    return calls


def _package(board: Path, out: Path):
    from commands.fab_package import fab_package

    return fab_package(
        {
            "boardPath": str(board),
            "outputDir": str(out),
            "options": {"runChecks": False, "persist": False},
        }
    )


def test_only_this_runs_gerbers_are_zipped_and_counted(tmp_path, fake_cli):
    board = tmp_path / "BC_Player.kicad_pcb"
    board.write_text("(kicad_pcb)")
    out = tmp_path / "outputs"
    (out / "gerbers").mkdir(parents=True)
    stale = out / "gerbers" / "BC_Panel-F_Cu.gtl"  # left by some earlier export
    stale.write_text("old")
    res = _package(board, out)
    assert res["success"], res
    assert res["message"].startswith("Fab package for BC_Player.kicad_pcb in ")
    names = set(zipfile.ZipFile(res["files"]["gerberZip"]).namelist())
    assert names == {
        "BC_Player-F_Cu.gtl",
        "BC_Player-B_Cu.gbl",
        "BC_Player-job.gbrjob",
        "BC_Player-PTH.drl",
        "BC_Player-NPTH.drl",
    }
    assert res["counts"]["gerberFiles"] == 3 and res["counts"]["drillFiles"] == 2
    assert stale.is_file()  # not ours: never deleted, only named
    assert any("BC_Panel-F_Cu.gtl" in w and "not zipped" in w for w in res["warnings"])
    # no staging folder is left behind
    assert [p.name for p in out.iterdir() if p.name.startswith(".fab_plot_")] == []
    # the via-in-pad check is counted and warned about, not a blocker
    assert res["counts"]["viaInPad"] == 2 and "2 via(s) in SMD pads" in res["message"]
    assert any(w.startswith("2 via(s) in SMD pads") for w in res["warnings"])
    assert res["checks"]["viaInPad"]["flagged"] == 2
    assert res["readyToOrder"] is True


def test_a_later_run_replaces_the_files_earlier_runs_wrote(tmp_path, fake_cli):
    panel = tmp_path / "BC_Panel.kicad_pcb"
    panel.write_text("(kicad_pcb)")
    board = tmp_path / "BC_Player.kicad_pcb"
    board.write_text("(kicad_pcb)")
    out = tmp_path / "outputs"
    first = _package(panel, out)
    assert first["success"] and first["counts"]["gerberFiles"] == 3
    manifest = json.loads((out / "gerbers" / ".fab_package_files.json").read_text())
    assert manifest["board"] == "BC_Panel" and len(manifest["files"]) == 5
    second = _package(board, out)
    assert second["success"], second
    left = sorted(p.name for p in (out / "gerbers").iterdir() if not p.name.startswith("."))
    assert left == sorted(second["files"]["gerberFiles"])
    assert all(n.startswith("BC_Player-") for n in left)
    assert not any("not zipped" in w for w in second["warnings"])
    assert second["counts"]["gerberFiles"] == 3
