"""Read footprints from ``.kicad_pcb`` / ``.kicad_mod`` text (no pcbnew needed).

Used by ``fab_package`` (EasyEDA-origin detection, rotation verify list,
mechanical parts, cross-board connector nets), ``check_3d_models`` and
``attach_lcsc_models``. Only the fields those need are read:

``ref``, ``libId``, ``name`` (footprint name without library), ``layer``,
``at`` (x, y, rot), ``attrs`` (the ``attr`` tokens: smd, through_hole,
board_only, exclude_from_pos_files, exclude_from_bom, dnp, ...), ``properties``,
``descr``, ``tags``, ``models`` ([{path, offset, scale, rotate, hidden}]) and
``pads`` ([{number, type, shape, x, y, net, angle?, drill?, size?}], footprint-local
coordinates, y down, in a .kicad_mod; a board stores pad ``at`` relative to the footprint
position but with the absolute angle).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from utils.paren_match import match_paren
from utils.sexpr_format import iter_child_offsets, unescape_sexpr_string

_Q = r'"((?:[^"\\]|\\.)*)"'
_HEAD = re.compile(r"\((?:footprint|module)\s+(?:" + _Q + r"|([^\s()]+))")
_PROP = re.compile(r"\(property\s+" + _Q + r"\s+" + _Q)
_FP_TEXT = re.compile(r"\(fp_text\s+(reference|value)\s+(?:" + _Q + r"|([^\s()]+))")
_AT = re.compile(r"\(at\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)(?:\s+(-?[\d.eE+-]+))?\s*\)")
_LAYER = re.compile(r"\(layer\s+(?:" + _Q + r"|([^\s()]+))\s*\)")
_ATTR = re.compile(r"\(attr\b([^()]*)\)")
_DNP = re.compile(r"\(dnp(?:\s+yes)?\s*\)")
_DESCR = re.compile(r"\(descr\s+" + _Q)
_TAGS = re.compile(r"\(tags\s+" + _Q)
_PAD = re.compile(r"\(pad\s+(?:" + _Q + r"|([^\s()]+))\s+(\w+)\s+(\w+)")
_DRILL = re.compile(r"\(drill\s+(?:oval\s+)?(-?[\d.eE+-]+)(?:\s+(-?[\d.eE+-]+))?")
_SIZE = re.compile(r"\(size\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)")
_NET = re.compile(r"\(net\s+(?:\d+\s+)?" + _Q)
_MODEL = re.compile(r"\(model\s+(?:" + _Q + r"|([^\s()]+))")
_XYZ = r"\(xyz\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s*\)"


def _xyz(block: str, key: str, default: Tuple[float, float, float]) -> Tuple[float, ...]:
    m = re.search(r"\(" + key + r"\s*" + _XYZ, block)
    if not m:
        return default
    return tuple(float(v) for v in m.groups())


def _children(block: str) -> List[Tuple[int, int]]:
    out = []
    for off in iter_child_offsets(block):
        end = match_paren(block, off)
        if end != -1:
            out.append((off, end + 1))
    return out


def parse_footprint(block: str) -> Dict[str, Any]:
    """One ``(footprint ...)`` block -> dict (see the module docstring)."""
    head = _HEAD.match(block)
    lib_id = unescape_sexpr_string(head.group(1) or head.group(2) or "") if head else ""
    fp: Dict[str, Any] = {
        "ref": "",
        "value": "",
        "libId": lib_id,
        "name": lib_id.split(":")[-1],
        "layer": "F.Cu",
        "at": (0.0, 0.0, 0.0),
        "attrs": [],
        "properties": {},
        "descr": "",
        "tags": "",
        "models": [],
        "pads": [],
    }
    for start, end in _children(block):
        child = block[start:end]
        word = re.match(r"\((\w+)", child)
        kind = word.group(1) if word else ""
        if kind == "property":
            m = _PROP.match(child)
            if m:
                fp["properties"][unescape_sexpr_string(m.group(1))] = unescape_sexpr_string(
                    m.group(2)
                )
        elif kind == "fp_text":
            m = _FP_TEXT.match(child)
            if m:
                fp["properties"].setdefault(
                    "Reference" if m.group(1) == "reference" else "Value",
                    unescape_sexpr_string(m.group(2) or m.group(3) or ""),
                )
        elif kind == "at":
            m = _AT.match(child)
            if m:
                fp["at"] = (float(m.group(1)), float(m.group(2)), float(m.group(3) or 0))
        elif kind == "layer":
            m = _LAYER.match(child)
            if m:
                fp["layer"] = m.group(1) or m.group(2) or "F.Cu"
        elif kind == "attr":
            m = _ATTR.match(child)
            if m:
                fp["attrs"] += m.group(1).split()
        elif kind == "dnp" and _DNP.match(child) and "dnp" not in fp["attrs"]:
            if not re.match(r"\(dnp\s+no", child):
                fp["attrs"].append("dnp")
        elif kind == "descr":
            m = _DESCR.match(child)
            fp["descr"] = unescape_sexpr_string(m.group(1)) if m else ""
        elif kind == "tags":
            m = _TAGS.match(child)
            fp["tags"] = unescape_sexpr_string(m.group(1)) if m else ""
        elif kind == "pad":
            m = _PAD.match(child)
            if not m:
                continue
            at = _AT.search(child)
            net = _NET.search(child)
            pad: Dict[str, Any] = {
                "number": unescape_sexpr_string(m.group(1) or m.group(2) or ""),
                "type": m.group(3),
                "shape": m.group(4),
                "x": float(at.group(1)) if at else 0.0,
                "y": float(at.group(2)) if at else 0.0,
                "net": unescape_sexpr_string(net.group(1)) if net else "",
            }
            if at and at.group(3):
                pad["angle"] = float(at.group(3))
            drill = _DRILL.search(child)
            if drill:
                pad["drill"] = tuple(float(v) for v in drill.groups() if v is not None)
            size = _SIZE.search(child)
            if size:
                pad["size"] = (float(size.group(1)), float(size.group(2)))
            fp["pads"].append(pad)
        elif kind == "model":
            m = _MODEL.match(child)
            if not m:
                continue
            fp["models"].append(
                {
                    "path": unescape_sexpr_string(m.group(1) or m.group(2) or ""),
                    "offset": _xyz(child, "offset", (0.0, 0.0, 0.0)),
                    "scale": _xyz(child, "scale", (1.0, 1.0, 1.0)),
                    "rotate": _xyz(child, "rotate", (0.0, 0.0, 0.0)),
                    "hidden": bool(re.search(r"\(hide(\s+yes)?\s*\)|\shide\b", child)),
                    "span": (start, end),
                }
            )
    fp["ref"] = fp["properties"].get("Reference", "")
    fp["value"] = fp["properties"].get("Value", "")
    return fp


def iter_footprints(text: str) -> List[Dict[str, Any]]:
    """Every top-level footprint of a board (or the one footprint of a .kicad_mod)."""
    stripped = text.lstrip()
    if stripped.startswith("(footprint") or stripped.startswith("(module"):
        start = text.index("(")
        end = match_paren(text, start)
        return [parse_footprint(text[start : end + 1])] if end != -1 else []
    out = []
    for off in iter_child_offsets(text):
        if not _HEAD.match(text, off):
            continue
        end = match_paren(text, off)
        if end == -1:
            continue
        fp = parse_footprint(text[off : end + 1])
        fp["span"] = (off, end + 1)
        out.append(fp)
    return out


def footprints_by_ref(text: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for fp in iter_footprints(text):
        if fp["ref"] and fp["ref"] not in out:
            out[fp["ref"]] = fp
    return out


def lcsc_of(fp: Dict[str, Any]) -> Optional[str]:
    """The LCSC number in a footprint's properties (``LCSC``, ``LCSC Part #``, ...)."""
    from commands.bom_tools import is_lcsc_field

    for name, value in fp.get("properties", {}).items():
        if is_lcsc_field(name) and re.fullmatch(r"\s*C\d{1,10}\s*", value or "", re.I):
            return value.strip().upper()
    return None
