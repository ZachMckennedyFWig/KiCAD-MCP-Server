"""Net voltages from net names, for picking voltage ratings of passives.

A rail's voltage is read from its name the way designers write it: ``+3V3``,
``+5V``, ``+12V_IN``, ``VCC_3V3``, ``+1V8``, ``+3.3V``, ``-5V``, ``5V0``,
``+3V3A_MCU``. A few common names without digits have a conventional voltage
(``VBUS`` 5 V, ``VBAT`` 4.2 V). Ground nets are 0 V. Anything else (signal
nets, ``+VA``, ``SYS``) is unknown and returns None; callers then apply their
own default. Caller-supplied overrides (exact names or globs) win over all of
this, so a USB-PD ``VBUS`` can be declared 20 V.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Dict, Iterable, List, Mapping, Optional

_GROUND = re.compile(
    r"^(?:[ADPS]?GND[A-Z0-9]*|GND_?[A-Z0-9]*|[A-Z0-9]*_GND|VSS[A-Z]*|0V|EARTH|CHASSIS)$"
)
# One name token, e.g. "+3V3A", "VCC3V3", "+12V", "5V0", "-5V", "+3.3V".
_TOKEN = re.compile(r"^([+-]?)[A-Z]*?(\d+(?:\.\d+)?)V(\d*)[A-Z]*$")
_NAMED = {
    "VBUS": 5.0,
    "USB_VBUS": 5.0,
    "VUSB": 5.0,
    "VBAT": 4.2,
    "VBATT": 4.2,
    "BAT": 4.2,
    "BATT": 4.2,
    "VBAT+": 4.2,
    "BAT+": 4.2,
}


def base_name(net: str) -> str:
    """``/Power/+3V3`` -> ``+3V3`` (hierarchical path dropped)."""
    name = str(net or "").strip()
    if "/" in name.rstrip("/"):
        name = name.rstrip("/").rsplit("/", 1)[-1]
    return name


def is_unconnected(net: str) -> bool:
    """KiCad's ``unconnected-(R1-Pad1)`` nets for unwired pins."""
    return "unconnected-(" in str(net or "").lower()


def is_ground(net: str) -> bool:
    return bool(_GROUND.match(base_name(net).upper()))


def _override(net: str, overrides: Optional[Mapping[str, float]]) -> Optional[float]:
    if not overrides:
        return None
    full, base = str(net), base_name(net)
    for pattern, volts in overrides.items():
        pat = str(pattern)
        if pat in (full, base):
            return float(volts)
    for pattern, volts in overrides.items():
        pat = str(pattern).upper()
        if fnmatch.fnmatchcase(full.upper(), pat) or fnmatch.fnmatchcase(base.upper(), pat):
            return float(volts)
    return None


def parse_net_voltage(net: str) -> Optional[float]:
    """Voltage implied by the net name alone, or None when the name says nothing."""
    name = base_name(net).upper()
    if not name:
        return None
    if is_ground(name):
        return 0.0
    tokens = [t for t in re.split(r"[_\s/]+", name) if t]
    for tok in tokens:
        m = _TOKEN.match(tok)
        if not m:
            continue
        sign, whole, frac = m.groups()
        if frac and "." not in whole:
            value = float(f"{whole}.{frac}")
        else:
            value = float(whole)
        if value <= 0 or value > 1000:
            continue
        negative = sign == "-" or (tok is tokens[0] and name.startswith("-"))
        return -value if negative else value
    for tok in [name] + tokens:
        stripped = tok.lstrip("+")
        if stripped in _NAMED:
            return _NAMED[stripped]
    return None


def net_voltage(net: str, overrides: Optional[Mapping[str, float]] = None) -> Optional[float]:
    """Override, else the name's own voltage, else None (unknown)."""
    if is_unconnected(net):
        return None
    hit = _override(net, overrides)
    if hit is not None:
        return hit
    return parse_net_voltage(net)


def max_voltage_across(
    nets: Iterable[str],
    overrides: Optional[Mapping[str, float]] = None,
    unknown_voltage: Optional[float] = None,
) -> Dict[str, object]:
    """Largest voltage between any two of *nets* (a part's pins).

    Unknown (signal) nets count as ``unknown_voltage`` when given, else they are
    ignored. Returns ``{"volts", "known": {net: V}, "unknown": [nets]}``; volts is
    None when nothing is known and no default applies.
    """
    known: Dict[str, float] = {}
    unknown: List[str] = []
    values: List[float] = []
    for net in nets:
        if not net or is_unconnected(net):
            continue
        v = net_voltage(net, overrides)
        if v is None:
            unknown.append(net)
            if unknown_voltage is not None:
                values.append(float(unknown_voltage))
        else:
            known[net] = v
            values.append(v)
    if not values:
        return {"volts": None, "known": known, "unknown": unknown}
    if len(values) == 1:
        volts = abs(values[0])
    else:
        volts = max(max(values) - min(values), max(abs(v) for v in values))
    return {"volts": volts, "known": known, "unknown": unknown}
