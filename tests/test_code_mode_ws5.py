"""Code Mode WS5: programs from files, kicad.report/gates/check, the check envelope on check
replies, reply shapes and news in kicad_search, honest saved flags (#123), the save=false file
guard (#114), reload semantics and the start-of-program board sync (#113), dry-run re-baseline
(#107), skipped-item and via-width warnings (#129, #112), the board_stackup alias (#138).

Uses the fake interface of tests/test_code_mode.py with a real board file in tmp_path.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

from commands.code_mode import Catalog, CodeModeCommands  # noqa: E402
from test_code_mode import CATEGORIES, SCHEMAS, FakeBoard, FakeInterface  # noqa: E402
from utils import reply_shapes, wx_guard  # noqa: E402


class FileBoard(FakeBoard):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def GetFileName(self) -> str:  # noqa: N802
        return str(self.path)


class FileInterface(FakeInterface):
    """A fake interface whose board has a real file (for report paths and the file guard)."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self.board_file = folder / "demo.kicad_pcb"
        self.board_file.write_text("(kicad_pcb v0)", encoding="utf-8")
        (folder / "demo.kicad_pro").write_text("{}", encoding="utf-8")
        self.board = FileBoard(self.board_file)
        self.command_routes.update(
            {
                "cleanup_dangling": self._cleanup,
                "export_writer": self._export_writer,
                "reload_board": self._reload,
                "check_widgets": lambda p: {
                    "success": True,
                    "violations": [{"ref": "J1", "message": "too close", "at": [1, 2]}],
                },
                "check_clean": lambda p: {"success": True, "violations": []},
                "get_stackup": lambda p: {"success": True, "layers": ["F.Cu", "B.Cu"]},
                "remove_items": lambda p: {
                    "success": True,
                    "removed": 1,
                    "skipped": {"locked": 2, "notFound": 0},
                    "warnings": ["2 locked: pass includeLocked: true"],
                },
                "dry_op": self._dry_op,
                "via_reader": self._via_reader,
            }
        )

    def _current_board_path(self) -> str:
        return str(Path(self.board.GetFileName()).resolve())

    def _cleanup(self, p: Dict[str, Any]) -> Dict[str, Any]:
        # Like cleanup_dangling: saves itself and reports the save status (#123).
        self.board.version += 1
        status = self._auto_save_board()
        return {"success": True, "removed": 3, "saved": bool(status.get("saved"))}

    def _export_writer(self, p: Dict[str, Any]) -> Dict[str, Any]:
        # A tool that writes the board file to do its work (save=false must not keep it).
        self.board_file.write_text(f"(kicad_pcb v{self.board.version} written)", "utf-8")
        return {"success": True, "exported": True}

    def _reload(self, p: Dict[str, Any]) -> Dict[str, Any]:
        self.board = FileBoard(self.board_file)
        return {"success": True}

    def _dry_op(self, p: Dict[str, Any]) -> Dict[str, Any]:
        # A dry run that rips and restores: the fingerprint changes, nothing really did.
        self.board.version += 1
        return {"success": True, "dryRun": p.get("dryRun")}

    def _via_reader(self, p: Dict[str, Any]) -> Dict[str, Any]:
        wx_guard._via_calls += 1  # what the patched PCB_VIA.GetWidth() counts
        return {"success": True}

    def _auto_save_board(self) -> Dict[str, Any]:
        self.saves += 1
        self.disk_version = self.board.version
        self.board_file.write_text(f"(kicad_pcb v{self.board.version})", encoding="utf-8")
        return {"saved": True, "boardPath": str(self.board_file)}


@pytest.fixture()
def iface(tmp_path) -> FileInterface:
    return FileInterface(tmp_path)


@pytest.fixture()
def cm(iface) -> CodeModeCommands:
    catalog = Catalog(lambda: iface.command_routes, schemas=SCHEMAS, categories=CATEGORIES)
    commands = CodeModeCommands(iface, catalog)
    commands.fingerprint = lambda board: f"v{board.version}"
    return commands


@pytest.fixture(autouse=True)
def _shapes_store(tmp_path, monkeypatch):
    monkeypatch.setenv(reply_shapes.ENV, str(tmp_path / "shapes.json"))
    monkeypatch.setattr(reply_shapes, "_shapes", None)


def run(cm: CodeModeCommands, code: str, **params: Any) -> Dict[str, Any]:
    return cm.kicad_execute({"code": code, **params})


# --------------------------------------------------------------------------- #
# file / args (T1)
# --------------------------------------------------------------------------- #


def test_program_from_file_sees_args_and_file(cm, tmp_path):
    prog = tmp_path / "step.py"
    prog.write_text("print(__file__.endswith('step.py'))\nresult = args['n'] * 2\n", "utf-8")
    reply = cm.kicad_execute({"file": str(prog), "args": {"n": 21}})
    assert reply["success"] is True, reply
    assert reply["result"] == 42 and reply["stdout"].strip() == "True"
    assert reply["file"] == str(prog.resolve())


def test_relative_program_file_is_found_next_to_the_board(cm, tmp_path, monkeypatch):
    (tmp_path / "rel_step.py").write_text("result = sorted(args)\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path.parent)
    reply = cm.kicad_execute({"file": "rel_step.py"})
    assert reply["success"] is True and reply["result"] == []


def test_code_and_file_are_exclusive(cm, tmp_path):
    prog = tmp_path / "p.py"
    prog.write_text("result = 1\n", encoding="utf-8")
    assert "not both" in cm.kicad_execute({"code": "1", "file": str(prog)})["message"]
    assert "required" in cm.kicad_execute({})["message"]
    assert "cannot read" in cm.kicad_execute({"file": str(tmp_path / "none.py")})["message"]
    assert ".py program" in cm.kicad_execute({"file": str(tmp_path / "x.txt")})["message"]


# --------------------------------------------------------------------------- #
# report (T2), check envelope (#78), gates (T3)
# --------------------------------------------------------------------------- #


def test_report_writes_a_fixed_name_in_the_project(cm, tmp_path):
    code = "r = kicad.report('net audit', {'a': list(range(50))}, 'fifty')\nresult = r"
    reply = run(cm, code)
    out = reply["result"]
    assert out["summary"] == "fifty"
    path = Path(out["path"])
    assert path == tmp_path / ".mcp-reports" / "net_audit.json"
    assert json.loads(path.read_text("utf-8"))["a"][-1] == 49
    again = run(cm, "result = kicad.report('net audit', [1, 2])")["result"]
    assert again["path"] == out["path"] and again["summary"] == "2 items"


def test_check_replies_carry_the_envelope(cm):
    reply = run(cm, "result = kicad.check_widgets()['check']")
    env = reply["result"]
    assert env["ok"] is False and env["errors"] == 1
    assert env["top"][0] == {"ref": "J1", "text": "too close", "x": 1, "y": 2}
    assert "check" not in run(cm, "result = kicad.get_nets_list()")["result"]


def test_check_helper_returns_only_the_envelope(cm):
    assert run(cm, "result = kicad.check('check_clean')")["result"]["ok"] is True


def test_gates_give_one_line_per_gate(cm):
    code = "g = kicad.gates(['check_clean', 'check_widgets', 'nope_gate'])\nprint(g)\nresult = g"
    reply = run(cm, code)
    lines = reply["stdout"].strip().splitlines()
    assert lines[0] == "1/3 gates pass, 2 fail"
    assert lines[1].startswith("PASS check_clean")
    assert lines[2].startswith("FAIL check_widgets: 1 errors") and "J1" in lines[2]
    assert lines[3].startswith("ERROR nope_gate")
    assert reply["result"]["ok"] is False
    assert reply["result"]["failed"] == ["check_widgets", "nope_gate"]


# --------------------------------------------------------------------------- #
# kicad_search: shapes, news, guide, common params, aliases
# --------------------------------------------------------------------------- #


def test_reply_shape_is_learned_from_program_calls(cm):
    run(cm, "kicad.get_nets_list()")
    text = cm.kicad_search({"names": ["get_nets_list"], "detail": "shape"})["text"]
    assert text.startswith("get_nets_list reply:")
    assert "nets: [str]" in text and "_backend" not in text


def test_search_since_and_guide(cm):
    text = cm.kicad_search({"since": "2.9.0", "limit": 3})["text"]
    assert "changelog entries newer than 2.9.0" in text.splitlines()[0]
    assert "kicad.gates" in cm.kicad_search({"query": "guide"})["text"]
    assert 'kicad_search {query: "guide"}' in cm.kicad_search({})["text"]


def test_full_detail_folds_common_params(iface):
    schemas = dict(SCHEMAS)
    schemas["run_drc"] = {
        "description": "Run DRC.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "detail": {"type": "string", "description": "summary|items"},
                "async": {"type": "boolean", "description": "Run in the background, long text"},
                "notifyFile": {"type": "string", "description": "File written at the end"},
                "outputPath": {"type": "string", "description": "Report path"},
            },
        },
    }
    catalog = Catalog(lambda: iface.command_routes, schemas=schemas, categories=CATEGORIES)
    text = catalog.search_text(names=["run_drc"], detail="full")
    assert "outputPath" in text and "Report path" in text
    common = [line for line in text.splitlines() if "common:" in line]
    assert len(common) == 1 and "notifyFile" in common[0]
    assert "File written at the end" not in text


def test_board_stackup_alias(cm, iface):
    reply = run(cm, "result = kicad.board_stackup()['layers']")
    assert reply["result"] == ["F.Cu", "B.Cu"]
    assert iface.log[-1][0] == "get_stackup"
    assert "alias of get_stackup" in cm.kicad_search({"names": ["board_stackup"]})["text"]


# --------------------------------------------------------------------------- #
# save honesty (#123), save=false file guard (#114), reload (#113), dry runs (#107)
# --------------------------------------------------------------------------- #


def test_op_reply_does_not_claim_a_deferred_save(cm, iface):
    reply = run(cm, "result = kicad.cleanup_dangling()", save=False)
    op = reply["result"]
    assert op["saved"] is False and "save=false" in op["savePending"]
    assert "autoSave" not in op
    assert reply["saved"] is False and reply["mutated"] is True
    assert "v0" in iface.board_file.read_text("utf-8")
    ended = run(cm, "result = kicad.cleanup_dangling()")
    assert ended["result"]["savePending"] == "written at the end of the program"
    assert ended["saved"] is True


def test_save_false_puts_the_board_file_back(cm, iface):
    before = iface.board_file.read_bytes()
    reply = run(
        cm, "kicad.move_component(reference='U1')\nresult = kicad.export_writer()", save=False
    )
    assert reply["result"]["boardFileRestored"] is True
    assert iface.board_file.read_bytes() == before
    assert any("put back" in w for w in reply["warnings"])
    assert reply["saved"] is False


def test_save_false_explicit_save_is_kept(cm, iface):
    reply = run(cm, "kicad.move_component(reference='U1')\nkicad.save_board()", save=False)
    assert reply["saved"] is True


def test_reload_drops_unsaved_edits_and_rebinds_board(cm, iface):
    code = (
        "kicad.move_component(reference='U1')\n"
        "old = board\n"
        "kicad.reload_board()\n"
        "result = [board is not old, board.version]"
    )
    reply = run(cm, code)
    assert reply["result"] == [True, 0]
    assert reply["mutated"] is False and reply["saved"] is False
    assert iface.saves == 0
    assert any("dropped this program's unsaved board edits" in w for w in reply["warnings"])


def test_dry_run_reorder_is_not_a_change(cm, iface):
    reply = run(cm, "n = board.version\nkicad.dry_op(dryRun=True)\nresult = n")
    assert reply["mutated"] is False and iface.saves == 0


def test_program_start_rebinds_stale_handlers_and_reloads_a_changed_file(cm, iface):
    old = iface.board
    iface.board_commands = type("H", (), {"board": FileBoard(iface.board_file)})()

    def update():
        iface.board_commands.board = iface.board

    iface._update_command_handlers = update
    reply = run(cm, "result = 1")
    assert iface.board_commands.board is old
    assert any("previous board object" in w for w in reply["warnings"])

    fresh = FileBoard(iface.board_file)
    fresh.version = 7
    iface._board_disk_signature = (1, "aaa")
    iface._disk_signature = lambda path: (2, "bbb")
    iface._safe_load_board = lambda path: fresh
    recorded = []
    iface._record_board_signature = lambda: recorded.append(1)
    reply = run(cm, "result = board.version")
    assert reply["result"] == 7 and iface.board is fresh and recorded
    assert any("changed on disk" in w for w in reply["warnings"])

    iface._last_auto_save_status = {"memChangesUnsaved": True}
    iface._safe_load_board = lambda path: pytest.fail("must not reload over unsaved edits")
    reply = run(cm, "result = board.version")
    assert reply["result"] == 7
    assert any("unsaved edits" in w for w in reply["warnings"])


# --------------------------------------------------------------------------- #
# warnings: skipped items (#129), via.GetWidth() without a layer (#112)
# --------------------------------------------------------------------------- #


def test_skipped_items_become_a_program_warning(cm):
    reply = run(cm, "kicad.remove_items(uuids=['a', 'b', 'c'])")
    assert any("remove_items skipped 2 locked" in w for w in reply["warnings"])


def test_via_width_without_layer_is_named(cm):
    reply = run(cm, "kicad.via_reader()")
    assert any("via.GetWidth() without a layer" in w for w in reply["warnings"])
    assert not any("GetWidth" in w for w in run(cm, "result = 1").get("warnings", []))


def test_via_width_guard_uses_the_top_layer():
    calls = []

    class Via:
        def TopLayer(self):  # noqa: N802
            return 0

        def GetWidth(self, *args):  # noqa: N802
            if not args:
                raise AssertionError("pcbnew would assert here (#112)")
            calls.append(args)
            return 250000

    fake = type(sys)("pcbnew")
    fake.PCB_VIA = Via
    fake.F_Cu = 0
    saved = sys.modules.get("pcbnew")
    sys.modules["pcbnew"] = fake
    guard_state = (wx_guard._via_guard, wx_guard._via_calls)
    wx_guard._via_guard = False
    try:
        assert wx_guard.install_via_width_guard() is True
        before = wx_guard.via_width_calls()
        assert Via().GetWidth() == 250000 and calls == [(0,)]
        assert Via().GetWidth(31) == 250000
        assert wx_guard.via_width_calls() == before + 1
    finally:
        wx_guard._via_guard = guard_state[0]
        if saved is not None:
            sys.modules["pcbnew"] = saved
        else:
            sys.modules.pop("pcbnew", None)


def test_wx_asserts_opt_out(monkeypatch):
    monkeypatch.setenv(wx_guard.ENV, "1")
    monkeypatch.setattr(wx_guard, "_asserts_disabled", False)
    assert wx_guard.disable_wx_asserts() is False


def test_reply_shapes_store_is_isolated():
    assert os.environ[reply_shapes.ENV].endswith("shapes.json")
