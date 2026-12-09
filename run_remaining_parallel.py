"""Parallel driver: compare every stage PDF matched to a prod PDF that has NOT yet been run (no
finished run under runs/ tagged batch="stage-vs-prod"), several at a time via a process pool - each
comparison is independent (its own PDFs, its own run folder), so running N of them at once on an
N-core machine is a straight speedup over run_remaining_stage_vs_prod.py's one-at-a-time loop.

    .venv/bin/python run_remaining_parallel.py [--workers 4]
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))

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


def _one(name: str, prod_path: str, stage_path: str) -> tuple[str, bool, str]:
    """Runs in a worker process: one full compare + write. Returns (name, ok, error-or-run-id)."""
    import sys as _sys
    _sys.path.insert(0, str(PROJECT))
    from pdfval import engine
    from pdfval.report import writer

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    out = RUNS_DIR / run_id
    try:
        cfg = engine.load_config()
        result = engine.compare(prod_path, stage_path, cfg)
        result["meta"]["name"] = name
        writer.write_all(result, out, shots="none", full=False)
        (out / "job.json").write_text(json.dumps({
            "id": run_id, "name": name, "created": datetime.now().isoformat(timespec="seconds"),
            "status": "done", "baseline": prod_path, "candidate": stage_path,
            "options": {"mode": "pdf"}, "batch": BATCH}, indent=1), encoding="utf-8")
        return name, True, run_id
    except Exception as e:
        return name, False, str(e)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4, help="comparisons running at once (default 4)")
    args = ap.parse_args()

    from pdfval.app.server import PAIRS
    done = _already_done()
    pairs = [s for s in PAIRS.suggest()["stage"] if s.get("prod") and s["title"] not in done]
    print(f"{len(pairs)} stage PDF(s) still not tested - running {args.workers} at a time", flush=True)

    ok, failed, n = 0, [], 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_one, s["title"], s["prod"], s["path"]): s["title"] for s in pairs}
        for fut in as_completed(futs):
            n += 1
            name, success, info = fut.result()
            if success:
                ok += 1
                print(f"[{n}/{len(pairs)}] done: {name}  (run {info})", flush=True)
            else:
                failed.append((name, info))
                print(f"[{n}/{len(pairs)}] FAILED: {name}: {info}", flush=True)

    print(f"\n{ok} run(s) completed, {len(failed)} failed", flush=True)
    for name, err in failed:
        print(f"  - {name}: {err}", flush=True)


if __name__ == "__main__":
    main()
