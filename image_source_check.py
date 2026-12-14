"""Cross-validate the pictures of a web guide against its SOURCE (prod) PDF.

The PDF holds each picture's original size: the embedded pixels, and the size it is printed at. A web picture
is matched to its PDF picture by appearance (grey 32x32 thumbnails, normalised correlation, same shape), and
then:

    OVERSIZED  the web file has more pixels than the source picture, or the page shows it larger than the
               source prints it                                          -> highlighted, fix
    BLACKOUT   the web picture is black (or blank) where the source has a picture -> highlighted, fix
    DIFFERENT  the web file is the same size as a source picture but looks different (corrupt / wrong
               picture / wrong colour space)                            -> highlighted, fix
    PASS       found in the source and not larger than it (smaller is fine)
    NO MATCH   not found in the source PDF (a picture only the web has) - shown, not a failure
    n/a        no source PDF, vector (SVG), or not decodable
"""
from __future__ import annotations

import io
from pathlib import Path

import numpy as np

SIG = 32
MIN_PT = 16          # pictures printed smaller than this (rules, bullets, slices) are not compared
MATCH_CORR = 0.80    # normalised correlation that counts as "the same picture"
ASPECT_TOL = 0.10    # the web file and the source picture must have the same shape, within 10 %


def _grey_thumb(img) -> np.ndarray:
    from PIL import Image, ImageFilter
    g = img.convert("L").resize((SIG, SIG), Image.LANCZOS).filter(ImageFilter.GaussianBlur(1))
    return np.asarray(g, dtype=np.float32).ravel()


def _norm(v: np.ndarray) -> np.ndarray | None:
    v = v - v.mean()
    n = float(np.linalg.norm(v))
    return None if n < 1.0 else v / n    # flat picture: nothing to correlate


def _on_white(img):
    from PIL import Image
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        return bg.convert("RGB")
    return img.convert("RGB")


def describe(img) -> dict:
    """Pixel size, shape, thumbnail and how dark / flat the picture is (transparency shown on white)."""
    img = _on_white(img)
    t = _grey_thumb(img)
    return {"px": img.size, "aspect": img.size[0] / max(1, img.size[1]), "mean": float(t.mean()), "std": float(t.std()),
            "dark": float((np.asarray(img.convert("L")) < 24).mean()), "vec": _norm(t)}


def analyse_bytes(body: bytes, ctype: str = "", url: str = "") -> dict | None:
    """describe() for the bytes of a web picture; None when it is vector (SVG) or cannot be decoded."""
    if "svg" in ctype or url.lower().split("?")[0].endswith((".svg", ".svgz")) or len(body) > 60_000_000:
        return None
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(body))
        img.load()
        return describe(img)
    except Exception:
        return None


class SourcePdf:
    """Every picture of a PDF with its embedded size, printed size and thumbnail."""

    def __init__(self, path: str | Path):
        import pymupdf
        from PIL import Image
        self.path = str(path)
        self.pics: list[dict] = []
        doc = pymupdf.open(self.path)
        seen: set[tuple[int, int]] = set()
        for pno, page in enumerate(doc, 1):
            try:
                infos = page.get_image_info(xrefs=True)
            except Exception:
                continue
            for im in infos:
                x0, y0, x1, y1 = im["bbox"]
                w, h = x1 - x0, y1 - y0
                if im.get("xref", 0) == 0 or w < MIN_PT or h < MIN_PT or im["width"] < 8 or im["height"] < 8:
                    continue
                key = (im["xref"], round(w))
                if key in seen:
                    continue
                seen.add(key)
                try:   # what is printed there, so transparency and masks come out as the reader sees them
                    zoom = min(4.0, max(0.5, 160 / max(w, h)))
                    pm = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=pymupdf.Rect(x0, y0, x1, y1), alpha=False)
                    d = describe(Image.frombytes("RGB", (pm.width, pm.height), pm.samples))
                except Exception:
                    continue
                d.update(page=pno, xref=im["xref"], pw=im["width"], ph=im["height"], w_pt=w, h_pt=h,
                         aspect=im["width"] / im["height"])    # the file's own shape, not the clip's
                self.pics.append(d)
        doc.close()
        self.mat = np.array([p["vec"] if p["vec"] is not None else np.zeros(SIG * SIG, np.float32) for p in self.pics],
                            dtype=np.float32) if self.pics else np.zeros((0, SIG * SIG), np.float32)
        self.asp = np.array([p["aspect"] for p in self.pics], dtype=np.float32)

    def match(self, web: dict) -> tuple[dict | None, float]:
        """The source picture that looks like this web picture (same shape), and the correlation."""
        if web is None or web["vec"] is None or not len(self.pics):
            return None, 0.0
        ok = np.abs(self.asp / max(web["aspect"], 1e-6) - 1) <= ASPECT_TOL
        if not ok.any():
            return None, 0.0
        idx = np.flatnonzero(ok)
        c = self.mat[idx] @ web["vec"]
        j = int(np.argmax(c))
        return self.pics[int(idx[j])], float(c[j])

    def same_size(self, px: tuple[int, int]) -> list[dict]:
        w, h = px
        return [p for p in self.pics if abs(p["pw"] - w) <= max(2, w * 0.01) and abs(p["ph"] - h) <= max(2, h * 0.01)]


def check(src: SourcePdf | None, web: dict | None, shown: tuple[int, int] | None, *,
          file_factor: float = 1.25, display_factor: float = 1.5) -> dict:
    """Verdict for one web picture. Keys: verdict, note, src_px, src_css, src_page, ratio."""
    out = {"verdict": "n/a", "note": "", "src_px": "", "src_css": "", "src_page": "", "ratio": ""}
    if web is None:
        out["note"] = "vector or not decodable"
        return out
    black = web["dark"] > 0.97
    blank = web["std"] < 1.5 and web["mean"] > 245
    if src is None:
        if black:
            return {**out, "verdict": "BLACKOUT", "note": "the picture is entirely black"}
        return out
    sized = src.same_size(web["px"])
    if black or blank:
        flat_in_source = any(p["dark"] > 0.97 or (p["std"] < 1.5 and p["mean"] > 245) for p in sized)
        if sized and flat_in_source:
            return {**out, "verdict": "PASS", "note": "black / blank in the source too"}
        p = sized[0] if sized else None
        what = "black" if black else "blank (all white)"
        return {**out, "verdict": "BLACKOUT", "note": f"the picture is {what}" + (f"; the source has it at {web['px'][0]}x{web['px'][1]} on p.{p['page']}" if p else ""),
                "src_px": f"{p['pw']}x{p['ph']}" if p else "", "src_page": p["page"] if p else ""}
    p, c = src.match(web)
    if p is None or c < MATCH_CORR:
        if sized and web["vec"] is not None:   # right size, but nothing in the source looks like it
            best = max(sized, key=lambda q: float(q["vec"] @ web["vec"]) if q["vec"] is not None else -1)
            cc = float(best["vec"] @ web["vec"]) if best["vec"] is not None else 0.0
            return {**out, "verdict": "DIFFERENT", "note": f"same size as the source picture on p.{best['page']} ({web['px'][0]}x{web['px'][1]}) but looks different (match {cc:.2f})",
                    "src_px": f"{best['pw']}x{best['ph']}", "src_page": best["page"], "ratio": f"{cc:.2f}"}
        return {**out, "verdict": "NO MATCH", "note": "not found in the source PDF"}
    w, h = web["px"]
    css_w, css_h = p["w_pt"] * 96 / 72, p["h_pt"] * 96 / 72
    r = max(w / p["pw"], h / p["ph"])
    out.update(src_px=f"{p['pw']}x{p['ph']}", src_css=f"{css_w:.0f}x{css_h:.0f}", src_page=p["page"], ratio=f"{r:.2f}x")
    why = []
    if r > file_factor:
        why.append(f"file is {w}x{h} px, the source picture is {p['pw']}x{p['ph']} px ({r:.1f}x more pixels)")
    if shown and shown[0] > 0 and shown[0] > css_w * display_factor and shown[0] - css_w > 40:
        why.append(f"shown {shown[0]} px wide, the source prints it at {css_w:.0f} px ({shown[0] / css_w:.1f}x)")
    if why:
        out.update(verdict="OVERSIZED", note="; ".join(why))
    else:
        out.update(verdict="PASS", note=f"not larger than the source (match {c:.2f})")
    return out
