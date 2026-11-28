"""Size-conscious image output for inline tool replies (get_board_2d_view).

An inline image is base64 text in the model's context: a 1600x1200 board PNG averaged 176 KB
(up to 409 KB) in a real session. Defaults here keep a render readable but small:

* the longer side is capped at ``maxPx`` (default 1200 px);
* PNGs are palette-quantised to ``colors`` colours (default 64; board renders use few colours,
  so this costs nothing visible and shrinks the file several times);
* JPEGs use ``jpegQuality`` (default 80).

``fullResolution: true`` restores the old behaviour (no cap beyond the renderer's own, no
quantisation, JPEG quality 90). Undecodable bytes are passed through unchanged.
"""

import io
from typing import Any, Dict, Optional, Tuple

DEFAULT_MAX_PX = 1200
DEFAULT_PNG_COLORS = 64
DEFAULT_JPEG_QUALITY = 80
FULL_JPEG_QUALITY = 90


def view_options(params: Dict[str, Any]) -> Dict[str, Any]:
    """``{full, maxPx, colors, jpegQuality}`` from tool params; raises ValueError on bad input."""
    full = bool(params.get("fullResolution", False))

    def as_int(key: str, default: Optional[int], lo: int, hi: int) -> Optional[int]:
        raw = params.get(key)
        if raw is None:
            return default
        try:
            val = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be an integer")
        if val < lo or val > hi:
            raise ValueError(f"{key} must be between {lo} and {hi}")
        return val

    max_px = as_int("maxPx", None if full else DEFAULT_MAX_PX, 64, 8192)
    colors = as_int("colors", 0 if full else DEFAULT_PNG_COLORS, 0, 256)
    if colors == 1:
        colors = 2
    quality = as_int("jpegQuality", FULL_JPEG_QUALITY if full else DEFAULT_JPEG_QUALITY, 10, 100)
    return {"full": full, "maxPx": max_px, "colors": colors, "jpegQuality": quality}


def default_canvas(params: Dict[str, Any], opts: Dict[str, Any]) -> Tuple[int, int]:
    """Requested (width, height) in px, defaulting to maxPx x 3/4 maxPx (1600x1200 when full)."""
    cap = opts.get("maxPx")
    default_w = 1600 if cap is None else min(1600, cap)
    width = int(params.get("width") or default_w)
    height = int(params.get("height") or round(default_w * 3 / 4))
    return width, height


def cap_size(width: int, height: int, opts: Dict[str, Any]) -> Tuple[int, int, bool]:
    """(width, height) scaled down to fit ``maxPx`` (aspect kept); third value: was capped."""
    cap = opts.get("maxPx")
    if cap is None or max(width, height) <= cap:
        return width, height, False
    f = cap / float(max(width, height))
    return max(1, int(round(width * f))), max(1, int(round(height * f))), True


def encode_image(img: Any, fmt: str, opts: Dict[str, Any]) -> bytes:
    """PNG (optionally quantised) or JPEG bytes of a PIL image, longer side capped at maxPx."""
    from PIL import Image

    w, h, capped = cap_size(img.size[0], img.size[1], opts)
    if capped:
        img = img.resize((w, h), Image.LANCZOS)
    buf = io.BytesIO()
    if fmt == "jpg":
        img.convert("RGB").save(buf, format="JPEG", quality=int(opts["jpegQuality"]))
    else:
        rgb = img.convert("RGB")
        if opts.get("colors"):
            rgb = rgb.quantize(colors=int(opts["colors"]), method=Image.Quantize.FASTOCTREE)
        rgb.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def reencode_bytes(data: bytes, fmt: str, opts: Dict[str, Any]) -> bytes:
    """Re-encode rendered PNG/JPEG bytes per ``opts``; anything undecodable passes through."""
    if opts.get("full") and not opts.get("colors") and opts.get("maxPx") is None:
        return data
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        return data
    out = encode_image(img, fmt, opts)
    # Never make it bigger (a tiny or already-optimal image).
    return out if len(out) < len(data) or fmt == "jpg" else data
