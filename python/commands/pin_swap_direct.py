"""swap_pins: one checked pin swap on an MCU (BC_Player wishlist "Workflow speed" #3).

``swap_pins(ref, a, b)`` swaps the nets of two pins of ``ref``:

1. the check: each pin's function must exist on the other pin. A pin's function is the
   alternate selected on the placed symbol (KiCad's per-pin ``alternate``), or the one the
   caller names (``need: {pin: "TIM2"}``); the other pin's functions are its name plus the
   ``alternate`` entries of its symbol pin (``lib_symbols`` of the schematic), or a
   caller ``table: {pin: [functions]}``. ``match: "peripheral"`` (default) compares the
   peripheral part (``TIM2_CH1`` ~ ``TIM2_CH3``, ``SAI1_SD_A`` ~ ``SAI1_SD_B``),
   ``"exact"`` the whole name. Without anything to check the swap is refused unless
   ``force: true``.
2. the board: the two pads trade nets; the copper that touches each pad (it belonged to
   the old net) is reported as invalid, and removed with ``ripStubs: true``.
3. the schematic (``writeBack: "schematic"``): the labels on the two pins trade names
   (the same machinery as ``plan_pin_swaps``), then KiCad's netlist is checked.

The schematic swap machinery is ``pin_swap_schematic`` (shared with ``plan_pin_swaps``).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("kicad_interface")


def _fail(message: str, details: Any = None, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    out.update(extra)
    out.setdefault("_skipAutoSave", True)
    return out


def peripheral(fn: str) -> str:
    """``TIM2_CH1`` -> ``TIM2``; ``SAI1_SD_A`` -> ``SAI1``; ``I2S2_SD`` -> ``I2S2``;
    ``USART1_TX`` -> ``USART1``; a bare name stays itself."""
    fn = (fn or "").strip().upper()
    head = re.split(r"[_/\s]", fn, maxsplit=1)[0]
    return head or fn


def _matches(want: str, offered: List[str], mode: str) -> Optional[str]:
    if mode == "exact":
        return next((f for f in offered if f.upper() == want.upper()), None)
    wp = peripheral(want)
    return next((f for f in offered if peripheral(f) == wp or f.upper() == want.upper()), None)


def symbol_pins(sheet: Path, ref: str) -> Dict[str, Dict[str, Any]]:
    """Per pin number of the placed symbol ``ref`` on ``sheet``: {name, alternates,
    selected} from the sheet's lib_symbols and the instance's per-pin alternate."""
    from commands.schematic_connectivity import _load_sexp
    from commands.schematic_pin_roles import _child, _symbol_refs, _tag, _walk

    sexp = _load_sexp(sheet, {})
    placed = None
    for item in sexp[1:]:
        if _tag(item) == "symbol" and ref in _symbol_refs(item):
            placed = item
            break
    if placed is None:
        return {}
    lib_id_item = _child(placed, "lib_id")
    lib_id = str(lib_id_item[1]) if lib_id_item and len(lib_id_item) > 1 else ""
    selected: Dict[str, str] = {}
    for pin in placed[1:]:
        if _tag(pin) == "pin" and len(pin) > 1:
            alt = _child(pin, "alternate")
            if alt is not None and len(alt) > 1:
                selected[str(pin[1])] = str(alt[1])
    out: Dict[str, Dict[str, Any]] = {}
    lib = _child(sexp, "lib_symbols") or []
    for sym in lib[1:]:
        if _tag(sym) != "symbol" or len(sym) < 2 or str(sym[1]) != lib_id:
            continue
        for pin in _walk(sym, "pin"):
            num = _child(pin, "number")
            pname = _child(pin, "name")
            if not num or len(num) < 2:
                continue
            alts = [str(a[1]) for a in pin[1:] if _tag(a) == "alternate" and len(a) > 1]
            out[str(num[1])] = {
                "name": str(pname[1]) if pname and len(pname) > 1 else "",
                "alternates": alts,
            }
    for pin_num, chosen in selected.items():
        out.setdefault(pin_num, {"name": "", "alternates": []})["selected"] = chosen
    return out


def swap_pins(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    from commands import pin_swap_schematic as pss
    from commands import schematic_pin_roles as pin_roles
    from commands.stage_placement import StagePlacementCommands
    from commands.placement_board import board_file

    ref = params.get("ref")
    a_spec, b_spec = params.get("a"), params.get("b")
    if not ref or a_spec is None or b_spec is None:
        return _fail("ref, a and b are required (pin numbers or pin names)")
    fp = board.FindFootprintByReference(str(ref))
    if fp is None:
        return _fail(f"Footprint not found: {ref}")
    mode = str(params.get("match") or "peripheral")
    if mode not in ("peripheral", "exact"):
        return _fail("match must be 'peripheral' or 'exact'")
    write_back = str(params.get("writeBack") or "schematic")
    if write_back not in ("schematic", "none"):
        return _fail("writeBack must be 'schematic' or 'none'")
    dry = bool(params.get("dryRun", False))
    bfile = board_file(board)
    sch_root = (
        Path(params["schematicPath"])
        if params.get("schematicPath")
        else pin_roles.root_schematic_for(bfile)
    )
    sheet = None
    sym: Dict[str, Dict[str, Any]] = {}
    if sch_root is not None and Path(sch_root).is_file():
        try:
            from commands.schematic_connectivity import find_root_schematic

            sheet = pss.find_symbol_sheet(find_root_schematic(Path(sch_root)), str(ref))
            if sheet is not None:
                sym = symbol_pins(sheet, str(ref))
        except Exception as exc:
            logger.warning(f"swap_pins: schematic not read: {exc}")
    pads = {str(p.GetNumber()): p for p in fp.Pads()}

    def resolve(spec: Any) -> Optional[str]:
        s = str(spec)
        if s in pads:
            return s
        for num, info in sym.items():
            if info.get("name", "").upper() == s.upper() and num in pads:
                return num
        for num, pad in pads.items():
            try:
                if (pad.GetPinFunction() or "").upper() == s.upper():
                    return num
            except Exception:
                continue
        return None

    a, b = resolve(a_spec), resolve(b_spec)
    if a is None or b is None:
        return _fail(f"{ref} has no pin {a_spec if a is None else b_spec}")
    if a == b:
        return _fail("a and b are the same pin")
    pa, pb = pads[a], pads[b]
    na, nb = pa.GetNetname() or "", pb.GetNetname() or ""
    if na == nb:
        return _fail(f"pins {a} and {b} are on the same net ({na or 'none'}): nothing to swap")

    table = params.get("table") or {}
    need = params.get("need") or {}

    def name_of(num: str) -> str:
        info = sym.get(num) or {}
        if info.get("name"):
            return info["name"]
        try:
            return pads[num].GetPinFunction() or ""
        except Exception:
            return ""

    def offered(num: str) -> List[str]:
        if table.get(num) is not None or table.get(name_of(num)) is not None:
            v = table.get(num) if table.get(num) is not None else table.get(name_of(num))
            return [str(x) for x in (v if isinstance(v, list) else [v])]
        info = sym.get(num) or {}
        return [x for x in [name_of(num)] + list(info.get("alternates") or []) if x]

    def needed(num: str, net: str) -> Tuple[Optional[str], str]:
        """(the function the pin's net uses, where that came from)."""
        v = need.get(num) if need.get(num) is not None else need.get(name_of(num))
        if v is not None:
            return str(v), "need"
        sel = (sym.get(num) or {}).get("selected")
        if sel:
            return sel, "selected"
        # an alternate the net is named after (net "/SPI4_MISO" on a pin offering it)
        leaf = net.rsplit("/", 1)[-1].upper()
        named = [f for f in (sym.get(num) or {}).get("alternates") or [] if f.upper() in leaf]
        if named:
            return max(named, key=len), "netName"
        return None, ""

    checks = []
    unchecked = []
    ok = True
    for src, dst, net in ((a, b, na), (b, a, nb)):
        want, source = needed(src, net)
        if not net or net.startswith("unconnected-"):
            continue
        if want is None:
            unchecked.append(f"{ref}.{src} ({net})")
            continue
        hit = _matches(want, offered(dst), mode)
        checks.append({"net": net, "from": f"{ref}.{src}", "to": f"{ref}.{dst}",
                       "function": want, "source": source, "offeredAs": hit,
                       "ok": hit is not None})  # fmt: skip
        ok = ok and hit is not None
    reply: Dict[str, Any] = {
        "success": True,
        "ref": ref,
        "pins": {a: {"name": name_of(a), "net": na}, b: {"name": name_of(b), "net": nb}},
        "checks": checks,
        "match": mode,
        "dryRun": dry,
    }
    if unchecked:
        reply["unchecked"] = unchecked
    if not ok:
        bad = next(c for c in checks if not c["ok"])
        return _fail(
            f"{bad['to']} has no {bad['function']} function ({bad['net']} needs it); "
            "nothing changed",
            {"offered": offered(bad["to"].split(".")[-1])},
            checks=checks,
        )
    if unchecked and not checks and not params.get("force"):
        return _fail(
            f"nothing to check the swap against ({', '.join(unchecked)}): select the pins' "
            "alternate functions in the schematic, pass need {pin: function} or table "
            "{pin: [functions]}, or force: true",
            {"offered": {f"{ref}.{a}": offered(a), f"{ref}.{b}": offered(b)}},
            pins=reply["pins"],
        )
    # copper that becomes invalid: items of the old net touching each pad
    invalid: List[Dict[str, Any]] = []
    stubs: List[Any] = []
    for pad, net in ((pa, na), (pb, nb)):
        for t in board.GetTracks():
            try:
                if t.GetNetname() != net:
                    continue
                hit = pad.HitTest(t.GetStart()) or pad.HitTest(t.GetEnd())
                if not hit and t.GetClass() == "PCB_VIA":
                    hit = pad.HitTest(t.GetPosition())
                if hit:
                    stubs.append(t)
                    invalid.append({"pad": f"{ref}.{pad.GetNumber()}", "net": net,
                                    "uuid": t.m_Uuid.AsString(), "kind": t.GetClass()})  # fmt: skip
            except Exception:
                continue
    reply["invalidRoutes"] = {
        "count": len(invalid),
        "nets": sorted({i["net"] for i in invalid}),
        "items": invalid[:10],
    }
    if dry:
        reply["message"] = (
            f"Would swap {ref}.{a} ({na}) <-> {ref}.{b} ({nb}); {len(invalid)} copper item(s) "
            "on the pads would become invalid"
        )
        reply["_skipAutoSave"] = True
        return reply
    # schematic first: refuse before touching the board when the labels cannot be swapped
    renames: List[Tuple[str, str, Tuple[float, float], str]] = []
    if write_back == "schematic":
        if sheet is None:
            return _fail(
                "no schematic sheet with the symbol found (pass schematicPath, or writeBack: "
                "'none' to swap on the board only)"
            )
        info = pss.pin_labels(sheet, str(ref), [a, b])
        problems = [f"pin {p}: {info[p]['problem']}" for p in (a, b) if info[p]["problem"]]
        if problems:
            return _fail("schematic labels cannot be swapped; nothing changed", problems)
        ta, tb = info[a]["labels"][0][1], info[b]["labels"][0][1]
        rows = [{"pin": a, "from": na, "to": nb}, {"pin": b, "from": nb, "to": na}]
        if not StagePlacementCommands._kinds_preserved(info, rows, {na: ta, nb: tb}):
            return _fail(
                "the swap moves a name between label kinds (local/global/hierarchical); "
                "nothing changed"
            )
        for kind, text, pos in info[a]["labels"]:
            renames.append((kind, text, pos, tb))
        for kind, text, pos in info[b]["labels"]:
            renames.append((kind, text, pos, ta))
        try:
            n = pss.rename_labels(sheet, renames)
        except ValueError as exc:
            return _fail("Schematic write-back failed (nothing written)", str(exc))
        reply["schematic"] = {"sheet": str(sheet), "labelsRenamed": n}
        if params.get("verify", True):
            reply["schematic"]["netlistCheck"] = StagePlacementCommands._verify_netlist(
                Path(sch_root), str(ref), [dict(rows[0], label=tb), dict(rows[1], label=ta)]
            )
    neta, netb = board.FindNet(na), board.FindNet(nb)
    if neta is None or netb is None:
        return _fail("a net is missing on the board", [na, nb])
    pa.SetNet(netb)
    pb.SetNet(neta)
    removed = 0
    if params.get("ripStubs"):
        from utils.board_items import delete_board_item

        for t in stubs:
            delete_board_item(board, t)
            removed += 1
        reply["invalidRoutes"]["removed"] = removed
    board.BuildConnectivity()
    reply["message"] = (
        f"Swapped {ref}.{a} ({na} -> {nb}) and {ref}.{b} ({nb} -> {na})"
        + (f"; schematic: {reply['schematic']['labelsRenamed']} label(s)" if renames else "")
        + (
            f"; {len(invalid)} copper item(s) on the pads belong to the old nets"
            + (f" ({removed} removed)" if removed else ": re-route them (ripStubs removes them)")
            if invalid
            else ""
        )
    )
    return reply
