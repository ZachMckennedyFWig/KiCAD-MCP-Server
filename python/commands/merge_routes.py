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


ON_CLASH = ("skip", "refuse", "report")
#: How far a gap may fall short of its rule before it counts (KiCad's DRC epsilon is 0.5 um).
CLASH_TOL_MM = 0.0005
#: Neighbourhood searched around each copied item (mm): more than any clearance rule.
CLASH_REACH_MM = 2.0


def _kind(t: Any) -> str:
    return {"PCB_VIA": "via", "PCB_ARC": "arc"}.get(t.GetClass(), "track")


def find_clashes(
    board: Any,
    copies: List[Any],
    staying: List[Any],
    rules: Any = None,
    model: Any = None,
) -> List[Dict[str, Any]]:
    """MCP_ISSUES #88: the copied items (``copies``: tracks/arcs/vias, of any board, same
    layer ids and net names as ``board``) that would sit closer to ``board``'s other-net
    copper than the clearance rules allow: its pads (exact shapes, own clearances), the
    tracks/vias in ``staying`` and NPTH holes. Zone fills are not checked (a refill clears
    around new copper). Per clashing copy the worst gap:
    ``{uuid, net, kind, layer, with, at, gapMm, requiredMm, short}``."""
    import pcbnew

    from utils import copper_geometry as cg
    from utils.clearance_model import ClearanceModel, own_clearance_mm

    if not copies:
        return []
    cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    ids = {name: lid for lid, name in cu.items()}
    rules = rules or cg.Rules(board)
    if model is None:
        try:
            model = ClearanceModel.for_board(board, rules)
        except Exception:
            model = None
    shapes: List[Tuple[Any, Any]] = []  # (copy item, shape)
    for t in copies:
        for s in cg.track_shapes(board, t, pcbnew, cu):
            shapes.append((t, s))
    if not shapes:
        return []
    x0 = min(s.bbox[0] for _, s in shapes) - CLASH_REACH_MM
    y0 = min(s.bbox[1] for _, s in shapes) - CLASH_REACH_MM
    x1 = max(s.bbox[2] for _, s in shapes) + CLASH_REACH_MM
    y1 = max(s.bbox[3] for _, s in shapes) + CLASH_REACH_MM

    def near(bb: Tuple[float, float, float, float]) -> bool:
        return bb[2] >= x0 and bb[0] <= x1 and bb[3] >= y0 and bb[1] <= y1

    obstacles: List[Any] = []
    pad_of: Dict[int, Any] = {}
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            bb = pad.GetBoundingBox()
            if not near(
                (
                    cg.mm(bb.GetLeft()),
                    cg.mm(bb.GetTop()),
                    cg.mm(bb.GetRight()),
                    cg.mm(bb.GetBottom()),
                )
            ):
                continue
            for s in cg.pad_shapes(board, pad, pcbnew, cu):
                obstacles.append(s)
                pad_of[id(s)] = pad
    for t in staying:
        for s in cg.track_shapes(board, t, pcbnew, cu):
            if near(s.bbox):
                s.meta.setdefault("label", f"{_kind(t)} {_uuid(t)[:8]}")
                obstacles.append(s)
    index = cg.SpatialIndex(obstacles)
    own_cache: Dict[Tuple[int, str], float] = {}

    def own(s: Any, layer: str) -> float:
        pad = pad_of.get(id(s))
        if pad is None or layer not in ids:
            return 0.0
        key = (id(s), layer)
        if key not in own_cache:
            own_cache[key] = own_clearance_mm(pad, ids[layer])
        return own_cache[key]

    worst: Dict[str, Dict[str, Any]] = {}
    for t, s in shapes:
        net = t.GetNetname() or ""
        kind = _kind(t)
        b = s.bbox
        for o in index.query(
            b[0] - CLASH_REACH_MM,
            b[1] - CLASH_REACH_MM,
            b[2] + CLASH_REACH_MM,
            b[3] + CLASH_REACH_MM,
        ):
            if o.role == "hole":
                common = set(s.layers)
                need = float(rules.hole_clearance)
            else:
                if net and o.net == net:
                    continue
                common = s.layers & o.layers
                if not common:
                    continue
                need = 0.0
            g = s.geom
            if s.kind == "circle":
                gap = o.distance(g[0], g[1]) - g[2]
                at = (g[0], g[1])
            else:
                gap = o.segment_distance((g[0], g[1]), (g[2], g[3])) - g[4]
                ob = o.bbox
                cx, cy = (ob[0] + ob[2]) / 2, (ob[1] + ob[3]) / 2
                at = _closest((cx, cy), (g[0], g[1]), (g[2], g[3]))
            layer = sorted(common)[0]
            if o.role != "hole":
                for L in common:
                    req = rules.clearance(net, o.net)
                    if model is not None:
                        req = max(req, model.pair(net, kind, o.net, o.role, L, 0.0, own(o, L)))
                    if req > need:
                        need, layer = req, L
            if gap >= need - CLASH_TOL_MM:
                continue
            uid = _uuid(t)
            prev = worst.get(uid)
            if prev is not None and prev["gapMm"] <= round(gap, 4):
                continue
            if o.role == "pad":
                label = f"pad {o.ref} [{o.net}]"
            elif o.role == "hole":
                label = f"hole {o.ref}"
            else:
                label = f"{o.meta.get('label', o.role)} [{o.net}]"
            worst[uid] = {
                "uuid": uid,
                "net": net,
                "kind": kind,
                "layer": layer,
                "with": label,
                "at": [round(at[0], 3), round(at[1], 3)],
                "gapMm": round(gap, 4),
                "requiredMm": round(need, 4),
                "short": gap <= 0 and o.role != "hole",
            }
    return sorted(worst.values(), key=lambda c: (not c["short"], c["gapMm"]))


def _closest(p: Tuple[float, float], a: Tuple[float, float], b: Tuple[float, float]):
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy
    u = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / l2))
    return (a[0] + u * vx, a[1] + u * vy)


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
    on_clash = str(params.get("onClash") or "skip").lower()
    if on_clash not in ON_CLASH:
        raise ValueError(f"onClash must be one of {', '.join(ON_CLASH)}")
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

    # MCP_ISSUES #88: the copied copper must clear what the board holds now (copper added
    # since the source was saved). "skip" leaves every net with a clashing item as it is in
    # the board (its region copper stays, its source copper is not copied) and checks again
    # until nothing clashes; "refuse" changes nothing; "report" merges and lists them.
    clashes: List[Dict[str, Any]] = []
    skipped_nets: List[str] = []
    try:
        from utils import copper_geometry as cg

        rules = cg.Rules(board)
    except Exception:
        rules = None
    skip: set = set()
    seen_clash: Dict[str, Dict[str, Any]] = {}
    for _ in range(64):
        active = [t for t, _, _ in copies if (t.GetNetname() or "") not in skip]
        kept_old = [t for t in remove if (t.GetNetname() or "") in skip]
        found = find_clashes(board, active, staying + kept_old, rules=rules)
        for c in found:
            seen_clash.setdefault(c["uuid"], c)
        if on_clash != "skip" or not found:
            break
        more = {c["net"] for c in found} - skip
        if not more:
            break
        skip |= more
    clashes = sorted(seen_clash.values(), key=lambda c: (not c["short"], c["gapMm"]))
    if skip:
        skipped_nets = sorted(skip)
        copies = [c for c in copies if (c[0].GetNetname() or "") not in skip]
        remove = [t for t in remove if (t.GetNetname() or "") not in skip]
    clash_reply: Dict[str, Any] = {
        "count": len(clashes),
        "shorts": sum(1 for c in clashes if c["short"]),
        "items": clashes[: limit if limit is not None else len(clashes)],
        "onClash": on_clash,
    }
    if skipped_nets:
        clash_reply["skippedNets"] = skipped_nets[:50]
        clash_reply["note"] = (
            "the skipped nets keep their board copper in the region; their routing from "
            "fromBoard was not copied"
        )
    if clashes and on_clash == "refuse":
        if dry:
            return {
                "success": True,
                "dryRun": True,
                "wouldRefuse": True,
                "message": f"merge_routes would refuse: {len(clashes)} copied item(s) clash "
                "with the board's copper (onClash: refuse)",
                "clashes": clash_reply,
                "_skipAutoSave": True,
            }
        return {
            "success": False,
            "message": f"merge_routes refused: {len(clashes)} copied item(s) clash with the "
            f"board's copper ({clash_reply['shorts']} short(s)); nothing was changed",
            "errorDetails": "pass onClash: 'skip' to leave the clashing nets out, or 'report' "
            "to merge anyway",
            "clashes": clash_reply,
            "_skipAutoSave": True,
        }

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
    result["clashes"] = clash_reply
    if clashes:
        result["message"] += (
            f"; {len(clashes)} clashing item(s)"
            + (f", nets left as they were: {', '.join(skipped_nets[:6])}" if skipped_nets else "")
            + (" (merged anyway: onClash report)" if on_clash == "report" else "")
        )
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
