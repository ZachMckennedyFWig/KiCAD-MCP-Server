"""STEP bounds, EasyEDA model fit (recentre + seat) and check_3d_alignment (MCP_ISSUES #53).

No network: EasyEDA answers come from tests/fixtures/easyeda and the STEP "downloads" are
synthetic B-rep text built here. The last test checks the transform against kicad-cli's
GLB export (skipped without kicad-cli or KiCad's stock 3D models).
"""

from __future__ import annotations

import json
import math
import struct
import subprocess
import sys
from pathlib import Path
from typing import List, Sequence, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import easyeda_import as ee  # noqa: E402
from commands import model3d_tools as m3  # noqa: E402
from commands import model_alignment as ma  # noqa: E402
from utils import step_bounds as sb  # noqa: E402
from utils.board_footprints import iter_footprints  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "easyeda"


# --------------------------------------------------------------------------- #
# Synthetic STEP text
# --------------------------------------------------------------------------- #

Box = Tuple[float, float, float, float, float, float]


class StepBuilder:
    """Just enough AP214 text for ``utils.step_bounds``: vertices, circles, edges."""

    def __init__(self, inch: bool = False) -> None:
        self.lines: List[str] = []
        self.n = 10
        self.inch = inch

    def _id(self) -> int:
        self.n += 1
        return self.n

    def point(self, x: float, y: float, z: float) -> int:
        i = self._id()
        self.lines.append(f"#{i} = CARTESIAN_POINT ( 'NONE',  ( {x!r}, {y!r}, {z!r} ) ) ;")
        return i

    def vertex(self, x: float, y: float, z: float) -> int:
        p = self.point(x, y, z)
        i = self._id()
        self.lines.append(f"#{i} = VERTEX_POINT ( 'NONE', #{p} ) ;")
        return i

    def box(self, b: Box) -> None:
        x0, y0, z0, x1, y1, z1 = b
        for x in (x0, x1):
            for y in (y0, y1):
                for z in (z0, z1):
                    self.vertex(x, y, z)

    def arc(
        self,
        centre: Sequence[float],
        radius: float,
        start: Sequence[float],
        end: Sequence[float],
        sense: bool = True,
    ) -> None:
        c = self.point(*centre)
        n = self._id()
        self.lines.append(f"#{n} = DIRECTION ( 'NONE',  ( 0.0, 0.0, 1.0 ) ) ;")
        u = self._id()
        self.lines.append(f"#{u} = DIRECTION ( 'NONE',  ( 1.0, 0.0, 0.0 ) ) ;")
        ax = self._id()
        self.lines.append(f"#{ax} = AXIS2_PLACEMENT_3D ( 'NONE', #{c}, #{n}, #{u} ) ;")
        circ = self._id()
        self.lines.append(f"#{circ} = CIRCLE ( 'NONE', #{ax}, {radius!r} ) ;")
        v1 = self.vertex(*start)
        v2 = v1 if tuple(start) == tuple(end) else self.vertex(*end)
        e = self._id()
        flag = ".T." if sense else ".F."
        self.lines.append(f"#{e} = EDGE_CURVE ( 'NONE', #{v1}, #{v2}, #{circ}, {flag} ) ;")

    def text(self) -> str:
        unit = (
            "#3 = ( CONVERSION_BASED_UNIT ( 'INCH', #4 ) LENGTH_UNIT ( ) NAMED_UNIT ( #5 ) );"
            if self.inch
            else "#3 =( LENGTH_UNIT ( ) NAMED_UNIT ( * ) SI_UNIT ( .MILLI., .METRE. ) );"
        )
        # A control point far away that no vertex uses: must not count.
        stray = "#2 = CARTESIAN_POINT ( 'it''s far', ( 0.0, -291598.46, 400000.8 ) ) ;"
        return (
            "ISO-10303-21;\nHEADER;\nFILE_SCHEMA (( 'AUTOMOTIVE_DESIGN' ));\nENDSEC;\nDATA;\n"
            + unit
            + "\n"
            + stray
            + "\n"
            + "\n".join(self.lines)
            + "\nENDSEC;\nEND-ISO-10303-21;\n"
        )

    def bytes(self) -> bytes:
        return self.text().encode("latin-1")


def write_step(path: Path, boxes: Sequence[Box], inch: bool = False) -> Path:
    b = StepBuilder(inch)
    for box in boxes:
        b.box(box)
    path.write_bytes(b.bytes())
    return path


# --------------------------------------------------------------------------- #
# utils.step_bounds
# --------------------------------------------------------------------------- #


def test_parse_reads_vertices_not_stray_points_and_converts_units(tmp_path):
    f = write_step(tmp_path / "a.step", [(-1, -2, 0, 1, 2, 3)])
    geo = sb.load_step(str(f))
    assert geo["vertices"] == 8 and not geo["assembly"]
    assert sb.bounds(geo["points"]) == (-1, -2, 0, 1, 2, 3)
    inch = write_step(tmp_path / "b.step", [(0, 0, 0, 1, 1, 1)], inch=True)
    assert sb.bounds(sb.load_step(str(inch))["points"])[3] == pytest.approx(25.4)
    (tmp_path / "c.step").write_bytes(b"<html>")
    with pytest.raises(sb.StepError):
        sb.load_step(str(tmp_path / "c.step"))
    (tmp_path / "d.step").write_bytes(b"ISO-10303-21;\nHEADER;\nENDSEC;\n")
    with pytest.raises(sb.StepError, match="no B-rep vertices"):
        sb.load_step(str(tmp_path / "d.step"))


def test_arcs_sample_only_the_span_an_edge_uses(tmp_path):
    b = StepBuilder()
    # Quarter arc (1,0)->(0,1) counter-clockwise: never reaches x=-1 or y=-1.
    b.arc((0, 0, 0), 1.0, (1, 0, 0), (0, 1, 0))
    # The same quarter written the other way round (sense .F.).
    b.arc((10, 0, 0), 1.0, (10, 1, 0), (11, 0, 0), sense=False)
    # A full circle (start == end): a round pin's whole outline.
    b.arc((20, 0, 0), 2.0, (22, 0, 0), (22, 0, 0))
    (tmp_path / "arc.step").write_bytes(b.bytes())
    geo = sb.load_step(str(tmp_path / "arc.step"))
    assert geo["circles"] == 3
    q1 = [p for p in geo["points"] if p[0] < 5]
    assert min(p[0] for p in q1) >= -1e-9 and min(p[1] for p in q1) >= -1e-9
    assert max(math.hypot(p[0], p[1]) for p in q1) == pytest.approx(1.0)
    q2 = [p for p in geo["points"] if 5 < p[0] < 15]
    assert min(p[1] for p in q2) >= -1e-9 and max(p[0] for p in q2) <= 11 + 1e-9
    full = [p for p in geo["points"] if p[0] > 15]
    assert min(p[0] for p in full) == pytest.approx(18.0)
    assert min(p[1] for p in full) == pytest.approx(-2.0)


def test_kicad_model_transform_signs():
    # KiCad renders rotate.z = 90 as a clockwise turn (Rz(-90)); offset y is up.
    (p,) = sb.to_footprint_space([(1.0, 0.0, 0.0)], (0.5, 0.25, 1.0), (0, 0, 90))
    assert p == pytest.approx((0.5, -0.75, 1.0))
    (p,) = sb.to_footprint_space([(0.0, 0.0, 1.0)], rotate=(90, 0, 0))
    assert p == pytest.approx((0.0, 1.0, 0.0))
    (p,) = sb.to_footprint_space([(1.0, 1.0, 1.0)], scale=(2, 3, 4))
    assert p == pytest.approx((2.0, 3.0, 4.0))


def _pads(*rows):
    return [dict(zip(("type", "x", "y", "size", "drill"), r)) for r in rows]


def test_seat_on_pads_with_pegs_in_holes(tmp_path):
    """Slim-SATA-like: housing z 2..4, a contact tail over its pad at 1.95, two pegs
    standing in NPTH holes down to 0 (EasyEDA's z left such a housing floating)."""
    f = write_step(
        tmp_path / "conn.step",
        [
            (-3, -2, 2.0, 3, 2, 4.0),  # housing
            (-0.3, -2.3, 1.95, 0.3, -1.7, 2.05),  # contact tail (y up -2 = pad y 2)
            (-2.7, -0.2, 0.0, -2.3, 0.2, 2.0),  # pegs
            (2.3, -0.2, 0.0, 2.7, 0.2, 2.0),
        ],
    )
    pads = _pads(
        ("smd", 0.0, 2.0, (1.0, 1.0), None),
        ("np_thru_hole", -2.5, 0.0, (1.0, 1.0), (1.0,)),
        ("np_thru_hole", 2.5, 0.0, (1.0, 1.0), (1.0,)),
    )
    s = ma.seat_z(str(f), (0, 0), (0, 0, 0), sb.holes_of(pads), sb.pad_rects(pads))
    assert s["z"] == pytest.approx(-1.95) and s["by"] == "pads"
    assert s["pinsBelow"] == pytest.approx(1.95)
    # Without the SMD pad, the lowest point that is not a peg seats it (the housing).
    s = ma.seat_z(str(f), (0, 0), (0, 0, 0), sb.holes_of(pads), [])
    assert s["z"] == pytest.approx(-1.95) and s["by"] == "body"
    # An upside-down QFN model (body z -0.86..0) is raised onto the board.
    q = write_step(tmp_path / "qfn.step", [(-3, -3, -0.86, 3, 3, 0.01)])
    qp = _pads(("smd", 2.9, 0.0, (0.6, 0.2), None))
    assert ma.seat_z(str(q), (0, 0), (0, 0, 0), [], sb.pad_rects(qp))["z"] == pytest.approx(0.86)


def test_oval_holes_follow_the_pad_angle():
    # A slot 0.9 x 2.4 (long along the pad's y) on a pad turned 90 deg lies along x.
    pads = [{"type": "thru_hole", "x": 0.0, "y": 0.0, "angle": 90.0, "drill": (0.9, 2.4)}]
    (hole,) = sb.holes_of(pads)
    assert sb._in_hole(1.3, 0.0, hole) and not sb._in_hole(0.0, 1.3, hole)
    pads[0]["angle"] = 0.0
    (hole,) = sb.holes_of(pads)
    assert sb._in_hole(0.0, 1.3, hole) and not sb._in_hole(1.3, 0.0, hole)


# --------------------------------------------------------------------------- #
# EasyEDA fit in import_lcsc_footprint / attach_lcsc_models
# --------------------------------------------------------------------------- #


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover - a test reaching here is a bug
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    monkeypatch.setattr(m3, "default_3dmodel_dir", lambda: str(tmp_path / "kicad3d"))
    yield
    ee.reset_rate_limit()


def _fixture_fetch(lcsc, refresh=False):
    data = json.loads((FIXTURES / f"{lcsc}.json").read_text(encoding="utf-8"))
    return ee.validate_payload(data, lcsc), "fixture"


def _switch_step(shift_x: float) -> Tuple[bytes, list]:
    """A model of C318884 (4-pad SMD switch) whose STEP origin is *shift_x* mm off its
    body centre (as EasyEDA models often are) and whose body floats 0.3 mm, with
    terminals over the pads at z 0.3."""
    result, _ = _fixture_fetch("C318884")
    conv, _i, _w = ee.convert(result["packageDetail"]["dataStr"])
    b = StepBuilder()
    xs = [p["x"] for p in conv.pads]
    ys = [-p["y"] for p in conv.pads]
    w = max(abs(v) for v in xs) + 1.0
    h = max(abs(v) for v in ys) + 1.0
    b.box((shift_x - w, -h, 0.5, shift_x + w, h, 1.5))
    for x, y in zip(xs, ys):
        b.box((shift_x + x - 0.2, y - 0.2, 0.3, shift_x + x + 0.2, y + 0.2, 0.5))
    return b.bytes(), conv.pads


def test_import_recentres_and_seats_the_easyeda_model(tmp_path, isolated):
    step, _pads_ = _switch_step(5.0)
    res = ee.import_lcsc_footprint(
        {"lcsc": "C318884", "library": str(tmp_path / "L.pretty"), "model3d": True},
        fetch=_fixture_fetch,
        getter=lambda url: step,
    )
    assert res["success"], res
    info = res["model3d"]
    assert info["recentred"] == pytest.approx([-5.0, 0.0])
    assert info["seat"]["zFrom"] == "step" and info["seat"]["by"] == "pads"
    assert info["seat"]["z"] == pytest.approx(-0.3)
    (fp,) = iter_footprints(Path(res["path"]).read_text(encoding="utf-8"))
    (model,) = fp["models"]
    assert model["offset"] == pytest.approx((-5.0, 0.0, -0.3))
    # Off: EasyEDA's own placement (origin, its z).
    res = ee.import_lcsc_footprint(
        {
            "lcsc": "C318884",
            "library": str(tmp_path / "M.pretty"),
            "model3d": True,
            "seat": False,
            "recentre": False,
        },
        fetch=_fixture_fetch,
        getter=lambda url: step,
    )
    (fp,) = iter_footprints(Path(res["path"]).read_text(encoding="utf-8"))
    assert fp["models"][0]["offset"] == pytest.approx((0.0, 0.0, 0.0))
    assert "seat" not in res["model3d"] and "recentred" not in res["model3d"]


def test_attach_recentres_and_seats_on_a_rotated_footprint(tmp_path, isolated):
    step, pads = _switch_step(5.0)
    lines = []
    for p in pads:
        # The footprint is EasyEDA's land pattern turned 90 deg counter-clockwise.
        x, y = m3._rot(90.0, p["x"], -p["y"])
        lines.append(
            f'\t(pad "{p["number"]}" smd rect (at {x:.4f} {-y:.4f}) (size 0.8 0.8) '
            '(layers "F.Cu"))\n'
        )
    pretty = tmp_path / "proj" / "Mine.pretty"
    pretty.mkdir(parents=True)
    f = pretty / "Sw.kicad_mod"
    f.write_text(
        '(footprint "Sw"\n\t(layer "F.Cu")\n'
        '\t(property "LCSC" "C318884" (at 0 0 0) (layer "F.Fab") (hide yes))\n'
        + "".join(lines)
        + ")\n",
        encoding="utf-8",
    )
    res = m3.attach_lcsc_models(
        {"footprintPath": str(f), "projectPath": str(tmp_path / "proj")},
        fetch=_fixture_fetch,
        getter=lambda url: step,
    )
    (item,) = res["results"]
    assert item["status"] == "attached", item
    assert item["match"]["theta"] == 90.0
    assert item["recentred"] == pytest.approx([-5.0, 0.0])
    # The recentred EasyEDA offset (-5, 0) turned 90 deg CCW is (0, -5).
    assert item["offset"] == pytest.approx((0.0, -5.0, -0.3), abs=1e-3)
    assert item["seat"]["by"] == "pads" and item["seat"]["zFrom"] == "step"
    # The placed result checks out: terminals on the board, inside the courtyard-less pads.
    fp = iter_footprints(f.read_text(encoding="utf-8"))[0]
    model = fp["models"][-1]
    pts, _geo = ma.model_points(item["modelFile"], model["offset"], model["rotate"])
    s = sb.seat_height(pts, [], sb.pad_rects(fp["pads"]))
    assert s["seat"] == pytest.approx(0.0, abs=1e-6)


# --------------------------------------------------------------------------- #
# check_3d_alignment / check_3d_models {alignment}
# --------------------------------------------------------------------------- #


def _fp(ref, layer, at, model, crtyd=(-2.5, -2.5, 2.5, 2.5), lib="Mine:Thing", pads=None):
    x0, y0, x1, y1 = crtyd
    pads = pads or '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n'
    side = layer[0]
    return (
        f'  (footprint "{lib}" (layer "{layer}") (at {at})\n'
        f'    (property "Reference" "{ref}" (at 0 0 0) (layer "{side}.SilkS"))\n'
        f"    (fp_rect (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.05) (type solid)) "
        f'(layer "{side}.CrtYd"))\n'
        f"{pads}{model}  )\n"
    )


def _model(path, offset="0 0 0", rotate="0 0 0"):
    return (
        f'    (model "{path}" (offset (xyz {offset})) (scale (xyz 1 1 1)) '
        f"(rotate (xyz {rotate})))\n"
    )


def _alignment_board(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    # Body 4 x 4 x 1, bottom at z 0 and a terminal block over pad 1 at the centre.
    write_step(proj / "ok.step", [(-2, -2, 0, 2, 2, 1), (-0.3, -0.3, 0, 0.3, 0.3, 0.1)])
    write_step(proj / "float.step", [(-2, -2, 0.5, 2, 2, 1.5)])
    (proj / "vrml.wrl").write_text("#VRML V2.0 utf8\n", encoding="utf-8")
    text = (
        "(kicad_pcb (version 20240108) (generator test)\n"
        + _fp("U1", "F.Cu", "10 10 90", _model("${KIPRJMOD}/ok.step"))
        + _fp("U2", "F.Cu", "20 10 0", _model("${KIPRJMOD}/float.step"))
        + _fp("U3", "F.Cu", "30 10 0", _model("${KIPRJMOD}/ok.step", offset="3 0 0"))
        + _fp("U4", "B.Cu", "40 10 180", _model("${KIPRJMOD}/ok.step", offset="0 0 -0.4"))
        + _fp("U5", "F.Cu", "50 10 0", _model("${KIPRJMOD}/vrml.wrl"))
        + _fp("U6", "F.Cu", "60 10 0", _model("${KIPRJMOD}/gone.step"))
        + _fp("U7", "F.Cu", "70 10 0", "")
        + _fp(
            "J1",
            "F.Cu",
            "80 10 0",
            _model("${KICAD10_3DMODEL_DIR}/Connector.3dshapes/Missing.step"),
            lib="Connector:Missing",
        ).replace(
            '(at 0 0 0) (layer "F.SilkS"))',
            '(at 0 0 0) (layer "F.SilkS"))\n'
            '    (property "LCSC" "C123456" (at 0 0 0) (layer "F.Fab"))',
            1,
        )
        + ")\n"
    )
    board = proj / "proj.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    return board


def test_check_3d_alignment_flags_floating_sunk_and_offset_models(tmp_path, isolated):
    board = _alignment_board(tmp_path)
    res = ma.check_3d_alignment({"boardPath": str(board), "limit": 20})
    assert res["success"], res
    c = res["counts"]
    assert c == {
        "footprints": 8,
        "ok": 1,
        "misaligned": 3,
        "unchecked": 4,
        "floats": 1,
        "sinks": 1,
        "outsideCourtyard": 1,
    }
    bad = {r["ref"]: r for r in res["misaligned"]}
    assert set(bad) == {"U2", "U3", "U4"}
    assert bad["U2"]["issues"] == ["floats 0.50 mm above the board"]
    assert bad["U2"]["z"]["suggestedOffsetZ"] == pytest.approx(-0.5)
    assert bad["U2"]["z"]["by"] == "body"
    assert bad["U3"]["outsideCourtyard"] == {"x+": 2.5}
    assert bad["U3"]["centreOffset"] == [3.0, 0.0]
    # The back-side part sinks 0.4 mm (into the board's bottom face).
    assert bad["U4"]["issues"] == ["sinks 0.40 mm into the board"]
    unchecked = {r["ref"]: r["reason"] for r in res["unchecked"]}
    assert "not a STEP" in unchecked["U5"] and "not found" in unchecked["U6"]
    assert "no visible" in unchecked["U7"]
    one = ma.check_3d_alignment({"boardPath": str(board), "refs": ["U1", "X9"]})
    assert one["counts"]["ok"] == 1 and one["notFound"] == ["X9"]
    loose = ma.check_3d_alignment({"boardPath": str(board), "zTolerance": 0.6, "tolerance": 3})
    assert loose["counts"]["misaligned"] == 0


def test_check_3d_models_alignment_block_and_localize_hint(tmp_path, isolated):
    board = _alignment_board(tmp_path)
    res = m3.check_3d_models({"boardPath": str(board), "alignment": True})
    assert res["alignment"]["counts"]["misaligned"] == 3
    assert "alignment: 3 of" in res["message"]
    (j1,) = [g for g in res["missing"] if g["footprint"] == "Connector:Missing"]
    assert j1["fix"] == {
        "tool": "localize_footprint",
        "libId": "Connector:Missing",
        "lcsc": "C123456",
    }
    # A project model that is missing is not a stock footprint: no localize hint.
    assert all("fix" not in g for g in res["missing"] if g["footprint"] != "Connector:Missing")
    assert "alignment" not in m3.check_3d_models({"boardPath": str(board)})


# --------------------------------------------------------------------------- #
# The transform against KiCad itself (kicad-cli pcb export glb)
# --------------------------------------------------------------------------- #


def _kicad_cli():
    from utils.kicad_cli import resolve_kicad_cli

    try:
        return resolve_kicad_cli()
    except Exception:  # pragma: no cover
        return None


def _glb_bounds(path: Path) -> dict:
    """{node name: world AABB in mm (x, y-up, z=board y)} from a GLB's accessor bounds."""
    blob = path.read_bytes()
    length = struct.unpack("<I", blob[12:16])[0]
    j = json.loads(blob[20 : 20 + length])

    def quat(q):
        x, y, z, w = q
        return [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]

    out: dict = {}

    def walk(i, chain, ref):
        n = j["nodes"][i]
        chain = chain + [(quat(n.get("rotation", [0, 0, 0, 1])), n.get("translation", [0, 0, 0]))]
        if n.get("name") and not n["name"].startswith("=>"):
            ref = n["name"]
        for prim in j["meshes"][n["mesh"]]["primitives"] if "mesh" in n else []:
            acc = j["accessors"][prim["attributes"]["POSITION"]]
            for cx in (acc["min"][0], acc["max"][0]):
                for cy in (acc["min"][1], acc["max"][1]):
                    for cz in (acc["min"][2], acc["max"][2]):
                        p = [cx, cy, cz]
                        for r, t in reversed(chain):
                            p = [sum(r[k][m] * p[m] for m in range(3)) + t[k] for k in range(3)]
                        out.setdefault(ref, []).append(p)
        for c in n.get("children", []):
            walk(c, chain, ref)

    for root in j["scenes"][0]["nodes"]:
        walk(root, [], None)
    return {
        k: [min(p[i] for p in v) * 1000 for i in range(3)]
        + [max(p[i] for p in v) * 1000 for i in range(3)]
        for k, v in out.items()
    }


@pytest.mark.integration
def test_bounds_match_kicad_cli_glb_export(tmp_path):
    cli = _kicad_cli()
    stock = m3.default_3dmodel_dir()
    model = Path(stock or "") / "Resistor_SMD.3dshapes" / "R_1206_3216Metric.step"
    if not cli or not model.is_file():
        pytest.skip("needs kicad-cli and KiCad's stock 3D models")
    step = tmp_path / "r.step"
    step.write_bytes(model.read_bytes())
    mpath = step.as_posix()
    fps = [
        ("R1", "F.Cu", (30.0, 20.0, 90.0), "1 -0.5 0.3", "0 0 30"),
        ("R2", "F.Cu", (50.0, 25.0, -30.0), "-0.7 0.2 0", "0 0 90"),
        ("R3", "B.Cu", (70.0, 30.0, 45.0), "0.4 0.9 -0.2", "0 0 180"),
    ]
    text = (
        "(kicad_pcb (version 20240108) (generator test)\n"
        "  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) '
        '(37 "F.SilkS" user) (44 "Edge.Cuts" user) (46 "B.CrtYd" user) (47 "F.CrtYd" user))\n'
        '  (gr_rect (start 0 0) (end 100 60) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
    )
    for ref, layer, at, off, rot in fps:
        text += _fp(ref, layer, f"{at[0]} {at[1]} {at[2]}", _model(mpath, off, rot))
    text += ")\n"
    board = tmp_path / "glb.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    out = tmp_path / "out.glb"
    proc = subprocess.run(
        [cli, "pcb", "export", "glb", "--no-board-body", "-f", "-o", str(out), str(board)],
        capture_output=True,
        text=True,
        timeout=300,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0 or not out.is_file():
        pytest.skip(f"kicad-cli could not export the GLB: {proc.stderr or proc.stdout}")
    glb = _glb_bounds(out)
    geo = sb.load_step(str(step))
    for fp in iter_footprints(text):
        m = fp["models"][0]
        pts = sb.to_footprint_space(geo["points"], m["offset"], m["rotate"], m["scale"])
        fx, fy, rot = fp["at"]
        a = math.radians(rot)
        back = fp["layer"].startswith("B.")
        world = []
        for x, y, _z in pts:
            yd = y if back else -y  # library frame y down; the back side is mirrored
            world.append(
                (fx + x * math.cos(a) + yd * math.sin(a), fy - x * math.sin(a) + yd * math.cos(a))
            )
        mine = (
            min(p[0] for p in world),
            min(p[1] for p in world),
            max(p[0] for p in world),
            max(p[1] for p in world),
        )
        g = glb[fp["ref"]]
        theirs = (g[0], g[2], g[3], g[5])
        # STEP vertices + sampled arcs vs KiCad's tessellation: well under 0.05 mm.
        assert mine == pytest.approx(theirs, abs=0.05), (fp["ref"], mine, theirs)
        # z: the model's height above its board face is the same in both.
        top = max(p[2] for p in pts) - min(p[2] for p in pts)
        assert g[4] - g[1] == pytest.approx(top, abs=0.05)
