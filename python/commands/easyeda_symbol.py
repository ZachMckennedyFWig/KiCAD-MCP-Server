"""EasyEDA schematic symbols: parsing, and ``import_lcsc_symbol`` (wishlist, 2026-11-28).

The EasyEDA product API answer that ``import_lcsc_footprint`` uses also carries the
part's schematic symbol as ``result.dataStr`` (``head`` + ``shape``), or, for a
multi-unit part, one ``dataStr`` per unit in ``result.subparts``. Symbol shapes are
``~``-separated records in 10 mil units, y down, relative to ``head.x/y``:

* ``P~show~type~spiceNo~x~y~rot~id~locked^^dot^^path^^name^^number^^bubble^^clock``:
  a pin. ``x/y`` is the connection point, the path draws the pin line, ``type`` is
  0 undefined, 1 input, 2 output, 3 bidirectional, 4 power;
* ``R~x~y~rx~ry~w~h~...``: a rectangle (the body of most ICs and connectors);
* ``PL~x1 y1 x2 y2 ...~...`` / ``PG~...``: polylines / polygons; ``E~cx~cy~rx~ry~...``:
  ellipses (switches, LEDs).

``import_lcsc_symbol`` writes the symbol into a project ``.kicad_sym``: pins keep
EasyEDA's numbers, names and electrical types (undefined -> passive), are snapped
to a 50 mil grid after shifting the drawing so the pins sit on 100 mil, and get
EasyEDA's pin length (at least 100 mil). Pin numbers are renamed the same way
``import_lcsc_footprint`` renames pads by default (combined ``A1B12`` pins become
stacked ``A1``/``B12`` pins, mounting/shell pins one ``MP``/``SH`` pin), so the
symbol and the footprint imported for the same part always agree.
"""

from __future__ import annotations

import html
import logging
import math
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

MIL_PER_UNIT = 10.0  # one EasyEDA unit = 10 mil
MM_PER_MIL = 0.0254
PIN_GRID_MIL = 100.0
SNAP_MIL = 50.0
MIN_PIN_LEN_MIL = 100.0

#: EasyEDA pin electrical type -> KiCad pin type. EasyEDA's "undefined" (0) becomes
#: passive, which is what KiCad's own libraries use for connectors and passives.
PIN_TYPES = {"1": "input", "2": "output", "3": "bidirectional", "4": "power_in"}


class SymbolError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


# EasyEDA reference prefixes that differ from KiCad's conventions (connectors are J,
# ICs U, crystals Y, keys SW). Anything not listed is kept as EasyEDA gives it.
_KICAD_PREFIX = {
    "USBC": "J",
    "USB": "J",
    "CN": "J",
    "CON": "J",
    "CONN": "J",
    "HDR": "J",
    "IC": "U",
    "XTAL": "Y",
    "X": "Y",
    "KEY": "SW",
    "S": "SW",
    "BAT": "BT",
}


def kicad_reference_prefix(pre: str) -> str:
    """The KiCad-style reference prefix for an EasyEDA ``pre`` such as ``USBC?``."""
    prefix = re.sub(r"[^A-Za-z_]", "", pre) or "U"
    return _KICAD_PREFIX.get(prefix.upper(), prefix)


def _f(raw: Any, default: float = 0.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _text(raw: str) -> str:
    return html.unescape(raw.replace("&#96;", "`")).strip()


def symbol_units(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The ``dataStr`` of every unit: ``result.subparts`` for a multi-unit part, else
    ``result.dataStr``. Empty when the answer carries no symbol."""
    subparts = result.get("subparts")
    if isinstance(subparts, list) and subparts:
        units = []
        for sp in subparts:
            ds = sp.get("dataStr") if isinstance(sp, dict) else None
            if not isinstance(ds, dict) or not isinstance(ds.get("shape"), list):
                raise SymbolError(
                    "EasyEDA multi-unit symbol has a unit without shapes: not importable"
                )
            units.append(ds)
        return units
    ds = result.get("dataStr")
    if isinstance(ds, dict) and isinstance(ds.get("shape"), list) and ds["shape"]:
        return [ds]
    return []


_PATH_TOKEN = re.compile(r"([MLHVmlhv])\s*((?:-?\d*\.?\d+(?:[eE][-+]?\d+)?[\s,]*)*)")


def _path_ends(path: str) -> Optional[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """(start, end) of a pin path such as ``M 495 260 h 10`` (EasyEDA units)."""
    start: Optional[Tuple[float, float]] = None
    cur: Optional[Tuple[float, float]] = None
    for cmd, args in _PATH_TOKEN.findall(path or ""):
        nums = [float(n) for n in re.findall(r"-?\d*\.?\d+(?:[eE][-+]?\d+)?", args)]
        if cmd in "Mm" and len(nums) >= 2:
            cur = (nums[0], nums[1])
            start = start or cur
            # Extra coordinate pairs after M are implicit line-tos.
            for i in range(2, len(nums) - 1, 2):
                cur = (nums[i], nums[i + 1])
        elif cur is None:
            continue
        elif cmd == "L" and len(nums) >= 2:
            cur = (nums[-2], nums[-1])
        elif cmd == "l" and len(nums) >= 2:
            cur = (cur[0] + nums[-2], cur[1] + nums[-1])
        elif cmd in "Hh" and nums:
            cur = (nums[-1] if cmd == "H" else cur[0] + sum(nums), cur[1])
        elif cmd in "Vv" and nums:
            cur = (cur[0], nums[-1] if cmd == "V" else cur[1] + sum(nums))
    if start is None or cur is None:
        return None
    return start, cur


def _seg(segs: Sequence[str], i: int) -> List[str]:
    return segs[i].split("~") if len(segs) > i else []


def parse_pin(shape: str, ox: float, oy: float, unit: int) -> Optional[Dict[str, Any]]:
    """One ``P~...`` record -> pin dict in mils, KiCad orientation (y up)."""
    segs = shape.split("^^")
    st = _seg(segs, 0)
    if len(st) < 7 or st[0] != "P":
        return None
    name_f, num_f = _seg(segs, 3), _seg(segs, 4)
    number = _text(num_f[4]) if len(num_f) > 4 and num_f[4].strip() else _text(st[3])
    name = _text(name_f[4]) if len(name_f) > 4 else ""
    px, py = _f(st[4]), _f(st[5])
    conn = (px, py)
    length_u = 0.0
    direction: Optional[Tuple[float, float]] = None
    ends = _path_ends(_seg(segs, 2)[0] if len(segs) > 2 else "")
    if ends is not None:
        a, b = ends
        da = math.hypot(a[0] - px, a[1] - py)
        db = math.hypot(b[0] - px, b[1] - py)
        if db < da:  # the path is drawn from the body towards the connection point
            a, b = b, a
        length_u = math.hypot(b[0] - a[0], b[1] - a[1])
        if length_u > 1e-6:
            conn = a
            direction = ((b[0] - a[0]) / length_u, (b[1] - a[1]) / length_u)
    if direction is None:
        rot = _f(st[6]) % 360
        t = math.radians(rot + 180.0)
        direction = (round(math.cos(t), 6), round(math.sin(t), 6))
    dx, dy = direction[0], -direction[1]  # y up
    if abs(dx) >= abs(dy):
        angle = 0 if dx > 0 else 180
    else:
        angle = 90 if dy > 0 else 270
    bubble = _seg(segs, 5)
    clock = _seg(segs, 6)
    inverted = bool(bubble) and bubble[0] == "1"
    clocked = bool(clock) and clock[0] == "1"
    shape_kind = (
        "inverted_clock"
        if inverted and clocked
        else "inverted" if inverted else "clock" if clocked else "line"
    )
    return {
        "number": number,
        "name": name,
        "type": PIN_TYPES.get(st[2].strip(), "passive"),
        "eeType": st[2].strip(),
        "unit": unit,
        "x": (conn[0] - ox) * MIL_PER_UNIT,
        "y": -(conn[1] - oy) * MIL_PER_UNIT,
        "angle": angle,
        "length": length_u * MIL_PER_UNIT,
        "shape": shape_kind,
        "nameShown": not name_f or name_f[0] != "0",
        "numberShown": not num_f or num_f[0] != "0",
    }


def _pairs(text: str) -> List[Tuple[float, float]]:
    nums = [float(n) for n in re.findall(r"-?\d*\.?\d+(?:[eE][-+]?\d+)?", text or "")]
    return [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]


def parse_unit(data_str: Dict[str, Any], unit: int) -> Dict[str, Any]:
    """Pins and graphics of one EasyEDA symbol unit, in mils (y up, unshifted)."""
    head = data_str.get("head") or {}
    ox, oy = _f(head.get("x")), _f(head.get("y"))

    def pt(x: float, y: float) -> Tuple[float, float]:
        return (x - ox) * MIL_PER_UNIT, -(y - oy) * MIL_PER_UNIT

    pins: List[Dict[str, Any]] = []
    rects: List[Tuple[float, float, float, float]] = []
    polys: List[Tuple[List[Tuple[float, float]], bool]] = []
    circles: List[Tuple[float, float, float]] = []
    skipped: Dict[str, int] = {}
    for shape in data_str.get("shape") or []:
        if not isinstance(shape, str) or not shape:
            continue
        kind = shape.split("~", 1)[0]
        try:
            if kind == "P":
                pin = parse_pin(shape, ox, oy, unit)
                if pin is not None:
                    pins.append(pin)
                continue
            f = shape.split("~")
            if kind == "R" and len(f) > 6:
                x0, y0 = pt(_f(f[1]), _f(f[2]))
                w, h = _f(f[5]) * MIL_PER_UNIT, _f(f[6]) * MIL_PER_UNIT
                if w > 0 and h > 0:
                    rects.append((x0, y0 - h, x0 + w, y0))
                continue
            if kind in ("PL", "PG") and len(f) > 1:
                pts = [pt(x, y) for x, y in _pairs(f[1])]
                if len(pts) >= 2:
                    polys.append((pts, kind == "PG"))
                continue
            if kind == "E" and len(f) > 4:
                rx, ry = _f(f[3]), _f(f[4])
                if rx > 0 and abs(rx - ry) < 1e-3:
                    cx, cy = pt(_f(f[1]), _f(f[2]))
                    circles.append((cx, cy, rx * MIL_PER_UNIT))
                    continue
        except (IndexError, ValueError):
            pass
        skipped[kind] = skipped.get(kind, 0) + 1
    return {
        "unit": unit,
        "pins": pins,
        "rects": rects,
        "polys": polys,
        "circles": circles,
        "skipped": skipped,
    }


def symbol_pin_names(result: Dict[str, Any]) -> Dict[str, str]:
    """EasyEDA pin number -> pin name over every unit (first occurrence wins)."""
    out: Dict[str, str] = {}
    try:
        units = symbol_units(result)
    except SymbolError:
        return out
    for i, ds in enumerate(units, start=1):
        for pin in parse_unit(ds, i)["pins"]:
            out.setdefault(pin["number"], pin["name"])
    return out


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def _snap(v: float, grid: float = SNAP_MIL) -> float:
    return round(v / grid) * grid


def _mm(mil: float) -> str:
    s = f"{mil * MM_PER_MIL:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _esc(s: str) -> str:
    from utils.sexpr_format import escape_sexpr_string

    return escape_sexpr_string(s)


def _grid_shift(pins: Sequence[Dict[str, Any]]) -> Tuple[float, float]:
    """Shift (mils) that puts the pins' connection points on the 100 mil grid."""
    if not pins:
        return 0.0, 0.0

    def best(values: List[float]) -> float:
        # The offset (mod 100) shared by most pins, moved by at most +-50 mil.
        votes: Dict[float, int] = {}
        for v in values:
            r = round(v % PIN_GRID_MIL, 3) % PIN_GRID_MIL
            votes[r] = votes.get(r, 0) + 1
        r = max(sorted(votes), key=lambda k: votes[k])
        return -r if r <= PIN_GRID_MIL / 2 else PIN_GRID_MIL - r

    return best([p["x"] for p in pins]), best([p["y"] for p in pins])


def _pin_end(pin: Dict[str, Any]) -> Tuple[float, float]:
    t = math.radians(pin["angle"])
    return (
        pin["x"] + round(math.cos(t)) * pin["length"],
        pin["y"] + round(math.sin(t)) * pin["length"],
    )


def layout_unit(parsed: Dict[str, Any], pin_plan: Dict[int, List[str]]) -> Dict[str, Any]:
    """Grid-aligned pins (with the renamed numbers) and the body for one unit.

    *pin_plan* maps ``id(pin)`` -> new numbers (``[]`` drops the pin, a list of
    several makes stacked pins, the first visible).
    """
    sx, sy = _grid_shift(parsed["pins"])
    pins: List[Dict[str, Any]] = []
    for pin in parsed["pins"]:
        numbers = pin_plan.get(id(pin), [pin["number"]])
        if not numbers:
            continue
        x, y = _snap(pin["x"] + sx), _snap(pin["y"] + sy)
        length = max(MIN_PIN_LEN_MIL, _snap(pin["length"]))
        for k, num in enumerate(numbers):
            pins.append(
                dict(
                    pin,
                    number=num,
                    x=x,
                    y=y,
                    length=length,
                    hidden=k > 0,
                    type=pin["type"] if k == 0 else "passive",
                )
            )

    def mv(p: Tuple[float, float]) -> Tuple[float, float]:
        return p[0] + sx, p[1] + sy

    rects = [(a + sx, b + sy, c + sx, d + sy) for a, b, c, d in parsed["rects"]]
    polys = [([mv(p) for p in pts], closed) for pts, closed in parsed["polys"]]
    circles = [(cx + sx, cy + sy, r) for cx, cy, r in parsed["circles"]]
    if not rects:
        # Always give the symbol a body: the box around the pins' inner ends and
        # EasyEDA's own drawing, at least 200 mil each way, on the 50 mil grid.
        pts = [_pin_end(p) for p in pins]
        for poly, _closed in polys:
            pts += poly
        pts += [(cx - r, cy - r) for cx, cy, r in circles]
        pts += [(cx + r, cy + r) for cx, cy, r in circles]
        if not pts:
            pts = [(-100.0, -100.0), (100.0, 100.0)]
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        if x1 - x0 < 200:
            c = (x0 + x1) / 2
            x0, x1 = c - 100, c + 100
        if y1 - y0 < 200:
            c = (y0 + y1) / 2
            y0, y1 = c - 100, c + 100
        rects = [
            (
                math.floor(x0 / SNAP_MIL) * SNAP_MIL,
                math.floor(y0 / SNAP_MIL) * SNAP_MIL,
                math.ceil(x1 / SNAP_MIL) * SNAP_MIL,
                math.ceil(y1 / SNAP_MIL) * SNAP_MIL,
            )
        ]
    return {"pins": pins, "rects": rects, "polys": polys, "circles": circles}


def _effects(hide: bool = False, justify: str = "") -> str:
    j = f" (justify {justify})" if justify else ""
    return f"(effects (font (size 1.27 1.27)){j}{' (hide yes)' if hide else ''})"


def _prop(key: str, value: str, x: float, y: float, hide: bool, justify: str = "") -> str:
    return (
        f'\t\t(property "{_esc(key)}" "{_esc(value)}" (at {_mm(x)} {_mm(y)} 0)\n'
        f"\t\t\t{_effects(hide, justify)}\n\t\t)"
    )


def render_symbol(
    name: str,
    units: List[Dict[str, Any]],
    props: Dict[str, str],
    kicad10: bool,
) -> str:
    """A ``(symbol ...)`` block, one ``name_<unit>_1`` sub-symbol per unit."""
    all_pins = [p for u in units for p in u["pins"]]
    hide_names = all(
        (not p["name"]) or p["name"] == p["number"] or not p.get("nameShown", True)
        for p in all_pins
    )
    xs = [c for u in units for r in u["rects"] for c in (r[0], r[2])]
    ys = [c for u in units for r in u["rects"] for c in (r[1], r[3])]
    top = max(ys) if ys else 100.0
    bottom = min(ys) if ys else -100.0
    left = min(xs) if xs else -100.0
    lines = [f'\t(symbol "{_esc(name)}"']
    if hide_names:
        lines.append("\t\t(pin_names (offset 0) (hide yes))")
    else:
        lines.append("\t\t(pin_names (offset 1.016))")
    lines += ["\t\t(exclude_from_sim no)", "\t\t(in_bom yes)", "\t\t(on_board yes)"]
    if kicad10:
        lines += ["\t\t(in_pos_files yes)", "\t\t(duplicate_pin_numbers_are_jumpers no)"]
    lines.append(_prop("Reference", props["Reference"], left, top + 100, False, "left"))
    lines.append(_prop("Value", props["Value"], left, bottom - 100, False, "left"))
    hidden_y = bottom - 200
    for key in ("Footprint", "Datasheet", "Description", "LCSC"):
        if key in props:
            lines.append(_prop(key, props[key], left, hidden_y, True, "left"))
            hidden_y -= 100
    for u in units:
        lines.append(f'\t\t(symbol "{_esc(name)}_{u["unit"]}_1"')
        for x0, y0, x1, y1 in u["rects"]:
            lines.append(
                f"\t\t\t(rectangle (start {_mm(x0)} {_mm(y1)}) (end {_mm(x1)} {_mm(y0)})\n"
                "\t\t\t\t(stroke (width 0.254) (type default)) (fill (type background))\n\t\t\t)"
            )
        for pts, closed in u["polys"]:
            body = " ".join(f"(xy {_mm(x)} {_mm(y)})" for x, y in pts)
            if closed and pts[0] != pts[-1]:
                body += f" (xy {_mm(pts[0][0])} {_mm(pts[0][1])})"
            lines.append(
                f"\t\t\t(polyline (pts {body})\n"
                "\t\t\t\t(stroke (width 0.254) (type default)) (fill (type none))\n\t\t\t)"
            )
        for cx, cy, r in u["circles"]:
            lines.append(
                f"\t\t\t(circle (center {_mm(cx)} {_mm(cy)}) (radius {_mm(r)})\n"
                "\t\t\t\t(stroke (width 0.254) (type default)) (fill (type none))\n\t\t\t)"
            )
        for p in u["pins"]:
            pname = p["name"] if p["name"] else "~"
            lines.append(
                f"\t\t\t(pin {p['type']} {p['shape']} (at {_mm(p['x'])} {_mm(p['y'])} "
                f"{p['angle']}) (length {_mm(p['length'])})"
                + (" (hide yes)" if p.get("hidden") else "")
                + f'\n\t\t\t\t(name "{_esc(pname)}" {_effects()})'
                f'\n\t\t\t\t(number "{_esc(p["number"])}" {_effects()})\n\t\t\t)'
            )
        lines.append("\t\t)")
    lines.append("\t)")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Tool
# --------------------------------------------------------------------------- #


def resolve_symbol_library(
    library: Optional[str], project_dir: Optional[Path]
) -> Tuple[Path, str, bool]:
    """(.kicad_sym file, nickname, registered in the project's sym-lib-table)."""
    if library and not re.search(r"[\\/]", library) and not library.endswith(".kicad_sym"):
        if project_dir is None:
            raise SymbolError(
                f"library '{library}' is a nickname: give projectPath, or a path to a .kicad_sym"
            )
        table = project_dir / "sym-lib-table"
        if table.is_file():
            from commands.dynamic_symbol_loader import DynamicSymbolLoader

            found = DynamicSymbolLoader(project_path=project_dir)._resolve_library_from_table(
                table, library
            )
            if found is not None:
                if found.is_dir():
                    raise SymbolError(
                        f"library '{library}' is a .kicad_symdir folder; give a .kicad_sym"
                    )
                return found, library, True
        return project_dir / f"{library}.kicad_sym", library, False
    if library:
        p = Path(library).expanduser()
        if not p.is_absolute() and project_dir is not None:
            p = project_dir / p
        if p.suffix != ".kicad_sym":
            p = p.with_suffix(".kicad_sym")
        return p, p.stem, False
    if project_dir is None:
        raise SymbolError(
            "give projectPath (library defaults to <project>/LCSC.kicad_sym) or library"
        )
    return project_dir / "LCSC.kicad_sym", "LCSC", False


def find_imported_footprint(
    lcsc: str, pretty: Path, nickname: str, package_name: str
) -> Optional[str]:
    """``Nick:Name`` of a footprint in *pretty* imported for *lcsc* (its LCSC property),
    preferring the EasyEDA package name."""
    if not pretty.is_dir():
        return None
    preferred = pretty / f"{package_name}.kicad_mod"
    files = ([preferred] if preferred.is_file() else []) + sorted(pretty.glob("*.kicad_mod"))
    pat = re.compile(r'\(property\s+"LCSC"\s+"' + re.escape(lcsc) + r'"')
    for f in files:
        try:
            if pat.search(f.read_text(encoding="utf-8", errors="replace")):
                return f"{nickname}:{f.stem}"
        except OSError:
            continue
    return None


def _lib_version(text: str) -> int:
    m = re.search(r"\(version\s+(\d+)\)", text)
    return int(m.group(1)) if m else 0


def import_lcsc_symbol(
    params: Dict[str, Any],
    fetch: Optional[Callable[..., Tuple[Dict[str, Any], str]]] = None,
) -> Dict[str, Any]:
    """Write LCSC parts' EasyEDA symbols into a project ``.kicad_sym`` (see module doc)."""
    from commands import easyeda_import as ee

    fetch = fetch or ee.fetch_component
    try:
        max_wait = float(params.get("maxWaitSeconds", ee.DEFAULT_MAX_WAIT_S))
    except (TypeError, ValueError):
        return {"success": False, "message": "maxWaitSeconds must be a number"}
    token = ee._max_wait.set(max(0.0, max_wait))
    try:
        raw = params.get("lcsc")
        if not isinstance(raw, list):
            return _import_symbol_one(params, fetch)
        if not raw:
            return {"success": False, "message": "lcsc list is empty"}
        if params.get("name"):
            return {"success": False, "message": "name applies to a single part, not a list"}
        started = ee._now()
        results: List[Dict[str, Any]] = []
        registration = None
        for item in raw:
            res = _import_symbol_one(dict(params, lcsc=item), fetch)
            registration = registration or res.get("registration")
            entry: Dict[str, Any] = {"lcsc": str(item), "success": bool(res.get("success"))}
            for key in ("symbol", "footprint", "pins", "units", "source", "message", "warnings"):
                if res.get(key):
                    entry[key] = res[key]
            results.append(entry)
        ok = [r for r in results if r["success"]]
        failed = len(results) - len(ok)
        out: Dict[str, Any] = {
            "success": bool(ok),
            "message": (
                f"Imported {len(ok)} of {len(results)} symbol(s)"
                + (f"; {failed} failed (see results)" if failed else "")
                + f" in {ee._now() - started:.0f} s"
            ),
            "imported": len(ok),
            "failed": failed,
            "results": results,
            "attribution": ee.ATTRIBUTION,
        }
        if registration:
            out["registration"] = registration
        return out
    finally:
        ee._max_wait.reset(token)


def _import_symbol_one(
    params: Dict[str, Any], fetch: Callable[..., Tuple[Dict[str, Any], str]]
) -> Dict[str, Any]:
    from commands import easyeda_import as ee
    from commands import easyeda_pads as ep

    warnings: List[str] = []
    try:
        lcsc = ee.normalize_lcsc(params.get("lcsc"))
        project_dir = ee._project_dir(params.get("projectPath"))
        lib_file, nickname, registered = resolve_symbol_library(params.get("library"), project_dir)
        result, source = fetch(lcsc, refresh=bool(params.get("refresh", False)))
        units_raw = symbol_units(result)
        if not units_raw:
            raise SymbolError(f"EasyEDA has no schematic symbol for {lcsc}")
        head = (units_raw[0].get("head") or {}) if units_raw else {}
        c_para = head.get("c_para") or {}
        mpn = str(
            c_para.get("Manufacturer Part") or c_para.get("name") or result.get("title") or ""
        )
        name = ee.sanitize_name(str(params.get("name") or mpn or lcsc))
        parsed = [parse_unit(ds, i) for i, ds in enumerate(units_raw, start=1)]
        if not any(u["pins"] for u in parsed):
            raise SymbolError(f"EasyEDA symbol for {lcsc} has no pins")

        # Pin numbers follow import_lcsc_footprint's default pad renaming.
        pin_plan: Dict[int, List[str]] = {}
        renamed: Dict[str, List[str]] = {}
        collapsed: List[str] = []
        if params.get("renamePins", True):
            pkg = ee.footprint_name(result, lcsc) if result.get("packageDetail") else ""
            pad_numbers: List[str] = []
            pads: List[Dict[str, Any]] = []
            if result.get("packageDetail"):
                try:
                    conv, _i, _w = ee.convert(result["packageDetail"]["dataStr"])
                    pads = conv.pads
                except (KeyError, TypeError, ValueError):
                    pads = []
            pad_numbers = [p["number"] for p in pads]
            names = {p["number"]: p["name"] for u in parsed for p in u["pins"]}
            numbers_plan, info = ep.default_number_plan(
                sorted(set(pad_numbers) | set(names)),
                names,
                pads,
                pkg,
                str(result.get("title") or ""),
                params.get("mountPadName"),
            )
            mount_name = info["mountPadName"]
            seen_mount = False
            for u in parsed:
                for pin in u["pins"]:
                    new = numbers_plan.get(pin["number"])
                    if new is None:
                        continue
                    if new == [mount_name] and pin["number"] in info["mountPads"]:
                        if seen_mount:
                            pin_plan[id(pin)] = []
                            collapsed.append(pin["number"])
                            continue
                        seen_mount = True
                        if ep.norm_name(pin["name"]) in ep.MOUNT_PIN_NAMES or not ep.meaningful(
                            pin["name"], pin["number"]
                        ):
                            pin["name"] = "SHIELD" if mount_name == "SH" else "MP"
                    pin_plan[id(pin)] = new
                    if new != [pin["number"]]:
                        renamed[pin["number"]] = new
        laid = [dict(layout_unit(u, pin_plan), unit=u["unit"]) for u in parsed]
        numbers = [p["number"] for u in laid for p in u["pins"]]
        dupes = sorted({n for n in numbers if numbers.count(n) > 1})
        if dupes:
            warnings.append(
                "pin numbers used more than once (stacked or repeated in EasyEDA): "
                + ", ".join(dupes[:10])
            )

        footprint = params.get("footprint")
        if footprint is None:
            footprint = ""
            try:
                pretty, fp_nick, _reg = ee.resolve_library(
                    params.get("footprintLibrary"), project_dir
                )
            except ee.EasyEdaError:
                pretty = None  # no project: nothing to look in
            if pretty is not None:
                pkg_name = ee.footprint_name(result, lcsc) if result.get("packageDetail") else ""
                footprint = find_imported_footprint(lcsc, pretty, fp_nick, pkg_name) or ""
        if params.get("reference"):
            prefix = re.sub(r"[^A-Za-z_]", "", str(params["reference"])) or "U"
        else:
            prefix = kicad_reference_prefix(str(c_para.get("pre") or "U"))
        lc = result.get("lcsc") if isinstance(result.get("lcsc"), dict) else {}
        props = {
            "Reference": prefix,
            "Value": mpn or name,
            "Footprint": str(footprint),
            "Datasheet": str(lc.get("url") or "~"),
            "Description": f"{mpn} (LCSC {lcsc}, EasyEDA symbol). {ee.ATTRIBUTION}".strip(),
            "LCSC": lcsc,
        }
        skipped: Dict[str, int] = {}
        for u in parsed:
            for kind, n in u["skipped"].items():
                skipped[kind] = skipped.get(kind, 0) + n

        if lib_file.exists():
            content = lib_file.read_text(encoding="utf-8")
            if not content.lstrip().startswith("(kicad_symbol_lib"):
                raise SymbolError(f"{lib_file} is not a KiCad symbol library")
        else:
            from commands.symbol_creator import symbol_lib_header

            version, gen_version = symbol_lib_header(str(lib_file.parent))
            content = (
                f'(kicad_symbol_lib\n\t(version {version})\n\t(generator "kicad-mcp")\n'
                f'\t(generator_version "{gen_version}")\n)\n'
            )
        kicad10 = _lib_version(content) >= 20251024
        exists = re.search(r'\(symbol\s+"' + re.escape(name) + r'"[\s)]', content)
        if exists and not params.get("overwrite", False):
            return {
                "success": False,
                "message": f"symbol {name} exists in {lib_file}; pass overwrite=true to replace it",
                "symbol": f"{nickname}:{name}",
            }
        if exists:
            from commands.symbol_creator import SymbolCreator

            content = SymbolCreator()._remove_symbol(content, name)
        block = render_symbol(name, laid, props, kicad10)
    except (SymbolError, ee.EasyEdaError) as exc:
        return {"success": False, "message": str(exc)}
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return {"success": False, "message": f"import failed: {exc}"}

    body = content.rstrip()
    if body.endswith(")"):
        body = body[:-1].rstrip()
    text = body + "\n" + block + "\n)\n"
    lib_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = lib_file.with_name(lib_file.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, lib_file)
    from commands.symbol_creator import SymbolCreator, _invalidate_symbol_caches

    _invalidate_symbol_caches()

    registration: Optional[Dict[str, Any]] = None
    register = params.get("register")
    if register is None:
        register = project_dir is not None and not registered
    if register and not registered:
        reg = SymbolCreator().register_symbol_library(
            library_path=str(lib_file),
            library_name=nickname,
            description="LCSC/EasyEDA symbols imported by kicad-mcp",
            scope=str(params.get("scope") or "project"),
            project_path=str(project_dir) if project_dir else None,
        )
        registration = {
            "success": bool(reg.get("success")),
            "table": reg.get("table_path"),
            "alreadyRegistered": bool(reg.get("already_registered")),
        }
        if not reg.get("success"):
            warnings.append(f"library not registered: {reg.get('error') or reg.get('message')}")

    pin_count = sum(len(u["pins"]) for u in laid)
    out: Dict[str, Any] = {
        "success": True,
        "message": (
            f"Wrote {nickname}:{name} ({pin_count} pins"
            + (f", {len(laid)} units" if len(laid) > 1 else "")
            + f") from {source}"
            + (f"; Footprint {props['Footprint']}" if props["Footprint"] else "; no Footprint")
        ),
        "symbol": f"{nickname}:{name}",
        "path": str(lib_file),
        "source": source,
        "pins": pin_count,
        "units": len(laid),
        "footprint": props["Footprint"] or None,
        "attribution": ee.ATTRIBUTION,
    }
    if renamed:
        out["renamedPins"] = renamed
    if collapsed:
        out["collapsedMountPins"] = collapsed
    if skipped:
        out["skippedGraphics"] = skipped
    if not props["Footprint"]:
        warnings.append(
            "no footprint imported for this part was found: Footprint left empty "
            "(import_lcsc_footprint first, or pass footprint)"
        )
    if registration:
        out["registration"] = registration
    if warnings:
        out["warnings"] = warnings
    return out
