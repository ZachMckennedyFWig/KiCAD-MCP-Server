"""Edge-rate classes of nets, by name pattern or net class (``net_report`` crossings).

A track that crosses a split in its reference plane matters in proportion to its edge
rate: an I2C line or a GPIO does not care, a USB pair, a clock or an I2S bit clock does.
``classify`` tags a net ``fast`` / ``low`` / ``unknown`` with a rank (1 = fastest edges)
from glob patterns matched (case-insensitively) against the net name, its last path
component and its net class. Callers can put their own patterns first
(``speedPatterns: {fast: [...], low: [...]}``) or replace the defaults.
"""

from __future__ import annotations

import fnmatch
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# (rank, label, speed, patterns), fastest edges first. The first class whose pattern
# matches wins, so specific fast names (SCLK) sit above the low-speed catch-alls (SCL).
DEFAULT_SPEED_CLASSES: List[Tuple[int, str, str, List[str]]] = [
    (
        1,
        "serdes",
        "fast",
        [
            "*SATA*",
            "*PCIE*",
            "*PCI_E*",
            "*HDMI*",
            "*TMDS*",
            "*LVDS*",
            "*MIPI*",
            "*DSI*",
            "*CSI_*",
            "*SGMII*",
            "*SERDES*",
            "*GTX*",
            "*REFCLK*",
        ],
    ),
    (
        2,
        "usb/ethernet",
        "fast",
        [
            "*USB*",
            "*D+",
            "*D-",
            "*_DP",
            "*_DM",
            "*DP_*",
            "*DM_*",
            "*ETH*",
            "*RGMII*",
            "*RMII*",
            "*MDI*",
            "*PHY*",
        ],
    ),
    (
        3,
        "clock",
        "fast",
        ["*CLK*", "*SCK*", "*XTAL*", "*OSC*", "*XIN*", "*XOUT*", "*XI", "*XO"],
    ),
    (
        4,
        "memory/parallel",
        "fast",
        [
            "*DDR*",
            "*SDRAM*",
            "*DQS*",
            "*_DQ*",
            "*FMC*",
            "*SDIO*",
            "*SDMMC*",
            "*EMMC*",
            "*MMC*",
            "*QSPI*",
            "*OSPI*",
            "*SD_D*",
            "*SD_CMD*",
        ],
    ),
    (
        5,
        "audio/serial bus",
        "fast",
        [
            "*I2S*",
            "*SAI*",
            "*LRCK*",
            "*LRCLK*",
            "*_WS",
            "*SDOUT*",
            "*SDIN*",
            "*DOUT*",
            "*DIN*",
            "*SPI*",
            "*MOSI*",
            "*MISO*",
            "*COPI*",
            "*CIPO*",
            "*PDM*",
            "*TDM*",
            "*CAN*",
        ],
    ),
    (
        6,
        "low-speed",
        "low",
        [
            "*I2C*",
            "*SDA*",
            "*SCL",
            "*SCL_*",
            "*_SCL*",
            "*SMB*",
            "*UART*",
            "*TXD*",
            "*RXD*",
            "*_TX",
            "*_RX",
            "*TX_*",
            "*RX_*",
            "*RTS*",
            "*CTS*",
            "*GPIO*",
            "*LED*",
            "*BTN*",
            "*KEY*",
            "*RST*",
            "*RESET*",
            "*NRST*",
            "*_EN",
            "*EN_*",
            "*ENABLE*",
            "*INT*",
            "*IRQ*",
            "*ADC*",
            "*PWM*",
            "*BOOT*",
            "*SWD*",
            "*SWCLK*",
            "*SWDIO*",
            "*JTAG*",
            "*PG",
            "*PGOOD*",
            "*FAULT*",
            "*ALERT*",
            "*SENSE*",
            "*DET*",
            "*MUTE*",
            "*STBY*",
            "*SHDN*",
        ],
    ),
]
# Debug clocks are low-speed despite their name.
_LOW_FIRST = ["*SWCLK*", "*TCK*"]


def _norm(name: str) -> List[str]:
    full = (name or "").upper()
    tail = full.rsplit("/", 1)[-1]
    return [tail, full] if tail != full else [full]


def _hit(names: Sequence[str], patterns: Iterable[str]) -> Optional[str]:
    for pat in patterns:
        p = str(pat).upper()
        if any(fnmatch.fnmatchcase(n, p) for n in names):
            return str(pat)
    return None


def build_classes(params: Optional[Dict[str, Any]]) -> List[Tuple[int, str, str, List[str]]]:
    """The class table for a call: the caller's patterns first, then (unless replaced)
    the defaults. Raises ValueError for a malformed ``speedPatterns``."""
    params = params or {}
    custom = params.get("speedPatterns") or {}
    if not isinstance(custom, dict):
        raise ValueError("speedPatterns must be {fast?: [globs], low?: [globs]}")
    out: List[Tuple[int, str, str, List[str]]] = []
    for speed in ("fast", "low"):
        pats = custom.get(speed) or []
        if isinstance(pats, str):
            pats = [pats]
        if not isinstance(pats, list) or not all(isinstance(p, str) for p in pats):
            raise ValueError(f"speedPatterns.{speed} must be a list of glob strings")
        if pats:
            # caller's fast nets rank above every default; their low nets below
            out.append((0 if speed == "fast" else 7, f"user {speed}", speed, pats))
    if params.get("replaceSpeedDefaults"):
        return out
    user_low = [c for c in out if c[2] == "low"]
    user_fast = [c for c in out if c[2] == "fast"]
    return user_fast + user_low + [(6, "low-speed", "low", _LOW_FIRST)] + DEFAULT_SPEED_CLASSES


def classify(
    net: str, net_class: Optional[str], classes: Sequence[Tuple[int, str, str, List[str]]]
) -> Dict[str, Any]:
    """``{speed, edgeRank, speedClass, speedReason}`` for a net (unknown when no match).

    A non-default net class is tried before the net name: it is the designer's own tag.
    """
    tries = []
    if net_class and net_class.lower() != "default":
        tries.append(("net class", [net_class.upper()]))
    tries.append(("name", _norm(net)))
    for how, names in tries:
        for rank, label, speed, pats in classes:
            pat = _hit(names, pats)
            if pat:
                return {
                    "speed": speed,
                    "edgeRank": rank,
                    "speedClass": label,
                    "speedReason": f"{how} matches {pat}",
                }
    return {"speed": "unknown", "edgeRank": None, "speedClass": None, "speedReason": None}
