"""``fix_via_in_pad {mode: 'nudge'}``: move router vias just out of their SMD pad, with stubs
(MCP_UPGRADE_SPEC 3.2, MCP_ISSUES #66 / #73; lab E20 ``tools/e20_vip.py`` around
``BC_Player_v2/tools/nudge_vias.py``).

A via in a pad joins the pad's layer to copper on the other layer(s) at the via's spot. Moving
it a little way out of the pad keeps every connection when stubs are added: one from the old
spot (inside the pad) to the via on the pad's layer, and one from the via back to the old spot
on every other layer where a track of the net ended there, so the existing routing still lands.
No re-route, so it works in the dense areas where ``mode: 'reroute'`` gives up.

1. **Candidates** (``utils.via_in_pad`` detector): same-net vias with the drill inside an SMD
   pad. Skipped with a reason: exposed/thermal pads (the detector's rules, plus pads larger than
   ``largePadMm`` (1.6 mm) on both sides), locked vias (``keepLocked``, default true here),
   blind/buried vias, high-speed nets (``skipNetsRegex``, default
   :data:`DEFAULT_SKIP_NETS_REGEX`; ``skipNets`` globs; nets of ``skipClasses``, default the
   impedance-named classes such as USB90 / SATA100 / DIFF100). Pads on either side (F.Cu or
   B.Cu) are handled: the pad layer is the layer the via meets the pad on.
2. **Plan** the shortest legal spot on a 0.05 mm grid out to ``reachMm`` beyond the pad: the via
   disc keeps ``SMD_MARGIN_MM`` off every SMD pad (its own too), per-pair clearance to other-net
   pads, tracks, vias and board edge on every layer it spans (``track_cleanup.CopperModel``,
   KiCad's pad polygons for rotated/custom pads), hole clearance, hole-to-hole spacing to every
   drill, no via keepout; both stubs keep clearance on their layers (net-class width, else the
   width of the track that ended there, else the board minimum). Vias planned earlier in the
   call are obstacles for the next ones.
3. **Apply**: the via is moved in place (it keeps its UUID, size and drill: the same result as a
   new via plus deleting the old one, without a board removal) and the stubs are added.
4. **One DRC** (kicad-cli on a staged copy, zones refilled) against the DRC before: a move whose
   via or stubs a *new* error names is put back, and so is every move within
   :data:`OPEN_RADIUS_MM` of a new real open (cable gaps of a panel excluded). With ``verify``
   (default) a second DRC checks the result; if opens or DRC errors still rose, every move is
   put back (keep rule, quality).

What stays in a pad is listed as needing POFV (filled and capped), with the fab note of
``utils.via_in_pad.fab_option``.
"""

from __future__ import annotations

import fnmatch
import logging
import math
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from utils import drc_delta, keep_rule
from utils import via_in_pad as vip
from utils.board_items import delete_board_item
from utils.clearance_model import own_clearance_mm

from utils import copper_geometry as cg

logger = logging.getLogger("kicad_interface")

#: High-speed / crystal nets whose vias stay where the layout put them (the lab's list).
DEFAULT_SKIP_NETS_REGEX = r"^(SATA_|HSE_|TUSB_X|TUSB_D[PM]|USB_|MAIN_D[PM])"
LARGE_PAD_MM = 1.6
GRID_MM = 0.05
REACH_MM = 1.2
SMD_MARGIN_MM = 0.05
OPEN_RADIUS_MM = 1.5

Point = Tuple[float, float]


def _r(v: float, nd: int = 3) -> float:
    return round(float(v), nd)


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- pure helpers


def grid_offsets(reach: float, step: float = GRID_MM) -> List[Tuple[float, float, float]]:
    """(dx, dy, distance) on a ``step`` grid within ``reach``, nearest first (origin left out)."""
    n = int(math.ceil(reach / step))
    out = []
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            if i == 0 and j == 0:
                continue
            d = math.hypot(i * step, j * step)
            if d <= reach + 1e-9:
                out.append((i * step, j * step, d))
    out.sort(key=lambda o: (o[2], o[0], o[1]))
    return out


def skip_reason(
    net: str,
    classes: Sequence[str],
    net_regex: Optional["re.Pattern[str]"],
    net_globs: Sequence[str],
    skip_classes: Set[str],
) -> Optional[str]:
    """Why a via of ``net`` (in ``classes``) is left alone as high-speed, or None."""
    if net_regex is not None and net_regex.search(net):
        return "highSpeed: net matches skipNetsRegex"
    if any(fnmatch.fnmatchcase(net, str(p)) for p in net_globs):
        return "highSpeed: net in skipNets"
    hit = [c for c in classes if c in skip_classes]
    if hit:
        return f"highSpeed: net class {hit[0]}"
    return None


def default_skip_classes(resolver: Any) -> Set[str]:
    """Classes treated as high-speed: impedance-named ones (USB90, SATA100, DIFF100, 50R)."""
    from utils.route_audit import IMPEDANCE_CLASS

    return {n for n in getattr(resolver, "classes", {}) if IMPEDANCE_CLASS.search(n)}


def nudge_options(params: Dict[str, Any]) -> Dict[str, Any]:
    """Validated nudge/auto options (raises ValueError): the keys the Nudger reads."""
    out: Dict[str, Any] = {}
    rx = params.get("skipNetsRegex", DEFAULT_SKIP_NETS_REGEX)
    try:
        re.compile(str(rx or ""))
    except re.error as exc:
        raise ValueError(f"skipNetsRegex is not a valid regex: {exc}")
    out["skipNetsRegex"] = rx
    sc = params.get("skipClasses")
    if sc is not None and not isinstance(sc, (list, tuple)):
        raise ValueError("skipClasses must be a list of net class names")
    out["skipClasses"] = sc
    for key, default, lo, hi in (("largePadMm", LARGE_PAD_MM, 0.0, 50.0), ("reachMm", REACH_MM, 0.1, 5.0)):  # fmt: skip
        raw = params.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not lo <= raw <= hi:
            raise ValueError(f"{key} must be a number in [{lo}, {hi}] mm")
        out[key] = float(raw)
    out["verify"] = params.get("verify", True) is not False
    out["keepLocked"] = params.get("keepLocked", True) is not False
    out["skipNets"] = params.get("skipNets") or []
    return out


# ---------------------------------------------------------------- planner


class Planner:
    """Shortest legal via spot outside the pad (see module docstring, step 2)."""

    def __init__(self, board: Any, pcbnew: Any, reach: float = REACH_MM) -> None:
        from commands.track_cleanup import CopperModel

        self.board = board
        self.pcbnew = pcbnew
        self.model = CopperModel(board, pcbnew)
        self.reach = reach
        cu = self.model.cu_names
        self.smd = cg.SpatialIndex(
            [s for p in vip.collect_pads(board, pcbnew, cu) for s in p["shapes"]]
        )
        drills: List[cg.Shape] = []
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                try:
                    d = pad.GetDrillSize()
                    r = max(cg.mm(d.x), cg.mm(d.y)) / 2
                except Exception:
                    continue
                if r <= 0:
                    continue
                pos = pad.GetPosition()
                drills.append(cg.Shape("circle", (cg.mm(pos.x), cg.mm(pos.y), r), [], "", "drill"))
        for t in board.GetTracks():
            if t.GetClass() != "PCB_VIA":
                continue
            pos = t.GetPosition()
            r = cg.mm(t.GetDrillValue()) / 2
            drills.append(
                cg.Shape(
                    "circle",
                    (cg.mm(pos.x), cg.mm(pos.y), r),
                    [],
                    t.GetNetname() or "",
                    "drill",
                    meta={"uuid": _uuid(t)},
                )
            )
        self.drills = cg.SpatialIndex(drills)
        self.hole_to_hole = self.model.rules.hole_to_hole
        try:
            self.min_width = cg.mm(board.GetDesignSettings().m_TrackMinWidth)
        except Exception:
            self.min_width = 0.1
        self.offsets_cache: Dict[float, List[Tuple[float, float, float]]] = {}

    # ------------------------------------------------------------ checks

    def _smd_ok(self, x: float, y: float, r: float, layers: Set[str]) -> bool:
        m = r + SMD_MARGIN_MM
        for s in self.smd.query(x - m, y - m, x + m, y + m):
            if s.layers & layers and s.distance(x, y) < m - 1e-9:
                return False
        return True

    def _drill_ok(self, x: float, y: float, r: float, skip: Set[str]) -> bool:
        lim = self.hole_to_hole + r + 0.5
        for s in self.drills.query(x - lim, y - lim, x + lim, y + lim):
            if s.meta.get("dead") or s.meta.get("uuid") in skip:
                continue
            gx, gy, gr = s.geom
            if math.hypot(x - gx, y - gy) - gr - r < self.hole_to_hole - 1e-9:
                return False
        return True

    def _copper_ok(
        self, x: float, y: float, rv: float, layers: Sequence[str], net: str, own: float, skip
    ) -> bool:
        reach = rv + self.model.max_clearance + 0.2
        for layer in layers:
            hmax, _why = self.model.max_half_width(
                (x, y), (x, y), layer, net, own, skip, reach, kind="via"
            )
            if hmax < rv - 1e-9:
                return False
        return True

    def _stub_width(
        self, a: Point, b: Point, layer: str, net: str, widths: Sequence[float], skip
    ) -> Optional[float]:
        for w in widths:
            reach = w / 2 + self.model.max_clearance + 0.2
            hmax, _why = self.model.max_half_width(a, b, layer, net, 0.0, skip, reach)
            if hmax >= w / 2 - 1e-9:
                return w
        return None

    # ------------------------------------------------------------ plan one via

    def plan(self, v: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """``v``: {uuid, x, y, size, drill, net, layers, padLayers, stubLayers, padReach,
        widths: {layer: [candidate widths]}, own}. Returns the move or None (no legal spot)."""
        rv = v["size"] / 2
        reach = v["padReach"] + rv + self.reach
        key = round(reach, 2)
        offsets = self.offsets_cache.get(key)
        if offsets is None:
            offsets = self.offsets_cache[key] = grid_offsets(reach)
        skip = {v["uuid"]}
        layers = set(v["layers"])
        for dx, dy, dist in offsets:
            x, y = v["x"] + dx, v["y"] + dy
            if not self._smd_ok(x, y, rv, layers):
                continue
            if not self._drill_ok(x, y, v["drill"] / 2, skip):
                continue
            if not self._copper_ok(x, y, rv, sorted(layers), v["net"], v["own"], skip):
                continue
            stubs = []
            ok = True
            for layer in v["padLayers"] + v["stubLayers"]:
                w = self._stub_width(
                    (v["x"], v["y"]), (x, y), layer, v["net"], v["widths"][layer], skip
                )
                if w is None:
                    ok = False
                    break
                stubs.append({"layer": layer, "width": w})
            if not ok:
                continue
            return {"new": (_r(x, 4), _r(y, 4)), "moveMm": _r(dist), "stubs": stubs}
        return None

    def commit(self, v: Dict[str, Any], move: Dict[str, Any]) -> None:
        """Make a planned move an obstacle for later vias (and drop the old spot)."""
        x, y = move["new"]
        rv = v["size"] / 2
        for s in self.model.index.query(v["x"] - rv, v["y"] - rv, v["x"] + rv, v["y"] + rv):
            if s.meta.get("uuid") == v["uuid"]:
                s.meta["dead"] = True
        for s in self.drills.query(v["x"] - 0.01, v["y"] - 0.01, v["x"] + 0.01, v["y"] + 0.01):
            if s.meta.get("uuid") == v["uuid"]:
                s.meta["dead"] = True
        self.model.index.add(
            cg.Shape(
                "circle",
                (x, y, rv),
                v["layers"],
                v["net"],
                "via",
                meta={"uuid": v["uuid"] + "-moved", "own": v["own"]},
            )
        )
        self.drills.add(cg.Shape("circle", (x, y, v["drill"] / 2), [], v["net"], "drill", meta={}))
        for st in move["stubs"]:
            self.model.index.add(
                cg.Shape(
                    "capsule",
                    (v["x"], v["y"], x, y, st["width"] / 2),
                    [st["layer"]],
                    v["net"],
                    "track",
                    meta={"uuid": "", "own": 0.0},
                )
            )


# ---------------------------------------------------------------- board side


def _via_record(
    board: Any,
    pcbnew: Any,
    via: Any,
    rows: Sequence[Dict[str, Any]],
    cu_names: Dict[int, str],
    rules: Any,
    min_width: float,
    ends_index: Dict[str, List[Tuple[str, float, float, float, float, float]]],
) -> Dict[str, Any]:
    """Planner input for one via (see Planner.plan)."""
    pos = via.GetPosition()
    x, y = cg.mm(pos.x), cg.mm(pos.y)
    try:
        size = cg.mm(via.GetWidth(pcbnew.F_Cu))
    except TypeError:
        size = cg.mm(via.GetWidth())
    net = via.GetNetname()
    layers = [name for lid, name in cu_names.items() if via.IsOnLayer(lid)]
    pad_layers = sorted({r["layer"] for r in rows})
    ends: Dict[str, List[float]] = {}
    for layer, ax, ay, bx, by, w in ends_index.get(net, ()):
        if layer in pad_layers:
            continue
        if math.hypot(ax - x, ay - y) <= size / 2 or math.hypot(bx - x, by - y) <= size / 2:
            ends.setdefault(layer, []).append(w)
    cls_w = float(rules.for_net(net).get("track_width") or min_width)
    widths: Dict[str, List[float]] = {}
    for layer in pad_layers + sorted(ends):
        cands = [cls_w] + sorted(ends.get(layer, []), reverse=True) + [min_width]
        seen: List[float] = []
        for w in cands:
            w = max(min_width, min(w, size))
            if all(abs(w - s) > 1e-6 for s in seen):
                seen.append(w)
        widths[layer] = sorted(seen, reverse=True)
    pad_reach = 0.0
    for r in rows:
        fp = board.FindFootprintByReference(r["ref"])
        if fp is None:
            continue
        for pad in fp.Pads():
            if str(pad.GetNumber()) == r["number"]:
                bb = pad.GetBoundingBox()
                half = math.hypot(cg.mm(bb.GetWidth()), cg.mm(bb.GetHeight())) / 2
                pad_reach = max(pad_reach, half)
    return {
        "uuid": _uuid(via),
        "x": x,
        "y": y,
        "size": size,
        "drill": cg.mm(via.GetDrillValue()),
        "net": net,
        "layers": layers,
        "padLayers": pad_layers,
        "stubLayers": sorted(ends),
        "padReach": pad_reach or size,
        "widths": widths,
        "own": own_clearance_mm(via, pcbnew.F_Cu),
    }


def _pad_too_large(board: Any, pcbnew: Any, row: Dict[str, Any], side: float) -> bool:
    if side <= 0:
        return False
    fp = board.FindFootprintByReference(row["ref"])
    if fp is None:
        return False
    for pad in fp.Pads():
        if str(pad.GetNumber()) != row["number"]:
            continue
        try:
            sz = pad.GetSize(pcbnew.F_Cu)
        except TypeError:
            sz = pad.GetSize()
        return cg.mm(sz.x) > side and cg.mm(sz.y) > side
    return False


def _add_track(pcbnew: Any, board: Any, net_item: Any, a: Point, b: Point, layer_id: int, w: float):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(a[0]), pcbnew.FromMM(a[1])))
    t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(b[0]), pcbnew.FromMM(b[1])))
    t.SetWidth(pcbnew.FromMM(w))
    t.SetLayer(layer_id)
    t.SetNet(net_item)
    board.Add(t)
    return t


class Nudger:
    """Plan, apply and DRC-check the moves of one ``fix_via_in_pad {mode: 'nudge'}`` call."""

    def __init__(
        self,
        board: Any,
        params: Dict[str, Any],
        drc: Optional[
            Callable[[Any], Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]]
        ] = None,
    ) -> None:
        import pcbnew

        self.board = board
        self.pcbnew = pcbnew
        self.params = params
        self.drc = drc or (lambda b: drc_delta.board_violations(b))
        self.cu_names = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        self.cu_ids = {n: lid for lid, n in self.cu_names.items()}

    # ------------------------------------------------------------ selection

    def select(
        self, groups: Dict[str, List[Dict[str, Any]]], include_touching: bool
    ) -> Tuple[List[Tuple[str, List[Dict[str, Any]]]], List[Dict[str, Any]]]:
        from utils.netclass_match import NetclassResolver

        p = self.params
        keep_locked = p.get("keepLocked", True) is not False
        large = p.get("largePadMm", LARGE_PAD_MM)
        large = float(large) if large is not None else LARGE_PAD_MM
        rx = p.get("skipNetsRegex", DEFAULT_SKIP_NETS_REGEX)
        try:
            net_regex = re.compile(str(rx)) if rx else None
        except re.error as exc:
            raise ValueError(f"skipNetsRegex is not a valid regex: {exc}")
        globs = p.get("skipNets") or []
        if isinstance(globs, str):
            globs = [globs]
        resolver = NetclassResolver.from_board(self.board)
        sc = p.get("skipClasses")
        skip_classes = set(sc) if sc is not None else default_skip_classes(resolver)
        vias = {_uuid(t): t for t in self.board.GetTracks() if t.GetClass() == "PCB_VIA"}
        picked: List[Tuple[str, List[Dict[str, Any]]]] = []
        skipped: List[Dict[str, Any]] = []
        for uuid, rows in groups.items():
            cls, same = vip.via_class(rows)
            h = rows[0]
            reason = None
            if not same:
                reason = "otherNet: the via overlaps a pad of another net (a short DRC reports)"
            elif cls == "touching" and not include_touching:
                reason = "touching: the drill is outside the pad (includeTouching moves it too)"
            elif keep_locked and any(r["locked"] for r in rows):
                reason = "locked (keepLocked)"
            elif any(_pad_too_large(self.board, self.pcbnew, r, large) for r in rows):
                reason = f"largePad: pad over {large:g} x {large:g} mm (thermal/exposed)"
            else:
                reason = skip_reason(
                    h["net"], resolver.class_names(h["net"]), net_regex, globs, skip_classes
                )
            via = vias.get(uuid)
            if reason is None and via is not None:
                try:
                    through = via.GetViaType() == self.pcbnew.VIATYPE_THROUGH
                except Exception:
                    through = True
                if not through:
                    reason = "notThrough: blind/buried/micro via"
            if reason:
                skipped.append(_row(h, cls, status="skipped", reason=reason))
                continue
            picked.append((uuid, rows))
        return picked, skipped

    # ------------------------------------------------------------ plan / apply

    def plan(
        self, picked: Sequence[Tuple[str, List[Dict[str, Any]]]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        reach = float(self.params.get("reachMm", REACH_MM))
        if not 0.1 <= reach <= 5.0:
            raise ValueError("reachMm must be in [0.1, 5]")
        planner = Planner(self.board, self.pcbnew, reach)
        vias: Dict[str, Any] = {}
        ends: Dict[str, List[Tuple[str, float, float, float, float, float]]] = {}
        for t in self.board.GetTracks():
            if t.GetClass() == "PCB_VIA":
                vias[_uuid(t)] = t
                continue
            layer = self.cu_names.get(t.GetLayer())
            if layer is None:
                continue
            a, b = t.GetStart(), t.GetEnd()
            ends.setdefault(t.GetNetname(), []).append(
                (layer, cg.mm(a.x), cg.mm(a.y), cg.mm(b.x), cg.mm(b.y), cg.mm(t.GetWidth()))
            )
        moves: List[Dict[str, Any]] = []
        nospot: List[Dict[str, Any]] = []
        for uuid, rows in picked:
            via = vias.get(uuid)
            if via is None:
                continue
            rec = _via_record(
                self.board,
                self.pcbnew,
                via,
                rows,
                self.cu_names,
                planner.model.rules,
                planner.min_width,
                ends,
            )
            mv = planner.plan(rec)
            h = rows[0]
            if mv is None:
                nospot.append(
                    _row(
                        h,
                        vip.via_class(rows)[0],
                        status="noSpot",
                        reason="no legal spot within reachMm of the pad",
                    )
                )
                continue
            planner.commit(rec, mv)
            moves.append({"via": rec, "rows": rows, **mv})
        return moves, nospot

    def apply(self, moves: Sequence[Dict[str, Any]]) -> None:
        """Move each via in place and add its stubs; records ``added`` uuids per move."""
        pcbnew = self.pcbnew
        live = {_uuid(t): t for t in self.board.GetTracks() if t.GetClass() == "PCB_VIA"}
        for m in moves:
            v = m["via"]
            via = live.get(v["uuid"])
            if via is None:
                m["added"] = []
                m["applied"] = False
                continue
            net_item = via.GetNet()
            x, y = m["new"]
            via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
            added = []
            for st in m["stubs"]:
                t = _add_track(
                    pcbnew,
                    self.board,
                    net_item,
                    (v["x"], v["y"]),
                    (x, y),
                    self.cu_ids[st["layer"]],
                    st["width"],
                )
                added.append(_uuid(t))
            m["added"] = added
            m["applied"] = True
        try:
            self.board.BuildConnectivity()
        except Exception:
            pass

    def revert(self, moves: Sequence[Dict[str, Any]]) -> int:
        """Put moves back: stubs deleted (safe path), via moved back to its old spot."""
        pcbnew = self.pcbnew
        want = {u for m in moves for u in m.get("added", [])}
        olds = {m["via"]["uuid"]: m for m in moves if m.get("applied")}
        doomed = []
        for t in self.board.GetTracks():
            u = _uuid(t)
            if u in want:
                doomed.append(t)
            elif u in olds:
                v = olds[u]["via"]
                t.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(v["x"]), pcbnew.FromMM(v["y"])))
        for t in doomed:
            delete_board_item(self.board, t)
        for m in moves:
            m["applied"] = False
            m["added"] = []
        try:
            self.board.BuildConnectivity()
        except Exception:
            pass
        return len(olds)

    # ------------------------------------------------------------ DRC

    def bad_moves(
        self,
        before: Sequence[Dict[str, Any]],
        after: Sequence[Dict[str, Any]],
        moves: Sequence[Dict[str, Any]],
        board_path: Optional[str],
    ) -> Dict[int, str]:
        """Index of each move to put back, with the reason."""
        bad: Dict[int, str] = {}
        owner: Dict[str, int] = {}
        for i, m in enumerate(moves):
            if not m.get("applied"):
                continue
            owner[m["via"]["uuid"]] = i
            for u in m.get("added", []):
                owner[u] = i
        for v in drc_delta.new_errors(before, after, drc_delta.VIA_REVERT_TYPES):
            for u in drc_delta.named([v]):
                if u in owner:
                    bad.setdefault(owner[u], f"{v.get('type')}: {str(v.get('message', ''))[:80]}")
        pts = drc_delta.new_open_points(before, after, self.board, board_path)
        for i, m in enumerate(moves):
            if i in bad or not m.get("applied"):
                continue
            for spot in ((m["via"]["x"], m["via"]["y"]), m["new"]):
                if drc_delta.near(pts, spot[0], spot[1], OPEN_RADIUS_MM):
                    bad[i] = "newOpen: within 1.5 mm of a new unconnected item"
                    break
        return bad

    def run(self, picked: Sequence[Tuple[str, List[Dict[str, Any]]]], dry: bool) -> Dict[str, Any]:
        """Plan, apply, DRC, revert. Returns {moved, reverted, noSpot, planned, drc, keepRule}."""
        moves, nospot = self.plan(picked)
        out: Dict[str, Any] = {"moves": moves, "noSpot": nospot, "reverted": [], "drcRuns": 0}
        if dry or not moves:
            return out
        board_path = None
        try:
            board_path = str(self.board.GetFileName() or "") or None
        except Exception:
            pass
        before, info = self.drc(self.board)
        out["drcRuns"] += 1
        if before is None:
            raise RuntimeError(
                f"nudge needs a DRC run before and after the moves, which failed: "
                f"{info.get('error')}"
            )
        self.apply(moves)
        after, info = self.drc(self.board)
        out["drcRuns"] += 1
        if after is None:
            self.revert(moves)
            raise RuntimeError(f"DRC after the moves failed (all put back): {info.get('error')}")
        bad = self.bad_moves(before, after, moves, board_path)
        if bad:
            self.revert([moves[i] for i in bad])
            for i, why in bad.items():
                out["reverted"].append(_move_row(moves[i], reason=why))
        final: Optional[List[Dict[str, Any]]] = after
        if bad and self.params.get("verify", True) is not False:
            final, info = self.drc(self.board)
            out["drcRuns"] += 1
            if final is None:
                self.revert(moves)
                raise RuntimeError(f"verify DRC failed (all put back): {info.get('error')}")
        m_before = drc_delta.metrics(before, self.board, board_path)
        m_after = drc_delta.metrics(final, self.board, board_path)
        out["drc"] = {
            "before": drc_delta.short_metrics(m_before),
            "after": drc_delta.short_metrics(m_after),
        }
        if bad and self.params.get("verify", True) is False:
            out["drc"]["after"] = None  # not measured after the reverts
            out["keepRule"] = {"kept": True, "reason": "verify off: not re-measured"}
            return out
        verdict = keep_rule.verdict(m_after, m_before, "quality")
        out["keepRule"] = {"kept": verdict["kept"], "reason": verdict["reason"]}
        if not verdict["kept"]:
            live = [m for m in moves if m.get("applied")]
            self.revert(live)
            for m in live:
                out["reverted"].append(_move_row(m, reason=f"keepRule: {verdict['reason']}"))
        return out


def _row(h: Dict[str, Any], cls: str, **extra: Any) -> Dict[str, Any]:
    row = {
        "via": h["via"][:8],
        "pad": h["pad"],
        "net": h["net"],
        "class": cls,
        "at": [h["x"], h["y"]],
        "layer": h["layer"],
    }
    row.update(extra)
    return row


def _move_row(m: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    v = m["via"]
    row = {
        "via": v["uuid"][:8],
        "pad": m["rows"][0]["pad"],
        "net": v["net"],
        "from": [_r(v["x"], 4), _r(v["y"], 4)],
        "to": list(m["new"]),
        "moveMm": m["moveMm"],
        "stubs": [f"{s['layer']} {s['width']:g}" for s in m["stubs"]],
    }
    row.update(extra)
    return row
