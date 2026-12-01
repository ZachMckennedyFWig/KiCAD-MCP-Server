"""Resolve a net's effective net class the way KiCad 10 does (MCP_ISSUES #72).

Every tool that needs a net's class (the A* router's width / via size / clearance, fan-out,
escapes, audits, the clearance model) goes through :class:`NetclassResolver`. Before, the
copper-geometry rules matched ``netclass_patterns`` with ``fnmatch`` only, so the regex
patterns KiCad accepts (``\\+3V3``, ``\\+5V_UI``) never matched and every ``+``-named power net
was routed at the Default width.

Public API (stable; other modules build on it)::

    kicad_pattern_matches(pattern: str, net: str) -> bool
    NetclassResolver(board=None, pro_path=None, settings=None, use_pcbnew=True)
        .from_board(board, board_path=None) -> NetclassResolver      (classmethod)
        .source -> str                     "pcbnew" | "<name>.kicad_pro" | "default"
        .classes -> {name: {field: mm}}    class definitions, Default included
        .class_names(net) -> [str]         the classes that apply, KiCad's priority order
        .class_of(net) -> str              the first of them ("Default" when none)
        .effective_name(net) -> str        KiCad's name: "PWR", or "B,C,A" for a composite
        .rules_for(net) -> {field: mm}     effective values (track_width, clearance, ...)
        .priority(name) -> int

How KiCad 10.0.8 resolves a net (checked against ``NET_SETTINGS::GetEffectiveNetClass`` in
``tests/test_netclass_match_real_pcbnew.py``):

* Every class that claims the net applies, not just the first: the explicit
  ``netclass_assignments`` entries plus *every* ``netclass_patterns`` entry that matches.
  None -> Default. One -> that class. Several -> a composite named by joining the class
  names, sorted by priority (lower number first; ties by name), each field taken from the
  first class that sets it, else from Default. (pcbnew also names Default in a composite when
  it fills a field no matched class sets, "PWR,Default"; ``class_names`` leaves such a
  trailing Default out, since Default always underlies the values.)
* A pattern matches a net name when either of two matchers does (``EDA_COMBINED_MATCHER``,
  ``CTX_NETCLASS``), case-sensitively:

  - an anchored regular expression: ``^`` is prepended unless the pattern starts with one,
    ``$`` appended unless it ends with one, and the first match must start at position 0
    (so ``a|b`` claims ``axyz`` but not ``zzb``). Braces are literal (KiCad keeps them for
    overbar/bus text): ``x{2}`` matches ``x{2}``, not ``xx``. A pattern that is not a valid
    regex (``+3V3``, ``(``) only takes the wildcard path;
  - an anchored wildcard: ``*`` any run, ``?`` one character, everything else literal.

  So ``\\+3V3`` matches ``+3V3`` (regex), ``+3V3`` matches ``+3V3`` (wildcard), ``HV+``
  matches ``HV`` and ``HVV``, ``GND`` does not match ``GND1``.

Source of truth: with a board whose in-memory ``NET_SETTINGS`` holds the same classes as the
project file (a KiCad 10 ``LoadBoard`` loads the project), pcbnew itself is asked
(``GetEffectiveNetClass``); otherwise (no pcbnew, a stub, or memory out of step with a project
file edited on disk) the ``.kicad_pro`` is matched with the emulation above. Class *values*
come from the ``.kicad_pro`` when it defines the class, else from pcbnew.
"""

from __future__ import annotations

import logging
import os
import re
import warnings
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

#: KiCad's Default class priority (INT_MAX): it sorts after every other class.
DEFAULT_PRIORITY = 2**31 - 1

#: Numeric (mm) class fields read from ``net_settings.classes``.
MM_FIELDS: Tuple[str, ...] = (
    "clearance",
    "track_width",
    "via_diameter",
    "via_drill",
    "microvia_diameter",
    "microvia_drill",
    "diff_pair_width",
    "diff_pair_gap",
    "diff_pair_via_gap",
)

# NETCLASS getter per field, for classes only pcbnew knows.
_GETTERS = {
    "clearance": "GetClearance",
    "track_width": "GetTrackWidth",
    "via_diameter": "GetViaDiameter",
    "via_drill": "GetViaDrill",
    "microvia_diameter": "GetuViaDiameter",
    "microvia_drill": "GetuViaDrill",
    "diff_pair_width": "GetDiffPairWidth",
    "diff_pair_gap": "GetDiffPairGap",
    "diff_pair_via_gap": "GetDiffPairViaGap",
}


# ---------------------------------------------------------------------------
# Pattern matching
# ---------------------------------------------------------------------------


@lru_cache(maxsize=4096)
def _compiled(pattern: str) -> Tuple[Optional["re.Pattern[str]"], "re.Pattern[str]"]:
    """(anchored regex or None when invalid, anchored wildcard) for one pattern."""
    rx = pattern
    if not rx.startswith("^"):
        rx = "^" + rx
    if not rx.endswith("$"):
        rx = rx + "$"
    rx = rx.replace("{", "\\{").replace("}", "\\}")
    regex: Optional["re.Pattern[str]"]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            regex = re.compile(rx)
    except (re.error, RecursionError, OverflowError):
        regex = None
    parts = []
    for ch in pattern:
        if ch == "*":
            parts.append(".*")
        elif ch == "?":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    wildcard = re.compile("".join(parts), re.DOTALL)
    return regex, wildcard


def kicad_pattern_matches(pattern: str, net: str) -> bool:
    """Whether a ``netclass_patterns`` entry claims ``net``, as KiCad 10 decides it
    (anchored regex starting at 0, or anchored wildcard; case-sensitive)."""
    if not pattern:
        return False
    regex, wildcard = _compiled(str(pattern))
    if regex is not None:
        m = regex.search(net)
        if m is not None and m.start() == 0:
            return True
    return wildcard.fullmatch(net) is not None


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


def _positive(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _board_path(board: Any) -> Optional[str]:
    try:
        path = board.GetFileName()
    except Exception:
        return None
    return str(path) if isinstance(path, str) and path else None


class NetclassResolver:
    """A net's effective class: names, KiCad order, merged values (see module docstring)."""

    def __init__(
        self,
        board: Any = None,
        pro_path: Optional[str] = None,
        settings: Optional[Dict[str, Any]] = None,
        use_pcbnew: bool = True,
    ) -> None:
        if settings is None and pro_path:
            try:
                from utils.project_netclasses import load_project_net_classes

                settings = load_project_net_classes(pro_path)
            except Exception as exc:
                logger.debug(f"netclass resolver: cannot read {pro_path}: {exc}")
                settings = None
        self.pro_path = pro_path
        self.classes: Dict[str, Dict[str, float]] = {}
        self._priority: Dict[str, int] = {"Default": DEFAULT_PRIORITY}
        self.patterns: List[Tuple[str, str]] = []
        self.assignments: Dict[str, List[str]] = {}
        self.source = "default"
        if settings:
            self.source = os.path.basename(pro_path) if pro_path else ".kicad_pro"
            for cls in settings.get("classes", []):
                name = str(cls.get("name", ""))
                if not name:
                    continue
                self.classes[name] = {
                    k: v for k, v in ((f, _positive(cls.get(f))) for f in MM_FIELDS) if v
                }
                prio = cls.get("priority")
                if isinstance(prio, int) and not isinstance(prio, bool):
                    self._priority[name] = prio
                elif name != "Default":
                    self._priority.setdefault(name, 0)
            self.patterns = [(str(p), str(c)) for p, c in settings.get("patterns", [])]
            self.assignments = {
                str(n): [str(c) for c in cs] for n, cs in settings.get("assignments", {}).items()
            }
        self._ns = self._pcbnew_settings(board) if use_pcbnew and board is not None else None
        if self._ns is not None:
            self.source = "pcbnew"
        self._cache: Dict[str, List[str]] = {}

    @classmethod
    def from_board(cls, board: Any, board_path: Optional[str] = None) -> "NetclassResolver":
        """Resolver for a loaded board and the ``.kicad_pro`` next to it."""
        path = board_path or _board_path(board)
        pro = os.path.splitext(path)[0] + ".kicad_pro" if path else None
        return cls(board=board, pro_path=pro)

    # -- pcbnew ------------------------------------------------------------ #

    def _pcbnew_settings(self, board: Any) -> Any:
        """The board's NET_SETTINGS when it is a real one in step with the project file."""
        try:
            ns = board.GetDesignSettings().m_NetSettings
            names = {str(k) for k in ns.GetNetclasses().keys()}
            probe = ns.GetEffectiveNetClass("\x01mcp-probe").GetName()
        except Exception:
            return None
        if not isinstance(probe, str):
            return None  # a stub
        project = {n for n in self.classes if n != "Default"}
        if self.classes and names != project:
            return None  # memory and the project file disagree: the file was edited
        if not names and not self.classes:
            return None  # nothing but Default either way
        for name in names:
            try:
                nc = ns.GetNetClassByName(name)
            except Exception:
                continue
            if name not in self.classes:
                self.classes[name] = self._values_of(nc)
            try:
                prio = nc.GetPriority()
                if isinstance(prio, int):
                    self._priority.setdefault(name, prio)
            except Exception:
                pass
        if "Default" not in self.classes:
            try:
                self.classes["Default"] = self._values_of(ns.GetDefaultNetclass())
            except Exception:
                pass
        return ns

    @staticmethod
    def _values_of(nc: Any) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for field, getter in _GETTERS.items():
            try:
                val = getattr(nc, getter)()
            except Exception:
                continue
            if isinstance(val, int) and val > 0:
                out[field] = val / 1_000_000.0
        return out

    # -- resolution -------------------------------------------------------- #

    def priority(self, name: str) -> int:
        return self._priority.get(name, DEFAULT_PRIORITY if name == "Default" else 0)

    def _order(self, names: Sequence[str]) -> List[str]:
        uniq = list(dict.fromkeys(names))
        return sorted(uniq, key=lambda n: (self.priority(n), n))

    def _emulated(self, net: str) -> List[str]:
        found: List[str] = list(self.assignments.get(net) or [])
        for pattern, cls in self.patterns:
            if kicad_pattern_matches(pattern, net):
                found.append(cls)
        return [n for n in self._order(found) if n in self.classes or n == "Default"]

    def _from_pcbnew(self, net: str) -> Optional[List[str]]:
        try:
            name = self._ns.GetEffectiveNetClass(net).GetName()
        except Exception:
            return None
        if not isinstance(name, str) or not name:
            return None
        parts = [name] if name in self.classes else name.split(",")
        parts = [p for p in parts if p in self.classes or p == "Default"]
        # KiCad appends Default to a composite when a class leaves a field unset (Default fills
        # it in): "PWR,Default". Default always underlies the values, so it is not listed.
        while len(parts) > 1 and parts[-1] == "Default":
            parts.pop()
        return parts

    def class_names(self, net: str) -> List[str]:
        """Classes that apply to ``net`` in KiCad's order (["Default"] when none)."""
        net = str(net or "")
        hit = self._cache.get(net)
        if hit is not None:
            return list(hit)
        names: Optional[List[str]] = None
        if self._ns is not None and net:
            names = self._from_pcbnew(net)
        if names is None:
            names = self._emulated(net) if net else []
        names = names or ["Default"]
        self._cache[net] = names
        return list(names)

    def class_of(self, net: str) -> str:
        """The net's (highest-priority) class name, "Default" when none applies."""
        return self.class_names(net)[0]

    def effective_name(self, net: str) -> str:
        """KiCad's effective class name: the class, or the comma-joined composite."""
        return ",".join(self.class_names(net))

    def rules_for(self, net: str, fallback: Optional[Dict[str, float]] = None) -> Dict[str, float]:
        """Effective field values (mm): per field the first class in order that sets it,
        then Default, then ``fallback``."""
        out: Dict[str, float] = dict(fallback or {})
        chain = self.class_names(net)
        if "Default" not in chain:
            chain = chain + ["Default"]
        for name in reversed(chain):
            out.update(self.classes.get(name) or {})
        return out


def resolver_for(board: Any, board_path: Optional[str] = None) -> NetclassResolver:
    """Shorthand for :meth:`NetclassResolver.from_board`."""
    return NetclassResolver.from_board(board, board_path)


def class_matcher(resolver: NetclassResolver) -> Callable[[str], str]:
    """``net -> class name`` callable (handy as a sort/group key)."""
    return resolver.class_of
