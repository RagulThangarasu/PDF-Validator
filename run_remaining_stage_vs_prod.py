"""One-off driver: compare every stage PDF that is matched to a prod PDF but has NOT yet been run
(no finished run under runs/ tagged batch="stage-vs-prod"), so repeat calls do not waste time re-running
publications already tested. Saves each run under runs/ exactly like run_stage_vs_prod_batch.py / the
server would, so the existing cross-publication reports (pixelated_report, prod_pixelated_report,
build_consolidated_image_report.py) can read them.

    .venv/bin/python run_remaining_stage_vs_prod.py
"""
from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))

from pdfval import engine
from pdfval.app.server import PAIRS
from pdfval.report import writer

BATCH = "stage-vs-prod"
RUNS_DIR = PROJECT / "runs"


def _already_done() -> set[str]:
    done = set()
    for d in RUNS_DIR.iterdir():
        jp = d / "job.json"
        if not jp.exists():
            continue
        try:
            j = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if j.get("batch") == BATCH and j.get("status") == "done":
            done.add(j.get("name"))
    return done


def main() -> None:
    done = _already_done()
    pairs = [s for s in PAIRS.suggest()["stage"] if s.get("prod") and s["title"] not in done]
    print(f"{len(pairs)} stage PDF(s) matched to a prod PDF and still not tested - running compare on each",
          flush=True)
    cfg = engine.load_config()
    ok, failed = 0, []
    for n, s in enumerate(pairs, 1):
        name = s["title"]
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        out = RUNS_DIR / run_id
        print(f"[{n}/{len(pairs)}] {name} ...", flush=True)
        try:
            result = engine.compare(s["prod"], s["path"], cfg)
            result["meta"]["name"] = name
            writer.write_all(result, out, shots="none", full=False)
            (out / "job.json").write_text(json.dumps({
                "id": run_id, "name": name, "created": datetime.now().isoformat(timespec="seconds"),
                "status": "done", "baseline": s["prod"], "candidate": s["path"],
                "options": {"mode": "pdf"}, "batch": BATCH}, indent=1), encoding="utf-8")
            ok += 1
            print(f"    done ({ok}/{n})", flush=True)
        except Exception as e:
            failed.append((name, str(e)))
            print(f"    FAILED: {e}", flush=True)
    print(f"\n{ok} run(s) completed, {len(failed)} failed", flush=True)
    for name, err in failed:
        print(f"  - {name}: {err}", flush=True)


if __name__ == "__main__":
    main()
