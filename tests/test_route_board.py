"""route_board (MCP_UPGRADE_SPEC 3.6): the finish chain and the job, with stubbed stage tools.

The chain (``run_chain``) runs against a fake backend whose "board" is a dict of metrics that
the stubbed stage tools change; checkpoints copy it and reverts restore it. The job
(``route_board_job``) runs its candidates in threads instead of pool processes.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from commands import route_board as rb  # noqa: E402

ALL_TOOLS = {
    "repair_slivers",
    "route_connection",
    "route_nets",
    "plan_escapes",
    "complete_opens",
    "resolve_boxed_pins",
    "widen_tracks",
    "fix_via_in_pad",
    "power_finish",
}


def _state(opens=3, drc=1, uw=40.0, vip=10, vias=100, nets=None) -> Dict[str, Any]:
    return {
        "opens": opens,
        "drc": drc,
        "uw": uw,
        "vip": vip,
        "vias": vias,
        "nets": dict(nets if nets is not None else {"A": 2, "B": 1}),
    }


class FakeEnv(rb.ChainEnv):
    def __init__(self, cfg, state, tools=ALL_TOOLS, handlers=None, cable=()):
        super().__init__(cfg)
        self.state = copy.deepcopy(state)
        self.tools = set(tools)
        self.handlers: Dict[str, Callable] = dict(DEFAULT_HANDLERS)
        self.handlers.update(handlers or {})
        self.cable = set(cable)
        self.calls: List[tuple] = []
        self.cps: Dict[str, Dict[str, Any]] = {}
        self.reverts: List[str] = []
        self.measures = 0

    def has(self, tool):
        return tool in self.tools

    def call(self, tool, params):
        self.calls.append((tool, dict(params)))
        return self.handlers[tool](self, params)

    def checkpoint(self, label):
        key = f"cp{len(self.cps)}"
        self.cps[key] = copy.deepcopy(self.state)
        return key

    def revert(self, key):
        self.state = copy.deepcopy(self.cps[key])
        self.reverts.append(key)

    def measure(self):
        self.measures += 1
        s = self.state
        nets = {n: c for n, c in s["nets"].items() if c}
        return {
            "realOpens": s["opens"],
            "unconnected": s["opens"],
            "crossesBoards": 0,
            "drcErrors": {"clearance": s["drc"]} if s["drc"] else {},
            "drcErrorCount": s["drc"],
            "underWidthMm": s["uw"],
            "viaInPad": s["vip"],
            "vias": s["vias"],
            "trackMm": 1000.0,
            "openNets": nets,
            "seconds": 0.0,
        }

    def fingerprint(self):
        return json.dumps(self.state, sort_keys=True)

    def save_board(self, path):
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(json.dumps(self.state))
        return True

    def cross_board_nets(self):
        return set(self.cable)

    def final_audit(self, hot_nets):
        return {"hotLoops": {"SW": {"mm": 4.8, "vias": 0}}, "hot": hot_nets}


def _ok(**extra):
    return {"success": True, **extra}


def _close_net(env, params):
    """route_connection: close one connection of the net; alreadyConnected when none left."""
    net = params["net"]
    if not env.state["nets"].get(net):
        return _ok(alreadyConnected=True, message=f"{net} has no missing connection")
    env.state["nets"][net] -= 1
    env.state["opens"] -= 1
    return _ok(message=f"Routed {net}")


def _slivers(env, params):
    if env.state["drc"]:
        env.state["drc"] -= 1
    return _ok(kept=True)


def _widen(env, params):
    env.state["uw"] = round(env.state["uw"] / 2, 1)
    return _ok(kept=True)


def _vip(env, params):
    env.state["vip"] = max(0, env.state["vip"] - 5)
    return _ok(kept=True)


def _noop(env, params):
    return _ok()


DEFAULT_HANDLERS: Dict[str, Callable] = {
    "repair_slivers": _slivers,
    "route_connection": _close_net,
    "route_nets": _noop,
    "plan_escapes": _noop,
    "complete_opens": _noop,
    "resolve_boxed_pins": _noop,
    "widen_tracks": _widen,
    "fix_via_in_pad": _vip,
    "power_finish": lambda env, p: env.state.update(vias=env.state["vias"] + 2)
    or _ok(
        kept=True,
        current={"before": {"paths": 4, "flagged": 2}, "after": {"paths": 4, "flagged": 1}},
        flags=[{"net": "+5V", "from": "U1.1", "to": "U2.3", "status": "flagged", "hint": "x"}],
    ),
}


def _cfg(tmp_path: Path, **over) -> Dict[str, Any]:
    cdir = tmp_path / "cand"
    cdir.mkdir(exist_ok=True)
    cfg = {
        "label": "cand1",
        "run": "t_run",
        "finish": list(rb.DEFAULT_FINISH),
        "stages": {},
        "signalLayers": None,
        "keepStates": True,
        "statesDir": str(tmp_path / "states"),
        "bestBoard": str(cdir / "best.kicad_pcb"),
        "stageLog": str(cdir / "stages.jsonl"),
        "statusFile": str(cdir / "status.json"),
        "stopFile": str(cdir / "STOP"),
        "chainFile": str(cdir / "chain.json"),
    }
    cfg.update(over)
    return cfg


def _log(cfg) -> List[Dict[str, Any]]:
    with open(cfg["stageLog"], encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------- the chain


def test_stages_run_in_order_with_one_log_line_each(tmp_path):
    cfg = _cfg(tmp_path)
    env = FakeEnv(cfg, _state())
    out = rb.run_chain(env, cfg)
    lines = _log(cfg)
    assert [r["stage"] for r in lines] == ["start"] + rb.DEFAULT_FINISH
    for r in lines:
        assert r["run"] == "t_run" and r["candidate"] == "cand1"
        if r["stage"] != "start":
            assert {"before", "kept", "seconds"} <= set(r), r
    by = {(r["stage"], r["index"]): r for r in lines if r["stage"] != "start"}
    # first slivers: DRC 1 -> 0, kept (quality); the second has no DRC errors left
    assert by[("slivers", 1)]["kept"] is True
    assert by[("slivers", 1)]["after"]["drcErrorCount"] == 0
    assert by[("slivers", 7)]["skipped"] == "no DRC errors"
    # targeted closed every open: completion, kept; later completion stages skip
    assert by[("targeted", 2)]["kept"] is True and by[("targeted", 2)]["after"]["realOpens"] == 0
    assert by[("completeOpens", 4)]["skipped"] == "no real opens"
    assert "covered by completeOpens" in by[("corridors", 5)]["skipped"]
    assert by[("widen", 8)]["kept"] and by[("viaInPad", 9)]["kept"]
    assert by[("powerFinish", 10)]["kept"] is True
    # tool order (first call of each tool)
    order = []
    for tool, _ in env.calls:
        if tool not in order:
            order.append(tool)
    assert order == [
        "repair_slivers",
        "plan_escapes",
        "route_connection",
        "widen_tracks",
        "fix_via_in_pad",
        "power_finish",
    ]
    # escapes first, against bare pins only, committed
    assert env.calls[1] == ("plan_escapes", {"onlyBare": True, "fixedAll": True, "commit": True})
    # final audit + current flags from powerFinish
    final = out["final"]
    assert final["realOpens"] == 0 and final["drcErrorCount"] == 0 and final["viaInPad"] == 5
    assert (
        final["currentFlags"]["flagged"] == 1 and final["currentFlags"]["flags"][0]["net"] == "+5V"
    )
    assert final["hotLoops"]["SW"]["vias"] == 0
    assert out["kept"] == ["slivers", "targeted", "widen", "viaInPad", "powerFinish"]
    # states: start + every kept stage; best board = the last kept state
    states = sorted(os.listdir(cfg["statesDir"]))
    assert states == [
        "00_start.kicad_pcb",
        "01_slivers.kicad_pcb",
        "02_targeted.kicad_pcb",
        "08_widen.kicad_pcb",
        "09_viaInPad.kicad_pcb",
        "10_powerFinish.kicad_pcb",
    ]
    assert json.loads(Path(cfg["bestBoard"]).read_text()) == env.state
    assert json.loads(Path(cfg["chainFile"]).read_text())["final"]["realOpens"] == 0
    # measured once between stages: start + one per stage that changed the board
    changed = [r for r in lines if r["stage"] != "start" and not r.get("skipped")]
    assert env.measures == 1 + sum(1 for r in changed if not r.get("unchanged"))


def test_keep_rule_reverts_a_worse_stage_and_keeps_going(tmp_path):
    def bad_widen(env, p):
        env.state["uw"] = 1.0
        env.state["drc"] += 2  # widening caused clearance errors
        return _ok()

    def opens_up(env, p):
        env.state["opens"] += 1
        return _ok()

    cfg = _cfg(tmp_path, finish=["completeOpens", "widen", "viaInPad"], keepStates=False)
    env = FakeEnv(cfg, _state(), handlers={"widen_tracks": bad_widen, "complete_opens": opens_up})
    out = rb.run_chain(env, cfg)
    rows = {r["stage"]: r for r in _log(cfg)}
    assert rows["completeOpens"]["kept"] is False and rows["completeOpens"]["reverted"] is True
    assert "not fewer" in rows["completeOpens"]["reason"]
    assert rows["widen"]["kept"] is False and "DRC errors rose" in rows["widen"]["reason"]
    assert rows["viaInPad"]["kept"] is True
    # the reverted stages left nothing behind; the kept one did
    assert env.state["drc"] == 1 and env.state["uw"] == 40.0 and env.state["opens"] == 3
    assert env.state["vip"] == 5
    assert out["kept"] == ["viaInPad"]
    assert not os.path.exists(cfg["statesDir"])  # keepStates false


def test_quality_stage_without_gain_on_its_metric_is_reverted(tmp_path):
    def widen_nothing_better(env, p):
        env.state["vias"] += 1  # changed the board, under-width the same
        return _ok()

    cfg = _cfg(tmp_path, finish=["widen"])
    env = FakeEnv(cfg, _state(), handlers={"widen_tracks": widen_nothing_better})
    rb.run_chain(env, cfg)
    row = _log(cfg)[-1]
    assert row["kept"] is False and "nothing improved" in row["reason"]
    assert env.state["vias"] == 100


def test_missing_tools_are_skipped_with_a_note(tmp_path):
    tools = ALL_TOOLS - {"plan_escapes", "complete_opens", "resolve_boxed_pins"}
    cfg = _cfg(tmp_path, finish=["targeted", "completeOpens", "corridors", "boxedPins"])
    env = FakeEnv(cfg, _state(), tools=tools, handlers={"route_connection": _noop_fail})
    rb.run_chain(env, cfg)
    rows = {r["stage"]: r for r in _log(cfg)}
    assert rows["targeted"]["info"]["planEscapes"] == "skipped: plan_escapes is not in this build"
    assert rows["completeOpens"]["skipped"] == "complete_opens is not in this build"
    assert rows["corridors"]["skipped"] == "complete_opens is not in this build"
    assert rows["boxedPins"]["skipped"] == "resolve_boxed_pins is not in this build"
    assert not any(t in ("complete_opens", "resolve_boxed_pins") for t, _ in env.calls)


def _noop_fail(env, params):
    return {"success": False, "message": "No route found"}


def test_stage_that_raises_is_reverted_and_the_chain_continues(tmp_path):
    def boom(env, p):
        env.state["opens"] = 0  # half-done edit, then a crash
        raise RuntimeError("SWIG went away")

    cfg = _cfg(tmp_path, finish=["completeOpens", "widen"])
    env = FakeEnv(cfg, _state(), handlers={"complete_opens": boom})
    out = rb.run_chain(env, cfg)
    rows = {r["stage"]: r for r in _log(cfg)}
    assert rows["completeOpens"]["kept"] is False
    assert "RuntimeError: SWIG went away" in rows["completeOpens"]["reason"]
    assert rows["completeOpens"]["reverted"] is True and env.state["opens"] == 3
    assert rows["widen"]["kept"] is True
    assert out["kept"] == ["widen"]


def test_failed_tool_reply_counts_as_an_error(tmp_path):
    cfg = _cfg(tmp_path, finish=["boxedPins"], templateSource="T:/old.kicad_pcb")
    env = FakeEnv(
        cfg,
        _state(),
        handlers={"resolve_boxed_pins": lambda e, p: {"success": False, "message": "no template"}},
    )
    rb.run_chain(env, cfg)
    row = _log(cfg)[-1]
    assert row["kept"] is False and "resolve_boxed_pins failed: no template" in row["reason"]
    log = str(Path(cfg["stageLog"]).with_name("resolve_boxed_pins.jsonl"))
    assert len(env.calls) == 1 and env.calls[0][0] == "resolve_boxed_pins"
    sent = env.calls[0][1]
    assert sent["logFile"] == log and sent["sourceBoard"] == "T:/old.kicad_pcb"
    # MCP_ISSUES #95: window logs next to the stage log, the candidate's stop file
    assert sent["windowLogDir"] == str(Path(log).with_name("windows"))
    assert "stopFile" in sent and "parallel" not in sent


def test_window_tools_run_synchronously_with_the_run_layers(tmp_path, monkeypatch):
    def opens_down(env, p):
        env.state["opens"] -= 1
        return _ok(kept=1, windows=[])

    cfg = _cfg(
        tmp_path,
        finish=["completeOpens"],
        signalLayers=["F.Cu", "B.Cu"],
        stages={"completeOpens": {"budget": 600}},
    )
    env = FakeEnv(cfg, _state(), handlers={"complete_opens": opens_down})
    rb.run_chain(env, cfg)
    assert len(env.calls) == 1 and env.calls[0][0] == "complete_opens"
    sent = env.calls[0][1]
    expected = {
        "rounds": 2,
        "corridor": True,
        "parallel": False,  # a pool worker cannot start a nested pool
        "signalLayers": ["F.Cu", "B.Cu"],
        "logFile": str(Path(cfg["stageLog"]).with_name("complete_opens.jsonl")),
        "budget": 600,
    }
    assert {k: sent[k] for k in expected} == expected
    # MCP_ISSUES #95 / #93 window options (state saves only with keepStates)
    extra = set(sent) - set(expected)
    assert {"windowLogDir", "stopFile"} <= extra
    assert extra <= {"windowLogDir", "stopFile", "stateDir", "statePrefix", "skipWindowsFile"}
    assert ("stateDir" in extra) == bool(cfg.get("keepStates"))
    # an option this build's tool does not declare is dropped (user overrides are kept)
    monkeypatch.setattr(rb, "_schema_params", lambda tool: {"rounds", "corridor", "budget"})
    env2 = FakeEnv(cfg, _state(), handlers={"complete_opens": opens_down})
    rb.run_chain(env2, cfg)
    assert env2.calls[0][1] == {"rounds": 2, "corridor": True, "budget": 600}


def test_a_stage_that_changes_nothing_is_not_measured(tmp_path):
    cfg = _cfg(tmp_path, finish=["completeOpens"])
    env = FakeEnv(cfg, _state())
    rb.run_chain(env, cfg)
    row = _log(cfg)[-1]
    assert row["unchanged"] is True and row["kept"] is False
    assert env.measures == 1 and env.reverts == []


def test_targeted_leaves_cable_nets_to_the_cable_stage(tmp_path):
    seen: Dict[str, List[str]] = {"rn": []}

    def route_nets(env, p):
        seen["rn"] = list(p["nets"])
        return _ok()

    def conn(env, p):
        if p["net"] == "STUCK":
            return {"success": False, "message": "No route found"}
        return _close_net(env, p)

    nets = {"A": 1, "CAB": 1, "STUCK": 1}
    cfg = _cfg(
        tmp_path,
        finish=["targeted", "cableNets"],
        stages={"targeted": {"routeConnection": {"maxSeconds": 5}}},
        signalLayers=["F.Cu", "B.Cu"],
    )
    env = FakeEnv(
        cfg,
        _state(opens=3, nets=nets),
        handlers={"route_connection": conn, "route_nets": route_nets},
        cable={"CAB"},
    )
    rb.run_chain(env, cfg)
    targeted = [p for t, p in env.calls if t == "route_connection" and p["maxSeconds"] == 5]
    assert {p["net"] for p in targeted} == {"A", "STUCK"}
    assert targeted[0]["keepIf"] == "fewerUnconnected" and targeted[0]["gridStep"] == 0.05
    assert targeted[0]["layersAllowed"] == ["F.Cu", "B.Cu"]
    assert seen["rn"] == ["STUCK"]
    cable = [p for t, p in env.calls if t == "route_connection" and p["maxSeconds"] == 60]
    assert {p["net"] for p in cable} == {"CAB"}
    rows = {r["stage"]: r for r in _log(cfg)}
    assert rows["targeted"]["kept"] and rows["targeted"]["info"]["netsLeft"] == ["STUCK"]
    assert rows["targeted"]["info"]["cableNetsLeftOut"] == 1
    assert rows["targeted"]["info"]["failures"] == {"STUCK": "No route found"}
    assert rows["cableNets"]["kept"] and rows["cableNets"]["after"]["realOpens"] == 1


def test_cable_stage_skipped_on_a_single_board(tmp_path):
    cfg = _cfg(tmp_path, finish=["cableNets"])
    rb.run_chain(FakeEnv(cfg, _state()), cfg)
    assert _log(cfg)[-1]["skipped"] == "no cable nets (one board outline)"


def test_stop_file_stops_between_stages(tmp_path):
    cfg = _cfg(tmp_path, finish=["slivers", "widen", "viaInPad"])

    def widen_then_cancel(env, p):
        Path(cfg["stopFile"]).write_text("cancel")
        return _widen(env, p)

    env = FakeEnv(cfg, _state(), handlers={"widen_tracks": widen_then_cancel})
    out = rb.run_chain(env, cfg)
    assert out["stopped"] == "cancelled"
    assert [r["stage"] for r in _log(cfg)] == ["start", "slivers", "widen"]
    assert out["kept"] == ["slivers", "widen"]  # the stage in flight finished and was judged
    assert json.loads(Path(cfg["bestBoard"]).read_text())["uw"] == 20.0


def test_finish_budget_stops_before_the_next_stage(tmp_path):
    cfg = _cfg(tmp_path, finish=["slivers", "widen"], deadline=time.time() - 1)
    out = rb.run_chain(FakeEnv(cfg, _state()), cfg)
    assert out["stopped"] == "finishBudget" and out["kept"] == []


def test_unmeasurable_start_board_stops_with_an_error(tmp_path):
    cfg = _cfg(tmp_path)
    env = FakeEnv(cfg, _state())
    env.measure = lambda: {"realOpens": None, "error": "kicad-cli missing"}  # type: ignore
    out = rb.run_chain(env, cfg)
    assert "kicad-cli missing" in out["error"] and env.calls == []


def test_power_finish_gets_the_paths_file(tmp_path):
    cfg = _cfg(tmp_path, finish=["powerFinish"], powerPaths="D:/p/power_paths.yaml")
    env = FakeEnv(cfg, _state())
    rb.run_chain(env, cfg)
    assert env.calls == [("power_finish", {"pathsFile": "D:/p/power_paths.yaml"})]


# --------------------------------------------------------------------------- config / plan


def test_parse_config_defaults_and_validation(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    cfg = rb.parse_config({}, str(board))
    assert cfg["finish"] == rb.DEFAULT_FINISH and cfg["finishTopK"] == 2
    assert cfg["attempts"] == 4 and cfg["budgetGlobal"] == 7200 and cfg["signalLayers"] is None
    assert cfg["logFile"] == str(tmp_path / "b.route_board.jsonl")
    assert cfg["keepStates"] is True
    assert cfg["workDir"].startswith(str(tmp_path / "route_board" / "b_"))
    moved = rb.parse_config({"finish": ["powerFinish", "widen"]}, str(board))
    assert moved["finish"] == ["widen", "powerFinish"] and "spec A9" in moved["warnings"][0]
    with pytest.raises(ValueError, match="unknown finish stages"):
        rb.parse_config({"finish": ["polish"]}, str(board))
    with pytest.raises(ValueError, match="stages: unknown stage"):
        rb.parse_config({"stages": {"nope": {}}}, str(board))
    with pytest.raises(ValueError, match="powerPaths file not found"):
        rb.parse_config({"powerPaths": "power_paths.yaml"}, str(board))
    (tmp_path / "power_paths.yaml").write_text("paths: []")
    pp = rb.parse_config({"powerPaths": "power_paths.yaml"}, str(board))
    assert pp["powerPaths"] == str(tmp_path / "power_paths.yaml")
    clamp = rb.parse_config({"attempts": 2, "finishTopK": 3}, str(board))
    assert clamp["finishTopK"] == 2 and "finishTopK 3 > attempts 2" in clamp["warnings"][0]
    skip = rb.parse_config({"skipGlobal": True, "finishTopK": 2}, str(board))
    assert skip["finishTopK"] == 1
    layers = rb.parse_config({"signalLayers": ["F.Cu", "B.Cu"]}, str(board))
    assert layers["signalLayers"] == ["F.Cu", "B.Cu"]


def test_stage_plan_reports_availability(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    cfg = rb.parse_config({}, str(board))

    def has(tool, param=None):
        return tool not in ("plan_escapes", "resolve_boxed_pins")

    plan = {r["stage"]: r for r in rb.stage_plan(cfg, has)}
    assert plan["targeted"]["escapes"] == "skipped: plan_escapes not in build"
    assert plan["boxedPins"]["skip"] == "resolve_boxed_pins is not in this build"
    assert "covered by completeOpens" in plan["corridors"]["skip"]
    assert plan["powerFinish"]["paths"] == "inferred per board"
    assert plan["widen"]["kind"] == "quality" and plan["targeted"]["kind"] == "completion"


def test_global_params_for_autoroute(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    cfg = rb.parse_config(
        {
            "budgetGlobal": 60,
            "attempts": 3,
            "signalLayers": ["F.Cu", "B.Cu"],
            "stages": {"global": {"routerSettings": {"x": 1}, "async": False}},
        },
        str(board),
    )
    p = rb.RouteBoardCommands._global_params(cfg)
    assert p == {
        "async": True,
        "attempts": 3,
        "timeout": 60.0,
        "importMode": "always",
        "keepAttemptBoards": 3,
        "signalLayers": ["F.Cu", "B.Cu"],
        "routerSettings": {"x": 1},
    }


def test_attempt_boards_keep_the_best_k(tmp_path):
    from commands.autoroute_pipeline import attempt_boards

    def cand(n, opens, drc=0):
        f = tmp_path / f"a{n}.kicad_pcb"
        f.write_text("x")
        return {
            "entry": {"attempt": n, "grade": {"realOpens": opens, "drcErrors": drc}},
            "graded": {"routed": str(f)},
        }

    c1, c2, c3 = cand(1, 9), cand(2, 3), cand(3, 3, drc=2)
    best_final = tmp_path / "best_post.kicad_pcb"
    best_final.write_text("y")
    rows = attempt_boards([c1, c2, c3], c2, str(best_final), 2)
    assert [(r["attempt"], r["rank"]) for r in rows] == [(2, 1), (3, 2)]
    assert rows[0]["board"] == str(best_final)  # the winner's post-processed board
    assert rows[1]["board"].endswith("a3.kicad_pcb")
    assert attempt_boards([c1, c2, c3], c2, str(best_final), 0) == []


# --------------------------------------------------------------------------- the job


class FakeCtx:
    def __init__(self):
        self.event = threading.Event()
        self.lines: List[str] = []
        self.progresses: List[tuple] = []
        self.resumed = 0

    @property
    def cancelled(self):
        return self.event.is_set()

    def check_cancelled(self):
        pass

    def log(self, line):
        self.lines.append(line)

    def progress(self, fraction=None, message=None):
        self.progresses.append((fraction, message))

    def resume_after_cancel(self):
        self.resumed += 1
        self.event.clear()


class ThreadRunner:
    """The pool runner's interface, with run_chain in threads on FakeEnvs."""

    def __init__(self, states: Dict[str, Dict[str, Any]], handlers=None):
        self.states = states
        self.handlers = handlers or {}
        self.threads: Dict[str, threading.Thread] = {}
        self.out: Dict[str, Any] = {}
        self.killed = False

    def __call__(self, cfg, ctx):
        return self

    def start(self, cands):
        for cand in cands:
            env = FakeEnv(cand["chainCfg"], self.states[cand["label"]], handlers=self.handlers)

            def go(env=env, cand=cand):
                self.out[cand["label"]] = rb.run_chain(env, cand["chainCfg"])

            t = threading.Thread(target=go, daemon=True)
            self.threads[cand["label"]] = t
            t.start()

    def done(self):
        return all(not t.is_alive() for t in self.threads.values())

    def kill(self):
        self.killed = True

    def results(self):
        return {label: {"state": "succeeded"} for label in self.threads}

    def close(self):
        for t in self.threads.values():
            t.join(5)


def _job_cfg(tmp_path: Path, **params) -> Dict[str, Any]:
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    board = proj / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    (proj / "b.kicad_pro").write_text("{}")
    cfg = rb.parse_config(params, str(board))
    cfg["source"] = str(board)
    cfg["pollSec"] = 0.05
    return cfg


def test_job_skip_global_finishes_the_current_routing(tmp_path):
    cfg = _job_cfg(tmp_path, skipGlobal=True, finish=["slivers", "targeted", "widen"])
    ctx = FakeCtx()
    out = rb.route_board_job(ctx, cfg, ThreadRunner({"current": _state()}))
    assert out["success"] is True and out["best"] == "current"
    assert out["final"]["realOpens"] == 0 and out["final"]["drcErrorCount"] == 0
    assert "real opens 3 -> 0" in out["message"] and "job_apply" in out["message"]
    stages = {r["stage"]: r for r in out["stages"]}
    assert stages["targeted"]["opens"] == [3, 0] and stages["targeted"]["kept"] is True
    assert stages["widen"]["underWidthMm"] == [40.0, 20.0]
    assert os.path.isfile(out["bestBoard"])
    assert out["states"] == os.path.join(cfg["workDir"], "states")
    # the combined log: global (skipped), the candidate's stage lines, the result
    with open(cfg["logFile"], encoding="utf-8") as fh:
        lines = [json.loads(x) for x in fh]
    assert [x["stage"] for x in lines] == [
        "global",
        "start",
        "slivers",
        "targeted",
        "widen",
        "result",
    ]
    assert lines[-1]["best"] == "current"
    assert any("[current] widen: kept" in line for line in ctx.lines)


def test_job_finishes_top_k_global_attempts_and_keeps_the_better(tmp_path, monkeypatch):
    cfg = _job_cfg(tmp_path, finishTopK=2, attempts=3, finish=["targeted", "widen"])
    cfg["globalJobId"] = "autoroute-x"
    boards = []
    for n in (1, 2, 3):
        f = tmp_path / f"attempt{n}.kicad_pcb"
        f.write_text(f"(kicad_pcb attempt{n})")
        boards.append(str(f))
    result = {
        "success": True,
        "attempts": [{"attempt": 1}, {"attempt": 2, "best": True}, {"attempt": 3}],
        "attemptBoards": [
            {"attempt": 2, "rank": 1, "board": boards[1], "grade": {"realOpens": 2}},
            {"attempt": 3, "rank": 2, "board": boards[2], "grade": {"realOpens": 3}},
            {"attempt": 1, "rank": 3, "board": boards[0], "grade": {"realOpens": 5}},
        ],
        "kicad": {"before": {"realOpens": 40}, "after": {"realOpens": 2, "drcErrors": 0}},
    }
    monkeypatch.setattr(
        rb, "_wait_global", lambda ctx, cfg: {"state": "succeeded", "result": result}
    )
    # cand1 (the best global route) gets stuck on one net; cand2 closes
    states = {
        "cand1": _state(opens=2, nets={"A": 1, "STUCK": 1}),
        "cand2": _state(opens=3, nets={"A": 3}),
    }

    def conn(env, p):
        if p["net"] == "STUCK":
            return {"success": False, "message": "No route found"}
        return _close_net(env, p)

    out = rb.route_board_job(FakeCtx(), cfg, ThreadRunner(states, {"route_connection": conn}))
    assert out["success"] is True
    assert [c["label"] for c in out["candidates"]] == ["cand1", "cand2"]
    assert [c["attempt"] for c in out["candidates"]] == [2, 3]  # top-2 by global rank
    assert out["best"] == "cand2" and out["final"]["realOpens"] == 0
    assert out["candidates"][0]["final"]["realOpens"] == 1
    # each candidate finished its own copy of its own attempt
    for label, src in (("cand1", boards[1]), ("cand2", boards[2])):
        copy_ = Path(cfg["workDir"]) / "candidates" / label / "b.kicad_pcb"
        assert copy_.read_text() == Path(src).read_text()
        assert (Path(cfg["workDir"]) / "candidates" / label / "b.kicad_pro").is_file()
    assert out["global"]["attempts"] == result["attempts"]


def test_job_cancel_stops_between_stages_and_keeps_the_best_so_far(tmp_path):
    cfg = _job_cfg(tmp_path, skipGlobal=True, finish=["slivers", "widen", "viaInPad"])
    ctx = FakeCtx()
    gate = threading.Event()

    def slow_widen(env, p):
        ctx.event.set()  # job_cancel arrives while widen runs
        gate.wait(5)
        return _widen(env, p)

    runner = ThreadRunner({"current": _state()}, {"widen_tracks": slow_widen})
    timer = threading.Timer(0.5, gate.set)
    timer.start()
    out = rb.route_board_job(ctx, cfg, runner)
    timer.cancel()
    assert out["success"] is True and out["stoppedEarly"] == "cancelled"
    assert ctx.resumed == 1 and not ctx.cancelled  # job_apply can apply the best so far
    ran = [r["stage"] for r in out["stages"]]
    assert ran == ["slivers", "widen"]
    assert os.path.isfile(Path(cfg["workDir"]) / "candidates" / "current" / "STOP")
    assert json.loads(Path(out["bestBoard"]).read_text())["uw"] == 20.0
    assert not runner.killed


def test_job_cancel_kills_a_candidate_that_does_not_stop(tmp_path):
    cfg = _job_cfg(tmp_path, skipGlobal=True, finish=["widen"])
    cfg["cancelGrace"] = 0.2
    ctx = FakeCtx()
    release = threading.Event()

    def stuck(env, p):
        ctx.event.set()
        release.wait(10)
        return _widen(env, p)

    class KillRunner(ThreadRunner):
        def kill(self):
            self.killed = True
            release.set()  # "killing" the process ends the stage

    runner = KillRunner({"current": _state()}, {"widen_tracks": stuck})
    out = rb.route_board_job(ctx, cfg, runner)
    assert runner.killed and out["stoppedEarly"] == "cancelled"


def test_job_cancelled_during_global_keeps_the_best_route(tmp_path, monkeypatch):
    cfg = _job_cfg(tmp_path, finish=["widen"])
    cfg["globalJobId"] = "autoroute-x"
    f = tmp_path / "best.kicad_pcb"
    f.write_text("(kicad_pcb best)")
    res = {"success": True, "routedCopy": str(f), "attempts": [{"attempt": 1, "best": True}]}
    monkeypatch.setattr(
        rb,
        "_wait_global",
        lambda ctx, cfg: {"state": "succeeded", "result": res, "cancelled": True},
    )
    ctx = FakeCtx()
    ctx.event.set()

    class NeverRunner(ThreadRunner):
        def start(self, cands):  # pragma: no cover - must not be reached
            raise AssertionError("finishing must not start after a cancel")

    out = rb.route_board_job(ctx, cfg, NeverRunner({}))
    assert out["success"] is True and out["stoppedEarly"] == "cancelled"
    assert Path(out["bestBoard"]).read_text() == "(kicad_pcb best)"


def test_job_fails_cleanly_when_global_routing_fails(tmp_path, monkeypatch):
    cfg = _job_cfg(tmp_path)
    cfg["globalJobId"] = "autoroute-x"
    monkeypatch.setattr(
        rb,
        "_wait_global",
        lambda ctx, cfg: {
            "state": "failed",
            "result": {"success": False, "message": "No suitable Java runtime"},
        },
    )
    out = rb.route_board_job(FakeCtx(), cfg, ThreadRunner({}))
    assert out["success"] is False and "No suitable Java runtime" in out["message"]


# --------------------------------------------------------------------------- the command


class _Iface:
    def __init__(self, board_path: Path):
        self.board = object()
        self.path = str(board_path)
        self.command_routes: Dict[str, Any] = {}

    def _current_board_path(self):
        return self.path


def test_command_dry_run_and_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", "write")
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    cmd = rb.RouteBoardCommands(_Iface(board))
    bad = cmd.route_board({"finish": ["nope"]})
    assert bad["success"] is False and "unknown finish stages" in bad["errorDetails"]
    out = cmd.route_board({"dryRun": True, "budgetGlobal": 60})
    assert out["success"] and out["dryRun"] is True
    assert [r["stage"] for r in out["plan"]] == rb.DEFAULT_FINISH
    assert out["global"]["autoroute"]["timeout"] == 60.0
    assert not os.path.exists(out["workDir"])  # nothing written
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", "readonly")
    ro = cmd.route_board({"dryRun": True})
    assert ro["success"] is False and "readonly" in ro["message"]


def test_apply_refuses_a_changed_board_and_writes_the_best(tmp_path, monkeypatch):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb original)")
    final = tmp_path / "final.kicad_pcb"
    final.write_text("(kicad_pcb finished)")
    from commands.autoroute_pipeline import file_sha256

    iface = _Iface(board)
    iface.board = None
    cmd = rb.RouteBoardCommands(iface)
    cfg = {"boardPath": str(board), "diskHash": file_sha256(str(board)), "baselineHash": "x"}

    class Job:
        result = {"success": True, "bestBoard": str(final), "best": "cand1", "final": {"vias": 1}}

    apply_fn = cmd._apply_fn(cfg)
    board.write_text("(kicad_pcb edited meanwhile)")
    refused = apply_fn(Job, {})
    assert refused["success"] is False and "changed on disk" in refused["message"]
    done = apply_fn(Job, {"importAnyway": True})
    assert done["success"] is True and done["best"] == "cand1"
    assert board.read_text() == "(kicad_pcb finished)"
    assert done["_boardFileWritten"]["mode"] == "disk"


def test_autoroute_refuses_a_bad_keep_attempt_boards(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from commands import autoroute_pipeline as ap
    from commands.freerouting import FreeroutingCommands

    assert ap.wants_orchestration({"keepAttemptBoards": 2}) is True
    board_file = tmp_path / "b.kicad_pcb"
    board_file.write_text("(kicad_pcb)", encoding="utf-8")
    jar = tmp_path / "fr.jar"
    jar.write_bytes(b"")
    board = MagicMock()
    board.GetFileName.return_value = str(board_file)
    cmds = FreeroutingCommands(board)
    monkeypatch.setattr(cmds, "_board_net_names", lambda: ["GND", "A"])
    for bad in (-1, "two"):
        out = cmds._autoroute_orchestrated(
            {"freeroutingJar": str(jar), "keepAttemptBoards": bad}, str(board_file)
        )
        assert out["success"] is False and "keepAttemptBoards" in out["errorDetails"]


def test_kept_board_survives_a_failed_save(tmp_path):
    """The kept board is replaced atomically: a save that dies leaves the previous one."""
    cfg = _cfg(tmp_path, finish=["widen"], keepStates=False)

    class Env(FakeEnv):
        def save_board(self, path):
            if self.calls:  # after the stage ran
                Path(path).write_text("trunc")
                return False
            return super().save_board(path)

    rb.run_chain(Env(cfg, _state()), cfg)
    assert json.loads(Path(cfg["bestBoard"]).read_text())["uw"] == 40.0


def test_candidates_see_the_projects_power_paths_and_schematic(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    assert rb.parse_config({}, str(board))["powerPaths"] is None
    (tmp_path / "power_paths.yml").write_text("paths: []")
    assert rb.parse_config({}, str(board))["powerPaths"] == str(tmp_path / "power_paths.yml")
    (tmp_path / "sch").mkdir()
    (tmp_path / "b.kicad_sch").write_text(
        '(kicad_sch (sheet (property "Sheetfile" "sch/a.kicad_sch")) '
        '(sheet (property "Sheetfile" "../outside.kicad_sch")))'
    )
    (tmp_path / "sch" / "a.kicad_sch").write_text('(property "Sheetfile" "deep.kicad_sch")')
    (tmp_path / "sch" / "deep.kicad_sch").write_text("(kicad_sch)")
    (tmp_path / "unrelated.kicad_sch").write_text("(kicad_sch)")
    dst = tmp_path / "copy"
    assert rb.copy_schematic_tree(str(tmp_path), "b", str(dst)) == 3
    assert (dst / "sch" / "deep.kicad_sch").is_file()
    assert not (dst / "unrelated.kicad_sch").exists()
    assert rb.copy_schematic_tree(str(tmp_path), "none", str(dst)) == 0


# ------------------------------------------- MCP_ISSUES #80 / #95: duplicates, window states

_BOARD_TMPL = '(kicad_pcb\n\t(segment\n\t\t(start 0 0)\n\t\t(end {x} 0)\n\t\t(uuid "{u}")\n\t)\n)\n'


def test_copper_hash_ignores_uuids_and_order(tmp_path):
    a = tmp_path / "a.kicad_pcb"
    b = tmp_path / "b.kicad_pcb"
    c = tmp_path / "c.kicad_pcb"
    a.write_text(_BOARD_TMPL.format(x=1, u="u1"))
    b.write_text(_BOARD_TMPL.format(x=1, u="u2"))
    c.write_text(_BOARD_TMPL.format(x=2, u="u1"))
    assert rb.copper_hash(str(a)) == rb.copper_hash(str(b))
    assert rb.copper_hash(str(a)) != rb.copper_hash(str(c))
    assert rb.copper_hash(str(tmp_path / "missing.kicad_pcb")) is None


def test_finish_top_k_drops_duplicate_attempts(tmp_path):
    files = []
    for n, x in enumerate((1, 1, 2, 3), 1):
        f = tmp_path / f"att{n}.kicad_pcb"
        f.write_text(_BOARD_TMPL.format(x=x, u=f"u{n}"))
        files.append(str(f))
    grades = [
        {"realOpens": 3, "drcErrors": 1},
        {"realOpens": 3, "drcErrors": 2},  # same copper as attempt 1
        {"realOpens": 3, "drcErrors": 1},  # same metrics as attempt 1
        {"realOpens": 4, "drcErrors": 0},
    ]
    result = {
        "attemptBoards": [
            {"attempt": n + 1, "rank": n + 1, "board": files[n], "grade": grades[n]}
            for n in range(4)
        ]
    }
    notes: List[str] = []
    out = rb._global_boards({"finishTopK": 2}, result, notes)
    assert [r["attempt"] for r in out] == [1, 4]
    assert [r["label"] for r in out] == ["cand1", "cand2"]
    assert "same copper as attempt 1" in notes[0] and "same metrics as attempt 1" in notes[0]
    notes = []
    out = rb._global_boards({"finishTopK": 3}, result, notes)
    assert len(out) == 2 and "only 2 distinct" in notes[-1]


def test_same_attempts_warning():
    same = {"attempts": [{"realOpens": 5, "drcErrors": 2}, {"realOpens": 5, "drcErrors": 2}]}
    assert "same result" in rb.same_attempts_warning(same)
    diff = {"attempts": [{"realOpens": 5, "drcErrors": 2}, {"realOpens": 4, "drcErrors": 2}]}
    assert rb.same_attempts_warning(diff) is None
    assert rb.same_attempts_warning({"attempts": [{"realOpens": 5}]}) is None


def test_window_defaults_carry_logs_states_stop_and_deadline(tmp_path):
    cfg = {
        "stageLog": str(tmp_path / "cand1" / "stages.jsonl"),
        "statesDir": str(tmp_path / "cand1" / "states"),
        "keepStates": True,
        "_index": 3,
        "_stage": "completeOpens",
        "stopFile": str(tmp_path / "stop"),
        "workDir": str(tmp_path),
        "deadline": time.time() + 100,
    }
    out = rb._complete_defaults(cfg)
    assert out["windowLogDir"] == str(tmp_path / "cand1" / "windows")
    assert out["stateDir"] == cfg["statesDir"] and out["statePrefix"] == "03_completeOpens"
    assert out["stopFile"] == cfg["stopFile"]
    assert out["skipWindowsFile"] == str(tmp_path / "reverted_windows.txt")
    assert 90 < out["maxSeconds"] <= 100
    cfg["deadline"] = time.time() - 5
    assert rb._complete_defaults(cfg)["maxSeconds"] == 10.0


def test_stopped_candidate_adopts_its_best_window_state(tmp_path):
    states = tmp_path / "states"
    states.mkdir()
    s1 = states / "w01.kicad_pcb"
    s2 = states / "w02.kicad_pcb"
    s1.write_text("one")
    s2.write_text("two")
    rows = [
        {"state": str(s1), "window": "w1", "after": {"realOpens": 4, "drcErrorCount": 0}},
        {"state": str(s2), "window": "w2", "after": {"realOpens": 2, "drcErrorCount": 0}},
    ]
    (states / "windows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    best = tmp_path / "best.kicad_pcb"
    best.write_text("start")
    cand = {"label": "cand1", "bestBoard": str(best), "chainCfg": {"statesDir": str(states)}}
    chain = {"final": {"realOpens": 6, "drcErrorCount": 0}, "bestBoard": str(best)}
    rb._adopt_window_state(cand, chain)
    assert best.read_text() == "two"
    assert chain["final"]["realOpens"] == 2 and chain["fromWindowState"]["window"] == "w2"
    # a chain that already finished better keeps its own board
    best.write_text("start")
    chain = {"final": {"realOpens": 1, "drcErrorCount": 0}, "bestBoard": str(best)}
    rb._adopt_window_state(cand, chain)
    assert best.read_text() == "start" and "fromWindowState" not in chain


def test_normalize_is_an_optional_stage():
    assert "normalize" in rb.STAGE_ORDER and rb.STAGE_TOOLS["normalize"] == "normalize_copper"
    assert "normalize" not in rb.DEFAULT_FINISH
