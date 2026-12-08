"""Live JLCPCB stock and price per LCSC number (MCP_ISSUES #136, wishlist #22/#26).

The local catalog (the jlcparts cache) can be weeks old: on 2026-12-03 it still listed 2,818
STM32H743VIT6 (C114409) while JLC had none. ``live_parts`` asks JLC's own parts search, the
endpoint the JLC website's BOM tool uses::

    POST https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList
    {"keyword": "C114409", "currentPage": 1, "pageSize": 5, "searchSource": "search"}

and reads ``data.componentPageInfo.list[]`` (``componentCode``, ``stockCount``,
``componentLibraryType``, ``preferredComponentFlag``, ``componentPrices``).

Politeness: a generic User-Agent (no personal data), one request at a time at most
``RATE_PER_S`` per second, short timeouts, and a small on-disk cache (``jlc_live_cache.json``
in the data directory, answers reused for ``CACHE_TTL_S``). Offline-safe: the first network
error stops the run; parts not fetched are returned in ``errors`` and callers fall back to
the catalog with its date.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

logger = logging.getLogger("kicad_interface")

ENDPOINT = (
    "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
)
USER_AGENT = "Mozilla/5.0 (compatible; kicad-mcp parts check)"
TIMEOUT_S = (5, 8)  # connect, read
RATE_PER_S = 8.0
CACHE_TTL_S = 3600
MAX_PARTS = 400  # one call never sends more requests than this
_LCSC = re.compile(r"^C\d{1,10}$")
_lock = threading.Lock()
_last_request = [0.0]

Fetch = Callable[[str], Optional[Dict[str, Any]]]


def _cache_path() -> Optional[Path]:
    try:
        from utils.platform_helper import PlatformHelper

        return PlatformHelper.get_data_dir() / "jlc_live_cache.json"
    except Exception:  # pragma: no cover
        return None


def _load_cache() -> Dict[str, Any]:
    p = _cache_path()
    if p is None or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(data: Dict[str, Any]) -> None:
    p = _cache_path()
    if p is None:
        return
    now = time.time()
    keep = {k: v for k, v in data.items() if now - float(v.get("t", 0)) < 7 * 86400}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_bytes(json.dumps(keep).encode("utf-8"))
        os.replace(tmp, p)
    except OSError:
        pass


def _throttle() -> None:
    with _lock:
        wait = _last_request[0] + 1.0 / RATE_PER_S - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.time()


def http_fetch(lcsc: str) -> Optional[Dict[str, Any]]:
    """The raw JSON answer of JLC's parts search for one keyword (raises on network errors)."""
    import requests

    _throttle()
    resp = requests.post(
        ENDPOINT,
        json={"keyword": lcsc, "currentPage": 1, "pageSize": 5, "searchSource": "search"},
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        timeout=TIMEOUT_S,
    )
    resp.raise_for_status()
    return resp.json()


def parse_answer(lcsc: str, data: Any) -> Optional[Dict[str, Any]]:
    """The entry for *lcsc* in a search answer, normalised; None when JLC lists no such part."""
    try:
        items = data["data"]["componentPageInfo"]["list"] or []
    except (KeyError, TypeError):
        return None
    for it in items:
        if str(it.get("componentCode") or "").upper() != lcsc:
            continue
        lib = str(it.get("componentLibraryType") or "").lower()
        preferred = bool(it.get("preferredComponentFlag"))
        library = (
            "basic" if lib in ("base", "basic") else ("preferred" if preferred else "extended")
        )
        prices = []
        for p in it.get("componentPrices") or []:
            try:
                prices.append(
                    {"qty": int(p.get("startNumber") or 1), "price": float(p["productPrice"])}
                )
            except (KeyError, TypeError, ValueError):
                continue
        return {
            "lcsc": lcsc,
            "stock": int(it.get("stockCount") or 0),
            "libraryType": library,
            "prices": sorted(prices, key=lambda b: b["qty"]),
            "mfr": it.get("componentModelEn") or "",
            "package": it.get("componentSpecificationEn") or "",
            "description": it.get("describe") or "",
            "subcategory": it.get("secondSortName") or "",
        }
    return None


def datasheet_urls(lcsc: str, fetch: Optional[Fetch] = None) -> List[str]:
    """Datasheet download URLs JLC's parts search gives for *lcsc*, best first (MCP_ISSUES #140).

    ``dataManualFileAccessIdUrl`` is a signed link to JLC's own copy of the PDF (it expires
    after about 30 minutes, so download it at once); ``dataManualUrl`` is LCSC's page, which
    often answers with a JavaScript shell instead of the PDF. Raises on network errors."""
    lcsc = str(lcsc or "").strip().upper()
    data = (fetch or http_fetch)(lcsc)
    try:
        items = data["data"]["componentPageInfo"]["list"] or []
    except (KeyError, TypeError):
        return []
    out: List[str] = []
    for it in items:
        if str(it.get("componentCode") or "").upper() != lcsc:
            continue
        for key in ("dataManualFileAccessIdUrl", "dataManualUrl"):
            url = str(it.get(key) or "")
            if url.startswith("http") and url not in out:
                out.append(url)
    return out


def live_parts(
    lcscs: Iterable[str],
    fetch: Optional[Fetch] = None,
    use_cache: bool = True,
    budget_s: float = 90.0,
) -> Dict[str, Any]:
    """``{parts: {LCSC: {stock, libraryType, prices, ...}}, notListed: [..], errors: {..},
    fetchedAt, source: "jlc-live"}`` for the given LCSC numbers (#136).

    ``fetch`` (one LCSC -> raw answer) is the network call, replaceable in tests. Answers
    younger than ``CACHE_TTL_S`` are reused. The first network failure stops the run (offline):
    the rest is listed in ``errors`` as not checked."""
    fetch = fetch or http_fetch
    wanted = []
    for raw in lcscs:
        s = str(raw or "").strip().upper()
        if _LCSC.match(s) and s not in wanted:
            wanted.append(s)
    cache = _load_cache() if use_cache else {}
    now = time.time()
    parts: Dict[str, Any] = {}
    not_listed: List[str] = []
    errors: Dict[str, str] = {}
    started = time.time()
    offline: Optional[str] = None
    fetched = 0
    for lcsc in wanted:
        hit = cache.get(lcsc)
        if hit and now - float(hit.get("t", 0)) < CACHE_TTL_S:
            if hit.get("part"):
                parts[lcsc] = dict(hit["part"], checkedAt=_iso(hit["t"]))
            else:
                not_listed.append(lcsc)
            continue
        if offline:
            errors[lcsc] = f"not checked ({offline})"
            continue
        if fetched >= MAX_PARTS or time.time() - started > budget_s:
            errors[lcsc] = "not checked (time/part budget of one call used up)"
            continue
        try:
            data = fetch(lcsc)
            fetched += 1
        except Exception as exc:  # network down, timeout, HTTP error: stop asking
            offline = f"JLC live search unreachable: {type(exc).__name__}: {str(exc)[:120]}"
            errors[lcsc] = offline
            continue
        t = time.time()
        part = parse_answer(lcsc, data)
        cache[lcsc] = {"t": t, "part": part}
        if part:
            parts[lcsc] = dict(part, checkedAt=_iso(t))
        else:
            not_listed.append(lcsc)
    if use_cache and fetched:
        _save_cache(cache)
    out: Dict[str, Any] = {
        "source": "jlc-live",
        "fetchedAt": _iso(time.time()),
        "parts": parts,
        "notListed": not_listed,
        "errors": errors,
        "requests": fetched,
    }
    if offline:
        out["offline"] = offline
    return out


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M", time.localtime(t))
