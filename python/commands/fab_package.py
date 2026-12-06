"""One-call fabrication package for JLCPCB (MCP_ISSUES F3).

``fab_package`` replaces the hand-run sequence of ``kicad-cli`` exports plus
``jlc_export.py``. In one call it produces, under ``outputDir``:

* ``gerbers/`` -- Gerbers (+ job file), Excellon drill files with separate
  PTH/NPTH and Gerber X2 drill maps, and ``<board>_gerbers_JLCPCB.zip``.
  Each run plots into a fresh staging folder, removes from ``gerbers/`` the
  files earlier runs of this tool wrote there (listed in
  ``gerbers/.fab_package_files.json``, plus the board's own ``<board>-*``
  plot files), then moves its own files in. The zip and ``counts`` hold only
  this run's files; anything else left in ``gerbers/`` is named in a warning,
  never zipped (MCP_ISSUES #50);
* ``<board>_BOM_JLCPCB.csv`` -- Comment, Designator, Footprint, LCSC Part #;
  one row per LCSC number (JLC's matcher keys on it);
* ``<board>_CPL_JLCPCB.csv`` -- Designator, Mid X, Mid Y, Layer, Rotation,
  from ``kicad-cli pcb export pos`` with the JLC rotation-correction table
  (configurable; not applied to footprints imported from EasyEDA, which are
  already in JLC orientation) and per-reference overrides, persisted in
  ``<project>.kicad_mcp.json`` and reused;
* ``<board>_HAND_SOLDER_parts.csv`` -- parts kept out of assembly but still
  orderable by LCSC number (every listed ref, DNP ones marked DNP);
* ``<board>_fab_report.json`` -- fee/stock report (``jlc_bom_report``), the
  final DRC/ERC summaries, the stored ``assert_connectivity`` sets, and the
  schematic/board parity. Cross-board nets (``expectedUnconnected`` /
  ``crossBoardNets``) and mechanical footprints are reported as accepted.

The design files are only read (the project's ``.kicad_mcp.json`` settings are
the one file written next to them). Exports plot the zone fills saved in the
board, and DRC checks those same saved fills (no refill), so the report
describes exactly what is being sent to the fab.

An explicit ``boardPath`` is always the board that is packaged, also when
``projectPath`` names a project with a board of its own (a panel of the
design, MCP_ISSUES #49); the schematic still comes from ``schematicPath`` or
the project. The reply's message starts with the board's file name.

Vias inside SMD pads (``utils.via_in_pad``, MCP_ISSUES #48) are counted
(``counts.viaInPad``, ``checks.viaInPad``) and warned about; they are not a
blocker.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

#: Rotation corrections for packages whose KiCad zero orientation differs from
#: JLCPCB's (the community table used by JLCKicadTools / kicad-jlcpcb-tools).
#: Patterns match the footprint name (no library prefix); first match wins.
#: These are starting points: always check the placement preview on the JLC
#: order page, and override per reference with ``rotationOverrides``.
DEFAULT_ROTATION_TABLE: List[Tuple[str, float]] = [
    (r"^SOT-223", 180),
    (r"^SOT-23", 180),
    (r"^SOT-353", 180),
    (r"^SOT-363", 180),
    (r"^SOT-89", 180),
    (r"^QFN-", 270),
    (r"^LQFP-", 270),
    (r"^TQFP-", 270),
    (r"^MSOP-", 270),
    (r"^TSSOP-", 270),
    (r"^HTSSOP-", 270),
    (r"^SSOP-", 270),
    (r"^VSSOP-", 270),
    (r"^DFN-", 270),
    (r"^SOIC-", 270),
    (r"^SOP-", 270),
    (r"^CP_Elec_", 180),
    (r"^R_Array_Convex_", 90),
    (r"^Bosch_LGA-", 90),
    (r"^PowerPAK_SO-8_Single", 270),
]

#: Per-LCSC-part corrections verified in JLC's placement preview (MCP_ISSUES #9, the
#: CD_Mainboard order): the right correction depends on the part, not the footprint name
#: (three SOT-23-6 parts on one board needed 0, 0 and +180). Each applies only on the
#: footprint it was checked on (regex on the footprint name); ``options.lcscRotationOverrides``
#: (the project's own table) and per-ref ``rotationOverrides`` win over it.
KNOWN_LCSC_ROTATIONS: Dict[str, Tuple[str, float, str]] = {
    "C7420330": (r"^D_SOD-123", 180, "B5819W: JLC's model puts pin 1 at the anode"),
    "C19077412": (r"^D_SOD-123", 180, "BZT52C15: JLC's model puts pin 1 at the anode"),
    "C205990": (r"^SOT-23-6", 0, "TPS22810DBVR: no SOT-23 correction"),
    # MCP_ISSUES #137 (BC_Player_v3 preview, 2026-12-04): the body was turned 90 deg
    # against the pads with no correction (the CD_Mainboard check of 2026-11 said 0).
    "C7519": (r"^SOT-23-6", -90, "USBLC6-2SC6: -90 (JLC preview 2026-12-04)"),
    "C131941": (r"^SOT-23-6", 180, "TPS22918DBVR: the SOT-23 +180"),
    "C42415655": (r"^QFN-80-1EP_10x10mm", 0, "RP2350B: no QFN correction"),
    # MCP_ISSUES #137: pin-1 dot 90 deg away from pad 1 in JLC's preview. TI-named
    # footprints (Texas_RTW_..., Texas_RHB..., WSON-12) match no footprint-table rule.
    "C130451": (r"WQFN-24", -90, "BQ25890RTWR: -90 (JLC preview 2026-12-04)"),
    "C471871": (r"VQFN-32", -90, "PCM5242RHBR: -90 (JLC preview 2026-12-04)"),
    "C140577": (r"HTQFP-64", -90, "TUSB9261: -90 (JLC preview 2026-12-04)"),
    "C128396": (r"UQFN-10", -90, "TS3USB221A: -90 (JLC preview 2026-12-04)"),
    "C473398": (r"WSON-12", -90, "LM27762: -90 (JLC preview 2026-12-04)"),
    # The footprint table's "^QFN-" +270 turned this one wrong: JLC's model needs none.
    "C506251": (r"QFN-48", 0, "IS31FL3733: no QFN correction (JLC preview 2026-12-04)"),
}

_GERBER_EXT = re.compile(r"\.(g[a-z0-9]{1,3}|gbrjob|drl|gbr)$", re.I)
#: The files the last run wrote into ``gerbers/`` (removed by the next run, #50).
GERBER_MANIFEST = ".fab_package_files.json"
_DEFAULT_TIMEOUT = 600


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _refs(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(r).strip() for r in raw if str(r).strip()]
    if isinstance(raw, str):
        return [r.strip() for r in re.split(r"[,\s;]+", raw) if r.strip()]
    return []


def _run(cmd: List[str], timeout: int) -> subprocess.CompletedProcess:
    logger.info("fab_package: " + " ".join(cmd))
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=windows_no_console_flags(),
    )


def _cli_error(step: str, proc: subprocess.CompletedProcess) -> str:
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
    return f"{step} failed (exit {proc.returncode}): {' | '.join(detail)}"


def copper_layers(board_text: str) -> List[str]:
    """Canonical copper layer names of a .kicad_pcb, front to back."""
    m = re.search(r"\(layers\b(.*?)\n\s*\)", board_text, re.S)
    names = (
        re.findall(r'\(\s*\d+\s+"([^"]+\.Cu)"\s+(?:signal|power|mixed|jumper)', m.group(1))
        if m
        else []
    )
    if not names:
        return ["F.Cu", "B.Cu"]
    inner = sorted(
        [n for n in names if n.startswith("In")], key=lambda n: int(re.sub(r"\D", "", n) or 0)
    )
    out = [n for n in ("F.Cu",) if n in names] + inner + [n for n in ("B.Cu",) if n in names]
    return out


def rotation_rules(spec: Any) -> List[Tuple[re.Pattern, float]]:
    if spec in (None, "default", True):
        table = DEFAULT_ROTATION_TABLE
    elif spec in ("none", False):
        table = []
    elif isinstance(spec, list):
        table = []
        for i, item in enumerate(spec):
            if not isinstance(item, dict) or "pattern" not in item:
                raise ValueError(f"rotationTable[{i}] must be {{pattern, degrees}}")
            table.append((str(item["pattern"]), float(item.get("degrees", 0))))
    else:
        raise ValueError("rotationTable must be 'default', 'none' or a list of {pattern, degrees}")
    return [(re.compile(p), float(d)) for p, d in table]


def _sort_key(ref: str):
    m = re.match(r"([^\d]*)(\d*)(.*)", ref)
    prefix, num, rest = m.groups() if m else (ref, "", "")
    return (prefix, int(num) if num else -1, rest)


# --------------------------------------------------------------------------- #
# Netlist -> parts
# --------------------------------------------------------------------------- #


def parse_netlist_parts(xml_text: str) -> List[Dict[str, Any]]:
    """Components of a kicadxml netlist with the fields a BOM needs."""
    from commands.bom_tools import is_lcsc_field

    root = ET.fromstring(xml_text)
    parts = []
    for comp in root.findall("./components/comp"):
        ref = comp.get("ref", "")
        fields = {f.get("name"): (f.text or "") for f in comp.iter("field")}
        props = {p.get("name"): p.get("value", "") for p in comp.findall("property")}
        lcsc = ""
        for name, val in list(fields.items()) + list(props.items()):
            if name and is_lcsc_field(name) and val.strip():
                lcsc = val.strip()
                break
        parts.append(
            {
                "ref": ref,
                "value": comp.findtext("value") or "",
                "footprint": comp.findtext("footprint") or "",
                "lcsc": lcsc,
                "dnp": "dnp" in props,
                "in_bom": "exclude_from_bom" not in props,
                "on_board": "exclude_from_board" not in props,
            }
        )
    return parts


def export_netlist_xml(cli: str, root_sch: Path, timeout: int) -> str:
    fd, tmp = tempfile.mkstemp(suffix=".xml", prefix="kicad_mcp_fab_")
    os.close(fd)
    try:
        proc = _run(
            [
                cli,
                "sch",
                "export",
                "netlist",
                "--format",
                "kicadxml",
                "--output",
                tmp,
                str(root_sch),
            ],
            timeout,
        )
        if proc.returncode != 0 or not os.path.getsize(tmp):
            raise RuntimeError(_cli_error("netlist export", proc))
        return Path(tmp).read_text(encoding="utf-8")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# BOM / CPL / hand-solder
# --------------------------------------------------------------------------- #


def _group_key(lcsc: str, value: str, fp: str) -> str:
    """BOM grouping key: the LCSC number alone when there is one (MCP_ISSUES Part 3 #7).

    JLC's BOM matcher keys on the LCSC number; the same number split over rows
    ("100nF" vs "100nF50V", two footprint variants) shows the extra rows with
    quantity 0 and they are not placed. Parts without an LCSC number keep the
    (value, footprint) grouping.
    """
    lcsc = (lcsc or "").strip().upper()
    if lcsc and lcsc != "DNP":
        return lcsc
    return f"\x00{value}\x00{fp}"


def _add_to_group(
    groups: Dict[str, Dict[str, Any]], key: str, part: Dict[str, Any], fp: str, **extra: Any
) -> None:
    g = groups.setdefault(
        key,
        {
            "lcsc": (part.get("lcsc") or "").strip().upper(),
            "refs": [],
            "values": [],
            "footprints": [],
            "_seen": [],
            **extra,
        },
    )
    g["refs"].append(part["ref"])
    g["_seen"].append((part["value"], fp))
    if part["value"] not in g["values"]:
        g["values"].append(part["value"])
    if fp not in g["footprints"]:
        g["footprints"].append(fp)


def _finish_groups(groups: Dict[str, Dict[str, Any]]) -> None:
    """Sort refs and pick the most common value/footprint as the row's Comment/Footprint."""
    from collections import Counter

    for g in groups.values():
        g["refs"].sort(key=_sort_key)
        seen = g.pop("_seen", [])
        g["value"] = Counter(v for v, _ in seen).most_common(1)[0][0] if seen else ""
        g["footprint"] = Counter(f for _, f in seen).most_common(1)[0][0] if seen else ""


def plan_assembly(
    parts: List[Dict[str, Any]], hand: List[str], excluded: List[str]
) -> Dict[str, Any]:
    """Split parts into assembled BOM groups, hand-solder groups and leftovers.

    ``groups`` / ``handGroups``: ``{key: {lcsc, value, footprint, refs, values,
    footprints}}`` keyed by LCSC number (see ``_group_key``). A ref named in
    ``hand`` always lands in a hand-solder group, also when it is DNP or excluded
    from the BOM (``dnp`` / ``notInBom`` flags on its group), so the hand-solder
    list is exactly what was asked for (MCP_ISSUES Part 4 #28).
    """
    hand_set, excl_set = set(hand), set(excluded)
    groups: Dict[str, Dict[str, Any]] = {}
    hand_groups: Dict[str, Dict[str, Any]] = {}
    placed: List[str] = []
    missing_lcsc, dnp, not_in_bom = [], [], []
    hand_dnp: List[str] = []
    for p in parts:
        ref = p["ref"]
        fp = p["footprint"].split(":")[-1]
        is_dnp = bool(p["dnp"] or (p["lcsc"] or "").upper() == "DNP")
        if ref in hand_set:
            key = _group_key(p["lcsc"], p["value"], fp)
            flags = {"dnp": is_dnp, "notInBom": not p["in_bom"]}
            key += "".join(f"\x01{k}" for k, v in flags.items() if v)
            _add_to_group(hand_groups, key, p, fp, **flags)
            if is_dnp:
                dnp.append(ref)
                hand_dnp.append(ref)
            elif not p["in_bom"]:
                not_in_bom.append(ref)
            continue
        if is_dnp:
            dnp.append(ref)
            continue
        if not p["in_bom"]:
            not_in_bom.append(ref)
            continue
        if ref in excl_set:
            continue
        if not p["lcsc"]:
            missing_lcsc.append({"ref": ref, "value": p["value"], "footprint": fp})
            continue
        _add_to_group(groups, _group_key(p["lcsc"], p["value"], fp), p, fp)
        placed.append(ref)
    _finish_groups(groups)
    _finish_groups(hand_groups)
    known = {p["ref"] for p in parts}
    conflicts = [
        {
            "lcsc": g["lcsc"],
            "values": g["values"],
            "footprints": g["footprints"],
            "refs": g["refs"][:20],
        }
        for g in groups.values()
        if g["lcsc"] and (len(g["values"]) > 1 or len(g["footprints"]) > 1)
    ]
    return {
        "groups": groups,
        "handGroups": hand_groups,
        "placed": placed,
        "missingLcsc": missing_lcsc,
        "dnp": sorted(dnp, key=_sort_key),
        "notInBom": sorted(not_in_bom, key=_sort_key),
        "handSolderDnp": sorted(hand_dnp, key=_sort_key),
        "unknownRefs": sorted((hand_set | excl_set) - known, key=_sort_key),
        "unknownHandSolder": sorted(hand_set - known, key=_sort_key),
        "lcscConflicts": conflicts,
    }


def bom_rows(plan: Dict[str, Any]) -> List[List[Any]]:
    """JLC BOM rows: Comment, Designator, Footprint, LCSC Part # (one row per LCSC number)."""
    rows = [
        [g["value"], ",".join(g["refs"]), g["footprint"], g["lcsc"]]
        for g in plan["groups"].values()
    ]
    rows.sort(key=lambda r: _sort_key(r[1].split(",")[0]))
    return rows


def hand_rows(plan: Dict[str, Any]) -> List[List[Any]]:
    """Hand-solder rows: Comment, Designator, Footprint, LCSC Part #, Qty per board, Note."""
    rows = []
    for g in plan["handGroups"].values():
        note = []
        if g.get("dnp"):
            note.append("DNP (not fitted in this variant)")
        if g.get("notInBom"):
            note.append("excluded from BOM in the schematic")
        rows.append(
            [
                g["value"],
                ",".join(g["refs"]),
                g["footprint"],
                g["lcsc"],
                len(g["refs"]),
                "; ".join(note),
            ]
        )
    rows.sort(key=lambda r: _sort_key(r[1].split(",")[0]))
    return rows


def write_csv(path: Path, header: List[str], rows: List[List[Any]]) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    w.writerows(rows)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(buf.getvalue())
    os.replace(tmp, path)


def build_cpl(
    pos_csv: str,
    placed: List[str],
    rules: List[Tuple[re.Pattern, float]],
    overrides: Dict[str, float],
    easyeda: Optional[Dict[str, str]] = None,
    lcsc_by_ref: Optional[Dict[str, str]] = None,
    lcsc_overrides: Optional[Dict[str, float]] = None,
    known: Optional[Dict[str, Tuple[str, float, str]]] = None,
    polarity: Optional[Dict[str, float]] = None,
) -> Tuple[List[List[str]], List[Dict[str, Any]], List[str]]:
    """CPL rows for *placed* refs, the corrections applied, and refs absent from pos.

    The correction of a ref, first that applies (``rule`` in the corrections list):

    1. *overrides* ``{ref: deg}`` (``"override"``);
    2. *lcsc_overrides* ``{LCSC: deg}``, the project's per-part table, for the ref's LCSC
       number in *lcsc_by_ref* (``"lcsc C123"``);
    3. *easyeda*: ``{ref: why}`` of footprints that came from EasyEDA/LCSC. Their zero
       orientation already is JLC's: no correction;
    4. *known* ``{LCSC: (footprint regex, deg, note)}`` (``KNOWN_LCSC_ROTATIONS``) when the
       footprint matches (``"known C123"``);
    5. *polarity* ``{ref: deg}`` derived from EasyEDA symbol pin names (``"easyeda polarity"``);
    6. the footprint-name table *rules*.
    """
    wanted = set(placed)
    easyeda = easyeda or {}
    lcsc_by_ref = lcsc_by_ref or {}
    lcsc_overrides = {k.upper(): v for k, v in (lcsc_overrides or {}).items()}
    known = known or {}
    polarity = polarity or {}
    rows: List[List[str]] = []
    corrections: List[Dict[str, Any]] = []
    seen = set()
    for row in csv.DictReader(io.StringIO(pos_csv)):
        ref = row.get("Ref", "")
        if ref not in wanted:
            continue
        seen.add(ref)
        side = "Top" if row.get("Side", "").lower().startswith("top") else "Bottom"
        rot = float(row.get("Rot", "0") or 0)
        package = row.get("Package", "")
        delta = 0.0
        source = None
        lcsc = (lcsc_by_ref.get(ref) or "").strip().upper()
        hit = known.get(lcsc)
        if ref in overrides:
            delta, source = float(overrides[ref]), "override"
        elif lcsc and lcsc in lcsc_overrides:
            delta, source = float(lcsc_overrides[lcsc]), f"lcsc {lcsc}"
        elif ref in easyeda:
            delta, source = 0.0, None
        elif hit and re.search(hit[0], package):
            delta, source = float(hit[1]), f"known {lcsc}"
        elif ref in polarity:
            delta, source = float(polarity[ref]), "easyeda polarity"
        else:
            for rx, deg in rules:
                if rx.search(package):
                    delta, source = deg, rx.pattern
                    break
        if delta:
            new = (rot - delta) % 360 if side == "Bottom" else (rot + delta) % 360
            corrections.append(
                {
                    "ref": ref,
                    "package": package,
                    "side": side,
                    "kicad": rot,
                    "jlc": new,
                    "rule": source,
                }
            )
            rot = new
        rows.append([ref, row["PosX"] + "mm", row["PosY"] + "mm", side, f"{rot:.6f}"])
    rows.sort(key=lambda r: _sort_key(r[0]))
    return rows, corrections, sorted(wanted - seen, key=_sort_key)


#: Packages whose pin 1 / orientation JLC gets wrong often enough that every one
#: is worth a look in the placement preview (MCP_ISSUES Part 3 #9b).
_VERIFY_MULTIPIN = re.compile(r"QFN|DFN|(?<![A-Z])SON|BGA|QFP|LGA|CSP|(^|[_\-])PQFN|PowerPAK", re.I)
#: Two-pad footprints that are polarised (diodes, LEDs, polarised caps).
_POLAR_FP = re.compile(
    r"^(CP_|C_Elec|.*Tantal|.*Polar|D_|LED|SOD-|SMA|SMB|SMC|DO-2|MiniMELF|MELF|.*_Pol)", re.I
)
#: Plain chip inductors (L_0603_1608Metric): symmetric, unmarked.
_CHIP_L = re.compile(r"^L_\d{4}_\d{4}Metric", re.I)


def rotation_verify_list(
    placed: List[str],
    pos_csv: str,
    board_fps: Optional[Dict[str, Dict[str, Any]]] = None,
    corrections: Optional[List[Dict[str, Any]]] = None,
    suggestions: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Assembled parts whose orientation should be checked in JLC's placement preview.

    Every QFN/DFN/SON/BGA/QFP/LGA package, and every polarised two-pin part:
    diodes and LEDs (``D``/``LED`` refs or footprints), polarised capacitors
    (CP_/tantalum/electrolytic footprints) and marked (non-chip) inductors. Also every
    part the footprint-name table turned (*corrections* whose rule is a table pattern):
    the right correction depends on the LCSC part (MCP_ISSUES #9: three SOT-23-6 parts
    on one board needed 0, 0 and +180). A listed part carries the correction applied
    (``applied``: degrees and rule) and, from *suggestions*, an EasyEDA polarity hint
    (``suggest``, ``why``).
    """
    wanted = set(placed)
    board_fps = board_fps or {}
    suggestions = suggestions or {}
    applied = {c["ref"]: c for c in corrections or []}
    out = []
    for row in csv.DictReader(io.StringIO(pos_csv)):
        ref = row.get("Ref", "")
        if ref not in wanted:
            continue
        package = row.get("Package", "")
        fp = board_fps.get(ref) or {}
        pad_numbers = {p["number"] for p in fp.get("pads", []) if p["number"]}
        two_pin = len(pad_numbers) == 2 if pad_numbers else None
        prefix = re.match(r"[A-Za-z]*", ref).group(0).upper()
        reason = None
        if _VERIFY_MULTIPIN.search(package):
            reason = "multi-pin package (QFN/DFN/BGA/QFP/LGA): check pin 1"
        elif two_pin is not False:
            if prefix in ("D", "LED") or re.match(r"^(D_|LED)", package, re.I):
                reason = "polarised 2-pin (diode/LED): check the cathode mark"
            elif _POLAR_FP.match(package) and prefix in ("C", "CP", "D", "LED", ""):
                reason = "polarised 2-pin capacitor: check the polarity mark"
            elif prefix == "L" and two_pin and not _CHIP_L.match(package):
                reason = "marked inductor: check the dot/start mark"
        corr = applied.get(ref)
        if reason is None and corr and _is_table_rule(corr.get("rule")):
            reason = "rotation from the footprint-name table: JLC's model differs per part"
        if reason:
            item: Dict[str, Any] = {"ref": ref, "package": package, "reason": reason}
            if corr:
                item["applied"] = {
                    "degrees": round((corr["jlc"] - corr["kicad"]) % 360, 3),
                    "rule": corr.get("rule"),
                }
            if ref in suggestions:
                item.update(suggestions[ref])
            out.append(item)
    out.sort(key=lambda r: _sort_key(r["ref"]))
    return out


def _is_table_rule(rule: Any) -> bool:
    """A correction rule that is a footprint-name pattern (not a per-ref/per-part one)."""
    return isinstance(rule, str) and not (
        rule == "override" or rule.startswith(("lcsc ", "known ", "easyeda "))
    )


#: EasyEDA symbol pin names of a diode's cathode / a polarised capacitor's + pin.
_CATHODE_NAMES = {"K", "C", "KA", "CATHODE", "KATHODE", "-", "NEG"}
_PLUS_NAMES = {"+", "POS", "PLUS", "A+", "ANODE+"}
_DIODE_FP = re.compile(r"^(D_|LED|SOD-|SMA|SMB|SMC|DO-2|MiniMELF|MELF)", re.I)
_POLAR_CAP_FP = re.compile(r"^(CP_|C_Elec|.*Tantal|.*Polar)", re.I)


def easyeda_polarity(
    placed: List[str],
    pos_csv: str,
    lcsc_by_ref: Dict[str, str],
    easyeda: Optional[Dict[str, str]] = None,
    load: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """``{ref: {suggest: 180, why}}`` for polarised 2-pin parts whose JLC model is likely
    turned 180 deg against KiCad's footprint (MCP_ISSUES #9/#10).

    KiCad's diode/LED footprints put the cathode on pad 1, its polarised capacitors the
    + terminal. When the part's EasyEDA symbol (from the local EasyEDA cache only, never
    the network) numbers that pin 2, JLC's model (EasyEDA's land pattern) has pin 1 at the
    other end: C7420330 (B5819W) and C19077412 needed +180 in the CD_Mainboard preview.
    Footprints imported from EasyEDA are skipped (already in JLC orientation).
    """
    from commands.easyeda_symbol import symbol_pin_names

    load = load or _cached_easyeda
    easyeda = easyeda or {}
    wanted = set(placed)
    out: Dict[str, Dict[str, Any]] = {}
    for row in csv.DictReader(io.StringIO(pos_csv)):
        ref = row.get("Ref", "")
        lcsc = (lcsc_by_ref.get(ref) or "").strip().upper()
        if ref not in wanted or ref in easyeda or not lcsc:
            continue
        package = row.get("Package", "")
        if _DIODE_FP.match(package):
            role, names = "cathode", _CATHODE_NAMES
        elif _POLAR_CAP_FP.match(package):
            role, names = "+ pin", _PLUS_NAMES
        else:
            continue
        result = load(lcsc)
        if not result:
            continue
        try:
            pins = symbol_pin_names(result)
        except Exception:  # pragma: no cover - a malformed cache entry is skipped
            continue
        if len(pins) != 2:
            continue
        numbers = [n for n, name in pins.items() if str(name).strip().upper() in names]
        if numbers == ["2"]:
            out[ref] = {
                "suggest": 180.0,
                "why": (
                    f"the EasyEDA symbol of {lcsc} numbers the {role} pin 2; KiCad's {package} "
                    "has it on pad 1, so JLC's model is likely turned 180 deg"
                ),
            }
    return out


def _cached_easyeda(lcsc: str) -> Optional[Dict[str, Any]]:
    """A part's EasyEDA answer from the local cache, or None (no network)."""
    from commands import easyeda_import as ee

    path = ee.cache_dir() / f"{lcsc}.json"
    try:
        return ee.validate_payload(json.loads(path.read_text(encoding="utf-8")), lcsc)
    except (OSError, ValueError, ee.EasyEdaError):
        return None


def easyeda_refs(board_fps: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """``{ref: why}`` of footprints that came from EasyEDA (already in JLC orientation)."""
    from commands.easyeda_import import easyeda_origin

    out = {}
    for ref, fp in board_fps.items():
        why = easyeda_origin(fp)
        if why:
            out[ref] = why
    return out


def mechanical_refs(
    board_fps: Dict[str, Dict[str, Any]], ignore_prefixes: Optional[List[str]] = None
) -> List[str]:
    """Board footprints that are mechanical: ``exclude_from_bom`` AND
    ``exclude_from_pos_files`` (holes, mouse bites, fiducials, logos), plus refs
    whose letter prefix is in *ignore_prefixes* (``["H", "MB"]``)."""
    prefixes = {p.upper() for p in ignore_prefixes or []}
    out = []
    for ref, fp in board_fps.items():
        attrs = set(fp.get("attrs") or [])
        prefix = re.match(r"[A-Za-z_]*", ref).group(0).upper()
        if {"exclude_from_bom", "exclude_from_pos_files"} <= attrs or (
            prefix and prefix in prefixes
        ):
            out.append(ref)
    return sorted(out, key=_sort_key)


def cross_board_nets(
    spec: Any, board_fps: Dict[str, Dict[str, Any]]
) -> Tuple[List[str], List[str]]:
    """(net patterns, warnings) from ``expectedUnconnected`` / ``crossBoardNets`` items.

    An item is a net name or glob (``"/SDA"``, ``"/RIBBON_*"``), or a list of
    connector refs (``["J701", "J801"]``): every net that reaches a pad of at least
    two of those connectors is taken (the nets a ribbon cable joins).
    """
    patterns: List[str] = []
    warnings: List[str] = []
    for item in spec or []:
        if isinstance(item, str) and item.strip():
            patterns.append(item.strip())
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            refs = [str(r) for r in item]
            missing = [r for r in refs if r not in board_fps]
            if missing:
                warnings.append(f"crossBoardNets: {', '.join(missing)} not on the board")
            seen: Dict[str, set] = {}
            for r in refs:
                for pad in (board_fps.get(r) or {}).get("pads", []):
                    if pad["net"] and not pad["net"].startswith("unconnected-"):
                        seen.setdefault(pad["net"], set()).add(r)
            nets = sorted(n for n, rs in seen.items() if len(rs) >= 2)
            if not nets and not missing:
                warnings.append(f"crossBoardNets: {'/'.join(refs)} share no net")
            patterns += nets
        elif isinstance(item, dict) and item.get("connectors"):
            p, w = cross_board_nets([item["connectors"]], board_fps)
            patterns += p
            warnings += w
    return sorted(set(patterns)), warnings


_ITEM_NET = re.compile(r"\[([^\]]*)\]")


def accept_violation(
    v: Dict[str, Any], net_patterns: List[str], mechanical: List[str]
) -> Optional[str]:
    """Why a DRC violation is accepted (not a blocker), or None.

    * ``unconnected_items`` whose every item is on an expected-unconnected /
      cross-board net -> ``"cross-board net"``;
    * ``schematic_parity`` findings that only name mechanical footprints ->
      ``"mechanical footprint"``.
    """
    from utils.standards_profile import net_matches_any

    texts = [it.get("description", "") for it in v.get("items") or []] or [v.get("message", "")]
    if v.get("category") == "unconnected_items" and net_patterns:
        nets = [m for t in texts for m in _ITEM_NET.findall(t)]
        if nets and len(nets) >= len(texts) and all(net_matches_any(n, net_patterns) for n in nets):
            return "cross-board net"
    if v.get("category") == "schematic_parity" and mechanical:
        rx = re.compile(r"(?<![\w.])(" + "|".join(re.escape(r) for r in mechanical) + r")(?![\w.])")
        if all(rx.search(t) for t in texts):
            return "mechanical footprint"
    return None


#: Key of the per-project persisted fab settings in ``<project>.kicad_mcp.json``.
SETTINGS_ROTATION_KEY = "jlcRotationOverrides"
#: The project's per-LCSC-part rotation table (``options.lcscRotationOverrides``, #9).
SETTINGS_LCSC_ROTATION_KEY = "jlcLcscRotationOverrides"
SETTINGS_FAB_KEY = "fabPackage"
_PERSISTED_FAB_OPTIONS = (
    "expectedUnconnected",
    "crossBoardNets",
    "parityIgnorePrefixes",
    # Wishlist #25: the order options, so a rebuild never silently changes the BOM/CPL.
    "handSolder",
    "excludeFromAssembly",
    "boards",
    "offBoardItems",
)


def merged_settings(
    board: Path, opts: Dict[str, Any], persist: bool
) -> Tuple[Dict[str, float], Dict[str, Any], Optional[str], List[str]]:
    """(rotation overrides, fab options, settings file written or None, errors).

    Overrides stored in ``<project>.kicad_mcp.json`` (``jlcRotationOverrides``) are
    reused on every run; ``options.rotationOverrides`` adds to them (a ``null``
    value removes a stored one) and, with *persist*, is saved back. The same goes
    for ``expectedUnconnected`` / ``crossBoardNets`` / ``parityIgnorePrefixes``
    (stored under ``fabPackage``; a given list replaces the stored one).
    """
    from utils import mcp_project_settings

    stored = mcp_project_settings.load(str(board))
    errors: List[str] = []
    rot_raw = stored.get(SETTINGS_ROTATION_KEY) or {}
    overrides: Dict[str, float] = {}
    if isinstance(rot_raw, dict):
        for k, v in rot_raw.items():
            try:
                overrides[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    given = opts.get("rotationOverrides")
    changed = False
    if given is not None:
        if not isinstance(given, dict):
            errors.append("rotationOverrides must be {ref: degrees}")
        else:
            for k, v in given.items():
                if v is None:
                    changed |= overrides.pop(str(k), None) is not None
                    continue
                try:
                    val = float(v)
                except (TypeError, ValueError):
                    errors.append("rotationOverrides must be {ref: degrees}")
                    break
                changed |= overrides.get(str(k)) != val
                overrides[str(k)] = val
    lcsc_overrides, lcsc_changed = _merge_degrees(
        stored.get(SETTINGS_LCSC_ROTATION_KEY), opts.get("lcscRotationOverrides"), errors, True
    )
    changed |= lcsc_changed
    fab_stored = (
        stored.get(SETTINGS_FAB_KEY) if isinstance(stored.get(SETTINGS_FAB_KEY), dict) else {}
    )
    fab_opts = dict(fab_stored)
    reused = []
    for key in _PERSISTED_FAB_OPTIONS:
        if opts.get(key) is not None:
            if fab_opts.get(key) != opts[key]:
                changed = True
            fab_opts[key] = opts[key]
        elif fab_stored.get(key) not in (None, [], ""):
            reused.append(key)
    fab_opts["_reused"] = reused
    written = None
    if persist and changed and not errors:
        data = mcp_project_settings.load(str(board))
        data[SETTINGS_ROTATION_KEY] = {k: overrides[k] for k in sorted(overrides, key=_sort_key)}
        if lcsc_overrides or SETTINGS_LCSC_ROTATION_KEY in data:
            data[SETTINGS_LCSC_ROTATION_KEY] = {
                k: lcsc_overrides[k] for k in sorted(lcsc_overrides, key=_sort_key)
            }
        saved = {k: v for k, v in fab_opts.items() if not k.startswith("_")}
        if saved:
            data[SETTINGS_FAB_KEY] = saved
        try:
            written = mcp_project_settings.save(str(board), data)
        except OSError as exc:
            errors.append(f"could not save project settings: {exc}")
    if lcsc_overrides:
        fab_opts = dict(fab_opts, lcscRotationOverrides=lcsc_overrides)
    return overrides, fab_opts, written, errors


def _merge_degrees(
    stored: Any, given: Any, errors: List[str], upper: bool = False
) -> Tuple[Dict[str, float], bool]:
    """Stored ``{key: degrees}`` merged with *given* (a ``null`` value removes a key);
    (merged, changed). Keys upper-cased with *upper* (LCSC numbers)."""
    out: Dict[str, float] = {}
    if isinstance(stored, dict):
        for k, v in stored.items():
            try:
                out[str(k).upper() if upper else str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    changed = False
    if given is None:
        return out, False
    if not isinstance(given, dict):
        errors.append("lcscRotationOverrides must be {LCSC: degrees}")
        return out, False
    for k, v in given.items():
        key = str(k).strip().upper() if upper else str(k)
        if v is None:
            changed |= out.pop(key, None) is not None
            continue
        try:
            val = float(v)
        except (TypeError, ValueError):
            errors.append("lcscRotationOverrides must be {LCSC: degrees}")
            break
        changed |= out.get(key) != val
        out[key] = val
    return out, changed


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


def _summary(normalized: List[Dict[str, Any]], top: int = 10) -> Dict[str, Any]:
    from utils import check_summary

    c = check_summary.counts(normalized)
    ordered = sorted(
        normalized,
        key=lambda v: ({"error": 0, "warning": 1}.get(v["severity"], 2), v["type"]),
    )
    return {
        "total": c["total"],
        "by_severity": c["by_severity"],
        "by_type": c["by_type"],
        "top": [check_summary.compact(v) for v in ordered[:top]],
    }


def run_drc(
    cli: str,
    board: Path,
    project: Optional[str],
    timeout: int,
    accept: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
) -> Dict[str, Any]:
    """kicad-cli DRC summary. *accept(v)* returns why a violation is accepted (or None):
    accepted ones are reported under ``accepted`` and left out of the counts."""
    from commands.design_rules import DesignRuleCommands

    from utils import check_summary

    check_file, stage, rules = DesignRuleCommands._resolve_drc_project(
        str(board), project, with_schematic=True
    )
    fd, tmp = tempfile.mkstemp(suffix=".json", prefix="kicad_mcp_fab_drc_")
    os.close(fd)
    try:
        cmd = [cli, "pcb", "drc", "--format", "json", "--units", "mm", "--output", tmp]
        cmd += ["--schematic-parity", "--severity-error", "--severity-warning", check_file]
        proc = _run(cmd, timeout)
        if not os.path.getsize(tmp):
            return {"ran": False, "error": _cli_error("DRC", proc)}
        data = json.loads(Path(tmp).read_text(encoding="utf-8"))
        normalized = [
            check_summary.normalize_violation(raw, category)
            for category in DesignRuleCommands.DRC_REPORT_CATEGORIES
            for raw in (data.get(category, []) or [])
        ]
        check_summary.record_run("drc", str(board), normalized)
        accepted: List[Tuple[str, Dict[str, Any]]] = []
        active = []
        for v in normalized:
            why = accept(v) if accept else None
            if why:
                accepted.append((why, v))
            else:
                active.append(v)
        out = {"ran": True, "rules": rules, **_summary(active)}
        out["unconnected"] = sum(1 for v in active if v.get("category") == "unconnected_items")
        out["parityIssues"] = sum(1 for v in active if v.get("category") == "schematic_parity")
        if accepted:
            by_reason: Dict[str, int] = {}
            for why, _v in accepted:
                by_reason[why] = by_reason.get(why, 0) + 1
            out["accepted"] = {
                "count": len(accepted),
                "byReason": by_reason,
                "top": [dict(check_summary.compact(v), acceptedAs=why) for why, v in accepted[:10]],
            }
        return out
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if stage:
            import shutil

            shutil.rmtree(stage, ignore_errors=True)


def run_erc(cli: str, root_sch: Path, timeout: int) -> Dict[str, Any]:
    from utils import check_summary

    fd, tmp = tempfile.mkstemp(suffix=".json", prefix="kicad_mcp_fab_erc_")
    os.close(fd)
    try:
        proc = _run(
            [cli, "sch", "erc", "--format", "json", "--output", tmp, str(root_sch)], timeout
        )
        if not os.path.getsize(tmp):
            return {"ran": False, "error": _cli_error("ERC", proc)}
        data = json.loads(Path(tmp).read_text(encoding="utf-8"))
        raw = list(data.get("violations", []) or [])
        for sheet in data.get("sheets", []) or []:
            raw.extend(sheet.get("violations", []) or [])
        normalized = [check_summary.normalize_violation(v) for v in raw]
        check_summary.record_run("erc", str(root_sch), normalized)
        return {"ran": True, **_summary(normalized)}
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def stored_connectivity(root_sch: Path) -> List[Dict[str, Any]]:
    """Re-run every stored ``assert_connectivity`` expectation set, if any."""
    from commands.schematic_connectivity import (
        _store_path,
        assert_connectivity,
        find_project_file,
    )

    pro = find_project_file(root_sch)
    store = _store_path(pro.parent if pro else root_sch.parent)
    if not store.is_file():
        return []
    try:
        sets = json.loads(store.read_text(encoding="utf-8")).get("sets", {}) or {}
    except (OSError, ValueError):
        return [{"error": f"unreadable {store}"}]
    out = []
    for name in sorted(sets):
        res = assert_connectivity({"schematicPath": str(root_sch), "useStored": name})
        item: Dict[str, Any] = {"set": name, "ok": bool(res.get("success") and res.get("passed"))}
        for key in ("checkedPins", "passed", "message"):
            if key in res:
                item[key] = res[key]
        for key in ("mismatches", "missing", "singlePinNets", "unexpectedNoConnects"):
            if isinstance(res.get(key), list):
                item[key] = len(res[key])
        out.append(item)
    return out


def parity(root_sch: Path, board: Path, mechanical: Optional[List[str]] = None) -> Dict[str, Any]:
    """Schematic/board reference parity. *mechanical* board-only refs (holes, mouse
    bites: ``mechanical_refs``) are not expected in the schematic and are reported
    as ``ignoredMechanical`` instead of ``missingInSchematic``."""
    from commands.project_status import (
        _sorted_refs,
        board_inventory_from_file,
        schematic_inventory,
    )

    sch = schematic_inventory(str(root_sch))
    brd = board_inventory_from_file(str(board))
    missing_on_board = sch["boardRefs"] - brd["refs"]
    missing_in_sch = brd["refs"] - sch["refs"]
    ignored = missing_in_sch & set(mechanical or [])
    missing_in_sch -= ignored
    out = {
        "ok": not missing_on_board and not missing_in_sch,
        "schematicParts": len(sch["refs"]),
        "boardFootprints": brd["footprints"],
        "missingOnBoard": _sorted_refs(missing_on_board)[:50],
        "missingInSchematic": _sorted_refs(missing_in_sch)[:50],
    }
    if ignored:
        out["ignoredMechanical"] = _sorted_refs(ignored)[:50]
    return out


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _board_footprints(board_text: str, warnings: List[str]) -> Dict[str, Dict[str, Any]]:
    from utils.board_footprints import footprints_by_ref

    try:
        return footprints_by_ref(board_text)
    except Exception as exc:  # pragma: no cover - a malformed board still exports
        warnings.append(f"Board footprints not read ({exc}): EasyEDA/mechanical checks skipped")
        return {}


def write_assembly_files(
    parts: List[Dict[str, Any]],
    pos_csv: str,
    board_fps: Dict[str, Dict[str, Any]],
    hand: List[str],
    excluded: List[str],
    rules: List[Tuple[re.Pattern, float]],
    overrides: Dict[str, float],
    out: Path,
    stem: str,
    lcsc_overrides: Optional[Dict[str, float]] = None,
    known: Optional[Dict[str, Tuple[str, float, str]]] = None,
    polarity_mode: str = "suggest",
) -> Dict[str, Any]:
    """Plan assembly and write the BOM, CPL and hand-solder CSVs; returns plan + warnings.

    *lcsc_overrides* / *known* / *polarity_mode* ('suggest' | 'apply' | 'off'): the
    per-LCSC-part corrections of ``build_cpl`` (MCP_ISSUES #9)."""
    from commands.jlc_sourcing import conflict_message

    plan = plan_assembly(parts, hand, excluded)
    files: Dict[str, str] = {}
    warnings: List[str] = []
    bom_path = out / f"{stem}_BOM_JLCPCB.csv"
    write_csv(bom_path, ["Comment", "Designator", "Footprint", "LCSC Part #"], bom_rows(plan))
    files["bom"] = str(bom_path)
    easyeda = easyeda_refs({r: board_fps[r] for r in plan["placed"] if r in board_fps})
    lcsc_by_ref = {p["ref"]: p["lcsc"] for p in parts if p.get("lcsc")}
    suggestions: Dict[str, Dict[str, Any]] = {}
    if polarity_mode != "off":
        suggestions = easyeda_polarity(plan["placed"], pos_csv, lcsc_by_ref, easyeda)
    cpl_rows, corrections, missing_pos = build_cpl(
        pos_csv,
        plan["placed"],
        rules,
        overrides,
        easyeda,
        lcsc_by_ref=lcsc_by_ref,
        lcsc_overrides=lcsc_overrides,
        known=known,
        polarity=(
            {r: s["suggest"] for r, s in suggestions.items()} if polarity_mode == "apply" else None
        ),
    )
    cpl_path = out / f"{stem}_CPL_JLCPCB.csv"
    write_csv(cpl_path, ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"], cpl_rows)
    files["cpl"] = str(cpl_path)
    hand_path = out / f"{stem}_HAND_SOLDER_parts.csv"
    if plan["handGroups"]:
        write_csv(
            hand_path,
            ["Comment", "Designator", "Footprint", "LCSC Part #", "Qty per board", "Note"],
            hand_rows(plan),
        )
        files["handSolder"] = str(hand_path)
    elif hand_path.is_file():
        hand_path.unlink()  # a stale list from an earlier run would be misleading
    if plan["missingLcsc"]:
        warnings.append(
            f"{len(plan['missingLcsc'])} BOM part(s) have no LCSC number and were left "
            "out of the JLC BOM/CPL: " + ", ".join(p["ref"] for p in plan["missingLcsc"][:20])
        )
    if plan["unknownHandSolder"]:
        warnings.append(
            "handSolder names refs that are not in the design (not in the hand-solder file): "
            + ", ".join(plan["unknownHandSolder"])
        )
    unknown_excl = [r for r in plan["unknownRefs"] if r not in plan["unknownHandSolder"]]
    if unknown_excl:
        warnings.append(
            "excludeFromAssembly names refs not in the design: " + ", ".join(unknown_excl)
        )
    if plan["handSolderDnp"]:
        warnings.append(
            f"{len(plan['handSolderDnp'])} handSolder ref(s) are DNP and are listed in the "
            "hand-solder file marked DNP: " + ", ".join(plan["handSolderDnp"][:20])
        )
    if plan["lcscConflicts"]:
        warnings.append(conflict_message(plan["lcscConflicts"]))
    if missing_pos:
        warnings.append(
            f"{len(missing_pos)} assembled part(s) have no footprint on the board: "
            + ", ".join(missing_pos[:20])
        )
    if corrections:
        warnings.append(
            f"{len(corrections)} CPL rotation(s) were corrected for JLC "
            "(see rotationCorrections); check the placement preview before ordering."
        )
    verify = rotation_verify_list(
        plan["placed"],
        pos_csv,
        board_fps,
        corrections,
        suggestions if polarity_mode == "suggest" else None,
    )
    if suggestions and polarity_mode == "suggest":
        warnings.append(
            f"{len(suggestions)} polarised part(s) look turned 180 deg in JLC's model by their "
            "EasyEDA symbol pin numbers (rotationVerify[].suggest): "
            + ", ".join(sorted(suggestions, key=_sort_key)[:15])
            + ". options.easyedaPolarity:'apply' applies them, or set "
            "options.lcscRotationOverrides {LCSC: 180} once checked in the preview."
        )
    if verify:
        multi = [v["ref"] for v in verify if v["reason"].startswith("multi")]
        table = [v["ref"] for v in verify if v["reason"].startswith("rotation from")]
        polar = [v["ref"] for v in verify if v["ref"] not in set(multi) | set(table)]
        bits = []
        if multi:
            bits.append(f"QFN/DFN/BGA/QFP/LGA: {', '.join(multi[:15])}")
        if polar:
            bits.append(f"polarised 2-pin: {', '.join(polar[:15])}")
        if table:
            bits.append(f"turned by the footprint table: {', '.join(table[:15])}")
        warnings.append(
            f"Verify in JLC's placement preview ({len(verify)} part(s), see rotationVerify): "
            + "; ".join(bits)
            + ". Fix any wrong one with options.rotationOverrides {ref: degrees} or, for every "
            "use of a part, options.lcscRotationOverrides {LCSC: degrees} (both saved for "
            "the next run)."
        )
    if easyeda:
        warnings.append(
            f"{len(easyeda)} EasyEDA/LCSC footprint(s) kept their KiCad rotation (already in "
            "JLC orientation, no table correction): "
            + ", ".join(sorted(easyeda, key=_sort_key)[:15])
        )
    return {
        "plan": plan,
        "files": files,
        "warnings": warnings,
        "corrections": corrections,
        "missingPos": missing_pos,
        "cplRows": cpl_rows,
        "verify": verify,
        "easyeda": easyeda,
    }


def standard_only_parts(
    plan: Dict[str, Any],
    fees: Optional[Dict[str, Any]],
    board_fps: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Assembled BOM lines JLC Economic PCBA will not place (``jlc_assembly_class``).

    Uses the fee report's catalog classification when there is one, otherwise the
    footprint name and the board's THT attribute.
    """
    from commands.jlc_assembly_class import classify

    by_lcsc: Dict[str, Dict[str, Any]] = {}
    for line in (fees or {}).get("lines") or []:
        if line.get("assemblyClass"):
            by_lcsc[str(line.get("lcsc") or "").upper()] = line["assemblyClass"]
    have_catalog = bool(fees and fees.get("totals"))
    out = []
    for g in plan["groups"].values():
        cls = by_lcsc.get(g["lcsc"])
        if cls is None and not have_catalog:
            attrs = set((board_fps.get(g["refs"][0]) or {}).get("attrs") or [])
            smd = False if "through_hole" in attrs else None
            cls = classify(None, g["footprint"], smd=smd)
        if cls:
            out.append({"lcsc": g["lcsc"], "refs": g["refs"], "value": g["value"], **cls})
    return out


def _standard_only_warning(items: List[Dict[str, Any]]) -> str:
    names = "; ".join(f"{i['lcsc']} {i['label']} ({','.join(i['refs'][:4])})" for i in items[:8])
    return (
        f"{len(items)} BOM line(s) need JLC Standard PCBA (Economic refuses them): {names}. "
        "Hand-solder them (options.handSolder) or order Standard PCBA."
    )


def _manifest_names(gerber_dir: Path) -> List[str]:
    try:
        data = json.loads((gerber_dir / GERBER_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = data.get("files") if isinstance(data, dict) else None
    return [str(n) for n in names if isinstance(n, str)] if isinstance(names, list) else []


def replace_gerbers(stage: Path, gerber_dir: Path, stem: str) -> Tuple[List[Path], List[str]]:
    """Move this run's plot files from ``stage`` into ``gerber_dir`` (MCP_ISSUES #50).

    Removed first: the files the previous run listed in the manifest, and the board's own
    ``<stem>-*`` plot files (runs before the manifest existed). Nothing else is deleted.
    Returns (this run's files in ``gerber_dir``, names of the other files left there).
    """
    produced = sorted(p for p in stage.iterdir() if p.is_file())
    names = {p.name for p in produced}
    for name in set(_manifest_names(gerber_dir)) | names:
        old = gerber_dir / Path(name).name
        if old.is_file():
            old.unlink()
    for old in gerber_dir.iterdir():
        if old.is_file() and old.name.startswith(stem + "-") and _GERBER_EXT.search(old.name):
            old.unlink()
    moved = []
    for p in produced:
        dest = gerber_dir / p.name
        os.replace(p, dest)
        moved.append(dest)
    manifest = {"board": stem, "files": [p.name for p in moved]}
    tmp = gerber_dir / (GERBER_MANIFEST + ".tmp")
    tmp.write_bytes(json.dumps(manifest, indent=1).encode("utf-8"))
    os.replace(tmp, gerber_dir / GERBER_MANIFEST)
    foreign = sorted(
        p.name
        for p in gerber_dir.iterdir()
        if p.is_file() and p.name not in names and p.name != GERBER_MANIFEST
    )
    return moved, foreign


def via_in_pad_check(board: Path) -> Dict[str, Any]:
    """Vias in SMD pads of the board file (``utils.via_in_pad``): counts plus a warning."""
    from utils import via_in_pad

    try:
        scan = via_in_pad.scan_board_file(str(board))
        res = via_in_pad.summary(scan)
    except Exception as exc:  # pcbnew unavailable or the board unreadable: report, go on
        return {"error": f"via-in-pad check skipped: {exc}"}
    text = via_in_pad.warning_text(res)
    if text:
        res["warning"] = text
    # Wishlist "fab-options note": the leftovers and what filling them costs (POFV).
    option = via_in_pad.fab_option(res, scan.get("copperLayers"), scan.get("hits") or [])
    if option:
        res["fabOption"] = option
        res["warning"] = (text or "") + (
            f" Fab option for the {option['vias']} same-net leftover(s): {option['option']}. "
            + option["cost"]
        )
    return res


#: ``<board>.kicad_mcp.json`` key: a summary of the last fab_package run (order_check).
SETTINGS_LAST_PACKAGE_KEY = "jlcLastPackage"


def record_last_package(
    board: Path, report: Dict[str, Any], blockers: List[str], report_path: str
) -> None:
    """Remember the last package's verdict, stock source/date and fee review (#28)."""
    from utils import mcp_project_settings

    fees = report.get("fees") or {}
    totals = fees.get("totals") or {}
    lines = fees.get("lines") or []
    ext = [ln for ln in lines if ln.get("libraryType") == "extended"]
    summary = {
        "generated": report.get("generated"),
        "report": report_path,
        "outputDir": str(Path(report_path).parent),
        "readyToOrder": not blockers,
        "blockers": blockers[:20],
        "stock": fees.get("stock"),
        "fees": (
            {
                k: totals.get(k)
                for k in (
                    "loadingFee",
                    "extendedLines",
                    "stockShort",
                    "notFound",
                    "potentialFeeSaving",
                    "netSavingWithSwaps",
                    "handSolderCandidates",
                )
            }
            if totals
            else None
        ),
        "extendedReviewed": sum(1 for ln in ext if ln.get("swap") or ln.get("noSwapReason")),
        "extendedShown": len(ext),
        "swaps": [dict(ln["swap"], line=ln["lcsc"]) for ln in ext if ln.get("swap")][:20],
        "handSolderCsv": (report.get("files") or {}).get("handSolder"),
        "handSolderLines": (report.get("counts") or {}).get("handSolderLines", 0),
    }
    try:
        mcp_project_settings.update(str(board), SETTINGS_LAST_PACKAGE_KEY, summary)
    except OSError:
        logger.warning("could not record the last fab package", exc_info=True)


def reused_message(reused: List[str], fab_opts: Dict[str, Any], board: Path) -> str:
    """ "Reused saved options ..." naming each with a short value (wishlist #25)."""
    bits = []
    for key in reused:
        val = fab_opts.get(key)
        if isinstance(val, list):
            shown = ", ".join(str(v) if not isinstance(v, list) else "/".join(v) for v in val[:6])
            bits.append(f"{key} [{shown}{', ...' if len(val) > 6 else ''}]")
        else:
            bits.append(f"{key} {val}")
    return (
        f"Reused options saved in {board.stem}.kicad_mcp.json: "
        + "; ".join(bits)
        + ". Pass a new value to replace one ([] clears a list)."
    )


def outline_check(board: Path, load: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    """Closed Edge.Cuts outlines of the board file (MCP_ISSUES #132).

    Two or more outlines that nothing joins cannot be assembled as one JLC order: a
    panel's boards are joined by tabs/rails into one contour. ``{count, separate, bboxes,
    message?}``; ``{error}`` when pcbnew is unavailable."""
    try:
        from utils.board_outlines import board_outlines

        if load is None:
            import pcbnew

            if not hasattr(pcbnew, "LoadBoard") or type(pcbnew).__name__ != "module":
                return {"error": "pcbnew unavailable: outline check skipped"}
            load = pcbnew.LoadBoard
            outlines = board_outlines(load(str(board)), pcbnew)
        else:
            outlines = board_outlines(load(str(board)))
    except Exception as exc:  # pragma: no cover - pcbnew missing or the board unreadable
        return {"error": f"outline check skipped: {exc}"}
    out: Dict[str, Any] = {
        "count": len(outlines),
        "separate": len(outlines) > 1,
        "bboxes": [[round(v, 2) for v in o.bbox] for o in outlines[:10]],
    }
    if len(outlines) > 1:
        out["message"] = (
            f"Edge.Cuts has {len(outlines)} separate closed outlines and nothing joins them: "
            "JLC cannot fabricate/assemble them as one board. Panelize first (panelize, or "
            "panelize split mode for one design file holding several boards), or order each "
            "outline as a separate design."
        )
    elif not outlines:
        out["message"] = "no closed Edge.Cuts outline found"
    return out


def panel_check(board: Path) -> Optional[Dict[str, Any]]:
    """Staleness of a panel against its recorded sources (MCP_ISSUES #139), or None."""
    try:
        from commands.panelize import panel_staleness
    except Exception:  # pragma: no cover - panelize needs pcbnew at import
        from utils import mcp_project_settings

        if not mcp_project_settings.load(str(board)).get("panel"):
            return None
        return {"error": "panel check unavailable (pcbnew)"}
    try:
        return panel_staleness(str(board))
    except Exception as exc:  # pragma: no cover - reported, not fatal
        return {"error": f"panel check failed: {exc}"}


def _resolve_inputs(params: Dict[str, Any]) -> Tuple[Path, Optional[Path], Optional[str]]:
    """(board, root schematic, .kicad_pro). An explicit ``boardPath`` always wins over the
    project's own board (#49); the schematic comes from ``schematicPath`` or the project."""
    from commands.project_status import resolve_project_files

    board = params.get("boardPath")
    anchor = params.get("projectPath") or board or params.get("schematicPath")
    if not anchor:
        raise ValueError("boardPath or projectPath is required")
    files = resolve_project_files(str(anchor), str(board) if board else None)
    pcb = files.get("board")
    if not pcb or not os.path.isfile(pcb):
        raise FileNotFoundError(
            f"Board not found: {pcb}" if pcb else f"Board not found for {anchor}"
        )
    sch = params.get("schematicPath") or files.get("schematic")
    root = None
    if sch and os.path.isfile(sch):
        from commands.bom_tools import resolve_root_schematic

        root = resolve_root_schematic(str(sch))
    return Path(pcb).resolve(), root, files.get("project")


def fab_package(params: Dict[str, Any]) -> Dict[str, Any]:
    """Gerbers + drill (zipped), JLC BOM/CPL, hand-solder list, fee and check reports."""
    from utils.kicad_cli import kicad_cli_not_found_message, resolve_kicad_cli

    started = time.time()
    fab = str(params.get("fab", "jlcpcb")).lower()
    if fab != "jlcpcb":
        return {"success": False, "message": f"fab '{fab}' is not supported (only 'jlcpcb')"}
    opts = params.get("options") or {}
    if not isinstance(opts, dict):
        return {"success": False, "message": "options must be an object"}
    out_dir = params.get("outputDir")
    if not out_dir:
        return {"success": False, "message": "outputDir is required"}
    try:
        board, root_sch, project = _resolve_inputs(params)
        rules = rotation_rules(opts.get("rotationTable", "default"))
    except (ValueError, FileNotFoundError, OSError) as exc:
        return {"success": False, "message": str(exc)}
    overrides, fab_opts, settings_written, errors = merged_settings(
        board, opts, persist=bool(opts.get("persist", True))
    )
    if errors:
        return {"success": False, "message": "; ".join(errors)}
    polarity_mode = str(opts.get("easyedaPolarity") or "suggest").lower()
    if polarity_mode not in ("suggest", "apply", "off"):
        return {"success": False, "message": "easyedaPolarity must be suggest, apply or off"}
    hand = _refs(fab_opts.get("handSolder"))
    excluded = _refs(fab_opts.get("excludeFromAssembly"))
    make_zip = bool(opts.get("zip", True))
    run_checks = bool(opts.get("runChecks", True))
    try:
        boards = max(1, int(fab_opts.get("boards", 5) or 5))
    except (TypeError, ValueError):
        return {"success": False, "message": "options.boards must be a number"}
    reused = list(fab_opts.get("_reused") or [])
    timeout = max(30, min(int(params.get("timeout", _DEFAULT_TIMEOUT) or _DEFAULT_TIMEOUT), 3600))

    cli = resolve_kicad_cli()
    if not cli:
        return {"success": False, "message": kicad_cli_not_found_message()}

    out = Path(out_dir).expanduser().resolve()
    gerber_dir = out / "gerbers"
    gerber_dir.mkdir(parents=True, exist_ok=True)
    stem = board.stem
    warnings: List[str] = []
    files: Dict[str, Any] = {}
    if reused:
        warnings.append(reused_message(reused, fab_opts, board))
    # This run plots into a fresh folder; gerbers/ gets only its files (#50).
    stage = Path(tempfile.mkdtemp(prefix=".fab_plot_", dir=str(out)))

    try:
        # 1. Gerbers
        board_text = board.read_text(encoding="utf-8", errors="replace")
        cmd = [cli, "pcb", "export", "gerbers", "--output", str(stage)]
        if opts.get("useBoardPlotParams"):
            cmd.append("--board-plot-params")
        else:
            layers = copper_layers(board_text) + [
                "F.Paste",
                "B.Paste",
                "F.Silkscreen",
                "B.Silkscreen",
                "F.Mask",
                "B.Mask",
                "Edge.Cuts",
            ]
            cmd += ["--layers", ",".join(layers), "--subtract-soldermask"]
        cmd.append(str(board))
        proc = _run(cmd, timeout)
        if proc.returncode != 0:
            return {"success": False, "message": _cli_error("Gerber export", proc)}

        # 2. Drill + maps
        proc = _run(
            [
                cli,
                "pcb",
                "export",
                "drill",
                "--output",
                str(stage) + os.sep,
                "--format",
                "excellon",
                "--excellon-units",
                "mm",
                "--excellon-separate-th",
                "--generate-map",
                "--map-format",
                "gerberx2",
                str(board),
            ],
            timeout,
        )
        if proc.returncode != 0:
            return {"success": False, "message": _cli_error("Drill export", proc)}
        fab_files, foreign = replace_gerbers(stage, gerber_dir, stem)
        files["gerberDir"] = str(gerber_dir)
        files["gerberFiles"] = [p.name for p in fab_files]
        if foreign:
            warnings.append(
                f"{gerber_dir} also holds {len(foreign)} file(s) this run did not plot "
                f"(not zipped or counted): {', '.join(foreign[:6])}"
                + (" ..." if len(foreign) > 6 else "")
                + ". Delete them before sending that folder to a fab."
            )
        if make_zip:
            zip_path = out / f"{stem}_gerbers_JLCPCB.zip"
            tmp_zip = zip_path.with_name(zip_path.name + ".tmp")
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in fab_files:
                    zf.write(p, p.name)
            os.replace(tmp_zip, zip_path)
            files["gerberZip"] = str(zip_path)

        # 3. Position file
        pos_path = out / f"{stem}-pos.csv"
        proc = _run(
            [
                cli,
                "pcb",
                "export",
                "pos",
                "--output",
                str(pos_path),
                "--format",
                "csv",
                "--units",
                "mm",
                "--side",
                "both",
                str(board),
            ],
            timeout,
        )
        if proc.returncode != 0:
            return {"success": False, "message": _cli_error("Position export", proc)}
        files["pos"] = str(pos_path)
        pos_csv = pos_path.read_text(encoding="utf-8")

        # 4. BOM / CPL / hand-solder (needs the schematic's fields)
        plan = None
        corrections: List[Dict[str, Any]] = []
        missing_pos: List[str] = []
        asm: Dict[str, Any] = {}
        board_fps = _board_footprints(board_text, warnings)
        if root_sch is None:
            warnings.append("No schematic found next to the board: BOM and CPL were not written.")
        else:
            parts = parse_netlist_parts(export_netlist_xml(cli, root_sch, timeout))
            asm = write_assembly_files(
                parts,
                pos_csv,
                board_fps,
                hand,
                excluded,
                rules,
                overrides,
                out,
                stem,
                lcsc_overrides=fab_opts.get("lcscRotationOverrides"),
                known={} if opts.get("rotationTable") == "none" else KNOWN_LCSC_ROTATIONS,
                polarity_mode=polarity_mode,
            )
            plan = asm["plan"]
            corrections, missing_pos = asm["corrections"], asm["missingPos"]
            files.update(asm["files"])
            warnings.extend(asm["warnings"])

        # 5. Fee / stock report, Economic-PCBA compatibility
        fees = None
        if plan is not None:
            fees = _fee_report(plan, boards, opts)
            if fees.get("error"):
                warnings.append(fees["error"])
            stock = fees.get("stock") or {}
            if stock.get("stale"):
                warnings.append("Stock " + stock["verdict"])
            if stock.get("offline"):
                warnings.append(stock["offline"] + ": stock from the catalog")
            asm["standardOnly"] = standard_only_parts(plan, fees, board_fps)
            if asm["standardOnly"]:
                warnings.append(_standard_only_warning(asm["standardOnly"]))
            sides = {row[3] for row in asm.get("cplRows", [])}
            if len(sides) > 1:
                warnings.append(
                    "Parts are assembled on both sides: JLC Economic PCBA places one side "
                    "only, so this order needs Standard PCBA (or move/hand-solder one side)."
                )

        # 6. Checks
        checks: Dict[str, Any] = {}
        net_patterns, net_warnings = cross_board_nets(
            list(fab_opts.get("expectedUnconnected") or [])
            + list(fab_opts.get("crossBoardNets") or []),
            board_fps,
        )
        warnings.extend(net_warnings)
        mechanical = mechanical_refs(board_fps, fab_opts.get("parityIgnorePrefixes"))
        if run_checks:
            checks["drc"] = run_drc(
                cli,
                board,
                project,
                timeout,
                accept=lambda v: accept_violation(v, net_patterns, mechanical),
            )
            if net_patterns:
                checks["drc"]["crossBoardNets"] = net_patterns[:50]
            if root_sch is not None:
                checks["erc"] = run_erc(cli, root_sch, timeout)
                try:
                    checks["connectivity"] = stored_connectivity(root_sch)
                except Exception as exc:  # pragma: no cover - reported, not fatal
                    checks["connectivity"] = [{"error": str(exc)}]
                checks["parity"] = parity(root_sch, board, mechanical)
        # 7. Vias in SMD pads (#48): a warning, not a blocker
        vip = via_in_pad_check(board)
        checks["viaInPad"] = vip
        if vip.get("warning"):
            warnings.append(vip["warning"])
        # 8. One joined outline (#132), and a panel not older than its sources (#139)
        checks["outlines"] = outline_check(board)
        if checks["outlines"].get("separate"):
            msg = checks["outlines"]["message"]
            if opts.get("allowSeparateOutlines"):
                warnings.append(msg + " (allowed by options.allowSeparateOutlines)")
                checks["outlines"]["allowed"] = True
            else:
                warnings.append(msg)
        panel = panel_check(board)
        if panel is not None:
            checks["panel"] = panel
            if panel.get("stale"):
                warnings.append(panel["message"])
    except subprocess.TimeoutExpired as exc:
        return {"success": False, "message": f"kicad-cli timed out after {exc.timeout}s"}
    except (RuntimeError, OSError, ET.ParseError) as exc:
        return {"success": False, "message": str(exc)}
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    blockers = _blockers(plan, checks, fees)
    counts = {
        "gerberFiles": sum(1 for f in files.get("gerberFiles", []) if not f.endswith(".drl")),
        "drillFiles": sum(1 for f in files.get("gerberFiles", []) if f.endswith(".drl")),
    }
    vip_check = checks.get("viaInPad")
    if isinstance(vip_check, dict) and "flagged" in vip_check:
        counts["viaInPad"] = vip_check["flagged"]
    if plan is not None:
        counts.update(
            bomLines=len(plan["groups"]),
            assembledParts=len(plan["placed"]),
            cplRows=len(plan["placed"]) - len(missing_pos),
            handSolderLines=len(plan["handGroups"]),
            handSolderParts=sum(len(g["refs"]) for g in plan["handGroups"].values()),
            dnp=len(plan["dnp"]),
            notInBom=len(plan["notInBom"]),
            missingLcsc=len(plan["missingLcsc"]),
            lcscConflicts=len(plan["lcscConflicts"]),
            standardOnlyLines=len(asm.get("standardOnly") or []),
            rotationVerify=len(asm.get("verify") or []),
            easyedaFootprints=len(asm.get("easyeda") or {}),
        )
    report: Dict[str, Any] = {
        "board": str(board),
        "schematic": str(root_sch) if root_sch else None,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "files": files,
        "counts": counts,
        "rotationCorrections": corrections,
        "rotationOverrides": overrides,
        "lcscRotationOverrides": fab_opts.get("lcscRotationOverrides") or {},
        "rotationVerify": asm.get("verify") or [],
        "easyedaFootprints": asm.get("easyeda") or {},
        "fees": fees,
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "assembly": (
            {
                "handSolder": hand,
                "excludeFromAssembly": excluded,
                "dnp": plan["dnp"],
                "notInBom": plan["notInBom"],
                "missingLcsc": plan["missingLcsc"],
                "handSolderDnp": plan["handSolderDnp"],
                "unknownHandSolder": plan["unknownHandSolder"],
                "lcscConflicts": plan["lcscConflicts"],
                "standardOnly": asm.get("standardOnly") or [],
            }
            if plan is not None
            else None
        ),
        "settings": {
            "file": settings_written,
            "reused": reused,
            "handSolder": hand,
            "excludeFromAssembly": excluded,
            "boards": boards,
            "expectedUnconnected": fab_opts.get("expectedUnconnected") or [],
            "crossBoardNets": fab_opts.get("crossBoardNets") or [],
            "parityIgnorePrefixes": fab_opts.get("parityIgnorePrefixes") or [],
            "mechanicalRefs": mechanical[:50],
        },
    }
    report_path = out / f"{stem}_fab_report.json"
    tmp = report_path.with_name(report_path.name + ".tmp")
    tmp.write_bytes((json.dumps(report, indent=2, default=str)).encode("utf-8"))
    os.replace(tmp, report_path)
    files["report"] = str(report_path)
    if opts.get("persist", True):
        record_last_package(board, report, blockers, str(report_path))

    fee_txt = ""
    if fees and fees.get("totals"):
        t = fees["totals"]
        fee_txt = f"; loading fee ${t['loadingFee']:.2f} ({t['extendedLines']} extended)"
        if isinstance(fees.get("stock"), dict):
            fee_txt += f"; stock {fees['stock'].get('verdict')}"
    message = (
        f"Fab package for {board.name} in {out}: {counts['gerberFiles']} Gerber + "
        f"{counts['drillFiles']} drill file(s)"
        + (
            f", BOM {counts['bomLines']} line(s) / {counts['assembledParts']} part(s), "
            f"CPL {counts['cplRows']} row(s), hand-solder {counts['handSolderLines']} line(s)"
            if plan is not None
            else ""
        )
        + fee_txt
        + (f"; {counts['viaInPad']} via(s) in SMD pads" if counts.get("viaInPad") else "")
        + ("; READY" if not blockers else f"; {len(blockers)} blocker(s)")
        + f" ({time.time() - started:.0f}s)"
    )
    result: Dict[str, Any] = dict(report)
    result.update(
        {
            "success": True,
            "message": message,
            "outputDir": str(out),
            "readyToOrder": not blockers,
            "rotationCorrections": corrections[:100],
        }
    )
    try:  # justified DRC exclusions (add_drc_exclusion): shown as accepted, not blockers
        from commands.drc_exclusions import accepted_exclusions

        result["acceptedExclusions"] = accepted_exclusions(str(board))
    except Exception as exc:  # pragma: no cover - informational only
        result["acceptedExclusions"] = {"error": str(exc)}
    if fees and isinstance(fees.get("lines"), list):
        result["fees"] = {k: v for k, v in fees.items() if k != "lines"}
        result["fees"]["lines"] = fees["lines"][:30]
    if str(params.get("detail", "summary")).lower() == "full":
        from utils.reply_digest import digest_reply

        return digest_reply(result, params, name="fab_package", hints=[str(board)])
    try:
        limit = max(0, int(params.get("limit") if params.get("limit") is not None else 10))
    except (TypeError, ValueError):
        limit = 10
    return compact_fab_reply(result, limit)


def compact_fab_reply(result: Dict[str, Any], limit: int = 10) -> Dict[str, Any]:
    """Summary-first fab_package reply: verdict, files, counts and the first ``limit`` items.

    Everything else is in the written ``<board>_fab_report.json`` (``files.report``).
    """
    from commands.jlc_sourcing import compact_report_line, status_counts

    out: Dict[str, Any] = {
        k: result.get(k)
        for k in ("success", "message", "outputDir", "readyToOrder", "blockers", "counts")
    }
    out["warnings"] = list(result.get("warnings") or [])[:limit]
    if len(result.get("warnings") or []) > limit:
        out["warningsCount"] = len(result["warnings"])
    files = dict(result.get("files") or {})
    gerbers = files.get("gerberFiles") or []
    if gerbers:
        files["gerberDir"] = str(Path(gerbers[0]).parent)
        files["gerberFiles"] = sorted(Path(f).name for f in gerbers)
    out["files"] = files
    corrections = result.get("rotationCorrections") or []
    out["rotationCorrectionsCount"] = len(corrections)
    out["rotationCorrections"] = corrections[:limit]
    verify = result.get("rotationVerify") or []
    out["rotationVerify"] = verify[:limit]
    if result.get("rotationOverrides"):
        out["rotationOverrides"] = result["rotationOverrides"]
    if result.get("lcscRotationOverrides"):
        out["lcscRotationOverrides"] = result["lcscRotationOverrides"]
    if result.get("settings"):
        out["settings"] = {
            k: (v[:limit] if isinstance(v, list) else v) for k, v in result["settings"].items()
        }
    fees = result.get("fees")
    if isinstance(fees, dict):
        lines = fees.get("lines") or []
        out["fees"] = {k: v for k, v in fees.items() if k not in ("lines", "linesShown")}
        out["fees"]["byStatus"] = status_counts(lines)
        out["fees"]["lines"] = [compact_report_line(line, 4) for line in lines[:limit]]
        out["fees"]["linesNeedingAttention"] = len(lines)
        for key in ("handSolderCandidates", "lcscConflicts"):
            if isinstance(out["fees"].get(key), list):
                out["fees"][key] = out["fees"][key][:limit]
    checks: Dict[str, Any] = {}
    for name, chk in (result.get("checks") or {}).items():
        if name in ("drc", "erc") and isinstance(chk, dict):
            c = {k: v for k, v in chk.items() if k not in ("top", "rules", "by_type")}
            by_type = chk.get("by_type") or {}
            c["by_type"] = dict(list(by_type.items())[:8])
            if len(by_type) > 8:
                c["typesOmitted"] = len(by_type) - 8
            c["top"] = (chk.get("top") or [])[: min(limit, 3)]
            if isinstance(chk.get("rules"), dict):
                c["rules"] = chk["rules"].get("source")
            if isinstance(chk.get("accepted"), dict):
                c["accepted"] = dict(chk["accepted"], top=chk["accepted"].get("top", [])[:3])
            if isinstance(chk.get("crossBoardNets"), list):
                c["crossBoardNets"] = chk["crossBoardNets"][:limit]
            checks[name] = c
        elif name == "parity" and isinstance(chk, dict):
            checks[name] = {k: (v[:limit] if isinstance(v, list) else v) for k, v in chk.items()}
        elif isinstance(chk, list):
            checks[name] = chk[:limit]
        else:
            checks[name] = chk
    out["checks"] = checks
    assembly = result.get("assembly")
    if isinstance(assembly, dict):
        out["assembly"] = {k: len(v) if isinstance(v, list) else v for k, v in assembly.items()}
        missing = assembly.get("missingLcsc") or []
        if missing:
            out["assembly"]["missingLcscRefs"] = [m.get("ref") for m in missing[:limit]]
        for key in ("handSolderDnp", "unknownHandSolder"):
            if assembly.get(key):
                out["assembly"][key + "Refs"] = assembly[key][:limit]
        if assembly.get("lcscConflicts"):
            out["assembly"]["lcscConflictsList"] = assembly["lcscConflicts"][:limit]
        if assembly.get("standardOnly"):
            out["assembly"]["standardOnlyList"] = [
                {k: i.get(k) for k in ("lcsc", "refs", "label", "suggest")}
                for i in assembly["standardOnly"][:limit]
            ]
    out["detailHint"] = (
        "Summary view: lists cut to the first "
        f"{limit} items. The full report is files.report; detail:'full' returns it inline."
    )
    return out


def _fee_report(plan: Dict[str, Any], boards: int, opts: Dict[str, Any]) -> Dict[str, Any]:
    from commands.jlc_sourcing import (
        DEFAULT_EXTENDED_FEE,
        PartsDB,
        build_report,
        live_stock_fn,
    )

    lines: Dict[str, Dict[str, Any]] = {}
    for g in plan["groups"].values():
        key = g["lcsc"].upper()
        line = lines.setdefault(
            key,
            {
                "lcsc": key,
                "refs": [],
                "qtyPerBoard": 0,
                "value": g["value"],
                "footprint": g["footprint"],
                "values": [],
                "footprints": [],
            },
        )
        line["refs"].extend(g["refs"])
        line["qtyPerBoard"] += len(g["refs"])
        line["values"] += [v for v in g["values"] if v not in line["values"]]
        line["footprints"] += [f for f in g["footprints"] if f not in line["footprints"]]
    try:
        db = PartsDB.open(opts.get("dbPath"))
    except Exception as exc:
        return {"error": f"Fee/stock report skipped: {exc}"}
    with db:
        try:
            rep = build_report(
                lines,
                boards,
                float(opts.get("extendedFee", DEFAULT_EXTENDED_FEE)),
                int(opts.get("alternatives", 2)),
                db,
                "summary",
                live_fn=live_stock_fn(opts.get("liveStock")),
            )
        except Exception as exc:
            return {"error": f"Fee/stock report failed: {exc}"}
        rep["database"] = db.describe()
    return rep


def _blockers(
    plan: Optional[Dict[str, Any]], checks: Dict[str, Any], fees: Optional[Dict[str, Any]]
) -> List[str]:
    out = []
    drc = checks.get("drc") or {}
    if drc.get("ran") and drc["by_severity"].get("error"):
        out.append(f"DRC: {drc['by_severity']['error']} error(s)")
    if drc.get("ran") is False:
        out.append("DRC did not run")
    erc = checks.get("erc") or {}
    if erc.get("ran") and erc["by_severity"].get("error"):
        out.append(f"ERC: {erc['by_severity']['error']} error(s)")
    par = checks.get("parity") or {}
    if par and not par.get("ok"):
        out.append("schematic/board parity mismatch")
    for item in checks.get("connectivity") or []:
        if not item.get("ok"):
            out.append(f"assert_connectivity set '{item.get('set')}' failed")
    if plan is not None and plan["missingLcsc"]:
        out.append(f"{len(plan['missingLcsc'])} BOM part(s) without LCSC")
    if fees and fees.get("totals"):
        t = fees["totals"]
        stock = fees.get("stock") or {}
        when = f" ({stock['verdict'].split('(', 1)[-1]}" if stock.get("verdict") else ""
        if t.get("stockShort"):
            out.append(f"{t['stockShort']} BOM line(s) short on stock{when}")
        if t.get("notFound"):
            out.append(f"{t['notFound']} LCSC number(s) not in the catalog")
    outl = checks.get("outlines") or {}
    if outl.get("separate") and not outl.get("allowed"):
        out.append(
            f"{outl['count']} separate board outlines, nothing joins them: panelize first, "
            "or order them as separate designs"
        )
    panel = checks.get("panel") or {}
    if panel.get("stale"):
        out.append("panel is stale: a source board changed since panelize (rebuild_panel)")
    return out
