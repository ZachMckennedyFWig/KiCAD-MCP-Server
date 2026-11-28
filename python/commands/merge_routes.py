"""``merge_routes``: copy the routing of a region from a routed board copy, keeping UUIDs.

The split-route workflow (route a region on a copy of the board, e.g. with Freerouting,
then bring the result back) used to merge by text and dropped the items' UUIDs, which
broke every uuid-based follow-up (DRC rip-up, delete_trace, query_region ids).

Here the source board is loaded with pcbnew, and each selected track / arc / via (and,
with ``includeZones``, each copper zone wholly inside the region) is copied with its
copy constructor, which keeps the UUID, width, via type and padstack, and lock state.
The copy is re-netted to the destination board's net of the same name. What the region
held before is deleted first (``BOARD.Delete``); footprints are never touched.

Safety:
* nets missing from the destination are skipped and listed;
* a source item identical to a destination item that stays (same kind, net, layer,
  geometry) is not duplicated;
* a source UUID that a remaining destination item already uses gets a fresh UUID (a
  duplicate UUID corrupts KiCad's lookups) and is counted in ``uuidConflicts``;
* footprints inside the region that sit elsewhere in the source are reported in
  ``placementDiffers`` (copied routing would not land on their pads).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Tuple

from utils import poly2d as g
from utils.board_items import delete_board_item
from utils.summarize import group_counts, resolve_limit, summarize_items


def _uuid(item: Any) -> str:
    try:
        return item.m_Uuid.AsString()
    except Exception:
        return ""


def _geom_key(t: Any) -> Tuple[Any, ...]:
    cls = t.GetClass()
    net = t.GetNetname()
    if cls == "PCB_VIA":
        p = t.GetPosition()
        return (cls, net, p.x, p.y, t.TopLayer(), t.BottomLayer())
    a, b = t.GetStart(), t.GetEnd()
    ends = tuple(sorted([(a.x, a.y), (b.x, b.y)]))
    extra: Tuple[Any, ...] = ()
    if cls == "PCB_ARC":
        m = t.GetMid()
        extra = (m.x, m.y)
    return (cls, net, t.GetLayer(), t.GetWidth(), ends, extra)


def _zone_inside(z: Any, poly: g.Polygon) -> bool:
    outline = z.Outline()
    for i in range(outline.OutlineCount()):
        chain = outline.COutline(i)
        for k in range(chain.PointCount()):
            p = chain.CPoint(k)
            if not g.point_in_polygon((p.x / 1e6, p.y / 1e6), poly):
                return False
    return outline.OutlineCount() > 0


def _copy(pcbnew: Any, item: Any) -> Any:
    """A board-less duplicate of ``item`` with the same geometry, flags and UUID.

    ``Duplicate`` is used rather than the SWIG constructors: ``pcbnew.PCB_TRACK(track)``
    resolves to ``PCB_TRACK(BOARD_ITEM* parent)`` and returns an empty track at (0, 0).
    ``Duplicate`` assigns a fresh UUID, so the original one is set back afterwards.
    """
    try:
        dup = item.Duplicate(False)  # KiCad 10 zones: Duplicate(addToParentGroup)
    except TypeError:
        dup = item.Duplicate()
    if type(dup).__name__ in ("BOARD_ITEM", "EDA_ITEM"):
        cast = getattr(pcbnew, f"Cast_to_{item.GetClass()}", None)
        if cast is not None:
            dup = cast(dup)
    try:
        dup.SetParentGroup(None)  # never carry a group pointer into another board
    except Exception:
        pass
    return dup


def merge_routes(cmd: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """Replace the routing inside ``region`` with the routing of ``fromBoard`` there."""
    import pcbnew

    from commands.board_edit import BoardEditCommands

    board = cmd.board
    src_path = params.get("fromBoard")
    if not src_path or not isinstance(src_path, str):
        raise ValueError("fromBoard (path of the routed .kicad_pcb) is required")
    src_path = os.path.abspath(os.path.expanduser(src_path))
    if not os.path.isfile(src_path):
        raise ValueError(f"fromBoard not found: {src_path}")
    try:
        own = board.GetFileName()
    except Exception:
        own = ""
    if own and os.path.normcase(os.path.abspath(own)) == os.path.normcase(src_path):
        raise ValueError("fromBoard is the board being edited")
    if params.get("region") is None:
        raise ValueError("region is required ({x1, y1, x2, y2} or [[x, y], ...], mm)")
    poly = g.parse_polygon(params["region"])
    mode = str(params.get("regionMode", "inside")).lower()
    keep_locked = bool(params.get("keepLocked", False))
    include_zones = bool(params.get("includeZones", False))
    dry = bool(params.get("dryRun", False))
    limit = resolve_limit(params)

    flt: Dict[str, Any] = {"region": params["region"], "regionMode": mode, "locked": "any"}
    for key in ("nets", "layers", "kinds"):
        if params.get(key):
            flt[key] = params[key]

    dest_edit = BoardEditCommands(board, save_board=cmd.save_board, run_drc=cmd.run_drc)
    remove, _, err = dest_edit._select_copper(flt)
    if err and not err.startswith("no net matches"):
        raise ValueError(err)
    if err:
        remove = []
    kept_locked = 0
    if keep_locked:
        kept_locked = sum(1 for t in remove if t.IsLocked())
        remove = [t for t in remove if not t.IsLocked()]

    src = pcbnew.LoadBoard(src_path)
    if not isinstance(src, pcbnew.BOARD):
        raise ValueError(f"could not load {src_path} as a board")
    src_items, _, serr = BoardEditCommands(src)._select_copper(flt)
    if serr and not serr.startswith("no net matches"):
        raise ValueError(f"fromBoard: {serr}")
    if serr:
        src_items = []

    removing = {_uuid(t) for t in remove}
    staying = [t for t in board.GetTracks() if _uuid(t) not in removing]
    staying_keys = {_geom_key(t) for t in staying}
    staying_uuids = {_uuid(t) for t in staying}
    for fp in board.GetFootprints():
        staying_uuids.add(_uuid(fp))
        for p in fp.Pads():
            staying_uuids.add(_uuid(p))
    dest_nets = board.GetNetsByName()
    enabled = board.GetEnabledLayers()

    copies: List[Tuple[Any, Any, bool]] = []  # (copy, dest net, fresh uuid)
    missing_nets: Dict[str, int] = {}
    duplicates = 0
    layer_missing = 0
    conflicts = 0
    for t in src_items:
        net = t.GetNetname()
        if net and not dest_nets.has_key(net):
            missing_nets[net] = missing_nets.get(net, 0) + 1
            continue
        if _geom_key(t) in staying_keys:
            duplicates += 1
            continue
        layers = [t.TopLayer(), t.BottomLayer()] if t.GetClass() == "PCB_VIA" else [t.GetLayer()]
        if not all(enabled.Contains(lid) for lid in layers):
            layer_missing += 1
            continue
        fresh = _uuid(t) in staying_uuids
        conflicts += int(fresh)
        copies.append((t, dest_nets[net] if net else None, fresh))

    zone_remove: List[Any] = []
    zone_copies: List[Tuple[Any, Any, bool]] = []
    if include_zones:
        nets_flt = flt.get("nets")

        def zone_selected(z: Any) -> bool:
            if z.GetIsRuleArea() or not _zone_inside(z, poly):
                return False
            if nets_flt:
                from utils.standards_profile import net_matches_any

                return net_matches_any(z.GetNetname(), list(nets_flt))
            return True

        zone_remove = [z for z in board.Zones() if zone_selected(z)]
        zone_removing = {_uuid(z) for z in zone_remove}
        zone_staying = {_uuid(z) for z in board.Zones() if _uuid(z) not in zone_removing}
        for z in src.Zones():
            if not zone_selected(z):
                continue
            net = z.GetNetname()
            if net and not dest_nets.has_key(net):
                missing_nets[net] = missing_nets.get(net, 0) + 1
                continue
            fresh = _uuid(z) in zone_staying or _uuid(z) in staying_uuids
            conflicts += int(fresh)
            zone_copies.append((z, dest_nets[net] if net else None, fresh))

    placement = []
    for fp in board.GetFootprints():
        p = fp.GetPosition()
        if not g.point_in_polygon((p.x / 1e6, p.y / 1e6), poly):
            continue
        other = src.FindFootprintByReference(fp.GetReference())
        if other is None:
            placement.append({"ref": fp.GetReference(), "issue": "not in fromBoard"})
            continue
        q = other.GetPosition()
        if (
            abs(p.x - q.x) > 10_000
            or abs(p.y - q.y) > 10_000
            or abs(fp.GetOrientationDegrees() - other.GetOrientationDegrees()) > 0.01
            or fp.GetLayer() != other.GetLayer()
        ):
            placement.append(
                {
                    "ref": fp.GetReference(),
                    "issue": "placed differently in fromBoard",
                    "here": [round(p.x / 1e6, 4), round(p.y / 1e6, 4)],
                    "there": [round(q.x / 1e6, 4), round(q.y / 1e6, 4)],
                }
            )

    def row(t: Any) -> Dict[str, Any]:
        kind = {"PCB_VIA": "via", "PCB_ARC": "arc"}.get(t.GetClass(), "track")
        return {"uuid": _uuid(t), "kind": kind, "net": t.GetNetname()}

    added_rows = [row(t) for t, _, _ in copies]
    removed_rows = [row(t) for t in remove]
    result: Dict[str, Any] = {
        "success": True,
        "dryRun": dry,
        "message": (
            f"{'Would replace' if dry else 'Replaced'} {len(remove)} item(s) in the region "
            f"with {len(copies)} from {os.path.basename(src_path)}"
            + (f"; zones: -{len(zone_remove)} +{len(zone_copies)}" if include_zones else "")
        ),
        "removed": {
            "count": len(remove),
            "byKind": group_counts(removed_rows, lambda r: r["kind"]),
        },
        "added": {
            "count": len(copies),
            "byKind": group_counts(added_rows, lambda r: r["kind"]),
            "byNet": group_counts(added_rows, lambda r: r["net"], top=limit),
            "uuidsKept": len(copies) - sum(1 for _, _, f in copies if f),
        },
        "skipped": {
            "identicalToKept": duplicates,
            "layerMissing": layer_missing,
            "missingNets": missing_nets,
        },
        "uuidConflicts": conflicts,
        **summarize_items(added_rows, limit, "addedItems"),
    }
    if keep_locked:
        result["keptLocked"] = kept_locked
    if include_zones:
        result["zones"] = {"removed": len(zone_remove), "added": len(zone_copies)}
    if placement:
        result.update(summarize_items(placement, limit, "placementDiffers"))
        result["warning"] = (
            "some footprints in the region are placed differently in fromBoard; copied "
            "routing will not meet their pads there"
        )

    if dry or not (copies or remove or zone_copies or zone_remove):
        result["_skipAutoSave"] = True
        return result

    # Build every copy before touching the board, so a failure leaves it unchanged.
    built: List[Any] = []
    for item, net, fresh in copies + zone_copies:
        dup = _copy(pcbnew, item)
        if net is not None:
            dup.SetNet(net)
        if not fresh:
            dup.SetUuid(pcbnew.KIID(_uuid(item)))
        built.append(dup)
    baseline = dest_edit._drc_baseline(params)
    for t in remove:
        delete_board_item(board, t)
    for z in zone_remove:
        delete_board_item(board, z)
    remove.clear()
    zone_remove.clear()
    for dup in built:
        board.Add(dup)
    try:
        board.SetModified()
    except Exception:
        pass
    if include_zones and zone_copies:
        result["hint"] = "refill zones (refill_zones) before exporting"
    return dest_edit._commit(result, params, changed=True, baseline=baseline)
