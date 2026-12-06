"""Power-stage placement by optimisation (``place_power_stage``; spec 4.1, lab E9).

Pure Python on the plain part data of ``placement_board`` (no pcbnew), so the search can
run in a background job thread and is testable with the stubbed pcbnew.

A switching stage routes cleanly when the parts around the IC leave in the same angular
order as the pins they serve (a crossing-free fan-out) and the high-current loops are
short. The objective states that and simulated annealing searches for it, so it works for
any converter IC without a hand-drawn template (lab ``tools/power_stage.py``):

* per net, a minimum spanning tree over the IC's pins, the movable parts' pads and the
  fixed same-net pads in the region, weighted by current (SW 6, PMID/hot input 5, SYS 3,
  BOOT/REGN 2, by net role);
* + crossings x 6 (between stage connections, and against the IC's other pins'
  connections, so the stage does not wall in its neighbours);
* + each capacitor's GND return to the IC's nearest ground pin;
* + a small displacement term (the smallest change that achieves the same);
* + the hot-loop area (input cap -> IC -> GND for a buck; output cap for a boost; PMID cap
  for a charger), via room beside the caps' GND pads, and the datasheet layout rules as
  soft terms: inductor edge to edge with the SW pins on their side, power caps inside the
  loop, bootstrap cap beside BOOT/SW, FB/compensation parts on the quiet side, no part in
  front of another pin's escape.

Hard constraints: courtyards (+ clearance) clear every other courtyard on the same side
and keep-out area, inside the region and the board outline.
"""

import math
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from commands import fanout_geom as fg
from commands import placement_geom as pg
from utils import poly2d as g

Point = Tuple[float, float]
Rect = Tuple[float, float, float, float]

TOPOLOGIES = ("boost", "buck", "charger")

# Net roles from pin names (first) and net names.
_PIN_ROLE_RES: List[Tuple[str, "re.Pattern[str]"]] = [
    ("boot", re.compile(r"^(C?BOOT\d?|BST|BTST|BS|CB|BOOTSTRAP)$", re.I)),
    ("sw", re.compile(r"^(SW|LX|PH|SWN|SWP|SW\d|LX\d|PHASE)$", re.I)),
    ("pmid", re.compile(r"^PMID$", re.I)),
    ("regn", re.compile(r"^(REGN|VREG|VDRV|DRV|LDO|BIAS|VCC|INTVCC|PVCC)$", re.I)),
    ("fb", re.compile(r"^(V?FB\d?|COMP|SS|SS/TR|TR|ILIM|ISET|RT|FREQ|FSW|RLIM|CSS)$", re.I)),
    ("vin", re.compile(r"^(P?VIN\d?|A?VIN|IN|VBUS|VAC|VCC_IN)$", re.I)),
    ("vout", re.compile(r"^(V?OUT\d?|VO|FBOUT)$", re.I)),
    ("sys", re.compile(r"^V?SYS$", re.I)),
    ("bat", re.compile(r"^V?BAT[P+]?$", re.I)),
]
_NET_ROLE_RES: List[Tuple[str, "re.Pattern[str]"]] = [
    ("sw", re.compile(r"(^|[_/])(SW|LX|PH)\d*($|[_])", re.I)),
    ("boot", re.compile(r"(BOOT|BTST|BST)(?![A-Z])", re.I)),
    ("pmid", re.compile(r"PMID", re.I)),
    ("regn", re.compile(r"(REGN|VREG|VDRV)", re.I)),
    ("fb", re.compile(r"(^|[_/])(V?FB|COMP|ILIM|ISET)\d*($|[_])", re.I)),
    ("vin", re.compile(r"(VIN|VBUS|VAC)", re.I)),
    ("vout", re.compile(r"VOUT", re.I)),
    ("sys", re.compile(r"(^|[_/])V?SYS($|[_])", re.I)),
    ("bat", re.compile(r"(^|[_/])V?BAT($|[_+])", re.I)),
]

# Current weights per role and topology (lab E9: SW 6, PMID 5, SYS 3, BTST/REGN 2).
_WEIGHTS = {
    "charger": {"sw": 6, "pmid": 5, "sys": 3, "boot": 2, "regn": 2},
    "buck": {"sw": 6, "vin": 5, "vout": 3, "boot": 2, "regn": 2},
    "boost": {"sw": 6, "vout": 5, "vin": 3, "boot": 2, "regn": 2},
}
HOT_ROLE = {"charger": "pmid", "buck": "vin", "boost": "vout"}
ROLE_NAMES = ("sw", "boot", "pmid", "regn", "fb", "vin", "vout", "sys", "bat", "other")
POWER_ROLES = ("vin", "vout", "sys", "bat", "pmid")

DEFAULT_TERMS = {
    "crossings": 6.0,
    "gndReturn": 1.0,
    "displacement": 0.05,
    "loopArea": 1.0,
    "viaRoom": 3.0,
    "rules": 1.0,
}

STAGE_PREFIXES = ("C", "L", "R", "FB", "D")
# MCP_ISSUES #77: a hot loop is never thinner than this (mm) along its path, and the
# hot-loop cap's pad should sit within HOT_CAP_MAX_MM of its power pin.
LOOP_WIDTH_MM = 0.5
HOT_CAP_MAX_MM = 2.0
HOT_CAP_WEIGHT = 10.0
# Soft-rule penalty per escape lane a part sits in (a crossing costs 6).
LANE_PENALTY = 2.0


def role_of(net: str, pin_names: Sequence[str] = (), exclude: Sequence[str] = ()) -> str:
    """The stage role of a net (sw, boot, pmid, regn, fb, vin, vout, sys, bat, gnd, other)."""
    if pg.is_ground(net):
        return "gnd"
    for name in pin_names:
        name = (name or "").strip().lstrip("~{").rstrip("}")
        for role, rx in _PIN_ROLE_RES:
            if name and role not in exclude and rx.match(name):
                return role
    leaf = pg.net_leaf(net)
    for role, rx in _NET_ROLE_RES:
        if role not in exclude and rx.search(leaf):
            return role
    return "other"


def _named_role(name: str, role: str) -> bool:
    """The pin name itself says the role (``VIN``, ``PVIN``), not only the net name."""
    name = (name or "").strip().lstrip("~{").rstrip("}")
    for r, rx in _PIN_ROLE_RES:
        if r == role:
            return bool(name and rx.match(name))
    return False


def settle_switch_nets(
    roles: Dict[str, str], ic: Dict[str, Any], parts: Sequence[Dict[str, Any]]
) -> None:
    """An inductor joins the switch node to one other net. When both its nets look like a
    switch node by name (SYS_SW and BST_SW on a boost fed from a load switch), the one
    with more IC pins is the switch node and the other is re-read without the SW role."""
    pins: Dict[str, int] = {}
    names: Dict[str, List[str]] = {}
    for pad in ic["pads"]:
        pins[pad["net"]] = pins.get(pad["net"], 0) + 1
        names.setdefault(pad["net"], []).append(pad.get("pinName") or "")
    for p in parts:
        if pg.ref_prefix(p["ref"]) != "L":
            continue
        sw = sorted(
            {pad["net"] for pad in p["pads"] if roles.get(pad["net"]) == "sw"},
            key=lambda n: (-pins.get(n, 0), n),
        )
        for n in sw[1:]:
            roles[n] = role_of(n, names.get(n, ()), exclude=("sw",))


def ic_roles(ic: Dict[str, Any]) -> Dict[str, str]:
    """``{net: role}`` over the IC's connected nets (pin names win over net names)."""
    names: Dict[str, List[str]] = {}
    for pad in ic["pads"]:
        if pg.is_connected_net(pad["net"]):
            names.setdefault(pad["net"], []).append(pad.get("pinName") or "")
    return {net: role_of(net, pins) for net, pins in names.items()}


def infer_topology(
    roles: Dict[str, str], parts: Sequence[Dict[str, Any]], ic_nets: Optional[Set[str]] = None
) -> str:
    """charger (a PMID pin, or SYS and BAT pins); boost when the inductor's other net is
    the IC's input (a VIN pin, or an IC pin while no other pin is VIN); else buck (the
    inductor's other net is the output, at most sensed by a VOUT/FB pin)."""
    rs = set(roles.values())
    if "pmid" in rs or {"sys", "bat"} <= rs:
        return "charger"
    sw = {n for n, r in roles.items() if r == "sw"}
    ic_nets = set(roles) if ic_nets is None else ic_nets
    has_vin = any(r == "vin" for n, r in roles.items() if n in ic_nets)
    for p in parts:
        if pg.ref_prefix(p["ref"]) != "L":
            continue
        nets = {pad["net"] for pad in p["pads"]}
        if not nets & sw:
            continue
        other = [n for n in nets - sw if pg.is_connected_net(n)]
        if not other:
            continue
        role = roles.get(other[0])
        if role == "vin":
            return "boost"
        if role in ("vout", "fb"):
            return "buck"
        return "boost" if other[0] in ic_nets and not has_vin else "buck"
    return "buck"


def net_weights(
    roles: Dict[str, str], topology: str, overrides: Optional[Dict[str, Any]] = None
) -> Dict[str, float]:
    """Per-net weights: the role defaults of the topology, then ``overrides`` (keys are net
    names, or role names such as ``sw`` to change a role's default)."""
    table: Dict[str, float] = {
        k: float(v) for k, v in _WEIGHTS.get(topology, _WEIGHTS["buck"]).items()
    }
    overrides = overrides or {}
    for k, v in overrides.items():
        if k in ROLE_NAMES and k not in roles:
            table[k] = float(v)
    out = {net: float(table.get(role, 1.0)) for net, role in roles.items()}
    for k, v in overrides.items():
        if k not in ROLE_NAMES or k in roles:
            out[k] = float(v)
    return out


# --------------------------------------------------------------------------- #
# templates: a movable part's pads and courtyard at each rotation
# --------------------------------------------------------------------------- #


def _norm_rot(r: float) -> float:
    v = round(float(r) % 360.0, 3)
    return 0.0 if v >= 360.0 else v


def part_templates(
    part: Dict[str, Any], rotations: Optional[Sequence[float]] = None
) -> Dict[float, Dict[str, Any]]:
    """Pad offsets and courtyard box offsets from the part's origin, per rotation.

    Built by rotating the part's current geometry about its origin by the rotation change,
    which is how KiCad turns a footprint (on either side)."""
    cur = _norm_rot(part.get("rot", 0.0))
    rots = (
        [_norm_rot(r) for r in rotations]
        if rotations
        else [_norm_rot(cur + 90 * k) for k in range(4)]
    )
    if cur not in rots:
        rots.insert(0, cur)
    ox, oy = part["x"], part["y"]
    polys = part["shape"].polys if part.get("shape") is not None else []
    out: Dict[float, Dict[str, Any]] = {}
    for rot in dict.fromkeys(rots):
        delta = rot - cur
        quarter = int(round(delta / 90.0)) % 2 == 1
        pads = []
        for pad in part["pads"]:
            dx, dy = g.rotate((pad["x"] - ox, pad["y"] - oy), delta)
            w, h = pad.get("w", 0.0), pad.get("h", 0.0)
            if quarter:
                w, h = h, w
            pads.append((pad["num"], pad["net"], dx, dy, w / 2.0, h / 2.0))
        pts = [g.rotate((x - ox, y - oy), delta) for poly in polys for x, y in poly]
        if not pts:
            pts = [(p[2] - p[4], p[3] - p[5]) for p in pads] + [
                (p[2] + p[4], p[3] + p[5]) for p in pads
            ]
        box = g.bbox(pts) if pts else (-0.5, -0.5, 0.5, 0.5)
        out[rot] = {"pads": pads, "box": box}
    return out


# --------------------------------------------------------------------------- #
# the problem
# --------------------------------------------------------------------------- #


class _Obstacle:
    __slots__ = ("bbox", "is_rect", "polys", "name")

    def __init__(self, name: str, polys: Sequence[Sequence[Point]]):
        self.name = name
        self.polys = [list(p) for p in polys if len(p) >= 3]
        self.bbox = g.bbox([q for p in self.polys for q in p]) if self.polys else (0, 0, 0, 0)
        self.is_rect = len(self.polys) == 1 and pg._is_axis_rect(self.polys[0])

    def hits(self, r: Rect) -> bool:
        b = self.bbox
        if not (r[0] < b[2] and b[0] < r[2] and r[1] < b[3] and b[1] < r[3]):
            return False
        if self.is_rect:
            return True
        return any(pg.rect_meets_polygon(r, q, True) for q in self.polys)


class StageProblem:
    """Everything the objective needs, precomputed from the board's part data."""

    def __init__(
        self,
        ic: Dict[str, Any],
        movable: Sequence[Dict[str, Any]],
        others: Sequence[Dict[str, Any]],
        *,
        region: Rect,
        outline: Sequence[Tuple[Sequence[Point], Sequence[Sequence[Point]]]] = (),
        keepouts: Sequence[Tuple[str, Sequence[Point]]] = (),
        topology: str = "auto",
        weights: Optional[Dict[str, Any]] = None,
        terms: Optional[Dict[str, Any]] = None,
        plane_nets: Optional[Set[str]] = None,
        clearance: float = 0.15,
        grid: float = 0.05,
        rotations: Optional[Sequence[float]] = None,
        lane_mm: float = 1.0,
        quiet_mm: float = 3.0,
        via_diameter: float = 0.6,
        via_clearance: float = 0.2,
    ):
        self.ic = ic
        self.mov = [p["ref"] for p in movable]
        self.parts = {p["ref"]: p for p in movable}
        self.region = tuple(region)
        self.clear = float(clearance)
        self.grid = float(grid)
        self.lane_mm = lane_mm
        self.quiet_mm = quiet_mm
        self.via_r = via_diameter / 2.0
        self.via_clr = via_clearance
        self.roles = ic_roles(ic)
        ic_nets = set(self.roles)
        for p in movable:  # nets of the stage the IC has no pin on (an inductor's output)
            for pad in p["pads"]:
                n = pad["net"]
                if pg.is_connected_net(n) and n not in self.roles:
                    self.roles[n] = role_of(n)
        settle_switch_nets(self.roles, ic, movable)
        self.topology = (
            topology if topology in TOPOLOGIES else infer_topology(self.roles, movable, ic_nets)
        )
        self.weights = net_weights(self.roles, self.topology, weights)
        self.terms = dict(DEFAULT_TERMS)
        for k, v in (terms or {}).items():
            if k in self.terms and v is not None:
                self.terms[k] = float(v)
        gnd = {n for n, r in self.roles.items() if r == "gnd"}
        for p in list(movable) + list(others):
            for pad in p["pads"]:
                if pg.is_ground(pad["net"]):
                    gnd.add(pad["net"])
        self.gnd_nets = gnd
        self.planes = set(plane_nets or set()) | gnd
        self.side = {p["ref"]: p["side"] for p in movable}
        self.tpl = {p["ref"]: part_templates(p, rotations) for p in movable}
        self.start = {p["ref"]: (p["x"], p["y"], _norm_rot(p.get("rot", 0.0))) for p in movable}
        self.kind = {r: pg.ref_prefix(r) for r in self.mov}
        self.mov_nets = {
            pad["net"] for p in movable for pad in p["pads"] if pg.is_connected_net(pad["net"])
        }
        self.part_nets = {
            p["ref"]: {pad["net"] for pad in p["pads"] if pg.is_connected_net(pad["net"])}
            for p in movable
        }
        R = self.region
        # obstacles per side: other parts' courtyards near the region, keep-outs, outline holes
        near = (R[0] - 5, R[1] - 5, R[2] + 5, R[3] + 5)
        self.obstacles: Dict[str, List[_Obstacle]] = {"F": [], "B": []}
        for p in [ic] + list(others):
            shapes = p.get("shapes") or ({p["side"]: p["shape"]} if p.get("shape") else {})
            for side, sh in shapes.items():
                if sh is None or not g.bbox_overlap(sh.bbox, near):
                    continue
                self.obstacles.setdefault(side, []).append(_Obstacle(p["ref"], sh.polys))
        for side, poly in keepouts:
            ob = _Obstacle("keepout", [poly])
            if g.bbox_overlap(ob.bbox, near):
                for s in ("F", "B") if side == "both" else (side,):
                    self.obstacles.setdefault(s, []).append(ob)
        self.outlines = [list(o) for o, _h in outline]
        for _o, holes in outline:
            for h in holes:
                ob = _Obstacle("outline hole", [h])
                if g.bbox_overlap(ob.bbox, near):
                    for s in ("F", "B"):
                        self.obstacles[s].append(ob)
        self.region_in_outline = not self.outlines or any(
            all(g.point_in_polygon(c, o) for c in _corners(R)) for o in self.outlines
        )
        # fixed pads: same-net pads off the IC in the region (MST terms), and every pad
        # off the moving parts near the region (via-room check)
        self.region_pads: Dict[str, List[Point]] = {}
        self.fixed_pad_rects: List[Tuple[Rect, str]] = []
        fixed_by_net: Dict[str, List[Tuple[Point, str]]] = {}
        for p in [ic] + list(others):
            for pad in p["pads"]:
                n = pad["net"]
                xy = (pad["x"], pad["y"])
                rect = fg.pad_rect(pad)
                if g.bbox_overlap(rect, near):
                    self.fixed_pad_rects.append((rect, n))
                if p is ic or not pg.is_connected_net(n) or n in self.planes:
                    continue
                fixed_by_net.setdefault(n, []).append((xy, p["ref"]))
                if n in self.mov_nets and R[0] <= xy[0] <= R[2] and R[1] <= xy[1] <= R[3]:
                    self.region_pads.setdefault(n, []).append(xy)
        # the IC's pins
        self.centre = fg.pad_centre(ic["pads"])
        self.ic_pins: Dict[str, List[Point]] = {}
        self.ic_pin_rects: Dict[str, List[Rect]] = {}
        self.ic_gnd: List[Point] = []
        # MCP_ISSUES #77: the power pins of a net are the pins named for its role (VIN /
        # PVIN for the input), not every pin on the net: EN often shares VIN's net, and a
        # loop or decap measured to EN is not the hot loop.
        self.power_pins: Dict[str, List[Point]] = {}
        self.power_pin_rects: Dict[str, List[Rect]] = {}
        for pad in ic["pads"]:
            n = pad["net"]
            xy = (pad["x"], pad["y"])
            if n in self.mov_nets and n not in self.planes:
                self.ic_pins.setdefault(n, []).append(xy)
            if pg.is_connected_net(n):
                self.ic_pin_rects.setdefault(n, []).append(fg.pad_rect(pad))
                role = self.roles.get(n)
                name = pad.get("pinName") or ""
                if role and _named_role(name, role):
                    self.power_pins.setdefault(n, []).append(xy)
                    self.power_pin_rects.setdefault(n, []).append(fg.pad_rect(pad))
            if n in self.gnd_nets:
                self.ic_gnd.append(xy)
        # the IC's other pins' connections: lines the stage must not cross
        self.fixed_lines: List[Tuple[str, Point, Point, Rect]] = []
        for pad in ic["pads"]:
            n = pad["net"]
            if not pg.is_connected_net(n) or n in self.planes or n in self.mov_nets:
                continue
            a = (pad["x"], pad["y"])
            cands = fixed_by_net.get(n, [])
            if cands:
                q = min(cands, key=lambda c: fg.dist(a, c[0]))[0]
                self.fixed_lines.append((n, a, q, _seg_box(a, q)))
        # escape lanes in front of the IC's pins (rule: no part in front of a pin)
        # (pins that route somewhere: a stage net or a net with pads off the IC)
        self.lanes: List[Tuple[Rect, str]] = []
        routed = self.mov_nets | {line[0] for line in self.fixed_lines}
        for pad in ic["pads"]:
            n = pad["net"]
            if n not in routed or n in self.planes:
                continue
            esc = fg.escape_dir(pad, self.centre, ic["pads"])
            if esc is None:
                continue
            x0, y0, x1, y1 = fg.pad_rect(pad)
            L = lane_mm
            if esc[0] > 0:
                lane = (x1, y0, x1 + L, y1)
            elif esc[0] < 0:
                lane = (x0 - L, y0, x0, y1)
            elif esc[1] > 0:
                lane = (x0, y1, x1, y1 + L)
            else:
                lane = (x0, y0 - L, x1, y0)
            self.lanes.append((lane, n))
        self.sw_nets = {n for n, r in self.roles.items() if r == "sw"}
        self.boot_nets = {n for n, r in self.roles.items() if r == "boot"}
        self.fb_nets = {n for n, r in self.roles.items() if r == "fb"}
        self.hot_nets = {n for n, r in self.roles.items() if r == HOT_ROLE.get(self.topology)}
        self.power_nets = {n for n, r in self.roles.items() if r in POWER_ROLES}
        sw_pts = [q for n in self.sw_nets for q in self.ic_pins.get(n, [])]
        self.sw_dir = None
        if sw_pts:
            sx = sum(q[0] for q in sw_pts) / len(sw_pts) - self.centre[0]
            sy = sum(q[1] for q in sw_pts) / len(sw_pts) - self.centre[1]
            norm = math.hypot(sx, sy)
            if norm > 1e-6:
                self.sw_dir = (sx / norm, sy / norm)
        self.sw_pts = sw_pts

    # ----------------------------------------------------------------- geometry

    def pads_of(self, ref: str, s: Tuple[float, float, float]):
        x, y, rot = s
        for num, net, dx, dy, hw, hh in self.tpl[ref][rot]["pads"]:
            yield num, net, (x + dx, y + dy), (x + dx - hw, y + dy - hh, x + dx + hw, y + dy + hh)

    def box_of(
        self, ref: str, s: Tuple[float, float, float], clear: Optional[float] = None
    ) -> Rect:
        x, y, rot = s
        a = self.tpl[ref][rot]["box"]
        c = self.clear if clear is None else clear
        return (x + a[0] - c, y + a[1] - c, x + a[2] + c, y + a[3] + c)

    def legal(
        self, state: Dict[str, Tuple[float, float, float]], only: Optional[Sequence[str]] = None
    ) -> bool:
        R = self.region
        for r in only or self.mov:
            bx = self.box_of(r, state[r])
            if bx[0] < R[0] or bx[1] < R[1] or bx[2] > R[2] or bx[3] > R[3]:
                return False
            if not self.region_in_outline and not any(
                all(g.point_in_polygon(c, o) for c in _corners(bx)) for o in self.outlines
            ):
                return False
            side = self.side[r]
            for ob in self.obstacles.get(side, []):
                if ob.hits(bx):
                    return False
            for o in self.mov:
                if (
                    o != r
                    and self.side[o] == side
                    and fg.rects_overlap(bx, self.box_of(o, state[o], 0.0))
                ):
                    return False
        return True

    def blockers(self, state: Dict[str, Tuple[float, float, float]]) -> List[Dict[str, Any]]:
        """Courtyard conflicts of the movable parts in ``state`` (no clearance)."""
        out = []
        for i, r in enumerate(self.mov):
            bx = self.box_of(r, state[r], 0.0)
            for ob in self.obstacles.get(self.side[r], []):
                if ob.hits(bx):
                    out.append({"ref": r, "with": ob.name})
            for o in self.mov[i + 1 :]:
                if self.side[o] == self.side[r] and fg.rects_overlap(
                    bx, self.box_of(o, state[o], 0.0)
                ):
                    out.append({"ref": r, "with": o})
        return out

    # ----------------------------------------------------------------- objective

    def anchors_of(self, net: str) -> List[Point]:
        """The IC pins a cap on ``net`` serves: the named power pins (#77), else every pin
        of the net."""
        return self.power_pins.get(net) or self.ic_pins.get(net, [])

    def _loop_area(
        self, cap_pads: Dict[str, Tuple[Point, Rect]], net: str, anchors: List[Point]
    ) -> Optional[float]:
        """Area of cap(net) -> nearest anchor on net -> IC ground -> cap(GND).

        A loop whose corners are collinear has no hull area but is still a loop: the
        area never drops below LOOP_WIDTH_MM times the path from the cap's pads to the
        pins (MCP_ISSUES #77: a cap 4.2 mm from VIN scored 0.0)."""
        hot = cap_pads.get(net)
        g_pad = next((v for n, v in cap_pads.items() if n in self.gnd_nets), None)
        if hot is None or g_pad is None or not anchors or not self.ic_gnd:
            return None
        a = min(anchors, key=lambda q: fg.dist(q, hot[0]))
        b = min(self.ic_gnd, key=lambda q: fg.dist(q, g_pad[0]))
        hull = fg.hull_area([hot[0], a, b, g_pad[0]])
        path = fg.dist(hot[0], a) + fg.dist(b, g_pad[0])
        return max(hull, LOOP_WIDTH_MM * path)

    def evaluate(self, state: Dict[str, Tuple[float, float, float]], detail: bool = False) -> Any:
        W = self.weights
        by_net: Dict[str, List[Point]] = {}
        placed: Dict[str, Dict[str, Tuple[Point, Rect]]] = {}
        gnd_len = 0.0
        for r in self.mov:
            pads: Dict[str, Tuple[Point, Rect]] = {}
            for _num, net, xy, rect in self.pads_of(r, state[r]):
                pads.setdefault(net, (xy, rect))
                if not pg.is_connected_net(net):
                    continue
                if net in self.gnd_nets:
                    if self.kind[r] == "C" and self.ic_gnd:
                        gnd_len += min(fg.dist(xy, q) for q in self.ic_gnd)
                elif net not in self.planes:
                    by_net.setdefault(net, []).append(xy)
            placed[r] = pads
        length = 0.0
        lines: List[Tuple[str, Point, Point, Rect]] = []
        for net, pts in by_net.items():
            terms = self.ic_pins.get(net, []) + pts + self.region_pads.get(net, [])
            w = W.get(net, 1.0)
            for a, b in fg.mst_edges(terms):
                length += w * fg.dist(a, b)
                lines.append((net, a, b, _seg_box(a, b)))
        cross = 0
        allf = lines + self.fixed_lines
        n_lines = len(lines)
        for i in range(n_lines):
            ni, a, b, bi = lines[i]
            for j in range(i + 1, len(allf)):
                nj, c, d, bj = allf[j]
                if ni == nj or bi[2] < bj[0] or bj[2] < bi[0] or bi[3] < bj[1] or bj[3] < bi[1]:
                    continue
                if fg.seg_cross(a, b, c, d):
                    cross += 1
        move = sum(fg.dist(state[r][:2], self.start[r][:2]) for r in self.mov)
        # hot loop: the tightest cap across the hot net and ground
        hot_areas = []
        for r in self.mov:
            if self.kind[r] != "C":
                continue
            for net in self.hot_nets:
                area = self._loop_area(placed[r], net, self.anchors_of(net))
                if area is not None:
                    hot_areas.append((area, r))
        hot = min(hot_areas) if hot_areas else None
        rules = self._rules(state, placed, hot[1] if hot else None) if self.terms["rules"] else {}
        via_missing = self._via_room(state, placed) if self.terms["viaRoom"] else []
        T = self.terms
        rules_total = sum(v for v in rules.values())
        total = (
            length
            + T["gndReturn"] * gnd_len
            + T["crossings"] * cross
            + T["displacement"] * move
            + T["loopArea"] * (hot[0] if hot else 0.0)
            + T["rules"] * rules_total
            + T["viaRoom"] * len(via_missing)
        )
        if not detail:
            return total
        return {
            "cost": round(total, 2),
            "crossings": cross,
            "weightedLength": round(length + gnd_len, 2),
            "netLength": round(length, 2),
            "gndReturnMm": round(gnd_len, 2),
            "hotLoopAreaMm2": round(hot[0], 2) if hot else None,
            "hotLoopCap": hot[1] if hot else None,
            "movedMm": round(move, 2),
            "viaRoomMissing": via_missing,
            "rules": {k: round(v, 2) for k, v in rules.items() if v > 1e-9},
        }

    def _rules(self, state, placed, hot_cap: Optional[str]) -> Dict[str, float]:
        out = {"inductorSw": 0.0, "bootCap": 0.0, "quietSide": 0.0, "escapeLane": 0.0,
               "capsInLoop": 0.0, "decapAtPin": 0.0, "hotCapAtPin": 0.0}  # fmt: skip
        sw_rects = [rc for n in self.sw_nets for rc in self.ic_pin_rects.get(n, [])]
        sw_pts = list(self.sw_pts)
        inductor_pads: Dict[str, List[Point]] = {}
        for r in self.mov:
            if self.kind[r] == "L":
                for net, (xy, rect) in placed[r].items():
                    inductor_pads.setdefault(net, []).append(xy)
                    if net in self.sw_nets:
                        sw_pts.append(xy)
                        # edge to edge with the SW pins, and on their side of the package
                        if sw_rects:
                            gap = min(fg.rect_gap(rect, q) for q in sw_rects)
                            out["inductorSw"] += 2.0 * max(0.0, gap - 0.3)
                        if self.sw_dir is not None:
                            bx = self.box_of(r, state[r], 0.0)
                            cx, cy = (bx[0] + bx[2]) / 2 - self.centre[0], (
                                bx[1] + bx[3]
                            ) / 2 - self.centre[1]
                            nrm = math.hypot(cx, cy) or 1.0
                            cosang = (cx * self.sw_dir[0] + cy * self.sw_dir[1]) / nrm
                            out["inductorSw"] += 3.0 * max(0.0, 0.5 - cosang)
        for r in self.mov:
            nets = self.part_nets[r]
            pads = placed[r]
            # bootstrap cap beside BOOT and SW
            if self.kind[r] == "C" and nets & self.boot_nets and nets & self.sw_nets:
                worst = 0.0
                for net in nets & (self.boot_nets | self.sw_nets):
                    rects = self.ic_pin_rects.get(net, [])
                    if rects and net in pads:
                        worst = max(worst, min(fg.rect_gap(pads[net][1], q) for q in rects))
                out["bootCap"] += max(0.0, worst - 1.0)
            # FB / compensation on the quiet side (away from the switch node)
            if nets & self.fb_nets and not nets & self.sw_nets and sw_pts:
                bx = self.box_of(r, state[r], 0.0)
                c = ((bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2)
                d = min(fg.dist(c, q) for q in sw_pts)
                out["quietSide"] += 2.0 * max(0.0, self.quiet_mm - d)
            # nothing in front of another pin's escape
            bx = self.box_of(r, state[r], 0.0)
            for lane, net in self.lanes:
                if net not in nets and fg.rects_overlap(bx, lane):
                    out["escapeLane"] += LANE_PENALTY
            # a decap (one pad on ground) sits at its IC's power pin (the pin named for the
            # net's role, #77), not halfway to another load or at an EN pin on the net
            if self.kind[r] == "C" and nets & self.gnd_nets:
                for net in nets - self.gnd_nets:
                    pins = self.power_pin_rects.get(net) or self.ic_pin_rects.get(net)
                    if pins and net in pads and net not in self.planes:
                        gap = min(fg.rect_gap(pads[net][1], q) for q in pins)
                        out["decapAtPin"] += self.weights.get(net, 1.0) * max(0.0, gap - 1.5)
                        if r == hot_cap and net in self.hot_nets:
                            # the hot-loop cap: a hard-ish rule beyond HOT_CAP_MAX_MM
                            out["hotCapAtPin"] += HOT_CAP_WEIGHT * max(0.0, gap - HOT_CAP_MAX_MM)
            # power caps inside the loop (the hot-loop cap is counted by loopArea)
            if self.kind[r] == "C" and r != hot_cap:
                for net in nets & self.power_nets:
                    anchors = self.anchors_of(net) or [q for q in inductor_pads.get(net, [])]
                    a = self._loop_area(pads, net, anchors)
                    if a is not None:
                        out["capsInLoop"] += 0.25 * a
        return out

    def _via_room(self, state, placed) -> List[str]:
        """GND pads of the movable caps with no free spot for a via beside them."""
        missing = []
        vr, clr = self.via_r, self.via_clr
        others = None
        for r in self.mov:
            if self.kind[r] != "C":
                continue
            for _num, net, xy, rect in self.pads_of(r, state[r]):
                if net not in self.gnd_nets:
                    continue
                if self.ic_gnd and any(
                    fg.rect_gap(rect, q) <= 1.0 for q in self.ic_pin_rects.get(net, [])
                ):
                    continue  # joined to the IC's ground pin directly
                if others is None:
                    others = list(self.fixed_pad_rects)
                    for o in self.mov:
                        for _n2, net2, _xy2, rect2 in self.pads_of(o, state[o]):
                            others.append((rect2, net2))
                hw, hh = (rect[2] - rect[0]) / 2, (rect[3] - rect[1]) / 2
                off_x, off_y = hw + vr + clr, hh + vr + clr
                ok = False
                for sx, sy in ((off_x, 0), (-off_x, 0), (0, off_y), (0, -off_y)):
                    site = (xy[0] + sx, xy[1] + sy)
                    vbox = (site[0] - vr, site[1] - vr, site[0] + vr, site[1] + vr)
                    if all(n2 == net or fg.rect_gap(vbox, rc) >= clr for rc, n2 in others):
                        ok = True
                        break
                if not ok:
                    missing.append(f"{r}.{_num}")
        return missing

    # ----------------------------------------------------------------- search

    def anneal(
        self,
        *,
        iterations: int = 20000,
        restarts: int = 3,
        seed: int = 1,
        max_seconds: float = 60.0,
        progress: Optional[Callable[[float, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        rnd = random.Random(seed)
        s0 = dict(self.start)
        mov = list(self.mov)
        R = self.region
        grid = self.grid

        def snap(v: float) -> float:
            return round(round(v / grid) * grid, 6)

        best, best_c = dict(s0), self.evaluate(s0)
        t_start = time.time()
        stop = "iterations"
        log = []
        done_iters = 0
        total_iters = max(1, iterations * restarts)
        for k in range(restarts):
            # restart 1 starts from the current placement, later ones reheat the best so far
            cur = dict(s0) if k == 0 else dict(best)
            cc = self.evaluate(cur)
            T0, T1 = 8.0, 0.02
            for it in range(iterations):
                if it % 256 == 0:
                    if time.time() - t_start > max_seconds:
                        stop = "time"
                        break
                    if cancelled and cancelled():
                        stop = "cancelled"
                        break
                    if progress and it % 2048 == 0:
                        progress(
                            done_iters / total_iters,
                            f"restart {k + 1}/{restarts}, iteration {it}, best {best_c:.1f}",
                        )
                done_iters += 1
                T = T0 * (T1 / T0) ** (it / iterations)
                new = dict(cur)
                u = rnd.random()
                if u < 0.25 or len(mov) < 2:
                    r = rnd.choice(mov)
                    rots = list(self.tpl[r])
                    if u < 0.25:
                        new[r] = (
                            snap(rnd.uniform(R[0], R[2])),
                            snap(rnd.uniform(R[1], R[3])),
                            rnd.choice(rots),
                        )
                    else:
                        x, y, rot = cur[r]
                        step = 0.2 + 2.0 * T / T0
                        new[r] = (snap(x + rnd.gauss(0, step)), snap(y + rnd.gauss(0, step)),
                                  rot if rnd.random() < 0.85 else rnd.choice(rots))  # fmt: skip
                    chk = [r]
                elif u < 0.85:
                    r = rnd.choice(mov)
                    x, y, rot = cur[r]
                    step = 0.2 + 2.0 * T / T0
                    rots = list(self.tpl[r])
                    new[r] = (snap(x + rnd.gauss(0, step)), snap(y + rnd.gauss(0, step)),
                              rot if rnd.random() < 0.85 else rnd.choice(rots))  # fmt: skip
                    chk = [r]
                else:
                    r1, r2 = rnd.sample(mov, 2)
                    new[r1] = (cur[r2][0], cur[r2][1], cur[r1][2])
                    new[r2] = (cur[r1][0], cur[r1][1], cur[r2][2])
                    chk = [r1, r2]
                if not self.legal(new, chk):
                    continue
                nc = self.evaluate(new)
                if nc < cc or rnd.random() < math.exp((cc - nc) / T):
                    cur, cc = new, nc
                    if cc < best_c - 1e-9:
                        best, best_c = dict(cur), cc
            log.append(round(best_c, 2))
            if stop != "iterations":
                break
        return {
            "best": best,
            "restartsBest": log,
            "stoppedBy": stop,
            "seconds": round(time.time() - t_start, 2),
            "iterations": done_iters,
        }


def _corners(r: Rect) -> List[Point]:
    return [(r[0], r[1]), (r[2], r[1]), (r[0], r[3]), (r[2], r[3])]


def _seg_box(a: Point, b: Point) -> Rect:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))


# --------------------------------------------------------------------------- #
# which parts belong to the stage
# --------------------------------------------------------------------------- #


def stage_candidates(
    ic: Dict[str, Any],
    parts: Sequence[Dict[str, Any]],
    owners: Dict[str, Dict[str, Any]],
    radius_mm: float = 12.0,
    prefixes: Sequence[str] = STAGE_PREFIXES,
    plane_nets: Optional[Set[str]] = None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """The passives (C/L/R/FB/D, 2-3 pads, not locked) on the IC's switching, power,
    bootstrap, regulator and feedback nets that the IC owns: not owned by another IC
    (``owners`` from ``placement_geom.assign_owners``) and, on a net shared with other
    ICs, nearer to this IC's pins than to theirs. Returns (refs, skipped [{ref, reason}])."""
    roles = ic_roles(ic)
    stage_nets = {n for n, r in roles.items() if r not in ("gnd", "other")}
    # 'other' nets count too when private to the IC and the part (an unnamed SW net)
    planes = set(plane_nets or ())
    pre = {p.upper() for p in prefixes}
    net_ics: Dict[str, List[Dict[str, Any]]] = {}
    for p in parts:
        if p["ref"] != ic["ref"] and pg.is_ic(p):
            for pad in p["pads"]:
                if pg.is_connected_net(pad["net"]):
                    net_ics.setdefault(pad["net"], []).append(p)
    net_parts: Dict[str, Set[str]] = {}
    for p in parts:
        for pad in p["pads"]:
            if pad["net"]:
                net_parts.setdefault(pad["net"], set()).add(p["ref"])
    refs, skipped = [], []
    for p in parts:
        ref = p["ref"]
        if ref == ic["ref"] or pg.ref_prefix(ref) not in pre or not 2 <= len(p["pads"]) <= 3:
            continue
        nets = {pad["net"] for pad in p["pads"] if pg.is_connected_net(pad["net"])}
        shared = [
            n
            for n in nets
            if n in roles
            and roles[n] != "gnd"
            and (n not in planes or roles[n] in POWER_ROLES)
            and (n in stage_nets or net_parts.get(n, set()) <= {ref, ic["ref"]})
        ]
        if not shared:
            continue
        if p.get("locked"):
            skipped.append({"ref": ref, "reason": "locked"})
            continue
        own = owners.get(ref)
        if own and own.get("ic") != ic["ref"]:
            skipped.append({"ref": ref, "reason": f"owned by {own['ic']} ({own.get('basis')})"})
            continue
        centre = (p["x"], p["y"])
        mine = min(fg.dist(centre, (q["x"], q["y"])) for q in ic["pads"] if q["net"] in shared)
        # a net no other IC is on (the switch node, a bootstrap net) makes it this IC's part
        if not own and all(net_ics.get(n) for n in shared):
            theirs = [
                fg.dist(centre, (q["x"], q["y"]))
                for n in shared
                for o in net_ics.get(n, [])
                for q in o["pads"]
                if q["net"] == n
            ]
            if theirs and min(theirs) < mine:
                skipped.append({"ref": ref, "reason": "nearer another IC on a shared net"})
                continue
        if mine > radius_mm:
            skipped.append(
                {"ref": ref, "reason": f"{mine:.1f} mm from the IC (radiusMm {radius_mm:g})"}
            )
            continue
        refs.append(ref)
    return refs, skipped
