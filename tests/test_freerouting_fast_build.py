"""The fast Freerouting build: install/update, command line, best-of-N threads, graceful stop,
violation list, region routing helpers."""

import json
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest

from commands import autoroute_pipeline as ap
from commands import freerouting as fr
from utils import freerouting_install as fi
from utils import jobs
from utils import mcp_project_settings as mps


def make_jar(path: Path, version: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "META-INF/MANIFEST.MF",
            f"Manifest-Version: 1.0\nImplementation-Version: {version}\n"
            "Main-Class: app.freerouting.Freerouting\n",
        )
    return path


def test_jar_version_and_build_kinds(tmp_path):
    jar = make_jar(tmp_path / "fr.jar", "2.6.1-fast.1")
    assert fi.jar_version(jar) == "2.6.1-fast.1"
    assert fi.is_fast_build("2.6.1-fast.1") and not fi.is_fast_build("2.6.0")
    assert fi.supports_long_options("2.6.0") and not fi.supports_long_options("2.5.0")
    assert fi.jar_version(tmp_path / "missing.jar") is None


@pytest.fixture
def install_env(tmp_path, monkeypatch):
    src = make_jar(tmp_path / "download.jar", "2.6.1-fast.1")
    monkeypatch.setenv("KICAD_MCP_FREEROUTING_URL", src.as_uri())
    monkeypatch.setenv("KICAD_MCP_FREEROUTING_AUTO_UPDATE", "1")
    monkeypatch.delenv("FREEROUTING_JAR", raising=False)
    monkeypatch.setattr(fi, "manifest", lambda: {"version": "2.6.1-fast.1", "url": "unused"})
    return tmp_path


def test_ensure_installed_installs_then_is_up_to_date(install_env):
    jar = install_env / "home" / "freerouting.jar"
    first = fi.ensure_installed(jar)
    assert first["action"] == "installed" and fi.jar_version(jar) == "2.6.1-fast.1"
    assert fi.ensure_installed(jar)["action"] == "none"


def test_ensure_installed_updates_and_keeps_a_backup(install_env):
    jar = make_jar(install_env / "freerouting.jar", "2.5.0")
    out = fi.ensure_installed(jar)
    assert out["action"] == "updated" and out["previousVersion"] == "2.5.0"
    assert fi.jar_version(install_env / "freerouting-2.5.0.jar") == "2.5.0"
    assert fi.jar_version(jar) == "2.6.1-fast.1"


def test_opt_outs(install_env, monkeypatch):
    jar = make_jar(install_env / "freerouting.jar", "2.5.0")
    monkeypatch.setenv("KICAD_MCP_FREEROUTING_AUTO_UPDATE", "0")
    assert fi.ensure_installed(jar)["action"] == "skipped"
    assert fi.ensure_installed(jar, force=True)["action"] == "updated"
    monkeypatch.setenv("FREEROUTING_JAR", str(jar))
    assert fi.ensure_installed()["action"] == "skipped"  # user-managed


def test_checksum_mismatch_keeps_the_old_jar(install_env, monkeypatch):
    jar = make_jar(install_env / "freerouting.jar", "2.5.0")
    monkeypatch.delenv("KICAD_MCP_FREEROUTING_URL")
    src = make_jar(install_env / "other.jar", "2.6.1-fast.1")
    monkeypatch.setattr(
        fi,
        "manifest",
        lambda: {"version": "2.6.1-fast.1", "url": src.as_uri(), "sha256": "0" * 64},
    )
    out = fi.ensure_installed(jar)
    assert "checksum" in out["error"] and fi.jar_version(jar) == "2.5.0"


def test_jvm_options(tmp_path, monkeypatch):
    jar = make_jar(tmp_path / "fr.jar", "2.6.1-fast.1")
    monkeypatch.setattr(fi, "AOT_DIR", tmp_path / "aot")
    assert fi.jvm_options(21, jar) == ["-XX:+UseParallelGC"]
    first = fi.jvm_options(25, jar)
    assert "-XX:+UseCompactObjectHeaders" in first
    assert any(o.startswith("-XX:AOTCacheOutput=") for o in first)
    # a second run while the first trains: no cache option at all
    assert not any("AOTCache" in o for o in fi.jvm_options(25, jar))
    cache = fi.aot_cache_path(25, jar)
    cache.write_bytes(b"x")
    assert f"-XX:AOTCache={cache}" in fi.jvm_options(25, jar)


def test_command_for_the_fast_build(tmp_path, monkeypatch):
    jar = make_jar(tmp_path / "fr.jar", "2.6.1-fast.1")
    monkeypatch.setattr(fr, "_find_java", lambda required=21: "java")
    monkeypatch.setattr(fr, "optimizer_thread_count", lambda: 7)
    cmd = fr._build_freerouting_cmd(
        str(jar),
        "b.dsn",
        "b.ses",
        30,
        False,
        single_thread=True,
        stop_file="STOP",
        result_json="r.json",
    )
    assert "--router.autorouter.max_passes=30" in cmd and "-mp" not in cmd
    assert "--router.max_threads=7" in cmd  # single_thread ignored: deterministic optimizer
    assert "-Dfreerouting.stop_file=STOP" in cmd[: cmd.index("-jar")]
    assert "--router.result_json=r.json" in cmd
    assert "--usage_and_diagnostic_data.disable_analytics=true" in cmd
    old = make_jar(tmp_path / "old.jar", "2.5.0")
    legacy = fr._build_freerouting_cmd(str(old), "b.dsn", "b.ses", 30, False, stop_file="STOP")
    assert legacy[legacy.index("-mp") + 1] == "30"
    assert not any("stop_file" in a for a in legacy)


def test_attempts_are_never_collapsed_and_get_their_thread_share(tmp_path, monkeypatch):
    """MCP_ISSUES #71: N attempts are N real runs, each with cores / N threads."""
    assert not hasattr(fr, "collapse_pass_only_attempts")
    fast = make_jar(tmp_path / "fast.jar", "2.6.1-fast.1")
    monkeypatch.setattr(fr, "_find_java", lambda required=21: "java")
    cmd = fr._build_freerouting_cmd(str(fast), "b.dsn", "b.ses", 30, False, threads=4)
    assert "--router.max_threads=4" in cmd and "--router.optimizer.max_threads=4" in cmd
    own = fr._build_freerouting_cmd(
        str(fast), "b.dsn", "b.ses", 30, False, threads=4, router_args=["--router.max_threads=2"]
    )
    assert "--router.max_threads=4" not in own and "--router.max_threads=2" in own


def test_violation_summary_flips_y(tmp_path):
    rj = tmp_path / "r.json"
    rj.write_text(
        json.dumps(
            {
                "clearance_violation_list": [
                    {
                        "category": "FIXED_ROUTE",
                        "layer": "F.Cu",
                        "x_mm": 78.0,
                        "y_mm": -8.8,
                        "expected_clearance_mm": 0.15,
                        "actual_clearance_mm": 0.0,
                        "first": "Via [GND] (fixed)",
                        "second": "ObstacleArea U601",
                    }
                ],
                "board_statistics": {"clearance_violations": {"total_count": 1}},
            }
        )
    )
    out = fr.freerouting_violation_summary(str(rj))
    assert out["total"] == 1 and out["listedByCategory"] == {"FIXED_ROUTE": 1}
    assert out["mostSevere"][0]["y"] == 8.8
    assert fr.freerouting_violation_summary(str(tmp_path / "none.json")) is None


def test_extra_router_args(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    assert fr.extra_router_args({}, str(pcb)) == []
    mps.update(str(pcb), "neckDown", {"PWR": {"width": 0.2}, "SATA": {"width": 0.15}})
    args = fr.extra_router_args({"stopWhenUnroutedStallsFor": 4}, str(pcb))
    assert "--router.autorouter.stagnation_pass_limit=4" in args
    assert "--router.neck_width_um=150" in args
    own = fr.extra_router_args({"routerSettings": {"neck_width_um": 100}}, str(pcb))
    assert not any("neck_width" in a for a in own)


DSN_WIRING = """(pcb test
  (structure (boundary (rect pcb 0 0 100000 -100000)))
  (wiring
    (wire (path F.Cu 250  10000 -10000  20000 -10000)(net A)(type route))
    (wire (path F.Cu 250  10000 -10000  90000 -10000)(net B)(type route))
    (via "Via[0-1]_600:300_um"  95000 -95000 (net C)(type route))
  )
)
"""


def test_lock_wiring_outside_region():
    region = [(0.0, 0.0), (50.0, 0.0), (50.0, 50.0), (0.0, 50.0)]
    out, n = ap.lock_wiring_outside(DSN_WIRING, region)
    assert n == 2  # the long wire and the via leave the region
    assert "(net A)(type route)" in out and "(net B)(type fix)" in out


def test_region_outside_strips_cover_the_rest_of_the_board():
    strips = ap.region_outside_strips(
        [(10.0, 10.0), (20.0, 10.0), (20.0, 20.0), (10.0, 20.0)], (0.0, 0.0, 100.0, 100.0)
    )
    assert len(strips) == 4
    for x, y in [(5.0, 15.0), (50.0, 50.0), (15.0, 5.0), (15.0, 50.0)]:
        assert any(ap.point_in_polygon(x, y, s) for s in strips)
    assert not any(ap.point_in_polygon(15.0, 15.0, s) for s in strips)


def test_run_process_stops_gracefully_on_cancel(tmp_path):
    """A process with a stop file gets to finish its output when the job is cancelled."""
    stop = tmp_path / "STOP"
    out = tmp_path / "out.txt"
    child = (
        "import os, sys, time\n"
        f"stop, out = {str(stop)!r}, {str(out)!r}\n"
        "print('started', flush=True)\n"
        "while not os.path.exists(stop):\n"
        "    time.sleep(0.1)\n"
        "open(out, 'w').write('best so far')\n"
    )
    result = {}

    def body(ctx):
        result.update(
            jobs.run_process(ctx, [sys.executable, "-c", child], stop_file=str(stop), stop_grace=20)
        )
        return {"success": True}

    job = jobs.JOBS.start("graceful-test", body)
    deadline = time.time() + 20
    while time.time() < deadline and not any("started" in line for line in list(job.log)):
        time.sleep(0.1)
    jobs.JOBS.cancel(job.id)
    jobs.JOBS.wait(job.id, timeout=30)
    assert result["reason"] == "cancelled"
    assert result["stoppedGracefully"] is True
    assert out.read_text() == "best so far"
