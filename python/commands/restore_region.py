"""``restore_region``: put a region back the way a reference board has it, in one step.

After a board resize went wrong, BC_Player was repaired with ``move_components`` (every
part of the area back to its spot in the pre-resize copy) followed by ``merge_routes``
(that copy's routing for the area). This does both: the footprints that sit inside
``region`` in ``fromBoard`` move back to their position, rotation and side there (moves
go through ``BoardEditCommands``, so collisions are reported as ``move_components``
reports them), then ``merge_routes`` replaces the region's copper with ``fromBoard``'s,
keeping UUIDs. Moves come first so the merged routing meets the pads.

``dryRun`` reports the plan and changes nothing. If the merge fails after the moves, the
moves are undone.
"""

from __future__ import annotations

import fnmatch
import logging
import os
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from utils import poly2d as g
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

_POS_TOL_NM = 1000  # 1 um
_ROT_TOL = 0.01


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _mm(v: int) -> float:
    return round(v / 1e6, 4)


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _wanted(ref: str, patterns: Optional[List[str]]) -> bool:
    return not patterns or any(fnmatch.fnmatchcase(ref, p) for p in patterns)


def plan_restore(
    board: Any, src: Any, poly: g.Polygon, refs: Optional[List[str]], include_locked: bool
) -> Dict[str, Any]:
    """Footprints inside ``poly`` in ``src`` and where they must go on ``board``."""
    import pcbnew

    moves: List[Dict[str, Any]] = []
    unchanged, missing, locked = 0, [], []
    for sfp in src.GetFootprints():
        ref = sfp.GetReference()
        q = sfp.GetPosition()
        if not g.point_in_polygon((q.x / 1e6, q.y / 1e6), poly) or not _wanted(ref, refs):
            continue
        fp = board.FindFootprintByReference(ref)
        if fp is None or not hasattr(fp, "GetPosition"):
            missing.append(ref)
            continue
        p = fp.GetPosition()
        rot, srot = fp.GetOrientationDegrees(), sfp.GetOrientationDegrees()
        drot = abs((rot - srot + 180.0) % 360.0 - 180.0)
        same = (
            abs(p.x - q.x) <= _POS_TOL_NM
            and abs(p.y - q.y) <= _POS_TOL_NM
            and drot <= _ROT_TOL
            and fp.GetLayer() == sfp.GetLayer()
        )
        if same:
            unchanged += 1
            continue
        if fp.IsLocked() and not include_locked:
            locked.append(ref)
            continue
        moves.append(
            {
                "ref": ref,
                "x": q.x / 1e6,
                "y": q.y / 1e6,
                "rotation": srot,
                "side": "back" if sfp.GetLayer() == pcbnew.B_Cu else "front",
                "from": [_mm(p.x), _mm(p.y)],
                "fromRotation": round(rot, 3),
            }
        )
    return {"moves": moves, "unchanged": unchanged, "missing": missing, "locked": locked}


def restore_region(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    import pcbnew
    from commands import merge_routes as merge_mod
    from commands.board_edit import BoardEditCommands
    from commands.placement import PlacementCommands

    if not board:
        return _fail("No board is loaded", "Open a board first (open_project / open_board)")
    src_path = params.get("fromBoard")
    if not src_path or not isinstance(src_path, str):
        return _fail("fromBoard (path of the reference .kicad_pcb) is required")
    src_path = os.path.abspath(os.path.expanduser(src_path))
    if not os.path.isfile(src_path):
        return _fail(f"fromBoard not found: {src_path}")
    try:
        own = board.GetFileName()
    except Exception:
        own = ""
    if isinstance(own, str) and own and _same_file(own, src_path):
        return _fail("fromBoard is the board being edited")
    if params.get("region") is None:
        return _fail("region is required ({x1, y1, x2, y2} or [[x, y], ...], mm)")
    try:
        poly = g.parse_polygon(params["region"])
    except ValueError as exc:
        return _fail(f"region: {exc}")
    refs = params.get("refs")
    if isinstance(refs, str):
        refs = [r.strip() for r in refs.split(",") if r.strip()]
    move_parts = bool(params.get("moveParts", True))
    merge = bool(params.get("mergeRouting", True))
    if not (move_parts or merge):
        return _fail("moveParts and mergeRouting are both false: nothing to do")
    dry = bool(params.get("dryRun", False))
    limit = resolve_limit(params)

    src = pcbnew.LoadBoard(src_path)
    if not isinstance(src, pcbnew.BOARD):
        return _fail(f"could not load {src_path} as a board")
    plan = plan_restore(board, src, poly, refs, bool(params.get("includeLocked", False)))
    moves = plan["moves"] if move_parts else []

    editor = BoardEditCommands(board)
    move_res: Dict[str, Any] = {}
    originals: List[Tuple[Any, Any, float, int]] = []
    old_pads: List[Tuple[str, float, float]] = []
    if moves:
        parsed, errors = editor._parse_moves(
            [{k: m[k] for k in ("ref", "x", "y", "rotation", "side")} for m in moves]
        )
        if errors:
            return _fail(f"{len(errors)} footprint(s) cannot be moved; nothing changed", errors)
        for m in parsed:
            fp = m["fp"]
            pos = fp.GetPosition()
            originals.append(
                (fp, pcbnew.VECTOR2I(int(pos.x), int(pos.y)), fp.GetOrientationDegrees(),
                 fp.GetLayer())
            )  # fmt: skip
            for pad in fp.Pads():
                pp = pad.GetPosition()
                old_pads.append((pad.GetNetname(), pp.x / 1e6, pp.y / 1e6))
        move_res = editor._do_moves(
            parsed,
            {"dryRun": dry, "checkCollisions": params.get("checkCollisions", True)},
        )

    # Track ends left at the moved parts' old pads outside the region (the merge replaces
    # the copper inside it). Counted before the merge: reading tracks after BOARD.Delete
    # can hit KiCad 10's broken SWIG type wrapping.
    outside = [t for t in old_pads if not g.point_in_polygon((t[1], t[2]), poly)]
    dangling = 0 if dry or not outside else PlacementCommands._dangling_ends(board, outside)

    merge_res: Dict[str, Any] = {}
    if merge:
        mparams = {"fromBoard": src_path, "region": params["region"], "dryRun": dry}
        merge_keys = ("regionMode", "nets", "layers", "kinds", "includeZones", "keepLocked")
        mparams.update({k: params[k] for k in merge_keys if params.get(k) is not None})
        if params.get("limit") is not None:
            mparams["limit"] = params["limit"]
        cmd = SimpleNamespace(board=board, save_board=None, run_drc=None)
        try:
            merge_res = merge_mod.merge_routes(cmd, mparams)
        except Exception as exc:
            if moves and not dry:
                editor._revert_moves(originals)
            logger.warning("restore_region: merge failed", exc_info=True)
            return _fail(
                "merging the routing failed; the moved parts were put back, the board is "
                "unchanged",
                f"{type(exc).__name__}: {exc}",
            )

    moved_rows = []
    by_ref = {m["ref"]: m for m in moves}
    for part in move_res.get("parts", []):
        m = by_ref.get(part["ref"], {})
        row = {
            "ref": part["ref"],
            "from": m.get("from"),
            "to": [round(v, 4) for v in (m.get("x", 0.0), m.get("y", 0.0))],
            "rotation": round(float(m.get("rotation") or 0.0), 3),
            "side": m.get("side"),
        }
        if part.get("newOverlaps"):
            row["newOverlaps"] = part["newOverlaps"]
        if part.get("outsideBoard"):
            row["outsideBoard"] = part["outsideBoard"]
        moved_rows.append(row)

    differs = [
        d for d in merge_res.get("placementDiffers", []) if d.get("ref") not in by_ref
    ]  # parts this call moves (or would move) are not left placed differently

    removed = (merge_res.get("removed") or {}).get("count", 0)
    added = (merge_res.get("added") or {}).get("count", 0)
    verb = "Would restore" if dry else "Restored"
    msg = f"{verb} {len(moves)} part(s) to their place in {os.path.basename(src_path)}"
    if merge:
        msg += f" and {'would replace' if dry else 'replaced'} the region's copper: "
        msg += f"-{removed} +{added} item(s)"
    if plan["unchanged"]:
        msg += f"; {plan['unchanged']} part(s) already in place"
    if move_res.get("collisionsAdded"):
        msg += f"; {move_res['collisionsAdded']} moved part(s) gained a collision"
    result: Dict[str, Any] = {
        "success": True,
        "dryRun": dry,
        "message": msg,
        "parts": {
            "toMove" if dry else "moved": len(moves),
            "alreadyInPlace": plan["unchanged"],
            "notOnBoard": plan["missing"],
            "skippedLocked": plan["locked"],
        },
        **summarize_items(moved_rows, limit, "moves"),
        "collisionsAdded": move_res.get("collisionsAdded", 0),
    }
    if merge:
        result["routing"] = {
            k: merge_res[k]
            for k in ("removed", "added", "skipped", "uuidConflicts", "zones", "keptLocked")
            if k in merge_res
        }
        if differs:
            result.update(summarize_items(differs, limit, "placementDiffers"))
            result["warning"] = (
                "some footprints in the region are placed differently in fromBoard and were "
                "not moved (locked, filtered out by refs, or moveParts: false); the merged "
                "routing will not meet their pads"
            )
        if merge_res.get("hint"):
            result["hint"] = merge_res["hint"]
    if plan["locked"]:
        result["lockedHint"] = "locked parts stay put; pass includeLocked: true to move them"
    if dangling:
        result["danglingTrackEnds"] = dangling
        result["danglingHint"] = (
            "moved parts left track ends outside the region: run cleanup_dangling and re-route"
        )
    changed = bool(moves) or bool(removed or added) or bool(merge_res.get("zones"))
    if dry or not changed:
        result["_skipAutoSave"] = True
    return result
