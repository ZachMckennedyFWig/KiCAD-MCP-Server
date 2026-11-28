"""utils.image_output: small inline board images by default (get_board_2d_view)."""

import io
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image, ImageDraw

from utils import image_output as io_mod

pytestmark = pytest.mark.unit


def _board_like(w=1600, h=1200):
    """A render-like image: dark background, coloured copper, grey anti-aliased edges."""
    img = Image.new("RGB", (w, h), (16, 18, 24))
    d = ImageDraw.Draw(img)
    for i in range(0, w, 23):
        d.line([(i, 0), (w - i, h)], fill=(200, 52, 52), width=3)
    for j in range(0, h, 31):
        d.ellipse([j, j // 2, j + 40, j // 2 + 40], outline=(77, 127, 196), width=2)
    return img.resize((w // 2, h // 2), Image.LANCZOS).resize((w, h), Image.BILINEAR)


def test_options_defaults_and_full_resolution():
    opts = io_mod.view_options({})
    assert opts == {"full": False, "maxPx": 1200, "colors": 64, "jpegQuality": 80}
    full = io_mod.view_options({"fullResolution": True})
    assert full["maxPx"] is None and full["colors"] == 0 and full["jpegQuality"] == 90
    assert io_mod.default_canvas({}, opts) == (1200, 900)
    assert io_mod.default_canvas({}, full) == (1600, 1200)
    with pytest.raises(ValueError):
        io_mod.view_options({"maxPx": 10})
    with pytest.raises(ValueError):
        io_mod.view_options({"colors": "many"})


def test_cap_size_keeps_aspect():
    opts = io_mod.view_options({})
    assert io_mod.cap_size(1600, 1200, opts) == (1200, 900, True)
    assert io_mod.cap_size(800, 600, opts) == (800, 600, False)
    assert io_mod.cap_size(5000, 100, io_mod.view_options({"fullResolution": True}))[2] is False


def test_default_png_is_much_smaller_than_full_colour_full_size():
    img = _board_like()
    full = io_mod.encode_image(img, "png", io_mod.view_options({"fullResolution": True}))
    small = io_mod.encode_image(img, "png", io_mod.view_options({}))
    out = Image.open(io.BytesIO(small))
    assert max(out.size) == 1200 and out.mode == "P"
    assert len(small) < len(full) / 2
    jpg = io_mod.encode_image(img, "jpg", io_mod.view_options({"jpegQuality": 60}))
    assert Image.open(io.BytesIO(jpg)).format == "JPEG"


def test_reencode_passes_through_undecodable_bytes():
    assert io_mod.reencode_bytes(b"not an image", "png", io_mod.view_options({})) == b"not an image"


def test_kicad_cli_view_requests_capped_canvas(tmp_path):
    """The kicad-cli path converts the SVG at the capped size, with the aspect kept."""
    sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
    from commands.board.view import BoardViewCommands

    board_path = tmp_path / "B.kicad_pcb"
    board_path.write_text("(kicad_pcb)")
    svg = tmp_path / "B.svg"
    svg.write_bytes(b"<svg/>")
    board = MagicMock()
    board.GetFileName.return_value = str(board_path)
    buf = io.BytesIO()
    _board_like(1200, 900).save(buf, format="PNG")
    seen = {}

    def fake_svg_to_png(path, width, height):
        seen["size"] = (width, height)
        return buf.getvalue()

    ok = MagicMock(returncode=0, stderr="", stdout="")
    with (
        patch("commands.board.view.resolve_kicad_cli", return_value="kicad-cli"),
        patch("subprocess.run", return_value=ok),
        patch("glob.glob", return_value=[str(svg)]),
        patch("commands.board.view._svg_to_png", side_effect=fake_svg_to_png),
    ):
        res = BoardViewCommands(board=board).get_board_2d_view({"width": 3000, "height": 1500})
    assert res["success"], res
    assert seen["size"] == (1200, 600)
    assert "capped" in res["message"]
    assert len(res["imageData"]) < len(buf.getvalue()) * 4 / 3
