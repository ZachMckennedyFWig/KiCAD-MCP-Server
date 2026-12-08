"""``audit_imported_footprints``: pin-map review of footprints that are not KiCad's own
(MCP_ISSUES #140, #135, wishlist #29).

BC_Player v3 was ordered with an EasyEDA footprint whose pads 3 and 4 were numbered the other
way from the real part (an RGB LED: green and blue swapped), and an encoder whose EasyEDA
slots were 0.75 mm off. DRC, ERC, schematic parity and even JLC's placement preview cannot
see this kind of fault: they all use the same footprint, so a footprint that disagrees with
the part agrees with everything else. Only the maker's outline drawing can show it.

This tool makes that review cheap and keeps track of it:

* it lists every footprint from a project library (``fp-lib-table`` next to the project) or
  with an EasyEDA marker, grouped by footprint + LCSC number;
* per group it gives the pad map (number, footprint-local position, size, net of the first
  ref), pads that share a number (joined inside the part, e.g. tact switch rows), and a
  geometry hash;
* ``datasheets:true`` downloads each part's datasheet (JLC's own copy first), picks the pages
  most likely to hold the outline / land pattern / pin table, and renders them as PNGs next
  to a drawing of our footprint's numbered pads, so a person (or Claude) compares the two
  side by side;
* ``reviews:[{footprint|ref, verdict, note}]`` records the result in
  ``<project>.kicad_mcp.json`` under ``pinmapReview``. A recorded review goes stale when the
  footprint's pad geometry changes (``changed``).

Verdicts: ``ok`` (matches the drawing), ``issue`` (known mismatch, with a note on the fix or
workaround), ``bringup`` (the drawing cannot prove it; check on hardware, e.g. a slim SATA
connector whose drawing has no pin numbers). ``design_audit`` fails the pre-order stage while
any imported footprint is unreviewed or changed.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

SETTINGS_KEY = "pinmapReview"
VERDICTS = ("ok", "issue", "bringup")

#: Words that mark a datasheet page with the drawing or pin table we need (English and the
#: Chinese used by most LCSC makers), in three weights. Dimension-unit notes sit on the drawing
#: itself; drawing titles name it; the loose words also appear in feature lists and
#: ordering notes, so they only break ties.
PAGE_UNIT_NOTES = (
    "unit: mm",
    "units: mm",
    "unit:mm",
    "unit : mm",
    "unit(mm)",
    "unit: millimet",
    "dimensions in mm",
    "dimensions are in",
    "all dimensions",
    "tolerance",
    "单位",
    "公差",
)
PAGE_TITLES = (
    "outline drawing",
    "package outline",
    "package dimension",
    "mechanical dimension",
    "mechanical drawing",
    "land pattern",
    "recommended pad",
    "recommended land",
    "recommended pcb",
    "pcb layout",
    "pad layout",
    "soldering pattern",
    "footprint",
    "top view",
    "bottom view",
    "pin configuration",
    "pin assignment",
    "pin description",
    "外形尺寸",
    "封装尺寸",
    "外观尺寸",
    "推荐焊盘",
    "焊盘",
    "引脚",
    "脚位",
    "电路图",
)
PAGE_WORDS = (
    "outline",
    "dimension",
    "package",
    "recommended",
    "pin",
    "terminal",
    "circuit",
    "schematic",
    "mounting",
    "p.c.b",
    "外形",
    "尺寸",
    "安装",
    "端子",
)


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


# --------------------------------------------------------------------------- #
# Which footprints are "imported"
# --------------------------------------------------------------------------- #


def project_libraries(board_path: str) -> List[str]:
    """Nicknames in the project's own ``fp-lib-table`` (libraries that live with the project:
    imported or hand-made footprints)."""
    table = Path(board_path).with_name("fp-lib-table")
    try:
        text = table.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return re.findall(r'\(lib\s+\(name\s+"?([^")\s]+)"?\)', text)


def imported_origin(fp: Dict[str, Any], project_libs: Sequence[str]) -> Optional[str]:
    """Why a board footprint needs a pin-map review, or None (a KiCad library footprint)."""
    from commands.easyeda_import import easyeda_origin

    why = easyeda_origin(fp)
    if why:
        return why
    lib = str(fp.get("libId") or "").split(":")[0] if ":" in str(fp.get("libId")) else ""
    if lib and lib in project_libs:
        return f"project library {lib}"
    return None


def _local_pads(fp: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Pads in footprint coordinates (the board file stores them that way), with the pad angle
    relative to the footprint, sorted by number then position."""
    rot = float((fp.get("at") or (0, 0, 0))[2] or 0.0)
    pads = []
    for p in fp.get("pads") or []:
        if p.get("type") == "np_thru_hole" and not p.get("number"):
            continue
        size = p.get("size") or (0.0, 0.0)
        angle = (float(p.get("angle") or 0.0) - rot) % 180.0
        pads.append(
            {
                "number": str(p.get("number") or ""),
                "x": round(float(p.get("x") or 0.0), 3),
                "y": round(float(p.get("y") or 0.0), 3),
                "w": round(float(size[0]), 3),
                "h": round(float(size[1]), 3),
                "angle": round(angle, 1),
                "type": p.get("type") or "",
                "net": p.get("net") or "",
            }
        )
    return sorted(pads, key=lambda d: (_num_key(d["number"]), d["x"], d["y"]))


def _num_key(num: str) -> Tuple[Any, ...]:
    # (kind, number, text) per token so numbers and text never compare with each other
    return tuple(
        (0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.findall(r"\d+|\D+", num or "")
    ) or (
        (1, 0, ""),
    )


def geometry_hash(pads: Sequence[Dict[str, Any]]) -> str:
    """Hash of pad numbers, positions, sizes and angles (not nets): a review goes stale when
    this changes."""
    parts = [
        f"{p['number']}@{p['x']:.2f},{p['y']:.2f}/{p['w']:.2f}x{p['h']:.2f}/{p['angle']:.0f}"
        for p in pads
    ]
    return hashlib.sha1("|".join(sorted(parts)).encode("utf-8")).hexdigest()[:12]


def group_key(lib_id: str, lcsc: str) -> str:
    return f"{lib_id}|{lcsc}" if lcsc else lib_id


def imported_groups(
    board_text: str, board_path: str, refs: Optional[Sequence[str]] = None
) -> List[Dict[str, Any]]:
    """Imported footprints grouped by (footprint, LCSC): refs, pads of the first ref, shared
    pad numbers, geometry hash."""
    from utils.board_footprints import iter_footprints, lcsc_of

    libs = project_libraries(board_path)
    wanted = {r.upper() for r in refs or []}
    groups: Dict[str, Dict[str, Any]] = {}
    for fp in iter_footprints(board_text):
        ref = fp.get("ref") or ""
        if not ref or (wanted and ref.upper() not in wanted):
            continue
        why = imported_origin(fp, libs)
        if not why:
            continue
        lcsc = (lcsc_of(fp) or "").upper()
        key = group_key(fp.get("libId") or fp.get("name") or "", lcsc)
        g = groups.get(key)
        if g is None:
            pads = _local_pads(fp)
            numbers: Dict[str, int] = {}
            for p in pads:
                if p["number"]:
                    numbers[p["number"]] = numbers.get(p["number"], 0) + 1
            g = groups[key] = {
                "key": key,
                "footprint": fp.get("libId") or fp.get("name") or "",
                "lcsc": lcsc,
                "value": fp.get("value") or "",
                "origin": why,
                "refs": [],
                "pads": pads,
                "sharedNumbers": {n: c for n, c in numbers.items() if c > 1},
                "hash": geometry_hash(pads),
                "side": "bottom" if str(fp.get("layer", "")).startswith("B.") else "top",
            }
        g["refs"].append(ref)
    return sorted(groups.values(), key=lambda g: _num_key(g["refs"][0]))


# --------------------------------------------------------------------------- #
# Review records
# --------------------------------------------------------------------------- #


def review_status(group: Dict[str, Any], records: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """(status, record): ``unreviewed``, ``changed`` (pads moved since the review) or the
    recorded verdict."""
    rec = records.get(group["key"]) or {}
    if not rec:
        return "unreviewed", {}
    if rec.get("hash") and rec["hash"] != group["hash"]:
        return "changed", rec
    return str(rec.get("verdict") or "unreviewed"), rec


def apply_reviews(
    groups: Sequence[Dict[str, Any]], records: Dict[str, Any], reviews: Any
) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """Record ``[{footprint|ref|key, verdict, note}]``; returns (records, recorded keys, errors)."""
    by_ref = {r.upper(): g for g in groups for r in g["refs"]}
    by_fp: Dict[str, List[Dict[str, Any]]] = {}
    for g in groups:
        by_fp.setdefault(g["footprint"], []).append(g)
        by_fp.setdefault(g["footprint"].split(":")[-1], []).append(g)
    recorded: List[str] = []
    errors: List[str] = []
    out = dict(records)
    for item in reviews or []:
        if not isinstance(item, dict):
            errors.append(f"review {item!r}: give {{footprint|ref, verdict, note}}")
            continue
        verdict = str(item.get("verdict") or "").lower()
        if verdict not in VERDICTS:
            errors.append(f"review {item}: verdict must be one of {', '.join(VERDICTS)}")
            continue
        targets: List[Dict[str, Any]] = []
        if item.get("key"):
            targets = [g for g in groups if g["key"] == item["key"]]
        elif item.get("ref"):
            hit = by_ref.get(str(item["ref"]).upper())
            targets = [hit] if hit else []
        elif item.get("footprint"):
            targets = by_fp.get(str(item["footprint"]), [])
        if not targets:
            errors.append(f"review {item}: no imported footprint matches")
            continue
        if verdict in ("issue", "bringup") and not str(item.get("note") or "").strip():
            errors.append(
                f"review {item}: verdict {verdict} needs a note (what is wrong / what to check)"
            )
            continue
        for g in targets:
            out[g["key"]] = {
                "verdict": verdict,
                "note": str(item.get("note") or "")[:600],
                "hash": g["hash"],
                "lcsc": g["lcsc"],
                "refs": g["refs"][:40],
                "reviewedAt": time.strftime("%Y-%m-%dT%H:%M"),
            }
            recorded.append(g["key"])
    return out, recorded, errors


# --------------------------------------------------------------------------- #
# Datasheet pages and the footprint drawing
# --------------------------------------------------------------------------- #


def score_pages(doc: Any) -> List[Tuple[float, int]]:
    """(score, page index), best first.

    A drawing page has a dimension-unit note, a drawing title, and its area is mostly a
    drawing: vector lines (counted above the document's least, since headers and frames
    repeat on every page) or a large embedded image (scanned or pasted drawings). Feature
    lists ("Outline Dimensions: 1.6 x 1.5 mm" on a cover page) match only the loose words."""
    feats = []
    for i, page in enumerate(doc):
        text = (page.get_text() or "").lower()
        area = max(float(page.rect.width * page.rect.height), 1.0)
        try:
            lines = sum(
                1
                for d in page.get_drawings()
                for it in d.get("items") or ()
                if it[0] in ("l", "re", "c")
            )
        except Exception:
            lines = 0
        img = 0.0
        try:
            for info in page.get_image_info():
                x0, y0, x1, y1 = info["bbox"]
                w = max(0.0, min(x1, page.rect.x1) - max(x0, page.rect.x0))
                h = max(0.0, min(y1, page.rect.y1) - max(y0, page.rect.y0))
                if w * h > 0.01 * area:
                    img += w * h
        except Exception:
            pass
        feats.append((i, text, lines, min(img / area, 0.7)))
    base = min((f[2] for f in feats), default=0)
    scored = []
    for i, text, lines, img in feats:
        score = (
            4.0 * sum(1 for w in PAGE_UNIT_NOTES if w in text)
            + 3.0 * sum(1 for w in PAGE_TITLES if w in text)
            + 1.0 * sum(1 for w in PAGE_WORDS if w in text)
            + min((lines - base) / 60.0, 8.0)
            + 8.0 * img
        )
        if len(text.strip()) < 60 and img:
            score += 2.0  # a scanned drawing sheet
        if i == 0 and len(feats) == 1:
            score += 0.5
        scored.append((round(score, 2), i))
    return sorted(scored, key=lambda t: (-t[0], t[1]))


def render_datasheet_pages(
    pdf_path: Path, out_dir: Path, stem: str, pages: int, dpi: int
) -> List[Dict[str, Any]]:
    from commands.datasheet_pdf import _open

    doc = _open(pdf_path)
    try:
        picked = [i for _, i in score_pages(doc)[: max(1, pages)]]
        out = []
        for i in sorted(picked):
            page = doc[i]
            longest = max(page.rect.width, page.rect.height) or 1.0
            use_dpi = min(dpi, int(2200 * 72 / longest))  # long side <= 2200 px
            pix = page.get_pixmap(dpi=max(60, use_dpi))
            path = out_dir / f"{stem}_ds_p{i + 1}.png"
            pix.save(str(path))
            out.append({"page": i + 1, "png": str(path)})
        return out
    finally:
        doc.close()


_PALETTE = [
    (0.85, 0.33, 0.10),
    (0.00, 0.45, 0.74),
    (0.47, 0.67, 0.19),
    (0.49, 0.18, 0.56),
    (0.93, 0.69, 0.13),
    (0.30, 0.75, 0.93),
    (0.64, 0.08, 0.18),
    (0.25, 0.25, 0.25),
]


def _pad_corners(p: Dict[str, Any]) -> List[Tuple[float, float]]:
    a = math.radians(-p["angle"])  # KiCad angles are counter-clockwise with y down
    c, s = math.cos(a), math.sin(a)
    hw, hh = p["w"] / 2, p["h"] / 2
    return [
        (p["x"] + dx * c - dy * s, p["y"] + dx * s + dy * c)
        for dx, dy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))
    ]


def render_footprint(group: Dict[str, Any], path: Path, px: int = 900) -> str:
    """A top-view drawing of the footprint's pads with numbers and nets (PNG)."""
    from commands.datasheet_pdf import _pymupdf

    mupdf = _pymupdf()
    pads = group["pads"]
    pts = [pt for p in pads for pt in _pad_corners(p)] or [(0.0, 0.0)]
    x0, x1 = min(x for x, _ in pts), max(x for x, _ in pts)
    y0, y1 = min(y for _, y in pts), max(y for _, y in pts)
    span = max(x1 - x0, y1 - y0, 1.0)
    margin, head = 40.0, 60.0
    scale = (px - 2 * margin) / span
    width = (x1 - x0) * scale + 2 * margin
    height = (y1 - y0) * scale + 2 * margin + head
    doc = mupdf.open()
    try:
        page = doc.new_page(width=max(width, 420), height=height)

        def m(x: float, y: float) -> Any:
            return mupdf.Point(margin + (x - x0) * scale, head + margin + (y - y0) * scale)

        refs = group["refs"]
        title = f"{group['footprint']}  {group['lcsc']}"
        sub = (
            f"{', '.join(refs[:6])}{' +%d' % (len(refs) - 6) if len(refs) > 6 else ''}  -  "
            f"TOP VIEW as placed on {'B' if group['side'] == 'bottom' else 'F'}.Cu "
            f"(footprint axes, +x right, +y down)"
        )
        page.insert_text((10, 18), title[:110], fontsize=11)
        page.insert_text((10, 36), sub[:140], fontsize=8)
        # origin cross
        o = m(0, 0)
        page.draw_line(mupdf.Point(o.x - 8, o.y), mupdf.Point(o.x + 8, o.y), color=(0.6, 0.6, 0.6))
        page.draw_line(mupdf.Point(o.x, o.y - 8), mupdf.Point(o.x, o.y + 8), color=(0.6, 0.6, 0.6))
        colours: Dict[str, Tuple[float, float, float]] = {}
        for p in pads:
            num = p["number"] or "-"
            col = colours.setdefault(num, _PALETTE[len(colours) % len(_PALETTE)])
            poly = [m(x, y) for x, y in _pad_corners(p)]
            page.draw_polyline(poly + [poly[0]], color=col, fill=col, fill_opacity=0.35, width=1.2)
            c = m(p["x"], p["y"])
            fs = max(7.0, min(16.0, min(p["w"], p["h"]) * scale * 0.55))
            page.insert_text((c.x - fs * 0.3 * len(num), c.y + fs * 0.35), num, fontsize=fs)
            if p["net"]:
                net = p["net"].split("/")[-1][:14]
                page.insert_text(
                    (c.x - 2.2 * len(net), c.y + fs * 0.35 + 10),
                    net,
                    fontsize=7,
                    color=(0.2, 0.2, 0.2),
                )
            if num in ("1", "A1"):
                page.draw_circle(
                    mupdf.Point(poly[0].x, poly[0].y), 4, color=(0, 0, 0), fill=(0, 0, 0)
                )
        pix = page.get_pixmap(dpi=72)
        pix.save(str(path))
    finally:
        doc.close()
    return str(path)


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #


class PinmapReview:
    def __init__(self, iface: Any) -> None:
        self.iface = iface

    def _board_path(self, params: Dict[str, Any]) -> Optional[str]:
        if params.get("boardPath"):
            return str(params["boardPath"])
        try:
            return self.iface._current_board_path()
        except Exception:
            return None

    def audit_imported_footprints(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from utils import mcp_project_settings as settings

        board_path = self._board_path(params)
        if not board_path or not Path(board_path).is_file():
            return _fail("No board: open a project or pass boardPath (a saved .kicad_pcb)")
        text = Path(board_path).read_text(encoding="utf-8", errors="replace")
        groups = imported_groups(text, board_path, params.get("refs"))
        data = settings.load(board_path)
        records = dict(data.get(SETTINGS_KEY) or {})

        recorded: List[str] = []
        errors: List[str] = []
        if params.get("reviews"):
            records, recorded, errors = apply_reviews(groups, records, params["reviews"])
            if recorded:
                data[SETTINGS_KEY] = records
                settings.save(board_path, data)

        out_dir: Optional[Path] = None
        if params.get("datasheets"):
            out_dir = Path(
                params.get("outputDir") or Path(board_path).parent / "build" / "pinmap_review"
            )
            out_dir.mkdir(parents=True, exist_ok=True)

        only_open = bool(params.get("onlyOpen", True))
        rows = []
        counts: Dict[str, int] = {}
        for g in groups:
            status, rec = review_status(g, records)
            counts[status] = counts.get(status, 0) + 1
            row: Dict[str, Any] = {
                "key": g["key"],
                "footprint": g["footprint"],
                "lcsc": g["lcsc"],
                "value": g["value"],
                "refs": (
                    g["refs"] if len(g["refs"]) <= 8 else g["refs"][:8] + [f"+{len(g['refs']) - 8}"]
                ),
                "status": status,
                "origin": g["origin"],
                "padCount": len(g["pads"]),
            }
            if g["sharedNumbers"]:
                row["sharedNumbers"] = g["sharedNumbers"]
            if rec.get("note"):
                row["note"] = rec["note"]
            if params.get("detail") == "full":
                row["pads"] = g["pads"]
                row["hash"] = g["hash"]
            if out_dir is not None and (not only_open or status in ("unreviewed", "changed")):
                stem = re.sub(
                    r"[^A-Za-z0-9_.-]+", "_", g["refs"][0] + "_" + g["footprint"].split(":")[-1]
                )[:80]
                files: Dict[str, Any] = {}
                try:
                    files["footprint"] = render_footprint(g, out_dir / f"{stem}_footprint.png")
                except Exception as exc:
                    files["footprintError"] = f"{type(exc).__name__}: {exc}"
                if g["lcsc"]:
                    try:
                        from commands.datasheet_pdf import resolve_pdf

                        pdf, origin = resolve_pdf(g["lcsc"], refresh=bool(params.get("refresh")))
                        files["datasheet"] = str(pdf)
                        files["pages"] = render_datasheet_pages(
                            pdf,
                            out_dir,
                            stem,
                            int(params.get("pages") or 3),
                            int(params.get("dpi") or 130),
                        )
                    except Exception as exc:
                        files["datasheetError"] = str(exc)[:240]
                else:
                    files["datasheetError"] = (
                        "no LCSC number on the footprint: find the maker's drawing by hand"
                    )
                row["files"] = files
            rows.append(row)

        open_rows = [r for r in rows if r["status"] in ("unreviewed", "changed")]
        bringup = [r for r in rows if r["status"] == "bringup"]
        issues = [r for r in rows if r["status"] == "issue"]
        lines = [
            (
                f"{len(groups)} imported footprint(s): "
                + ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
                if groups
                else "no imported footprints (all from KiCad's libraries)"
            )
        ]
        for r in open_rows[:12]:
            lines.append(f"  REVIEW {r['status']}: {r['refs'][0]} {r['footprint']} {r['lcsc']}")
        for r in issues[:8]:
            lines.append(f"  issue: {r['refs'][0]} {r['footprint']}: {r.get('note', '')[:120]}")
        for r in bringup[:8]:
            lines.append(f"  bring-up: {r['refs'][0]} {r['footprint']}: {r.get('note', '')[:120]}")
        if open_rows and out_dir is None:
            lines.append(
                "  run with datasheets:true to render each datasheet's drawing pages beside the "
                "footprint's numbered pads, compare them, then record reviews:[{ref, verdict, note}]"
            )
        if recorded:
            lines.append(f"  recorded {len(recorded)} review(s)")
        limit = int(params.get("limit") or 40)
        result: Dict[str, Any] = {
            "success": True,
            "ok": not open_rows,
            "message": "\n".join(lines),
            "counts": counts,
            "parts": rows[:limit],
            "partsTruncated": len(rows) > limit,
            "howToReview": (
                "For each part: open files.pages (the maker's drawing) and files.footprint (our pads, "
                "top view). Check the drawing's view side (top / bottom / 'as seen from the "
                "component side'), then: every pad number sits where the drawing puts that pin; "
                "pads that share a number are the ones the part joins inside; the anode / common / "
                "pin 1 / key side matches. Anything the drawing cannot prove: verdict bringup."
            ),
        }
        if out_dir is not None:
            result["outputDir"] = str(out_dir)
        if recorded:
            result["recorded"] = recorded
        if errors:
            result["errors"] = errors
            result["success"] = not (params.get("reviews") and not recorded)
        return result


def pinmap_review_routes(iface: Any) -> Dict[str, Any]:
    return {"audit_imported_footprints": PinmapReview(iface).audit_imported_footprints}
