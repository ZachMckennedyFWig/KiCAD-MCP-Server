"""``route_nets``: negotiated-congestion rip-up and reroute over a set of nets (PathFinder).

Routing leftover connections one at a time thrashes on a dense board: each
route boxes in the next one. ``route_nets`` routes a whole set of nets
together on the A* grid of ``route_connection`` and lets them negotiate:

1. Every net is routed as a tree: from its first copper cluster to the
   nearest other cluster, then from the grown tree to the next, until all
   clusters of the net are joined.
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
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from utils import copper_geometry as cg
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

DEFAULT_ITERATIONS = 8
MAX_ITERATIONS = 50
DEFAULT_MAX_SECONDS = 120.0
MAX_MAX_SECONDS = 1500.0
PRES_BASE = 4.0  # per-step cost multiplier per overlapping net, at presentFactor 1
PRES_GROWTH = 2.0
HIST_STEP = 1.0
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
    """One net to route: its options and the anchor points of each copper cluster."""

    def __init__(self, net: str, opts: Dict[str, Any], clusters: List[List[Tuple]], labels):
        self.net = net
        self.opts = opts
        self.clusters = clusters  # [[(x, y, layer), ...], ...]
        self.labels = labels  # cluster -> label (first pad)
        self.no_board_path = False  # a whole-board search already failed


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
    ) -> None:
        self.planner = planner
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
    def _window(self, task: Task) -> Tuple[float, float, float, float]:
        pts = [a for c in task.clusters for a in c]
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
        flat = self.occ.reshape(-1)
        if old is not None and len(old):
            flat[old] -= 1
        if fp is not None and len(fp):
            flat[fp] += 1
        self.fp[net] = fp
        self.centre[net] = centre

    # -------------------------------------------------------------- routing
    def _route_net(self, task: Task) -> Tuple[List[Any], List[str]]:
        """Grow a tree over the net's clusters against the current congestion."""
        window = self._window(task)
        cost_fn = self._cost_fn()
        tree = list(task.clusters[0])
        remaining = list(range(1, len(task.clusters)))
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
        clean = sum(
            1
            for t in self.tasks
            if not self.failed.get(t.net)
            and len(self.plans.get(t.net) or []) == len(t.clusters) - 1
            and t.net not in colliding
        )
        found = sum(len(self.plans.get(t.net) or []) for t in self.tasks)
        missing = sum(len(t.clusters) - 1 - len(self.plans.get(t.net) or []) for t in self.tasks)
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
    """``route_nets`` on top of a RouterCommands instance (``commands.astar_router``)."""

    def __init__(self, router: Any) -> None:
        self.rc = router

    def route_nets(self, params: Dict[str, Any]) -> Dict[str, Any]:
        rc = self.rc
        board = rc.board
        if not board:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        try:
            nets, iterations, max_s, patience = _validate(params)
            missing = [n for n in nets if board.FindNet(n) is None]
            if missing:
                raise ValueError(f"nets not found: {missing}")
            ctx = rc._context()
            shared = _route_params(params)
            tasks, skipped = self._tasks(ctx, nets, shared, params)
        except ValueError as exc:
            return _fail("Invalid route_nets request", str(exc))
        except Exception as exc:
            logger.exception("route_nets failed")
            return _fail("route_nets failed", f"{type(exc).__name__}: {exc}")
        if not tasks:
            return {
                "success": True,
                "message": "Every net is already connected; nothing to route",
                "skipped": skipped,
                "seconds": round(time.time() - t0, 3),
            }
        layers = tasks[0].opts["layers"]
        margin = float(params.get("searchMargin", DEFAULT_MARGIN))
        apply_params = {
            "dryRun": bool(params.get("dryRun", False)),
            "locked": bool(params.get("locked", False)),
            "detail": params.get("detail"),
            "limit": params.get("limit"),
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
            )
            return neg.run(iterations, patience)

        if params.get("async"):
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
                    "seconds": round(time.time() - start, 2),
                }

            def apply_fn(job, apply_opts: Dict[str, Any]) -> Dict[str, Any]:
                outcome = holder.get("outcome")
                if not outcome:
                    return _fail("The route_nets job has no result to apply")
                res = self._apply(tasks, outcome, dict(apply_params), skipped, time.time())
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
            return _fail("Invalid route_nets request", str(exc))
        except Exception as exc:
            logger.exception("route_nets failed")
            return _fail("route_nets failed", f"{type(exc).__name__}: {exc}")
        return self._apply(tasks, outcome, dict(apply_params, _params=params), skipped, t0)

    # ------------------------------------------------------------- setup
    def _tasks(
        self, ctx: Dict[str, Any], nets: Sequence[str], shared: Dict[str, Any], params
    ) -> Tuple[List[Task], List[Dict[str, Any]]]:
        rc = self.rc
        tasks: List[Task] = []
        skipped: List[Dict[str, Any]] = []
        layers = None
        for net in nets:
            opts = rc._options(ctx, net, shared)
            opts["searchMargin"] = float(params.get("searchMargin", DEFAULT_MARGIN))
            if layers is None:
                layers = opts["layers"]
            clusters, labels = self._clusters(ctx, net, opts["layers"])
            if len(clusters) < 2:
                skipped.append({"net": net, "alreadyConnected": True})
                continue
            tasks.append(Task(net, opts, clusters, labels))
        return tasks, skipped

    def _clusters(self, ctx, net: str, layers: Sequence[str]):
        """Anchor points of each separately connected copper cluster of ``net``."""
        rc = self.rc
        board = rc.board
        pads = [p for fp in board.GetFootprints() for p in fp.Pads() if p.GetNetname() == net]
        seen: set = set()
        clusters: List[List[Tuple]] = []
        labels: List[str] = []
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
        return clusters, labels

    # ------------------------------------------------------------- apply
    def _apply(self, tasks, outcome, opts: Dict[str, Any], skipped, t0: float) -> Dict[str, Any]:
        rc = self.rc
        params = opts.pop("_params", None) or opts
        dry = bool(opts.get("dryRun"))
        locked = bool(opts.get("locked"))
        best = outcome.get("best")
        rows: List[Dict[str, Any]] = []
        history = _history_rows(outcome, params)
        if best is None:
            return _fail(
                "route_nets found no complete iteration (time limit or cancelled before the "
                "first pass finished); nothing was written",
                stopReason=outcome.get("stopReason"),
                iterations=history,
                seconds=round(time.time() - t0, 3),
            )
        ctx = rc._context()
        accepted: List[cg.Shape] = []
        to_write: List[Tuple[str, Any, Dict[str, Any]]] = []
        for task in tasks:
            plans = best["plans"].get(task.net) or []
            row: Dict[str, Any] = {
                "net": task.net,
                "connections": len(task.clusters) - 1,
                "found": len(plans),
            }
            errors = best["failed"].get(task.net) or []
            if errors:
                row["unrouted"] = errors[:3]
            bad = []
            for plan in plans:
                bad += rc._check(ctx, task.net, plan, task.opts, accepted)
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
                rows.append(row)
                continue
            row["status"] = "routed" if not errors else "partial"
            row["lengthMm"] = round(sum(p.length for p in plans), 3)
            row["vias"] = sum(len(p.vias) for p in plans)
            rows.append(row)
            for plan in plans:
                to_write.append((task.net, plan, task.opts))
                for layer, a, b, w in plan.tracks:
                    accepted.append(
                        cg.Shape(
                            "capsule", (a[0], a[1], b[0], b[1], w / 2), [layer], task.net, "track"
                        )
                    )
                for x, y in plan.vias:
                    accepted.append(
                        cg.Shape(
                            "circle", (x, y, task.opts["viaSize"] / 2), ctx["cu"], task.net, "via"
                        )
                    )
        written: List[Any] = []
        if not dry and to_write:
            try:
                for net, plan, o in to_write:
                    written += rc._write(net, plan, o, locked)
            except Exception as exc:
                rc._delete(written)
                return _fail("Writing the routes failed; the board is unchanged", str(exc))
        counts: Dict[str, int] = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        ok = counts.get("routed", 0) + counts.get("partial", 0)
        limit = resolve_limit(params)
        out: Dict[str, Any] = {
            "success": ok > 0,
            "message": (
                f"{'Planned' if dry else 'Routed'} {counts.get('routed', 0)} of {len(tasks)} nets "
                f"completely ({counts.get('partial', 0)} partial, {counts.get('rejected', 0)} "
                f"rejected, {counts.get('failed', 0)} failed) after {len(history)} iteration(s); "
                f"stop: {outcome.get('stopReason')}"
            ),
            "statusCounts": counts,
            "bestIteration": best["iteration"],
            "stopReason": outcome.get("stopReason"),
            "written": bool(not dry and to_write),
            "dryRun": dry,
            "seconds": round(time.time() - t0, 3),
        }
        out.update(summarize_items(history, limit, "iterations"))
        out.update(summarize_items(rows, limit, "nets"))
        if skipped:
            out["alreadyConnected"] = [s["net"] for s in skipped][:20]
        if not ok:
            out["errorDetails"] = "no net could be routed without collisions"
        if dry:
            out["_skipAutoSave"] = True
        return out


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
    )
    return {k: params[k] for k in keys if k in params}


def _history_rows(outcome: Dict[str, Any], params: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{k: v for k, v in h.items() if not k.startswith("_")} for h in outcome["history"]]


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
