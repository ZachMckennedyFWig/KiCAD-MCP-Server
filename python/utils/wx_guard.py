"""Keep the worker from blocking on a modal wx dialog (MCP_ISSUES #112).

``via.GetWidth()`` without a layer (KiCad 10 vias are padstacks) fails a wxASSERT inside
pcbnew. In the worker the assert handler opens a modal dialog nobody can see or answer, so the
call never returns while it holds the GIL: the worker is wedged until restart_worker (checked on
KiCad 10.0.8 on an invisible desktop: the call hangs; after ``wx.DisableAsserts()`` it returns at
once). Two defences, both process-wide and installed when the worker builds its routes:

* :func:`disable_wx_asserts` turns wx assertions off. KiCad's wxPython links the same wx DLLs as
  ``_pcbnew``, so ``wx.DisableAsserts()`` reaches pcbnew's asserts too. No KiCad code relies on
  an assert dialog. ``KICAD_MCP_WX_ASSERTS=1`` keeps them (debugging).
* :func:`install_via_width_guard` makes ``PCB_VIA.GetWidth()`` without a layer return the width
  on the via's top layer (what a normal-mode padstack has on every layer) and counts the calls,
  so Code Mode can name the mistake in its reply even where wx is unavailable.

Public API (stable)::

    disable_wx_asserts() -> bool
    install_via_width_guard() -> bool
    via_width_calls() -> int       layer-less GetWidth() calls seen so far
    install() -> {"asserts": bool, "viaWidth": bool}
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, Dict

logger = logging.getLogger("kicad_interface")

ENV = "KICAD_MCP_WX_ASSERTS"

_asserts_disabled = False
_via_guard = False
_via_calls = 0


def disable_wx_asserts() -> bool:
    """``wx.DisableAsserts()`` once per process; False when wx is missing or opted out."""
    global _asserts_disabled
    if _asserts_disabled:
        return True
    if os.environ.get(ENV, "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    try:
        import wx  # type: ignore[import-not-found,import-untyped,unused-ignore]  # KiCad's bundled wxPython

        wx.DisableAsserts()
    except Exception as exc:
        logger.debug(f"wx asserts stay enabled: {exc}")
        return False
    _asserts_disabled = True
    return True


def via_width_calls() -> int:
    return _via_calls


def install_via_width_guard() -> bool:
    """Patch ``PCB_VIA.GetWidth`` so the layer-less form never reaches pcbnew's assert."""
    global _via_guard
    if _via_guard:
        return True
    pcbnew = sys.modules.get("pcbnew")
    if pcbnew is None:
        try:
            import pcbnew  # type: ignore[import-not-found,no-redef]
        except Exception:
            return False
    cls = getattr(pcbnew, "PCB_VIA", None)
    original = getattr(cls, "GetWidth", None)
    if not isinstance(cls, type) or original is None:
        return False  # no pcbnew (or a test double)

    def GetWidth(self: Any, *args: Any) -> Any:  # noqa: N802 - pcbnew's name
        global _via_calls
        if not args:
            _via_calls += 1
            try:
                layer = self.TopLayer()
            except Exception:
                layer = getattr(pcbnew, "F_Cu", 0)
            return original(self, layer)
        return original(self, *args)

    GetWidth.__doc__ = (
        "GetWidth(PCB_VIA self, PCB_LAYER_ID aLayer) -> int. Without a layer (KiCad 10 "
        "padstacks) the MCP worker returns the width on the via's top layer instead of "
        "asserting (MCP_ISSUES #112)."
    )
    GetWidth.__wrapped__ = original  # type: ignore[attr-defined]
    cls.GetWidth = GetWidth
    _via_guard = True
    return True


def install() -> Dict[str, bool]:
    return {"asserts": disable_wx_asserts(), "viaWidth": install_via_width_guard()}
