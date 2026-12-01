"""Optional compiled grid A* (the ``kicad_astar`` extension built from ``native/kicad_astar``).

``commands.astar_router.grid_search`` runs the search here when the extension is installed
in the server's Python and falls back to its pure-Python loop otherwise. Both backends give
identical results (same pop order of the open list, same float operations: the path, the
costs and the parents are bit-for-bit equal; ``tests/test_native_astar.py`` compares them).

Build / rebuild after pulling: ``npm run build:native`` (needs Rust's cargo; installs a
wheel into the venv). ``KICAD_MCP_NATIVE_ASTAR=0`` disables the extension (read per call).
"""

from __future__ import annotations

import importlib
import logging
import operator
import os
from array import array
from typing import Any, Dict, Iterator, Optional, Sequence, Set, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover - KiCad builds without numpy
    np = None  # type: ignore[assignment]

logger = logging.getLogger("kicad_interface")

# The extension's API_VERSION this module speaks; a stale build (different version) is not
# used, so pulling a newer server without rebuilding falls back to Python instead of failing.
API_VERSION = 1
ENV_VAR = "KICAD_MCP_NATIVE_ASTAR"

_UNSET = object()
_module: Any = _UNSET
_load_error: Optional[str] = None


def disabled() -> bool:
    """True when ``KICAD_MCP_NATIVE_ASTAR`` turns the extension off (0 / false / off / no)."""
    return os.environ.get(ENV_VAR, "").strip().lower() in ("0", "false", "off", "no", "python")


def _load() -> Any:
    global _module, _load_error
    if _module is _UNSET:
        try:
            kicad_astar = importlib.import_module("kicad_astar")
            ver = getattr(kicad_astar, "API_VERSION", None)
            if ver != API_VERSION:
                _module = None
                _load_error = (
                    f"kicad_astar API {ver} != {API_VERSION} (stale build: run "
                    "npm run build:native)"
                )
                logger.warning("native A*: %s; using the Python search", _load_error)
            else:
                _module = kicad_astar
        except ImportError as exc:
            _module = None
            _load_error = f"not built ({exc})"
        except Exception as exc:  # a broken build must never break routing
            _module = None
            _load_error = f"{type(exc).__name__}: {exc}"
            logger.warning("native A* failed to load: %s; using the Python search", exc)
    return _module


def module() -> Any:
    """The loaded extension, or None (not built, stale, or disabled)."""
    if disabled():
        return None
    return _load()


def engine() -> str:
    """``"native"`` when grid searches run in the extension, else ``"python"``."""
    return "native" if module() is not None else "python"


def status() -> Dict[str, Any]:
    """``{engine, available, disabled, version?, reason?}`` for backend-state replies."""
    mod = _load()
    out: Dict[str, Any] = {
        "engine": "native" if mod is not None and not disabled() else "python",
        "available": mod is not None,
        "disabled": disabled(),
    }
    if mod is not None:
        out["version"] = getattr(mod, "__version__", None)
    elif _load_error:
        out["reason"] = _load_error
    return out


class ParentMap:
    """``came`` of a native search: a read-only ``{state: parent}`` view of a flat parent
    array (-1 = no parent), with the dict operations the path code uses."""

    __slots__ = ("_p",)

    def __init__(self, parents: Any) -> None:
        self._p = parents

    def __contains__(self, s: object) -> bool:
        try:
            i = operator.index(s)  # type: ignore[arg-type]
        except TypeError:
            return False
        return 0 <= i < len(self._p) and self._p[i] >= 0

    def __getitem__(self, s: int) -> int:
        if s not in self:
            raise KeyError(s)
        return int(self._p[operator.index(s)])

    def get(self, s: int, default: Any = None) -> Any:
        return self[s] if s in self else default

    def items(self) -> Iterator[Tuple[int, int]]:
        if np is not None:
            arr = np.frombuffer(self._p, dtype=np.int32)
            for s in np.flatnonzero(arr >= 0).tolist():
                yield s, int(arr[s])
            return
        for s, p in enumerate(self._p):
            if p >= 0:
                yield s, p

    def to_dict(self) -> Dict[int, int]:
        return dict(self.items())

    def __len__(self) -> int:
        if np is not None:
            return int(np.count_nonzero(np.frombuffer(self._p, dtype=np.int32) >= 0))
        return sum(1 for p in self._p if p >= 0)


def _f64(values: Any, n: int) -> Any:
    """A contiguous float64 buffer of ``values`` (list, array or numpy array)."""
    if np is not None:
        return np.ascontiguousarray(values, dtype=np.float64).reshape(-1)
    if isinstance(values, array) and values.typecode == "d":
        return values
    return array("d", values)


def octile_map(mod: Any, nx: int, ny: int, cells: Sequence[Tuple[int, int]]) -> Any:
    """(nx, ny) float64 array of the octile distance to the nearest of ``cells``."""
    out = np.empty((nx, ny), dtype=np.float64)
    mod.octile_map(nx, ny, [(int(i), int(j)) for i, j in cells], out)
    return out


def grid_search(
    mod: Any,
    blocked: bytes,
    vblocked: bytes,
    border: bytes,
    h: Optional[Sequence[float]],
    pen: Optional[Sequence[float]],
    starts: Sequence[Tuple[int, float]],
    goals: Set[int],
    nl: int,
    nx: int,
    ny: int,
    lcost: Sequence[float],
    via_cost: float,
    weight: float,
    max_expansions: int,
    deadline: Optional[float],
    turn: Sequence[Sequence[float]],
    dirs: Sequence[Tuple[int, int]],
) -> Dict[str, Any]:
    """Run one search in the extension ``mod``; same result dict as the Python search
    (``came`` is a ``ParentMap``). Raises ValueError on input the extension rejects."""
    total = nl * nx * ny
    closed = bytearray(total)
    best = array("d", [0.0]) * total
    parents = array("i", [0]) * total
    if np is not None:
        goal_buf: Any = np.fromiter(goals, dtype=np.int64, count=len(goals))
    else:
        goal_buf = array("q", goals)
    goal, expanded, touched, timed_out = mod.grid_search(
        blocked,
        vblocked,
        border,
        None if h is None else _f64(h, nx * ny),
        None if pen is None else _f64(pen, total),
        [(int(s), float(g)) for s, g in starts],
        goal_buf,
        nl,
        nx,
        ny,
        [float(c) for c in lcost],
        float(via_cost),
        float(weight),
        int(max_expansions),
        float(deadline) if deadline else None,
        [float(c) for row in turn for c in row],
        [(int(a), int(b)) for a, b in dirs],
        closed,
        best,
        parents,
    )
    return {
        "goal": goal,
        "came": ParentMap(parents),
        "closed": closed,
        "best": best,
        "expanded": expanded,
        "touchedEdge": touched,
        "timedOut": timed_out,
        "limitHit": expanded > max_expansions,
        "engine": "native",
    }
