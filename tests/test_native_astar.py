"""The optional compiled A* (``native/kicad_astar``, loaded by ``utils.native_astar``) gives
the same results as the pure-Python ``grid_search_py``, and the Python fallback works when
the extension is absent, stale, disabled or rejects a grid.

The equivalence tests skip when the extension is not built (``npm run build:native``).
"""

import random
import sys
import time
from array import array
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

np = pytest.importorskip("numpy")

from commands import astar_router as ar  # noqa: E402
from utils import native_astar  # noqa: E402

pytestmark = pytest.mark.unit


def _native():
    mod = native_astar._load()
    if mod is None:
        pytest.skip(f"kicad_astar not built ({native_astar._load_error}): npm run build:native")
    return mod


def _grid(rng, nl, nx, ny, density, pen_mode, h_mode, n_starts=2, n_goals=2):
    """A random layered grid with the blocked outer ring the search expects."""
    n_cells = nx * ny
    border = np.zeros((nx, ny), dtype=bool)
    border[0, :] = border[-1, :] = border[:, 0] = border[:, -1] = True
    trk = np.array([[rng.random() < density for _ in range(n_cells)] for _ in range(nl)])
    trk = trk.reshape(nl, nx, ny)
    # some solid walls so paths detour
    for _ in range(rng.randint(0, 4)):
        k = rng.randrange(nl)
        i = rng.randrange(1, nx - 1)
        j0, j1 = sorted((rng.randrange(1, ny - 1), rng.randrange(1, ny - 1)))
        trk[k, i, j0:j1] = True
    via = np.array([rng.random() < density for _ in range(n_cells)]).reshape(nx, ny)
    inner = [(i, j) for i in range(1, nx - 1) for j in range(1, ny - 1)]
    starts = []
    for _ in range(n_starts):
        i, j = rng.choice(inner)
        k = rng.randrange(nl)
        trk[k, i, j] = False
        starts.append((k * n_cells + i * ny + j, rng.choice([0.0, 0.0, rng.random() * 3])))
    goals = set()
    for _ in range(n_goals):
        i, j = rng.choice(inner)
        k = rng.randrange(nl)
        trk[k, i, j] = False
        goals.add(k * n_cells + i * ny + j)
    for k in range(nl):
        trk[k] |= border
    via |= border
    h = None
    if h_mode:
        gi, gj = divmod(next(iter(goals)) % n_cells, ny) if goals else (nx // 2, ny // 2)
        ii, jj = np.meshgrid(np.arange(nx), np.arange(ny), indexing="ij")
        adx, ady = np.abs(ii - gi), np.abs(jj - gj)
        hmap = np.maximum(adx, ady) + (np.sqrt(2.0) - 1.0) * np.minimum(adx, ady)
        h = hmap.ravel() * rng.choice([1.0, 0.8, 1.3])
        if h_mode == "list":
            h = h.tolist()
    pen = None
    if pen_mode:
        pen = np.array(
            [rng.choice([0.0, 0.0, 0.0, 0.5, 3.0, rng.random() * 20]) for _ in range(nl * n_cells)]
        )
        if pen_mode == "list":
            pen = pen.tolist()
    lcost = [rng.choice([1.0, 1.0, 1.5, 2.0]) for _ in range(nl)]
    return {
        "blocked": trk.reshape(-1).tobytes(),
        "vblocked": via.ravel().tobytes(),
        "border": border.ravel().tobytes(),
        "h": h,
        "pen": pen,
        "starts": starts,
        "goals": goals,
        "nl": nl,
        "nx": nx,
        "ny": ny,
        "lcost": lcost,
        "via_cost": rng.choice([0.0, 5.0, 20.0, 40.0]),
    }


def _py(g, weight=1.25, max_exp=ar.MAX_EXPANSIONS, deadline=None):
    h = g["h"].tolist() if isinstance(g["h"], np.ndarray) else g["h"]
    pen = g["pen"].tolist() if isinstance(g["pen"], np.ndarray) else g["pen"]
    return ar.grid_search_py(
        g["blocked"], g["vblocked"], g["border"], h, pen, g["starts"], g["goals"], g["nl"],
        g["nx"], g["ny"], g["lcost"], g["via_cost"], weight, max_exp, deadline,
    )  # fmt: skip


def _nat(mod, g, weight=1.25, max_exp=ar.MAX_EXPANSIONS, deadline=None):
    return native_astar.grid_search(
        mod, g["blocked"], g["vblocked"], g["border"], g["h"], g["pen"], g["starts"], g["goals"],
        g["nl"], g["nx"], g["ny"], g["lcost"], g["via_cost"], weight, max_exp, deadline,
        ar._TURN_TAB, ar.DIRS,
    )  # fmt: skip


def _path(found):
    if found["goal"] is None:
        return None
    came = found["came"]
    seq = [found["goal"]]
    while seq[-1] in came:
        seq.append(came[seq[-1]])
    return seq[::-1]


def _assert_same(a, b, ctx=""):
    """Bit-for-bit: goal, path, parents, closed set, every best cost and the flags."""
    assert a["goal"] == b["goal"], ctx
    assert a["expanded"] == b["expanded"], ctx
    for key in ("touchedEdge", "timedOut", "limitHit"):
        assert a[key] == b[key], (key, ctx)
    assert _path(a) == _path(b), ctx
    assert bytes(a["closed"]) == bytes(b["closed"]), ctx
    assert array("d", a["best"]).tobytes() == array("d", b["best"]).tobytes(), ctx
    ca = a["came"] if isinstance(a["came"], dict) else a["came"].to_dict()
    cb = b["came"] if isinstance(b["came"], dict) else b["came"].to_dict()
    assert ca == cb, ctx


def _random_case(seed):
    rng = random.Random(seed)
    nl = rng.choice([1, 2, 2, 3, 4])
    small = seed % 10 == 0
    nx, ny = (rng.randint(3, 8), rng.randint(3, 8)) if small else (rng.randint(10, 60),) * 2
    g = _grid(
        rng,
        nl,
        nx,
        ny,
        density=rng.choice([0.0, 0.1, 0.2, 0.3]),
        pen_mode=rng.choice([None, "array", "list"]),
        h_mode=rng.choice([None, "array", "list"]),
        n_starts=rng.randint(1, 4),
        n_goals=rng.choice([0, 1, 1, 1, 3, 20]),
    )
    weight = rng.choice([1.0, 1.25, 2.0])
    max_exp = rng.choice([ar.MAX_EXPANSIONS] * 5 + [50, 1])
    return g, weight, max_exp


@pytest.mark.parametrize("seed", range(80))
def test_native_matches_python_on_random_grids(seed):
    mod = _native()
    g, weight, max_exp = _random_case(seed)
    _assert_same(_py(g, weight, max_exp), _nat(mod, g, weight, max_exp), f"seed {seed}")


@pytest.mark.parametrize("seed", range(4))
def test_native_matches_python_on_larger_open_grids(seed):
    """Wide open grids: many equal-f ties (the (f, -g, state) order decides the path)."""
    mod = _native()
    rng = random.Random(1000 + seed)
    g = _grid(rng, 2, 120, 90, density=0.02, pen_mode=None, h_mode="array", n_goals=1)
    _assert_same(_py(g), _nat(mod, g), f"seed {seed}")
    g = _grid(rng, 2, 120, 90, density=0.05, pen_mode="array", h_mode="array", n_goals=1)
    _assert_same(_py(g, 1.0), _nat(mod, g, 1.0), f"seed {seed} pen")


def test_native_deadline_and_flood():
    mod = _native()
    rng = random.Random(7)
    g = _grid(rng, 2, 60, 60, density=0.1, pen_mode=None, h_mode=None, n_goals=0)
    _assert_same(_py(g, 1.0, 10**9), _nat(mod, g, 1.0, 10**9), "flood")
    past = time.time() - 1.0
    big = _grid(rng, 2, 100, 100, density=0.0, pen_mode=None, h_mode=None, n_goals=0)
    a, b = _py(big, 1.0, 10**9, past), _nat(mod, big, 1.0, 10**9, past)
    assert a["timedOut"] and b["timedOut"] and a["expanded"] == b["expanded"] == 4096


@pytest.mark.parametrize("seed", range(12))
def test_octile_map_matches_numpy(seed, monkeypatch):
    _native()
    rng = random.Random(seed)
    nx, ny = rng.randint(1, 80), rng.randint(1, 80)
    # cells off the grid too, and no cell at all (all inf)
    cells = [(rng.randint(-5, nx + 5), rng.randint(-5, ny + 5)) for _ in range(6 * seed)]
    monkeypatch.setenv(native_astar.ENV_VAR, "1")
    nat = ar.octile_map(nx, ny, cells)
    monkeypatch.setenv(native_astar.ENV_VAR, "0")
    py = ar.octile_map(nx, ny, cells)
    assert nat.shape == py.shape and nat.dtype == py.dtype
    assert nat.tobytes() == py.tobytes()


def test_dispatch_uses_native_and_env_disables(monkeypatch):
    _native()
    rng = random.Random(3)
    g = _grid(rng, 2, 30, 30, density=0.2, pen_mode="array", h_mode="array")
    args = (
        g["blocked"], g["vblocked"], g["border"], g["h"], g["pen"], g["starts"], g["goals"],
        g["nl"], g["nx"], g["ny"], g["lcost"], g["via_cost"],
    )  # fmt: skip
    monkeypatch.delenv(native_astar.ENV_VAR, raising=False)
    nat = ar.grid_search(*args)
    assert nat["engine"] == "native" and native_astar.engine() == "native"
    monkeypatch.setenv(native_astar.ENV_VAR, "0")
    py = ar.grid_search(*args)
    assert py["engine"] == "python" and native_astar.engine() == "python"
    assert isinstance(py["came"], dict)
    _assert_same(nat, py)
    assert native_astar.status()["disabled"] is True


def _reset(monkeypatch, module_obj):
    monkeypatch.setattr(native_astar, "_module", native_astar._UNSET)
    monkeypatch.setattr(native_astar, "_load_error", None)
    monkeypatch.setitem(sys.modules, "kicad_astar", module_obj)
    monkeypatch.delenv(native_astar.ENV_VAR, raising=False)


def _small():
    g = _grid(random.Random(11), 2, 20, 20, density=0.15, pen_mode="array", h_mode="array")
    return (
        g["blocked"], g["vblocked"], g["border"], g["h"], g["pen"], g["starts"], g["goals"],
        g["nl"], g["nx"], g["ny"], g["lcost"], g["via_cost"],
    )  # fmt: skip


def test_fallback_when_extension_is_absent(monkeypatch):
    _reset(monkeypatch, None)  # sys.modules[name] = None makes the import fail
    args = _small()
    found = ar.grid_search(*args)
    assert found["engine"] == "python" and native_astar.engine() == "python"
    st = native_astar.status()
    assert st["available"] is False and "not built" in st["reason"]
    ref = ar.grid_search_py(*args[:3], args[3].tolist(), args[4].tolist(), *args[5:])
    _assert_same(found, ref)


def test_stale_extension_is_not_used(monkeypatch):
    class Stale:
        API_VERSION = native_astar.API_VERSION + 1

        @staticmethod
        def grid_search(*a):  # pragma: no cover - must not be called
            raise AssertionError("stale extension called")

    _reset(monkeypatch, Stale)
    assert ar.grid_search(*_small())["engine"] == "python"
    assert "stale build" in native_astar.status()["reason"]


def test_rejected_grid_falls_back_to_python(monkeypatch):
    class Picky:
        API_VERSION = native_astar.API_VERSION

        @staticmethod
        def grid_search(*a):
            raise ValueError("the grid's outer ring must be border and blocked")

    _reset(monkeypatch, Picky)
    found = ar.grid_search(*_small())
    assert found["engine"] == "python" and found["goal"] is not None


def test_native_rejects_an_unblocked_ring():
    mod = _native()
    g = _grid(random.Random(5), 1, 10, 10, density=0.0, pen_mode=None, h_mode=None)
    blocked = bytearray(g["blocked"])
    blocked[0] = 0
    g["blocked"] = bytes(blocked)
    with pytest.raises(ValueError):
        _nat(mod, g)


def test_parent_map_behaves_like_the_came_dict():
    pm = native_astar.ParentMap(array("i", [-1, 0, 1, -1]))
    assert 1 in pm and 2 in pm and 0 not in pm and 3 not in pm and -1 not in pm and 9 not in pm
    assert pm[2] == 1 and pm.get(0) is None and pm.get(1) == 0
    assert np.int64(2) in pm and pm[np.int64(2)] == 1
    assert pm.to_dict() == {1: 0, 2: 1} and len(pm) == 2
    with pytest.raises(KeyError):
        pm[3]
