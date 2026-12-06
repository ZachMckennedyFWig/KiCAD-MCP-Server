"""Live stock, dated stock verdicts and priced swaps (MCP_ISSUES #136, wishlist #22).

The network is never touched: every test passes a fake fetch or live function.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands import jlc_live  # noqa: E402
from commands.jlc_sourcing import (  # noqa: E402
    PartsDB,
    build_report,
    jlc_bom_report,
    stock_summary,
    swap_review,
)
from test_jlc_sourcing import make_v2_db  # noqa: E402

pytestmark = pytest.mark.unit


def _answer(code, stock, lib="expand", preferred=False, price=0.5):
    return {
        "code": 200,
        "data": {
            "componentPageInfo": {
                "list": [
                    {"componentCode": "C999999", "stockCount": 5},  # another hit
                    {
                        "componentCode": code,
                        "stockCount": stock,
                        "componentLibraryType": lib,
                        "preferredComponentFlag": preferred,
                        "componentPrices": [
                            {"startNumber": 1, "endNumber": 9, "productPrice": price},
                            {"startNumber": 10, "endNumber": -1, "productPrice": price / 2},
                        ],
                        "componentModelEn": "MPN",
                        "componentSpecificationEn": "LQFP-100",
                    },
                ]
            }
        },
    }


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(jlc_live, "_cache_path", lambda: tmp_path / "live.json")
    monkeypatch.setattr(jlc_live, "RATE_PER_S", 1000.0)


def test_live_parts_parses_and_caches():
    calls = []

    def fetch(lcsc):
        calls.append(lcsc)
        return (
            _answer(lcsc, 0) if lcsc == "C114409" else {"data": {"componentPageInfo": {"list": []}}}
        )

    res = jlc_live.live_parts(["C114409", "c114409", "C42", "junk"], fetch=fetch)
    assert calls == ["C114409", "C42"]
    p = res["parts"]["C114409"]
    assert p["stock"] == 0 and p["libraryType"] == "extended"
    assert p["prices"][1] == {"qty": 10, "price": 0.25} and p["checkedAt"]
    assert res["notListed"] == ["C42"] and res["source"] == "jlc-live"
    again = jlc_live.live_parts(["C114409"], fetch=lambda l: pytest.fail("cached"))
    assert again["parts"]["C114409"]["stock"] == 0


def test_live_parts_offline_stops_at_first_error():
    calls = []

    def fetch(lcsc):
        calls.append(lcsc)
        raise ConnectionError("no route")

    res = jlc_live.live_parts(["C1", "C2", "C3"], fetch=fetch, use_cache=False)
    assert calls == ["C1"]
    assert set(res["errors"]) == {"C1", "C2", "C3"} and "unreachable" in res["offline"]


def test_parse_basic_and_preferred():
    assert jlc_live.parse_answer("C1", _answer("C1", 3, "base"))["libraryType"] == "basic"
    assert (
        jlc_live.parse_answer("C1", _answer("C1", 3, "expand", True))["libraryType"] == "preferred"
    )
    assert jlc_live.parse_answer("C1", {"bad": 1}) is None


@pytest.fixture
def db(tmp_path):
    path = make_v2_db(tmp_path / "cdfer.sqlite3")
    import sqlite3

    con = sqlite3.connect(path)
    con.execute("ALTER TABLE jlc_components ADD COLUMN fetched_at INTEGER")
    con.execute("UPDATE jlc_components SET fetched_at = ?", (int(time.time()) - 28 * 86400,))
    con.commit()
    con.close()
    return str(path)


def test_stale_catalog_never_says_plain_zero_short(db):
    r = jlc_bom_report({"bom": [{"lcsc": "C99011", "qty": 1}], "dbPath": db})
    assert r["stock"]["stale"] and r["stock"]["catalogAgeDays"] == 28
    assert "0 short (catalog of" in r["message"] and "NOT a current stock check" in r["message"]
    assert any("liveStock" in w for w in r["warnings"])


def test_live_stock_overrides_catalog(db, monkeypatch):
    def fake_live(lcscs):
        return {
            "source": "jlc-live",
            "fetchedAt": "2026-12-06T10:00",
            "parts": {
                "C99011": {
                    "lcsc": "C99011",
                    "stock": 0,
                    "libraryType": "basic",
                    "prices": [{"qty": 1, "price": 0.001}],
                    "checkedAt": "2026-12-06T10:00",
                }
            },
            "notListed": [l for l in lcscs if l == "C99020"],
            "errors": {},
        }

    monkeypatch.setattr("commands.jlc_sourcing.live_stock_fn", lambda flag: fake_live)
    r = jlc_bom_report(
        {
            "bom": [{"lcsc": "C99011", "qty": 2}, {"lcsc": "C99020", "qty": 1}],
            "dbPath": db,
            "liveStock": True,
            "detail": "full",
        }
    )
    lines = {l["lcsc"]: l for l in r["lines"]}
    assert lines["C99011"]["stock"] == 0 and lines["C99011"]["stockSource"] == "live"
    assert lines["C99011"]["status"] == "stock"
    assert lines["C99020"]["status"] == "not_found" and "live" in lines["C99020"]["notes"][0]
    assert r["stock"]["source"] == "live" and not r["stock"]["stale"]
    assert "1 short (JLC live 2026-12-06T10:00)" in r["message"]


def test_swap_review_prices_and_explains(db):
    with PartsDB(Path(db)) as d:
        pool = d.query(library="nofee", min_stock=1)
        line = d.get("C99010")  # 100nF 16V X7R extended at 0.05
        good = swap_review(line, pool, 20, 3.0, 3)
        assert good["swap"]["lcsc"] == "C99011"
        assert good["swap"]["netSaving"] == pytest.approx(3 + (0.05 - 0.001) * 20, abs=0.01)
        # A pricier fee-free part: costs more than the fee.
        dear = dict(line, prices=[{"qty": 1, "price": 0.0001}])
        res = swap_review(dear, pool, 5000, 3.0, 3)
        assert "swap" not in res and "more than the $3.00 fee" in res["noSwapReason"]
        # The only fee-free one is the worse dielectric: say so.
        c0g = dict(line, attributes=dict(line["attributes"], **{"Temperature Coefficient": "C0G"}))
        res = swap_review(c0g, pool, 20, 3.0, 3)
        assert (
            "Temperature Coefficient" in res["noSwapReason"]
            and "worse than C0G" in res["noSwapReason"]
        )
        # Live says the candidate is no longer Basic.
        live = {
            "C99011": {"libraryType": "extended", "stock": 10**6, "prices": []},
            "C99012": {"libraryType": "extended", "stock": 10**6, "prices": []},
        }
        res = swap_review(line, pool, 20, 3.0, 3, live)
        assert "swap" not in res and "no longer Basic" in res["noSwapReason"]
        mcu = d.get("C99020")
        assert "no parametric class" in swap_review(mcu, pool, 5, 3.0, 3)["noSwapReason"]


def test_build_report_hand_solder_candidates(db):
    with PartsDB(Path(db)) as d:
        part = d.get("C99020")
        lines = {
            "C99020": {
                "lcsc": "C99020",
                "refs": ["J1"],
                "qtyPerBoard": 1,
                "footprint": "PinHeader_1x04_P2.54mm_Vertical",
            }
        }
        rep = build_report(lines, 5, 3.0, 2, d)
    assert part["libraryType"] == "extended"
    assert rep["handSolderCandidates"][0]["lcsc"] == "C99020"
    assert rep["handSolderCandidates"][0]["saves"] == 3.0


def test_stock_summary_mixed():
    s = stock_summary(
        {"dataDate": "2026-11-08", "ageDays": 28},
        {"fetchedAt": "x", "errors": {"C1": "e"}},
        3,
        5,
        0,
    )
    assert s["source"] == "mixed" and s["stale"] and "3/5" in s["verdict"]


@pytest.mark.skipif(os.environ.get("KICAD_MCP_LIVE_JLC") != "1", reason="network test")
def test_real_endpoint():  # pragma: no cover - manual check only
    res = jlc_live.live_parts(["C25804"], use_cache=False)
    assert "C25804" in res["parts"]
