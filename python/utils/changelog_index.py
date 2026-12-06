"""What changed since a version or a date, for ``kicad_search {since}`` (TOKEN_AUDIT start-up).

Reads ``schemas/changelog_index.json``, which ``npm run build`` writes from CHANGELOG.md and the
pending ``changelog.d/`` fragments (``scripts/generate-changelog-index.mjs``): the changelog is
never parsed at runtime.

``since`` is a version (``"2.9.0"``, ``"v2.9"``: everything released after it plus
[Unreleased]) or a date (``"2026-11-20"``: releases dated after it plus [Unreleased], whose
entries carry no date). The reply is summary-first: counts per version and section, then one
line per entry (New Tools first), cut to ``limit``; ``query`` keeps the entries whose text or
tool names match every word.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

INDEX_PATH = Path(__file__).resolve().parent.parent / "schemas" / "changelog_index.json"
DEFAULT_LIMIT = 40
_SECTION_ORDER = {"New Tools": 0, "New Features": 1, "Bug Fixes": 2}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def load_index(path: Path = INDEX_PATH) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("entries"), list) else None


def _version_key(text: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", text)
    return tuple(int(n) for n in nums[:4]) or (0,)


def _newer_versions(index: Dict[str, Any], since: str) -> Tuple[Optional[List[str]], str]:
    """Versions after ``since`` ([Unreleased] always) and a description of the cut."""
    versions = [v for v in index.get("versions") or [] if isinstance(v, dict)]
    since = since.strip()
    if _DATE.match(since):
        keep = [
            v["version"] for v in versions if v.get("date") is None or str(v.get("date")) > since
        ]
        return keep, f"released after {since} (and [Unreleased])"
    wanted = since.lstrip("vV")
    if not re.match(r"^\d", wanted):
        return None, f"since must be a version (2.9.0) or a date (YYYY-MM-DD), not {since!r}"
    key = _version_key(wanted)
    keep = [
        v["version"]
        for v in versions
        if v.get("version") == "Unreleased" or _version_key(str(v.get("version"))) > key
    ]
    return keep, f"newer than {wanted}"


def since_text(since: str, query: Optional[str] = None, limit: Optional[int] = None) -> str:
    index = load_index()
    if index is None:
        return (
            "No changelog index (python/schemas/changelog_index.json): run npm run build, "
            "or read CHANGELOG.md."
        )
    keep, label = _newer_versions(index, str(since))
    if keep is None:
        return label
    entries = [e for e in index["entries"] if e.get("version") in keep]
    if query and str(query).strip():
        words = [w for w in re.findall(r"[a-z0-9_]+", str(query).lower()) if w]
        entries = [
            e
            for e in entries
            if all(
                w in str(e.get("text", "")).lower() or any(w in t for t in e.get("tools") or [])
                for w in words
            )
        ]
    if not entries:
        return f"Nothing in the changelog {label}" + (f" matching {query!r}" if query else "")
    counts: Dict[str, Dict[str, int]] = {}
    for e in entries:
        per = counts.setdefault(str(e.get("version")), {})
        per[e.get("section") or "-"] = per.get(e.get("section") or "-", 0) + 1
    head = f"{len(entries)} changelog entries {label}: " + "; ".join(
        f"{v} " + ", ".join(f"{n} {s}" for s, n in per.items()) for v, per in counts.items()
    )
    limit = DEFAULT_LIMIT if limit is None or limit <= 0 else int(limit)
    order = {v: i for i, v in enumerate(keep)}
    ranked = sorted(
        entries,
        key=lambda e: (_SECTION_ORDER.get(e.get("section"), 3), order.get(e.get("version"), 99)),
    )
    lines = [head]
    for e in ranked[:limit]:
        tag = f"[{e.get('version')} {e.get('section') or ''}]".replace(" ]", "]")
        lines.append(f"{tag} {e.get('text')}")
    if len(ranked) > limit:
        lines.append(
            f"({len(ranked) - limit} more: raise limit, add query words, or read CHANGELOG.md)"
        )
    return "\n".join(lines)
