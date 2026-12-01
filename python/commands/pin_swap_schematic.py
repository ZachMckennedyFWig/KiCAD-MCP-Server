"""Schematic write-back and firmware map for ``plan_pin_swaps`` (spec 4.2).

A planned pin swap is written to the schematic by swapping the net labels on the IC's
pins: each pin's own label (on the pin, or at the end of a branch-free stub from it, as
``batch_connect`` draws them -- found with the same ``_plan_replace_at`` that
``batch_connect {replace: true}`` uses) is renamed to the label text the pin's new net had
on its old pin. Only label texts change: positions, kinds, stubs and the rest of the file
stay byte-identical, and the hierarchical-label names of a sheet stay the same set (a
swap is a permutation), so the sheet interface is untouched. Pins wired straight to
another part, or whose label is shared with another pin, cannot be swapped this way and
are reported instead.
"""

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from commands import placement_geom as pg

logger = logging.getLogger("kicad_interface")

LABEL_KINDS = ("label", "global_label", "hierarchical_label")
POS_TOL = 0.01


def find_symbol_sheet(root: Path, ref: str) -> Optional[Path]:
    """The sheet file of the hierarchy below ``root`` that places symbol ``ref``."""
    from commands.schematic_connectivity import _load_sexp, hierarchy_files
    from commands.schematic_pin_roles import _symbol_refs, _tag

    cache: Dict[str, list] = {}
    for f in hierarchy_files(Path(root), cache):
        try:
            sexp = _load_sexp(f, cache)
        except Exception:
            continue
        for item in sexp[1:]:
            if _tag(item) == "symbol" and ref in _symbol_refs(item):
                return Path(f)
    return None


def pin_labels(sheet: Path, ref: str, pins: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Per pin: ``{position, labels: [(kind, text, (x, y))], problem}``."""
    import sexpdata
    from commands.pin_locator import PinLocator
    from commands.schematic_batch import SchematicBatchCommands as SB

    locator = PinLocator()
    with open(sheet, "r", encoding="utf-8") as fh:
        data = sexpdata.loads(fh.read())
    index = SB._replace_index(data)
    out: Dict[str, Dict[str, Any]] = {}
    for pin in pins:
        pos = locator.get_pin_location(sheet, ref, str(pin))
        if not pos:
            out[pin] = {"position": None, "labels": [], "problem": "pin not found on the sheet"}
            continue
        plan = SB._plan_replace_at(index, pos)
        labels = [(k, t, (float(p[0]), float(p[1]))) for k, t, p in plan["labels"]]
        problem = None
        foreign = [r for r in plan["replaced"] if r.get("type") == "wire"]
        if foreign:
            problem = f"wired to a label another pin also uses ({foreign[0].get('to')})"
        elif not labels:
            problem = "no label of its own (wired straight to another part)"
        elif len({t for _k, t, _p in labels}) > 1:
            problem = "labels of several nets on the pin"
        out[pin] = {
            "position": [round(float(pos[0]), 4), round(float(pos[1]), 4)],
            "labels": labels,
            "problem": problem,
        }
    return out


def _unescape(s: str) -> str:
    return re.sub(
        r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), s
    )


_LABEL_RE = re.compile(r'\((label|global_label|hierarchical_label)\s+"((?:[^"\\]|\\.)*)"')
_AT_RE = re.compile(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)")


def rename_labels(sheet: Path, renames: Sequence[Tuple[str, str, Tuple[float, float], str]]) -> int:
    """Rename labels in place: ``[(kind, old text, (x, y), new text)]``. Every rename is
    located on the unchanged text first, then all are applied in one atomic write.
    Returns the number renamed; raises ValueError when a label is not found."""
    from commands.schematic_connectivity import _find_close
    from utils.file_io import read_text_preserve_newline, write_text_atomic
    from utils.sexpr_format import escape_sexpr_string

    text, newline = read_text_preserve_newline(Path(sheet))
    edits: List[Tuple[int, int, str]] = []
    used = set()
    for kind, old, pos, new in renames:
        hit = None
        for m in _LABEL_RE.finditer(text):
            if m.group(1) != kind or _unescape(m.group(2)) != old or m.start() in used:
                continue
            end = _find_close(text, m.start())
            at = _AT_RE.search(text, m.end(), end if end > 0 else len(text))
            if not at:
                continue
            if (
                abs(float(at.group(1)) - pos[0]) < POS_TOL
                and abs(float(at.group(2)) - pos[1]) < POS_TOL
            ):
                hit = m
                break
        if hit is None:
            raise ValueError(
                f"{kind} '{old}' at ({pos[0]}, {pos[1]}) not found in {Path(sheet).name}"
            )
        used.add(hit.start())
        edits.append((hit.start(2), hit.end(2), escape_sexpr_string(new)))
    for start, end, rep in sorted(edits, reverse=True):
        text = text[:start] + rep + text[end:]
    if edits:
        write_text_atomic(Path(sheet), text, newline)
    return len(edits)


# --------------------------------------------------------------------------- #
# firmware map
# --------------------------------------------------------------------------- #

FORMATS = ("c_header", "json", "csv")


def _ident(s: str) -> str:
    v = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").upper()
    return v if v and not v[0].isdigit() else f"G_{v}"


def map_format(path: str, fmt: Optional[str]) -> str:
    if fmt:
        if fmt not in FORMATS:
            raise ValueError(f"firmwareMap.format must be one of {', '.join(FORMATS)}")
        return fmt
    low = path.lower()
    if low.endswith(".json"):
        return "json"
    if low.endswith(".csv"):
        return "csv"
    return "c_header"


def firmware_map(ref: str, groups: Sequence[Dict[str, Any]], fmt: str, filename: str) -> str:
    """The logical index -> physical pin map of each group as text.

    ``groups``: ``[{name, rows: [{net, pin, pinName}]}]`` with ``net`` the label text a
    pin carries after the swap. The logical index of a net is its place in natural order
    of the group's net names (LED_CS1, LED_CS2, ... LED_CS10)."""
    import json

    ordered = []
    for grp in groups:
        rows = sorted(grp["rows"], key=lambda r: pg._natural_key(r["net"]))
        ordered.append((grp["name"], rows))
    if fmt == "json":
        return (
            json.dumps(
                {
                    "ref": ref,
                    "groups": [
                        {
                            "name": name,
                            "map": [
                                {
                                    "index": i,
                                    "net": r["net"],
                                    "pin": r["pin"],
                                    "pinName": r.get("pinName") or "",
                                }
                                for i, r in enumerate(rows)
                            ],
                        }
                        for name, rows in ordered
                    ],
                },
                indent=1,
            )
            + "\n"
        )
    if fmt == "csv":
        lines = ["group,index,net,pin,pinName"]
        for name, rows in ordered:
            for i, r in enumerate(rows):
                lines.append(f"{name},{i},{r['net']},{r['pin']},{r.get('pinName') or ''}")
        return "\n".join(lines) + "\n"
    guard = _ident(Path(filename).name)
    out = [
        f"/* {Path(filename).name}: generated by plan_pin_swaps (KiCad MCP) for {ref}.",
        " * Logical index (the net, in natural name order) -> physical pin after the remap.",
        " * Regenerate instead of editing. */",
        f"#ifndef {guard}",
        f"#define {guard}",
        "",
        "#include <stdint.h>",
        "",
    ]
    for name, rows in ordered:
        sym = f"{_ident(ref)}_{_ident(name)}"
        n = len(rows)
        out.append(f"/* {name}: {n} outputs */")
        for i, r in enumerate(rows):
            nm = f" ({r['pinName']})" if r.get("pinName") else ""
            out.append(f"/* {i:3d}: {r['net']} -> pin {r['pin']}{nm} */")
        out.append(f"#define {sym}_COUNT {n}")
        pins = [str(r["pin"]) for r in rows]
        if all(p.isdigit() for p in pins):
            out.append(f"static const uint16_t {sym}_PIN[{n}] = {{{', '.join(pins)}}};")
        else:
            quoted = ", ".join('"' + p.replace('"', '\\"') + '"' for p in pins)
            out.append(f"static const char *const {sym}_PIN[{n}] = {{{quoted}}};")
        names = [r.get("pinName") or "" for r in rows]
        if all(names):
            chans = [re.search(r"(\d+)\D*$", nm) for nm in names]
            if all(chans):
                vals = ", ".join(c.group(1) for c in chans if c)
                out.append(
                    f"/* channel number from the pin name ({names[0]} -> "
                    f"{chans[0].group(1) if chans[0] else ''}) */"
                )
                out.append(f"static const uint16_t {sym}_CHANNEL[{n}] = {{{vals}}};")
        out.append("")
    out.append(f"#endif /* {guard} */")
    return "\n".join(out) + "\n"


def write_map_file(path: Path, text: str) -> None:
    """LF line endings, written as bytes (tests/test_lf_writes.py)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
