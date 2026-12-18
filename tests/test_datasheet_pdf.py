"""datasheet_find / datasheet_page on a PDF generated in the test (no network)."""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import datasheet_pdf as dp  # noqa: E402

pytestmark = pytest.mark.unit

pymupdf = pytest.importorskip("pymupdf")


@pytest.fixture
def pdf(tmp_path) -> Path:
    doc = pymupdf.open()
    texts = [
        "Product overview\nLow noise amplifier",
        "Pin Configuration and\nFunctions\nPA9 USART1_TX\nPA10 USART1_RX",
        "Electrical characteristics\nPA9 drive strength",
    ]
    for text in texts:
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), text, fontsize=12)
    path = tmp_path / "part.pdf"
    doc.save(str(path))
    doc.close()
    return path


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setattr(dp, "cache_dir", lambda: tmp_path / "cache" / "datasheets")

    def no_network(url, dest, timeout=60.0):  # pragma: no cover
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(dp, "_download", no_network)


def test_find_pages_and_snippets(pdf):
    r = dp.datasheet_find({"pdf": str(pdf), "text": "pin configuration and functions"})
    assert r["success"], r
    assert [p["page"] for p in r["pages"]] == [2]  # words span a line break
    assert "Pin Configuration" in r["pages"][0]["snippet"]
    r = dp.datasheet_find({"pdf": str(pdf), "text": "PA9"})
    assert r["pagesMatched"] == 2 and r["matches"] == 2 and r["pageCount"] == 3
    r = dp.datasheet_find({"pdf": str(pdf), "text": "PA9", "maxResults": 1})
    assert len(r["pages"]) == 1 and "first 1 shown" in r["message"]
    r = dp.datasheet_find({"pdf": str(pdf), "text": r"USART\d_(TX|RX)", "regex": True})
    assert r["matches"] == 2
    r = dp.datasheet_find({"pdf": str(pdf), "text": "nothing here"})
    assert r["success"] and r["pages"] == [] and "not found" in r["message"]


def test_find_errors(pdf, tmp_path):
    assert dp.datasheet_find({"pdf": str(pdf)})["success"] is False
    assert dp.datasheet_find({"pdf": str(tmp_path / "x.pdf"), "text": "a"})["success"] is False
    bad = tmp_path / "bad.pdf"
    bad.write_text("not a pdf", encoding="utf-8")
    assert dp.datasheet_find({"pdf": str(bad), "text": "a"})["success"] is False
    r = dp.datasheet_find({"pdf": str(pdf), "text": "(", "regex": True})
    assert r["success"] is False and "regex" in r["message"]


def test_page_image_inline_and_crop(pdf):
    r = dp.datasheet_page({"pdf": str(pdf), "page": 2, "dpi": 72})
    assert r["success"], r
    png = base64.b64decode(r["imageData"])
    assert png.startswith(b"\x89PNG")
    assert (r["width"], r["height"]) == (595, 842)
    r = dp.datasheet_page(
        {"pdf": str(pdf), "page": 2, "dpi": 144, "crop": {"top": 0, "bottom": 0.25}}
    )
    assert r["width"] == 1190 and r["height"] == pytest.approx(421, abs=1)
    r = dp.datasheet_page({"pdf": str(pdf), "page": 1, "format": "jpg", "dpi": 50})
    assert base64.b64decode(r["imageData"])[:2] == b"\xff\xd8"


def test_page_size_cap_file_mode_and_errors(pdf, tmp_path):
    r = dp.datasheet_page({"pdf": str(pdf), "page": 1, "dpi": 400})
    assert max(r["width"], r["height"]) <= dp.MAX_PIXELS and r["notes"]
    out = tmp_path / "img" / "p1.png"
    r = dp.datasheet_page({"pdf": str(pdf), "page": 1, "outputPath": str(out)})
    assert out.is_file() and "imageData" not in r and r["filePath"] == str(out)
    assert dp.datasheet_page({"pdf": str(pdf), "page": 9})["success"] is False
    assert (
        dp.datasheet_page({"pdf": str(pdf), "page": 1, "crop": {"top": 0.9, "bottom": 0.1}})[
            "success"
        ]
        is False
    )
    assert dp.datasheet_page({"pdf": str(pdf), "page": 1, "format": "gif"})["success"] is False


def test_url_download_is_cached(pdf, monkeypatch):
    calls = []

    def fake_download(url, dest, timeout=60.0):
        calls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pdf.read_bytes())

    monkeypatch.setattr(dp, "_download", fake_download)
    url = "https://example.com/ds/part.pdf?rev=2"
    r1 = dp.datasheet_find({"pdf": url, "text": "PA10"})
    r2 = dp.datasheet_find({"pdf": url, "text": "PA10"})
    assert r1["source"] == "download" and r2["source"] == "cache"
    assert len(calls) == 1 and r1["pdf"] == r2["pdf"]
    assert Path(r1["pdf"]).name.endswith("part.pdf")
    dp.datasheet_page({"pdf": url, "page": 1, "refresh": True})
    assert len(calls) == 2


def test_lcsc_number_uses_catalog_url(pdf, monkeypatch):
    seen = []

    def fake_download(url, dest, timeout=60.0):
        seen.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pdf.read_bytes())

    monkeypatch.setattr(dp, "_download", fake_download)
    monkeypatch.setattr(dp, "_lcsc_url", lambda lcsc, db: f"https://example.com/{lcsc}.pdf")
    # JLC's signed link is tried first; keep the test offline.
    import commands.jlc_live as jlc_live

    monkeypatch.setattr(jlc_live, "datasheet_urls", lambda lcsc: [])
    r = dp.datasheet_find({"pdf": "c2040", "text": "PA9"})
    assert r["success"] and seen == ["https://example.com/C2040.pdf"]
    assert r["source"] == "lcsc-download"


def test_download_rejects_non_pdf(tmp_path, monkeypatch):
    class Resp:
        def __init__(self, data):
            self.data = data

        def read(self, n):
            return self.data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.undo()  # restore the real _download
    monkeypatch.setattr(dp.urllib.request, "urlopen", lambda req, timeout: Resp(b"<html>"))
    with pytest.raises(dp.DatasheetError, match="did not return a PDF"):
        dp._download("https://example.com/a.pdf", tmp_path / "a.pdf")
    monkeypatch.setattr(dp.urllib.request, "urlopen", lambda req, timeout: Resp(b"%PDF-1.7 x"))
    dp._download("https://example.com/a.pdf", tmp_path / "a.pdf")
    assert (tmp_path / "a.pdf").read_bytes().startswith(b"%PDF")


def test_missing_renderer_is_reported(pdf, monkeypatch):
    def broken():
        raise dp.DatasheetError("PDF support needs PyMuPDF: pip install pymupdf")

    monkeypatch.setattr(dp, "_pymupdf", broken)
    r = dp.datasheet_page({"pdf": str(pdf), "page": 1})
    assert r["success"] is False and "PyMuPDF" in r["message"]
