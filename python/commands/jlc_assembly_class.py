"""Parts JLCPCB's *Economic* PCBA will not place (MCP_ISSUES Part 3 #8).

The local JLC catalogs have no "Standard assembly only" flag, so a BOM that
passes ``jlc_bom_report`` can still be refused on the order page: JLC refused
the SMD aluminium electrolytic C72478 for Economic PCBA. This module is a
small, deliberately conservative table of part categories that Economic PCBA
does not take. A match is a warning with a suggestion (hand-solder the part or
order Standard PCBA), never a blocker: JLC's rules change and some parts in a
category may be accepted.

Each entry is matched against the catalog row (subcategory / description /
assembly process) when the part is in the catalog, otherwise against the
footprint name. Only categories with a concrete reason are listed:

* ``aluminium_electrolytic_smd`` -- SMD aluminium electrolytic capacitors
  (V-chip "CP_Elec" cans). Observed refusal: C72478. The cans contain liquid
  electrolyte and have a lower peak-reflow rating than the Economic line's
  single reflow profile allows; JLC routes them to Standard PCBA. Polymer and
  hybrid aluminium caps are *not* matched (they are reflow-rated).
* ``through_hole`` -- through-hole parts (catalog ``assembly_process`` THT, or
  a footprint whose name says THT). Economic PCBA is an SMT-only line; THT
  soldering (wave/selective/hand) is offered with Standard PCBA only.

Board-level restriction checked by ``fab_package`` (not per part): Economic
PCBA assembles one side only, so parts on both sides need Standard PCBA.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

SUGGESTION = "hand-solder it (fab_package options.handSolder) or order Standard PCBA for this board"

#: The table. ``subcategory``/``description``/``assembly`` match catalog fields
#: (case-insensitive regex); ``footprint`` is the fallback used when the part is
#: not in the catalog (or the catalog row has no usable fields); ``exclude``
#: vetoes a match on the catalog text (polymer caps are reflow-rated).
ECONOMIC_INCOMPATIBLE: List[Dict[str, Any]] = [
    {
        "name": "aluminium_electrolytic_smd",
        "label": "SMD aluminium electrolytic capacitor",
        "subcategory": r"alumin(i)?um electrolytic.*(smd|smt)",
        "description": r"alumin(i)?um electrolytic",
        "exclude": r"polymer|hybrid",
        "footprint": r"^CP_Elec_|(^|[_\-])Elec(trolytic)?[_\-].*SMD|V-?Chip",
        "smdOnly": True,
        "reason": (
            "JLC Economic PCBA does not place SMD aluminium electrolytic capacitors "
            "(refused e.g. C72478): they need Standard PCBA"
        ),
    },
    {
        "name": "through_hole",
        "label": "through-hole part",
        "assembly": r"^\s*THT\s*$",
        "footprint": r"(^|[_\-])THT([_\-]|$)|_Vertical_THT|_Horizontal_THT",
        "reason": "JLC Economic PCBA is SMT only: through-hole soldering needs Standard PCBA",
    },
]


def _rx(pattern: Optional[str], text: str) -> bool:
    return bool(pattern) and bool(re.search(pattern, text or "", re.I))  # type: ignore[arg-type]


def classify(
    part: Optional[Dict[str, Any]] = None, footprint: str = "", smd: Optional[bool] = None
) -> Optional[Dict[str, str]]:
    """``{category, label, reason, suggest}`` when Economic PCBA will not take the part.

    *part* is a catalog row (``PartsDB._row``: subcategory, description, assembly,
    package); *footprint* the KiCad footprint name (library prefix allowed).
    *smd* False means the footprint is known to be through-hole.
    """
    fp = (footprint or "").split(":")[-1]
    for entry in ECONOMIC_INCOMPATIBLE:
        hit = False
        if part:
            sub = str(part.get("subcategory") or "")
            desc = str(part.get("description") or "")
            asm = str(part.get("assembly") or "")
            if entry.get("exclude") and _rx(entry["exclude"], f"{sub} {desc}"):
                continue
            hit = (
                _rx(entry.get("subcategory"), sub)
                or (_rx(entry.get("description"), desc) and not _rx(r"\bTHT\b|radial", asm + desc))
                or _rx(entry.get("assembly"), asm)
            )
            if hit and entry.get("smdOnly") and asm.strip().upper() == "THT":
                hit = False
        if not hit and fp:
            hit = _rx(entry.get("footprint"), fp)
        if not hit and entry["name"] == "through_hole" and smd is False and not part:
            hit = True
        if hit:
            return {
                "category": entry["name"],
                "label": entry["label"],
                "reason": entry["reason"],
                "suggest": SUGGESTION,
            }
    return None
