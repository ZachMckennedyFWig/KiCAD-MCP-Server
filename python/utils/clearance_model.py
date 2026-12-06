"""Clearance between two copper items, per neighbour, as KiCad's DRC would require it.

``utils.copper_geometry.Rules`` knows the project's net classes but not the custom
``.kicad_dru`` rules. A tool that grows copper (``widen_tracks``) or picks a width for
merged fragments (``dedupe_tracks``) must not use one clearance for every neighbour:
a PWR_HI class with a voltage-graded rule needs more than the default class. This model
takes the largest of

* the net-class clearance of both nets (``Rules.clearance``),
* each item's own clearance from KiCad's rule engine (``GetOwnClearance(layer)``: local
  pad/footprint overrides and rules whose condition names only one item), recorded on
  the shape as ``meta["own"]``,
* every ``.kicad_dru`` clearance rule whose condition matches the pair (tested both
  ways round, as KiCad does) or cannot be decided by the small evaluator below,
* the board's minimum clearance.

Taking the maximum is deliberately conservative: KiCad lets a later custom rule lower a
clearance, which this model never does, so copper placed with it may stay further away
than strictly needed but never closer.

The condition evaluator understands ``A/B.NetName``, ``NetClass``, ``hasNetclass()``,
``Type`` and ``Layer`` comparisons (``==``/``!=`` with ``*``/``?`` wildcards) joined by
``&&``, ``||``, ``!`` and parentheses. Anything else evaluates to "unknown" (three-valued
logic), so an unknown term can only make a rule apply, not hide it.
"""

from __future__ import annotations

import fnmatch
import logging
import math
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

# Item description used by the evaluator: {"net", "classes": [..], "type", "layer"}.
Item = Dict[str, Any]
Tri = Optional[bool]  # True / False / None (unknown)

_TOKEN = re.compile(
    r"\s*(?:(?P<str>'[^']*'|\"[^\"]*\")|(?P<op>==|!=|&&|\|\||<=|>=|[!()<>,])"
    r"|(?P<ident>[A-Za-z_][A-Za-z0-9_.]*)|(?P<num>[0-9.]+[a-z]*))"
)

_UNIT_MM = {"mm": 1.0, "mil": 0.0254, "mils": 0.0254, "in": 25.4, "um": 0.001, "": 1.0}


def parse_length_mm(text: str) -> Optional[float]:
    """``0.3mm`` / ``12mil`` / ``0.3`` -> mm (None when unreadable)."""
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([a-z]*)\s*", str(text))
    if not m or m.group(2) not in _UNIT_MM:
        return None
    value = float(m.group(1)) * _UNIT_MM[m.group(2)]
    return value if math.isfinite(value) else None  # an absurd digit string overflows to inf


def _tokens(text: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise ValueError(f"cannot read condition near {text[pos:pos + 12]!r}")
        pos = m.end()
        for kind in ("str", "op", "ident", "num"):
            if m.group(kind) is not None:
                out.append((kind, m.group(kind)))
                break
    return out


def _and(a: Tri, b: Tri) -> Tri:
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


def _or(a: Tri, b: Tri) -> Tri:
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


def _not(a: Tri) -> Tri:
    return None if a is None else not a


Expr = Callable[[Item, Item], Tri]


class _Parser:
    def __init__(self, text: str) -> None:
        self.toks = _tokens(text)
        self.i = 0

    def peek(self) -> Optional[Tuple[str, str]]:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self) -> Tuple[str, str]:
        tok = self.peek()
        if tok is None:
            raise ValueError("condition ends early")
        self.i += 1
        return tok

    def parse(self) -> Expr:
        expr = self.or_expr()
        if self.peek() is not None:
            raise ValueError(f"unexpected {self.peek()[1]!r}")
        return expr

    def or_expr(self) -> Expr:
        left = self.and_expr()
        while self.peek() == ("op", "||"):
            self.take()
            right = self.and_expr()
            left = (lambda lf, rt: lambda a, b: _or(lf(a, b), rt(a, b)))(left, right)
        return left

    def and_expr(self) -> Expr:
        left = self.unary()
        while self.peek() == ("op", "&&"):
            self.take()
            right = self.unary()
            left = (lambda lf, rt: lambda a, b: _and(lf(a, b), rt(a, b)))(left, right)
        return left

    def unary(self) -> Expr:
        if self.peek() == ("op", "!"):
            self.take()
            inner = self.unary()
            return lambda a, b: _not(inner(a, b))
        if self.peek() == ("op", "("):
            self.take()
            inner = self.or_expr()
            if self.take() != ("op", ")"):
                raise ValueError("missing ')'")
            return inner
        return self.term()

    def value(self) -> Tuple[str, Any]:
        """('prop', (side, name)) | ('call', (side, name, args)) | ('lit', text)."""
        kind, text = self.take()
        if kind == "str":
            return "lit", text[1:-1]
        if kind == "num":
            return "lit", text
        if kind != "ident":
            raise ValueError(f"unexpected {text!r}")
        if self.peek() == ("op", "("):
            self.take()
            args: List[str] = []
            while self.peek() != ("op", ")"):
                k, t = self.take()
                if k == "str":
                    args.append(t[1:-1])
                elif (k, t) != ("op", ","):
                    args.append(t)
            self.take()
            side, _, name = text.partition(".")
            return "call", (side, name, args)
        side, _, name = text.partition(".")
        return "prop", (side, name)

    def term(self) -> Expr:
        left = self.value()
        tok = self.peek()
        if tok is not None and tok[0] == "op" and tok[1] in ("==", "!=", "<", ">", "<=", ">="):
            op = self.take()[1]
            right = self.value()
            return _compare(left, op, right)
        return _truthy(left)


def _side(item_a: Item, item_b: Item, side: str) -> Optional[Item]:
    return {"A": item_a, "B": item_b}.get(side)


def _prop(item: Item, name: str) -> Optional[List[str]]:
    """Values of a property (several for NetClass), or None when unsupported."""
    key = name.lower()
    if key == "netname":
        return [item.get("net") or ""]
    if key == "netclass":
        return list(item.get("classes") or ["Default"])
    if key == "type":
        return [item.get("type") or ""]
    if key == "layer":
        return [item.get("layer") or ""] if item.get("layer") else None
    return None


def _resolve(val: Tuple[str, Any], a: Item, b: Item) -> Optional[List[str]]:
    kind, data = val
    if kind == "lit":
        return [str(data)]
    if kind == "prop":
        item = _side(a, b, data[0])
        return None if item is None else _prop(item, data[1])
    return None


def _match(value: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(value.lower(), pattern.lower())


def _compare(left, op: str, right) -> Expr:
    def run(a: Item, b: Item) -> Tri:
        if op not in ("==", "!="):
            return None
        lv, rv = _resolve(left, a, b), _resolve(right, a, b)
        if lv is None or rv is None:
            return None
        if right[0] == "lit":
            hit = any(_match(v, rv[0]) for v in lv)
        elif left[0] == "lit":
            hit = any(_match(v, lv[0]) for v in rv)
        else:
            hit = bool(set(v.lower() for v in lv) & set(v.lower() for v in rv))
        return hit if op == "==" else not hit

    return run


def _truthy(val) -> Expr:
    kind, data = val

    def run(a: Item, b: Item) -> Tri:
        if kind != "call":
            return None
        item = _side(a, b, data[0])
        if item is None:
            return None
        fn = data[1].lower()
        if fn == "hasnetclass" and data[2]:
            return any(_match(c, data[2][0]) for c in (item.get("classes") or ["Default"]))
        if fn == "isplated":
            return None
        return None

    return run


def compile_condition(text: Optional[str]) -> Expr:
    """A three-valued predicate over (A, B); an unreadable condition is always unknown."""
    if not text or not str(text).strip():
        return lambda a, b: True
    try:
        return _Parser(str(text)).parse()
    except ValueError as exc:
        logger.debug(f"clearance model: condition {text!r} not understood ({exc})")
        return lambda a, b: None


def _layer_matches(rule_layer: Optional[str], layer: Optional[str]) -> bool:
    if not rule_layer or not layer:
        return True
    rl = rule_layer.strip().strip('"').lower()
    ln = layer.lower()
    if rl == "outer":
        return ln in ("f.cu", "b.cu")
    if rl == "inner":
        return ln not in ("f.cu", "b.cu")
    return _match(ln, rl)


class DruClearanceRule:
    def __init__(self, name: str, condition: Optional[str], layer: Optional[str], mm: float):
        self.name = name
        self.condition = condition
        self.layer = layer
        self.mm = mm
        self.expr = compile_condition(condition)

    def applies(self, a: Item, b: Item, layer: Optional[str]) -> bool:
        """Matches (or might match) the pair, either way round, on this layer."""
        if not _layer_matches(self.layer, layer):
            return False
        return self.expr(a, b) is not False or self.expr(b, a) is not False


def parse_clearance_rules(dru_text: str) -> List[DruClearanceRule]:
    """The ``clearance`` constraints (with a ``min``) of a ``.kicad_dru`` text."""
    if not dru_text or not dru_text.strip():
        return []
    try:
        from utils.kicad_dru import parse_rules_file

        parsed = parse_rules_file(dru_text)
    except Exception as exc:
        logger.debug(f"clearance model: .kicad_dru unreadable ({exc})")
        return []
    out = []
    for rule in parsed.get("rules", []):
        for c in rule.get("constraints") or []:
            if c.get("type") != "clearance" or c.get("min") is None:
                continue
            mm = parse_length_mm(c["min"])
            if mm is None:
                continue
            out.append(
                DruClearanceRule(
                    rule.get("name") or "", rule.get("condition"), rule.get("layer"), mm
                )
            )
    return out


class ClearanceModel:
    """Required clearance (mm) between two copper items. See the module docstring."""

    def __init__(self, rules: Any, dru_rules: Sequence[DruClearanceRule] = ()) -> None:
        self.rules = rules
        self.dru_rules = list(dru_rules)
        self._pair_cache: Dict[Tuple[Any, ...], float] = {}

    @classmethod
    def for_board(cls, board: Any, rules: Any = None) -> "ClearanceModel":
        from utils import copper_geometry as cg

        rules = rules or cg.Rules(board)
        dru_text = ""
        try:
            path = board.GetFileName()
        except Exception:
            path = None
        if path:
            dru = os.path.splitext(path)[0] + ".kicad_dru"
            if os.path.isfile(dru):
                try:
                    with open(dru, "r", encoding="utf-8") as fh:
                        dru_text = fh.read()
                except OSError:
                    dru_text = ""
        return cls(rules, parse_clearance_rules(dru_text))

    def item(self, net: str, kind: str, layer: Optional[str]) -> Item:
        if not net:
            classes = ["Default"]
        elif hasattr(self.rules, "classes_of"):
            # every class KiCad merges into the net's composite (A.hasNetclass semantics)
            classes = list(self.rules.classes_of(net))
        else:
            classes = [self.rules.class_of(net)]
        if "Default" not in classes:
            classes.append("Default")
        return {
            "net": net or "",
            "classes": classes,
            "type": {"track": "Track", "arc": "Track", "via": "Via", "pad": "Pad"}.get(kind, kind),
            "layer": layer,
        }

    def pair(
        self,
        net_a: str,
        kind_a: str,
        net_b: str,
        kind_b: str,
        layer: Optional[str] = None,
        own_a: float = 0.0,
        own_b: float = 0.0,
    ) -> float:
        key = (net_a, kind_a, net_b, kind_b, layer)
        base = self._pair_cache.get(key)
        if base is None:
            base = max(self.rules.clearance(net_a, net_b), getattr(self.rules, "min_clearance", 0))
            if self.dru_rules:
                a = self.item(net_a, kind_a, layer)
                b = self.item(net_b, kind_b, layer)
                for r in self.dru_rules:
                    if r.mm > base and r.applies(a, b, layer):
                        base = r.mm
            self._pair_cache[key] = base
        return max(base, own_a, own_b)


def own_clearance_mm(item: Any, layer_id: Optional[int]) -> float:
    """KiCad's own clearance of ``item`` on ``layer_id`` (0 when unavailable).

    After a rule change in this session (``utils.rules_cache``, MCP_ISSUES #120) the board's
    DRC engine still answers with the old rules, so only the item's local overrides (pad,
    footprint) are used; the net-class and ``.kicad_dru`` clearances come from the project
    files through :class:`ClearanceModel`.
    """
    if layer_id is None:
        return 0.0
    from utils import rules_cache

    try:
        board = item.GetBoard() if rules_cache.generation() else None
    except Exception:
        board = None
    if board is not None and rules_cache.engine_stale(board):
        return local_clearance_mm(item)
    try:
        return float(item.GetOwnClearance(layer_id)) / 1_000_000.0
    except Exception:
        return 0.0


def local_clearance_mm(item: Any) -> float:
    """The largest local clearance override of ``item`` and its footprint (0 when none)."""
    best = 0.0
    owners = [item]
    try:
        parent = item.GetParentFootprint()
        if parent is not None:
            owners.append(parent)
    except Exception:
        pass
    for owner in owners:
        try:
            value = owner.GetLocalClearance()
        except Exception:
            continue
        if isinstance(value, (int, float)) and value > 0:
            best = max(best, float(value) / 1_000_000.0)
    return best
