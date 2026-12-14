import io
import pymupdf
from PIL import Image, ImageDraw
import image_source_check as isc


def pic(kind, size=(200, 100)):
    im = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(im)
    w, h = size
    if kind == "circle":
        d.ellipse((w * .2, h * .1, w * .8, h * .9), fill="navy")
    elif kind == "bars":
        for i in range(0, w, w // 8):
            d.rectangle((i, 0, i + w // 16, h), fill="darkred")
    elif kind == "black":
        d.rectangle((0, 0, w, h), fill="black")
    elif kind == "diag":
        d.polygon([(0, h), (w, 0), (w, h)], fill="green")
    return im


def png(im):
    b = io.BytesIO(); im.save(b, "PNG"); return b.getvalue()


def make_pdf(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(pymupdf.Rect(50, 50, 150, 100), stream=png(pic("circle")))        # 200x100 px printed 100x50 pt
    page.insert_image(pymupdf.Rect(50, 200, 150, 250), stream=png(pic("bars")))
    f = tmp_path / "src.pdf"; doc.save(f); return f


def web(im):
    return isc.analyse_bytes(png(im), "image/png", "x.png")


def test_source_pictures_are_read(tmp_path):
    src = isc.SourcePdf(make_pdf(tmp_path))
    assert sorted((p["pw"], p["ph"]) for p in src.pics) == [(200, 100), (200, 100)]
    assert round(src.pics[0]["w_pt"]) == 100


def test_verdicts(tmp_path):
    src = isc.SourcePdf(make_pdf(tmp_path))
    ok = isc.check(src, web(pic("circle")), (133, 67))
    assert ok["verdict"] == "PASS" and ok["src_px"] == "200x100"
    smaller = isc.check(src, web(pic("circle", (100, 50))), (100, 50))
    assert smaller["verdict"] == "PASS"                                   # smaller than the source is fine
    big = isc.check(src, web(pic("circle", (800, 400))), (133, 67))
    assert big["verdict"] == "OVERSIZED" and big["ratio"] == "4.00x"
    shown = isc.check(src, web(pic("circle")), (600, 300))                # same file, shown 4.5x larger than printed
    assert shown["verdict"] == "OVERSIZED" and "shown 600" in shown["note"]
    assert isc.check(src, web(pic("black")), (133, 67))["verdict"] == "BLACKOUT"
    diff = isc.check(src, web(pic("diag")), (133, 67))                    # 200x100 like the source, but another picture
    assert diff["verdict"] == "DIFFERENT"
    assert isc.check(src, web(pic("diag", (333, 111))), (300, 100))["verdict"] == "NO MATCH"


def test_no_source_and_vector():
    assert isc.check(None, web(pic("circle")), None)["verdict"] == "n/a"
    assert isc.check(None, web(pic("black")), None)["verdict"] == "BLACKOUT"
    assert isc.check(None, None, None)["verdict"] == "n/a"
    assert isc.analyse_bytes(b"<svg/>", "image/svg+xml", "a.svg") is None
