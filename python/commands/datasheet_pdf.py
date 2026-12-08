"""Datasheet lookup: find text in a PDF, render a page as an image (MCP_WISHLIST, Schematic).

pypdf/pdftotext mangle multi-column pin tables, and ``pdftoppm`` is often not
installed, so pin maps were read by rendering the page and looking at it.
These tools do both inside the worker with PyMuPDF (``pymupdf``, already a
dependency for board/schematic views):

* ``datasheet_find {pdf, text}`` -> pages that contain the text, with snippets;
* ``datasheet_page {pdf, page, dpi?, crop?}`` -> the page as a PNG/JPEG image.

``pdf`` is a local path, an http(s) URL (downloaded once into
``<cache>/datasheets``, ``~/.kicad-mcp/cache`` on Windows) or an LCSC number
(``C25804``: the datasheet URL from the local JLC catalog, else LCSC's).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("kicad_interface")

USER_AGENT = "kicad-mcp/1.0 (+https://github.com/mixelpixx/KiCAD-MCP-Server)"
MAX_DOWNLOAD_BYTES = 80 * 1024 * 1024
MAX_PIXELS = 2600  # longest side of a rendered page
LCSC_DATASHEET_URL = "https://www.lcsc.com/datasheet/{lcsc}.pdf"


class DatasheetError(RuntimeError):
    pass


def _pymupdf():
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except ImportError:
        try:
            import fitz  # type: ignore

            return fitz
        except ImportError as exc:
            raise DatasheetError(
                "PDF support needs PyMuPDF: pip install pymupdf (listed in requirements.txt)"
            ) from exc


def cache_dir() -> Path:
    from utils.platform_helper import PlatformHelper

    return PlatformHelper.get_cache_dir() / "datasheets"


def _download(url: str, dest: Path, timeout: float = 60.0) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - user URL
            data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise DatasheetError(f"download failed: HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise DatasheetError(f"download failed for {url}: {exc}") from exc
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise DatasheetError(f"{url} is larger than {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB")
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise DatasheetError(
            f"{url} did not return a PDF (got {data[:40]!r}); download it and pass the path"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _lcsc_url(lcsc: str, db_path: Optional[str]) -> str:
    """Datasheet URL of an LCSC part from the local catalog, else LCSC's own."""
    try:
        from commands.jlc_sourcing import PartsDB

        with PartsDB.open(db_path) as db:
            row = db.conn.execute(
                f"SELECT {db.c_datasheet} FROM [{db.relation}] WHERE lcsc = ? LIMIT 1",
                (db._key(lcsc),),
            ).fetchone()
            if row and row[0] and str(row[0]).startswith("http"):
                return str(row[0])
    except Exception as exc:  # catalog missing or unreadable: fall back
        logger.debug(f"datasheet url lookup for {lcsc}: {exc}")
    return LCSC_DATASHEET_URL.format(lcsc=lcsc)


def _resolve_lcsc(lcsc: str, refresh: bool, db_path: Optional[str]) -> Tuple[Path, str]:
    """An LCSC part's datasheet, cached as ``lcsc_<C>.pdf`` (MCP_ISSUES #140).

    Tries JLC's signed link to its own copy first (lcsc.com's datasheet URLs often answer with
    a JavaScript page, not the PDF), then the catalog's URL, then LCSC's. Every failure is kept
    so the error says what was tried."""
    dest = cache_dir() / f"lcsc_{lcsc}.pdf"
    if dest.is_file() and not refresh:
        return dest, "cache"
    urls: List[str] = []
    errors: List[str] = []
    try:
        from commands.jlc_live import datasheet_urls

        urls += datasheet_urls(lcsc)
    except Exception as exc:  # offline, JLC changed its answer
        errors.append(f"JLC search: {type(exc).__name__}: {str(exc)[:80]}")
    for url in (_lcsc_url(lcsc, db_path), LCSC_DATASHEET_URL.format(lcsc=lcsc)):
        if url not in urls:
            urls.append(url)
    for url in urls:
        try:
            _download(url, dest)
            return dest, "lcsc-download"
        except DatasheetError as exc:
            errors.append(str(exc)[:160])
    raise DatasheetError(f"no PDF for {lcsc}: " + "; ".join(errors))


def resolve_pdf(pdf: Any, refresh: bool = False, db_path: Optional[str] = None) -> Tuple[Path, str]:
    """(local file, origin) for a path, URL or LCSC number."""
    raw = str(pdf or "").strip()
    if not raw:
        raise DatasheetError("pdf is required (a path, an http(s) URL or an LCSC number)")
    origin = "file"
    if re.fullmatch(r"[Cc]\d{2,10}", raw):
        return _resolve_lcsc(raw.upper(), refresh, db_path)
    if re.match(r"^https?://", raw, re.I):
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        tail = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw.rsplit("/", 1)[-1].split("?")[0])[:60]
        if not tail.lower().endswith(".pdf"):
            tail += ".pdf"
        dest = cache_dir() / f"{digest}_{tail}"
        if refresh or not dest.is_file():
            _download(raw, dest)
            return dest, "download" if origin == "file" else "lcsc-download"
        return dest, "cache"
    path = Path(raw).expanduser()
    if not path.is_file():
        raise DatasheetError(f"PDF not found: {path}")
    return path, origin


def _open(path: Path):
    mupdf = _pymupdf()
    try:
        doc = mupdf.open(str(path))
    except Exception as exc:
        raise DatasheetError(f"cannot open {path.name} as a PDF: {exc}") from exc
    if getattr(doc, "needs_pass", False):
        doc.close()
        raise DatasheetError(f"{path.name} is password protected")
    return doc


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("­", "").replace("-\n", "")).strip()


def datasheet_find(params: Dict[str, Any]) -> Dict[str, Any]:
    """Pages of a PDF containing ``text`` (case-insensitive; regex with ``regex: true``)."""
    query = params.get("text")
    if not query or not str(query).strip():
        return {"success": False, "message": "text is required"}
    try:
        max_results = max(1, min(int(params.get("maxResults", 10) or 10), 200))
        snippet_len = max(20, min(int(params.get("snippetChars", 160) or 160), 600))
    except (TypeError, ValueError):
        return {"success": False, "message": "maxResults/snippetChars must be integers"}
    try:
        if params.get("regex"):
            rx = re.compile(str(query), re.I)
        else:
            words = [re.escape(w) for w in str(query).split()]
            rx = re.compile(r"\s*".join(words) if len(words) > 1 else words[0], re.I)
    except re.error as exc:
        return {"success": False, "message": f"bad regex: {exc}"}
    try:
        path, origin = resolve_pdf(
            params.get("pdf"), bool(params.get("refresh")), params.get("dbPath")
        )
        doc = _open(path)
    except DatasheetError as exc:
        return {"success": False, "message": str(exc)}
    hits: List[Dict[str, Any]] = []
    total_hits = 0
    pages_matched = 0
    pages_with_text = 0
    try:
        page_count = doc.page_count
        for index in range(page_count):
            text = _norm(doc.load_page(index).get_text("text") or "")
            if text:
                pages_with_text += 1
            found = list(rx.finditer(text))
            if not found:
                continue
            total_hits += len(found)
            pages_matched += 1
            if len(hits) < max_results:
                m = found[0]
                half = max(0, (snippet_len - (m.end() - m.start())) // 2)
                a, b = max(0, m.start() - half), min(len(text), m.end() + half)
                snippet = ("…" if a > 0 else "") + text[a:b] + ("…" if b < len(text) else "")
                hits.append({"page": index + 1, "count": len(found), "snippet": snippet})
    finally:
        doc.close()
    out: Dict[str, Any] = {
        "success": True,
        "message": (
            f"'{query}' on {pages_matched} of {page_count} page(s) ({total_hits} match(es))"
            + (f"; first {len(hits)} shown" if pages_matched > len(hits) else "")
            if hits
            else f"'{query}' not found in {page_count} page(s)"
        ),
        "pdf": str(path),
        "source": origin,
        "pageCount": page_count,
        "matches": total_hits,
        "pagesMatched": pages_matched,
        "pages": hits,
    }
    if pages_with_text == 0:
        out["warnings"] = ["No text layer (scanned PDF?): use datasheet_page to look at the pages"]
    return out


def _crop_rect(crop: Any, width: float, height: float):
    """Crop given as fractions {left, top, right, bottom} (0..1) or [x0, y0, x1, y1]."""
    if crop is None:
        return None
    if isinstance(crop, dict):
        vals = [
            crop.get("left", 0),
            crop.get("top", 0),
            crop.get("right", 1),
            crop.get("bottom", 1),
        ]
    elif isinstance(crop, (list, tuple)) and len(crop) == 4:
        vals = list(crop)
    else:
        raise DatasheetError("crop must be {left, top, right, bottom} fractions (0..1)")
    try:
        x0, y0, x1, y1 = (float(v) for v in vals)
    except (TypeError, ValueError) as exc:
        raise DatasheetError("crop values must be numbers") from exc
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise DatasheetError("crop needs 0 <= left < right <= 1 and 0 <= top < bottom <= 1")
    return x0 * width, y0 * height, x1 * width, y1 * height


def datasheet_page(params: Dict[str, Any]) -> Dict[str, Any]:
    """Render one PDF page (1-based) to PNG/JPEG, optionally cropped."""
    fmt = str(params.get("format") or "png").lower()
    if fmt in ("jpeg",):
        fmt = "jpg"
    if fmt not in ("png", "jpg"):
        return {"success": False, "message": "format must be png or jpg"}
    try:
        page_no = int(params.get("page", 1))
        dpi = float(params.get("dpi", 110) or 110)
    except (TypeError, ValueError):
        return {"success": False, "message": "page and dpi must be numbers"}
    dpi = max(30.0, min(dpi, 400.0))
    try:
        mupdf = _pymupdf()
        path, origin = resolve_pdf(
            params.get("pdf"), bool(params.get("refresh")), params.get("dbPath")
        )
        doc = _open(path)
    except DatasheetError as exc:
        return {"success": False, "message": str(exc)}
    try:
        page_count = doc.page_count
        if not 1 <= page_no <= page_count:
            return {
                "success": False,
                "message": f"page {page_no} out of range (the PDF has {page_count} pages)",
            }
        page = doc.load_page(page_no - 1)
        rect = page.rect
        try:
            crop = _crop_rect(params.get("crop"), rect.width, rect.height)
        except DatasheetError as exc:
            return {"success": False, "message": str(exc)}
        clip = None
        w_pt, h_pt = rect.width, rect.height
        if crop is not None:
            clip = mupdf.Rect(
                rect.x0 + crop[0], rect.y0 + crop[1], rect.x0 + crop[2], rect.y0 + crop[3]
            )
            w_pt, h_pt = clip.width, clip.height
        scale = dpi / 72.0
        longest = max(w_pt, h_pt) * scale
        notes: List[str] = []
        if longest > MAX_PIXELS:
            scale = MAX_PIXELS / max(w_pt, h_pt)
            notes.append(f"dpi lowered to {scale * 72:.0f} to keep the image under {MAX_PIXELS} px")
        pix = page.get_pixmap(matrix=mupdf.Matrix(scale, scale), clip=clip, alpha=False)
        if fmt == "jpg":
            try:
                data = pix.tobytes("jpg", jpg_quality=85)
            except TypeError:  # older PyMuPDF
                data = pix.tobytes("jpg")
        else:
            data = pix.tobytes("png")
        width, height = pix.width, pix.height
    finally:
        doc.close()

    out: Dict[str, Any] = {
        "success": True,
        "message": f"Page {page_no}/{page_count} of {path.name}: {width}x{height} px {fmt}",
        "pdf": str(path),
        "source": origin,
        "page": page_no,
        "pageCount": page_count,
        "dpi": round(scale * 72, 1),
        "width": width,
        "height": height,
        "format": fmt,
    }
    if notes:
        out["notes"] = notes
    output = params.get("outputPath")
    if output:
        target = Path(str(output)).expanduser()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            return {"success": False, "message": f"cannot write {target}: {exc}"}
        out["filePath"] = str(target)
        out["message"] += f", saved to {target}"
    else:
        out["imageData"] = base64.b64encode(data).decode("ascii")
    return out
