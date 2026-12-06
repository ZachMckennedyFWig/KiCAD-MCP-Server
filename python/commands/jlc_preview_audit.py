"""audit_jlc_preview: check JLC's assembly-preview screenshots against the board (MCP_ISSUES #137,
wishlist #23).

JLC's placement preview draws a magenta dot at each part model's pin 1 and a "+" at the
anode/positive terminal of polarised two-pin parts. Before the BC_Player_v3 order eleven ICs
were 90 deg off; finding them took ten minutes by hand per preview:

1. find the green board in the screenshot and map pixels to board mm with the board's
   Edge.Cuts bounding box (or a two-point calibration for zoomed crops);
2. find the magenta pin-1 dots (R, B > 190, G < 110 by default);
3. per part, compare the dot's angle about the part centre with pad 1's angle; an error
   snaps to a multiple of 90 deg and becomes a suggested ``lcscRotationOverrides`` entry
   (the correction the CPL applied now plus the error);
4. two-pin diodes / LEDs / polarised caps: which pad carries more mark pixels ("+"). KiCad
   puts the cathode of a diode on pad 1, so the "+" belongs on pad 2; a polarised cap's +
   is pad 1.

The correction the uploaded CPL applied per part comes from ``cplPath`` (the
``<board>_CPL_JLCPCB.csv`` that was uploaded) when given, else it is recomputed with
``fab_package``'s rules and the project's saved overrides. The result is recorded in
``<board>.kicad_mcp.json`` under ``jlcPreviewAudit`` (read by ``order_check``).

Only pure Python + Pillow + numpy; no pcbnew. Bottom-side previews (``side: "bottom"``) are
un-mirrored; their suggested signs follow the same rule but were not checked against a real
JLC bottom preview (each such suggestion says so).
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from utils.summarize import resolve_limit, summarize_items

Point = Tuple[float, float]

DEFAULT_DOT = {"rMin": 190, "bMin": 190, "gMax": 110}
DEFAULT_TOLERANCE_DEG = 20.0
SETTINGS_KEY = "jlcPreviewAudit"


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _norm180(a: float) -> float:
    a = (a + 180.0) % 360.0 - 180.0
    return 180.0 if a == -180.0 else a


# --------------------------------------------------------------------------- #
# Board geometry (text only)
# --------------------------------------------------------------------------- #

_NUM = r"(-?[\d.eE+-]+)"
_XY_KEYS = re.compile(r"\((start|end|mid|center|xy)\s+" + _NUM + r"\s+" + _NUM + r"\s*\)")


def edge_bbox(board_text: str) -> Optional[Tuple[float, float, float, float]]:
    """Bounding box (mm) of the board-level Edge.Cuts graphics of a .kicad_pcb text.

    Arcs count by their start/mid/end points, circles by centre +- radius: close enough to
    map a screenshot (the preview's green area is the same outline)."""
    from utils.paren_match import match_paren
    from utils.sexpr_format import iter_child_offsets

    xs: List[float] = []
    ys: List[float] = []
    for off in iter_child_offsets(board_text):
        if not board_text.startswith("(gr_", off):
            continue
        end = match_paren(board_text, off)
        if end == -1:
            continue
        chunk = board_text[off : end + 1]
        if not re.search(r'\(layer\s+"?Edge\.Cuts"?\s*\)', chunk):
            continue
        pts = {k: (float(x), float(y)) for k, x, y in _XY_KEYS.findall(chunk) if k != "xy"}
        for _k, x, y in _XY_KEYS.findall(chunk):
            xs.append(float(x))
            ys.append(float(y))
        if chunk.startswith("(gr_circle") and "center" in pts and "end" in pts:
            (cx, cy), (ex, ey) = pts["center"], pts["end"]
            r = math.hypot(ex - cx, ey - cy)
            xs += [cx - r, cx + r]
            ys += [cy - r, cy + r]
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def pad_xy(fp: Dict[str, Any], pad: Dict[str, Any]) -> Point:
    """Absolute pad position (mm): board files store pad ``at`` in the footprint's frame."""
    fx, fy, rot = fp["at"]
    t = math.radians(rot)
    x, y = pad["x"], pad["y"]
    return (fx + x * math.cos(t) + y * math.sin(t), fy - x * math.sin(t) + y * math.cos(t))


def board_parts(board_text: str) -> List[Dict[str, Any]]:
    """Footprints with absolute pad positions, side, LCSC and the body centre (pads bbox)."""
    from utils.board_footprints import iter_footprints, lcsc_of

    out = []
    for fp in iter_footprints(board_text):
        ref = fp.get("ref") or ""
        pads: List[Dict[str, Any]] = []
        xs: List[float] = []
        ys: List[float] = []
        for pad in fp.get("pads") or []:
            if pad.get("type") == "np_thru_hole" and not pad.get("number"):
                continue
            x, y = pad_xy(fp, pad)
            pads.append({"number": pad.get("number") or "", "x": x, "y": y})
            xs.append(x)
            ys.append(y)
        if not ref or not pads:
            continue
        out.append(
            {
                "ref": ref,
                "name": fp.get("name") or "",
                "side": "bottom" if str(fp.get("layer", "")).startswith("B.") else "top",
                "rot": float(fp["at"][2]),
                "pos": (float(fp["at"][0]), float(fp["at"][1])),
                "centre": ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2),
                "bbox": (min(xs), min(ys), max(xs), max(ys)),
                "pads": pads,
                "lcsc": lcsc_of(fp) or "",
                "attrs": list(fp.get("attrs") or []),
            }
        )
    return out


def pin1(part: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pad "1" (or "A1"), else None."""
    for name in ("1", "A1"):
        for p in part["pads"]:
            if p["number"] == name:
                return p
    return None


# --------------------------------------------------------------------------- #
# Image analysis
# --------------------------------------------------------------------------- #


def load_rgb(path: str) -> Any:
    import numpy as np
    from PIL import Image

    with Image.open(path) as im:
        return np.asarray(im.convert("RGB"), dtype=np.int16)


def green_mask(img: Any) -> Any:
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    return (g >= 60) & (g > r + 20) & (g > b + 10)


def color_mask(img: Any, spec: Dict[str, Any]) -> Any:
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    return (
        (r >= int(spec.get("rMin", 190)))
        & (b >= int(spec.get("bMin", 190)))
        & (g <= int(spec.get("gMax", 110)))
    )


def components(mask: Any, min_area: int = 1) -> List[Dict[str, Any]]:
    """4-connected components of a boolean mask: [{area, cx, cy, bbox(x0,y0,x1,y1)}]."""
    import numpy as np

    pts = np.argwhere(mask)
    if not len(pts):
        return []
    todo = {(int(y), int(x)) for y, x in pts}
    out = []
    while todo:
        seed = todo.pop()
        q = deque([seed])
        ys, xs = [seed[0]], [seed[1]]
        while q:
            y, x = q.popleft()
            for n in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if n in todo:
                    todo.discard(n)
                    q.append(n)
                    ys.append(n[0])
                    xs.append(n[1])
        if len(ys) >= min_area:
            out.append(
                {
                    "area": len(ys),
                    "cx": sum(xs) / len(xs),
                    "cy": sum(ys) / len(ys),
                    "bbox": (min(xs), min(ys), max(xs), max(ys)),
                }
            )
    return out


def board_px_bbox(img: Any, block: int = 4) -> Optional[Tuple[float, float, float, float]]:
    """Pixel bbox (x0, y0, x1, y1; edges, not centres) of the largest green region.

    Found on a downsampled mask (a block counts as green when a quarter of it is, which
    bridges parts and silkscreen on the board), then each edge is refined at full
    resolution to the first row/column that is at least 20 % green."""
    import numpy as np

    mask = green_mask(img)
    h, w = mask.shape
    hb, wb = h // block, w // block
    if hb < 2 or wb < 2:
        return None
    coarse = mask[: hb * block, : wb * block].reshape(hb, block, wb, block).mean(axis=(1, 3))
    comps = components(coarse >= 0.25)
    if not comps:
        return None
    best = max(comps, key=lambda c: c["area"])
    bx0, by0, bx1, by1 = best["bbox"]
    x0, x1 = bx0 * block, min(w, (bx1 + 1) * block)
    y0, y1 = by0 * block, min(h, (by1 + 1) * block)
    rows = mask[:, x0:x1].mean(axis=1)
    cols = mask[y0:y1, :].mean(axis=0)

    def first(profile: Any, lo: int, hi: int, step: int) -> int:
        rng = range(lo, hi, step)
        for i in rng:
            if 0 <= i < len(profile) and profile[i] >= 0.2:
                return i
        return lo

    top = first(rows, max(0, y0 - block), y0 + 2 * block, 1)
    bottom = first(rows, min(h - 1, y1 + block), y1 - 2 * block, -1)
    left = first(cols, max(0, x0 - block), x0 + 2 * block, 1)
    right = first(cols, min(w - 1, x1 + block), x1 - 2 * block, -1)
    del np
    return (float(left), float(top), float(right + 1), float(bottom + 1))


class PxMap:
    """Pixel (u, v) -> board mm, axis-aligned (scale + offset per axis)."""

    def __init__(self, sx: float, ox: float, sy: float, oy: float):
        self.sx, self.ox, self.sy, self.oy = sx, ox, sy, oy

    def __call__(self, u: float, v: float) -> Point:
        return (self.ox + u * self.sx, self.oy + v * self.sy)

    @property
    def px_per_mm(self) -> float:
        return 2.0 / (abs(self.sx) + abs(self.sy)) if self.sx and self.sy else 0.0

    @classmethod
    def from_bboxes(cls, px: Sequence[float], mm: Sequence[float], mirror: bool = False) -> "PxMap":
        u0, v0, u1, v1 = px
        x0, y0, x1, y1 = mm
        sx = (x1 - x0) / (u1 - u0)
        sy = (y1 - y0) / (v1 - v0)
        if mirror:  # a bottom view: the image's left edge is the board's right edge
            return cls(-sx, x1 + u0 * sx, sy, y0 - v0 * sy)
        return cls(sx, x0 - u0 * sx, sy, y0 - v0 * sy)

    @classmethod
    def from_points(cls, points: List[Dict[str, Any]]) -> "PxMap":
        if not isinstance(points, list) or len(points) != 2:
            raise ValueError("calibration.points needs two {px:[u,v], mm:[x,y]} items")
        (u1, v1), (u2, v2) = (tuple(map(float, p["px"])) for p in points)
        (x1, y1), (x2, y2) = (tuple(map(float, p["mm"])) for p in points)
        if abs(u2 - u1) < 1 or abs(v2 - v1) < 1:
            raise ValueError("calibration points must differ in both x and y")
        sx, sy = (x2 - x1) / (u2 - u1), (y2 - y1) / (v2 - v1)
        return cls(sx, x1 - u1 * sx, sy, y1 - v1 * sy)


# --------------------------------------------------------------------------- #
# Matching dots to parts
# --------------------------------------------------------------------------- #

_DIODE = re.compile(r"^(D_|LED|SOD-|SMA|SMB|SMC|DO-2|MiniMELF|MELF)", re.I)
_POLAR_CAP = re.compile(r"^(CP_|C_Elec|.*Tantal|.*Polar)", re.I)


def polarity_kind(part: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """(kind, pad that should carry JLC's "+") of a polarised two-pin part, else None."""
    numbers = {p["number"] for p in part["pads"]}
    if numbers != {"1", "2"}:
        return None
    prefix = re.match(r"[A-Za-z]*", part["ref"]).group(0).upper()
    if _POLAR_CAP.match(part["name"]) and prefix in ("C", "CP"):
        return ("polarised cap", "1")
    if prefix in ("D", "LED") or _DIODE.match(part["name"]):
        return ("diode/LED", "2")
    return None


def _owner(pt: Point, parts: List[Dict[str, Any]], margin: float) -> Optional[Dict[str, Any]]:
    best, area = None, None
    for p in parts:
        x0, y0, x1, y1 = p["bbox"]
        if x0 - margin <= pt[0] <= x1 + margin and y0 - margin <= pt[1] <= y1 + margin:
            a = (x1 - x0 + 2 * margin) * (y1 - y0 + 2 * margin)
            if area is None or a < area:
                best, area = p, a
    return best


def analyse_image(
    img: Any,
    pxmap: PxMap,
    parts: List[Dict[str, Any]],
    dot_spec: Dict[str, Any],
    mark_spec: Dict[str, Any],
    margin: float = 0.6,
) -> Dict[str, Any]:
    """Dots per part (multi-pin) and mark pixels per pad (two-pin polarised parts)."""
    ppm = pxmap.px_per_mm or 1.0
    min_area = max(2, int(round((0.12 * ppm) ** 2)))
    max_area = int(round((2.5 * ppm) ** 2))
    dots = [c for c in components(color_mask(img, dot_spec), min_area) if c["area"] <= max_area]
    h, w = img.shape[0], img.shape[1]
    corners = [pxmap(0, 0), pxmap(w, h)]
    vx0, vx1 = sorted((corners[0][0], corners[1][0]))
    vy0, vy1 = sorted((corners[0][1], corners[1][1]))
    visible = [p for p in parts if vx0 <= p["centre"][0] <= vx1 and vy0 <= p["centre"][1] <= vy1]
    per_part: Dict[str, List[Point]] = {}
    unmatched = 0
    for d in dots:
        pt = pxmap(d["cx"], d["cy"])
        owner = _owner(pt, visible, margin)
        if owner is None:
            unmatched += 1
            continue
        per_part.setdefault(owner["ref"], []).append(pt)
    marks: Dict[str, Dict[str, int]] = {}
    mmask = color_mask(img, mark_spec) if mark_spec != dot_spec else None
    for p in visible:
        if polarity_kind(p) is None:
            continue
        a, b = p["pads"][0], p["pads"][1]
        dist = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
        rad = max(0.3, 0.45 * dist) * ppm
        src = mmask if mmask is not None else color_mask(img, dot_spec)
        counts = {}
        for pad in p["pads"]:
            u, v = _inverse(pxmap, pad["x"], pad["y"])
            y0, y1 = max(0, int(v - rad)), min(h, int(v + rad) + 1)
            x0, x1 = max(0, int(u - rad)), min(w, int(u + rad) + 1)
            n = 0
            if y1 > y0 and x1 > x0:
                import numpy as np

                yy, xx = np.mgrid[y0:y1, x0:x1]
                disk = (yy - v) ** 2 + (xx - u) ** 2 <= rad * rad
                n = int((src[y0:y1, x0:x1] & disk).sum())
            counts[pad["number"]] = n
        marks[p["ref"]] = counts
    return {
        "dots": per_part,
        "dotCount": len(dots),
        "unmatchedDots": unmatched,
        "marks": marks,
        "visible": {p["ref"] for p in visible},
    }


def _inverse(m: PxMap, x: float, y: float) -> Point:
    return ((x - m.ox) / m.sx, (y - m.oy) / m.sy)


def angle_error(part: Dict[str, Any], dot: Point) -> Optional[float]:
    """Degrees the model's pin 1 (the dot) sits from pad 1 about the body centre, in the
    sense of a CPL rotation correction: adding it to the correction brings the dot onto
    pad 1 (KiCad/JLC rotations are counter-clockwise on screen; y points down)."""
    p1 = pin1(part)
    if p1 is None:
        return None
    cx, cy = part["centre"]
    if math.hypot(p1["x"] - cx, p1["y"] - cy) < 1e-3 or math.hypot(dot[0] - cx, dot[1] - cy) < 1e-3:
        return None
    a_dot = math.degrees(math.atan2(dot[1] - cy, dot[0] - cx))
    a_pad = math.degrees(math.atan2(p1["y"] - cy, p1["x"] - cx))
    return _norm180(a_dot - a_pad)


# --------------------------------------------------------------------------- #
# Current corrections
# --------------------------------------------------------------------------- #


def corrections_from_cpl(cpl_text: str, parts: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
    """``{ref: correction}`` of an uploaded JLC CPL: its rotation minus KiCad's."""
    out: Dict[str, float] = {}
    for row in csv.DictReader(io.StringIO(cpl_text)):
        ref = (row.get("Designator") or "").strip()
        part = parts.get(ref)
        if not part:
            continue
        try:
            jlc = float(row.get("Rotation") or 0)
        except ValueError:
            continue
        side_bottom = (row.get("Layer") or "").lower().startswith("b")
        delta = (part["rot"] - jlc) if side_bottom else (jlc - part["rot"])
        out[ref] = _norm180(delta)
    return out


def corrections_from_rules(board: Path, parts: List[Dict[str, Any]]) -> Dict[str, float]:
    """``{ref: correction}`` as ``fab_package`` would apply them now (saved overrides,
    the per-LCSC table, EasyEDA footprints, the footprint-name table)."""
    from commands import fab_package as fp_mod
    from utils.board_footprints import footprints_by_ref

    try:
        text = board.read_text(encoding="utf-8", errors="replace")
        fps = footprints_by_ref(text)
    except OSError:
        return {}
    overrides, fab_opts, _w, _e = fp_mod.merged_settings(board, {}, persist=False)
    rows = ["Ref,Val,Package,PosX,PosY,Rot,Side"]
    for p in parts:
        rows.append(
            f'"{p["ref"]}","","{p["name"]}",{p["pos"][0]},{-p["pos"][1]},{p["rot"]},{p["side"]}'
        )
    pos_csv = "\n".join(rows) + "\n"
    refs = [p["ref"] for p in parts]
    easyeda = fp_mod.easyeda_refs({r: fps[r] for r in refs if r in fps})
    _rows, corr, _missing = fp_mod.build_cpl(
        pos_csv,
        refs,
        fp_mod.rotation_rules("default"),
        overrides,
        easyeda,
        lcsc_by_ref={p["ref"]: p["lcsc"] for p in parts if p["lcsc"]},
        lcsc_overrides=fab_opts.get("lcscRotationOverrides"),
        known=fp_mod.KNOWN_LCSC_ROTATIONS,
    )
    out = {}
    for c in corr:
        d = c["jlc"] - c["kicad"]
        out[c["ref"]] = _norm180(-d if c["side"] == "Bottom" else d)
    return out


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _image_specs(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ValueError("images must be a path or a list of paths / {path, side?, calibration?}")
    out = []
    for i, item in enumerate(raw):
        spec = {"path": item} if isinstance(item, str) else dict(item or {})
        if not spec.get("path"):
            raise ValueError(f"images[{i}] needs a path")
        if not os.path.isfile(str(spec["path"])):
            raise ValueError(f"images[{i}]: {spec['path']} not found")
        out.append(spec)
    return out


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def audit_jlc_preview(params: Dict[str, Any]) -> Dict[str, Any]:
    """Pin-1 dots and "+" marks of JLC preview screenshots against the board (#137)."""
    try:
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError as exc:  # pragma: no cover - both ship with the server
        return _fail(f"audit_jlc_preview needs Pillow and numpy ({exc})")
    board_arg = params.get("boardPath") or params.get("board")
    if not board_arg or not os.path.isfile(str(board_arg)):
        return _fail("boardPath must name an existing .kicad_pcb")
    board = Path(str(board_arg)).resolve()
    try:
        specs = _image_specs(params.get("images"))
        tol = float(params.get("toleranceDeg", DEFAULT_TOLERANCE_DEG))
        dot_spec = dict(DEFAULT_DOT, **(params.get("dotColor") or {}))
        mark_spec = dict(DEFAULT_DOT, **(params.get("markColor") or params.get("dotColor") or {}))
    except (ValueError, TypeError) as exc:
        return _fail(str(exc))
    text = board.read_text(encoding="utf-8", errors="replace")
    parts = board_parts(text)
    if not parts:
        return _fail(f"No footprints with pads in {board.name}")
    wanted = set(params.get("refs") or [])
    by_ref = {p["ref"]: p for p in parts}
    bbox_mm = params.get("boardBBoxMm") or edge_bbox(text)
    if params.get("cplPath"):
        try:
            current = corrections_from_cpl(
                Path(str(params["cplPath"])).read_text(encoding="utf-8"), by_ref
            )
            current_src = "cpl"
        except OSError as exc:
            return _fail(f"cplPath unreadable: {exc}")
    else:
        current = corrections_from_rules(board, parts)
        current_src = "rules"

    images_out = []
    seen: Dict[str, List[Dict[str, Any]]] = {}
    marks: Dict[str, Dict[str, int]] = {}
    visible: set = set()
    for k, spec in enumerate(specs):
        side = str(spec.get("side") or params.get("side") or "top").lower()
        img = load_rgb(str(spec["path"]))
        info: Dict[str, Any] = {"path": str(spec["path"]), "side": side}
        try:
            if spec.get("calibration"):
                pxmap = PxMap.from_points((spec["calibration"] or {}).get("points"))
                info["mapping"] = "calibration"
            else:
                if not bbox_mm:
                    raise ValueError("no Edge.Cuts outline: pass boardBBoxMm or a calibration")
                pbox = board_px_bbox(img)
                if pbox is None:
                    raise ValueError("no green board area found (pass a calibration)")
                pxmap = PxMap.from_bboxes(pbox, bbox_mm, mirror=side == "bottom")
                info["boardPx"] = [round(v, 1) for v in pbox]
                sx = (pbox[2] - pbox[0]) / (bbox_mm[2] - bbox_mm[0])
                sy = (pbox[3] - pbox[1]) / (bbox_mm[3] - bbox_mm[1])
                info["mapping"] = "board bbox"
                if abs(sx - sy) > 0.03 * max(sx, sy):
                    info["warning"] = (
                        f"x and y scales differ ({sx:.2f} vs {sy:.2f} px/mm): the green area is "
                        "not the whole board (cropped or zoomed?); pass a calibration"
                    )
        except (ValueError, TypeError, KeyError, ZeroDivisionError) as exc:
            info["error"] = str(exc)
            images_out.append(info)
            continue
        info["pxPerMm"] = round(pxmap.px_per_mm, 2)
        side_parts = [p for p in parts if p["side"] == side and (not wanted or p["ref"] in wanted)]
        res = analyse_image(img, pxmap, side_parts, dot_spec, mark_spec)
        info.update(dots=res["dotCount"], unmatchedDots=res["unmatchedDots"])
        visible |= res["visible"]
        for ref, pts in res["dots"].items():
            seen.setdefault(ref, []).append({"image": k, "dots": pts})
        for ref, counts in res["marks"].items():
            marks.setdefault(ref, counts)
        images_out.append(info)
    if not any("error" not in i for i in images_out):
        return _fail("No image could be mapped to the board", images_out)

    results: List[Dict[str, Any]] = []
    lcsc_votes: Dict[str, List[Tuple[str, float]]] = {}
    ref_suggest: Dict[str, float] = {}
    polarity: List[Dict[str, Any]] = []
    for ref in sorted(visible, key=_ref_key):
        part = by_ref[ref]
        pk = polarity_kind(part)
        if pk is not None:
            counts = marks.get(ref) or {}
            a, b = counts.get("1", 0), counts.get("2", 0)
            at = None
            if max(a, b) >= 3 and max(a, b) >= 2 * min(a, b):
                at = "1" if a > b else "2"
            item = {"ref": ref, "kind": pk[0], "expected": f"pad {pk[1]}", "markPixels": counts}
            item["plusAt"] = f"pad {at}" if at else None
            item["ok"] = at == pk[1] if at else None
            polarity.append(item)
            continue
        if len(part["pads"]) < 3 or pin1(part) is None:
            continue
        hits = seen.get(ref) or []
        entry: Dict[str, Any] = {"ref": ref, "package": part["name"], "lcsc": part["lcsc"] or None}
        if part["side"] == "bottom":
            entry["note"] = "bottom side: suggested sign not verified against a real JLC preview"
        if not hits:
            entry["status"] = "no_dot"
            results.append(entry)
            continue
        errs = []
        for h in hits:
            for dot in h["dots"]:
                e = angle_error(part, dot)
                if e is not None:
                    errs.append(e)
        if not errs:
            entry["status"] = "no_dot"
            results.append(entry)
            continue
        snapped = {int(round(e / 90.0)) * 90 % 360 for e in errs}
        err = errs[0]
        entry["angleErrorDeg"] = round(err, 1)
        if len(errs) > 1:
            entry["dots"] = len(errs)
        cur = current.get(ref, 0.0)
        entry["currentCorrection"] = cur
        if len(snapped) > 1:
            entry["status"] = "ambiguous"
            entry["why"] = f"{len(errs)} dots disagree ({sorted(round(e) for e in errs)})"
        elif abs(err) <= tol:
            entry["status"] = "ok"
        else:
            snap = _norm180(round(err / 90.0) * 90.0)
            if abs(_norm180(err - snap)) > tol:
                entry["status"] = "ambiguous"
                entry["why"] = "the error is not near a multiple of 90 deg"
            else:
                entry["status"] = "off"
                new = _norm180(cur + snap)
                entry["suggestedCorrection"] = new
                if part["lcsc"]:
                    lcsc_votes.setdefault(part["lcsc"], []).append((ref, new))
                else:
                    ref_suggest[ref] = new
        results.append(entry)

    lcsc_suggest: Dict[str, float] = {}
    for lcsc, votes in lcsc_votes.items():
        vals = {v for _r, v in votes}
        same_lcsc_ok = [
            r["ref"] for r in results if r.get("lcsc") == lcsc and r.get("status") == "ok"
        ]
        if len(vals) == 1 and not same_lcsc_ok:
            lcsc_suggest[lcsc] = vals.pop()
        else:  # parts sharing the LCSC disagree: per-ref overrides
            for r, v in votes:
                ref_suggest[r] = v
    counts = {
        "parts": len(results),
        "ok": sum(1 for r in results if r.get("status") == "ok"),
        "off": sum(1 for r in results if r.get("status") == "off"),
        "noDot": sum(1 for r in results if r.get("status") == "no_dot"),
        "ambiguous": sum(1 for r in results if r.get("status") == "ambiguous"),
        "polarised": len(polarity),
        "polarityWrong": sum(1 for p in polarity if p["ok"] is False),
        "polarityUnclear": sum(1 for p in polarity if p["ok"] is None),
    }
    record = {
        "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "images": [{"path": i["path"], "sha": _sha(i["path"])} for i in images_out],
        "counts": counts,
        "off": [r["ref"] for r in results if r.get("status") == "off"],
        "polarityWrong": [p["ref"] for p in polarity if p["ok"] is False],
        "suggestedLcscRotationOverrides": lcsc_suggest,
        "suggestedRotationOverrides": ref_suggest,
        "correctionsFrom": current_src,
    }
    settings_file = None
    if params.get("record", True):
        from utils import mcp_project_settings

        try:
            settings_file = mcp_project_settings.update(str(board), SETTINGS_KEY, record)
        except OSError:
            settings_file = None

    limit = resolve_limit(params, 10)
    attention = [r for r in results if r.get("status") != "ok"]
    if str(params.get("detail", "summary")).lower() == "full":
        attention = results
    out: Dict[str, Any] = {
        "success": True,
        "message": (
            f"{counts['parts']} multi-pin part(s) checked: {counts['ok']} ok, {counts['off']} "
            f"off, {counts['noDot']} without a dot, {counts['ambiguous']} ambiguous; "
            f"{counts['polarised']} polarised 2-pin part(s), {counts['polarityWrong']} with "
            "the mark on the wrong pad"
            + (
                ". Apply suggestedLcscRotationOverrides with fab_package "
                "options.lcscRotationOverrides, rebuild, re-upload and audit again."
                if lcsc_suggest or ref_suggest
                else "."
            )
        ),
        "counts": counts,
        "images": images_out,
        "suggestedLcscRotationOverrides": lcsc_suggest,
        "suggestedRotationOverrides": ref_suggest,
        "correctionsFrom": current_src,
        "recordedIn": settings_file,
    }
    out.update(summarize_items(attention, limit, "parts"))
    wrong = [p for p in polarity if p["ok"] is not True]
    out.update(summarize_items(wrong, limit, "polarity"))
    return out


def _ref_key(ref: str):
    m = re.match(r"([^\d]*)(\d*)(.*)", ref)
    a, b, c = m.groups() if m else (ref, "", "")
    return (a, int(b) if b else -1, c)
