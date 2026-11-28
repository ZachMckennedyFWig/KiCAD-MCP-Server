"""LCSC part picking for generic parts, and resistor-divider suggestions (wishlist #9).

``assign_lcsc`` picks JLCPCB catalog parts for the generic parts of a schematic
(resistors, MLCCs, chip inductors, ferrite beads, indicator LEDs, and diodes
given by part number or zener voltage) from the local catalog that
``download_jlcpcb_database`` maintains:

* value from the Value field (``4k7``, ``100n``, ``10uF 25V``, ``600R@100MHz``),
  package from the footprint name (``R_0402_1005Metric`` -> ``0402``);
* capacitor voltage rating from the nets the part connects (``+3V3``, ``+12V``,
  ``VBUS``...: :mod:`utils.net_voltage`), times a derating factor, never below
  ``minCapVoltage``; an explicit rating in the Value (``10u 25V``) is a floor;
* C0G/NP0 forced for small capacitors (``c0gBelowPf``, default 1 nF) and for
  capacitors on audio signal nets (``audioNets`` globs);
* Basic parts first (``strategy``), then stock, then price. Every part with the
  same requirement gets the same LCSC number.

The result is written to the schematic's ``LCSC`` field through
``apply_property_map`` (all sheets atomically) unless ``dryRun`` (the default).

``suggest_divider`` ranks resistor pairs from the catalog's Basic values (or an
E-series) for a target ratio.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import math
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from commands.jlc_sourcing import DEFAULT_EXTENDED_FEE, PartsDB, parse_value, unit_price
from utils.net_voltage import is_ground, max_voltage_across, net_voltage
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

RES_SUB = "Chip Resistor - Surface Mount"
MLCC_SUB = "Multilayer Ceramic Capacitors MLCC - SMD/SMT"
FERRITE_SUB = "Ferrite Beads"
LED_SUB = "LED Indication - Discrete"
INDUCTOR_SUBS = ("Inductors (SMD)", "Power Inductors")
DIODE_SUBS = (
    "Schottky Diodes",
    "Switching Diodes",
    "Diodes - General Purpose",
    "Fast Recovery / High Efficiency Diodes",
    "Zener Diodes",
    "ESD And Surge Protection (TVS/ESD)",
)
ZENER_SUB = "Zener Diodes"

STRATEGIES = ("basic-first", "cheapest", "preferred")
DEFAULTS = {
    "c0gBelowPf": 1000.0,
    "minCapVoltage": 10.0,
    "voltageDerating": 1.5,
    "defaultNetVoltage": 5.0,
    "ferriteMinCurrentA": 0.5,
    "minStock": 100,
}

# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #

_KINDS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("capacitor_polarized", re.compile(r"^(C_Polarized|CP)(_.*)?$", re.I)),
    ("resistor", re.compile(r"^R(_Small)?(_US)?$", re.I)),
    ("capacitor", re.compile(r"^C(_Small)?(_US)?$", re.I)),
    ("ferrite", re.compile(r"^Ferrite.*$", re.I)),
    ("inductor", re.compile(r"^L(_Small)?(_Core\w*)?$", re.I)),
    ("led", re.compile(r"^LED(_Small)?(_Filled)?$", re.I)),
    ("zener", re.compile(r"^D_Zener(_Small)?(_Filled)?$", re.I)),
    (
        "diode",
        re.compile(r"^D(_Small)?(_Schottky|_TVS)?(_Small)?(_Filled)?(_ALT)?$", re.I),
    ),
]
_REF_KINDS = {"R": "resistor", "C": "capacitor", "FB": "ferrite", "L": "inductor"}

CATEGORY_OF = {
    "resistor": "resistor",
    "capacitor": "capacitor",
    "capacitor_polarized": "capacitor",
    "ferrite": "ferrite",
    "inductor": "inductor",
    "led": "led",
    "zener": "diode",
    "diode": "diode",
}


def classify(lib_id: str, ref: str) -> Optional[str]:
    """Generic kind of a part, or None when it is not a generic part."""
    name = (lib_id or "").split(":")[-1]
    for kind, rx in _KINDS:
        if rx.match(name):
            return kind
    prefix = re.match(r"[A-Za-z]+", ref or "")
    if prefix and not name:
        return _REF_KINDS.get(prefix.group(0).upper())
    return None


_CHIP = re.compile(
    r"(?:^|[_:\-])(01005|0201|0402|0603|0805|1008|1206|1210|1806|1812|2010|2512)(?=[_\-]|$)"
)

# KiCad footprint name fragment -> family of JLC package names.
_DIODE_FAMILIES: List[Tuple["re.Pattern[str]", str, "re.Pattern[str]"]] = [
    (re.compile(r"SOD-?123F", re.I), "SOD-123F", re.compile(r"^SOD-123FL?\b", re.I)),
    (re.compile(r"SOD-?123", re.I), "SOD-123", re.compile(r"^SOD-123(\(|$)", re.I)),
    (re.compile(r"SOD-?323F", re.I), "SOD-323F", re.compile(r"^SOD-323FL?\b", re.I)),
    (re.compile(r"SOD-?323", re.I), "SOD-323", re.compile(r"^SOD-323(\(|$)", re.I)),
    (re.compile(r"SOD-?523", re.I), "SOD-523", re.compile(r"^SOD-523(\(|$)", re.I)),
    (re.compile(r"SOD-?923", re.I), "SOD-923", re.compile(r"^SOD-923(\(|$)", re.I)),
    (re.compile(r"SOT-?323", re.I), "SOT-323", re.compile(r"^SOT-323(-3)?(\(|$)", re.I)),
    (
        re.compile(r"SOT-?23(?![\d-])|SOT-?23-3\b", re.I),
        "SOT-23",
        re.compile(r"^SOT-23(-3)?(\(|$)", re.I),
    ),
    (re.compile(r"(?:^|_)SMAF(?:_|$)", re.I), "SMAF", re.compile(r"^SMAF$", re.I)),
    (
        re.compile(r"(?:^|_)SMA(?:_|$)", re.I),
        "SMA",
        re.compile(r"^(SMA(\(DO-214AC\))?|DO-214AC(\(SMA\))?)$", re.I),
    ),
    (
        re.compile(r"(?:^|_)SMB(?:_|$)", re.I),
        "SMB",
        re.compile(r"^(SMB(\(DO-214AA\))?|DO-214AA(\(SMB\))?)$", re.I),
    ),
    (
        re.compile(r"(?:^|_)SMC(?:_|$)", re.I),
        "SMC",
        re.compile(r"^(SMC(\(DO-214AB\))?|DO-214AB(\(SMC\))?)$", re.I),
    ),
    (
        re.compile(r"MiniMELF|LL-?34|SOD-?80", re.I),
        "MiniMELF",
        re.compile(r"^(LL-34|MiniMELF|SOD-80)", re.I),
    ),
]


def chip_package(footprint: str) -> Optional[str]:
    """Inch chip size of a footprint name: ``R_0402_1005Metric`` -> ``0402``."""
    name = (footprint or "").split(":")[-1]
    m = _CHIP.search(name)
    return m.group(1) if m else None


def diode_package(footprint: str) -> Optional[Tuple[str, "re.Pattern[str]"]]:
    name = (footprint or "").split(":")[-1]
    for rx, label, family in _DIODE_FAMILIES:
        if rx.search(name):
            return label, family
    chip = chip_package(name)
    if chip:
        return chip, re.compile(rf"^{chip}$")
    return None


# --------------------------------------------------------------------------- #
# Value parsing
# --------------------------------------------------------------------------- #

_VOLT_IN_VALUE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*V(?![a-zA-Z0-9])")
_CURRENT_IN_VALUE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(m?)A(?![a-zA-Z0-9])")
_TOL_IN_VALUE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_DIELECTRIC_IN_VALUE = re.compile(r"\b(C0G|NP0|X7R|X5R|X7S|X6S|X8R)\b", re.I)
_MPN_LIKE = re.compile(r"^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9][A-Za-z0-9\-,./#+]{2,}$")
_LED_COLORS = ["red", "green", "blue", "yellow", "orange", "white", "amber", "pink", "purple"]

_DIELECTRIC_RANK = {"C0G": 3, "NP0": 3, "X8R": 2, "X7R": 2, "X7S": 2, "X6S": 1, "X5R": 1}


def _first_word(value: str) -> str:
    return (value or "").strip().split()[0] if (value or "").strip() else ""


def _value_number(value: str, unit_letter: str) -> Optional[float]:
    """Number of a passive's value, tolerating a trailing unit (``100nF``, ``10k``, ``4u7``)."""
    word = _first_word(value)
    if not word:
        return None
    word = word.replace("Ω", "").replace("ohm", "").replace("Ohm", "")
    if unit_letter and word.upper().endswith(unit_letter) and len(word) > 1:
        tail = word[:-1]
        if tail and (tail[-1].isdigit() or tail[-1] in "pnuµμmkKMG"):
            word = tail
    v = parse_value(word)
    if v is None:
        return None
    # parse_value reads "1M" as mega, right for R; capacitances never use M.
    return v


def _capacitance_attr(part: Dict[str, Any]) -> Optional[float]:
    return parse_value((part.get("attributes") or {}).get("Capacitance"))


def _attr(part: Dict[str, Any], name: str) -> str:
    return str((part.get("attributes") or {}).get(name) or "")


def _dielectric(part: Dict[str, Any]) -> str:
    tc = _attr(part, "Temperature Coefficient").upper()
    for key in ("C0G", "NP0", "X8R", "X7R", "X7S", "X6S", "X5R", "Y5V", "Z5U", "X7T", "X6T"):
        if key in tc:
            return "C0G" if key == "NP0" else key
    m = re.search(r"\b(C0G|NP0|X[5-8][RSTP]|Y5V|Z5U)\b", str(part.get("description") or ""))
    if m:
        return "C0G" if m.group(1).upper() == "NP0" else m.group(1).upper()
    return tc


def _close(a: Optional[float], b: Optional[float], rel: float = 1e-3) -> bool:
    if a is None or b is None:
        return False
    if a == b:
        return True
    return abs(a - b) <= rel * max(abs(a), abs(b))


# --------------------------------------------------------------------------- #
# Requirements
# --------------------------------------------------------------------------- #


def _match_any(patterns: Sequence[str], net: str) -> bool:
    from utils.net_voltage import base_name

    full, base = str(net).upper(), base_name(net).upper()
    for pat in patterns:
        p = str(pat).upper()
        if fnmatch.fnmatchcase(full, p) or fnmatch.fnmatchcase(base, p):
            return True
    return False


class Options:
    """Picking options; built by :func:`parse_options`."""

    strategy: str
    v_from_nets: bool
    c0g_below: float
    min_cap_v: float
    derating: float
    default_net_v: float
    ferrite_min_a: float
    min_stock: int
    audio_nets: List[str]
    net_voltages: Dict[str, float]
    boards: int
    extended_fee: float


def parse_options(params: Dict[str, Any]) -> Options:
    def num(key: str) -> float:
        raw = params.get(key, DEFAULTS[key])
        return float(DEFAULTS[key] if raw is None else raw)

    opts = Options()
    opts.strategy = str(params.get("strategy") or "basic-first").lower()
    opts.v_from_nets = bool(params.get("vMinFromNets", True))
    opts.c0g_below = num("c0gBelowPf") * 1e-12
    opts.min_cap_v = num("minCapVoltage")
    opts.derating = num("voltageDerating")
    opts.default_net_v = num("defaultNetVoltage")
    opts.ferrite_min_a = num("ferriteMinCurrentA")
    opts.min_stock = int(num("minStock"))
    opts.audio_nets = [str(p) for p in (params.get("audioNets") or [])]
    overrides = params.get("netVoltages") or {}
    opts.net_voltages = {str(k): float(v) for k, v in overrides.items()}
    opts.boards = max(1, int(params.get("boards", 1) or 1))
    opts.extended_fee = float(params.get("extendedFee", DEFAULT_EXTENDED_FEE))
    return opts


def build_need(part: Dict[str, Any], nets: Sequence[str], opts: Options) -> Dict[str, Any]:
    """What the catalog part must satisfy, or ``{"error": reason}``."""
    kind = part["kind"]
    value = str(part.get("value") or "").strip()
    fp = str(part.get("footprint") or "")
    if not value or value in ("~",):
        return {"error": "no value"}
    if kind == "capacitor_polarized":
        return {"error": "polarized capacitor: not a generic part, pick it by hand"}
    need: Dict[str, Any] = {"kind": kind, "notes": []}
    if kind in ("resistor", "capacitor", "ferrite", "inductor", "led"):
        pkg = chip_package(fp)
        if not pkg:
            return {"error": "footprint name has no chip size (0402/0603/...)"}
        need["package"] = pkg
    if kind == "resistor":
        target = _value_number(value, "R")
        if target is None:
            return {"error": f"cannot read a resistance from '{value}'"}
        need["subcats"] = [RES_SUB]
        need["value"] = target
        tol = _TOL_IN_VALUE.search(value)
        if tol:
            need["tolerance"] = float(tol.group(1))
    elif kind == "capacitor":
        target = _value_number(value, "F")
        if target is None or target <= 0 or target > 1e-2:
            return {"error": f"cannot read a capacitance from '{value}'"}
        need["subcats"] = [MLCC_SUB]
        need["value"] = target
        vmin = opts.min_cap_v
        explicit = _VOLT_IN_VALUE.search(value)
        if explicit:
            vmin = max(vmin, float(explicit.group(1)))
        if opts.v_from_nets and nets:
            across = max_voltage_across(nets, opts.net_voltages, opts.default_net_v)
            if across["volts"] is not None:
                derated = float(across["volts"]) * opts.derating
                if derated > vmin:
                    vmin = derated
                    need["notes"].append(f"{across['volts']:g} V on nets")
        need["vmin"] = round(vmin, 3)
        diel = _DIELECTRIC_IN_VALUE.search(value)
        if diel:
            d = diel.group(1).upper()
            need["dielectric"] = "C0G" if d == "NP0" else d
        if target <= opts.c0g_below + 1e-18:
            need["dielectric"] = "C0G"
            need["notes"].append("C0G (small cap)")
        elif opts.audio_nets and _audio_signal(nets, opts):
            need["dielectric"] = "C0G"
            need["notes"].append("C0G (audio net)")
        tol = _TOL_IN_VALUE.search(value)
        if tol:
            need["tolerance"] = float(tol.group(1))
    elif kind == "inductor":
        target = _value_number(value, "H")
        if target is None or target <= 0 or target > 1:
            return {"error": f"cannot read an inductance from '{value}'"}
        need["subcats"] = list(INDUCTOR_SUBS)
        need["value"] = target
        cur = _CURRENT_IN_VALUE.search(value)
        if cur:
            need["current"] = float(cur.group(1)) * (1e-3 if cur.group(2) else 1.0)
        else:
            need["notes"].append("no current in value: check the rating")
    elif kind == "ferrite":
        word = _first_word(value)
        if _MPN_LIKE.match(word) and not re.match(r"^\d", word):
            need.update({"subcats": [FERRITE_SUB], "mpn": word})
        else:
            imp = parse_value(word.split("@")[0].replace("Ω", "R"))
            need["subcats"] = [FERRITE_SUB]
            if imp:
                need["impedance"] = imp
            cur = _CURRENT_IN_VALUE.search(value)
            need["current"] = (
                float(cur.group(1)) * (1e-3 if cur.group(2) else 1.0) if cur else opts.ferrite_min_a
            )
    elif kind == "led":
        low = value.lower()
        color = next((c for c in _LED_COLORS if re.search(rf"(?<![a-z]){c}(?![a-z])", low)), None)
        if color is None:
            return {"error": f"no colour in value '{value}' (e.g. 'Red', 'LED_Green')"}
        need.update({"subcats": [LED_SUB], "color": color})
    elif kind in ("diode", "zener"):
        family = diode_package(fp)
        if not family:
            return {"error": "footprint name has no known diode package (SOD-123, SMA...)"}
        need["package"], need["_family"] = family
        word = _first_word(value)
        zener_v = None
        if kind == "zener":
            m = re.fullmatch(r"(\d+)V(\d+)|(\d+(?:\.\d+)?)V", word, re.I)
            if m:
                zener_v = float(f"{m.group(1)}.{m.group(2)}") if m.group(1) else float(m.group(3))
        if zener_v is not None:
            need.update({"subcats": [ZENER_SUB], "zenerV": zener_v})
        elif _MPN_LIKE.match(word):
            need.update({"subcats": list(DIODE_SUBS), "mpn": word})
        else:
            return {"error": f"diode value '{value}' is not a part number or zener voltage"}
    else:
        return {"error": "not a generic part"}
    return need


def _audio_signal(nets: Sequence[str], opts: Options) -> bool:
    """Is any of the part's nets an audio *signal* net (not ground, not a rail)?"""
    for net in nets:
        if is_ground(net) or net_voltage(net, opts.net_voltages) is not None:
            continue
        if _match_any(opts.audio_nets, net):
            return True
    return False


def need_key(need: Dict[str, Any]) -> str:
    return json.dumps(
        {k: v for k, v in need.items() if k not in ("notes", "_family")}, sort_keys=True
    )


def describe_need(need: Dict[str, Any]) -> str:
    bits = []
    kind = need.get("kind")
    if "value" in need:
        unit = {"resistor": "Ω", "capacitor": "F", "inductor": "H"}.get(kind, "")
        bits.append(_si(need["value"]) + unit)
    for key, fmt in (
        ("mpn", "{}"),
        ("color", "{}"),
        ("zenerV", "{:g}V zener"),
        ("impedance", "{:g}Ω"),
        ("package", "{}"),
        ("vmin", "≥{:g}V"),
        ("dielectric", "{}"),
        ("current", "≥{:g}A"),
        ("tolerance", "≤{:g}%"),
    ):
        if need.get(key) is not None:
            bits.append(fmt.format(need[key]))
    return " ".join(bits)


def _si(v: float) -> str:
    for mult, suffix in ((1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n")):
        if abs(v) >= mult * 0.999:
            return f"{v / mult:g}{suffix}"
    return f"{v / 1e-12:g}p"


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #


def matches(part: Dict[str, Any], need: Dict[str, Any], relaxed: bool = False) -> bool:
    """Does catalog *part* satisfy *need*? ``relaxed`` keeps only value and package."""
    kind = need["kind"]
    attrs = part.get("attributes") or {}
    fam = need.get("_family")
    if fam is not None and not fam.match(part.get("package") or ""):
        return False
    if kind == "resistor":
        if not _close(need["value"], parse_value(attrs.get("Resistance"))):
            return False
        if not relaxed and need.get("tolerance") is not None:
            tol = parse_value(str(attrs.get("Tolerance", "")).replace("%", ""))
            if tol is None or abs(tol) > need["tolerance"] + 1e-9:
                return False
        return True
    if kind == "capacitor":
        if not _close(need["value"], _capacitance_attr(part), rel=2e-3):
            return False
        diel = _dielectric(part)
        if diel in ("Y5V", "Z5U"):
            return False
        if relaxed:
            return True
        vr = parse_value(attrs.get("Voltage Rating"))
        if vr is None or vr < need["vmin"] - 1e-9:
            return False
        want = need.get("dielectric")
        if want == "C0G" and diel != "C0G":
            return False
        if want and want != "C0G":
            if _DIELECTRIC_RANK.get(diel, 0) < _DIELECTRIC_RANK.get(want, 0):
                return False
        if need.get("tolerance") is not None:
            tol = parse_value(str(attrs.get("Tolerance", "")).replace("%", ""))
            if tol is None or abs(tol) > need["tolerance"] + 1e-9:
                return False
        return True
    if kind == "inductor":
        if not _close(need["value"], parse_value(attrs.get("Inductance")), rel=2e-3):
            return False
        if not relaxed and need.get("current") is not None:
            cur = parse_value(attrs.get("Current Rating")) or parse_value(
                attrs.get("Current - Saturation(Isat)")
            )
            if cur is None or cur < need["current"] - 1e-9:
                return False
        return True
    if kind == "ferrite":
        if need.get("mpn"):
            return _mpn_match(need["mpn"], part.get("mfr") or "")
        if need.get("impedance") is not None:
            z = parse_value(str(attrs.get("Impedance @ Frequency", "")).split("@")[0])
            if not _close(need["impedance"], z, rel=0.01):
                return False
        if not relaxed and need.get("current") is not None:
            cur = parse_value(attrs.get("Current Rating"))
            if cur is None or cur < need["current"] - 1e-9:
                return False
        return True
    if kind == "led":
        color = (attrs.get("Illumination Color") or "").lower()
        if not color:
            color = (part.get("description") or "").lower()
        elif any(sep in color for sep in ("/", ",", "+", "&")):
            return False
        return re.search(rf"\b{need['color']}\b", color) is not None
    if kind in ("diode", "zener"):
        if need.get("zenerV") is not None:
            return _close(need["zenerV"], parse_value(attrs.get("Zener Voltage(Nom)")), rel=1e-3)
        return _mpn_match(need["mpn"], part.get("mfr") or "")
    return False


def _mpn_match(mpn: str, mfr: str) -> bool:
    if not mfr:
        return False
    return re.match(re.escape(mpn) + r"($|[-,\s/(_#])", mfr, re.I) is not None


def rank_key(part: Dict[str, Any], strategy: str, qty: int, fee: float) -> Tuple:
    lib = part["libraryType"]
    price = unit_price(part["prices"], qty)
    p = price if price is not None else math.inf
    if strategy == "cheapest":
        extra = 0.0 if lib in ("basic", "preferred") else fee
        return (p * qty + extra, -part["stock"])
    if strategy == "preferred":
        return (0 if lib in ("basic", "preferred") else 1, -part["stock"], p)
    return ({"basic": 0, "preferred": 1}.get(lib, 2), -part["stock"], p)


class Catalog:
    """Cached ``PartsDB.query`` per (subcategory, package)."""

    def __init__(self, db: PartsDB, min_stock: int):
        self.db = db
        self.min_stock = min_stock
        self._cache: Dict[Tuple[str, Optional[str]], List[Dict[str, Any]]] = {}

    def rows(self, sub: str, package: Optional[str]) -> List[Dict[str, Any]]:
        key = (sub, package)
        if key not in self._cache:
            self._cache[key] = self.db.query(sub, package, None, self.min_stock)
        return self._cache[key]

    def by_mpn(self, mpn: str) -> List[Dict[str, Any]]:
        """Rows whose manufacturer part number starts with *mpn* (one scan, cached)."""
        key = ("mpn:" + mpn.upper(), None)
        if key not in self._cache:
            db = self.db
            sql = f"{db._select()} WHERE ({db.present_sql}) AND ({db.c_mfr} LIKE ?)" + (
                " AND (stock >= ?)" if self.min_stock > 0 else ""
            )
            # _MPN_LIKE values hold no LIKE wildcards ('%', '_'), so no escaping.
            args: List[Any] = [mpn + "%"]
            if self.min_stock > 0:
                args.append(self.min_stock)
            self._cache[key] = [db._row(r) for r in db.conn.execute(sql, args)]
        return self._cache[key]

    def candidates(self, need: Dict[str, Any], relaxed: bool = False) -> List[Dict[str, Any]]:
        if need.get("mpn"):
            subs = set(need.get("subcats", []))
            return [
                p
                for p in self.by_mpn(need["mpn"])
                if (not subs or p.get("subcategory") in subs) and matches(p, need, relaxed)
            ]
        pkg = None if need.get("_family") is not None else need.get("package")
        out = []
        for sub in need.get("subcats", []):
            out.extend(p for p in self.rows(sub, pkg) if matches(p, need, relaxed))
        return out


def pick(
    catalog: Catalog, need: Dict[str, Any], opts: Options, qty: int
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(best part, closest relaxed part when there is no match)."""
    cands = catalog.candidates(need)
    if need.get("mpn"):
        exact = [c for c in cands if (c.get("mfr") or "").upper() == need["mpn"].upper()]
        cands = exact or cands
    if cands:
        cands.sort(key=lambda p: rank_key(p, opts.strategy, qty, opts.extended_fee))
        return cands[0], None
    relaxed = catalog.candidates(need, relaxed=True)
    relaxed.sort(key=lambda p: rank_key(p, opts.strategy, qty, opts.extended_fee))
    return None, (relaxed[0] if relaxed else None)


def _short(part: Dict[str, Any]) -> str:
    attrs = part.get("attributes") or {}
    keys = (
        "Resistance",
        "Capacitance",
        "Voltage Rating",
        "Temperature Coefficient",
        "Inductance",
        "Impedance @ Frequency",
        "Current Rating",
        "Illumination Color",
    )
    desc = " ".join(str(attrs[k]) for k in keys if attrs.get(k))
    return f"{part['lcsc']} {part.get('mfr', '')} {desc} {part['libraryType']}".strip()


# --------------------------------------------------------------------------- #
# Schematic side
# --------------------------------------------------------------------------- #


def load_part_nets(root: Any) -> Tuple[Optional[Dict[str, Set[str]]], Optional[str]]:
    """{ref: {net names}} from KiCad's own netlist, or (None, warning)."""
    from utils.kicad_cli import resolve_kicad_cli
    from utils.kicad_netlist import export_netlist

    cli = resolve_kicad_cli()
    if not cli:
        return None, "kicad-cli not found: net voltages unknown, defaults used"
    netlist = export_netlist(cli, str(root), timeout=120)
    if netlist is None:
        return None, "kicad-cli netlist export failed: net voltages unknown, defaults used"
    out: Dict[str, Set[str]] = {}
    for (ref, _pin), net in netlist.pad_nets.items():
        out.setdefault(ref, set()).add(net)
    return out, None


def _ref_selected(ref: str, patterns: Optional[List[str]]) -> bool:
    if not patterns:
        return True
    return any(ref == p or fnmatch.fnmatchcase(ref, p) for p in patterns)


def _natural(ref: str) -> Tuple:
    from commands.bom_tools import natural_key

    return natural_key(ref)


def assign_lcsc(params: Dict[str, Any]) -> Dict[str, Any]:
    """Pick LCSC numbers for generic parts and (unless dryRun) write them."""
    from commands.bom_tools import apply_property_map, collect_parts, resolve_root_schematic

    schematic = params.get("schematicPath") or params.get("projectPath")
    if not schematic:
        return {"success": False, "message": "schematicPath is required"}
    try:
        opts = parse_options(params)
    except (TypeError, ValueError, AttributeError) as exc:
        return {"success": False, "message": f"bad parameter: {exc}"}
    if opts.strategy not in STRATEGIES:
        return {
            "success": False,
            "message": f"strategy must be one of {', '.join(STRATEGIES)}",
        }
    dry_run = bool(params.get("dryRun", True))
    write = str(params.get("write") or "schematic").lower()
    if write not in ("schematic", "none"):
        return {"success": False, "message": "write must be 'schematic' or 'none'"}
    overwrite = bool(params.get("overwrite", False))
    include_dnp = bool(params.get("includeDnp", False))
    field = str(params.get("field") or "LCSC")
    refs_filter = params.get("refs")
    if isinstance(refs_filter, str):
        refs_filter = [r for r in re.split(r"[,\s]+", refs_filter) if r]
    limit = resolve_limit(params)

    try:
        root = resolve_root_schematic(str(schematic))
        parts = collect_parts(root)
    except (ValueError, FileNotFoundError, OSError, UnicodeDecodeError) as exc:
        return {"success": False, "message": str(exc)}

    warnings: List[str] = []
    skipped = {"hasLcsc": 0, "dnp": 0, "notGeneric": 0, "notSelected": 0}
    todo: List[Dict[str, Any]] = []
    for part in parts:
        if not _ref_selected(part["ref"], refs_filter):
            skipped["notSelected"] += 1
            continue
        kind = classify(part.get("lib_id", ""), part["ref"])
        if kind is None:
            skipped["notGeneric"] += 1
            continue
        if part.get("lcsc") and not overwrite:
            skipped["hasLcsc"] += 1
            continue
        if (part.get("dnp") or not part.get("in_bom", True)) and not include_dnp:
            skipped["dnp"] += 1
            continue
        todo.append(dict(part, kind=kind))

    part_nets: Dict[str, Set[str]] = {}
    if todo and opts.v_from_nets:
        loaded, warn = load_part_nets(root)
        if warn:
            warnings.append(warn)
        part_nets = loaded or {}

    try:
        db = PartsDB.open(params.get("dbPath"))
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        return {"success": False, "message": str(exc)}

    assignments: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    with db:
        catalog = Catalog(db, opts.min_stock)
        groups: Dict[str, Dict[str, Any]] = {}
        for part in todo:
            nets = sorted(part_nets.get(part["ref"], ()))
            need = build_need(part, nets, opts)
            if "error" in need:
                unresolved.append(
                    {
                        "ref": part["ref"],
                        "value": part.get("value", ""),
                        "footprint": part.get("footprint", ""),
                        "reason": need["error"],
                    }
                )
                continue
            group = groups.setdefault(need_key(need), {"need": need, "parts": []})
            group["parts"].append(part)
        for group in groups.values():
            need, members = group["need"], group["parts"]
            qty = len(members) * opts.boards
            best, closest = pick(catalog, need, opts, qty)
            if best is None:
                for part in members:
                    item = {
                        "ref": part["ref"],
                        "value": part.get("value", ""),
                        "footprint": part.get("footprint", ""),
                        "reason": f"no match for {describe_need(need)}",
                    }
                    if closest is not None:
                        item["closest"] = _short(closest)
                    unresolved.append(item)
                continue
            for part in members:
                entry = {
                    "ref": part["ref"],
                    "value": part.get("value", ""),
                    "lcsc": best["lcsc"],
                    "mfr": best.get("mfr", ""),
                    "library": best["libraryType"],
                    "category": CATEGORY_OF[part["kind"]],
                    "spec": describe_need(need),
                }
                if part.get("lcsc"):
                    entry["previous"] = part["lcsc"]
                    entry["changed"] = part["lcsc"].upper() != best["lcsc"].upper()
                if need.get("notes"):
                    entry["notes"] = need["notes"]
                assignments.append(entry)

    assignments.sort(key=lambda a: _natural(a["ref"]))
    unresolved.sort(key=lambda a: _natural(a["ref"]))

    by_lib = {"basic": 0, "preferred": 0, "extended": 0}
    by_cat: Dict[str, Dict[str, int]] = {}
    unique: Dict[str, Dict[str, Any]] = {}
    for a in assignments:
        by_lib[a["library"]] = by_lib.get(a["library"], 0) + 1
        cat = by_cat.setdefault(a["category"], {"assigned": 0})
        cat["assigned"] += 1
        cat[a["library"]] = cat.get(a["library"], 0) + 1
        u = unique.setdefault(
            a["lcsc"], {"lcsc": a["lcsc"], "mfr": a["mfr"], "library": a["library"], "refs": []}
        )
        u["refs"].append(a["ref"])
    kind_of = {p["ref"]: p["kind"] for p in todo}
    for u in unresolved:
        cat = by_cat.setdefault(CATEGORY_OF.get(kind_of.get(u["ref"], ""), "other"), {})
        cat["unresolved"] = cat.get("unresolved", 0) + 1
        cat.setdefault("assigned", 0)

    extended = [
        {"lcsc": u["lcsc"], "mfr": u["mfr"], "count": len(u["refs"]), "refs": u["refs"][:4]}
        for u in unique.values()
        if u["library"] == "extended"
    ]
    extended.sort(key=lambda e: -e["count"])

    written: Optional[Dict[str, Any]] = None
    will_write = write == "schematic" and not dry_run and assignments
    if will_write:
        rules = []
        by_lcsc: Dict[str, List[str]] = {}
        for a in assignments:
            by_lcsc.setdefault(a["lcsc"], []).append(a["ref"])
        for lcsc, refs in sorted(by_lcsc.items()):
            rules.append(
                {
                    "match": {"ref_regex": "|".join(re.escape(r) for r in refs)},
                    "set": {field: lcsc},
                }
            )
        result = apply_property_map({"schematicPath": str(root), "rules": rules, "dryRun": False})
        if not result.get("success"):
            return {
                "success": False,
                "message": f"Picked {len(assignments)} part(s) but writing failed: "
                f"{result.get('message')}",
            }
        written = {
            "changedParts": result.get("changedParts", 0),
            "sheetsChanged": result.get("sheetsChanged", []),
            "field": field,
        }

    verb = "Assigned" if will_write else "Would assign"
    message = (
        f"{verb} {len(assignments)} of {len(todo)} generic part(s) "
        f"({by_lib['basic']} basic, {by_lib['preferred']} preferred, "
        f"{by_lib['extended']} extended; {len(unique)} unique, "
        f"{len(extended)} extended unique); {len(unresolved)} unresolved"
    )
    if dry_run and write == "schematic":
        message += ". Dry run: pass dryRun=false to write the LCSC field"

    out: Dict[str, Any] = {
        "success": True,
        "message": message,
        "dryRun": dry_run,
        "database": db.describe()["path"],
        "counts": {
            "generic": len(todo),
            "assigned": len(assignments),
            **by_lib,
            "unresolved": len(unresolved),
            "uniqueParts": len(unique),
            "extendedUnique": len(extended),
            "estimatedLoadingFee": round(len(extended) * opts.extended_fee, 2),
            "skipped": skipped,
        },
        "byCategory": by_cat,
    }
    if limit is not None:
        # Summary replies: the fields needed to review a pick, not the catalog detail.
        keep = ("ref", "value", "lcsc", "library", "spec", "notes")
        shown = [
            {k: a[k] for k in keep if k in a}
            | ({"previous": a["previous"]} if a.get("changed") else {})
            for a in assignments
        ]
    else:
        shown = assignments
    out["counts"]["changedFromPrevious"] = sum(1 for a in assignments if a.get("changed"))
    out.update(summarize_items(shown, limit, key="assignments"))
    out.update(summarize_items(unresolved, limit, key="unresolved"))
    out.update(
        summarize_items(extended, None if limit is None else min(limit, 5), key="extendedParts")
    )
    if written is not None:
        out["written"] = written
    if warnings:
        out["warnings"] = warnings
    return out


# --------------------------------------------------------------------------- #
# suggest_divider
# --------------------------------------------------------------------------- #

_E_SERIES = {
    "E6": [1.0, 1.5, 2.2, 3.3, 4.7, 6.8],
    "E12": [1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2],
    "E24": [
        1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
        3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
    ],  # fmt: skip
}


_E96 = [
    1.00, 1.02, 1.05, 1.07, 1.10, 1.13, 1.15, 1.18, 1.21, 1.24, 1.27, 1.30,
    1.33, 1.37, 1.40, 1.43, 1.47, 1.50, 1.54, 1.58, 1.62, 1.65, 1.69, 1.74,
    1.78, 1.82, 1.87, 1.91, 1.96, 2.00, 2.05, 2.10, 2.15, 2.21, 2.26, 2.32,
    2.37, 2.43, 2.49, 2.55, 2.61, 2.67, 2.74, 2.80, 2.87, 2.94, 3.01, 3.09,
    3.16, 3.24, 3.32, 3.40, 3.48, 3.57, 3.65, 3.74, 3.83, 3.92, 4.02, 4.12,
    4.22, 4.32, 4.42, 4.53, 4.64, 4.75, 4.87, 4.99, 5.11, 5.23, 5.36, 5.49,
    5.62, 5.76, 5.90, 6.04, 6.19, 6.34, 6.49, 6.65, 6.81, 6.98, 7.15, 7.32,
    7.50, 7.68, 7.87, 8.06, 8.25, 8.45, 8.66, 8.87, 9.09, 9.31, 9.53, 9.76,
]  # fmt: skip


def series_values(name: str, lo: float, hi: float) -> List[float]:
    name = name.upper()
    base = _E96 if name == "E96" else _E_SERIES.get(name)
    if base is None:
        raise ValueError(f"series must be one of E6, E12, E24, E96 (got {name})")
    out = []
    decade = 1.0
    while decade <= hi * 10:
        for b in base:
            v = round(b * decade, 6)
            if lo <= v <= hi:
                out.append(v)
        decade *= 10
    return sorted(set(out))


def _parse_ohms(raw: Any, what: str) -> float:
    v = parse_value(raw) if isinstance(raw, str) else (float(raw) if raw is not None else None)
    if v is None or v <= 0:
        raise ValueError(f"{what}: cannot read a resistance from {raw!r}")
    return float(v)


def _target(params: Dict[str, Any]) -> Tuple[float, Dict[str, Any]]:
    """(bottom/(top+bottom), context) from ratio | vout+vref | vin+vout."""

    def f(key: str) -> Optional[float]:
        raw = params.get(key)
        if raw is None or raw == "":
            return None
        v = parse_value(raw)
        if v is None:
            raise ValueError(f"{key}: not a number: {raw!r}")
        return float(v)

    ratio, vout, vref, vin = f("ratio"), f("vout"), f("vref"), f("vin")
    if ratio is not None:
        if not 0 < ratio < 1:
            raise ValueError("ratio is Vout/Vin = Rbottom/(Rtop+Rbottom) and must be in (0, 1)")
        return ratio, {"mode": "ratio", "vin": vin}
    if vout is not None and vref is not None:
        if not 0 < vref < vout:
            raise ValueError("feedback divider needs 0 < vref < vout")
        return vref / vout, {"mode": "feedback", "vout": vout, "vref": vref}
    if vin is not None and vout is not None:
        if not 0 < vout < vin:
            raise ValueError("sense divider needs 0 < vout < vin")
        return vout / vin, {"mode": "sense", "vin": vin, "vout": vout}
    raise ValueError("give ratio, or vout + vref (feedback), or vin + vout (sense divider)")


def _catalog_values(
    db: PartsDB, package: str, basic_only: bool, tolerance: Optional[float], min_stock: int
) -> Dict[float, Dict[str, Any]]:
    rows = db.query(RES_SUB, package, "basic" if basic_only else None, min_stock)
    best: Dict[float, Dict[str, Any]] = {}
    for part in rows:
        attrs = part.get("attributes") or {}
        r = parse_value(attrs.get("Resistance"))
        if not r or r <= 0:
            continue
        tol = parse_value(str(attrs.get("Tolerance", "")).replace("%", ""))
        if tolerance is not None and (tol is None or abs(tol) > tolerance + 1e-9):
            continue
        key = round(r, 6)
        cur = best.get(key)
        rank = rank_key(part, "basic-first", 1, 0.0)
        if cur is None or rank < cur["_rank"]:
            best[key] = {
                "lcsc": part["lcsc"],
                "library": part["libraryType"],
                "tolerance": abs(tol) if tol is not None else None,
                "_rank": rank,
            }
    return best


def suggest_divider(params: Dict[str, Any]) -> Dict[str, Any]:
    """Rank resistor pairs (top, bottom) for a divider ratio."""
    try:
        target, ctx = _target(params)
        rng = params.get("rTotalRange") or [1e3, 1e6]
        if not isinstance(rng, (list, tuple)) or len(rng) != 2:
            raise ValueError("rTotalRange must be [min, max] (ohms, '10k' notation accepted)")
        r_lo, r_hi = _parse_ohms(rng[0], "rTotalRange[0]"), _parse_ohms(rng[1], "rTotalRange[1]")
        if r_lo > r_hi:
            r_lo, r_hi = r_hi, r_lo
        tol_raw = params.get("tolerance")
        tolerance = None
        if tol_raw not in (None, ""):
            tolerance = parse_value(str(tol_raw).replace("%", ""))
            if tolerance is None or tolerance < 0:
                raise ValueError(f"tolerance: not a percentage: {tol_raw!r}")
        max_results = max(1, min(int(params.get("maxResults", 5) or 5), 50))
    except (TypeError, ValueError) as exc:
        return {"success": False, "message": str(exc)}

    package = str(params.get("package") or "0402")
    basic_only = bool(params.get("basicOnly", True))
    series = params.get("series")
    min_stock = int(params.get("minStock", 100) or 0)
    warnings: List[str] = []
    source: Dict[str, Any]
    values: Dict[float, Dict[str, Any]] = {}

    if series:
        try:
            values = {v: {} for v in series_values(str(series), 1.0, 10e6)}
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        source = {"series": str(series).upper()}
    else:
        try:
            db = PartsDB.open(params.get("dbPath"))
        except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
            values = {v: {} for v in series_values("E24", 1.0, 10e6)}
            source = {"series": "E24"}
            warnings.append(f"No parts catalog ({exc}); used the E24 series instead")
        else:
            with db:
                values = _catalog_values(db, package, basic_only, tolerance, min_stock)
                source = {
                    "catalog": db.describe()["path"],
                    "package": package,
                    "library": "basic" if basic_only else "any",
                    "values": len(values),
                }
            if not values:
                return {
                    "success": False,
                    "message": f"No {'Basic ' if basic_only else ''}{package} resistors "
                    "in the catalog (try basicOnly=false, another package, or series='E24')",
                }

    tol_frac = (tolerance if tolerance is not None else 1.0) / 100.0
    vals = sorted(v for v in values if v > 0)
    found: List[Dict[str, Any]] = []
    for top in vals:
        for bot in vals:
            total = top + bot
            if total < r_lo or total > r_hi:
                continue
            ratio = bot / total
            err = (ratio - target) / target
            lo = bot * (1 - tol_frac) / (bot * (1 - tol_frac) + top * (1 + tol_frac))
            hi = bot * (1 + tol_frac) / (bot * (1 + tol_frac) + top * (1 - tol_frac))
            found.append(
                {
                    "top": top,
                    "bottom": bot,
                    "ratio": ratio,
                    "err": err,
                    "worst": (lo, hi),
                }
            )
    if not found:
        return {
            "success": False,
            "message": f"No pair with Rtop+Rbottom in [{_si(r_lo)}, {_si(r_hi)}] Ω",
            "source": source,
        }
    found.sort(key=lambda c: (round(abs(c["err"]), 9), c["top"] != c["bottom"], -c["top"]))

    results = []
    for c in found[:max_results]:
        item: Dict[str, Any] = {
            "rTop": _si(c["top"]),
            "rBottom": _si(c["bottom"]),
            "ratio": round(c["ratio"], 6),
            "errorPct": round(c["err"] * 100, 3),
            "rTotal": _si(c["top"] + c["bottom"]),
        }
        lo, hi = c["worst"]
        if ctx["mode"] == "feedback":
            item["vout"] = round(ctx["vref"] / c["ratio"], 4)
            item["voutRange"] = [round(ctx["vref"] / hi, 4), round(ctx["vref"] / lo, 4)]
            item["currentUa"] = round(ctx["vout"] / (c["top"] + c["bottom"]) * 1e6, 2)
        elif ctx.get("vin") is not None:
            item["vout"] = round(ctx["vin"] * c["ratio"], 4)
            item["voutRange"] = [round(ctx["vin"] * lo, 4), round(ctx["vin"] * hi, 4)]
            item["currentUa"] = round(ctx["vin"] / (c["top"] + c["bottom"]) * 1e6, 2)
        else:
            item["ratioRange"] = [round(lo, 6), round(hi, 6)]
        top_part, bot_part = values.get(c["top"]) or {}, values.get(c["bottom"]) or {}
        if top_part.get("lcsc"):
            item["lcscTop"] = top_part["lcsc"]
        if bot_part.get("lcsc"):
            item["lcscBottom"] = bot_part["lcsc"]
        results.append(item)

    best = results[0]
    message = (
        f"Best: Rtop {best['rTop']} / Rbottom {best['rBottom']} -> ratio {best['ratio']:.5f} "
        f"({best['errorPct']:+.3f}% vs target {target:.5f}) from {len(vals)} values"
    )
    out = {
        "success": True,
        "message": message,
        "target": {"ratio": round(target, 6), **{k: v for k, v in ctx.items() if v is not None}},
        "toleranceUsedPct": tol_frac * 100,
        "source": source,
        "pairsConsidered": len(found),
        "suggestions": results,
    }
    if warnings:
        out["warnings"] = warnings
    return out
