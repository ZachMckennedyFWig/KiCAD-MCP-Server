"""Justified DRC exclusions kept in the project (``add_drc_exclusion``, ``list_drc_exclusions``).

KiCad stores exclusions in ``<project>.kicad_pro`` under
``board.design_settings.drc_exclusions`` as ``[key, comment]`` pairs (plain strings in
older files). The key is the serialized DRC marker:
``<type>|<x_nm>|<y_nm>|<main item uuid>|<aux item uuid>``, where x/y is where DRC put
the marker, which kicad-cli's JSON report does not give (MCP_ISSUES Part 4 #30).

``add_drc_exclusion`` therefore runs kicad-cli DRC, finds the violations of the given
type that involve the given refs, computes candidate marker positions (for
``courtyards_overlap`` the courtyard collision point, exactly as KiCad's DRC computes it;
otherwise the item positions), writes every candidate with a tagged comment, runs DRC
again and keeps only the keys KiCad actually matched. The reason is stored as KiCad's
exclusion comment and mirrored in ``<project>.kicad_mcp.json`` (``drcExclusions``), and
the in-memory board's design settings are updated so a later board save keeps them.
"""

import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils import mcp_project_settings
from utils.subprocess_flags import windows_no_console_flags
from utils.summarize import group_counts, resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

NIL_UUID = "00000000-0000-0000-0000-000000000000"
_TAG = " [mcp-candidate:{}]"
_TAG_RE = re.compile(r" \[mcp-candidate:(\d+)\]$")


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


# --------------------------------------------------------------------------- #
# .kicad_pro access
# --------------------------------------------------------------------------- #


def project_file(board_file: str) -> Path:
    return Path(board_file).with_suffix(".kicad_pro")


def read_exclusions(pro: Path) -> List[Tuple[str, str]]:
    """``[(key, comment)]`` from a .kicad_pro (both the pair and the plain-string forms)."""
    try:
        data = json.loads(pro.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = ((data.get("board") or {}).get("design_settings") or {}).get("drc_exclusions") or []
    out = []
    for entry in raw:
        if isinstance(entry, str):
            out.append((entry, ""))
        elif isinstance(entry, list) and entry and isinstance(entry[0], str):
            out.append((entry[0], str(entry[1]) if len(entry) > 1 else ""))
    return out


def write_exclusions(pro: Path, entries: List[Tuple[str, str]]) -> None:
    data = json.loads(pro.read_text(encoding="utf-8"))
    ds = data.setdefault("board", {}).setdefault("design_settings", {})
    ds["drc_exclusions"] = [[k, c] for k, c in entries]
    tmp = pro.with_name(pro.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, pro)


def parse_key(key: str) -> Dict[str, Any]:
    parts = key.split("|")
    out: Dict[str, Any] = {"type": parts[0], "key": key}
    if len(parts) >= 5:
        try:
            out["x"], out["y"] = int(parts[1]) / 1e6, int(parts[2]) / 1e6
        except ValueError:
            pass
        out["uuids"] = [u for u in parts[3:5] if u and u != NIL_UUID]
    return out


def make_key(vtype: str, x_nm: int, y_nm: int, main: str, aux: str) -> str:
    return f"{vtype}|{int(x_nm)}|{int(y_nm)}|{main}|{aux or NIL_UUID}"


# --------------------------------------------------------------------------- #
# kicad-cli
# --------------------------------------------------------------------------- #


def run_cli_drc(board_file: str, timeout: int = 600) -> Dict[str, Any]:
    from utils.kicad_cli import kicad_cli_not_found_message, resolve_kicad_cli

    cli = resolve_kicad_cli()
    if not cli:
        raise RuntimeError(kicad_cli_not_found_message())
    fd, out = tempfile.mkstemp(suffix=".json", prefix="kicad_mcp_excl_")
    os.close(fd)
    try:
        cmd = [cli, "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all"]
        cmd += ["--severity-exclusions", "--output", out, board_file]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
        if not os.path.getsize(out):
            raise RuntimeError(f"kicad-cli DRC failed: {(proc.stderr or proc.stdout)[-500:]}")
        return json.loads(Path(out).read_text(encoding="utf-8"))
    finally:
        try:
            os.unlink(out)
        except OSError:
            pass


def _violations(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for category in ("violations", "unconnected_items"):
        for v in report.get(category) or []:
            out.append(v)
    return out


def _mentions(desc: str, ref: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(ref)}(?![A-Za-z0-9_])", desc or "") is not None


def match_violations(
    report: Dict[str, Any], vtype: str, refs: List[str], uuids: List[str]
) -> List[Dict[str, Any]]:
    out = []
    for v in _violations(report):
        if v.get("type") != vtype:
            continue
        items = v.get("items") or []
        descs = " ; ".join(str(i.get("description", "")) for i in items)
        ids = {i.get("uuid") for i in items}
        if refs and not all(_mentions(descs, r) for r in refs):
            continue
        if uuids and not set(uuids) <= ids:
            continue
        out.append(v)
    return out


# --------------------------------------------------------------------------- #
# Marker positions
# --------------------------------------------------------------------------- #


def courtyard_collision(board: Any, uuid_a: str, uuid_b: str) -> List[Tuple[int, int]]:
    """Where KiCad's courtyard test puts the marker: ``SHAPE_POLY_SET::Collide``'s
    location for the two footprints' courtyards (front, then back)."""
    import pcbnew

    fps = {}
    for fp in board.GetFootprints():
        u = fp.m_Uuid.AsString()
        if u in (uuid_a, uuid_b):
            fps[u] = fp
    if len(fps) != 2:
        return []
    a, b = fps[uuid_a], fps[uuid_b]
    out = []
    for fp in (a, b):
        try:
            fp.BuildCourtyardCaches()
        except Exception:
            pass
    for layer in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
        try:
            ca, cb = a.GetCourtyard(layer), b.GetCourtyard(layer)
            if not ca.OutlineCount() or not cb.OutlineCount():
                continue
            for first, second in ((ca, cb), (cb, ca)):
                loc = pcbnew.VECTOR2I(0, 0)
                if first.Collide(second, 0, None, loc):
                    out.append((loc.x, loc.y))
        except Exception:
            logger.debug("courtyard collide failed", exc_info=True)
    return out


def _resolve(board: Any, uuid: str) -> Any:
    import pcbnew

    try:
        kiid = pcbnew.KIID(uuid)
        getter = getattr(board, "ResolveItem", None) or board.GetItem
        item = getter(kiid)
        return item if item is not None and hasattr(item, "GetEffectiveShape") else None
    except Exception:
        return None


def shape_collisions(board: Any, uuid_a: str, uuid_b: Optional[str]) -> List[Tuple[int, int]]:
    """Candidate marker points from the items themselves: an item's exact position, and
    for two items the ``SHAPE::Collide`` location of their effective shapes at the
    clearances DRC tests commonly use."""
    import pcbnew

    a = _resolve(board, uuid_a)
    if a is None:
        return []
    out: List[Tuple[int, int]] = []
    try:
        p = a.GetPosition()
        out.append((int(p.x), int(p.y)))
    except Exception:
        pass
    b = _resolve(board, uuid_b) if uuid_b and uuid_b != NIL_UUID else None
    if b is None:
        return out
    try:
        sa, sb = a.GetEffectiveShape(), b.GetEffectiveShape()
    except Exception:
        return out
    for clr in (0, 100000, 150000, 200000, 250000, 300000, 500000):
        for first, second in ((sa, sb), (sb, sa)):
            loc = pcbnew.VECTOR2I(0, 0)
            try:
                if first.Collide(second, clr, None, loc):
                    pt = (int(loc.x), int(loc.y))
                    if pt not in out:
                        out.append(pt)
            except Exception:
                break
    return out


def candidate_keys(board: Any, v: Dict[str, Any]) -> List[str]:
    items = v.get("items") or []
    if not items:
        return []
    main = items[0].get("uuid") or NIL_UUID
    aux = items[1].get("uuid") if len(items) > 1 else NIL_UUID
    vtype = v["type"]
    positions: List[Tuple[int, int]] = []
    if vtype == "courtyards_overlap" and board is not None and len(items) > 1:
        positions += courtyard_collision(board, main, aux)
    if board is not None:
        positions += shape_collisions(board, main, aux)
    pts = [i.get("pos") for i in items if isinstance(i.get("pos"), dict)]
    for p in pts:
        positions.append((round(p["x"] * 1e6), round(p["y"] * 1e6)))
    if len(pts) == 2:
        positions.append(
            (round((pts[0]["x"] + pts[1]["x"]) * 5e5), round((pts[0]["y"] + pts[1]["y"]) * 5e5))
        )
    seen, keys = set(), []
    for x, y in positions:
        k = make_key(vtype, x, y, main, aux)
        if k not in seen:
            seen.add(k)
            keys.append(k)
    return keys


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


class DrcExclusionCommands:
    def __init__(
        self,
        board_provider: Callable[[], Any],
        drc_runner: Callable[[str], Dict[str, Any]] = run_cli_drc,
    ):
        self._board = board_provider
        self._drc = drc_runner

    def _paths(self, params: Dict[str, Any]) -> Tuple[Optional[str], Optional[Path], Optional[str]]:
        board = self._board()
        bfile = params.get("boardPath") or (board.GetFileName() if board else None)
        if not bfile:
            return None, None, "No board is loaded"
        pro = project_file(bfile)
        if not pro.is_file():
            return None, None, f"{pro.name} not found next to the board: exclusions live there"
        return str(bfile), pro, None

    def _ref_map(self) -> Dict[str, str]:
        board = self._board()
        out: Dict[str, str] = {}
        if not board:
            return out
        try:
            for fp in board.GetFootprints():
                ref = fp.GetReference()
                out[fp.m_Uuid.AsString()] = ref
                for pad in fp.Pads():
                    out[pad.m_Uuid.AsString()] = f"{ref}.{pad.GetNumber()}"
        except Exception:
            logger.debug("uuid map failed", exc_info=True)
        return out

    def _sync_memory(self, entries: List[Tuple[str, str]], removed: List[str]) -> bool:
        """Mirror the exclusions into the in-memory design settings so a later
        pcbnew save of the project does not drop them."""
        board = self._board()
        if not board:
            return False
        try:
            ds = board.GetDesignSettings()
            for key in removed:
                ds.m_DrcExclusions.discard(key)
            for key, comment in entries:
                ds.m_DrcExclusions.insert(key)
                ds.m_DrcExclusionComments[key] = comment
            return True
        except Exception:
            logger.debug("in-memory exclusion sync failed", exc_info=True)
            return False

    def add_drc_exclusion(self, params: Dict[str, Any]) -> Dict[str, Any]:
        vtype = str(params.get("type") or "").strip()
        reason = str(params.get("reason") or "").strip()
        refs = params.get("refs") or []
        refs = [r.strip() for r in refs.split(",")] if isinstance(refs, str) else list(refs)
        uuids = list(params.get("uuids") or [])
        if not vtype:
            return _fail("type is required (the DRC violation type, e.g. courtyards_overlap)")
        if not reason:
            return _fail("reason is required: an exclusion must say why it is acceptable")
        if not refs and not uuids:
            return _fail("refs (or uuids) are required to pick the violations to exclude")
        bfile, pro, err = self._paths(params)
        if err:
            return _fail(err)
        try:
            report = self._drc(bfile)
        except Exception as exc:
            return _fail(f"DRC failed: {exc}")
        matches = match_violations(report, vtype, refs, uuids)
        if not matches:
            types = group_counts(_violations(report), lambda v: v.get("type"), 15)
            return _fail(
                f"No {vtype} violation involving {', '.join(refs or uuids)} in the DRC report",
                {"violationTypes": types},
            )
        max_n = int(params.get("maxViolations", 20))
        if len(matches) > max_n and not params.get("all"):
            return _fail(
                f"{len(matches)} {vtype} violations match; narrow refs or pass all: true "
                f"(limit {max_n})"
            )
        already = [v for v in matches if v.get("excluded")]
        todo = [v for v in matches if not v.get("excluded")]
        dry = bool(params.get("dryRun"))
        if dry or not todo:
            return {
                "success": True,
                "dryRun": dry,
                "message": f"{len(todo)} violation(s) would be excluded, {len(already)} "
                "already excluded",
                "matched": len(matches),
                "alreadyExcluded": len(already),
            }
        board = self._board()
        existing = read_exclusions(pro)
        cands: List[Tuple[int, str]] = []
        for i, v in enumerate(todo):
            for k in candidate_keys(board, v):
                cands.append((i, k))
        original_bytes = pro.read_bytes()
        tagged = existing + [(k, reason + _TAG.format(n)) for n, (_, k) in enumerate(cands)]
        matched_keys: Dict[int, str] = {}
        try:
            write_exclusions(pro, tagged)
            verify = self._drc(bfile)
            for v in match_violations(verify, vtype, refs, uuids):
                m = _TAG_RE.search(str(v.get("comment") or ""))
                if v.get("excluded") and m:
                    n = int(m.group(1))
                    if n < len(cands):
                        matched_keys[cands[n][0]] = cands[n][1]
        except Exception as exc:
            pro.write_bytes(original_bytes)
            return _fail(f"Verification DRC failed; the project was restored: {exc}")
        new_keys = sorted(set(matched_keys.values()))
        # Same type + items as a new key = a stale entry for the same finding: replace it.
        new_ids = {tuple(parse_key(k).get("uuids", [])) for k in new_keys}
        kept, removed = [], []
        for k, c in existing:
            info = parse_key(k)
            if (
                info["type"] == vtype
                and tuple(info.get("uuids", [])) in new_ids
                and k not in new_keys
            ):
                removed.append(k)
            elif k not in new_keys:
                kept.append((k, c))
        final = kept + [(k, reason) for k in new_keys]
        write_exclusions(pro, final)
        in_memory = self._sync_memory([(k, reason) for k in new_keys], removed)
        refmap = self._ref_map()
        records = []
        for k in new_keys:
            ids = parse_key(k).get("uuids", [])
            records.append(
                {
                    "type": vtype,
                    "refs": sorted({refmap.get(u, u).split(".")[0] for u in ids}),
                    "uuids": ids,
                    "key": k,
                    "reason": reason,
                    "added": time.strftime("%Y-%m-%d"),
                }
            )
        mirror = [
            r
            for r in mcp_project_settings.load(bfile).get("drcExclusions") or []
            if isinstance(r, dict) and r.get("key") not in set(removed) | set(new_keys)
        ]
        mcp_project_settings.update(bfile, "drcExclusions", mirror + records)
        unmatched = [
            {
                "items": [i.get("description") for i in (v.get("items") or [])],
                "reason": "no candidate marker position matched KiCad's",
            }
            for i, v in enumerate(todo)
            if i not in matched_keys
        ]
        result = {
            "success": bool(new_keys),
            "message": f"Excluded {len(new_keys)} of {len(todo)} {vtype} violation(s) in "
            f"{pro.name}"
            + (f"; {len(already)} were already excluded" if already else "")
            + (f"; replaced {len(removed)} stale entr(y/ies)" if removed else ""),
            "excluded": records,
            "alreadyExcluded": len(already),
            "inMemorySettingsUpdated": in_memory,
        }
        if unmatched:
            result["unmatched"] = unmatched
            result["hint"] = (
                "For violations KiCad cannot match, add a scoped rule with add_drc_rule "
                "(e.g. courtyard_clearance min -10mm for the two refs) instead"
            )
        if not new_keys:
            result["errorDetails"] = "KiCad matched none of the candidate exclusion keys"
        return result

    def list_drc_exclusions(self, params: Dict[str, Any]) -> Dict[str, Any]:
        bfile, pro, err = self._paths(params)
        if err:
            return _fail(err)
        entries = read_exclusions(pro)
        refmap = self._ref_map()
        mirror = {
            r.get("key"): r
            for r in mcp_project_settings.load(bfile).get("drcExclusions") or []
            if isinstance(r, dict)
        }
        rows = []
        for key, comment in entries:
            info = parse_key(key)
            m = mirror.get(key) or {}
            rows.append(
                {
                    "type": info["type"],
                    "refs": m.get("refs")
                    or sorted({refmap.get(u, u).split(".")[0] for u in info.get("uuids", [])}),
                    "reason": comment or m.get("reason") or "",
                    "key": key,
                }
            )
        result: Dict[str, Any] = {"success": True}
        if params.get("verify"):
            try:
                report = self._drc(bfile)
            except Exception as exc:
                return _fail(f"DRC failed: {exc}")
            excluded = [v for v in _violations(report) if v.get("excluded")]
            live_ids = {
                (v.get("type"), tuple(sorted(i.get("uuid") for i in v.get("items") or [])))
                for v in excluded
            }
            for row in rows:
                ids = tuple(sorted(parse_key(row["key"]).get("uuids", [])))
                row["active"] = any(t == row["type"] and set(ids) <= set(u) for t, u in live_ids)
            stale = [r for r in rows if not r["active"]]
            result["activeCount"] = len(rows) - len(stale)
            result["staleCount"] = len(stale)
            if stale:
                result["hint"] = (
                    "Stale entries no longer match a DRC marker (the parts moved or the "
                    "violation is gone): re-run add_drc_exclusion for them"
                )
        limit = resolve_limit(params)
        out_rows = (
            rows
            if params.get("detail") == "full"
            else [{k: v for k, v in r.items() if k != "key"} for r in rows]
        )
        result.update(
            message=f"{len(rows)} DRC exclusion(s) in {pro.name}",
            byType=group_counts(rows, lambda r: r["type"]),
            **summarize_items(out_rows, limit, "exclusions"),
        )
        return result


def accepted_exclusions(board_file: str, limit: int = 10) -> Optional[Dict[str, Any]]:
    """Summary of the project's DRC exclusions for fab_package (no pcbnew needed)."""
    pro = project_file(board_file)
    if not pro.is_file():
        return None
    entries = read_exclusions(pro)
    if not entries:
        return {"count": 0}
    mirror = {
        r.get("key"): r
        for r in mcp_project_settings.load(board_file).get("drcExclusions") or []
        if isinstance(r, dict)
    }
    rows = []
    for key, comment in entries:
        info = parse_key(key)
        m = mirror.get(key) or {}
        rows.append(
            {
                "type": info["type"],
                "refs": m.get("refs") or info.get("uuids", []),
                "reason": comment or m.get("reason") or "(no reason given)",
            }
        )
    return {
        "count": len(rows),
        "byType": group_counts(rows, lambda r: r["type"]),
        "items": rows[:limit],
    }
