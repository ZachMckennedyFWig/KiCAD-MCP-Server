"""import_lcsc_footprint: rate-limit waiting, batches, canvas re-centring, marker.

MCP_ISSUES #39 (a loop of 20 parts failed 19 times with "retry in 44 s"),
#42 (C122837: pads ~(914, -685) mm from the origin) and Part 3 #9a (the
footprint carries a marker so fab_package knows it is in JLC orientation).
No network: fetch is a fixture-backed fake and the limiter's clock is faked.
"""

from __future__ import annotations

import copy
import json
import math
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import easyeda_import as ee  # noqa: E402

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).parent / "fixtures" / "easyeda" / "C9999001.json"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover - a test reaching here is a bug
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    yield
    ee.reset_rate_limit()


@pytest.fixture
def clock(monkeypatch):
    """Fake limiter clock: sleep advances it instead of blocking."""
    state = {"t": 10_000.0, "slept": []}

    def now():
        return state["t"]

    def sleep(s):
        state["slept"].append(s)
        state["t"] += s

    monkeypatch.setattr(ee, "_now", now)
    monkeypatch.setattr(ee, "_sleep", sleep)
    return state


def _payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _data_str(payload=None):
    return (payload or _payload())["result"]["packageDetail"]["dataStr"]


def _network_fetch(clock, payload=None):
    """A fetch that goes through the rate limiter like a real network request."""
    calls = []

    def fetch(lcsc, refresh=False):
        ee._throttle()
        calls.append(lcsc)
        clock["t"] += 1.0  # each request takes a second
        return ee.validate_payload(copy.deepcopy(payload or _payload()), lcsc), "network"

    fetch.calls = calls
    return fetch


def _project(tmp_path: Path) -> Path:
    pro = tmp_path / "proj" / "proj.kicad_pro"
    pro.parent.mkdir(parents=True)
    pro.write_text("{}", encoding="utf-8")
    return pro


def test_batch_paces_requests_instead_of_failing(tmp_path, clock):
    pro = _project(tmp_path)
    fetch = _network_fetch(clock)
    numbers = [f"C{9999001 + i}" for i in range(8)]
    res = ee.import_lcsc_footprint(
        {"lcsc": numbers, "projectPath": str(pro), "overwrite": True}, fetch=fetch
    )
    assert res["success"], res
    assert res["imported"] == 8 and res["failed"] == 0
    assert [r["lcsc"] for r in res["results"]] == numbers
    assert all(r["success"] and r["footprint"] == "LCSC:TEST-PKG_SYNTH" for r in res["results"])
    # Six requests go at once, the 7th waits for the window to roll over.
    assert len(clock["slept"]) == 1 and clock["slept"][0] == pytest.approx(ee.WINDOW_S - 6.0)
    assert fetch.calls == numbers


def test_max_wait_seconds_bounds_the_wait_and_reports_per_part(tmp_path, clock):
    pro = _project(tmp_path)
    fetch = _network_fetch(clock)
    numbers = [f"C{9999001 + i}" for i in range(8)]
    res = ee.import_lcsc_footprint(
        {"lcsc": numbers, "projectPath": str(pro), "overwrite": True, "maxWaitSeconds": 5},
        fetch=fetch,
    )
    assert res["success"] and res["imported"] == 6 and res["failed"] == 2
    failed = [r for r in res["results"] if not r["success"]]
    assert [r["lcsc"] for r in failed] == numbers[6:]
    assert all("Rate limit" in r["message"] and "retry in" in r["message"] for r in failed)
    assert clock["slept"] == []
    # The bound is per call: the next call uses the default again.
    assert ee._max_wait.get() == ee.DEFAULT_MAX_WAIT_S


def test_single_part_waits_for_a_free_slot(tmp_path, clock):
    pro = _project(tmp_path)
    for _ in range(ee.BURST):
        ee._recent.append(clock["t"])
    clock["t"] += 30.0
    res = ee.import_lcsc_footprint(
        {"lcsc": "C9999001", "projectPath": str(pro)}, fetch=_network_fetch(clock)
    )
    assert res["success"], res
    assert clock["slept"] == [pytest.approx(30.0)]


def test_batch_argument_errors(tmp_path):
    pro = _project(tmp_path)
    assert not ee.import_lcsc_footprint({"lcsc": [], "projectPath": str(pro)})["success"]
    r = ee.import_lcsc_footprint({"lcsc": ["C1"], "name": "x", "projectPath": str(pro)})
    assert not r["success"] and "single part" in r["message"]
    r = ee.import_lcsc_footprint({"lcsc": "C1", "maxWaitSeconds": "soon"})
    assert not r["success"] and "maxWaitSeconds" in r["message"]


def test_footprint_carries_the_easyeda_marker(tmp_path):
    from utils.board_footprints import iter_footprints

    pro = _project(tmp_path)
    res = ee.import_lcsc_footprint(
        {"lcsc": "C9999001", "projectPath": str(pro)},
        fetch=lambda lcsc, refresh=False: (ee.validate_payload(_payload(), lcsc), "fixture"),
    )
    text = Path(res["path"]).read_text(encoding="utf-8")
    (fp,) = iter_footprints(text)
    assert fp["properties"][ee.MARKER_PROPERTY] == "C9999001"
    assert ee.easyeda_origin(fp) == "import_lcsc_footprint marker"
    assert res["origin"] == {"origin": "easyeda"}  # the fixture's origin is inside the pads


def _pad(conv, number):
    return next(p for p in conv.pads if p["number"] == number)


def test_origin_far_from_the_pads_is_recentred_with_graphics_and_model():
    reference, info, warnings = ee.convert(_data_str())
    assert info == {"origin": "easyeda"} and warnings == []

    payload = _payload()
    _data_str(payload)["head"].update(x=400, y=300)  # ~(914, 686) mm from the pads
    conv, info, warnings = ee.convert(_data_str(payload))
    assert info["origin"] == "padCentre" and warnings
    box = ee.pad_bbox(conv.pads)
    assert (box[0] + box[2]) / 2 == pytest.approx(0, abs=1e-3)
    assert (box[1] + box[3]) / 2 == pytest.approx(0, abs=1e-3)
    assert max(math.hypot(p["x"], p["y"]) for p in conv.pads) < ee.SANE_RADIUS_MM
    # Everything moved by the same shift: pad-to-pad, pad-to-hole and pad-to-model
    # distances are unchanged (model offsets are y-up, pads y-down).
    p1, r1 = _pad(conv, "3"), _pad(reference, "3")
    dx, dy = p1["x"] - r1["x"], p1["y"] - r1["y"]
    assert math.hypot(*info["shiftMm"]) > 900  # the whole canvas offset was removed
    for p, r in zip(conv.pads, reference.pads):
        assert (p["x"] - r["x"], p["y"] - r["y"]) == (pytest.approx(dx), pytest.approx(dy))
    assert conv.holes[0][0] - reference.holes[0][0] == pytest.approx(dx)
    assert conv.model["offset"][0] - reference.model["offset"][0] == pytest.approx(dx)
    assert conv.model["offset"][1] - reference.model["offset"][1] == pytest.approx(-dy)
    assert len(conv.graphics) == len(reference.graphics)


def test_model_far_from_the_pads_is_reset_to_the_origin():
    payload = _payload()
    shapes = _data_str(payload)["shape"]
    shapes[-1] = shapes[-1].replace('"c_origin": "4002,3001"', '"c_origin": "400,300"')
    conv, info, warnings = ee.convert(_data_str(payload))
    assert info.get("modelOffsetReset") is True
    assert conv.model["offset"][:2] == (0.0, 0.0)
    assert any("3D model" in w for w in warnings)


def test_import_reports_the_recentring(tmp_path):
    pro = _project(tmp_path)
    payload = _payload()
    _data_str(payload)["head"].update(x=0, y=0)
    res = ee.import_lcsc_footprint(
        {"lcsc": "C122837", "projectPath": str(pro)},
        fetch=lambda lcsc, refresh=False: (ee.validate_payload(payload, lcsc), "fixture"),
    )
    assert res["success"], res
    assert res["origin"]["origin"] == "padCentre"
    assert any("re-centred" in w for w in res["warnings"])
    text = Path(res["path"]).read_text(encoding="utf-8")
    xs = [float(m) for m in re.findall(r'\(pad "[^"]*" \w+ \w+ \(at (-?[\d.]+)', text)]
    assert xs and max(abs(x) for x in xs) < 20
