"""Import an LCSC part's EasyEDA footprint as a KiCad ``.kicad_mod`` (wishlist #10).

EasyEDA land patterns are what JLCPCB places against, so for JLC assembly they
are often the safest footprint. The EasyEDA product API returns the package as
``dataStr.shape``: one ``~``-separated record per primitive, in 10 mil units
(0.254 mm) relative to an arbitrary canvas, with the package origin (JLC's
placement centroid) in ``dataStr.head.x/y``.

Converted here:

* ``PAD``: rect, oval, ellipse/round and polygon pads (polygon pads become KiCad
  custom pads with the exact outline), SMD on top or bottom, plated and
  non-plated through-hole, round holes and slots (``holeLength``), pad
  rotation. EasyEDA marks repeated pad numbers with a backtick (``1`` and
  ``1```); they become the same KiCad pad number (one electrical pad);
* ``HOLE``: non-plated holes;
* ``TRACK`` / ``CIRCLE`` / ``ARC`` / ``RECT`` / ``SOLIDREGION`` on the silkscreen,
  assembly (fab), document and component-outline layers;
* a courtyard rectangle around everything (``courtyardMargin``), and the
  optional STEP model (``model3d``) with EasyEDA's placement offset/rotation.

Network rules (MCP_WISHLIST #10): the API answers 403 to browser and
``Python-urllib`` user agents, so requests carry a plain ``kicad-mcp`` agent;
valid answers are cached under ``<cache>/easyeda`` (``~/.kicad-mcp/cache`` on
Windows) and repeated calls never touch the network; after 6 requests in a
minute further calls wait for a free slot (up to ``maxWaitSeconds``, default
65 s), and a 403/429 answer pauses requests for a while. ``lcsc`` may be a list:
the parts are imported one after another with that pacing and reported per part.

EasyEDA canvases are arbitrary: a package whose ``head`` origin is far from its
pads (C122837 put the pads ~1 m from the origin) is re-centred on the pad
bounding box, with the same shift applied to graphics and the 3D model; an
origin inside the pads (JLC's placement centroid) is kept. Every footprint
carries an ``EasyEDA Footprint`` property so ``fab_package`` knows it is already
in JLC orientation.

Pad numbers are made mappable by KiCad symbols (MCP_ISSUES #51, see
``commands.easyeda_pads``): combined ``A1B12`` pads become stacked pads, mounting
pads ``MP``/``SH``, and ``symbol: 'Lib:Name'`` renumbers to that symbol's pins.
Every reply says whether a 3D model was written (``model``: written / none /
failed / notRequested, MCP_ISSUES #52).

Source attribution: the footprints come from the JLCEDA/EasyEDA official
library (https://lceda.cn/, https://easyeda.com), which asks users to name it
as the source; every generated footprint carries that in its description.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

UNIT_MM = 0.254  # one EasyEDA unit = 10 mil
API_URL = "https://easyeda.com/api/products/{lcsc}/components?version=6.4.19.5"
STEP_URL = "https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y/{uuid}"
USER_AGENT = "kicad-mcp/1.0 (+https://github.com/mixelpixx/KiCAD-MCP-Server)"
ATTRIBUTION = "Source: JLCEDA/EasyEDA Official Library (https://lceda.cn/, https://easyeda.com)"

# Rate limiting (per process).
BURST = 6
WINDOW_S = 60.0
#: Longest a single request waits for the rate limit before giving up (the
#: ``maxWaitSeconds`` parameter overrides it per call). One full window, so a
#: loop over many parts paces itself instead of failing (MCP_ISSUES #39).
DEFAULT_MAX_WAIT_S = 65.0
MAX_WAIT_S = DEFAULT_MAX_WAIT_S  # kept for callers of the old name
COOLDOWN_S = 120.0

_lock = threading.Lock()
_recent: Deque[float] = deque()
_blocked_until = 0.0
_max_wait: ContextVar[float] = ContextVar("easyeda_max_wait", default=DEFAULT_MAX_WAIT_S)
#: Clock and sleep used by the limiter (tests replace them).
_now: Callable[[], float] = time.time
_sleep: Callable[[float], None] = time.sleep

#: Property written into every imported footprint. ``fab_package`` reads it to
#: know that the footprint is EasyEDA's land pattern, whose zero orientation is
#: already JLC's (no rotation-table correction; MCP_ISSUES Part 3 #9a).
MARKER_PROPERTY = "EasyEDA Footprint"

# EasyEDA layer id -> KiCad layer for graphics.
GRAPHIC_LAYERS = {
    "3": "F.SilkS",
    "4": "B.SilkS",
    "12": "Cmts.User",
    "13": "F.Fab",
    "14": "B.Fab",
    "15": "Dwgs.User",
    "99": "F.Fab",  # component (body) outline
    "101": "F.Fab",  # component marking (pin 1, polarity)
}
PAD_SHAPES = {"RECT": "rect", "OVAL": "oval", "ELLIPSE": "circle", "POLYGON": "custom"}


class EasyEdaError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #


def cache_dir() -> Path:
    from utils.platform_helper import PlatformHelper

    return PlatformHelper.get_cache_dir() / "easyeda"


def _throttle(
    sleep: Optional[Callable[[float], None]] = None,
    now: Optional[Callable[[], float]] = None,
    max_wait: Optional[float] = None,
):
    """Allow BURST requests per WINDOW_S; beyond that wait for a free slot.

    Waits up to *max_wait* seconds (default: the ``maxWaitSeconds`` of the running
    import, else DEFAULT_MAX_WAIT_S) and raises EasyEdaError when the wait would be
    longer. After a 403/429 the pause (COOLDOWN_S) is waited out the same way.
    """
    sleep = sleep or _sleep
    now = now or _now
    limit = _max_wait.get() if max_wait is None else max(0.0, float(max_wait))
    with _lock:
        t = now()
        if t < _blocked_until:
            wait = _blocked_until - t
            if wait > limit:
                raise EasyEdaError(
                    f"EasyEDA refused recent requests; retry in {int(wait) + 1} s "
                    "(cached parts still import offline)"
                )
            sleep(wait)
            t = now()
        while _recent and t - _recent[0] > WINDOW_S:
            _recent.popleft()
        if len(_recent) >= BURST:
            wait = WINDOW_S - (t - _recent[0])
            if wait > limit:
                raise EasyEdaError(
                    f"Rate limit: {BURST} EasyEDA requests per {int(WINDOW_S)} s; "
                    f"retry in {int(wait) + 1} s (maxWaitSeconds {int(limit)})"
                )
            if wait > 0:
                logger.info(f"easyeda: rate limit, waiting {wait:.1f} s")
                sleep(wait)
                t = now()
            _recent.popleft()
        _recent.append(t)


def _note_refusal(now: Optional[Callable[[], float]] = None) -> None:
    global _blocked_until
    with _lock:
        _blocked_until = (now or _now)() + COOLDOWN_S


def reset_rate_limit() -> None:
    global _blocked_until
    with _lock:
        _recent.clear()
        _blocked_until = 0.0


def http_get(url: str, timeout: float = 30.0) -> bytes:
    """GET with the plain kicad-mcp user agent (browser/urllib agents get 403)."""
    _throttle()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - fixed host
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            _note_refusal()
            raise EasyEdaError(
                f"EasyEDA answered HTTP {exc.code} (rate limited or blocked); "
                f"requests paused for {int(COOLDOWN_S)} s"
            ) from exc
        raise EasyEdaError(f"EasyEDA request failed: HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise EasyEdaError(f"EasyEDA request failed: {exc}") from exc


def normalize_lcsc(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    if s.isdigit():
        s = "C" + s
    if not re.fullmatch(r"C\d{1,10}", s):
        raise EasyEdaError(f"Not an LCSC part number: {raw!r} (expected e.g. C25804)")
    return s


def validate_payload(data: Any, lcsc: str) -> Dict[str, Any]:
    """The ``result`` of an API answer, or EasyEdaError when it holds no footprint."""
    if not isinstance(data, dict):
        raise EasyEdaError("EasyEDA answer is not a JSON object")
    result = data.get("result")
    if not data.get("success", True) or not isinstance(result, dict) or not result:
        raise EasyEdaError(f"EasyEDA has no component for {lcsc}")
    pkg = result.get("packageDetail") or {}
    shapes = ((pkg.get("dataStr") or {}) if isinstance(pkg, dict) else {}).get("shape")
    if not isinstance(shapes, list) or not shapes:
        raise EasyEdaError(f"EasyEDA has no footprint (packageDetail) for {lcsc}")
    return result


def fetch_component(
    lcsc: str, refresh: bool = False, getter: Callable[[str], bytes] = http_get
) -> Tuple[Dict[str, Any], str]:
    """(API ``result``, "cache"|"network"). Only valid answers are cached."""
    lcsc = normalize_lcsc(lcsc)
    path = cache_dir() / f"{lcsc}.json"
    if path.is_file() and not refresh:
        try:
            return validate_payload(json.loads(path.read_text(encoding="utf-8")), lcsc), "cache"
        except (ValueError, EasyEdaError):
            logger.info(f"easyeda cache for {lcsc} unusable, refetching")
    raw = getter(API_URL.format(lcsc=lcsc))
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        snippet = raw[:80].decode("latin-1", "replace")
        if "403" in snippet or "<HTML" in snippet.upper():
            _note_refusal()
            raise EasyEdaError("EasyEDA returned an HTML error page (blocked); retry later")
        raise EasyEdaError(f"EasyEDA answer is not JSON: {exc}") from exc
    result = validate_payload(data, lcsc)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    return result, "network"


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #


def _f(raw: Any, default: float = 0.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _fmt(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _nums(text: str) -> List[float]:
    return [float(x) for x in re.findall(r"-?\d*\.?\d+(?:[eE][-+]?\d+)?", text or "")]


def _arc_center(
    x1: float, y1: float, rx: float, ry: float, large: bool, sweep: bool, x2: float, y2: float
) -> Optional[Tuple[float, float, float, float, float]]:
    """SVG endpoint arc -> (cx, cy, r, theta1, dtheta) for a circular arc (rx ~ ry)."""
    r = (abs(rx) + abs(ry)) / 2.0
    if r <= 0 or (x1 == x2 and y1 == y2):
        return None
    dx, dy = (x1 - x2) / 2.0, (y1 - y2) / 2.0
    d2 = dx * dx + dy * dy
    if d2 > r * r:  # radius too small: SVG scales it up
        r = math.sqrt(d2)
    coef = math.sqrt(max(0.0, (r * r - d2) / d2)) if d2 > 0 else 0.0
    if large == sweep:
        coef = -coef
    cxp, cyp = coef * dy, -coef * dx
    cx, cy = cxp + (x1 + x2) / 2.0, cyp + (y1 + y2) / 2.0
    t1 = math.atan2(y1 - cy, x1 - cx)
    t2 = math.atan2(y2 - cy, x2 - cx)
    dt = t2 - t1
    if sweep and dt < 0:
        dt += 2 * math.pi
    elif not sweep and dt > 0:
        dt -= 2 * math.pi
    return cx, cy, r, t1, dt


def parse_path(path: str) -> List[Tuple[str, List[float]]]:
    """``M x y L x y A rx ry rot large sweep x y Z`` -> [(cmd, args)] (absolute only)."""
    out: List[Tuple[str, List[float]]] = []
    for cmd, args in re.findall(r"([MLAZmlaz])([^MLAZmlaz]*)", path or ""):
        out.append((cmd.upper(), _nums(args)))
    return out


def path_points(path: str, arc_step_deg: float = 10.0) -> List[Tuple[float, float]]:
    """Polyline of an SVG path (arcs sampled), in path units."""
    pts: List[Tuple[float, float]] = []
    cur: Optional[Tuple[float, float]] = None
    for cmd, a in parse_path(path):
        if cmd in ("M", "L"):
            for i in range(0, len(a) - 1, 2):
                cur = (a[i], a[i + 1])
                pts.append(cur)
        elif cmd == "A" and cur is not None:
            for i in range(0, len(a) - 6, 7):
                rx, ry, _rot, large, sweep, x2, y2 = a[i : i + 7]
                arc = _arc_center(cur[0], cur[1], rx, ry, bool(large), bool(sweep), x2, y2)
                if arc is not None:
                    cx, cy, r, t1, dt = arc
                    n = max(2, int(abs(math.degrees(dt)) / arc_step_deg))
                    for k in range(1, n):
                        t = t1 + dt * k / n
                        pts.append((cx + r * math.cos(t), cy + r * math.sin(t)))
                cur = (x2, y2)
                pts.append(cur)
    dedup: List[Tuple[float, float]] = []
    for p in pts:
        if not dedup or abs(p[0] - dedup[-1][0]) > 1e-6 or abs(p[1] - dedup[-1][1]) > 1e-6:
            dedup.append(p)
    if len(dedup) > 2 and dedup[0] == dedup[-1]:
        dedup.pop()
    return dedup


def point_in_polygon(x: float, y: float, poly: Sequence[Tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xc = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if xc > x:
                inside = not inside
    return inside


def interior_point(poly: Sequence[Tuple[float, float]]) -> Tuple[float, float]:
    """A point inside *poly*: middle of the widest span on the mid-height scanline."""
    ys = sorted({p[1] for p in poly})
    best: Optional[Tuple[float, float, float]] = None
    for k in range(len(ys) - 1):
        y = (ys[k] + ys[k + 1]) / 2.0
        xs = []
        n = len(poly)
        for i in range(n):
            (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % n]
            if (y1 > y) != (y2 > y):
                xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
        xs.sort()
        for a, b in zip(xs[0::2], xs[1::2]):
            if best is None or b - a > best[0]:
                best = (b - a, (a + b) / 2.0, y)
    if best is None:
        return poly[0]
    return best[1], best[2]


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #


class Converter:
    def __init__(self, data_str: Dict[str, Any]):
        head = data_str.get("head") or {}
        self.ox = _f(head.get("x"))
        self.oy = _f(head.get("y"))
        self.shapes: List[str] = [s for s in data_str.get("shape") or [] if isinstance(s, str)]
        self.head = head
        self.pads: List[Dict[str, Any]] = []
        self.holes: List[Tuple[float, float, float]] = []
        self.graphics: List[str] = []
        self.bbox_pts: List[Tuple[float, float]] = []
        #: silk/fab points per layer: the body outline for a body-hugging courtyard
        self.layer_pts: Dict[str, List[Tuple[float, float]]] = {}
        self.model: Optional[Dict[str, Any]] = None
        self.skipped: Dict[str, int] = {}
        self.duplicate_numbers: List[str] = []

    # coordinate conversion
    def x(self, v: Any) -> float:
        return round((_f(v) - self.ox) * UNIT_MM, 4)

    def y(self, v: Any) -> float:
        return round((_f(v) - self.oy) * UNIT_MM, 4)

    @staticmethod
    def mm(v: Any) -> float:
        return round(_f(v) * UNIT_MM, 4)

    def _skip(self, what: str) -> None:
        self.skipped[what] = self.skipped.get(what, 0) + 1

    def run(self) -> "Converter":
        for shape in self.shapes:
            f = shape.split("~")
            kind = f[0]
            try:
                handler = getattr(self, f"_do_{kind.lower()}", None)
                if handler is None:
                    self._skip(kind)
                    continue
                handler(f)
            except (IndexError, ValueError) as exc:
                logger.debug(f"easyeda: skipped malformed {kind}: {exc}")
                self._skip(kind + "(malformed)")
        seen: Dict[str, int] = {}
        for pad in self.pads:
            seen[pad["number"]] = seen.get(pad["number"], 0) + 1
        self.duplicate_numbers = sorted(n for n, c in seen.items() if c > 1 and n)
        return self

    # PAD~shape~x~y~w~h~layer~net~number~holeR~points~rot~id~holeLen~holePts~plated~locked
    def _do_pad(self, f: Sequence[str]) -> None:
        shape = f[1].upper()
        cx, cy = self.x(f[2]), self.y(f[3])
        w, h = self.mm(f[4]), self.mm(f[5])
        layer = f[6]
        number = f[8].replace("&#96;", "`").replace("`", "").strip()
        hole_r = self.mm(f[9]) if len(f) > 9 else 0.0
        points = _nums(f[10]) if len(f) > 10 else []
        rot = _f(f[11]) if len(f) > 11 else 0.0
        hole_len = self.mm(f[13]) if len(f) > 13 and f[13] else 0.0
        hole_pts = _nums(f[14]) if len(f) > 14 else []
        plated = (f[15] if len(f) > 15 and f[15] else "Y").upper() != "N"
        pad: Dict[str, Any] = {
            "number": number,
            "shape": PAD_SHAPES.get(shape, "rect"),
            "x": cx,
            "y": cy,
            "w": w,
            "h": h,
            "rot": (-rot) % 360,
            "layer": layer,
            "drill": None,
            "plated": plated,
        }
        if shape == "ELLIPSE" and abs(w - h) > 1e-3:
            pad["shape"] = "oval"
        if shape == "POLYGON" and len(points) >= 6:
            poly = [
                (self.x(points[i]) - cx, self.y(points[i + 1]) - cy)
                for i in range(0, len(points) - 1, 2)
            ]
            clean: List[Tuple[float, float]] = []
            for p in poly:
                if not clean or abs(p[0] - clean[-1][0]) > 1e-4 or abs(p[1] - clean[-1][1]) > 1e-4:
                    clean.append(p)
            if (
                len(clean) > 2
                and abs(clean[0][0] - clean[-1][0]) < 1e-4
                and abs(clean[0][1] - clean[-1][1]) < 1e-4
            ):
                clean.pop()
            if len(clean) < 3:
                clean = []
            inside = point_in_polygon(0.0, 0.0, clean) if clean else True
            if not inside:
                # KiCad merges the anchor into the pad copper: keep it inside.
                ax, ay = interior_point(clean)
                clean = [(px - ax, py - ay) for px, py in clean]
                cx, cy = round(cx + ax, 4), round(cy + ay, 4)
                pad["x"], pad["y"] = cx, cy
        if shape == "POLYGON" and pad["shape"] == "custom":
            pad["polygon"] = clean
            pad["rot"] = 0.0
            xs = [p[0] for p in clean]
            ys = [p[1] for p in clean]
            for p in clean:
                self.bbox_pts.append((cx + p[0], cy + p[1]))
            # Anchor: a small circle inside the outline at the pad origin.
            pad["anchor"] = max(0.05, min(0.5 * min(max(xs) - min(xs), max(ys) - min(ys)), 0.3))
        if pad["shape"] == "custom" and not pad.get("polygon"):
            pad["shape"] = "rect"
        if layer == "11" and hole_r > 0:
            dia = hole_r * 2
            if hole_len > dia + 1e-4:
                along_x = self._slot_along_local_x(hole_pts, pad)
                pad["drill"] = ("oval", hole_len, dia) if along_x else ("oval", dia, hole_len)
            else:
                pad["drill"] = ("round", dia)
        elif layer == "11":
            pad["layer"] = "1"  # through-hole layer without a hole: treat as top SMD
        if pad.get("polygon") is None:
            if pad["rot"] % 90:
                hw = hh = math.hypot(w, h) / 2
            elif pad["rot"] % 180:
                hw, hh = h / 2, w / 2
            else:
                hw, hh = w / 2, h / 2
            self.bbox_pts += [(cx - hw, cy - hh), (cx + hw, cy + hh)]
        self.pads.append(pad)

    @staticmethod
    def _slot_along_local_x(hole_pts: List[float], pad: Dict[str, Any]) -> bool:
        """Is the slot along the pad's own X axis (KiCad ``drill oval W H``: W along X)?"""
        if len(hole_pts) >= 4:
            dx, dy = abs(hole_pts[2] - hole_pts[0]), abs(hole_pts[3] - hole_pts[1])
            along_screen_x = dx >= dy
            quarter = int(round(pad["rot"] / 90.0)) % 2 == 1
            return along_screen_x != quarter
        return pad["w"] >= pad["h"]

    # HOLE~x~y~radius~id~locked
    def _do_hole(self, f: Sequence[str]) -> None:
        x, y, d = self.x(f[1]), self.y(f[2]), self.mm(f[3]) * 2
        self.holes.append((x, y, d))
        self.bbox_pts += [(x - d / 2, y - d / 2), (x + d / 2, y + d / 2)]

    # VIA~x~y~diameter~net~holeR~id~locked: an unnamed plated hole.
    def _do_via(self, f: Sequence[str]) -> None:
        x, y, dia, hole = self.x(f[1]), self.y(f[2]), self.mm(f[3]), self.mm(f[5]) * 2
        if hole <= 0:
            self._skip("VIA")
            return
        self.pads.append(
            {
                "number": "",
                "shape": "circle",
                "x": x,
                "y": y,
                "w": dia,
                "h": dia,
                "rot": 0.0,
                "layer": "11",
                "drill": ("round", hole),
                "plated": True,
            }
        )

    def _layer(self, layer_id: str) -> Optional[str]:
        return GRAPHIC_LAYERS.get(str(layer_id).strip())

    def _stroke(self, width_mm: float, layer: str) -> str:
        w = max(width_mm, 0.05 if layer.endswith("CrtYd") else 0.1 if "Silk" in layer else 0.05)
        return f'(stroke (width {_fmt(w)}) (type solid)) (layer "{layer}")'

    def _track_bbox(self, layer: str, pts: Sequence[Tuple[float, float]]) -> None:
        if layer in ("F.SilkS", "B.SilkS", "F.Fab", "B.Fab"):
            self.bbox_pts.extend(pts)
            self.layer_pts.setdefault(layer, []).extend(pts)

    # TRACK~width~layer~net~points~id~locked
    def _do_track(self, f: Sequence[str]) -> None:
        layer = self._layer(f[2])
        if layer is None:
            self._skip(f"TRACK@{f[2]}")
            return
        width = self.mm(f[1])
        p = _nums(f[4])
        pts = [(self.x(p[i]), self.y(p[i + 1])) for i in range(0, len(p) - 1, 2)]
        for a, b in zip(pts, pts[1:]):
            if a == b:
                continue
            self.graphics.append(
                f"\t(fp_line (start {_fmt(a[0])} {_fmt(a[1])}) (end {_fmt(b[0])} {_fmt(b[1])}) "
                f"{self._stroke(width, layer)})"
            )
        self._track_bbox(layer, pts)

    # CIRCLE~cx~cy~r~width~layer~id~locked
    def _do_circle(self, f: Sequence[str]) -> None:
        layer = self._layer(f[5])
        if layer is None:
            self._skip(f"CIRCLE@{f[5]}")
            return
        cx, cy, r, width = self.x(f[1]), self.y(f[2]), self.mm(f[3]), self.mm(f[4])
        if r <= 0:
            return
        self.graphics.append(
            f"\t(fp_circle (center {_fmt(cx)} {_fmt(cy)}) (end {_fmt(cx + r)} {_fmt(cy)}) "
            f"{self._stroke(width, layer)} (fill none))"
        )
        self._track_bbox(layer, [(cx - r, cy - r), (cx + r, cy + r)])

    # ARC~width~layer~net~path~helperDots~id~locked
    def _do_arc(self, f: Sequence[str]) -> None:
        layer = self._layer(f[2])
        if layer is None:
            self._skip(f"ARC@{f[2]}")
            return
        width = self.mm(f[1])
        cmds = parse_path(f[4])
        if len(cmds) < 2 or cmds[0][0] != "M" or cmds[1][0] != "A" or len(cmds[1][1]) < 7:
            self._skip("ARC(path)")
            return
        x1, y1 = cmds[0][1][0], cmds[0][1][1]
        rx, ry, _rot, large, sweep, x2, y2 = cmds[1][1][:7]
        arc = _arc_center(x1, y1, rx, ry, bool(large), bool(sweep), x2, y2)
        if arc is None:
            self._skip("ARC(degenerate)")
            return
        cx, cy, r, t1, dt = arc
        tm = t1 + dt / 2
        xm, ym = cx + r * math.cos(tm), cy + r * math.sin(tm)
        s, m, e = (self.x(x1), self.y(y1)), (self.x(xm), self.y(ym)), (self.x(x2), self.y(y2))
        self.graphics.append(
            f"\t(fp_arc (start {_fmt(s[0])} {_fmt(s[1])}) (mid {_fmt(m[0])} {_fmt(m[1])}) "
            f"(end {_fmt(e[0])} {_fmt(e[1])}) {self._stroke(width, layer)})"
        )
        self._track_bbox(layer, [s, m, e])

    # RECT~x~y~w~h~strokeWidth~id~layer~locked (easyeda2kicad's field order)
    def _do_rect(self, f: Sequence[str]) -> None:
        layer = self._layer(f[7]) if len(f) > 7 else None
        width = self.mm(f[5]) if len(f) > 5 else 0.0
        if layer is None:
            self._skip(f"RECT@{f[7] if len(f) > 7 else '?'}")
            return
        x0, y0 = self.x(f[1]), self.y(f[2])
        x1, y1 = x0 + self.mm(f[3]), y0 + self.mm(f[4])
        self.graphics.append(
            f"	(fp_rect (start {_fmt(x0)} {_fmt(y0)}) (end {_fmt(x1)} {_fmt(y1)}) "
            f"{self._stroke(width, layer)} (fill none))"
        )
        self._track_bbox(layer, [(x0, y0), (x1, y1)])

    # SOLIDREGION~layer~net~path~type~id~...
    def _do_solidregion(self, f: Sequence[str]) -> None:
        layer_id = str(f[1]).strip()
        layer = self._layer(layer_id)
        if layer is None or (len(f) > 4 and f[4] in ("npth", "cutout")):
            self._skip(f"SOLIDREGION@{layer_id}")
            return
        pts = [(self.x(px), self.y(py)) for px, py in path_points(f[3])]
        if len(pts) < 3:
            return
        filled = layer_id in ("3", "4")
        body = " ".join(f"(xy {_fmt(px)} {_fmt(py)})" for px, py in pts)
        fill = "solid" if filled else "none"
        self.graphics.append(
            f"\t(fp_poly (pts {body}) {self._stroke(0.0 if filled else 0.1, layer)} (fill {fill}))"
        )
        self._track_bbox(layer, pts)

    # SVGNODE~{json}: the 3D model outline and placement.
    def _do_svgnode(self, f: Sequence[str]) -> None:
        try:
            node = json.loads("~".join(f[1:]))
        except ValueError:
            self._skip("SVGNODE")
            return
        attrs = node.get("attrs") or {}
        if attrs.get("c_etype") != "outline3D" or not attrs.get("uuid"):
            return
        origin = _nums(attrs.get("c_origin", ""))
        rot = _nums(attrs.get("c_rotation", "")) + [0.0, 0.0, 0.0]
        self.model = {
            "uuid": attrs["uuid"],
            "title": attrs.get("title") or "",
            "offset": (
                self.x(origin[0]) if origin else 0.0,
                -self.y(origin[1]) if len(origin) > 1 else 0.0,
                self.mm(attrs.get("z", 0)),
            ),
            "rotation": tuple((360 - v) % 360 for v in rot[:3]),
        }

    # Text is replaced by the KiCad reference/value fields.
    def _do_text(self, f: Sequence[str]) -> None:
        self._skip("TEXT")


#: An EasyEDA origin farther than this from every pad is not the package origin.
ORIGIN_MARGIN_MM = 1.0
#: Pads (or a 3D model) farther than this from the origin after conversion mean
#: the coordinates are still wrong.
SANE_RADIUS_MM = 50.0


def pad_bbox(pads: Sequence[Dict[str, Any]]) -> Optional[Tuple[float, float, float, float]]:
    """(x0, y0, x1, y1) over pad extents (mm, y down), or None without pads."""
    pts: List[Tuple[float, float]] = []
    for p in pads:
        if p.get("polygon"):
            pts += [(p["x"] + x, p["y"] + y) for x, y in p["polygon"]]
            continue
        hw = hh = max(p.get("w", 0), p.get("h", 0)) / 2
        if not p.get("rot") or p["rot"] % 180 == 0:
            hw, hh = p.get("w", 0) / 2, p.get("h", 0) / 2
        elif p["rot"] % 90 == 0:
            hw, hh = p.get("h", 0) / 2, p.get("w", 0) / 2
        pts += [(p["x"] - hw, p["y"] - hh), (p["x"] + hw, p["y"] + hh)]
    if not pts:
        return None
    xs, ys = [q[0] for q in pts], [q[1] for q in pts]
    return min(xs), min(ys), max(xs), max(ys)


def convert(data_str: Dict[str, Any]) -> Tuple[Converter, Dict[str, Any], List[str]]:
    """Converter run with a sane origin, plus ``{origin, shiftMm?}`` and warnings.

    The EasyEDA ``head`` origin (JLC's placement centroid) is kept when it lies
    within the pads' bounding box (+ORIGIN_MARGIN_MM). Otherwise the canvas origin
    is unrelated to the part (MCP_ISSUES #42: C122837 had its pads ~(914, -685) mm
    away while the STEP model sat at the origin) and the footprint is re-centred on
    the pad bounding box; pads, holes, graphics and the 3D model move together.
    """
    conv = Converter(data_str).run()
    info: Dict[str, Any] = {"origin": "easyeda"}
    warnings: List[str] = []
    box = pad_bbox(conv.pads)
    if box is None:
        return conv, info, warnings
    x0, y0, x1, y1 = box
    m = ORIGIN_MARGIN_MM
    if not (x0 - m <= 0 <= x1 + m and y0 - m <= 0 <= y1 + m):
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        head = dict(data_str.get("head") or {})
        head["x"] = _f(head.get("x")) + cx / UNIT_MM
        head["y"] = _f(head.get("y")) + cy / UNIT_MM
        conv = Converter(dict(data_str, head=head)).run()
        info = {
            "origin": "padCentre",
            "shiftMm": [round(-cx, 4), round(-cy, 4)],
            "reason": "the EasyEDA origin is outside the pads",
        }
        warnings.append(
            f"EasyEDA origin was {math.hypot(cx, cy):.1f} mm from the pads: footprint "
            "re-centred on the pad bounding box (check the centroid against the datasheet)"
        )
    far = max((math.hypot(p["x"], p["y"]) for p in conv.pads), default=0.0)
    if far > SANE_RADIUS_MM:
        warnings.append(
            f"a pad lies {far:.1f} mm from the footprint origin: check the EasyEDA package"
        )
        info["padsWithinMm"] = round(far, 2)
    if conv.model is not None:
        ox, oy, oz = conv.model["offset"]
        if math.hypot(ox, oy) > SANE_RADIUS_MM:
            warnings.append(
                f"the EasyEDA 3D model sat {math.hypot(ox, oy):.1f} mm from the pads: "
                "its offset was reset to the footprint origin (check it in the 3D viewer)"
            )
            conv.model["offset"] = (0.0, 0.0, oz)
            info["modelOffsetReset"] = True
    return conv, info, warnings


def easyeda_origin(fp: Dict[str, Any]) -> Optional[str]:
    """Why a board footprint (``utils.board_footprints``) is an EasyEDA land pattern,
    or None. Conservative: only explicit markers count.

    * the ``EasyEDA Footprint`` property this importer writes;
    * this importer's description ("(EasyEDA land pattern)");
    * the easyeda2kicad converter's library nickname or 3D-model folder.
    """
    if (fp.get("properties") or {}).get(MARKER_PROPERTY):
        return "import_lcsc_footprint marker"
    if "(EasyEDA land pattern)" in (fp.get("descr") or ""):
        return "import_lcsc_footprint description"
    lib = str(fp.get("libId") or "").split(":")[0].lower() if ":" in str(fp.get("libId")) else ""
    if lib == "easyeda2kicad":
        return "easyeda2kicad library"
    if any("easyeda2kicad" in str(m.get("path", "")).lower() for m in fp.get("models") or []):
        return "easyeda2kicad 3D model"
    return None


def download_step(
    uuid: str,
    dest: Path,
    getter: Callable[[str], bytes],
    refresh: bool = False,
) -> Path:
    """Download EasyEDA's STEP model *uuid* to *dest* (kept when present)."""
    if dest.is_file() and not refresh:
        return dest
    blob = getter(STEP_URL.format(uuid=uuid))
    if not blob.lstrip().startswith(b"ISO-10303"):
        raise EasyEdaError("3D model download is not a STEP file")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(blob)
    os.replace(tmp, dest)
    return dest


def _pad_sexpr(p: Dict[str, Any]) -> str:
    num = p["number"].replace('"', "")
    at = f"(at {_fmt(p['x'])} {_fmt(p['y'])}" + (f" {_fmt(p['rot'])})" if p["rot"] else ")")
    if p["layer"] == "11":
        kind = "thru_hole" if p["plated"] else "np_thru_hole"
        layers = '(layers "*.Cu" "*.Mask")'
    elif p["layer"] == "2":
        kind, layers = "smd", '(layers "B.Cu" "B.Paste" "B.Mask")'
    else:
        kind, layers = "smd", '(layers "F.Cu" "F.Paste" "F.Mask")'
    drill = ""
    if p.get("drill"):
        d = p["drill"]
        drill = (
            f" (drill oval {_fmt(d[1])} {_fmt(d[2])})"
            if d[0] == "oval"
            else f" (drill {_fmt(d[1])})"
        )
    if p.get("polygon"):
        a = _fmt(p["anchor"])
        pts = " ".join(f"(xy {_fmt(x)} {_fmt(y)})" for x, y in p["polygon"])
        return (
            f'\t(pad "{num}" {kind} custom {at} (size {a} {a}){drill} {layers}\n'
            "\t\t(options (clearance outline) (anchor circle))\n"
            f"\t\t(primitives (gr_poly (pts {pts}) (width 0) (fill yes)))\n\t)"
        )
    shape = p["shape"]
    w, h = p["w"], p["h"]
    if shape == "circle":
        w = h = max(w, h)
    if kind == "np_thru_hole" and p.get("drill") and p["drill"][0] == "round":
        w = h = max(w, h, p["drill"][1])
    return f'\t(pad "{num}" {kind} {shape} {at} (size {_fmt(w)} {_fmt(h)}){drill} {layers})'


def render_footprint(
    conv: Converter,
    name: str,
    lcsc: str,
    title: str,
    model_path: Optional[str] = None,
    courtyard_margin: float = 0.25,
    seated_z: Optional[float] = None,
    courtyard_poly: Optional[List[Tuple[float, float]]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """KiCad 8+ ``.kicad_mod`` text and a summary. *seated_z*: the model z offset measured
    from the STEP (``commands.model_alignment.seat_z``); without it EasyEDA's own z is
    used (SMD parts) or 0 (through-hole)."""
    pts = list(conv.bbox_pts)
    if not pts:
        raise EasyEdaError("footprint has no pads or graphics")
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]

    def snap(v: float, up: bool) -> float:
        g = 0.01
        return (math.ceil(v / g) if up else math.floor(v / g)) * g

    x0, x1 = snap(min(xs) - courtyard_margin, False), snap(max(xs) + courtyard_margin, True)
    y0, y1 = snap(min(ys) - courtyard_margin, False), snap(max(ys) + courtyard_margin, True)
    smd_only = not any(p["layer"] == "11" and p["plated"] for p in conv.pads)
    lines = [
        f'(footprint "{name}"',
        "\t(version 20240108)",
        '\t(generator "kicad-mcp-easyeda")',
        '\t(layer "F.Cu")',
        f'\t(descr "{lcsc} {title} (EasyEDA land pattern). {ATTRIBUTION}")',
        f'\t(tags "{lcsc} easyeda lcsc jlcpcb")',
        f'\t(property "Reference" "REF**" (at 0 {_fmt(y0 - 1.0)} 0) (layer "F.SilkS") '
        "(effects (font (size 1 1) (thickness 0.15))))",
        f'\t(property "Value" "{name}" (at 0 {_fmt(y1 + 1.0)} 0) (layer "F.Fab") '
        "(effects (font (size 1 1) (thickness 0.15))))",
        f'\t(property "LCSC" "{lcsc}" (at 0 0 0) (layer "F.Fab") (hide yes) '
        "(effects (font (size 1 1) (thickness 0.15))))",
        f'\t(property "{MARKER_PROPERTY}" "{lcsc}" (at 0 0 0) (layer "F.Fab") (hide yes) '
        "(effects (font (size 1 1) (thickness 0.15))))",
        "\t(attr smd)" if smd_only else "\t(attr through_hole)",
        '\t(fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.Fab") '
        "(effects (font (size 0.5 0.5) (thickness 0.08))))",
    ]
    has_fab = any('(layer "F.Fab")' in g for g in conv.graphics)
    lines.extend(conv.graphics)
    if not has_fab:
        bx = [p[0] for p in conv.bbox_pts]
        by = [p[1] for p in conv.bbox_pts]
        lines.append(
            f"\t(fp_rect (start {_fmt(min(bx))} {_fmt(min(by))}) (end {_fmt(max(bx))} "
            f'{_fmt(max(by))}) (stroke (width 0.1) (type solid)) (layer "F.Fab") (fill none))'
        )
    if courtyard_poly:
        outline = " ".join(f"(xy {_fmt(x)} {_fmt(y)})" for x, y in courtyard_poly)
        lines.append(
            f"\t(fp_poly (pts {outline}) "
            '(stroke (width 0.05) (type solid)) (layer "F.CrtYd") (fill none))'
        )
    else:
        lines.append(
            f"\t(fp_rect (start {_fmt(x0)} {_fmt(y0)}) (end {_fmt(x1)} {_fmt(y1)}) "
            '(stroke (width 0.05) (type solid)) (layer "F.CrtYd") (fill none))'
        )
    lines.extend(_pad_sexpr(p) for p in conv.pads)
    for x, y, d in conv.holes:
        lines.append(
            f'\t(pad "" np_thru_hole circle (at {_fmt(x)} {_fmt(y)}) (size {_fmt(d)} {_fmt(d)}) '
            f'(drill {_fmt(d)}) (layers "*.Cu" "*.Mask"))'
        )
    if model_path and conv.model:
        ox, oy, oz = conv.model["offset"]
        rx, ry, rz = conv.model["rotation"]
        if seated_z is not None:
            oz = seated_z
        elif smd_only:
            oz = -oz
        else:
            oz = 0.0
        lines.append(
            f'\t(model "{model_path}"\n\t\t(offset (xyz {_fmt(ox)} {_fmt(oy)} {_fmt(oz)}))\n'
            "\t\t(scale (xyz 1 1 1))\n"
            f"\t\t(rotate (xyz {_fmt(rx)} {_fmt(ry)} {_fmt(rz)}))\n\t)"
        )
    lines.append(")")
    pads = conv.pads
    summary = {
        "pads": len(pads),
        "smdPads": sum(1 for p in pads if p["layer"] in ("1", "2")),
        "bottomPads": sum(1 for p in pads if p["layer"] == "2"),
        "thtPads": sum(1 for p in pads if p["layer"] == "11" and p["plated"]),
        "npthPads": sum(1 for p in pads if p["layer"] == "11" and not p["plated"])
        + len(conv.holes),
        "polygonPads": sum(1 for p in pads if p.get("polygon")),
        "slots": sum(1 for p in pads if p.get("drill") and p["drill"][0] == "oval"),
        "graphics": len(conv.graphics),
        "courtyardMm": [round(x1 - x0, 2), round(y1 - y0, 2)],
        "courtyard": "body" if courtyard_poly else "rectangle",
        "attr": "smd" if smd_only else "through_hole",
    }
    if conv.duplicate_numbers:
        summary["sharedPadNumbers"] = conv.duplicate_numbers[:20]
    if conv.skipped:
        summary["skipped"] = conv.skipped
    return "\n".join(lines) + "\n", summary


def footprint_name(result: Dict[str, Any], lcsc: str) -> str:
    pkg = result.get("packageDetail") or {}
    head = (pkg.get("dataStr") or {}).get("head") or {}
    raw = (head.get("c_para") or {}).get("package") or pkg.get("title") or lcsc
    return sanitize_name(str(raw))


def sanitize_name(raw: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_.+\-]+", "_", raw.strip()).strip("_.")
    return name or "footprint"


# --------------------------------------------------------------------------- #
# Tool
# --------------------------------------------------------------------------- #


def _project_dir(project_path: Optional[str]) -> Optional[Path]:
    if not project_path:
        return None
    p = Path(project_path).expanduser()
    if p.is_dir():
        return p
    return p.parent


def resolve_library(library: Optional[str], project_dir: Optional[Path]) -> Tuple[Path, str, bool]:
    """(.pretty dir, nickname, is_registered_nickname)."""
    if library and not re.search(r"[\\/]", library) and not library.endswith(".pretty"):
        if project_dir is not None:
            try:
                from commands.library import LibraryManager

                found = LibraryManager(project_path=project_dir).get_library_path(library)
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"library lookup failed: {exc}")
                found = None
            if found:
                return Path(found), library, True
            return project_dir / f"{library}.pretty", library, False
        raise EasyEdaError(
            f"library '{library}' is a nickname: give projectPath, or a path to a .pretty folder"
        )
    if library:
        p = Path(library).expanduser()
        if not p.is_absolute() and project_dir is not None:
            p = project_dir / p
        if p.suffix != ".pretty":
            p = p.with_suffix(".pretty")
        return p, p.stem, False
    if project_dir is None:
        raise EasyEdaError(
            "give projectPath (library defaults to <project>/LCSC.pretty) or library"
        )
    return project_dir / "LCSC.pretty", "LCSC", False


def _model_reference(model_file: Path, project_dir: Optional[Path]) -> str:
    if project_dir is not None:
        try:
            rel = model_file.resolve().relative_to(project_dir.resolve())
            return "${KIPRJMOD}/" + rel.as_posix()
        except ValueError:
            pass
    return model_file.resolve().as_posix()


def import_lcsc_footprint(
    params: Dict[str, Any],
    fetch: Optional[Callable[..., Tuple[Dict[str, Any], str]]] = None,
    getter: Optional[Callable[[str], bytes]] = None,
) -> Dict[str, Any]:
    """Fetch LCSC parts' EasyEDA footprints and write them into a .pretty library.

    ``lcsc`` is one part number or a list. A list is imported one part after
    another; the rate limiter paces the network requests (cached parts need none)
    and every part gets its own result. ``maxWaitSeconds`` bounds each wait for a
    free request slot (default DEFAULT_MAX_WAIT_S).
    """
    fetch = fetch or fetch_component
    getter = getter or http_get
    try:
        max_wait = float(params.get("maxWaitSeconds", DEFAULT_MAX_WAIT_S))
    except (TypeError, ValueError):
        return {"success": False, "message": "maxWaitSeconds must be a number"}
    token = _max_wait.set(max(0.0, max_wait))
    try:
        raw = params.get("lcsc")
        if not isinstance(raw, list):
            return _import_one(params, fetch, getter)
        return _import_many(params, raw, fetch, getter)
    finally:
        _max_wait.reset(token)


def _import_many(
    params: Dict[str, Any],
    numbers: List[Any],
    fetch: Callable[..., Tuple[Dict[str, Any], str]],
    getter: Callable[[str], bytes],
) -> Dict[str, Any]:
    if not numbers:
        return {"success": False, "message": "lcsc list is empty"}
    if params.get("name"):
        return {"success": False, "message": "name applies to a single part, not a list"}
    started = _now()
    results: List[Dict[str, Any]] = []
    registration = None
    for raw in numbers:
        res = _import_one(dict(params, lcsc=raw), fetch, getter)
        registration = registration or res.get("registration")
        item: Dict[str, Any] = {"lcsc": str(raw), "success": bool(res.get("success"))}
        if res.get("written") is False:
            item["written"] = False
        for key in ("existing", "compareTo", "stockComparison"):
            if res.get(key) and not res[key].get("same", True):
                item[key] = res[key].get("message")
        for key in ("footprint", "path", "source", "message", "model", "modelError"):
            if res.get(key):
                item[key] = res[key]
        if res.get("pads"):
            pads = res["pads"]
            item["pads"] = {
                k: pads[k]
                for k in ("method", "mapping", "unmappedPads", "pinsWithoutPad", "stockFootprint")
                if pads.get(k)
            }
        if res.get("warnings"):
            item["warnings"] = res["warnings"]
        if res.get("model3d"):
            item["model3d"] = res["model3d"].get("reference")
        results.append(item)
    ok = [r for r in results if r["success"] and r.get("written") is not False]
    not_written = [r["lcsc"] for r in results if r.get("written") is False]
    failed = [r for r in results if not r["success"]]
    models: Dict[str, int] = {}
    for r in ok:
        models[r.get("model", "none")] = models.get(r.get("model", "none"), 0) + 1
    no_model = [r["lcsc"] for r in ok if r.get("model") == "none"]
    failed_models = [r["lcsc"] for r in ok if r.get("model") == "failed"]
    model_bits = []
    if models.get("written"):
        model_bits.append(f"{models['written']} written")
    if no_model:
        model_bits.append(f"{len(no_model)} none ({', '.join(no_model[:6])})")
    if failed_models:
        model_bits.append(f"{len(failed_models)} FAILED ({', '.join(failed_models[:6])})")
    if models.get("notRequested"):
        model_bits.append(f"{models['notRequested']} not requested")
    out: Dict[str, Any] = {
        "success": bool(ok) or bool(not_written),
        "message": (
            f"Imported {len(ok)} of {len(results)} part(s)"
            + (f"; {len(failed)} failed (see results)" if failed else "")
            + (
                f"; {len(not_written)} not written (exist; compared): {', '.join(not_written[:6])}"
                if not_written
                else ""
            )
            + (f"; 3D models: {', '.join(model_bits)}" if model_bits else "")
            + f" in {_now() - started:.0f} s"
        ),
        "imported": len(ok),
        "failed": len(failed),
        "models": models,
        "results": results,
        "attribution": ATTRIBUTION,
    }
    if registration:
        out["registration"] = registration
    return out


def _rename_pads(
    conv: Converter,
    result: Dict[str, Any],
    lcsc: str,
    params: Dict[str, Any],
    project_dir: Optional[Path],
) -> Dict[str, Any]:
    """Pad numbers KiCad symbols can map (MCP_ISSUES #51, see commands.easyeda_pads):
    replaces ``conv.pads``; ``{report}`` or ``{error, report}``."""
    from commands import easyeda_pads as ep

    try:
        tol = float(params.get("matchTolerance", ep.DEFAULT_MATCH_TOLERANCE))
    except (TypeError, ValueError):
        return {"error": "matchTolerance must be a number"}
    try:
        planned = ep.plan_pads(
            conv.pads,
            result,
            footprint_name(result, lcsc),
            rename=params.get("renamePads", True) is not False,
            symbol=params.get("symbol") or None,
            pad_map=params.get("padMap"),
            stock_footprint=params.get("stockFootprint") or None,
            mount_name=params.get("mountPadName") or None,
            project_dir=project_dir,
            tolerance=tol,
        )
    except ep.PadMapError as exc:
        return {"error": str(exc)}
    if planned.get("error"):
        return {"error": planned["error"], "report": planned.get("report")}
    conv.pads = planned["pads"]
    seen: Dict[str, int] = {}
    for pad in conv.pads:
        seen[pad["number"]] = seen.get(pad["number"], 0) + 1
    conv.duplicate_numbers = sorted(n for n, c in seen.items() if c > 1 and n)
    report = planned.get("report") or {}
    notes: List[str] = []
    if report.get("pinsWithoutPad"):
        notes.append(
            f"pins of {report.get('symbol')} with no pad: "
            + ", ".join(report["pinsWithoutPad"][:12])
        )
    if report.get("padsNotInSymbol"):
        notes.append(
            f"pads that are not pins of {report.get('symbol')} (left unconnected): "
            + ", ".join(report["padsNotInSymbol"][:12])
        )
    if report.get("nameDifferences"):
        notes.append(
            f"{len(report['nameDifferences'])} pin name(s) differ between EasyEDA and "
            f"{report.get('symbol')} (pads.nameDifferences): check it is the right symbol"
        )
    return {"report": report, "warnings": notes}


def _recentre_model(conv: Converter, model_file: Path) -> Optional[List[float]]:
    """Move ``conv.model``'s offset to the STEP's XY bounding-box centre, where EasyEDA
    puts it (MCP_ISSUES #53); returns the shift, or None (unchanged)."""
    from commands.model_alignment import bbox_centre
    from utils.step_bounds import StepError

    assert conv.model is not None
    try:
        cx, cy = bbox_centre(str(model_file), conv.model["rotation"])
    except (StepError, OSError, ValueError):
        return None
    ox, oy, oz = conv.model["offset"]
    conv.model["offset"] = (ox - cx, oy - cy, oz)
    if math.hypot(cx, cy) <= 1e-3:
        return None
    return [round(-cx, 4) + 0.0, round(-cy, 4) + 0.0]


def _seat_model(conv: Converter, model_file: Path) -> Dict[str, Any]:
    """The STEP-measured z offset for the EasyEDA model on this land pattern (MCP_ISSUES
    #53): ``{zFrom: "step", z, by, ...}``, or ``{zFrom: "easyeda", skipped}``."""
    from commands.model_alignment import easyeda_holes_and_pads, seat_z
    from utils.step_bounds import StepError

    assert conv.model is not None
    ox, oy, oz = conv.model["offset"]
    holes, rects = easyeda_holes_and_pads(conv)
    try:
        s = seat_z(str(model_file), (ox, oy), conv.model["rotation"], holes, rects)
    except (StepError, OSError, ValueError) as exc:
        return {"zFrom": "easyeda", "skipped": f"STEP not measured: {exc}"}
    smd_only = not any(p["layer"] == "11" and p["plated"] for p in conv.pads)
    return dict(s, zFrom="step", easyedaOffsetZ=-oz if smd_only else 0.0)


def _body_courtyard(
    conv: Converter, margin: float
) -> Tuple[Optional[List[Tuple[float, float]]], Dict[str, Any]]:
    """Body-hugging courtyard (wishlist #21): the body outline (F.Fab, else F.SilkS), the pad
    rows and the tabs, grown by ``margin``. ``(polygon or None, info)``."""
    from commands.footprint_compare import body_courtyard, polygon_area

    # The body: the smaller of the F.Fab and F.SilkS outlines (EasyEDA's fab layer often
    # carries the 3D shell, larger than the body; the silk can carry pin marks).
    body = None
    body_from = "pads"
    for layer in ("F.Fab", "F.SilkS"):
        pts = conv.layer_pts.get(layer) or []
        if not pts:
            continue
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        box = [min(xs), min(ys), max(xs), max(ys)]
        area = (box[2] - box[0]) * (box[3] - box[1])
        if area < 0.5:
            continue
        if body is None or area < (body[2] - body[0]) * (body[3] - body[1]):
            body, body_from = box, layer
    poly = body_courtyard(body, conv.pads, conv.holes, margin=margin)
    if poly is None:
        return None, {"reason": "shapely missing or the pads do not join the body"}
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    return poly, {
        "areaMm2": round(polygon_area(poly), 2),
        "sizeMm": [round(max(xs) - min(xs), 2), round(max(ys) - min(ys), 2)],
        "vertices": len(poly),
        "bodyFrom": body_from,
    }


#: EasyEDA package names -> KiCad stock footprint (chip and small-outline families).
_CHIP_LIBS = {
    "R": ("Resistor_SMD", "R_{size}_{metric}Metric"),
    "C": ("Capacitor_SMD", "C_{size}_{metric}Metric"),
    "L": ("Inductor_SMD", "L_{size}_{metric}Metric"),
    "LED": ("LED_SMD", "LED_{size}_{metric}Metric"),
    "F": ("Fuse", "Fuse_{size}_{metric}Metric"),
}
_CHIP_METRIC = {
    "0201": "0603",
    "0402": "1005",
    "0603": "1608",
    "0805": "2012",
    "1206": "3216",
    "1210": "3225",
    "2010": "5025",
    "2512": "6332",
}
_PACKAGE_MAP = {
    "SOT-23": "Package_TO_SOT_SMD:SOT-23",
    "SOT-23-3": "Package_TO_SOT_SMD:SOT-23",
    "SOT-23-5": "Package_TO_SOT_SMD:SOT-23-5",
    "SOT-23-6": "Package_TO_SOT_SMD:SOT-23-6",
    "SOT-223": "Package_TO_SOT_SMD:SOT-223-3_TabPin2",
    "SOT-323": "Package_TO_SOT_SMD:SOT-323_SC-70",
    "SOT-363": "Package_TO_SOT_SMD:SOT-363_SC-70-6",
    "SOD-123": "Diode_SMD:D_SOD-123",
    "SOD-323": "Diode_SMD:D_SOD-323",
    "SOD-523": "Diode_SMD:D_SOD-523",
    "SMA": "Diode_SMD:D_SMA",
    "SMB": "Diode_SMD:D_SMB",
    "SOIC-8": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
    "SOIC-14": "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm",
    "SOIC-16": "Package_SO:SOIC-16_3.9x9.9mm_P1.27mm",
    "TSSOP-8": "Package_SO:TSSOP-8_4.4x3mm_P0.65mm",
    "TSSOP-14": "Package_SO:TSSOP-14_4.4x5mm_P0.65mm",
    "TSSOP-16": "Package_SO:TSSOP-16_4.4x5mm_P0.65mm",
    "TSSOP-20": "Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm",
    "MSOP-8": "Package_SO:MSOP-8_3x3mm_P0.65mm",
    "MSOP-10": "Package_SO:MSOP-10_3x3mm_P0.5mm",
}


def stock_equivalents(
    package: str, mpn: str, project_dir: Optional[Path], limit: int = 3
) -> List[str]:
    """KiCad stock footprints that are obviously the same part (MCP_ISSUES #135): the
    package family (``R0603`` -> ``Resistor_SMD:R_0603_1608Metric``, ``SOIC-8_...``), then
    footprints whose name contains at least five leading characters of the MPN."""
    out: List[str] = []
    pkg = (package or "").upper()
    m = re.match(r"^(LED|R|C|L|F)(0201|0402|0603|0805|1206|1210|2010|2512)\b", pkg)
    if m:
        lib, pattern = _CHIP_LIBS[m.group(1)]
        out.append(f"{lib}:" + pattern.format(size=m.group(2), metric=_CHIP_METRIC[m.group(2)]))
    family = re.match(r"^([A-Z]+-\d+(?:-\d+)?)", pkg)
    for key in ([family.group(1)] if family else []) + [pkg.split("_")[0]]:
        if key in _PACKAGE_MAP and _PACKAGE_MAP[key] not in out:
            out.append(_PACKAGE_MAP[key])
    needle_full = re.sub(r"[^A-Z0-9]", "", (mpn or "").upper())
    if len(needle_full) >= 5:
        try:
            from commands import easyeda_pads as ep

            index = ep._footprint_index(project_dir)
            for length in range(len(needle_full), 4, -1):
                needle = needle_full[:length]
                rx = ep._needle_regex(needle)
                hits = [f"{n}:{nm}" for n, nm, _p, pat in index if ep._contains(pat, needle, rx)]
                if hits:
                    out += [h for h in hits if h not in out]
                    break
        except Exception as exc:  # library tables unreadable: no stock comparison
            logger.debug(f"stock footprint search failed: {exc}")
    return out[: max(limit, 1)]


def _numbered_pads(geo: Dict[str, Any]) -> int:
    return sum(1 for p in geo.get("pads") or [] if p.get("number"))


def _compare_import(
    text: str,
    out_file: Path,
    compare_only: bool,
    result: Dict[str, Any],
    lcsc: str,
    params: Dict[str, Any],
    project_dir: Optional[Path],
) -> Dict[str, Any]:
    """Pad-by-pad comparisons of the new import (wishlist #27, MCP_ISSUES #135):

    * ``existing``: against the footprint already in the library (when not overwritten);
    * ``compareTo``: against the footprint given (``Lib:Name`` or ``.kicad_mod``);
    * ``stockComparison``: against an obvious KiCad stock equivalent with the same pad count
      (``compareStock``, default true), the best fitting one.
    """
    from commands import footprint_compare as fc

    new_geo = fc.geometry_from_text(text)
    label_new = f"import {lcsc}"
    try:
        threshold = float(params.get("thresholdMm", fc.DEFAULT_THRESHOLD_MM))
    except (TypeError, ValueError):
        threshold = fc.DEFAULT_THRESHOLD_MM
    out: Dict[str, Any] = {}

    def brief(geo: Dict[str, Any], label: str) -> Dict[str, Any]:
        cmp = fc.compare_geometry(geo, new_geo, threshold=threshold)
        rep = fc.comparison_reply(cmp, label, label_new, 6)
        return {
            k: rep[k]
            for k in ("message", "same", "alignment", "pads", "flaggedCount", "flagged", "layers")
            if k in rep and rep[k] not in ({}, None)
        }

    if compare_only:
        try:
            out["existing"] = brief(
                fc.geometry_from_text(out_file.read_text(encoding="utf-8")), str(out_file.name)
            )
        except (OSError, fc.FootprintSpecError, ValueError) as exc:
            out["existing"] = {"message": f"existing footprint not readable: {exc}"}
    target = params.get("compareTo")
    if target:
        try:
            geo, label = fc.resolve_geometry(str(target), project_dir, None)
            out["compareTo"] = brief(geo, label)
        except (fc.FootprintSpecError, OSError, ValueError) as exc:
            out["compareTo"] = {"message": f"compareTo {target}: {exc}"}
    elif params.get("compareStock", True) is not False:
        pkg = footprint_name(result, lcsc)
        head = ((result.get("dataStr") or {}).get("head") or {}).get("c_para") or {}
        mpn = str(head.get("Manufacturer Part") or result.get("title") or "")
        best: Optional[Dict[str, Any]] = None
        for lib_id in stock_equivalents(pkg, mpn, project_dir):
            try:
                geo, label = fc.resolve_geometry(lib_id, project_dir, None)
            except (fc.FootprintSpecError, OSError, ValueError):
                continue
            if _numbered_pads(geo) != _numbered_pads(new_geo):
                continue
            rep = brief(geo, label)
            key = (rep.get("flaggedCount", 0), (rep.get("pads") or {}).get("maxOffsetMm", 0))
            if best is None or key < best["_key"]:
                best = dict(rep, _key=key)
        if best is not None:
            best.pop("_key", None)
            out["stockComparison"] = best
    return out


def _import_one(
    params: Dict[str, Any],
    fetch: Callable[..., Tuple[Dict[str, Any], str]],
    getter: Callable[[str], bytes],
) -> Dict[str, Any]:
    try:
        lcsc = normalize_lcsc(params.get("lcsc"))
        project_dir = _project_dir(params.get("projectPath"))
        pretty, nickname, registered = resolve_library(params.get("library"), project_dir)
        result, source = fetch(lcsc, refresh=bool(params.get("refresh", False)))
        data_str = result["packageDetail"]["dataStr"]
        name = sanitize_name(params["name"]) if params.get("name") else footprint_name(result, lcsc)
        conv, origin_info, warnings = convert(data_str)
        if not conv.pads:
            raise EasyEdaError(f"{lcsc}: EasyEDA footprint has no pads")
        pad_info = _rename_pads(conv, result, lcsc, params, project_dir)
        if pad_info.get("error"):
            return {
                "success": False,
                "message": pad_info["error"],
                "footprint": f"{nickname}:{name}",
                "pads": pad_info.get("report"),
            }
        warnings += pad_info.get("warnings") or []
        out_file = pretty / f"{name}.kicad_mod"
        # An existing footprint is not overwritten without overwrite=true; the new import is
        # compared with it instead of failing (wishlist #27).
        compare_only = out_file.exists() and not params.get("overwrite", False)
        courtyard_mode = str(params.get("courtyard") or "keep").lower()
        if courtyard_mode not in ("keep", "body"):
            raise EasyEdaError("courtyard must be 'keep' or 'body'")
        model_ref = None
        model_info: Optional[Dict[str, Any]] = None
        seated_z: Optional[float] = None
        # 3D model status (MCP_ISSUES #52): written / none / failed / notRequested.
        model_status = "notRequested" if conv.model is not None else "none"
        model_error: Optional[str] = None
        if compare_only:
            model_status = "notWritten"
        elif params.get("model3d") and conv.model is not None:
            model_file: Optional[Path] = pretty.with_suffix(".3dshapes") / f"{name}.step"
            try:
                download_step(conv.model["uuid"], model_file, getter, bool(params.get("refresh")))
            except (EasyEdaError, OSError) as exc:
                model_error = str(exc)
                warnings.append(f"3D model not downloaded: {exc}")
                model_file = None
                model_status = "failed"
            if model_file is not None:
                model_ref = _model_reference(model_file, project_dir)
                model_info = {"path": str(model_file), "reference": model_ref}
                model_status = "written"
                if params.get("recentre", True) is not False:
                    shift = _recentre_model(conv, model_file)
                    if shift:
                        model_info["recentred"] = shift
                if params.get("seat", True) is not False:
                    seat = _seat_model(conv, model_file)
                    model_info["seat"] = seat
                    seated_z = seat.get("z") if seat.get("zFrom") == "step" else None
        elif params.get("model3d"):
            warnings.append("EasyEDA has no 3D model for this part: the footprint has none")
        title = str((result.get("title") or "")).replace('"', "'")
        margin = float(params.get("courtyardMargin", 0.25) or 0.25)
        body_poly, court_info = _body_courtyard(conv, margin)
        if courtyard_mode == "body" and body_poly is None:
            warnings.append(
                f"courtyard 'body' not built ({court_info.get('reason')}): kept the rectangle"
            )
        text, summary = render_footprint(
            conv,
            name,
            lcsc,
            title,
            model_ref,
            margin,
            seated_z,
            courtyard_poly=body_poly if courtyard_mode == "body" else None,
        )
        if body_poly is not None:
            court_info["rectangleMm2"] = round(
                summary["courtyardMm"][0] * summary["courtyardMm"][1], 2
            )
            summary["courtyardBody"] = court_info
            if (
                courtyard_mode == "keep"
                and court_info["areaMm2"] < 0.8 * court_info["rectangleMm2"]
            ):
                warnings.append(
                    f"the courtyard rectangle ({court_info['rectangleMm2']} mm2) is much larger "
                    f"than the body + pads + tabs ({court_info['areaMm2']} mm2): pass "
                    "courtyard='body' for a body-hugging courtyard"
                )
        comparisons = _compare_import(
            text, out_file, compare_only, result, lcsc, params, project_dir
        )
    except EasyEdaError as exc:
        return {"success": False, "message": str(exc)}
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return {"success": False, "message": f"import failed: {exc}"}

    if compare_only:
        existing = comparisons.get("existing") or {}
        out_nw: Dict[str, Any] = {
            "success": True,
            "written": False,
            "message": (
                f"Not written: {nickname}:{name} exists (pass overwrite=true to replace it). "
                + (existing.get("message") or "Compared the new import with it.")
            ),
            "footprint": f"{nickname}:{name}",
            "path": str(out_file),
            "source": source,
            "summary": summary,
            "attribution": ATTRIBUTION,
        }
        out_nw.update({k: v for k, v in comparisons.items() if v})
        if warnings:
            out_nw["warnings"] = warnings
        return out_nw

    pretty.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_suffix(".kicad_mod.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, out_file)

    registration: Optional[Dict[str, Any]] = None
    register = params.get("register")
    if register is None:
        register = project_dir is not None and not registered
    if register and not registered:
        try:
            from commands.footprint import FootprintCreator

            reg = FootprintCreator().register_footprint_library(
                library_path=str(pretty),
                library_name=nickname,
                description="LCSC/EasyEDA footprints imported by kicad-mcp",
                scope=str(params.get("scope") or "project"),
                project_path=str(project_dir) if project_dir else None,
            )
            registration = {
                "success": bool(reg.get("success")),
                "table": reg.get("table_path"),
                "alreadyRegistered": bool(reg.get("already_registered")),
            }
            if not reg.get("success"):
                warnings.append(f"library not registered: {reg.get('error') or reg.get('message')}")
        except Exception as exc:  # pragma: no cover - defensive
            warnings.append(f"library not registered: {exc}")

    model_text = {
        "written": "3D model written",
        "none": "no 3D model (EasyEDA has none for this part)",
        "failed": f"3D model FAILED ({model_error})",
        "notRequested": "3D model available (pass model3d=true)",
    }[model_status]
    report = pad_info.get("report") or {}
    renamed = report.get("mapping") or {}
    out: Dict[str, Any] = {
        "success": True,
        "written": True,
        "message": (
            f"Wrote {nickname}:{name} ({summary['pads']} pads"
            + (f", {summary['polygonPads']} polygon" if summary["polygonPads"] else "")
            + (f", {summary['slots']} slots" if summary["slots"] else "")
            + f") from {source}; {model_text}"
            + (f"; {len(renamed)} pad number(s) renamed" if renamed else "")
        ),
        "footprint": f"{nickname}:{name}",
        "path": str(out_file),
        "source": source,
        "model": model_status,
        "summary": summary,
        "attribution": ATTRIBUTION,
        "origin": origin_info,
    }
    if model_error:
        out["modelError"] = model_error
    if report and (renamed or report.get("symbol") or report.get("method") != "default"):
        out["pads"] = report
    if model_info:
        out["model3d"] = model_info
    if registration:
        out["registration"] = registration
    for key in ("compareTo", "stockComparison"):
        if comparisons.get(key):
            out[key] = comparisons[key]
            line = comparisons[key].get("message")
            if line and not comparisons[key].get("same"):
                warnings.append(line)
    if warnings:
        out["warnings"] = warnings
    return out
