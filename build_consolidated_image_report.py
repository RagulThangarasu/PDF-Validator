"""Consolidated image-quality report (stage-vs-prod): one Excel workbook with

  1. Summary          - counters: stage publications, how many are tested, image-issue totals.
  2. Publications     - every stage publication, one row each, with its Tested / Not tested status
                         (complete list - none skipped).
  3. Stage pixelated  - rows where prod's picture/icon is fine but stage's copy of the SAME picture,
                         same section, differs: blur (far fewer pixels per inch, or softer edges, than
                         prod's own copy - the main issue) or a missing/added red-highlight overlay on an
                         otherwise identical picture (flagged separately, amber row). One row per finding -
                         prod and stage shown side by side at the SAME resolution/size so the difference is
                         a genuine visual comparison, never skipped (falls back to a raw-bbox crop if the
                         normal picture crop cannot be built), and never a neighbouring unrelated picture.
  4. Prod pixelated   - rows where the prod (source) PDF's own picture/icon is already a low-resolution
                         bitmap, independent of stage/testing - crawled directly from the prod library.
                         Every row carries a crop of the actual prod picture.
  5. Not tested       - the stage publications with no result yet (no prod match, or matched but not
                         run), with the reason for each.

Only genuine findings are used (results.json already reflects pdfval's [genuine] filtering - the same
findings a stage-vs-prod comparison run would show a reviewer).

Usage:
    .venv/bin/python build_consolidated_image_report.py [--out runs/_combined/image-quality-report.xlsx]
"""
from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))

import pymupdf
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage

from pdfval.app.server import PAIRS
from pdfval.report import prod_pixelated_report
from pdfval.report.image_report import _whole_picture, _zoom

RUNS_DIR = PROJECT / "runs"
BATCH = "stage-vs-prod"

# -- palette: one consistent, modern look reused across every sheet -----------------------------------
NAVY = "1F2A44"
TEAL = "0E7C7B"
RED = "C0392B"
AMBER = "B9770E"
GREEN = "1E8449"
GREY_TEXT = "5B6472"
ROW_ALT = "F4F6F8"
BORDER_CLR = "D9DCE1"

FONT_NAME = "Calibri"
TITLE_FONT = Font(name=FONT_NAME, size=16, bold=True, color="FFFFFF")
SUBTITLE_FONT = Font(name=FONT_NAME, size=10, italic=True, color="D7DEE8")
HEAD_FILL = PatternFill("solid", fgColor=NAVY)
HEAD_FONT = Font(name=FONT_NAME, size=10, bold=True, color="FFFFFF")
BODY_FONT = Font(name=FONT_NAME, size=10)
ALT_FILL = PatternFill("solid", fgColor=ROW_ALT)
THIN = Side(style="thin", color=BORDER_CLR)
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP_TOP = Alignment(wrap_text=True, vertical="top")
CENTER = Alignment(horizontal="center", vertical="center")

STATUS_FILL = {
    "Tested": PatternFill("solid", fgColor="D7F0DB"),
    "Not tested - no prod match": PatternFill("solid", fgColor="F8D7D3"),
    "Not tested - matched, no run yet": PatternFill("solid", fgColor="FCEBC9"),
}
STATUS_FONT = {
    "Tested": Font(name=FONT_NAME, size=10, bold=True, color=GREEN),
    "Not tested - no prod match": Font(name=FONT_NAME, size=10, bold=True, color=RED),
    "Not tested - matched, no run yet": Font(name=FONT_NAME, size=10, bold=True, color=AMBER),
}
SEVERITY_FONT = {
    "error": Font(name=FONT_NAME, size=10, bold=True, color=RED),
    "warning": Font(name=FONT_NAME, size=10, bold=True, color=AMBER),
    "info": Font(name=FONT_NAME, size=10, color=GREY_TEXT),
}
RED_FONT_PPI = Font(name=FONT_NAME, size=10, bold=True, color=RED)

# blur (resolution/sharpness) is the main issue; a missing red overlay highlight is the same picture with
# its prod highlight marks dropped in stage - flagged with its own fill so it is never confused with blur
BLUR_KINDS = {"image pixelated": "Image pixelated", "icon pixelated": "Icon pixelated",
              "image blurred": "Image blurred"}
OVERLAY_FILL = PatternFill("solid", fgColor="FCEBC9")  # amber tint: "overlay missing/added", not blur


def _stage_kind(f: dict) -> str | None:
    """The one label this report shows for a stage finding: a blur/pixelation kind, or - when the same
    picture only lost (or gained) its prod red-highlight overlay - "Red overlay missing/added". Anything
    else (labels, counts, alignment, ...) is out of scope for this report."""
    d = f.get("detail") or {}
    if d.get("kind") == "marks":
        return "Red overlay missing" if d.get("marks") == "missing" else "Red overlay added"
    return next((BLUR_KINDS[t] for t in (f.get("types") or []) if t in BLUR_KINDS), None)


def _collect_stage_issues(runs_dir: Path, batch: str) -> list[dict]:
    """Stage-side picture problems only: blur/pixelation (the main issue) and a missing/added red overlay
    highlight on an otherwise identical picture - one row per finding, newest run of every publication."""
    from pdfval.report.combined_report import _jobs, pick

    jobs = [j for j in _jobs(runs_dir) if j.get("batch") == batch]
    rows = []
    for _, sides in pick(jobs).items():
        job = sides.get("pdf") or sides.get("site")
        if not job or job.get("status") != "done":
            continue
        data = runs_dir / job["id"] / "results.json"
        if not data.exists():
            continue
        try:
            result = json.loads(data.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        name = (result.get("meta") or {}).get("name") or job.get("name") or job["id"]
        for sec in result.get("sections") or []:
            for f in sec.get("findings") or []:
                kind = _stage_kind(f)
                if not kind or not f.get("baseline") or not f.get("candidate"):
                    continue
                rows.append({
                    "publication": name, "run": job["id"], "kind": kind,
                    "section": sec.get("title") or "",
                    "candidate": f.get("candidate") or [], "baseline": f.get("baseline") or [],
                })
    rows.sort(key=lambda r: (r["publication"].lower(), r["kind"], r["section"].lower()))
    return rows


def _nearby_caption(doc: pymupdf.Document | None, page: int | None, bbox, max_chars: int = 42) -> str:
    """The picture's own name/caption if one sits right above or below it (a short label/callout line) -
    "" when there is none, so the column is only filled when a real name can be shown. Whole text lines
    only (grouped from the page's own words, never a rectangular clip through the middle of a line) so a
    caption never comes back as a stray clipped half-word from an unrelated paragraph beside the picture."""
    if doc is None or page is None or not bbox:
        return ""
    x0, y0, x1, y1 = bbox
    try:
        words = doc[page].get_text("words")
    except Exception:
        return ""
    lines: dict[tuple, list] = {}
    for wx0, wy0, wx1, wy1, text, blk, ln, _ in words:
        lines.setdefault((blk, ln), []).append((wx0, wy0, wx1, wy1, text))
    best_gap, best_text = 1e9, ""
    for ws in lines.values():
        lx0, lx1 = min(w[0] for w in ws), max(w[2] for w in ws)
        ly0, ly1 = min(w[1] for w in ws), max(w[3] for w in ws)
        if min(lx1, x1) - max(lx0, x0) < 0:
            continue  # no horizontal overlap with the picture: not its label
        gap = y0 - ly1 if ly1 <= y0 else (ly0 - y1 if ly0 >= y1 else None)
        if gap is None or not (0 <= gap <= 18):
            continue  # only right above / right below, close to the picture (not a paragraph further off)
        if gap < best_gap:
            best_gap = gap
            best_text = " ".join(w[4] for w in sorted(ws, key=lambda t: t[0]))
    return best_text if best_text and len(best_text) <= max_chars else ""


def _safe_picture(doc: pymupdf.Document, page: int, locs: list, max_area_ratio: float = 6.0) -> pymupdf.Pixmap | None:
    """The whole-figure crop (same merge _picture itself does), but rejected when the merge drifted far
    past the reported spot (a neighbouring, unrelated picture pulled in) - so the report never shows a
    picture other than the one the finding is actually about. None tells the caller to fall back to a
    tight raw-bbox crop instead. The merge is computed once (not twice, as calling _picture after its own
    sanity check would) - it is the costliest part of rendering a crop."""
    spot = pymupdf.Rect(locs[0]["bbox"])
    for l in locs[1:]:
        spot |= pymupdf.Rect(l["bbox"])
    pg = doc[page]
    clip = _whole_picture(pg, locs)
    if clip is None:
        return None
    if spot.get_area() > 0 and clip.get_area() > max_area_ratio * spot.get_area():
        return None
    clip &= pg.rect
    return pg.get_pixmap(matrix=pymupdf.Matrix(_zoom(pg, clip), _zoom(pg, clip)), clip=clip, alpha=False)


# -- status -------------------------------------------------------------------------------------------
def _tested_status() -> tuple[list[dict], list[dict], list[dict]]:
    """(matched-and-tested, matched-but-not-tested, no-prod-match) over every stage publication."""
    stage = PAIRS.suggest()["stage"]
    done_names = set()
    done_jobs: dict[str, dict] = {}
    for d in RUNS_DIR.iterdir():
        jp = d / "job.json"
        if not jp.exists():
            continue
        try:
            j = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if j.get("batch") == BATCH and j.get("status") == "done":
            done_names.add(j.get("name"))
            done_jobs[j.get("name")] = j

    tested, not_tested, no_match = [], [], []
    for s in stage:
        if s["title"] in done_names:
            # tested - even when the title-similarity matcher above missed the prod file (a manually
            # paired / hand-verified run still counts as tested, and shows the prod file it actually used)
            s = {**s, "prod": s.get("prod") or done_jobs[s["title"]].get("baseline")}
            tested.append(s)
        elif not s.get("prod"):
            no_match.append(s)
        else:
            not_tested.append(s)
    return tested, not_tested, no_match


def _open(path: str) -> pymupdf.Document | None:
    try:
        return pymupdf.open(path)
    except Exception:
        return None


# -- sheet styling helpers ------------------------------------------------------------------------------
def _band(ws, first_row: int, last_row: int, n_cols: int) -> None:
    """Zebra striping + consistent font/border over every data row already written."""
    for r in range(first_row, last_row + 1):
        for c in range(1, n_cols + 1):
            cell = ws.cell(r, c)
            if cell.font == Font():  # not already styled (severity/status cells keep their own font)
                cell.font = BODY_FONT
            cell.border = BOX
            if (r - first_row) % 2 == 1:
                cell.fill = ALT_FILL


def _title_band(ws, title: str, subtitle: str, n_cols: int, row_px: int = 34) -> int:
    """A banner row (merged, navy) above the header row - returns the next free row (the header row)."""
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n_cols)
    c = ws.cell(1, 1, title)
    c.font, c.fill, c.alignment = TITLE_FONT, PatternFill("solid", fgColor=NAVY), Alignment(vertical="center", indent=1)
    ws.row_dimensions[1].height = row_px
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=n_cols)
    c2 = ws.cell(2, 1, subtitle)
    c2.font, c2.fill, c2.alignment = SUBTITLE_FONT, PatternFill("solid", fgColor=NAVY), Alignment(vertical="center", indent=1)
    ws.row_dimensions[2].height = 18
    return 3


def _header(ws, header_row: int, cols: list[str]) -> None:
    for i, h in enumerate(cols, 1):
        c = ws.cell(header_row, i, h)
        c.fill, c.font = HEAD_FILL, HEAD_FONT
        c.alignment = Alignment(vertical="center", horizontal="center", wrap_text=True)
        c.border = BOX
    ws.row_dimensions[header_row].height = 22
    ws.freeze_panes = ws.cell(header_row + 1, 1).coordinate
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(cols))}{header_row}"


# -- image crop, with a fallback so a row is never left without a picture -----------------------------
def _fallback_crop(doc: pymupdf.Document, page: int, locs: list, pad: float = 16) -> pymupdf.Pixmap:
    """A padded crop around the raw bbox(es) only - no figure-detection / neighbour-merging. Used when
    _picture's own figure-detection fails, and always (tight pad) for icons: see _put_crop."""
    pg = doc[page]
    rect = pymupdf.Rect(locs[0]["bbox"])
    for l in locs[1:]:
        rect |= pymupdf.Rect(l["bbox"])
    rect = (rect + (-pad, -pad, pad, pad)) & pg.rect
    zoom = min(4.0, max(1.0, 700 / max(rect.width, 1)))
    return pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=rect, alpha=False)


def _render_crop(doc: pymupdf.Document | None, page: int | None, locs: list, *, tight: bool = False) -> "PILImage.Image | None":
    """The picture itself, as a PIL image at its own native resolution (a pixelated/blurred bitmap stays
    blocky/soft here - nothing is smoothed yet). None only when there is truly nothing to render.

    tight=True (icons) skips the whole-figure merge: an icon sits inches from other small icons in a
    toolbar/menu, so "join touching pieces" (right for a device photo built of several pieces) instead
    pulls in a neighbouring, unrelated icon - a tight pad around the reported spot only, never merged
    with anything else, is what actually matches the paired side."""
    if not doc or page is None or not locs:
        return None
    pix = None
    if tight:
        try:
            pix = _fallback_crop(doc, page, locs, pad=6)
        except Exception:
            pix = None
    else:
        try:
            pix = _safe_picture(doc, page, locs)  # rejects a merge that drifted onto an unrelated picture
        except Exception:
            pix = None
    if pix is None or pix.width < 2 or pix.height < 2:
        try:
            pix = _fallback_crop(doc, page, locs)
        except Exception:
            pix = None
    if pix is None:
        return None
    return PILImage.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")


def _place_image(ws, row: int, col: int, img: "PILImage.Image") -> None:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    ws.add_image(XLImage(buf), f"{get_column_letter(col)}{row}")
    ws.row_dimensions[row].height = max(ws.row_dimensions[row].height or 15, img.height * 0.78 + 8)


def _put_crop(ws, row: int, col: int, doc: pymupdf.Document | None, page: int | None, locs: list,
             *, tight: bool = False) -> bool:
    """A single picture, thumbnailed to fit the cell - used where there is no paired side to match its
    size to (the prod-only sheet). Returns False only when there is nothing to render."""
    img = _render_crop(doc, page, locs, tight=tight)
    if img is None:
        ws.cell(row, col, "(source PDF not available)" if not doc or page is None or not locs
                else "(could not render this picture)").font = Font(name=FONT_NAME, size=9, italic=True, color=GREY_TEXT)
        return False
    img = img.copy()
    img.thumbnail((280, 190))
    _place_image(ws, row, col, img)
    return True


def _put_pair(ws, row: int, col_a: int, col_b: int,
             doc_a: pymupdf.Document | None, page_a: int | None, locs_a: list,
             doc_b: pymupdf.Document | None, page_b: int | None, locs_b: list, *, tight: bool = False) -> None:
    """Prod and stage picture side by side at the SAME resolution/size - the point of the comparison
    (is stage's copy of this exact picture softer/blockier than prod's) only holds when both are shown at
    one shared scale, not each independently shrunk to fit its own cell. The smaller of the two renders
    sets the shared size: the bigger one is downsized to match it (never upsized/invented pixels), so a
    low-resolution stage copy still looks exactly as blocky as it is, and a high-resolution prod copy is
    not blown up past its own detail either."""
    img_a = _render_crop(doc_a, page_a, locs_a, tight=tight)
    img_b = _render_crop(doc_b, page_b, locs_b, tight=tight)
    missing = Font(name=FONT_NAME, size=9, italic=True, color=GREY_TEXT)
    if img_a is None:
        ws.cell(row, col_a, "(not available)").font = missing
    if img_b is None:
        ws.cell(row, col_b, "(not available)").font = missing
    if img_a is None or img_b is None:
        for img, col in ((img_a, col_a), (img_b, col_b)):
            if img is not None:
                img = img.copy()
                img.thumbnail((280, 190))
                _place_image(ws, row, col, img)
        return
    # the shared target size: the SMALLER of the two native renders (never upsized/interpolated past its
    # own real pixels - that would invent detail and hide exactly the blur/blockiness being checked for),
    # capped to fit the cell
    max_w, max_h = 280, 190
    tgt_w, tgt_h = min(img_a.width, img_b.width), min(img_a.height, img_b.height)
    cap = min(max_w / tgt_w, max_h / tgt_h, 1.0)
    w, h = max(1, round(tgt_w * cap)), max(1, round(tgt_h * cap))
    for img, col in ((img_a, col_a), (img_b, col_b)):
        _place_image(ws, row, col, img.resize((w, h), PILImage.LANCZOS))


# -- sheets ----------------------------------------------------------------------------------------------
def _publications_sheet(wb: Workbook, tested: list[dict], not_tested: list[dict], no_match: list[dict]) -> None:
    ws = wb.create_sheet("Publications")
    cols = ["#", "Publication", "Stage file", "Status", "Prod file matched"]
    top = _title_band(ws, "All stage publications - tested / not tested",
                      f"{len(tested) + len(not_tested) + len(no_match)} publication(s) total · "
                      f"{len(tested)} tested · {len(not_tested) + len(no_match)} not tested", len(cols))
    _header(ws, top, cols)
    widths = [6, 46, 60, 34, 60]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    rows = ([(s, "Tested") for s in tested]
            + [(s, "Not tested - matched, no run yet") for s in not_tested]
            + [(s, "Not tested - no prod match") for s in no_match])
    rows.sort(key=lambda t: t[0]["title"].lower())

    r = top + 1
    for n, (s, status) in enumerate(rows, 1):
        ws.cell(r, 1, n).alignment = CENTER
        ws.cell(r, 2, s["title"])
        ws.cell(r, 3, s.get("path", ""))
        st = ws.cell(r, 4, status)
        st.fill, st.font, st.alignment = STATUS_FILL[status], STATUS_FONT[status], CENTER
        ws.cell(r, 5, s.get("prod", "") or "—")
        r += 1
    _band(ws, top + 1, r - 1, len(cols))


def _stage_sheet(wb: Workbook) -> int:
    rows = _collect_stage_issues(RUNS_DIR, BATCH)
    ws = wb.create_sheet("Stage pixelated (prod OK)")
    cols = ["#", "Publication", "Section", "Kind", "Image name",
            "Prod picture (source, OK)", "Stage picture"]
    top = _title_band(ws, "Stage blur/overlay - prod is fine, stage differs (same section, same picture)",
                      f"{len(rows)} finding(s) · blur (far fewer pixels per inch, or softer edges, than prod's "
                      "own copy) is the main issue; a picture that only lost its prod red-highlight overlay is "
                      "flagged separately (amber row) - prod and stage shown side by side at the same resolution",
                      len(cols))
    _header(ws, top, cols)
    widths = [6, 32, 24, 16, 28, 40, 40]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    opened_b: dict[str, pymupdf.Document | None] = {}
    opened_a: dict[str, pymupdf.Document | None] = {}
    r = top + 1
    overlay_rows: list[int] = []
    for n, row in enumerate(rows, 1):
        if row["run"] not in opened_b:
            opened_b[row["run"]] = _open(str(RUNS_DIR / row["run"] / "candidate.pdf"))
            opened_a[row["run"]] = _open(str(RUNS_DIR / row["run"] / "baseline.pdf"))
        B, A = opened_b[row["run"]], opened_a[row["run"]]
        overlay = row["kind"].startswith("Red overlay")
        if overlay:
            overlay_rows.append(r)
        ws.cell(r, 1, n).alignment = CENTER
        ws.cell(r, 2, row["publication"])
        ws.cell(r, 3, row["section"] or "(untitled)")
        kc = ws.cell(r, 4, row["kind"])
        if overlay:
            kc.font = Font(name=FONT_NAME, size=10, bold=True, color=AMBER)
        tight = row["kind"].lower().startswith("icon")  # an icon sits inches from other icons in a
        # toolbar/menu - whole-figure merging (right for a multi-piece device photo) would pull in a
        # neighbouring, unrelated icon instead, so icons always get a tight crop of the reported spot only
        blocs = row["baseline"] or []
        bpage = blocs[0]["page"] if blocs else None
        blocs = [l for l in blocs if l.get("page") == bpage] if bpage is not None else []
        locs = row["candidate"] or []
        page = locs[0]["page"] if locs else None
        locs = [l for l in locs if l.get("page") == page] if page is not None else []
        ws.cell(r, 5, _nearby_caption(A, bpage, blocs[0]["bbox"] if blocs else None))
        _put_pair(ws, r, 6, 7, A, bpage, blocs, B, page, locs, tight=tight)
        r += 1
    for d in list(opened_b.values()) + list(opened_a.values()):
        if d:
            d.close()
    _band(ws, top + 1, r - 1, len(cols))
    for rr in overlay_rows:  # applied after the zebra striping so it is never overwritten by it
        for c in range(1, len(cols) + 1):
            ws.cell(rr, c).fill = OVERLAY_FILL
    return len(rows)


def _prod_sheet(wb: Workbook) -> int:
    rows = prod_pixelated_report.collect()
    ws = wb.create_sheet("Prod pixelated (source)")
    cols = ["#", "Publication", "Section", "Kind", "Image name", "Pixels per inch", "Prod picture"]
    top = _title_band(ws, "Prod pixelated - low-resolution artwork in the prod (source) PDF itself",
                      f"{len(rows)} finding(s) · no stage, no comparison involved - each picture/icon "
                      "measured at the resolution it is actually printed at", len(cols))
    _header(ws, top, cols)
    widths = [6, 32, 24, 10, 28, 15, 40]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    opened: dict[str, pymupdf.Document | None] = {}
    r = top + 1
    for n, row in enumerate(rows, 1):
        if row["path"] not in opened:
            opened[row["path"]] = _open(row["path"])
        A = opened[row["path"]]
        ws.cell(r, 1, n).alignment = CENTER
        ws.cell(r, 2, row["publication"])
        ws.cell(r, 3, row["section"] or "(untitled)")
        ws.cell(r, 4, row["kind"])
        ws.cell(r, 5, _nearby_caption(A, row["page"] - 1, tuple(row["bbox"])))
        ppi = ws.cell(r, 6, row["ppi"])
        ppi.font, ppi.alignment = RED_FONT_PPI, CENTER
        _put_crop(ws, r, 7, A, row["page"] - 1, [{"page": row["page"] - 1, "bbox": tuple(row["bbox"])}],
                 tight=row["kind"].lower().startswith("icon"))
        r += 1
    for d in opened.values():
        if d:
            d.close()
    _band(ws, top + 1, r - 1, len(cols))
    return len(rows)


def _not_tested_sheet(wb: Workbook, not_tested: list[dict], no_match: list[dict]) -> int:
    ws = wb.create_sheet("Not tested (detail)")
    cols = ["#", "Publication", "Stage file", "Reason", "Prod match found"]
    top = _title_band(ws, "Not tested - detail",
                      f"{len(not_tested) + len(no_match)} publication(s) still need a stage-vs-prod run",
                      len(cols))
    _header(ws, top, cols)
    widths = [6, 44, 60, 40, 44]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    r = top + 1
    n = 0
    for s in sorted(not_tested, key=lambda s: s["title"].lower()):
        n += 1
        ws.cell(r, 1, n).alignment = CENTER
        ws.cell(r, 2, s["title"])
        ws.cell(r, 3, s.get("path", ""))
        ws.cell(r, 4, "Matched to a prod PDF but no finished comparison run yet").font = SEVERITY_FONT["warning"]
        ws.cell(r, 5, s.get("prod", ""))
        r += 1
    for s in sorted(no_match, key=lambda s: s["title"].lower()):
        n += 1
        ws.cell(r, 1, n).alignment = CENTER
        ws.cell(r, 2, s["title"])
        ws.cell(r, 3, s.get("path", ""))
        ws.cell(r, 4, "No matching prod PDF found - cannot be compared").font = SEVERITY_FONT["error"]
        ws.cell(r, 5, "—")
        r += 1
    _band(ws, top + 1, r - 1, len(cols))
    return n


def _summary_sheet(wb: Workbook, tested: int, not_tested: int, no_match: int,
                    stage_rows: int, prod_rows: int, stage_pubs: int, prod_pubs: int, prod_pubs_total: int) -> None:
    ws = wb.create_sheet("Summary", 0)
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 54
    ws.column_dimensions["B"].width = 16
    ws.merge_cells("A1:B1")
    c = ws["A1"]
    c.value, c.font, c.fill = "Image quality - consolidated report (stage vs prod)", TITLE_FONT, PatternFill("solid", fgColor=NAVY)
    c.alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[1].height = 34
    ws.merge_cells("A2:B2")
    c2 = ws["A2"]
    c2.value, c2.font, c2.fill = "Only genuine findings (pdfval's [genuine] filtering already applied)", SUBTITLE_FONT, PatternFill("solid", fgColor=NAVY)
    c2.alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[2].height = 18

    sections = [
        ("STAGE PUBLICATIONS", None),
        ("Total stage publications", tested + not_tested + no_match),
        ("Matched to a prod PDF", tested + not_tested),
        ("Tested (finished stage-vs-prod comparison)", tested),
        ("NOT tested - matched, no run yet", not_tested),
        ("NOT tested - no prod match available", no_match),
        ("", None),
        ("STAGE PIXELATED (prod OK, stage regressed)", None),
        ("Findings", stage_rows),
        ("Publications affected", stage_pubs),
        ("", None),
        ("PROD PIXELATED (source library, all products)", None),
        ("Findings", prod_rows),
        ("Products affected", prod_pubs),
        ("Products in prod library", prod_pubs_total),
    ]
    r = 4
    for label, val in sections:
        if val is None and label == "":
            r += 1
            continue
        if val is None:  # section heading
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=2)
            h = ws.cell(r, 1, label)
            h.font = Font(name=FONT_NAME, size=11, bold=True, color=TEAL)
            r += 1
            continue
        a = ws.cell(r, 1, label)
        a.font = BODY_FONT
        a.alignment = Alignment(indent=1)
        v = ws.cell(r, 2, val)
        v.alignment = Alignment(horizontal="right")
        if "NOT tested" in label:
            v.font = Font(name=FONT_NAME, size=10, bold=True, color=RED if "no prod match" in label else AMBER)
        elif label == "Findings":
            v.font = Font(name=FONT_NAME, size=10, bold=True, color=RED if val else GREEN)
        else:
            v.font = Font(name=FONT_NAME, size=10, bold=True, color=NAVY)
        r += 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(RUNS_DIR / "_combined" / "image-quality-report.xlsx"))
    args = ap.parse_args()

    tested, not_tested, no_match = _tested_status()
    print(f"stage publications: {len(tested) + len(not_tested) + len(no_match)}  "
          f"tested={len(tested)}  not-tested(matched)={len(not_tested)}  no-prod-match={len(no_match)}")

    wb = Workbook()
    wb.remove(wb.active)
    _publications_sheet(wb, tested, not_tested, no_match)
    stage_rows_n = _stage_sheet(wb)
    prod_rows_n = _prod_sheet(wb)
    _not_tested_sheet(wb, not_tested, no_match)

    from pdfval.app.server import PROJECT as P, Library, _main_per_product
    lib = Library(P / "pdf-prod", P / "pdf-prod-pdfs")
    prod_pubs_total = len(_main_per_product(lib.status()["files"]))
    stage_rows = _collect_stage_issues(RUNS_DIR, BATCH)
    prod_rows = prod_pixelated_report.collect()
    _summary_sheet(wb, len(tested), len(not_tested), len(no_match), len(stage_rows), len(prod_rows),
                   len({r["publication"] for r in stage_rows}),
                   len({r["publication"] for r in prod_rows}), prod_pubs_total)
    wb.move_sheet("Summary", offset=-len(wb.sheetnames))  # keep Summary first

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    print(f"stage pixelated findings: {stage_rows_n}")
    print(f"prod pixelated findings:  {prod_rows_n}")
    print(f"report: {out}")


if __name__ == "__main__":
    main()
