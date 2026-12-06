"""search_jlcpcb_parts / get_jlcpcb_part fall back to the jlcparts cache (MCP_ISSUES #130).

jlcpcb_parts.db stayed empty after a failed download swap while the downloaded source
(jlcparts_cache/cdfer.sqlite3, source-db-v2 layout with integer LCSC keys) was fine:
C114409 / C9006 came back "not found". The tools now answer from the cache, with its
data date.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands import jlcpcb_parts  # noqa: E402
from commands.jlc_sourcing import PartsDB  # noqa: E402
from commands.jlcpcb_parts import (  # noqa: E402
    JLCPCBPartsManager,
    get_part_from_cache,
    search_parts_with_fallback,
)
from test_jlc_sourcing import make_v2_db  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(jlcpcb_parts.PlatformHelper, "get_data_dir", staticmethod(lambda: tmp_path))
    (tmp_path / "jlcparts_cache").mkdir()
    return tmp_path


def _cache(data_dir: Path) -> Path:
    path = make_v2_db(data_dir / "jlcparts_cache" / "cdfer.sqlite3")
    import sqlite3

    con = sqlite3.connect(path)
    con.execute("ALTER TABLE jlc_components ADD COLUMN fetched_at INTEGER")
    con.execute("UPDATE jlc_components SET fetched_at = ?", (int(time.time()) - 10 * 86400,))
    con.commit()
    con.close()
    return path


def test_search_falls_back_to_cache_when_db_empty(data_dir):
    _cache(data_dir)
    mgr = JLCPCBPartsManager(db_path=str(data_dir / "jlcpcb_parts.db"))
    try:
        assert mgr.is_empty()
        res = search_parts_with_fallback(mgr, {"query": "100nF X7R", "limit": 5})
    finally:
        mgr.close()
    assert res["success"] and res["source"] == "jlcparts-cache"
    assert res["count"] >= 1
    assert all("100nF" in p["description"] and "X7R" in p["description"] for p in res["parts"])
    assert res["parts"][0]["lcsc"].startswith("C")
    assert res["ageDays"] == 10 and "dataDate" in res and "cache" in res["note"]


def test_search_by_lcsc_number_hits_integer_keys(data_dir):
    """A text match on 'C99013' finds nothing in a cache keyed by 99013: looked up directly."""
    _cache(data_dir)
    mgr = JLCPCBPartsManager(db_path=str(data_dir / "jlcpcb_parts.db"))
    try:
        res = search_parts_with_fallback(mgr, {"query": "C99013"})
        basic = search_parts_with_fallback(mgr, {"query": "100nF", "library_type": "Basic"})
    finally:
        mgr.close()
    assert [p["lcsc"] for p in res["parts"]] == ["C99013"]
    assert res["parts"][0]["library_type"] == "Basic"
    assert basic["parts"] and all(p["library_type"] == "Basic" for p in basic["parts"])


def test_get_part_from_cache_with_date(data_dir):
    _cache(data_dir)
    part = get_part_from_cache("C99013")
    assert part and part["lcsc"] == "C99013" and part["stockDate"]
    assert part["_note"]["source"] == "jlcparts-cache"
    assert get_part_from_cache("C1") is None


def test_no_cache_reports_empty_db(data_dir):
    mgr = JLCPCBPartsManager(db_path=str(data_dir / "jlcpcb_parts.db"))
    try:
        res = search_parts_with_fallback(mgr, {"query": "anything"})
    finally:
        mgr.close()
    assert res["success"] and res["count"] == 0 and "download_jlcpcb_database" in res["warning"]


def test_filled_db_is_used_first(data_dir):
    _cache(data_dir)
    mgr = JLCPCBPartsManager(db_path=str(data_dir / "jlcpcb_parts.db"))
    try:
        mgr.conn.execute(
            "INSERT INTO components (lcsc, description, library_type, stock, price_json) "
            "VALUES ('C5', 'own part 100nF', 'Basic', 3, '[]')"
        )
        mgr.conn.execute("INSERT INTO components_fts(components_fts) VALUES('rebuild')")
        mgr.conn.commit()
        res = search_parts_with_fallback(mgr, {"query": "own"})
        miss = search_parts_with_fallback(mgr, {"query": "C99013"})
    finally:
        mgr.close()
    assert res["source"] == "local-db" and res["parts"][0]["lcsc"] == "C5"
    # Missing from the server's DB but in the cache: answered from the cache.
    assert miss["source"] == "jlcparts-cache" and miss["parts"][0]["lcsc"] == "C99013"


def test_partsdb_data_date_from_fetched_at(data_dir):
    path = _cache(data_dir)
    with PartsDB(path) as db:
        info = db.describe()
    assert info["ageDays"] == 10 and info["dateSource"] == "fetched_at"


@pytest.mark.skipif(
    not (Path.home() / ".kicad-mcp" / "data" / "jlcparts_cache" / "cdfer.sqlite3").is_file(),
    reason="no real jlcparts cache on this machine",
)
def test_real_cache_has_the_parts_issue_130_named():
    """C114409 and C9006 were 'not found' on the empty server DB; the cache has them."""
    real = Path.home() / ".kicad-mcp" / "data" / "jlcparts_cache" / "cdfer.sqlite3"
    db = jlcpcb_parts.open_cache_db(real)
    assert db is not None
    with db:
        assert db.get("C114409")["mfr"].startswith("STM32H743")
        assert db.get("C9006") is not None
