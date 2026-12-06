"""Reply shapes of operations for ``kicad_search(names, detail="shape")`` (TOKEN_AUDIT T9).

6 of 90 programs in the BC_Player v3 session failed on guessed reply shapes (``run_drc`` has no
``byType`` with ``detail='items'``, ``byType`` values are dicts, ...). A hand-written registry
of ~350 reply schemas would drift from the code, so the shape comes from two sources that stay
current by themselves:

* **observed**: every reply an operation gives inside ``kicad_execute`` is reduced to its shape
  (keys and value types, lists as their first element, maps with many like-shaped values as
  ``{<key>: ...}``) and merged with earlier ones (a key seen once stays, marked optional with
  ``?`` when a later reply lacks it). Kept in memory and in ``~/.kicad-mcp/reply_shapes.json``
  (``KICAD_MCP_REPLY_SHAPES`` overrides the path), so shapes survive worker restarts.
* **documented**: the ``Returns {...}`` sentence of the tool description.

Check tools also get the common envelope Code Mode adds (``utils.check_envelope``).

Public API (stable)::

    shape_of(value, depth=3) -> shape (JSON-able)
    merge(old, new) -> shape
    observe(name, reply)               record a reply's shape (cheap; persisted by flush())
    flush()                            write pending observations to the store
    observed(name) -> shape | None
    documented(description) -> str | None
    render(shape, width=900) -> str    compact one-line rendering
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kicad_interface")

ENV = "KICAD_MCP_REPLY_SHAPES"
MAX_KEYS = 30
MAP_MIN_KEYS = 6  # a dict with at least this many like-shaped values is a map
_OPTIONAL = "?"

_lock = threading.Lock()
_shapes: Optional[Dict[str, Any]] = None
_dirty = False


def _store_path() -> Path:
    custom = os.environ.get(ENV, "").strip()
    if custom:
        return Path(custom)
    return Path.home() / ".kicad-mcp" / "reply_shapes.json"


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return type(value).__name__


def shape_of(value: Any, depth: int = 3) -> Any:
    """The shape of a JSON-like value (see module docstring)."""
    if isinstance(value, dict):
        if depth <= 0:
            return "dict"
        items = [(k, v) for k, v in value.items() if not str(k).startswith("_")]
        shapes = {str(k): shape_of(v, depth - 1) for k, v in items[: MAX_KEYS * 4]}
        distinct = {json.dumps(s, sort_keys=True) for s in shapes.values()}
        if len(shapes) >= MAP_MIN_KEYS and len(distinct) == 1:
            return {"<key>": next(iter(shapes.values()))}
        if len(shapes) > MAX_KEYS:
            shapes = dict(list(shapes.items())[:MAX_KEYS])
            shapes["..."] = "more keys"
        return shapes
    if isinstance(value, (list, tuple)):
        if not value:
            return []
        if depth <= 0:
            return ["..."]
        return [shape_of(value[0], depth - 1)]
    return _scalar(value)


def _union_scalar(a: str, b: str) -> str:
    parts = []
    for side in (a, b):
        for p in side.split("|"):
            if p not in parts:
                parts.append(p)
    return "|".join(parts)


def merge(old: Any, new: Any) -> Any:
    """Union of two shapes: keys of either, optional (``key?``) when one side lacks them."""
    if isinstance(old, dict) and isinstance(new, dict):
        out: Dict[str, Any] = {}
        plain_old = {k.rstrip(_OPTIONAL): (k, v) for k, v in old.items()}
        plain_new = {k.rstrip(_OPTIONAL): (k, v) for k, v in new.items()}
        for key in list(plain_old) + [k for k in plain_new if k not in plain_old]:
            if key in plain_old and key in plain_new:
                ko, vo = plain_old[key]
                kn, vn = plain_new[key]
                optional = ko.endswith(_OPTIONAL) or kn.endswith(_OPTIONAL)
                out[key + (_OPTIONAL if optional else "")] = merge(vo, vn)
            elif key in plain_old:
                ko, vo = plain_old[key]
                out[key if key in ("<key>", "...") else key + _OPTIONAL] = vo
            else:
                kn, vn = plain_new[key]
                out[key if key in ("<key>", "...") else key + _OPTIONAL] = vn
        return out
    if isinstance(old, list) and isinstance(new, list):
        if not old:
            return new
        if not new:
            return old
        return [merge(old[0], new[0])]
    if isinstance(old, str) and isinstance(new, str):
        if old == new:
            return old
        if "null" in (old, new):
            return _union_scalar(old, new)
        return _union_scalar(old, new)
    return new if old in (None, "dict", "null") else old


def _load() -> Dict[str, Any]:
    global _shapes
    if _shapes is None:
        try:
            data = json.loads(_store_path().read_text(encoding="utf-8"))
            _shapes = data.get("shapes", {}) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _shapes = {}
    return _shapes


def observe(name: str, reply: Any) -> None:
    """Merge ``reply``'s shape into the record of operation ``name``."""
    global _dirty
    if not isinstance(reply, dict) or reply.get("success") is False:
        return  # failures have their own (uninteresting) shape
    try:
        shape = shape_of(reply)
    except Exception:
        return
    with _lock:
        shapes = _load()
        entry = shapes.get(name) or {}
        merged = merge(entry.get("shape"), shape) if entry.get("shape") else shape
        shapes[name] = {
            "shape": merged,
            "seen": int(entry.get("seen", 0)) + 1,
            "last": time.strftime("%Y-%m-%d"),
        }
        _dirty = True


def flush() -> None:
    """Write the observed shapes (atomic; a failure only logs)."""
    global _dirty
    with _lock:
        if not _dirty or _shapes is None:
            return
        path = _store_path()
        text = json.dumps({"version": 1, "shapes": _shapes}, sort_keys=True)
        _dirty = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug(f"reply shapes not saved: {exc}")


def observed(name: str) -> Optional[Dict[str, Any]]:
    with _lock:
        entry = _load().get(name)
    return dict(entry) if isinstance(entry, dict) else None


_RETURNS = re.compile(r"\bReturns?:?\s+(\{.*?\}|[^.]*?\{.*?\})(?=\.\s|\.$|$)", re.DOTALL)


def documented(description: str) -> Optional[str]:
    """The ``Returns {...}`` part of a tool description, if it has one."""
    text = " ".join(str(description or "").split())
    matches = _RETURNS.findall(text)
    if not matches:
        return None
    return matches[-1].strip()[:600]


def render(shape: Any, width: int = 900) -> str:
    """Compact rendering: ``{success: bool, items: [{type: str, ...}], ...}``."""

    def r(s: Any) -> str:
        if isinstance(s, dict):
            return "{" + ", ".join(f"{k}: {r(v)}" for k, v in s.items()) + "}"
        if isinstance(s, list):
            return "[" + (r(s[0]) if s else "") + "]"
        return str(s)

    text = r(shape)
    return text if len(text) <= width else text[: width - 4] + " ..."


def describe(name: str, description: str, check_note: Optional[str] = None) -> List[str]:
    """kicad_search's shape lines for one operation."""
    lines = [f"{name} reply:"]
    seen = observed(name)
    if seen and seen.get("shape"):
        lines.append(
            f"  observed ({seen.get('seen')} replies, last {seen.get('last')}; key? = not always "
            f"present): {render(seen['shape'])}"
        )
    doc = documented(description)
    if doc:
        lines.append(f"  documented: {doc}")
    if check_note:
        lines.append(f"  {check_note}")
    if len(lines) == 1:
        lines.append(
            "  no shape known yet: call it once in kicad_execute (shapes are recorded) or "
            "print(sorted(r)) on its reply"
        )
    return lines
