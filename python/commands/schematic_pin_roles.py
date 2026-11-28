"""Pin electrical types and names per footprint pad, read from the project's schematic.

The placement tools need to know which IC pins are supply inputs (``power_in``): a decap
on +3V3 serves a TCA9555's VCC pin (24), not its A0 strap that is tied to the same rail
(pin 21). A board synced from the schematic carries this on each pad (``pintype`` /
``pinfunction``); a board built without the schematic does not, so the symbols of the
project's schematic hierarchy (the board's sibling ``.kicad_sch``) are read instead:
``{ref: {pin number: {"type", "name"}}}``. Results are cached per set of file mtimes.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sexpdata import Symbol

logger = logging.getLogger("kicad_interface")

PinRoles = Dict[str, Dict[str, Dict[str, str]]]

_CACHE: Dict[Tuple[Tuple[str, float], ...], PinRoles] = {}


def _tag(item: Any) -> Optional[str]:
    if isinstance(item, list) and item and isinstance(item[0], Symbol):
        return str(item[0])
    return None


def _child(item: list, name: str) -> Optional[list]:
    for part in item[1:]:
        if _tag(part) == name:
            return part
    return None


def _walk(item: Any, name: str) -> Iterable[list]:
    """Every descendant list tagged ``name`` (not below a match)."""
    if not isinstance(item, list):
        return
    for part in item[1:] if _tag(item) else item:
        if _tag(part) == name:
            yield part
        elif isinstance(part, list):
            yield from _walk(part, name)


def _lib_pins(sym_def: list, index: Dict[str, list], depth: int = 0) -> Dict[str, Dict[str, str]]:
    """Pins of a lib_symbols definition (all units), following ``extends``."""
    pins: Dict[str, Dict[str, str]] = {}
    for pin in _walk(sym_def, "pin"):
        if len(pin) < 2 or not isinstance(pin[1], Symbol):
            continue
        number = _child(pin, "number")
        if number is None or len(number) < 2:
            continue
        name = _child(pin, "name")
        pins[str(number[1])] = {
            "type": str(pin[1]),
            "name": str(name[1]) if name is not None and len(name) > 1 else "",
        }
    ext = _child(sym_def, "extends")
    if not pins and ext is not None and len(ext) > 1 and depth < 4:
        lib = str(sym_def[1]).split(":", 1)[0] if ":" in str(sym_def[1]) else ""
        parent = index.get(f"{lib}:{ext[1]}" if lib else str(ext[1]))
        if parent is not None:
            return _lib_pins(parent, index, depth + 1)
    return pins


def _symbol_refs(sym: list) -> List[str]:
    refs = []
    for prop in sym[1:]:
        if _tag(prop) == "property" and len(prop) >= 3 and str(prop[1]) == "Reference":
            refs.append(str(prop[2]))
    for ref in _walk(_child(sym, "instances") or [], "reference"):
        if len(ref) > 1:
            refs.append(str(ref[1]))
    return [r for r in dict.fromkeys(refs) if r and not r.startswith("#") and "?" not in r]


def parse_sheet(sexp: list) -> PinRoles:
    """Pin roles of the placed symbols of one sheet's s-expression."""
    index: Dict[str, list] = {}
    lib = _child(sexp, "lib_symbols")
    for sym in (lib or [])[1:]:
        if _tag(sym) == "symbol" and len(sym) > 1:
            index[str(sym[1])] = sym
    out: PinRoles = {}
    pins_of: Dict[str, Dict[str, Dict[str, str]]] = {}
    for item in sexp[1:]:
        if _tag(item) != "symbol":
            continue
        lib_id = _child(item, "lib_id")
        if lib_id is None or len(lib_id) < 2:
            continue
        key = str(lib_id[1])
        if key not in pins_of:
            sym_def = index.get(key)
            pins_of[key] = _lib_pins(sym_def, index) if sym_def is not None else {}
        if not pins_of[key]:
            continue
        for ref in _symbol_refs(item):
            out.setdefault(ref, {}).update(pins_of[key])
    return out


def root_schematic_for(board_file: str) -> Optional[Path]:
    """The board's sibling ``.kicad_sch`` (same stem), else the project's root schematic."""
    if not board_file:
        return None
    b = Path(board_file)
    sib = b.with_suffix(".kicad_sch")
    if sib.is_file():
        return sib
    try:
        from commands.schematic_connectivity import find_project_file

        pro = find_project_file(b)
    except Exception:
        return None
    if pro is not None and pro.with_suffix(".kicad_sch").is_file():
        return pro.with_suffix(".kicad_sch")
    return None


def load_pin_roles(root: Path) -> PinRoles:
    """``{ref: {pin: {type, name}}}`` over the whole sheet hierarchy below ``root``."""
    from commands.schematic_connectivity import _load_sexp, hierarchy_files

    sexp_cache: Dict[str, list] = {}
    files = hierarchy_files(Path(root), sexp_cache)
    try:
        key = tuple((str(f), f.stat().st_mtime) for f in files)
    except OSError:
        key = ()
    if key and key in _CACHE:
        return _CACHE[key]
    roles: PinRoles = {}
    for f in files:
        try:
            sheet = parse_sheet(_load_sexp(f, sexp_cache))
        except Exception:
            logger.warning(f"pin roles: could not read {f}", exc_info=True)
            continue
        for ref, pins in sheet.items():
            roles.setdefault(ref, {}).update(pins)
    if key:
        if len(_CACHE) > 8:
            _CACHE.clear()
        _CACHE[key] = roles
    return roles


def annotate_parts(parts: List[Dict[str, Any]], board_file: str) -> str:
    """Fill missing ``pinType`` / ``pinName`` of the parts' pads from the schematic.

    Returns the source of the pin roles: ``board`` (the pads carry them already),
    ``schematic``, ``board+schematic`` or ``none``.
    """
    on_board = any(pad.get("pinType") for p in parts for pad in p["pads"])
    missing = any(not pad.get("pinType") for p in parts for pad in p["pads"])
    used_sch = False
    if missing:
        root = root_schematic_for(board_file)
        roles: PinRoles = {}
        if root is not None:
            try:
                roles = load_pin_roles(root)
            except Exception:
                logger.warning("pin roles: schematic hierarchy unreadable", exc_info=True)
        for p in parts:
            pins = roles.get(p["ref"])
            if not pins:
                continue
            for pad in p["pads"]:
                info = pins.get(pad["num"])
                if info is None or pad.get("pinType"):
                    continue
                pad["pinType"] = info["type"]
                if not pad.get("pinName"):
                    pad["pinName"] = info["name"]
                used_sch = True
    if on_board and used_sch:
        return "board+schematic"
    if on_board:
        return "board"
    return "schematic" if used_sch else "none"
