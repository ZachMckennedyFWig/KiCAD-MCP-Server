"""Generic summary-first view of a large reply, plus a file for the full data.

Tools whose result can grow with the design (a job's result, a fab package, a BOM report) go
through :func:`digest_reply`: every list longer than ``limit`` keeps its first ``limit`` items,
long strings are clipped, very wide dicts keep their first keys, and a ``truncatedLists`` map
records the original length of each shortened list by its path (``"changes.pads": 1420``). When
the full JSON is larger than ``inline_max_bytes`` it is written to a report file (see
:func:`write_report`) whose path the caller returns, so nothing is lost.

Report files go to ``<project dir>/.mcp-reports/`` when a project/board/schematic path is known,
else to ``~/.kicad-mcp/reports/``.
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("kicad_interface")

DEFAULT_LIMIT = 10
#: A full reply larger than this (bytes of compact JSON) is also written to a report file.
INLINE_MAX_BYTES = 20_000
MAX_STRING = 1_500
MAX_DICT_KEYS = 40
REPORT_DIRNAME = ".mcp-reports"

_PATH_KEYS = (
    "projectPath",
    "boardPath",
    "pcbPath",
    "schematicPath",
    "board",
    "schematic",
    "outputDir",
    "project",
    "path",
    "filePath",
)
_KICAD_SUFFIXES = (".kicad_pro", ".kicad_pcb", ".kicad_sch")


def json_size(value: Any) -> int:
    """Bytes of ``value`` as compact JSON (what the TS bridge sends)."""
    try:
        return len(json.dumps(value, separators=(",", ":"), default=str))
    except (TypeError, ValueError):
        return len(str(value))


def digest_value(
    value: Any,
    limit: int = DEFAULT_LIMIT,
    max_string: int = MAX_STRING,
    max_dict_keys: int = MAX_DICT_KEYS,
    max_depth: int = 12,
) -> Tuple[Any, Dict[str, int]]:
    """Return ``(shortened copy, {path: original length})`` of a JSON-like value.

    Lists longer than ``limit`` keep their first ``limit`` items; dicts with more than
    ``max_dict_keys`` keys keep their first keys; strings longer than ``max_string`` are clipped.
    Paths use dots for dict keys and ``[i]`` for list items (``"lines[0].refs"``).
    """
    truncated: Dict[str, int] = {}

    def walk(v: Any, path: str, depth: int) -> Any:
        if depth > max_depth:
            return v
        if isinstance(v, dict):
            items = list(v.items())
            if len(items) > max_dict_keys:
                truncated[path or "."] = len(items)
                items = items[:max_dict_keys]
            return {k: walk(val, f"{path}.{k}" if path else str(k), depth + 1) for k, val in items}
        if isinstance(v, (list, tuple)):
            seq = list(v)
            if len(seq) > limit:
                truncated[path or "."] = len(seq)
                seq = seq[:limit]
            return [walk(item, f"{path}[{i}]", depth + 1) for i, item in enumerate(seq)]
        if isinstance(v, str) and len(v) > max_string:
            return v[:max_string] + f"... ({len(v)} chars)"
        return v

    return walk(value, "", 0), truncated


def _project_dir_from(value: Any) -> Optional[Path]:
    """The project directory a path-like value points into, if it exists."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        p = Path(os.path.expanduser(value.strip()))
    except (TypeError, ValueError):
        return None
    if p.suffix.lower() in _KICAD_SUFFIXES:
        return p.parent if p.parent.is_dir() else None
    if p.is_dir():
        return p
    if p.parent.is_dir() and p.suffix:
        return p.parent
    return None


def find_project_dir(*sources: Any) -> Optional[Path]:
    """First project directory named by a path-ish key in any of ``sources`` (dicts or paths).

    KiCad files (``.kicad_pro/.kicad_pcb/.kicad_sch``) win over other paths.
    """
    candidates: List[Any] = []
    for src in sources:
        if isinstance(src, dict):
            candidates += [src.get(k) for k in _PATH_KEYS]
        else:
            candidates.append(src)
    kicad = [
        c
        for c in candidates
        if isinstance(c, str) and os.path.splitext(c)[1].lower() in _KICAD_SUFFIXES
    ]
    for cand in kicad + [c for c in candidates if c not in kicad]:
        found = _project_dir_from(cand)
        if found is not None:
            return found
    return None


def _user_report_dir() -> Path:
    return Path.home() / ".kicad-mcp" / "reports"


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "report"


def write_report(payload: Any, name: str, *hints: Any) -> Optional[str]:
    """Write ``payload`` as JSON to ``<project>/.mcp-reports/<name>-<time>.json``.

    ``hints`` are dicts (tool params, results) or paths used to find the project directory;
    without one (or when it is read-only) the file goes to ``~/.kicad-mcp/reports``.
    Returns the file path, or None when nothing could be written.
    """
    project = find_project_dir(*hints)
    dirs: List[Path] = []
    if project is not None:
        dirs.append(project / REPORT_DIRNAME)
    dirs.append(_user_report_dir())
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    text = json.dumps(payload, indent=1, default=str)
    for folder in dirs:
        path = folder / f"{_slug(name)}-{stamp}.json"
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            os.replace(tmp, path)
            return str(path)
        except OSError as exc:
            logger.debug(f"Cannot write report {path}: {exc}")
            try:
                tmp.unlink()
            except OSError:
                pass
    return None


def wants_full(params: Optional[Dict[str, Any]]) -> bool:
    return str((params or {}).get("detail", "")).lower() in ("full", "all")


def resolve_limit(params: Optional[Dict[str, Any]], default: int = DEFAULT_LIMIT) -> int:
    params = params or {}
    try:
        return max(0, int(params["limit"])) if params.get("limit") is not None else default
    except (TypeError, ValueError):
        return default


def digest_reply(
    result: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    name: str = "result",
    hints: Iterable[Any] = (),
    default_limit: int = DEFAULT_LIMIT,
    inline_max_bytes: int = INLINE_MAX_BYTES,
    keep: Iterable[str] = ("success", "message"),
) -> Dict[str, Any]:
    """Summary-first view of ``result`` for a tool reply.

    * ``detail: "full"`` returns ``result`` unchanged, except that a reply larger than
      ``inline_max_bytes`` is written to a report file and replaced by its digest plus
      ``fullResultFile`` (the MCP transport cannot carry arbitrarily large text well).
    * Otherwise every list is cut to ``limit`` (default ``default_limit``) items and
      ``truncatedLists`` says which lists were cut and how long they were. When anything was cut
      and the full reply is larger than ``inline_max_bytes``, it is written to a report file
      (``fullResultFile``).

    Keys in ``keep`` are copied verbatim (never shortened).
    """
    params = params or {}
    full_size = json_size(result)
    if wants_full(params) and full_size <= inline_max_bytes:
        return result
    limit = resolve_limit(params, default_limit)
    short, truncated = digest_value(result, limit)
    if not isinstance(short, dict):
        return result
    for key in keep:
        if key in result:
            short[key] = result[key]
    if not truncated and full_size <= inline_max_bytes:
        return result
    if truncated:
        short["truncatedLists"] = truncated
    if full_size > inline_max_bytes or truncated:
        if full_size > inline_max_bytes:
            path = write_report(result, name, params, result, *list(hints))
            if path:
                short["fullResultFile"] = path
        short["detailHint"] = (
            "Lists are cut to the first "
            f"{limit} items (truncatedLists has the full lengths). "
            + (
                "The full result is in fullResultFile."
                if short.get("fullResultFile")
                else "Pass detail:'full' or a larger limit for more."
            )
        )
    return short
