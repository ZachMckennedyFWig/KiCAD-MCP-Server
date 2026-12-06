"""Part-level sync tools: pin_map, check_variant, swap_part (sync workstream).

* ``pin_map(reference)`` (MCP_ISSUES #126): pad number -> pin name, pin type and net from the
  schematic (kicad-cli's netlist, as KiCad's Update PCB uses it), side by side with the board
  pad, so an audit can map CSn/SWn to pads without parsing the symbol library.
* ``check_variant(reference, newLcsc)`` (wishlist #24): the part on the board against a
  candidate LCSC part before a swap: symbol pins by number (EasyEDA's symbol for the candidate),
  footprint pads (the candidate's EasyEDA land pattern imported into a scratch library and
  compared pad by pad with the current footprint), stock/price and catalogue attribute
  differences (flash/RAM of an MCU). Stock comes from a live-stock helper when the fab
  workstream provides one, else from the local JLC catalogue with its date.
* ``swap_part(reference, value?, lcsc?, footprint?)`` (wishlist #24, MCP_ISSUES #139): writes
  the change to every unit of the symbol in the schematic, to the design board and to every
  board derived from it (split copies, panels: found through ``<board>.kicad_mcp.json`` files
  that name source boards), in one call, and lists what needs a rebuild.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from commands.footprint_compare import compare_footprints

logger = logging.getLogger("kicad_interface")

_SKIP_DIRS = {".git", "node_modules", ".mcp-backups", "__pycache__", ".history"}


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _natural(s: str) -> List[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s or "")]


# --------------------------------------------------------------------------- #
# Project files
# --------------------------------------------------------------------------- #


def _board_path(params: Dict[str, Any], board: Any) -> Optional[str]:
    if params.get("boardPath"):
        return str(params["boardPath"])
    try:
        name = board.GetFileName() if board is not None else ""
    except Exception:
        name = ""
    return name or None


def _schematic_path(params: Dict[str, Any], board_path: Optional[str]) -> Optional[Path]:
    if params.get("schematicPath"):
        return Path(params["schematicPath"])
    if not board_path:
        return None
    sch = Path(board_path).with_suffix(".kicad_sch")
    if sch.is_file():
        return sch
    found = sorted(Path(board_path).parent.glob("*.kicad_sch"))
    return found[0] if found else None


_NETLIST_CACHE: Dict[str, Tuple[Any, Any]] = {}


def _schematic_state(root: Path) -> Tuple[Any, ...]:
    out = []
    for p in sorted(root.parent.rglob("*.kicad_sch")):
        if _SKIP_DIRS & set(p.parts):
            continue
        try:
            out.append((str(p), p.stat().st_mtime_ns))
        except OSError:
            continue
    return tuple(out)


def project_netlist(schematic: Path) -> Any:
    """kicad-cli's netlist of ``schematic``, cached until a sheet file changes."""
    from utils.kicad_cli import resolve_kicad_cli
    from utils.kicad_netlist import export_netlist

    key = str(schematic.resolve())
    state = _schematic_state(schematic)
    cached = _NETLIST_CACHE.get(key)
    if cached and cached[0] == state:
        return cached[1]
    cli = resolve_kicad_cli()
    if not cli:
        raise RuntimeError("kicad-cli not found: the netlist (pin names, nets) needs it")
    netlist = export_netlist(cli, str(schematic))
    if netlist is None:
        raise RuntimeError(f"kicad-cli could not export the netlist of {schematic}")
    _NETLIST_CACHE[key] = (state, netlist)
    return netlist


def _component(netlist: Any, ref: str) -> Optional[Dict[str, Any]]:
    return next((c for c in netlist.components if c.get("reference") == ref), None)


def _lcsc_field(fields: Dict[str, str]) -> Tuple[Optional[str], str]:
    from commands.bom_tools import is_lcsc_field

    for name, value in (fields or {}).items():
        if is_lcsc_field(name):
            return name, value or ""
    return None, ""


# --------------------------------------------------------------------------- #
# pin_map
# --------------------------------------------------------------------------- #


def pin_map(params: Dict[str, Any], board_provider: Callable[[], Any]) -> Dict[str, Any]:
    """Tool: pad number -> [pin name, pin type, net] of a part, and the board pads beside it."""
    ref = str(params.get("reference") or "").strip()
    if not ref:
        return _fail("reference is required")
    board = board_provider()
    board_path = _board_path(params, board)
    sch = _schematic_path(params, board_path)
    if sch is None or not sch.is_file():
        return _fail("schematic not found: pass schematicPath or open the project first")
    try:
        netlist = project_netlist(sch)
    except RuntimeError as exc:
        return _fail(str(exc))
    comp = _component(netlist, ref)
    if comp is None:
        return _fail(f"{ref} is not in the schematic ({sch.name})")
    pins: Dict[str, List[str]] = {}
    for (r, pin), net in netlist.pad_nets.items():
        if r != ref:
            continue
        name, ptype = netlist.pad_pins.get((r, pin), ("", ""))
        pins[pin] = [name, ptype, net]
    wanted = params.get("pads")
    if wanted:
        pins = {k: v for k, v in pins.items() if k in {str(p) for p in wanted}}
    pins = dict(sorted(pins.items(), key=lambda kv: _natural(kv[0])))
    out: Dict[str, Any] = {
        "success": True,
        "reference": ref,
        "value": comp.get("value", ""),
        "footprint": comp.get("footprint", ""),
        "pinCount": len(pins),
        "pins": pins,
        "columns": ["name", "type", "net"],
    }
    fp = None
    if board is not None and params.get("board", True) is not False:
        try:
            fp = board.FindFootprintByReference(ref)
        except Exception:
            fp = None
    if fp is not None:
        board_pads: Dict[str, Tuple[str, str]] = {}
        for pad in fp.Pads():
            num = str(pad.GetNumber())
            if num and num not in board_pads:
                board_pads[num] = (pad.GetNetname(), pad.GetPinFunction())
        all_pins = {pin for (r, pin) in netlist.pad_nets if r == ref}
        without_pin = sorted(set(board_pads) - all_pins, key=_natural)
        without_pad = sorted(all_pins - set(board_pads), key=_natural)
        net_diff = [
            f"{n}: board {board_pads[n][0]!r} vs schematic {pins[n][2]!r}"
            for n in pins
            if n in board_pads and board_pads[n][0] != pins[n][2]
        ]
        name_missing = sum(1 for n in pins if n in board_pads and board_pads[n][1] != pins[n][0])
        check: Dict[str, Any] = {"pads": len(board_pads)}
        if without_pin:
            check["padsWithoutPin"] = without_pin[:20]
        if without_pad:
            check["pinsWithoutPad"] = without_pad[:20]
        if net_diff:
            check["netDiffers"] = net_diff[:20]
            check["netDiffersCount"] = len(net_diff)
        if name_missing:
            check["padPinNamesStale"] = name_missing
            check["hint"] = "sync_schematic_to_board copies pin names to the pads"
        out["board"] = check
    issues = [
        k for k in out.get("board", {}) if k not in ("pads", "hint") and not k.endswith("Count")
    ]
    out["message"] = f"{ref} ({out['value']}): {len(pins)} pins" + (
        f"; board differs: {', '.join(issues)}" if issues else ""
    )
    return out


# --------------------------------------------------------------------------- #
# Stock / catalogue
# --------------------------------------------------------------------------- #

#: Where a live-stock helper from the fab workstream may live: (module, function). The helper
#: takes a list of LCSC numbers and returns {lcsc: {"stock": int, "price": float?, ...}}.
LIVE_STOCK_HELPERS = (
    ("commands.jlc_live_stock", "live_stock"),
    ("commands.jlc_live", "live_stock"),
    ("commands.jlc_stock", "live_stock"),
    ("commands.jlc_sourcing", "live_stock"),
    ("commands.fab_package", "live_stock"),
)


def _live_stock(lcscs: List[str]) -> Optional[Dict[str, Any]]:
    for module, name in LIVE_STOCK_HELPERS:
        try:
            fn = getattr(importlib.import_module(module), name, None)
        except Exception:
            continue
        if not callable(fn):
            continue
        try:
            res = fn(lcscs)
        except Exception as exc:
            logger.info(f"live stock via {module}.{name} failed: {exc}")
            return None
        if isinstance(res, dict):
            return res
    return None


def catalogue_parts(lcscs: List[str], qty: int, live: bool = True) -> Dict[str, Any]:
    """{parts: {lcsc: {...}}, stockSource, cacheDate?} from live stock and/or the JLC cache."""
    from commands.jlc_sourcing import PartsDB, unit_price

    parts: Dict[str, Dict[str, Any]] = {}
    info: Dict[str, Any] = {"parts": parts}
    try:
        with PartsDB.open() as db:
            info["cacheDate"] = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(db.path)))
            for lcsc in lcscs:
                row = db.get(lcsc)
                if row:
                    parts[lcsc] = {
                        "mfr": row["mfr"],
                        "package": row["package"],
                        "description": row["description"][:160],
                        "libraryType": row["libraryType"],
                        "stock": row["stock"],
                        "unitPrice": unit_price(row["prices"], qty),
                        "attributes": row["attributes"],
                    }
    except (FileNotFoundError, OSError, Exception) as exc:  # no catalogue
        info["cacheError"] = str(exc)
    info["stockSource"] = "cache"
    live_res = _live_stock(lcscs) if live else None
    if live_res:
        info["stockSource"] = "live"
        for lcsc, row in live_res.items():
            entry = parts.setdefault(str(lcsc), {})
            if isinstance(row, dict):
                if "stock" in row:
                    entry["stock"] = row["stock"]
                if row.get("price") is not None:
                    entry["unitPrice"] = row["price"]
    return info


def attribute_differences(a: Dict[str, str], b: Dict[str, str], limit: int = 15) -> List[str]:
    """Catalogue attributes that differ: "Program Memory Size: 2MB -> 1MB"."""
    out: List[str] = []
    for key in sorted(set(a) | set(b)):
        va, vb = (a.get(key) or "").strip(), (b.get(key) or "").strip()
        if va.lower() != vb.lower():
            out.append(f"{key}: {va or '-'} -> {vb or '-'}")
    return out[:limit]


# --------------------------------------------------------------------------- #
# check_variant
# --------------------------------------------------------------------------- #


def _norm_pin(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (name or "").upper())


def compare_pins(
    current: Dict[str, Tuple[str, str]], candidate: Dict[str, str], limit: int = 20
) -> Dict[str, Any]:
    """Current symbol pins {number: (name, type)} against the candidate's {number: name}."""
    missing = sorted(set(current) - set(candidate), key=_natural)
    extra = sorted(set(candidate) - set(current), key=_natural)
    differ = []
    for num in sorted(set(current) & set(candidate), key=_natural):
        a, b = current[num][0], candidate[num]
        if _norm_pin(a) and _norm_pin(b) and _norm_pin(a) != _norm_pin(b) and a != "~":
            differ.append(f"{num}: {a} -> {b}")
    out: Dict[str, Any] = {
        "current": len(current),
        "candidate": len(candidate),
        "same": not missing and not extra and not differ,
    }
    if missing:
        out["onlyCurrent"] = missing[:limit]
    if extra:
        out["onlyCandidate"] = extra[:limit]
    if differ:
        out["nameDiffers"] = differ[:limit]
        out["nameDiffersCount"] = len(differ)
    return out


def _symbol_lib_id(sch: Path, ref: str) -> Optional[str]:
    from utils.sheet_tree import sheet_tree

    for sheet in sheet_tree(sch):
        try:
            text = sheet.read_text(encoding="utf-8")
        except OSError:
            continue
        for start, end in _placed_symbols(text):
            block = text[start:end]
            if _block_ref_matches(block, ref):
                m = re.search(r'\(lib_id\s+"([^"]+)"', block)
                return m.group(1) if m else None
    return None


def check_variant(
    params: Dict[str, Any],
    board_provider: Callable[[], Any],
    fetch: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Tool: compare the part at ``reference`` with candidate LCSC part ``newLcsc``."""
    from commands import easyeda_import as ee
    from commands import footprint_compare as fc
    from commands.easyeda_symbol import symbol_pin_names

    ref = str(params.get("reference") or "").strip()
    new = params.get("newLcsc")
    if not ref or not new:
        return _fail("reference and newLcsc are required")
    try:
        new = ee.normalize_lcsc(new)
    except ee.EasyEdaError as exc:
        return _fail(str(exc))
    board = board_provider()
    board_path = _board_path(params, board)
    sch = _schematic_path(params, board_path)
    if sch is None or not sch.is_file():
        return _fail("schematic not found: pass schematicPath or open the project first")
    try:
        netlist = project_netlist(sch)
    except RuntimeError as exc:
        return _fail(str(exc))
    comp = _component(netlist, ref)
    if comp is None:
        return _fail(f"{ref} is not in the schematic")
    _field, current_lcsc = _lcsc_field(comp.get("fields") or {})
    current_lcsc = str(params.get("currentLcsc") or current_lcsc or "").strip().upper()
    project_dir = sch.parent
    warnings: List[str] = []
    out: Dict[str, Any] = {
        "success": True,
        "reference": ref,
        "current": {
            "lcsc": current_lcsc or None,
            "value": comp.get("value"),
            "footprint": comp.get("footprint"),
        },
        "candidate": {"lcsc": new},
    }

    # Candidate data from EasyEDA (cached per part).
    fetch = fetch or ee.fetch_component
    try:
        result, source = fetch(new, refresh=bool(params.get("refresh", False)))
    except ee.EasyEdaError as exc:
        return _fail(f"{new}: {exc}")
    out["candidate"]["title"] = str(result.get("title") or "")
    out["candidate"]["package"] = ee.footprint_name(result, new)

    # Symbol pins by number.
    current_pins = {
        pin: netlist.pad_pins.get((r, pin), ("", "")) for (r, pin) in netlist.pad_nets if r == ref
    }
    out["pins"] = compare_pins(current_pins, symbol_pin_names(result))

    # Footprint pads: candidate's land pattern in a scratch library.
    scratch = Path(tempfile.mkdtemp(prefix="kicad_mcp_variant_"))
    imp_params: Dict[str, Any] = {
        "lcsc": new,
        "library": str(scratch / "VARIANT.pretty"),
        "projectPath": str(project_dir),
        "register": False,
        "overwrite": True,
        "compareStock": False,
    }
    symbol = _symbol_lib_id(sch, ref)
    imported = None
    if symbol:
        imported = ee.import_lcsc_footprint(dict(imp_params, symbol=symbol), fetch=fetch)
    if not imported or not imported.get("success"):
        imported = ee.import_lcsc_footprint(imp_params, fetch=fetch)
    footprint_report: Dict[str, Any] = {}
    if imported.get("success"):
        footprint_report["scratch"] = imported.get("path")
        try:
            cur_geo, cur_label = fc.resolve_geometry(comp.get("footprint") or "", project_dir)
            new_geo = fc.geometry_from_text(Path(imported["path"]).read_text(encoding="utf-8"))
            cmp = fc.compare_geometry(cur_geo, new_geo)
            rep = fc.comparison_reply(cmp, cur_label, f"{new} (EasyEDA)", 8)
            footprint_report.update(
                {k: rep[k] for k in ("message", "same", "pads", "flaggedCount", "flagged")}
            )
        except (fc.FootprintSpecError, OSError, ValueError) as exc:
            footprint_report["message"] = f"current footprint not comparable: {exc}"
    else:
        footprint_report["message"] = f"candidate footprint not imported: {imported.get('message')}"
    out["footprint"] = footprint_report

    # Stock, price, catalogue attributes.
    try:
        qty = max(1, int(params.get("quantity", 1)))
    except (TypeError, ValueError):
        qty = 1
    lcscs = [x for x in (current_lcsc, new) if x]
    cat = catalogue_parts(lcscs, qty, live=params.get("liveStock", True) is not False)
    cur_row = cat["parts"].get(current_lcsc, {}) if current_lcsc else {}
    new_row = cat["parts"].get(new, {})
    for key, row in (("current", cur_row), ("candidate", new_row)):
        for k in ("mfr", "package", "libraryType", "stock", "unitPrice", "description"):
            if row.get(k) is not None:
                out[key][k] = row[k]
    out["stockSource"] = cat["stockSource"]
    if cat.get("cacheDate"):
        out["cacheDate"] = cat["cacheDate"]
    if cat["stockSource"] == "cache":
        warnings.append(
            f"stock from the local JLC catalogue dated {cat.get('cacheDate', '?')}, not live"
        )
    if cur_row.get("attributes") or new_row.get("attributes"):
        out["attributeDifferences"] = attribute_differences(
            cur_row.get("attributes") or {}, new_row.get("attributes") or {}
        )
    if not new_row:
        warnings.append(f"{new} is not in the local JLC catalogue")

    verdict = []
    verdict.append("pins match" if out["pins"]["same"] else "PINS DIFFER")
    if "same" in footprint_report:
        over = (footprint_report.get("pads") or {}).get("maxOffsetMm", 0)
        verdict.append(
            "footprint matches"
            if footprint_report["same"] or (footprint_report.get("flaggedCount") == 0)
            else f"footprint differs (max pad offset {over} mm)"
        )
    if new_row.get("stock") is not None:
        verdict.append(f"stock {new_row['stock']} ({cat['stockSource']})")
    out["message"] = f"{ref}: {current_lcsc or comp.get('value')} -> {new}: " + "; ".join(verdict)
    if warnings:
        out["warnings"] = warnings
    out["source"] = source
    return out


# --------------------------------------------------------------------------- #
# swap_part: schematic text edits
# --------------------------------------------------------------------------- #


def _placed_symbols(text: str) -> List[Tuple[int, int]]:
    from utils.paren_match import match_paren

    lib = text.find("(lib_symbols")
    lib_end = match_paren(text, lib) if lib >= 0 else -1
    out = []
    for m in re.finditer(r"\(symbol\s+\(", text):
        pos = m.start()
        if lib >= 0 and lib <= pos <= lib_end:
            continue
        end = match_paren(text, pos)
        if end > pos:
            out.append((pos, end + 1))
    return out


def _block_ref_matches(block: str, ref: str) -> bool:
    if re.search(r'\(property\s+"Reference"\s+"' + re.escape(ref) + r'"', block):
        return True
    return bool(re.search(r'\(reference\s+"' + re.escape(ref) + r'"\)', block))


def _set_property(block: str, name: str, value: str) -> Tuple[str, bool]:
    from utils.sexpr_format import escape_sexpr_string

    rx = re.compile(r'(\(property\s+"' + re.escape(name) + r'"\s+)"((?:[^"\\]|\\.)*)"')
    m = rx.search(block)
    if m is None:
        return block, False
    esc = escape_sexpr_string(value)
    if m.group(2) == esc:
        return block, False
    return block[: m.start()] + m.group(1) + f'"{esc}"' + block[m.end() :], True


def _add_hidden_property(block: str, name: str, value: str) -> str:
    """A new property, a copy of the (hidden) Footprint property's layout."""
    from utils.paren_match import match_paren
    from utils.sexpr_format import escape_sexpr_string

    m = re.search(r'\(property\s+"Footprint"\s+', block)
    if m is None:
        m = re.search(r'\(property\s+"Value"\s+', block)
    if m is None:
        return block
    end = match_paren(block, m.start())
    proto = block[m.start() : end + 1]
    new = re.sub(
        r'^\(property\s+"[^"]*"\s+"(?:[^"\\]|\\.)*"',
        f'(property "{escape_sexpr_string(name)}" "{escape_sexpr_string(value)}"',
        proto,
    )
    if not re.search(r"\(hide\s+yes\)|\shide\)|\shide\s", new):
        new = (
            re.sub(r"\(effects", "(effects (hide yes)", new, count=1) if "(effects" in new else new
        )
    indent = re.search(r"\n([ \t]*)$", block[: m.start()])
    sep = "\n" + (indent.group(1) if indent else "    ")
    return block[: end + 1] + sep + new + block[end + 1 :]


def edit_schematic_part(
    sheets: List[Path], ref: str, changes: Dict[str, Optional[str]], lcsc_name: str, dry: bool
) -> Dict[str, Any]:
    """Apply value / footprint / LCSC to every placed unit of ``ref`` in ``sheets``."""
    from utils.file_io import read_text_preserve_newline, write_text_atomic

    files: List[str] = []
    units = 0
    shared: set = set()
    for sheet in sheets:
        try:
            text, newline = read_text_preserve_newline(sheet)
        except OSError:
            continue
        spans = [s for s in _placed_symbols(text) if _block_ref_matches(text[s[0] : s[1]], ref)]
        if not spans:
            continue
        changed = False
        for start, end in reversed(spans):
            block = text[start:end]
            units += 1
            for other in re.findall(r'\(reference\s+"([^"]+)"\)', block):
                if other != ref:
                    shared.add(other)
            for name, value in (
                ("Value", changes.get("value")),
                ("Footprint", changes.get("footprint")),
            ):
                if value is not None:
                    block, did = _set_property(block, name, value)
                    changed |= did
            if changes.get("lcsc") is not None:
                block, did = _set_property(block, lcsc_name, changes["lcsc"])
                if not did and not re.search(
                    r'\(property\s+"' + re.escape(lcsc_name) + r'"', block
                ):
                    block = _add_hidden_property(block, lcsc_name, changes["lcsc"])
                    did = True
                changed |= did
            text = text[:start] + block + text[end:]
        if changed:
            files.append(str(sheet))
            if not dry:
                write_text_atomic(sheet, text, newline)
    out: Dict[str, Any] = {"files": files, "units": units}
    if shared:
        out["sharedWith"] = sorted(shared, key=_natural)
    return out


# --------------------------------------------------------------------------- #
# swap_part: boards
# --------------------------------------------------------------------------- #


def _board_strings(data: Any, base: Path) -> List[Path]:
    out: List[Path] = []
    if isinstance(data, dict):
        for v in data.values():
            out += _board_strings(v, base)
    elif isinstance(data, list):
        for v in data:
            out += _board_strings(v, base)
    elif isinstance(data, str) and data.lower().endswith(".kicad_pcb"):
        p = Path(data)
        out.append(p if p.is_absolute() else base / p)
    return out


def _key(p: Path) -> str:
    try:
        return os.path.normcase(str(p.resolve()))
    except OSError:
        return os.path.normcase(str(p))


def derived_boards(design: Path, max_depth: int = 5) -> List[Dict[str, str]]:
    """Boards built from ``design`` (split copies, panels), transitively.

    Every ``<board>.kicad_mcp.json`` under the project folder that names other ``.kicad_pcb``
    files (a panel's sources, a split copy's origin, whatever key the writer chose) makes its
    board derived from them. Returns ``[{board, from}]`` in discovery order.
    """
    root = design.parent
    edges: Dict[str, List[Path]] = {}
    for cfg in root.rglob("*.kicad_mcp.json"):
        rel = cfg.relative_to(root)
        if _SKIP_DIRS & set(rel.parts) or len(rel.parts) > max_depth + 1:
            continue
        board = cfg.with_name(cfg.name[: -len(".kicad_mcp.json")] + ".kicad_pcb")
        if not board.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for src in _board_strings(data, cfg.parent):
            if _key(src) != _key(board):
                edges.setdefault(_key(src), []).append(board)
    out: List[Dict[str, str]] = []
    seen = {_key(design)}
    queue = [design]
    while queue:
        cur = queue.pop(0)
        for child in edges.get(_key(cur), []):
            if _key(child) in seen:
                continue
            seen.add(_key(child))
            out.append({"board": str(child), "from": str(cur)})
            queue.append(child)
    return out


def _matching_footprints(board: Any, ref: str, path: str) -> List[Any]:
    fps = list(board.GetFootprints())
    if path:
        by_path = []
        for fp in fps:
            try:
                if fp.GetPath().AsString() == path:
                    by_path.append(fp)
            except Exception:
                continue
        if by_path:
            return by_path
    return [fp for fp in fps if fp.GetReference() == ref]


def apply_to_board(
    board: Any,
    ref: str,
    path: str,
    changes: Dict[str, Optional[str]],
    lcsc_name: str,
    library_dir: Optional[Path],
) -> Dict[str, Any]:
    """Value, LCSC field and footprint (a swap keeping place, side, nets) on one board."""
    import pcbnew

    from utils.footprint_swap import (
        FootprintLoadError,
        footprint_lib_id,
        load_library_footprint,
        swap_footprint,
    )

    found = _matching_footprints(board, ref, path)
    rep: Dict[str, Any] = {"footprints": [fp.GetReference() for fp in found]}
    if not found:
        rep["skipped"] = f"{ref} not on this board"
        return rep
    done: List[str] = []
    for fp in found:
        if changes.get("value") is not None and fp.GetValue() != changes["value"]:
            fp.SetValue(changes["value"])
            done.append("value")
        if changes.get("lcsc") is not None:
            have = fp.GetFieldText(lcsc_name) if fp.HasField(lcsc_name) else None
            if have != changes["lcsc"]:
                fp.SetField(lcsc_name, changes["lcsc"])
                if have is None:
                    field = fp.GetField(lcsc_name)
                    if field is not None:
                        field.SetVisible(False)
                        field.SetLayer(pcbnew.B_Fab if fp.IsFlipped() else pcbnew.F_Fab)
                done.append(lcsc_name)
        want = changes.get("footprint")
        if want and footprint_lib_id(fp) != want:
            from commands.library import LibraryManager

            lib, name = want.split(":", 1)
            lib_path = LibraryManager(project_path=library_dir).get_library_path(lib)
            if not lib_path:
                rep["error"] = f"library '{lib}' not in the fp-lib-table"
                continue
            try:
                new_fp = load_library_footprint(lib_path, name)
            except FootprintLoadError as exc:
                rep["error"] = str(exc)
                continue
            _new, swap = swap_footprint(board, fp, new_fp, lib, name)
            done.append("footprint")
            if swap.get("droppedPadNets"):
                rep["droppedPadNets"] = swap["droppedPadNets"]
    rep["changed"] = sorted(set(done))
    return rep


def swap_part(
    params: Dict[str, Any],
    board_provider: Callable[[], Any],
) -> Dict[str, Any]:
    """Tool: one part change in the schematic, the design board and every derived board."""
    import pcbnew

    from utils.project_settings_guard import preserve_project_settings
    from utils.sheet_tree import sheet_tree

    ref = str(params.get("reference") or "").strip()
    changes = {k: params.get(k) for k in ("value", "lcsc", "footprint")}
    if not ref:
        return _fail("reference is required")
    if all(v is None for v in changes.values()):
        return _fail("give at least one of value, lcsc, footprint")
    if changes["lcsc"] is not None:
        changes["lcsc"] = str(changes["lcsc"]).strip().upper()
    if changes["footprint"] is not None and ":" not in str(changes["footprint"]):
        return _fail("footprint must be Library:Name")
    dry = bool(params.get("dryRun"))
    board = board_provider()
    board_path = _board_path(params, board)
    sch = _schematic_path(params, board_path)
    if sch is None or not sch.is_file():
        return _fail("schematic not found: pass schematicPath or open the project first")
    if not board_path:
        return _fail("no board: pass boardPath or open the project first")

    # Symbol path and LCSC field name from the netlist (before the edit).
    path, lcsc_name = "", str(params.get("lcscField") or "")
    try:
        netlist = project_netlist(sch)
        comp = _component(netlist, ref)
        if comp is None:
            return _fail(f"{ref} is not in the schematic")
        path = comp.get("path") or ""
        if not lcsc_name:
            lcsc_name = _lcsc_field(comp.get("fields") or {})[0] or "LCSC"
    except RuntimeError as exc:
        return _fail(str(exc))

    sch_rep = edit_schematic_part(sheet_tree(sch), ref, changes, lcsc_name, dry)
    warnings: List[str] = []
    if sch_rep.get("sharedWith"):
        warnings.append(
            f"{ref}'s symbol sits in a reused sheet: the schematic change also applies to "
            + ", ".join(sch_rep["sharedWith"][:10])
        )
    if not sch_rep["units"]:
        warnings.append(f"no placed symbol for {ref} found in the sheet files")

    boards: List[Dict[str, Any]] = []
    loaded_path = None
    try:
        loaded_path = board.GetFileName() if board is not None else None
    except Exception:
        loaded_path = None
    design = Path(board_path)
    targets = [{"board": str(design), "from": None}] + derived_boards(design)
    for extra in params.get("derivedBoards") or []:
        if all(_key(Path(extra)) != _key(Path(t["board"])) for t in targets):
            targets.append({"board": str(extra), "from": "derivedBoards"})
    for target in targets:
        tpath = Path(target["board"])
        # A preview never touches the loaded board: it works on a copy read from disk.
        is_loaded = bool(loaded_path) and not dry and _key(Path(loaded_path)) == _key(tpath)
        entry: Dict[str, Any] = {
            "board": str(tpath),
            "role": "design" if target["from"] is None else "derived",
        }
        try:
            b = board if is_loaded else pcbnew.LoadBoard(str(tpath))
        except Exception as exc:
            entry["error"] = f"not loaded: {exc}"
            boards.append(entry)
            continue
        rep = apply_to_board(b, ref, path, changes, lcsc_name, design.parent)
        entry.update(rep)
        if rep.get("changed") and not dry and not is_loaded:
            with preserve_project_settings(str(tpath)):
                b.Save(str(tpath))
            entry["saved"] = True
        elif is_loaded and rep.get("changed"):
            entry["saved"] = "with the loaded board" if not dry else False
        boards.append(entry)

    rebuild: List[str] = []
    changed_boards = [e for e in boards if e.get("changed")]
    for e in changed_boards:
        name = Path(e["board"]).name
        rebuild.append(f"fab_package for {name} (BOM/CPL)")
        if "footprint" in e.get("changed", []):
            rebuild.append(f"{name}: check copper at {ref} (run_drc, refill_zones, reroute)")
    if any("footprint" in e.get("changed", []) for e in changed_boards):
        warnings.append("footprint swapped: tracks that ended on the old pads may be off-pad")
    status = "Preview: would change" if dry else "Changed"
    out: Dict[str, Any] = {
        "success": True,
        "dryRun": dry,
        "message": (
            f"{status} {ref} ("
            + ", ".join(f"{k}={v}" for k, v in changes.items() if v is not None)
            + f") in {len(sch_rep['files'])} sheet file(s) and "
            + f"{len(changed_boards)} of {len(boards)} board(s)"
        ),
        "schematic": sch_rep,
        "boards": boards,
        "needsRebuild": rebuild,
        "lcscField": lcsc_name,
    }
    if warnings:
        out["warnings"] = warnings
    if dry or not any(e.get("saved") == "with the loaded board" for e in boards):
        out["_skipAutoSave"] = True  # the loaded board was not changed
    return out


def _swap_part_route(iface: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    if getattr(iface, "session_backend", None) == "ipc" and not params.get("dryRun"):
        return _fail(
            "swap_part refused: the board is open in KiCad (session pinned to IPC), and KiCad's "
            "next save would overwrite the swap. Close the board in KiCad and reopen the "
            "project, or preview with dryRun."
        )
    return swap_part(params, lambda: getattr(iface, "board", None))


def part_sync_routes(iface: Any) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    provider = lambda: getattr(iface, "board", None)  # noqa: E731
    return {
        "pin_map": lambda params: pin_map(params, provider),
        "compare_footprints": lambda params: compare_footprints(params, provider),
        "check_variant": lambda params: check_variant(params, provider),
        "swap_part": lambda params: _swap_part_route(iface, params),
    }
