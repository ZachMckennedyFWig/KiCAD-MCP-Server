"""Routing-quality defaults and DSN/SES rewrites for ``autoroute`` (spec 2.1-2.11).

The lab (BC_Player v2, 2026-11-30) found that a Freerouting result can pass KiCad's DRC and still
be poor: power nets routed at the neck width (#69), tracks across inner plane layers (#67), vias
inside SMD pads (#73), hole-clearance misses (#56), cable nets chased across the gap between the
boards of a panel (#70), and best-of-N runs that were really one run (#71). This module holds the
pure parts of the fixes, so they are unit-tested on text; ``freerouting.py`` (direct runs) and
``autoroute_pipeline.py`` (orchestrated runs) apply them.

Router defaults (fast Freerouting build, caller's ``routerSettings`` always win):

* ``autorouter.start_necked = false`` (2.1): a connection first searches at its class width and
  necks only where that fails (lab E11: power copper under class width 640 -> 21 mm).
* ``autorouter.via_in_pad = false`` and ``autorouter.via_touching_pad = false`` (2.3): up to
  2.6.1-fast.1 an unset value was taken from the board's own vias; the DSN also carries an
  explicit ``(control (via_at_smd off))``.
* ``neck_width_by_class`` (2.1, fast.2 and later): each net class necks to its own width, never
  to the narrowest width of the design. A class with a ``neckDown`` setting
  (``<project>.kicad_mcp.json``, ``set_neck_down``) uses it; any other class necks to half its
  track width, but not below the board's minimum track width.

DSN rewrites:

* :func:`set_via_at_smd` -- ``(control (via_at_smd off))`` in the structure.
* :func:`inflate_via_padstacks` -- hole clearance (2.9): KiCad's DSN has no
  ``min_hole_clearance``. A via padstack whose copper ring is narrower than
  ``min_hole_clearance - smallest copper clearance`` is exported larger by the difference, so
  any track Freerouting keeps at copper clearance from the enlarged via is ``min_hole_clearance``
  from its drill. :func:`restore_ses_padstacks` puts the real diameter back in the session file
  before KiCad imports it.
  The copper clearance used is the smallest the router may apply: the net classes', the
  board's minimum clearance and any ``.kicad_dru`` clearance minimum (the fork's search tree
  works with the Default class's clearance, so a smaller class could otherwise end up closer).
* :func:`grow_custom_pads` -- #74: custom pad polygons grown by 5 um.
* :func:`split_cable_nets` -- 2.7: a net with pads on two boards of a panel becomes one net per
  board (the largest piece keeps the name, the others are ``<net>__mcp_b<outline>``), its
  wiring and planes follow by position; :func:`map_ses_subnets` renames them back in the SES.
* :func:`fix_region_plane_fanout` -- 2.11: the plane fan-out (vias and short stubs of plane
  nets) inside a routing region is exported ``(type fix)``.

KiCad rule files: :func:`strip_neckdown_rules` drops the ``mcp_neckdown_*`` rules (written by
``set_neck_down``) from the ``.kicad_dru`` copy Freerouting reads; it applied their
courtyard-scoped ``track_width``/``clearance`` minimums everywhere (#56). The neck widths reach it
through ``neck_width_by_class`` instead; KiCad's DRC still uses the project's own file.

Signal layers (2.2): :func:`auto_signal_layers` leaves off the inner copper layers whose filled
zones cover at least :data:`PLANE_COVERAGE` (50 %) of the board area. Outer layers always stay,
so a two-layer board with a ground pour on B.Cu still routes on both sides.

Best-of-N (2.5): :func:`attempt_rank` grades attempts by real opens (KiCad's unconnected count
minus cross-board pairs), then DRC errors, then under-width power copper (mm), then
Freerouting's own unrouted count.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from commands.autoroute_pipeline import (
    _NAME_RE,
    _children,
    _find_block,
    _head,
    _sexpr_end,
    _splice,
    _unquote,
    point_in_polygon,
)

#: An inner layer is a plane when its filled zones cover at least this share of the board.
PLANE_COVERAGE = 0.5
#: Sub-net suffix for the pieces of a cable net (``<net>__mcp_b<outline id>``).
SUBNET_MARK = "__mcp_b"
#: A plane-net track at most this long (mm) inside a region counts as fan-out (pad to via stub).
FANOUT_STUB_MM = 2.0
#: Router settings that decide vias in SMD pads; a caller who sets any of them decides alone.
VIA_IN_PAD_SETTINGS = (
    "autorouter.via_in_pad",
    "autorouter.via_touching_pad",
    "autorouter.via_in_pad_auto_detect",
)
NECK_RULE_PREFIX = "mcp_neckdown_"
#: Worst value used when an attempt was not measured (ranks last).
_UNMEASURED = 10**9


# --------------------------------------------------------------------------- versions / threads


def fast_level(version: Optional[str]) -> int:
    """0 for a build that is not the fast fork; N for ``...-fast.N`` (1 for a bare ``-fast``)."""
    m = re.search(r"-fast(?:\.(\d+))?", str(version or ""))
    if not m:
        return 0
    return int(m.group(1)) if m.group(1) else 1


def thread_budget() -> int:
    """Threads this autoroute may use: ``KICAD_MCP_WORKER_THREADS`` (a pool job's share), else
    every logical processor."""
    try:
        share = int(os.environ.get("KICAD_MCP_WORKER_THREADS", ""))
    except ValueError:
        share = 0
    return share if share > 0 else max(1, os.cpu_count() or 1)


def default_attempts(window: bool, budget: Optional[int] = None) -> int:
    """Best-of-N default: a quarter of the thread budget, at most 4, for a whole-board run (4 on
    a 16-thread machine, lab E10); a sixth, at most 3, for a region / net-subset run."""
    budget = budget or thread_budget()
    if window:
        return max(1, min(3, budget // 6))
    return max(1, min(4, budget // 4))


def attempt_threads(budget: int, parallel: int) -> int:
    """Threads per Freerouting process when ``parallel`` run side by side: cores / N."""
    return max(1, int(budget) // max(1, int(parallel)))


# --------------------------------------------------------------------------- router defaults


def neck_widths_by_class(
    classes: Sequence[Mapping[str, Any]],
    neck_down: Optional[Mapping[str, Any]] = None,
    min_track_mm: Optional[float] = None,
) -> Dict[str, int]:
    """``{DSN class name: neck width in um}`` for ``neck_width_by_class``.

    ``classes``: ``[{name, track_width (mm)}]`` (the project's net classes); ``neck_down``: the
    project's ``neckDown`` setting (``{class: {width}}``). A configured class necks to its
    setting; any other to half its width, never below ``min_track_mm`` nor above its own width.
    KiCad exports the Default class as ``kicad_default``. Names Freerouting's list syntax cannot
    carry (``,``, ``:``, ``=``, whitespace) are left out.
    """
    out: Dict[str, int] = {}
    nd = dict(neck_down or {})
    for cls in classes or []:
        name = str(cls.get("name") or "")
        if not name or re.search(r"[,:=\s]", name):
            continue
        width = cls.get("track_width")
        conf = nd.get(name)
        neck: Optional[float] = None
        if isinstance(conf, Mapping) and conf.get("width"):
            try:
                neck = float(conf["width"])
            except (TypeError, ValueError):
                neck = None
        if neck is None and isinstance(width, (int, float)) and width > 0:
            neck = float(width) / 2.0
            if min_track_mm:
                neck = max(neck, float(min_track_mm))
            neck = min(neck, float(width))
        if neck is None or neck <= 0:
            continue
        out["kicad_default" if name == "Default" else name] = int(round(neck * 1000))
    return out


def router_defaults(
    version: Optional[str],
    given: Iterable[str],
    neck_by_class: Optional[Mapping[str, int]] = None,
) -> Tuple[List[str], Dict[str, Any]]:
    """The fast build's default ``--router.*`` options autoroute adds (module docstring).

    ``given``: setting keys the caller passed in ``routerSettings`` (each is left alone).
    Returns (command-line options, ``{setting: value}`` for the reply).
    """
    level = fast_level(version)
    given = {str(k)[7:] if str(k).startswith("router.") else str(k) for k in given or []}
    args: List[str] = []
    applied: Dict[str, Any] = {}
    if not level:
        return args, applied
    if "autorouter.start_necked" not in given:
        args.append("--router.autorouter.start_necked=false")
        applied["autorouter.start_necked"] = False
    if not given & set(VIA_IN_PAD_SETTINGS):
        for key in VIA_IN_PAD_SETTINGS[:2]:
            args.append(f"--router.{key}=false")
            applied[key] = False
    if level >= 2 and neck_by_class and "neck_width_by_class" not in given:
        value = ",".join(f"{k}:{v}" for k, v in sorted(neck_by_class.items()))
        args.append(f"--router.neck_width_by_class={value}")
        applied["neck_width_by_class"] = value
    return args, applied


def via_in_pad_allowed(settings: Optional[Mapping[str, Any]]) -> bool:
    """Whether the caller's ``routerSettings`` turn vias in SMD pads on."""
    for key in VIA_IN_PAD_SETTINGS[:2]:
        value = (settings or {}).get(key, (settings or {}).get("router." + key))
        if value is True or str(value).lower() == "true":
            return True
    return False


# --------------------------------------------------------------------------- .kicad_dru


def strip_neckdown_rules(dru_text: str) -> Tuple[str, List[str]]:
    """Drop the ``(rule "mcp_neckdown_*" ...)`` blocks; returns (text, rule names removed)."""
    removed: List[str] = []
    edits: List[Tuple[int, int, str]] = []
    for m in re.finditer(r'\(rule\s+"?(' + re.escape(NECK_RULE_PREFIX) + r'[^"\s)]*)"?', dru_text):
        end = _sexpr_end(dru_text, m.start())
        if end < 0:
            continue
        removed.append(m.group(1))
        stop = end
        while stop < len(dru_text) and dru_text[stop] in " \t":
            stop += 1
        if stop < len(dru_text) and dru_text[stop] == "\r":
            stop += 1
        if stop < len(dru_text) and dru_text[stop] == "\n":
            stop += 1
        edits.append((m.start(), stop, ""))
    return _splice(dru_text, edits), removed


def dru_clearance_minimums(dru_text: str) -> List[float]:
    """Every ``(constraint clearance (min X))`` value of a ``.kicad_dru`` text, in mm."""
    out = []
    for m in re.finditer(
        r"\(constraint\s+clearance\s+\(min\s+([\d.]+)\s*(mm|mil|in)?\s*\)", dru_text or ""
    ):
        v = float(m.group(1))
        unit = (m.group(2) or "mm").lower()
        out.append(v * {"mm": 1.0, "mil": 0.0254, "in": 25.4}[unit])
    return out


# --------------------------------------------------------------------------- DSN rewrites


def set_via_at_smd(dsn: str, allowed: bool = False) -> Tuple[str, bool]:
    """Write ``(control (via_at_smd off|on))`` into the DSN structure (an existing rule is
    rewritten). Returns (text, changed)."""
    value = "on" if allowed else "off"
    m = re.search(r"\(via_at_smd\s+(on|off)\b", dsn)
    if m:
        if m.group(1) == value:
            return dsn, False
        return dsn[: m.start(1)] + value + dsn[m.end(1) :], True
    blk = _find_block(dsn, "structure")
    if not blk:
        return dsn, False
    nl = "\r\n" if "\r\n" in dsn else "\n"
    close = blk[1] - 1
    line_start = dsn.rfind("\n", 0, close) + 1
    text = f"    (control (via_at_smd {value})){nl}"
    if dsn[line_start:close].strip():
        return dsn[:close] + nl + text + dsn[close:], True
    return dsn[:line_start] + text + dsn[line_start:], True


_VIA_NAME_RE = re.compile(r"Via\[[^\]]*\]_(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)_um")


def min_copper_clearance_um(dsn: str) -> Optional[float]:
    """The smallest copper clearance of the DSN's rules (structure and net classes), um."""
    values = [
        float(m.group(1))
        for m in re.finditer(r"\(clearance\s+([\d.]+)\s*\)", dsn)  # no (type ...): copper rule
    ]
    return min(values) if values else None


def inflate_via_padstacks(
    dsn: str, hole_clearance_mm: float, copper_clearance_mm: float
) -> Tuple[str, Dict[str, Tuple[float, float]], Dict[str, Any]]:
    """Export via padstacks large enough to keep ``min_hole_clearance`` (module docstring).

    For a via ``D``/``H`` (um, from KiCad's ``Via[..]_D:H_um`` padstack name) a track at copper
    clearance ``c`` from its ring is ``c + (D - H) / 2`` from the drill. When that is below the
    hole clearance the padstack's circles grow to ``D + 2 * shortfall``. Returns (text,
    ``{padstack: (real D, exported D)}``, report). Only ``(unit um)`` DSNs are touched.
    """
    report: Dict[str, Any] = {
        "holeClearanceMm": round(float(hole_clearance_mm or 0), 4),
        "copperClearanceMm": round(float(copper_clearance_mm or 0), 4),
        "padstacks": {},
    }
    if not hole_clearance_mm or not re.search(r"\(unit um\)", dsn):
        return dsn, {}, report
    lib = _find_block(dsn, "library")
    if not lib:
        return dsn, {}, report
    edits: List[Tuple[int, int, str]] = []
    changed: Dict[str, Tuple[float, float]] = {}
    for s, e in _children(dsn, *lib):
        if _head(dsn, s) != "padstack":
            continue
        m = re.match(r"\(padstack\s+" + _NAME_RE, dsn[s:e])
        if not m:
            continue
        name = _unquote(m.group(1))
        vm = _VIA_NAME_RE.fullmatch(name)
        if not vm:
            continue
        dia, drill = float(vm.group(1)), float(vm.group(2))
        short = hole_clearance_mm * 1000 - copper_clearance_mm * 1000 - (dia - drill) / 2
        if short <= 0.5:
            continue
        new_dia = dia + 2 * math.ceil(short)
        block = dsn[s:e]
        block2 = re.sub(
            r"(\(circle\s+" + _NAME_RE + r"\s+)([\d.]+)",
            lambda mm: mm.group(1) + _fmt(float(mm.group(3)) * new_dia / dia),
            block,
        )
        if block2 != block:
            edits.append((s, e, block2))
            changed[name] = (dia, new_dia)
            report["padstacks"][name] = {"diameterUm": dia, "exportedUm": new_dia}
    return _splice(dsn, edits), changed, report


def _fmt(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".")


_POLY_SHAPE_RE = re.compile(r"(\(polygon\s+" + _NAME_RE + r"\s+[\d.]+\s+)([-\d.eE\s]+?)(\))")


def grow_custom_pads(dsn: str, grow_um: float = 5.0) -> Tuple[str, int]:
    """Grow the polygons of KiCad's custom-pad padstacks (``Cust...``) outward by ``grow_um``.

    KiCad exports a custom pad's arcs (solder jumpers' rounded halves) as chords at 15 degree
    steps, up to ~4.3 um inside the real pad, so Freerouting left 0.002-0.003 mm clearance
    slivers against them (MCP_ISSUES #74). Round-rect pads are exported inflated already and
    are left alone. Needs shapely (mitred outward offset); returns (text, padstacks grown).
    """
    if grow_um <= 0 or not re.search(r"\(unit um\)", dsn):
        return dsn, 0
    try:
        from shapely.geometry import Polygon
    except ImportError:  # pragma: no cover - shapely is a server dependency
        return dsn, 0
    lib = _find_block(dsn, "library")
    if not lib:
        return dsn, 0
    edits: List[Tuple[int, int, str]] = []
    for s, e in _children(dsn, *lib):
        if _head(dsn, s) != "padstack":
            continue
        m = re.match(r"\(padstack\s+" + _NAME_RE, dsn[s:e])
        if not m or not _unquote(m.group(1)).startswith("Cust"):
            continue
        block = dsn[s:e]

        def grow(mm: "re.Match[str]") -> str:
            nums = [float(v) for v in mm.group(3).split()]
            pts = list(zip(nums[0::2], nums[1::2]))
            if len(pts) < 3:
                return mm.group(0)
            try:
                poly = Polygon(pts).buffer(0)
                grown = poly.buffer(grow_um, join_style=2, mitre_limit=2.0)
            except Exception:
                return mm.group(0)
            if grown.is_empty or grown.geom_type != "Polygon":
                return mm.group(0)
            coords = list(grown.exterior.coords)
            text = "  ".join(f"{_fmt(x)} {_fmt(y)}" for x, y in coords)
            return mm.group(1) + text + mm.group(4)

        block2 = _POLY_SHAPE_RE.sub(grow, block)
        if block2 != block:
            edits.append((s, e, block2))
    return _splice(dsn, edits), len(edits)


def restore_ses_padstacks(ses: str, changed: Mapping[str, Tuple[float, float]]) -> str:
    """Scale the circles of the SES ``library_out`` padstacks named in ``changed`` back to the
    real via diameter (resolution independent), so KiCad imports the vias at their size."""
    if not changed:
        return ses
    lib = _find_block(ses, "library_out")
    if not lib:
        return ses
    edits: List[Tuple[int, int, str]] = []
    for s, e in _children(ses, *lib):
        if _head(ses, s) != "padstack":
            continue
        m = re.match(r"\(padstack\s+" + _NAME_RE, ses[s:e])
        if not m or _unquote(m.group(1)) not in changed:
            continue
        real, exported = changed[_unquote(m.group(1))]
        block = ses[s:e]
        block2 = re.sub(
            r"(\(circle\s+" + _NAME_RE + r"\s+)([\d.]+)",
            lambda mm: mm.group(1) + _fmt(float(mm.group(3)) * real / exported),
            block,
        )
        edits.append((s, e, block2))
    return _splice(ses, edits)


def _dsn_quote(name: str) -> str:
    from commands.freerouting import dsn_quote

    return dsn_quote(name)


def _first_point_mm(expr: str) -> Optional[Tuple[float, float]]:
    """The first coordinate of a DSN wire / via / plane expression, board mm (y down)."""
    m = re.search(
        r"\((?:path|polyline_path|polygon)\s+"
        + _NAME_RE
        + r"\s+[-\d.eE]+\s+([-\d.eE]+)\s+([-\d.eE]+)",
        expr,
    )
    if not m:
        m = re.match(r"\(via\s+" + _NAME_RE + r"\s+([-\d.eE]+)\s+([-\d.eE]+)", expr)
    if not m:
        return None
    return float(m.group(2)) / 1000.0, -float(m.group(3)) / 1000.0


def _outline_of(
    pt: Optional[Tuple[float, float]], outlines: Sequence[Sequence[Tuple[float, float]]]
) -> Optional[int]:
    if pt is None:
        return None
    for i, poly in enumerate(outlines):
        if len(poly) >= 3 and point_in_polygon(pt[0], pt[1], poly):
            return i
    best: Optional[Tuple[float, int]] = None
    for i, poly in enumerate(outlines):
        for x, y in poly:
            d = math.hypot(x - pt[0], y - pt[1])
            if best is None or d < best[0]:
                best = (d, i)
    return best[1] if best and best[0] <= 5.0 else None


def subnet_name(net: str, outline: int) -> str:
    return f"{net}{SUBNET_MARK}{outline}"


def split_cable_nets(
    dsn: str,
    pin_outline: Mapping[str, int],
    cable_nets: Iterable[str],
    outlines: Sequence[Sequence[Tuple[float, float]]],
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    """Split each cable net into one DSN net per board outline (2.7, module docstring).

    ``pin_outline``: ``{"REF-PAD": outline id}`` for the pins of the cable nets (a DSN pin
    ``U1-3@1`` is looked up as ``U1-3``); ``outlines``: the outline polygons (mm, KiCad frame,
    index = outline id) that place wiring and planes. A net whose pins all lie on one board (or
    that the DSN routes no pins for) is left alone. Returns (text, ``{sub-net: net}``, report).
    """
    wanted = set(cable_nets or [])
    report: Dict[str, Any] = {"nets": {}}
    if not wanted or not re.search(r"\(unit um\)", dsn):
        return dsn, {}, report
    net_blk = _find_block(dsn, "network")
    if not net_blk:
        return dsn, {}, report
    nl = "\r\n" if "\r\n" in dsn else "\n"
    edits: List[Tuple[int, int, str]] = []
    subs: Dict[str, Dict[int, str]] = {}
    mapping: Dict[str, str] = {}
    for s, e in _children(dsn, *net_blk):
        head = _head(dsn, s)
        expr = dsn[s:e]
        if head == "net":
            m = re.match(r"\(net\s+" + _NAME_RE, expr)
            if not m or _unquote(m.group(1)) not in wanted:
                continue
            name = _unquote(m.group(1))
            pins_blk = next(
                ((cs, ce) for cs, ce in _children(dsn, s, e) if _head(dsn, cs) == "pins"), None
            )
            if not pins_blk:
                continue
            tokens = re.findall(_NAME_RE, dsn[pins_blk[0] + len("(pins") : pins_blk[1] - 1])
            groups: Dict[Optional[int], List[str]] = {}
            for tok in tokens:
                oid = pin_outline.get(_unquote(tok).split("@", 1)[0])
                groups.setdefault(oid, []).append(tok)
            known = sorted((k for k in groups if k is not None), key=lambda k: (-len(groups[k]), k))
            if len(known) < 2:
                continue
            main = known[0]
            keep = groups[main] + groups.get(None, [])
            indent = " " * (s - dsn.rfind("\n", 0, s) - 1)
            parts = [_net_expr(m.group(1), keep, indent, nl)]
            subs[name] = {main: name}
            for oid in known[1:]:
                sub = subnet_name(name, oid)
                subs[name][oid] = sub
                mapping[sub] = name
                parts.append(_net_expr(_dsn_quote(sub), groups[oid], indent, nl))
            edits.append((s, e, (nl + indent).join(parts)))
            report["nets"][name] = {
                "pieces": len(known),
                "pins": {str(k): len(groups[k]) for k in known},
            }
    if not mapping:
        return dsn, {}, report
    # class membership: each sub-net joins its net's class
    for s, e in _children(dsn, *net_blk):
        if _head(dsn, s) != "class":
            continue
        first_child = next((cs for cs, _ in _children(dsn, s, e)), e - 1)
        header = dsn[s:first_child]
        new_header = re.sub(
            r"(?<=[\s(])(" + _NAME_RE + r")(?=[\s)]|$)",
            lambda mm: mm.group(1)
            + "".join(
                " " + _dsn_quote(sub)
                for oid, sub in sorted(subs.get(_unquote(mm.group(1)), {}).items())
                if sub != _unquote(mm.group(1))
            ),
            header[len("(class") :],
        )
        if new_header != header[len("(class") :]:
            edits.append((s, first_child, "(class" + new_header))
    dsn = _splice(dsn, edits)
    # wiring and planes: by position
    edits = []
    moved = {"wires": 0, "vias": 0, "planes": 0}
    for section in ("wiring", "structure"):
        blk = _find_block(dsn, section)
        if not blk:
            continue
        for s, e in _children(dsn, *blk):
            head = _head(dsn, s)
            expr = dsn[s:e]
            if section == "wiring" and head in ("wire", "via"):
                nm = re.search(r"\(net\s+" + _NAME_RE + r"\)", expr)
                if not nm or _unquote(nm.group(1)) not in subs:
                    continue
                oid = _outline_of(_first_point_mm(expr), outlines)
                target = subs[_unquote(nm.group(1))].get(oid) if oid is not None else None
                if target and target != _unquote(nm.group(1)):
                    edits.append((s + nm.start(1), s + nm.end(1), _dsn_quote(target)))
                    moved["wires" if head == "wire" else "vias"] += 1
            elif section == "structure" and head == "plane":
                pm = re.match(r"\(plane\s+" + _NAME_RE, expr)
                if not pm or _unquote(pm.group(1)) not in subs:
                    continue
                oid = _outline_of(_first_point_mm(expr), outlines)
                target = subs[_unquote(pm.group(1))].get(oid) if oid is not None else None
                if target and target != _unquote(pm.group(1)):
                    edits.append((s + pm.start(1), s + pm.end(1), _dsn_quote(target)))
                    moved["planes"] += 1
    dsn = _splice(dsn, edits)
    report["moved"] = moved
    report["subNets"] = len(mapping)
    return dsn, mapping, report


def _net_expr(quoted_name: str, pins: List[str], indent: str, nl: str) -> str:
    lines, line = [], ""
    for tok in pins:
        if line and len(line) + len(tok) > 70:
            lines.append(line)
            line = ""
        line = (line + " " + tok).strip()
    if line:
        lines.append(line)
    body = (nl + indent + "    ").join(lines)
    return f"(net {quoted_name}{nl}{indent}  (pins {body}){nl}{indent})"


def map_ses_subnets(ses: str, mapping: Mapping[str, str]) -> Tuple[str, int]:
    """Rename the cable sub-nets of an SES back to their net; returns (text, renamed count)."""
    if not mapping:
        return ses, 0
    count = 0

    def repl(m: "re.Match[str]") -> str:
        nonlocal count
        token = m.group(2)
        name = _unquote(token)
        if name not in mapping:
            return m.group(0)
        count += 1
        orig = mapping[name]
        new = f'"{orig}"' if token.startswith('"') else _dsn_quote(orig)
        return m.group(1) + new

    return re.sub(r"(\(net\s+)(" + _NAME_RE + r")", repl, ses), count


def fix_region_plane_fanout(
    dsn: str,
    region: Sequence[Tuple[float, float]],
    plane_nets: Iterable[str],
    stub_mm: float = FANOUT_STUB_MM,
) -> Tuple[str, int]:
    """Mark the plane fan-out inside ``region`` (board mm) ``(type fix)``: vias of plane nets
    there, and plane-net wires wholly inside of at most ``stub_mm``. Returns (text, count)."""
    nets = set(plane_nets or [])
    blk = _find_block(dsn, "wiring")
    if not nets or not blk or not region:
        return dsn, 0
    edits: List[Tuple[int, int, str]] = []
    for s, e in _children(dsn, *blk):
        expr = dsn[s:e]
        head = _head(dsn, s)
        nm = re.search(r"\(net\s+" + _NAME_RE + r"\)", expr)
        if not nm or _unquote(nm.group(1)) not in nets or "(type fix)" in expr:
            continue
        if head == "via":
            pt = _first_point_mm(expr)
            if pt is None or not point_in_polygon(pt[0], pt[1], region):
                continue
        elif head == "wire":
            m = re.search(
                r"\((?:path|polyline_path)\s+" + _NAME_RE + r"\s+[-\d.eE]+\s+([-\d.eE\s]+)\)", expr
            )
            if not m:
                continue
            nums = [float(v) for v in m.group(2).split()]
            pts = [(x / 1000.0, -y / 1000.0) for x, y in zip(nums[0::2], nums[1::2])]
            length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))
            if length > stub_mm or not all(point_in_polygon(x, y, region) for x, y in pts):
                continue
        else:
            continue
        new, n = re.subn(r"\(type\s+(?:route|protect|normal)\)", "(type fix)", expr)
        if not n:
            new = expr[:-1].rstrip() + "(type fix))"
        edits.append((s, e, new))
    return _splice(dsn, edits), len(edits)


# --------------------------------------------------------------------------- layers


def auto_signal_layers(
    copper_layers: Sequence[str],
    coverage: Mapping[str, float],
    threshold: float = PLANE_COVERAGE,
) -> Tuple[List[str], List[str]]:
    """(signal layers, layers left off): inner layers whose pours cover ``threshold`` of the
    board are left off; outer layers always stay. ``([], [])`` when nothing is left off."""
    layers = list(copper_layers or [])
    if len(layers) <= 2:
        return [], []
    inner = layers[1:-1]
    off = [name for name in inner if float(coverage.get(name, 0.0)) >= threshold]
    if not off:
        return [], []
    return [name for name in layers if name not in off], off


def pour_track_warnings(
    coverage: Mapping[str, float],
    track_per_layer: Mapping[str, float],
    copper_layers: Sequence[str],
    threshold: float = PLANE_COVERAGE,
) -> List[str]:
    """A warning per inner plane layer (pours >= threshold) that also carries track."""
    out = []
    inner = list(copper_layers or [])[1:-1]
    for name in inner:
        frac = float(coverage.get(name, 0.0))
        mm = float(track_per_layer.get(name, 0.0) or 0.0)
        if frac >= threshold and mm > 0:
            out.append(
                f"{name} carries both pours ({round(frac * 100)} % of the board) and "
                f"{round(mm, 1)} mm of track: tracks there cut the pours into islands"
            )
    return out


# --------------------------------------------------------------------------- grading


def attempt_rank(entry: Mapping[str, Any]) -> Tuple[float, ...]:
    """Sort key of one graded attempt (lower is better): real opens, DRC errors, under-width mm,
    then Freerouting's own unrouted count and the SES score (higher better)."""

    def num(v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else _UNMEASURED

    grade = entry.get("grade") or {}
    return (
        num(grade.get("realOpens")),
        num(grade.get("drcErrors")),
        num(grade.get("underWidthMm")),
        num(entry.get("unroutedReportedByFreerouting")),
        -num(entry.get("score")) if isinstance(entry.get("score"), (int, float)) else 0.0,
    )


def region_opens(
    violations: Sequence[Mapping[str, Any]], region: Sequence[Tuple[float, float]]
) -> int:
    """Unconnected items (flattened DRC violations) with an end inside ``region`` (mm)."""
    n = 0
    for v in violations or []:
        if v.get("type") != "unconnected_items" and v.get("category") != "unconnected_items":
            continue
        for it in v.get("items") or []:
            pos = it.get("pos") or {}
            try:
                x, y = float(pos["x"]), float(pos["y"])
            except (KeyError, TypeError, ValueError):
                continue
            if point_in_polygon(x, y, region):
                n += 1
                break
    return n


def nets_set(names: Optional[Iterable[str]]) -> Set[str]:
    return set(names or [])


# --------------------------------------------------------------------------- the whole staging


def prepare_dsn(
    dsn: str,
    info: Mapping[str, Any],
    *,
    via_at_smd_allowed: bool = False,
    dru_text: str = "",
    region: Optional[Sequence[Tuple[float, float]]] = None,
    routed_nets: Optional[Iterable[str]] = None,
    split_cables: bool = True,
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Apply every quality rewrite to an exported DSN (module docstring).

    ``info``: :func:`board_routing_info` of the exported board. ``routed_nets``: the nets the run
    routes (None: all); only those cable nets are split. Returns (text, report for the reply,
    fixups for :func:`fix_ses`).
    """
    report: Dict[str, Any] = {}
    fixups: Dict[str, Any] = {}
    dsn, _ = set_via_at_smd(dsn, via_at_smd_allowed)
    report["viaAtSmd"] = "on" if via_at_smd_allowed else "off"
    clearances = [
        c
        for c in (
            [(min_copper_clearance_um(dsn) or 0) / 1000.0]
            + [info.get("minClearanceMm") or 0]
            + dru_clearance_minimums(dru_text)
        )
        if c and c > 0
    ]
    hole = float(info.get("holeClearanceMm") or 0)
    if hole and clearances:
        dsn, changed, rep = inflate_via_padstacks(dsn, hole, min(clearances))
        if changed:
            fixups["padstacks"] = {k: list(v) for k, v in changed.items()}
        report["holeClearance"] = rep
    dsn, grown = grow_custom_pads(dsn)
    if grown:
        report["customPadsGrown"] = grown
    cable = dict(info.get("cableNets") or {})
    if split_cables and cable:
        wanted = [n for n in cable if routed_nets is None or n in set(routed_nets)]
        dsn, mapping, rep = split_cable_nets(
            dsn, info.get("pinOutline") or {}, wanted, info.get("outlines") or []
        )
        if mapping:
            fixups["subnets"] = mapping
        report["cableNets"] = {"split": sorted(rep.get("nets") or {}), **rep.get("moved", {})}
    if region:
        dsn, n = fix_region_plane_fanout(dsn, region, info.get("planeNets") or [])
        report["planeFanoutFixed"] = n
    return dsn, report, fixups


def fix_ses(ses: str, fixups: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Undo :func:`prepare_dsn`'s renames and resizes in a session file before import."""
    rep: Dict[str, Any] = {}
    pads = {k: tuple(v) for k, v in (fixups.get("padstacks") or {}).items()}
    if pads:
        ses = restore_ses_padstacks(ses, pads)  # type: ignore[arg-type]
    if fixups.get("subnets"):
        ses, n = map_ses_subnets(ses, fixups["subnets"])
        rep["subNetBlocksRenamed"] = n
    return ses, rep


# --------------------------------------------------------------------------- board side (pcbnew)


def pour_coverage(board: Any, outlines_area_mm2: Optional[float] = None) -> Dict[str, float]:
    """``{copper layer: share of the board area covered by its zones' fill}`` (0..1).

    Filled copper counts where the zone is filled, else its outline. The board area is the sum
    of the Edge.Cuts outlines (``outlines_area_mm2``), else the edge bounding box.
    """
    area = outlines_area_mm2
    if not area:
        try:
            bb = board.GetBoardEdgesBoundingBox()
            area = bb.GetWidth() * bb.GetHeight() / 1e12
        except Exception:
            area = 0.0
    if not area:
        return {}
    acc: Dict[str, float] = {}
    for z in board.Zones():
        try:
            if z.GetIsRuleArea():
                continue
            for lid in z.GetLayerSet().CuStack():
                a = 0.0
                try:
                    if z.IsFilled():
                        a = z.GetFilledPolysList(lid).Area() / 1e12
                except Exception:
                    a = 0.0
                if not a:
                    a = z.Outline().Area() / 1e12
                name = board.GetLayerName(lid)
                acc[name] = acc.get(name, 0.0) + a
        except Exception:
            continue
    return {k: round(min(1.0, v / area), 3) for k, v in acc.items()}


def board_routing_info(board: Any, board_path: Optional[str] = None) -> Dict[str, Any]:
    """What the DSN rewrites need from the board (JSON-safe): copper layers, pour coverage,
    plane nets, hole / minimum clearance, board outlines, cable nets and their pins' outlines."""
    from utils import board_outlines as bo

    info: Dict[str, Any] = {}
    try:
        info["copperLayers"] = [
            board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()
        ]
    except Exception:
        info["copperLayers"] = []
    try:
        ds = board.GetDesignSettings()
        info["holeClearanceMm"] = int(ds.m_HoleClearance) / 1e6
        info["minClearanceMm"] = int(ds.m_MinClearance) / 1e6
        info["minTrackMm"] = int(ds.m_TrackMinWidth) / 1e6
    except Exception:
        pass
    outlines = bo.board_outlines(board)
    info["outlines"] = [[list(p) for p in o.points] for o in outlines]
    info["coverage"] = pour_coverage(board, sum(o.area for o in outlines) or None)
    plane: Set[str] = set()
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea() and z.GetNetname():
                plane.add(z.GetNetname())
        except Exception:
            continue
    info["planeNets"] = sorted(plane)
    index = bo.OutlineIndex(outlines)
    cable: Dict[str, List[int]] = {}
    pin_outline: Dict[str, int] = {}
    if index.multi:
        cable = bo.cross_board_nets(board, index, board_path, configured=False)
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            for pad in fp.Pads():
                if pad.GetNetname() in cable:
                    oid = bo.pad_outline(pad, index)
                    if oid is not None:
                        pin_outline.setdefault(f"{ref}-{pad.GetNumber()}", oid)
    info["cableNets"] = cable
    info["pinOutline"] = pin_outline
    return info


def outline_index(info: Mapping[str, Any]) -> Any:
    """An ``OutlineIndex`` from :func:`board_routing_info`'s outlines (no pcbnew needed)."""
    from utils.board_outlines import Outline, OutlineIndex

    return OutlineIndex(
        [Outline(i, [tuple(p) for p in pts]) for i, pts in enumerate(info.get("outlines") or [])]
    )
