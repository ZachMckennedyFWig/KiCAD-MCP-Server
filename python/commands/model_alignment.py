"""3D model seating and alignment (MCP_ISSUES #53, wishlist ``check_3d_alignment``).

``attach_lcsc_models`` and ``import_lcsc_footprint {model3d}`` place EasyEDA's STEP model
by matching pads (XY). EasyEDA's own z offset is not a seating height: the slim SATA
housing (C22438714) floated 2.9 mm, the PJ-320D jacks and a QFN-48 sat 1.9 / 0.8 mm
too low. The z offset is now computed from the STEP geometry (``utils.step_bounds``):

* the lowest model point over an SMD pad rests on the pad (terminals, contact tails);
* without SMD pads under the model, the lowest point that is not a pin or a peg standing
  in a drilled hole;
* pins and pegs in holes go below the board, and a round barrel or a housing that hangs
  over the board edge may too (reported, not used for the seat).

``check_3d_alignment`` checks placed models the same way: for each footprint whose model
is a STEP file it computes the model's bounds in the footprint frame, exactly as KiCad
renders them (offset, rotation in KiCad's sign convention, scale; checked against
``kicad-cli pcb export glb``), and flags

* ``floats`` / ``sinks``: the seat is above / below the board top by more than
  ``zTolerance`` (default 0.25 mm);
* ``outsideCourtyard``: the model's XY bounds leave the courtyard by more than
  ``tolerance`` (default 0.5 mm) on a side.

A VRML-only model, a missing file or a footprint without a model is ``unchecked``.
Everything is read from files (board/footprint text, STEP text); no pcbnew, no kicad-cli.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from commands.model3d_tools import _board_file, path_variables, resolve_model_path
from utils import step_bounds as sb
from utils.board_footprints import iter_footprints
from utils.paren_match import match_paren
from utils.sexpr_format import iter_child_offsets

DEFAULT_XY_TOLERANCE = 0.5
DEFAULT_Z_TOLERANCE = 0.25
_STEP_SUFFIXES = (".step", ".stp", ".stpz")

# --------------------------------------------------------------------------- #
# Footprint geometry in the library frame
# --------------------------------------------------------------------------- #


def library_frame_pads(fp: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Pads of a parsed footprint (``utils.board_footprints``) in the library frame
    (y down, local angles): a board stores pad angles with the footprint rotation added,
    and a footprint on the back mirrored top/bottom."""
    rot = float((fp.get("at") or (0, 0, 0))[2] or 0.0)
    back = str(fp.get("layer") or "F.Cu").startswith("B.")
    out = []
    for p in fp.get("pads") or []:
        angle = float(p.get("angle", 0.0)) - rot
        q = dict(p, angle=angle)
        if back:
            q["y"] = -float(p["y"])
            q["angle"] = -angle
        out.append(q)
    return out


def easyeda_holes_and_pads(conv: Any) -> Tuple[List[Dict[str, float]], List[Dict[str, float]]]:
    """(holes, SMD pad rectangles) of an ``easyeda_import.Converter`` (y up frame)."""
    pads: List[Dict[str, Any]] = []
    for p in conv.pads:
        if p.get("layer") == "11":
            d = p.get("drill")
            if not d:
                continue
            drill = (d[1], d[2]) if d[0] == "oval" else (d[1],)
            pads.append(
                {
                    "type": "thru_hole",
                    "x": p["x"],
                    "y": p["y"],
                    "angle": p.get("rot") or 0.0,
                    "drill": drill,
                }
            )
        elif p.get("layer") == "1":
            w, h = p.get("w", 0.0), p.get("h", 0.0)
            if p.get("polygon"):
                xs = [x for x, _ in p["polygon"]]
                ys = [y for _, y in p["polygon"]]
                # Polygon points are relative to the pad position, unrotated.
                cx, cy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
                w, h = max(xs) - min(xs), max(ys) - min(ys)
                pads.append({"type": "smd", "x": p["x"] + cx, "y": p["y"] + cy, "size": (w, h)})
                continue
            pads.append(
                {
                    "type": "smd",
                    "x": p["x"],
                    "y": p["y"],
                    "angle": p.get("rot") or 0.0,
                    "size": (w, h),
                }
            )
    for x, y, d in getattr(conv, "holes", []) or []:
        pads.append({"type": "np_thru_hole", "x": x, "y": y, "drill": (d,)})
    return sb.holes_of(pads), sb.pad_rects(pads)


_CRTYD = re.compile(r'\(layer\s+"?([FB])\.(?:CrtYd|Courtyard)"?\s*\)')
_PT = re.compile(r"\((start|end|mid|center|xy)\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s*\)")


def courtyard_bbox(block: str, back: bool = False) -> Optional[Tuple[float, float, float, float]]:
    """(x0, y0, x1, y1) of a footprint block's courtyard graphics, library frame (y down);
    None without a courtyard."""
    xs: List[float] = []
    ys: List[float] = []
    for off in iter_child_offsets(block):
        end = match_paren(block, off)
        if end == -1:
            continue
        child = block[off : end + 1]
        if not child.startswith("(fp_") or not _CRTYD.search(child):
            continue
        pts = {}
        found = []
        for m in _PT.finditer(child):
            pt = (float(m.group(2)), float(m.group(3)))
            pts[m.group(1)] = pt
            found.append(pt)
        if child.startswith("(fp_circle") and "center" in pts and "end" in pts:
            (cx, cy), (ex, ey) = pts["center"], pts["end"]
            r = math.hypot(ex - cx, ey - cy)
            found = [(cx - r, cy - r), (cx + r, cy + r)]
        for x, y in found:
            xs.append(x)
            ys.append(-y if back else y)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


# --------------------------------------------------------------------------- #
# Seating
# --------------------------------------------------------------------------- #


def model_points(
    model_file: str,
    offset: Sequence[float],
    rotate: Sequence[float],
    scale: Sequence[float] = (1.0, 1.0, 1.0),
) -> Tuple[List[sb.Point], Dict[str, Any]]:
    """The model's points in the footprint frame (y up) and the STEP read summary."""
    geo = sb.load_step(model_file)
    pts = sb.to_footprint_space(geo["points"], offset, rotate, scale)
    return pts, geo


def bbox_centre(model_file: str, rotate: Sequence[float]) -> Tuple[float, float]:
    """XY centre of the model's bounding box after *rotate* (KiCad convention), mm, y up:
    the point EasyEDA puts at its model offset."""
    pts, _geo = model_points(model_file, (0.0, 0.0, 0.0), rotate)
    x0, y0, _z0, x1, y1, _z1 = sb.bounds(pts)
    return (x0 + x1) / 2.0, (y0 + y1) / 2.0


def seat_z(
    model_file: str,
    offset_xy: Sequence[float],
    rotate: Sequence[float],
    holes: Sequence[Dict[str, float]],
    rects: Sequence[Dict[str, float]],
    scale: Sequence[float] = (1.0, 1.0, 1.0),
) -> Dict[str, Any]:
    """The model z offset that seats it on the board top: ``{z, by, pinsBelow,
    bodyBelow, height}`` (mm). Raises ``StepError`` / ``OSError`` when the STEP cannot
    be read."""
    pts, _geo = model_points(model_file, (offset_xy[0], offset_xy[1], 0.0), rotate, scale)
    s = sb.seat_height(pts, holes, rects)
    z = round(-s["seat"], 3) + 0.0  # + 0.0: no "-0.0"
    out: Dict[str, Any] = {"z": z, "by": s["by"], "height": round(s["maxZ"] - s["seat"], 2)}
    if s["pinsBelow"]:
        out["pinsBelow"] = round(s["pinsBelow"], 2)
    if s["bodyBelow"]:
        out["bodyBelow"] = round(s["bodyBelow"], 2)
    return out


# --------------------------------------------------------------------------- #
# check_3d_alignment
# --------------------------------------------------------------------------- #


def num_param(params: Dict[str, Any], key: str, default: float) -> float:
    try:
        value = params.get(key)
        return default if value is None else max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def align_footprint(
    fp: Dict[str, Any],
    block: str,
    variables: Dict[str, str],
    project_dir: Optional[str],
    xy_tol: float,
    z_tol: float,
) -> Dict[str, Any]:
    """One footprint's alignment: ``{ref, footprint, status, ...}`` with status
    ``ok`` / ``misaligned`` / ``unchecked``."""
    entry: Dict[str, Any] = {
        "ref": fp.get("ref") or fp.get("name"),
        "footprint": fp.get("libId") or fp.get("name"),
    }
    models = [m for m in fp.get("models") or [] if not m.get("hidden")]
    if not models:
        entry.update(status="unchecked", reason="no visible 3D model")
        return entry
    back = str(fp.get("layer") or "F.Cu").startswith("B.")
    pads = library_frame_pads(fp)
    holes, rects = sb.holes_of(pads), sb.pad_rects(pads)
    court = courtyard_bbox(block, back)
    reasons: List[str] = []
    for m in models:
        found, unresolved, _expanded = resolve_model_path(m["path"], variables, project_dir)
        if not found:
            reasons.append(
                f"{Path(m['path']).name}: file not found"
                + (f" (undefined {', '.join(unresolved)})" if unresolved else "")
            )
            continue
        if not found.lower().endswith(_STEP_SUFFIXES):
            reasons.append(f"{Path(found).name}: not a STEP file (VRML is not measured)")
            continue
        try:
            pts, geo = model_points(found, m["offset"], m["rotate"], m["scale"])
        except (sb.StepError, OSError, ValueError) as exc:
            reasons.append(f"{Path(found).name}: {exc}")
            continue
        s = sb.seat_height(pts, holes, rects)
        x0, y0, _z0, x1, y1, _z1 = sb.bounds(pts)
        entry["model"] = Path(found).name
        issues: List[str] = []
        seat = round(s["seat"], 3)
        z_info: Dict[str, Any] = {"seat": seat + 0.0, "by": s["by"], "top": round(s["maxZ"], 2)}
        if s["pinsBelow"]:
            z_info["pinsBelow"] = round(s["pinsBelow"], 2)
        if s["bodyBelow"]:
            z_info["bodyBelow"] = round(s["bodyBelow"], 2)
        if seat > z_tol:
            issues.append(f"floats {seat:.2f} mm above the board")
        elif seat < -z_tol:
            issues.append(f"sinks {-seat:.2f} mm into the board")
        if abs(seat) > z_tol:
            z_info["suggestedOffsetZ"] = round(float(m["offset"][2]) - seat, 3) + 0.0
        entry["z"] = z_info
        # Model XY bounds, library frame with y down (the courtyard's frame).
        mb = (x0, -y1, x1, -y0)
        entry["modelBox"] = [round(v, 2) for v in mb]
        if court is not None:
            over = {
                "x-": court[0] - mb[0],
                "y-": court[1] - mb[1],
                "x+": mb[2] - court[2],
                "y+": mb[3] - court[3],
            }
            worst = max(over.values())
            entry["courtyardBox"] = [round(v, 2) for v in court]
            if worst > xy_tol:
                sides = {k: round(v, 2) for k, v in over.items() if v > xy_tol}
                entry["outsideCourtyard"] = sides
                entry["centreOffset"] = [
                    round((mb[0] + mb[2] - court[0] - court[2]) / 2, 2),
                    round((mb[1] + mb[3] - court[1] - court[3]) / 2, 2),
                ]
                issues.append(f"{worst:.2f} mm outside the courtyard ({', '.join(sorted(sides))})")
        else:
            entry["note"] = "no courtyard: XY not checked"
        if geo.get("assembly"):
            entry["approximate"] = "STEP assembly: part placements not applied"
        entry["issues"] = issues
        entry["status"] = "misaligned" if issues else "ok"
        return entry
    entry.update(status="unchecked", reason="; ".join(reasons) or "no readable model")
    return entry


def alignment_report(
    footprints: Sequence[Tuple[Dict[str, Any], str]],
    project_dir: Optional[str],
    xy_tol: float = DEFAULT_XY_TOLERANCE,
    z_tol: float = DEFAULT_Z_TOLERANCE,
) -> Dict[str, Any]:
    """Alignment of ``[(parsed footprint, its block text)]``: counts, misaligned first."""
    variables = path_variables(project_dir)
    rows = [
        align_footprint(fp, block, variables, project_dir, xy_tol, z_tol)
        for fp, block in footprints
    ]
    counts: Dict[str, int] = {"footprints": len(rows), "ok": 0, "misaligned": 0, "unchecked": 0}
    for r in rows:
        counts[r["status"]] += 1
    bad = [r for r in rows if r["status"] == "misaligned"]
    counts["floats"] = sum(1 for r in bad if any(i.startswith("floats") for i in r["issues"]))
    counts["sinks"] = sum(1 for r in bad if any(i.startswith("sinks") for i in r["issues"]))
    counts["outsideCourtyard"] = sum(1 for r in bad if "outsideCourtyard" in r)

    def severity(r: Dict[str, Any]) -> float:
        z = abs((r.get("z") or {}).get("seat", 0.0))
        xy = max((r.get("outsideCourtyard") or {"": 0.0}).values())
        return -max(z, xy)

    bad.sort(key=severity)
    return {
        "counts": counts,
        "rows": rows,
        "misaligned": bad,
        "unchecked": [r for r in rows if r["status"] == "unchecked"],
        "tolerances": {"xy": xy_tol, "z": z_tol},
    }


def summarize_alignment(rep: Dict[str, Any], limit: int) -> Dict[str, Any]:
    """The compact block ``check_3d_models {alignment: true}`` carries."""
    out: Dict[str, Any] = {
        "counts": rep["counts"],
        "tolerances": rep["tolerances"],
        "misaligned": [_compact(r, False) for r in rep["misaligned"][:limit]],
    }
    if rep["unchecked"]:
        out["unchecked"] = [
            {"ref": r["ref"], "reason": r.get("reason", "")} for r in rep["unchecked"][:limit]
        ]
    return out


def _compact(r: Dict[str, Any], full: bool) -> Dict[str, Any]:
    keep = (
        "ref",
        "footprint",
        "model",
        "issues",
        "z",
        "outsideCourtyard",
        "centreOffset",
        "note",
        "approximate",
    )
    if full:
        return dict(r)
    return {k: r[k] for k in keep if k in r}


def check_3d_alignment(
    params: Dict[str, Any], loaded_board: Optional[str] = None
) -> Dict[str, Any]:
    """Read-only: placed STEP models against the board top (z) and the courtyard (XY)."""
    try:
        board = _board_file(params, loaded_board)
        text = board.read_text(encoding="utf-8", errors="replace")
    except (ValueError, FileNotFoundError, OSError) as exc:
        return {"success": False, "message": str(exc)}
    try:
        limit = max(0, int(params.get("limit") if params.get("limit") is not None else 10))
    except (TypeError, ValueError):
        limit = 10
    full = str(params.get("detail", "summary")).lower() == "full"
    wanted = {str(r) for r in params.get("refs") or []}
    picked = []
    for fp in iter_footprints(text):
        if not fp["ref"] or (wanted and fp["ref"] not in wanted):
            continue
        if not params.get("includeBoardOnly", False) and "board_only" in fp["attrs"]:
            continue
        a, b = fp.get("span") or (0, 0)
        picked.append((fp, text[a:b]))
    xy_tol = num_param(params, "tolerance", DEFAULT_XY_TOLERANCE)
    z_tol = num_param(params, "zTolerance", DEFAULT_Z_TOLERANCE)
    rep = alignment_report(picked, str(board.parent), xy_tol, z_tol)
    c = rep["counts"]
    message = (
        f"{c['footprints']} footprint(s): {c['ok']} aligned, {c['misaligned']} misaligned "
        f"({c['floats']} floating, {c['sinks']} sunk, {c['outsideCourtyard']} outside the "
        f"courtyard), {c['unchecked']} not checked"
    )
    out: Dict[str, Any] = {
        "success": True,
        "message": message,
        "board": str(board),
        "counts": c,
        "tolerances": rep["tolerances"],
        "misaligned": [_compact(r, full) for r in rep["misaligned"][:limit]],
    }
    if rep["unchecked"]:
        out["unchecked"] = [
            {"ref": r["ref"], "reason": r.get("reason", "")} for r in rep["unchecked"][:limit]
        ]
    if wanted - {fp["ref"] for fp, _ in picked}:
        out["notFound"] = sorted(wanted - {fp["ref"] for fp, _ in picked})
    if full:
        out["footprints"] = [_compact(r, True) for r in rep["rows"]]
    if rep["misaligned"]:
        out["hint"] = (
            "z.suggestedOffsetZ seats a model on the board (set it in the footprint's 3D model "
            "offset, or re-run attach_lcsc_models on the library footprint with onlyMissing:false "
            "and replaceExisting:true, which seats EasyEDA models). Bounds come from the STEP "
            "B-rep vertices and arcs, in KiCad's model transform."
        )
    return out
