"""Summary-first replies: counts plus the first items, the rest only on request.

Every tool that can return a long list should go through these helpers, so that the default reply
stays small (counts and the first ``limit`` items) and the full data is available with
``detail="full"`` or a larger ``limit``.
"""

from collections import Counter
from typing import Any, Callable, Dict, Iterable, List, Optional

DEFAULT_LIMIT = 10


def resolve_limit(params: Optional[Dict[str, Any]], default: int = DEFAULT_LIMIT) -> Optional[int]:
    """The list limit a caller asked for: ``limit`` if given, None (no limit) for detail=full."""
    params = params or {}
    if params.get("limit") is not None:
        try:
            return max(0, int(params["limit"]))
        except (TypeError, ValueError):
            return default
    if str(params.get("detail", "")).lower() in ("full", "all"):
        return None
    return default


def summarize_items(
    items: Iterable[Any],
    limit: Optional[int] = DEFAULT_LIMIT,
    key: str = "items",
) -> Dict[str, Any]:
    """``{"<key>Count": n, key: first items, "<key>Truncated": bool}``."""
    seq: List[Any] = list(items)
    shown = seq if limit is None else seq[:limit]
    return {
        f"{key}Count": len(seq),
        key: shown,
        f"{key}Truncated": len(shown) < len(seq),
    }


def group_counts(
    items: Iterable[Any], key_fn: Callable[[Any], Any], top: Optional[int] = None
) -> Dict[str, int]:
    """Counts per group, largest first (``{"GND": 52, "+1V1": 20, ...}``)."""
    counts = Counter(str(key_fn(item)) for item in items)
    return dict(counts.most_common(top))
