"""3D model audit and EasyEDA model attachment (MCP_ISSUES #40 + wishlist).

``check_3d_models`` (read-only): per board footprint, is there a 3D model, and
does its path resolve to a file the way KiCad resolves it (``${KICAD10_3DMODEL_DIR}``
and the older ``KICADn_3DMODEL_DIR`` / ``KISYS3DMOD``, ``${KIPRJMOD}``, user path
variables from ``kicad_common.json``, environment variables, paths relative to the
project)? Many KiCad 10 stock footprints reference STEP files the stock 3D
library does not ship (``Jack_3.5mm_PJ320D_Horizontal``,
``USB_C_Receptacle_HRO_TYPE-C-31-M-12``), so "has a model" is not "shows a model".

``attach_lcsc_models``: fetch the EasyEDA STEP model of a footprint's LCSC part
and place it on the footprint. EasyEDA places the model relative to *its* land
pattern; the KiCad footprint may be rotated and offset against that, so the
transform is found by matching pads **by number** (numbers break the symmetry a
purely geometric match cannot: a 2x8 header matches itself rotated 180 deg).
Library mode (``footprintPath``: a .kicad_mod or a .pretty folder) writes the
model into the footprint files; board mode (``boardPath`` + ``refs``) computes
the transform for placed footprints and reports it (apply it with
``add_component_3d_model``, or attach to the library footprint).

Fit (MCP_ISSUES #53): EasyEDA puts the *centre of the STEP's XY bounding box* at its
model offset, not the STEP origin; with ``recentre`` (default) the offset is applied to
that centre (``model_alignment.bbox_centre``), which reproduces the hand-measured offsets
of nine BC_Player parts to 0.005 mm. EasyEDA's z offset is not a seating height (the slim SATA
housing floated 2.9 mm, jacks and a QFN-48 sat too low). With ``seat`` (default) the z
offset is computed from the downloaded STEP (``commands.model_alignment.seat_z``): the
lowest model point over an SMD pad rests on the board top; without SMD pads under the
model, the lowest point that is not a pin or peg standing in a drilled hole does.

Rotation convention: KiCad renders a model rotated by ``-rotate.z`` (degrees,
counter-clockwise seen from the top), so a footprint whose pads are EasyEDA's
turned counter-clockwise by theta gets ``rotate.z = easyeda_z - theta``.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from utils.board_footprints import iter_footprints, lcsc_of

_VAR = re.compile(r"\$\{([^}]+)\}|\$\(([^)]+)\)")
_STOCK_MODEL = re.compile(r"\$\{(KICAD\d*_3DMODEL_DIR|KISYS3DMOD)\}")
_MODEL_EXTS = (".step", ".stp", ".wrl", ".STEP", ".STP", ".WRL", ".stpz", ".wrz")


# --------------------------------------------------------------------------- #
# Path resolution
# --------------------------------------------------------------------------- #


def default_3dmodel_dir() -> Optional[str]:
    """KiCad's stock 3D model folder (``share/kicad/3dmodels``) if installed."""
    for var in ("KICAD10_3DMODEL_DIR", "KICAD9_3DMODEL_DIR", "KICAD8_3DMODEL_DIR"):
        if os.environ.get(var) and os.path.isdir(os.environ[var]):
            return os.environ[var]
    candidates: List[str] = []
    try:
        from utils.kicad_roots import kicad_install_roots

        candidates += [str(r / "share" / "kicad" / "3dmodels") for r in kicad_install_roots()]
    except Exception:  # pragma: no cover - discovery is best effort
        pass
    candidates += [
        "/usr/share/kicad/3dmodels",
        "/usr/local/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
    ]
    return next((c for c in candidates if os.path.isdir(c)), None)


def path_variables(project_dir: Optional[str]) -> Dict[str, str]:
    """Variables a model path can use, resolved like KiCad: stock folders, then
    kicad_common.json user variables, then the process environment, then KIPRJMOD."""
    out: Dict[str, str] = {}
    model_dir = default_3dmodel_dir()
    if model_dir:
        for n in range(6, 12):
            out[f"KICAD{n}_3DMODEL_DIR"] = model_dir
        out["KISYS3DMOD"] = model_dir
    try:
        from utils.platform_helper import PlatformHelper

        third = PlatformHelper.find_kicad_3rd_party_dir()
        if third:
            for n in range(6, 12):
                out[f"KICAD{n}_3RD_PARTY"] = str(third)
        out.update({k: str(v) for k, v in PlatformHelper.load_kicad_env_vars().items() if v})
    except Exception:  # pragma: no cover - optional
        pass
    for k, v in os.environ.items():
        if (k.startswith("KICAD") or k == "KISYS3DMOD") and v:
            out[k] = v
    if project_dir:
        out["KIPRJMOD"] = project_dir
    return out


def resolve_model_path(
    raw: str, variables: Dict[str, str], project_dir: Optional[str]
) -> Tuple[Optional[str], List[str], Optional[str]]:
    """(existing file or None, unresolved variable names, expanded path)."""
    unresolved: List[str] = []

    def sub(m: "re.Match[str]") -> str:
        name = m.group(1) or m.group(2)
        val = variables.get(name) or os.environ.get(name)
        if val is None:
            unresolved.append(name)
            return m.group(0)
        return val

    expanded = _VAR.sub(sub, raw or "")
    if unresolved:
        return None, unresolved, expanded
    p = Path(os.path.expanduser(expanded))
    if not p.is_absolute() and project_dir:
        p = Path(project_dir) / p
    if p.is_file():
        return str(p), [], str(p)
    # KiCad's STEP export swaps a missing .wrl for a .step/.stp of the same stem.
    for ext in _MODEL_EXTS:
        alt = p.with_suffix(ext)
        if alt != p and alt.is_file():
            return str(alt), [], str(p)
    return None, [], str(p)


# --------------------------------------------------------------------------- #
# check_3d_models
# --------------------------------------------------------------------------- #


def _board_file(params: Dict[str, Any], loaded: Optional[str]) -> Path:
    raw = params.get("boardPath")
    if not raw and params.get("projectPath"):
        from commands.project_status import resolve_project_files

        raw = resolve_project_files(str(params["projectPath"]), None).get("board")
    raw = raw or loaded
    if not raw:
        raise ValueError("boardPath or projectPath is required (or load a board)")
    p = Path(str(raw)).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Board not found: {p}")
    return p.resolve()


def audit_footprints(
    footprints: Sequence[Dict[str, Any]], project_dir: Optional[str]
) -> List[Dict[str, Any]]:
    """Per footprint: ``status`` ok / missing / none / unresolved, and model details."""
    variables = path_variables(project_dir)
    out = []
    for fp in footprints:
        models = [m for m in fp.get("models") or []]
        entry: Dict[str, Any] = {
            "ref": fp.get("ref") or fp.get("name"),
            "footprint": fp.get("libId") or fp.get("name"),
            "models": [],
        }
        lcsc = lcsc_of(fp)
        if lcsc:
            entry["lcsc"] = lcsc
        if not models:
            entry["status"] = "none"
            out.append(entry)
            continue
        any_ok = False
        any_unresolved = False
        for m in models:
            found, unresolved, expanded = resolve_model_path(m["path"], variables, project_dir)
            item = {"path": m["path"], "resolved": found, "hidden": m.get("hidden", False)}
            if unresolved:
                item["unresolvedVariables"] = unresolved
                any_unresolved = True
            elif not found:
                item["expected"] = expanded
            any_ok |= bool(found) and not m.get("hidden")
            entry["models"].append(item)
        if any_ok:
            entry["status"] = "ok"
        elif all(m.get("hidden") for m in models) and any(i["resolved"] for i in entry["models"]):
            entry["status"] = "hidden"
        else:
            entry["status"] = "unresolved" if any_unresolved else "missing"
        out.append(entry)
    return out


def check_3d_models(params: Dict[str, Any], loaded_board: Optional[str] = None) -> Dict[str, Any]:
    """Read-only audit of the board's 3D models, summary first."""
    try:
        board = _board_file(params, loaded_board)
        text = board.read_text(encoding="utf-8", errors="replace")
    except (ValueError, FileNotFoundError, OSError) as exc:
        return {"success": False, "message": str(exc)}
    try:
        limit = max(0, int(params.get("limit") if params.get("limit") is not None else 10))
    except (TypeError, ValueError):
        limit = 10
    fps = [f for f in iter_footprints(text) if f["ref"]]
    refs_filter = params.get("refs")
    if refs_filter:
        wanted = {str(r) for r in refs_filter}
        fps = [f for f in fps if f["ref"] in wanted]
    if not params.get("includeBoardOnly", False):
        fps = [f for f in fps if "board_only" not in f["attrs"]]
    audit = audit_footprints(fps, str(board.parent))
    counts: Dict[str, int] = {}
    for a in audit:
        counts[a["status"]] = counts.get(a["status"], 0) + 1

    def grouped(status: str) -> List[Dict[str, Any]]:
        groups: Dict[str, Dict[str, Any]] = {}
        for a in audit:
            if a["status"] != status:
                continue
            key = (a["models"][0]["path"] if a["models"] else a["footprint"]) or "?"
            g = groups.setdefault(
                key,
                {"footprint": a["footprint"], "count": 0, "refs": []},
            )
            if a["models"]:
                g["model"] = a["models"][0]["path"]
                if a["models"][0].get("expected"):
                    g["expected"] = a["models"][0]["expected"]
                if a["models"][0].get("unresolvedVariables"):
                    g["unresolvedVariables"] = a["models"][0]["unresolvedVariables"]
            g["count"] += 1
            g["refs"].append(a["ref"])
            if a.get("lcsc") and not g.get("lcsc"):
                g["lcsc"] = a["lcsc"]
        out = sorted(groups.values(), key=lambda g: (-g["count"], str(g.get("model", ""))))
        for g in out:
            g["refs"] = g["refs"][:8]
        return out

    missing = grouped("missing") + grouped("unresolved")
    for g in missing:
        # A stock footprint whose STEP KiCad does not ship: copy it into the project
        # library with EasyEDA's model (wishlist localize_footprint).
        lib_id = str(g.get("footprint") or "")
        if ":" in lib_id and _STOCK_MODEL.search(str(g.get("model") or "")):
            g["fix"] = {"tool": "localize_footprint", "libId": lib_id}
            if g.get("lcsc"):
                g["fix"]["lcsc"] = g["lcsc"]
    none = grouped("none")
    bad = counts.get("missing", 0) + counts.get("unresolved", 0)
    message = (
        f"{len(audit)} footprint(s): {counts.get('ok', 0)} with a model that resolves, "
        f"{bad} whose model file is missing/unresolvable, {counts.get('none', 0)} without a model"
        + (f", {counts['hidden']} hidden" if counts.get("hidden") else "")
    )
    result: Dict[str, Any] = {
        "success": True,
        "message": message,
        "board": str(board),
        "counts": {"footprints": len(audit), **counts},
        "missing": missing[:limit],
        "missingGroups": len(missing),
        "noModel": none[:limit],
        "noModelGroups": len(none),
        "modelDir": default_3dmodel_dir(),
    }
    if missing:
        result["hint"] = (
            "A footprint with an LCSC field can get EasyEDA's STEP model with "
            "attach_lcsc_models; a stock footprint whose model KiCad does not ship can be "
            "copied into the project library with its EasyEDA model by localize_footprint "
            "(missing[].fix); otherwise add one with add_footprint_3d_model / "
            "add_component_3d_model."
        )
    if params.get("alignment"):
        from commands.model_alignment import alignment_report, num_param, summarize_alignment

        ok_refs = {a["ref"] for a in audit if a["status"] == "ok"}
        picked = []
        for f in fps:
            if f["ref"] in ok_refs:
                start, end = f.get("span") or (0, 0)
                picked.append((f, text[start:end]))
        rep = alignment_report(
            picked,
            str(board.parent),
            num_param(params, "tolerance", 0.5),
            num_param(params, "zTolerance", 0.25),
        )
        result["alignment"] = summarize_alignment(rep, limit)
        c = rep["counts"]
        result["message"] += (
            f"; alignment: {c['misaligned']} of {c['footprints']} misaligned "
            f"({c['floats']} floating, {c['sinks']} sunk, {c['outsideCourtyard']} outside "
            "the courtyard)"
        )
    if str(params.get("detail", "summary")).lower() == "full":
        result["footprints"] = audit
    return result


# --------------------------------------------------------------------------- #
# Pad matching
# --------------------------------------------------------------------------- #


def _centroids(
    pads: Sequence[Dict[str, Any]], flip_y: bool = True
) -> Dict[str, Tuple[float, float]]:
    """Pad-number -> centroid (y up when *flip_y*: pads are stored y down)."""
    acc: Dict[str, List[Tuple[float, float]]] = {}
    for p in pads:
        num = str(p.get("number") or "").strip()
        if not num:
            continue
        acc.setdefault(num, []).append((float(p["x"]), -float(p["y"]) if flip_y else float(p["y"])))
    return {
        n: (sum(x for x, _ in v) / len(v), sum(y for _, y in v) / len(v)) for n, v in acc.items()
    }


def _rot(theta_deg: float, x: float, y: float) -> Tuple[float, float]:
    t = math.radians(theta_deg)
    c, s = round(math.cos(t), 12), round(math.sin(t), 12)
    return x * c - y * s, x * s + y * c


def match_pads(
    easyeda_pads: Sequence[Dict[str, Any]],
    kicad_pads: Sequence[Dict[str, Any]],
    tolerance: float = 0.3,
) -> Dict[str, Any]:
    """Rigid transform (rotation in 90 deg steps + translation) taking EasyEDA's pads
    onto the KiCad footprint's, matched by pad number.

    Returns ``{ok, theta, tx, ty, residual, matched, candidates, ambiguous?, error?}``;
    ``theta`` is counter-clockwise (seen from the top), ``tx``/``ty`` in mm, y up.
    """
    e = _centroids(easyeda_pads)
    k = _centroids(kicad_pads)
    common = sorted(set(e) & set(k))
    out: Dict[str, Any] = {"ok": False, "matched": len(common)}
    if len(common) < 2:
        out["error"] = (
            f"only {len(common)} pad number(s) in common between the EasyEDA and KiCad "
            "footprints: the rotation cannot be determined"
        )
        return out
    spread = max(math.hypot(k[a][0] - k[b][0], k[a][1] - k[b][1]) for a in common for b in common)
    if spread < 1e-3:
        out["error"] = "the common pads share one position: the rotation cannot be determined"
        return out
    candidates = []
    for theta in (0.0, 90.0, 180.0, 270.0):
        rotated = {n: _rot(theta, *e[n]) for n in common}
        tx = sum(k[n][0] - rotated[n][0] for n in common) / len(common)
        ty = sum(k[n][1] - rotated[n][1] for n in common) / len(common)
        res = max(
            math.hypot(k[n][0] - rotated[n][0] - tx, k[n][1] - rotated[n][1] - ty) for n in common
        )
        candidates.append({"theta": theta, "tx": tx, "ty": ty, "residual": res})
    candidates.sort(key=lambda c: c["residual"])
    best = candidates[0]
    out.update(
        theta=best["theta"],
        tx=round(best["tx"], 4),
        ty=round(best["ty"], 4),
        residual=round(best["residual"], 4),
        candidates=[{"theta": c["theta"], "residual": round(c["residual"], 4)} for c in candidates],
    )
    if best["residual"] > tolerance:
        out["error"] = (
            f"pads do not match: best fit (rotation {best['theta']:.0f} deg) leaves "
            f"{best['residual']:.3f} mm > tolerance {tolerance} mm"
        )
        return out
    if len(candidates) > 1 and candidates[1]["residual"] <= tolerance:
        out["ambiguous"] = True
        out["error"] = (
            f"rotations {best['theta']:.0f} and {candidates[1]['theta']:.0f} deg both fit: "
            "the pad numbering does not fix the orientation"
        )
        return out
    out["ok"] = True
    return out


def identity_match(
    easyeda_pads: Sequence[Dict[str, Any]],
    kicad_pads: Sequence[Dict[str, Any]],
    tolerance: float = 0.3,
) -> Dict[str, Any]:
    """EasyEDA's pads lie where the footprint's pads are (no rotation, no offset),
    whatever their numbers: the footprint is the unchanged EasyEDA land pattern."""
    pts = [(float(p["x"]), float(p["y"])) for p in kicad_pads]
    ee = [(float(p["x"]), float(p["y"])) for p in easyeda_pads if str(p.get("number") or "")]
    out: Dict[str, Any] = {"ok": False, "matched": 0, "method": "position"}
    if len(ee) < 2 or not pts:
        out["error"] = "too few pads to match by position"
        return out
    worst = max(min(math.hypot(x - kx, y - ky) for kx, ky in pts) for x, y in ee)
    out.update(theta=0.0, tx=0.0, ty=0.0, residual=round(worst, 4), matched=len(ee))
    if worst > tolerance:
        out["error"] = f"pads are not where EasyEDA puts them ({worst:.3f} mm off)"
        return out
    out["ok"] = True
    return out


def model_transform(
    model: Dict[str, Any], match: Dict[str, Any], smd_only: bool
) -> Dict[str, Tuple[float, float, float]]:
    """KiCad (offset, rotate) for EasyEDA's *model* on the matched footprint."""
    ox, oy, oz = model["offset"]
    rx, ry, rz = model["rotation"]
    nx, ny = _rot(match["theta"], ox, oy)
    nx, ny = nx + match["tx"], ny + match["ty"]
    oz = -oz if smd_only else 0.0
    return {
        "offset": (round(nx, 4), round(ny, 4), round(oz, 4)),
        "rotate": (float(rx), float(ry), round((float(rz) - match["theta"]) % 360, 4)),
    }


# --------------------------------------------------------------------------- #
# attach_lcsc_models
# --------------------------------------------------------------------------- #


def _fmt(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def model_block(path: str, offset: Sequence[float], rotate: Sequence[float]) -> str:
    from utils.sexpr_format import escape_sexpr_string

    return (
        f'\t(model "{escape_sexpr_string(path)}"\n'
        f"\t\t(offset (xyz {' '.join(_fmt(v) for v in offset)}))\n"
        "\t\t(scale (xyz 1 1 1))\n"
        f"\t\t(rotate (xyz {' '.join(_fmt(v) for v in rotate)}))\n\t)"
    )


def write_model_into_footprint(text: str, block: str, replace_all: bool, model_path: str) -> str:
    """Footprint text with *block* added; existing models of the same file (or all, with
    *replace_all*) removed."""
    fp = iter_footprints(text)[0]
    spans = [
        m["span"]
        for m in fp["models"]
        if replace_all or Path(m["path"]).name.lower() == Path(model_path).name.lower()
    ]
    start = text.index("(")
    for a, b in sorted(spans, reverse=True):
        a_abs, b_abs = start + a, start + b
        while a_abs > 0 and text[a_abs - 1] in " \t":
            a_abs -= 1
        if b_abs < len(text) and text[b_abs] == "\n":
            b_abs += 1
        text = text[:a_abs] + text[b_abs:]
    end = text.rstrip().rfind(")")
    head = text[:end].rstrip("\n")
    return head + "\n" + block + "\n" + text[end:]


def _footprint_files(target: Path) -> List[Path]:
    if target.is_dir():
        return sorted(target.glob("*.kicad_mod"))
    if target.is_file():
        return [target]
    raise FileNotFoundError(f"Footprint file or .pretty folder not found: {target}")


def attach_lcsc_models(
    params: Dict[str, Any],
    fetch: Optional[Callable[..., Tuple[Dict[str, Any], str]]] = None,
    getter: Optional[Callable[[str], bytes]] = None,
) -> Dict[str, Any]:
    """Attach EasyEDA STEP models to footprints by LCSC number (see module docstring)."""
    from commands import easyeda_import as ee

    fetch = fetch or ee.fetch_component
    getter = getter or ee.http_get
    try:
        tol = float(params.get("tolerance", 0.3))
        max_wait = float(params.get("maxWaitSeconds", ee.DEFAULT_MAX_WAIT_S))
    except (TypeError, ValueError):
        return {"success": False, "message": "tolerance and maxWaitSeconds must be numbers"}
    dry = bool(params.get("dryRun", False))
    only_missing = bool(params.get("onlyMissing", True))
    replace_all = bool(params.get("replaceExisting", False))
    lcsc_param = params.get("lcsc")
    lcsc_map = lcsc_param if isinstance(lcsc_param, dict) else {}

    jobs: List[Dict[str, Any]] = []
    mode = "library"
    project_dir: Optional[Path] = None
    try:
        if params.get("footprintPath"):
            target = Path(str(params["footprintPath"])).expanduser().resolve()
            files = _footprint_files(target)
            pretty = target if target.is_dir() else target.parent
            model_dir = Path(params.get("modelDir") or pretty.with_suffix(".3dshapes"))
            project_dir = (
                Path(params["projectPath"]).expanduser() if params.get("projectPath") else None
            )
            if project_dir is not None and project_dir.is_file():
                project_dir = project_dir.parent
            for f in files:
                text = f.read_text(encoding="utf-8")
                fp = iter_footprints(text)[0]
                lcsc = (
                    (lcsc_param if isinstance(lcsc_param, str) and len(files) == 1 else None)
                    or lcsc_map.get(fp["name"])
                    or lcsc_of(fp)
                )
                jobs.append({"key": fp["name"], "file": f, "fp": fp, "text": text, "lcsc": lcsc})
        elif params.get("boardPath") or params.get("projectPath"):
            mode = "board"
            board = _board_file(params, None)
            project_dir = board.parent
            model_dir = Path(params.get("modelDir") or project_dir / "LCSC.3dshapes")
            wanted = {str(r) for r in params.get("refs") or []}
            for fp in iter_footprints(board.read_text(encoding="utf-8", errors="replace")):
                if not fp["ref"] or (wanted and fp["ref"] not in wanted):
                    continue
                # Library frame: a flipped footprint's stored pads are mirrored top/bottom,
                # and a board stores pad angles with the footprint rotation added.
                from commands.model_alignment import library_frame_pads

                fp = dict(fp, pads=library_frame_pads(fp), layer="F.Cu", at=(0.0, 0.0, 0.0))
                lcsc = lcsc_map.get(fp["ref"]) or lcsc_of(fp)
                jobs.append({"key": fp["ref"], "fp": fp, "lcsc": lcsc})
        else:
            return {
                "success": False,
                "message": "give footprintPath (.kicad_mod / .pretty) or boardPath",
            }
    except (ValueError, FileNotFoundError, OSError, IndexError) as exc:
        return {"success": False, "message": str(exc)}

    variables = path_variables(str(project_dir) if project_dir else None)
    results: List[Dict[str, Any]] = []
    token = ee._max_wait.set(max(0.0, max_wait))
    try:
        for job in jobs:
            results.append(
                _attach_one(
                    job,
                    mode,
                    model_dir,
                    project_dir,
                    variables,
                    fetch,
                    getter,
                    tol,
                    dry,
                    only_missing,
                    replace_all,
                    bool(params.get("refresh")),
                    params.get("seat", True) is not False,
                    params.get("recentre", True) is not False,
                )
            )
    finally:
        ee._max_wait.reset(token)

    done = [r for r in results if r["status"] in ("attached", "computed")]
    skipped = [r for r in results if r["status"].startswith("skipped")]
    failed = [r for r in results if r["status"] == "failed"]
    no_model = [r for r in results if r.get("model") == "none"]
    try:
        limit = max(0, int(params.get("limit") if params.get("limit") is not None else 20))
    except (TypeError, ValueError):
        limit = 20
    verb = "would attach" if dry else ("computed" if mode == "board" else "attached")
    out: Dict[str, Any] = {
        "success": bool(done) or not failed,
        "message": (
            f"{len(results)} footprint(s): {len(done)} {verb}, {len(skipped)} skipped"
            + (
                f" ({len(no_model)} with no EasyEDA 3D model: "
                + ", ".join(str(r.get("lcsc")) for r in no_model[:6])
                + ")"
                if no_model
                else ""
            )
            + f", {len(failed)} failed"
        ),
        "mode": mode,
        "counts": {
            "footprints": len(results),
            "done": len(done),
            "skipped": len(skipped),
            "noModel": len(no_model),
            "failed": len(failed),
        },
        "results": (failed + done + skipped)[:limit],
        "modelDir": str(model_dir),
    }
    if mode == "board" and done:
        out["hint"] = (
            "Board mode only computes: apply each offset/rotate with add_component_3d_model "
            "(live KiCad), or run attach_lcsc_models on the library footprint."
        )
    out["note"] = (
        "XY placement is computed by matching pads by number, the z offset from the STEP "
        "geometry (terminals on the pads; seat.zFrom says which); check_3d_alignment "
        "checks the placed result."
    )
    return out


def _attach_one(
    job: Dict[str, Any],
    mode: str,
    model_dir: Path,
    project_dir: Optional[Path],
    variables: Dict[str, str],
    fetch: Callable[..., Tuple[Dict[str, Any], str]],
    getter: Callable[[str], bytes],
    tol: float,
    dry: bool,
    only_missing: bool,
    replace_all: bool,
    refresh: bool,
    seat: bool = True,
    recentre: bool = True,
) -> Dict[str, Any]:
    from commands import easyeda_import as ee

    fp = job["fp"]
    res: Dict[str, Any] = {
        ("ref" if mode == "board" else "footprint"): job["key"],
        "lcsc": job["lcsc"],
    }
    if not job["lcsc"]:
        res["status"] = "skipped: no LCSC number (footprint property or lcsc parameter)"
        return res
    if only_missing:
        pdir = str(project_dir) if project_dir else None
        for m in fp.get("models") or []:
            found, _u, _e = resolve_model_path(m["path"], variables, pdir)
            if found and not m.get("hidden"):
                res["status"] = "skipped: already has a model that resolves (onlyMissing)"
                res["existing"] = m["path"]
                return res
    try:
        lcsc = ee.normalize_lcsc(job["lcsc"])
        result, source = fetch(lcsc, refresh=refresh)
        conv, _info, warnings = ee.convert(result["packageDetail"]["dataStr"])
        if conv.model is None:
            # Not a failure of the tool: there is nothing to attach (MCP_ISSUES #52).
            res.update(
                status="skipped: EasyEDA has no 3D model for this part",
                model="none",
                source=source,
            )
            return res
        match = match_pads(conv.pads, fp.get("pads") or [], tol)
        if not match["ok"] and ee.easyeda_origin(fp):
            # A footprint import_lcsc_footprint wrote is EasyEDA's land pattern in
            # EasyEDA's own placement; its pads may have been renumbered (MP/SH,
            # stacked A1/B12, symbol pin numbers), so match it by position.
            same = identity_match(conv.pads, fp.get("pads") or [], tol)
            if same["ok"]:
                match = same
        res["match"] = {
            k: match.get(k)
            for k in ("matched", "theta", "residual", "method")
            if match.get(k) is not None
        }
        if not match["ok"]:
            res.update(status="failed", model="failed", error=match.get("error"))
            return res
        smd_only = not any(p["layer"] == "11" and p["plated"] for p in conv.pads)
        pkg = ee.sanitize_name(ee.footprint_name(result, lcsc))
        model_file = model_dir / f"{pkg}_{lcsc}.step"
        ref = (
            ee._model_reference(model_file, project_dir)
            if project_dir is not None
            else model_file.resolve().as_posix()
        )
        if not dry:
            ee.download_step(conv.model["uuid"], model_file, getter, refresh)
        model = conv.model
        if recentre:
            model = _recentred(model, model_file, res)
        tr = model_transform(model, match, smd_only)
        if seat:
            tr = _seated(tr, model_file, fp, res)
        res.update(offset=tr["offset"], rotate=tr["rotate"], model=ref, source=source)
        if warnings:
            res["warnings"] = warnings
        if dry:
            res["status"] = "computed"
            res["model"] = "computed"
            return res
        if mode == "library":
            new_text = write_model_into_footprint(
                job["text"], model_block(ref, tr["offset"], tr["rotate"]), replace_all, ref
            )
            tmp = job["file"].with_name(job["file"].name + ".tmp")
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write(new_text)
            os.replace(tmp, job["file"])
            res["status"] = "attached"
            res["model"] = "written"
        else:
            res["status"] = "computed"
            res["model"] = "computed"
        res["modelFile"] = str(model_file)
    except ee.EasyEdaError as exc:
        res.update(status="failed", model="failed", error=str(exc))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        res.update(status="failed", model="failed", error=f"{type(exc).__name__}: {exc}")
    return res


def _recentred(model: Dict[str, Any], model_file: Path, res: Dict[str, Any]) -> Dict[str, Any]:
    """EasyEDA's *model* with its XY offset applied to the STEP's bounding-box centre,
    as EasyEDA places it, instead of the STEP origin (MCP_ISSUES #53: the PJ-320D jack
    sat 5.5 mm off its pads, the slim SATA 5.4 mm). ``res.recentred`` gives the shift."""
    from commands.model_alignment import bbox_centre
    from utils import step_bounds as sb

    if not model_file.is_file():
        return model
    try:
        cx, cy = bbox_centre(str(model_file), model["rotation"])
    except (sb.StepError, OSError, ValueError):
        return model
    ox, oy, oz = model["offset"]
    if math.hypot(cx, cy) > 1e-3:
        res["recentred"] = [round(-cx, 4) + 0.0, round(-cy, 4) + 0.0]
    return dict(model, offset=(ox - cx, oy - cy, oz))


def _seated(
    tr: Dict[str, Tuple[float, float, float]],
    model_file: Path,
    fp: Dict[str, Any],
    res: Dict[str, Any],
) -> Dict[str, Tuple[float, float, float]]:
    """*tr* with its z offset from the STEP geometry (``commands.model_alignment``,
    MCP_ISSUES #53): the model's terminals rest on the pads; pins and pegs in holes go
    below the board. EasyEDA's own z is kept when the STEP cannot be read (``res.seat``
    says why)."""
    from commands.model_alignment import seat_z
    from utils import step_bounds as sb

    if not model_file.is_file():
        res["seat"] = {"zFrom": "easyeda", "skipped": "STEP not downloaded (dryRun)"}
        return tr
    pads = fp.get("pads") or []
    try:
        s = seat_z(
            str(model_file), tr["offset"][:2], tr["rotate"], sb.holes_of(pads), sb.pad_rects(pads)
        )
    except (sb.StepError, OSError, ValueError) as exc:
        res["seat"] = {"zFrom": "easyeda", "skipped": f"STEP not measured: {exc}"}
        return tr
    res["seat"] = dict(s, zFrom="step", easyedaOffsetZ=tr["offset"][2])
    ox, oy, _oz = tr["offset"]
    return dict(tr, offset=(ox, oy, s["z"]))
