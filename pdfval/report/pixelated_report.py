"""One report over every publication for two kinds of picture issue: pixelated artwork (a stage picture
or inline icon that prints from far fewer pixels per inch than prod's own copy of it - blurry / blocky
when zoomed or printed) and a missing image label (prod's picture carries a short text label / callout
number that stage's copy of the same artwork does not).

It reads the finished runs under runs/ (the newest run of each publication) and keeps only findings
typed "image pixelated", "icon pixelated", "image label missing" or "missing image label", grouped by
publication and section, so a reviewer can tell at a glance which publications still have low-resolution
artwork or a dropped label, and where it sits (the section it is in). Only the stage picture is shown -
this report validates stage only, not prod - rendered at its own resolution so a pixelated picture's
blockiness, or the stage picture missing a label prod has, is plain to see. Everything else a run found
is deliberately absent - each publication's own report still carries all of it.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pymupdf

TYPES = {"image pixelated": "Image pixelated", "icon pixelated": "Icon pixelated",
         "image label missing": "Label missing", "missing image label": "Label missing"}
HEAD = ["Publication", "Kind", "Section", "Severity", "Stage pages", "Description"]
RED, GREEN, GREY = (0.85, 0.18, 0.13), (0.09, 0.64, 0.23), (0.35, 0.38, 0.45)


def _pages(f: dict, side: str) -> str:
    """The pages a finding sits on, as "p.3, 4" - "" when that side has none."""
    ps = sorted({(l.get("page", 0) + 1) for l in (f.get(side) or []) if isinstance(l, dict)})
    return "p." + ", ".join(str(p) for p in ps[:6]) + ("…" if len(ps) > 6 else "") if ps else ""


def collect(runs_dir: str | Path, batch: str | None = None) -> list[dict]:
    """One row per pixelated / missing-label finding, over the newest run of every publication - the
    section it sits in, and the raw stage locations (page + bbox) so the report can crop the actual
    picture. batch restricts this to the runs of one batch only (e.g. a single "every stage PDF vs its
    prod PDF" sweep), the same meaning as bundle's --batch."""
    from .combined_report import _jobs, pick

    runs_dir = Path(runs_dir)
    jobs = _jobs(runs_dir)
    if batch:
        jobs = [j for j in jobs if j.get("batch") == batch]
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
                kind = next((TYPES[t] for t in (f.get("types") or []) if t in TYPES), "")
                if not kind:
                    continue
                rows.append({
                    "publication": name, "run": job["id"], "kind": kind,
                    "section": sec.get("title") or "", "severity": f.get("severity", ""),
                    "stage": _pages(f, "candidate"),
                    "message": " ".join((f.get("message") or "").split()),
                    "candidate": f.get("candidate") or [],
                    "baseline": f.get("baseline") or [],
                })
    rows.sort(key=lambda r: (r["publication"].lower(), r["kind"], r["section"].lower()))
    return rows


def write_csv(rows: list[dict], path: str | Path) -> Path:
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(HEAD)
        for r in rows:
            w.writerow([r["publication"], r["kind"], r["section"], r["severity"], r["stage"], r["message"]])
    return path


def _open_stage_pdf(runs_dir: Path, run_id: str) -> pymupdf.Document | None:
    """The run's own saved copy of the stage PDF (stable even if the original moves)."""
    try:
        return pymupdf.open(runs_dir / run_id / "candidate.pdf")
    except Exception:
        return None


def build_pdf(rows: list[dict], runs_dir: str | Path, out: str | Path, publications: int = 0) -> Path:
    """The report: how many publications have pixelated artwork or a missing image label, then one page
    per finding, publication by publication - the section it is in, and the stage picture (stage only,
    not prod) at its own resolution, so the pixelation (or the missing label) is plain to see."""
    from .image_report import _picture

    out, runs_dir = Path(out), Path(runs_dir)
    doc = pymupdf.open()
    W, H, M = 842, 595, 28  # A4 landscape
    affected = len({r["publication"] for r in rows})
    kinds = list(dict.fromkeys(TYPES.values()))  # "Image pixelated", "Icon pixelated", "Label missing" - in order, no dupes
    by_kind = {k: sum(1 for r in rows if r["kind"] == k) for k in kinds}

    cover = doc.new_page(width=W, height=H)
    cover.insert_text((M, M + 16), "Pixelated artwork & missing image labels — across publications (stage only)",
                      fontsize=16, fontname="hebo")
    cover.insert_text((M, M + 36), f"{len(rows)} finding(s) in {affected} of {publications} publication(s)."
                      " Either stage prints the picture or icon from far fewer pixels per inch than it should"
                      " (blocky or blurred when zoomed in or printed), or stage's copy of a prod picture is"
                      " missing its label / callout number.",
                      fontsize=9, fontname="helv", color=GREY)
    top = M + 64
    for k in kinds:
        n = by_kind.get(k, 0)
        cover.insert_text((M, top), f"{k}:", fontsize=11, fontname="hebo")
        cover.insert_text((M + 140, top), str(n), fontsize=11, fontname="hebo", color=RED if n else GREEN)
        top += 18
    if not rows:
        cover.insert_text((M, top + 10), "No pixelated image or icon, and no missing image label, found in any publication.",
                          fontsize=10, fontname="helv", color=GREEN)

    opened: dict[str, pymupdf.Document | None] = {}
    for r in rows:
        if r["run"] not in opened:
            opened[r["run"]] = _open_stage_pdf(runs_dir, r["run"])
        B = opened[r["run"]]

        p = doc.new_page(width=W, height=H)
        p.insert_text((M, M + 12), f"{r['publication']}", fontsize=12, fontname="hebo")
        p.insert_text((M, M + 28), f"Section: {r['section'] or '(untitled)'}   ·   {r['kind']}   ·   "
                      f"{r['severity']}", fontsize=9, fontname="helv", color=GREY)
        tw = pymupdf.TextWriter(p.rect)
        try:
            uni = pymupdf.Font("notos")
        except Exception:
            uni = pymupdf.Font("helv")
        msg = r["message"] if len(r["message"]) <= 220 else r["message"][:219].rstrip() + "…"
        tw.append((M, M + 44), msg, font=uni, fontsize=9)
        tw.write_text(p, color=(0.11, 0.14, 0.19))

        img_top = M + 58
        box = pymupdf.Rect(M, img_top, W - M, H - M)
        locs = r["candidate"]
        if not B or not locs:
            p.insert_text((M, img_top + 20), "(not available)", fontsize=9, fontname="helv", color=GREY)
            continue
        loc = locs[0]
        try:
            pix = _picture(B, loc["page"], [l for l in locs if l.get("page") == loc["page"]])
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


def build(runs_dir: str | Path, out_dir: str | Path | None = None, stem: str = "pixelated-issues",
          batch: str | None = None) -> dict:
    runs_dir = Path(runs_dir)
    out_dir = Path(out_dir) if out_dir else runs_dir / "_combined"
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = collect(runs_dir, batch=batch)
    from .combined_report import _jobs, pick
    jobs = _jobs(runs_dir)
    if batch:
        jobs = [j for j in jobs if j.get("batch") == batch]
    publications = len(pick(jobs))
    return {"pdf": str(build_pdf(rows, runs_dir, out_dir / f"{stem}.pdf", publications=publications)),
            "csv": str(write_csv(rows, out_dir / f"{stem}.csv")),
            "rows": len(rows), "publications": len({r["publication"] for r in rows})}

