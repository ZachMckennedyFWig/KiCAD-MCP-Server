"""Per-project settings of the KiCad MCP that KiCad itself has no place for.

Stored next to the project as ``<project>.kicad_mcp.json`` (never inside ``.kicad_pro``, which
pcbnew rewrites). Keys in use:

- ``neckDown``: ``{"<net class>": {"width": mm, "clearance": mm, "withinMm": mm}}``. A net class
  whose width cannot land on fine-pitch pins narrows to ``width`` within ``withinMm`` of a pad.
  Written by ``create_netclass``/``set_neck_down``; read by both routers (Freerouting:
  ``router.neck_width_um``; the A* router: near pads).
- ``drcExclusions``: ``[{"type": ..., "refs": [...], "reason": ...}]``, accepted DRC findings.
- ``mechanical``: placement constraints (intentional overhangs, edge distances).
- ``fabPackage``: ``fab_package`` options saved for later runs; its ``crossBoardNets`` (net
  names/globs or connector ref groups) also names the cable nets of a panel for the routing
  tools and DRC summaries (``utils.board_outlines``).
- ``netTags``: ``{"<net or net class>": ["switching" | "keepShort", ...]}``, read by the A* router's
  length sanity check.

All functions are best-effort: a missing or unreadable file reads as empty settings.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

SUFFIX = ".kicad_mcp.json"


def settings_path(any_project_file: str) -> Optional[Path]:
    """The settings file of the project that ``any_project_file`` (.kicad_pcb/.kicad_pro/...)
    belongs to."""
    if not any_project_file:
        return None
    p = Path(any_project_file)
    return p.with_name(p.stem + SUFFIX)


def load(any_project_file: str) -> Dict[str, Any]:
    path = settings_path(any_project_file)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(any_project_file: str, data: Dict[str, Any]) -> Optional[str]:
    """Writes the settings atomically; returns the path written."""
    path = settings_path(any_project_file)
    if path is None:
        return None
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return str(path)


def update(any_project_file: str, key: str, value: Any) -> Optional[str]:
    data = load(any_project_file)
    data[key] = value
    return save(any_project_file, data)


def neck_down(any_project_file: str) -> Dict[str, Dict[str, float]]:
    """``{"<net class>": {"width", "clearance", "withinMm"}}`` (mm)."""
    value = load(any_project_file).get("neckDown", {})
    return value if isinstance(value, dict) else {}


def net_tags(any_project_file: str) -> Dict[str, list]:
    """``{"<net or net class>": ["switching", "keepShort", ...]}`` (key ``netTags``).

    Read by ``route_connection`` for its length sanity check: ``keepShort`` refuses routes longer
    than 2x the straight distance, ``switching`` refuses beyond 1.5x and warns about vias.
    """
    value = load(any_project_file).get("netTags", {})
    if not isinstance(value, dict):
        return {}
    return {
        str(k): [str(t) for t in v] if isinstance(v, list) else [str(v)]
        for k, v in value.items()
        if v
    }


def cross_board_nets(any_project_file: str) -> list:
    """The ``crossBoardNets`` items ``fab_package`` saved (``fabPackage.crossBoardNets``): net
    names/globs or connector ref groups such as ``["J701", "J801"]``."""
    fab = load(any_project_file).get("fabPackage")
    value = fab.get("crossBoardNets") if isinstance(fab, dict) else None
    return list(value) if isinstance(value, list) else []
