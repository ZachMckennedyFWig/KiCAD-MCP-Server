"""Tests for Code Mode (python/commands/code_mode.py): kicad_search and kicad_execute.

Most tests drive CodeModeCommands against a small fake interface whose handle_command
mirrors the real dispatcher's auto-save call (``self._auto_save_board()`` after a
successful board-mutating command), with a hand-made schema catalog. A few run
through the real KiCADInterface (stubbed pcbnew) to check route registration and
re-entrancy of handle_command.
"""

import base64
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import code_mode  # noqa: E402
from commands.code_mode import (  # noqa: E402
    ARGUMENT_ADAPTERS,
    Catalog,
    CodeModeCommands,
    ToolInfo,
    render_type,
)

REPO = Path(__file__).resolve().parent.parent

SCHEMAS: Dict[str, Dict[str, Any]] = {
    "route_connection": {
        "description": "Route one connection of a net with a grid A* router. More text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "net": {"type": "string", "description": "Net name"},
                "from": {
                    "type": "object",
                    "properties": {"ref": {"type": "string"}, "pad": {"type": "string"}},
                    "additionalProperties": False,
                    "description": "Start {ref, pad}",
                },
                "to": {"$ref": "#/properties/from", "description": "End"},
                "width": {"type": "number", "description": "Track width in mm"},
                "layers": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["net"],
            "additionalProperties": False,
        },
    },
    "move_component": {
        "description": "Move a PCB component to a new position.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string"},
                "x": {"type": "number"},
                "unit": {"type": "string", "enum": ["mm", "mil"], "default": "mm"},
            },
            "required": ["reference"],
            "additionalProperties": False,
        },
    },
    "get_nets_list": {
        "description": "List the nets of the board (e.g. GND, VCC).",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
            "additionalProperties": False,
        },
    },
    "run_drc": {
        "description": "Run the KiCad design rule check on the saved board.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "get_board_2d_view": {
        "description": "Render a 2D image of the PCB.",
        "inputSchema": {
            "type": "object",
            "properties": {"format": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    "save_board": {
        "description": "Save the board.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "add_board_outline": {
        "description": "Draw the board outline.",
        "inputSchema": {
            "type": "object",
            "properties": {"shape": {"type": "string"}, "params": {"type": "object"}},
            "required": ["shape"],
            "additionalProperties": False,
        },
    },
}

CATEGORIES = [
    {"name": "routing", "description": "Tracks and nets", "tools": ["route_connection"]},
    {"name": "component", "description": "Footprints", "tools": ["move_component"]},
    {"name": "drc", "description": "Design rules", "tools": ["run_drc"]},
]


class FakeBoard:
    def __init__(self) -> None:
        self.version = 0
        self.footprints = {"U1": "fp-U1"}

    def FindFootprintByReference(self, ref: str) -> Any:  # noqa: N802 - pcbnew name
        return self.footprints.get(ref)

    def GetFileName(self) -> str:  # noqa: N802
        return "/tmp/board.kicad_pcb"


class FakeInterface:
    """Mirrors KiCADInterface.handle_command's auto-save step."""

    _BOARD_MUTATING_COMMANDS = {"route_connection", "move_component", "add_board_outline"}

    def __init__(self) -> None:
        self.board = FakeBoard()
        self.saves = 0
        self.log: List[Any] = []
        self.disk_version = 0
        self._last_auto_save_status = None
        self.command_routes = {
            "route_connection": self._route,
            "move_component": self._move,
            "get_nets_list": lambda p: {"success": True, "nets": ["GND", "VCC"], "_backend": "x"},
            "run_drc": self._drc,
            "get_board_2d_view": lambda p: {
                "success": True,
                "format": p.get("format", "png"),
                "imageData": base64.b64encode(b"\x89PNGfake").decode(),
            },
            "save_board": self._save_board,
            "add_board_outline": lambda p: {"success": True, "got": p},
            "no_schema_cmd": lambda p: {"success": True, "echo": p},
            "kicad_search": lambda p: {"success": True},
            "kicad_execute": lambda p: {"success": True},
            "_warmup": lambda p: {"success": True},
        }

    def _route(self, p: Dict[str, Any]) -> Dict[str, Any]:
        if p["net"] == "BAD":
            return {"success": False, "message": "no path found", "errorDetails": "blocked\nmore"}
        self.board.version += 1
        return {"success": True, "net": p["net"], "path": [1, 2, 3]}

    def _move(self, p: Dict[str, Any]) -> Dict[str, Any]:
        self.board.version += 1
        return {"success": True}

    def _drc(self, p: Dict[str, Any]) -> Dict[str, Any]:
        # DRC reads the file: report what is on disk.
        return {"success": True, "diskVersion": self.disk_version}

    def _save_board(self, p: Dict[str, Any]) -> Dict[str, Any]:
        self.disk_version = self.board.version
        return {"success": True}

    def _auto_save_board(self) -> Dict[str, Any]:
        self.saves += 1
        self.disk_version = self.board.version
        return {"saved": True, "boardPath": self.board.GetFileName()}

    def _current_board_path(self) -> str:
        return os.path.normcase(str(Path("/tmp/board.kicad_pcb").resolve()))

    def handle_command(self, command: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.log.append((command, params))
        handler = self.command_routes.get(command)
        if handler is None:
            return {"success": False, "message": f"Unknown command: {command}"}
        result = handler(params)
        if result.get("success") and command in self._BOARD_MUTATING_COMMANDS:
            status = self._auto_save_board()
            self._last_auto_save_status = status
        return result


@pytest.fixture(autouse=True)
def _write_mode(monkeypatch):
    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)


@pytest.fixture()
def iface() -> FakeInterface:
    return FakeInterface()


@pytest.fixture()
def cm(iface) -> CodeModeCommands:
    catalog = Catalog(lambda: iface.command_routes, schemas=SCHEMAS, categories=CATEGORIES)
    commands = CodeModeCommands(iface, catalog)
    commands.fingerprint = lambda board: f"v{board.version}"
    return commands


def run(cm: CodeModeCommands, code: str, **params: Any) -> Dict[str, Any]:
    return cm.kicad_execute({"code": code, **params})


# --------------------------------------------------------------------------- #
# kicad_search
# --------------------------------------------------------------------------- #


def test_render_type_covers_refs_enums_arrays_and_objects():
    schema = SCHEMAS["route_connection"]["inputSchema"]
    assert render_type(schema["properties"]["from"], schema) == "{ref,pad}"
    assert render_type(schema["properties"]["to"], schema) == "{ref,pad}"
    assert render_type(schema["properties"]["layers"], schema) == "list[str]"
    assert render_type({"enum": ["a", "b"]}) == '"a"|"b"'
    assert render_type({"anyOf": [{"type": "string"}, {"type": "number"}]}) == "str|float"
    assert render_type({"type": "object", "additionalProperties": {}}) == "dict"


def test_signature_uses_python_names_and_defaults():
    tool = ToolInfo("route_connection", "x", SCHEMAS["route_connection"]["inputSchema"])
    sig = tool.signature()
    assert sig.startswith("route_connection(net: str, from_: {ref,pad} = None, to: {ref,pad}")
    move = ToolInfo("move_component", "", SCHEMAS["move_component"]["inputSchema"])
    assert 'unit: "mm"|"mil" = "mm"' in move.signature()
    assert ToolInfo("x").signature() == "x(**params)"


def test_search_ranks_name_matches_first(cm):
    text = cm.kicad_search({"query": "route net"})["text"]
    lines = text.splitlines()
    assert lines[0].startswith("route_connection(")
    assert "# Route one connection of a net with a grid A* router." in lines[0]
    assert "More text" not in lines[0]


def test_search_matches_description_and_category_words(cm):
    assert cm.kicad_search({"query": "nets"})["text"].startswith("get_nets_list(")
    assert cm.kicad_search({"query": "rules"})["text"].startswith("run_drc(")  # category word


def test_search_limit_and_more_note(cm):
    text = cm.kicad_search({"query": "board", "limit": 1})["text"]
    assert len(text.splitlines()) == 2
    assert "more match" in text


def test_search_full_detail_documents_parameters(cm):
    text = cm.kicad_search({"names": ["route_connection"], "detail": "full"})["text"]
    assert "net: str (required): Net name" in text
    assert "from_: {ref,pad} = None: Start {ref, pad}" in text
    assert "[routing]" in text


def test_search_unknown_name_suggests(cm):
    text = cm.kicad_search({"names": ["route_conection"]})["text"]
    assert "Unknown operation(s): route_conection" in text
    assert "route_connection" in text


def test_search_overview_lists_categories_and_guide(cm):
    text = cm.kicad_search({})["text"]
    assert "routing (1): Tracks and nets" in text
    assert "kicad_execute runs a Python program" in text
    assert len(text) < 2500
    # Internal and code-mode commands are not operations.
    tools = cm.catalog.tools()
    assert "_warmup" not in tools and "kicad_execute" not in tools
    assert "no_schema_cmd" in tools


def test_search_no_match(cm):
    assert "No operation matches" in cm.kicad_search({"query": "zzzz"})["text"]


def test_real_catalog_default_replies_are_small():
    catalog = Catalog(lambda: list(code_mode._load_schemas()))
    assert len(catalog.search_text("route net")) < 2200
    assert len(catalog.overview()) < 2700  # grows a digit per category that reaches 10 tools


# --------------------------------------------------------------------------- #
# kicad_execute: namespace, results, output
# --------------------------------------------------------------------------- #


def test_execute_calls_commands_and_returns_result(cm, iface):
    reply = run(cm, "r = kicad.get_nets_list()\nresult = r['nets']")
    assert reply["success"] is True
    assert reply["result"] == ["GND", "VCC"]
    assert reply["calls"] == 1 and reply["mutated"] is False and reply["saved"] is False
    assert iface.log == [("get_nets_list", {})]


def test_final_expression_is_the_result(cm):
    assert run(cm, "x = 2\nx * 21")["result"] == 42


def test_private_keys_are_stripped(cm):
    assert "_backend" not in run(cm, "kicad.get_nets_list()")["result"]


def test_kwarg_mapping_and_schema_defaults(cm, iface):
    run(cm, "kicad.route_connection(net='A', from_={'ref': 'U1', 'pad': '1'})")
    assert iface.log[0] == ("route_connection", {"net": "A", "from": {"ref": "U1", "pad": "1"}})
    run(cm, "kicad.move_component(reference='U1')")
    assert iface.log[-1] == ("move_component", {"reference": "U1", "unit": "mm"})


def test_unknown_param_error_shows_signature(cm, iface):
    reply = run(cm, "kicad.route_connection(net='A', start=(1, 2))")
    assert reply["success"] is False
    err = reply["error"]
    assert err["type"] == "KicadToolError"
    assert "unknown parameter(s) 'start'" in err["message"]
    assert "valid: net, from_, to, width, layers" in err["message"]
    assert "Signature: route_connection(net: str" in err["message"]
    assert iface.log == []


def test_missing_required_and_type_errors(cm):
    missing = run(cm, "kicad.route_connection(width=0.2)")
    assert "missing required net" in missing["error"]["message"]
    wrong = run(cm, "kicad.route_connection(net=5)")
    pytest.importorskip("jsonschema")
    assert "net: 5 is not of type 'string'" in wrong["error"]["message"]


def test_tuples_validate_as_arrays(cm, iface):
    assert run(cm, "kicad.route_connection(net='A', layers=('F.Cu',))")["success"]
    assert iface.log[0][1]["layers"] == ["F.Cu"]


def test_unknown_operation_suggests(cm):
    reply = run(cm, "kicad.route_conection(net='A')")
    assert "did you mean route_connection" in reply["error"]["message"]


def test_commands_without_schema_pass_through(cm, iface):
    assert run(cm, "kicad.no_schema_cmd(anything=1)['echo']")["result"] == {"anything": 1}


def test_failure_raises_kicad_tool_error_and_call_check_false(cm):
    reply = run(
        cm,
        "try:\n"
        "    kicad.route_connection(net='BAD')\n"
        "except KicadToolError as e:\n"
        "    first = (e.command, e.message, e.result['success'])\n"
        "raw = kicad.call('route_connection', {'net': 'BAD'}, check=False)\n"
        "result = [first, raw['message']]",
    )
    assert reply["success"] is True
    assert reply["result"] == [
        ["route_connection", "no path found (blocked)", False],
        "no path found",
    ]
    assert reply["failedCalls"] == 2


def test_uncaught_failure_reports_error_with_code_line(cm):
    reply = run(cm, "x = 1\nkicad.route_connection(net='BAD')\n")
    assert reply["success"] is False
    assert reply["message"].startswith("KicadToolError: route_connection: no path found")
    assert "line 2" in reply["error"]["traceback"]
    assert "kicad.route_connection(net='BAD')" in reply["error"]["traceback"]
    assert "code_mode.py" not in reply["error"]["traceback"]
    assert reply["calls"] == 1


def test_python_error_traceback_is_code_relative(cm):
    reply = run(cm, "print('before')\ndef f():\n    return 1 / 0\nf()")
    assert reply["error"]["type"] == "ZeroDivisionError"
    assert "line 3, in f" in reply["error"]["traceback"]
    assert reply["stdout"] == "before\n"


def test_syntax_error(cm):
    reply = run(cm, "for x in\n")
    assert reply["error"]["type"] == "SyntaxError"
    assert "line 1" in reply["error"]["message"]


def test_stdout_capture_and_trimming(cm):
    reply = run(cm, "for i in range(2000):\n    print('line', i)", maxResultChars=300)
    out = reply["stdout"]
    assert out.startswith("line 0\n")
    assert out.rstrip().endswith("line 1999")
    assert "chars omitted" in out
    assert len(out) < 400


def test_large_result_is_trimmed(cm):
    reply = run(cm, "result = list(range(5000))", maxResultChars=200)
    assert reply["resultTruncated"] > 200
    assert isinstance(reply["result"], str) and len(reply["result"]) < 300


def test_non_serialisable_result_uses_repr(cm):
    reply = run(
        cm, "class P:\n    def __repr__(self): return '<P>'\nresult = {'p': P(), 's': {2, 1}}"
    )
    assert reply["result"] == {"p": "<P>", "s": [1, 2]}


def test_helpers_mm_footprint_and_board(cm, iface):
    reply = run(cm, "result = [mm(1.5), to_mm(2500000), footprint('U1'), board is not None]")
    assert reply["result"] == [1500000, 2.5, "fp-U1", True]
    missing = run(cm, "footprint('U99')")
    assert "no footprint 'U99'" in missing["error"]["message"]


def test_input_and_exit_do_not_hurt_the_worker(cm):
    assert run(cm, "input()")["error"]["type"] == "RuntimeError"
    assert run(cm, "raise SystemExit(3)")["error"]["type"] == "SystemExit"


def test_kicad_search_and_help_from_code(cm):
    reply = run(
        cm, "result = [kicad.search('route net').splitlines()[0][:16], 'run_drc' in dir(kicad)]"
    )
    assert reply["result"] == ["route_connection", True]
    assert "Net name" in run(cm, "kicad.help('route_connection')")["result"]


def test_code_mode_commands_cannot_nest(cm):
    reply = run(cm, "kicad.call('kicad_execute', {'code': '1'})")
    assert "cannot be called from inside kicad_execute" in reply["error"]["message"]
    cm._active = object()
    assert run(cm, "1")["message"] == "kicad_execute cannot be nested"


# --------------------------------------------------------------------------- #
# Saving
# --------------------------------------------------------------------------- #


def test_one_save_for_several_mutating_calls(cm, iface):
    reply = run(cm, "for n in ['A', 'B', 'C']:\n    kicad.route_connection(net=n)")
    assert reply["success"] and reply["mutated"] and reply["saved"]
    assert iface.saves == 1
    assert iface.disk_version == 3
    # The real saver is restored afterwards.
    assert "_auto_save_board" not in vars(iface)
    iface.handle_command("move_component", {"reference": "U1"})
    assert iface.saves == 2


def test_no_save_for_read_only_program(cm, iface):
    reply = run(cm, "kicad.get_nets_list()")
    assert reply["saved"] is False and iface.saves == 0


def test_save_false_keeps_changes_in_memory(cm, iface):
    reply = run(cm, "kicad.route_connection(net='A')", save=False)
    assert reply["mutated"] is True and reply["saved"] is False
    assert iface.saves == 0
    assert iface._last_auto_save_status["memChangesUnsaved"] is True
    assert any("in memory only" in w for w in reply["warnings"])


def test_save_false_refuses_a_disk_reading_job(cm, iface):
    """MCP_ISSUES #36: with save=false, DRC/exports/autoroute would read the stale file."""
    reply = run(cm, "kicad.route_connection(net='A')\nkicad.run_drc()", save=False)
    assert reply["success"] is False
    message = reply["error"]["message"]
    assert "save=false" in message and "saveFirst=True" in message and "allowStale=True" in message
    assert [c for c, _ in iface.log] == ["route_connection"]  # run_drc never ran
    assert iface.saves == 0


def test_save_false_refusal_with_check_false_returns_the_failure(cm, iface):
    reply = run(
        cm,
        "kicad.route_connection(net='A')\nresult = kicad.call('run_drc', {}, check=False)",
        save=False,
    )
    assert reply["result"]["success"] is False
    assert "staleBoard" in reply["result"]


def test_save_false_save_first_saves_before_the_job(cm, iface):
    reply = run(
        cm,
        "kicad.route_connection(net='A')\nresult = kicad.run_drc(saveFirst=True)['diskVersion']",
        save=False,
    )
    assert reply["result"] == 1  # DRC saw the routed board
    assert iface.saves == 1
    assert "saveFirst" not in iface.log[-1][1]
    # Nothing was changed after the save: the board is not left marked unsaved.
    assert not (iface._last_auto_save_status or {}).get("memChangesUnsaved")


def test_save_false_allow_stale_runs_on_the_saved_file(cm, iface):
    reply = run(
        cm,
        "kicad.route_connection(net='A')\nresult = kicad.run_drc(allowStale=True)['diskVersion']",
        save=False,
    )
    assert reply["result"] == 0  # the saved file, as asked
    assert iface.log[-1] == ("run_drc", {"allowStale": True})  # passed on to the dispatcher
    assert any("without this program's unsaved edits" in w for w in reply["warnings"])
    assert iface._last_auto_save_status["memChangesUnsaved"] is True


def test_save_false_without_edits_runs_the_job(cm, iface):
    reply = run(cm, "result = kicad.run_drc()['diskVersion']", save=False)
    assert reply["success"] is True and reply["result"] == 0


def test_save_first_also_saves_edits_left_by_an_earlier_program(cm, iface):
    run(cm, "kicad.route_connection(net='A')", save=False)
    assert iface._last_auto_save_status["memChangesUnsaved"] is True
    reply = run(cm, "result = kicad.run_drc(saveFirst=True)['diskVersion']")
    assert reply["result"] == 1 and iface.saves == 1


def test_flush_before_commands_that_read_the_file(cm, iface):
    reply = run(cm, "kicad.route_connection(net='A')\nresult = kicad.run_drc()['diskVersion']")
    assert reply["result"] == 1  # DRC saw the routed board
    assert iface.saves == 1  # flushed before run_drc, nothing left at the end


def test_flush_before_call_naming_another_board(cm, iface):
    cm.catalog._schemas["get_nets_list"]["inputSchema"]["properties"]["boardPath"] = {
        "type": "string"
    }
    try:
        run(
            cm,
            "kicad.route_connection(net='A')\nkicad.get_nets_list(boardPath='/other/x.kicad_pcb')",
        )
    finally:
        del cm.catalog._schemas["get_nets_list"]["inputSchema"]["properties"]["boardPath"]
    assert iface.saves == 1
    assert iface.log[-1][0] == "get_nets_list"


def test_explicit_save_board_clears_pending(cm, iface):
    reply = run(cm, "kicad.route_connection(net='A')\nkicad.save_board()")
    assert reply["saved"] is True
    assert iface.saves == 0  # save_board wrote it; no second save at the end


def test_direct_board_edit_is_detected_and_saved(cm, iface):
    reply = run(cm, "board.version += 1")
    assert reply["mutated"] is True and reply["saved"] is True
    assert iface.saves == 1


def test_board_read_without_change_is_not_saved(cm, iface):
    reply = run(cm, "v = board.version")
    assert reply["mutated"] is False and iface.saves == 0


def test_explicit_save_helper(cm, iface):
    reply = run(cm, "kicad.route_connection(net='A')\nfirst = save()\nresult = first['saved']")
    assert reply["result"] is True and iface.saves == 1


def test_save_happens_even_when_the_program_fails_later(cm, iface):
    reply = run(cm, "kicad.route_connection(net='A')\nraise ValueError('late')")
    assert reply["success"] is False
    assert reply["saved"] is True and iface.saves == 1
    assert reply["applied_count"] == 1  # partial success for the bridge


def test_refused_save_is_reported(cm, iface):
    iface._auto_save_board = lambda: {"saved": False, "warning": "changed externally"}
    reply = run(cm, "kicad.route_connection(net='A')")
    assert reply["saved"] is False
    assert any("changed externally" in w for w in reply["warnings"])
    # A pre-existing instance attribute is put back.
    assert vars(iface)["_auto_save_board"]()["warning"] == "changed externally"


# --------------------------------------------------------------------------- #
# Timeouts, images, jobs, mode
# --------------------------------------------------------------------------- #


def test_timeout_stops_a_busy_loop(cm):
    started = time.monotonic()
    reply = run(
        cm, "try:\n    while True:\n        pass\nexcept Exception:\n    pass", timeoutSec=1
    )
    assert reply["error"]["type"] == "TimeoutError"
    assert time.monotonic() - started < 10
    assert sys.gettrace() is None or "code_mode" not in repr(sys.gettrace())


def test_timeout_checked_before_each_call(cm, iface):
    reply = run(
        cm,
        "import time\nwhile True:\n    kicad.get_nets_list()\n    time.sleep(0.05)",
        timeoutSec=1,
    )
    assert reply["error"]["type"] == "TimeoutError"
    assert reply["calls"] >= 1


def test_previous_tracer_is_restored(cm):
    def tracer(frame, event, arg):
        return None

    sys.settrace(tracer)
    try:
        run(cm, "x = 1")
        assert sys.gettrace() is tracer
    finally:
        sys.settrace(None)


def test_images_are_collected_and_replaced_by_a_marker(cm):
    reply = run(cm, "v = kicad.get_board_2d_view()\nresult = v['imageData']")
    assert reply["result"].startswith("<image 1 (image/png)")
    assert reply["images"] == [
        {"data": base64.b64encode(b"\x89PNGfake").decode(), "mimeType": "image/png"}
    ]


def test_max_images_and_show(cm, tmp_path):
    png = tmp_path / "x.png"
    png.write_bytes(b"\x89PNGdata")
    reply = run(
        cm,
        "for _ in range(3):\n    kicad.get_board_2d_view()\n"
        f"kicad.show(r'{png}')\n"
        "raw = kicad.call('get_board_2d_view', {}, images=False)\n"
        "kicad.show(raw)",
        maxImages=2,
    )
    assert len(reply["images"]) == 2
    assert any("not returned" in w for w in reply["warnings"])


def test_svg_views_are_decoded_not_attached(cm, iface):
    iface.command_routes["get_board_2d_view"] = lambda p: {
        "success": True,
        "format": "svg",
        "imageData": base64.b64encode(b"<svg/>").decode(),
    }
    reply = run(cm, "kicad.get_board_2d_view()['svg']")
    assert reply["result"] == "<svg/>" and "images" not in reply


def test_wait_for_a_worker_job(cm, iface):
    from utils.jobs import JOBS

    job = JOBS.start("test", lambda ctx: {"answer": 42})
    iface.command_routes["job_status"] = lambda p: {
        "success": True,
        "state": JOBS.get(p["jobId"]).state,
        "result": JOBS.get(p["jobId"]).result,
    }
    reply = run(cm, f"kicad.wait('{job.id}', 10)")
    assert reply["result"]["state"] == "succeeded"
    assert reply["result"]["result"] == {"answer": 42}
    unknown = run(cm, "kicad.wait('nope', 1)")
    assert "unknown worker job" in unknown["error"]["message"]


@pytest.mark.parametrize("mode", ["readonly", "manufacturing", "garbage"])
def test_refused_outside_write_mode(cm, iface, monkeypatch, mode):
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", mode)
    reply = run(cm, "kicad.route_connection(net='A')")
    assert reply["success"] is False and "disabled" in reply["message"]
    assert iface.log == []


def test_write_mode_spellings(cm, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", " Write ")
    assert run(cm, "1")["success"] is True


# --------------------------------------------------------------------------- #
# Argument adapters (TypeScript handlers that reshape arguments)
# --------------------------------------------------------------------------- #


def test_outline_adapter_flattens_params(cm, iface):
    run(cm, "kicad.add_board_outline(shape='rectangle', params={'width': 10, 'height': 5})")
    assert iface.log[-1] == ("add_board_outline", {"shape": "rectangle", "width": 10, "height": 5})


def test_schematic_component_adapter():
    out = ARGUMENT_ADAPTERS["add_schematic_component"](
        {
            "schematicPath": "a.kicad_sch",
            "symbol": "Device:R",
            "reference": "R1",
            "position": {"x": 1, "y": 2},
        }
    )
    assert out["component"]["library"] == "Device" and out["component"]["type"] == "R"
    assert out["component"]["x"] == 1 and out["component"]["angle"] == 0


# Tools whose TypeScript handler reshapes arguments in a way Python does not need.
_HARMLESS_TS_RESHAPES = {
    "job_status",  # long-polls waitSeconds in TypeScript; code mode waits itself
    "set_design_rules",  # passes its whole args object
}


def _ts_reshaping_tools() -> set:
    """Tools whose handler calls the same-named Python command with reshaped arguments."""
    found = set()
    simple = re.compile(r"^(\w+)$|^(\w+):\s*(?:args\.)?(\w+)(?:\s*(?:\|\||\?\?)\s*[\"'\w.]+)?$")
    for path in (REPO / "src" / "tools").glob("*.ts"):
        src = path.read_text(encoding="utf-8")
        starts = list(re.finditer(r'server\.tool\(\s*"([^"]+)"', src))
        for i, m in enumerate(starts):
            body = src[m.start() : starts[i + 1].start() if i + 1 < len(starts) else len(src)]
            name = m.group(1)
            for call in re.finditer(
                r'callKicadScript\(\s*"' + re.escape(name) + r'"\s*,\s*(\{[^{}]*\}|[\w.]+)\s*\)',
                body,
            ):
                arg = call.group(1)
                if not arg.startswith("{"):
                    if arg != "args":
                        found.add(name)
                    continue
                for entry in [e.strip() for e in arg[1:-1].split(",")]:
                    entry = re.sub(r"//.*", "", entry).strip()
                    if not entry:
                        continue
                    em = simple.match(entry)
                    if (
                        entry.startswith("...")
                        or not em
                        or (em.group(2) and em.group(2) != em.group(3))
                    ):
                        found.add(name)
    return found


def test_every_reshaping_typescript_handler_has_an_adapter():
    reshaping = _ts_reshaping_tools()
    assert {"add_board_outline", "add_schematic_component"} <= reshaping | set(ARGUMENT_ADAPTERS)
    missing = sorted(reshaping - set(ARGUMENT_ADAPTERS) - _HARMLESS_TS_RESHAPES)
    assert not missing, (
        f"TypeScript handlers reshape arguments for {missing}: add an adapter to "
        "ARGUMENT_ADAPTERS in python/commands/code_mode.py (or list it as harmless here)"
    )


# --------------------------------------------------------------------------- #
# Through the real KiCADInterface (stubbed pcbnew)
# --------------------------------------------------------------------------- #


@pytest.fixture()
def real_iface():
    if os.environ.get("KICAD_USE_REAL_PCBNEW") == "1":
        pytest.skip("targets the stubbed-pcbnew unit environment")
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        return KiCADInterface()


def test_routes_registered_on_the_real_interface(real_iface):
    assert "kicad_search" in real_iface.command_routes
    assert "kicad_execute" in real_iface.command_routes
    assert "kicad_execute" not in real_iface._BOARD_MUTATING_COMMANDS
    text = real_iface.handle_command("kicad_search", {"query": "route connection"})["text"]
    assert text.startswith("route_connection(")


def test_reentrant_handle_command_defers_auto_save(real_iface, monkeypatch):
    saves = []
    real_iface._auto_save_board = lambda: saves.append(1) or {"saved": True}
    calls = []

    def mutate(params):
        calls.append(params)
        return {"success": True}

    real_iface.command_routes["fake_mutate"] = mutate
    monkeypatch.setattr(
        type(real_iface),
        "_BOARD_MUTATING_COMMANDS",
        type(real_iface)._BOARD_MUTATING_COMMANDS | {"fake_mutate"},
    )
    reply = real_iface.handle_command(
        "kicad_execute",
        {"code": "for i in range(4):\n    kicad.fake_mutate(i=i)\nresult = len(kicad.commands())"},
    )
    assert reply["success"] is True, reply
    assert len(calls) == 4
    assert reply["calls"] == 4 and reply["mutated"] is True and reply["saved"] is True
    assert saves == [1]
    assert reply["result"] > 200
    # Outside a program the per-command auto-save is back.
    real_iface.handle_command("fake_mutate", {})
    assert saves == [1, 1]
