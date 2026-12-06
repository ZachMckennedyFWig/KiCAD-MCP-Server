"""A compact, text-only signature of a .kicad_pcb for staleness checks (MCP_ISSUES #139).

``panelize`` stores the signature of each source board in the panel's ``.kicad_mcp.json``;
``fab_package`` / ``order_check`` compare it with the source as it is now and say what changed:
part fields (Value, LCSC, footprint), parts added / removed / moved, and copper per net
(tracks, arcs and vias). No pcbnew needed.

Signature::

    {"footprints": {ref: {"value", "footprint", "lcsc", "at": [x, y, rot], "layer"}},
     "copper": {net: "<12-hex hash of its tracks and vias>"},
     "counts": {"footprints", "tracks", "vias"}}
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List

from utils.paren_match import match_paren
from utils.sexpr_format import iter_child_offsets

_NETDECL = re.compile(r'^\(net\s+(\d+)\s+"((?:[^"\\]|\\.)*)"\s*\)$')
_NETREF = re.compile(r'\(net\s+(?:(\d+)|"((?:[^"\\]|\\.)*)")(?:\s+"((?:[^"\\]|\\.)*)")?\s*\)')
_UUID = re.compile(r'\s*\((?:uuid|tstamp)\s+"?[^)"]*"?\s*\)')
_WS = re.compile(r"\s+")


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def board_signature(text: str) -> Dict[str, Any]:
    """Signature of a board file's text (see the module docstring)."""
    from utils.board_footprints import iter_footprints, lcsc_of

    names: Dict[str, str] = {}
    per_net: Dict[str, List[str]] = {}
    tracks = vias = 0
    for off in iter_child_offsets(text):
        if text.startswith("(net ", off):
            end = match_paren(text, off)
            m = _NETDECL.match(text[off : end + 1]) if end != -1 else None
            if m:
                names[m.group(1)] = m.group(2)
            continue
        kind = None
        for k in ("(segment", "(arc", "(via"):
            if text.startswith(k, off):
                kind = k[1:]
                break
        if kind is None:
            continue
        end = match_paren(text, off)
        if end == -1:
            continue
        chunk = text[off : end + 1]
        m = _NETREF.search(chunk)
        net = ""
        if m:
            net = (
                m.group(2)
                if m.group(2) is not None
                else (m.group(3) or names.get(m.group(1), m.group(1)))
            )
        body = _WS.sub(" ", _UUID.sub("", _NETREF.sub("", chunk)))
        per_net.setdefault(net, []).append(body)
        if kind == "via":
            vias += 1
        else:
            tracks += 1
    copper = {
        net: hashlib.sha1("\n".join(sorted(items)).encode("utf-8")).hexdigest()[:12]
        for net, items in per_net.items()
    }
    fps: Dict[str, Dict[str, Any]] = {}
    for fp in iter_footprints(text):
        ref = fp.get("ref") or ""
        if not ref or ref in fps:
            continue
        fps[ref] = {
            "value": fp.get("value", ""),
            "footprint": fp.get("libId", ""),
            "lcsc": lcsc_of(fp) or "",
            "at": [round(float(v), 4) for v in fp["at"]],
            "layer": fp.get("layer", ""),
        }
    return {
        "footprints": fps,
        "copper": copper,
        "counts": {"footprints": len(fps), "tracks": tracks, "vias": vias},
    }


def diff_signatures(old: Dict[str, Any], new: Dict[str, Any], limit: int = 20) -> Dict[str, Any]:
    """What changed from *old* to *new*: ``{changed, fields, added, removed, moved,
    copperNets, summary}`` (lists cut to *limit*, counts complete)."""
    of, nf = old.get("footprints") or {}, new.get("footprints") or {}
    fields = []
    moved = []
    for ref in sorted(set(of) & set(nf)):
        a, b = of[ref], nf[ref]
        for key in ("value", "lcsc", "footprint", "layer"):
            if (a.get(key) or "") != (b.get(key) or ""):
                fields.append({"ref": ref, "field": key, "old": a.get(key), "new": b.get(key)})
        pa, pb = a.get("at") or [0, 0, 0], b.get("at") or [0, 0, 0]
        if any(abs(float(x) - float(y)) > 1e-3 for x, y in zip(pa, pb)):
            moved.append(ref)
    added = sorted(set(nf) - set(of))
    removed = sorted(set(of) - set(nf))
    oc, nc = old.get("copper") or {}, new.get("copper") or {}
    nets = sorted(n for n in set(oc) | set(nc) if oc.get(n) != nc.get(n))
    bits = []
    if fields:
        bits.append(f"{len(fields)} field change(s)")
    if added or removed:
        bits.append(f"{len(added)} part(s) added, {len(removed)} removed")
    if moved:
        bits.append(f"{len(moved)} moved")
    if nets:
        bits.append(f"copper changed on {len(nets)} net(s)")
    return {
        "changed": bool(bits),
        "summary": ", ".join(bits) or "no part or copper change",
        "fieldsCount": len(fields),
        "fields": fields[:limit],
        "added": added[:limit],
        "removed": removed[:limit],
        "movedCount": len(moved),
        "moved": moved[:limit],
        "copperNetsCount": len(nets),
        "copperNets": nets[:limit],
    }
