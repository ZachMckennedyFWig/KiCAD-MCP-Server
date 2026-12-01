"""Child-process helper for the orchestrated ``autoroute`` pipeline.

The pipeline (``commands/autoroute_pipeline.py``) runs in a background thread
and must not call pcbnew there: SWIG/pcbnew is not thread-safe and the main
command loop keeps using its board. All pcbnew work on board *copies* is done
by this script in a separate Python process instead::

    python autoroute_worker.py check --report info.json
    python autoroute_worker.py export --board staged.kicad_pcb --dsn out.dsn --report info.json
    python autoroute_worker.py import --board staged.kicad_pcb --ses in.ses --out routed.kicad_pcb
                                     --report report.json [--import-nets nets.json]
                                     [--lock-all-existing] [--lock-routed]
                                     [--corridors record.json]
    python autoroute_worker.py ripup --board staged.kicad_pcb --out ripped.kicad_pcb
                                     --spec spec.json --report report.json
    python autoroute_worker.py audit --board routed.kicad_pcb --report report.json
                                     [--region region.json]

Each subcommand writes a JSON report and exits 0 on success, 2 on a handled
failure (the report then has ``"ok": false`` and ``"error"``).
"""

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_ROOT = os.path.dirname(_HERE)
if _PYTHON_ROOT not in sys.path:
    sys.path.insert(0, _PYTHON_ROOT)


def _mm(v: int) -> float:
    return v / 1_000_000.0


def _apply_project_classes(board: Any, board_path: str) -> Optional[str]:
    """Load the project's net classes into a headless board (#302)."""
    try:
        from utils.project_netclasses import apply_net_classes_to_board, load_project_net_classes

        pro = os.path.splitext(board_path)[0] + ".kicad_pro"
        settings = load_project_net_classes(pro)
        if settings:
            apply_net_classes_to_board(board, settings)
        return None
    except Exception as exc:  # best effort, like the in-process path
        return f"project net classes not applied: {exc}"


def _rule_areas(board: Any, pcbnew: Any) -> List[Dict[str, Any]]:
    """Board-level rule areas with their routing flags and bbox (mm)."""
    out = []
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea():
                continue
            bb = z.GetBoundingBox()
            layers = [board.GetLayerName(lid) for lid in z.GetLayerSet().Seq()]
            out.append(
                {
                    "name": z.GetZoneName(),
                    "layers": layers,
                    "copperLayers": [
                        board.GetLayerName(lid)
                        for lid in z.GetLayerSet().Seq()
                        if pcbnew.IsCopperLayer(lid)
                    ],
                    "noTracks": bool(z.GetDoNotAllowTracks()),
                    "noVias": bool(z.GetDoNotAllowVias()),
                    "noPours": bool(z.GetDoNotAllowZoneFills()),
                    "noPads": bool(z.GetDoNotAllowPads()),
                    "noFootprints": bool(z.GetDoNotAllowFootprints()),
                    "bbox": [
                        _mm(bb.GetLeft()),
                        _mm(bb.GetTop()),
                        _mm(bb.GetRight()),
                        _mm(bb.GetBottom()),
                    ],
                }
            )
        except Exception:
            continue
    return out


def preflight() -> Optional[str]:
    """Import everything the later steps (SES import) need; the error text, or None.

    Run by ``export``, the first step, so a child environment that cannot import the
    server's packages (MCP_ISSUES #68: KiCad's python.exe ignores PYTHONPATH) fails in
    seconds, before Freerouting runs, instead of at the SES import hours later.
    """
    import importlib

    try:
        # commands.freerouting brings sexpdata and the server's helpers
        for name in ("pcbnew", "commands.freerouting"):
            importlib.import_module(name)
    except BaseException as exc:  # ImportError, or a DLL load failure
        return f"{type(exc).__name__}: {exc} (python {sys.executable})"
    return None


def cmd_check(args: argparse.Namespace) -> Dict[str, Any]:
    error = preflight()
    if error:
        return {"ok": False, "error": error, "environmentError": True}
    return {"ok": True, "python": sys.executable}


def cmd_export(args: argparse.Namespace) -> Dict[str, Any]:
    error = preflight()
    if error:
        return {"ok": False, "error": error, "environmentError": True}
    import pcbnew

    board = pcbnew.LoadBoard(args.board)
    warning = _apply_project_classes(board, args.board)
    ok = pcbnew.ExportSpecctraDSN(board, args.dsn)
    if not (ok is True or (type(ok) is int and ok == 0)) or not os.path.isfile(args.dsn):
        return {"ok": False, "error": f"ExportSpecctraDSN returned {ok} for {args.board}"}
    # KiCad's exporter writes only a rule area's first outline; add the rest,
    # as the in-process autoroute and export_dsn do.
    keepouts_added = 0
    try:
        from commands.freerouting import _append_missing_keepouts

        keepouts_added = _append_missing_keepouts(board, args.dsn)
    except Exception as exc:  # never fail the export over the patch-up
        warning = (warning + "; " if warning else "") + f"keepout outlines not appended: {exc}"
    ds = board.GetDesignSettings()
    nets = []
    netinfo = board.GetNetInfo()
    for code in range(netinfo.GetNetCount()):
        item = netinfo.GetNetItem(code)
        if item and item.GetNetname():
            nets.append(item.GetNetname())
    tracks = list(board.GetTracks())
    info = {
        "ok": True,
        "keepoutOutlinesAdded": keepouts_added,
        "copperEdgeClearanceMm": _mm(ds.m_CopperEdgeClearance),
        "ruleAreas": _rule_areas(board, pcbnew),
        "nets": nets,
        "tracks": sum(1 for t in tracks if t.GetClass() != "PCB_VIA"),
        "vias": sum(1 for t in tracks if t.GetClass() == "PCB_VIA"),
        "lockedItems": sum(1 for t in tracks if t.IsLocked()),
    }
    try:
        from commands.autoroute_quality import board_routing_info

        info["routing"] = board_routing_info(board, args.board)
    except Exception as exc:  # the rewrites that need it are skipped, the export stands
        info["routing"] = {"error": f"{type(exc).__name__}: {exc}"}
    if getattr(args, "region", None):
        info["regionCopper"] = region_copper(board, _read_json(args.region))
    if warning:
        info["warning"] = warning
    return info


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _clip(a: Any, b: Any, box: Any) -> Optional[float]:
    """Length (mm) of segment a-b inside the box (x1, y1, x2, y2), None when it misses the box
    (Liang-Barsky clipping; a zero-length segment inside gives 0.0)."""
    x1, y1, x2, y2 = box
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for p, q in ((-dx, a[0] - x1), (dx, x2 - a[0]), (-dy, a[1] - y1), (dy, y2 - a[1])):
        if p == 0:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            t0 = max(t0, r)
        else:
            t1 = min(t1, r)
        if t0 > t1:
            return None
    return (t1 - t0) * (dx * dx + dy * dy) ** 0.5


def _bbox(poly: Any) -> Any:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def _ends(t: Any) -> Any:
    if t.GetClass() == "PCB_VIA":
        p = t.GetPosition()
        return (_mm(p.x), _mm(p.y)), (_mm(p.x), _mm(p.y))
    a, b = t.GetStart(), t.GetEnd()
    return (_mm(a.x), _mm(a.y)), (_mm(b.x), _mm(b.y))


def region_copper(board: Any, region: Any) -> Dict[str, Any]:
    """Track mm (clipped to the region's bounding box) and vias inside it, per net."""
    box = _bbox(region)
    by_net: Dict[str, Dict[str, float]] = {}
    for t in board.GetTracks():
        a, b = _ends(t)
        net = t.GetNetname()
        length = _clip(a, b, box)
        if length is None:
            continue
        row = by_net.setdefault(net, {"mm": 0.0, "vias": 0})
        if t.GetClass() == "PCB_VIA":
            row["vias"] += 1
        else:
            row["mm"] += length
    return {n: {"mm": round(v["mm"], 2), "vias": int(v["vias"])} for n, v in by_net.items()}


def cmd_ripup(args: argparse.Namespace) -> Dict[str, Any]:
    """Delete the unlocked copper ``autoroute`` is to re-plan (ripUpNets / ripUpRegion, #59).

    Freerouting never rips wiring it did not create in its run, so a completion pass deletes
    first. Selection as ``unroute``: every selector given must match (nets, and/or tracks/vias
    touching the region's bounding box). The plane fan-out (vias of nets that have a zone, and
    their stubs of at most 2 mm) of nets not named in ``nets`` is kept. The power corridor zones
    (``PWR_*``) touching the region (or of the ripped nets) are removed first and recorded, so
    the import step can rebuild them (spec A9).
    """
    import pcbnew

    from commands.autoroute_quality import FANOUT_STUB_MM
    from utils.board_items import delete_board_item
    from utils.standards_profile import net_matches_any

    spec = _read_json(args.spec)
    nets = [str(n) for n in spec.get("nets") or []]
    region = spec.get("region")
    box = _bbox(region) if region else None
    keep_fanout = spec.get("keepPlaneFanout", True) is not False
    board = pcbnew.LoadBoard(args.board)
    before = region_copper(board, region) if region else None
    plane = set()
    for z in board.Zones():
        if not z.GetIsRuleArea() and z.GetNetname():
            plane.add(z.GetNetname())
    corridors: Dict[str, Any] = {"removed": []}
    if spec.get("suspendCorridors", True) is not False:
        try:
            from commands.power_finishing import suspend_corridors

            corridors = suspend_corridors(board, box, nets or None)
            corridors.pop("_detached", None)
        except Exception as exc:
            corridors = {"removed": [], "error": f"{type(exc).__name__}: {exc}"}
    chosen, kept_fanout, kept_locked = [], 0, 0
    for t in board.GetTracks():
        net = t.GetNetname()
        if nets and not net_matches_any(net, nets):
            continue
        a, b = _ends(t)
        is_via = t.GetClass() == "PCB_VIA"
        if box is not None and _clip(a, b, box) is None:
            continue
        if t.IsLocked():
            kept_locked += 1
            continue
        if keep_fanout and net in plane and net not in nets:
            length = 0.0 if is_via else ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5
            if is_via or length <= FANOUT_STUB_MM:
                kept_fanout += 1
                continue
        chosen.append(t)
    by_net: Dict[str, int] = {}
    removed_mm, removed_vias = 0.0, 0
    for t in chosen:
        by_net[t.GetNetname()] = by_net.get(t.GetNetname(), 0) + 1
        if t.GetClass() == "PCB_VIA":
            removed_vias += 1
        else:
            removed_mm += _mm(t.GetLength())
    ripped_nets = sorted(by_net)
    for t in chosen:
        delete_board_item(board, t)
    chosen.clear()
    if not pcbnew.SaveBoard(args.out, board, True):
        return {"ok": False, "error": f"SaveBoard({args.out}) failed"}
    ordered = sorted(by_net.items(), key=lambda kv: (-kv[1], kv[0]))
    out: Dict[str, Any] = {
        "ok": True,
        "removed": {
            "items": sum(by_net.values()),
            "trackMm": round(removed_mm, 1),
            "vias": removed_vias,
            "nets": len(ripped_nets),
            "byNet": dict(ordered[:15]),
        },
        "rippedNets": ripped_nets,
        "keptPlaneFanout": kept_fanout,
        "keptLocked": kept_locked,
        "corridors": corridors,
    }
    if before is not None:
        out["regionCopper"] = before
    return out


def cmd_audit(args: argparse.Namespace) -> Dict[str, Any]:
    """Post-route audit of a board copy (spec 2.8): under-width power copper, vias in pads,
    track per layer; with ``--region`` the copper inside the region per net."""
    import pcbnew

    from utils import route_audit

    board = pcbnew.LoadBoard(args.board)
    _apply_project_classes(board, args.board)
    out: Dict[str, Any] = {"ok": True}
    try:
        out["audit"] = route_audit.audit(board, limit=5)
    except Exception as exc:
        out["audit"] = {"error": f"{type(exc).__name__}: {exc}"}
    if args.region:
        out["regionCopper"] = region_copper(board, _read_json(args.region))
    return out


def cmd_import(args: argparse.Namespace) -> Dict[str, Any]:
    import pcbnew

    board = pcbnew.LoadBoard(args.board)
    _apply_project_classes(board, args.board)
    import_nets: Optional[set] = None
    if args.import_nets:
        with open(args.import_nets, "r", encoding="utf-8") as fh:
            import_nets = set(json.load(fh))

    before = list(board.GetTracks())
    n_tracks_before = sum(1 for t in before if t.GetClass() != "PCB_VIA")
    n_vias_before = len(before) - n_tracks_before
    # KiCad's SES import deletes every unlocked track/via and re-creates the
    # SES wiring. Lock what must survive unchanged (other nets, and every
    # existing item when the DSN exported them as fixed), remember which of
    # those were unlocked, and restore that afterwards.
    temp_locked = set()
    preserved = set()
    for t in before:
        uid = t.m_Uuid.AsString()
        keep = args.lock_all_existing or t.IsLocked()
        if import_nets is not None and t.GetNetname() not in import_nets:
            keep = True
        if keep:
            preserved.add(uid)
            if not t.IsLocked():
                t.SetLocked(True)
                temp_locked.add(uid)

    from commands.freerouting import _restore_via_drills, _via_ids

    vias_before = _via_ids(board)
    ok = pcbnew.ImportSpecctraSES(board, args.ses)
    if not (ok is True or (type(ok) is int and ok == 0)):
        return {"ok": False, "error": f"ImportSpecctraSES returned {ok}"}
    # KiCad gives an imported via whose padstack drill equals the Default
    # class's drill its net's class drill instead; put back the padstack's.
    with open(args.ses, "r", encoding="utf-8", errors="replace") as fh:
        via_drills = _restore_via_drills(board, fh.read(), vias_before, pcbnew)

    added_tracks = added_vias = 0
    for t in board.GetTracks():
        uid = t.m_Uuid.AsString()
        if uid in temp_locked:
            t.SetLocked(False)
        elif uid not in preserved:
            t.SetLocked(bool(args.lock_routed))
            if t.GetClass() == "PCB_VIA":
                added_vias += 1
            else:
                added_tracks += 1

    corridors_rebuilt = None
    if args.corridors:
        record = _read_json(args.corridors)
        if record.get("removed"):
            try:
                from commands.power_finishing import rebuild_corridors

                corridors_rebuilt = rebuild_corridors(board, record, refill=False)
            except Exception as exc:
                corridors_rebuilt = {"error": f"{type(exc).__name__}: {exc}"}

    t0 = time.time()
    fill_error = None
    try:
        filler = pcbnew.ZONE_FILLER(board)
        filler.Fill(board.Zones())
    except Exception as exc:
        fill_error = str(exc)
    fill_s = round(time.time() - t0, 1)
    board.BuildConnectivity()
    unconnected = board.GetConnectivity().GetUnconnectedCount(False)

    if not pcbnew.SaveBoard(args.out, board, True):
        return {"ok": False, "error": f"SaveBoard({args.out}) failed"}
    after = list(board.GetTracks())
    n_tracks_after = sum(1 for t in after if t.GetClass() != "PCB_VIA")
    report = {
        "ok": True,
        "tracksBefore": n_tracks_before,
        "viasBefore": n_vias_before,
        "tracksAfter": n_tracks_after,
        "viasAfter": len(after) - n_tracks_after,
        "routedItemsFromSes": {"tracks": added_tracks, "vias": added_vias},
        "preservedItems": len(preserved),
        "viaDrillsRestored": via_drills,
        "zoneFillSeconds": fill_s,
        "unconnectedAfterRefill": unconnected,
    }
    if fill_error:
        report["zoneFillError"] = fill_error
    if corridors_rebuilt is not None:
        report["corridorsRebuilt"] = {
            k: v for k, v in corridors_rebuilt.items() if not str(k).startswith("_")
        }
    return report


def cmd_unconnected(args: argparse.Namespace) -> Dict[str, Any]:
    """KiCad's own unconnected count after a zone refill (no kicad-cli needed)."""
    import pcbnew

    board = pcbnew.LoadBoard(args.board)
    try:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    except Exception:
        pass
    board.BuildConnectivity()
    return {"ok": True, "unconnected": board.GetConnectivity().GetUnconnectedCount(False)}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="autoroute_worker")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("export")
    p.add_argument("--board", required=True)
    p.add_argument("--dsn", required=True)
    p.add_argument("--region")
    p.add_argument("--report", required=True)
    p = sub.add_parser("import")
    p.add_argument("--board", required=True)
    p.add_argument("--ses", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--import-nets", dest="import_nets")
    p.add_argument("--lock-all-existing", dest="lock_all_existing", action="store_true")
    p.add_argument("--lock-routed", dest="lock_routed", action="store_true")
    p.add_argument("--corridors")
    p = sub.add_parser("ripup")
    p.add_argument("--board", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--report", required=True)
    p = sub.add_parser("audit")
    p.add_argument("--board", required=True)
    p.add_argument("--region")
    p.add_argument("--report", required=True)
    p = sub.add_parser("unconnected")
    p.add_argument("--board", required=True)
    p.add_argument("--report", required=True)
    p = sub.add_parser("check")
    p.add_argument("--report", required=True)
    args = parser.parse_args(argv)

    handler = {
        "export": cmd_export,
        "import": cmd_import,
        "unconnected": cmd_unconnected,
        "check": cmd_check,
        "ripup": cmd_ripup,
        "audit": cmd_audit,
    }[args.cmd]
    try:
        report = handler(args)
    except Exception as exc:
        report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    with open(args.report, "w", encoding="utf-8", newline="") as fh:
        json.dump(report, fh)
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
