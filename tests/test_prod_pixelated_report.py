"""prod_pixelated_report: pixelated images/icons crawled straight from the prod library's own PDFs
(pdf-prod-pdfs, pdf-prod) - no stage, no comparison run, just each embedded bitmap measured at its own
placed resolution."""
import pymupdf
import pytest

from pdfval.model import Anchor, Doc, Image, PageInfo
from pdfval.report import prod_pixelated_report as ppr


def _library_pdf(root, group, product, name):
    """A minimal real PDF at a path Library.status() recognises: <group>/<product>/.../<name>.pdf."""
    d = root / group / product
    d.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    doc.new_page(width=595, height=842)
    path = d / name
    doc.save(path)
    return path


def _fake_doc(path):
    """A low-res picture, a low-res icon, and a sharp picture, on the one page - geometry chosen so a
    picture (wide) and an icon (narrow, < 8% of the 495pt-wide content box) are told apart by width alone."""
    return Doc(path=path, label="baseline",
               pages=[PageInfo(width=595, height=842, left=50, right=545)], words=[], lines=[],
               images=[
                   Image(page=0, bbox=(100, 100, 500, 400), px=(300, 200)),  # 48 ppi: pixelated picture
                   Image(page=0, bbox=(50, 50, 71, 71), px=(30, 30)),  # 103 ppi, narrow: pixelated icon
                   Image(page=0, bbox=(100, 500, 500, 800), px=(2000, 1600)),  # 360 ppi: sharp, not reported
                   Image(page=0, bbox=(150, 50, 171, 71), px=(47, 47)),  # 160 ppi, narrow: a clean icon,
                                                                          # not reported (below the old
                                                                          # 200 dpi inline-icon bar, but
                                                                          # that bar only judges a stage
                                                                          # icon against a sharper prod one)
               ], outline=[])


@pytest.fixture(autouse=True)
def _stub(monkeypatch):
    monkeypatch.setattr(ppr.extract, "load", lambda path, label, cfg: _fake_doc(path))
    monkeypatch.setattr(ppr, "build_anchors", lambda doc, cfg: [Anchor("Setup", "setup", 1, 0, 0.0, 0)])


def test_only_low_resolution_pictures_and_icons_are_collected(tmp_path):
    root = tmp_path / "pdf-prod-pdfs"
    _library_pdf(root, "FM", "ProductA", "ProductA.pdf")
    rows = ppr.collect(root, tmp_path / "pdf-prod")
    assert {(r["kind"], r["ppi"]) for r in rows} == {("Image", 48), ("Icon", 103)}
    assert all(r["section"] == "Setup" for r in rows)


def test_an_empty_library_contributes_no_rows(tmp_path):
    root = tmp_path / "pdf-prod-pdfs"
    root.mkdir()
    assert ppr.collect(root, tmp_path / "pdf-prod") == []


def test_only_the_main_file_of_a_product_counts(tmp_path):
    """Two files for the same product (the manual, and a "…_marked" review copy): only the manual - not
    both - contributes findings, the same dedup rule the Prod/Stage pairs page uses."""
    root = tmp_path / "pdf-prod-pdfs"
    _library_pdf(root, "FM", "ProductB", "ProductB.pdf")
    _library_pdf(root, "FM", "ProductB", "ProductB_marked.pdf")
    rows = ppr.collect(root, tmp_path / "pdf-prod")
    assert {r["path"] for r in rows} == {str(root / "FM" / "ProductB" / "ProductB.pdf")}


def test_build_writes_csv_and_pdf_with_one_row_per_finding(tmp_path):
    root = tmp_path / "pdf-prod-pdfs"
    _library_pdf(root, "FM", "ProductC", "ProductC.pdf")
    got = ppr.build(root, tmp_path / "pdf-prod", tmp_path / "out")
    assert got["rows"] == 2 and got["publications"] == 1
    csv_text = (tmp_path / "out" / "prod-pixelated-issues.csv").read_text(encoding="utf-8-sig")
    assert csv_text.count("\n") == 3  # header + 2 rows (+ trailing newline)
    doc = pymupdf.open(got["pdf"])
    assert len(doc) == 3  # cover + one page per finding
    assert "ProductC" in doc[1].get_text() and "Setup" in doc[1].get_text()
