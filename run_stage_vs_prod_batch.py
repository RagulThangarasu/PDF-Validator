"""One-off driver: compare every stage PDF against its matched prod PDF (Pairs.suggest()'s pairing,
the same the web UI uses) and save each run under runs/, exactly like the server would, so the existing
cross-publication reports (pixelated_report, combined_report, ...) can read them. Run once with:

    .venv/bin/python run_stage_vs_prod_batch.py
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


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]


def main() -> None:
    pairs = [s for s in PAIRS.suggest()["stage"] if s.get("prod")]
    print(f"{len(pairs)} stage PDF(s) matched to a prod PDF — running compare on each")
    cfg = engine.load_config()
    runs_dir = PROJECT / "runs"
    ok, failed = 0, []
    for n, s in enumerate(pairs, 1):
        name = s["title"]
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        out = runs_dir / run_id
        print(f"[{n}/{len(pairs)}] {name} ...", flush=True)
        try:
            result = engine.compare(s["prod"], s["path"], cfg)
            result["meta"]["name"] = name
            writer.write_all(result, out, shots="none", full=False)
            (out / "job.json").write_text(json.dumps({
                "id": run_id, "name": name, "created": datetime.now().isoformat(timespec="seconds"),
                "status": "done", "baseline": s["prod"], "candidate": s["path"],
                "options": {"mode": "pdf"}, "batch": "stage-vs-prod"}, indent=1), encoding="utf-8")
            ok += 1
        except Exception as e:
            failed.append((name, str(e)))
            print(f"    FAILED: {e}")
    print(f"\n{ok} run(s) completed, {len(failed)} failed")
    for name, err in failed:
        print(f"  - {name}: {err}")


if __name__ == "__main__":
    main()
