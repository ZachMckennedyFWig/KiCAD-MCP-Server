"""Order stage: persisted fab options, outline/panel blockers, the last-package record,
buy_list and order_check (MCP_ISSUES #132, #139; wishlist #25, #26, #28).

No network (live stock is a fake), no kicad-cli (a fake runner), no pcbnew (the outline
check is replaced where a board outline matters)."""

from __future__ import annotations

import csv
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands import fab_package as fp_mod  # noqa: E402
from commands import order_tools  # noqa: E402
from utils import mcp_project_settings  # noqa: E402

pytestmark = pytest.mark.unit

NOW = time.strftime("%Y-%m-%dT%H:%M:%S")


def _fake_live(stock=None, not_listed=()):
    stock = stock or {}

    def fn(lcscs):
        parts = {}
        for c in lcscs:
            if c in not_listed:
                continue
            parts[c] = {
                "lcsc": c,
                "stock": stock.get(c, 1000),
                "libraryType": "basic",
                "prices": [{"qty": 1, "price": 0.5}, {"qty": 10, "price": 0.25}],
                "mfr": f"MFR{c}",
                "description": "",
            }
        return {
            "source": "jlc-live",
            "fetchedAt": time.strftime("%Y-%m-%dT%H:%M"),
            "parts": parts,
            "notListed": [c for c in lcscs if c in not_listed],
            "errors": {},
        }

    return fn


# --------------------------------------------------------------------------- #
# fab_package: persisted options (#25), outline/panel blockers (#132/#139), record (#28)
# --------------------------------------------------------------------------- #


def test_merged_settings_reuses_saved_order_options(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    opts = {"handSolder": ["J1", "J2"], "boards": 3, "offBoardItems": [{"item": "cable"}]}
    fp_mod.merged_settings(board, opts, persist=True)
    saved = mcp_project_settings.load(str(board))["fabPackage"]
    assert saved["handSolder"] == ["J1", "J2"] and saved["boards"] == 3
    assert "_reused" not in saved
    _, fab, _, _ = fp_mod.merged_settings(board, {}, persist=True)
    assert set(fab["_reused"]) == {"handSolder", "boards", "offBoardItems"}
    msg = fp_mod.reused_message(fab["_reused"], fab, board)
    assert "handSolder [J1, J2]" in msg and "boards 3" in msg
    _, fab, _, _ = fp_mod.merged_settings(board, {"handSolder": []}, persist=True)
    assert "handSolder" not in fab["_reused"]
    assert mcp_project_settings.load(str(board))["fabPackage"]["handSolder"] == []


def test_outline_check_with_a_fake_loader(monkeypatch):
    from utils import board_outlines as bo

    class Outline:
        def __init__(self, bbox):
            self.bbox = bbox

    monkeypatch.setattr(bo, "board_outlines", lambda b, *a: b)
    one = fp_mod.outline_check(Path("x"), load=lambda p: [Outline((0, 0, 10, 10))])
    assert one["count"] == 1 and not one["separate"]
    two = fp_mod.outline_check(
        Path("x"), load=lambda p: [Outline((0, 0, 10, 10)), Outline((0, 20, 9, 30))]
    )
    assert two["separate"] and "Panelize first" in two["message"]


def test_blockers_name_separate_outlines_stale_panel_and_the_stock_date():
    fees = {
        "totals": {"stockShort": 2},
        "stock": {"verdict": "2 short (JLC live 2026-12-06T10:00)"},
    }
    checks = {
        "outlines": {"separate": True, "count": 2},
        "panel": {"stale": True, "message": "stale"},
    }
    out = fp_mod._blockers(None, checks, fees)
    assert "2 BOM line(s) short on stock (JLC live 2026-12-06T10:00)" in out
    assert any("2 separate board outlines" in b for b in out)
    assert any("rebuild_panel" in b for b in out)
    checks["outlines"]["allowed"] = True
    assert not any("separate" in b for b in fp_mod._blockers(None, checks, fees))


def test_panel_check_reads_the_panel_record(tmp_path):
    pytest.importorskip("commands.panelize")
    src = tmp_path / "a.kicad_pcb"
    src.write_text("(kicad_pcb)", encoding="utf-8")
    panel = tmp_path / "p.kicad_pcb"
    panel.write_text("(kicad_pcb)", encoding="utf-8")
    assert fp_mod.panel_check(panel) is None
    from utils.board_signature import file_sha256

    rec = {"sources": [{"path": str(src), "role": "board", "sha256": file_sha256(str(src))}]}
    mcp_project_settings.update(str(panel), "panel", rec)
    assert fp_mod.panel_check(panel)["stale"] is False
    src.write_text("(kicad_pcb (version 2))", encoding="utf-8")
    assert fp_mod.panel_check(panel)["stale"] is True


def test_fab_package_records_the_run_and_reuses_hand_solder(tmp_path, monkeypatch):
    from test_fab_package_jlc import NETLIST, _fake_project, _fake_run
    from test_jlc_sourcing import make_v2_db

    from commands import jlc_live
    from utils import kicad_cli

    proj = _fake_project(tmp_path)
    monkeypatch.setattr(fp_mod, "_run", _fake_run)
    monkeypatch.setattr(fp_mod, "export_netlist_xml", lambda cli, sch, t: NETLIST)
    monkeypatch.setattr(kicad_cli, "resolve_kicad_cli", lambda: "kicad-cli")
    monkeypatch.setattr(jlc_live, "live_parts", _fake_live({"C99020": 0}))
    db = make_v2_db(tmp_path / "cdfer.sqlite3")
    board = proj / "demo.kicad_pcb"
    base = {"boardPath": str(board), "outputDir": str(tmp_path / "out")}
    res = fp_mod.fab_package(
        dict(
            base,
            options={
                "dbPath": str(db),
                "crossBoardNets": [["J701", "J801"]],
                "handSolder": ["R2"],
                "boards": 3,
                "liveStock": True,
            },
        )
    )
    assert res["success"], res
    last = mcp_project_settings.load(str(board))["jlcLastPackage"]
    assert last["stock"]["source"] == "live" and "JLC live" in last["stock"]["verdict"]
    assert last["fees"]["stockShort"] == 1  # the live answer said C99020 is out
    assert any("short on stock (JLC live" in b for b in last["blockers"])
    assert last["readyToOrder"] is False and os.path.isfile(last["handSolderCsv"])
    assert last["handSolderLines"] == 1

    again = fp_mod.fab_package(dict(base, options={"dbPath": str(db)}))
    assert again["success"], again
    warn = " ".join(again["warnings"])
    assert "Reused options" in warn and "handSolder [R2]" in warn and "boards 3" in warn
    rep = json.loads(Path(again["files"]["report"]).read_text(encoding="utf-8"))
    assert rep["settings"]["handSolder"] == ["R2"] and rep["settings"]["boards"] == 3
    stock = mcp_project_settings.load(str(board))["jlcLastPackage"]["stock"]
    assert stock["source"] == "catalog"  # no liveStock this time: not a current check

    # buy_list from the recorded hand-solder CSV plus an off-board item (#26)
    buy = order_tools.buy_list(
        {
            "boardPath": str(board),
            "offBoardItems": [{"item": "ribbon cable 10p", "where": "Digikey", "qtyPerSet": 2}],
        },
        live_fn=_fake_live(),
    )
    assert buy["success"], buy
    assert buy["counts"] == {"lines": 2, "lcscCart": 1, "unsourced": 0, "cartCost": 2.0}
    with open(buy["files"]["lcscCart"], newline="", encoding="utf-8") as fh:
        cart = list(csv.reader(fh))
    assert cart == [["LCSC Part Number", "Quantity", "Customer Remarks"], ["C25804", "4", "R2"]]
    fab = mcp_project_settings.load(str(board))["fabPackage"]
    assert fab["offBoardItems"][0]["where"] == "Digikey"


# --------------------------------------------------------------------------- #
# buy_list (#26)
# --------------------------------------------------------------------------- #


def _hand_csv(path: Path) -> Path:
    rows = [
        ["Comment", "Designator", "Footprint", "LCSC Part #", "Qty per board", "Note"],
        ["STM32", "U1", "LQFP-100", "C114409", "1", ""],
        ["Knob", "SW1,SW2", "Encoder", "C9006", "2", ""],
        ["Odd", "J9", "Conn", "C1", "1", ""],
        ["Spare", "R9", "R_0603", "C25804", "1", "DNP (not fitted in this variant)"],
    ]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(rows)
    return path


def test_buy_list_quantities_verdicts_and_cart(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    hand = _hand_csv(tmp_path / "hand.csv")
    mcp_project_settings.update(
        str(board),
        "fabPackage",
        {"boards": 5, "offBoardItems": [{"item": "AA battery holder"}]},
    )
    res = order_tools.buy_list(
        {"boardPath": str(board), "handSolderCsv": str(hand), "detail": "full"},
        live_fn=_fake_live({"C114409": 0}, not_listed=("C1",)),
    )
    assert res["success"], res
    by = {(r["lcsc"] or r["item"]): r for r in res["lines"]}
    assert by["C114409"]["buy"] == 6 and by["C114409"]["verdict"].startswith("SHORT")
    assert by["C9006"]["buy"] == 11 and by["C9006"]["verdict"] == "ok (LCSC)"
    assert by["C9006"]["lineCost"] == 2.75
    assert by["C1"]["verdict"].startswith("UNSOURCED: not listed")
    assert by["C25804"]["buy"] == 0 and by["C25804"]["sourced"]
    assert by["AA battery holder"]["verdict"].startswith("UNSOURCED: no LCSC")
    assert res["counts"]["unsourced"] == 3 and res["counts"]["lcscCart"] == 1
    assert "3 unsourced" in res["message"]
    rec = mcp_project_settings.load(str(board))["jlcBuyList"]
    assert set(rec["unsourced"]) == {"C114409", "C1", "AA battery holder"}
    with open(res["files"]["buyList"], newline="", encoding="utf-8") as fh:
        assert len(list(csv.reader(fh))) == 6


def test_buy_list_errors_and_nothing_to_buy(tmp_path):
    assert not order_tools.buy_list({"boardPath": str(tmp_path / "missing.kicad_pcb")})["success"]
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    bad = order_tools.buy_list({"boardPath": str(board), "offBoardItems": [{"qty": 1}]})
    assert not bad["success"] and "item" in bad["message"]
    none = order_tools.buy_list({"boardPath": str(board)}, live_fn=_fake_live())
    assert none["success"] and none["counts"]["lines"] == 0


# --------------------------------------------------------------------------- #
# order_check (#28)
# --------------------------------------------------------------------------- #


def _ready_board(tmp_path, monkeypatch):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    past = time.time() - 600
    os.utime(board, (past, past))
    monkeypatch.setattr(fp_mod, "outline_check", lambda b: {"count": 1, "separate": False})
    monkeypatch.setattr(fp_mod, "panel_check", lambda b: None)
    s = {
        "jlcLastPackage": {
            "generated": NOW,
            "outputDir": str(tmp_path),
            "readyToOrder": True,
            "blockers": [],
            "stock": {
                "source": "live",
                "liveCheckedAt": time.strftime("%Y-%m-%dT%H:%M"),
                "verdict": "0 short (JLC live now)",
            },
            "fees": {"loadingFee": 3.0, "extendedLines": 1, "stockShort": 0},
            "extendedReviewed": 1,
            "extendedShown": 1,
            "handSolderLines": 1,
        },
        "jlcPreviewAudit": {"date": NOW, "counts": {"ok": 12, "off": 0, "polarityWrong": 0}},
        "jlcBuyList": {"date": NOW, "lines": 1, "unsourced": []},
    }
    for k, v in s.items():
        mcp_project_settings.update(str(board), k, v)
    return board


def _lines(res):
    return {c["name"]: c for c in res["conditions"]}


def test_order_check_passes_when_every_condition_holds(tmp_path, monkeypatch):
    board = _ready_board(tmp_path, monkeypatch)
    res = order_tools.order_check({"boardPath": str(board)})
    assert res["ready"], res["message"]
    assert list(_lines(res)) == ["outline", "package", "stock", "rotations", "fees", "handSolder"]
    assert res["message"].startswith("READY TO ORDER")
    assert res["message"].count("\nPASS  ") == 6


def test_order_check_fails_one_line_per_condition(tmp_path, monkeypatch):
    board = _ready_board(tmp_path, monkeypatch)
    s = mcp_project_settings.load(str(board))
    last = s["jlcLastPackage"]
    last["stock"]["liveCheckedAt"] = time.strftime(
        "%Y-%m-%dT%H:%M", time.localtime(time.time() - 3 * 86400)
    )
    last["extendedReviewed"] = 0
    mcp_project_settings.update(str(board), "jlcLastPackage", last)
    mcp_project_settings.update(
        str(board),
        "jlcPreviewAudit",
        {"date": NOW, "counts": {"ok": 10, "off": 1, "polarityWrong": 1}, "off": ["U3"]},
    )
    mcp_project_settings.update(str(board), "jlcBuyList", {"date": NOW, "unsourced": ["C1"]})
    monkeypatch.setattr(
        fp_mod, "outline_check", lambda b: {"count": 2, "separate": True, "message": "x"}
    )
    res = order_tools.order_check({"boardPath": str(board)})
    c = _lines(res)
    assert not res["ready"] and res["message"].startswith("NOT READY: 5 condition(s)")
    assert not c["outline"]["ok"] and "2 separate outlines" in c["outline"]["line"]
    assert c["package"]["ok"]
    assert not c["stock"]["ok"] and "older than 48 h" in c["stock"]["line"]
    assert not c["rotations"]["ok"] and "U3" in c["rotations"]["line"]
    assert not c["fees"]["ok"] and not c["handSolder"]["ok"]


def test_order_check_package_stale_catalog_stock_and_manual_review(tmp_path, monkeypatch):
    board = _ready_board(tmp_path, monkeypatch)
    s = mcp_project_settings.load(str(board))
    last = s["jlcLastPackage"]
    last["stock"] = {"source": "catalog", "verdict": "0 short (catalog of 2026-11-08)"}
    mcp_project_settings.update(str(board), "jlcLastPackage", last)
    mcp_project_settings.update(str(board), "jlcPreviewAudit", {})
    c = _lines(order_tools.order_check({"boardPath": str(board)}))
    assert not c["stock"]["ok"] and "liveStock:true" in c["stock"]["line"]
    assert not c["rotations"]["ok"] and "audit_jlc_preview" in c["rotations"]["line"]
    res = order_tools.order_check({"boardPath": str(board), "rotationsReviewed": True})
    assert _lines(res)["rotations"]["ok"]
    assert "jlcRotationReview" in mcp_project_settings.load(str(board))
    # The board is edited after the package: the package line fails.
    later = time.time() + 120
    os.utime(board, (later, later))
    c = _lines(order_tools.order_check({"boardPath": str(board)}))
    assert not c["package"]["ok"] and "changed after" in c["package"]["line"]
    assert not order_tools.order_check({"boardPath": str(tmp_path / "nope.kicad_pcb")})["success"]
