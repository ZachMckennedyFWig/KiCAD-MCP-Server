"""audit_jlc_preview (MCP_ISSUES #137, wishlist #23) on a synthetic JLC preview image."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import jlc_preview_audit as jpa  # noqa: E402

pytestmark = pytest.mark.unit

PPM = 22.0  # px per mm, as in the BC_Player_v3 preview
MARGIN = 30  # grey border around the board in the screenshot


def _fp(ref, name, x, y, rot, lcsc, pads, layer="F.Cu"):
    pad_txt = " ".join(
        f'(pad "{n}" smd rect (at {px} {py}) (size 0.8 0.6) (layers "{layer}"))'
        for n, px, py in pads
    )
    return (
        f'(footprint "Test:{name}" (layer "{layer}") (at {x} {y} {rot})'
        f' (property "Reference" "{ref}") (property "LCSC" "{lcsc}") {pad_txt})'
    )


QUAD = [("1", -2, -1.5), ("2", -2, 1.5), ("3", 2, 1.5), ("4", 2, -1.5)]


def _board(tmp_path: Path) -> Path:
    edges = "".join(
        f'(gr_line (start {a} {b}) (end {c} {d}) (layer "Edge.Cuts") (width 0.1))'
        for a, b, c, d in [(0, 0, 40, 0), (40, 0, 40, 30), (40, 30, 0, 30), (0, 30, 0, 0)]
    )
    fps = [
        _fp("U1", "TEST-4", 10, 10, 0, "C111", QUAD),
        _fp("U2", "TEST-4", 30, 10, 0, "C222", QUAD),
        _fp("U3", "TEST-4", 20, 12, 90, "C333", QUAD),
        _fp("D1", "D_SOD-123", 20, 22, 0, "C444", [("1", -1.5, 0), ("2", 1.5, 0)]),
    ]
    path = tmp_path / "b.kicad_pcb"
    path.write_text("(kicad_pcb (version 20240108)\n" + edges + "\n" + "\n".join(fps) + "\n)\n")
    return path


def _px(x, y):
    return (MARGIN + x * PPM, MARGIN + y * PPM)


def _image(tmp_path: Path, dots, plus) -> Path:
    from PIL import Image, ImageDraw

    w, h = int(40 * PPM) + 2 * MARGIN, int(30 * PPM) + 2 * MARGIN
    im = Image.new("RGB", (w, h), (90, 90, 90))
    d = ImageDraw.Draw(im)
    d.rectangle([MARGIN, MARGIN, MARGIN + 40 * PPM - 1, MARGIN + 30 * PPM - 1], fill=(20, 110, 50))
    for x, y in [(10, 10), (30, 10), (20, 12)]:  # grey part bodies
        u, v = _px(x, y)
        d.rectangle([u - 40, v - 30, u + 40, v + 30], fill=(60, 60, 60))
    for x, y in dots:
        u, v = _px(x, y)
        d.ellipse([u - 5, v - 5, u + 5, v + 5], fill=(230, 40, 230))
    for x, y in plus:
        u, v = _px(x, y)
        d.rectangle([u - 6, v - 1, u + 6, v + 1], fill=(230, 40, 230))
        d.rectangle([u - 1, v - 6, u + 1, v + 6], fill=(230, 40, 230))
    path = tmp_path / "preview.png"
    im.save(path)
    return path


def _rot(pt, centre, deg):
    """Visual counter-clockwise rotation in y-down coordinates."""
    t = math.radians(deg)
    x, y = pt[0] - centre[0], pt[1] - centre[1]
    return (
        centre[0] + x * math.cos(t) + y * math.sin(t),
        centre[1] - x * math.sin(t) + y * math.cos(t),
    )


def test_pad_positions_follow_footprint_rotation(tmp_path):
    parts = {p["ref"]: p for p in jpa.board_parts(_board(tmp_path).read_text())}
    p1 = jpa.pin1(parts["U3"])
    # rot 90 (counter-clockwise): local (-2, -1.5) -> (-1.5, +2) offset.
    assert (round(p1["x"], 3), round(p1["y"], 3)) == (18.5, 14.0)
    assert jpa.edge_bbox(_board(tmp_path).read_text()) == (0.0, 0.0, 40.0, 30.0)


def test_audit_finds_turned_part_and_polarity(tmp_path):
    board = _board(tmp_path)
    parts = {p["ref"]: p for p in jpa.board_parts(board.read_text())}
    u1 = jpa.pin1(parts["U1"])
    u2 = jpa.pin1(parts["U2"])
    u3 = jpa.pin1(parts["U3"])
    # U2's model is turned 90 deg clockwise on screen: its dot sits 90 deg away from pad 1.
    dot_u2 = _rot((u2["x"], u2["y"]), parts["U2"]["centre"], -90)
    img = _image(
        tmp_path,
        dots=[(u1["x"], u1["y"]), dot_u2, (u3["x"], u3["y"])],
        plus=[(21.5, 22)],  # D1's "+" on pad 2 (anode): right
    )
    res = jpa.audit_jlc_preview({"images": [str(img)], "boardPath": str(board)})
    assert res["success"], res
    assert res["counts"]["ok"] == 2 and res["counts"]["off"] == 1, res
    off = [p for p in res["parts"] if p["status"] == "off"]
    assert off[0]["ref"] == "U2" and off[0]["angleErrorDeg"] == pytest.approx(90, abs=3)
    # Turned clockwise: +90 (counter-clockwise) more brings the dot onto pad 1.
    assert res["suggestedLcscRotationOverrides"] == {"C222": 90.0}
    assert res["counts"]["polarised"] == 1 and res["counts"]["polarityWrong"] == 0
    assert abs(res["images"][0]["pxPerMm"] - PPM) < 0.3
    saved = json.loads((tmp_path / "b.kicad_mcp.json").read_text())
    assert saved["jlcPreviewAudit"]["off"] == ["U2"]


def test_audit_uses_uploaded_cpl_and_flags_wrong_plus(tmp_path):
    board = _board(tmp_path)
    parts = {p["ref"]: p for p in jpa.board_parts(board.read_text())}
    u2 = jpa.pin1(parts["U2"])
    dot_u2 = _rot((u2["x"], u2["y"]), parts["U2"]["centre"], 180)
    img = _image(tmp_path, dots=[dot_u2], plus=[(18.5, 22)])  # "+" on the cathode pad
    cpl = tmp_path / "cpl.csv"
    cpl.write_text(
        "Designator,Mid X,Mid Y,Layer,Rotation\nU2,30mm,-10mm,Top,270.000000\n"
        "D1,20mm,-22mm,Top,0.000000\n"
    )
    res = jpa.audit_jlc_preview(
        {"images": [str(img)], "boardPath": str(board), "cplPath": str(cpl), "record": False}
    )
    assert res["success"], res
    u2r = [p for p in res["parts"] if p["ref"] == "U2"][0]
    assert u2r["currentCorrection"] == -90.0  # 270 applied by the uploaded CPL
    assert u2r["status"] == "off" and u2r["suggestedCorrection"] == 90.0
    assert res["counts"]["polarityWrong"] == 1
    assert res["polarity"][0]["plusAt"] == "pad 1"
    assert not (tmp_path / "b.kicad_mcp.json").exists()


def test_bad_inputs(tmp_path):
    board = _board(tmp_path)
    assert not jpa.audit_jlc_preview({"images": [], "boardPath": str(board)})["success"]
    assert not jpa.audit_jlc_preview({"images": ["nope.png"], "boardPath": str(board)})["success"]
    assert not jpa.audit_jlc_preview({"images": ["x.png"]})["success"]


def test_calibration_points_map_a_zoomed_crop(tmp_path):
    m = jpa.PxMap.from_points(
        [{"px": [100, 100], "mm": [10, 10]}, {"px": [320, 210], "mm": [20, 15]}]
    )
    assert m(210, 155) == pytest.approx((15.0, 12.5))
    assert m.px_per_mm == pytest.approx(22.0)
