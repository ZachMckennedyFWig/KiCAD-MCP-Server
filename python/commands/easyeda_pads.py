"""Pad numbers for EasyEDA footprints that KiCad symbols can map (MCP_ISSUES #51).

EasyEDA's land patterns keep EasyEDA's own pad numbering, which KiCad's symbols
often cannot use:

* combined pads: a USB-C GND pad is ``A1B12`` (one pad for two pins);
* mounting/shell pads get plain numbers (``0``, ``5``/``6``, ``17``/``18``) or the
  shield pads of a USB-C receptacle are ``1``-``4``, never ``MP``/``SH``;
* a 4-pad tactile switch is ``1``-``4`` where KiCad's ``SW_Push`` has two terminals;
* a jack is ``1``-``4`` where KiCad's ``AudioJack4`` has ``S``/``T``/``R1``/``R2``.

Default renaming (``default_number_plan``): combined pads are split into stacked
pads (same geometry, one pad per number); mounting pads become ``MP`` (``SH`` on a
USB-C receptacle, as KiCad's ``USB_C_Receptacle*`` symbols use). A pad counts as a
mounting pad when EasyEDA's symbol names its pin ``EH`` (EasyEDA's mark for shell /
mounting pins) or a similar mechanical name, when it is pad ``0``, when its number is
above the pin count in the package name (``..._4P-...`` with pads 5 and 6), or when
the two or more highest-numbered pads are the only pins named by their own number on
a symbol with named pins and share one size (SKRHABE010's pads 7/8).

``symbol: 'Lib:Name'`` (``plan_pads``) renumbers to that KiCad symbol's pins, using
the first method that maps every signal pad:

1. names: every EasyEDA pin name matches exactly one KiCad pin name (and is unique);
2. numbers: every (split) EasyEDA number is a pin number of the symbol;
3. position: the pads are matched by position (rotation in 90 deg steps +
   translation) against KiCad's stock footprint for the part, found from
   ``stockFootprint``, the symbol's Footprint property, or footprints whose name
   contains the manufacturer part number (filtered by the symbol's ``ki_fp_filters``);
   the stock footprint's pad numbers are taken (several stock pads at one spot give
   stacked pads). Symmetric parts that fit in several orientations are accepted only
   when every fit pairs the pads the same way (a switch's terminals).

A pad no method maps, or an ambiguous position fit, refuses the import with the
proposed mapping; ``padMap`` ({EasyEDA number: new number or list}) overrides any pad.
"""

from __future__ import annotations

import fnmatch
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

#: EasyEDA symbol pin names that mark a mechanical (mounting / shell) pad.
MOUNT_PIN_NAMES = {
    "EH",
    "MP",
    "MH",
    "SH",
    "SHIELD",
    "SHELL",
    "MOUNT",
    "MOUNTING",
    "MECH",
    "MECHANICAL",
}
#: Pin names that say nothing about the pin's function.
_TRIVIAL_NAMES = {"", "~", "NC", "DNC", "N/C", "DUMMY", "NONE"}
_COMBINED = re.compile(r"(?:[A-Z]\d{1,2}){2,4}")
_PKG_PINS = re.compile(r"(?:^|[-_])(\d+)P(?=[-_]|$)", re.IGNORECASE)
_USB_C = re.compile(r"TYPE[-_ ]?C|USB[-_ ]?C", re.IGNORECASE)
#: Default largest pad-centre mismatch for the position match, mm.
DEFAULT_MATCH_TOLERANCE = 0.6


class PadMapError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #


def norm_name(name: Any) -> str:
    s = str(name or "").strip().upper()
    s = re.sub(r"~\{([^}]*)\}", r"\1", s)
    return re.sub(r"[\s~{}]+", "", s)


def meaningful(name: Any, number: Any) -> bool:
    """A pin name that says something beyond the pin number."""
    n = norm_name(name)
    return bool(n) and n != norm_name(number) and not n.isdigit() and n not in _TRIVIAL_NAMES


def split_combined(number: str) -> Optional[List[str]]:
    """``A1B12`` -> ``['A1', 'B12']`` (USB-C style pads that carry two pin numbers)."""
    if _COMBINED.fullmatch(number or ""):
        return re.findall(r"[A-Z]\d{1,2}", number)
    return None


def _natural(number: str) -> List[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", number)]


def _pad_size(p: Dict[str, Any]) -> Tuple[float, float]:
    w, h = float(p.get("w") or 0), float(p.get("h") or 0)
    if int(round(float(p.get("rot") or 0) / 90.0)) % 2:
        w, h = h, w
    return round(w, 2), round(h, 2)


def detect_mount_pads(
    numbers: Sequence[str],
    pin_names: Dict[str, str],
    pads: Sequence[Dict[str, Any]],
    package: str,
) -> Dict[str, str]:
    """EasyEDA pad number -> why it is a mounting/shell pad (see the module doc)."""
    out: Dict[str, str] = {}
    m = _PKG_PINS.search(package or "")
    count = int(m.group(1)) if m else None
    for n in numbers:
        if not n:
            continue
        name = pin_names.get(n)
        up = norm_name(name)
        if up in MOUNT_PIN_NAMES:
            out[n] = f"EasyEDA names its symbol pin '{name}'"
        elif n == "0" and up in ("", "0"):
            out[n] = "pad 0 (EasyEDA's number for an unnumbered mounting pad)"
        elif count and n.isdigit() and int(n) > count and up in ("", n):
            out[n] = f"pad number above the {count} pins of package {package}"
    named = [
        num
        for num, nm in pin_names.items()
        if meaningful(nm, num) and norm_name(nm) not in MOUNT_PIN_NAMES
    ]
    if len(named) >= 2:
        numeric = sorted(
            {n for n in numbers if n.isdigit() and n not in out}, key=lambda s: int(s), reverse=True
        )
        top: List[str] = []
        for n in numeric:
            if norm_name(pin_names.get(n)) == n:
                top.append(n)
            else:
                break
        sizes = {_pad_size(p) for p in pads if p.get("number") in top}
        own_named = [n for n in pin_names if n.isdigit() and norm_name(pin_names[n]) == n]
        if len(top) >= 2 and len(sizes) == 1 and set(own_named) <= set(top) | set(out):
            for n in top:
                out[n] = "the highest pad numbers are the only pins named by their number"
    return out


def default_mount_name(package: str, title: str, override: Optional[str] = None) -> str:
    if override:
        return str(override)
    return "SH" if _USB_C.search(f"{package} {title}") else "MP"


def default_number_plan(
    numbers: Sequence[str],
    pin_names: Dict[str, str],
    pads: Sequence[Dict[str, Any]],
    package: str,
    title: str,
    mount_name: Optional[str] = None,
) -> Tuple[Dict[str, List[str]], Dict[str, Any]]:
    """EasyEDA number -> new numbers for the default renaming, and what was done."""
    mount = detect_mount_pads(numbers, pin_names, pads, package)
    name = default_mount_name(package, title, mount_name)
    plan: Dict[str, List[str]] = {}
    split: Dict[str, List[str]] = {}
    for n in numbers:
        if n in mount:
            plan[n] = [name]
        else:
            parts = split_combined(n)
            if parts:
                plan[n] = parts
                split[n] = parts
    return plan, {"mountPads": mount, "mountPadName": name, "split": split}


# --------------------------------------------------------------------------- #
# KiCad symbols and stock footprints
# --------------------------------------------------------------------------- #


def kicad_symbol_info(spec: str, project_dir: Optional[Path]) -> Dict[str, Any]:
    """Pins, Footprint property and ki_fp_filters of a KiCad symbol ``Lib:Name``
    (``extends`` flattened by the repo's symbol loader)."""
    if not isinstance(spec, str) or ":" not in spec:
        raise PadMapError("symbol must be 'Library:SymbolName'")
    from commands.dynamic_symbol_loader import DynamicSymbolLoader
    from commands.symbol_pins import _parse_symbol_pins

    lib, name = spec.split(":", 1)
    loader = DynamicSymbolLoader(project_path=project_dir)
    try:
        pins = _parse_symbol_pins(loader, lib, name)
        block = loader.extract_symbol_from_library(lib, name) or ""
    except ValueError as exc:
        raise PadMapError(f"symbol {spec}: {exc}") from exc
    if not pins:
        raise PadMapError(f"symbol {spec} has no pins")

    def prop(key: str) -> str:
        m = re.search(r'\(property\s+"' + re.escape(key) + r'"\s+"((?:[^"\\]|\\.)*)"', block)
        return m.group(1) if m else ""

    return {
        "spec": spec,
        "pins": pins,
        "footprint": prop("Footprint"),
        "filters": prop("ki_fp_filters").split(),
    }


_FP_INDEX: Dict[Tuple[str, ...], List[Tuple[str, str, Path, str]]] = {}


def _footprint_index(project_dir: Optional[Path]) -> List[Tuple[str, str, Path, str]]:
    """(nickname, name, file, name pattern) of every footprint in the library tables."""
    from commands.library import LibraryManager

    mgr = LibraryManager(project_path=project_dir)
    key = tuple(sorted(f"{k}={v}" for k, v in mgr.libraries.items()))
    if key not in _FP_INDEX:
        index: List[Tuple[str, str, Path, str]] = []
        for nick, path in mgr.libraries.items():
            d = Path(path)
            if d.is_dir():
                index += [
                    (nick, f.stem, f, _name_pattern(f.stem)) for f in sorted(d.glob("*.kicad_mod"))
                ]
        _FP_INDEX.clear()
        _FP_INDEX[key] = index
    return _FP_INDEX[key]


def _name_pattern(name: str) -> str:
    """Footprint name -> upper-case alphanumerics, ``x`` placeholders (KSC6xxJ) as ``.``."""
    out = []
    for i, ch in enumerate(name):
        if not ch.isalnum():
            continue
        prev = name[i - 1] if i else ""
        nxt = name[i + 1] if i + 1 < len(name) else ""
        if ch == "x" and (prev.isdigit() or prev == "x" or nxt == "x") and (prev or nxt):
            out.append(".")
        else:
            out.append(ch.upper())
    return "".join(out)


def _contains(pattern: str, needle: str, rx: Optional["re.Pattern[str]"] = None) -> bool:
    """*needle* occurs in *pattern* (``.`` matches any one character), starting on and
    matching at least three literal characters, with at most two placeholders."""
    if rx is not None and not rx.search(pattern):
        return False
    n = len(needle)
    for i in range(len(pattern) - n + 1):
        if pattern[i] == ".":
            continue
        if all(pattern[i + j] in (".", needle[j]) for j in range(n)):
            wild = sum(1 for j in range(n) if pattern[i + j] == ".")
            if wild <= 2 and n - wild >= 3:
                return True
    return False


def _needle_regex(needle: str) -> "re.Pattern[str]":
    return re.compile("".join(f"[{re.escape(c)}.]" for c in needle))


def _matches_filters(nick: str, name: str, filters: Sequence[str]) -> bool:
    for f in filters:
        f = f.lower()
        target = f"{nick}:{name}".lower() if ":" in f else name.lower()
        if fnmatch.fnmatchcase(target, f):
            return True
    return False


def stock_candidates(
    mpn: str,
    symbol_info: Optional[Dict[str, Any]],
    explicit: Optional[str],
    project_dir: Optional[Path],
    limit: int = 12,
) -> List[Tuple[str, Path]]:
    """KiCad footprints that may be the part's stock land pattern."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.suffix == ".kicad_mod" and not p.is_absolute() and project_dir is not None:
            p = project_dir / p
        if p.is_file():
            return [(p.stem, p)]
        if ":" in explicit:
            from commands.library import LibraryManager

            nick, name = explicit.split(":", 1)
            lib = LibraryManager(project_path=project_dir).get_library_path(nick)
            if lib and (Path(lib) / f"{name}.kicad_mod").is_file():
                return [(explicit, Path(lib) / f"{name}.kicad_mod")]
        raise PadMapError(f"stockFootprint {explicit} not found in the footprint libraries")
    index = _footprint_index(project_dir)
    by_id = {f"{nick}:{name}": path for nick, name, path, _pat in index}
    out: List[Tuple[str, Path]] = []
    default_fp = (symbol_info or {}).get("footprint") or ""
    if default_fp in by_id:
        out.append((default_fp, by_id[default_fp]))
    needle_full = re.sub(r"[^A-Z0-9]", "", (mpn or "").upper())
    filters = (symbol_info or {}).get("filters") or []
    if len(needle_full) >= 3:
        for length in range(len(needle_full), 2, -1):
            needle = needle_full[:length]
            rx = _needle_regex(needle)
            hits = [(n, nm, p) for n, nm, p, pat in index if _contains(pat, needle, rx)]
            if hits:
                filtered = [h for h in hits if _matches_filters(h[0], h[1], filters)]
                for nick, name, path in filtered or hits:
                    fid = f"{nick}:{name}"
                    if all(fid != o[0] for o in out):
                        out.append((fid, path))
                break
    return out[:limit]


def _stock_pads(path: Path) -> List[Dict[str, Any]]:
    from utils.board_footprints import iter_footprints

    fps = iter_footprints(path.read_text(encoding="utf-8", errors="replace"))
    return fps[0]["pads"] if fps else []


# --------------------------------------------------------------------------- #
# Position matching
# --------------------------------------------------------------------------- #


def _rot(theta: float, x: float, y: float) -> Tuple[float, float]:
    t = math.radians(theta)
    c, s = round(math.cos(t), 12), round(math.sin(t), 12)
    return x * c - y * s, x * s + y * c


def position_match(
    ee_pads: Sequence[Dict[str, Any]],
    signal: Sequence[int],
    stock: Sequence[Dict[str, Any]],
    tol: float,
) -> Dict[str, Any]:
    """Match EasyEDA pads (indices *signal* must all match) onto a stock footprint.

    Returns ``{ok, numbers: {pad index: [stock numbers]}, theta, residual,
    symmetric?, error?}``. Several stock pads at one spot give several numbers.
    """
    groups: List[Tuple[float, float, List[str]]] = []
    for p in stock:
        num = str(p.get("number") or "")
        if not num:
            continue
        for gx, gy, nums in groups:
            if abs(gx - p["x"]) < 0.01 and abs(gy - p["y"]) < 0.01:
                if num not in nums:
                    nums.append(num)
                break
        else:
            groups.append((float(p["x"]), float(p["y"]), [num]))
    if not signal or not groups:
        return {"ok": False, "error": "no numbered pads to match"}
    fits: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    best_res = math.inf
    anchor = signal[0]
    for theta in (0.0, 90.0, 180.0, 270.0):
        rotated = {i: _rot(theta, ee_pads[i]["x"], ee_pads[i]["y"]) for i in range(len(ee_pads))}
        for gx, gy, _n in groups:
            tx, ty = gx - rotated[anchor][0], gy - rotated[anchor][1]
            assign: Dict[int, int] = {}
            for _ in range(3):
                for i in signal:
                    rx, ry = rotated[i][0] + tx, rotated[i][1] + ty
                    assign[i] = min(
                        range(len(groups)),
                        key=lambda g: math.hypot(groups[g][0] - rx, groups[g][1] - ry),
                    )
                tx = sum(groups[assign[i]][0] - rotated[i][0] for i in signal) / len(signal)
                ty = sum(groups[assign[i]][1] - rotated[i][1] for i in signal) / len(signal)
            res = max(
                math.hypot(
                    groups[assign[i]][0] - rotated[i][0] - tx,
                    groups[assign[i]][1] - rotated[i][1] - ty,
                )
                for i in signal
            )
            best_res = min(best_res, res)
            if res > tol:
                continue
            # Distinct EasyEDA positions must land on distinct stock pads.
            taken: Dict[int, Tuple[float, float]] = {}
            clash = False
            for i in signal:
                pos = (round(ee_pads[i]["x"], 2), round(ee_pads[i]["y"], 2))
                g = assign[i]
                if g in taken and taken[g] != pos:
                    clash = True
                    break
                taken[g] = pos
            if clash:
                continue
            numbers = {i: list(groups[assign[i]][2]) for i in signal}
            for i in range(len(ee_pads)):
                if i in numbers or not ee_pads[i].get("number"):
                    continue
                rx, ry = rotated[i][0] + tx, rotated[i][1] + ty
                g = min(
                    range(len(groups)),
                    key=lambda k: math.hypot(groups[k][0] - rx, groups[k][1] - ry),
                )
                if math.hypot(groups[g][0] - rx, groups[g][1] - ry) <= tol:
                    numbers[i] = list(groups[g][2])
            key = tuple(tuple(sorted(numbers[i])) for i in signal)
            if key not in fits or res < fits[key]["residual"]:
                fits[key] = {"theta": theta, "residual": res, "numbers": numbers}
    if not fits:
        return {
            "ok": False,
            "residual": round(best_res, 3) if best_res < math.inf else None,
            "error": (
                f"pads do not match: best fit leaves {best_res:.2f} mm > tolerance {tol} mm"
                if best_res < math.inf
                else "pads do not match"
            ),
        }
    ordered = sorted(fits.values(), key=lambda f: (round(f["residual"], 3), f["theta"] != 0))

    def partition(f: Dict[str, Any]) -> frozenset:
        groups_of: Dict[Tuple[str, ...], List[int]] = {}
        for i in signal:
            groups_of.setdefault(tuple(sorted(f["numbers"][i])), []).append(i)
        return frozenset(frozenset(v) for v in groups_of.values())

    best = ordered[0]
    out: Dict[str, Any] = {
        "ok": True,
        "numbers": best["numbers"],
        "theta": best["theta"],
        "residual": round(best["residual"], 3),
    }
    others = ordered[1:]
    if any(partition(f) != partition(best) for f in others):
        out.update(
            ok=False,
            ambiguous=True,
            error=(
                "the pads fit the stock footprint in several orientations that pair "
                "them differently"
            ),
        )
    elif others:
        out["symmetric"] = True
    return out


# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #


def _apply(pads: Sequence[Dict[str, Any]], plan: Sequence[List[str]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for pad, numbers in zip(pads, plan):
        for num in numbers or [pad["number"]]:
            out.append(dict(pad, number=num))
    return out


def _pad_map_param(raw: Any) -> Dict[str, List[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PadMapError("padMap must be an object {EasyEDA pad number: new number or list}")
    out: Dict[str, List[str]] = {}
    for k, v in raw.items():
        vals = v if isinstance(v, list) else [v]
        out[str(k)] = [str(x) for x in vals if str(x) != ""]
    return out


def _summary_mapping(pads: Sequence[Dict[str, Any]], plan: Sequence[List[str]]) -> Dict[str, str]:
    acc: Dict[str, List[str]] = {}
    for pad, numbers in zip(pads, plan):
        if not pad.get("number"):
            continue
        cur = acc.setdefault(pad["number"], [])
        for n in numbers or [pad["number"]]:
            if n not in cur:
                cur.append(n)
    return {
        k: "/".join(v) for k, v in sorted(acc.items(), key=lambda kv: _natural(kv[0])) if v != [k]
    }


def plan_pads(
    pads: Sequence[Dict[str, Any]],
    result: Dict[str, Any],
    package: str,
    *,
    rename: bool = True,
    symbol: Optional[str] = None,
    pad_map: Any = None,
    stock_footprint: Optional[str] = None,
    mount_name: Optional[str] = None,
    project_dir: Optional[Path] = None,
    tolerance: float = DEFAULT_MATCH_TOLERANCE,
) -> Dict[str, Any]:
    """New pad list plus a report; ``error`` set when the import must be refused."""
    from commands.easyeda_symbol import symbol_pin_names

    pin_names = symbol_pin_names(result)
    title = str(result.get("title") or "")
    explicit = _pad_map_param(pad_map)
    numbers = sorted({p["number"] for p in pads if p.get("number")}, key=_natural)
    default_plan, info = default_number_plan(numbers, pin_names, pads, package, title, mount_name)
    plan: List[List[str]] = [[] for _ in pads]
    report: Dict[str, Any] = {}

    if not symbol:
        if not rename and not explicit:
            return {"pads": list(pads), "report": {}}
        for i, p in enumerate(pads):
            n = p.get("number") or ""
            if n in explicit:
                plan[i] = explicit[n]
            elif rename and n in default_plan:
                plan[i] = default_plan[n]
        if rename:
            if info["mountPads"]:
                report["mountPads"] = info["mountPads"]
                report["mountPadName"] = info["mountPadName"]
            if info["split"]:
                report["splitPads"] = info["split"]
        report["mapping"] = _summary_mapping(pads, plan)
        report["method"] = (
            "padMap+default" if explicit and rename else "padMap" if explicit else "default"
        )
        return {"pads": _apply(pads, plan), "report": report}

    # --- symbol mode -------------------------------------------------------
    sym = kicad_symbol_info(symbol, project_dir)
    kpins = sym["pins"]
    knumbers = {p["number"] for p in kpins}
    mount_target = (
        "SH"
        if "SH" in knumbers
        else "MP" if "MP" in knumbers else default_mount_name(package, title, mount_name)
    )
    mount = info["mountPads"]
    report.update(symbol=symbol, mountPadName=mount_target)
    if mount:
        report["mountPads"] = mount

    signal = [
        i
        for i, p in enumerate(pads)
        if p.get("number")
        and p["number"] not in explicit
        and p["number"] not in mount
        and (p.get("layer") != "11" or p.get("plated", True))
    ]
    for i, p in enumerate(pads):
        n = p.get("number") or ""
        if n in explicit:
            plan[i] = explicit[n]
        elif n in mount:
            plan[i] = [mount_target]

    parts_of = {i: split_combined(pads[i]["number"]) or [pads[i]["number"]] for i in signal}
    distinct = sorted({part for i in signal for part in parts_of[i]}, key=_natural)
    name_of = {part: pin_names.get(pads[i]["number"], "") for i in signal for part in parts_of[i]}

    # 1. names
    def name_mapping() -> Optional[Dict[str, str]]:
        ee_by_name: Dict[str, List[str]] = {}
        for part in distinct:
            if not meaningful(name_of.get(part), part):
                return None
            ee_by_name.setdefault(norm_name(name_of[part]), []).append(part)
        k_by_name: Dict[str, List[str]] = {}
        for kp in kpins:
            if meaningful(kp["name"], kp["number"]):
                lst = k_by_name.setdefault(norm_name(kp["name"]), [])
                if kp["number"] not in lst:
                    lst.append(kp["number"])
        out: Dict[str, str] = {}
        for nm, parts in ee_by_name.items():
            if len(parts) != 1 or len(k_by_name.get(nm, [])) != 1:
                return None
            out[parts[0]] = k_by_name[nm][0]
        return out

    method = ""
    part_map: Optional[Dict[str, str]] = None
    if distinct:
        part_map = name_mapping()
        if part_map is not None:
            method = "name"
        elif all(part in knumbers for part in distinct):
            part_map = {part: part for part in distinct}
            method = "number"
    elif not signal:
        method = "padMap" if explicit else "none"

    if part_map is not None:
        for i in signal:
            plan[i] = [part_map[part] for part in parts_of[i]]
        if method == "number":
            kname = {kp["number"]: kp["name"] for kp in kpins}
            diffs = {
                part: f"{name_of[part]} vs {kname.get(part)}"
                for part in distinct
                if meaningful(name_of.get(part), part)
                and meaningful(kname.get(part), part)
                and norm_name(name_of[part]) != norm_name(kname.get(part))
            }
            if diffs:
                report["nameDifferences"] = dict(list(diffs.items())[:12])
    elif signal:
        # 3. position against KiCad's stock footprint
        mpn = str(
            ((result.get("dataStr") or {}).get("head") or {})
            .get("c_para", {})
            .get("Manufacturer Part")
            or title
        )
        candidates = stock_candidates(mpn, sym, stock_footprint, project_dir)
        tried: List[Dict[str, Any]] = []
        good: List[Tuple[str, Dict[str, Any]]] = []
        for fid, path in candidates:
            try:
                stock = _stock_pads(path)
            except OSError as exc:
                tried.append({"footprint": fid, "error": str(exc)})
                continue
            if not any(sp.get("number") for sp in stock):
                continue  # logos, gauges: nothing to match
            m = position_match(pads, signal, stock, tolerance)
            entry: Dict[str, Any] = {"footprint": fid}
            if m.get("ok"):
                missing = sorted(
                    {n for i in signal for n in m["numbers"][i] if n not in knumbers}, key=_natural
                )
                if missing:
                    entry["error"] = f"stock pad(s) {', '.join(missing)} are not pins of {symbol}"
                else:
                    entry["residual"] = m["residual"]
                    good.append((fid, m))
            else:
                entry["error"] = m.get("error")
            tried.append(entry)
        report["stockCandidates"] = tried[:8]
        if good:
            labels = {fid: tuple(tuple(sorted(m["numbers"][i])) for i in signal) for fid, m in good}
            first_fid, first = good[0]
            conflicting = [fid for fid, _m in good if labels[fid] != labels[first_fid]]
            if conflicting:
                report["method"] = "position"
                report["mapping"] = _summary_mapping(
                    pads, [first["numbers"].get(i, []) for i in range(len(pads))]
                )
                return {
                    "pads": list(pads),
                    "report": report,
                    "error": (
                        f"stock footprints {first_fid} and {conflicting[0]} match the pads but "
                        "number them differently: pass stockFootprint or padMap"
                    ),
                }
            method = "position"
            report["stockFootprint"] = first_fid
            report["residualMm"] = first["residual"]
            if first.get("symmetric"):
                report["symmetric"] = (
                    "the part fits the stock footprint in more than one orientation with "
                    "the same pad pairing; terminal labels taken from the best fit"
                )
            for i in signal:
                plan[i] = first["numbers"][i]
            for i, p in enumerate(pads):
                n = p.get("number") or ""
                if n in mount and i in first["numbers"]:
                    nums = [x for x in first["numbers"][i] if x in knumbers]
                    if nums:
                        plan[i] = nums
        else:
            # Partial: unique names, then numbers that are pins.
            used: set = set()
            partial: Dict[str, str] = {}
            k_by_name: Dict[str, List[str]] = {}
            for kp in kpins:
                if meaningful(kp["name"], kp["number"]):
                    k_by_name.setdefault(norm_name(kp["name"]), []).append(kp["number"])
            for part in distinct:
                nm = norm_name(name_of.get(part))
                if meaningful(name_of.get(part), part) and len(set(k_by_name.get(nm, []))) == 1:
                    partial[part] = k_by_name[nm][0]
                    used.add(partial[part])
            for part in distinct:
                if part not in partial and part in knumbers and part not in used:
                    partial[part] = part
                    used.add(part)
            unmapped = [p for p in distinct if p not in partial]
            report["method"] = "partial"
            report["mapping"] = {k: v for k, v in partial.items() if k != v}
            report["unmappedPads"] = unmapped
            report["pinsWithoutPad"] = sorted(knumbers - used - {mount_target}, key=_natural)
            why = (
                "no stock footprint found for the part"
                if not candidates
                else "no stock footprint maps the pads onto its pins (see stockCandidates)"
            )
            return {
                "pads": list(pads),
                "report": report,
                "error": (
                    f"cannot map EasyEDA pad(s) {', '.join(unmapped[:12])} to pins of {symbol}: "
                    f"names and numbers do not decide it and {why}. Pass padMap "
                    "{EasyEDA number: pin number} or stockFootprint"
                ),
            }

    new_pads = _apply(pads, plan)
    used_numbers = {p["number"] for p in new_pads}
    report["method"] = method or "padMap"
    report["mapping"] = _summary_mapping(pads, plan)
    without = sorted(knumbers - used_numbers, key=_natural)
    if without:
        report["pinsWithoutPad"] = without
    not_pins = sorted(
        {p["number"] for p in new_pads if p["number"] and p["number"] not in knumbers},
        key=_natural,
    )
    if not_pins:
        report["padsNotInSymbol"] = not_pins
    return {"pads": new_pads, "report": report}
