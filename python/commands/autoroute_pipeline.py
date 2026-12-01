"""Orchestrated Freerouting runs (MCP_ISSUES R2, #5l, #5m, principle 6).

``autoroute`` switches to this pipeline when any orchestration option is given
(``async``, ``nets``, ``lockExisting``, ``stripRuleAreas``,
``forbidRegionsForNets``, ``passes``, ``stallTimeout``, ``importMode``,
``evaluate``). Without them the legacy single/best-of-N flow in
``freerouting.py`` runs unchanged.

Flow (everything after step 1 runs in a background job thread that only
manages child processes and text files -- it never touches the live board):

1. *Stage* (main thread): the in-memory board is written to a staging dir with
   ``SaveBoard(..., aSkipSettings=True)`` next to copies of the project's
   ``.kicad_pro``/``.kicad_dru``/``fp-lib-table``; its hash is the baseline.
2. *Export* the DSN from that disk copy in a child process (#5l), with the
   project's net classes applied.
3. *Rewrite* the DSN: grow edge-hole keepouts, strip pour-only (or all)
   rule-area keepouts that KiCad exports as hard obstacles, mark existing
   wiring ``fix`` (``lockExisting``), restrict routing to ``nets`` (other nets
   keep their pads and copper as fixed obstacles), add keepouts for
   ``forbidRegionsForNets`` entries that cover every routed net.
4. *Baseline DRC* with kicad-cli (``--refill-zones``) on the staged copy.
5. *Freerouting* (1..N attempts) with output streamed into the job log;
   ``stallTimeout`` kills an attempt that makes no progress (no better pass
   score / fewer unrouted / new stage) for that many seconds.
6. *Import* the best SES into a *copy* in a child process: SES wiring of nets
   that are not being imported is filtered out and their copper is locked for
   the import (KiCad deletes every unlocked track on SES import) and unlocked
   again afterwards; zones are refilled; the copy is saved.
7. *Evaluate* the copy with kicad-cli DRC: unconnected items as KiCad counts
   them (plane connections satisfied by zones do not count) and the DRC delta.
8. *Decide*: ``importMode: "always"`` or ``"if_better"`` (fewer unconnected
   items without more DRC errors, or as many unconnected with fewer errors).

The board is only changed by the *apply step* (``job_apply`` for ``async``
runs; done inline for synchronous ones), on the main command thread: it checks
that neither the in-memory board nor the file changed since staging, then
replaces the ``.kicad_pcb`` with the routed copy (atomic rename) and reports
``_boardFileWritten: disk`` so the dispatcher reloads the board.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils.jobs import JOBS, Job, JobContext, run_process
from utils.py_subprocess import python_command, python_env
from utils.rect_params import rect_from_mapping

logger = logging.getLogger("kicad_interface")

ORCHESTRATION_KEYS = (
    "async",
    "nets",
    "lockExisting",
    "region",
    "stripRuleAreas",
    "forbidRegionsForNets",
    "passes",
    "stallTimeout",
    "importMode",
    "evaluate",
    "lockRouted",
    "ripUpNets",
    "ripUpRegion",
    "repairDrc",
    "postImport",
    "keepAttemptBoards",
)

STRIP_POLICIES = ("pour_only", "all", "none")
IMPORT_MODES = ("always", "if_better")
WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autoroute_worker.py")


def wants_orchestration(params: Dict[str, Any]) -> bool:
    return any(params.get(k) is not None for k in ORCHESTRATION_KEYS)


# ---------------------------------------------------------------------------
# S-expression helpers for DSN / SES text
# ---------------------------------------------------------------------------


def _sexpr_end(text: str, start: int) -> int:
    depth = 0
    in_string = False
    for i in range(start, len(text)):
        ch = text[i]
        if ch == '"':
            in_string = not in_string
        elif in_string:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


def _find_block(text: str, head: str, start: int = 0) -> Optional[Tuple[int, int]]:
    m = re.compile(r"\(" + re.escape(head) + r"(?=[\s)])").search(text, start)
    if not m:
        return None
    end = _sexpr_end(text, m.start())
    return (m.start(), end) if end > 0 else None


def _children(text: str, start: int, end: int) -> List[Tuple[int, int]]:
    """Direct child expressions of the block ``text[start:end]``."""
    out = []
    i = text.index("(", start) + 1  # skip the block's own paren
    in_string = False
    while i < end - 1:
        ch = text[i]
        if ch == '"':
            in_string = not in_string
        elif not in_string and ch == "(":
            e = _sexpr_end(text, i)
            if e < 0:
                break
            out.append((i, e))
            i = e
            continue
        i += 1
    return out


def _head(text: str, s: int) -> str:
    m = re.match(r"\(([^\s()]+)", text[s : s + 64])
    return m.group(1) if m else ""


_NAME_RE = r'("[^"]*"|[^\s()]+)'


def _unquote(name: str) -> str:
    return name[1:-1] if len(name) >= 2 and name[0] == '"' and name[-1] == '"' else name


def _net_of(expr: str) -> Optional[str]:
    m = re.search(r"\(net\s+" + _NAME_RE, expr)
    return _unquote(m.group(1)) if m else None


def _splice(text: str, edits: List[Tuple[int, int, str]]) -> str:
    for s, e, rep in sorted(edits, key=lambda x: x[0], reverse=True):
        text = text[:s] + rep + text[e:]
    return text


# ---------------------------------------------------------------------------
# DSN rewrites (pure text, unit-tested)
# ---------------------------------------------------------------------------

_SHAPE_RE = re.compile(r"\((polygon|rect|path|circle)\s+" + _NAME_RE + r"\s+([-\d.eE\s]+)")


def _shape_bbox_mm(expr: str) -> Optional[Tuple[str, Tuple[float, float, float, float]]]:
    """Layer and bbox (board mm, y down) of a DSN keepout's shape (unit um)."""
    m = _SHAPE_RE.search(expr)
    if not m:
        return None
    kind, layer = m.group(1), _unquote(m.group(2))
    nums = [float(v) for v in m.group(3).split()]
    if kind in ("polygon", "path"):
        coords = nums[1:]  # first number is the aperture width
    elif kind == "rect":
        coords = nums[:4]
    else:  # circle: diameter [x y]
        d = nums[0]
        cx, cy = (nums[1], nums[2]) if len(nums) >= 3 else (0.0, 0.0)
        coords = [cx - d / 2, cy - d / 2, cx + d / 2, cy + d / 2]
    xs, ys = coords[0::2], coords[1::2]
    if not xs or not ys:
        return None
    return layer, (min(xs) / 1000, -max(ys) / 1000, max(xs) / 1000, -min(ys) / 1000)


def strip_rule_area_keepouts(
    dsn: str, rule_areas: Sequence[Dict[str, Any]], policy: str, tol_mm: float = 0.06
) -> Tuple[str, Dict[str, Any]]:
    """Remove the board-level keepouts KiCad exported for rule areas.

    KiCad's Specctra exporter writes a rule area that forbids *only* copper
    pours (tracks and vias allowed) as a plain ``keepout`` -- a hard obstacle
    to Freerouting (MCP_ISSUES R2: it blocked all four pin rows of an RP2350).
    ``policy="pour_only"`` strips the keepouts of such rule areas; ``"all"``
    strips those of every rule area; ``"none"`` keeps everything. Keepouts are
    matched to rule areas by layer and bounding box. Edge.Cuts hole keepouts
    and keepouts inside footprints are never touched. The board itself is not
    modified, so nothing needs restoring afterwards.
    """
    report: Dict[str, Any] = {"policy": policy, "stripped": [], "ruleAreas": len(rule_areas)}
    if policy == "none" or not rule_areas:
        return dsn, report
    blk = _find_block(dsn, "structure")
    if not blk:
        return dsn, report
    wanted = [
        ra
        for ra in rule_areas
        if policy == "all" or (not ra.get("noTracks") and not ra.get("noVias"))
    ]
    edits = []
    for s, e in _children(dsn, *blk):
        if _head(dsn, s) not in ("keepout", "via_keepout", "wire_keepout"):
            continue
        expr = dsn[s:e]
        shape = _shape_bbox_mm(expr)
        if not shape:
            continue
        layer, bb = shape
        for ra in wanted:
            if layer not in (ra.get("copperLayers") or ra.get("layers") or []):
                continue
            rb = ra["bbox"]
            if all(abs(a - b) <= tol_mm for a, b in zip(bb, rb)):
                # drop the whole line including its indentation
                ls = dsn.rfind("\n", 0, s) + 1
                le = dsn.find("\n", e)
                le = e if le < 0 else le
                if dsn[ls:s].strip() == "" and dsn[e:le].strip() == "":
                    edits.append((ls, le + 1 if le < len(dsn) else le, ""))
                else:
                    edits.append((s, e, ""))
                report["stripped"].append(
                    {"name": ra.get("name", ""), "layer": layer, "bbox": [round(v, 3) for v in bb]}
                )
                break
    report["strippedCount"] = len(report["stripped"])
    return _splice(dsn, edits), report


def lock_existing_wiring(dsn: str) -> Tuple[str, int]:
    """Mark every existing wire and via in the DSN ``fix`` (Freerouting won't move them)."""
    blk = _find_block(dsn, "wiring")
    if not blk:
        return dsn, 0
    s, e = blk
    section = dsn[s:e]
    new, n = re.subn(r"\(type\s+(?:route|protect|normal)\)", "(type fix)", section)
    return dsn[:s] + new + dsn[e:], n


_WIRE_COORDS_RE = re.compile(
    r"\((?:path|polyline_path)\s+" + r'(?:"[^"]*"|[^\s()]+)' + r"\s+[-\d.eE]+\s+([-\d.eE\s]+)\)"
)
_VIA_COORDS_RE = re.compile(r"\(via\s+" + r'(?:"[^"]*"|[^\s()]+)' + r"\s+([-\d.eE]+)\s+([-\d.eE]+)")


def lock_wiring_outside(dsn: str, polygon_mm: Sequence[Tuple[float, float]]) -> Tuple[str, int]:
    """Fix (lock) every existing wire and via that has a point outside ``polygon_mm`` (board mm,
    KiCad frame); wiring wholly inside stays movable. DSN coordinates are um with y up."""
    blk = _find_block(dsn, "wiring")
    if not blk:
        return dsn, 0

    def outside(x_um: float, y_um: float) -> bool:
        return not point_in_polygon(x_um / 1000.0, -y_um / 1000.0, polygon_mm)

    edits: List[Tuple[int, int, str]] = []
    for s_, e_ in _children(dsn, *blk):
        expr = dsn[s_:e_]
        pts: List[Tuple[float, float]] = []
        m = _WIRE_COORDS_RE.search(expr)
        if m:
            nums = [float(v) for v in m.group(1).split()]
            pts = list(zip(nums[0::2], nums[1::2]))
        else:
            m = _VIA_COORDS_RE.search(expr)
            if m:
                pts = [(float(m.group(1)), float(m.group(2)))]
        if pts and any(outside(x, y) for x, y in pts):
            new, n = re.subn(r"\(type\s+(?:route|protect|normal)\)", "(type fix)", expr)
            if n:
                edits.append((s_, e_, new))
            elif "(type" not in expr:
                edits.append((s_, e_, expr[:-1].rstrip() + " (type fix))"))
    return _splice(dsn, edits), len(edits)


def region_outside_strips(
    region: Sequence[Tuple[float, float]], board_box: Tuple[float, float, float, float]
) -> List[List[Tuple[float, float]]]:
    """Rectangles (board mm) covering the board box outside the region's bounding box: hard
    keepouts that keep a region-limited autoroute inside the region."""
    xs = [p[0] for p in region]
    ys = [p[1] for p in region]
    rx1, ry1, rx2, ry2 = min(xs), min(ys), max(xs), max(ys)
    bx1, by1, bx2, by2 = board_box
    bx1, by1, bx2, by2 = bx1 - 1, by1 - 1, bx2 + 1, by2 + 1
    strips = []
    for x1, y1, x2, y2 in (
        (bx1, by1, bx2, ry1),  # above (KiCad y down)
        (bx1, ry2, bx2, by2),  # below
        (bx1, ry1, rx1, ry2),  # left
        (rx2, ry1, bx2, ry2),  # right
    ):
        if x2 - x1 > 1e-6 and y2 - y1 > 1e-6:
            strips.append([(x1, y1), (x2, y1), (x2, y2), (x1, y2)])
    return strips


def restrict_to_nets(dsn: str, nets: Iterable[str]) -> Tuple[str, Dict[str, Any]]:
    """Route only ``nets``: every other net loses its pin list and its wiring is fixed.

    The other nets' pads stay in the design (as net-less obstacles) and their
    existing copper stays as fixed obstacles, so the routed nets keep clear of
    them, but Freerouting has nothing to connect for them.
    """
    keep = set(nets)
    found: Set[str] = set()
    excluded = 0
    edits: List[Tuple[int, int, str]] = []
    blk = _find_block(dsn, "network")
    if blk:
        for s, e in _children(dsn, *blk):
            if _head(dsn, s) != "net":
                continue
            m = re.match(r"\(net\s+" + _NAME_RE, dsn[s:e])
            if not m:
                continue
            name = _unquote(m.group(1))
            if name in keep:
                found.add(name)
                continue
            excluded += 1
            for cs, ce in _children(dsn, s, e):
                if _head(dsn, cs) == "pins":
                    edits.append((cs, ce, "(pins)"))
    fixed = 0
    blk = _find_block(dsn, "wiring")
    if blk:
        for s, e in _children(dsn, *blk):
            expr = dsn[s:e]
            net = _net_of(expr)
            if net is not None and net not in keep:
                new, n = re.subn(r"\(type\s+(?:route|protect|normal)\)", "(type fix)", expr)
                if n:
                    fixed += 1
                    edits.append((s, e, new))
    report = {
        "routedNets": sorted(found),
        "unknownNets": sorted(keep - found),
        "excludedNets": excluded,
        "otherNetWiringFixed": fixed,
    }
    return _splice(dsn, edits), report


def _dsn_layer(name: str) -> str:
    return f'"{name}"' if re.search(r"[\s()]", name) else name


def add_region_keepouts(dsn: str, regions: Sequence[Dict[str, Any]]) -> Tuple[str, int]:
    """Add ``(keepout ...)`` polygons (board mm) to the DSN structure section."""
    blk = _find_block(dsn, "structure")
    if not blk or not regions:
        return dsn, 0
    lines = []
    for i, reg in enumerate(regions):
        pts = reg["polygon"]
        coords = "  ".join(f"{x * 1000:.1f} {-y * 1000:.1f}" for x, y in list(pts) + [pts[0]])
        for layer in reg["layers"]:
            lines.append(
                f'    (keepout "mcp_forbid_{i}" (polygon {_dsn_layer(layer)} 0  {coords}))'
            )
    s, e = blk
    insert_at = e - 1  # before the structure's closing paren
    text = dsn[:insert_at].rstrip(" ") + "\n".join(lines) + "\n  " + dsn[insert_at:]
    return text, len(lines)


def grow_edge_keepouts(dsn: str, edge_mm: float) -> str:
    """Grow Edge.Cuts hole keepouts to the copper-to-edge clearance (as the legacy path does)."""
    from commands.freerouting import _grow_hole_keepouts

    if not re.search(r"\(unit um\)", dsn):
        return dsn
    m = re.search(r"\(rule\s*\(width [\d.]+\)\s*\(clearance ([\d.]+)\)", dsn)
    track_um = float(m.group(1)) if m else 0.0
    return _grow_hole_keepouts(dsn, edge_mm * 1000 - track_um)


# ---------------------------------------------------------------------------
# SES helpers
# ---------------------------------------------------------------------------


def _ses_net_blocks(ses: str) -> List[Tuple[str, int, int]]:
    blk = _find_block(ses, "network_out")
    if not blk:
        return []
    out = []
    for s, e in _children(ses, *blk):
        if _head(ses, s) != "net":
            continue
        m = re.match(r"\(net\s+" + _NAME_RE, ses[s:e])
        if m:
            out.append((_unquote(m.group(1)), s, e))
    return out


def ses_nets(ses: str) -> List[str]:
    return [n for n, _, _ in _ses_net_blocks(ses)]


def filter_ses_nets(ses: str, keep: Set[str]) -> Tuple[str, List[str]]:
    """Drop the SES wiring of every net not in ``keep``."""
    edits, dropped = [], []
    for name, s, e in _ses_net_blocks(ses):
        if name not in keep:
            dropped.append(name)
            edits.append((s, e, ""))
    return _splice(ses, edits), dropped


def _ses_resolution_um(ses: str) -> float:
    blk = _find_block(ses, "routes")
    m = re.search(r"\(resolution\s+(\w+)\s+([\d.]+)\)", ses[blk[0] : blk[1]] if blk else ses)
    if not m:
        return 1.0
    unit, val = m.group(1).lower(), float(m.group(2))
    per_unit_um = {"um": 1.0, "mm": 1000.0, "mil": 25.4, "inch": 25400.0, "cm": 10000.0}.get(
        unit, 1.0
    )
    return per_unit_um / val


def ses_new_copper(
    ses: str,
) -> Dict[str, List[Tuple[str, Optional[str], List[Tuple[float, float]]]]]:
    """New (not ``protect``/``fix``) wires and vias per net, in board mm."""
    scale = _ses_resolution_um(ses) / 1000.0
    out: Dict[str, List[Tuple[str, Optional[str], List[Tuple[float, float]]]]] = {}
    for name, s, e in _ses_net_blocks(ses):
        for cs, ce in _children(ses, s, e):
            expr = ses[cs:ce]
            if re.search(r"\(type\s+(?:protect|fix)\)", expr):
                continue
            head = _head(ses, cs)
            if head == "wire":
                m = re.search(r"\(path\s+" + _NAME_RE + r"\s+([-\d.\s]+)", expr)
                if not m:
                    continue
                nums = [float(v) for v in m.group(2).split()][1:]
                pts = [(x * scale, -y * scale) for x, y in zip(nums[0::2], nums[1::2])]
                out.setdefault(name, []).append(("wire", _unquote(m.group(1)), pts))
            elif head == "via":
                m = re.match(r"\(via\s+" + _NAME_RE + r"\s+([-\d.]+)\s+([-\d.]+)", expr)
                if m:
                    pt = (float(m.group(2)) * scale, -float(m.group(3)) * scale)
                    out.setdefault(name, []).append(("via", None, [pt]))
    return out


def point_in_polygon(x: float, y: float, pts: Sequence[Tuple[float, float]]) -> bool:
    inside = False
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xi:
                inside = not inside
    return inside


def _copper_enters(items, polygon, layers: Optional[Set[str]]) -> bool:
    for kind, layer, pts in items:
        if kind == "wire" and layers and layer not in layers:
            continue
        if kind == "via" or len(pts) == 1:
            if point_in_polygon(pts[0][0], pts[0][1], polygon):
                return True
            continue
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            steps = max(1, int(math.hypot(bx - ax, by - ay) / 0.1))
            for k in range(steps + 1):
                x = ax + (bx - ax) * k / steps
                y = ay + (by - ay) * k / steps
                if point_in_polygon(x, y, polygon):
                    return True
    return False


def normalize_region(region: Any) -> List[Tuple[float, float]]:
    """``{x1,y1,x2,y2}`` / ``{polygon:[...]}`` / ``[[x,y],...]`` -> polygon (mm)."""
    if isinstance(region, dict) and "polygon" in region:
        region = region["polygon"]
    if isinstance(region, dict):
        box = rect_from_mapping(region)
        if box is not None:
            x1, y1, x2, y2 = box
            return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
        if all(k in region for k in ("x", "y", "width", "height")):
            x, y, w, h = (float(region[k]) for k in ("x", "y", "width", "height"))
            return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        raise ValueError(f"region needs x1,y1,x2,y2 or polygon: {region}")
    pts = []
    for p in region or []:
        if isinstance(p, dict):
            pts.append((float(p["x"]), float(p["y"])))
        else:
            pts.append((float(p[0]), float(p[1])))
    if len(pts) < 3:
        raise ValueError("a region polygon needs at least 3 points")
    return pts


# ---------------------------------------------------------------------------
# Freerouting output parsing (progress + stall detection)
# ---------------------------------------------------------------------------

_UNROUTED_RE = re.compile(r"\((\d+) unrouted and (\d+) violations\)")
_SCORE_RE = re.compile(r"score:? ([\d.]+)")
_FANOUT_RE = re.compile(r"Fanout pass #(\d+).*?with (\d+) SMD pins fanouted")
_STAGE_RE = re.compile(
    r"(stage started|Starting routing|Starting optimization|Optimization was completed|"
    r"stage completed|Loading board file|Saving '|Saved \d+ bytes)",
    re.IGNORECASE,
)
_UNFIXABLE_RE = re.compile(r"(\d+) unfixable violation")
_PREEXISTING_RE = re.compile(r"Board has (\d+) pre-existing clearance violation")


class AttemptProgressGroup:
    """Job progress for attempts running side by side: the mean of their shares.

    Sequential attempts each own a slice of the bar; parallel ones would move it
    back and forth, so each reports its own fraction here instead.
    """

    def __init__(self, ctx: Optional[JobContext], attempts: int):
        self.ctx = ctx
        self.done = [0.0] * max(1, attempts)
        self.lock = threading.Lock()

    def update(self, attempt: int, fraction: float, message: str) -> None:
        with self.lock:
            i = attempt - 1
            self.done[i] = max(self.done[i], min(1.0, max(0.0, fraction)))
            frac = 0.12 + 0.72 * sum(self.done) / len(self.done)
        if self.ctx is not None:
            self.ctx.progress(frac, message)


class FreeroutingProgress:
    """Turns Freerouting's log lines into progress events and a summary."""

    def __init__(
        self,
        ctx: Optional[JobContext],
        max_passes: int,
        attempt: int,
        attempts: int,
        group: Optional["AttemptProgressGroup"] = None,
    ):
        self.ctx = ctx
        self.group = group
        self.max_passes = max(1, int(max_passes or 1))
        self.attempt = attempt
        self.attempts = attempts
        self.best_score: Optional[float] = None
        self.best_unrouted: Optional[int] = None
        self.unrouted: Optional[int] = None
        self.violations: Optional[int] = None
        self.passes = 0
        self.stage = "loading"
        self.preexisting_violations: Optional[int] = None
        self.unfixable_violations: Optional[int] = None
        self.saw_stage = False

    def _progress(self, message: str) -> None:
        if self.ctx is None:
            return
        if self.group is not None:
            self.group.update(self.attempt, self.passes / self.max_passes, message)
            return
        base = 0.12 + 0.72 * (self.attempt - 1) / self.attempts
        span = 0.72 / self.attempts
        frac = base + span * min(1.0, self.passes / self.max_passes)
        self.ctx.progress(frac, message)

    def feed(self, line: str) -> None:
        m = _PREEXISTING_RE.search(line)
        if m:
            self.preexisting_violations = int(m.group(1))
        m = _UNFIXABLE_RE.search(line)
        if m and self.unfixable_violations is None:
            self.unfixable_violations = int(m.group(1))
        improved = False
        m = _UNROUTED_RE.search(line)
        if m:
            self.unrouted, self.violations = int(m.group(1)), int(m.group(2))
            if self.best_unrouted is None or self.unrouted < self.best_unrouted:
                self.best_unrouted = self.unrouted
                improved = True
        if " pass #" in line:
            mm = re.search(r"pass #(\d+)", line)
            if mm and "Auto-routing" in line:
                self.passes = max(self.passes, int(mm.group(1)))
            ms = _SCORE_RE.search(line)
            if ms:
                score = float(ms.group(1))
                if self.best_score is None or score > self.best_score + 1e-9:
                    self.best_score = score
                    improved = True
            mf = _FANOUT_RE.search(line)
            if mf and int(mf.group(2)) > 0:
                improved = True
        if _STAGE_RE.search(line):
            self.saw_stage = True
            self.stage = line.strip()[-80:]
            improved = True
        elif not self.saw_stage and line.strip():
            improved = True  # still loading: any output counts
        if improved:
            parts = [f"Freerouting attempt {self.attempt}/{self.attempts}"]
            if self.passes:
                parts.append(f"pass {self.passes}")
            if self.unrouted is not None:
                parts.append(f"{self.unrouted} unrouted (Freerouting's count)")
            self._progress(", ".join(parts))

    def summary(self) -> Dict[str, Any]:
        return {
            "passes": self.passes,
            "unroutedReportedByFreerouting": self.unrouted,
            "violationsReportedByFreerouting": self.violations,
            "bestScore": self.best_score,
            "preexistingViolations": self.preexisting_violations,
            "unfixableViolations": self.unfixable_violations,
        }


# ---------------------------------------------------------------------------
# DRC evaluation
# ---------------------------------------------------------------------------

_NET_IN_DESC = re.compile(r"\[([^\]]+)\]")


def summarize_drc(drc_data: Dict[str, Any]) -> Dict[str, Any]:
    """Counts + keyed violation lists from a kicad-cli DRC JSON report."""
    unconnected = drc_data.get("unconnected_items", []) or []
    per_net: Dict[str, int] = {}
    for item in unconnected:
        descs = [it.get("description", "") for it in item.get("items", []) or []]
        nets = {m.group(1) for d in descs for m in [_NET_IN_DESC.search(d)] if m}
        for n in nets or {"?"}:
            per_net[n] = per_net.get(n, 0) + 1
    violations = []
    for v in drc_data.get("violations", []) or []:
        descs = sorted(it.get("description", "") for it in v.get("items", []) or [])
        pos = (v.get("items") or [{}])[0].get("pos") or {}
        violations.append(
            {
                "key": v.get("type", "unknown") + "|" + "|".join(descs),
                "type": v.get("type", "unknown"),
                "severity": v.get("severity", "error"),
                "message": v.get("description", ""),
                "location": {"x": pos.get("x"), "y": pos.get("y")},
                "items": descs,
            }
        )
    by_type: Dict[str, int] = {}
    for v in violations:
        by_type[v["type"]] = by_type.get(v["type"], 0) + 1
    return {
        "unconnected": len(unconnected),
        "unconnectedByNet": dict(sorted(per_net.items(), key=lambda kv: (-kv[1], kv[0]))),
        "violations": violations,
        "errors": sum(1 for v in violations if v["severity"] == "error"),
        "warnings": sum(1 for v in violations if v["severity"] == "warning"),
        "byType": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def drc_delta(before: Dict[str, Any], after: Dict[str, Any], limit: int = 10) -> Dict[str, Any]:
    bk = {v["key"] for v in before.get("violations", [])}
    ak = {v["key"] for v in after.get("violations", [])}
    new = [v for v in after.get("violations", []) if v["key"] not in bk]
    resolved = [v for v in before.get("violations", []) if v["key"] not in ak]

    def brief(v: Dict[str, Any]) -> Dict[str, Any]:
        return {k: v[k] for k in ("type", "severity", "message", "location", "items")}

    return {
        "unconnectedBefore": before.get("unconnected"),
        "unconnectedAfter": after.get("unconnected"),
        "errorsBefore": before.get("errors"),
        "errorsAfter": after.get("errors"),
        "newCount": len(new),
        "resolvedCount": len(resolved),
        "new": [brief(v) for v in new[:limit]],
        "resolved": [brief(v) for v in resolved[:limit]],
    }


def import_decision(
    mode: str, before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]
) -> Tuple[bool, str]:
    if mode == "always":
        return True, "importMode=always"
    if not before or not after:
        return False, "importMode=if_better but the result could not be evaluated"
    # The keep rule (spec 1): real opens (cable gaps of a panel left out) when both sides
    # have them, else KiCad's unconnected count.
    real = before.get("realOpens") is not None and after.get("realOpens") is not None
    key, label = ("realOpens", "real opens") if real else ("unconnected", "unconnected")
    ub, ua = before[key], after[key]
    eb, ea = before.get("errors") or 0, after.get("errors") or 0
    if ua < ub and ea <= eb:
        return True, f"better: {label} {ub} -> {ua}, DRC errors {eb} -> {ea}"
    if ua == ub and ea < eb:
        return True, f"better: {label} unchanged ({ua}), DRC errors {eb} -> {ea}"
    return False, (
        f"not better: {label} {ub} -> {ua}, DRC errors {eb} -> {ea} "
        f"(if_better needs fewer {label} without more DRC errors)"
    )


# ---------------------------------------------------------------------------
# Staging (main thread)
# ---------------------------------------------------------------------------


def file_sha256(path: str) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def serialize_board(board: Any, path: str) -> bool:
    """Write the in-memory board to ``path`` without touching project settings."""
    import pcbnew

    try:
        return bool(pcbnew.SaveBoard(path, board, True))
    except TypeError:  # very old builds without aSkipSettings
        return False


def stage_project(board: Any, board_path: str, stage_dir: str) -> Dict[str, Any]:
    """Copy the in-memory board and its project rules into ``stage_dir``."""
    stem = os.path.splitext(os.path.basename(board_path))[0]
    staged = os.path.join(stage_dir, stem + ".kicad_pcb")
    source = "memory"
    if not serialize_board(board, staged):
        shutil.copyfile(board_path, staged)
        source = "disk"
    src_dir = os.path.dirname(os.path.abspath(board_path))
    for ext in (".kicad_pro", ".kicad_dru"):
        src = os.path.join(src_dir, stem + ext)
        if os.path.isfile(src):
            shutil.copyfile(src, os.path.join(stage_dir, stem + ext))
    prj_mod = src_dir.replace("\\", "/")
    for table in ("fp-lib-table", "sym-lib-table"):
        src = os.path.join(src_dir, table)
        if os.path.isfile(src):
            with open(src, "r", encoding="utf-8") as fh:
                text = fh.read()
            text = text.replace("${KIPRJMOD}", prj_mod).replace("$(KIPRJMOD)", prj_mod)
            with open(os.path.join(stage_dir, table), "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
    return {
        "stem": stem,
        "staged": staged,
        "source": source,
        "baselineHash": file_sha256(staged),
        "diskHash": file_sha256(board_path),
    }


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


def _worker_env() -> Dict[str, str]:
    return python_env()


def run_worker(ctx: JobContext, args: List[str], timeout: float = 900) -> Dict[str, Any]:
    """Run one ``autoroute_worker.py`` step. The child gets this process's ``sys.path``
    through a bootstrap (``utils/py_subprocess.py``): PYTHONPATH alone does not reach a
    child of KiCad's own python.exe, which ignores it (MCP_ISSUES #68)."""
    report = os.path.join(tempfile.mkdtemp(prefix="kicad-mcp-worker-"), "report.json")
    cmd = python_command(WORKER_SCRIPT, args + ["--report", report])
    res = run_process(ctx, cmd, env=_worker_env(), timeout=timeout, log_prefix="[worker] ")
    try:
        with open(report, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = {
            "ok": False,
            "error": f"worker produced no report (exit {res['returncode']}, {res['reason']}): "
            + " | ".join(res["tail"][-5:]),
        }
    finally:
        shutil.rmtree(os.path.dirname(report), ignore_errors=True)
    return data


def run_drc_json(
    ctx: JobContext, kicad_cli: str, board_file: str, timeout: float = 900
) -> Optional[Dict[str, Any]]:
    out = board_file + ".drc.json"
    cmd = [kicad_cli, "pcb", "drc", "--format", "json", "--output", out, "--units", "mm"]
    cmd += ["--refill-zones", board_file]
    res = run_process(ctx, cmd, timeout=timeout, log_prefix="[drc] ")
    if res["returncode"] != 0 or not os.path.isfile(out):
        # kicad-cli < 10 has no --refill-zones: retry without it.
        cmd.remove("--refill-zones")
        res = run_process(ctx, cmd, timeout=timeout, log_prefix="[drc] ")
    try:
        with open(out, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _copy_project_files(stage: str, stem: str, dest: str) -> None:
    """The project files beside a board copy in ``dest`` (rules, library tables)."""
    os.makedirs(dest, exist_ok=True)
    for ext in (".kicad_pro", ".kicad_dru", ".kicad_mcp.json"):
        src = os.path.join(stage, stem + ext)
        if os.path.isfile(src):
            shutil.copyfile(src, os.path.join(dest, stem + ext))
    for table in ("fp-lib-table", "sym-lib-table"):
        if os.path.isfile(os.path.join(stage, table)):
            shutil.copyfile(os.path.join(stage, table), os.path.join(dest, table))


def _write_json(path: str, data: Any) -> str:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        json.dump(data, fh)
    return path


def _freerouting_rule_files(
    stage: str, stem: str, enabled: bool
) -> Tuple[List[str], str, List[str]]:
    """The KiCad rule files Freerouting reads, in ``stage/fr``: the ``.kicad_pro`` and the
    ``.kicad_dru`` without the neck-down rules (``autoroute_quality.strip_neckdown_rules``).
    Returns (paths, the .kicad_dru text Freerouting sees, neck-down rules left out). KiCad's DRC
    keeps using the project's own files beside the board copies."""
    from commands.autoroute_quality import strip_neckdown_rules

    if not enabled:
        return [], "", []
    out_dir = os.path.join(stage, "fr")
    os.makedirs(out_dir, exist_ok=True)
    files: List[str] = []
    dru_text, stripped = "", []
    for ext in (".kicad_dru", ".kicad_pro"):
        src = os.path.join(stage, stem + ext)
        if not os.path.isfile(src):
            continue
        dest = os.path.join(out_dir, stem + ext)
        if ext == ".kicad_dru":
            with open(src, "r", encoding="utf-8", newline="") as fh:
                dru_text, stripped = strip_neckdown_rules(fh.read())
            with open(dest, "w", encoding="utf-8", newline="") as fh:
                fh.write(dru_text)
        else:
            shutil.copyfile(src, dest)
        files.append(dest)
    return files, dru_text, stripped


def grade_summary(
    data: Optional[Dict[str, Any]], index: Any = None, region: Any = None
) -> Optional[Dict[str, Any]]:
    """:func:`summarize_drc` plus ``realOpens`` / ``crossesBoards`` (cable gaps of a panel taken
    out, ``utils.board_outlines``) and, with a region, ``regionOpens``."""
    if not data:
        return None
    from commands.autoroute_quality import region_opens
    from utils.board_outlines import unconnected_counts
    from utils.route_audit import report_violations

    summary = summarize_drc(data)
    flat = report_violations(data)
    counts = unconnected_counts(flat, index=index)
    summary["realOpens"] = counts["realOpens"]
    summary["crossesBoards"] = counts["crossesBoards"]
    if region:
        summary["regionOpens"] = region_opens(flat, region)
    return summary


def _schema_has(tool: str, param: Optional[str] = None) -> bool:
    """Whether this build registers ``tool`` (and its ``param``), read from the generated
    tool schemas, so an optional post-import step degrades to a note when it is missing."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "schemas",
        "generated_tool_schemas.json",
    )
    try:
        with open(path, "r", encoding="utf-8") as fh:
            schemas = json.load(fh)
    except (OSError, ValueError):
        return False
    entry = schemas.get(tool)
    if not isinstance(entry, dict):
        return False
    if param is None:
        return True
    props = (entry.get("inputSchema") or {}).get("properties") or {}
    return param in props


POST_IMPORT_STEPS = ("viaInPadNudge",)


def autoroute_job(ctx: JobContext, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Background body of an orchestrated autoroute (see module docstring)."""
    from commands import autoroute_quality as aq
    from commands.freerouting import (
        PARALLEL_START_STAGGER_S,
        _build_freerouting_cmd,
        _describe_exit,
        _kicad_rules_hint,
        _kicad_rules_report,
        _reconcile_ses_net_names,
        _rules_log_line,
        _score_ses,
        _strip_ses_placement,
        _trim_shared_freerouting_log,
    )

    t_start = time.time()
    stage = cfg["stageDir"]
    stem = cfg["stem"]
    staged = cfg["staged"]
    dsn_path = os.path.join(stage, stem + ".dsn")
    ses_path = os.path.join(stage, stem + ".ses")
    result: Dict[str, Any] = {
        "success": True,
        "pipeline": "orchestrated",
        "boardPath": cfg["boardPath"],
        "baselineSource": cfg["baselineSource"],
        "options": cfg["options"],
    }
    warnings: List[str] = list(cfg.get("warnings") or [])
    region = cfg.get("region")
    region_file = _write_json(os.path.join(stage, "region.json"), region) if region else None
    nets = cfg.get("nets")

    # 0. rip-up (#59) on a copy: Freerouting never rips wiring it did not create ----------
    import_base = staged
    corridors_file = None
    region_before: Optional[Dict[str, Any]] = None
    if cfg.get("ripUpNets") or cfg.get("ripUpRegion"):
        ctx.progress(0.01, "ripping up the copper to re-plan (on a copy)")
        rip_dir = os.path.join(stage, "ripped")
        _copy_project_files(stage, stem, rip_dir)
        ripped = os.path.join(rip_dir, stem + ".kicad_pcb")
        spec = {
            "nets": cfg.get("ripUpNets") or [],
            "region": cfg.get("ripUpRegion"),
            "keepPlaneFanout": cfg.get("keepPlaneFanout", True),
            "suspendCorridors": True,
        }
        rip = run_worker(
            ctx,
            [
                "ripup",
                "--board",
                staged,
                "--out",
                ripped,
                "--spec",
                _write_json(os.path.join(stage, "ripup.json"), spec),
            ],
            timeout=600,
        )
        if not rip.get("ok"):
            return _fail(
                "ripUpNets / ripUpRegion failed (the board was not changed)",
                errorDetails=rip.get("error"),
                logTail=_tail(ctx),
            )
        import_base = ripped
        ripped_nets = list(rip.get("rippedNets") or [])
        if nets is not None:
            nets = sorted(set(nets) | set(ripped_nets))
        corridors = rip.get("corridors") or {}
        if corridors.get("removed"):
            corridors_file = _write_json(os.path.join(stage, "corridors.json"), corridors)
        result["ripUp"] = {
            "removed": rip.get("removed"),
            "keptPlaneFanout": rip.get("keptPlaneFanout"),
            "keptLocked": rip.get("keptLocked"),
            "corridorsSuspended": len(corridors.get("removed") or []),
            "rippedNetsRouted": len(ripped_nets),
        }
        if corridors.get("error"):
            warnings.append(f"power corridors not suspended: {corridors['error']}")
        if region and rip.get("regionCopper") is not None:
            region_before = rip["regionCopper"]
        ctx.check_cancelled()

    # 1. export ------------------------------------------------------------
    ctx.progress(0.02, "exporting DSN from the staged board copy")
    export_args = ["export", "--board", import_base, "--dsn", dsn_path]
    if region_file and region_before is None:
        export_args += ["--region", region_file]
    info = run_worker(ctx, export_args, timeout=600)
    if info.get("environmentError"):
        # The export step first imports what the SES import needs (MCP_ISSUES #68).
        return _fail(
            "The autoroute worker process cannot import the server's packages, so the SES "
            "import would fail after routing; Freerouting was not started",
            errorDetails=info.get("error"),
            logTail=_tail(ctx),
        )
    if not info.get("ok"):
        return _fail("DSN export failed", errorDetails=info.get("error"), logTail=_tail(ctx))
    if info.get("warning"):
        warnings.append(info["warning"])
    if region_before is None:
        region_before = info.get("regionCopper")
    routing = info.get("routing") or {}
    if routing.get("error"):
        warnings.append(
            f"board routing info unavailable ({routing['error']}): quality rewrites "
            "that need it were skipped"
        )
    index = aq.outline_index(routing)
    ctx.check_cancelled()

    # 2. rewrite -----------------------------------------------------------
    with open(dsn_path, "r", encoding="utf-8") as fh:
        dsn = fh.read()
    dsn_report: Dict[str, Any] = {"exportedFrom": "disk copy of the in-memory board"}
    dsn = grow_edge_keepouts(dsn, float(info.get("copperEdgeClearanceMm") or 0))
    dsn, dsn_report["ruleAreas"] = strip_rule_area_keepouts(
        dsn, info.get("ruleAreas") or [], cfg["stripRuleAreas"]
    )
    if cfg["lockExisting"]:
        dsn, dsn_report["lockedWiring"] = lock_existing_wiring(dsn)
    if region and cfg.get("lockOutside", True) and not cfg["lockExisting"]:
        dsn, dsn_report["lockedWiringOutsideRegion"] = lock_wiring_outside(dsn, region)
    if nets:
        dsn, dsn_report["netFilter"] = restrict_to_nets(dsn, nets)
        dsn_report["netFilter"]["note"] = (
            "Pads of the other nets are exported without a net, so Freerouting reports "
            "their contacts with (fixed) copper as pre-existing 'unfixable' violations; "
            "that is expected and does not affect the routed nets."
        )
        if dsn_report["netFilter"]["unknownNets"]:
            warnings.append(
                "nets not found in the DSN (no pads?): "
                + ", ".join(dsn_report["netFilter"]["unknownNets"][:20])
            )
        routed_nets = set(dsn_report["netFilter"]["routedNets"])
    else:
        routed_nets = set(info.get("nets") or [])
    kicad_rule_files, fr_dru_text, neck_rules = _freerouting_rule_files(
        stage, stem, bool(cfg.get("kicadRules", True))
    )
    if neck_rules:
        dsn_report["neckDownRulesNotPassed"] = neck_rules
    dsn, quality, fixups = aq.prepare_dsn(
        dsn,
        routing,
        via_at_smd_allowed=bool(cfg.get("viaAtSmd")),
        dru_text=fr_dru_text,
        region=region,
        routed_nets=routed_nets if nets else None,
    )
    dsn_report["quality"] = quality
    hard_regions, soft_regions = [], []
    copper_layers = cfg.get("copperLayers") or []
    for idx, forbid in enumerate(cfg.get("forbid") or []):
        layers = forbid.get("layers") or copper_layers
        reg = {"index": idx, "polygon": forbid["polygon"], "layers": layers, "nets": forbid["nets"]}
        if routed_nets and routed_nets <= set(forbid["nets"]):
            hard_regions.append(reg)
        else:
            soft_regions.append(reg)
    if region and cfg.get("boardBoxMm"):
        strips = region_outside_strips(region, cfg["boardBoxMm"])
        for poly in strips:
            hard_regions.append(
                {"index": "region", "polygon": poly, "layers": copper_layers, "nets": []}
            )
        dsn_report["regionKeepouts"] = len(strips)
    if hard_regions:
        dsn, dsn_report["forbidKeepoutsAdded"] = add_region_keepouts(dsn, hard_regions)
    # 2.2: tracks off the plane layers unless the caller named the signal layers
    signal_layers = list(cfg.get("signalLayers") or [])
    coverage = routing.get("coverage") or {}
    layers_report: Dict[str, Any] = {}
    if not signal_layers and cfg.get("autoSignalLayers", True):
        auto, off = aq.auto_signal_layers(routing.get("copperLayers") or copper_layers, coverage)
        if off:
            signal_layers = auto
            layers_report = {
                "signalLayers": auto,
                "leftOff": off,
                "reason": f"inner layers whose pours cover >= {int(aq.PLANE_COVERAGE * 100)} % "
                "of the board (autoSignalLayers: false keeps every layer)",
                "pourCoverage": {k: coverage[k] for k in off if k in coverage},
            }
    elif signal_layers:
        layers_report = {"signalLayers": signal_layers}
    rules_path = None
    if signal_layers or cfg.get("layerTraceCosts"):
        from commands.freerouting import _signal_layer_rules

        rules_text, restricted = _signal_layer_rules(
            dsn, signal_layers, cfg.get("layerTraceCosts") or {}, design_name=stem
        )
        if rules_text:
            rules_path = os.path.join(stage, stem + ".rules")
            with open(rules_path, "w", encoding="utf-8", newline="") as fh:
                fh.write(rules_text)
            dsn_report["restrictedLayers"] = restricted
            layers_report["leftOff"] = restricted
    if layers_report:
        result["layers"] = layers_report
    with open(dsn_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(dsn)
    result["dsn"] = dsn_report
    ctx.check_cancelled()

    # 3. baseline evaluation (the board as it was, before any rip-up) ------------
    kicad_cli = cfg.get("kicadCli")
    before = after = None
    if cfg["evaluate"]:
        if kicad_cli:
            ctx.progress(0.06, "baseline DRC (kicad-cli, zones refilled)")
            before = grade_summary(run_drc_json(ctx, kicad_cli, staged), index, region)
        if before is None:
            r = run_worker(ctx, ["unconnected", "--board", staged], timeout=600)
            if r.get("ok"):
                before = {"unconnected": r["unconnected"], "violations": [], "errors": None}
                warnings.append("kicad-cli DRC unavailable: violations were not evaluated")
    ctx.check_cancelled()

    # 4. Freerouting: N real runs, each graded on its own board copy ---------------
    kicad_rules: Optional[Dict[str, Any]] = None
    attempts = cfg["attempts"]
    schedule = cfg["passSchedule"]
    threads = cfg.get("threadsPerAttempt")
    attempt_results: List[Dict[str, Any]] = []
    stop_reason = None
    keep_best_on_cancel = False
    parallel = max(1, min(int(cfg.get("parallelAttempts") or 1), attempts))
    group = AttemptProgressGroup(ctx, attempts) if parallel > 1 else None
    import_nets_base = set(routed_nets)

    def _attempt_ses(idx: int) -> str:
        if attempts == 1:
            return ses_path
        return os.path.join(stage, f"{stem}.attempt{idx + 1}.ses")

    def _grade(idx: int, ses_text: str, with_drc: bool) -> Dict[str, Any]:
        """Import one attempt's SES into its own board copy, refill, DRC and audit it."""
        out: Dict[str, Any] = {}
        text = _strip_ses_placement(ses_text)
        text, remapped = _reconcile_ses_net_names(text, info.get("nets") or [])
        text, fix_rep = aq.fix_ses(text, fixups)
        import_nets = set(import_nets_base)
        rejected = []
        if soft_regions:
            copper = ses_new_copper(text)
            for reg in soft_regions:
                layers = set(reg["layers"]) if reg.get("layers") else None
                for net in reg["nets"]:
                    if net in import_nets and _copper_enters(
                        copper.get(net, []), reg["polygon"], layers
                    ):
                        import_nets.discard(net)
                        rejected.append({"net": net, "region": reg["index"]})
        text, _dropped = filter_ses_nets(text, import_nets)
        a_dir = os.path.join(stage, f"routed{idx + 1}" if attempts > 1 else "routed")
        _copy_project_files(stage, stem, a_dir)
        import_ses = os.path.join(a_dir, stem + ".import.ses")
        with open(import_ses, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        nets_file = _write_json(os.path.join(a_dir, "import_nets.json"), sorted(import_nets))
        routed = os.path.join(a_dir, stem + ".kicad_pcb")
        args = ["import", "--board", import_base, "--ses", import_ses, "--out", routed]
        args += ["--import-nets", nets_file]
        if cfg["lockExisting"]:
            args.append("--lock-all-existing")
        if cfg["lockRouted"]:
            args.append("--lock-routed")
        if corridors_file:
            args += ["--corridors", corridors_file]
        imp = run_worker(ctx, args, timeout=900)
        if not imp.get("ok"):
            return {"error": "SES import into the board copy failed: " + str(imp.get("error"))}
        out["routed"] = routed
        out["import"] = {
            k: v for k, v in imp.items() if k != "ok" and not k.startswith("unconnected")
        }
        if remapped:
            out["import"]["netsRemapped"] = sorted(set(remapped))
        if fix_rep:
            out["import"].update(fix_rep)
        if rejected:
            out["rejected"] = rejected
        summary = None
        if with_drc and kicad_cli:
            data = run_drc_json(ctx, kicad_cli, routed)
            summary = grade_summary(data, index, region)
            out["drcReport"] = routed + ".drc.json"
        if summary is None and with_drc:
            summary = {
                "unconnected": imp.get("unconnectedAfterRefill"),
                "realOpens": imp.get("unconnectedAfterRefill"),
                "violations": [],
                "errors": None,
            }
        out["summary"] = summary
        aud_args = ["audit", "--board", routed]
        if region_file:
            aud_args += ["--region", region_file]
        aud = run_worker(ctx, aud_args, timeout=600)
        out["audit"] = aud.get("audit") if aud.get("ok") else {"error": aud.get("error")}
        if aud.get("regionCopper") is not None:
            out["regionCopper"] = aud["regionCopper"]
        audit = out["audit"] or {}
        out["grade"] = {
            "realOpens": (summary or {}).get("realOpens"),
            "unconnected": (summary or {}).get("unconnected"),
            "crossesBoards": (summary or {}).get("crossesBoards"),
            "drcErrors": (summary or {}).get("errors"),
            "underWidthMm": (audit.get("underWidth") or {}).get("mm"),
            "viaInPad": (audit.get("viaInPad") or {}).get("count"),
            "vias": audit.get("vias"),
            "trackMm": audit.get("trackMm"),
        }
        if region and summary is not None:
            out["grade"]["regionOpens"] = summary.get("regionOpens")
        return out

    def _run_attempt(idx: int) -> Dict[str, Any]:
        if ctx.cancelled:
            return {"idx": idx, "skipped": True}
        if group is not None and idx < parallel:
            # Each Freerouting start rewrites its user settings file.
            time.sleep(idx * PARALLEL_START_STAGGER_S)
        mp = cfg["maxPasses"] if attempts == 1 else schedule[idx % len(schedule)]
        a_ses = _attempt_ses(idx)
        try:
            os.remove(a_ses)
        except FileNotFoundError:
            pass
        stop_file = os.path.join(stage, f"STOP-{idx + 1}")
        result_json = os.path.splitext(a_ses)[0] + ".result.json"
        user_data = os.path.join(stage, f"fr-userdata-{idx + 1}")
        cmd = _build_freerouting_cmd(
            cfg["jar"],
            dsn_path,
            a_ses,
            mp,
            cfg["useDocker"],
            single_thread=bool(cfg.get("singleThread")),
            rules_path=rules_path,
            design_files=kicad_rule_files,
            job_timeout=cfg.get("jobTimeout"),
            router_args=cfg.get("routerArgs"),
            stop_file=stop_file,
            result_json=result_json,
            user_data_dir=user_data,
            threads=threads,
        )
        fast = "-Dfreerouting.stop_file=" in " ".join(cmd)
        tracker = FreeroutingProgress(ctx, mp, idx + 1, attempts, group=group)
        rule_lines: List[str] = []

        def _on_line(line: str) -> None:
            tracker.feed(line)
            if kicad_rule_files and ("kicad_" in line or "KiCad" in line):
                rule_lines.append(line)

        ctx.log(
            f"--- Freerouting attempt {idx + 1}/{attempts} (max passes {mp}"
            + (f", {threads} threads" if threads else "")
            + ") ---"
        )
        env = dict(os.environ)
        env["FREEROUTING__USER_DATA_PATH"] = user_data
        res = run_process(
            ctx,
            cmd,
            cwd=stage,
            env=env,
            timeout=cfg["timeout"],
            stall_timeout=cfg.get("stallTimeout"),
            on_line=_on_line,
            log_prefix=f"[{idx + 1}] " if group is not None else "",
            stop_file=stop_file if fast else None,
        )
        out = {
            "idx": idx,
            "mp": mp,
            "ses": a_ses,
            "res": res,
            "tracker": tracker,
            "rule_lines": rule_lines,
            "resultJson": result_json,
        }
        usable = os.path.isfile(a_ses) and (
            res.get("stoppedGracefully") or (res["reason"] == "exited" and res["returncode"] == 0)
        )
        if usable and cfg["evaluate"] and not ctx.cancelled:
            if group is not None:
                group.update(idx + 1, 0.95, f"grading attempt {idx + 1}/{attempts}")
            with open(a_ses, "r", encoding="utf-8", errors="replace") as fh:
                out["graded"] = _grade(idx, fh.read(), True)
            g = (out["graded"] or {}).get("grade") or {}
            ctx.progress(
                None,
                f"attempt {idx + 1}/{attempts} graded: real opens {g.get('realOpens')}, "
                f"DRC errors {g.get('drcErrors')}, under-width {g.get('underWidthMm')} mm",
            )
            ctx.log(f"attempt {idx + 1} grade: {json.dumps(g)}")
        if group is not None:
            group.update(idx + 1, 1.0, f"Freerouting attempt {idx + 1}/{attempts} finished")
        return out

    if parallel > 1:
        ctx.log(
            f"Running {attempts} Freerouting attempts, {parallel} at a time"
            + (f", {threads} threads each" if threads else "")
        )
    executor = ThreadPoolExecutor(max_workers=parallel) if parallel > 1 else None
    outcomes = (
        executor.map(_run_attempt, range(attempts))
        if executor is not None
        else (_run_attempt(i) for i in range(attempts))
    )
    candidates: List[Dict[str, Any]] = []
    try:
        for out in outcomes:
            if out.get("skipped"):
                attempt_results.append(
                    {"attempt": out["idx"] + 1, "ok": False, "error": "not started (cancelled)"}
                )
                continue
            idx, mp, res, tracker = out["idx"], out["mp"], out["res"], out["tracker"]
            rule_text = "\n".join(out["rule_lines"])
            if kicad_rule_files and kicad_rules is None and res["reason"] != "cancelled":
                kicad_rules = _kicad_rules_report(rule_text, kicad_rule_files)
            entry: Dict[str, Any] = {
                "attempt": idx + 1,
                "max_passes": mp,
                "threads": threads,
                "elapsed_seconds": res["elapsed"],
                "stopReason": res["reason"],
                **tracker.summary(),
            }
            entry["boundedBy"] = (
                "time"
                if res["reason"] in ("timeout", "stalled")
                or res.get("stoppedGracefully")
                or any(_TIME_MARK in line for line in res.get("tail") or [])
                else "passes"
            )
            stopped_with_result = res.get("stoppedGracefully") and os.path.isfile(out["ses"])
            if stopped_with_result:
                # Stopped on request (cancel, timeout, stall) and still wrote the best board it
                # had: keep it like a finished run.
                entry["stoppedEarly"] = res["reason"]
                if res["reason"] == "cancelled":
                    stop_reason = "cancelled"
                    keep_best_on_cancel = True
            elif res["reason"] == "cancelled":
                entry["ok"] = False
                attempt_results.append(entry)
                stop_reason = "cancelled"
                continue
            if not stopped_with_result and (
                res["reason"] in ("timeout", "stalled") or res["returncode"] != 0
            ):
                entry["ok"] = False
                if res["reason"] == "stalled":
                    entry["error"] = (
                        f"no progress for {cfg.get('stallTimeout')} s (no better pass score, "
                        "no fewer unrouted, no new stage); Freerouting was stopped and wrote "
                        "no SES"
                    )
                elif res["reason"] == "timeout":
                    entry["error"] = f"attempt timed out after {cfg['timeout']} s"
                else:
                    entry["error"] = (
                        f"exit code {res['returncode']}{_describe_exit(res['returncode'])}"
                    )
                if kicad_rule_files:
                    entry["rules_log"] = _rules_log_line(rule_text, kicad_rule_files)
                attempt_results.append(entry)
                stop_reason = res["reason"]
                continue
            if not os.path.isfile(out["ses"]):
                entry.update(ok=False, error="no SES produced")
                attempt_results.append(entry)
                continue
            with open(out["ses"], "r", encoding="utf-8", errors="replace") as fh:
                ses_text = fh.read()
            score = _score_ses(ses_text, cfg.get("targetNets") or [])
            entry.update(ok=True, **score)
            graded = out.get("graded")
            if graded:
                if graded.get("error"):
                    entry["gradeError"] = graded["error"]
                entry["grade"] = graded.get("grade")
            attempt_results.append(entry)
            candidates.append(
                {
                    "entry": entry,
                    "ses": ses_text,
                    "tail": list(res["tail"]),
                    "resultJson": out.get("resultJson"),
                    "graded": graded,
                }
            )
    finally:
        if executor is not None:
            executor.shutdown(wait=True)
    attempt_results.sort(key=lambda e: e["attempt"])
    _trim_shared_freerouting_log()
    result["freerouting"] = {
        "mode": "docker" if cfg["useDocker"] else "direct",
        "attempts": attempt_results,
        "stopReason": stop_reason,
    }
    # None when the board has no .kicad_dru / .kicad_pro or kicadRules is false.
    result["kicad_rules"] = kicad_rules
    if not candidates:
        result.update(
            success=False,
            message="Freerouting produced no usable result",
            errorDetails=(attempt_results[-1].get("error") if attempt_results else "no attempts"),
            logTail=_tail(ctx),
            elapsedSeconds=round(time.time() - t_start, 1),
            attempts=_attempt_rows(attempt_results, None),
        )
        if before:
            result["kicad"] = {"before": _brief(before)}
        if kicad_rule_files and stop_reason != "cancelled":
            result["hint"] = _kicad_rules_hint(kicad_rule_files)
        result["warnings"] = warnings
        return result
    if keep_best_on_cancel:
        ctx.resume_after_cancel()
        warnings.append(
            "Cancelled: Freerouting stopped early and its best result so far is evaluated and "
            "can be applied with job_apply"
        )

    def check_cancelled() -> None:
        # After a cancel that kept a result, finish evaluating it instead of aborting.
        if not keep_best_on_cancel:
            ctx.check_cancelled()

    # 5. pick the best: real opens, DRC errors, under-width mm (2.5) ---------------
    best = min(candidates, key=lambda c: aq.attempt_rank(c["entry"]))
    best_idx = best["entry"]["attempt"] - 1
    graded = best.get("graded")
    if not graded or graded.get("error") or not graded.get("routed"):
        ctx.progress(0.9, "importing the best SES into a board copy")
        graded = _grade(best_idx, best["ses"], bool(cfg["evaluate"]))
        if graded.get("error"):
            result.update(
                success=False,
                message="SES import into the board copy failed (the board was not changed)",
                errorDetails=graded["error"],
                logTail=_tail(ctx),
                attempts=_attempt_rows(attempt_results, best_idx + 1),
            )
            result["warnings"] = warnings
            return result
        best["entry"]["grade"] = graded.get("grade")
    if attempts > 1:
        # The canonical SES (kept with keepArtifacts) is the winning attempt's.
        with open(ses_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(best["ses"])
    result["freerouting"]["bestAttempt"] = best_idx + 1
    for e in attempt_results:
        if e.get("ok"):
            e["rank"] = 1 + sorted((c["entry"] for c in candidates), key=aq.attempt_rank).index(e)
    ok_rows = [e for e in attempt_results if e.get("ok")]
    if (
        attempts > 1
        and len({e.get("max_passes") for e in attempt_results}) == 1
        and ok_rows
        and all(e.get("boundedBy") == "passes" for e in ok_rows)
        and any((e.get("unroutedReportedByFreerouting") or 0) > 0 for e in ok_rows)
    ):
        warnings.append(
            "Every attempt stopped at the same pass limit before its time budget: such runs "
            "can come out nearly identical (Freerouting's passes are deterministic; runs differ "
            "through time limits). Leave passes out or raise them so the time budget ends the runs."
        )
    from commands.freerouting import freerouting_violation_summary

    if best.get("resultJson"):
        violations = freerouting_violation_summary(best["resultJson"])
        if violations:
            result["freerouting"]["violations"] = violations
    check_cancelled()
    routed = graded["routed"]
    after = graded.get("summary")
    result["import"] = graded.get("import")
    if graded.get("rejected"):
        result["forbiddenRegionRejected"] = graded["rejected"]
        warnings.append(
            f"{len(graded['rejected'])} net(s) routed through a forbidden region were not "
            "imported (their connections stay unrouted); route them in a separate run with only "
            "the forbidden nets, which turns the region into a hard keepout"
        )
    audit = graded.get("audit") or {}

    # 6. optional post-import steps, each on a copy and kept only if better ---------
    post: Dict[str, Any] = {}
    for step in cfg.get("postImport") or []:
        if step == "viaInPadNudge":
            routed, after, audit, post[step] = _post_step_nudge(
                ctx, cfg, stage, routed, after, audit, index, region, region_file
            )
        check_cancelled()
    if cfg.get("repairDrc"):
        routed, after, audit, post["repairDrc"] = _post_step_repair(
            ctx, cfg, stage, routed, after, audit, index, region, region_file, graded
        )
        check_cancelled()
    if post:
        result["postImport"] = post

    # 7. report -------------------------------------------------------------------------
    if before or after:
        result["kicad"] = {
            "before": _brief(before) if before else None,
            "after": _brief(after) if after else None,
            "note": (
                "Counts are KiCad's (zones refilled): plane connections that a zone "
                "satisfies are not unrouted, unlike Freerouting's own count. realOpens leaves "
                "out the cable gaps between the boards of a panel (crossesBoards)."
            ),
        }
    if before and after:
        result["drcDelta"] = drc_delta(before, after)
    result["audit"] = _compact_audit(audit, after)
    layer_warnings = aq.pour_track_warnings(
        coverage, audit.get("trackPerLayer") or {}, routing.get("copperLayers") or copper_layers
    )
    warnings.extend(layer_warnings)
    if region:
        result["region"] = _region_report(
            region_before, graded.get("regionCopper"), before, after, result.get("ripUp")
        )

    # 8. decide ---------------------------------------------------------------------
    do_import, why = import_decision(cfg["importMode"], before, after)
    if region and before and after and do_import:
        rb, ra = before.get("regionOpens"), after.get("regionOpens")
        if isinstance(rb, int) and isinstance(ra, int) and ra > rb:
            if cfg["importMode"] == "if_better":
                do_import, why = False, (
                    f"opens inside the region rose {rb} -> {ra} (region mode refuses a result "
                    "that leaves the region worse)"
                )
            else:
                warnings.append(f"opens inside the region rose {rb} -> {ra}")
    result["decision"] = {"import": do_import, "mode": cfg["importMode"], "reason": why}
    result["routedCopy"] = routed
    if cfg.get("keepAttemptBoards"):
        result["attemptBoards"] = attempt_boards(
            candidates, best, routed, int(cfg["keepAttemptBoards"])
        )
    result["attempts"] = _attempt_rows(attempt_results, best_idx + 1)
    result["logTail"] = best["tail"][-25:]
    result["elapsedSeconds"] = round(time.time() - t_start, 1)
    if warnings:
        result["warnings"] = warnings
    if cfg.get("notes"):
        result["notes"] = list(cfg["notes"])
    if cfg.get("keepArtifacts"):
        kept = {}
        for src in (dsn_path, ses_path):
            if os.path.isfile(src):
                dest = os.path.join(os.path.dirname(cfg["boardPath"]), os.path.basename(src))
                shutil.copy2(src, dest)
                kept[os.path.basename(src)] = dest
        result["artifacts"] = kept
    result["message"] = f"Routing finished in {result['elapsedSeconds']} s; " + (
        "ready to apply" if do_import else "result NOT applied: " + why
    )
    ctx.progress(1.0, result["message"])
    return result


def attempt_boards(
    candidates: List[Dict[str, Any]], best: Dict[str, Any], best_board: str, keep: int
) -> List[Dict[str, Any]]:
    """``keepAttemptBoards``: the routed board copies of the ``keep`` best attempts, best first
    (``{attempt, rank, board, grade}``), for a caller that finishes several global routes
    (``route_board`` finishTopK). The winner's board is the one the decision is about (after
    postImport / repairDrc); the others are their graded imports. The files live in the job's
    stage folder until the job is applied or pruned: copy them out."""
    from commands.autoroute_quality import attempt_rank

    out: List[Dict[str, Any]] = []
    ranked = sorted(candidates, key=lambda c: attempt_rank(c["entry"]))
    for rank, cand in enumerate(ranked, 1):
        if len(out) >= max(0, keep):
            break
        graded = cand.get("graded") or {}
        board = best_board if cand is best else graded.get("routed")
        if cand is not best and graded.get("error"):
            continue
        if not board or not os.path.isfile(board):
            continue
        out.append(
            {
                "attempt": cand["entry"].get("attempt"),
                "rank": rank,
                "board": board,
                "grade": cand["entry"].get("grade"),
            }
        )
    return out


#: Freerouting logs this when a stage ended because the job's time was up.
_TIME_MARK = "completed with timeout"


def _attempt_rows(rows: List[Dict[str, Any]], best: Optional[int]) -> List[Dict[str, Any]]:
    """One compact row per attempt (2.5): its score and whether it won. Never empty."""
    out = []
    for e in rows:
        g = e.get("grade") or {}
        row: Dict[str, Any] = {"attempt": e.get("attempt"), "ok": bool(e.get("ok"))}
        if e.get("ok"):
            row.update(
                realOpens=g.get("realOpens"),
                drcErrors=g.get("drcErrors"),
                underWidthMm=g.get("underWidthMm"),
                viaInPad=g.get("viaInPad"),
                unroutedByFreerouting=e.get("unroutedReportedByFreerouting"),
                seconds=e.get("elapsed_seconds"),
                boundedBy=e.get("boundedBy"),
            )
            if g.get("regionOpens") is not None:
                row["regionOpens"] = g["regionOpens"]
        else:
            row["error"] = e.get("error")
        if best is not None and e.get("attempt") == best:
            row["best"] = True
        out.append(row)
    return out


def _compact_audit(audit: Dict[str, Any], after: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The compact post-route audit of every autoroute reply (spec 2.8)."""
    out: Dict[str, Any] = {}
    if audit.get("error"):
        out["error"] = audit["error"]
    for key in ("underWidth", "viaInPad", "trackPerLayer", "trackMm", "vias"):
        if key in audit:
            out[key] = audit[key]
    if after:
        out["realOpens"] = after.get("realOpens")
        out["crossesBoards"] = after.get("crossesBoards")
        out["unconnected"] = after.get("unconnected")
    return out


def _region_report(
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
    drc_before: Optional[Dict[str, Any]],
    drc_after: Optional[Dict[str, Any]],
    rip: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """What region mode removed versus what it re-routed (#58): copper inside the region per
    net before and after, the nets that lost or gained copper there, opens inside it."""
    b, a = before or {}, after or {}
    out: Dict[str, Any] = {
        "copperBefore": {
            "mm": round(sum(v["mm"] for v in b.values()), 1),
            "vias": sum(v["vias"] for v in b.values()),
        },
        "copperAfter": {
            "mm": round(sum(v["mm"] for v in a.values()), 1),
            "vias": sum(v["vias"] for v in a.values()),
        },
    }
    lost, gained = {}, {}
    for net in set(b) | set(a):
        d = (a.get(net) or {}).get("mm", 0.0) - (b.get(net) or {}).get("mm", 0.0)
        if d < -0.5:
            lost[net] = round(-d, 1)
        elif d > 0.5:
            gained[net] = round(d, 1)
    out["netsWithLessCopper"] = dict(sorted(lost.items(), key=lambda kv: -kv[1])[:10])
    out["netsWithLessCopperCount"] = len(lost)
    out["netsRerouted"] = dict(sorted(gained.items(), key=lambda kv: -kv[1])[:10])
    out["netsReroutedCount"] = len(gained)
    if rip:
        out["ripped"] = rip.get("removed")
    if drc_before is not None:
        out["opensBefore"] = drc_before.get("regionOpens")
    if drc_after is not None:
        out["opensAfter"] = drc_after.get("regionOpens")
    return out


def _evaluate_copy(
    ctx: JobContext,
    cfg: Dict[str, Any],
    board_file: str,
    index: Any,
    region: Any,
    region_file: Optional[str],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """(DRC summary, audit) of a board copy."""
    summary = None
    if cfg.get("kicadCli"):
        summary = grade_summary(run_drc_json(ctx, cfg["kicadCli"], board_file), index, region)
    args = ["audit", "--board", board_file]
    if region_file:
        args += ["--region", region_file]
    aud = run_worker(ctx, args, timeout=600)
    return summary, (aud.get("audit") if aud.get("ok") else {"error": aud.get("error")}) or {}


def _pool_run(
    ctx: JobContext,
    stage: str,
    label: str,
    board_file: str,
    *,
    commands: Optional[List[Dict[str, Any]]] = None,
    program: Optional[str] = None,
    timeout: float = 1800,
) -> Tuple[Any, Optional[str]]:
    """Run ``commands`` / a Code Mode ``program`` on a copy of ``board_file`` in a fresh worker
    process (``utils.worker_pool``). Returns (PoolResult or None, error)."""
    from utils.worker_pool import POOL_CHILD_ENV, PoolJob, WorkerPool

    if os.environ.get(POOL_CHILD_ENV):
        return None, "skipped: autoroute runs inside a pool worker, which cannot start another"
    from commands.autoroute_quality import thread_budget

    root = os.path.join(stage, "pool")
    os.makedirs(root, exist_ok=True)
    pool = WorkerPool(
        size=1,
        threads_per_worker=thread_budget(),
        work_root=root,
        keep_outputs=True,
        cancel_check=lambda: ctx.cancelled,
    )
    try:
        job = PoolJob(
            label=label,
            board_path=board_file,
            commands=list(commands or []),
            program=program,
            timeout=timeout,
            copy_schematics=False,
        )
        res = pool.submit(job).result()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        pool.shutdown(wait=True)
    if not res.success or not res.output_board or not os.path.isfile(res.output_board):
        return res, f"{res.state}: {res.error or 'no output board'}"
    # the copy needs the project files for the DRC of the evaluation
    out_dir = os.path.dirname(res.output_board)
    stem = os.path.splitext(os.path.basename(res.output_board))[0]
    src_dir = os.path.dirname(board_file)
    for ext in (".kicad_pro", ".kicad_dru"):
        src = os.path.join(src_dir, stem + ext)
        if os.path.isfile(src) and not os.path.isfile(os.path.join(out_dir, stem + ext)):
            shutil.copyfile(src, os.path.join(out_dir, stem + ext))
    return res, None


def _keep_step(
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
    secondary: Optional[str],
    audit_before: Dict[str, Any],
    audit_after: Dict[str, Any],
) -> Dict[str, Any]:
    """Keep rule for a post-import step (spec 1, quality kind): real opens and DRC errors must
    not rise, and the step must improve something (fewer opens or errors, or ``secondary``)."""
    from utils.keep_rule import verdict

    def metrics(s: Optional[Dict[str, Any]], a: Dict[str, Any]) -> Dict[str, Any]:
        s = s or {}
        return {
            "realOpens": s.get("realOpens"),
            "drcErrorCount": s.get("errors"),
            "viaInPad": (a.get("viaInPad") or {}).get("count"),
            "underWidthMm": (a.get("underWidth") or {}).get("mm"),
        }

    mb, ma = metrics(before, audit_before), metrics(after, audit_after)
    if secondary:
        return verdict(ma, mb, "quality", secondary)

    def improved(x: Dict[str, Any], y: Dict[str, Any]) -> bool:
        return (x["realOpens"] or 0) < (y["realOpens"] or 0) or (x["drcErrorCount"] or 0) < (
            y["drcErrorCount"] or 0
        )

    v = verdict(ma, mb, "quality", improved)
    v["reason"] = (
        ("kept: " if v["kept"] else "reverted: ")
        + f"real opens {mb['realOpens']} -> {ma['realOpens']}, "
        + f"DRC errors {mb['drcErrorCount']} -> {ma['drcErrorCount']}"
    )
    return v


def _post_step_nudge(ctx, cfg, stage, routed, after, audit, index, region, region_file):
    """postImport viaInPadNudge: ``fix_via_in_pad {mode: 'nudge'}`` on a copy (spec 3.2)."""
    if not _schema_has("fix_via_in_pad", "mode"):
        return (
            routed,
            after,
            audit,
            {
                "applied": False,
                "skipped": "fix_via_in_pad has no 'nudge' mode in this build; run it after the "
                "import instead",
            },
        )
    if not (audit.get("viaInPad") or {}).get("count"):
        return routed, after, audit, {"applied": False, "skipped": "no vias in SMD pads"}
    ctx.progress(0.93, "postImport: nudging vias out of SMD pads (on a copy)")
    res, err = _pool_run(
        ctx,
        stage,
        "viaInPadNudge",
        routed,
        commands=[{"command": "fix_via_in_pad", "params": {"mode": "nudge", "limit": 0}}],
        timeout=float(cfg.get("postImportSeconds") or 900),
    )
    reply = (res.replies[0] if res is not None and res.replies else {}) or {}
    reply = reply.get("reply", reply) if isinstance(reply, dict) else {}
    if err or reply.get("success") is False:
        return (
            routed,
            after,
            audit,
            {
                "applied": False,
                "skipped": err or f"fix_via_in_pad refused: {reply.get('message')}",
            },
        )
    s2, a2 = _evaluate_copy(ctx, cfg, res.output_board, index, region, region_file)
    v = _keep_step(after, s2, "viaInPad", audit, a2)
    info = {
        "applied": bool(v["kept"]),
        "reason": v["reason"],
        "viaInPad": [
            (audit.get("viaInPad") or {}).get("count"),
            (a2.get("viaInPad") or {}).get("count"),
        ],
    }
    if v["kept"]:
        return res.output_board, s2, a2, info
    return routed, after, audit, info


def _post_step_repair(ctx, cfg, stage, routed, after, audit, index, region, region_file, graded):
    """repairDrc (2.9): rip the DRC-flagged copper and re-route it with ``route_nets``, on a
    copy, kept only when real opens and DRC errors do not rise and one of them falls.
    ``repair_slivers`` runs first when this build has it."""
    errors = (after or {}).get("errors")
    if not errors:
        return routed, after, audit, {"applied": False, "skipped": "no DRC errors to repair"}
    slivers = _schema_has("repair_slivers")
    secs = int(cfg.get("repairSeconds") or 300)
    report_arg = "" if slivers else f", drcReport={graded.get('drcReport')!r}"
    program = (
        "steps = {}\n"
        + (
            "if 'repair_slivers' in kicad.commands():\n"
            "    s = kicad.call('repair_slivers', {}, check=False)\n"
            "    steps['repairSlivers'] = {k: s.get(k) for k in ('success', 'message')}\n"
            if slivers
            else ""
        )
        + f"u = kicad.call('unroute', dict(fromDrc=True, limit=100000{report_arg}), check=False)\n"
        "steps['unroute'] = {'removed': (u.get('removed') or {}).get('count'), "
        "'message': u.get('message')}\n"
        "nets = sorted({i.get('net') for i in (u.get('items') or []) if i.get('net')})\n"
        "if nets:\n"
        f"    r = kicad.call('route_nets', dict(nets=nets, maxSeconds={secs}), check=False)\n"
        "    steps['routeNets'] = {k: r.get(k) for k in ('success', 'message')}\n"
        "result = {'nets': nets, 'steps': steps}\n"
    )
    ctx.progress(0.94, "repairDrc: ripping the DRC-flagged copper and re-routing it (on a copy)")
    res, err = _pool_run(ctx, stage, "repairDrc", routed, program=program, timeout=secs + 900)
    if err:
        return routed, after, audit, {"applied": False, "skipped": err}
    s2, a2 = _evaluate_copy(ctx, cfg, res.output_board, index, region, region_file)
    v = _keep_step(after, s2, None, audit, a2)
    info: Dict[str, Any] = {
        "applied": bool(v["kept"]),
        "reason": v["reason"],
        "drcErrors": [errors, (s2 or {}).get("errors")],
        "realOpens": [(after or {}).get("realOpens"), (s2 or {}).get("realOpens")],
        "nets": (res.metrics or {}).get("nets"),
        "steps": (res.metrics or {}).get("steps"),
    }
    if not slivers:
        info["note"] = "repair_slivers is not in this build; only rip and re-route ran"
    if v["kept"]:
        return res.output_board, s2, a2, info
    return routed, after, audit, info


def _tail(ctx: JobContext, n: int = 25) -> List[str]:
    job = JOBS.get(ctx.job_id)
    return list(job.log)[-n:] if job else []


def _brief(summary: Dict[str, Any]) -> Dict[str, Any]:
    by_net = summary.get("unconnectedByNet") or {}
    out = {
        "unconnected": summary.get("unconnected"),
        "unconnectedByNet": dict(list(by_net.items())[:15]),
        "drcErrors": summary.get("errors"),
        "drcWarnings": summary.get("warnings"),
        "violationsByType": summary.get("byType"),
    }
    for key in ("realOpens", "crossesBoards", "regionOpens"):
        if summary.get(key) is not None:
            out[key] = summary[key]
    return out


# ---------------------------------------------------------------------------
# Apply step (main thread)
# ---------------------------------------------------------------------------


def make_apply_fn(owner: Any, cfg: Dict[str, Any]):
    """Build the job's apply step. ``owner`` has ``.board`` (FreeroutingCommands)."""

    def apply_fn(job: Job, params: Dict[str, Any]) -> Dict[str, Any]:
        res = job.result or {}
        board_path = cfg["boardPath"]
        if not res.get("success"):
            return _fail("The routing job did not succeed; nothing to apply")
        decision = res.get("decision") or {}
        if not decision.get("import") and not params.get("importAnyway"):
            return _fail(
                "The routed result was not accepted: " + str(decision.get("reason")),
                hint="Pass importAnyway=true to job_apply to write it anyway.",
                kicad=res.get("kicad"),
            )
        routed = res.get("routedCopy")
        if not routed or not os.path.isfile(routed):
            return _fail("The routed board copy is gone (job pruned?); run autoroute again")
        if file_sha256(board_path) != cfg["diskHash"]:
            return _fail(
                "The board file changed on disk since routing started; the result was not "
                "applied so that change is not lost. Run autoroute again."
            )
        board = getattr(owner, "board", None)
        if board is not None and cfg["baselineSource"] == "memory":
            probe_dir = tempfile.mkdtemp(prefix="kicad-mcp-apply-")
            try:
                probe = os.path.join(probe_dir, "probe.kicad_pcb")
                if serialize_board(board, probe) and file_sha256(probe) != cfg["baselineHash"]:
                    return _fail(
                        "The board in memory changed since routing started; the result was "
                        "not applied so those edits are not lost. Run autoroute again."
                    )
            finally:
                shutil.rmtree(probe_dir, ignore_errors=True)
        tmp = board_path + ".mcp-autoroute.tmp"
        shutil.copyfile(routed, tmp)
        os.replace(tmp, board_path)
        out = {
            "success": True,
            "message": f"Routed board written to {board_path} and reloaded",
            "boardPath": board_path,
            "kicad": res.get("kicad"),
            "decision": decision,
            "_boardFileWritten": {"mode": "disk", "path": board_path},
        }
        # The compact post-route audit and every attempt's score go with the applied board
        # too (spec 2.5, 2.8): job_apply is what most callers read last.
        for key in ("audit", "attempts", "layers", "region", "ripUp", "postImport"):
            if res.get(key) is not None:
                out[key] = res[key]
        if not decision.get("import"):
            out["warnings"] = ["Applied with importAnyway although: " + str(decision.get("reason"))]
        if not cfg.get("keepStage"):
            shutil.rmtree(cfg["stageDir"], ignore_errors=True)
        return out

    return apply_fn


def cleanup_fn(cfg: Dict[str, Any]):
    def _cleanup(job: Job) -> None:
        shutil.rmtree(cfg["stageDir"], ignore_errors=True)

    return _cleanup
