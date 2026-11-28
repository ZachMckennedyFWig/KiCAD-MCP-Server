"""Summary-first replies of jlc_bom_report and fab_package (MCP wishlist: token-heavy tools)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands.fab_package import compact_fab_reply  # noqa: E402
from commands.jlc_sourcing import compact_report_line, jlc_bom_report, status_counts  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def db_path(tmp_path):
    from test_jlc_sourcing import make_v2_db

    return str(make_v2_db(tmp_path / "cdfer.sqlite3"))


def _big_bom():
    rows = [{"lcsc": "C25804", "refs": [f"R{i}" for i in range(40)]}]  # basic: ok
    rows.append({"lcsc": "C99010", "refs": [f"C{i}" for i in range(30)]})  # extended + stock
    rows.append({"lcsc": "C99020", "refs": ["U1"]})  # extended, no parametric class
    rows += [{"lcsc": f"C9{i:05d}9", "refs": [f"X{i}"]} for i in range(80)]  # not in catalog
    rows += [{"refs": [f"J{i}"], "value": "conn"} for i in range(30)]  # no LCSC
    return rows


def test_bom_report_summary_lists_worst_lines_first(db_path, tmp_path, monkeypatch):
    from utils import reply_digest

    monkeypatch.setattr(reply_digest, "_user_report_dir", lambda: tmp_path / "reports")
    r = jlc_bom_report({"bom": _big_bom(), "boards": 5, "dbPath": db_path, "limit": 4})
    assert r["success"], r
    assert r["linesNeedingAttention"] == 82 and r["linesShown"] == 4 and r["linesTruncated"]
    assert r["byStatus"]["not_found"] == 80 and r["byStatus"]["extended"] == 2
    assert all(line["status"] == "not_found" for line in r["lines"])
    assert len(r["missingLcsc"]) == 4 and r["missingLcscCount"] == 30
    assert r["reportFile"].startswith(str(tmp_path / "reports"))
    saved = json.loads(Path(r["reportFile"]).read_text(encoding="utf-8"))
    assert len(saved["lines"]) == 82 and len(saved["missingLcsc"]) == 30
    assert len(json.dumps(r)) < 4000


def test_bom_report_compact_line_caps_refs_and_alternatives():
    line = {
        "lcsc": "C1",
        "refs": [f"R{i}" for i in range(20)],
        "status": "extended",
        "subcategory": "Chip Resistor",
        "alternatives": [{"lcsc": "C2", "libraryType": "basic", "attributes": {"a": 1}}],
    }
    out = compact_report_line(line)
    assert out["refs"] == [f"R{i}" for i in range(6)] and out["refsCount"] == 20
    assert out["alternatives"][0]["lcsc"] == "C2" and "attributes" not in out["alternatives"][0]
    assert "subcategory" not in out
    assert status_counts([{"status": "extended,stock"}, {"status": "stock"}]) == {
        "stock": 2,
        "extended": 1,
    }


def test_bom_report_full_detail_keeps_every_line(db_path):
    r = jlc_bom_report({"bom": _big_bom()[:5], "dbPath": db_path, "detail": "full"})
    assert len(r["lines"]) == 5 and "byStatus" not in r


def _fab_result(tmp_path):
    gerbers = [str(tmp_path / "gerbers" / f"b-{n}.gbr") for n in ("F_Cu", "B_Cu", "Edge_Cuts")]
    return {
        "success": True,
        "message": "Fab package ...",
        "outputDir": str(tmp_path),
        "readyToOrder": False,
        "blockers": ["DRC: 3 error(s)"],
        "warnings": [f"warning {i}" for i in range(15)],
        "files": {"gerberFiles": gerbers, "report": str(tmp_path / "b_fab_report.json")},
        "counts": {"bomLines": 120},
        "rotationCorrections": [{"ref": f"U{i}", "rule": "SOT-23"} for i in range(60)],
        "fees": {
            "totals": {"basicLines": 50, "loadingFee": 90.0},
            "lines": [
                {"lcsc": f"C{i}", "refs": [f"R{j}" for j in range(10)], "status": "extended"}
                for i in range(30)
            ],
            "linesShown": 30,
            "database": {"path": "x"},
        },
        "checks": {
            "drc": {
                "ran": True,
                "total": 400,
                "by_severity": {"error": 3},
                "by_type": {f"t{i}": i for i in range(12)},
                "top": [{"type": "clearance"}] * 10,
                "rules": {"source": "project", "kicadPro": "p"},
            },
            "erc": {"ran": True, "total": 0, "by_severity": {}, "by_type": {}, "top": []},
            "connectivity": [{"set": f"s{i}", "ok": True} for i in range(14)],
            "parity": {"ok": False, "missingOnBoard": [f"R{i}" for i in range(50)]},
        },
        "assembly": {
            "handSolder": ["J1"],
            "dnp": [f"C{i}" for i in range(25)],
            "missingLcsc": [{"ref": f"J{i}"} for i in range(12)],
        },
    }


def test_fab_package_compact_reply(tmp_path):
    full = _fab_result(tmp_path)
    out = compact_fab_reply(full)
    assert out["blockers"] == ["DRC: 3 error(s)"] and out["readyToOrder"] is False
    assert len(out["warnings"]) == 10 and out["warningsCount"] == 15
    assert out["files"]["gerberFiles"] == ["b-B_Cu.gbr", "b-Edge_Cuts.gbr", "b-F_Cu.gbr"]
    assert out["files"]["gerberDir"].endswith("gerbers")
    assert out["rotationCorrectionsCount"] == 60 and len(out["rotationCorrections"]) == 10
    assert len(out["fees"]["lines"]) == 10 and out["fees"]["byStatus"] == {"extended": 30}
    assert out["fees"]["lines"][0]["refsCount"] == 10
    drc = out["checks"]["drc"]
    assert len(drc["top"]) == 3 and len(drc["by_type"]) == 8 and drc["typesOmitted"] == 4
    assert drc["rules"] == "project"
    assert len(out["checks"]["connectivity"]) == 10
    assert len(out["checks"]["parity"]["missingOnBoard"]) == 10
    assert out["assembly"]["dnp"] == 25 and out["assembly"]["missingLcscRefs"][0] == "J0"
    assert len(json.dumps(out)) < 5000 < len(json.dumps(full))
    small = compact_fab_reply(full, 2)
    assert len(small["rotationCorrections"]) == 2
