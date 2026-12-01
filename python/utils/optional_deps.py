"""Optional third-party packages: one check, in the dispatcher, with one install hint."""

from __future__ import annotations

from typing import Any, Dict, Optional

#: Commands that cannot run (or would silently run degraded) without shapely.
NEEDS_SHAPELY = frozenset(
    {
        "plan_escapes",
        "complete_opens",
        "resolve_boxed_pins",
        "apply_escape_template",
        "resolve_hotspot",
        "repair_slivers",
        "check_current",
        "add_parallel_vias",
        "power_corridors",
        "power_finish",
    }
)


def refuse_missing_package(command: str) -> Optional[Dict[str, Any]]:
    """A failure reply (nothing was changed) when ``command`` needs a missing package."""
    if command not in NEEDS_SHAPELY:
        return None
    try:
        import shapely  # type: ignore[import-untyped]  # noqa: F401
    except ImportError as exc:
        return {
            "success": False,
            "message": f"{command} needs shapely: pip install shapely",
            "errorDetails": str(exc),
        }
    return None
