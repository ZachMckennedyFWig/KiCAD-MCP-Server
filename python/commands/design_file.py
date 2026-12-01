"""apply_design_file: bulk schematic authoring from a design file (MCP wishlist #2).

Sending a 367-part / 1420-pin design through ``batch_add_and_connect`` costs about 100 KB of
tool-call text. This command reads the same structure from a file instead and writes the sheets
directly as text: every symbol is placed by a shelf packer, every assigned pin gets a label placed
exactly on its connection point (computed from the library symbol), explicit no-connects get a
no-connect flag, and nets that have a power input but no driver get a PWR_FLAG. At the end the
design is checked against KiCad's own netlist with ``assert_connectivity``. The reply is counts.

Design file formats
-------------------
JSON (``.json``), YAML (``.yaml``/``.yml``, needs PyYAML) or a Python file (``.py``) that defines
either ``DESIGN`` (a dict in the JSON shape below) or the globals ``SHEETS`` (sheet name -> list
of components), ``ORDER`` (sheet order) and ``TITLES`` (sheet name -> title). A Python file is run
in a separate interpreter (it is code: only use files you trust) and its data read back as JSON.

JSON shape (a superset of ``batch_add_and_connect``'s components)::

    {
      "sheets": {                      # or a list of {"name", "components", "title"?, "file"?}
        "power": [ <component>, ... ], # or {"components": [...], "title": "...", "file": "..."}
        "mcu":   [ ... ]
      },
      "order": ["power", "mcu"],       # optional sheet order (default: file order)
      "titles": {"power": "Power"},    # optional
      "components": [ ... ],           # optional: parts placed on the root sheet itself
      "pwrFlags": true,                # optional, default true
      "labelType": "global",           # optional: global | local | auto
      "sheetDir": "sch"                # optional: sheet files go in this project subfolder
    }

    <component> = {
      "reference": "U1",              # alias "ref"
      "symbol": "MCU_ST:STM32H743",   # alias "lib", "lib_id"
      "value": "STM32H743",
      "footprint": "Package_QFP:...", # alias "fp"; omitted/null = the symbol's default
      "nets": {"1": "+3V3", "PA0": "BTN1", "12": null},   # pin number or pin name -> net;
                                                           # a name matches every pin with it;
                                                           # null = no-connect flag
      "nc": ["13", "NC"],             # more no-connect pins (numbers or names)
      "dnp": false, "lcsc": "C1234",  # LCSC becomes an "LCSC" field
      "fields": {"MPN": "..."},       # alias "properties": extra (hidden) fields
      "inBom": true, "onBoard": true,
      "position": {"x": 100, "y": 50} # optional fixed position (mm); default: auto layout
    }

Sheets other than the root are written to ``<name>.kicad_sch`` (or ``file``) next to the root
schematic and added to the root as hierarchical sheets when the root does not reference them yet.
With ``sheetDir`` (a project-relative folder, e.g. ``sch``) they go to ``sch/<name>.kicad_sch``
instead and the root references ``sch/<name>.kicad_sch``; a root sheet of the same name that still
points at a file elsewhere (an earlier run without ``sheetDir``) is moved there, keeping its UUIDs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.paren_match import match_paren
from utils.sexpr_format import escape_sexpr_string
from utils.subprocess_flags import windows_no_console_flags
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

_NS = uuid.UUID("5d2f0c3e-7f0b-4b8e-9a61-6a4d3c2b1e00")
_GRID = 1.27
_PAPERS = [
    ("A4", 297, 210),
    ("A3", 420, 297),
    ("A2", 594, 420),
    ("A1", 841, 594),
    ("A0", 1189, 841),
]
_PIN_RE = re.compile(
    r"\(pin\s+(\w+)\s+\w+\s*\(at\s+(-?[\d.]+)\s+(-?[\d.]+)(?:\s+(-?[\d.]+))?\s*\)"
    r'(.*?)\(name\s+"((?:[^"\\]|\\.)*)".*?\(number\s+"((?:[^"\\]|\\.)*)"',
    re.S,
)
_SUBSYM_RE = re.compile(r'\(symbol\s+"((?:[^"\\]|\\.)*)"')
_UNIT_RE = re.compile(r"_(\d+)_(\d+)$")
_NC_WORDS = {"", "nc", "no_connect", "noconnect", "unconnected"}
_PY_LOADER = r"""
import json, runpy, sys
ns = runpy.run_path(sys.argv[1], run_name="__design__")
def conv(o):
    if isinstance(o, (set, frozenset)):
        return sorted(o, key=str)
    if isinstance(o, tuple):
        return list(o)
    raise TypeError("not JSON serialisable: %s" % type(o).__name__)
if isinstance(ns.get("DESIGN"), dict):
    d = ns["DESIGN"]
elif isinstance(ns.get("SHEETS"), dict):
    d = {"sheets": ns["SHEETS"], "order": ns.get("ORDER"), "titles": ns.get("TITLES")}
else:
    sys.stderr.write("the Python design file defines neither DESIGN nor SHEETS")
    sys.exit(3)
sys.stdout.write(json.dumps(d, default=conv))
"""


class DesignError(ValueError):
    """A problem that stops the whole apply before anything is written."""


# --------------------------------------------------------------------------- loading


def load_design_file(path: Path, timeout: int = 120) -> Dict[str, Any]:
    """Read a JSON / YAML / Python design file into the JSON-shaped dict."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
    elif suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise DesignError("YAML design files need PyYAML (pip install pyyaml)") from exc
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    elif suffix == ".py":
        from utils.py_subprocess import python_command

        proc = subprocess.run(
            python_command(code=_PY_LOADER, args=[str(path)]),
            cwd=str(path.parent),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
        if proc.returncode != 0:
            raise DesignError(
                f"running {path.name} failed: {(proc.stderr or proc.stdout).strip()[-600:]}"
            )
        data = json.loads(proc.stdout)
    else:
        raise DesignError(f"unsupported design file type '{suffix}' (use .json, .yaml or .py)")
    if not isinstance(data, dict):
        raise DesignError("the design file must contain an object/dict at the top level")
    return data


def _norm_pin_key(key: Any) -> str:
    if isinstance(key, float) and key.is_integer():
        key = int(key)
    return str(key)


def normalize_component(raw: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise DesignError(f"component entries must be objects, got {type(raw).__name__}")
    ref = raw.get("reference", raw.get("ref"))
    symbol = raw.get("symbol", raw.get("lib", raw.get("lib_id")))
    if not ref or not isinstance(ref, str):
        raise DesignError(f"component without reference: {json.dumps(raw)[:120]}")
    if not symbol or ":" not in str(symbol):
        raise DesignError(f"{ref}: symbol must be 'Library:Name', got {symbol!r}")
    nets = raw.get("nets") or {}
    if not isinstance(nets, dict):
        raise DesignError(f"{ref}: nets must be a {{pin: net}} map")
    fields = dict(raw.get("fields") or raw.get("properties") or {})
    if raw.get("lcsc"):
        fields.setdefault("LCSC", str(raw["lcsc"]))
    fp = raw.get("footprint", raw.get("fp"))
    pos = raw.get("position")
    return {
        "ref": ref,
        "lib": str(symbol),
        "value": str(raw.get("value") if raw.get("value") is not None else symbol.split(":", 1)[1]),
        "fp": None if fp is None else str(fp),
        "nets": {
            _norm_pin_key(k): (None if v is None or (isinstance(v, str) and not v) else str(v))
            for k, v in nets.items()
        },
        "nc": [_norm_pin_key(k) for k in (raw.get("nc") or [])],
        "dnp": bool(raw.get("dnp", False)),
        "fields": {str(k): str(v) for k, v in fields.items() if v is not None},
        "inBom": raw.get("inBom", raw.get("in_bom")),
        "onBoard": raw.get("onBoard", raw.get("on_board")),
        "position": pos if isinstance(pos, dict) else None,
    }


def normalize_sheet_dir(value: Any) -> Optional[str]:
    """A project-relative folder for the sheet files ("sch", "sheets/v2"), "/"-separated;
    None for none. Absolute paths and ``..`` are refused: the sheets stay in the project."""
    if value is None or (isinstance(value, str) and value.strip() in ("", ".", "./")):
        return None
    if not isinstance(value, str):
        raise DesignError("sheetDir must be a folder name relative to the project")
    parts = [p for p in value.replace("\\", "/").split("/") if p not in ("", ".")]
    if value.strip().startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", value.strip()):
        raise DesignError(f"sheetDir must be relative to the project folder, got {value!r}")
    if any(p == ".." for p in parts):
        raise DesignError(f"sheetDir must stay inside the project folder, got {value!r}")
    return "/".join(parts) or None


def _sheet_file(name: str, file: Any, sheet_dir: Optional[str]) -> str:
    """The project-relative, "/"-separated sheet file: ``file`` as given when it names a
    folder, else ``<sheet_dir>/<file or name.kicad_sch>``."""
    rel = str(file or f"{name}.kicad_sch").replace("\\", "/")
    if sheet_dir and "/" not in rel:
        rel = f"{sheet_dir}/{rel}"
    return rel


def normalize_design(
    data: Dict[str, Any], root_name: str, sheet_dir: Optional[str] = None
) -> List[Dict[str, Any]]:
    """[{name, title, file, components}] in apply order; ``file`` None = the root sheet."""
    sheets_raw = data.get("sheets") or {}
    titles = data.get("titles") or {}
    entries: List[Dict[str, Any]] = []
    if isinstance(sheets_raw, dict):
        for name, spec in sheets_raw.items():
            if isinstance(spec, list):
                spec = {"components": spec}
            if not isinstance(spec, dict):
                raise DesignError(f"sheet '{name}' must be a list of components or an object")
            entries.append(dict(spec, name=str(name)))
    elif isinstance(sheets_raw, list):
        for spec in sheets_raw:
            if not isinstance(spec, dict) or not spec.get("name"):
                raise DesignError("each entry of a sheets list needs a name")
            entries.append(dict(spec, name=str(spec["name"])))
    else:
        raise DesignError("sheets must be an object or a list")
    order = data.get("order")
    if order:
        by_name = {e["name"]: e for e in entries}
        unknown = [n for n in order if n not in by_name]
        if unknown:
            raise DesignError(f"order names unknown sheets: {unknown}")
        entries = [by_name[n] for n in order] + [e for e in entries if e["name"] not in order]
    out: List[Dict[str, Any]] = []
    if data.get("components"):
        out.append(
            {
                "name": root_name,
                "title": data.get("title"),
                "file": None,
                "components": [normalize_component(c) for c in data["components"]],
            }
        )
    for e in entries:
        comps = e.get("components") or []
        if not isinstance(comps, list):
            raise DesignError(f"sheet '{e['name']}': components must be a list")
        out.append(
            {
                "name": e["name"],
                "title": e.get("title") or titles.get(e["name"]),
                "file": _sheet_file(e["name"], e.get("file"), sheet_dir),
                "components": [normalize_component(c) for c in comps],
            }
        )
    if not out:
        raise DesignError("the design has no sheets and no components")
    return out


# --------------------------------------------------------------------------- symbols


class SymbolInfo:
    """Pins, units and geometry of a flattened library symbol."""

    def __init__(self, lib_id: str, block: str):
        self.lib_id = lib_id
        self.block = block
        self.is_power = bool(re.search(r"\(power(\s+\w+)?\s*\)", block[:4000]))
        m = re.search(r'\(property\s+"Footprint"\s+"((?:[^"\\]|\\.)*)"', block)
        self.default_fp = m.group(1) if m else ""
        # pins: number -> dict; per-unit pin lists; unit 0 = common to all units
        self.pins: List[Dict[str, Any]] = []
        self.unit_geom: Dict[int, List[Tuple[float, float]]] = {}
        units = set()
        pos = 1
        while True:
            sm = _SUBSYM_RE.search(block, pos)
            if not sm:
                break
            end = match_paren(block, sm.start())
            if end < 0:
                break
            um = _UNIT_RE.search(sm.group(1))
            unit, style = (int(um.group(1)), int(um.group(2))) if um else (0, 0)
            pos = end + 1
            if style > 1:  # De Morgan alternates: same pins, different body
                continue
            body = block[sm.start() : end + 1]
            if unit:
                units.add(unit)
            pts = self.unit_geom.setdefault(unit, [])
            for pm in _PIN_RE.finditer(body):
                typ, x, y, ang, mid, name, num = pm.groups()
                px, py = float(x), float(y)
                self.pins.append(
                    {
                        "number": num,
                        "name": name,
                        "type": typ,
                        "x": px,
                        "y": py,
                        "angle": int(float(ang or 0)) % 360,
                        "hidden": bool(re.search(r"\bhide\b(?!\s+no)", mid)),
                        "unit": unit,
                    }
                )
                pts.append((px, py))
            for gm in re.finditer(
                r"\((?:start|end|mid|xy|center)\s+(-?[\d.]+)\s+(-?[\d.]+)\)", body
            ):
                pts.append((float(gm.group(1)), float(gm.group(2))))
            for cm in re.finditer(
                r"\(center\s+(-?[\d.]+)\s+(-?[\d.]+)\)\s*\(radius\s+([\d.]+)\)", body
            ):
                cx, cy, r = float(cm.group(1)), float(cm.group(2)), float(cm.group(3))
                pts += [(cx - r, cy - r), (cx + r, cy + r)]
        self.units = sorted(units) or [1]
        self.by_number: Dict[str, List[Dict[str, Any]]] = {}
        self.by_name: Dict[str, List[str]] = {}
        for p in self.pins:
            self.by_number.setdefault(p["number"], []).append(p)
            nums = self.by_name.setdefault(p["name"], [])
            if p["number"] not in nums:
                nums.append(p["number"])

    def unit_pins(self, unit: int, include_common: bool) -> List[Dict[str, Any]]:
        return [p for p in self.pins if p["unit"] == unit or (include_common and p["unit"] == 0)]

    def bbox(self, unit: int) -> Tuple[float, float, float, float]:
        pts = list(self.unit_geom.get(unit, [])) + list(self.unit_geom.get(0, [])) + [(0, 0)]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)


class SymbolResolver:
    def __init__(self, project_dir: Path):
        from commands.dynamic_symbol_loader import DynamicSymbolLoader

        self.loader = DynamicSymbolLoader(project_path=project_dir)
        self.cache: Dict[str, Optional[SymbolInfo]] = {}
        self.errors: Dict[str, str] = {}

    def get(self, lib_id: str) -> Optional[SymbolInfo]:
        if lib_id in self.cache:
            return self.cache[lib_id]
        lib, name = lib_id.split(":", 1)
        info = None
        try:
            block = self.loader.extract_symbol_from_library(lib, name)
            if block:
                info = SymbolInfo(lib_id, block.strip())
            else:
                self.errors[lib_id] = "symbol not found in the symbol libraries"
        except Exception as exc:  # SymbolLibraryError and I/O problems
            self.errors[lib_id] = str(exc)
        self.cache[lib_id] = info
        return info


def resolve_pins(comp: Dict[str, Any], sym: SymbolInfo):
    """({pin number: net or None}, unknown keys, unassigned pin numbers)."""
    out: Dict[str, Optional[str]] = {}
    bad: List[str] = []
    for key, net in comp["nets"].items():
        if key in sym.by_number:
            out[key] = net
        elif key in sym.by_name:
            for num in sym.by_name[key]:
                out[num] = net
        else:
            bad.append(key)
    for key in comp["nc"]:
        nums = sym.by_name.get(key) or ([key] if key in sym.by_number else [])
        if not nums:
            bad.append(key)
        for num in nums:
            out.setdefault(num, None)
    if sym.is_power:
        return out, bad, []
    unassigned = sorted(
        {
            p["number"]
            for p in sym.pins
            if p["number"] not in out and p["type"] != "no_connect" and not p["hidden"]
        },
        key=lambda n: (len(n), n),
    )
    return out, bad, unassigned


# --------------------------------------------------------------------------- text helpers


def _q(value: str) -> str:
    return '"' + escape_sexpr_string(str(value)) + '"'


def _label_text(net: str) -> str:
    return escape_sexpr_string(net.replace("/", "{slash}"))


def _r(v: float) -> str:
    v = round(v, 4)
    return str(int(v)) if v == int(v) else f"{v:g}"


def _snap(v: float) -> float:
    return round(round(v / _GRID) * _GRID, 4)


def _uid(*parts: Any) -> str:
    return str(uuid.uuid5(_NS, "/".join(str(p) for p in parts)))


def _root_uuid(text: str) -> Optional[str]:
    m = re.search(r"^\s*\(uuid\s+\"?([0-9a-fA-F-]{36})\"?\s*\)", text[:3000], re.M)
    return m.group(1) if m else None


def _header(text: str) -> str:
    m = re.match(r"\s*(\(kicad_sch\s+\(version\s+\d+\)[^\n]*?)\s*(?:\n|\(uuid)", text)
    if m:
        head = m.group(1)
        # keep only the (version) (generator) (generator_version) tokens
        return head.rstrip()
    return '(kicad_sch (version 20260101) (generator "eeschema") (generator_version "10.0")'


def _top_level_spans(text: str, head: str) -> List[Tuple[int, int]]:
    """Spans of top-level ``(head ...)`` lists in a sheet."""
    spans = []
    start = text.find("(")
    i = start + 1
    depth_end = match_paren(text, start)
    while i < depth_end:
        j = text.find("(", i)
        if j < 0 or j >= depth_end:
            break
        end = match_paren(text, j)
        if end < 0:
            break
        if re.match(r"\(" + re.escape(head) + r"[\s)]", text[j : j + len(head) + 2]):
            spans.append((j, end + 1))
        i = end + 1
    return spans


def _existing_symbols(text: str) -> Dict[Tuple[str, int], str]:
    """{(reference, unit): symbol uuid} of the symbol instances on a sheet."""
    out: Dict[Tuple[str, int], str] = {}
    for s, e in _top_level_spans(text, "symbol"):
        block = text[s:e]
        ref = re.search(r'\(property\s+"Reference"\s+"((?:[^"\\]|\\.)*)"', block)
        unit = re.search(r"\(unit\s+(\d+)\)", block)
        uid = re.search(r"\(uuid\s+\"?([0-9a-fA-F-]{36})", block)
        if ref:
            out[(ref.group(1), int(unit.group(1)) if unit else 1)] = uid.group(1) if uid else ""
    return out


def _content_max_y(text: str) -> float:
    lib = _top_level_spans(text, "lib_symbols")
    skip = lib[0] if lib else (0, 0)
    ys = [
        float(m.group(1))
        for m in re.finditer(r"\(at\s+-?[\d.]+\s+(-?[\d.]+)", text)
        if not (skip[0] <= m.start() < skip[1])
    ]
    return max(ys) if ys else 0.0


def _insert_before_tail(text: str, addition: str) -> str:
    """Insert top-level items before (sheet_instances / (embedded_fonts or the final paren."""
    if not addition:
        return text
    for head in ("sheet_instances", "symbol_instances", "embedded_fonts"):
        spans = _top_level_spans(text, head)
        if spans:
            pos = spans[0][0]
            line_start = text.rfind("\n", 0, pos) + 1
            return text[:line_start] + addition + "\n" + text[line_start:]
    end = text.rstrip().rfind(")")
    return text[:end].rstrip("\n") + "\n" + addition + "\n" + text[end:]


def _add_lib_symbols(text: str, blocks: List[str]) -> str:
    spans = _top_level_spans(text, "lib_symbols")
    if not spans:
        raise DesignError("the sheet has no (lib_symbols) section")
    s, e = spans[0]
    existing = text[s:e]
    new = [b for b in blocks if not re.search(r'\(symbol\s+"' + re.escape(b[1]) + r'"', existing)]
    if not new:
        return text
    inner = existing[: existing.rfind(")")].rstrip()
    inner += "\n\t\t" + "\n\t\t".join(b[0] for b in new) + "\n\t)"
    return text[:s] + inner + text[e:]


# --------------------------------------------------------------------------- layout


def _place_items(items: List[Dict[str, Any]], x0: float, y0: float, width: float) -> float:
    """Shelf-pack ``items`` (each with w/h/left/up) from (x0, y0); returns the bottom y."""
    x, y, shelf = x0, y0, 0.0
    for it in items:
        if it.get("fixed"):
            continue
        if x + it["w"] > x0 + width and x > x0:
            x, y, shelf = x0, y + shelf + 4, 0.0
        it["cx"], it["cy"] = _snap(x + it["left"]), _snap(y + it["up"])
        x += it["w"] + 3
        shelf = max(shelf, it["h"])
    return y + shelf


def _paper_for(area: float, min_index: int = 0) -> int:
    for i, (_, w, h) in enumerate(_PAPERS):
        if i >= min_index and (w - 30) * (h - 30) * 0.45 >= area:
            return i
    return len(_PAPERS) - 1


# --------------------------------------------------------------------------- command


class DesignFileCommands:
    def apply_design_file(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._apply(params)
        except DesignError as exc:
            return {"success": False, "message": str(exc)}
        except subprocess.TimeoutExpired:
            return {"success": False, "message": "the Python design file did not finish in time"}
        except Exception as exc:
            logger.exception("apply_design_file failed")
            return {"success": False, "message": f"apply_design_file failed: {exc}"}

    # -- target resolution -------------------------------------------------------
    @staticmethod
    def _root_path(params: Dict[str, Any]) -> Path:
        sch = params.get("schematicPath")
        if sch:
            return Path(sch).resolve()
        proj = params.get("projectPath")
        if proj:
            p = Path(proj)
            if p.is_dir():
                pros = sorted(p.glob("*.kicad_pro"))
                if len(pros) != 1:
                    raise DesignError(f"projectPath {proj} must hold exactly one .kicad_pro")
                p = pros[0]
            return p.with_suffix(".kicad_sch").resolve()
        raise DesignError("schematicPath (root schematic) or projectPath is required")

    def _apply(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = params.get("path") or params.get("designPath")
        if not path:
            raise DesignError("path (the design file) is required")
        design_path = Path(path)
        if not design_path.is_file():
            raise DesignError(f"design file not found: {path}")
        root = self._root_path(params)
        dry_run = bool(params.get("dryRun", False))
        mode = str(params.get("mode") or "merge").lower()
        if mode not in ("merge", "replace"):
            raise DesignError("mode must be 'merge' or 'replace'")
        limit = resolve_limit(params)

        data = load_design_file(design_path)
        label_type = str(params.get("labelType") or data.get("labelType") or "global").lower()
        if label_type not in ("global", "local", "auto"):
            raise DesignError("labelType must be global, local or auto")
        pwr_flags = params.get("pwrFlags", data.get("pwrFlags", True))
        sheet_dir = normalize_sheet_dir(
            params.get("sheetDir") if params.get("sheetDir") is not None else data.get("sheetDir")
        )
        sheets = normalize_design(data, root.stem, sheet_dir)
        wanted = params.get("sheets")
        if wanted:
            names = {s["name"] for s in sheets}
            unknown = [w for w in wanted if w not in names]
            if unknown:
                raise DesignError(f"sheets not in the design: {unknown}")

        # References must be unique across the whole design (one instance per sheet).
        seen: Dict[str, str] = {}
        dups = []
        for sh in sheets:
            for c in sh["components"]:
                if c["ref"] in seen and not c["ref"].startswith("#"):
                    dups.append(c["ref"])
                seen[c["ref"]] = sh["name"]
        if dups:
            raise DesignError(f"duplicate references in the design: {sorted(set(dups))[:20]}")

        project_dir = root.parent
        pro = root.with_suffix(".kicad_pro")
        project_name = pro.stem if pro.exists() else root.stem
        resolver = SymbolResolver(project_dir)
        missing_syms = sorted(
            {c["lib"] for sh in sheets for c in sh["components"] if resolver.get(c["lib"]) is None}
        )
        if missing_syms:
            detail = "; ".join(f"{s}: {resolver.errors.get(s, '?')}" for s in missing_syms[:8])
            raise DesignError(
                f"{len(missing_syms)} symbol(s) could not be loaded, nothing was written: {detail}"
            )

        # ---- resolve every component's pins
        problems: List[str] = []
        unassigned_total = 0
        net_types: Dict[str, set] = {}
        net_sheets: Dict[str, set] = {}
        resolved: Dict[str, Dict[str, Optional[str]]] = {}
        for sh in sheets:
            for c in sh["components"]:
                sym = resolver.get(c["lib"])
                assert sym is not None
                pins, bad, unassigned = resolve_pins(c, sym)
                if bad:
                    problems.append(f"{c['ref']}: unknown pin keys {bad}")
                if unassigned:
                    unassigned_total += len(unassigned)
                    problems.append(
                        f"{c['ref']}: {len(unassigned)} unassigned pin(s) {unassigned[:8]}"
                    )
                resolved[c["ref"]] = pins
                for num, net in pins.items():
                    if net:
                        for p in sym.by_number.get(num, []):
                            net_types.setdefault(net, set()).add(p["type"])
                        net_sheets.setdefault(net, set()).add(sh["name"])
                if sym.is_power:
                    net_types.setdefault(c["value"], set()).add(
                        "power_out" if "PWR_FLAG" in c["lib"] else "power_in"
                    )
        if params.get("strict") and problems:
            return {
                "success": False,
                "message": f"strict: {len(problems)} problem(s), nothing written",
                **summarize_items(problems, limit, "problems"),
            }

        flag_nets: List[str] = []
        if pwr_flags:
            flag_nets = sorted(
                n
                for n, t in net_types.items()
                if "power_in" in t and "power_out" not in t and not n.startswith("unconnected")
            )
            flag_sym = resolver.get("power:PWR_FLAG")
            if flag_nets and flag_sym is None:
                problems.append("power:PWR_FLAG not found: no PWR_FLAGs added")
                flag_nets = []

        # ---- per-sheet generation
        root_exists = root.exists()
        root_text, root_nl = (
            read_text_preserve_newline(root) if root_exists else (self._blank_root(), "\n")
        )
        root_uid = _root_uuid(root_text)
        if not root_uid or set(root_uid.replace("-", "")) == {"0"}:
            if root_exists and (
                _top_level_spans(root_text, "sheet") or _top_level_spans(root_text, "symbol")
            ):
                raise DesignError(
                    "the root schematic has no usable (uuid); open and save it in KiCad"
                )
            new_uid = str(uuid.uuid4())
            if root_uid:
                root_text = root_text.replace(root_uid, new_uid, 1)
            else:
                root_text = re.sub(
                    r"(\(kicad_sch[^\n]*\n)", r"\1\t(uuid " + new_uid + ")\n", root_text, count=1
                )
            root_uid = new_uid
        root_sheets = self._root_sheet_map(root_text, project_dir)
        root_names = self._root_sheet_names(root_text)
        root_bases = {
            os.path.normcase(f.replace("\\", "/").rsplit("/", 1)[-1]): (u, f)
            for u, f in root_names.values()
        }

        writes: List[Tuple[Path, str, str]] = []
        moved: List[Dict[str, Any]] = []  # sheets relocated into sheetDir
        moved_from: List[Path] = []
        report_sheets = []
        totals = {"components": 0, "units": 0, "labels": 0, "noConnects": 0, "skipped": 0}
        new_root_sheets: List[Tuple[str, str, str]] = []  # (name, file, uuid)
        flag_counter = [0]
        for index, sh in enumerate(sheets):
            if wanted and sh["name"] not in wanted:
                continue
            is_root = sh["file"] is None
            if is_root:
                target, sheet_uid, inst_path = root, None, f"/{root_uid}"
            else:
                target = (project_dir / sh["file"]).resolve()
                key = os.path.normcase(str(target))
                source = target
                old = root_names.get(sh["name"]) or root_bases.get(
                    os.path.normcase(sh["file"].rsplit("/", 1)[-1])
                )
                if key in root_sheets:
                    sheet_uid = root_sheets[key]
                elif (
                    sheet_dir
                    and old
                    and not target.exists()
                    and (project_dir / old[1]).resolve().is_file()
                ):
                    # The sheet exists under another file name (a run without sheetDir):
                    # move it into sheetDir, same sheet UUID, so paths and links survive.
                    sheet_uid = old[0]
                    source = (project_dir / old[1]).resolve()
                    moved.append({"sheet": sh["name"], "from": old[1], "to": sh["file"]})
                    moved_from.append(source)
                    root_text = self._set_sheet_file(root_text, old[0], sh["file"])
                else:
                    sheet_uid = _uid(root_uid, "sheet", sh["name"])
                    new_root_sheets.append((sh["name"], sh["file"], sheet_uid))
                inst_path = f"/{root_uid}/{sheet_uid}"
            comps = list(sh["components"])
            if flag_nets and index == 0:
                comps += [
                    {
                        "ref": f"#FLG{k + 1:02d}",
                        "lib": "power:PWR_FLAG",
                        "value": "PWR_FLAG",
                        "fp": "",
                        "nets": {"1": n},
                        "nc": [],
                        "dnp": False,
                        "fields": {},
                        "inBom": False,
                        "onBoard": False,
                        "position": None,
                        "_flag": True,
                    }
                    for k, n in enumerate(flag_nets)
                ]
                for c in comps:
                    if c.get("_flag"):
                        resolved[c["ref"]] = {"1": c["nets"]["1"]}
            if is_root:
                existing_text = root_text
            elif source.exists():
                existing_text = read_text_preserve_newline(source)[0]
            else:
                existing_text = None
            text, stats = self._sheet_text(
                sh,
                comps,
                resolver,
                resolved,
                existing_text,
                mode,
                inst_path,
                project_name,
                root_uid,
                label_type,
                net_sheets,
                flag_counter,
                root_text,
            )
            for k in totals:
                totals[k] += stats.get(k, 0)
            report_sheets.append(
                {
                    "sheet": sh["name"],
                    "file": target.name if is_root else sh["file"],
                    "action": stats["action"],
                    "components": stats["components"],
                    "labels": stats["labels"],
                }
            )
            if is_root:
                root_text = text
            else:
                writes.append((target, text, "\n"))

        if new_root_sheets:
            root_text = self._add_root_sheets(root_text, new_root_sheets, project_name, root_uid)
        if (
            not root_exists
            or new_root_sheets
            or moved
            or any(s["file"] is None for s in sheets if not wanted or s["name"] in wanted)
        ):
            writes.append((root, root_text, root_nl))

        result: Dict[str, Any] = {
            "success": True,
            "dryRun": dry_run,
            "rootSchematic": str(root),
            "sheetsApplied": len(report_sheets),
            "sheetsAddedToRoot": len(new_root_sheets),
            "componentsPlaced": totals["components"],
            "unitsPlaced": totals["units"],
            "labelsPlaced": totals["labels"],
            "noConnectFlags": totals["noConnects"],
            "skippedExisting": totals["skipped"],
            "pwrFlagsAdded": len(flag_nets),
            "unassignedPins": unassigned_total,
            "sheets": report_sheets,
            **({"sheetDir": sheet_dir} if sheet_dir else {}),
            **({"movedSheets": moved} if moved else {}),
            **summarize_items(problems, limit, "problems"),
        }
        if dry_run:
            result["message"] = (
                f"Preview: would place {totals['components']} component(s) and "
                f"{totals['labels']} label(s) on {len(report_sheets)} sheet(s); nothing written"
            )
            return result

        backups = self._backup([w[0] for w in writes if w[0].exists()] + moved_from, project_dir)
        for target, text, nl in writes:
            target.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(target, text, nl)
        written = {os.path.normcase(str(w[0])) for w in writes}
        for old_file in moved_from:
            if os.path.normcase(str(old_file)) not in written:
                old_file.unlink()  # moved into sheetDir; the backup keeps a copy
        if backups:
            result["backupDir"] = backups

        message = (
            f"Applied {design_path.name}: {totals['components']} component(s), "
            f"{totals['labels']} label(s), {totals['noConnects']} no-connect flag(s) on "
            f"{len(report_sheets)} sheet(s)"
        )
        if params.get("assert", True):
            check = self._assert(root, sheets, resolved, wanted, params, limit)
            result["connectivity"] = check
            message += "; " + check.get("summary", "connectivity check not run")
            if check.get("passed") is False:
                result["success"] = True  # the write happened; the check reports the mismatch
        result["message"] = message
        return result

    # -- sheet generation ----------------------------------------------------------
    def _sheet_text(
        self,
        sh,
        comps,
        resolver,
        resolved,
        existing_text,
        mode,
        inst_path,
        project_name,
        root_uid,
        label_type,
        net_sheets,
        flag_counter,
        root_text,
    ) -> Tuple[str, Dict[str, Any]]:
        existing = _existing_symbols(existing_text) if existing_text else {}
        existing_refs = {r for r, _ in existing}
        stats: Dict[str, Any] = {
            "components": 0,
            "units": 0,
            "labels": 0,
            "noConnects": 0,
            "skipped": 0,
        }
        replace = mode == "replace" and existing_text is not None and sh["file"] is not None
        if existing_text is None:
            stats["action"] = "created"
        elif replace:
            stats["action"] = "replaced"
        else:
            stats["action"] = "merged"

        items: List[Dict[str, Any]] = []
        for c in comps:
            if not replace and c["ref"] in existing_refs:
                stats["skipped"] += 1
                continue
            sym = resolver.get(c["lib"])
            pins = resolved.get(c["ref"], {})
            first = True
            for unit in sym.units:
                # Common (unit 0) pins exist on every unit; KiCad's netlist may take any
                # of them, so each unit gets the label.
                upins = sym.unit_pins(unit, include_common=True)
                bx0, by0, bx1, by1 = sym.bbox(unit)
                lw = max([len(pins.get(p["number"]) or "") * 1.0 + 3.5 for p in upins] + [4])
                left, right = -bx0 + lw + 2, bx1 + lw + 2
                up, down = by1 + 5, -by0 + 5
                it = {
                    "comp": c,
                    "sym": sym,
                    "unit": unit,
                    "pins": upins,
                    "w": left + right,
                    "h": up + down,
                    "left": left,
                    "up": up,
                    "bbox": (bx0, by0, bx1, by1),
                }
                pos = c.get("position")
                if pos and first:
                    it["fixed"] = True
                    it["cx"], it["cy"] = _snap(float(pos.get("x", 0))), _snap(
                        float(pos.get("y", 0))
                    )
                items.append(it)
                first = False
        # Largest parts first, as a shelf packer likes.
        items.sort(key=lambda it: (-len(it["pins"]), -it["h"]))
        area = sum(it["w"] * (it["h"] + 4) for it in items)
        if replace or existing_text is None:
            y0 = 25.0
            paper_i = _paper_for(area)
        else:
            y0 = max(25.0, _content_max_y(existing_text) + 15)
            cur = re.search(r'\(paper\s+"(\w+)"', existing_text)
            cur_i = next((i for i, p in enumerate(_PAPERS) if cur and p[0] == cur.group(1)), 0)
            paper_i = cur_i
        while True:
            pw, ph = _PAPERS[paper_i][1], _PAPERS[paper_i][2]
            bottom = _place_items(items, 15.0, y0, pw - 30)
            if bottom <= ph - 15 or paper_i == len(_PAPERS) - 1:
                break
            paper_i += 1

        body: List[str] = []
        lib_blocks: Dict[str, Tuple[str, str]] = {}
        placed_refs = set()
        for it in items:
            c, sym, unit = it["comp"], it["sym"], it["unit"]
            cx, cy = it["cx"], it["cy"]
            ref = c["ref"]
            lib_blocks[c["lib"]] = (sym.block, c["lib"])
            bx0, by0, bx1, by1 = it["bbox"]
            uid = existing.get((ref, unit)) or _uid(root_uid, inst_path, ref, unit)
            fp = c["fp"] if c["fp"] is not None else sym.default_fp
            hide_rv = " (hide yes)" if sym.is_power else ""
            props = [
                f'\t\t(property "Reference" {_q(ref)} (at {_r(cx + bx0)} {_r(cy - by1 - 1.5)} 0)'
                f" (effects (font (size 1.27 1.27)) (justify left){hide_rv}))",
                f'\t\t(property "Value" {_q(c["value"])} (at {_r(cx + bx0)} {_r(cy - by0 + 2.5)} 0)'
                f" (effects (font (size 1.27 1.27)) (justify left){hide_rv}))",
                f'\t\t(property "Footprint" {_q(fp)} (at {_r(cx)} {_r(cy)} 0)'
                " (effects (font (size 1.27 1.27)) (hide yes)))",
                f'\t\t(property "Datasheet" "~" (at {_r(cx)} {_r(cy)} 0)'
                " (effects (font (size 1.27 1.27)) (hide yes)))",
            ]
            for name, value in c["fields"].items():
                if name in ("Reference", "Value", "Footprint", "Datasheet"):
                    continue
                props.append(
                    f"\t\t(property {_q(name)} {_q(value)} (at {_r(cx)} {_r(cy)} 0)"
                    " (effects (font (size 1.27 1.27)) (hide yes)))"
                )
            in_bom = c.get("inBom")
            in_bom = (not sym.is_power) if in_bom is None else bool(in_bom)
            on_board = c.get("onBoard")
            on_board = (not sym.is_power) if on_board is None else bool(on_board)
            yn = lambda b: "yes" if b else "no"  # noqa: E731
            pin_lines = "\n".join(
                f'\t\t(pin {_q(p["number"])} (uuid {_uid(uid, "pin", p["number"])}))'
                for p in it["pins"]
            )
            body.append(
                f'\t(symbol (lib_id {_q(c["lib"])}) (at {_r(cx)} {_r(cy)} 0) (unit {unit})\n'
                f"\t\t(exclude_from_sim no) (in_bom {yn(in_bom)}) (on_board {yn(on_board)})"
                f' (dnp {yn(c["dnp"])})\n'
                f"\t\t(uuid {uid})\n" + "\n".join(props) + "\n" + pin_lines + "\n"
                f"\t\t(instances (project {_q(project_name)} (path {_q(inst_path)}"
                f" (reference {_q(ref)}) (unit {unit}))))\n\t)"
            )
            stats["units"] += 1
            if ref not in placed_refs:
                placed_refs.add(ref)
                stats["components"] += 1
            pins = resolved.get(ref, {})
            for p in it["pins"]:
                num = p["number"]
                if num not in pins:
                    continue
                X, Y = _r(cx + p["x"]), _r(cy - p["y"])
                net = pins[num]
                if net is None:
                    if not sym.is_power:
                        body.append(f"\t(no_connect (at {X} {Y}) (uuid {_uid(uid, 'nc', num)}))")
                        stats["noConnects"] += 1
                    continue
                if sym.is_power and net == c["value"]:
                    continue  # a power symbol is already on the net its value names
                la = (p["angle"] + 180) % 360
                just = "left" if la in (0, 90) else "right"
                kind = label_type
                if kind == "auto":
                    kind = "global" if len(net_sheets.get(net, ())) > 1 else "local"
                if kind == "global":
                    body.append(
                        f'\t(global_label "{_label_text(net)}"'
                        f" (shape passive) (at {X} {Y} {la}) (fields_autoplaced yes)"
                        f" (effects (font (size 1.27 1.27)) (justify {just}))"
                        f" (uuid {_uid(uid, 'gl', num)})"
                        f' (property "Intersheetrefs" "${{INTERSHEET_REFS}}" (at {X} {Y} 0)'
                        " (effects (font (size 1.27 1.27)) (hide yes))))"
                    )
                else:
                    body.append(
                        f'\t(label "{_label_text(net)}" (at {X} {Y} {la}) (fields_autoplaced yes)'
                        f" (effects (font (size 1.27 1.27)) (justify {just} bottom))"
                        f" (uuid {_uid(uid, 'lb', num)}))"
                    )
                stats["labels"] += 1

        paper = _PAPERS[paper_i][0]
        libs = [lib_blocks[k] for k in sorted(lib_blocks)]
        if existing_text is None or replace:
            head = _header(existing_text or root_text)
            file_uid = None
            if existing_text:
                file_uid = _root_uuid(existing_text)
            file_uid = file_uid or _uid(root_uid, "file", sh["name"])
            title = sh.get("title") or sh["name"]
            text = (
                f"{head}\n\t(uuid {file_uid})\n\t(paper {_q(paper)})\n"
                f"\t(title_block (title {_q(title)})"
                ' (comment 1 "Generated by apply_design_file: edit the design file, not this sheet"))\n'
                "\t(lib_symbols\n\t\t"
                + "\n\t\t".join(b[0] for b in libs)
                + "\n\t)\n"
                + "\n".join(body)
                + "\n)\n"
            )
        else:
            text = _add_lib_symbols(existing_text, libs) if libs else existing_text
            text = _insert_before_tail(text, "\n".join(body))
            if paper != (re.search(r'\(paper\s+"(\w+)"', text) or [None, None])[1]:
                text = re.sub(r'\(paper\s+"\w+"\)', f'(paper "{paper}")', text, count=1)
        return text, stats

    # -- root handling -------------------------------------------------------------
    @staticmethod
    def _blank_root() -> str:
        return (
            '(kicad_sch (version 20260101) (generator "eeschema") (generator_version "10.0")\n'
            f"\t(uuid {uuid.uuid4()})\n"
            '\t(paper "A4")\n'
            "\t(lib_symbols)\n"
            '\t(sheet_instances (path "/" (page "1")))\n'
            ")\n"
        )

    @staticmethod
    def _root_sheet_map(root_text: str, project_dir: Path) -> Dict[str, str]:
        """{normcased absolute sheet file: sheet uuid} of the root's sheets."""
        out = {}
        for s, e in _top_level_spans(root_text, "sheet"):
            block = root_text[s:e]
            f = re.search(r'\(property\s+"Sheet ?[Ff]ile"\s+"((?:[^"\\]|\\.)*)"', block)
            u = re.search(r"\(uuid\s+\"?([0-9a-fA-F-]{36})", block)
            if f and u:
                out[os.path.normcase(str((project_dir / f.group(1)).resolve()))] = u.group(1)
        return out

    @staticmethod
    def _root_sheet_names(root_text: str) -> Dict[str, Tuple[str, str]]:
        """{sheet name: (sheet uuid, Sheetfile as written)} of the root's sheets."""
        out = {}
        for s, e in _top_level_spans(root_text, "sheet"):
            block = root_text[s:e]
            n = re.search(r'\(property\s+"Sheet ?[Nn]ame"\s+"((?:[^"\\]|\\.)*)"', block)
            f = re.search(r'\(property\s+"Sheet ?[Ff]ile"\s+"((?:[^"\\]|\\.)*)"', block)
            u = re.search(r"\(uuid\s+\"?([0-9a-fA-F-]{36})", block)
            if n and f and u:
                out[n.group(1)] = (u.group(1), f.group(1))
        return out

    @staticmethod
    def _set_sheet_file(root_text: str, sheet_uuid: str, new_file: str) -> str:
        """Point the root sheet ``sheet_uuid`` at ``new_file`` (its Sheetfile property)."""
        for s, e in _top_level_spans(root_text, "sheet"):
            block = root_text[s:e]
            if not re.search(r"\(uuid\s+\"?" + re.escape(sheet_uuid), block):
                continue
            new_block = re.sub(
                r'(\(property\s+"Sheet ?[Ff]ile"\s+)"(?:[^"\\]|\\.)*"',
                lambda m: m.group(1) + _q(new_file),
                block,
                count=1,
            )
            return root_text[:s] + new_block + root_text[e:]
        return root_text

    @staticmethod
    def _add_root_sheets(root_text, new_sheets, project_name, root_uid) -> str:
        existing = _top_level_spans(root_text, "sheet")
        pages = [int(p) for p in re.findall(r'\(page\s+"(\d+)"\)', root_text)] or [1]
        page = max(pages) + 1
        start = len(existing)
        blocks = []
        for k, (name, file, suid) in enumerate(new_sheets):
            n = start + k
            x0, y0 = 20 + (n % 4) * 60, 30 + (n // 4) * 45
            blocks.append(
                f"\t(sheet (at {x0} {y0}) (size 50 30) (fields_autoplaced yes)\n"
                "\t\t(stroke (width 0.1524) (type solid)) (fill (color 0 0 0 0.0000))\n"
                f"\t\t(uuid {suid})\n"
                f'\t\t(property "Sheetname" {_q(name)} (at {x0} {_r(y0 - 0.7)} 0)'
                " (effects (font (size 1.27 1.27)) (justify left bottom)))\n"
                f'\t\t(property "Sheetfile" {_q(file)} (at {x0} {_r(y0 + 30.6)} 0)'
                " (effects (font (size 1.27 1.27)) (justify left top)))\n"
                f'\t\t(instances (project {_q(project_name)} (path "/{root_uid}"'
                f' (page "{page + k}"))))\n\t)'
            )
        text = _insert_before_tail(root_text, "\n".join(blocks))
        need_rows = (start + len(new_sheets) + 3) // 4
        if need_rows > 4 and re.search(r'\(paper\s+"A4"\)', text):
            text = re.sub(r'\(paper\s+"A4"\)', '(paper "A3")', text, count=1)
        return text

    @staticmethod
    def _backup(paths: List[Path], project_dir: Path) -> Optional[str]:
        if not paths:
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        dest = project_dir / ".mcp-backups" / f"apply_design_file-{stamp}"
        dest.mkdir(parents=True, exist_ok=True)
        for p in paths:
            try:
                rel = p.resolve().relative_to(project_dir.resolve())
            except ValueError:
                rel = Path(p.name)
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest / rel)
        return str(dest)

    # -- verification --------------------------------------------------------------
    @staticmethod
    def _assert(root, sheets, resolved, wanted, params, limit) -> Dict[str, Any]:
        from commands.schematic_connectivity import assert_connectivity

        expectations: Dict[str, Dict[str, Any]] = {}
        for sh in sheets:
            if wanted and sh["name"] not in wanted:
                continue
            for c in sh["components"]:
                if c["ref"].startswith("#"):
                    continue
                pins = resolved.get(c["ref"], {})
                if pins:
                    expectations[c["ref"]] = {k: (v if v else "NC") for k, v in pins.items()}
        if not expectations:
            return {"passed": None, "summary": "no pins to check"}
        args: Dict[str, Any] = {"schematicPath": str(root), "expectations": expectations}
        if params.get("saveExpectationsAs"):
            args["saveAs"] = params["saveExpectationsAs"]
        if params.get("timeout"):
            args["timeout"] = params["timeout"]
        r = assert_connectivity(args)
        if not r.get("success"):
            return {"passed": None, "summary": f"connectivity check failed: {r.get('message')}"}
        out: Dict[str, Any] = {
            "passed": r.get("passed"),
            "checkedPins": r.get("checkedPins"),
            "summary": ("PASS " if r.get("passed") else "FAIL ") + str(r.get("message")),
        }
        for key in ("mismatches", "missing", "singlePinNets", "unexpectedNoConnects"):
            items = r.get(key) or []
            if items:
                out.update(summarize_items(items, limit if limit is not None else None, key))
        if r.get("savedTo"):
            out["savedTo"] = r["savedTo"]
        return out
