"""What-if placement: probe, relocate and nudge parts in seconds (BC_Player wishlist
"Workflow speed" #1 and #2, wishlist #17).

* ``placement_probe(moves)`` -- dry-run what-if for candidate moves, no routing: per pad
  the free escape directions, local congestion (demand / capacity of the routing
  channels around the part), airwire length before / after, courtyard, keep-out and
  copper conflicts. Nothing is written.
* ``relocate_part(ref, near?)`` -- copper-aware spots (free_spot.py's ``free_spots``)
  and trial routing (``try_spots``): for each spot rip the part's pad stubs, move it,
  route each pad through the dispatcher (route_connection), measure, undo; keep the best
  spot only when the board got better. A spot whose pads short or come too close to
  other-net copper is rejected even when it lowers the open count (a pad on an old stub
  shorts two nets and *removes* an open).
* ``nudge(refs, dx, dy, rotation?)`` -- one transaction: move the parts, rip the copper
  of their pad nets near them (+ other-net copper within ``ripRadius``), re-route those
  nets (route_connection or route_nets), check locally (opens from KiCad's connectivity,
  shorts / clearance / courtyards around the change, or a full DRC), keep only when
  opens and errors did not rise.

All placement geometry is the one model of ``utils.part_geometry``. Sub-steps run
through the interface's dispatcher like Code Mode does; their per-call auto-saves are
deferred to this command's own save.
"""

from __future__ import annotations

import logging
import math
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from commands import crystal_check, pin_swap_direct
from commands import placement_spots as ps
from utils import part_geometry as pgm
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

NM = 1_000_000.0
DIRS = {
    "E": (1.0, 0.0),
    "NE": (0.7071, -0.7071),
    "N": (0.0, -1.0),
    "NW": (-0.7071, -0.7071),
    "W": (-1.0, 0.0),
    "SW": (-0.7071, 0.7071),
    "S": (0.0, 1.0),
    "SE": (0.7071, 0.7071),
}
KEEP_RULES = ("notWorse", "fewerOpens", "always")


def _fail(message: str, details: Any = None, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    out.update(extra)
    return out


def _r(v: float, n: int = 3) -> float:
    return round(float(v), n)


def plane_nets(board: Any) -> Set[str]:
    out = set()
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea() and z.GetNetname():
                out.add(z.GetNetname())
        except Exception:
            continue
    return out


def plane_layer(board: Any, net: str) -> Optional[str]:
    """An inner layer holding a zone of ``net`` (the plane a pad can drop a via to)."""
    import pcbnew

    best = None
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or z.GetNetname() != net:
                continue
            for lid in z.GetLayerSet().CuStack():
                name = board.GetLayerName(lid)
                if lid not in (pcbnew.F_Cu, pcbnew.B_Cu):
                    return name
                best = best or name
        except Exception:
            continue
    return best


def unconnected(board: Any) -> int:
    board.BuildConnectivity()
    return int(board.GetConnectivity().GetUnconnectedCount(False))


# ============================================================================ moves


def parse_moves(board: Any, moves: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """[{ref, x?, y?, dx?, dy?, rotation?, dRotation?, side?}] -> resolved targets."""
    if isinstance(moves, dict):
        moves = [dict(v, ref=k) for k, v in moves.items() if isinstance(v, dict)]
    if not isinstance(moves, list) or not moves:
        return [], ["moves must be a non-empty list of {ref, x?, y?, dx?, dy?, rotation?}"]
    out, errors = [], []
    for i, m in enumerate(moves):
        if not isinstance(m, dict):
            errors.append(f"moves[{i}] must be an object")
            continue
        ref = m.get("ref") or m.get("reference")
        fp = board.FindFootprintByReference(str(ref)) if ref else None
        if fp is None:
            errors.append(f"moves[{i}]: footprint {ref!r} not found")
            continue
        if all(m.get(k) is None for k in ("x", "y", "dx", "dy", "rotation", "dRotation", "side")):
            errors.append(
                f"moves[{i}] ({ref}): nothing to change: give x, y, dx, dy, rotation, "
                "dRotation or side"
            )
            continue
        p = fp.GetPosition()
        cx, cy = p.x / NM, p.y / NM
        try:
            x = float(m["x"]) if m.get("x") is not None else cx
            y = float(m["y"]) if m.get("y") is not None else cy
            x += float(m.get("dx") or 0.0)
            y += float(m.get("dy") or 0.0)
            rot = m.get("rotation")
            rot = float(rot) if rot is not None else float(fp.GetOrientationDegrees())
            rot += float(m.get("dRotation") or 0.0)
        except (TypeError, ValueError) as exc:
            errors.append(f"moves[{i}] ({ref}): {exc}")
            continue
        side = m.get("side")
        if side is not None:
            side = {"top": "F", "front": "F", "f": "F", "f.cu": "F", "bottom": "B",
                    "back": "B", "b": "B", "b.cu": "B"}.get(str(side).lower())  # fmt: skip
            if side is None:
                errors.append(f"moves[{i}] ({ref}): side must be top or bottom")
                continue
        out.append({"ref": str(ref), "x": x, "y": y, "rotation": rot % 360.0, "side": side,
                    "label": m.get("label")})  # fmt: skip
    return out, errors


def _pads_by_net(board: Any, skip: Set[str]) -> Dict[str, List[Tuple[str, float, float]]]:
    out: Dict[str, List[Tuple[str, float, float]]] = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pad in fp.Pads():
            net = pad.GetNetname()
            if net and net not in skip and not net.startswith("unconnected-"):
                q = pad.GetPosition()
                out.setdefault(net, []).append((ref, q.x / NM, q.y / NM))
    return out


def airwire_mm(part: pgm.PartGeom, by_net, max_pads: int = 64) -> float:
    """Sum over the part's pads of the distance to the nearest same-net pad elsewhere."""
    total = 0.0
    for pad in part.pads:
        others = [q for q in by_net.get(pad.net, []) if q[0] != part.ref]
        if not others or len(others) > max_pads:
            continue
        total += min(math.hypot(q[1] - pad.x, q[2] - pad.y) for q in others)
    return total


# ============================================================================ escapes / congestion


def _net_width(rules: Any, net: str) -> float:
    try:
        return float(rules.for_net(net)["track_width"])
    except Exception:
        return 0.2


def pad_escapes(
    part: pgm.PartGeom,
    copper: pgm.CopperIndex,
    others_pads: Sequence[Tuple[str, str, str, Any]],
    clearance,
    rules: Any,
    reach: float = 1.0,
    skip_nets: Set[str] = frozenset(),  # type: ignore[assignment]
) -> List[Dict[str, Any]]:
    """Per pad, the free escape directions: a track of the net's width leaving the pad
    edge for ``reach`` mm in one of 8 directions, clear of other-net copper and of the
    part's own other-net pads."""
    rows = []
    for pad in part.pads:
        if not pad.net or pad.net in skip_nets or pad.net.startswith("unconnected-"):
            continue
        layer, geom = next(iter(pad.layers.items()), (None, None))
        if geom is None:
            continue
        half = _net_width(rules, pad.net) / 2.0
        x0, y0, x1, y1 = geom.bounds
        r_pad = max(x1 - x0, y1 - y0) / 2.0
        free = []
        for name, (ux, uy) in DIRS.items():
            a = (pad.x, pad.y)
            b = (pad.x + ux * (r_pad + reach), pad.y + uy * (r_pad + reach))
            lane = pgm.LineString([a, b]).buffer(half, 8).difference(geom)
            if lane.is_empty:
                free.append(name)
                continue
            blocked = False
            for it in copper.near(lane, layer, 0.5):
                if it["net"] == pad.net and pad.net:
                    continue
                c = clearance(pad.net, it["net"])
                if lane.distance(it["geom"]) < c - 1e-6:
                    blocked = True
                    break
            if not blocked:
                for oref, onum, onet, ogeom in others_pads:
                    if onet == pad.net and onet:
                        continue
                    if lane.distance(ogeom) < clearance(pad.net, onet) - 1e-6:
                        blocked = True
                        break
            if not blocked:
                free.append(name)
        rows.append({"pad": pad.num, "net": pad.net, "free": len(free), "dirs": free})
    return rows


def congestion(
    part: pgm.PartGeom,
    copper: pgm.CopperIndex,
    layers: Sequence[str],
    by_net,
    clearance: float,
    width: float,
    window_mm: float,
    skip_nets: Set[str],
) -> Dict[str, Any]:
    """Demand / capacity of the routing channels around the part.

    The window is the courtyard's bbox grown by ``window_mm``. Capacity: per copper layer,
    the length of the window's boundary not covered by copper (other parts' pads,
    tracks, vias) divided by the track pitch (width + clearance). Demand: the part's
    connections that leave the window (its pads' links to the nearest same-net pad
    outside), plus the tracks already crossing the boundary."""
    geom = part.outline()
    if geom is None:
        return {}
    x0, y0, x1, y1 = geom.bounds
    win = pgm.box(x0 - window_mm, y0 - window_mm, x1 + window_mm, y1 + window_mm)
    ring = win.exterior
    pitch = max(width + clearance, 0.05)
    capacity = 0.0
    used = 0
    for layer in layers:
        hits = [it for it in copper.near(ring.buffer(0.01), layer, 0.0)]
        covered = pgm.unary_union(
            [it["geom"].buffer(clearance / 2.0) for it in hits if it["geom"].intersects(ring.buffer(0.01))]
        ) if hits else None  # fmt: skip
        free_len = ring.length - (ring.intersection(covered).length if covered is not None else 0.0)
        capacity += max(free_len, 0.0) / pitch
        used += sum(1 for it in hits if it["kind"] in ("track", "arc"))
    demand = 0
    for pad in part.pads:
        if not pad.net or pad.net in skip_nets:
            continue
        others = [q for q in by_net.get(pad.net, []) if q[0] != part.ref]
        if not others:
            continue
        q = min(others, key=lambda q: math.hypot(q[1] - pad.x, q[2] - pad.y))
        if not win.contains(pgm.Point(q[1], q[2])):
            demand += 1
    total = demand + used
    return {
        "windowMm": [_r(v, 2) for v in win.bounds],
        "capacity": int(capacity),
        "demand": demand,
        "tracksCrossing": used,
        "ratio": _r(total / capacity, 2) if capacity > 0 else None,
    }


# ============================================================================ local check


def local_violations(
    board: Any,
    box: Tuple[float, float, float, float],
    focus_uuids: Set[str],
    focus_refs: Set[str],
    focus_nets: Set[str],
    clearance,
) -> Dict[str, Any]:
    """Shorts and clearance violations inside ``box`` that involve a focus item (an item
    the change touched: given uuids, the pads of given refs, copper of given nets)."""
    idx = pgm.CopperIndex(board, region=box)
    seen: Set[frozenset] = set()
    shorts, clear = [], []

    def ident(it: Dict[str, Any]) -> str:
        return it.get("uuid") or it.get("ref") or ""

    def owner(it: Dict[str, Any]) -> str:
        return (it.get("ref") or "").split(".")[0]

    for it in idx.items:
        is_focus = (
            (it.get("uuid") and it["uuid"] in focus_uuids)
            or (owner(it) in focus_refs)
            or (it["net"] and it["net"] in focus_nets)
        )
        if not is_focus:
            continue
        for ot in idx.near(it["geom"], it["layer"], 0.6):
            if ot is it:
                continue
            if it["net"] == ot["net"] and (it["net"] or it["kind"] != "pad"):
                continue
            if not it["net"] and not ot["net"]:
                continue
            if it.get("ref") and ot.get("ref") and owner(it) == owner(ot):
                continue  # the footprint's own pads
            key = frozenset((ident(it), ident(ot)))
            if key in seen:
                continue
            d = it["geom"].distance(ot["geom"])
            c = clearance(it["net"], ot["net"])
            if d >= c - 1e-4:
                continue
            seen.add(key)
            row = {
                "a": it.get("ref") or f"{it['kind']} {it['uuid'][:8]}",
                "b": ot.get("ref") or f"{ot['kind']} {ot['uuid'][:8]}",
                "nets": [it["net"], ot["net"]],
                "layer": it["layer"],
                "gapMm": _r(d),
            }
            (shorts if d <= 1e-6 else clear).append(row)
    return {"shorts": len(shorts), "clearance": len(clear), "items": (shorts + clear)[:10]}


# ============================================================================ transaction


class _Txn:
    """Undo for a what-if: footprint poses and every track / arc / via, by data."""

    def __init__(self, iface: Any, refs: Iterable[str]):
        self.iface = iface
        board = iface.board
        self.poses = {}
        for ref in refs:
            fp = board.FindFootprintByReference(ref)
            p = fp.GetPosition()
            self.poses[ref] = (int(p.x), int(p.y), fp.GetOrientationDegrees(), pgm.fp_side(fp))
        self.tracks = {self._uuid(t): self._data(board, t) for t in board.GetTracks()}

    @staticmethod
    def _uuid(t: Any) -> str:
        return t.m_Uuid.AsString()

    @staticmethod
    def _data(board: Any, t: Any) -> Dict[str, Any]:
        import pcbnew

        kind = t.Type()
        d: Dict[str, Any] = {
            "net": t.GetNetname(),
            "locked": bool(t.IsLocked()),
            "start": (t.GetStart().x, t.GetStart().y),
            "end": (t.GetEnd().x, t.GetEnd().y),
        }
        if kind == getattr(pcbnew, "PCB_VIA_T", -1):
            d["kind"] = "via"
            try:
                d["width"] = t.GetWidth(pcbnew.F_Cu)
            except TypeError:
                d["width"] = t.GetWidth()
            d["drill"] = t.GetDrillValue()
            d["top"], d["bottom"] = t.TopLayer(), t.BottomLayer()
            d["viaType"] = t.GetViaType()
        else:
            d["kind"] = "arc" if kind == getattr(pcbnew, "PCB_ARC_T", -2) else "track"
            d["width"] = t.GetWidth()
            d["layer"] = t.GetLayer()
            if d["kind"] == "arc":
                d["mid"] = (t.GetMid().x, t.GetMid().y)
        return d

    @staticmethod
    def _make(board: Any, d: Dict[str, Any]) -> Any:
        import pcbnew

        V = pcbnew.VECTOR2I
        if d["kind"] == "via":
            t = pcbnew.PCB_VIA(board)
            t.SetPosition(V(*d["start"]))
            t.SetViaType(d["viaType"])
            t.SetLayerPair(d["top"], d["bottom"])
            try:
                t.SetWidth(pcbnew.F_Cu, d["width"])
            except TypeError:
                t.SetWidth(d["width"])
            t.SetDrill(d["drill"])
        elif d["kind"] == "arc":
            t = pcbnew.PCB_ARC(board)
            t.SetStart(V(*d["start"]))
            t.SetMid(V(*d["mid"]))
            t.SetEnd(V(*d["end"]))
            t.SetWidth(d["width"])
            t.SetLayer(d["layer"])
        else:
            t = pcbnew.PCB_TRACK(board)
            t.SetStart(V(*d["start"]))
            t.SetEnd(V(*d["end"]))
            t.SetWidth(d["width"])
            t.SetLayer(d["layer"])
        net = board.FindNet(d["net"]) if d["net"] else None
        if net is not None:
            t.SetNet(net)
        board.Add(t)
        if d["locked"]:
            t.SetLocked(True)
        return t

    def diff(self) -> Tuple[List[str], List[str]]:
        """(added uuids, removed uuids) since the snapshot."""
        now = {self._uuid(t) for t in self.iface.board.GetTracks()}
        added = sorted(now - set(self.tracks))
        removed = sorted(set(self.tracks) - now)
        return added, removed

    def undo(self) -> None:
        from utils.board_items import delete_board_item

        import pcbnew

        board = self.iface.board
        added, removed = self.diff()
        if added:
            want = set(added)
            for t in list(board.GetTracks()):
                if self._uuid(t) in want:
                    delete_board_item(board, t)
        for u in removed:
            self._make(board, self.tracks[u])
        for ref, (x, y, rot, side) in self.poses.items():
            fp = board.FindFootprintByReference(ref)
            if fp is None:
                continue
            if pgm.fp_side(fp) != side:
                pgm.flip(fp)
            fp.SetPosition(pcbnew.VECTOR2I(x, y))
            fp.SetOrientationDegrees(rot)
        # recreated items get new uuids: the next diff is against this state
        self.tracks = {self._uuid(t): self._data(board, t) for t in board.GetTracks()}
        board.BuildConnectivity()


@contextmanager
def deferred_saves(iface: Any):
    """Sub-commands' per-call auto-saves are skipped; this command saves once."""
    had = "_auto_save_board" in vars(iface)
    previous = vars(iface).get("_auto_save_board")
    iface._auto_save_board = lambda: {"saved": True, "deferred": True}
    try:
        yield
    finally:
        if had:
            iface._auto_save_board = previous
        else:
            try:
                del iface._auto_save_board
            except AttributeError:
                pass


# ============================================================================ the commands


class WhatIfCommands:
    """``placement_probe``, ``relocate_part``, ``nudge`` (``iface``: the KiCADInterface)."""

    def __init__(self, iface: Any):
        self.iface = iface

    @property
    def board(self) -> Any:
        return getattr(self.iface, "board", None)

    def _call(self, name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            r = self.iface.handle_command(name, dict(params))
        except Exception as exc:  # the dispatcher catches; be safe anyway
            return {"success": False, "message": f"{name}: {type(exc).__name__}: {exc}"}
        return r if isinstance(r, dict) else {"success": True, "value": r}

    def _rules(self):
        try:
            from utils.copper_geometry import Rules

            return Rules(self.board)
        except Exception:
            return None

    # ------------------------------------------------------------------ board checks

    def check_crystal(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded")
        return crystal_check.check_crystal(self.board, params)

    def swap_pins(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded")
        return pin_swap_direct.swap_pins(self.board, params)

    # ------------------------------------------------------------------ probe

    def placement_probe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded")
        if not pgm.available():
            return _fail("placement_probe needs shapely: pip install shapely")
        t0 = time.time()
        raw = params.get("moves") or params.get("candidates")
        moves, errors = parse_moves(board, raw)
        if errors:
            return _fail(f"{len(errors)} invalid move(s)", errors)
        combined = bool(params.get("combined", False))
        reach = float(params.get("escapeMm", 1.0))
        window = float(params.get("windowMm", 2.0))
        gap = float(params.get("margin", 0.0))
        cu_clear = params.get("copperClearanceMm")
        planes = plane_nets(board) if params.get("skipPlaneNets", True) else set()
        refs = sorted({m["ref"] for m in moves})
        xs = [m["x"] for m in moves] + [
            board.FindFootprintByReference(r).GetPosition().x / NM for r in refs
        ]
        ys = [m["y"] for m in moves] + [
            board.FindFootprintByReference(r).GetPosition().y / NM for r in refs
        ]
        pad = 15.0 + window
        region = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
        bases = {r: ps.footprint_part(board, r) for r in refs}
        # the moved parts' own stubs (a move rips them) are not obstacles
        own_stubs: Set[str] = set()
        if params.get("ignoreOwnStubs", True):
            stubs, _pn, _on = self._rip_plan(
                refs, bases, bases, 0.0, float(params.get("stubMm", 3.0)), planes
            )
            own_stubs = {t.m_Uuid.AsString() for t in stubs}
        ctx = ps.SpotContext(
            board,
            exclude_refs=refs,
            gap=gap,
            copper_clearance=float(cu_clear) if cu_clear is not None else None,
            copper_region=region,
            copper_exclude_uuids=own_stubs,
        )
        rules = self._rules()
        clr = ctx.clearance()
        default_clr = pgm.default_clearance(board)
        default_w = float(rules.default["track_width"]) if rules is not None else 0.2
        by_net = _pads_by_net(board, planes)
        sides = {}
        for m in moves:
            if m["side"] and m["side"] != bases[m["ref"]].side:
                sides[m["ref"]] = m["side"]
        flipped = {r: ps.footprint_part(board, r, s) for r, s in sides.items()}
        copper = ctx.copper()

        groups: List[List[Dict[str, Any]]] = [moves] if combined else [[m] for m in moves]
        results = []
        for group in groups:
            placed: Dict[str, pgm.PartGeom] = {}
            for m in group:
                base = flipped.get(m["ref"]) if m["side"] else None
                base = base or bases[m["ref"]]
                placed[m["ref"]] = base.moved(m["x"], m["y"], m["rotation"])
            row: Dict[str, Any] = {
                "moves": [
                    {k: (_r(v, 4) if isinstance(v, float) else v) for k, v in m.items()
                     if v is not None and k != "label"}
                    for m in group
                ],
            }  # fmt: skip
            if group[0].get("label"):
                row["label"] = group[0]["label"]
            # airwires: pads of the moved parts at their new spots
            by_net_after = {n: [q for q in lst if q[0] not in placed] for n, lst in by_net.items()}
            for r, p in placed.items():
                for pd in p.pads:
                    if pd.net in by_net_after:
                        by_net_after[pd.net].append((r, pd.x, pd.y))
            before = sum(airwire_mm(bases[r], by_net) for r in placed)
            after = sum(airwire_mm(p, by_net_after) for p in placed.values())
            row["airwireMm"] = {"before": _r(before, 2), "after": _r(after, 2)}
            problems = 0
            per_part = []
            for r, p in placed.items():
                ev = ctx.evaluate(p, avoid_copper=True)
                # the other moved parts of a combined move are obstacles at their new spots
                for o, q in placed.items():
                    if o != r and pgm.pair_conflict(p, q, gap) is not None:
                        ev["courtyard"].append(o)
                        ev["ok"] = False
                own_pads = [
                    (o, pd.num, pd.net, g)
                    for o, q in placed.items()
                    if o != r
                    for pd in q.pads
                    for g in pd.layers.values()
                ]
                own_pads += [(r, pd.num, pd.net, g) for pd in p.pads for g in pd.layers.values()]
                esc = pad_escapes(p, copper, own_pads, clr, rules, reach, planes)
                boxed = [e for e in esc if e["free"] == 0]
                cong = congestion(
                    p, copper, p.pad_layers() or [pgm.outer_layer(p.side)], by_net,
                    default_clr, default_w, window, planes,
                )  # fmt: skip
                entry = {
                    "ref": r,
                    "courtyard": ev["courtyard"],
                    "copperConflicts": len(ev.get("copper") or []),
                    "copperSlackMm": ev.get("slackMm"),
                    "escapes": {
                        "pads": len(esc),
                        "boxed": [f"{r}.{e['pad']}" for e in boxed],
                        "minFree": min((e["free"] for e in esc), default=None),
                    },
                    "congestion": cong,
                }
                if ev["outsideBoard"]:
                    entry["outsideBoard"] = True
                if ev["keepouts"]:
                    entry["keepouts"] = ev["keepouts"]
                if ev.get("copper"):
                    entry["copper"] = ev["copper"][:3]
                if str(params.get("detail", "")).lower() == "full":
                    entry["escapes"]["perPad"] = esc
                problems += int(not ev["ok"]) + len(boxed)
                per_part.append(entry)
            row["parts"] = per_part
            row["ok"] = all(
                not e["courtyard"] and not e["copperConflicts"] and not e.get("outsideBoard")
                and not e.get("keepouts") for e in per_part
            )  # fmt: skip
            row["boxedPads"] = sum(len(e["escapes"]["boxed"]) for e in per_part)
            # a simple rank: legal first, then fewer boxed pads, then shorter airwires
            row["score"] = _r(
                (0 if row["ok"] else 1000) + 10 * row["boxedPads"] + after
                + sum(5 * (e["congestion"].get("ratio") or 0) for e in per_part), 2
            )  # fmt: skip
            results.append(row)
        order = sorted(range(len(results)), key=lambda i: results[i]["score"])
        for rank, i in enumerate(order, 1):
            results[i]["rank"] = rank
        best = results[order[0]] if results else None
        limit = resolve_limit(params)
        msg = f"Probed {len(results)} candidate(s) in {time.time() - t0:.2f} s"
        if best is not None:
            msg += (
                f"; best #{order[0] + 1}: {'legal' if best['ok'] else 'NOT legal'}, "
                f"{best['boxedPads']} boxed pad(s), airwires {best['airwireMm']['before']} -> "
                f"{best['airwireMm']['after']} mm"
            )
        out = {
            "success": True,
            "message": msg,
            "best": order[0] if results else None,
            "ownStubsIgnored": len(own_stubs),
            **summarize_items(results, limit, "candidates"),
            "seconds": _r(time.time() - t0, 2),
        }
        return out

    # ------------------------------------------------------------------ shared steps

    def _rip_plan(
        self,
        refs: Sequence[str],
        old_parts: Dict[str, pgm.PartGeom],
        new_parts: Dict[str, pgm.PartGeom],
        rip_radius: float,
        stub_mm: float,
        planes: Set[str],
        include_locked: bool = False,
    ) -> Tuple[List[Any], Set[str], Set[str]]:
        """(items to rip, pad nets to re-route, other nets to re-route).

        Pad nets: the chain of unlocked copper from each pad (old position) of the moved
        parts, followed through connected items of the net up to ``stub_mm`` from the pad.
        Other nets: unlocked copper within ``rip_radius`` of the moved pads (old and new
        positions)."""
        board = self.board
        cu = pgm.copper_layer_ids(board)
        items = list(board.GetTracks())
        # geometry per item (all copper layers it is on)
        geo: Dict[str, Tuple[Any, Any, str, Set[str], bool]] = {}
        import pcbnew

        via_t = getattr(pcbnew, "PCB_VIA_T", None)
        arc_t = getattr(pcbnew, "PCB_ARC_T", None)
        for t in items:
            u = t.m_Uuid.AsString()
            net = t.GetNetname() or ""
            if t.Type() == via_t:
                p = t.GetPosition()
                try:
                    w = t.GetWidth(pcbnew.F_Cu) / NM
                except TypeError:
                    w = t.GetWidth() / NM
                g = pgm.Point(p.x / NM, p.y / NM).buffer(w / 2.0, 12)
                layers = {name for lid, name in cu.items() if t.IsOnLayer(lid)}
            else:
                a, b = t.GetStart(), t.GetEnd()
                pts = [(a.x / NM, a.y / NM)]
                if t.Type() == arc_t:
                    m = t.GetMid()
                    pts.append((m.x / NM, m.y / NM))
                pts.append((b.x / NM, b.y / NM))
                line = pgm.LineString(pts) if pts[0] != pts[-1] else pgm.Point(pts[0])
                g = line.buffer(t.GetWidth() / NM / 2.0, 8)
                layers = {cu.get(t.GetLayer(), "")}
            geo[u] = (t, g, net, layers, bool(t.IsLocked()))
        by_net: Dict[str, List[str]] = {}
        for u, (_t, _g, net, _l, _lk) in geo.items():
            by_net.setdefault(net, []).append(u)
        rip: Dict[str, Any] = {}
        pad_nets: Set[str] = set()
        for ref in refs:
            for pad in old_parts[ref].pads:
                if not pad.net or pad.net.startswith("unconnected-"):
                    continue
                pad_nets.add(pad.net)
                centre = pgm.Point(pad.x, pad.y)
                frontier = [
                    u for u in by_net.get(pad.net, [])
                    if any(geo[u][1].distance(g) <= 1e-3 for ly, g in pad.layers.items()
                           if ly in geo[u][3])
                ]  # fmt: skip
                seen = set()
                while frontier:
                    u = frontier.pop()
                    if u in seen:
                        continue
                    seen.add(u)
                    t, g, net, layers, locked = geo[u]
                    if locked and not include_locked:
                        continue
                    if g.distance(centre) > stub_mm:
                        continue
                    rip[u] = t
                    for v in by_net.get(net, []):
                        if v not in seen and geo[v][3] & layers and geo[v][1].distance(g) <= 1e-3:
                            frontier.append(v)
        other_nets: Set[str] = set()
        if rip_radius > 0:
            zones = []
            for ref in refs:
                for part in (old_parts[ref], new_parts[ref]):
                    for pad in part.pads:
                        for ly, g in pad.layers.items():
                            zones.append((ly, g.buffer(rip_radius)))
            for u, (t, g, net, layers, locked) in geo.items():
                if u in rip or (locked and not include_locked) or net in planes:
                    continue
                if any(ly in layers and g.intersects(z) for ly, z in zones):
                    if net not in pad_nets:
                        other_nets.add(net)
                    rip[u] = t
        return list(rip.values()), pad_nets, other_nets

    def _reroute(
        self,
        refs: Sequence[str],
        pad_nets: Set[str],
        other_nets: Set[str],
        planes: Set[str],
        how: str,
        secs: float,
    ) -> Dict[str, Any]:
        """Route the moved parts' pads and the ripped nets through the dispatcher."""
        board = self.board
        log: Dict[str, Any] = {"routed": 0, "failed": [], "calls": 0}
        # plane-net pads: a via into the plane (or the nearest copper of the net)
        signal = sorted(n for n in (pad_nets | other_nets) if n not in planes)
        for ref in refs:
            fp = board.FindFootprintByReference(ref)
            for pad in fp.Pads():
                net = pad.GetNetname()
                if not net or net not in planes:
                    continue
                req: Dict[str, Any] = {"net": net, "from": {"ref": ref, "pad": str(pad.GetNumber())},
                                       "maxSeconds": secs}  # fmt: skip
                layer = plane_layer(board, net)
                if layer and layer not in ("F.Cu", "B.Cu"):
                    req["to"] = {"plane": layer}
                r = self._call("route_connection", req)
                log["calls"] += 1
                if r.get("success") and not r.get("alreadyConnected"):
                    log["routed"] += 1
                elif not r.get("success"):
                    log["failed"].append(f"{ref}.{pad.GetNumber()} ({net})")
                board = self.board
        if not signal:
            return log
        if how == "route_nets":
            r = self._call("route_nets", {"nets": signal, "maxSeconds": secs * max(1, len(signal))})
            log["calls"] += 1
            log["routeNets"] = {
                "success": bool(r.get("success")),
                "message": str(r.get("message") or "")[:200],
            }
            return log
        for net in signal:
            for _ in range(24):
                r = self._call("route_connection", {"net": net, "maxSeconds": secs})
                log["calls"] += 1
                if r.get("alreadyConnected") or r.get("crossesBoards"):
                    break
                if not r.get("success"):
                    log["failed"].append(net)
                    break
                log["routed"] += 1
        return log

    def _measure(
        self,
        refs: Sequence[str],
        nets: Set[str],
        focus_uuids: Set[str],
        box: Tuple[float, float, float, float],
        check: str,
        clr,
    ) -> Dict[str, Any]:
        board = self.board
        out: Dict[str, Any] = {"opens": unconnected(board)}
        loc = local_violations(board, box, focus_uuids, set(refs), nets, clr)
        out["shorts"] = loc["shorts"]
        out["clearance"] = loc["clearance"]
        if loc["items"]:
            out["violations"] = loc["items"][:5]
        parts = pgm.read_parts(board)
        ov = 0
        for r in refs:
            ov += len(pgm.conflicts_of(parts[r], list(parts.values())))
        out["courtyard"] = ov
        out["errors"] = out["shorts"] + out["clearance"] + ov
        if check == "drc":
            from utils import keep_rule

            path = None
            try:
                path = self.iface._current_board_path()
            except Exception:
                pass
            m = keep_rule.measure(board, path)
            out["drc"] = {k: m.get(k) for k in ("realOpens", "drcErrorCount")}
            if m.get("realOpens") is not None:
                out["opens"] = m["realOpens"]
            if m.get("drcErrorCount") is not None:
                out["errors"] = int(m["drcErrorCount"]) + ov
        return out

    @staticmethod
    def _keep(rule: str, before: Dict[str, Any], after: Dict[str, Any]) -> Tuple[bool, str]:
        if rule == "always":
            return True, "keepIf always"
        if after["errors"] > before["errors"]:
            return False, (
                f"errors rose {before['errors']} -> {after['errors']} (shorts "
                f"{before.get('shorts')} -> {after.get('shorts')}, clearance "
                f"{before.get('clearance')} -> {after.get('clearance')}, courtyard "
                f"{before.get('courtyard')} -> {after.get('courtyard')})"
            )
        if after["opens"] > before["opens"]:
            return False, f"opens rose {before['opens']} -> {after['opens']}"
        if rule == "fewerOpens" and after["opens"] >= before["opens"]:
            return False, f"opens did not fall ({before['opens']} -> {after['opens']})"
        return (
            True,
            f"opens {before['opens']} -> {after['opens']}, errors {before['errors']} -> {after['errors']}",
        )

    def _trial(
        self,
        txn: _Txn,
        moves: List[Dict[str, Any]],
        params: Dict[str, Any],
        before: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Move, rip, re-route, measure (the board keeps the result; txn.undo() reverts)."""
        import pcbnew

        board = self.board
        refs = [m["ref"] for m in moves]
        planes = plane_nets(board)
        rip_radius = float(params.get("ripRadius", 0.5))
        stub_mm = float(params.get("stubMm", 3.0))
        how = str(params.get("reroute") or "astar")
        secs = float(params.get("maxSeconds") or 15.0)
        check = str(params.get("check") or "local")
        clr = pgm.clearance_fn(board)
        old = {r: ps.footprint_part(board, r) for r in refs}
        new = {}
        for m in moves:
            base = ps.footprint_part(board, m["ref"], m["side"]) if m["side"] else old[m["ref"]]
            new[m["ref"]] = base.moved(m["x"], m["y"], m["rotation"])
        rip, pad_nets, other_nets = self._rip_plan(
            refs, old, new, rip_radius, stub_mm, planes, bool(params.get("ripLocked", False))
        )
        nets = pad_nets | other_nets
        geoms = [g for p in list(old.values()) + list(new.values()) for pd in p.pads
                 for g in pd.layers.values()]  # fmt: skip
        b = pgm.unary_union(geoms).bounds if geoms else (0, 0, 0, 0)
        margin = max(rip_radius, stub_mm) + 1.0
        box = (b[0] - margin, b[1] - margin, b[2] + margin, b[3] + margin)
        rip_uuids = {t.m_Uuid.AsString() for t in rip}
        if before is None:
            before = self._measure(refs, nets, rip_uuids, box, check, clr)
        from utils.board_items import delete_board_item

        for t in rip:
            delete_board_item(board, t)
        for m in moves:
            fp = board.FindFootprintByReference(m["ref"])
            if m["side"] and m["side"] != pgm.fp_side(fp):
                pgm.flip(fp)
            fp.SetPosition(pcbnew.VECTOR2I(int(round(m["x"] * NM)), int(round(m["y"] * NM))))
            fp.SetOrientationDegrees(m["rotation"])
        board.BuildConnectivity()
        route_log = self._reroute(refs, pad_nets, other_nets, planes, how, secs)
        added, _removed = txn.diff()
        # the new copper may reach outside the first box
        new_geo = [it for it in pgm.CopperIndex(self.board, pads=False).items
                   if it["uuid"] in set(added)]  # fmt: skip
        if new_geo:
            nb = pgm.unary_union([it["geom"] for it in new_geo]).bounds
            box = (min(box[0], nb[0] - 1), min(box[1], nb[1] - 1),
                   max(box[2], nb[2] + 1), max(box[3], nb[3] + 1))  # fmt: skip
        after = self._measure(refs, nets, set(added), box, check, clr)
        return {
            "before": before,
            "after": after,
            "ripped": len(rip),
            "added": len(added),
            "nets": sorted(nets),
            "route": route_log,
        }

    def _checkpoint(self, label: str) -> Optional[Dict[str, Any]]:
        try:
            from commands.checkpoints import create_checkpoint

            return create_checkpoint(self.iface, label)
        except Exception as exc:
            logger.warning(f"{label}: no checkpoint ({exc})")
            return None

    def _safe_revert(self, txn: _Txn, ckpt: Optional[Dict[str, Any]]) -> Optional[str]:
        try:
            txn.undo()
            return None
        except Exception as exc:
            logger.exception("what-if undo failed")
            if ckpt is None:
                return f"undo failed: {exc}"
            try:
                from commands.checkpoints import revert_checkpoint

                revert_checkpoint(self.iface, ckpt["id"])
                return None
            except Exception as exc2:
                return f"undo failed: {exc}; checkpoint revert failed: {exc2}"

    # ------------------------------------------------------------------ nudge

    def nudge(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded")
        if not pgm.available():
            return _fail("nudge needs shapely: pip install shapely")
        rule = str(params.get("keepIf") or "notWorse")
        if rule not in KEEP_RULES:
            return _fail(f"keepIf must be one of {', '.join(KEEP_RULES)}")
        if str(params.get("reroute") or "astar") not in ("astar", "route_nets"):
            return _fail("reroute must be 'astar' or 'route_nets'")
        raw = params.get("moves")
        if raw is None:
            refs = params.get("refs") or ([params["ref"]] if params.get("ref") else [])
            if isinstance(refs, str):
                refs = [refs]
            if not refs:
                return _fail("give refs (with dx, dy, rotation) or moves")
            raw = [
                {"ref": r, "dx": params.get("dx"), "dy": params.get("dy"),
                 "rotation": params.get("rotation"), "dRotation": params.get("dRotation"),
                 "side": params.get("side")}
                for r in refs
            ]  # fmt: skip
        moves, errors = parse_moves(board, raw)
        if errors:
            return _fail(f"{len(errors)} invalid move(s); nothing changed", errors)
        locked = [m["ref"] for m in moves if board.FindFootprintByReference(m["ref"]).IsLocked()]
        if locked and not params.get("includeLocked"):
            return _fail(f"locked part(s) {', '.join(locked)}: pass includeLocked to move them")
        t0 = time.time()
        dry = bool(params.get("dryRun", False))
        ckpt = self._checkpoint("nudge")
        txn = _Txn(self.iface, [m["ref"] for m in moves])
        with deferred_saves(self.iface):
            try:
                res = self._trial(txn, moves, params)
            except Exception as exc:
                logger.exception("nudge failed")
                err = self._safe_revert(txn, ckpt)
                return _fail(f"nudge failed and was reverted: {exc}", err, _skipAutoSave=False)
            kept, reason = self._keep(rule, res["before"], res["after"])
            if dry or not kept:
                err = self._safe_revert(txn, ckpt)
                if err:
                    res["revertError"] = err
        verb = "Would keep" if dry and kept else ("Kept" if kept else "Reverted")
        moved = ", ".join(
            f"{m['ref']} -> ({_r(m['x'], 3)}, {_r(m['y'], 3)}, {_r(m['rotation'], 1)})"
            for m in moves[:3]
        )
        b, a = res["before"], res["after"]
        out = {
            "success": True,
            "kept": bool(kept and not dry),
            "dryRun": dry,
            "message": f"{verb} nudge {moved}: {reason}",
            "keepIf": rule,
            "before": b,
            "after": a,
            "ripped": res["ripped"],
            "added": res["added"],
            "nets": res["nets"][:20],
            "route": res["route"],
            "seconds": _r(time.time() - t0, 2),
        }
        if ckpt:
            out["checkpoint"] = ckpt["id"]
        if res.get("revertError"):
            out["warnings"] = [res["revertError"]]
        if not (kept and not dry):
            # the board is back as it was; the sub-commands' saves were deferred
            out["_skipAutoSave"] = True
        return out

    # ------------------------------------------------------------------ relocate_part

    def relocate_part(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded")
        if not pgm.available():
            return _fail("relocate_part needs shapely: pip install shapely")
        ref = params.get("ref")
        fp = board.FindFootprintByReference(str(ref)) if ref else None
        if fp is None:
            return _fail(f"Footprint not found: {ref}")
        if fp.IsLocked() and not params.get("includeLocked"):
            return _fail(f"{ref} is locked: pass includeLocked to move it")
        rule = str(params.get("keepIf") or "fewerOpens")
        if rule not in ("fewerOpens", "notWorse"):
            return _fail("keepIf must be fewerOpens or notWorse")
        t0 = time.time()
        side = None
        if params.get("side"):
            side = {"top": "F", "bottom": "B", "front": "F", "back": "B"}.get(
                str(params["side"]).lower()
            )
        base = ps.footprint_part(board, str(ref), side)
        try:
            near, near_label = (
                ps.resolve_point(board, params["near"])
                if params.get("near") is not None
                else ((base.x, base.y), f"{ref}")
            )
        except ValueError as exc:
            return _fail(f"near: {exc}")
        radius = float(params.get("radius", 3.0))
        step = float(params.get("step", 0.1))
        rots = params.get("rotations")
        rotations = [float(r) for r in rots] if rots else [base.rot + 90 * k for k in range(4)]
        clearance = params.get("copperClearanceMm")
        top = max(1, int(params.get("top", 5)))
        region = (near[0] - radius - 10, near[1] - radius - 10,
                  near[0] + radius + 10, near[1] + radius + 10)  # fmt: skip
        ctx = ps.SpotContext(
            board,
            exclude_refs=[str(ref)],
            gap=float(params.get("margin", 0.0)),
            copper_clearance=float(clearance) if clearance is not None else None,
            copper_layers=base.pad_layers() or None,
            copper_region=region,
        )
        spots, stats = ps.search(
            ctx, base, near, radius=radius, step=step, rotations=rotations, avoid_copper=True,
            count=top, spread=float(params.get("spreadMm", 0.6)),
            max_seconds=float(params.get("searchSeconds", 20.0)),
        )  # fmt: skip
        reply: Dict[str, Any] = {
            "success": True,
            "ref": ref,
            "near": [_r(near[0], 3), _r(near[1], 3)],
            "search": stats,
        }
        if not spots:
            reply.update(
                kept=False,
                message=f"No copper-clear spot for {ref} within {radius} mm of {near_label}",
                _skipAutoSave=True,
            )
            return reply
        if params.get("dryRun") and params.get("routeTrials") is False:
            reply.update(kept=False, message=f"{len(spots)} spot(s) for {ref}", spots=spots,
                         _skipAutoSave=True)  # fmt: skip
            return reply
        ckpt = self._checkpoint(f"relocate_{ref}")
        txn = _Txn(self.iface, [str(ref)])
        trials = []
        base_measure = None
        with deferred_saves(self.iface):
            try:
                for s in spots:
                    move = {"ref": str(ref), "x": s["x"], "y": s["y"], "rotation": s["rotation"],
                            "side": side}  # fmt: skip
                    res = self._trial(txn, [move], params, before=None)
                    if base_measure is None:
                        base_measure = res["before"]
                    a = res["after"]
                    ok, why = self._keep(rule, res["before"], a)
                    trials.append(
                        dict(s, opens=a["opens"], errors=a["errors"], shorts=a["shorts"],
                             clearance=a["clearance"], courtyard=a["courtyard"],
                             items=res["added"], accepted=ok, reason=why,
                             failed=res["route"]["failed"][:4], _before=res["before"])  # fmt: skip
                    )
                    err = self._safe_revert(txn, ckpt)
                    if err:
                        return _fail(f"relocate_part: {err}", trials=trials)
                accepted = [t for t in trials if t["accepted"]]
                best = (
                    min(accepted, key=lambda t: (t["errors"], t["opens"], t["distanceMm"]))
                    if accepted
                    else None
                )
                applied = None
                if best is not None and not params.get("dryRun"):
                    move = {"ref": str(ref), "x": best["x"], "y": best["y"],
                            "rotation": best["rotation"], "side": side}  # fmt: skip
                    res = self._trial(txn, [move], params, before=best["_before"])
                    ok, why = self._keep(rule, best["_before"], res["after"])
                    if ok:
                        applied = res["after"]
                    else:
                        self._safe_revert(txn, ckpt)
            except Exception as exc:
                logger.exception("relocate_part failed")
                err = self._safe_revert(txn, ckpt)
                return _fail(f"relocate_part failed and was reverted: {exc}", err, trials=trials)
        limit = resolve_limit(params)
        for t in trials:
            t.pop("_before", None)
        reply.update(summarize_items(trials, limit, "trials"))
        reply["before"] = base_measure
        if applied is not None:
            reply.update(
                kept=True,
                applied={k: best[k] for k in ("x", "y", "rotation", "side")},
                after=applied,
                message=(
                    f"Moved {ref} to ({best['x']}, {best['y']}, {best['rotation']}): opens "
                    f"{base_measure['opens']} -> {applied['opens']}, errors "
                    f"{base_measure['errors']} -> {applied['errors']}"
                ),
            )
        else:
            why = (
                "dryRun"
                if params.get("dryRun") and best is not None
                else f"no spot made the board better ({trials[0]['reason'] if trials else ''})"
            )
            if params.get("dryRun") and best is not None:
                reply["best"] = {k: best[k] for k in ("x", "y", "rotation", "opens", "errors")}
            reply.update(kept=False, message=f"{ref} not moved: {why}", _skipAutoSave=True)
        if ckpt:
            reply["checkpoint"] = ckpt["id"]
        reply["seconds"] = _r(time.time() - t0, 2)
        return reply


def whatif_routes(iface: Any) -> Dict[str, Any]:
    cmds = WhatIfCommands(iface)
    return {
        "placement_probe": cmds.placement_probe,
        "relocate_part": cmds.relocate_part,
        "nudge": cmds.nudge,
        "check_crystal": cmds.check_crystal,
        "swap_pins": cmds.swap_pins,
    }
