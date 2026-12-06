"""route_power_tree (Workflow speed plan #8): route one power net as a trunk plus branches.

The net's pads become a tree rooted at the source pad (the ``from`` pad of the net's current
path with the most amps: ``paths``, ``pathsFile``, the project's power_paths file, else
inferred from power_out pins, as check_current). The trunk runs from the source to the load
with the most amps x distance; every other pad (nearest first, Prim) attaches to the nearest
pad of the tree or taps the nearest point of a planned edge (pads KiCad already sees as
connected cost nothing). Every edge carries the
current of the pads downstream of it (a path's amps are split over its ``to`` pads; other
pads draw ``pinAmps``) and is routed at the IPC-2221 width for that current, clamped to
[minWidth (default the net class width), trunkWidth (default the IPC width of the whole net's
current)]. The trunk is the chain from the source that follows the heaviest child while it
carries at least half of the current.

Edges are routed one at a time with route_connection {from: pad, to, width, keepIf:
fewerUnconnected} through ``iface.handle_command``, widest first (an edge always before the
edges attached to it). ``to`` is the nearest point of the copper already joined to the
upstream pad, on a track at least as wide as the edge (else that pad), so each branch lands
on the tree where it is closest and never feeds through a thinner track. A branch that finds no path at its width is retried once at minWidth. The run
stops at the ``maxSeconds`` budget; the rest are reported as skipped. ``dryRun`` returns the
planned tree and writes nothing.
"""

import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from commands import power_paths as pp

logger = logging.getLogger("kicad_interface")

DEFAULT_PIN_AMPS = 0.05
DEFAULT_MAX_SECONDS = 300.0
CALL_SECONDS = 60.0
MIN_CALL_SECONDS = 5.0
WIDTH_STEP = 0.01
LISTING = 40


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    out["errorDetails"] = details if details is not None else message
    return out


def _round_up(w: float, step: float = WIDTH_STEP) -> float:
    return round(math.ceil(w / step - 1e-9) * step, 4)


# ============================================================================ planning


def _seg_dist(p: Tuple[float, float], a: Tuple[float, float], b: Tuple[float, float]) -> float:
    (px, py), (ax, ay), (bx, by) = p, a, b
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 <= 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def plan_tree(
    nodes: Sequence[Dict[str, Any]],
    source: int,
    width_of: Callable[[float], float],
) -> Dict[str, Any]:
    """Trunk-first Prim tree over ``nodes`` ({label, xy, cluster, amps}) rooted at ``source``.

    The trunk edge goes from the source to the pad with the most amps x distance; then each
    pad in turn (nearest first) attaches to the nearest pad of the tree or the nearest point
    of a planned edge (a tap: its current then flows along that edge, which is sized for it).
    A pad is routed to the upstream pad of what it attaches to, so the router lands on any
    copper already joined to it. Pads of one KiCad cluster (already connected) cost nothing.

    Returns ``{"edges": [{child, parent, label, to, tap?, lengthMm, amps, width, depth, role,
    existing}], "totalAmps"}`` in routing order: widest first, an edge before the edges that
    attach to it."""
    n = len(nodes)
    xy = [tuple(nd["xy"]) for nd in nodes]
    own = [float(nd.get("amps") or 0.0) for nd in nodes]
    route_to: List[Optional[int]] = [None] * n  # the pad a node is routed to
    acc: List[Optional[int]] = [None] * n  # whose edge carries the node's current
    dist = [math.inf] * n
    best: List[Tuple[float, int, int, bool]] = [(math.inf, -1, -1, False)] * n
    done = [False] * n

    def same(i: int, j: int) -> bool:
        ci, cj = nodes[i].get("cluster"), nodes[j].get("cluster")
        return ci is not None and ci == cj

    def pad_cost(i: int, j: int) -> float:
        return 0.0 if same(i, j) else math.hypot(xy[i][0] - xy[j][0], xy[i][1] - xy[j][1])

    def add(j: int) -> None:
        done[j] = True
        order.append(j)
        for k in range(n):
            if done[k]:
                continue
            c = pad_cost(j, k)
            if c < best[k][0] - 1e-9 or (best[k][3] and c <= best[k][0] + 1e-6):  # pad on a tie
                best[k] = (c, j, j, False)
            r = route_to[j]
            if r is not None and not same(j, k) and not same(r, k):
                c = _seg_dist(xy[k], xy[r], xy[j])
                if c < best[k][0] - 1e-6:
                    best[k] = (c, r, j, True)

    order: List[int] = []
    tap: Dict[int, int] = {}

    def attach(k: int) -> None:
        c, r, a, is_tap = best[k]
        route_to[k], acc[k], dist[k] = r, a, c
        if is_tap:
            tap[k] = a
        add(k)

    dist[source] = 0.0
    add(source)
    for k in range(n):  # the source's own cluster: already connected
        if not done[k] and same(k, source):
            attach(k)
    heavy = [k for k in range(n) if not done[k] and own[k] > 0]
    if heavy:  # the trunk: to the load with the most amps x distance
        attach(max(heavy, key=lambda k: (own[k] * best[k][0], best[k][0], -k)))
    while len(order) < n:
        attach(min((k for k in range(n) if not done[k]), key=lambda k: (best[k][0], k)))
    children: Dict[int, List[int]] = {i: [] for i in range(n)}
    for j in order[1:]:
        children[acc[j]].append(j)  # type: ignore[index]
    down = list(own)
    for i in reversed(order):
        p = acc[i]
        if p is not None:
            down[p] += down[i]
    depth = [0] * n
    for i in order[1:]:
        depth[i] = depth[acc[i]] + 1  # type: ignore[index]
    trunk = set()
    cur = source
    while children[cur]:
        nxt = max(children[cur], key=lambda c: (down[c], dist[c]))
        if down[nxt] <= 0 or down[nxt] < 0.5 * down[cur]:
            break
        trunk.add(nxt)
        cur = nxt
    edges = []
    for j in order[1:]:
        p = route_to[j]
        assert p is not None
        e = {
            "child": j,
            "parent": p,
            "label": nodes[j]["label"],
            "to": nodes[p]["label"],
            "lengthMm": round(dist[j], 2),
            "amps": round(down[j], 3),
            "width": width_of(down[j]),
            "depth": depth[j],
            "role": "trunk" if j in trunk else "branch",
            "existing": dist[j] == 0.0 and same(j, p if j not in tap else tap[j]),
        }
        if j in tap:
            e["tap"] = nodes[tap[j]]["label"]
        edges.append(e)
    edges.sort(key=lambda e: (-e["width"], e["depth"], e["label"]))
    return {"edges": edges, "totalAmps": round(down[source], 3)}


def pad_amps(
    labels: Sequence[str], specs: Sequence[Dict[str, Any]], pin_amps: float
) -> Tuple[Dict[str, float], Optional[str], List[str]]:
    """(amps per pad label, source label, unknown labels). The source is the first ``from``
    pad of the spec with the most amps; each spec's amps are split over its ``to`` pads
    (a ``REF`` label means all of the part's pads on the net); other pads draw ``pin_amps``,
    the source part's own pads none."""
    by_ref: Dict[str, List[str]] = {}
    for lab in labels:
        by_ref.setdefault(lab.partition(".")[0], []).append(lab)

    def expand(lab: str) -> List[str]:
        return [lab] if lab in labels else by_ref.get(lab, [])

    source: Optional[str] = None
    unknown: List[str] = []
    if specs:
        top = max(specs, key=lambda s: float(s.get("amps") or 0.0))
        for lab in top["from"]:
            pads = expand(lab)
            if pads:
                source = pads[0]
                break
    amps: Dict[str, float] = {}
    for spec in specs:
        sinks = [p for lab in spec["to"] for p in expand(lab)]
        unknown += [lab for lab in spec["to"] if not expand(lab)]
        for p in sinks:
            amps[p] = amps.get(p, 0.0) + float(spec.get("amps") or 0.0) / len(sinks)
    src_ref = source.partition(".")[0] if source else None
    for lab in labels:
        if lab not in amps:
            amps[lab] = 0.0 if lab.partition(".")[0] == src_ref else pin_amps
    if source:
        amps[source] = 0.0
    return amps, source, unknown


# ============================================================================ board


def net_pads(board: Any, net: str) -> List[Dict[str, Any]]:
    """The pads of ``net``: {label, ref, pad, xy, cluster} (cluster = KiCad connectivity)."""
    import pcbnew

    pads = [p for fp in board.GetFootprints() for p in fp.Pads() if p.GetNetname() == net]
    try:
        board.BuildConnectivity()
        conn = board.GetConnectivity()
    except Exception:
        conn = None
    cluster: Dict[str, int] = {}
    out: List[Dict[str, Any]] = []
    count = 0
    for p in pads:
        uid = p.m_Uuid.AsString()
        if uid not in cluster:
            cid = count
            count += 1
            cluster[uid] = cid
            try:
                for q in conn.GetConnectedItems(p) if conn is not None else []:
                    if q.GetClass() == "PAD" and q.GetNetname() == net:
                        cluster.setdefault(q.m_Uuid.AsString(), cid)
            except Exception:
                pass
        pos = p.GetPosition()
        ref = p.GetParentFootprint().GetReference()
        num = str(p.GetNumber())
        out.append(
            {
                "label": f"{ref}.{num}",
                "ref": ref,
                "pad": num,
                "xy": (pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)),
                "cluster": cluster[uid],
            }
        )
    seen: Dict[str, int] = {}
    for d in out:  # duplicate pad numbers (e.g. a thermal pad split in pieces)
        k = seen.get(d["label"], 0)
        seen[d["label"]] = k + 1
        if k:
            d["label"] = f"{d['label']}#{k}"
    return out


def net_opens(board: Any, net: str) -> int:
    """Missing connections of ``net``: KiCad pad clusters - 1."""
    pads = net_pads(board, net)
    return max(0, len({p["cluster"] for p in pads}) - 1)


def class_width(board: Any, net: str) -> Optional[float]:
    try:
        from utils.copper_geometry import Rules

        return float(Rules(board).for_net(net)["track_width"])
    except Exception as exc:
        logger.debug(f"route_power_tree: class width of {net} unavailable: {exc}")
        return None


def tap_point(
    board: Any, net: str, xy: Tuple[float, float], to: Dict[str, str], min_width: float
) -> Optional[Dict[str, Any]]:
    """The nearest point to ``xy`` of the copper joined to pad ``to`` ({ref, pad}): a point
    {x, y, layer} on a track at least ``min_width`` wide, or None when the pad itself is
    nearest (or nothing is joined to it yet). route_connection then lands the branch on the
    tree where it is closest, not at the upstream pad."""
    import pcbnew

    fp = board.FindFootprintByReference(to["ref"])
    if fp is None:
        return None
    target = next(
        (q for q in fp.Pads() if str(q.GetNumber()) == to["pad"] and q.GetNetname() == net),
        None,
    )
    if target is None:
        return None
    board.BuildConnectivity()
    pos = target.GetPosition()
    best_d = math.hypot(pcbnew.ToMM(pos.x) - xy[0], pcbnew.ToMM(pos.y) - xy[1])
    best: Optional[Dict[str, Any]] = None
    for t in board.GetConnectivity().GetConnectedItems(target):
        if t.GetClass() != "PCB_TRACK" or pcbnew.ToMM(t.GetWidth()) < min_width - 1e-6:
            continue
        a, b = t.GetStart(), t.GetEnd()
        ax, ay, bx, by = (pcbnew.ToMM(v) for v in (a.x, a.y, b.x, b.y))
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        u = 0.0 if L2 <= 0 else max(0.0, min(1.0, ((xy[0] - ax) * dx + (xy[1] - ay) * dy) / L2))
        qx, qy = ax + u * dx, ay + u * dy
        d = math.hypot(qx - xy[0], qy - xy[1])
        if d < best_d - 1e-6:
            best_d = d
            best = {"x": round(qx, 4), "y": round(qy, 4), "layer": t.GetLayerName()}
    return best


# ============================================================================ command


def _num(params: Dict[str, Any], key: str, lo: float, hi: float) -> Optional[float]:
    v = params.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo < float(v) <= hi:
        raise ValueError(f"{key} must be a number in ({lo}, {hi}]")
    return float(v)


class PowerTree:
    def __init__(self, iface: Any) -> None:
        self.iface = iface

    @property
    def board(self) -> Any:
        return getattr(self.iface, "board", None)

    def _call(self, name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            r = self.iface.handle_command(name, dict(params))
        except Exception as exc:
            return {"success": False, "message": f"{name}: {type(exc).__name__}: {exc}"}
        return r if isinstance(r, dict) else {"success": True, "value": r}

    def route_power_tree(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded", "Load or open a board first")
        net = params.get("net")
        if not isinstance(net, str) or not net:
            return _fail("net is required", "Give the power net to route, e.g. net: '+5V'")
        try:
            trunk_w = _num(params, "trunkWidth", 0.0, 20.0)
            min_w = _num(params, "minWidth", 0.0, 20.0)
            budget = _num(params, "maxSeconds", 0.0, 7200.0) or DEFAULT_MAX_SECONDS
            pin_amps = params.get("pinAmps", DEFAULT_PIN_AMPS)
            if isinstance(pin_amps, bool) or not isinstance(pin_amps, (int, float)) or pin_amps < 0:
                raise ValueError("pinAmps must be a number >= 0")
            layers = params.get("layers")
            if layers is not None and (
                not isinstance(layers, list) or not all(isinstance(x, str) for x in layers)
            ):
                raise ValueError("layers must be a list of copper layer names")
        except ValueError as exc:
            return _fail(str(exc))
        if params.get("async") and not params.get("dryRun"):
            from commands.completion import CompletionCommands

            return CompletionCommands(self.iface)._async("route_power_tree", params, budget)
        t0 = time.time()
        try:
            plan = self._plan(board, net, params, trunk_w, min_w, float(pin_amps), layers)
        except (ValueError, pp.PathSpecError) as exc:
            return _fail(f"route_power_tree: {exc}")
        if not plan.get("success", True):
            return plan
        edges = plan.pop("_edges")
        todo = [e for e in edges if not e["existing"]]
        head = {
            "net": net,
            "source": plan["source"],
            "totalAmps": plan["totalAmps"],
            "trunkWidth": plan["trunkWidth"],
            "minWidth": plan["minWidth"],
        }
        if params.get("dryRun"):
            return {
                "success": True,
                "message": f"{net}: planned {len(todo)} edges ({plan['trunkEdges']} trunk) from "
                f"{plan['source']}, {plan['totalAmps']} A; nothing written",
                "dryRun": True,
                **head,
                "opens": plan["opensBefore"],
                "plan": [_row(e) for e in edges[:LISTING]],
                "truncated": max(0, len(edges) - LISTING),
                "pathsSource": plan["pathsSource"],
                **({"unknownPads": plan["unknown"]} if plan["unknown"] else {}),
                "_skipAutoSave": True,
            }
        rows, counts = self._route(net, todo, plan["minWidth"], layers, t0 + budget)
        after = net_opens(board, net)
        written = counts["routed"] + counts["narrowed"] > 0
        out: Dict[str, Any] = {
            "success": True,
            "message": f"{net}: routed {counts['routed'] + counts['narrowed']} of {len(todo)} "
            f"edges ({counts['narrowed']} at minWidth), {counts['failed']} failed, "
            f"{counts['skipped']} skipped; opens {plan['opensBefore']} -> {after}",
            **head,
            "opens": {"before": plan["opensBefore"], "after": after},
            "counts": counts,
            "edges": rows[:LISTING],
            "truncated": max(0, len(rows) - LISTING),
            "seconds": round(time.time() - t0, 1),
            "pathsSource": plan["pathsSource"],
        }
        if plan["unknown"]:
            out["unknownPads"] = plan["unknown"]
        if not written:
            out["_skipAutoSave"] = True
        return out

    def _plan(
        self,
        board: Any,
        net: str,
        params: Dict[str, Any],
        trunk_w: Optional[float],
        min_w: Optional[float],
        pin_amps: float,
        layers: Optional[List[str]],
    ) -> Dict[str, Any]:
        from commands.power_finishing import resolve_paths

        pads = net_pads(board, net)
        if len(pads) < 2:
            return _fail(f"{net} has {len(pads)} pad(s); nothing to route")
        keys = ("paths", "pathsFile", "amps", "defaultAmps")
        sub: Dict[str, Any] = {k: params[k] for k in keys if k in params}
        if not sub.get("paths"):
            sub.pop("paths", None)
        res = resolve_paths(board, {**sub, "nets": [net]})
        specs = [s for s in res["paths"] if s.get("net") == net]
        labels = [p["label"] for p in pads]
        amps, source, unknown = pad_amps(labels, specs, pin_amps)
        if source is None:
            why = (res.get("skipped") or {}).get(net) or "no current path names a pad of it"
            return _fail(
                f"route_power_tree: no source pad for {net} ({why})",
                "Give paths: [{from: 'U1.2', to: ['U2', 'C5.1'], amps: 1.5}] (from = the "
                "source pad)",
            )
        inner = bool(layers) and all(not pp.is_outer(x) for x in layers or [])
        oz = pp.DEFAULT_OZ["inner" if inner else "outer"]
        lo = min_w or class_width(board, net) or 0.2
        total = sum(amps.values())
        hi = max(lo, trunk_w or _round_up(pp.ipc_width(total, oz=oz, inner=inner)))

        def width_of(a: float) -> float:
            return max(lo, min(hi, _round_up(pp.ipc_width(a, oz=oz, inner=inner))))

        nodes = [{**p, "amps": amps[p["label"]]} for p in pads]
        src = labels.index(source)
        tree = plan_tree(nodes, src, width_of)
        for e in tree["edges"]:
            e["xy"] = nodes[e["child"]]["xy"]
            e["from"] = {"ref": nodes[e["child"]]["ref"], "pad": nodes[e["child"]]["pad"]}
            e["toPad"] = {"ref": nodes[e["parent"]]["ref"], "pad": nodes[e["parent"]]["pad"]}
        return {
            "source": source,
            "totalAmps": tree["totalAmps"],
            "trunkWidth": hi,
            "minWidth": lo,
            "trunkEdges": sum(1 for e in tree["edges"] if e["role"] == "trunk"),
            "opensBefore": max(0, len({p["cluster"] for p in pads}) - 1),
            "pathsSource": res.get("source"),
            "unknown": unknown,
            "_edges": tree["edges"],
        }

    def _route(
        self,
        net: str,
        todo: List[Dict[str, Any]],
        min_w: float,
        layers: Optional[List[str]],
        deadline: float,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        counts = {"routed": 0, "narrowed": 0, "alreadyConnected": 0, "failed": 0, "skipped": 0}
        rows: List[Dict[str, Any]] = []
        for e in todo:
            row = _row(e)
            left = deadline - time.time()
            if left < MIN_CALL_SECONDS:
                row["status"] = "skipped"
                row["reason"] = "maxSeconds budget used up"
                counts["skipped"] += 1
                rows.append(row)
                continue
            widths = [e["width"]] + ([min_w] if e["width"] > min_w else [])
            for k, w in enumerate(widths):
                try:
                    at = tap_point(self.board, net, e["xy"], e["toPad"], w)
                except Exception as exc:
                    logger.debug(f"route_power_tree: tap point of {e['label']}: {exc}")
                    at = None
                p: Dict[str, Any] = {
                    "net": net,
                    "from": e["from"],
                    "to": at or e["toPad"],
                    "width": w,
                    "keepIf": "fewerUnconnected",
                    "maxSeconds": round(min(CALL_SECONDS, max(1.0, deadline - time.time())), 1),
                }
                if layers:
                    p["layersAllowed"] = list(layers)
                if w > min_w:
                    p["neckDown"] = {"width": min_w, "mode": "auto"}
                r = self._call("route_connection", p)
                msg = str(r.get("message") or r.get("errorDetails") or "")
                if r.get("alreadyConnected") or "no missing connection" in msg:
                    row["status"] = "alreadyConnected"
                    counts["alreadyConnected"] += 1
                    break
                if r.get("success"):
                    row["status"] = "narrowed" if k else "routed"
                    row["width"] = w
                    if at:
                        row["landedOn"] = at
                    if r.get("lengthMm") is not None:
                        row["routedMm"] = r.get("lengthMm")
                    if r.get("vias"):
                        row["vias"] = r.get("vias")
                    counts["narrowed" if k else "routed"] += 1
                    break
                row["status"] = "failed"
                row["reason"] = msg[:140]
                if k == len(widths) - 1 or deadline - time.time() < MIN_CALL_SECONDS:
                    counts["failed"] += 1
                    break
            rows.append(row)
        return rows, counts


def _row(e: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("label", "to", "tap", "role", "amps", "width", "lengthMm")
    out: Dict[str, Any] = {k: e[k] for k in keys if k in e}
    if e.get("existing"):
        out["existing"] = True
    return out


def power_tree_routes(iface: Any) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    cmds = PowerTree(iface)
    return {"route_power_tree": cmds.route_power_tree}
