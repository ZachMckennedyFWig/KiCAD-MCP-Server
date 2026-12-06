"""route_tiers: route a board tier by tier, each tier gated before the next one starts
(MCP_WISHLIST workflow speed #4).

A tier is ``{name, nets | classes | globs, tool, params, gate, onFail}``: the nets it owns (exact
names, net classes, fnmatch globs; their union), the routing tool that routes them (route_nets
by default; any of TIER_TOOLS), that tool's own params, and the gate it must pass:

* ``drc``: no in-process DRC violation (``region_violations``) on the copper the tier added;
* ``maxOpens`` (default 0): the tier's nets have at most this many unjoined pad groups left
  (KiCad's connectivity);
* ``maxVias`` / ``maxLength``: vias / track mm on the tier's nets;
* ``boxed``: audit_escapes counts no more boxed fine-pitch pins than before the tier (a tier
  that walls in a later tier's pins fails here, not three tiers later).

Each tier runs after a checkpoint. A tier that fails its gate is reverted and the run stops
(``onFail`` 'stop', default), reverted and the run goes on ('revert'), or kept ('keep').
``lockEach`` locks the copper of every tier that passed, so later tiers route around it.
"""

from __future__ import annotations

import fnmatch
import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

logger = logging.getLogger("kicad_interface")

TIER_TOOLS = (
    "route_nets",
    "autoroute",
    "route_connection",
    "route_power_tree",
    "route_diff_pair",
    "route_bus",
    "fanout_to_planes",
    "complete_opens",
)
ON_FAIL = ("stop", "revert", "keep")
DEFAULT_MAX_SECONDS = 3600.0
LISTED_NETS = 12
#: params route_tiers owns; a tier's params cannot set them on the tool call
_RESERVED = ("async", "notifyFile")


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _schema_props(tool: str) -> Set[str]:
    try:
        from schemas.tool_schemas import TOOL_SCHEMAS

        return set(TOOL_SCHEMAS[tool]["inputSchema"]["properties"])
    except Exception:
        return set()


def _str_list(v: Any, key: str) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"{key} must be a list of strings")
    return list(v)


def _opt_num(d: Dict[str, Any], key: str, lo: float = 0.0) -> Optional[float]:
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < lo:
        raise ValueError(f"{key} must be a number >= {lo}")
    return float(v)


def parse_tiers(raw: Any) -> List[Dict[str, Any]]:
    """Validated tiers (defaults filled in); ValueError on a bad spec."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("tiers must be a non-empty list of {name, nets|classes|globs, tool}")
    out = []
    names: Set[str] = set()
    for i, t in enumerate(raw):
        if not isinstance(t, dict):
            raise ValueError(f"tier {i + 1} must be an object")
        name = str(t.get("name") or f"tier{i + 1}")
        if name in names:
            raise ValueError(f"tier name {name!r} is used twice")
        names.add(name)
        tool = str(t.get("tool") or "route_nets")
        if tool not in TIER_TOOLS:
            raise ValueError(f"tier {name}: tool {tool!r} is not a routing tool; use {TIER_TOOLS}")
        sel = {k: _str_list(t.get(k), f"tier {name}: {k}") for k in ("nets", "classes", "globs")}
        if not any(sel.values()):
            raise ValueError(f"tier {name}: give nets, classes or globs")
        params = t.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"tier {name}: params must be an object")
        gate_in = t.get("gate") or {}
        if not isinstance(gate_in, dict):
            raise ValueError(f"tier {name}: gate must be an object")
        unknown = set(gate_in) - {"drc", "maxOpens", "maxVias", "maxLength", "boxed"}
        if unknown:
            raise ValueError(f"tier {name}: unknown gate keys {sorted(unknown)}")
        gate = {
            "drc": gate_in.get("drc", True) is not False,
            "maxOpens": int(_opt_num(gate_in, "maxOpens") or 0),
            "maxVias": _opt_num(gate_in, "maxVias"),
            "maxLength": _opt_num(gate_in, "maxLength"),
            "boxed": gate_in.get("boxed", True) is not False,
        }
        on_fail = str(t.get("onFail") or "stop")
        if on_fail not in ON_FAIL:
            raise ValueError(f"tier {name}: onFail must be one of {ON_FAIL}")
        out.append(
            {
                "name": name,
                "tool": tool,
                **sel,
                "params": {k: v for k, v in params.items() if k not in _RESERVED},
                "gate": gate,
                "onFail": on_fail,
            }
        )
    return out


def tier_nets(tier: Dict[str, Any], all_nets: Sequence[str], class_of: Callable[[str], str]):
    """(nets, missing): the union of the tier's exact nets, class members and glob matches;
    ``missing`` lists exact names / classes / globs that matched nothing."""
    have = set(all_nets)
    nets: Set[str] = set()
    missing: List[str] = []
    for n in tier["nets"]:
        if n in have:
            nets.add(n)
        else:
            missing.append(n)
    for c in tier["classes"]:
        hit = {n for n in all_nets if class_of(n) == c}
        nets |= hit
        if not hit:
            missing.append(f"class {c}")
    for g in tier["globs"]:
        hit = {n for n in all_nets if fnmatch.fnmatchcase(n, g)}
        nets |= hit
        if not hit:
            missing.append(f"glob {g}")
    return sorted(nets), missing


def _board_nets(board: Any) -> List[str]:
    out = set()
    for fp in board.GetFootprints():
        for p in fp.Pads():
            n = p.GetNetname() or ""
            if n and not n.lower().startswith("unconnected"):
                out.add(n)
    return sorted(out)


def net_copper(board: Any, nets: Set[str]) -> Dict[str, Any]:
    """uuids, vias and track mm of the tracks/vias on ``nets``."""
    import pcbnew

    uuids: Set[str] = set()
    vias = 0
    length = 0.0
    for t in board.GetTracks():
        if t.GetNetname() not in nets:
            continue
        uuids.add(t.m_Uuid.AsString())
        if t.GetClass() == "PCB_VIA":
            vias += 1
        else:
            try:
                length += float(t.GetLength())
            except Exception:
                s, e = t.GetStart(), t.GetEnd()
                length += math.hypot(e.x - s.x, e.y - s.y)
    return {"uuids": uuids, "vias": vias, "lengthMm": round(pcbnew.ToMM(int(length)), 2)}


def lock_nets(board: Any, nets: Set[str]) -> int:
    n = 0
    for t in board.GetTracks():
        if t.GetNetname() in nets and not t.IsLocked():
            t.SetLocked(True)
            n += 1
    return n


def _brief(reply: Any) -> Dict[str, Any]:
    if not isinstance(reply, dict):
        return {"success": True}
    out = {k: reply[k] for k in ("success", "message") if k in reply}
    if "message" in out:
        out["message"] = str(out["message"])[:240]
    return out


class RouteTiers:
    def __init__(self, iface: Any) -> None:
        self.iface = iface

    @property
    def board(self) -> Any:
        return getattr(self.iface, "board", None)

    def _board_path(self) -> Optional[str]:
        try:
            return self.iface._current_board_path()
        except Exception:
            return None

    def _call(self, name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            r = self.iface.handle_command(name, dict(params))
        except Exception as exc:
            return {"success": False, "message": f"{name}: {type(exc).__name__}: {exc}"}
        return r if isinstance(r, dict) else {"success": True, "value": r}

    def _boxed(self) -> Optional[int]:
        r = self._call("audit_escapes", {"detail": "summary", "limit": 0})
        b = r.get("boxed") if r.get("success") is not False else None
        return int(b) if isinstance(b, (int, float)) else None

    def _opens(self, nets: Sequence[str]) -> Optional[int]:
        from commands.copper_normalize import _kicad_groups

        groups = _kicad_groups(self.board, nets)
        if groups is None:
            return None
        return sum(max(0, g - 1) for g in groups.values())

    def _drc(self, new_uuids: Set[str]) -> List[Dict[str, Any]]:
        if not new_uuids:
            return []
        from commands.region_check import region_violations

        return region_violations(self.board, board_path=self._board_path(), uuids=new_uuids)

    def _progress(self, message: str, fraction: Optional[float] = None) -> None:
        logger.info(f"route_tiers: {message}")
        try:
            from commands.completion import _emit

            _emit("progress", message=message, fraction=fraction)
        except Exception:
            pass

    # ------------------------------------------------------------------ the tool

    def route_tiers(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None or not self._board_path():
            return _fail("No board is loaded", "Load or open a board first")
        try:
            tiers = parse_tiers(params.get("tiers"))
            budget = _opt_num(params, "maxSeconds", 1.0) or DEFAULT_MAX_SECONDS
        except ValueError as exc:
            return _fail("Invalid route_tiers request", str(exc))
        lock_each = params.get("lockEach") is True
        if params.get("async") and not params.get("dryRun"):
            from commands.completion import CompletionCommands

            return CompletionCommands(self.iface)._async("route_tiers", params, budget)
        t0 = time.time()
        from utils import copper_geometry as cg

        rules = cg.Rules(board, self._board_path())
        all_nets = _board_nets(board)
        plan = []
        taken: Dict[str, str] = {}
        for t in tiers:
            nets, missing = tier_nets(t, all_nets, rules.class_of)
            dup = [n for n in nets if n in taken]
            nets = [n for n in nets if n not in taken]  # a net belongs to its first tier
            for n in nets:
                taken[n] = t["name"]
            row = {
                "name": t["name"],
                "tool": t["tool"],
                "nets": len(nets),
                "netList": nets[:LISTED_NETS],
                "call": self._call_mode(t),
            }
            if missing:
                row["matchedNothing"] = missing
            if dup:
                row["inEarlierTier"] = len(dup)
            plan.append((t, nets, row))
        if params.get("dryRun"):
            return {
                "success": True,
                "dryRun": True,
                "tiers": [r for _t, _n, r in plan],
                "message": f"{len(plan)} tier(s) planned; nothing routed",
                "_skipAutoSave": True,
            }
        deadline = t0 + budget
        rows: List[Dict[str, Any]] = []
        kept = 0
        stopped: Optional[str] = None
        for i, (tier, nets, row) in enumerate(plan):
            if time.time() > deadline:
                stopped = f"maxSeconds before tier {tier['name']}"
                break
            if not nets:
                rows.append(dict(row, skipped="no nets"))
                continue
            self._progress(
                f"tier {i + 1}/{len(plan)} {tier['name']}: {tier['tool']} on {len(nets)} net(s)",
                i / max(1, len(plan)),
            )
            rows.append(self._run_tier(tier, nets, row, lock_each, deadline))
            last = rows[-1]
            if last.get("kept"):
                kept += 1
            if not last.get("passed") and tier["onFail"] == "stop":
                stopped = f"tier {tier['name']} failed its gate"
                break
        passed = sum(1 for r in rows if r.get("passed"))
        out: Dict[str, Any] = {
            "success": True,
            "tiers": rows,
            "passed": passed,
            "failed": sum(1 for r in rows if r.get("passed") is False),
            "seconds": round(time.time() - t0, 1),
        }
        if stopped:
            out["stoppedAt"] = stopped
        out["message"] = (
            f"{passed} of {len(plan)} tier(s) passed their gate"
            + (f"; stopped: {stopped}" if stopped else "")
            + "".join(
                f"; {r['name']}: {', '.join(r['failures'])}" for r in rows if r.get("failures")
            )
        )
        if kept == 0:
            out["_skipAutoSave"] = True
        return out

    @staticmethod
    def _call_mode(tier: Dict[str, Any]) -> str:
        props = _schema_props(tier["tool"])
        if "nets" in tier["params"] or "net" in tier["params"]:
            return "once (params name the nets)"
        if "nets" in props:
            return "once with nets"
        if "net" in props:
            return "once per net"
        return "once (tool takes no net list)"

    def _run_tier(
        self,
        tier: Dict[str, Any],
        nets: List[str],
        row: Dict[str, Any],
        lock_each: bool,
        deadline: float,
    ) -> Dict[str, Any]:
        from commands.checkpoints import create_checkpoint, revert_checkpoint

        t1 = time.time()
        net_set = set(nets)
        gate = tier["gate"]
        boxed_before = self._boxed() if gate["boxed"] else None
        before = net_copper(self.board, net_set)
        cp = create_checkpoint(self.iface, f"route_tiers {tier['name']}")["id"]
        mode = self._call_mode(tier)
        replies = []
        p = dict(tier["params"])
        if "maxSeconds" in _schema_props(tier["tool"]):
            # a tier never runs past the run's maxSeconds (given: capped; unset: only near the end)
            left = max(5.0, deadline - time.time())
            if p.get("maxSeconds") is not None:
                try:
                    p["maxSeconds"] = min(float(p["maxSeconds"]), left)
                except (TypeError, ValueError):
                    pass
            elif left < 600:
                p["maxSeconds"] = left
        if mode == "once with nets":
            replies.append(self._call(tier["tool"], dict(p, nets=nets)))
        elif mode == "once per net":
            for n in nets:
                if time.time() > deadline:
                    break
                replies.append(self._call(tier["tool"], dict(p, net=n)))
        else:
            replies.append(self._call(tier["tool"], p))
        failures: List[str] = []
        bad = [r for r in replies if r.get("success") is False]
        if bad and len(bad) == len(replies):
            failures.append(f"{tier['tool']} failed: {str(bad[0].get('message'))[:160]}")
        after = net_copper(self.board, net_set)
        new = after["uuids"] - before["uuids"]
        g: Dict[str, Any] = {"vias": after["vias"], "lengthMm": after["lengthMm"]}
        opens = self._opens(nets)
        g["opens"] = opens
        if opens is None:
            failures.append("opens: connectivity unreadable")
        elif opens > gate["maxOpens"]:
            failures.append(f"opens {opens} > {gate['maxOpens']}")
        if gate["drc"]:
            try:
                drc = self._drc(new)
            except Exception as exc:
                logger.warning(f"route_tiers: region DRC failed: {exc}")
                drc = []
                g["drcError"] = f"{type(exc).__name__}: {exc}"[:160]
            g["drc"] = len(drc)
            if drc:
                failures.append(f"DRC {len(drc)} on the tier's new copper")
                g["drcItems"] = [
                    {k: d.get(k) for k in ("kind", "net", "other", "layer", "at", "gapMm")}
                    for d in drc[:5]
                ]
        if gate["maxVias"] is not None and after["vias"] > gate["maxVias"]:
            failures.append(f"vias {after['vias']} > {gate['maxVias']:g}")
        if gate["maxLength"] is not None and after["lengthMm"] > gate["maxLength"]:
            failures.append(f"length {after['lengthMm']} mm > {gate['maxLength']:g} mm")
        if gate["boxed"]:
            boxed_after = self._boxed()
            g["boxed"] = [boxed_before, boxed_after]
            if boxed_before is not None and boxed_after is not None and boxed_after > boxed_before:
                failures.append(f"boxed pins {boxed_before} -> {boxed_after} (audit_escapes)")
        passed = not failures
        out = dict(row, passed=passed, gate=g, added=len(new), reply=_brief(replies[-1]))
        if len(replies) > 1:
            out["calls"] = len(replies)
            out["callsFailed"] = len(bad)
        if failures:
            out["failures"] = failures
        if passed or tier["onFail"] == "keep":
            out["kept"] = True
            if lock_each and passed:
                out["locked"] = lock_nets(self.board, net_set)
        else:
            try:
                revert_checkpoint(self.iface, cp)
                out["kept"] = False
                out["reverted"] = True
            except Exception as exc:
                out["kept"] = True
                out["revertError"] = f"{type(exc).__name__}: {exc}"[:200]
        out["seconds"] = round(time.time() - t1, 1)
        return out


def route_tiers_routes(iface: Any) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    return {"route_tiers": RouteTiers(iface).route_tiers}
