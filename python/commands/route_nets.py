"""``route_nets``: negotiated-congestion rip-up and reroute over a set of nets (PathFinder).

Routing leftover connections one at a time thrashes on a dense board: each
route boxes in the next one. ``route_nets`` routes a whole set of nets
together on the A* grid of ``route_connection`` and lets them negotiate:

1. Every net is routed as a tree: from its first copper cluster to the
   nearest other cluster, then from the grown tree to the next, until all
   clusters of the net are joined. A net with pads on two boards of a panel
   (a cable net, MCP_ISSUES #70) is routed as one tree per board outline: the
   gap between the boards is closed by the cable, so it is reported as
   ``crossesBoards`` and never routed.
2. Copper that exists on the board (pads, tracks, vias, zones' items, other
   nets) is a hard obstacle. The *new* routes of the other nets in the set
   are not: entering their footprint (track + clearance) costs
   ``presentFactor x occupancy`` (present congestion) plus a history cost
   that grows every iteration on the cells where two nets still collide.
3. Each iteration rips up and reroutes every net in turn against the
   current congestion, so a later net may push an earlier one away. The
   present factor grows each iteration (x 1.8), forcing the nets apart.
4. It stops when no net collides with another and every connection was
   found, when the best result has not improved for ``patience``
   iterations, after ``iterations``, or at ``maxSeconds``.

The best iteration (most nets complete without collisions, then fewest
collisions, then shortest) is applied: every net's routes are re-checked
with the exact clearance check against the live board and the nets accepted
before it, and written (all accepted nets, or none on a write error). A net
whose routes still collide or fail the check is reported, not written.

The search runs on a geometric snapshot (pure Python/numpy, no pcbnew), so
with ``async: true`` it runs in a background job thread (``job_status``)
and ``job_apply`` writes the result on the main thread.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from commands.astar_reroute import (
    rebuild_window_corridors,
    records_box,
    restore_window_corridors,
    suspend_window_corridors,
)
from utils.summarize import resolve_limit, summarize_items

from utils import copper_geometry as cg
from utils import native_astar

logger = logging.getLogger("kicad_interface")

DEFAULT_ITERATIONS = 8
MAX_ITERATIONS = 50
DEFAULT_MAX_SECONDS = 120.0
MAX_MAX_SECONDS = 1500.0
PRES_BASE = 4.0  # per-step cost multiplier per overlapping net, at presentFactor 1
PRES_GROWTH = 2.0
HIST_STEP = 1.0
# ``first`` nets: their new routes cost other nets this many times the normal congestion
PRIORITY_WEIGHT = 4.0
DEFAULT_PATIENCE = 4
DEFAULT_MARGIN = 8.0
MAX_GLOBAL_CELLS = 30_000_000


def _fail(message: str, details: str = "", **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details:
        out["errorDetails"] = details
    out.update(extra)
    return out


# ---------------------------------------------------------------------------
# Pure PathFinder core (no pcbnew): testable with synthetic contexts
# ---------------------------------------------------------------------------


class Task:
    """One net to route: its options and the anchor points of each copper cluster.

    ``groups`` (cluster indices) are joined separately: one group per board outline of a
    cable net. Default: one group of every cluster."""

    def __init__(
        self,
        net: str,
        opts: Dict[str, Any],
        clusters: List[List[Tuple]],
        labels,
        groups: Optional[List[List[int]]] = None,
    ):
        self.net = net
        self.opts = opts
        self.clusters = clusters  # [[(x, y, layer), ...], ...]
        self.labels = labels  # cluster -> label (first pad)
        self.groups = groups if groups else [list(range(len(clusters)))]
        self.no_board_path = False  # a whole-board search already failed

    @property
    def connections(self) -> int:
        """Connections to route: clusters - 1 per group."""
        return sum(max(0, len(g) - 1) for g in self.groups)

    @property
    def cross_boards(self) -> int:
        """Gaps between board outlines left open by design."""
        return max(0, len(self.groups) - 1)


class Negotiator:
    """PathFinder over ``planner._plan`` with a shared congestion grid."""

    def __init__(
        self,
        planner: Any,
        ctx: Dict[str, Any],
        tasks: Sequence[Task],
        layers: Sequence[str],
        margin: float = DEFAULT_MARGIN,
        deadline: Optional[float] = None,
        progress: Optional[Callable[[float, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
        board_fallback: bool = True,
        priority: Sequence[str] = (),
    ) -> None:
        """``priority`` (route_nets ``first``): these nets are routed first in every
        iteration, their routes weigh PRIORITY_WEIGHT x in the other nets' congestion
        cost, and once a priority net is complete without collisions it is not ripped
        up again (later nets must go around it)."""
        self.planner = planner
        self.priority = set(priority)
        self.board_fallback = board_fallback
        self.ctx = ctx
        self.tasks = list(tasks)
        self.layers = list(layers)
        self.deadline = deadline
        self.progress = progress or (lambda f, m: None)
        self.cancelled = cancelled or (lambda: False)
        self.res = float(self.tasks[0].opts["gridStep"]) if self.tasks else 0.1
        res = self.res
        pts = [a for t in self.tasks for c in t.clusters for a in c]
        xs = [p[0] for p in pts] or [0.0]
        ys = [p[1] for p in pts] or [0.0]
        bxs = [x for poly in ctx["outlines"] for x, _ in poly] or xs
        bys = [y for poly in ctx["outlines"] for _, y in poly] or ys
        gx0 = max(min(xs) - margin, min(bxs) - 1.0)
        gy0 = max(min(ys) - margin, min(bys) - 1.0)
        gx1 = min(max(xs) + margin, max(bxs) + 1.0)
        gy1 = min(max(ys) + margin, max(bys) + 1.0)
        if board_fallback:
            # whole-board searches need congestion everywhere, when that fits
            cells = (
                len(layers) * ((max(bxs) - min(bxs)) / res + 4) * ((max(bys) - min(bys)) / res + 4)
            )
            if cells <= MAX_GLOBAL_CELLS:
                gx0, gy0 = min(bxs) - 1.0, min(bys) - 1.0
                gx1, gy1 = max(bxs) + 1.0, max(bys) + 1.0
        self.gx0 = math.floor(gx0 / res) * res
        self.gy0 = math.floor(gy0 / res) * res
        self.nx = int(math.ceil((gx1 - self.gx0) / res)) + 1
        self.ny = int(math.ceil((gy1 - self.gy0) / res)) + 1
        self.nl = len(self.layers)
        if self.nl * self.nx * self.ny > MAX_GLOBAL_CELLS:
            raise ValueError(
                f"the nets span too large an area for gridStep {res} mm "
                f"({self.nx} x {self.ny} cells); use a larger gridStep or fewer nets"
            )
        self.occ = np.zeros((self.nl, self.nx, self.ny), dtype=np.int16)
        self.occ_p = (
            np.zeros((self.nl, self.nx, self.ny), dtype=np.int16) if self.priority else None
        )
        self.clean: Dict[str, bool] = {}
        self.hist = np.zeros((self.nl, self.nx, self.ny), dtype=np.float32)
        self.pres_fac = 0.5
        self.w_max = max((t.opts["width"] for t in self.tasks), default=0.2)
        self.cache: Dict[Any, Any] = {}
        self.lindex = {L: k for k, L in enumerate(self.layers)}
        # per net: footprint cell indices (flat) and centreline cells (flat)
        self.fp: Dict[str, Any] = {}
        self.centre: Dict[str, Any] = {}
        self.plans: Dict[str, List[Any]] = {}
        self.failed: Dict[str, List[str]] = {}

    # -------------------------------------------------------------- windows
    def _window(
        self, task: Task, idxs: Optional[Sequence[int]] = None
    ) -> Tuple[float, float, float, float]:
        cl = task.clusters if idxs is None else [task.clusters[i] for i in idxs]
        pts = [a for c in cl for a in c]
        m = float(task.opts.get("searchMargin", DEFAULT_MARGIN))
        x0 = max(min(p[0] for p in pts) - m, self.gx0 + self.res)
        y0 = max(min(p[1] for p in pts) - m, self.gy0 + self.res)
        x1 = min(max(p[0] for p in pts) + m, self.gx0 + (self.nx - 2) * self.res)
        y1 = min(max(p[1] for p in pts) + m, self.gy0 + (self.ny - 2) * self.res)
        return (x0, y0, x1, y1)

    def _cost_fn(self):
        res = self.res

        def fn(x0: float, y0: float, nx: int, ny: int, step: float):
            if abs(step - res) > 1e-9:
                return None  # refined grid: no congestion map at this step
            i0 = int(round((x0 - self.gx0) / res))
            j0 = int(round((y0 - self.gy0) / res))
            out = np.zeros((self.nl, nx, ny), dtype=np.float32)
            a0, b0 = max(i0, 0), max(j0, 0)
            a1, b1 = min(i0 + nx, self.nx), min(j0 + ny, self.ny)
            if a0 >= a1 or b0 >= b1:
                return None
            sub_o = self.occ[:, a0:a1, b0:b1].astype(np.float32)
            if self.occ_p is not None:
                sub_o += (PRIORITY_WEIGHT - 1.0) * self.occ_p[:, a0:a1, b0:b1]
            sub_h = self.hist[:, a0:a1, b0:b1]
            out[:, a0 - i0 : a1 - i0, b0 - j0 : b1 - j0] = sub_h + self.pres_fac * PRES_BASE * sub_o
            return out

        return fn

    # ------------------------------------------------------------ footprints
    def _rasterise(self, task: Task, plans: Sequence[Any]):
        """(footprint flat indices, centreline flat indices) of a net's plans."""
        from commands.astar_support import mark_shape

        res = self.res
        w = task.opts["width"]
        clr = task.opts.get("clearance")
        if clr is None:
            clr = self.ctx["rules"].for_net(task.net)["clearance"]
        # conservative: own half width + clearance + the widest member's half width + the
        # grid margin, so two routes outside each other's footprint are legal
        grid_margin = 0.15 * res + 0.002
        r_track = w / 2 + clr + self.w_max / 2 + grid_margin
        r_via = task.opts["viaSize"] / 2 + clr + self.w_max / 2 + grid_margin
        n_layer = self.nx * self.ny
        fp_parts: List[Any] = []
        centre: List[int] = []
        for plan in plans:
            for layer, a, b, _w in plan.tracks:
                k = self.lindex.get(layer)
                if k is None:
                    continue
                shape = cg.Shape("capsule", (a[0], a[1], b[0], b[1], 0.0), [layer])
                fp_parts.append(self._mark_flat(shape, r_track, [k], mark_shape))
                n = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) / (res / 2)))
                for s in range(n + 1):
                    x = a[0] + (b[0] - a[0]) * s / n
                    y = a[1] + (b[1] - a[1]) * s / n
                    c = self._cell(x, y)
                    if c is not None:
                        centre.append(k * n_layer + c)
            for x, y in plan.vias:
                shape = cg.Shape("circle", (x, y, 0.0), self.layers)
                fp_parts.append(self._mark_flat(shape, r_via, range(self.nl), mark_shape))
                c = self._cell(x, y)
                if c is not None:
                    centre += [k * n_layer + c for k in range(self.nl)]
        fp = np.unique(np.concatenate(fp_parts)) if fp_parts else np.zeros(0, dtype=np.int64)
        return fp, np.unique(np.array(centre, dtype=np.int64))

    def _mark_flat(self, shape, r, ks, mark_shape):
        bx0, by0, bx1, by1 = shape.bbox
        res = self.res
        i0 = max(0, int((bx0 - r - self.gx0) / res) - 1)
        j0 = max(0, int((by0 - r - self.gy0) / res) - 1)
        i1 = min(self.nx - 1, int((bx1 + r - self.gx0) / res) + 2)
        j1 = min(self.ny - 1, int((by1 + r - self.gy0) / res) + 2)
        if i0 > i1 or j0 > j1:
            return np.zeros(0, dtype=np.int64)
        sub = np.zeros((i1 - i0 + 1, j1 - j0 + 1), dtype=bool)
        mark_shape(sub, shape, r, self.gx0 + i0 * res, self.gy0 + j0 * res, res)
        ii, jj = np.nonzero(sub)
        flat = (ii + i0) * self.ny + (jj + j0)
        n_layer = self.nx * self.ny
        return np.concatenate([k * n_layer + flat for k in ks]).astype(np.int64)

    def _cell(self, x: float, y: float) -> Optional[int]:
        i = int(round((x - self.gx0) / self.res))
        j = int(round((y - self.gy0) / self.res))
        if 0 <= i < self.nx and 0 <= j < self.ny:
            return i * self.ny + j
        return None

    def _set_net(self, net: str, fp, centre) -> None:
        old = self.fp.get(net)
        grids = [self.occ.reshape(-1)]
        if self.occ_p is not None and net in self.priority:
            grids.append(self.occ_p.reshape(-1))
        for flat in grids:
            if old is not None and len(old):
                flat[old] -= 1
            if fp is not None and len(fp):
                flat[fp] += 1
        self.fp[net] = fp
        self.centre[net] = centre

    # -------------------------------------------------------------- routing
    def _route_net(self, task: Task) -> Tuple[List[Any], List[str]]:
        """Grow a tree over each group of the net's clusters against the current congestion."""
        plans: List[Any] = []
        errors: List[str] = []
        for group in task.groups:
            if len(group) >= 2:
                p, e = self._route_group(task, group)
                plans += p
                errors += e
        return plans, errors

    def _route_group(self, task: Task, group: Sequence[int]) -> Tuple[List[Any], List[str]]:
        """One tree over the clusters ``group`` (indices into ``task.clusters``)."""
        window = self._window(task, group)
        cost_fn = self._cost_fn()
        tree = list(task.clusters[group[0]])
        remaining = list(group[1:])
        plans: List[Any] = []
        errors: List[str] = []
        steps = [task.opts["gridStep"]]
        if task.opts.get("refine", True) and task.opts["gridStep"] / 2 >= 0.025:
            steps.append(task.opts["gridStep"] / 2)
        while remaining:
            dst = [a for ci in remaining for a in task.clusters[ci]]
            plan, st = None, {}
            tries = [(step, window) for step in steps]
            if self.board_fallback and not task.no_board_path:
                tries.append((task.opts["gridStep"], None))
            enclosed = False
            for step, win in tries:
                if win is None and enclosed:
                    break
                o = dict(task.opts, gridStep=step, deadline=self.deadline)
                plan, st = self.planner._plan(
                    self.ctx, task.net, tree, dst, o, (), win, cost_fn=cost_fn, cache=self.cache
                )
                if plan is not None or st.get("timedOut"):
                    break
                enclosed = enclosed or bool(st.get("enclosed"))
                if win is None:
                    # soft costs never block: a whole-board failure is permanent
                    task.no_board_path = True
            if plan is None:
                errors.append(
                    f"{task.labels[remaining[0]]}: {st.get('reason', 'no route')}"
                    if len(remaining) == 1
                    else f"{len(remaining)} clusters: {st.get('reason', 'no route')}"
                )
                break
            ex, ey, el = plan.points[-1]
            reached = min(
                remaining,
                key=lambda ci: min(
                    math.hypot(ex - a[0], ey - a[1]) + (0 if a[2] == el else 1e3)
                    for a in task.clusters[ci]
                ),
            )
            remaining.remove(reached)
            tree += task.clusters[reached]
            for layer, a, b, _w in plan.tracks:
                n = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.5))
                for s in range(n + 1):
                    tree.append((a[0] + (b[0] - a[0]) * s / n, a[1] + (b[1] - a[1]) * s / n, layer))
            plans.append(plan)
        return plans, errors

    def run(self, iterations: int, patience: int = DEFAULT_PATIENCE) -> Dict[str, Any]:
        history: List[Dict[str, Any]] = []
        best = None
        best_key = None
        since_best = 0
        stop_reason = "iterations"
        total = len(self.tasks)
        for it in range(1, iterations + 1):
            if self.deadline and time.time() > self.deadline:
                stop_reason = "maxSeconds"
                break
            if self.cancelled():
                stop_reason = "cancelled"
                break
            t_it = time.time()
            for n_done, task in enumerate(self.tasks):
                if self.cancelled() or (self.deadline and time.time() > self.deadline):
                    break
                if task.net in self.priority and self.clean.get(task.net):
                    continue  # a finished priority net is not ripped up again
                self._set_net(task.net, None, None)  # rip up
                plans, errors = self._route_net(task)
                fp, centre = self._rasterise(task, plans)
                self._set_net(task.net, fp, centre)
                self.plans[task.net] = plans
                self.failed[task.net] = errors
                self.progress(
                    ((it - 1) * total + n_done + 1) / float(iterations * total),
                    f"iteration {it}: routed {task.net}",
                )
            else:
                # full iteration: evaluate
                summary = self._evaluate(it, time.time() - t_it)
                history.append(summary)
                key = (summary["cleanNets"], -summary["collisions"], -summary["lengthMm"])
                if best_key is None or key > best_key:
                    best_key = key
                    best = self._snapshot(summary)
                    since_best = 0
                else:
                    since_best += 1
                if summary["cleanNets"] == total:
                    stop_reason = "converged"
                    break
                if since_best >= patience:
                    stop_reason = "no improvement"
                    break
                self.pres_fac *= PRES_GROWTH
                continue
            stop_reason = "cancelled" if self.cancelled() else "maxSeconds"
            if best is None:
                # the first pass did not finish: keep what it routed so far
                summary = self._evaluate(it, time.time() - t_it)
                summary["partial"] = True
                history.append(summary)
                best = self._snapshot(summary)
            break
        return {"history": history, "best": best, "stopReason": stop_reason}

    def _evaluate(self, it: int, seconds: float) -> Dict[str, Any]:
        flat = self.occ.reshape(-1)
        collisions = 0
        colliding: Dict[str, int] = {}
        hist_flat = self.hist.reshape(-1)
        for task in self.tasks:
            centre = self.centre.get(task.net)
            if centre is None or not len(centre):
                continue
            own = np.isin(centre, self.fp[task.net])
            over = flat[centre] - own.astype(np.int16)
            bad = centre[over > 0]
            if len(bad):
                colliding[task.net] = int(len(bad))
                collisions += int(len(bad))
                # history on the collision cells and their neighbours (both nets move)
                for d in (0, -1, 1, -self.ny, self.ny):
                    nb = bad + d
                    nb = nb[(nb >= 0) & (nb < len(hist_flat))]
                    hist_flat[nb] += HIST_STEP
        self.clean = {
            t.net: (
                not self.failed.get(t.net)
                and len(self.plans.get(t.net) or []) == t.connections
                and t.net not in colliding
            )
            for t in self.tasks
        }
        clean = sum(1 for ok in self.clean.values() if ok)
        found = sum(len(self.plans.get(t.net) or []) for t in self.tasks)
        missing = sum(t.connections - len(self.plans.get(t.net) or []) for t in self.tasks)
        length = sum(p.length for t in self.tasks for p in self.plans.get(t.net) or [])
        return {
            "iteration": it,
            "cleanNets": clean,
            "connectionsFound": found,
            "connectionsMissing": missing,
            "collisions": collisions,
            "collidingNets": len(colliding),
            "lengthMm": round(length, 2),
            "seconds": round(seconds, 2),
            "_colliding": colliding,
        }

    def _snapshot(self, summary: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "iteration": summary["iteration"],
            "plans": {t.net: list(self.plans.get(t.net) or []) for t in self.tasks},
            "failed": {t.net: list(self.failed.get(t.net) or []) for t in self.tasks},
            "colliding": dict(summary["_colliding"]),
        }


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------


class NetsRouter:
    """``route_nets`` on top of a RouterCommands instance (``commands.astar_router``).

    Every requested net gets a row in the reply: ``routed`` / ``partial`` /
    ``rejected`` / ``failed`` (with a reason) for the nets that were routed,
    ``alreadyConnected`` and ``nothingToRoute`` (with the reason: one pad, or
    connected only through locked copper) for the rest.

    ``includeLocked`` (alias ``ripLocked``) rips the locked tracks/vias of the
    requested nets and routes them again in the same call; a net that does not
    end up completely routed gets its old copper back (and the other nets'
    new routes are checked against that copper). ``first`` routes those nets
    before the rest with priority (see ``Negotiator``). ``keepIf`` measures
    the requested nets before and after (unconnected connections, routed
    length) and reverts everything when the result is not better.
    """

    def __init__(self, router: Any) -> None:
        self.rc = router

    def route_nets(self, params: Dict[str, Any]) -> Dict[str, Any]:
        rc = self.rc
        board = rc.board
        if not board:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        records: List[Dict[str, Any]] = []
        try:
            nets, iterations, max_s, patience = _validate(params)
            missing = [n for n in nets if board.FindNet(n) is None]
            if missing:
                raise ValueError(f"nets not found: {missing}")
            first = _first(params, nets)
            include_locked = _include_locked(params)
            from commands.astar_router import _keep_mode

            keep_if = _keep_mode(params)
            order = first + [n for n in nets if n not in first]
            is_async = bool(params.get("async"))
            before = rc._net_metrics(nets) if keep_if and not is_async else None
            if include_locked:
                records = self._rip_locked(order)
            ctx = rc._context()
            shared = _route_params(params)
            tasks, skipped = self._tasks(ctx, order, shared, params, include_locked)
        except ValueError as exc:
            self._restore(records)
            return _fail("Invalid route_nets request", str(exc))
        except Exception as exc:
            self._restore(records)
            logger.exception("route_nets failed")
            return _fail("route_nets failed", f"{type(exc).__name__}: {exc}")
        rip_nets = sorted({r["net"] for r in records})
        if not tasks:
            self._restore(records)
            return _nothing_reply(nets, skipped, t0)
        if is_async:
            # the job computes on the geometric snapshot; job_apply rips again
            self._restore(records)
            records = []
        layers = tasks[0].opts["layers"]
        margin = float(params.get("searchMargin", DEFAULT_MARGIN))
        apply_params = {
            "dryRun": bool(params.get("dryRun", False)),
            "locked": bool(params.get("locked", False)),
            "detail": params.get("detail"),
            "limit": params.get("limit"),
            "keepIf": keep_if,
            "_nets": list(nets),
            "_first": list(first),
        }

        def compute(deadline, progress=None, cancelled=None) -> Dict[str, Any]:
            neg = Negotiator(
                rc,
                ctx,
                tasks,
                layers,
                margin,
                deadline,
                progress,
                cancelled,
                bool(params.get("boardFallback", True)),
                priority=first,
            )
            return neg.run(iterations, patience)

        if is_async:
            from utils.jobs import JOBS

            holder: Dict[str, Any] = {}

            def work(jctx) -> Dict[str, Any]:
                start = time.time()
                outcome = compute(
                    start + max_s,
                    lambda f, m: jctx.progress(f, m),
                    lambda: jctx.cancelled,
                )
                holder["outcome"] = outcome
                summary = _history_rows(outcome, params)
                return {
                    "success": outcome.get("best") is not None,
                    "message": (
                        f"Negotiation finished ({outcome['stopReason']}); "
                        "call job_apply to write the best iteration"
                    ),
                    "stopReason": outcome["stopReason"],
                    "iterations": summary,
                    "engine": native_astar.engine(),
                    "seconds": round(time.time() - start, 2),
                }

            def apply_fn(job, apply_opts: Dict[str, Any]) -> Dict[str, Any]:
                outcome = holder.get("outcome")
                if not outcome:
                    return _fail("The route_nets job has no result to apply")
                res = self._apply(
                    tasks, outcome, dict(apply_params), skipped, time.time(), rip_nets=rip_nets
                )
                if res.get("written") and res.get("success"):
                    path = _board_path(rc.board)
                    if path:
                        try:
                            rc.board.Save(path)
                            res["_boardFileWritten"] = {"mode": "memory", "path": path}
                        except Exception as exc:
                            res.setdefault("warnings", []).append(f"board not saved: {exc}")
                return res

            job = JOBS.start(
                "route_nets",
                work,
                params={"nets": nets, "iterations": iterations, "maxSeconds": max_s},
                apply_fn=apply_fn,
                stall_timeout=max(60.0, max_s),
            )
            return {
                "success": True,
                "async": True,
                "jobId": job.id,
                "state": job.state,
                "nets": len(tasks),
                "message": (
                    f"route_nets started for {len(tasks)} nets; poll job_status, then call "
                    "job_apply to write the best result"
                ),
                "_skipAutoSave": True,
            }

        try:
            outcome = compute(t0 + max_s)
        except ValueError as exc:
            self._restore(records)
            return _fail("Invalid route_nets request", str(exc))
        except Exception as exc:
            self._restore(records)
            logger.exception("route_nets failed")
            return _fail("route_nets failed", f"{type(exc).__name__}: {exc}")
        return self._apply(
            tasks,
            outcome,
            dict(apply_params, _params=params, _before=before),
            skipped,
            t0,
            records=records,
        )

    # ------------------------------------------------------------- setup
    def _tasks(
        self,
        ctx: Dict[str, Any],
        nets: Sequence[str],
        shared: Dict[str, Any],
        params,
        include_locked: bool = False,
    ) -> Tuple[List[Task], List[Dict[str, Any]]]:
        rc = self.rc
        tasks: List[Task] = []
        skipped: List[Dict[str, Any]] = []
        layers = None
        locked = self._locked_counts(nets)
        index = rc._outline_index(ctx)
        for net in nets:
            opts = rc._options(ctx, net, shared)
            opts["searchMargin"] = float(params.get("searchMargin", DEFAULT_MARGIN))
            # the negotiation's congestion map lives on one grid: no multi-resolution
            opts["multiRes"] = False
            if layers is None:
                layers = opts["layers"]
            clusters, labels, seeds = self._clusters(ctx, net, opts["layers"], with_pads=True)
            groups = _board_groups(clusters, seeds, index, rc) if len(clusters) >= 2 else None
            task = Task(net, opts, clusters, labels, groups)
            if task.connections >= 1:
                tasks.append(task)
                continue
            row: Dict[str, Any] = {"net": net}
            if task.cross_boards:
                row["status"] = "alreadyConnected"
                row["crossesBoards"] = task.cross_boards
                row["reason"] = (
                    "each board's piece is connected; the gap between board outlines is open "
                    "by design (a cable joins it)"
                )
                skipped.append(row)
                continue
            if not clusters:
                row["status"] = "nothingToRoute"
                row["reason"] = f"no pads with copper on {opts['layers']}"
            elif self._pad_count(net) < 2:
                row["status"] = "nothingToRoute"
                row["reason"] = "the net has a single pad"
            elif locked.get(net) and not include_locked:
                row["status"] = "nothingToRoute"
                row["reason"] = (
                    f"already connected through locked copper ({locked[net]} locked "
                    "tracks/vias); includeLocked: true rips and re-routes it"
                )
            else:
                row["status"] = "alreadyConnected"
            skipped.append(row)
        return tasks, skipped

    def _pad_count(self, net: str) -> int:
        return sum(
            1 for fp in self.rc.board.GetFootprints() for p in fp.Pads() if p.GetNetname() == net
        )

    def _locked_counts(self, nets: Sequence[str]) -> Dict[str, int]:
        wanted = set(nets)
        out: Dict[str, int] = {}
        for t in self.rc.board.GetTracks():
            try:
                n = t.GetNetname()
                if n in wanted and t.IsLocked():
                    out[n] = out.get(n, 0) + 1
            except Exception:
                continue
        return out

    def _rip_locked(self, nets: Sequence[str]) -> List[Dict[str, Any]]:
        """Delete the locked tracks/arcs/vias of ``nets``; returns their records."""
        import pcbnew
        from commands.astar_support import record_item

        rc = self.rc
        board = rc.board
        wanted = set(nets)
        items = []
        for t in board.GetTracks():
            try:
                if t.GetNetname() in wanted and t.IsLocked():
                    items.append(t)
            except Exception:
                continue
        records = [record_item(board, pcbnew, it) for it in items]
        rc._delete(items)
        try:
            board.BuildConnectivity()
        except Exception:
            pass
        return records

    def _restore(self, records: Sequence[Dict[str, Any]]) -> None:
        if not records:
            return
        import pcbnew
        from commands.astar_support import restore_items

        board = self.rc.board
        restore_items(board, pcbnew, records)
        try:
            board.BuildConnectivity()
        except Exception:
            pass

    def _clusters(self, ctx, net: str, layers: Sequence[str], with_pads: bool = False):
        """Anchor points of each separately connected copper cluster of ``net`` (and, with
        ``with_pads``, the pad that seeded each cluster)."""
        rc = self.rc
        board = rc.board
        pads = [p for fp in board.GetFootprints() for p in fp.Pads() if p.GetNetname() == net]
        seen: set = set()
        clusters: List[List[Tuple]] = []
        labels: List[str] = []
        seeds: List[Any] = []
        for pad in pads:
            if pad.m_Uuid.AsString() in seen:
                continue
            label = f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
            ep = {"kind": "pad", "pad": pad, "label": label}
            anchors, ids = rc._endpoint_group(ctx, ep, net, layers)
            ids.add(pad.m_Uuid.AsString())
            seen |= ids
            if anchors:
                clusters.append(anchors)
                labels.append(label)
                seeds.append(pad)
        if with_pads:
            return clusters, labels, seeds
        return clusters, labels

    # ------------------------------------------------------------- apply
    def _verify_written(
        self,
        to_write: Sequence[Tuple[str, Any, Dict[str, Any]]],
        written: List[Any],
        rows: List[Dict[str, Any]],
    ) -> Tuple[List[Any], Set[str]]:
        """MCP_ISSUES #57: check the copper as written (read back from the board, against a
        fresh model of the whole board) with the project's ``.kicad_dru`` rules and the pads'
        own clearances. A net that fails is deleted again and its row becomes ``rejected``.
        Returns (the items still written, the nets dropped)."""
        rc = self.rc
        if not written:
            return written, set()
        try:
            ctx = rc._context()
        except Exception:
            logger.debug("route_nets final check: no context", exc_info=True)
            return written, set()
        opts_of = {net: o for net, _plan, o in to_write}
        by_net: Dict[str, List[Any]] = {}
        for it in written:
            try:
                by_net.setdefault(it.GetNetname(), []).append(it)
            except Exception:
                continue
        dropped: Set[str] = set()
        for net, items in by_net.items():
            try:
                bad = rc._final_check(ctx, net, items, opts_of.get(net) or {})
            except Exception:
                logger.debug("route_nets final check failed", exc_info=True)
                continue
            if not bad:
                continue
            dropped.add(net)
            rc._delete(items)
            v = bad[0]
            for r in rows:
                if r["net"] == net:
                    r["status"] = "rejected"
                    r["reason"] = (
                        f"written copper fails the .kicad_dru check at {v['at']} vs "
                        f"{v['obstacle']} (gap {v['gapMm']} < {v['requiredMm']} mm); removed"
                    )
        if dropped:
            try:
                rc.board.BuildConnectivity()
            except Exception:
                pass
        keep = [it for n, items in by_net.items() if n not in dropped for it in items]
        return keep, dropped

    def _check_plans(self, ctx, tasks, best, old_copper: List[cg.Shape], keep_old: Set[str]):
        """Exact check of the best iteration's plans; (rows, plans to write)."""
        rc = self.rc
        accepted: List[cg.Shape] = list(old_copper)
        rows: List[Dict[str, Any]] = []
        to_write: List[Tuple[str, Any, Dict[str, Any]]] = []
        for task in tasks:
            plans = best["plans"].get(task.net) or []
            row: Dict[str, Any] = {
                "net": task.net,
                "connections": task.connections,
                "found": len(plans),
            }
            if task.cross_boards:
                row["crossesBoards"] = task.cross_boards
            errors = best["failed"].get(task.net) or []
            if errors:
                row["unrouted"] = errors[:3]
            others = [s for s in accepted if s.net != task.net]
            bad = []
            for plan in plans:
                bad += rc._check(ctx, task.net, plan, task.opts, others)
            if bad:
                v = bad[0]
                row["status"] = "rejected"
                row["reason"] = (
                    f"fails clearance at {v['at']} vs {v['obstacle']} "
                    f"(gap {v['gapMm']} < {v['requiredMm']} mm)"
                )
                rows.append(row)
                continue
            if not plans:
                row["status"] = "failed"
                row["reason"] = errors[0] if errors else "no route found"
                rows.append(row)
                continue
            row["status"] = "routed" if not errors else "partial"
            if errors:
                row["reason"] = f"{len(errors)} connection(s) not found: {errors[0]}"
            row["lengthMm"] = round(sum(p.length for p in plans), 3)
            row["vias"] = sum(len(p.vias) for p in plans)
            rows.append(row)
            if task.net in keep_old:
                continue  # its old (locked) copper is restored instead
            for plan in plans:
                to_write.append((task.net, plan, task.opts))
                accepted.extend(_plan_shapes(task.net, plan, task.opts, ctx["cu"]))
        return rows, to_write

    def _apply(
        self,
        tasks,
        outcome,
        opts: Dict[str, Any],
        skipped,
        t0: float,
        records: Optional[List[Dict[str, Any]]] = None,
        rip_nets: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """Check and write the best iteration.

        ``records``: locked copper already ripped from the board (sync call);
        ``rip_nets``: nets whose locked copper is ripped now (job_apply of an
        async call). Ripped nets that do not end up routed get their copper back.
        """
        rc = self.rc
        params = opts.pop("_params", None) or opts
        dry = bool(opts.get("dryRun"))
        locked = bool(opts.get("locked"))
        keep_if = opts.get("keepIf")
        requested = list(opts.get("_nets") or [t.net for t in tasks])
        first = list(opts.get("_first") or [])
        before = opts.get("_before")
        best = outcome.get("best")
        history = _history_rows(outcome, params)
        pending: List[Dict[str, Any]] = list(records or [])
        if best is None:
            self._restore(pending)
            return _fail(
                "route_nets found no complete iteration (time limit or cancelled before the "
                "first pass finished); nothing was written",
                stopReason=outcome.get("stopReason"),
                iterations=history,
                seconds=round(time.time() - t0, 3),
            )
        written: List[Any] = []
        keep_report = None
        reverted = False
        corridors: Optional[Dict[str, Any]] = None
        try:
            if keep_if and before is None:
                before = rc._net_metrics(requested)
            if records is None and rip_nets:
                pending = self._rip_locked(rip_nets)
            by_net: Dict[str, List[Dict[str, Any]]] = {}
            for r in pending:
                by_net.setdefault(r["net"], []).append(r)
            if pending and not dry:
                # power corridors over the ripped copper are suspended, rebuilt below (A9)
                corridors = suspend_window_corridors(rc.board, records_box(pending))
            ctx = rc._context()
            keep_old: Set[str] = set()
            while True:
                old = [
                    s
                    for n in sorted(keep_old)
                    for s in _record_shapes(rc.board, by_net[n], ctx["cu"])
                ]
                rows, to_write = self._check_plans(ctx, tasks, best, old, keep_old)
                newly = {
                    r["net"]
                    for r in rows
                    if r["net"] in by_net and r["status"] != "routed" and r["net"] not in keep_old
                }
                if not newly:
                    break
                keep_old |= newly
            for r in rows:
                if r["net"] in keep_old:
                    r["lockedRestored"] = True
            if to_write and (not dry or keep_if):
                for net, plan, o in to_write:
                    written += rc._write(net, plan, o, locked)
                written, dropped = self._verify_written(to_write, written, rows)
                # a ripped (locked) net whose new routes failed gets its old copper back
                keep_old |= {n for n in dropped if n in by_net}
            restore_now = [r for r in pending if r["net"] in keep_old]
            self._restore(restore_now)
            pending = [r for r in pending if r["net"] not in keep_old]
            if keep_if and (written or by_net):
                kept, keep_report = _keep_decision(keep_if, before, rc._net_metrics(requested))
                if dry:
                    keep_report["wouldKeep"] = keep_report.pop("kept")
                if dry or not kept:
                    rc._delete(written)
                    written = []
                    self._restore(pending)
                    pending = []
                    reverted = not dry
            elif dry:
                self._restore(pending)
                pending = []
        except Exception as exc:
            logger.exception("route_nets apply failed")
            rc._delete(written)
            self._restore(pending)
            restore_window_corridors(rc.board, corridors)
            return _fail("Writing the routes failed; the board is unchanged", str(exc))
        corridor_info = None
        if corridors:
            if written and not dry:
                corridor_info = rebuild_window_corridors(rc.board, corridors)
            else:
                restore_window_corridors(rc.board, corridors)
        rows_all = rows + [dict(s) for s in skipped]
        index = {n: i for i, n in enumerate(requested)}
        rows_all.sort(key=lambda r: index.get(r["net"], len(index)))
        counts: Dict[str, int] = {}
        by_status: Dict[str, List[str]] = {}
        for r in rows_all:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            by_status.setdefault(r["status"], []).append(r["net"])
        ok = counts.get("routed", 0) + counts.get("partial", 0)
        limit = resolve_limit(params)
        rest = []
        if counts.get("alreadyConnected"):
            rest.append(f"{counts['alreadyConnected']} already connected")
        if counts.get("nothingToRoute"):
            rest.append(f"{counts['nothingToRoute']} with nothing to route")
        out: Dict[str, Any] = {
            "success": ok > 0 and not reverted,
            "message": (
                f"{'Planned' if dry else 'Routed'} {counts.get('routed', 0)} of {len(tasks)} nets "
                f"completely ({counts.get('partial', 0)} partial, {counts.get('rejected', 0)} "
                f"rejected, {counts.get('failed', 0)} failed) after {len(history)} iteration(s); "
                f"stop: {outcome.get('stopReason')}" + (f"; {', '.join(rest)}" if rest else "")
            ),
            "statusCounts": counts,
            "netsByStatus": by_status,
            "bestIteration": best["iteration"],
            "stopReason": outcome.get("stopReason"),
            "written": bool(written) and not dry,
            "dryRun": dry,
            "engine": native_astar.engine(),
            "seconds": round(time.time() - t0, 3),
        }
        if first:
            out["routingOrder"] = [t.net for t in tasks]
        if by_net:
            out["lockedRipped"] = {
                "nets": sorted(by_net),
                "items": sum(len(v) for v in by_net.values()),
                "restoredNets": sorted(keep_old),
            }
            if corridor_info:
                out["lockedRipped"]["corridors"] = corridor_info
        if keep_report is not None:
            out["keepIf"] = keep_report
        cross_nets = [t.net for t in tasks if t.cross_boards] + [
            s["net"] for s in skipped if s.get("crossesBoards")
        ]
        if cross_nets:
            out["crossesBoards"] = {
                "nets": cross_nets[:20],
                "count": len(cross_nets),
                "note": "gaps between board outlines are open by design (a cable joins them)",
            }
        # spec 2.8: compact audit of the requested nets after the write (or of the board as it
        # stands when nothing was written): power copper below class width, vias in pads,
        # track per layer, and the connections still missing within each board
        try:
            audit = rc._post_route_audit(requested, full=True)
            audit.update(rc._real_unconnected(requested))
            out["audit"] = audit
        except Exception as exc:  # never fail a route over its audit
            logger.debug("route_nets audit failed", exc_info=True)
            out["audit"] = {"error": f"{type(exc).__name__}: {exc}"}
        out.update(summarize_items(history, limit, "iterations"))
        out.update(summarize_items(rows_all, limit, "nets"))
        alr = by_status.get("alreadyConnected") or []
        if alr:
            out["alreadyConnected"] = alr[:20]
        if reverted:
            out["message"] = (
                f"Not kept (keepIf {keep_if}): the routes did not improve the requested nets; "
                "the board is unchanged"
            )
            out["errorDetails"] = (
                f"unconnected {keep_report['before']['unconnected']} -> "
                f"{keep_report['after']['unconnected']}, length "
                f"{keep_report['before']['lengthMm']} -> {keep_report['after']['lengthMm']} mm"
            )
        elif not ok:
            out["errorDetails"] = "no net could be routed without collisions"
        if dry or not out["written"]:
            out["_skipAutoSave"] = True
        return out


def _board_groups(clusters, seeds, index, rc) -> Optional[List[List[int]]]:
    """Cluster indices grouped by board outline (MCP_ISSUES #70), or None when the clusters do
    not span two outlines. A cluster outside every outline joins the group of its nearest
    cluster."""
    if not index.multi:
        return None
    oids = rc._cluster_outlines([[p] for p in seeds], index)
    known = sorted({o for o in oids if o is not None})
    if len(known) < 2:
        return None
    by: Dict[int, List[int]] = {o: [] for o in known}
    for i, o in enumerate(oids):
        if o is not None:
            by[o].append(i)
    for i, o in enumerate(oids):
        if o is not None:
            continue
        ax, ay = clusters[i][0][0], clusters[i][0][1]
        best = min(
            (j for j, oj in enumerate(oids) if oj is not None),
            key=lambda j: math.hypot(clusters[j][0][0] - ax, clusters[j][0][1] - ay),
        )
        by[oids[best]].append(i)
    return [sorted(g) for g in by.values() if g]


def _keep_decision(mode, before, after):
    from commands.astar_router import keep_decision

    return keep_decision(mode, before, after)


def _plan_shapes(net: str, plan: Any, opts: Dict[str, Any], cu: Sequence[str]) -> List[cg.Shape]:
    out = [
        cg.Shape("capsule", (a[0], a[1], b[0], b[1], w / 2), [layer], net, "track")
        for layer, a, b, w in plan.tracks
    ]
    out += [
        cg.Shape(
            "circle", (x, y, opts["viaSize"] / 2), cu, net, "via", meta={"drill": opts["viaDrill"]}
        )
        for x, y in plan.vias
    ]
    return out


def _record_shapes(board: Any, records: Sequence[Dict[str, Any]], cu: Sequence[str]):
    """Obstacle shapes of ripped tracks/arcs/vias (``astar_support.record_item`` records)."""
    out: List[cg.Shape] = []
    for r in records:
        if r["cls"] == "PCB_VIA":
            x, y = r["pos"][0] / cg.NM, r["pos"][1] / cg.NM
            out.append(
                cg.Shape(
                    "circle",
                    (x, y, r["size"] / cg.NM / 2),
                    cu,
                    r["net"],
                    "via",
                    meta={"drill": r["drill"] / cg.NM},
                )
            )
            continue
        try:
            layer = board.GetLayerName(r["layer"])
        except Exception:
            continue
        pts = [r["start"]] + ([r["mid"]] if "mid" in r else []) + [r["end"]]
        hw = r["width"] / cg.NM / 2
        for a, b in zip(pts, pts[1:]):
            out.append(
                cg.Shape(
                    "capsule",
                    (a[0] / cg.NM, a[1] / cg.NM, b[0] / cg.NM, b[1] / cg.NM, hw),
                    [layer],
                    r["net"],
                    "track",
                )
            )
    return out


def _nothing_reply(nets: Sequence[str], skipped: List[Dict[str, Any]], t0: float):
    counts: Dict[str, int] = {}
    by_status: Dict[str, List[str]] = {}
    for r in skipped:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        by_status.setdefault(r["status"], []).append(r["net"])
    if set(counts) == {"alreadyConnected"}:
        message = "Every net is already connected; nothing to route"
    else:
        parts = []
        if counts.get("alreadyConnected"):
            parts.append(f"{counts['alreadyConnected']} already connected")
        if counts.get("nothingToRoute"):
            parts.append(f"{counts['nothingToRoute']} with nothing to route")
        message = "Nothing to route: " + ", ".join(parts)
    return {
        "success": True,
        "message": message,
        "statusCounts": counts,
        "netsByStatus": by_status,
        "nets": skipped,
        "netsCount": len(skipped),
        "alreadyConnected": (by_status.get("alreadyConnected") or [])[:20],
        "written": False,
        "seconds": round(time.time() - t0, 3),
        "_skipAutoSave": True,
    }


def _route_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """The route_connection options route_nets passes on to every net."""
    keys = (
        "width",
        "via",
        "clearance",
        "layersAllowed",
        "avoidRegions",
        "preferLayer",
        "otherLayerCost",
        "viaCost",
        "gridStep",
        "allowViaInPad",
    )
    return {k: params[k] for k in keys if k in params}


def _history_rows(outcome: Dict[str, Any], params: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{k: v for k, v in h.items() if not k.startswith("_")} for h in outcome["history"]]


def _first(params: Dict[str, Any], nets: Sequence[str]) -> List[str]:
    """The validated ``first`` order hint (nets routed before the rest)."""
    first = params.get("first")
    if first is None:
        return []
    if not isinstance(first, list) or not all(isinstance(n, str) and n for n in first):
        raise ValueError("first must be a list of net names")
    if len(set(first)) != len(first):
        raise ValueError("first lists a net twice")
    stray = [n for n in first if n not in nets]
    if stray:
        raise ValueError(f"first names nets that are not in nets: {stray}")
    return list(first)


def _include_locked(params: Dict[str, Any]) -> bool:
    """``includeLocked`` (alias ``ripLocked``)."""
    val = params.get("includeLocked")
    if val is None:
        val = params.get("ripLocked", False)
    if not isinstance(val, bool):
        raise ValueError("includeLocked must be true or false")
    return val


def _validate(params: Dict[str, Any]):
    nets = params.get("nets")
    if not isinstance(nets, list) or not nets or not all(isinstance(n, str) and n for n in nets):
        raise ValueError("nets must be a non-empty list of net names")
    if len(set(nets)) != len(nets):
        raise ValueError("nets lists a net twice")
    it = params.get("iterations", DEFAULT_ITERATIONS)
    if isinstance(it, bool) or not isinstance(it, int) or not 1 <= it <= MAX_ITERATIONS:
        raise ValueError(f"iterations must be an integer 1..{MAX_ITERATIONS}")
    ms = params.get("maxSeconds", DEFAULT_MAX_SECONDS)
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or ms <= 0:
        raise ValueError("maxSeconds must be a positive number of seconds")
    pat = params.get("patience", DEFAULT_PATIENCE)
    if isinstance(pat, bool) or not isinstance(pat, int) or pat < 1:
        raise ValueError("patience must be a positive integer")
    return list(nets), int(it), min(float(ms), MAX_MAX_SECONDS), int(pat)


def _board_path(board: Any) -> Optional[str]:
    try:
        path = board.GetFileName()
    except Exception:
        return None
    return str(path) if path else None
