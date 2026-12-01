"""Copper repair tools for a routed board (MCP_WISHLIST "repair" items).

* ``drop_plane_vias``  -- connect a pad or track end of a plane net to its plane with a
                          short stub and a via (spiral search for a legal via spot)
* ``merge_close_vias`` -- collapse same-net via pairs that violate hole-to-hole spacing
* ``merge_routes``     -- copy the routing of a region from a routed board copy, keeping
                          UUIDs (``commands.merge_routes``)
* ``escape_audit``     -- can each power/GND pin of a fine-pitch part still escape?
                          (``commands.pin_audit``)
* ``check_decap_orientation`` -- decoupling caps whose pads are swapped relative to the
                          IC pin pair they serve (``commands.pin_audit``)
* ``dedupe_tracks``    -- merge duplicate / overlapping collinear track fragments (Freerouting
                          import debris) and duplicate vias (``commands.track_cleanup``)
* ``widen_tracks``     -- widen segments of some nets wherever per-neighbour clearance allows
                          (``commands.track_cleanup``)
* ``repair_slivers``   -- move track segments out of sub-0.01 mm clearance errors, DRC-checked
                          (``commands.sliver_repair``, MCP_ISSUES #74)
* ``detour_report``    -- routed length vs pad MST per net, worst first
                          (``commands.copper_reports``)
* ``fix_duplicate_uuids`` -- fresh UUIDs for items that share one (``utils.uuid_audit``)

The helpers here (DRC report loading, uuid / ``REF.PAD`` resolution) are shared with
``unroute`` (``commands.board_edit``).

Mutating tools validate first and change nothing on a dry run; their writes go through
the interface's auto-save (they are in ``_BOARD_MUTATING_COMMANDS``). Removal uses
``delete_board_item`` (BOARD.Delete), never ``BOARD.Remove`` on drawings (KiCad 10 SWIG).

Ported and generalised from the BC_Player scripts ``drop_vias.py``, ``merge_close_vias.py``,
``drc_ripup.py`` and ``ripup_near.py``.
"""

from __future__ import annotations

import json
import logging
import math
import os
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from commands import copper_reports as reports_mod
from commands import merge_routes as merge_mod
from commands import pin_audit as audit_mod
from commands import track_cleanup as cleanup_mod
from commands import sliver_repair
from utils.board_items import delete_board_item
from utils.standards_profile import net_matches_any
from utils.summarize import group_counts, resolve_limit, summarize_items

from utils import copper_geometry as cg
from utils import poly2d as g

logger = logging.getLogger("kicad_interface")

# kicad-cli DRC violation types that involve misplaced copper (drc_ripup.py's set).
COPPER_DRC_TYPES = (
    "shorting_items",
    "clearance",
    "solder_mask_bridge",
    "hole_clearance",
    "hole_to_hole",
    "items_not_allowed",
    "copper_edge_clearance",
    "tracks_crossing",
    "track_width",
)
DRC_CATEGORIES = ("violations", "unconnected_items", "schematic_parity")
GOLDEN_ANGLE = 2.399963229728653
MIN_UUID_PREFIX = 4


def _fail(message: str, details: Any = None, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    out.update(extra)
    return out


def _r(v: float, nd: int = 4) -> float:
    return round(float(v), nd)


def item_uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


def item_kind(item: Any) -> str:
    cls = item.GetClass()
    return {"PCB_VIA": "via", "PCB_ARC": "arc", "PCB_TRACK": "track", "PAD": "pad"}.get(
        cls, cls.lower()
    )


def pad_label(pad: Any) -> str:
    try:
        return f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
    except Exception:
        return f"pad {pad.GetNumber()}"


# ---------------------------------------------------------------- item lookup


class ItemIndex:
    """Tracks, vias, arcs and pads of a board by uuid, with unique-prefix lookup."""

    def __init__(self, board: Any, pads: bool = True, zones: bool = False) -> None:
        self.by_uuid: Dict[str, Any] = {}
        for t in board.GetTracks():
            self.by_uuid[item_uuid(t)] = t
        if pads:
            for fp in board.GetFootprints():
                for p in fp.Pads():
                    self.by_uuid[item_uuid(p)] = p
        if zones:
            for z in board.Zones():
                self.by_uuid[item_uuid(z)] = z
        self.by_uuid.pop("", None)
        self._sorted: Optional[List[str]] = None

    def get(self, uuid: str) -> Any:
        return self.by_uuid.get(uuid)

    def resolve(self, key: str) -> Tuple[Any, Optional[str]]:
        """Exact uuid, else a unique prefix (at least 4 characters, e.g. query_region's 8)."""
        key = str(key).strip().lower()
        if key in self.by_uuid:
            return self.by_uuid[key], None
        if len(key) < MIN_UUID_PREFIX:
            return None, f"'{key}' is too short for a uuid prefix (need {MIN_UUID_PREFIX}+ chars)"
        hits = [u for u in self.by_uuid if u.startswith(key)]
        if len(hits) == 1:
            return self.by_uuid[hits[0]], None
        if not hits:
            return None, f"no item with uuid or uuid prefix '{key}'"
        return None, f"uuid prefix '{key}' is ambiguous ({len(hits)} items); give more characters"


def find_pad(board: Any, spec: str) -> Tuple[Any, Optional[str]]:
    """``"U101.7"`` -> PAD. The reference may itself contain dots; the pad number is last."""
    text = str(spec).strip()
    if "." not in text:
        return None, f"'{text}' is not a REF.PAD pin name"
    for cut in [i for i, c in enumerate(text) if c == "."][::-1]:
        ref, num = text[:cut], text[cut + 1 :]
        fp = board.FindFootprintByReference(ref)
        if fp is None:
            continue
        pads = [p for p in fp.Pads() if str(p.GetNumber()) == num]
        if not pads:
            return None, f"{ref} has no pad '{num}'"
        # Several pads may share a number (thermal pads); prefer one with a net.
        pads.sort(key=lambda p: 0 if p.GetNetname() else 1)
        return pads[0], None
    return None, f"no footprint for '{text}'"


def resolve_item(board: Any, index: ItemIndex, spec: Any) -> Tuple[Any, Optional[str]]:
    """A uuid / uuid prefix / ``REF.PAD`` string -> item."""
    if not isinstance(spec, str) or not spec.strip():
        return None, f"item must be a uuid or 'REF.PAD' string, got {spec!r}"
    item, err = index.resolve(spec)
    if item is not None:
        return item, None
    if "." in spec:
        pad, perr = find_pad(board, spec)
        if pad is not None:
            return pad, None
        return None, perr
    return None, err


def expand_nets(board: Any, patterns: Any) -> Tuple[List[str], Optional[str]]:
    """Net names matching ``patterns`` (names or globs); error names the unmatched ones."""
    if isinstance(patterns, str):
        patterns = [patterns]
    if not patterns or not isinstance(patterns, (list, tuple)):
        return [], "nets must be a non-empty list of net names or globs"
    names = [str(n) for n in board.GetNetsByName().keys() if str(n)]
    out: List[str] = []
    missing = []
    for p in patterns:
        hits = [n for n in names if net_matches_any(n, [str(p)])]
        if not hits:
            missing.append(p)
        out += [h for h in hits if h not in out]
    if missing:
        return [], f"no net matches {missing}"
    return out, None


# ---------------------------------------------------------------- DRC reports


def load_drc_report(path: str) -> List[Dict[str, Any]]:
    """Violations of a kicad-cli DRC JSON or of run_drc's ``*_drc_violations.json``.

    Each entry: ``{type, severity, category, items: [{uuid, description, pos}]}``.
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    out: List[Dict[str, Any]] = []
    raw = data.get("violations") or []
    if raw and isinstance(raw[0], dict) and "category" in raw[0]:
        for v in raw:  # run_drc's flattened file
            out.append(
                {
                    "type": v.get("type", "unknown"),
                    "severity": v.get("severity", "error"),
                    "category": v.get("category", "violations"),
                    "items": v.get("items") or [],
                }
            )
        return out
    for cat in DRC_CATEGORIES:
        for v in data.get(cat) or []:
            out.append(
                {
                    "type": v.get("type", "unknown"),
                    "severity": v.get("severity", "error"),
                    "category": cat,
                    "items": v.get("items") or [],
                }
            )
    return out


def fetch_drc(
    params: Dict[str, Any],
    save_board: Optional[Callable[[], Dict[str, Any]]],
    run_drc: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]],
) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any], Optional[str]]:
    """(violations, info, error). ``drcReport`` reuses a report; otherwise save + run DRC.

    The board is saved first (auto-save path) so kicad-cli checks the copper in memory.
    """
    report = params.get("drcReport")
    if report:
        path = os.path.abspath(os.path.expanduser(str(report)))
        if not os.path.isfile(path):
            return None, {}, f"drcReport not found: {path}"
        try:
            return load_drc_report(path), {"source": "drcReport"}, None
        except (OSError, ValueError) as exc:
            return None, {}, f"could not read drcReport {path}: {exc}"
    if run_drc is None:
        return None, {}, "DRC is not available here; pass drcReport (a kicad-cli DRC JSON)"
    if save_board is not None:
        status = save_board() or {}
        if not status.get("saved") and not str(status.get("skipped", "")).startswith("no "):
            reason = status.get("warning") or status.get("error") or status.get("skipped")
            return (
                None,
                {},
                f"the board could not be saved, so DRC would check stale copper: {reason}",
            )
    drc_params: Dict[str, Any] = {
        "detail": "summary",
        "limit": 0,
        "refillZones": params.get("refillZones", True),
        "standards": False,
    }
    if params.get("projectPath"):
        drc_params["projectPath"] = params["projectPath"]
    res = run_drc(drc_params) or {}
    if not res.get("success"):
        return None, {}, f"DRC failed: {res.get('message')} {res.get('errorDetails') or ''}".strip()
    path = str(res.get("violationsFile") or "")
    if not path or not os.path.isfile(path):
        return None, {}, "DRC ran but wrote no violations file"
    info = {"source": "run_drc", "total": (res.get("summary") or {}).get("total")}
    return load_drc_report(path), info, None


def drc_copper_uuids(
    violations: Iterable[Dict[str, Any]],
    types: Sequence[str],
    severities: Sequence[str] = ("error",),
) -> Tuple[Dict[str, List[str]], Dict[str, int]]:
    """{uuid: [violation types]} of every item named by a matching violation, and counts."""
    want = set(types)
    hits: Dict[str, List[str]] = {}
    by_type: Dict[str, int] = {}
    for v in violations:
        if v.get("category") != "violations" or v.get("type") not in want:
            continue
        if severities and v.get("severity", "error") not in severities:
            continue
        by_type[v["type"]] = by_type.get(v["type"], 0) + 1
        for it in v.get("items") or []:
            u = it.get("uuid")
            if u:
                hits.setdefault(u, [])
                if v["type"] not in hits[u]:
                    hits[u].append(v["type"])
    return hits, by_type


# ---------------------------------------------------------------- geometry helpers


pad_copper_layer = cg.pad_copper_layer


class ZoneRegion:
    """The fill (or, for an unfilled zone, the outline) of one zone on one layer, with
    banded point-in-polygon tests (fills have thousands of vertices)."""

    def __init__(self, layer: str, polys: List[List[Tuple[float, float]]], filled: bool):
        from commands.board_query import BandedPolygon

        self.layer = layer
        self.filled = filled
        self.polys = [BandedPolygon(pts) for pts in polys if len(pts) >= 3]

    def contains(self, x: float, y: float) -> bool:
        return sum(1 for bp in self.polys if bp.contains(x, y)) % 2 == 1


def zone_regions(
    board: Any, nets: Sequence[str], cu_names: Dict[int, str]
) -> Dict[str, List[ZoneRegion]]:
    """{net: [ZoneRegion]}: zone fills per copper layer, or outlines of unfilled zones."""
    from commands.board_query import poly_set_outlines

    wanted = set(nets)
    out: Dict[str, List[ZoneRegion]] = {}
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or z.GetNetname() not in wanted:
                continue
            filled = bool(z.IsFilled())
            for lid, name in cu_names.items():
                if not z.GetLayerSet().Contains(lid):
                    continue
                polys: List[List[Tuple[float, float]]] = []
                if filled:
                    polys = poly_set_outlines(z.GetFilledPolysList(lid))
                used_fill = bool(polys)
                if not polys:
                    polys = poly_set_outlines(z.Outline())
                out.setdefault(z.GetNetname(), []).append(ZoneRegion(name, polys, used_fill))
        except Exception as exc:
            logger.debug(f"zone_regions: skipped a zone: {exc}")
    return out


def board_holes(board: Any) -> List[Tuple[float, float, float]]:
    """(x, y, radius) mm of every via drill and pad hole."""
    holes = []
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            p = t.GetPosition()
            holes.append((cg.mm(p.x), cg.mm(p.y), cg.mm(t.GetDrillValue()) / 2))
    for fp in board.GetFootprints():
        for p in fp.Pads():
            try:
                d = p.GetDrillSize()
                if d.x > 0:
                    pos = p.GetPosition()
                    holes.append((cg.mm(pos.x), cg.mm(pos.y), cg.mm(max(d.x, d.y)) / 2))
            except Exception:
                continue
    return holes


def end_connections(board: Any, net: str, x: float, y: float, skip: Any = None) -> int:
    """Same-net track ends and vias at (x, y) (5 um tolerance) plus same-net pads whose
    bounding box holds the point: how well-connected a track end is."""
    skip_uuid = item_uuid(skip) if skip is not None else ""
    n = 0
    for t in board.GetTracks():
        if t.GetNetname() != net or (skip_uuid and item_uuid(t) == skip_uuid):
            continue
        pts = [t.GetPosition()] if t.GetClass() == "PCB_VIA" else [t.GetStart(), t.GetEnd()]
        n += sum(1 for p in pts if math.hypot(cg.mm(p.x) - x, cg.mm(p.y) - y) < 0.005)
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.GetNetname() != net:
                continue
            bb = p.GetBoundingBox()
            if cg.mm(bb.GetLeft()) <= x <= cg.mm(bb.GetRight()) and cg.mm(
                bb.GetTop()
            ) <= y <= cg.mm(bb.GetBottom()):
                n += 1
    return n


def _row(entry: Dict[str, Any], full: bool) -> Dict[str, Any]:
    """A drop_plane_vias result row without the status (the list says it) and, unless
    ``detail: full``, without the per-reason rejection counts."""
    out = {k: v for k, v in entry.items() if k != "status"}
    if not full:
        out.pop("rejected", None)
    return out


# ---------------------------------------------------------------- commands


class RepairCommands:
    """drop_plane_vias / merge_close_vias / merge_routes / escape_audit /
    check_decap_orientation on the live board (read through ``board_provider``)."""

    def __init__(
        self,
        board_provider: Callable[[], Any],
        save_board: Optional[Callable[[], Dict[str, Any]]] = None,
        run_drc: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self._board_provider = board_provider
        self.save_board = save_board
        self.run_drc = run_drc

    @property
    def board(self) -> Any:
        return self._board_provider()

    def _editor(self):
        from commands.board_edit import BoardEditCommands

        return BoardEditCommands(self.board, save_board=self.save_board, run_drc=self.run_drc)

    def _guard(self, name: str, run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        if not self.board:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            return run()
        except ValueError as exc:
            return _fail(f"Invalid {name} request; the board is unchanged", str(exc))
        except Exception as exc:
            logger.exception(f"{name} failed")
            return _fail(f"{name} failed; the board is unchanged", f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------ public tools

    def drop_plane_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("drop_plane_vias", lambda: self._drop_plane_vias(params or {}))

    def merge_close_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("merge_close_vias", lambda: self._merge_close_vias(params or {}))

    def merge_routes(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("merge_routes", lambda: merge_mod.merge_routes(self, params or {}))

    def escape_audit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("escape_audit", lambda: audit_mod.escape_audit(self.board, params or {}))

    def check_decap_orientation(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard(
            "check_decap_orientation",
            lambda: audit_mod.check_decap_orientation(self.board, params or {}),
        )

    def dedupe_tracks(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard(
            "dedupe_tracks",
            lambda: self._finish(
                params, self._baseline(params), cleanup_mod.dedupe_tracks(self.board, params or {})
            ),
        )

    def widen_tracks(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard(
            "widen_tracks",
            lambda: self._finish(
                params, self._baseline(params), cleanup_mod.widen_tracks(self.board, params or {})
            ),
        )

    def repair_slivers(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard(
            "repair_slivers",
            lambda: self._finish(
                params, None, sliver_repair.repair_slivers(self.board, params or {})
            ),
        )

    def detour_report(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard(
            "detour_report", lambda: reports_mod.detour_report(self.board, params or {})
        )

    def fix_duplicate_uuids(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from utils import uuid_audit

        def run() -> Dict[str, Any]:
            p = params or {}
            dry = bool(p.get("dryRun", False))
            limit = p.get("limit")
            res = uuid_audit.fix_board(
                self.board, dry_run=dry, limit=10 if limit is None else max(0, int(limit))
            )
            if dry or not res["reassigned"]:
                res["_skipAutoSave"] = True
                return res
            res["hint"] = "run_drc again: its messages now name each item by its own UUID"
            return self._editor()._commit(res, p, changed=True)

        return self._guard("fix_duplicate_uuids", run)

    def _baseline(self, params: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """DRC baseline for drcDelta, taken before a planner edits the board."""
        params = params or {}
        if params.get("dryRun"):
            return None
        return self._editor()._drc_baseline(params)

    def _finish(
        self,
        params: Optional[Dict[str, Any]],
        baseline: Optional[Dict[str, Any]],
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Commit a planner's edit; dry runs and no-ops skip the auto-save."""
        params = params or {}
        changed = result.pop("_changed", None)
        if changed is None:
            counts = result.get("counts") or {}
            changed = bool(counts.get("groups") or counts.get("duplicateVias"))
        if result.get("dryRun") or not changed:
            result["_skipAutoSave"] = True
            return result
        return self._editor()._commit(result, params, changed=True, baseline=baseline)

    # ------------------------------------------------------------ drop_plane_vias

    def _drop_plane_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import pcbnew

        board = self.board
        nets, err = expand_nets(board, params.get("nets"))
        if err:
            raise ValueError(err)
        specs = params.get("items") or []
        if isinstance(specs, str):
            specs = [specs]
        from_drc = bool(params.get("fromDrc"))
        if not specs and not from_drc:
            raise ValueError("give items (uuids, uuid prefixes or 'REF.PAD') or fromDrc: true")
        region = None
        if params.get("region") is not None:
            region = g.parse_polygon(params["region"])
        rmax = float(params.get("maxDistanceMm", 2.0))
        if not 0 < rmax <= 10:
            raise ValueError("maxDistanceMm must be in (0, 10]")
        via_size = params.get("viaSize")
        via_drill = params.get("drill")
        stub_width = params.get("stubWidth")
        locked = bool(params.get("locked", False))
        require_zone = params.get("requirePlaneZone", True) is not False
        force = bool(params.get("force", False))
        dry = bool(params.get("dryRun", False))
        limit = resolve_limit(params)
        full = str(params.get("detail", "")).lower() == "full"

        index = ItemIndex(board, pads=True, zones=True)
        results: List[Dict[str, Any]] = []
        targets: List[Dict[str, Any]] = []
        seen: set = set()

        def add_target(item: Any, label: str, pos: Optional[Tuple[float, float]]) -> None:
            u = item_uuid(item)
            if u in seen:
                return
            seen.add(u)
            targets.append({"item": item, "label": label, "pos": pos})

        for spec in specs:
            item, ierr = resolve_item(board, index, spec)
            if item is None:
                results.append({"item": spec, "status": "notFound", "reason": ierr})
                continue
            add_target(item, str(spec), None)
        drc_info: Dict[str, Any] = {}
        if from_drc:
            violations, drc_info, derr = fetch_drc(params, self.save_board, self.run_drc)
            if derr:
                raise ValueError(derr)
            count = 0
            for v in violations or []:
                if v.get("category") != "unconnected_items":
                    continue
                count += 1
                for it in v.get("items") or []:
                    obj = index.get(it.get("uuid") or "")
                    if obj is None or obj.GetClass() in ("ZONE", "PCB_VIA"):
                        continue
                    if obj.GetNetname() not in nets:
                        continue
                    pos = it.get("pos") or {}
                    xy = (float(pos["x"]), float(pos["y"])) if "x" in pos and "y" in pos else None
                    label = pad_label(obj) if obj.GetClass() == "PAD" else item_uuid(obj)[:8]
                    add_target(obj, label, xy)
            drc_info["unconnectedEntries"] = count

        shapes, cu_names = cg.collect_copper(board, pcbnew)
        cu = list(cu_names.values())
        cu_ids = {name: lid for lid, name in cu_names.items()}
        index_shapes = cg.SpatialIndex(shapes + cg.keepout_shapes(board, pcbnew, cu_names))
        outlines = cg.board_outlines(board, pcbnew)
        edges = cg.SpatialIndex(cg.outline_edges(outlines))
        holes = board_holes(board)
        rules = cg.Rules(board)
        planes = zone_regions(board, nets, cu_names)
        smd_pads = [
            s for s in shapes if s.role == "pad" and not s.meta.get("pth") and s.kind != "hole"
        ]
        smd_index = cg.SpatialIndex(smd_pads)

        conn = None
        warnings: List[str] = []
        if not force:
            from commands.board_query import connectivity

            conn, cerr = connectivity(board)
            if cerr:
                warnings.append("connectivity unavailable; pads already on a plane are not skipped")
                conn = None

        def on_plane(item: Any, net: str, layer: str) -> Tuple[bool, List[str]]:
            """Whether the item's copper island reaches a same-net zone on ANOTHER layer
            (a pour on the item's own layer may be an island that never meets the plane)."""
            if conn is None:
                return False, []
            try:
                members = list(conn.GetConnectedItems(item))
            except Exception:
                return False, []
            uuids = [item_uuid(m) for m in members if hasattr(m, "GetClass")]
            own = cu_ids.get(layer)
            for m in members:
                try:
                    if m.GetClass() != "ZONE" or m.GetNetname() != net:
                        continue
                    if any(lid != own and m.GetLayerSet().Contains(lid) for lid in cu_names):
                        return True, uuids
                except Exception:
                    continue
            return False, uuids

        def in_plane(net: str, x: float, y: float, not_layer: str) -> bool:
            if not require_zone:
                return True
            for zr in planes.get(net, []):
                if zr.layer != not_layer and zr.contains(x, y):
                    return True
            return False

        def via_reason(net: str, x: float, y: float, vr: float, drill: float, layer: str):
            if not cg.inside_board(x, y, outlines):
                return "outsideBoard"
            for e in edges.query(x - 2, y - 2, x + 2, y + 2):
                if e.distance(x, y) - vr < rules.edge_clearance - 1e-6:
                    return "boardEdge"
            if not in_plane(net, x, y, layer):
                return "outsidePlane"
            for hx, hy, hr in holes:
                if abs(hx - x) < 3 and abs(hy - y) < 3:
                    if math.hypot(hx - x, hy - y) - hr - drill / 2 < rules.hole_to_hole - 1e-6:
                        return "holeToHole"
            for s in smd_index.query(x - vr - 0.1, y - vr - 0.1, x + vr + 0.1, y + vr + 0.1):
                if s.distance(x, y) - vr < 0.05:
                    return "viaInPad"
            reach = vr + 1.0
            for s in index_shapes.query(x - reach, y - reach, x + reach, y + reach):
                if s.role == "keepout":
                    if s.meta.get("noVias") and s.distance(x, y) < vr:
                        return "keepout"
                    continue
                if not s.layers or s.net == net:
                    continue
                need = rules.hole_clearance if s.role == "hole" else rules.clearance(net, s.net)
                if s.distance(x, y) - vr < need - 1e-6:
                    return "clearance"
            return None

        def stub_ok(net: str, layer: str, a, b, hw: float) -> bool:
            x0, y0 = min(a[0], b[0]) - 1.5, min(a[1], b[1]) - 1.5
            x1, y1 = max(a[0], b[0]) + 1.5, max(a[1], b[1]) + 1.5
            for s in index_shapes.query(x0, y0, x1, y1):
                if layer not in s.layers:
                    continue
                if s.role == "keepout":
                    if s.meta.get("noTracks") and s.segment_distance(a, b) < hw:
                        return False
                    continue
                if s.net == net and s.role != "hole":
                    continue
                need = rules.hole_clearance if s.role == "hole" else rules.clearance(net, s.net)
                if s.segment_distance(a, b) - hw < need - 1e-6:
                    return False
            for e in edges.query(x0, y0, x1, y1):
                if e.segment_distance(a, b) - hw < rules.edge_clearance - 1e-6:
                    return False
            return True

        planned: List[Dict[str, Any]] = []
        served: set = set()
        smd_attr = getattr(pcbnew, "PAD_ATTRIB_SMD", None)
        conn_attr = getattr(pcbnew, "PAD_ATTRIB_CONN", -99)
        for tg in targets:
            item, label = tg["item"], tg["label"]
            net = item.GetNetname()
            entry: Dict[str, Any] = {"item": label, "net": net}
            results.append(entry)
            kind = item_kind(item)
            if net not in nets:
                entry.update(status="skipped", reason=f"net {net!r} is not in nets")
                continue
            if kind in ("via", "zone"):
                entry.update(status="skipped", reason=f"a {kind} needs no plane via")
                continue
            anchor_pts: List[Tuple[float, float]]
            if kind == "pad":
                if item.GetAttribute() not in (smd_attr, conn_attr):
                    entry.update(status="skipped", reason="through-hole pad (reaches every layer)")
                    continue
                layer = pad_copper_layer(item, cu_names)
                p = item.GetPosition()
                anchor_pts = [(cg.mm(p.x), cg.mm(p.y))]
                bb = item.GetBoundingBox()
                pad_min = min(cg.mm(bb.GetWidth()), cg.mm(bb.GetHeight()))
                width = float(stub_width or min(rules.for_net(net)["track_width"], pad_min))
            else:
                layer = cu_names.get(item.GetLayer())
                ends = [item.GetStart(), item.GetEnd()]
                anchor_pts = [(cg.mm(e.x), cg.mm(e.y)) for e in ends]
                pos = tg["pos"]
                anchor_pts.sort(
                    key=lambda pt: (
                        end_connections(board, net, pt[0], pt[1], skip=item),
                        math.hypot(pt[0] - pos[0], pt[1] - pos[1]) if pos else 0.0,
                    )
                )
                width = float(stub_width or cg.mm(item.GetWidth()))
            if layer is None:
                entry.update(status="skipped", reason="not on an enabled copper layer")
                continue
            if region is not None and not any(g.point_in_polygon(pt, region) for pt in anchor_pts):
                entry.update(status="skipped", reason="outside region")
                continue
            uid = item_uuid(item)
            if uid in served:
                entry.update(status="skipped", reason="its island got a via earlier in this call")
                continue
            already, members = on_plane(item, net, layer)
            if already:
                entry.update(status="alreadyOnPlane")
                continue
            if require_zone and not planes.get(net):
                entry.update(status="unclosed", reason=f"net {net} has no zone to reach")
                continue
            nr = rules.for_net(net)
            vsize = float(via_size or nr["via_diameter"])
            vdrill = float(via_drill or nr["via_drill"])
            vr = vsize / 2
            found = None
            reasons: Dict[str, int] = {}
            outer: Dict[str, int] = {}  # rejections in the outer half of the search
            for ax, ay in anchor_pts:
                k = 0
                while True:
                    r = 0.1 * math.sqrt(k)
                    if r > rmax:
                        break
                    ang = k * GOLDEN_ANGLE
                    k += 1
                    vx, vy = _r(ax + r * math.cos(ang)), _r(ay + r * math.sin(ang))
                    why = via_reason(net, vx, vy, vr, vdrill, layer)
                    if why is None and r > 1e-6:
                        if not stub_ok(net, layer, (ax, ay), (vx, vy), width / 2):
                            why = "stubClearance"
                    if why:
                        reasons[why] = reasons.get(why, 0) + 1
                        if r >= rmax / 2:
                            outer[why] = outer.get(why, 0) + 1
                        continue
                    found = (r, ax, ay, vx, vy)
                    break
                if found:
                    break
            if not found:
                # Near the anchor every spot is "in the pad"; what blocks the outer ring
                # is the useful answer.
                tally = outer or reasons
                main = max(tally.items(), key=lambda kv: kv[1])[0] if tally else "noSite"
                entry.update(status="unclosed", reason=main, rejected=reasons)
                continue
            r, ax, ay, vx, vy = found
            entry.update(
                status="closed",
                via=[vx, vy],
                stubMm=_r(r, 3),
                layer=layer,
            )
            index_shapes.add(
                cg.Shape("circle", (vx, vy, vr), cu, net, "via", meta={"drill": vdrill})
            )
            holes.append((vx, vy, vdrill / 2))
            if r > 1e-6:
                index_shapes.add(
                    cg.Shape("capsule", (ax, ay, vx, vy, width / 2), [layer], net, "track")
                )
            served.update(members)
            served.add(uid)
            planned.append(
                {"net": net, "via": (vx, vy, vsize, vdrill), "stub": (ax, ay, width, layer, r)}
            )

        baseline = None
        if not dry and planned:
            editor = self._editor()
            baseline = editor._drc_baseline(params)
            self._write_plane_vias(planned, locked, cu_ids)
        closed = [e for e in results if e.get("status") == "closed"]
        unclosed = [e for e in results if e.get("status") == "unclosed"]
        status_counts = group_counts(results, lambda e: e.get("status"))
        msg = (
            f"{'Would close' if dry else 'Closed'} {len(closed)} of "
            f"{len(closed) + len(unclosed)} gap(s) with a stub + via"
        )
        if status_counts.get("alreadyOnPlane"):
            msg += f"; {status_counts['alreadyOnPlane']} item(s) were already on their plane"
        result: Dict[str, Any] = {
            "success": True,
            "dryRun": dry,
            "message": msg,
            "counts": status_counts,
            "closedByNet": group_counts(closed, lambda e: e["net"]),
            "unclosedByReason": group_counts(unclosed, lambda e: e.get("reason")),
            **summarize_items([_row(e, full) for e in closed], limit, "closed"),
            **summarize_items([_row(e, full) for e in unclosed], limit, "unclosed"),
        }
        others = [e for e in results if e.get("status") not in ("closed", "unclosed")]
        if others:
            result.update(summarize_items([_row(e, full) for e in others], limit, "other"))
        if drc_info:
            result["drc"] = drc_info
        if warnings:
            result["warnings"] = warnings
        if planned and not dry:
            result["hint"] = "refill zones (refill_zones) so the planes connect to the new vias"
        if dry or not planned:
            result["_skipAutoSave"] = True
            return result
        return self._editor()._commit(result, params, changed=True, baseline=baseline)

    def _write_plane_vias(
        self, planned: Sequence[Dict[str, Any]], locked: bool, cu_ids: Dict[str, int]
    ) -> None:
        import pcbnew

        board = self.board
        added: List[Any] = []
        mm = pcbnew.FromMM
        try:
            for p in planned:
                netinfo = board.FindNet(p["net"])
                ax, ay, width, layer, r = p["stub"]
                vx, vy, size, drill = p["via"]
                if r > 1e-6:
                    t = pcbnew.PCB_TRACK(board)
                    t.SetStart(pcbnew.VECTOR2I(mm(ax), mm(ay)))
                    t.SetEnd(pcbnew.VECTOR2I(mm(vx), mm(vy)))
                    t.SetWidth(mm(width))
                    t.SetLayer(cu_ids[layer])
                    t.SetNet(netinfo)
                    t.SetLocked(locked)
                    board.Add(t)
                    added.append(t)
                v = pcbnew.PCB_VIA(board)
                v.SetPosition(pcbnew.VECTOR2I(mm(vx), mm(vy)))
                try:
                    v.SetWidth(mm(size))
                except TypeError:
                    v.SetWidth(pcbnew.F_Cu, mm(size))
                v.SetDrill(mm(drill))
                v.SetNet(netinfo)
                v.SetLocked(locked)
                board.Add(v)
                added.append(v)
        except Exception:
            for item in added:
                try:
                    delete_board_item(board, item)
                except Exception:
                    pass
            raise

    # ------------------------------------------------------------ merge_close_vias

    def _merge_close_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import pcbnew

        board = self.board
        nets = None
        if params.get("nets"):
            nets, err = expand_nets(board, params.get("nets"))
            if err:
                raise ValueError(err)
        region = g.parse_polygon(params["region"]) if params.get("region") is not None else None
        rules = cg.Rules(board)
        gap = float(params["minGapMm"]) if params.get("minGapMm") is not None else None
        if gap is None:
            gap = rules.hole_to_hole
        tol = float(params.get("endToleranceMm", 0.005))
        dry = bool(params.get("dryRun", False))
        limit = resolve_limit(params)
        stack = list(board.GetEnabledLayers().CuStack())

        def pos(v: Any) -> Tuple[float, float]:
            p = v.GetPosition()
            return cg.mm(p.x), cg.mm(p.y)

        vias_by_net: Dict[str, List[Any]] = {}
        segs_by_net: Dict[str, List[Any]] = {}
        for t in board.GetTracks():
            net = t.GetNetname()
            if not net or (nets is not None and net not in nets):
                continue
            if t.GetClass() == "PCB_VIA":
                if region is not None and not g.point_in_polygon(pos(t), region):
                    continue
                vias_by_net.setdefault(net, []).append(t)
            else:
                segs_by_net.setdefault(net, []).append(t)

        def ends_at(v: Any) -> List[Tuple[Any, str]]:
            x, y = pos(v)
            out = []
            for s in segs_by_net.get(v.GetNetname(), []):
                for which, p in (("start", s.GetStart()), ("end", s.GetEnd())):
                    if math.hypot(cg.mm(p.x) - x, cg.mm(p.y) - y) <= tol:
                        out.append((s, which))
            return out

        def span(v: Any) -> set:
            try:
                return set(stack[stack.index(v.TopLayer()) : stack.index(v.BottomLayer()) + 1])
            except ValueError:
                return set(stack)

        used: set = set()
        merges: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        for net, vias in vias_by_net.items():
            vias.sort(key=lambda v: pos(v))
            for i, a in enumerate(vias):
                ax, ay = pos(a)
                for b in vias[i + 1 :]:
                    bx, by = pos(b)
                    if bx - ax > 5:
                        break
                    # One merge per via per call: a via kept in one merge is not dropped
                    # in another (its track ends would be stale); a re-run handles chains.
                    if id(a) in used or id(b) in used:
                        continue
                    d = math.hypot(ax - bx, ay - by)
                    hole_gap = d - cg.mm(a.GetDrillValue()) / 2 - cg.mm(b.GetDrillValue()) / 2
                    if hole_gap >= gap - 1e-6:
                        continue
                    ea, eb = ends_at(a), ends_at(b)
                    ka = (bool(a.IsLocked()), len(ea))
                    kb = (bool(b.IsLocked()), len(eb))
                    keep, drop, moved = (a, b, eb) if ka >= kb else (b, a, ea)
                    info = {
                        "net": net,
                        "keep": [_r(c, 4) for c in pos(keep)],
                        "drop": [_r(c, 4) for c in pos(drop)],
                        "holeGapMm": _r(hole_gap, 4),
                    }
                    if a.IsLocked() and b.IsLocked():
                        skipped.append({**info, "reason": "both vias are locked"})
                        continue
                    if any(s.GetClass() == "PCB_ARC" for s, _ in moved):
                        skipped.append({**info, "reason": "an arc ends on the dropped via"})
                        continue
                    if not {s.GetLayer() for s, _ in moved} <= span(keep):
                        skipped.append({**info, "reason": "the kept via does not span the layers"})
                        continue
                    kx, ky = pos(keep)
                    zero = []
                    for s, which in moved:
                        other = s.GetEnd() if which == "start" else s.GetStart()
                        if math.hypot(cg.mm(other.x) - kx, cg.mm(other.y) - ky) <= tol:
                            zero.append(s)
                    info.update(retargeted=len(moved) - len(zero), removedStubs=len(zero))
                    merges.append({**info, "_keep": keep, "_drop": drop, "_moved": moved})
                    used.update((id(keep), id(drop)))

        baseline = None
        if not dry and merges:
            baseline = self._editor()._drc_baseline(params)
            for m in merges:
                target = m["_keep"].GetPosition()
                for s, which in m["_moved"]:
                    other = s.GetEnd() if which == "start" else s.GetStart()
                    kp = m["_keep"].GetPosition()
                    if math.hypot(cg.mm(other.x - kp.x), cg.mm(other.y - kp.y)) <= tol:
                        delete_board_item(board, s)
                        continue
                    (s.SetStart if which == "start" else s.SetEnd)(
                        pcbnew.VECTOR2I(target.x, target.y)
                    )
                delete_board_item(board, m["_drop"])
            try:
                board.SetModified()
            except Exception:
                pass
        rows = [{k: v for k, v in m.items() if not k.startswith("_")} for m in merges]
        result: Dict[str, Any] = {
            "success": True,
            "dryRun": dry,
            "message": (
                f"{'Would merge' if dry else 'Merged'} {len(rows)} close via pair(s)"
                + (f"; skipped {len(skipped)}" if skipped else "")
            ),
            "minGapMm": _r(gap, 4),
            "byNet": group_counts(rows, lambda m: m["net"]),
            **summarize_items(rows, limit, "merged"),
        }
        if skipped:
            result.update(summarize_items(skipped, limit, "skipped"))
        if dry or not merges:
            result["_skipAutoSave"] = True
            return result
        return self._editor()._commit(result, params, changed=True, baseline=baseline)


def board_repair_routes(
    board_provider: Callable[[], Any],
    save_board: Optional[Callable[[], Dict[str, Any]]] = None,
    run_drc: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Callable]:
    repair = RepairCommands(board_provider, save_board=save_board, run_drc=run_drc)
    return {
        "drop_plane_vias": repair.drop_plane_vias,
        "merge_close_vias": repair.merge_close_vias,
        "merge_routes": repair.merge_routes,
        "escape_audit": repair.escape_audit,
        "check_decap_orientation": repair.check_decap_orientation,
        "dedupe_tracks": repair.dedupe_tracks,
        "widen_tracks": repair.widen_tracks,
        "repair_slivers": repair.repair_slivers,
        "detour_report": repair.detour_report,
        "fix_duplicate_uuids": repair.fix_duplicate_uuids,
    }
