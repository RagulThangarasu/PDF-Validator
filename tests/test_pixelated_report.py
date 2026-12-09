"""pixelated_report: only "image pixelated" / "icon pixelated" / "image label missing" /
"missing image label" findings, collected across every publication's newest run - everything else a
run found is left out."""
import json

import pymupdf

from pdfval.report import pixelated_report


def _run(runs_dir, run_id, name, sections, created="2026-01-01T00:00:00"):
    d = runs_dir / run_id
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({"id": run_id, "name": name, "created": created, "status": "done",
                                            "options": {"mode": "pdf"}}), encoding="utf-8")
    (d / "results.json").write_text(json.dumps({"meta": {"name": name}, "sections": sections}), encoding="utf-8")


def _finding(types, section="Setup", severity="warning", message="pixelated", baseline=None, candidate=None):
    return {"types": types, "severity": severity, "message": message,
            "baseline": baseline or [{"page": 0, "bbox": [0, 0, 1, 1]}],
            "candidate": candidate or [{"page": 2, "bbox": [0, 0, 1, 1]}]}


def test_only_pixelated_findings_are_collected(tmp_path):
    runs = tmp_path / "runs"
    _run(runs, "r1", "Product A vs stage.pdf", [
        {"title": "Setup", "findings": [
            _finding(["icon pixelated"], message="Icon pixelated in stage: 2 icon(s)"),
            _finding(["missing text"], message="not pixelation, must be dropped"),
        ]},
        {"title": "Specs", "findings": [_finding(["image pixelated"], message="Image pixelated in stage")]},
    ])
    rows = pixelated_report.collect(runs)
    assert {r["message"] for r in rows} == {"Icon pixelated in stage: 2 icon(s)", "Image pixelated in stage"}
    assert {r["kind"] for r in rows} == {"Icon pixelated", "Image pixelated"}
    assert all(r["publication"] == "Product A vs stage.pdf" for r in rows)


def test_missing_image_label_findings_are_also_collected(tmp_path):
    runs = tmp_path / "runs"
    _run(runs, "r1", "Product E vs stage.pdf", [
        {"title": "Setup", "findings": [
            _finding(["missing image label"], message="Image label missing in stage: “Fig. 1”"),
            _finding(["image label missing"], message="Picture text missing in stage: labels “A”"),
            _finding(["missing text"], message="not a label issue, must be dropped"),
        ]},
    ])
    rows = pixelated_report.collect(runs)
    assert {r["kind"] for r in rows} == {"Label missing"}
    assert {r["message"] for r in rows} == {"Image label missing in stage: “Fig. 1”",
                                            "Picture text missing in stage: labels “A”"}


def test_a_publication_with_nothing_pixelated_contributes_no_rows(tmp_path):
    runs = tmp_path / "runs"
    _run(runs, "r1", "Clean product vs stage.pdf", [
        {"title": "Setup", "findings": [_finding(["missing text"])]},
    ])
    assert pixelated_report.collect(runs) == []


def test_only_the_newest_run_of_a_publication_counts(tmp_path):
    runs = tmp_path / "runs"
    _run(runs, "old", "Product B vs stage.pdf", [
        {"title": "Setup", "findings": [_finding(["icon pixelated"], message="old run finding")]},
    ], created="2026-01-01T00:00:00")
    _run(runs, "new", "Product B vs stage.pdf", [
        {"title": "Setup", "findings": [_finding(["icon pixelated"], message="new run finding")]},
    ], created="2026-02-01T00:00:00")
    rows = pixelated_report.collect(runs)
    assert [r["message"] for r in rows] == ["new run finding"]


def _tiny_pdf(path):
    doc = pymupdf.open()
    pg = doc.new_page(width=300, height=300)
    pg.insert_image(pymupdf.Rect(20, 20, 200, 200), pixmap=pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 50), False))
    doc.save(path)


def test_build_writes_csv_and_pdf_with_one_row_per_finding(tmp_path):
    runs = tmp_path / "runs"
    _run(runs, "r1", "Product C vs stage.pdf", [
        {"title": "Setup", "findings": [_finding(["image pixelated"]), _finding(["icon pixelated"])]},
    ])
    _tiny_pdf(runs / "r1" / "baseline.pdf")
    _tiny_pdf(runs / "r1" / "candidate.pdf")
    got = pixelated_report.build(runs, tmp_path / "out")
    assert got["rows"] == 2 and got["publications"] == 1
    csv_text = (tmp_path / "out" / "pixelated-issues.csv").read_text(encoding="utf-8-sig")
    assert csv_text.count("\n") == 3  # header + 2 rows (+ trailing newline)
    doc = pymupdf.open(got["pdf"])
    assert len(doc) == 3  # cover + one page per finding
    assert "Product C" in doc[1].get_text() and "Setup" in doc[1].get_text()


def test_a_finding_whose_run_has_no_saved_pdf_still_gets_a_page(tmp_path):
    """A run from before baseline.pdf/candidate.pdf were saved: the finding is still listed, with
    "(not available)" where the picture would be, instead of the report failing outright."""
    runs = tmp_path / "runs"
    _run(runs, "r1", "Product D vs stage.pdf", [
        {"title": "Setup", "findings": [_finding(["icon pixelated"])]},
    ])
    got = pixelated_report.build(runs, tmp_path / "out")
    doc = pymupdf.open(got["pdf"])
    assert len(doc) == 2
    assert "not available" in doc[1].get_text()
