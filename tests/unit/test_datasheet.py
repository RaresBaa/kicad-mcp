"""Datasheet and reference-design helpers that need no PDF tools or network."""

import base64
import io
import zipfile

import pytest
import zstandard

from kicad_mcp import errors
from kicad_mcp.backends import sexpr
from kicad_mcp.services import datasheet as ds, refdesign


def test_classify(tmp_path):
    assert ds.classify("~") == ("none", "")
    assert ds.classify("Undefined") == ("none", "")
    assert ds.classify("kicad-embed://a%20b.pdf") == ("embed", "a b.pdf")
    assert ds.classify("https://x.com/a.pdf") == ("url", "https://x.com/a.pdf")
    assert ds.classify("www.st.com/resource/l78.pdf") == ("url", "https://www.st.com/resource/l78.pdf")
    assert ds.classify("docs/a.pdf", tmp_path) == ("file", str(tmp_path / "docs/a.pdf"))
    with pytest.raises(errors.KicadError):
        ds.classify(r"\\server\share\a.pdf")


def test_embedded_roundtrip():
    payload = b"%PDF-1.4 hello"
    b64 = base64.b64encode(zstandard.ZstdCompressor().compress(payload)).decode()
    text = (f'(footprint "X" (embedded_files (file (name "x.pdf") (type datasheet) '
            f'(data |{b64[:10]}\n{b64[10:]}|) (checksum "0"))))')
    root = sexpr.parse_one(text)
    files = ds.embedded_files(root)
    assert list(files) == ["x.pdf"] and ds.embedded_datasheets(root) == ["x.pdf"]
    assert ds.decode_embedded(files["x.pdf"]) == payload


def test_index_sections_skips_toc():
    toc = "\n".join(f"{i} Typical Application ........ {i}" for i in range(8))
    pages = [toc,
             "1 Features\n  Pin Configuration and Functions      other column",
             "9.2 Typical Application\nFigure 12. Typical Application Circuit",
             "11 Layout\n11.1 Layout Guidelines",
             "Absolute Maximum Ratings\nPACKAGE OUTLINE\nRecommended Land Pattern"]
    s = ds.index_sections(pages)
    assert s["pinout"] == [2] and s["typical_application"] == [3]
    assert s["layout"] == [4] and s["absolute_maximum"] == [5]
    assert s["package"] == [5] and s["land_pattern"] == [5]


def test_search_ranks_pages():
    pages = ["nothing here", "VIN max 6 V; VIN min 2.5 V", "enable pin EN and VIN"]
    hits = ds.search(pages, "vin")
    assert [h["page"] for h in hits] == [2, 3] and hits[0]["matches"] == 2
    assert ds.search(pages, "enable vin")[0]["page"] == 3


def test_pdf_links():
    html = '<a href="/ds/part.pdf">x</a><a href="https://o.com/datasheet?id=3">y</a><a href="/">z</a>'
    assert ds.pdf_links(html, "https://m.com/p/1") == [
        "https://m.com/ds/part.pdf", "https://o.com/datasheet?id=3"]


def test_archive_url():
    assert refdesign.archive_url("https://github.com/o/r") == (
        "https://codeload.github.com/o/r/zip/HEAD", "")
    assert refdesign.archive_url("https://github.com/o/r/tree/main/hw/board") == (
        "https://codeload.github.com/o/r/zip/main", "hw/board")
    assert refdesign.archive_url("https://x.org/a.zip") == ("https://x.org/a.zip", "")


def test_extract_refuses_escapes(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("repo-main/board.kicad_pro", "{}")
        z.writestr("../evil.txt", "x")
        z.writestr("/abs.txt", "x")
    assert refdesign.extract(buf.getvalue(), tmp_path / "out") == 1
    assert (tmp_path / "out/repo-main/board.kicad_pro").exists()
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path / "out/abs.txt").exists()
