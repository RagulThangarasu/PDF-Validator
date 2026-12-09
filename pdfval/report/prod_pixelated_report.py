"""One report over every product in the prod library for pixelated artwork *in the prod (source) PDF
itself* - a picture or inline icon that is already a low-resolution bitmap on its own, with no stage and
no comparison run involved at all.

It crawls pdf-prod-pdfs (plus any archive under pdf-prod not yet unpacked into it) directly - the whole
library, not just the publications that happen to already have a comparison run under runs/ - picks the
one main file per product the same way the Prod/Stage pairs page does (not a "…_marked" review copy, and
not the original an "…_updates" file replaces), and measures every embedded bitmap at the resolution it is
actually printed at. Anything below assets.pixelated_ppi (110 by default) is reported, together with the
section it sits in (found straight from the PDF's own outline/headings) and a crop of the picture itself.

Pictures and icons share that one bar: inline_icons.min_dpi (200) is not reused here, since it only
judges a *stage* icon against a sharper prod original, not whether an icon is good enough on its own -
small icons read as sharp well below 200 dpi (a 24pt icon only needs ~35 pixels across to look like a
clean circle or glyph); reusing it flagged hundreds of perfectly clean icons as "pixelated".
"""
from __future__ import annotations

import csv
from pathlib import Path

import pymupdf

from .. import extract
from ..checks.assets import _ppi, _rel_width, _sharpness, icon_max
from ..engine import load_config
from ..sections import build_anchors

HEAD = ["Publication", "Kind", "Section", "Pixels per inch", "Page", "File"]
RED, GREEN, GREY = (0.85, 0.18, 0.13), (0.09, 0.64, 0.23), (0.35, 0.38, 0.45)


def _section_titles(doc, cfg: dict) -> list[tuple[int, str]]:
    """(page, title) for every located heading, in document order - so an image's page can be matched to
    the last heading at or before it, straight from the PDF's own outline/headings (no stage needed)."""
    anchors = sorted((a for a in build_anchors(doc, cfg) if a.located), key=lambda a: a.word)
    return [(a.page, a.title) for a in anchors]


def _section_for(page0: int, titles: list[tuple[int, str]]) -> str:
    title = ""
    for p, t in titles:
        if p > page0:
            break
        title = t
    return title


def collect(library_root: str | Path | None = None, archive_root: str | Path | None = None) -> list[dict]:
    """One row per pixelated prod picture or icon, crawled straight from every product's main PDF in the
    prod library - no comparison run, no stage, involved at all."""
    from ..app.server import PROJECT, Library, _main_per_product

    lib = Library(Path(archive_root) if archive_root else PROJECT / "pdf-prod",
                  Path(library_root) if library_root else PROJECT / "pdf-prod-pdfs")
    main = _main_per_product(lib.status()["files"])
    cfg = load_config()
    acfg = cfg.get("assets", {})
    # inline_icons.min_dpi (200) only judges a *stage* icon against a sharper prod original - it is not
    # a quality bar an icon has to clear on its own. A genuinely low-resolution icon still has to clear
    # the same bar as any other picture (pixelated_ppi, 110): icons rendered between 110-200 dpi look
    # clean on their own (a 24pt icon only needs ~35 pixels across to read as a sharp circle or glyph).
    low_dpi = acfg.get("pixelated_ppi", 110)
    # a full-bleed cover/background graphic (as wide as the content box or wider) that is mostly flat
    # colour with just a wordmark or a few simple shapes on it: the low pixels-per-inch of the canvas
    # as a whole is not what the reader sees - there is no fine detail anywhere for it to blur or block,
    # so it reads as clean even under pixelated_ppi (the same reasoning icon_max already applies to small
    # icons, here for art that is large by width but just as plain). A real low-resolution photo or
    # diagram that happens to be full-bleed still has plenty of edges (contrast, i.e. Laplacian variance)
    # and is still reported.
    full_bleed_min_width, full_bleed_max_detail = 0.9, 800.0
    rows = []
    for f in main.values():
        try:
            doc = extract.load(f["path"], "baseline", cfg)
        except Exception:
            continue
        titles = _section_titles(doc, cfg)
        for im in doc.images:
            ppi = _ppi(im)
            if ppi is None:
                continue
            icon = icon_max(doc, im, acfg)
            if ppi >= low_dpi:
                continue
            if _rel_width(doc, im) >= full_bleed_min_width:
                detail = _sharpness(doc, im)
                if detail is not None and detail < full_bleed_max_detail:
                    continue
            rows.append({
                "publication": f["name"], "path": f["path"], "kind": "Icon" if icon else "Image",
                "section": _section_for(im.page, titles), "ppi": round(ppi),
                "page": im.page + 1, "bbox": list(im.bbox),
            })
    rows.sort(key=lambda r: (r["publication"].lower(), r["kind"], r["page"]))
    return rows


def write_csv(rows: list[dict], path: str | Path) -> Path:
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(HEAD)
        for r in rows:
            w.writerow([r["publication"], r["kind"], r["section"], r["ppi"], r["page"], r["path"]])
    return path


def _open_prod_pdf(path: str) -> pymupdf.Document | None:
    try:
        return pymupdf.open(path)
    except Exception:
        return None


def build_pdf(rows: list[dict], out: str | Path, publications: int = 0) -> Path:
    """The report: how many products have pixelated artwork in prod, then one page per finding, product
    by product - the section it is in, and the picture itself at its own resolution."""
    from .image_report import _picture

    out = Path(out)
    doc = pymupdf.open()
    W, H, M = 842, 595, 28  # A4 landscape
    affected = len({r["publication"] for r in rows})
    by_kind = {k: sum(1 for r in rows if r["kind"] == k) for k in ("Image", "Icon")}

    cover = doc.new_page(width=W, height=H)
    cover.insert_text((M, M + 16), "Pixelated artwork in prod — image and icon pixelation in the source PDF itself",
                      fontsize=16, fontname="hebo")
    cover.insert_text((M, M + 36), f"{len(rows)} finding(s) in {affected} of {publications} product(s) in the prod "
                      "library. Each picture or icon below is printed from a bitmap too coarse for its own size -"
                      " it looks blocky or blurred when zoomed in or printed, with no stage involved.",
                      fontsize=9, fontname="helv", color=GREY)
    top = M + 64
    for k in ("Image", "Icon"):
        n = by_kind.get(k, 0)
        cover.insert_text((M, top), f"{k} pixelated:", fontsize=11, fontname="hebo")
        cover.insert_text((M + 140, top), str(n), fontsize=11, fontname="hebo", color=RED if n else GREEN)
        top += 18
    if not rows:
        cover.insert_text((M, top + 10), "No pixelated image or icon found in any prod publication.",
                          fontsize=10, fontname="helv", color=GREEN)

    opened: dict[str, pymupdf.Document | None] = {}
    for r in rows:
        if r["path"] not in opened:
            opened[r["path"]] = _open_prod_pdf(r["path"])
        A = opened[r["path"]]

        p = doc.new_page(width=W, height=H)
        p.insert_text((M, M + 12), f"{r['publication']}", fontsize=12, fontname="hebo")
        p.insert_text((M, M + 28), f"Section: {r['section'] or '(untitled)'}   ·   {r['kind']} pixelated in prod   ·   "
                      f"{r['ppi']} pixels per inch (p.{r['page']})", fontsize=9, fontname="helv", color=GREY)

        img_top = M + 48
        box = pymupdf.Rect(M, img_top, W - M, H - M)
        if not A:
            p.insert_text((M, img_top + 20), "(not available)", fontsize=9, fontname="helv", color=GREY)
            continue
        loc = {"page": r["page"] - 1, "bbox": tuple(r["bbox"])}
        try:
            pix = _picture(A, loc["page"], [loc])
        except Exception:
            p.insert_text((M, img_top + 20), "(could not render)", fontsize=9, fontname="helv", color=GREY)
            continue
        sc = min(box.width / pix.width, box.height / pix.height, 1.0)
        rr = pymupdf.Rect(box.x0, box.y0, box.x0 + pix.width * sc, box.y0 + pix.height * sc)
        p.insert_image(rr, pixmap=pix)
        p.draw_rect(rr, color=(0.8, 0.82, 0.86), width=0.5)

    for d in opened.values():
        if d:
            d.close()
    doc.save(out, deflate=True, garbage=3)
    return out


def build(library_root: str | Path | None = None, archive_root: str | Path | None = None,
          out_dir: str | Path | None = None, stem: str = "prod-pixelated-issues") -> dict:
    from ..app.server import PROJECT, Library, _main_per_product

    out_dir = Path(out_dir) if out_dir else PROJECT / "runs" / "_combined"
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = collect(library_root, archive_root)
    lib = Library(Path(archive_root) if archive_root else PROJECT / "pdf-prod",
                  Path(library_root) if library_root else PROJECT / "pdf-prod-pdfs")
    publications = len(_main_per_product(lib.status()["files"]))
    return {"pdf": str(build_pdf(rows, out_dir / f"{stem}.pdf", publications=publications)),
            "csv": str(write_csv(rows, out_dir / f"{stem}.csv")),
            "rows": len(rows), "publications": len({r["publication"] for r in rows})}
