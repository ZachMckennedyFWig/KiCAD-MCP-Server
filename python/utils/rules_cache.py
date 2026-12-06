"""Invalidate cached design rules after a rule change (MCP_ISSUES #120).

``create_netclass`` (Default clearance 0.15 -> 0.10, persisted and applied in memory) still left
route_connection's exact re-check rejecting "gap 0.1238 < 0.15" against a Default-class pad until
restart_worker. Two caches held the old value:

* pcbnew's: every net keeps a pointer to its effective net class (refreshed only by
  ``BOARD.SynchronizeNetsAndNetClasses``), ``NET_SETTINGS`` caches composite classes
  (``ClearAllCaches``), and the board's DRC engine -- which answers
  ``BOARD_CONNECTED_ITEM.GetOwnClearance(layer)`` -- keeps the rules it was built with. The
  engine is not reachable from SWIG (checked on KiCad 10.0.8: setting the Default clearance and
  synchronising leaves ``GetOwnClearance`` at the old value); only a reload rebuilds it.
* ours: anything keyed on the rules (``utils.clearance_model``, ``copper_geometry.Rules`` are
  rebuilt per call, but a long-lived consumer may hold one).

:func:`invalidate` refreshes what can be refreshed and marks the board's rule engine stale;
:func:`engine_stale` then tells ``clearance_model.own_clearance_mm`` to stop trusting
``GetOwnClearance`` and use the item's local overrides only (the net-class and ``.kicad_dru``
clearances come from the project files, which are current). A board loaded afterwards
(open_board, reload, revert) has a fresh engine and is not stale.

Public API (stable)::

    RULE_COMMANDS: commands that change design rules (the dispatcher calls invalidate after them)
    invalidate(board, reason="") -> {"generation", "synced", "cachesCleared"}
    engine_stale(board) -> bool
    generation() -> int        bumps on every invalidate; consumers may key caches on it
    add_listener(fn)           fn(board) is called by invalidate (other modules' caches)
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List

logger = logging.getLogger("kicad_interface")

#: Commands after which cached rules are out of date.
RULE_COMMANDS = frozenset(
    {
        "create_netclass",
        "assign_net_to_class",
        "set_board_rules",
        "set_design_rules",
        "set_neck_down",
        "add_drc_rule",
        "remove_drc_rule",
        "set_voltage_clearance_rules",
    }
)

_generation = 0
# C++ address of each BOARD whose DRC engine predates a rule change -> the board object (kept so
# the address cannot be reused by another board while the entry lives; replaced boards drop out
# when a newer one is invalidated or :func:`forget` runs).
_stale: Dict[int, Any] = {}
_listeners: List[Callable[[Any], None]] = []


def _address(board: Any) -> int:
    try:
        return int(board.this)
    except Exception:
        return id(board)


def generation() -> int:
    return _generation


def add_listener(fn: Callable[[Any], None]) -> None:
    """Call ``fn(board)`` on every :func:`invalidate` (a cache of another module)."""
    if fn not in _listeners:
        _listeners.append(fn)


def invalidate(board: Any, reason: str = "") -> Dict[str, Any]:
    """Refresh pcbnew's net-class caches and mark the board's rule engine stale."""
    global _generation
    _generation += 1
    out: Dict[str, Any] = {"generation": _generation, "synced": False, "cachesCleared": False}
    if board is None:
        return out
    try:
        board.GetDesignSettings().m_NetSettings.ClearAllCaches()
        out["cachesCleared"] = True
    except Exception as exc:
        logger.debug(f"rules_cache: ClearAllCaches failed: {exc}")
    try:
        board.SynchronizeNetsAndNetClasses(False)
        out["synced"] = True
    except Exception as exc:
        logger.debug(f"rules_cache: SynchronizeNetsAndNetClasses failed: {exc}")
    # Only the newest board matters; dropping the others frees replaced boards.
    _stale.clear()
    _stale[_address(board)] = board
    for fn in list(_listeners):
        try:
            fn(board)
        except Exception as exc:
            logger.debug(f"rules_cache listener failed: {exc}")
    if reason:
        logger.info(f"rules_cache: invalidated after {reason} (generation {_generation})")
    return out


def engine_stale(board: Any) -> bool:
    """True when ``board``'s DRC engine still holds rules from before a rule change."""
    if board is None or not _stale:
        return False
    return _address(board) in _stale


def forget(board: Any = None) -> None:
    """Drop the stale mark (a board reloaded from disk has a fresh engine)."""
    if board is None:
        _stale.clear()
    else:
        _stale.pop(_address(board), None)


def after_rule_change(iface: Any, command: str, result: Any) -> None:
    """Dispatcher hook: invalidate after a successful :data:`RULE_COMMANDS` call."""
    if command not in RULE_COMMANDS:
        return
    if isinstance(result, dict) and result.get("success") is False:
        return
    board = getattr(iface, "board", None)
    if board is None:
        return
    invalidate(board, command)
