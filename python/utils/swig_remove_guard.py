"""Keep ``BOARD_ITEM_CONTAINER.Remove`` from handing items to Python (MCP_ISSUES #45, #31, #5r).

KiCad 10's Python wrapper of ``BOARD_ITEM_CONTAINER.Remove`` (``BOARD``, ``FOOTPRINT``,
``PCB_GROUP``, ``PCB_TABLE`` all inherit it; no subclass overrides it) is
``RemoveNative(item)`` followed by ``item.thisown = 1``: Python now owns the C++ item.
Once the caller drops its reference, Python frees an object KiCad may still point at, and
from then on pcbnew hands back bare ``SwigPyObject`` objects in that process
(``GetFootprints``, ``FindFootprintByReference``, ``Pads()`` ...). In the server's worker
that broke every later call (#45); in a ``run_pcbnew_script`` child it broke the rest of
the script (#31).

:class:`RemoveGuard` replaces ``Remove`` on the class, while a user program runs, by a
detach that leaves ownership in C++ (``RemoveNative`` only): a removed item that is never
re-added is leaked, never freed under KiCad's feet; ``board.Add(item)`` still re-adds it.
It covers every container (board items, footprint pads and graphics, zones, groups).
``BOARD.Delete(item)`` (what ``remove_items`` uses) is left alone: KiCad deletes the item
itself and the wrapper is cleared. ``pause()`` restores KiCad's behaviour for code that
detaches and re-adds on purpose (the server's own commands called from a program).

Used by ``kicad_execute`` (``commands/code_mode.py``) and the ``run_pcbnew_script`` child
(``commands/pcbnew_script_child.py``). This module imports nothing from the server, so the
child can load it.
"""

from __future__ import annotations

import sys
from typing import Any


class RemoveGuard:
    """See the module docstring. ``count``: removals redirected so far."""

    def __init__(self) -> None:
        self.cls: Any = None
        self.original: Any = None
        self.paused_depth = 0
        self.count = 0

    def install(self) -> "RemoveGuard":
        pcbnew_module = sys.modules.get("pcbnew")
        cls = getattr(pcbnew_module, "BOARD_ITEM_CONTAINER", None) if pcbnew_module else None
        if self.cls is not None or not isinstance(cls, type) or "Remove" not in vars(cls):
            return self  # the pcbnew stub, or a build without the Python-level wrapper
        original = vars(cls)["Remove"]
        guard = self

        def Remove(container: Any, item: Any, *args: Any) -> Any:  # noqa: N802 - pcbnew name
            native = getattr(container, "RemoveNative", None)
            if guard.paused_depth or not callable(native):
                return original(container, item, *args)
            guard.count += 1
            return native(item, *args)

        Remove.__doc__ = (
            "Detach item from this container; ownership stays in KiCad (KiCad's Remove hands "
            "the item to Python, which frees it and corrupts SWIG typing, #45/#31). Delete "
            "items with kicad.remove_items(uuids=[...]) or board.Delete(item)."
        )
        self.cls = cls
        self.original = original
        cls.Remove = Remove
        return self

    def uninstall(self) -> None:
        if self.cls is not None:
            self.cls.Remove = self.original
            self.cls = None

    def pause(self) -> None:
        self.paused_depth += 1

    def resume(self) -> None:
        self.paused_depth = max(0, self.paused_depth - 1)

    def warning(self, where: str = "board.Remove()") -> str:
        """The reply warning for ``count`` redirected removals ('' when none)."""
        if not self.count:
            return ""
        return (
            f"{where} detached {self.count} item(s) with their ownership left in KiCad: "
            "KiCad's own Remove hands the item to Python, which frees it and corrupts the "
            "process's SWIG typing (MCP_ISSUES #45/#31). Delete items with "
            "kicad.remove_items(uuids=[...]) (kicad_execute) or board.Delete(item) instead."
        )
