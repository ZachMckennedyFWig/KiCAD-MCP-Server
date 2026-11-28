"""General ``.kicad_pro`` guard around every command, with rotating snapshots.

Something rewrote a user's ``.kicad_pro`` from a fresh in-memory model (MCP_ISSUES Part 4 #14): all
custom net classes, their assignments and the board rules (min hole 0.2, min via 0.45) were gone,
and DRC reported 199 errors on correct vias. ``preserve_project_settings`` already restores
``net_settings`` around the board saves it wraps; this guard covers every command the worker runs:

1. Before the command: snapshot the ``.kicad_pro`` of the loaded board and of any project/board/
   schematic path in the parameters.
2. After it: if the file changed, copy the old version to ``<project>/.mcp-backups/`` (rotating,
   ``KEEP`` per project) and diff the protected sections:

   - ``net_settings`` classes / patterns / assignments: a command that is not a net-class writer
     must leave them unchanged; a writer (``create_netclass`` ...) may change them but may not
     *lose* a class.
   - ``board.design_settings.rules`` (min clearance, hole, via, ...): only the rule writers may
     change them.
   - ``text_variables``, ``sheets``, ``schematic.top_level_sheets``: may not be emptied.
   - top-level keys may not disappear.

   Anything lost is restored in the file (and the rules / net classes in the in-memory board, so
   the next auto-save does not clobber them again), and the reply gets a ``projectFileGuard`` note.

``project_file_history`` lists and restores the snapshots.
"""

from __future__ import annotations

import copy
import glob
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.project_settings_guard import write_project_json_atomic

logger = logging.getLogger("kicad_interface")

BACKUP_DIR = ".mcp-backups"
KEEP = 30
_SEP = "__"

# Commands allowed to change the net-class sections of net_settings.
NET_CLASS_WRITERS = {
    "create_netclass",
    "assign_net_to_class",
    "add_net",
    "set_net_color",
    "set_neck_down",
}
# Commands allowed to change board.design_settings.rules.
RULE_WRITERS = {"set_design_rules", "set_board_rules", "copy_stackup_from"}
# Commands that may rewrite the project file wholesale (restores, new projects): backed up only.
UNGUARDED = {
    "project_file_history",
    "restore_snapshot",
    "create_project",
    "save_as",
    "import_eagle_project",
    "import_pcb",
}
_NET_KEYS = ("classes", "netclass_patterns", "netclass_assignments")
_NO_EMPTY_PATHS = (("text_variables",), ("sheets",), ("schematic", "top_level_sheets"))


# --------------------------------------------------------------------------- pure logic


def _get(d: Any, path: Tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(d, dict) or key not in d:
            return None
        d = d[key]
    return d


def _set(d: Dict[str, Any], path: Tuple[str, ...], value: Any) -> None:
    for key in path[:-1]:
        if not isinstance(d.get(key), dict):
            d[key] = {}
        d = d[key]
    d[path[-1]] = value


def _class_names(net_settings: Any) -> List[str]:
    classes = (net_settings or {}).get("classes") or []
    return [str(c["name"]) for c in classes if isinstance(c, dict) and c.get("name")]


def _entries(net_settings: Any, key: str) -> List[str]:
    value = (net_settings or {}).get(key)
    if isinstance(value, dict):
        return [str(k) for k in value]
    if isinstance(value, list):
        return [json.dumps(v, sort_keys=True) for v in value]
    return []


def _net_settings_lost(before: Dict[str, Any], after: Dict[str, Any]) -> bool:
    """Whether a class, pattern or explicit assignment present before is gone after."""
    if set(_class_names(before)) - set(_class_names(after)):
        return True
    return any(
        set(_entries(before, key)) - set(_entries(after, key))
        for key in ("netclass_patterns", "netclass_assignments")
    )


def reconcile(
    before: Dict[str, Any], after: Dict[str, Any], command: str
) -> Tuple[Dict[str, Any], List[str]]:
    """Restore what ``command`` must not have changed. Returns (merged, restored sections)."""
    merged = copy.deepcopy(after)
    restored: List[str] = []
    if command in UNGUARDED:
        return merged, restored

    b_net, a_net = before.get("net_settings"), merged.get("net_settings")
    if isinstance(b_net, dict):
        if not isinstance(a_net, dict):
            merged["net_settings"] = copy.deepcopy(b_net)
            restored.append("net_settings")
        elif command not in NET_CLASS_WRITERS and _net_settings_lost(b_net, a_net):
            # Something lost classes / patterns / assignments: a rewrite from a model that
            # never loaded them. Put the three sections back as they were. Plain value
            # edits (KiCad's own save of a class it changed) are left alone.
            for key in _NET_KEYS:
                if key in b_net and a_net.get(key) != b_net.get(key):
                    a_net[key] = copy.deepcopy(b_net[key])
                    restored.append(f"net_settings.{key}")
        else:
            lost = [n for n in _class_names(b_net) if n not in _class_names(a_net)]
            if lost:
                classes = a_net.setdefault("classes", []) or []
                for cls in b_net.get("classes") or []:
                    if isinstance(cls, dict) and cls.get("name") in lost:
                        classes.append(copy.deepcopy(cls))
                a_net["classes"] = classes
                restored.append("net_settings.classes (" + ", ".join(lost) + ")")

    rules_path = ("board", "design_settings", "rules")
    b_rules = _get(before, rules_path)
    if (
        isinstance(b_rules, dict)
        and command not in RULE_WRITERS
        and _get(merged, rules_path) != b_rules
    ):
        _set(merged, rules_path, copy.deepcopy(b_rules))
        restored.append("board.design_settings.rules")

    for path in _NO_EMPTY_PATHS:
        b_val = _get(before, path)
        if b_val and not _get(merged, path):
            _set(merged, path, copy.deepcopy(b_val))
            restored.append(".".join(path))

    for key, value in before.items():
        if key not in merged:
            merged[key] = copy.deepcopy(value)
            restored.append(key)
    return merged, restored


def summarize_diff(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """Short description of what differs between two project dicts (for history listings)."""
    out: Dict[str, Any] = {}
    b_cls, a_cls = _class_names(before.get("net_settings")), _class_names(after.get("net_settings"))
    if b_cls != a_cls:
        out["netClasses"] = {
            "added": [c for c in a_cls if c not in b_cls],
            "removed": [c for c in b_cls if c not in a_cls],
        }
    for key in ("netclass_patterns", "netclass_assignments"):
        b = (before.get("net_settings") or {}).get(key) or []
        a = (after.get("net_settings") or {}).get(key) or []
        if b != a:
            out[key] = {"before": len(b), "after": len(a)}
    b_rules = _get(before, ("board", "design_settings", "rules")) or {}
    a_rules = _get(after, ("board", "design_settings", "rules")) or {}
    changed = sorted(k for k in set(b_rules) | set(a_rules) if b_rules.get(k) != a_rules.get(k))
    if changed:
        out["rules"] = {k: [b_rules.get(k), a_rules.get(k)] for k in changed[:12]}
    other = sorted(
        k
        for k in set(before) | set(after)
        if k not in ("net_settings", "board") and before.get(k) != after.get(k)
    )
    if other:
        out["otherSections"] = other
    return out


# --------------------------------------------------------------------------- files


def _read(path: str) -> Tuple[Optional[bytes], Optional[Dict[str, Any]]]:
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None, None
    try:
        data = json.loads(raw.decode("utf-8"))
        return raw, data if isinstance(data, dict) else None
    except (ValueError, UnicodeDecodeError):
        return raw, None


def backup_dir_for(pro_path: str) -> Path:
    return Path(pro_path).parent / BACKUP_DIR


def write_backup(pro_path: str, raw: bytes, label: str) -> Optional[str]:
    """Store ``raw`` as a snapshot of ``pro_path``; prune to ``KEEP``. Returns the path."""
    try:
        directory = backup_dir_for(pro_path)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)[:40]
        target = directory / f"{Path(pro_path).name}.{stamp}{_SEP}{safe}"
        n = 1
        while target.exists():
            target = directory / f"{Path(pro_path).name}.{stamp}-{n}{_SEP}{safe}"
            n += 1
        target.write_bytes(raw)
        prune_backups(pro_path)
        return str(target)
    except OSError as exc:
        logger.warning("Could not back up %s: %s", pro_path, exc)
        return None


def list_backups(pro_path: str) -> List[Path]:
    """Snapshots of ``pro_path``, newest first."""
    pattern = str(backup_dir_for(pro_path) / (glob.escape(Path(pro_path).name) + ".*"))
    files = [Path(p) for p in glob.glob(pattern)]
    files = [p for p in files if _SEP in p.name or p.name.count(".") >= 2]
    files.sort(key=lambda p: p.name, reverse=True)
    return files


def prune_backups(pro_path: str, keep: int = KEEP) -> None:
    for old in [p for p in list_backups(pro_path) if _SEP in p.name][keep:]:
        try:
            old.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------- guard


def _pro_for(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    p = Path(value)
    if p.suffix in (".kicad_pro", ".kicad_pcb", ".kicad_sch", ".kicad_prl"):
        pro = p.with_suffix(".kicad_pro")
        return str(pro.resolve()) if pro.is_file() else None
    if p.is_dir():
        pros = list(p.glob("*.kicad_pro"))
        return str(pros[0].resolve()) if len(pros) == 1 else None
    return None


class ProjectFileGuard:
    """Snapshot before / reconcile after one command. Never raises."""

    PARAM_KEYS = ("boardPath", "projectPath", "filename", "schematicPath", "project", "path")

    def __init__(self, iface: Any, command: str, params: Dict[str, Any]):
        self.iface = iface
        self.command = command
        self.snapshots: Dict[str, Tuple[bytes, Optional[Dict[str, Any]]]] = {}
        try:
            paths = set()
            board = getattr(iface, "board", None)
            if board is not None:
                try:
                    pro = _pro_for(board.GetFileName())
                    if pro:
                        paths.add(pro)
                except Exception:
                    pass
            for key in self.PARAM_KEYS:
                pro = _pro_for((params or {}).get(key))
                if pro:
                    paths.add(pro)
            for pro in paths:
                raw, data = _read(pro)
                if raw is not None:
                    self.snapshots[pro] = (raw, data)
        except Exception as exc:  # the guard must never break a command
            logger.debug("project file guard setup skipped: %s", exc)

    def finish(self, result: Any) -> Any:
        notes = []
        for pro, (raw_before, before) in self.snapshots.items():
            try:
                note = self._check(pro, raw_before, before)
                if note:
                    notes.append(note)
            except Exception as exc:
                logger.warning("project file guard failed for %s: %s", pro, exc)
        if notes and isinstance(result, dict):
            result["projectFileGuard"] = notes[0] if len(notes) == 1 else notes
            if any(n.get("restored") for n in notes):
                result.setdefault("warnings", []).append(
                    "The project file lost settings during this command; they were restored "
                    "(see projectFileGuard). project_file_history lists the snapshots."
                )
            elif any(n.get("lostButNotRestored") for n in notes):
                result.setdefault("warnings", []).append(
                    "The project file lost settings during this command (see "
                    "projectFileGuard); the previous version is in .mcp-backups/."
                )
        return result

    def _check(self, pro: str, raw_before: bytes, before: Optional[Dict[str, Any]]):
        raw_after, after = _read(pro)
        if raw_after == raw_before:
            return None
        if raw_after is None or after is None:
            # Deleted or unreadable: put the old file back.
            if before is not None and self.command not in UNGUARDED:
                backup = write_backup(pro, raw_after or b"", f"{self.command}-broken")
                with open(pro, "wb") as fh:
                    fh.write(raw_before)
                return {"file": pro, "restored": ["whole file (unreadable)"], "backup": backup}
            return None
        if before is None or before == after:
            return None
        backup = write_backup(pro, raw_before, self.command)
        merged, restored = reconcile(before, after, self.command)
        if not restored:
            return None  # a legitimate change; the old version is in the backup
        if getattr(self.iface, "session_backend", None) == "ipc":
            # The board is open in KiCad, which owns and may itself rewrite the project
            # file: report what looks lost instead of fighting the editor.
            return {
                "file": pro,
                "lostButNotRestored": restored,
                "backup": backup,
                "reason": "the project is open in KiCad (IPC session); restore it with "
                "project_file_history if the change was not yours",
            }
        write_project_json_atomic(pro, merged)
        logger.warning("%s: restored %s in %s", self.command, ", ".join(restored), pro)
        memory = self._push_to_memory(pro, merged, restored)
        note: Dict[str, Any] = {"file": pro, "restored": restored, "backup": backup}
        if memory:
            note["inMemory"] = memory
        return note

    def _push_to_memory(self, pro: str, merged: Dict[str, Any], restored: List[str]):
        """Re-apply restored rules / net classes to the loaded board of this project."""
        board = getattr(self.iface, "board", None)
        if board is None:
            return None
        try:
            if _pro_for(board.GetFileName()) != pro:
                return None
        except Exception:
            return None
        done = []
        try:
            if any(r.startswith("board.design_settings.rules") for r in restored):
                from commands.board_rules import apply_rules_to_board

                rules = _get(merged, ("board", "design_settings", "rules")) or {}
                apply_rules_to_board(board, rules)
                done.append("rules")
            if any(r.startswith("net_settings") for r in restored):
                from utils.project_netclasses import (
                    apply_net_classes_to_board,
                    load_project_net_classes,
                )

                settings = load_project_net_classes(pro)
                if settings:
                    apply_net_classes_to_board(board, settings)
                    done.append("net classes")
        except Exception as exc:
            logger.warning("could not re-apply restored settings in memory: %s", exc)
        return done or None


def guarded(iface: Any, command: str, params: Dict[str, Any], run) -> Any:
    """Run ``run()`` inside a guard (outermost call only)."""
    depth = getattr(iface, "_project_guard_depth", 0)
    if depth:
        return run()
    iface._project_guard_depth = 1
    try:
        guard = ProjectFileGuard(iface, command, params)
        result = run()
        return guard.finish(result)
    finally:
        iface._project_guard_depth = 0
