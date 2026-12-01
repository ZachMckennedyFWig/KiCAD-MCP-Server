"""Refuse disk-reading jobs while the loaded board has edits that exist only in memory.

The worker keeps one board in memory and normally saves it after every change, so the
``.kicad_pcb`` on disk matches it. Two things break that: ``kicad_execute`` with
``save:false`` (the program's edits stay in memory on purpose), and an auto-save that was
refused because the file changed on disk (``memChangesUnsaved``, see ``is_dirty``).
Commands that read the board *file* (kicad-cli DRC and exports, the fab package) then run
on the saved state without those edits, and autoroute's job result, written back over
the file later, can drop them or the external change. MCP_ISSUES #36: a ``save:false``
rip-up followed by autoroute routed the saved board, and the user only got a warning
after the fact.

Now such a command is refused while the board holds unsaved edits, unless the caller
says what to do:

* ``saveFirst: true``  save the board first (the guarded auto-save: refused if the file
  changed on disk), then run;
* ``allowStale: true`` run on the saved file anyway (the reply carries a warning).

The dispatcher (``utils/call_options.py``) applies the guard to every call, including the
ones a ``kicad_execute`` program makes; Code Mode handles its own deferred save
(``commands/code_mode.py``). The TypeScript server adds the two parameters to the same
tools (``src/stale-board.ts``; tests/test_stale_board_guard.py keeps the lists equal).

The other direction (MCP_ISSUES #5n): when the board *file* changed on disk since it was
loaded (KiCad saved it, a script rewrote it, git checked out another version), replies of
the tools that read or write the board say so (``boardFileChanged`` and a warning,
``add_disk_change_note``); a ``stat`` per call, the file is hashed only when its mtime or
size moved.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ALLOW_STALE_PARAM = "allowStale"
SAVE_FIRST_PARAM = "saveFirst"

# Commands that read the board file from disk (kicad-cli, or a copy staged for a job) and
# can run for minutes. refill_zones and export_dsn are not here: they save or use the board
# in memory themselves.
STALE_GUARDED_COMMANDS = frozenset(
    {
        "autoroute",
        "run_drc",
        "get_drc_violations",
        "fab_package",
        "export_gerbers",
        "export_gerber_single",
        "export_drill",
        "export_pos",
        "export_3d_cli",
        "export_gencad",
        "export_ipc2581",
        "export_ipcd356",
        "export_odb",
        "export_pcb_dxf",
        "export_pcb_pdf",
        "export_pcb_svg",
    }
)

_BOARD_PATH_PARAMS = ("boardPath", "pcbPath")


def _normalize(path: Any) -> Optional[str]:
    if not path:
        return None
    try:
        return os.path.normcase(str(Path(str(path)).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def unsaved_edits(iface: Any) -> Optional[Dict[str, Any]]:
    """What is unsaved about the loaded board, or None when memory and disk agree.

    Based on the dispatcher's own record of the last save (``_last_auto_save_status``),
    which is also what ``is_dirty`` reports. A board owned by a live KiCad over IPC is
    KiCad's to save, so it is never reported here.
    """
    if getattr(iface, "session_backend", None) == "ipc":
        return None
    board = getattr(iface, "board", None)
    if board is None:
        return None
    status = getattr(iface, "_last_auto_save_status", None) or {}
    if not isinstance(status, dict) or not status.get("memChangesUnsaved"):
        return None
    if status.get("diskChangedExternally"):
        reason = (
            "an auto-save was refused because the board file changed on disk, so the loaded "
            "board's edits were never written"
        )
    elif status.get("skipped"):
        reason = f"the loaded board's last edits were not saved ({status['skipped']})"
    else:
        reason = str(status.get("warning") or "the loaded board's last edits were not saved")
    path = status.get("boardPath")
    if not path:
        try:
            path = board.GetFileName()
        except Exception:
            path = None
    return {
        "reason": reason,
        "boardPath": path,
        "diskChangedExternally": bool(status.get("diskChangedExternally")),
    }


def _targets_other_board(iface: Any, params: Dict[str, Any]) -> bool:
    """True when the call names a board file other than the loaded one."""
    for key in _BOARD_PATH_PARAMS:
        other = params.get(key)
        if not other:
            continue
        current = None
        try:
            board = getattr(iface, "board", None)
            current = board.GetFileName() if board is not None else None
        except Exception:
            current = None
        if not current or _normalize(other) != _normalize(current):
            return True
    return False


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return value is True


def check(
    iface: Any,
    command: str,
    params: Dict[str, Any],
    allow_stale: Any = False,
    save_first: Any = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(refusal, note)``: a failure reply to return instead of running, or a warning.

    With ``save_first`` the board is saved here (through ``iface._auto_save_board``);
    the note then says so.
    """
    if command not in STALE_GUARDED_COMMANDS:
        return None, None
    if _targets_other_board(iface, params):
        return None, None  # another board: the board-switch logic decides (_BOARD_PATH_COMMANDS)
    unsaved = unsaved_edits(iface)
    if unsaved is None:
        return None, None

    if _flag(save_first):
        try:
            status = iface._auto_save_board()
        except Exception as exc:  # pragma: no cover - defensive
            status = {"saved": False, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(status, dict) and status.get("saved") and not status.get("deferred"):
            try:
                iface._last_auto_save_status = status
            except Exception:
                pass
            return None, f"saveFirst: saved the board before {command} ({unsaved['reason']})"
        why = ""
        if isinstance(status, dict):
            why = str(
                status.get("warning")
                or status.get("error")
                or status.get("skipped")
                or ("the save is deferred inside kicad_execute" if status.get("deferred") else "")
            )
        return (
            {
                "success": False,
                "message": f"{command} not started: saveFirst could not save the board",
                "errorDetails": (
                    f"{why or 'the save failed'}. The board file on disk does not hold the "
                    f"loaded board's edits ({unsaved['reason']}). Reload the board "
                    "(discard_or_reload) to work from the file, or pass allowStale:true to "
                    "run on the saved file anyway."
                ),
                "staleBoard": {**unsaved, "saveStatus": status},
            },
            None,
        )

    if _flag(allow_stale):
        return None, (
            f"allowStale: {command} ran on the board file on disk, without the loaded board's "
            f"unsaved edits ({unsaved['reason']})"
        )

    return (
        {
            "success": False,
            "message": (
                f"{command} not started: the loaded board has unsaved edits and {command} "
                "reads the board file from disk"
            ),
            "errorDetails": (
                f"{unsaved['reason'][0].upper()}{unsaved['reason'][1:]}. {command} would run on "
                "the saved file without them (and a job result written back later could "
                "overwrite them). Call again with saveFirst:true to save the board first, or "
                "allowStale:true to run on the saved file anyway. save_board saves the edits; "
                "discard_or_reload drops them."
            ),
            "staleBoard": unsaved,
        },
        None,
    )


# --------------------------------------------------------------------------- #
# The board file changed on disk since it was loaded (MCP_ISSUES #5n)
# --------------------------------------------------------------------------- #

#: Tool categories (``schemas/tool_categories.json``) whose tools read or write the board.
BOARD_CATEGORIES = frozenset(
    {
        "board",
        "component",
        "drc",
        "routing",
        "board_repair",
        "inspection",
        "finishing",
        "autoroute",
        "routing_workflows",
        "placement",
        "panelization",
        "export",
    }
)
#: Commands that load, save or report the board's file state themselves.
_NO_DISK_NOTE = frozenset(
    {
        "open_project",
        "create_project",
        "open_board",
        "reload_board",
        "close_project",
        "save_project",
        "save_board",
        "save_as",
        "discard_or_reload",
        "is_dirty",
        "project_status",
        "kicad_search",
    }
)
#: Board tools filed under other categories (project, footprint).
_BOARD_TOOLS_ELSEWHERE = frozenset(
    {
        "place_component",
        "move_component",
        "batch_move_components",
        "add_net",
        "route_trace",
        "get_board_info",
        "set_board_size",
        "add_board_outline",
        "replace_board_outline",
        "clear_board_outline",
        "get_component_geometry",
        "add_component_3d_model",
    }
)
_NOT_BOARD = re.compile(r"(^|_)(sch|schematic|netlist|bom)(_|$)")
_CATEGORIES_PATH = Path(__file__).resolve().parent.parent / "schemas" / "tool_categories.json"
_board_tools: Optional[frozenset] = None


def _category_board_tools() -> frozenset:
    global _board_tools
    if _board_tools is None:
        names = set()
        try:
            data = json.loads(_CATEGORIES_PATH.read_text(encoding="utf-8"))
            for cat in data.get("categories") or []:
                if cat.get("name") in BOARD_CATEGORIES:
                    names.update(str(t) for t in cat.get("tools") or [])
        except (OSError, ValueError, AttributeError):
            pass
        _board_tools = frozenset(names)
    return _board_tools


def is_board_command(command: str, mutating: Any = ()) -> bool:
    """Does *command* read or write the loaded board (so a changed board file matters)?"""
    if command in _NO_DISK_NOTE or _NOT_BOARD.search(command):
        return False
    return (
        command in mutating
        or command in STALE_GUARDED_COMMANDS
        or command == "kicad_execute"
        or command in _BOARD_TOOLS_ELSEWHERE
        or command in _category_board_tools()
    )


def disk_change(iface: Any) -> Optional[Dict[str, Any]]:
    """``{boardPath, loadedMtime, diskMtime}`` when the loaded board's file changed on disk
    since it was loaded (or last saved by this server), else None.

    Cheap: one ``stat``. The file is hashed only when its mtime or size differs from the
    recorded one, and a content-identical touch just refreshes the record (as the
    auto-save does). A file whose change was already reported is not hashed again.
    """
    if getattr(iface, "session_backend", None) == "ipc":
        return None
    expected = getattr(iface, "_board_disk_signature", None)
    if not expected:
        return None
    try:
        path = iface._current_board_path()
    except Exception:
        return None
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    sizes = getattr(iface, "_board_disk_size", None)
    if st.st_mtime_ns == expected[0]:
        if sizes is None or sizes[0] != expected:
            iface._board_disk_size = (expected, st.st_size)  # first look since the record
            return None
        if sizes[1] == st.st_size:
            return None
    seen = getattr(iface, "_board_disk_change_seen", None)
    key = (path, st.st_mtime_ns, st.st_size)
    if seen and seen[0] == key:
        return seen[1]
    current = iface._disk_signature(path)
    if current is None:
        return None
    if current[1] == expected[1]:
        iface._board_disk_signature = current  # touched, same content
        iface._board_disk_size = (current, st.st_size)
        return None
    note = {
        "boardPath": path,
        "loadedMtime": _stamp(expected[0]),
        "diskMtime": _stamp(st.st_mtime_ns),
    }
    iface._board_disk_change_seen = (key, note)
    return note


def _stamp(mtime_ns: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime_ns / 1e9))


def add_disk_change_note(iface: Any, command: str, result: Any) -> None:
    """Warn in *result* when the loaded board's file changed on disk (#5n): the reply
    describes (or the command changed) the board in memory, not the file."""
    if not isinstance(result, dict) or not is_board_command(
        command, getattr(iface, "_BOARD_MUTATING_COMMANDS", ())
    ):
        return
    if getattr(iface, "_in_code_mode", False):
        return  # nested kicad_execute call: the program's own reply carries it
    auto = result.get("autoSave")
    if isinstance(auto, dict) and auto.get("diskChangedExternally"):
        return  # the refused auto-save already says so
    try:
        note = disk_change(iface)
    except Exception:  # pragma: no cover - a stat problem never breaks a reply
        return
    if note is None:
        return
    result["boardFileChanged"] = note
    text = (
        f"The board file changed on disk since it was loaded (file {note['diskMtime']}, "
        f"loaded {note['loadedMtime']}): this command used the board in memory. "
        "discard_or_reload (or open_project) loads the file; save_board overwrites it "
        "with the loaded board."
    )
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        warnings.append(text)
    elif warnings:
        result["warnings"] = [warnings, text]
    else:
        result["warnings"] = [text]
