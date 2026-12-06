"""Order stage: the parts to buy separately and the order-readiness gate (wishlist #26, #28).

``buy_list`` turns the hand-solder CSV of the last ``fab_package`` run (refs, LCSC, qty per
board) plus the project's off-board items (cables, keys, knobs, battery lead: the
``fabPackage.offBoardItems`` setting) into one shopping list with live stock and price,
quantity x boards + spares, and an LCSC cart-upload CSV. LCSC had no stock of two BC_Player
parts on order day; a live check says "buy elsewhere" up front.

``order_check`` is one gate that fails unless every condition below holds, one line each:

1. outline: one joined Edge.Cuts outline, or a panel that is not older than its sources;
2. package: the last ``fab_package`` run is newer than the board and found no blocker;
3. stock: that run checked stock live (``liveStock``), recently, with nothing short;
4. rotations: a JLC preview audit (``audit_jlc_preview``) after that run with no part off
   and no wrong polarity mark (or a manual review recorded with ``rotationsReviewed``);
5. fees: the run's fee report priced a fee-free swap (or gave a reason) for every
   extended line;
6. hand-solder: nothing to buy, or a ``buy_list`` after that run with every line sourced.

Both read ``<board>.kicad_mcp.json`` (``jlcLastPackage``, ``jlcPreviewAudit``,
``jlcBuyList``, ``jlcRotationReview``, ``panel``, ``fabPackage``) and never touch the design.
"""

from __future__ import annotations

import csv
import io
import math
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from utils.summarize import resolve_limit, summarize_items

SETTINGS_BUY_KEY = "jlcBuyList"
SETTINGS_REVIEW_KEY = "jlcRotationReview"
STOCK_MAX_AGE_HOURS = 48.0


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _parse_time(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return time.mktime(time.strptime(str(text)[:19], fmt))
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------- #
# buy_list
# --------------------------------------------------------------------------- #


def read_hand_csv(path: str) -> List[Dict[str, Any]]:
    """Rows of a ``<board>_HAND_SOLDER_parts.csv`` (fab_package)."""
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    out = []
    for r in rows:
        refs = [x for x in (r.get("Designator") or "").split(",") if x]
        try:
            qty = int(r.get("Qty per board") or len(refs) or 1)
        except ValueError:
            qty = len(refs) or 1
        note = r.get("Note") or ""
        out.append(
            {
                "source": "hand-solder",
                "item": r.get("Comment") or "",
                "refs": refs,
                "footprint": r.get("Footprint") or "",
                "lcsc": (r.get("LCSC Part #") or "").strip().upper(),
                "qtyPerBoard": 0 if "DNP" in note else qty,
                "note": note,
            }
        )
    return out


def off_board_items(raw: Any) -> List[Dict[str, Any]]:
    """``[{item, lcsc?, qtyPerSet?, where?, note?}]`` -> buy-list rows."""
    out = []
    for i, it in enumerate(raw or []):
        if isinstance(it, str):
            it = {"item": it}
        if not isinstance(it, dict) or not it.get("item"):
            raise ValueError(f"offBoardItems[{i}] needs an item name")
        out.append(
            {
                "source": "off-board",
                "item": str(it["item"]),
                "refs": [],
                "lcsc": str(it.get("lcsc") or "").strip().upper(),
                "qtyPerBoard": int(it.get("qtyPerSet", it.get("qty", 1)) or 1),
                "where": it.get("where") or "",
                "note": it.get("note") or "",
            }
        )
    return out


def _buy_qty(per: int, boards: int, spares_pct: float, min_spares: int) -> int:
    need = per * boards
    if need <= 0:
        return 0
    return need + max(min_spares, int(math.ceil(need * spares_pct / 100.0)))


def buy_list(
    params: Dict[str, Any], live_fn: Optional[Callable[[List[str]], Dict[str, Any]]] = None
) -> Dict[str, Any]:
    """Shopping list for the parts JLC does not fit (wishlist #26)."""
    from commands.fab_package import SETTINGS_FAB_KEY, SETTINGS_LAST_PACKAGE_KEY
    from utils import mcp_project_settings

    board = params.get("boardPath")
    if not board or not os.path.isfile(str(board)):
        return _fail("boardPath must name the packaged .kicad_pcb")
    board = str(Path(str(board)).resolve())
    settings = mcp_project_settings.load(board)
    fab = settings.get(SETTINGS_FAB_KEY) if isinstance(settings.get(SETTINGS_FAB_KEY), dict) else {}
    last = settings.get(SETTINGS_LAST_PACKAGE_KEY) or {}
    hand_csv = params.get("handSolderCsv") or last.get("handSolderCsv")
    try:
        boards = int(params.get("boards") or fab.get("boards") or 5)
        spares_pct = float(params.get("sparesPercent", 10))
        min_spares = int(params.get("minSpares", 1))
        rows = read_hand_csv(hand_csv) if hand_csv and os.path.isfile(hand_csv) else []
        given_items = params.get("offBoardItems")
        rows += off_board_items(
            given_items if given_items is not None else fab.get("offBoardItems")
        )
    except (ValueError, TypeError, OSError) as exc:
        return _fail(str(exc))
    if given_items is not None and params.get("persist", True):
        fab = dict(fab, offBoardItems=given_items)
        mcp_project_settings.update(board, SETTINGS_FAB_KEY, fab)
    if not rows:
        return {
            "success": True,
            "message": "Nothing to buy separately: no hand-solder parts and no offBoardItems",
            "lines": [],
            "counts": {"lines": 0, "unsourced": 0},
        }
    lcscs = sorted({r["lcsc"] for r in rows if r["lcsc"]})
    live: Dict[str, Any] = {}
    stock_info: Dict[str, Any] = {"source": "none"}
    if lcscs and params.get("liveStock", True):
        if live_fn is None:
            from commands.jlc_live import live_parts

            live_fn = live_parts
        res = live_fn(lcscs)
        live = res.get("parts") or {}
        stock_info = {
            "source": "live",
            "checkedAt": res.get("fetchedAt"),
            "notListed": res.get("notListed") or [],
        }
        if res.get("offline"):
            stock_info["offline"] = res["offline"]
    catalog = _catalog_parts([c for c in lcscs if c not in live], params.get("dbPath"))
    from commands.jlc_sourcing import unit_price

    total = 0.0
    priced_all = True
    for r in rows:
        r["buy"] = _buy_qty(r["qtyPerBoard"], boards, spares_pct, min_spares)
        part = live.get(r["lcsc"]) or catalog.get(r["lcsc"])
        if part:
            r["stock"] = part["stock"]
            r["stockSource"] = "live" if r["lcsc"] in live else "catalog"
            if r["stockSource"] == "catalog":
                r["stockDate"] = part.get("_date")
            price = unit_price(part.get("prices") or [], r["buy"])
            r["unitPrice"] = price
            r["lineCost"] = round(price * r["buy"], 2) if price is not None else None
            if r["lineCost"] is not None:
                total += r["lineCost"]
            else:
                priced_all = False
            if not r.get("item"):
                r["item"] = part.get("mfr") or part.get("description", "")[:40]
        if r["buy"] == 0:
            r["verdict"] = "not needed (DNP)"
        elif r.get("where"):
            r["verdict"] = f"buy at {r['where']}"
        elif not r["lcsc"]:
            r["verdict"] = "UNSOURCED: no LCSC number and no 'where'"
        elif r["lcsc"] in stock_info.get("notListed", []):
            r["verdict"] = "UNSOURCED: not listed at JLC/LCSC; buy elsewhere"
        elif part is None:
            r["verdict"] = "UNSOURCED: not found (live check failed and not in the catalog)"
        elif r["stock"] < r["buy"]:
            r["verdict"] = f"SHORT: {r['stock']} in stock < {r['buy']}; buy elsewhere"
        else:
            r["verdict"] = "ok (LCSC)" + ("" if r["stockSource"] == "live" else " by catalog")
        r["sourced"] = not r["verdict"].startswith(("UNSOURCED", "SHORT"))
    out_dir = Path(params.get("outputDir") or last.get("outputDir") or Path(board).parent)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(board).stem
    buy_csv = out_dir / f"{stem}_BUY_LIST.csv"
    cart_csv = out_dir / f"{stem}_LCSC_cart.csv"
    _write_csv(
        buy_csv,
        ["Where", "Item", "Refs", "LCSC", "Per set", "Buy", "Stock", "Unit $", "Line $", "Verdict"],
        [
            [
                "LCSC" if r["lcsc"] and r["sourced"] and not r.get("where") else r.get("where", ""),
                r["item"],
                " ".join(r["refs"]),
                r["lcsc"],
                r["qtyPerBoard"],
                r["buy"],
                r.get("stock", ""),
                r.get("unitPrice", ""),
                r.get("lineCost", ""),
                r["verdict"],
            ]
            for r in rows
        ],
    )
    cart = [r for r in rows if r["lcsc"] and r["buy"] and r["sourced"] and not r.get("where")]
    _write_csv(
        cart_csv,
        ["LCSC Part Number", "Quantity", "Customer Remarks"],
        [[r["lcsc"], r["buy"], (" ".join(r["refs"]) or r["item"])[:60]] for r in cart],
    )
    unsourced = [r for r in rows if not r["sourced"]]
    record = {
        "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "boards": boards,
        "lines": len(rows),
        "unsourced": [(r["lcsc"] or r["item"]) for r in unsourced],
        "stock": stock_info,
        "files": {"buyList": str(buy_csv), "lcscCart": str(cart_csv)},
    }
    if params.get("record", True):
        mcp_project_settings.update(board, SETTINGS_BUY_KEY, record)
    limit = resolve_limit(params, 15)
    shown = sorted(rows, key=lambda r: (r["sourced"], r["source"], r["item"]))
    out = {
        "success": True,
        "message": (
            f"{len(rows)} line(s) to buy for {boards} board(s) (+{spares_pct:g}% spares, min "
            f"{min_spares}): {len(cart)} in the LCSC cart (~${total:.2f}"
            + ("" if priced_all else ", some unpriced")
            + f"), {len(unsourced)} unsourced"
            + (f" ({', '.join(record['unsourced'][:5])})" if unsourced else "")
            + (
                f"; stock live {stock_info.get('checkedAt')}"
                if stock_info["source"] == "live"
                else ""
            )
        ),
        "counts": {
            "lines": len(rows),
            "lcscCart": len(cart),
            "unsourced": len(unsourced),
            "cartCost": round(total, 2),
        },
        "stock": stock_info,
        "files": record["files"],
    }
    out.update(summarize_items(shown, limit, "lines"))
    return out


def _catalog_parts(lcscs: List[str], db_path: Optional[str]) -> Dict[str, Any]:
    if not lcscs:
        return {}
    try:
        from commands.jlc_sourcing import PartsDB

        with PartsDB.open(db_path) as db:
            out = db.get_many(lcscs)
            for k in out:
                out[k]["_date"] = db.part_date(k) or db.data_date().get("dataDate")
            return out
    except Exception:
        return {}


def _write_csv(path: Path, header: List[str], rows: List[List[Any]]) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    w.writerows(rows)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(buf.getvalue())
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# order_check
# --------------------------------------------------------------------------- #


def order_check(params: Dict[str, Any]) -> Dict[str, Any]:
    """One order-readiness gate, one line per condition (wishlist #28)."""
    from commands.fab_package import SETTINGS_LAST_PACKAGE_KEY, outline_check, panel_check
    from commands.jlc_preview_audit import SETTINGS_KEY as AUDIT_KEY
    from utils import mcp_project_settings

    board_arg = params.get("boardPath")
    if not board_arg or not os.path.isfile(str(board_arg)):
        return _fail("boardPath must name the .kicad_pcb to order (the panel, if any)")
    board = Path(str(board_arg)).resolve()
    if params.get("rotationsReviewed"):
        mcp_project_settings.update(
            str(board),
            SETTINGS_REVIEW_KEY,
            {
                "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "note": str(params.get("reviewNote") or "reviewed in JLC's preview by hand"),
            },
        )
    s = mcp_project_settings.load(str(board))
    max_age_h = float(params.get("maxStockAgeHours", STOCK_MAX_AGE_HOURS))
    conds: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, line: str, **extra: Any) -> None:
        conds.append({"name": name, "ok": bool(ok), "line": line, **extra})

    # 1. outline / panel
    outl = outline_check(board)
    panel = panel_check(board)
    if outl.get("error"):
        add("outline", False, f"outline: could not check ({outl['error']})")
    elif outl.get("separate"):
        add(
            "outline",
            False,
            f"outline: {outl['count']} separate outlines, nothing joins them: panelize first "
            "or order them as separate designs",
        )
    elif panel and panel.get("stale"):
        add("outline", False, "outline: " + panel["message"])
    elif outl.get("count") == 1:
        add(
            "outline",
            True,
            "outline: one joined outline"
            + (" (panel matches its sources)" if panel and not panel.get("error") else ""),
        )
    else:
        add("outline", False, "outline: no closed Edge.Cuts outline")

    # 2. package
    last = s.get(SETTINGS_LAST_PACKAGE_KEY) or {}
    gen = _parse_time(last.get("generated"))
    board_mtime = board.stat().st_mtime
    if not last:
        add("package", False, "package: no fab_package run recorded for this board")
    elif gen is None or gen + 1 < board_mtime:
        add(
            "package",
            False,
            f"package: the board changed after the last fab_package ({last.get('generated')})",
        )
    elif not last.get("readyToOrder"):
        add(
            "package",
            False,
            f"package: {len(last.get('blockers') or [])} blocker(s): "
            + "; ".join((last.get("blockers") or [])[:3]),
        )
    else:
        add(
            "package",
            True,
            f"package: {last.get('generated')}, no blocker ({last.get('outputDir')})",
        )

    # 3. stock
    stock = last.get("stock") or {}
    checked = _parse_time(stock.get("liveCheckedAt"))
    short = (last.get("fees") or {}).get("stockShort")
    if not stock:
        add("stock", False, "stock: no stock check in the last package")
    elif stock.get("source") != "live":
        add(
            "stock",
            False,
            f"stock: {stock.get('verdict', 'from the catalog')}: run fab_package with "
            "options.liveStock:true",
        )
    elif checked is None or time.time() - checked > max_age_h * 3600:
        add(
            "stock",
            False,
            f"stock: live check of {stock.get('liveCheckedAt')} is older than {max_age_h:g} h",
        )
    elif short:
        add("stock", False, f"stock: {stock.get('verdict')}")
    else:
        add("stock", True, f"stock: {stock.get('verdict')}")

    # 4. rotations
    audit = s.get(AUDIT_KEY) or {}
    review = s.get(SETTINGS_REVIEW_KEY) or {}
    at = _parse_time(audit.get("date"))
    rt = _parse_time(review.get("date"))
    if audit and at is not None and (gen is None or at >= gen - 1):
        c = audit.get("counts") or {}
        if c.get("off") or c.get("polarityWrong"):
            add(
                "rotations",
                False,
                f"rotations: last preview audit ({audit.get('date')}) has {c.get('off', 0)} part(s) "
                f"off ({', '.join((audit.get('off') or [])[:6])}) and {c.get('polarityWrong', 0)} "
                "wrong polarity mark(s): apply its suggested overrides, rebuild, re-upload, audit",
                suggested=audit.get("suggestedLcscRotationOverrides"),
            )
        else:
            add(
                "rotations",
                True,
                f"rotations: preview audit {audit.get('date')}: {c.get('ok', 0)} part(s) ok, none off",
            )
    elif review and rt is not None and (gen is None or rt >= gen - 1):
        add(
            "rotations",
            True,
            f"rotations: reviewed by hand {review.get('date')} ({review.get('note')})",
        )
    else:
        add(
            "rotations",
            False,
            "rotations: no preview audit after the last package: upload, screenshot JLC's "
            "placement preview and run audit_jlc_preview (or order_check rotationsReviewed:true "
            "after checking by hand)",
        )

    # 5. fees
    fees = last.get("fees")
    if not fees:
        add("fees", False, "fees: no fee report in the last package (catalog missing?)")
    else:
        ext = fees.get("extendedLines") or 0
        reviewed = last.get("extendedReviewed", 0)
        shown = last.get("extendedShown", ext)
        swaps = last.get("swaps") or []
        if shown and reviewed < shown:
            add(
                "fees",
                False,
                f"fees: {shown - reviewed} extended line(s) without a priced alternative or a "
                "reason (alternatives:0?)",
            )
        else:
            add(
                "fees",
                True,
                f"fees: ${fees.get('loadingFee') or 0:.2f} for {ext} extended line(s), all reviewed"
                + (
                    f"; {len(swaps)} fee-free swap(s) would save ${fees.get('netSavingWithSwaps') or 0:.2f}"
                    if swaps
                    else ""
                ),
                swaps=swaps[:10],
            )

    # 6. hand-solder list
    buy = s.get(SETTINGS_BUY_KEY) or {}
    fab = s.get("fabPackage") if isinstance(s.get("fabPackage"), dict) else {}
    need = bool(last.get("handSolderLines")) or bool(fab.get("offBoardItems"))
    bt = _parse_time(buy.get("date"))
    if not need:
        add("handSolder", True, "hand-solder: nothing to buy separately")
    elif not buy or bt is None or (gen is not None and bt < gen - 1):
        add("handSolder", False, "hand-solder: no buy_list after the last package (run buy_list)")
    elif buy.get("unsourced"):
        add(
            "handSolder",
            False,
            f"hand-solder: {len(buy['unsourced'])} line(s) unsourced: "
            + ", ".join(buy["unsourced"][:6])
            + " (give offBoardItems a 'where', or pick another part)",
        )
    else:
        add(
            "handSolder",
            True,
            f"hand-solder: {buy.get('lines')} line(s) sourced ({buy.get('date')})",
        )

    ready = all(c["ok"] for c in conds)
    lines = [("PASS  " if c["ok"] else "FAIL  ") + c["line"] for c in conds]
    return {
        "success": True,
        "ready": ready,
        "message": (
            "READY TO ORDER"
            if ready
            else f"NOT READY: {sum(not c['ok'] for c in conds)} " "condition(s) fail"
        )
        + "\n"
        + "\n".join(lines),
        "conditions": conds,
    }
