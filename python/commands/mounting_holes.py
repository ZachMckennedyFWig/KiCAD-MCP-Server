"""``add_mounting_holes``: copies of a footprint template at a list of positions.

Wishlist (BC_Player v2): mounting holes built with ``pcbnew.FOOTPRINT(template)`` share
the template's UUID (and its pads' UUIDs), so DRC named the wrong hole (H26 instead of
H21). Every copy placed here gets fresh UUIDs for the footprint and every child item
(pads, fields, drawings, zones), checked against the board before the reply.

The template is a library footprint (``footprint: "MountingHole:MountingHole_3.2mm_M3"``)
or a footprint already on the board (``template: "H1"``); without either, a plain hole
of ``diameter`` like ``add_mounting_hole`` places. References are numbered from the first
free ``<refPrefix>N`` (H1, H2, ...).
"""

import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

NM = 1_000_000.0


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


def _children(fp: Any) -> List[Any]:
    out: List[Any] = []
    for getter in ("Pads", "GraphicalItems", "Zones", "GetFields"):
        fn = getattr(fp, getter, None)
        if not callable(fn):
            continue
        try:
            out.extend(list(fn()))
        except Exception:
            continue
    return out


def fresh_uuids(fp: Any) -> None:
    """New UUIDs for a footprint and every child item (pads, fields, drawings, zones)."""
    for item in [fp] + _children(fp):
        try:
            item.ResetUuidDirect()
        except Exception:
            try:
                import pcbnew

                item.SetUuidDirect(pcbnew.KIID())  # older bindings
            except Exception:
                logger.debug("could not reset a uuid", exc_info=True)


def board_uuids(board: Any) -> set:
    out: set = set()
    for fp in board.GetFootprints():
        out.add(_uuid(fp))
        for child in _children(fp):
            out.add(_uuid(child))
    for getter in ("GetTracks", "Zones", "GetDrawings"):
        fn = getattr(board, getter, None)
        if callable(fn):
            try:
                out.update(_uuid(it) for it in fn())
            except Exception:
                pass
    out.discard("")
    return out


def _positions(value: Any) -> List[Tuple[float, float]]:
    if not isinstance(value, list) or not value:
        raise ValueError("positions must be a non-empty list of {x, y} or [x, y] (mm)")
    out = []
    for i, p in enumerate(value):
        if isinstance(p, dict) and "x" in p and "y" in p:
            scale = {"mm": 1.0, "mil": 0.0254, "inch": 25.4, "in": 25.4}.get(
                str(p.get("unit", "mm")).lower()
            )
            if scale is None:
                raise ValueError(f"positions[{i}]: unit must be mm, mil or inch")
            out.append((float(p["x"]) * scale, float(p["y"]) * scale))
        elif isinstance(p, (list, tuple)) and len(p) == 2:
            out.append((float(p[0]), float(p[1])))
        else:
            raise ValueError(f"positions[{i}] must be {{x, y}} or [x, y]")
    for x, y in out:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("positions must be finite numbers")
    return out


def _next_refs(board: Any, prefix: str, count: int, start: Optional[int]) -> List[str]:
    taken = {fp.GetReference() for fp in board.GetFootprints()}
    nums = set()
    pat = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for r in taken:
        m = pat.match(r)
        if m:
            nums.add(int(m.group(1)))
    n = int(start) if start else 1
    out = []
    while len(out) < count:
        if n not in nums and f"{prefix}{n}" not in taken:
            out.append(f"{prefix}{n}")
        n += 1
    return out


def _plain_hole(board: Any, diameter: float, pad_diameter: Optional[float], plated: bool):
    """A plain hole footprint (what ``add_mounting_hole`` builds)."""
    import pcbnew

    fp = pcbnew.FOOTPRINT(board)
    fp.SetValue(f"MountingHole_{diameter:g}mm")
    fp.SetFPID(pcbnew.LIB_ID("MountingHole", f"MountingHole_{diameter:g}mm"))
    pad = pcbnew.PAD(fp)
    pad.SetNumber("1" if plated else "")
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH if plated else pcbnew.PAD_ATTRIB_NPTH)
    size = int(round((pad_diameter or (diameter if not plated else diameter + 1.0)) * NM))
    pad.SetSize(pcbnew.VECTOR2I(size, size))
    drill = int(round(diameter * NM))
    pad.SetDrillSize(pcbnew.VECTOR2I(drill, drill))
    pad.SetPosition(pcbnew.VECTOR2I(0, 0))
    if not plated:
        mask = pcbnew.LSET()
        mask.AddLayer(pcbnew.F_Mask)
        mask.AddLayer(pcbnew.B_Mask)
        pad.SetLayerSet(mask)
    fp.Add(pad)
    try:
        fp.SetAttributes(
            int(getattr(pcbnew, "FP_EXCLUDE_FROM_BOM", 0))
            | int(getattr(pcbnew, "FP_EXCLUDE_FROM_POS_FILES", 0))
            | int(getattr(pcbnew, "FP_BOARD_ONLY", 0))
        )
    except Exception:
        pass
    return fp


def _lib_footprint(library_manager: Any, spec: str):
    from utils.footprint_swap import load_library_footprint

    if library_manager is None:
        raise ValueError("no footprint library manager is available")
    found = library_manager.find_footprint(spec)
    if not found:
        raise ValueError(f"footprint not found: {spec}")
    lib_path, name = found
    return load_library_footprint(lib_path, name)


def add_mounting_holes(board: Any, library_manager: Any, params: Dict[str, Any]) -> Dict:
    import pcbnew
    from commands import placement_board as pb

    if not board:
        return _fail("No board is loaded", "Open a board first (open_project / open_board)")
    try:
        positions = _positions(params.get("positions"))
        rotation = float(params.get("rotation") or 0.0)
    except (TypeError, ValueError) as exc:
        return _fail(str(exc))
    side = str(params.get("side", "top")).lower()
    if side not in ("top", "bottom"):
        return _fail("side must be top or bottom")
    spec = params.get("footprint")
    template_ref = params.get("template")
    if spec and template_ref:
        return _fail("pass footprint (a library footprint) or template (a board ref), not both")
    dry = bool(params.get("dryRun"))
    prefix = str(params.get("refPrefix") or "H")
    source = ""
    try:
        if template_ref:
            tmpl = board.FindFootprintByReference(str(template_ref))
            if tmpl is None:
                return _fail(f"template footprint {template_ref} is not on the board")
            source = f"board footprint {template_ref}"

            def make():
                return pcbnew.FOOTPRINT(tmpl)  # a copy: same UUIDs until fresh_uuids

        elif spec:
            first = _lib_footprint(library_manager, str(spec))
            source = f"library footprint {spec}"
            made = [first]

            def make():
                if made:
                    return made.pop()
                return _lib_footprint(library_manager, str(spec))

        else:
            if params.get("diameter") is None:
                return _fail(
                    "give footprint (e.g. MountingHole:MountingHole_3.2mm_M3), template "
                    "(a board ref to copy) or diameter (a plain hole)"
                )
            diameter = float(params["diameter"])
            pad_d = params.get("padDiameter")
            plated = bool(params.get("plated", False))
            source = f"plain {'PTH' if plated else 'NPTH'} hole {diameter:g} mm"

            def make():
                return _plain_hole(
                    board, diameter, float(pad_d) if pad_d is not None else None, plated
                )

    except Exception as exc:
        return _fail(f"could not load the template: {exc}")

    refs = _next_refs(board, prefix, len(positions), params.get("startNumber"))
    net_name = params.get("net")
    net = None
    if net_name:
        net = board.FindNet(str(net_name))
        if net is None:
            return _fail(f"net {net_name} not found")
    existing = board_uuids(board)
    seen_new: set = set()
    placed: List[Dict[str, Any]] = []
    clashes = 0
    for ref, (x, y) in zip(refs, positions):
        entry: Dict[str, Any] = {"ref": ref, "x": round(x, 4), "y": round(y, 4)}
        placed.append(entry)
        if dry:
            continue
        fp = make()
        fresh_uuids(fp)
        fp.SetReference(ref)
        if (side == "bottom") != (fp.GetLayer() == pcbnew.B_Cu):
            pb.flip(fp)
        fp.SetOrientationDegrees(rotation)
        fp.SetPosition(pcbnew.VECTOR2I(int(round(x * NM)), int(round(y * NM))))
        try:
            fp.SetPath(pcbnew.KIID_PATH())  # board-only: no symbol link
        except Exception:
            pass
        if net is not None:
            for pad in fp.Pads():
                if pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
                    pad.SetNet(net)
        if params.get("locked"):
            fp.SetLocked(True)
        board.Add(fp)
        ids = [_uuid(fp)] + [_uuid(c) for c in _children(fp)]
        ids = [u for u in ids if u]
        bad = [u for u in ids if u in existing or u in seen_new]
        seen_new.update(ids)
        if bad:
            clashes += len(bad)
            entry["sharedUuids"] = len(bad)
        entry["uuid"] = ids[0] if ids else ""
    limit = resolve_limit(params)
    verb = "Would place" if dry else "Placed"
    result: Dict[str, Any] = {
        "success": clashes == 0,
        "dryRun": dry,
        "message": (
            f"{verb} {len(placed)} mounting hole(s) {refs[0]}..{refs[-1]} from {source}"
            if len(refs) > 1
            else f"{verb} mounting hole {refs[0]} from {source}"
        ),
        "source": source,
        **summarize_items(placed, limit, "placed"),
    }
    if not dry:
        result["uuidsUnique"] = clashes == 0
        if clashes:
            result["hint"] = "Some copies share a UUID: run fix_duplicate_uuids"
    else:
        result["_skipAutoSave"] = True
    return result
