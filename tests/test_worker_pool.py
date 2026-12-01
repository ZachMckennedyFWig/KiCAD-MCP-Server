"""Worker subprocess bootstrap (MCP_ISSUES #68) and the run_parallel worker pool (spec 3.7).

The pool tests start real worker processes (``python/pool_worker.py``) that host the
backend with the real pcbnew on copies of a small board, so they are skipped where a
child Python cannot import pcbnew. The test process itself keeps the stubbed pcbnew.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from utils import worker_pool as wp  # noqa: E402
from utils.process_tree import ProcessGroup, pid_alive  # noqa: E402
from utils.py_subprocess import (  # noqa: E402
    PACKAGE_ROOT,
    bootstrap_code,
    child_sys_path,
    python_command,
    python_env,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("KICAD_USE_REAL_PCBNEW") == "1",
    reason="starts its own real-pcbnew worker processes; runs in the stubbed environment",
)


def _run(cmd: List[str], env=None, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _env_without_pythonpath() -> Dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return env


# --------------------------------------------------------------------------- #68


def test_child_gets_parent_sys_path_without_pythonpath(tmp_path, monkeypatch):
    """KiCad's python.exe ignores PYTHONPATH: a module the parent found on a sys.path entry
    it added at run time must still import in the child (the sexpdata failure of #68)."""
    mod_dir = tmp_path / "extra_site"
    mod_dir.mkdir()
    (mod_dir / "fake_issue68_mod.py").write_text("VALUE = 68\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(mod_dir))
    code = "import fake_issue68_mod, sys; print(fake_issue68_mod.VALUE, sys.argv[1:])"

    plain = _run([sys.executable, "-c", code], env=_env_without_pythonpath())
    assert plain.returncode != 0 and "fake_issue68_mod" in plain.stderr

    boot = _run(python_command(code=code, args=["a", "b"]), env=_env_without_pythonpath())
    assert boot.returncode == 0, boot.stderr
    assert boot.stdout.strip() == "68 ['a', 'b']"


def test_script_runs_as_main_with_its_dir_first(tmp_path, monkeypatch):
    mod_dir = tmp_path / "site"
    mod_dir.mkdir()
    (mod_dir / "helper_mod_68.py").write_text("X = 'from parent path'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(mod_dir))
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    (script_dir / "sibling_68.py").write_text("Y = 'sibling'\n", encoding="utf-8")
    script = script_dir / "tool_68.py"
    script.write_text(
        "import json, sys\n"
        "import helper_mod_68, sibling_68\n"
        "print(json.dumps({'name': __name__, 'argv': sys.argv, 'x': helper_mod_68.X,\n"
        "                  'y': sibling_68.Y, 'first': sys.path[0], 'file': __file__}))\n",
        encoding="utf-8",
    )
    proc = _run(python_command(str(script), ["--flag", "v"]), env=_env_without_pythonpath())
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["name"] == "__main__"
    assert out["argv"] == [str(script), "--flag", "v"]
    assert out["x"] == "from parent path" and out["y"] == "sibling"
    assert os.path.normcase(out["first"]) == os.path.normcase(str(script_dir))


def test_other_interpreter_gets_only_package_root(tmp_path):
    other = str(tmp_path / "python-other.exe")
    paths = child_sys_path(other, extra=[str(tmp_path)])
    assert paths[0] == PACKAGE_ROOT
    assert os.path.normcase(paths[1]) == os.path.normcase(str(tmp_path))
    assert len(paths) == 2
    same = child_sys_path()
    assert same[0] == PACKAGE_ROOT and len(same) > 2


def test_loaded_pcbnew_dir_comes_first(tmp_path, monkeypatch):
    """KiCad path discovery can put another KiCad's site-packages first on sys.path; the
    child must load the pcbnew the server loaded (seen hosting under KiCad's python.exe:
    'DLL load failed while importing _pcbnew')."""
    import types

    good = tmp_path / "kicad10"
    good.mkdir()
    (good / "pcbnew.py").write_text("", encoding="utf-8")
    other = tmp_path / "kicad8"
    other.mkdir()
    monkeypatch.syspath_prepend(str(other))
    fake = types.ModuleType("pcbnew")
    fake.__file__ = str(good / "pcbnew.py")
    monkeypatch.setitem(sys.modules, "pcbnew", fake)
    paths = [os.path.normcase(p) for p in child_sys_path()]
    assert paths.index(os.path.normcase(str(good))) < paths.index(os.path.normcase(str(other)))


def test_bootstrap_and_env_shapes():
    code = bootstrap_code(["C:/a", "C:/b"], "pass\n")
    compile(code, "<bootstrap>", "exec")
    env = python_env({"PYTHONPATH": "X"}, extra={"FOO": "1"})
    assert env["PYTHONPATH"].split(os.pathsep)[:2] == [PACKAGE_ROOT, "X"]
    assert env["FOO"] == "1" and env["PYTHONIOENCODING"] == "utf-8"
    with pytest.raises(ValueError):
        python_command()


def test_autoroute_worker_preflight_check(tmp_path):
    """The SES-import imports are checked by the first worker step (seconds, not hours)."""
    from commands.autoroute_pipeline import WORKER_SCRIPT

    report = tmp_path / "r.json"
    proc = _run(
        python_command(WORKER_SCRIPT, ["check", "--report", str(report)]),
        env=python_env(_env_without_pythonpath()),
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    if not data.get("ok") and "pcbnew" in str(data.get("error")):
        pytest.skip("no pcbnew for a child Python here")
    assert proc.returncode == 0 and data["ok"], data


def test_autoroute_pipeline_reports_environment_error(monkeypatch):
    from commands import autoroute_pipeline as ap

    calls = []

    def fake_worker(ctx, args, timeout=900):
        calls.append(args[0])
        return {"ok": False, "environmentError": True, "error": "ModuleNotFoundError: sexpdata"}

    monkeypatch.setattr(ap, "run_worker", fake_worker)

    class Ctx:
        job_id = "none"

        def progress(self, *a, **k):
            pass

        def log(self, *a):
            pass

        def check_cancelled(self):
            pass

    cfg = {
        "stageDir": "x",
        "stem": "b",
        "staged": "x/b.kicad_pcb",
        "boardPath": "b.kicad_pcb",
        "baselineSource": "disk",
        "options": {},
    }
    out = ap.autoroute_job(Ctx(), cfg)
    assert out["success"] is False
    assert "Freerouting was not started" in out["message"]
    assert "sexpdata" in out["errorDetails"]
    assert calls == ["export"]


def test_helper_launches_go_through_the_bootstrap():
    """No helper child is started as a bare ``sys.executable script`` any more."""
    offenders = []
    for path in (ROOT / "python").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for needle in ("[sys.executable, ", "[_interpreter(), "):
            if needle in text:
                offenders.append(f"{path.relative_to(ROOT)}: {needle}")
    assert not offenders, offenders


# --------------------------------------------------------------------------- pool units


def test_pool_job_validation():
    job = wp.PoolJob.from_dict(
        {"label": "a", "commands": [{"command": "get_board_info"}], "timeout": 5},
        board_path="b.kicad_pcb",
    )
    assert job.timeout == 10.0 and job.commands == [{"command": "get_board_info", "params": {}}]
    for bad in (
        {"program": "x"},
        {"label": "a"},
        {"label": "a", "commands": [{"params": {}}]},
        {"label": "a", "program": 3},
        {"label": "a", "program": "x", "timeout": "soon"},
    ):
        with pytest.raises(ValueError):
            wp.PoolJob.from_dict(bad, board_path="b.kicad_pcb")
    with pytest.raises(ValueError):
        wp.PoolJob.from_dict({"label": "a", "program": "x"})


def test_pool_size_defaults(monkeypatch):
    monkeypatch.delenv(wp.POOL_SIZE_ENV, raising=False)
    monkeypatch.delenv(wp.POOL_THREADS_ENV, raising=False)
    monkeypatch.setattr(wp, "cpu_count", lambda: 16)
    assert wp.default_pool_size() == 4
    assert wp.default_threads_per_worker(4) == 4
    monkeypatch.setattr(wp, "cpu_count", lambda: 2)
    assert wp.default_pool_size() == 1
    monkeypatch.setenv(wp.POOL_SIZE_ENV, "3")
    monkeypatch.setenv(wp.POOL_THREADS_ENV, "5")
    assert wp.default_pool_size() == 3 and wp.default_threads_per_worker(3) == 5


def test_rank_results_orders_by_metrics():
    def res(label, state="succeeded", **m):
        return wp.PoolResult(label=label, state=state, work_dir="", metrics=m)

    rs = [
        res("a", opens=3, drc=0),
        res("b", opens=1, drc=2),
        res("c", opens=1, drc=1),
        res("d", state="failed", opens=0),
        res("e"),
    ]
    assert [r.label for r in wp.rank_results(rs, ["opens", "drc"])] == ["c", "b", "a", "e"]
    assert [r.label for r in wp.rank_results(rs, ["-opens"])][0] == "a"


def test_copy_project_rewrites_kiprjmod(tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    (src / "b.kicad_pcb").write_text("(kicad_pcb)", encoding="utf-8")
    (src / "b.kicad_pro").write_text("{}", encoding="utf-8")
    (src / "b.kicad_mcp.json").write_text("{}", encoding="utf-8")
    (src / "b.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    (src / "fp-lib-table").write_text('(lib (uri "${KIPRJMOD}/lib.pretty"))', encoding="utf-8")
    out = wp.copy_project(str(src / "b.kicad_pcb"), str(tmp_path / "copy"))
    names = sorted(os.listdir(tmp_path / "copy"))
    assert names == [
        "b.kicad_mcp.json",
        "b.kicad_pcb",
        "b.kicad_pro",
        "b.kicad_sch",
        "fp-lib-table",
    ]
    table = (tmp_path / "copy" / "fp-lib-table").read_text(encoding="utf-8")
    assert "${KIPRJMOD}" not in table and str(src).replace("\\", "/") in table
    assert out.endswith("b.kicad_pcb")


def test_nested_pool_refused(monkeypatch):
    monkeypatch.setenv(wp.POOL_CHILD_ENV, "1")
    with pytest.raises(RuntimeError):
        wp.WorkerPool(size=1)


@pytest.mark.slow
def test_another_installs_pcbnew_goes_last(tmp_path, monkeypatch):
    """A process that never loaded pcbnew must not hand its child another KiCad's pcbnew
    first (path discovery put KiCad 8's site-packages at sys.path[0])."""
    from utils import py_subprocess

    foreign = tmp_path / "KiCad" / "8.0" / "site-packages"
    foreign.mkdir(parents=True)
    (foreign / "pcbnew.py").write_bytes(b"raise ImportError('wrong KiCad')")
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(sys, "path", [str(foreign), *sys.path, str(plain)])
    monkeypatch.setattr(py_subprocess, "loaded_module_dir", lambda name: None)
    paths = py_subprocess.child_sys_path()
    assert paths.index(str(foreign)) > paths.index(str(plain))
    # the directory of the pcbnew that is loaded stays first, whatever it is
    monkeypatch.setattr(py_subprocess, "loaded_module_dir", lambda name: str(foreign))
    assert py_subprocess.child_sys_path()[1] == str(foreign)


def test_process_group_kills_grandchildren(tmp_path):
    """The containment the pool relies on: killing the group ends the whole tree."""
    pid_file = tmp_path / "gc.pid"
    code = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],"
        " stdin=subprocess.DEVNULL)\n"
        f"open({str(pid_file)!r}, 'w').write(str(g.pid))\n"
        "time.sleep(120)\n"
    )
    group = ProcessGroup()
    proc = subprocess.Popen(
        python_command(code=code),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,  # an inherited handle is invalid late in a full run (WinError 6)
        **group.popen_kwargs(),
    )
    group.adopt(proc)
    try:
        deadline = time.time() + 30
        while not pid_file.exists() or not pid_file.read_text().strip():
            assert time.time() < deadline, "grandchild never started"
            time.sleep(0.1)
        grandchild = int(pid_file.read_text())
        assert pid_alive(grandchild)
    finally:
        group.kill()
        group.close()
    proc.wait(timeout=15)
    _wait_dead([proc.pid, grandchild])


def _wait_dead(pids, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive = [p for p in pids if pid_alive(p)]
        if not alive:
            return
        time.sleep(0.2)
    raise AssertionError(f"processes still running: {alive}")


# --------------------------------------------------------------------------- real workers

_MAKE_BOARD = """
import sys, pcbnew
path = sys.argv[1]
b = pcbnew.BOARD()
net = pcbnew.NETINFO_ITEM(b, "SIG")
b.Add(net)
for (x1, y1, x2, y2) in [(0, 0, 40, 0), (40, 0, 40, 30), (40, 30, 0, 30), (0, 30, 0, 0)]:
    s = pcbnew.PCB_SHAPE(b)
    s.SetShape(pcbnew.SHAPE_T_SEGMENT)
    s.SetLayer(pcbnew.Edge_Cuts)
    s.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
    s.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y2)))
    b.Add(s)
t = pcbnew.PCB_TRACK(b)
t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(5), pcbnew.FromMM(5)))
t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(5)))
t.SetWidth(pcbnew.FromMM(0.25))
t.SetLayer(pcbnew.F_Cu)
t.SetNet(net)
b.Add(t)
assert pcbnew.SaveBoard(path, b)
"""

# A job program: add one track on the copy, report the track count and a metric.
_PROGRAM = """
y = {y}
kicad.route_trace(start={{"x": 5, "y": y}}, end={{"x": 30, "y": y}}, layer="F.Cu",
                  width=0.3, net="SIG")
n = len(list(board.GetTracks()))
print("tracks", n)
result = {{"tracks": n, "score": {score}}}
"""

# Starts a grandchild, records both pids, then hangs past the job timeout.
_HANG = """
import os, subprocess, sys, time
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                     stdin=subprocess.DEVNULL)
open(os.path.join(os.getcwd(), "pids.txt"), "w").write(f"{{os.getpid()}} {{g.pid}}")
time.sleep(300)
"""


@pytest.fixture(scope="module")
def demo_board(tmp_path_factory):
    folder = tmp_path_factory.mktemp("pool_board")
    board = folder / "demo.kicad_pcb"
    proc = _run(python_command(code=_MAKE_BOARD, args=[str(board)]), env=python_env())
    if proc.returncode != 0 or not board.is_file():
        pytest.skip(f"no pcbnew for a child Python here: {proc.stderr.strip()[-200:]}")
    return board


def _track_count(board_file: str) -> int:
    return Path(board_file).read_text(encoding="utf-8").count("(segment")


@pytest.mark.slow
def test_pool_runs_jobs_in_parallel_and_reports_failures(demo_board, tmp_path):
    events: List[Any] = []
    jobs = [
        wp.PoolJob(label="a", board_path=str(demo_board), program=_PROGRAM.format(y=10, score=2)),
        wp.PoolJob(
            label="b",
            board_path=str(demo_board),
            commands=[{"command": "get_board_info", "params": {}}],
            program=_PROGRAM.format(y=20, score=1),
        ),
        wp.PoolJob(label="crash", board_path=str(demo_board), program="import os\nos._exit(9)"),
        wp.PoolJob(label="hang", board_path=str(demo_board), program=_HANG.format(), timeout=15),
    ]
    t0 = time.time()
    pool = wp.WorkerPool(
        size=4, work_root=str(tmp_path / "pool"), on_event=lambda *e: events.append(e)
    )
    try:
        results = pool.run(jobs)
    finally:
        pool.shutdown(keep_outputs=True)
    elapsed = time.time() - t0
    by = {r.label: r for r in results}
    assert [r.label for r in results] == ["a", "b", "crash", "hang"]

    assert by["a"].state == "succeeded" and by["a"].metrics == {"tracks": 2, "score": 2}
    assert "tracks 2" in by["a"].program["stdout"]
    assert _track_count(by["a"].output_board) == 2  # the copy was saved
    assert _track_count(str(demo_board)) == 1  # the source was not touched
    assert by["b"].success and by["b"].replies[0]["command"] == "get_board_info"
    assert by["b"].replies[0]["reply"]["success"] is True

    assert by["crash"].state == "crashed" and "without a result" in by["crash"].error
    assert by["hang"].state == "timeout" and "timeout" in by["hang"].error

    # all four ran side by side: well under the sum of their run times
    assert elapsed < by["hang"].timings["totalSec"] + 20
    starts = [e for e in events if e[1] == "start"]
    assert len(starts) == 4

    # no orphans: every worker and the hanging job's grandchild are gone
    pids = [p for r in results for p in (r.pid, r.process_pid) if p]
    pid_text = (Path(by["hang"].work_dir) / "pids.txt").read_text()
    worker_pid, grandchild = (int(x) for x in pid_text.split())
    assert worker_pid == by["hang"].pid
    _wait_dead(pids + [grandchild])
    summary = by["hang"].summary()
    assert summary["state"] == "timeout" and "metrics" not in summary


@pytest.mark.slow
def test_pool_cancel_kills_the_worker(demo_board, tmp_path):
    opened = []
    pool = wp.WorkerPool(
        size=2,
        work_root=str(tmp_path / "pool"),
        on_event=lambda label, event, f: opened.append(label) if event == "program" else None,
    )
    try:
        fut = pool.submit(
            {
                "label": "slow",
                "boardPath": str(demo_board),
                "program": "import time\ntime.sleep(300)",
            }
        )
        queued = pool.submit({"label": "never", "boardPath": str(demo_board), "program": "1"})
        deadline = time.time() + 60
        while "slow" not in opened:
            assert time.time() < deadline
            time.sleep(0.1)
        assert fut.running()
        assert fut.cancel()
        res = fut.result(timeout=60)
        assert res.state == "cancelled"
        _wait_dead([res.pid, res.process_pid])
        queued.result(timeout=120)
    finally:
        pool.shutdown()


# --------------------------------------------------------------------------- run_parallel


class _FakeIface:
    """Just enough of KiCADInterface for run_parallel on a board file (stubbed pcbnew)."""

    def __init__(self, board_path: Path):
        self.board = None
        self.path = str(board_path)
        self.command_routes: Dict[str, Any] = {}

    def _current_board_path(self):
        return self.path


def _parallel(iface):
    from commands.parallel_jobs import ParallelCommands

    return ParallelCommands(iface)


def test_run_parallel_validation(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    board = tmp_path / "x.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    pc = _parallel(_FakeIface(board))
    bad = [
        {},
        {"jobs": []},
        {"jobs": ["x"]},
        {"jobs": [{"label": "a", "program": "1"}, {"label": "a", "program": "2"}]},
        {"jobs": [{"label": "a", "program": "1"}], "apply": "zz"},
        {"jobs": [{"label": "a", "program": "1"}], "apply": "best"},
        {
            "jobs": [{"label": "a", "program": "1"}, {"label": "b", "program": "1"}],
            "apply": ["a", "b"],
        },
        {"jobs": [{"label": "a"}]},
        {
            "jobs": [{"label": "a", "program": "1"}],
            "boardPath": str(tmp_path / "missing.kicad_pcb"),
        },
    ]
    for params in bad:
        out = pc.run_parallel(params)
        assert out["success"] is False and out["message"] == "Invalid run_parallel request", params
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", "readonly")
    out = pc.run_parallel({"jobs": [{"label": "a", "program": "1"}]})
    assert out["success"] is False and "readonly" in out["message"]


@pytest.mark.slow
def test_run_parallel_sync_apply_best(demo_board, tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    board = proj / "demo.kicad_pcb"
    board.write_bytes(demo_board.read_bytes())
    iface = _FakeIface(board)
    out = _parallel(iface).run_parallel(
        {
            "jobs": [
                {"label": "low", "program": _PROGRAM.format(y=10, score=5)},
                {"label": "high", "program": _PROGRAM.format(y=20, score=1)},
                {"label": "bad", "program": "raise RuntimeError('nope')"},
            ],
            "workers": 3,
            "rankBy": ["score"],
            "apply": "best",
        }
    )
    assert out["success"] is True, out
    assert out["states"] == {"succeeded": 2, "failed": 1}
    assert out["best"] == "high"
    assert [r["label"] for r in out["results"]] == ["high", "low", "bad"]
    assert out["results"][0]["metrics"] == {"tracks": 2, "score": 1}
    assert "tracks 2" in out["results"][0]["output"]
    assert "nope" in out["results"][2]["error"]
    applied = out["applied"]
    assert applied["success"] and applied["label"] == "high" and applied["mode"] == "replace"
    assert out["_boardFileWritten"] == {"mode": "disk", "path": str(board)}
    assert _track_count(str(board)) == 2
    snap = proj / "snapshots" / applied["snapshot"] / "demo.kicad_pcb"
    assert snap.is_file() and _track_count(str(snap)) == 1
    assert "workDir" not in out
    assert all("outputBoard" not in r for r in out["results"])  # deleted on return


@pytest.mark.slow
def test_run_parallel_async_job_apply_by_label(demo_board, tmp_path, monkeypatch):
    from commands.job_commands import JobCommands
    from utils.jobs import JOBS

    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    board = tmp_path / "demo.kicad_pcb"
    board.write_bytes(demo_board.read_bytes())
    iface = _FakeIface(board)
    started = _parallel(iface).run_parallel(
        {
            "jobs": [
                {"label": "one", "program": _PROGRAM.format(y=10, score=1)},
                {"label": "two", "commands": [{"command": "get_board_info"}]},
            ],
            "async": True,
            "keepOutputs": True,
        }
    )
    assert started["success"] and started["async"] and started["jobId"].startswith("run_parallel-")
    job = JOBS.wait(started["jobId"], timeout=180)
    assert job is not None and job.state == "succeeded", job.snapshot()
    status = JobCommands().job_status({"jobId": started["jobId"]})
    assert status["result"]["states"] == {"succeeded": 2}
    assert "2/2 jobs done" in status["message"]
    work_dir = status["result"]["workDir"]
    assert os.path.isdir(work_dir)

    missing = JobCommands().job_apply({"jobId": started["jobId"]})
    assert missing["success"] is False and "label" in missing["message"]
    applied = JobCommands().job_apply({"jobId": started["jobId"], "label": "one"})
    assert applied["success"] and applied["_boardFileWritten"]["mode"] == "disk"
    assert _track_count(str(board)) == 2
    assert os.path.isdir(work_dir)  # keepOutputs
    import shutil

    shutil.rmtree(work_dir, ignore_errors=True)


@pytest.mark.slow
def test_run_parallel_async_refuses_when_board_changed(demo_board, tmp_path, monkeypatch):
    from commands.job_commands import JobCommands
    from utils.jobs import JOBS

    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    board = tmp_path / "demo.kicad_pcb"
    board.write_bytes(demo_board.read_bytes())
    started = _parallel(_FakeIface(board)).run_parallel(
        {"jobs": [{"label": "one", "program": _PROGRAM.format(y=10, score=1)}], "async": True}
    )
    JOBS.wait(started["jobId"], timeout=180)
    board.write_bytes(board.read_bytes() + b"\n")
    refused = JobCommands().job_apply({"jobId": started["jobId"], "label": "one"})
    assert refused["success"] is False and "changed on disk" in refused["message"]
    forced = JobCommands().job_apply(
        {"jobId": started["jobId"], "label": "one", "importAnyway": True}
    )
    assert forced["success"] is True
