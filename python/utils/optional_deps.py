"""Optional third-party packages: one check, in the dispatcher, with one install hint."""

from __future__ import annotations

import importlib
from typing import Any, Dict, Optional, Tuple

#: Commands that cannot run (or would silently run degraded) without shapely.
NEEDS_SHAPELY = frozenset(
    {
        "plan_escapes",
        "audit_escapes",
        "complete_opens",
        "resolve_boxed_pins",
        "apply_escape_template",
        "resolve_hotspot",
        "repair_slivers",
        "check_current",
        "add_parallel_vias",
        "power_corridors",
        "power_finish",
        "placement_probe",
        "relocate_part",
        "nudge",
    }
)

#: Other commands with optional packages: command -> ((import name, pip name), ...).
NEEDS_PACKAGES: Dict[str, Tuple[Tuple[str, str], ...]] = {
    # Screenshot analysis of JLC's placement preview (MCP_ISSUES #137).
    "audit_jlc_preview": (("numpy", "numpy"), ("PIL", "Pillow")),
}


def refuse_missing_package(command: str) -> Optional[Dict[str, Any]]:
    """A failure reply (nothing was changed) when ``command`` needs a missing package."""
    needs = (("shapely", "shapely"),) if command in NEEDS_SHAPELY else NEEDS_PACKAGES.get(command)
    if not needs:
        return None
    for module, pip_name in needs:
        try:
            importlib.import_module(module)
        except ImportError as exc:
            return {
                "success": False,
                "message": f"{command} needs {pip_name}: pip install {pip_name}",
                "errorDetails": str(exc),
            }
    return None
