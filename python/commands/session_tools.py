"""Session tools for Code Mode: project_brief, net_class, restore_state.

* ``project_brief`` (TOKEN_AUDIT start-up row): the design in about 1k tokens -- parts by kind,
  key ICs, blocks (schematic sheets), nets, net classes, rules, board size and copper, open
  DRC/ERC counts from the last runs -- so a new session need not read the design sources.
* ``net_class`` (MCP_ISSUES #108, wishlist "kicad.net_class(net)"): a net's effective class and
  its width, clearance, via and diff-pair values, resolved as KiCad does (regex or wildcard
  patterns, every matching class merged by priority: ``utils.netclass_match``, #72), so a
  program never touches a NETCLASS SWIG proxy (``FindNet(n).GetNetClass()`` hands back a bare
  ``SwigPyObject`` in KiCad 10 and corrupts the worker).
* ``restore_state`` (MCP_ISSUES #86, wishlist "restore_state(name)" / "Snapshot-safe revert"):
  write a saved state (a ``.kicad_pcb`` copy such as ``build/states/R3.kicad_pcb``, or a
  snapshot) over the project board and reload it. The copy itself is never opened, so the
  project's ``.kicad_pro`` / ``.kicad_dru`` stay the active rules.
"""

from __future__ import annotations

import collections
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils.file_io import write_bytes_atomic

logger = logging.getLogger("kicad_interface")

_PREFIX = re.compile(r"^([A-Za-z#]+)")
_KEY_IC_MIN_PADS = 8
_STATE_DIRS = ("build/states", "states", "build/state", "build")


def _fail(message: str, details: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details:
        out["errorDetails"] = details
    return out


def _mm(value: Any) -> float:
    return round(float(value) / 1e6, 3)


# --------------------------------------------------------------------------- #
# net_class
# --------------------------------------------------------------------------- #

_FIELD_NAMES = {
    "track_width": "trackWidth",
    "clearance": "clearance",
    "via_diameter": "viaDiameter",
    "via_drill": "viaDrill",
    "microvia_diameter": "uviaDiameter",
    "microvia_drill": "uviaDrill",
    "diff_pair_width": "diffPairWidth",
    "diff_pair_gap": "diffPairGap",
    "diff_pair_via_gap": "diffPairViaGap",
}
_NECK_RULE = re.compile(
    r'\(rule\s+"?mcp_neckdown_([^"\s)]+)"?(.*?)(?=\(rule\s|\Z)', re.DOTALL | re.IGNORECASE
)
_CONSTRAINT_MIN = re.compile(r"\(constraint\s+(track_width|clearance)\s+\(min\s+([0-9.]+)mm\)")


def _neck_down_rules(board_path: Optional[str]) -> Dict[str, Dict[str, float]]:
    """``set_neck_down`` rules of the project's ``.kicad_dru``: {class: {trackWidth, clearance}}."""
    if not board_path:
        return {}
    dru = os.path.splitext(board_path)[0] + ".kicad_dru"
    try:
        with open(dru, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return {}
    out: Dict[str, Dict[str, float]] = {}
    for m in _NECK_RULE.finditer(text):
        values = {
            ("trackWidth" if k == "track_width" else "clearance"): float(v)
            for k, v in _CONSTRAINT_MIN.findall(m.group(2))
        }
        if values:
            out[m.group(1)] = values
    return out


def net_class_info(board: Any, net: str, board_path: Optional[str] = None) -> Dict[str, Any]:
    """Effective class values of one net (mm), without touching NETCLASS proxies."""
    from utils.netclass_match import NetclassResolver

    resolver = NetclassResolver.from_board(board, board_path)
    return _net_class_entry(resolver, net, _neck_down_rules(board_path))


def _net_class_entry(resolver: Any, net: str, necks: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    names = resolver.class_names(net)
    values = resolver.rules_for(net)
    out: Dict[str, Any] = {
        "netClass": resolver.effective_name(net),
        "classes": names or ["Default"],
    }
    for field, key in _FIELD_NAMES.items():
        if values.get(field):
            out[key] = round(float(values[field]), 4)
    for name in names or ["Default"]:
        if name in necks:
            out["neckDown"] = {"netClass": name, **necks[name]}
            break
    return out


class SessionTools:
    """Handlers; ``iface`` is the KiCADInterface (current board, paths, reload)."""

    def __init__(self, iface: Any) -> None:
        self.iface = iface

    @property
    def board(self) -> Any:
        return getattr(self.iface, "board", None)

    def _board_path(self) -> Optional[str]:
        getter = getattr(self.iface, "_current_board_path", None)
        try:
            path = getter() if callable(getter) else None
        except Exception:
            path = None
        if not path and self.board is not None:
            try:
                path = self.board.GetFileName() or None
            except Exception:
                path = None
        return path

    # -- net_class ---------------------------------------------------------- #

    def net_class(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded", "open_project or open_board first")
        nets = params.get("nets")
        if isinstance(nets, str):
            nets = [nets]
        single = params.get("net")
        wanted: List[str] = ([single] if single else []) + [n for n in nets or [] if n]
        if not wanted:
            return _fail("net (or nets) is required")
        from utils.netclass_match import NetclassResolver

        path = self._board_path()
        resolver = NetclassResolver.from_board(board, path)
        necks = _neck_down_rules(path)
        try:
            known = set(board.GetNetInfo().NetsByName().keys())
        except Exception:
            known = set()
        entries: Dict[str, Any] = {}
        unknown: List[str] = []
        for net in dict.fromkeys(str(n) for n in wanted):
            if known and net not in known:
                unknown.append(net)
            entries[net] = _net_class_entry(resolver, net, necks)
        result: Dict[str, Any] = {"success": True, "source": resolver.source}
        if len(entries) == 1 and not nets:
            net, entry = next(iter(entries.items()))
            result.update({"net": net, **entry})
            result["message"] = (
                f"{net}: class {entry['netClass']}, width {entry.get('trackWidth')} mm, "
                f"clearance {entry.get('clearance')} mm, via {entry.get('viaDiameter')}/"
                f"{entry.get('viaDrill')} mm"
            )
        else:
            result["nets"] = entries
            result["message"] = f"Net classes of {len(entries)} net(s)"
        if unknown:
            result["warnings"] = [
                f"not a net of the board (resolved by name only): {', '.join(unknown[:10])}"
            ]
        return result

    # -- project_brief ------------------------------------------------------ #

    def project_brief(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands.project_status import build_project_status
        from utils.rule_fingerprint import fingerprint_line, rule_fingerprint

        board = self.board
        board_path = params.get("boardPath") or self._board_path()
        project_path = params.get("projectPath")
        try:
            limit = max(1, int(params.get("limit", 12)))
        except (TypeError, ValueError):
            limit = 12
        if board is None and not (board_path or project_path):
            return _fail("No project is open", "open_project first, or pass projectPath")
        lines: List[str] = []
        data: Dict[str, Any] = {}
        status: Dict[str, Any] = {}
        try:
            dirty = None
            dirty_fn = getattr(self.iface, "_dirty_state", None)
            if callable(dirty_fn) and board_path:
                dirty = dirty_fn(board_path)
            status = build_project_status(project_path, board_path, board, dirty)
        except Exception as exc:
            logger.debug(f"project_brief: project_status failed: {exc}")
        files = status.get("project") or {}
        name = os.path.splitext(os.path.basename(files.get("project") or board_path or "?"))[0]
        lines.append(f"Project {name}: {files.get('project') or board_path}")
        sch = status.get("schematic") or {}
        if sch:
            lines.append(
                f"Schematic: {sch.get('sheets')} sheets, {sch.get('components')} parts"
                + (f", {sch.get('dnp')} DNP" if sch.get("dnp") else "")
                + (f", {sch.get('unannotated')} unannotated" if sch.get("unannotated") else "")
            )
        if board is not None:
            lines.extend(self._board_lines(board, board_path, limit, data))
        if board_path:
            fp = rule_fingerprint(board_path, board)
            lines.append("Rules: " + fingerprint_line(fp).split(" | rules: ", 1)[-1])
            data["rules"] = {
                k: fp.get(k)
                for k in (
                    "minTrackMm",
                    "minViaMm",
                    "minDrillMm",
                    "minClearanceMm",
                    "netclasses",
                    "druRules",
                )
            }
        for key, label in (("lastDrc", "DRC"), ("lastErc", "ERC")):
            last = status.get(key)
            if isinstance(last, dict):
                sev = last.get("by_severity") or {}
                types = sorted((last.get("by_type") or {}).items(), key=lambda kv: -kv[1])[:4]
                lines.append(
                    f"{label} (last run {last.get('ranAt')}): {sev.get('error', 0)} errors, "
                    f"{sev.get('warning', 0)} warnings; " + ", ".join(f"{t} {n}" for t, n in types)
                )
                data[key] = {"errors": sev.get("error", 0), "warnings": sev.get("warning", 0)}
            else:
                lines.append(f"{label}: no cached run (run_{label.lower()})")
        parity = status.get("parity")
        if isinstance(parity, dict) and not parity.get("ok", True):
            lines.append(
                f"Parity: {len(parity.get('missingOnBoard') or [])} missing on board, "
                f"{len(parity.get('missingInSchematic') or [])} board-only"
            )
        dirty_info = status.get("dirty")
        if isinstance(dirty_info, dict) and dirty_info.get("dirty"):
            lines.append("Board in memory: UNSAVED edits")
        return {
            "success": True,
            "message": f"Brief of {name}",
            "text": "\n".join(lines),
            "lines": lines,
            **data,
        }

    def _board_lines(
        self, board: Any, board_path: Optional[str], limit: int, data: Dict[str, Any]
    ) -> List[str]:
        lines: List[str] = []
        prefixes: collections.Counter = collections.Counter()
        blocks: collections.Counter = collections.Counter()
        ics: List[Tuple[int, str, str]] = []
        fps = list(board.GetFootprints())
        for fp in fps:
            ref = fp.GetReference()
            m = _PREFIX.match(ref)
            prefixes[m.group(1) if m else "?"] += 1
            try:
                sheet = fp.GetSheetname() or "/"
            except Exception:
                sheet = "?"
            blocks[sheet.strip("/") or "root"] += 1
            try:
                pads = int(fp.GetPadCount())
            except Exception:
                pads = 0
            if pads >= _KEY_IC_MIN_PADS and (m and m.group(1) in ("U", "IC", "J", "Q", "Y", "X")):
                ics.append((pads, ref, fp.GetValue()))
        lines.append(
            f"Parts on board: {len(fps)} ("
            + ", ".join(f"{p} {n}" for p, n in prefixes.most_common(limit))
            + ")"
        )
        ics.sort(key=lambda t: (-t[0], t[1]))
        if ics:
            lines.append(
                "Key parts: "
                + ", ".join(f"{ref} {value} ({pads})" for pads, ref, value in ics[:limit])
            )
        if len(blocks) > 1:
            lines.append(
                f"Blocks ({len(blocks)} sheets): "
                + ", ".join(f"{b} {n}" for b, n in blocks.most_common(limit))
            )
        data["parts"] = len(fps)
        data["partsByPrefix"] = dict(prefixes.most_common(limit))
        try:
            nets = [n for n in board.GetNetInfo().NetsByName().keys() if str(n)]
        except Exception:
            nets = []
        from utils.netclass_match import NetclassResolver

        resolver = NetclassResolver.from_board(board, board_path)
        per_class: collections.Counter = collections.Counter(
            resolver.effective_name(str(n)) for n in nets
        )
        data["nets"] = len(nets)
        lines.append(f"Nets: {len(nets)}")
        class_bits = []
        for cname, values in sorted(resolver.classes.items(), key=lambda kv: kv[0] != "Default"):
            class_bits.append(
                f"{cname} w{values.get('track_width', '?')}/c{values.get('clearance', '?')}"
                f"/via{values.get('via_diameter', '?')}:{values.get('via_drill', '?')}"
                f" ({per_class.get(cname, 0)} nets)"
            )
        if class_bits:
            lines.append("Net classes: " + "; ".join(class_bits[:limit]))
        data["netClasses"] = {k: per_class.get(k, 0) for k in resolver.classes}
        try:
            box = board.GetBoardEdgesBoundingBox()
            size = (_mm(box.GetWidth()), _mm(box.GetHeight()))
        except Exception:
            size = None
        try:
            copper = board.GetCopperLayerCount()
        except Exception:
            copper = None
        tracks = vias = 0
        length = 0.0
        for t in board.GetTracks():
            if t.GetClass() == "PCB_VIA":
                vias += 1
            else:
                tracks += 1
                try:
                    length += float(t.GetLength())
                except Exception:
                    pass
        try:
            zones = board.GetAreaCount()
        except Exception:
            zones = 0
        unrouted = None
        try:
            board.BuildConnectivity()
            unrouted = int(board.GetConnectivity().GetUnconnectedCount(False))
        except Exception:
            pass
        lines.append(f"Board: {size[0]} x {size[1]} mm, " if size else "Board: ")
        lines[-1] += (
            f"{copper} copper layers, {tracks} tracks ({round(length / 1e6)} mm), {vias} vias, "
            f"{zones} zones" + (f", {unrouted} unrouted" if unrouted is not None else "")
        )
        data["board"] = {
            "sizeMm": list(size) if size else None,
            "copperLayers": copper,
            "tracks": tracks,
            "vias": vias,
            "zones": zones,
            "unrouted": unrouted,
        }
        return lines

    # -- restore_state ------------------------------------------------------ #

    def _resolve_state(self, name: str, project_dir: Path, board_name: str) -> Tuple[Path, str]:
        """(state board file, how it was found); raises LookupError with the candidates."""
        raw = Path(os.path.expanduser(name))
        candidates: List[Path] = []
        if raw.is_absolute():
            candidates.append(raw)
        else:
            candidates.append(project_dir / raw)
            for folder in _STATE_DIRS:
                candidates.append(project_dir / folder / raw)
        for cand in list(candidates):
            if cand.suffix.lower() != ".kicad_pcb":
                candidates.append(cand.with_name(cand.name + ".kicad_pcb"))
        for cand in candidates:
            if cand.is_file() and cand.suffix.lower() == ".kicad_pcb":
                return cand.resolve(), "file"
            if cand.is_dir() and (cand / board_name).is_file():
                return (cand / board_name).resolve(), "folder"
        try:
            from commands.snapshots import find_snapshot

            snap = find_snapshot(project_dir, name)
            board_file = Path(snap["path"]) / board_name
            if board_file.is_file():
                return board_file.resolve(), f"snapshot {snap['id']}"
        except (LookupError, ValueError, KeyError, OSError):
            pass
        known: List[str] = []
        for folder in _STATE_DIRS[:2]:
            base = project_dir / folder
            if base.is_dir():
                known += [p.stem for p in sorted(base.glob("*.kicad_pcb"))][:15]
        raise LookupError(
            f"No state '{name}': not a .kicad_pcb path, a state in "
            f"{', '.join(_STATE_DIRS[:2])}, or a snapshot id/label"
            + (f". States: {', '.join(known)}" if known else "")
        )

    def restore_state(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name") or params.get("state")
        if not name:
            return _fail("name is required (a state .kicad_pcb, its name, or a snapshot id)")
        board_path = params.get("boardPath") or self._board_path()
        if not board_path:
            return _fail("No project board", "open_project first, or pass boardPath")
        target = Path(board_path).resolve()
        project_dir = target.parent
        if not (project_dir / (target.stem + ".kicad_pro")).is_file():
            return _fail(
                f"{target.name} has no .kicad_pro next to it: it is not a project board",
                "restore_state writes a state over the PROJECT board; pass boardPath = the "
                "project's .kicad_pcb (the board currently open may itself be a copy)",
            )
        try:
            source, how = self._resolve_state(str(name), project_dir, target.name)
        except LookupError as exc:
            return _fail(str(exc))
        if os.path.normcase(str(source)) == os.path.normcase(str(target)):
            return _fail(f"{source.name} is the project board itself; nothing to restore")
        dry = bool(params.get("dryRun"))
        current = self._board_path()
        loaded_is_target = bool(current) and os.path.normcase(
            str(Path(current).resolve())
        ) == os.path.normcase(str(target))
        if loaded_is_target and not dry and not params.get("force"):
            dirty_fn: Optional[Callable[[str], Dict[str, Any]]] = getattr(
                self.iface, "_dirty_state", None
            )
            dirty = dirty_fn(str(target)) if callable(dirty_fn) else {}
            if dirty.get("dirty"):
                return _fail(
                    "The loaded board has unsaved in-memory changes that the restore would "
                    "discard. Save them (save_board) or pass force=true.",
                )
        from utils.rule_fingerprint import fingerprint_line, rule_fingerprint

        rules = fingerprint_line(rule_fingerprint(str(target)))
        result: Dict[str, Any] = {
            "success": True,
            "dryRun": dry,
            "restoredFrom": str(source),
            "foundAs": how,
            "boardPath": str(target),
            "rules": rules,
        }
        if dry:
            result["message"] = f"Would write {source.name} over {target.name} ({how})"
            return result
        from commands.snapshots import create_snapshot

        safety = None
        if target.is_file():
            try:
                safety = create_snapshot(
                    project_dir,
                    [target.name],
                    label=f"before-restore-state-{Path(str(name)).stem}"[:60],
                    kind="safety",
                    tool="restore_state",
                )
            except Exception as exc:
                return _fail(f"Could not snapshot {target.name} before the restore: {exc}")
        try:
            write_bytes_atomic(target, source.read_bytes())
        except OSError as exc:
            return _fail(f"Could not write {target.name}: {exc}")
        result["safetySnapshot"] = safety["id"] if safety else None
        result["message"] = (
            f"Wrote {source.name} ({how}) over {target.name} and reloaded it; the project's "
            f"rules stay active. Previous board saved as snapshot {result['safetySnapshot']}."
        )
        if loaded_is_target:
            result["_boardFileWritten"] = {"mode": "disk", "path": str(target)}
            result["boardReloaded"] = True
        else:
            # The session is on another board (often the copy itself): open the project board.
            opener = getattr(self.iface, "_handle_open_board", None)
            opened = opener({"boardPath": str(target)}) if callable(opener) else None
            result["boardReloaded"] = bool(opened and opened.get("success"))
            if not result["boardReloaded"]:
                result.setdefault("warnings", []).append(
                    f"The state was written, but {target.name} could not be opened: "
                    + str((opened or {}).get("message"))
                )
            else:
                result["sessionBoardPath"] = str(target)
        return result


def session_routes(iface: Any) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    """Routes for KiCADInterface.command_routes."""
    tools = SessionTools(iface)
    return {
        "project_brief": tools.project_brief,
        "net_class": tools.net_class,
        "restore_state": tools.restore_state,
    }
