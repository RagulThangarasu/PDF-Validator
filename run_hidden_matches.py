"""One-off driver for stage PDFs whose prod match the title-similarity matcher (PAIRS.suggest) missed
entirely - hand-verified by file content/folder, not by name similarity (an oddly named stage file like
"1-en", or a product code the matcher's tokenizer does not split the same way). Each pair here was
confirmed by inspecting the actual prod folder contents, not guessed from overlapping words alone.

    .venv/bin/python run_hidden_matches.py [--workers 4]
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
STAGE_DIR = PROJECT / "stage-pdf"
PROD = PROJECT / "pdf-prod-pdfs"

# (stage title exactly as PAIRS.suggest() reports it, stage filename, prod path relative to pdf-prod-pdfs)
PAIRS = [
    ("1-en - Monitor accessory ScreenBar Pro user manual",
     "1-en - Monitor accessory ScreenBar Pro user manual.pdf",
     "FM/CR21_ScreenBar-Pro_EN/CR21_ScreenBar-Pro_EN/1-EN.pdf"),
    ("ams - IFP software AMS user manual",
     "ams - IFP software AMS user manual.pdf",
     "INDD/AMS_UM_EN/AMS_UM_EN/AMS_UM_EN.pdf"),
    ("bsh - Monitor arm BSH Series user manual",
     "bsh - Monitor arm BSH Series user manual.pdf",
     "INDD/BSH_EN_V1.05/BSH_EN_V1.05/BSH_UM_V1.05_EN_updates_0313.pdf"),
    ("display-pilot-2 - Monitor software Display Pilot 2 user manual",
     "display-pilot-2 - Monitor software Display Pilot 2 user manual.pdf",
     "INDD/LCD_Display-Pilot-2_UM_V2.07_EN/LCD_Display-Pilot-2_UM_V2.07_EN/LCD_Display-Pilot-2_UM_V2.07_EN.pdf"),
    ("ezwrite - IFP software EZWrite 6 user manual",
     "ezwrite - IFP software EZWrite 6 user manual.pdf",
     "INDD/EZWrite6_V7/V7/EZWrite_UM_V7_EN.pdf"),
    ("g90 - Monitor G90 user manual",
     "g90 - Monitor G90 user manual.pdf",
     "FM/G90_EN_V6/G90_EN_V6/G90-en.pdf"),
    ("iam - IFP software IAM user manual",
     "iam - IFP software IAM user manual.pdf",
     "INDD/IAM_UM_V1.01/UM_for_online/IAM_UM_EN_updates.pdf"),
    ("ma270s - Monitor MA270S safety user manual",
     "ma270s - Monitor MA270S safety user manual.pdf",
     "FM/MA270S_EN_safety/MA270S_EN_safety/MA-en_UM_for_Safety_0819.pdf"),
    ("pcs - Monitor software Paper Color Sync user manual",
     "pcs - Monitor software Paper Color Sync user manual.pdf",
     "INDD/PCS_EN_V1.04/PCS_EN_V1.04/Paper-Color-Sync_UM_V1.04_EN.pdf"),
    ("pdp_rs_a_4j-fd303-001 - BenQ Board Class A RS user manual",
     "pdp_rs_a_4j-fd303-001 - BenQ Board Class A RS user manual.pdf",
     "INDD/PDP_RS_ClassA_V1.00/INDD/PDP_RS_A_4J.FD303.001_V1.00.pdf"),
    ("pme - Monitor software Palette Master Element user manual",
     "pme - Monitor software Palette Master Element user manual.pdf",
     "INDD/PME_UG_EN_V3.7/PME_UG_EN_V3.7/Palette_Master_Element_UG_V3.7_EN.pdf"),
    ("try01-and-try01d - IFP accessory TRY01 & TRY01D user manual",
     "try01-and-try01d - IFP accessory TRY01 & TRY01D user manual.pdf",
     "FM/TRY01&TRY01D(for RP series)_V2/TRY01&TRY01D(for RP series)_V2/BenQ_TRY01_V2_EN.pdf"),
    ("twy31__tey41 - TEY41 User Manual",
     "twy31__tey41 - TEY41 User Manual.pdf",
     "INDD/TEY41_UM_EN_V1.00/TEY41_UM_EN ÀÉ®×§¨_20231115/TEY41_UM_EN.pdf"),
    ("wdc15 - InstaShow WDC15 user manual",
     "wdc15 - InstaShow WDC15 user manual.pdf",
     "INDD/WDC15_EN_Receiver/WDC15_EN_Receiver/WDC15_UM_V1.00_EN.pdf"),
    ("x-sign-broadcast - IFP software X-Sign Broadcast user manual",
     "x-sign-broadcast - IFP software X-Sign Broadcast user manual.pdf",
     "FM/X-Sign_Broadcast_2022/UM_EN/X-Sign Broadcast UM_EN_20221206.pdf"),
    ("xl25x - Monitor XL25X Series user manual",
     "xl25x - Monitor XL25X Series user manual.pdf",
     "FM/XL25X_EN_Full_V4/XL25X_EN_Full_V4/EN_Full/XL25X-en.pdf"),
    ("zowie-sync - Monitor software ZOWIE Sync user manual",
     "zowie-sync - Monitor software ZOWIE Sync user manual.pdf",
     "INDD/ZOWIE-Sync_EN_0508/ZOWIE-Sync_EN_0508/ZOWIE-Sync_UM_EN_draft_0508.pdf"),
]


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
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    done = _already_done()
    todo = [(name, str(PROD / prod_rel), str(STAGE_DIR / stage_file))
            for name, stage_file, prod_rel in PAIRS if name not in done]
    print(f"{len(todo)} hand-verified pair(s) to run ({len(PAIRS) - len(todo)} already done)", flush=True)
    for name, prod_path, stage_path in todo:
        if not Path(prod_path).exists():
            print(f"  MISSING PROD FILE: {name} -> {prod_path}", flush=True)
        if not Path(stage_path).exists():
            print(f"  MISSING STAGE FILE: {name} -> {stage_path}", flush=True)

    ok = fail = 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_one, name, prod_path, stage_path): name for name, prod_path, stage_path in todo}
        for i, fut in enumerate(as_completed(futs), 1):
            name, success, info = fut.result()
            if success:
                ok += 1
                print(f"[{i}/{len(todo)}] done: {name}  (run {info})", flush=True)
            else:
                fail += 1
                print(f"[{i}/{len(todo)}] FAILED: {name}  ({info})", flush=True)
    print(f"\n{ok} run(s) completed, {fail} failed", flush=True)


if __name__ == "__main__":
    main()
