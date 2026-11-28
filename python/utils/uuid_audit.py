"""Items that share a UUID on a board (MCP_ISSUES #18).

A footprint cloned with ``pcbnew.FOOTPRINT(src)`` keeps the source's UUID and the
UUIDs of all its pads and graphics. KiCad then holds several items under one id: DRC
messages (which name items by UUID) point at the wrong copy, ``GetItem(uuid)`` finds
the first one only, and tools that select by UUID act on the wrong item. Seen on a
board with 23 mounting holes cloned that way.

``scan_text`` finds the duplicates in a ``.kicad_pcb`` file's text (one regex pass; the
structural walk that names the items runs only when duplicates exist), and
``fix_board`` gives every copy after the first a fresh UUID on a loaded pcbnew board.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("kicad_interface")

_UUID_RE = re.compile(r"\((?:uuid|tstamp)\s+\"?([0-9a-fA-F]{8}-[0-9a-fA-F-]{27})\"?\s*\)")
_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\(|\)')
_HEAD_RE = re.compile(r"\(\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+\"((?:[^\"\\]|\\.)*)\")?")
_REF_RE = re.compile(
    r'\(property\s+"Reference"\s+"((?:[^"\\]|\\.)*)"|\(fp_text\s+reference\s+"?([^"\s)]+)'
)


def _natural(ref: str) -> Tuple[Any, ...]:
    return tuple(int(t) if t.isdigit() else t for t in re.split(r"(\d+)", ref))


def duplicate_counts(text: str) -> Dict[str, int]:
    """{uuid: occurrences} for every UUID used more than once in a board file's text."""
    counts = Counter(m.group(1).lower() for m in _UUID_RE.finditer(text))
    return {u: n for u, n in counts.items() if n > 1}


def _describe(text: str, dups: Dict[str, int]) -> Dict[str, List[Dict[str, Any]]]:
    """{uuid: [{kind, ref?, pad?}]} for the duplicated UUIDs (structural walk)."""
    out: Dict[str, List[Dict[str, Any]]] = {u: [] for u in dups}
    stack: List[Tuple[str, Optional[str], int]] = []  # (head, first string arg, offset)
    for m in _TOKEN_RE.finditer(text):
        tok = m.group(0)
        if tok == "(":
            h = _HEAD_RE.match(text, m.start())
            stack.append((h.group(1) if h else "", h.group(2) if h else None, m.start()))
        elif tok == ")":
            if stack:
                stack.pop()
        if tok == "(" and stack and stack[-1][0] in ("uuid", "tstamp"):
            um = _UUID_RE.match(text, m.start())
            if not um:
                continue
            uid = um.group(1).lower()
            if uid not in out or len(stack) < 2:
                continue
            owner = stack[-2]
            entry: Dict[str, Any] = {"kind": owner[0]}
            fp = next((s for s in reversed(stack[:-1]) if s[0] == "footprint"), None)
            if fp is not None:
                rm = _REF_RE.search(text, fp[2], fp[2] + 20000)
                if rm:
                    entry["ref"] = rm.group(1) or rm.group(2)
            if owner[0] == "pad" and owner[1] is not None:
                entry["pad"] = owner[1]
            out[uid].append(entry)
    return out


def scan_text(text: str, limit: int = 5) -> Optional[Dict[str, Any]]:
    """Summary of the shared UUIDs in a board file's text, or None when there are none.

    ``{count, items, groups: [{uuid, kind, copies, refs}], groupsTruncated, message}``;
    the UUIDs of a duplicated footprint's children are folded into its group.
    """
    dups = duplicate_counts(text)
    if not dups:
        return None
    described = _describe(text, dups)
    groups: List[Dict[str, Any]] = []
    folded = 0
    fp_refsets = set()
    for uid, entries in described.items():
        kinds = Counter(e["kind"] for e in entries)
        kind = kinds.most_common(1)[0][0] if kinds else "item"
        refs = sorted({e["ref"] for e in entries if e.get("ref")}, key=_natural)
        if kind == "footprint":
            fp_refsets.add(tuple(refs))
    for uid, entries in described.items():
        kinds = Counter(e["kind"] for e in entries)
        kind = kinds.most_common(1)[0][0] if kinds else "item"
        refs = sorted({e["ref"] for e in entries if e.get("ref")}, key=_natural)
        if kind != "footprint" and tuple(refs) in fp_refsets:
            folded += 1
            continue
        group: Dict[str, Any] = {"uuid": uid, "kind": kind, "copies": dups[uid]}
        if refs:
            group["refs"] = refs[:12] + (["..."] if len(refs) > 12 else [])
        pads = sorted({e["pad"] for e in entries if e.get("pad")})
        if pads:
            group["pads"] = pads
        groups.append(group)
    groups.sort(key=lambda g: (-g["copies"], g["kind"] != "footprint", g["uuid"]))
    first = groups[0] if groups else None
    message = f"{len(dups)} UUID(s) are shared by several items"
    if first:
        what = first["kind"] + "s"
        refs = first.get("refs") or []
        message += (
            f" (e.g. {first['copies']} {what}" + (f" {', '.join(refs[:4])}" if refs else "") + ")"
        )
    message += (
        ": DRC messages and uuid lookups may name the wrong copy. Run fix_duplicate_uuids to "
        "give the copies fresh UUIDs."
    )
    return {
        "count": len(dups),
        "items": sum(dups.values()),
        "childUuidsFolded": folded,
        "groups": groups[:limit],
        "groupsTruncated": len(groups) > limit,
        "message": message,
    }


def scan_file(path: str, limit: int = 5) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return scan_text(fh.read(), limit)
    except OSError as exc:
        logger.debug(f"uuid audit: cannot read {path}: {exc}")
        return None


# ---------------------------------------------------------------- in-memory fix


def _board_items(board: Any) -> List[Tuple[Any, str, str]]:
    """(item, kind, label) for every item that carries a UUID in the board file."""
    out: List[Tuple[Any, str, str]] = []
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        out.append((fp, "footprint", ref))
        for p in fp.Pads():
            out.append((p, "pad", f"{ref}.{p.GetNumber()}"))
        try:
            fields = list(fp.GetFields())
        except Exception:
            fields = []
        for f in fields:
            out.append((f, "field", ref))
        for gi in fp.GraphicalItems():
            out.append((gi, "graphic", ref))
        try:
            for z in fp.Zones():
                out.append((z, "zone", ref))
        except Exception:
            pass
    for t in board.GetTracks():
        out.append((t, {"PCB_VIA": "via", "PCB_ARC": "arc"}.get(t.GetClass(), "track"), ""))
    for z in board.Zones():
        out.append((z, "zone", ""))
    for d in board.GetDrawings():
        out.append((d, "drawing", ""))
    try:
        for grp in board.Groups():
            out.append((grp, "group", ""))
    except Exception:
        pass
    return out


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u.lower() if isinstance(u, str) else ""
    except Exception:
        return ""


def fix_board(board: Any, dry_run: bool = False, limit: int = 10) -> Dict[str, Any]:
    """Give every item after the first that shares a UUID a fresh one.

    The first holder (board order: footprints, then tracks, zones, drawings) keeps the
    UUID, so DRC exclusions and references to the original stay valid.
    """
    by_uuid: Dict[str, List[Tuple[Any, str, str]]] = {}
    for item, kind, label in _board_items(board):
        u = _uuid(item)
        if u:
            by_uuid.setdefault(u, []).append((item, kind, label))
    dups = {u: items for u, items in by_uuid.items() if len(items) > 1}
    changed: List[Dict[str, Any]] = []
    for uid, items in dups.items():
        keep = items[0]
        for item, kind, label in items[1:]:
            row: Dict[str, Any] = {"kind": kind, "oldUuid": uid, "keptBy": keep[2] or keep[1]}
            if label:
                row["item"] = label
            if not dry_run:
                item.ResetUuidDirect()
                row["newUuid"] = _uuid(item)
            changed.append(row)
    if not dry_run and changed:
        try:
            import pcbnew

            for uid, items in dups.items():
                try:
                    board.UncacheItemById(pcbnew.KIID(uid))
                except Exception:
                    pass
                for item, _, _ in items:
                    try:
                        board.CacheItemById(item)
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            board.SetModified()
        except Exception:
            pass
    by_kind = Counter(r["kind"] for r in changed)
    return {
        "success": True,
        "dryRun": dry_run,
        "message": (
            f"{'Would give' if dry_run else 'Gave'} {len(changed)} item(s) a fresh UUID "
            f"({len(dups)} shared UUID(s))"
            if changed
            else "No item shares its UUID with another"
        ),
        "sharedUuids": len(dups),
        "reassigned": len(changed),
        "byKind": dict(by_kind.most_common()),
        "items": changed[:limit],
        "itemsTruncated": len(changed) > limit,
    }
