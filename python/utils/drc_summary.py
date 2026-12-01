"""Summaries of a kicad-cli DRC JSON report: per type, per net, per region, pour-dependent gaps.

Reusable by any tool that reads a ``kicad-cli pcb drc --format json`` report (``run_drc``,
``fab_package``, routing workflows). Pure functions over the report; the only board access is
:func:`collect_pour_context`, which is optional and duck-typed over pcbnew.

What it answers, in a few hundred bytes instead of the raw report:

* ``by_type_summary``: count, severity and the first few items of each violation type;
* ``group_unconnected_by_net``: ``{"GND": 52, "+1V1": 20, ...}``;
* ``classify_unconnected``: which missing connections are *pour-dependent* (a fine-pitch pad of a
  ground/plane net whose outer-layer pour is missing or unfilled: it closes once the pour is
  poured) and which are real routing leftovers;
* ``pair_lines``: one text line per missing connection (net, both ends with coordinates);
* ``parse_region_spec``: a box ``{x1,y1,x2,y2}`` / ``{x0,y0,x1,y1}`` / ``[x1,y1,x2,y2]`` or a
  half-plane expression such as ``"y<100"`` or ``"x>=50, y<100"``.

Ported and generalised from the BC_Player ``tools/drc_sum.py`` script.
"""

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils.rect_params import SPELLINGS as RECT_SPELLINGS
from utils.rect_params import rect_from_mapping

Box = Tuple[float, float, float, float]

#: Bound used for the open side of a half-plane region (mm); finite so it stays valid JSON.
OPEN_BOUND = 1.0e6
DEFAULT_PER_TYPE_LIMIT = 10
DEFAULT_FINE_PITCH_MM = 0.65
DEFAULT_POUR_BRIDGE_MM = 5.0
OUTER_LAYERS = ("F.Cu", "B.Cu")
REPORT_CATEGORIES = ("violations", "unconnected_items", "schematic_parity")

_NET = re.compile(r"\[([^\]]*)\]")
_LAYERS = re.compile(r" on (\S+?)(?: - (\S+?))?(?:,|$)")
_PAD = re.compile(r"^(?:PTH |NPTH |SMD )?[Pp]ad (?:(\S+) )?(?:\[[^\]]*\] )?of (\S+)")
_GROUNDISH = re.compile(r"^(?:.*/)?(?:[ADPS]?GND\w*|\w*_GND|GND_\w*|VSS\w*|0V)$", re.IGNORECASE)
_REGION_TERM = re.compile(r"^\s*([xy])\s*(<=|>=|<|>)\s*(-?\d+(?:\.\d+)?)\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Report loading and item parsing
# ---------------------------------------------------------------------------


def load_report(source: Any) -> Dict[str, Any]:
    """A DRC report from a dict, a JSON string or a file path."""
    if isinstance(source, dict):
        return source
    text = str(source)
    if text.lstrip().startswith("{"):
        return json.loads(text)
    with open(text, "r", encoding="utf-8") as fh:
        return json.load(fh)


def report_entries(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every entry of the report's three lists, each tagged with its ``category``."""
    out = []
    for category in REPORT_CATEGORIES:
        for raw in report.get(category) or []:
            entry = dict(raw)
            entry.setdefault("category", category)
            out.append(entry)
    return out


def item_net(description: str) -> Optional[str]:
    """Net named by an item description (``Pad 3 [GND] of U1 on F.Cu`` -> ``GND``)."""
    m = _NET.search(description or "")
    return m.group(1) if m else None


def violation_net(v: Dict[str, Any]) -> str:
    """The first net any of the violation's items names, else ``"?"``."""
    for it in v.get("items") or []:
        net = item_net(it.get("description", ""))
        if net:
            return net
    return "?"


def item_layers(description: str) -> Optional[List[str]]:
    """Copper layers named by a description; None when it names none (e.g. a PTH pad).

    ``Via [N] on F.Cu - B.Cu`` gives both span ends (a through via reaches both outer layers).
    """
    m = _LAYERS.search(description or "")
    if not m:
        return None
    return [g for g in m.groups() if g]


def parse_pad(description: str) -> Optional[Tuple[str, str]]:
    """``(ref, pad number)`` for a pad description, else None."""
    m = _PAD.match(description or "")
    if not m:
        return None
    return m.group(2), m.group(1) or ""


def item_pos(it: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    pos = it.get("pos")
    if not isinstance(pos, dict):
        return None
    try:
        return float(pos.get("x", 0)), float(pos.get("y", 0))
    except (TypeError, ValueError):
        return None


def _r(v: float) -> float:
    return round(float(v), 3)


def entry_at(v: Dict[str, Any]) -> Optional[List[float]]:
    from utils.check_summary import anchor_item_pos

    anchor = anchor_item_pos(v.get("items") or [])
    if anchor is not None:
        p = item_pos({"pos": anchor})
        if p:
            return [_r(p[0]), _r(p[1])]
    loc = v.get("location")
    if isinstance(loc, dict) and "x" in loc:
        return [_r(loc.get("x", 0)), _r(loc.get("y", 0))]
    return None


# ---------------------------------------------------------------------------
# Regions
# ---------------------------------------------------------------------------


def parse_region_spec(spec: Any) -> Optional[Box]:
    """A box (x1, y1, x2, y2) from a dict, list or half-plane expression; None for no region.

    Raises ValueError for an unreadable spec.
    """
    if spec in (None, "", [], {}):
        return None
    if isinstance(spec, str):
        x1 = y1 = -OPEN_BOUND
        x2 = y2 = OPEN_BOUND
        terms = [t for t in re.split(r"[,;&]|\band\b", spec) if t.strip()]
        if not terms:
            raise ValueError(f"cannot read region {spec!r}")
        for term in terms:
            m = _REGION_TERM.match(term)
            if not m:
                raise ValueError(
                    f"cannot read region term {term.strip()!r}; use e.g. 'y<100' or 'x>=50, y<100'"
                )
            axis, op, val = m.group(1).lower(), m.group(2), float(m.group(3))
            if axis == "x":
                if op.startswith("<"):
                    x2 = min(x2, val)
                else:
                    x1 = max(x1, val)
            else:
                if op.startswith("<"):
                    y2 = min(y2, val)
                else:
                    y1 = max(y1, val)
        return (x1, y1, x2, y2)
    if isinstance(spec, dict):
        box = rect_from_mapping(spec)
        if box is None:
            raise ValueError(f"region must be {RECT_SPELLINGS}")
        return box
    else:
        try:
            vals = [float(v) for v in spec]
        except (TypeError, ValueError):
            raise ValueError("region must be [x1, y1, x2, y2] in mm")
        if len(vals) != 4:
            raise ValueError("region must be [x1, y1, x2, y2] in mm")
    x1, y1, x2, y2 = vals
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def region_as_dict(box: Box) -> Dict[str, float]:
    return {"x1": box[0], "y1": box[1], "x2": box[2], "y2": box[3]}


def in_region(v: Dict[str, Any], box: Optional[Box], anchor: str = "any") -> bool:
    """Whether a violation lies in ``box``: any item inside (``anchor="any"``) or the first."""
    if box is None:
        return True
    points: List[Tuple[float, float]] = [
        p for p in (item_pos(it) for it in v.get("items") or []) if p
    ]
    if not points:
        at = entry_at(v)
        points = [(at[0], at[1])] if at else []
    if anchor == "first":
        points = points[:1]
    return any(box[0] <= x <= box[2] and box[1] <= y <= box[3] for x, y in points)


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------


def compact_entry(v: Dict[str, Any], group_message: Optional[str] = None) -> Dict[str, Any]:
    """``{at:[x,y], items:[descriptions], msg?}``: ``msg`` only when it differs from the group's."""
    out: Dict[str, Any] = {}
    at = entry_at(v)
    if at:
        out["at"] = at
    descs = [it.get("description", "") for it in v.get("items") or []]
    if descs:
        out["items"] = descs
    msg = v.get("description", v.get("message", ""))
    if msg and msg != group_message:
        out["msg"] = msg
    return out


_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def by_type_summary(
    violations: Sequence[Dict[str, Any]],
    limit: Optional[int] = 20,
    per_type: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """Per violation type: count, severity, the type's message and its first items.

    ``limit`` caps the items listed over all types, handed out round-robin so every type gets
    examples before any gets many (errors first, then by count); ``per_type`` caps each type.
    None means no cap.
    """
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for v in violations:
        groups.setdefault(v.get("type", "unknown"), []).append(v)
    order = sorted(
        groups,
        key=lambda t: (
            min(_SEVERITY_ORDER.get(v.get("severity", "error"), 3) for v in groups[t]),
            -len(groups[t]),
            t,
        ),
    )
    quota = {t: 0 for t in order}
    cap = {t: len(groups[t]) if per_type is None else min(per_type, len(groups[t])) for t in order}
    budget = sum(cap.values()) if limit is None else min(limit, sum(cap.values()))
    while budget > 0:
        progressed = False
        for t in order:
            if budget <= 0:
                break
            if quota[t] < cap[t]:
                quota[t] += 1
                budget -= 1
                progressed = True
        if not progressed:
            break
    out: Dict[str, Dict[str, Any]] = {}
    for t in order:
        items = groups[t]
        severities: Dict[str, int] = {}
        for v in items:
            sev = v.get("severity", "error")
            severities[sev] = severities.get(sev, 0) + 1
        message = items[0].get("description", items[0].get("message", ""))
        entry: Dict[str, Any] = {
            "count": len(items),
            "severity": max(severities, key=lambda s: severities[s]),
        }
        if len(severities) > 1:
            entry["bySeverity"] = severities
        if message:
            entry["message"] = message
        if quota[t]:
            entry["first"] = [compact_entry(v, message) for v in items[: quota[t]]]
        out[t] = entry
    return out


def is_unconnected(v: Dict[str, Any]) -> bool:
    return v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"


def group_unconnected_by_net(
    unconnected: Iterable[Dict[str, Any]], top: Optional[int] = None
) -> Dict[str, int]:
    """``{net: count}``, largest first (``top`` keeps the largest ``top`` nets)."""
    counts: Dict[str, int] = {}
    for v in unconnected:
        net = violation_net(v)
        counts[net] = counts.get(net, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return dict(ordered[:top] if top is not None else ordered)


def pair_line(v: Dict[str, Any], width: int = 48) -> str:
    """``NET  <item a> (x, y) -> <item b> (x, y)`` for a missing connection."""
    items = (v.get("items") or [])[:2]
    parts = []
    for it in items:
        p = item_pos(it)
        desc = it.get("description", "")[:width]
        parts.append(f"{desc} ({_r(p[0])}, {_r(p[1])})" if p else desc)
    return f"{violation_net(v)}: " + " -> ".join(parts)


def pair_lines(unconnected: Sequence[Dict[str, Any]], n: int) -> List[str]:
    return [pair_line(v) for v in unconnected[: max(0, n)]]


# ---------------------------------------------------------------------------
# Pour-dependent classification
# ---------------------------------------------------------------------------


@dataclass
class PourContext:
    """What the classifier knows about the board (all optional).

    * ``zone_layers``: net -> copper layer names holding a zone of that net;
    * ``unfilled_layers``: net -> layers where that net's zone is not filled;
    * ``pad_pitch``: (ref, pad number) -> centre distance to the nearest other pad of the same
      footprint (mm);
    * ``zones_refilled``: DRC refilled zones first, so saved fill state does not matter;
    * ``outer_layers``: names of the outer copper layers (user names included).
    """

    zone_layers: Dict[str, Set[str]] = field(default_factory=dict)
    unfilled_layers: Dict[str, Set[str]] = field(default_factory=dict)
    pad_pitch: Dict[Tuple[str, str], float] = field(default_factory=dict)
    zones_refilled: bool = False
    outer_layers: Set[str] = field(default_factory=lambda: set(OUTER_LAYERS))
    known_board: bool = True


def _net_matches(net: str, names: Iterable[str]) -> bool:
    for name in names:
        if net == name or net.endswith("/" + str(name).lstrip("/")):
            return True
    return False


def is_pour_net(net: str, ctx: Optional[PourContext], pour_nets: Optional[Sequence[str]]) -> bool:
    """Explicit ``pour_nets`` win; otherwise nets with a copper zone, and ground-like names."""
    if not net or net == "?":
        return False
    if pour_nets:
        return _net_matches(net, pour_nets)
    if ctx is not None and net in ctx.zone_layers:
        return True
    return bool(_GROUNDISH.match(net))


def classify_one(
    v: Dict[str, Any],
    ctx: Optional[PourContext] = None,
    pour_nets: Optional[Sequence[str]] = None,
    fine_pitch_mm: float = DEFAULT_FINE_PITCH_MM,
    bridge_mm: float = DEFAULT_POUR_BRIDGE_MM,
) -> Optional[str]:
    """Why a missing connection is pour-dependent (a short reason), or None when it is real.

    Pour-dependent means all of:

    1. its net is a pour net (``pour_nets``, else a net with a copper zone or a ground name);
    2. both ends share an outer copper layer (a PTH pad or through via counts for both);
    3. the ends are at most ``bridge_mm`` apart (a local pour bridges them);
    4. at least one end is a fine-pitch pad (nearest pad of its footprint <= ``fine_pitch_mm``;
       ``fine_pitch_mm <= 0`` drops this condition), where a via or stub is not the fix;
    5. that net has no filled pour on the shared outer layer: missing, or unfilled when DRC
       did not refill zones. A pour that is there and filled but still does not connect the
       pad is a real problem.
    """
    net = violation_net(v)
    if not is_pour_net(net, ctx, pour_nets):
        return None
    items = (v.get("items") or [])[:2]
    if len(items) < 2:
        return None
    outer = ctx.outer_layers if ctx is not None else set(OUTER_LAYERS)
    shared: Optional[Set[str]] = None
    for it in items:
        desc = it.get("description", "")
        if desc.startswith("Zone"):
            layers = item_layers(desc)
            if layers and set(layers) & outer:
                return None  # an outer pour is already part of this gap
        layers = item_layers(desc)
        on = set(outer) if layers is None else set(layers) & outer
        shared = on if shared is None else shared & on
    if not shared:
        return None
    pa, pb = item_pos(items[0]), item_pos(items[1])
    if pa and pb and math.hypot(pa[0] - pb[0], pa[1] - pb[1]) > bridge_mm:
        return None
    if fine_pitch_mm > 0:
        pitches = []
        for it in items:
            pad = parse_pad(it.get("description", ""))
            if pad and ctx is not None:
                pitch = ctx.pad_pitch.get(pad)
                if pitch is not None:
                    pitches.append(pitch)
        if not pitches or min(pitches) > fine_pitch_mm + 1e-9:
            return None
    reasons = []
    for layer in sorted(shared):
        if ctx is None or not ctx.known_board:
            reasons.append(f"no {layer} pour known")
            continue
        zones = ctx.zone_layers.get(net, set())
        if layer not in zones:
            reasons.append(f"no {net} pour on {layer}")
        elif not ctx.zones_refilled and layer in ctx.unfilled_layers.get(net, set()):
            reasons.append(f"{net} pour on {layer} unfilled")
    if not reasons:
        return None
    return "; ".join(reasons)


def classify_unconnected(
    unconnected: Sequence[Dict[str, Any]],
    ctx: Optional[PourContext] = None,
    pour_nets: Optional[Sequence[str]] = None,
    fine_pitch_mm: float = DEFAULT_FINE_PITCH_MM,
    bridge_mm: float = DEFAULT_POUR_BRIDGE_MM,
) -> Tuple[List[Tuple[Dict[str, Any], str]], List[Dict[str, Any]]]:
    """Split missing connections into (pour-dependent with reasons, real leftovers)."""
    pour: List[Tuple[Dict[str, Any], str]] = []
    real: List[Dict[str, Any]] = []
    for v in unconnected:
        reason = classify_one(v, ctx, pour_nets, fine_pitch_mm, bridge_mm)
        if reason:
            pour.append((v, reason))
        else:
            real.append(v)
    return pour, real


def nearest_pitch(points: Sequence[Tuple[str, float, float]]) -> Dict[str, float]:
    """Pad number -> distance to the nearest other pad (points = (number, x mm, y mm))."""
    out: Dict[str, float] = {}
    for i, (num, x, y) in enumerate(points):
        best = math.inf
        for j, (_, x2, y2) in enumerate(points):
            if i == j:
                continue
            d = math.hypot(x - x2, y - y2)
            if 1e-6 < d < best:
                best = d
        if best < math.inf:
            prev = out.get(num)
            out[num] = best if prev is None else min(prev, best)
    return out


def collect_pour_context(
    board: Any,
    unconnected: Sequence[Dict[str, Any]] = (),
    zones_refilled: bool = False,
    nm_per_mm: float = 1e6,
) -> Optional[PourContext]:
    """Zones per net/layer and pad pitches of the footprints named by ``unconnected``.

    Duck-typed over pcbnew (``Zones()``, ``GetLayerName``, ``FindFootprintByReference``,
    ``Pads()``); returns None when the board cannot be read.
    """
    if board is None:
        return None
    ctx = PourContext(zones_refilled=zones_refilled)
    try:

        def names(lid: int) -> List[str]:
            out = []
            try:
                out.append(str(board.GetLayerName(lid)))
            except Exception:
                pass
            try:
                out.append(str(board.GetStandardLayerName(lid)))
            except Exception:
                pass
            return [n for n in out if n]

        try:
            import pcbnew  # noqa: WPS433 - optional, only for the outer-layer ids

            for lid in (pcbnew.F_Cu, pcbnew.B_Cu):
                if isinstance(lid, int):
                    ctx.outer_layers.update(names(lid))
        except Exception:
            pass
        for z in board.Zones():
            if z.GetIsRuleArea():
                continue
            net = str(z.GetNetname() or "")
            if not net:
                continue
            filled = True
            try:
                filled = bool(z.IsFilled())
            except Exception:
                pass
            for lid in z.GetLayerSet().Seq():
                for name in names(int(lid)):
                    ctx.zone_layers.setdefault(net, set()).add(name)
                    if not filled:
                        ctx.unfilled_layers.setdefault(net, set()).add(name)
        refs = set()
        for v in unconnected:
            for it in (v.get("items") or [])[:2]:
                pad = parse_pad(it.get("description", ""))
                if pad:
                    refs.add(pad[0])
        for ref in sorted(refs):
            fp = board.FindFootprintByReference(ref)
            if fp is None:
                continue
            pts = []
            for pad in fp.Pads():
                pos = pad.GetPosition()
                pts.append((str(pad.GetNumber()), pos.x / nm_per_mm, pos.y / nm_per_mm))
            for num, pitch in nearest_pitch(pts).items():
                ctx.pad_pitch[(ref, num)] = round(pitch, 4)
    except Exception:
        return None
    return ctx


# ---------------------------------------------------------------------------
# One-call summary
# ---------------------------------------------------------------------------


def summarize_unconnected(
    unconnected: Sequence[Dict[str, Any]],
    ctx: Optional[PourContext] = None,
    pour_nets: Optional[Sequence[str]] = None,
    fine_pitch_mm: float = DEFAULT_FINE_PITCH_MM,
    bridge_mm: float = DEFAULT_POUR_BRIDGE_MM,
    list_pairs: int = 0,
    top_nets: Optional[int] = 15,
    is_cross: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Dict[str, Any]:
    """``{total, realOpens, crossesBoards:{count, byNet?}, byNet, real:{count, byNet},
    pourDependent:{count, byNet, reasons}, pairs?}``.

    ``is_cross`` tells a missing connection between two board outlines of a panel (a cable
    net, MCP_ISSUES #70; ``utils.board_outlines``): those are counted in ``crossesBoards`` and
    left out of ``realOpens`` (= total - crossesBoards, the keep rule's number) and of the
    real/pour-dependent split. ``byNet`` maps keep the ``top_nets`` largest nets (None: all).
    ``pairs`` lists the first ``list_pairs`` *real* missing connections as text lines, signal
    nets before pour nets.
    """
    cross: List[Dict[str, Any]] = []
    rest: List[Dict[str, Any]] = list(unconnected)
    if is_cross is not None:
        cross = [v for v in unconnected if is_cross(v)]
        rest = [v for v in unconnected if not any(v is c for c in cross)]
    pour, real = classify_unconnected(rest, ctx, pour_nets, fine_pitch_mm, bridge_mm)
    by_net = group_unconnected_by_net(unconnected)
    out: Dict[str, Any] = {
        "total": len(unconnected),
        "realOpens": len(unconnected) - len(cross),
        "crossesBoards": {"count": len(cross)},
        "byNet": dict(list(by_net.items())[:top_nets] if top_nets else by_net.items()),
    }
    if cross:
        out["crossesBoards"]["byNet"] = group_unconnected_by_net(cross, top_nets)
        out["crossesBoards"][
            "note"
        ] = "missing connections between board outlines: open by design (a cable joins them)"
    if top_nets and len(by_net) > top_nets:
        out["netsOmitted"] = len(by_net) - top_nets
    out["real"] = {"count": len(real), "byNet": group_unconnected_by_net(real, top_nets)}
    pour_part: Dict[str, Any] = {
        "count": len(pour),
        "byNet": group_unconnected_by_net([v for v, _ in pour], top_nets),
    }
    if pour:
        reasons: Dict[str, int] = {}
        for _, why in pour:
            reasons[why] = reasons.get(why, 0) + 1
        pour_part["reasons"] = dict(sorted(reasons.items(), key=lambda kv: -kv[1])[:5])
    out["pourDependent"] = pour_part
    if list_pairs:
        # Signal nets first: ground/plane gaps are usually closed by vias or pours later.
        ordered = sorted(real, key=lambda v: is_pour_net(violation_net(v), ctx, pour_nets))
        out["pairs"] = pair_lines(ordered, list_pairs)
        if len(real) > list_pairs:
            out["pairsOmitted"] = len(real) - list_pairs
    return out


def summarize_report(
    report: Any,
    region: Any = None,
    limit: Optional[int] = 20,
    per_type: Optional[int] = None,
    list_pairs: int = 0,
    ctx: Optional[PourContext] = None,
    pour_nets: Optional[Sequence[str]] = None,
    fine_pitch_mm: float = DEFAULT_FINE_PITCH_MM,
    bridge_mm: float = DEFAULT_POUR_BRIDGE_MM,
    severity: Optional[str] = None,
) -> Dict[str, Any]:
    """The whole per-region summary of a kicad-cli DRC report (dict, JSON text or path).

    Equivalent of the original ``drc_sum.py``: unconnected count by net, error counts by type,
    the first errors with their items, and the first ``list_pairs`` real missing connections.
    """
    data = load_report(report)
    box = parse_region_spec(region)
    entries = [e for e in report_entries(data) if in_region(e, box)]
    if severity:
        entries = [e for e in entries if e.get("severity", "error") == severity]
    unconnected = [e for e in entries if is_unconnected(e)]
    others = [e for e in entries if not is_unconnected(e)]
    by_sev: Dict[str, int] = {"error": 0, "warning": 0, "info": 0}
    for e in entries:
        sev = e.get("severity", "error")
        by_sev[sev] = by_sev.get(sev, 0) + 1
    out: Dict[str, Any] = {
        "total": len(entries),
        "bySeverity": by_sev,
        "byType": by_type_summary(others, limit, per_type),
        "unconnected": summarize_unconnected(
            unconnected, ctx, pour_nets, fine_pitch_mm, bridge_mm, list_pairs
        ),
    }
    if box is not None:
        out["region"] = region_as_dict(box) if not isinstance(region, str) else region
    return out
