"""Neck-down preflight (MCP_ISSUES #84): per net class, the narrowest pin pitch its nets land on
against ``width + 2 x clearance``.

A PWR (0.2 mm) or PWR_HI (0.3 mm) class whose nets end on 0.4-0.65 mm pitch pins cannot reach
those pins at class width; without a neck-down (``set_neck_down``) the routers either skip the
net or draw it thinner than the class allows. ``route_board`` and ``complete_opens`` run this
before routing and warn with the ``set_neck_down`` call that would fix it.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from utils import copper_geometry as cg


def neck_down_preflight(
    board: Any, board_path: Optional[str] = None, limit: int = 10
) -> Dict[str, Any]:
    """``{classes: [{class, width, clearance, needMm, pitchMm, pin, nets}], warnings: [str]}``:
    the classes whose ``width + 2 x clearance`` exceeds the centre-to-centre distance from one
    of their pads to the nearest other-net pad of the same footprint, and that have no
    neck-down in ``<project>.kicad_mcp.json``."""
    rules = cg.Rules(board, board_path)
    neck: Dict[str, Any] = {}
    if board_path:
        try:
            from utils import mcp_project_settings

            neck = mcp_project_settings.neck_down(board_path)
        except Exception:
            neck = {}
    worst: Dict[str, Dict[str, Any]] = {}
    nets_of: Dict[str, set] = {}
    for fp in board.GetFootprints():
        pads = []
        for p in fp.Pads():
            pos = p.GetPosition()
            pads.append((p, p.GetNetname() or "", cg.mm(pos.x), cg.mm(pos.y)))
        if len(pads) < 3:
            continue
        ref = fp.GetReference()
        for i, (pad, net, x, y) in enumerate(pads):
            if not net or net.lower().startswith("unconnected"):
                continue
            pitch = min(
                (
                    math.hypot(x - qx, y - qy)
                    for j, (_q, qn, qx, qy) in enumerate(pads)
                    if j != i and qn != net
                ),
                default=None,
            )
            if pitch is None or pitch <= 1e-6:
                continue
            cls = rules.class_of(net)
            r = rules.for_net(net)
            need = float(r["track_width"]) + 2.0 * float(r["clearance"])
            if need <= pitch + 1e-6:
                continue
            nets_of.setdefault(cls, set()).add(net)
            row = worst.get(cls)
            if row is None or pitch < row["pitchMm"]:
                worst[cls] = {
                    "class": cls,
                    "width": round(float(r["track_width"]), 3),
                    "clearance": round(float(r["clearance"]), 3),
                    "needMm": round(need, 3),
                    "pitchMm": round(pitch, 3),
                    "pin": f"{ref}.{pad.GetNumber()}",
                }
    rows: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for cls in sorted(worst, key=lambda c: worst[c]["pitchMm"]):
        if cls in neck:
            continue
        row = dict(worst[cls], nets=len(nets_of.get(cls, ())))
        rows.append(row)
        neck_w = max(0.1, round(row["pitchMm"] - 2 * row["clearance"], 3))
        warnings.append(
            f"net class {cls} ({row['width']} mm + 2 x {row['clearance']} mm = {row['needMm']} mm) "
            f"lands on pins {row['pitchMm']} mm apart ({row['pin']}, {row['nets']} net(s)) with no "
            f"neck-down: the routers cannot reach those pins at class width. Suggest "
            f"set_neck_down(netClass='{cls}', width<={neck_w}, clearance=...) (MCP_ISSUES #84)"
        )
    return {"classes": rows[:limit], "warnings": warnings[:limit]}
