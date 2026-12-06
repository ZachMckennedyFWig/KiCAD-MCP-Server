"""Cost-aware JLCPCB sourcing: BOM fee/stock report and parametric alternatives (S5).

Two tools live here:

* ``jlc_bom_report`` -- per BOM line (grouped by LCSC number): basic /
  preferred / extended, stock against quantity x boards, the extended-part
  loading fee, unit price at the order quantity, and suggested basic or
  preferred parts in the same package and parametric class. Totals give the
  loading-fee estimate the user otherwise works out by hand.
* ``jlc_find_alternative`` -- parametric search (value, tolerance, voltage,
  package, stock, basic-only) instead of free-text ``LIKE``.

Both read whichever catalog is present, always through a read-only SQLite
connection that is closed before returning (MCP_ISSUES #1: an open handle is
what blocked the database swap on Windows):

* the server's own ``jlcpcb_parts.db`` (``components`` table, ``library_type``
  Basic/Extended/Preferred, ``price_json``; no attribute column, so attributes
  are parsed from the description);
* the downloader's source cache ``jlcparts_cache/cdfer.sqlite3`` -- either the
  yaqwsx ``source-db-v2`` layout (``jlc_components`` with ``library_type``
  base/expand, ``preferred``, ``attributes`` JSON) or CDFER's own
  ``v_components``/``components`` layout (``basic``/``preferred`` flags).

When both exist the one with attributes and the preferred flag (the cache) is
used unless ``dbPath`` names a file.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("kicad_interface")

#: JLCPCB's per-unique-part loading fee for extended parts (economic assembly).
DEFAULT_EXTENDED_FEE = 3.0
DEFAULT_ALTERNATIVES = 3
_FEE_FREE = ("basic", "preferred")


# --------------------------------------------------------------------------- #
# Value parsing
# --------------------------------------------------------------------------- #

_SI = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}
_NUM_UNIT = re.compile(r"^\s*[±+]?\s*(\d+(?:\.\d+)?|\.\d+)\s*([pnuµμmkKMG]?)")
# "4k7", "2R2", "0R1", "4n7", "1M5": the multiplier letter stands for the point.
_INFIX = re.compile(r"^\s*(\d+)([pnuµμmkKMGR])(\d+)\s*([A-Za-zΩ]*)\s*$")


def parse_value(text: Any) -> Optional[float]:
    """Numeric value of ``10kΩ``, ``100nF``, ``4.7uH``, ``4k7``, ``±1%``, ``1/10W``.

    Ranges and conditions keep their first number (``600Ω@100MHz`` -> 600).
    Returns None when nothing numeric leads the string.
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip().replace(",", "")
    if not s:
        return None
    m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*([pnuµμmkKMG]?)", s)
    if m and float(m.group(2)):
        return float(m.group(1)) / float(m.group(2)) * _SI[m.group(3)]
    m = _INFIX.match(s)
    if m:
        mult = 1.0 if m.group(2) == "R" else _SI[m.group(2)]
        return float(f"{m.group(1)}.{m.group(3)}") * mult
    m = _NUM_UNIT.match(s)
    if not m:
        return None
    unit_char = m.group(2)
    rest = s[m.end() :]
    # "100mW" is milli; "1M" is mega; but a bare "m" before "m"(eter)/"in" is
    # still milli, which is right for every attribute this module compares.
    value = float(m.group(1)) * _SI.get(unit_char, 1.0)
    if unit_char == "" and rest[:1] in ("R", "r") and not rest[1:2].isalpha():
        return float(m.group(1))
    return value


def _close(a: Optional[float], b: Optional[float], rel: float = 1e-3) -> bool:
    if a is None or b is None:
        return False
    if a == b:
        return True
    return abs(a - b) <= rel * max(abs(a), abs(b))


# --------------------------------------------------------------------------- #
# Parametric classes
# --------------------------------------------------------------------------- #
#
# key: must be equal (the part's "value"); ge: candidate >= reference;
# le: candidate <= reference; same: string-equal (case-insensitive).

PARAM_CLASSES: List[Dict[str, Any]] = [
    {
        "name": "resistor",
        "match": r"chip resistor|resistor networks|resistors? array",
        "key": ["Resistance"],
        "ge": ["Power(Watts)"],
        "le": ["Tolerance"],
        "voltage": "Voltage-Supply(Max)",
    },
    {
        "name": "mlcc",
        "match": r"multilayer ceramic",
        "key": ["Capacitance"],
        "ge": ["Voltage Rating"],
        "le": ["Tolerance"],
        "dielectric": "Temperature Coefficient",
        "voltage": "Voltage Rating",
    },
    {
        "name": "capacitor",
        "match": r"capacitor",
        "key": ["Capacitance"],
        "ge": ["Voltage Rating"],
        "le": ["Tolerance"],
        "voltage": "Voltage Rating",
    },
    {
        "name": "ferrite",
        "match": r"ferrite",
        "key": ["Impedance @ Frequency"],
        "ge": ["Current Rating"],
        "le": ["DC Resistance(DCR)"],
    },
    {
        "name": "inductor",
        "match": r"inductor",
        "key": ["Inductance"],
        "ge": ["Current Rating", "Current - Saturation(Isat)"],
        "le": ["DC Resistance(DCR)"],
    },
    {"name": "led", "match": r"\bled\b", "same": ["Illumination Color"]},
    {
        # Wishlist #22: a memory swap keeps the interface; a bigger size is a drop-in.
        "name": "memory",
        "match": r"nor flash|nand flash|eeprom|sram|dram|fram|\bmemory\b",
        "same": ["Interface"],
        "ge": ["Memory Size"],
    },
    {
        "name": "crystal",
        "match": r"crystal",
        "key": ["Frequency"],
        "same": ["Load Capacitance"],
        "le": ["Frequency Stability"],
    },
    {
        "name": "diode",
        "match": r"schottky|diodes - general|fast recovery|switching diode|rectifier",
        "ge": ["Voltage - DC Reverse(Vr)", "Current - Rectified"],
        "voltage": "Voltage - DC Reverse(Vr)",
    },
    {
        "name": "tvs",
        "match": r"tvs|esd",
        "key": ["Reverse Stand-Off Voltage (Vrwm)"],
        "same": ["Polarity"],
        "le": ["Clamping Voltage"],
        "voltage": "Reverse Stand-Off Voltage (Vrwm)",
    },
]

# MLCC dielectrics: a candidate may use the same or a better class.
_DIELECTRIC_RANK = {"C0G": 3, "NP0": 3, "X8R": 2, "X7R": 2, "X7S": 2, "X6S": 1, "X5R": 1}

# Description fallbacks for a catalog without an attributes column.
_DESC_ATTRS = [
    ("Resistance", re.compile(r"(\d+(?:\.\d+)?\s*[mkKM]?)\s*Ω")),
    ("Capacitance", re.compile(r"(\d+(?:\.\d+)?\s*[pnuµμ]F)\b")),
    ("Inductance", re.compile(r"(\d+(?:\.\d+)?\s*[pnuµμm]H)\b")),
    ("Voltage Rating", re.compile(r"(\d+(?:\.\d+)?\s*[k]?V)\b")),
    ("Tolerance", re.compile(r"(±\s*\d+(?:\.\d+)?\s*%)")),
    ("Power(Watts)", re.compile(r"(\d+(?:\.\d+)?\s*m?W)\b")),
    ("Temperature Coefficient", re.compile(r"\b(C0G|NP0|X[5-8][RSTP])\b")),
]


def param_class(subcategory: str) -> Optional[Dict[str, Any]]:
    sub = (subcategory or "").lower()
    for cls in PARAM_CLASSES:
        if re.search(cls["match"], sub, re.I):
            return cls
    return None


def attrs_from_description(description: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, rx in _DESC_ATTRS:
        m = rx.search(description or "")
        if m:
            out[name] = m.group(1).replace(" ", "")
    return out


def _dielectric_ok(ref: str, cand: str) -> bool:
    r = _DIELECTRIC_RANK.get((ref or "").upper())
    c = _DIELECTRIC_RANK.get((cand or "").upper())
    if r is None or c is None:
        return (ref or "").upper() == (cand or "").upper()
    return c >= r


def compare_parametric(
    ref: Dict[str, Any], cand: Dict[str, Any], cls: Optional[Dict[str, Any]]
) -> Tuple[bool, List[str]]:
    """(compatible, notes) of *cand* as a drop-in for *ref* within *cls*."""
    if cls is None:
        return True, ["no parametric class for this subcategory: check the datasheet"]
    ra, ca = ref.get("attributes") or {}, cand.get("attributes") or {}
    notes: List[str] = []
    for name in cls.get("key", []):
        rv, cv = parse_value(ra.get(name)), parse_value(ca.get(name))
        if rv is None:
            notes.append(f"reference has no {name}")
            continue
        if not _close(rv, cv):
            return False, [f"{name} {ca.get(name)} != {ra.get(name)}"]
    for name in cls.get("ge", []):
        rv, cv = parse_value(ra.get(name)), parse_value(ca.get(name))
        if rv is None:
            continue
        if cv is None or cv < rv * (1 - 1e-6):
            return False, [f"{name} {ca.get(name)} < {ra.get(name)}"]
    for name in cls.get("le", []):
        rv, cv = parse_value(ra.get(name)), parse_value(ca.get(name))
        if rv is None:
            continue
        if cv is None or cv > rv * (1 + 1e-6):
            return False, [f"{name} {ca.get(name)} > {ra.get(name)}"]
    for name in cls.get("same", []):
        rv, cv = ra.get(name), ca.get(name)
        if rv and (cv or "").strip().lower() != rv.strip().lower():
            return False, [f"{name} {cv} != {rv}"]
    diel = cls.get("dielectric")
    if diel and ra.get(diel) and not _dielectric_ok(ra.get(diel), ca.get(diel)):
        return False, [f"{diel} {ca.get(diel)} worse than {ra.get(diel)}"]
    return True, notes


# --------------------------------------------------------------------------- #
# Catalog access
# --------------------------------------------------------------------------- #


#: A catalog's stock figures older than this are not a stock verdict (MCP_ISSUES #136).
STOCK_STALE_DAYS = 3


def date_info(stamp: float, source: Optional[str]) -> Dict[str, Any]:
    """``{dataDate, ageDays, dateSource?}`` of a POSIX time (local date)."""
    import time as _time

    out: Dict[str, Any] = {
        "dataDate": _time.strftime("%Y-%m-%d", _time.localtime(stamp)),
        "ageDays": max(0, int((_time.time() - stamp) // 86400)),
    }
    if source:
        out["dateSource"] = source
    return out


def _data_dir() -> Path:
    from utils.platform_helper import PlatformHelper

    return PlatformHelper.get_data_dir()


def candidate_db_paths() -> List[Path]:
    """Catalog files to try, richest first."""
    data = _data_dir()
    env = os.environ.get("KICAD_MCP_JLC_DB")
    out = [Path(env)] if env else []
    out += [data / "jlcparts_cache" / "cdfer.sqlite3", data / "jlcpcb_parts.db"]
    return out


class PartsDB:
    """Read-only, schema-agnostic view of a JLC parts catalog."""

    def __init__(self, path: Path):
        self.path = Path(path)
        uri = "file:" + self.path.resolve().as_posix() + "?mode=ro"
        self.conn = sqlite3.connect(uri, uri=True)
        self.conn.row_factory = sqlite3.Row
        try:
            self._detect()
        except Exception:
            self.close()
            raise

    # -- lifecycle --------------------------------------------------------- #

    @classmethod
    def open(cls, db_path: Optional[str] = None) -> "PartsDB":
        """Open ``db_path`` or the best catalog present; raises FileNotFoundError."""
        if db_path:
            p = Path(db_path).expanduser()
            if not p.is_file():
                raise FileNotFoundError(f"JLC parts database not found: {p}")
            return cls(p)
        errors = []
        for p in candidate_db_paths():
            if not p.is_file() or p.stat().st_size == 0:
                continue
            try:
                db = cls(p)
            except Exception as exc:
                errors.append(f"{p}: {exc}")
                continue
            if db.count_hint() > 0:
                return db
            db.close()
            errors.append(f"{p}: empty")
        raise FileNotFoundError(
            "No usable JLCPCB parts database. Run download_jlcpcb_database first"
            + (f" ({'; '.join(errors)})" if errors else f" (looked in {_data_dir()})")
        )

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # pragma: no cover
                pass

    def __enter__(self) -> "PartsDB":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- schema ------------------------------------------------------------ #

    def _columns(self, relation: str) -> List[str]:
        return [r[1] for r in self.conn.execute(f"PRAGMA table_info([{relation}])")]

    def _detect(self) -> None:
        names = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )
        }
        if "jlc_components" in names:
            rel, kind = "jlc_components", "source-db-v2"
        elif "v_components" in names:
            rel, kind = "v_components", "cdfer"
        elif "components" in names:
            rel = "components"
            kind = "mcp" if "price_json" in self._columns("components") else "cdfer"
        else:
            raise ValueError("no components table (not a JLC parts database)")
        cols = set(self._columns(rel))
        self.relation, self.kind, self.cols = rel, kind, cols

        def pick(*names: str) -> Optional[str]:
            return next((n for n in names if n in cols), None)

        self.c_mfr = pick("mfr", "mfr_part") or "''"
        self.c_price = pick("price", "price_json") or "NULL"
        self.c_attrs = pick("attributes", "extra") or "NULL"
        self.c_assembly = pick("assembly_process") or "NULL"
        self.c_manufacturer = pick("manufacturer") or "''"
        self.c_datasheet = pick("datasheet") or "''"
        if kind == "source-db-v2":
            self.basic_sql = "library_type = 'base'"
            self.pref_sql = "preferred = 1"
        elif kind == "mcp":
            self.basic_sql = "library_type = 'Basic'"
            self.pref_sql = "library_type = 'Preferred'"
        else:
            self.basic_sql = "basic = 1" if "basic" in cols else "0"
            self.pref_sql = "preferred = 1" if "preferred" in cols else "0"
        self.present_sql = "present = 1" if "present" in cols else "1 = 1"
        row = self.conn.execute(f"SELECT typeof(lcsc) FROM [{rel}] LIMIT 1").fetchone()
        self.lcsc_int = bool(row and row[0] == "integer")

    def count_hint(self) -> int:
        row = self.conn.execute(f"SELECT 1 FROM [{self.relation}] LIMIT 1").fetchone()
        return 1 if row else 0

    def describe(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "path": str(self.path),
            "kind": self.kind,
            "hasAttributes": self.c_attrs != "NULL",
        }
        date = self.data_date()
        if date:
            out.update(date)
        return out

    def data_date(self) -> Dict[str, Any]:
        """When the catalog's stock figures were fetched (MCP_ISSUES #136).

        ``{"dataDate": "YYYY-MM-DD", "ageDays": n, "dateSource": ...}``, or {} when the
        catalog carries no date. The jlcparts cache stores a fetch time per part
        (``fetched_at``, the newest is the catalog's date); the server's own
        ``jlcpcb_parts.db`` only its conversion time (``last_updated``), which is no
        younger than the data it holds; otherwise the file's modification time.
        """
        cached: Optional[Dict[str, Any]] = getattr(self, "_date", None)
        if cached is not None:
            return cached
        stamp, source = None, None
        for col, src in (("fetched_at", "fetched_at"), ("last_updated", "last_updated")):
            if col in self.cols:
                try:
                    row = self.conn.execute(f"SELECT MAX({col}) FROM [{self.relation}]").fetchone()
                except sqlite3.Error:
                    row = None
                if row and row[0]:
                    stamp, source = float(row[0]), src
                    break
        if stamp is None:
            try:
                stamp, source = self.path.stat().st_mtime, "file modified"
            except OSError:
                stamp = None
        self._date = date_info(stamp, source) if stamp else {}
        return self._date

    def part_date(self, lcsc: str) -> Optional[str]:
        """The fetch date of one part's row (jlcparts cache), else None."""
        if "fetched_at" not in self.cols:
            return None
        try:
            row = self.conn.execute(
                f"SELECT fetched_at FROM [{self.relation}] WHERE lcsc = ?", (self._key(lcsc),)
            ).fetchone()
        except sqlite3.Error:
            return None
        return date_info(float(row[0]), "")["dataDate"] if row and row[0] else None

    def search(
        self,
        text: Optional[str] = None,
        category: Optional[str] = None,
        package: Optional[str] = None,
        library: Optional[str] = None,
        manufacturer: Optional[str] = None,
        in_stock: bool = True,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Free-text search (the ``search_jlcpcb_parts`` fallback, MCP_ISSUES #130).

        An LCSC number (``C114409`` / ``114409``) is looked up directly: the jlcparts cache
        keys parts by an integer, so a text match on ``C114409`` finds nothing. Other
        words must all appear in the MPN, description, package or manufacturer
        (``LIKE``; the cache's FTS index is used when it is populated). ``library``:
        ``Basic`` / ``Extended`` / ``Preferred`` (case-insensitive) or None.
        """
        limit = max(1, min(int(limit or 20), 500))
        words = [w for w in (text or "").split() if w]
        if len(words) == 1 and re.fullmatch(r"[Cc]?\d+", words[0]):
            part = self.get(words[0])
            return [part] if part and (part["stock"] > 0 or not in_stock) else []
        where = [f"({self.present_sql})"]
        args: List[Any] = []
        ids = self._fts_ids(words, limit * 20) if words else None
        if ids is not None:
            if not ids:
                return []
            where.append(f"(rowid IN ({','.join('?' * len(ids))}))")
            args += ids
        else:
            for w in words:
                where.append(
                    f"({self.c_mfr} LIKE ? OR description LIKE ? OR package LIKE ? "
                    f"OR {self.c_manufacturer} LIKE ?)"
                )
                args += [f"%{w}%"] * 4
        if category:
            where.append("(category LIKE ? OR subcategory LIKE ?)")
            args += [f"%{category}%"] * 2
        if package:
            where.append("(package LIKE ?)")
            args.append(f"%{package}%")
        if manufacturer:
            where.append(f"({self.c_manufacturer} LIKE ?)")
            args.append(f"%{manufacturer}%")
        lib = (library or "").strip().lower()
        if lib == "basic":
            where.append(f"({self.basic_sql})")
        elif lib == "preferred":
            where.append(f"({self.pref_sql}) AND NOT ({self.basic_sql})")
        elif lib == "extended":
            where.append(f"NOT ({self.basic_sql}) AND NOT ({self.pref_sql})")
        if in_stock:
            where.append("(stock > 0)")
        sql = f"{self._select()} WHERE {' AND '.join(where)} ORDER BY stock DESC LIMIT ?"
        args.append(limit)
        return [self._row(r) for r in self.conn.execute(sql, args)]

    def _fts_ids(self, words: List[str], cap: int) -> Optional[List[int]]:
        """Row ids from the cache's FTS index, or None when there is no usable index."""
        fts = f"{self.relation}_fts"
        try:
            names = {
                r[0]
                for r in self.conn.execute("SELECT name FROM sqlite_master WHERE name = ?", (fts,))
            }
            if fts not in names:
                return None
            from commands.jlcpcb_parts import _build_fts_match_query

            rows = self.conn.execute(
                f"SELECT rowid FROM [{fts}] WHERE [{fts}] MATCH ? LIMIT ?",
                (_build_fts_match_query(" ".join(words)), int(cap)),
            ).fetchall()
        except sqlite3.Error:
            return None
        # An unpopulated index answers nothing for everything: fall back to LIKE.
        return [r[0] for r in rows] if rows else None

    # -- queries ----------------------------------------------------------- #

    def _select(self) -> str:
        return (
            f"SELECT lcsc, category, subcategory, {self.c_mfr} AS mfr, package, "
            f"{self.c_manufacturer} AS manufacturer, description, stock, "
            f"{self.c_price} AS price, {self.c_attrs} AS attrs, "
            f"{self.c_assembly} AS assembly, {self.c_datasheet} AS datasheet, "
            f"CASE WHEN ({self.basic_sql}) THEN 'basic' WHEN ({self.pref_sql}) THEN "
            f"'preferred' ELSE 'extended' END AS libtype FROM [{self.relation}]"
        )

    def _key(self, lcsc: str) -> Any:
        s = str(lcsc).strip().upper()
        if self.lcsc_int:
            digits = s[1:] if s.startswith("C") else s
            return int(digits) if digits.isdigit() else -1
        return s if s.startswith("C") else f"C{s}"

    def _row(self, row: sqlite3.Row) -> Dict[str, Any]:
        lcsc = row["lcsc"]
        lcsc = f"C{lcsc}" if isinstance(lcsc, int) else str(lcsc)
        attrs: Dict[str, str] = {}
        raw = row["attrs"]
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    data = data.get("attributes", data)
                    attrs = {
                        str(k): (v if isinstance(v, str) else json.dumps(v))
                        for k, v in data.items()
                    }
            except (ValueError, TypeError):
                attrs = {}
        if not attrs:
            attrs = attrs_from_description(row["description"] or "")
        return {
            "lcsc": lcsc,
            "mfr": row["mfr"] or "",
            "manufacturer": row["manufacturer"] or "",
            "package": row["package"] or "",
            "category": row["category"] or "",
            "subcategory": row["subcategory"] or "",
            "libraryType": row["libtype"],
            "stock": int(row["stock"] or 0),
            "prices": parse_prices(row["price"]),
            "description": row["description"] or "",
            "attributes": attrs,
            "assembly": row["assembly"] or None,
        }

    def get(self, lcsc: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            f"{self._select()} WHERE lcsc = ? AND ({self.present_sql}) LIMIT 1", (self._key(lcsc),)
        ).fetchone()
        return self._row(row) if row else None

    def get_many(self, lcscs: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for lcsc in lcscs:
            part = self.get(lcsc)
            if part:
                out[str(lcsc).strip().upper()] = part
        return out

    def query(
        self,
        subcategory: Optional[str] = None,
        package: Optional[str] = None,
        library: Optional[str] = None,
        min_stock: int = 0,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Filtered catalog rows. ``library``: None, ``"basic"`` or ``"nofee"``.

        Every OR group is parenthesised so it can never swallow the AND terms
        around it (the precedence trap MCP_ISSUES S5 mentions).
        """
        where = [f"({self.present_sql})"]
        args: List[Any] = []
        if subcategory:
            where.append("(subcategory = ?)")
            args.append(subcategory)
        if package:
            if any(ch in package for ch in "*?"):
                where.append("(package GLOB ?)")
            else:
                where.append("(package = ?)")
            args.append(package)
        if library == "basic":
            where.append(f"({self.basic_sql})")
        elif library == "nofee":
            where.append(f"(({self.basic_sql}) OR ({self.pref_sql}))")
        if min_stock > 0:
            where.append("(stock >= ?)")
            args.append(int(min_stock))
        sql = f"{self._select()} WHERE {' AND '.join(where)}"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [self._row(r) for r in self.conn.execute(sql, args)]


def parse_prices(raw: Any) -> List[Dict[str, float]]:
    from commands.jlcpcb_downloader import normalize_price_json

    try:
        if isinstance(raw, str) and raw.strip().startswith("[") and '"qty"' in raw:
            data = json.loads(raw)
        else:
            data = json.loads(normalize_price_json(raw))
    except (ValueError, TypeError):
        return []
    out = []
    for item in data if isinstance(data, list) else []:
        try:
            out.append({"qty": int(item.get("qty", 1) or 1), "price": float(item["price"])})
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return sorted(out, key=lambda b: b["qty"])


def unit_price(prices: List[Dict[str, float]], qty: int) -> Optional[float]:
    best = None
    for brk in prices:
        if brk["qty"] <= max(qty, 1):
            best = brk["price"]
    if best is None and prices:
        best = prices[0]["price"]
    return best


# --------------------------------------------------------------------------- #
# Alternatives
# --------------------------------------------------------------------------- #


def _rank(part: Dict[str, Any], qty: int) -> Tuple[int, int, float]:
    lib = {"basic": 0, "preferred": 1}.get(part["libraryType"], 2)
    price = unit_price(part["prices"], qty)
    return (lib, -part["stock"], price if price is not None else math.inf)


def _compact(part: Dict[str, Any], qty: int, notes: Optional[List[str]] = None) -> Dict[str, Any]:
    out = {
        "lcsc": part["lcsc"],
        "libraryType": part["libraryType"],
        "mfr": part["mfr"],
        "package": part["package"],
        "stock": part["stock"],
        "unitPrice": unit_price(part["prices"], qty),
        "attributes": _key_attrs(part),
    }
    if notes:
        out["notes"] = notes
    return out


def _key_attrs(part: Dict[str, Any]) -> Dict[str, str]:
    cls = param_class(part["subcategory"])
    attrs = part.get("attributes") or {}
    if not cls:
        return dict(list(attrs.items())[:4])
    names = []
    for k in ("key", "ge", "le", "same"):
        names += cls.get(k, [])
    if cls.get("dielectric"):
        names.append(cls["dielectric"])
    return {n: attrs[n] for n in names if n in attrs}


def suggest_from_pool(
    ref: Dict[str, Any], pool: List[Dict[str, Any]], qty: int, limit: int
) -> List[Dict[str, Any]]:
    """Fee-free parts from *pool* that can replace *ref* (same subcategory/package).

    Only for subcategories with a parametric class: "same package, same
    subcategory" is not a drop-in for an IC, so those get no suggestion here
    (``jlc_find_alternative`` still lists them, marked unverified).
    """
    cls = param_class(ref["subcategory"])
    if cls is None:
        return []
    found = []
    for cand in pool:
        if cand["lcsc"] == ref["lcsc"]:
            continue
        if cand["subcategory"] != ref["subcategory"] or cand["package"] != ref["package"]:
            continue
        if cand["stock"] < qty:
            continue
        ok, notes = compare_parametric(ref, cand, cls)
        if ok:
            found.append((cand, notes))
    found.sort(key=lambda cn: _rank(cn[0], qty))
    return [_compact(c, qty, n) for c, n in found[:limit]]


def swap_review(
    ref: Dict[str, Any],
    pool: List[Dict[str, Any]],
    qty: int,
    fee: float,
    limit: int,
    live: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Priced fee-free swaps for an extended BOM line, or why there is none (wishlist #22).

    Candidates: Basic/Preferred parts of the same subcategory and package that pass the
    parametric class (value; dielectric, tolerance, voltage; memory interface/size). Each is
    priced: ``deltaTotal`` = (its unit price - the line's) x ``qty`` (qty per board x boards),
    ``netSaving`` = fee - deltaTotal; a swap is worth it when that is positive. *live*
    (``{LCSC: live part}``) overrides the catalog's library type, stock and prices of the
    candidates (JLC promotes and demotes Basic parts). Returns ``{alternatives, swap?,
    noSwapReason?}``.
    """
    cls = param_class(ref["subcategory"])
    live = live or {}
    if cls is None:
        return {
            "alternatives": [],
            "noSwapReason": "no parametric class for this subcategory (an IC or connector): "
            "no automatic drop-in, check jlc_find_alternative by hand",
        }
    ref_price = unit_price(ref["prices"], qty)
    same_pkg = [
        c
        for c in pool
        if c["lcsc"] != ref["lcsc"]
        and c["subcategory"] == ref["subcategory"]
        and c["package"] == ref["package"]
    ]
    if not same_pkg:
        return {
            "alternatives": [],
            "noSwapReason": f"no Basic/Preferred part in package {ref['package'] or '?'}",
        }
    accepted, rejected = [], []
    for cand in same_pkg:
        lv = live.get(cand["lcsc"])
        if lv:
            cand = dict(cand, libraryType=lv["libraryType"], stock=lv["stock"])
            if lv.get("prices"):
                cand["prices"] = lv["prices"]
        ok, notes = compare_parametric(ref, cand, cls)
        if not ok:
            rejected.append((cand, notes[0] if notes else "parameters differ"))
            continue
        if cand["libraryType"] not in _FEE_FREE:
            rejected.append((cand, "no longer Basic/Preferred at JLC (live)"))
            continue
        if cand["stock"] < qty:
            rejected.append((cand, f"stock {cand['stock']} < {qty}"))
            continue
        accepted.append((cand, notes))
    priced = []
    for cand, notes in accepted:
        item = _compact(cand, qty, notes)
        if cand["lcsc"] in live:
            item["stockSource"] = "live"
        price = item["unitPrice"]
        if price is not None and ref_price is not None:
            delta = (price - ref_price) * qty
            item["deltaUnit"] = round(price - ref_price, 4)
            item["deltaTotal"] = round(delta, 2)
            item["netSaving"] = round(fee - delta, 2)
        priced.append(item)
    priced.sort(
        key=lambda a: (
            -(float(a["netSaving"]) if a.get("netSaving") is not None else -math.inf),
            _rank_lib(a["libraryType"]),
        )
    )
    out: Dict[str, Any] = {"alternatives": priced[:limit]}
    best = next((a for a in priced if (a.get("netSaving") or 0) > 0), None)
    if best:
        out["swap"] = {
            k: best.get(k) for k in ("lcsc", "libraryType", "mfr", "deltaTotal", "netSaving")
        }
    elif priced:
        a = priced[0]
        if a.get("deltaTotal") is not None:
            out["noSwapReason"] = (
                f"cheapest fee-free swap {a['lcsc']} costs ${a['deltaTotal']:.2f} more for {qty} "
                f"part(s), more than the ${fee:.2f} fee"
            )
        else:
            out["noSwapReason"] = f"fee-free swap {a['lcsc']} has no price to compare"
    else:
        cand, why = rejected[0]
        lib = "Basic" if cand["libraryType"] == "basic" else "Preferred"
        out["noSwapReason"] = f"{lib} {cand['lcsc']} in this package: {why}"
        if len(rejected) > 1:
            out["noSwapReason"] += f" (and {len(rejected) - 1} more rejected)"
    return out


def _rank_lib(lib: str) -> int:
    return {"basic": 0, "preferred": 1}.get(lib, 2)


#: Extended lines that are usually cheaper to hand-solder than to pay the fee for.
_HAND_SOLDER_SUB = re.compile(
    r"connector|header|socket|jack|switch|button|encoder|potentiometer|buzzer|speaker|"
    r"terminal|battery|holder|USB|FFC|FPC|keys?\b",
    re.I,
)


def hand_solder_candidate(
    line: Dict[str, Any], part: Dict[str, Any], fee: float
) -> Optional[Dict[str, Any]]:
    """An extended line worth hand-soldering instead of paying the loading fee (wishlist
    #22): through-hole, or a large part class (connector, jack, switch, key, encoder,
    battery holder), few per board."""
    if part.get("libraryType") != "extended" or line.get("qtyPerBoard", 0) > 4:
        return None
    text = " ".join(
        [part.get("subcategory", ""), part.get("category", ""), line.get("footprint", "")]
    )
    why = None
    if part.get("assembly") == "THT" or re.search(r"THT|_THT|PinHeader|TerminalBlock", text):
        why = "through-hole"
    elif _HAND_SOLDER_SUB.search(text):
        why = "large part (" + (part.get("subcategory") or "connector/switch") + ")"
    if not why:
        return None
    return {
        "lcsc": line["lcsc"],
        "refs": line.get("refs", [])[:8],
        "reason": why,
        "saves": round(fee, 2),
        "note": f"saves ${fee:.2f} if hand-soldered (fab_package options.handSolder)",
    }


# --------------------------------------------------------------------------- #
# jlc_find_alternative
# --------------------------------------------------------------------------- #


def _constraint_filter(
    part: Dict[str, Any], cons: Dict[str, Any], cls: Optional[Dict[str, Any]]
) -> Tuple[bool, List[str]]:
    attrs = part.get("attributes") or {}
    notes: List[str] = []
    if cons.get("value") not in (None, ""):
        want = parse_value(cons["value"])
        keys = (cls or {}).get("key") or []
        if keys:
            have = parse_value(attrs.get(keys[0]))
            if want is None or not _close(want, have):
                return False, notes
        else:
            text = str(cons["value"]).lower()
            hay = " ".join([part["mfr"], part["description"], *attrs.values()]).lower()
            if text not in hay:
                return False, notes
    if cons.get("tolerance") not in (None, ""):
        limit = abs(parse_value(str(cons["tolerance"]).replace("%", "")) or 0)
        have = parse_value(str(attrs.get("Tolerance", "")).replace("%", ""))
        if have is None or abs(have) > limit + 1e-9:
            return False, notes
    if cons.get("voltage") not in (None, ""):
        need = parse_value(cons["voltage"])
        name = (cls or {}).get("voltage")
        names = [name] if name else [k for k in attrs if "voltage" in k.lower()]
        have = None
        for n in names:
            have = parse_value(attrs.get(n))
            if have is not None:
                break
        if need is None or have is None or have < need:
            return False, notes
    for name, val in (cons.get("attributes") or {}).items():
        have = attrs.get(name)
        if have is None:
            return False, notes
        pv, hv = parse_value(val), parse_value(have)
        if pv is not None and hv is not None:
            if not _close(pv, hv):
                return False, notes
        elif str(val).strip().lower() != str(have).strip().lower():
            return False, notes
    return True, notes


def jlc_find_alternative(params: Dict[str, Any]) -> Dict[str, Any]:
    """Parametric search for a replacement or a new part (S5)."""
    lcsc = (params.get("lcsc") or "").strip().upper() or None
    cons = params.get("constraints") or {}
    if not isinstance(cons, dict):
        return {"success": False, "message": "constraints must be an object"}
    try:
        limit = max(1, min(int(params.get("limit", cons.get("limit", 10)) or 10), 100))
    except (TypeError, ValueError):
        limit = 10
    qty = int(params.get("quantity", cons.get("quantity", 1)) or 1)
    try:
        db = PartsDB.open(params.get("dbPath"))
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        return {"success": False, "message": str(exc)}
    with db:
        ref = db.get(lcsc) if lcsc else None
        if lcsc and ref is None:
            return {
                "success": False,
                "message": f"{lcsc} is not in the parts database ({db.path})",
                "database": db.describe(),
            }
        subcategory = cons.get("subcategory") or (ref or {}).get("subcategory")
        package = cons.get("package") or (ref or {}).get("package")
        if not subcategory and not package:
            return {
                "success": False,
                "message": "Give lcsc, or constraints.subcategory / constraints.package",
            }
        library = "basic" if cons.get("basicOnly") else None
        if cons.get("noFeeOnly"):
            library = library or "nofee"
        min_stock = int(cons.get("minStock", 0) or 0)
        rows = db.query(subcategory, package, library, min_stock)
        cls = param_class(subcategory or "")
        explicit = any(
            cons.get(k) not in (None, "") for k in ("value", "tolerance", "voltage", "attributes")
        )
        matches = []
        for part in rows:
            if ref and part["lcsc"] == ref["lcsc"]:
                continue
            ok, notes = _constraint_filter(part, cons, cls)
            if not ok:
                continue
            if ref is not None and not explicit:
                ok, notes = compare_parametric(ref, part, cls)
                if not ok:
                    continue
            elif ref is not None and cons.get("value") in (None, ""):
                # Value not overridden: keep the reference's value.
                for name in (cls or {}).get("key", []):
                    if not _close(
                        parse_value((ref["attributes"] or {}).get(name)),
                        parse_value(part["attributes"].get(name)),
                    ):
                        ok = False
                if not ok:
                    continue
            matches.append((part, notes))
        matches.sort(key=lambda pn: _rank(pn[0], qty))
        result = {
            "success": True,
            "message": (
                f"{len(matches)} match(es) in {subcategory or 'any subcategory'}"
                f" / {package or 'any package'}"
                + (f"; showing {min(limit, len(matches))}" if len(matches) > limit else "")
            ),
            "database": db.describe(),
            "filters": {
                "subcategory": subcategory,
                "package": package,
                "library": library or "any",
                "minStock": min_stock,
                "parametricClass": cls["name"] if cls else None,
            },
            "count": len(matches),
            "alternatives": [_compact(p, qty, n) for p, n in matches[:limit]],
        }
        if ref is not None:
            result["reference"] = _compact(ref, qty)
            result["reference"]["subcategory"] = ref["subcategory"]
        return result


# --------------------------------------------------------------------------- #
# jlc_bom_report
# --------------------------------------------------------------------------- #


def _split_refs(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(r).strip() for r in raw if str(r).strip()]
    if isinstance(raw, str):
        return [r.strip() for r in re.split(r"[,\s;]+", raw) if r.strip()]
    return []


def bom_lines_from_rows(rows: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], List]:
    """Group caller-supplied rows ``{lcsc, refs?, qty?, value?, footprint?}`` by LCSC."""
    lines: Dict[str, Dict[str, Any]] = {}
    missing = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"bom[{i}] must be an object")
        lcsc = str(row.get("lcsc") or row.get("LCSC") or row.get("LCSC Part #") or "").strip()
        refs = _split_refs(row.get("refs") or row.get("designator") or row.get("Designator"))
        qty = row.get("qty") or row.get("quantity") or len(refs) or 1
        if not lcsc:
            missing.append({"refs": refs, "value": row.get("value", "")})
            continue
        key = lcsc.upper()
        line = lines.setdefault(
            key,
            {
                "lcsc": key,
                "refs": [],
                "qtyPerBoard": 0,
                "value": row.get("value") or row.get("comment") or "",
                "footprint": row.get("footprint") or "",
            },
        )
        line["refs"].extend(refs)
        line["qtyPerBoard"] += int(qty)
        _note_variant(
            line, row.get("value") or row.get("comment") or "", row.get("footprint") or ""
        )
    return lines, missing


def _note_variant(line: Dict[str, Any], value: str, footprint: str) -> None:
    """Remember every value / footprint spelling a BOM line was seen with."""
    line.setdefault("values", [])
    line.setdefault("footprints", [])
    if value and value not in line["values"]:
        line["values"].append(value)
    fp = (footprint or "").split(":")[-1]
    if fp and fp not in line["footprints"]:
        line["footprints"].append(fp)


def lcsc_conflicts(lines: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """BOM lines whose LCSC number appears under different values or footprints.

    JLC's BOM matcher keys on the LCSC number: a part split over several BOM rows
    ("100nF" vs "100nF50V", two footprint variants) shows the extra rows with
    quantity 0 and does not place them (MCP_ISSUES Part 3 #7).
    """
    out = []
    for lcsc, line in lines.items():
        values = line.get("values") or []
        fps = line.get("footprints") or []
        if len(values) > 1 or len(fps) > 1:
            out.append(
                {
                    "lcsc": lcsc,
                    "values": values,
                    "footprints": fps,
                    "refs": list(line.get("refs") or [])[:20],
                }
            )
    return out


def standard_only_message(lines: List[Dict[str, Any]], limit: int = 8) -> str:
    """One warning naming the BOM lines JLC Economic PCBA will not place."""
    items = []
    for line in lines[:limit]:
        refs = ",".join(list(line.get("refs") or [])[:4])
        items.append(f"{line.get('lcsc')} {line['assemblyClass']['label']} ({refs})")
    more = f" and {len(lines) - limit} more" if len(lines) > limit else ""
    return (
        f"{len(lines)} BOM line(s) need JLC Standard PCBA (Economic will refuse them): "
        + "; ".join(items)
        + more
        + ". Hand-solder them (fab_package options.handSolder) or order Standard PCBA."
    )


def conflict_message(conflicts: List[Dict[str, Any]], limit: int = 5) -> str:
    parts = []
    for c in conflicts[:limit]:
        what = []
        if len(c["values"]) > 1:
            what.append("values " + "/".join(c["values"]))
        if len(c["footprints"]) > 1:
            what.append("footprints " + "/".join(c["footprints"]))
        parts.append(f"{c['lcsc']} ({'; '.join(what)})")
    more = f" and {len(conflicts) - limit} more" if len(conflicts) > limit else ""
    return (
        f"{len(conflicts)} LCSC number(s) appear under different values/footprints: "
        + ", ".join(parts)
        + more
        + ". JLC matches BOM rows by LCSC number: keep one row per number (fab_package does) "
        "and make the schematic fields consistent."
    )


def bom_lines_from_parts(
    parts: List[Dict[str, Any]], exclude: Iterable[str] = ()
) -> Tuple[Dict[str, Dict[str, Any]], List, List]:
    """Group schematic parts (``bom_tools.collect_parts``) by LCSC.

    DNP / not-in-BOM parts are skipped; ``exclude`` refs (hand-soldered) are
    returned separately.
    """
    from commands.bom_tools import natural_key

    excluded = set(exclude)
    lines: Dict[str, Dict[str, Any]] = {}
    missing, skipped = [], []
    for part in parts:
        if part["dnp"] or not part["in_bom"]:
            continue
        if part["ref"] in excluded:
            skipped.append(part)
            continue
        lcsc = (part.get("lcsc") or "").strip().upper()
        if not lcsc or lcsc == "DNP":
            if not lcsc:
                missing.append(
                    {"ref": part["ref"], "value": part["value"], "footprint": part["footprint"]}
                )
            continue
        line = lines.setdefault(
            lcsc,
            {
                "lcsc": lcsc,
                "refs": [],
                "qtyPerBoard": 0,
                "value": part["value"],
                "footprint": part["footprint"].split(":")[-1],
            },
        )
        line["refs"].append(part["ref"])
        line["qtyPerBoard"] += 1
        _note_variant(line, part["value"], part["footprint"])
    for line in lines.values():
        line["refs"].sort(key=natural_key)
    return lines, missing, skipped


def build_report(
    lines: Dict[str, Dict[str, Any]],
    boards: int,
    fee: float,
    n_alternatives: int,
    db: PartsDB,
    detail: str = "summary",
    live_fn: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Annotate BOM lines with catalog (or live) data and compute totals.

    *live_fn* (``jlc_live.live_parts``-like: LCSC list -> ``{parts, notListed, errors,
    fetchedAt}``) makes the stock, library type and prices of every line, and of every
    fee-free swap candidate, come from JLC live (MCP_ISSUES #136); a line it could not check
    keeps the catalog figures and says so (``stockSource``/``stockDate``).
    Extended lines get priced swaps or a ``noSwapReason`` (wishlist #22), and through-hole or
    large extended parts are listed in ``handSolderCandidates``.
    """
    from commands.jlc_assembly_class import classify

    pool = db.query(library="nofee", min_stock=1) if n_alternatives > 0 else []
    catalog = db.describe()
    cat_date = catalog.get("dataDate")
    live: Dict[str, Any] = {}
    live_res: Optional[Dict[str, Any]] = None
    if live_fn is not None:
        live_res = live_fn(list(lines))
        live = dict(live_res.get("parts") or {})
    not_listed = set((live_res or {}).get("notListed") or [])
    out_lines = []
    fee_total = 0.0
    parts_cost = 0.0
    priced_all = True
    extended_lines = stock_short = not_found = with_alt = standard_only = 0
    savings = 0.0
    net_saving = 0.0
    hand_candidates: List[Dict[str, Any]] = []
    reviews: Dict[str, Tuple[Dict[str, Any], int, float]] = {}
    live_checked = 0
    for lcsc, line in lines.items():
        qty_total = line["qtyPerBoard"] * boards
        part = db.get(lcsc)
        lv = live.get(lcsc)
        entry: Dict[str, Any] = {
            "lcsc": lcsc,
            "refs": line["refs"],
            "qtyPerBoard": line["qtyPerBoard"],
            "qtyTotal": qty_total,
            "value": line.get("value", ""),
            "footprint": line.get("footprint", ""),
        }
        if len(line.get("values") or []) > 1 or len(line.get("footprints") or []) > 1:
            entry["variants"] = {
                "values": line.get("values") or [],
                "footprints": line.get("footprints") or [],
            }
        if part is None and lv is not None:
            # Not in the (old) catalog but listed live: use the live figures.
            part = {
                "lcsc": lcsc,
                "mfr": lv.get("mfr", ""),
                "package": lv.get("package", ""),
                "subcategory": "",
                "category": "",
                "description": lv.get("description", ""),
                "attributes": {},
                "assembly": None,
                "libraryType": lv["libraryType"],
                "stock": lv["stock"],
                "prices": lv.get("prices") or [],
            }
        if part is None or lcsc in not_listed:
            not_found += 1
            priced_all = False
            status = ["not_found"]
            notes = (
                ["JLC's live parts search does not list it (discontinued or a wrong number)"]
                if lcsc in not_listed
                else ["not in the parts database (discontinued, or the catalog is stale)"]
            )
            econ = classify(None, line.get("footprint", ""))
            if econ:
                standard_only += 1
                status.append("standard_only")
                entry["assemblyClass"] = econ
                notes.append(f"{econ['reason']}; {econ['suggest']}")
            entry.update(libraryType=None, fee=None, status=",".join(status), notes=notes)
            if lcsc in not_listed:
                entry["stockSource"] = "live"
                live_checked += 1
            out_lines.append(entry)
            continue
        if lv is not None:
            live_checked += 1
            part = dict(part, libraryType=lv["libraryType"], stock=lv["stock"])
            if lv.get("prices"):
                part["prices"] = lv["prices"]
            entry.update(stockSource="live", stockDate=lv.get("checkedAt"))
        else:
            entry.update(stockSource="catalog", stockDate=db.part_date(lcsc) or cat_date)
        lib = part["libraryType"]
        line_fee = fee if lib == "extended" else 0.0
        price = unit_price(part["prices"], qty_total)
        cost = price * qty_total if price is not None else None
        if cost is None:
            priced_all = False
        else:
            parts_cost += cost
        fee_total += line_fee
        stock_ok = part["stock"] >= qty_total
        entry.update(
            libraryType=lib,
            fee=line_fee,
            stock=part["stock"],
            stockOk=stock_ok,
            unitPrice=price,
            lineCost=round(cost, 4) if cost is not None else None,
            mfr=part["mfr"],
            package=part["package"],
            subcategory=part["subcategory"],
        )
        if part.get("assembly"):
            entry["assembly"] = part["assembly"]
        issues = []
        if lib == "extended":
            extended_lines += 1
            issues.append("extended")
        if not stock_ok:
            stock_short += 1
            issues.append("stock")
        if part.get("assembly") == "THT":
            issues.append("tht")
        econ = classify(part, line.get("footprint", ""))
        if econ:
            standard_only += 1
            issues.append("standard_only")
            entry["assemblyClass"] = econ
        if (lib == "extended" or not stock_ok) and n_alternatives > 0:
            reviews[lcsc] = (part, qty_total, line_fee)
            if param_class(part["subcategory"]) is None:
                entry["notes"] = [
                    "no parametric class for this subcategory, so no drop-in is suggested; "
                    "jlc_find_alternative lists same-package candidates to check by hand"
                ]
        if lib == "extended":
            cand = hand_solder_candidate(dict(line, lcsc=lcsc), part, fee)
            if cand:
                hand_candidates.append(cand)
        if econ:
            entry.setdefault("notes", []).append(f"{econ['reason']}; {econ['suggest']}")
        entry["status"] = ",".join(issues) if issues else "ok"
        out_lines.append(entry)

    # Fee-free swaps, priced; their candidates checked live too when live_fn is given.
    live_cands: Dict[str, Any] = {}
    if reviews and live_fn is not None:
        first = {
            k: swap_review(p, pool, q, max(f, 0.0), n_alternatives + 2)
            for k, (p, q, f) in reviews.items()
        }
        wanted = sorted({a["lcsc"] for r in first.values() for a in r["alternatives"]})
        if wanted:
            res = live_fn(wanted)
            live_cands = dict(res.get("parts") or {})
            for gone in res.get("notListed") or []:
                live_cands[gone] = {"libraryType": "gone", "stock": 0, "prices": []}
    by_lcsc = {e["lcsc"]: e for e in out_lines}
    for lcsc, (part, qty_total, line_fee) in reviews.items():
        entry = by_lcsc[lcsc]
        rev = swap_review(part, pool, qty_total, line_fee, n_alternatives, live_cands)
        entry["alternatives"] = rev["alternatives"]
        if part["libraryType"] != "extended":
            continue  # a stock-short fee-free line: alternatives only
        if rev["alternatives"]:
            with_alt += 1
        if rev.get("swap"):
            entry["swap"] = rev["swap"]
            savings += line_fee
            net_saving += rev["swap"]["netSaving"] or 0.0
        elif rev.get("noSwapReason"):
            entry["noSwapReason"] = rev["noSwapReason"]

    totals = {
        "lines": len(lines),
        "parts": sum(l["qtyPerBoard"] for l in lines.values()),
        "boards": boards,
        "basicLines": sum(1 for l in out_lines if l.get("libraryType") == "basic"),
        "preferredLines": sum(1 for l in out_lines if l.get("libraryType") == "preferred"),
        "extendedLines": extended_lines,
        "extendedFeeEach": fee,
        "loadingFee": round(fee_total, 2),
        "partsCost": round(parts_cost, 2),
        "partsCostComplete": priced_all,
        "stockShort": stock_short,
        "notFound": not_found,
        "extendedWithFeeFreeAlternative": with_alt,
        "potentialFeeSaving": round(savings, 2),
        "netSavingWithSwaps": round(net_saving, 2),
        "standardOnlyLines": standard_only,
        "handSolderCandidates": len(hand_candidates),
    }
    conflicts = lcsc_conflicts(lines)
    totals["lcscConflicts"] = len(conflicts)
    stock = stock_summary(catalog, live_res, live_checked, len(lines), stock_short)
    if detail == "summary":
        shown = [l for l in out_lines if l.get("status") != "ok"]
    else:
        shown = out_lines
    return {
        "totals": totals,
        "stock": stock,
        "lines": shown,
        "linesShown": len(shown),
        "lcscConflicts": conflicts,
        "handSolderCandidates": hand_candidates,
    }


def stock_summary(
    catalog: Dict[str, Any],
    live_res: Optional[Dict[str, Any]],
    live_checked: int,
    lines: int,
    short: int,
) -> Dict[str, Any]:
    """Where the stock figures came from, their date, and a verdict that says so (#136).

    A "0 short" from a catalog older than ``STOCK_STALE_DAYS`` is labelled as not a stock
    check (``stale: true``)."""
    out: Dict[str, Any] = {
        "catalogDate": catalog.get("dataDate"),
        "catalogAgeDays": catalog.get("ageDays"),
    }
    if live_res is not None:
        out.update(
            source="live" if live_checked >= lines else ("mixed" if live_checked else "catalog"),
            liveCheckedAt=live_res.get("fetchedAt"),
            liveChecked=live_checked,
            liveErrors=len(live_res.get("errors") or {}),
        )
        if live_res.get("offline"):
            out["offline"] = live_res["offline"]
    else:
        out["source"] = "catalog"
    age = catalog.get("ageDays")
    unchecked = out["source"] != "live"
    out["stale"] = bool(unchecked and (age is None or age > STOCK_STALE_DAYS))
    when = (
        f"JLC live {out.get('liveCheckedAt')}"
        if out["source"] == "live"
        else f"catalog of {catalog.get('dataDate') or 'unknown date'}"
        + (f", {age} days old" if age is not None else "")
    )
    if out["source"] == "mixed":
        when = f"JLC live for {live_checked}/{lines} lines, the rest from the " + when
    verdict = f"{short} short ({when})"
    if out["stale"]:
        verdict += (
            "; NOT a current stock check: the catalog is older than "
            f"{STOCK_STALE_DAYS} days, run with liveStock:true"
        )
    out["verdict"] = verdict
    return out


# Order of the lines shown first in the summary view: the worst problem first.
_STATUS_PRIORITY = ("not_found", "standard_only", "stock", "extended", "tht")


def _line_priority(line: Dict[str, Any]) -> Tuple[int, int, str]:
    status = str(line.get("status") or "")
    rank = min(
        (i for i, tag in enumerate(_STATUS_PRIORITY) if tag in status.split(",")),
        default=len(_STATUS_PRIORITY),
    )
    # Within a status, lines that have a fee-free alternative (actionable) come first.
    return (rank, 0 if line.get("alternatives") else 1, str(line.get("lcsc") or ""))


def compact_report_line(line: Dict[str, Any], max_refs: int = 6) -> Dict[str, Any]:
    """A BOM report line for summary replies: refs capped, alternatives without attributes."""
    out = {k: v for k, v in line.items() if k not in ("refs", "alternatives", "subcategory")}
    refs = list(line.get("refs") or [])
    out["refs"] = refs[:max_refs]
    if len(refs) > max_refs:
        out["refsCount"] = len(refs)
    if "alternatives" in line:
        out["alternatives"] = [
            {
                k: a.get(k)
                for k in ("lcsc", "libraryType", "mfr", "stock", "unitPrice", "netSaving")
                if k in a
            }
            for a in line.get("alternatives") or []
        ]
    return out


def status_counts(lines: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """Lines per problem tag (a line can carry several: ``extended,stock``)."""
    counts: Dict[str, int] = {}
    for line in lines:
        for tag in str(line.get("status") or "ok").split(","):
            counts[tag] = counts.get(tag, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def live_stock_fn(flag: Any) -> Optional[Callable[[List[str]], Dict[str, Any]]]:
    """``jlc_live.live_parts`` when *flag* asks for live stock (``liveStock: true``)."""
    if not flag:
        return None
    from commands.jlc_live import live_parts

    return lambda lcscs: live_parts(lcscs)


def jlc_bom_report(params: Dict[str, Any]) -> Dict[str, Any]:
    """BOM fee/stock report against the JLC catalog (S5)."""
    from commands.bom_tools import collect_parts, resolve_root_schematic
    from utils.reply_digest import digest_reply, json_size, write_report

    try:
        boards = max(1, int(params.get("boards", 1) or 1))
        fee = float(params.get("extendedFee", DEFAULT_EXTENDED_FEE))
        n_alt = max(0, min(int(params.get("alternatives", DEFAULT_ALTERNATIVES)), 10))
        limit = max(0, int(params.get("limit") if params.get("limit") is not None else 10))
    except (TypeError, ValueError):
        return {
            "success": False,
            "message": "boards, extendedFee, alternatives and limit must be numbers",
        }
    detail = params.get("detail", "summary")
    if detail not in ("summary", "full"):
        return {"success": False, "message": "detail must be 'summary' or 'full'"}
    exclude = _split_refs(params.get("exclude") or [])
    bom = params.get("bom")
    schematic_path = params.get("schematicPath")
    missing: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    source: Dict[str, Any]
    try:
        if bom is not None:
            if not isinstance(bom, list):
                return {"success": False, "message": "bom must be a list of rows"}
            lines, missing = bom_lines_from_rows(bom)
            source = {"bomRows": len(bom)}
        elif schematic_path:
            root = resolve_root_schematic(str(schematic_path))
            parts = collect_parts(root)
            lines, missing, skipped = bom_lines_from_parts(parts, exclude)
            source = {"rootSchematic": str(root), "partsInDesign": len(parts)}
        else:
            return {"success": False, "message": "Give schematicPath or bom"}
    except (ValueError, FileNotFoundError, OSError) as exc:
        return {"success": False, "message": str(exc)}
    try:
        db = PartsDB.open(params.get("dbPath"))
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        return {"success": False, "message": str(exc)}
    with db:
        report = build_report(
            lines, boards, fee, n_alt, db, detail, live_fn=live_stock_fn(params.get("liveStock"))
        )
        database = db.describe()
    t = report["totals"]
    message = (
        f"{t['lines']} BOM line(s), {t['parts']} part(s)/board x {boards}: "
        f"{t['basicLines']} basic, {t['preferredLines']} preferred, {t['extendedLines']} "
        f"extended -> loading fee ${t['loadingFee']:.2f}"
        + (f" (save up to ${t['potentialFeeSaving']:.2f})" if t["potentialFeeSaving"] else "")
        + f"; parts ~${t['partsCost']:.2f}"
        + f"; stock: {report['stock']['verdict']}"
        + (f"; {t['notFound']} not in catalog" if t["notFound"] else "")
        + (f"; {len(missing)} without LCSC" if missing else "")
        + (f"; {t['standardOnlyLines']} Standard-PCBA-only" if t.get("standardOnlyLines") else "")
        + (
            f"; {t['lcscConflicts']} LCSC number(s) under several values/footprints"
            if t.get("lcscConflicts")
            else ""
        )
    )
    warnings: List[str] = []
    if report["stock"].get("stale"):
        warnings.append("Stock " + report["stock"]["verdict"])
    if report["stock"].get("offline"):
        warnings.append(report["stock"]["offline"] + ": stock from the catalog")
    if report["lcscConflicts"]:
        warnings.append(conflict_message(report["lcscConflicts"]))
    std_only = [l for l in report["lines"] if l.get("assemblyClass")]
    if std_only:
        warnings.append(standard_only_message(std_only))
    out = {
        "success": True,
        "message": message,
        "database": database,
        "source": source,
        "detail": detail,
        **report,
        "missingLcscCount": len(missing),
        "missingLcsc": missing[:100],
        "notes": [
            "Loading fee assumes JLCPCB economic assembly: basic and preferred parts carry no "
            f"fee, each unique extended part costs ${fee:.2f}. Attrition and assembly labour "
            "are not included.",
        ],
    }
    if warnings:
        out["warnings"] = warnings
    if skipped:
        out["excluded"] = sorted({p["ref"] for p in skipped})
    if detail == "full":
        # Everything, unless it is too large to send: then a digest plus the file.
        return digest_reply(out, params, name="jlc_bom_report", hints=[schematic_path])
    # Summary: the first `limit` lines needing attention, worst first, compact.
    attention = sorted(report["lines"], key=_line_priority)
    out["byStatus"] = status_counts(attention)
    out["linesNeedingAttention"] = len(attention)
    out["lines"] = [compact_report_line(line) for line in attention[:limit]]
    out["linesShown"] = len(out["lines"])
    out["linesTruncated"] = len(attention) > len(out["lines"])
    out["missingLcsc"] = missing[:limit]
    out["missingLcscTruncated"] = len(missing) > limit
    out["lcscConflicts"] = report["lcscConflicts"][:limit]
    out["handSolderCandidates"] = report["handSolderCandidates"][:limit]
    if out["linesTruncated"] or out["missingLcscTruncated"]:
        full = dict(out, lines=attention, missingLcsc=missing)
        if json_size(full) > 4_000:
            path = write_report(full, "jlc_bom_report", schematic_path)
            if path:
                out["reportFile"] = path
        out["detailHint"] = (
            "Summary: the first lines needing attention, worst first. limit:N for more, "
            "detail:'full' for every line"
            + (" (or read reportFile)." if out.get("reportFile") else ".")
        )
    return out
