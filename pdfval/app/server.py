"""Local web UI: pick/upload prod + stage PDFs, run the comparison in the
background with live progress, browse issues with prod/stage screenshots,
open the side-by-side viewer and download the PDF report.

  python -m pdfval ui [--port 8700] [--root DIR]

Standard library only (http.server + threads). Binds to 127.0.0.1.
"""
from __future__ import annotations

import json
import os
import mimetypes
import re
import shutil
import threading
import traceback
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .. import aem, engine, html_source
from ..report import writer

STATIC = Path(__file__).with_name("static")
PROJECT = Path(__file__).resolve().parents[2]
mimetypes.add_type("image/webp", ".webp")


class Jobs:
    """Runs live in <runs>/<id>/ with a job.json. Up to `parallel` comparisons run at the same time, each in
    its own process (pdfval.app.worker); the others wait in the queue."""

    def __init__(self, runs_dir: Path, recover: bool = True, parallel: int | None = None):
        self.dir = runs_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "_uploads").mkdir(exist_ok=True)
        self.lock = threading.Lock()
        self.built_batches: set[str] = set()  # batches whose consolidated report is already written
        n = parallel or int((engine.load_config().get("ui") or {}).get("parallel_runs", 0))
        if n <= 0:  # auto: every core but one (the UI and AEM downloads keep running)
            n = max(1, (os.cpu_count() or 2) - 1)
        self.run_sem = threading.BoundedSemaphore(max(1, n))
        # PDF <-> PDF runs are CPU-bound (image correlation etc.): capped near the core count above, or the
        # worker processes themselves oversubscribe the CPU. A PDF <-> web page run spends most of its time
        # waiting on the site, not the CPU, so many more can be in flight together; default a generous pool,
        # and a batch of them (Prod <-> Stage pairs, "Validate many URLs") can ask for its own size, up to it
        nh = int((engine.load_config().get("ui") or {}).get("parallel_html_runs", 0)) or max(n, 2 * (os.cpu_count() or 2))
        self.html_sem_max = max(1, nh)
        self.html_sem = threading.BoundedSemaphore(self.html_sem_max)
        self.batch_sem: dict[str, threading.BoundedSemaphore] = {}  # batch id -> its own "N at a time", if set
        self.procs: dict = {}  # run id -> its worker process (to stop it)
        self.stopping: set = set()  # runs stopped by the user (their worker's exit is not an error)
        # web-page passwords live in memory only (never in job.json), per (site, user),
        # so Rerun works until the server restarts
        self.passwords: dict[tuple[str, str], str] = {}
        # AEM login: never written to disk by this tool; kept in the macOS Keychain (when available) so a
        # restart of the UI does not silently turn every GUID link into a link to the editor's Explorer
        self.aem_password = os.environ.get("PDFVAL_AEM_PASSWORD", "") or _keychain_get(self._saved_user())
        for job in self.list() if recover else ():  # server restarted mid-run
            if job["status"] in ("queued", "running"):
                self.update(job["id"], status="error", message="Interrupted (server restarted)")

    def path(self, jid: str) -> Path:
        if not re.fullmatch(r"[\w-]+", jid):
            raise KeyError(jid)
        return self.dir / jid

    def get(self, jid: str) -> dict:
        return json.loads((self.path(jid) / "job.json").read_text(encoding="utf-8"))

    def update(self, jid: str, **kw) -> dict:
        with self.lock:
            job = self.get(jid)
            job.update(kw)
            _write_atomic(self.path(jid) / "job.json", json.dumps(job, indent=1))  # read by the UI while a worker writes
            return job

    def list(self) -> list[dict]:
        jobs = []
        for p in self.dir.glob("*/job.json"):
            try:
                jobs.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
        return sorted(jobs, key=lambda j: j["created"], reverse=True)

    def create(self, baseline: str, candidate: str, name: str, options: dict, batch: str = "") -> dict:
        """candidate is a PDF path, or a URL when options['mode'] == 'html'."""
        if not Path(baseline).is_file():
            raise ValueError(f"File not found: {baseline}")
        if options.get("mode") == "html":
            if not re.match(r"^https?://\S+$", candidate or ""):
                raise ValueError("Enter a full web address starting with http:// or https://")
            from ..html_source import split_login
            candidate, url_user, url_password = split_login(candidate)  # never store a login in the URL
            options = {**options, "html_user": options.get("html_user") or url_user}
            password = options.pop("html_password", "") or url_password
            # the AEM login already known to the server (AEM login card / keychain) is used for pages of that AEM
            # when nothing is typed here: no need to enter it for every run
            acfg = self.aem_config()
            if urlparse(candidate).netloc == urlparse(acfg.get("author") or "").netloc and self.aem_password:
                options["html_user"] = options["html_user"] or acfg.get("user") or ""
                if not password and options["html_user"] == (acfg.get("user") or options["html_user"]):
                    password = self.aem_password
            # an authoring URL (…/editor.html/content/… , …/cf#/content/…) holds the guide in an iframe:
            # the crawl would find no navigation and no links there and stop after this one page. Read the
            # plain content URL instead - the page itself, which is also what ?wcmmode=disabled applies to.
            candidate = html_source.content_url(candidate)
            if aem.is_site_root(candidate):
                # a folder of AEM Sites, not a guide page (…/sites.html/content/guide): the guide of the selected
                # prod PDF's product is searched under it, in English, and that page is validated
                found = self.site_for(baseline, candidate, options["html_user"], password)
                if not found.get("url"):
                    raise ValueError(f"No English guide found for “{found.get('product') or Path(baseline).stem}” under "
                                     f"{found.get('root')} ({found.get('guides', 0)} guides searched). Enter the guide's "
                                     f"page address instead.")
                options = {**options, "site_root": candidate, "site_map": found.get("map", ""), "site_pages": found.get("pages", 0)}
                candidate = found["url"]
            # a page of the AEM author is read in its published view (?wcmmode=disabled): without the editing frame,
            # and the server answers it in about half the time
            cu = urlparse(candidate)
            if cu.netloc == urlparse(acfg.get("author") or "").netloc and cu.path.startswith("/content/") \
                    and "wcmmode" not in cu.query:
                candidate += ("&" if cu.query else "?") + "wcmmode=disabled"
            # "Add ?wcmmode=disabled" checkbox: the host above is only guessed from the configured AEM author -
            # this covers every other URL (another AEM instance, a host not recognised as "author", ...)
            if options.get("wcmmode_disabled") and "wcmmode" not in urlparse(candidate).query:
                candidate += ("&" if urlparse(candidate).query else "?") + "wcmmode=disabled"
            if options["html_user"] and password:
                self.passwords[(urlparse(candidate).netloc, options["html_user"])] = password
        elif options.get("aem_map"):  # stage PDF generated in AEM Guides at the start of the run
            candidate = f"AEM: {options['aem_map']}"
        elif not Path(candidate).is_file():
            raise ValueError(f"File not found: {candidate}")
        jid = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self.path(jid).mkdir()
        job = {"id": jid, "name": name or f"{Path(baseline).stem} vs {Path(candidate).stem}",
               "created": datetime.now().isoformat(timespec="seconds"), "baseline": baseline, "candidate": candidate,
               "options": options, "mode": options.get("mode", "pdf"), "status": "queued", "progress": 0.0,
               "message": "Queued", "summary": None, **({"batch": batch} if batch else {})}
        (self.path(jid) / "job.json").write_text(json.dumps(job, indent=1), encoding="utf-8")
        threading.Thread(target=self._run, args=(jid,), daemon=True).start()
        return job

    def site_for(self, baseline: str, root_url: str, user: str = "", password: str = "") -> dict:
        """The English guide in AEM Sites of the prod PDF's product, searched under root_url (read-only)."""
        cfg = self.aem_config()
        if user and password:  # the login typed for the page, when the AEM login card is empty
            cfg = {**cfg, "user": cfg.get("user") or user, "password": cfg.get("password") or password}
        if not cfg.get("author"):
            cfg["author"] = "{0.scheme}://{0.netloc}".format(urlparse(root_url))
        try:
            return aem.site_for_pdf(baseline, root_url, cfg)
        except RuntimeError as e:
            raise ValueError(str(e))

    def stage_from_aem(self, baseline: str, map_hint: str = "") -> dict:
        """Start (in the background) finding the prod PDF's map in AEM, generating its stage PDF with the
        map's preset and downloading it into the uploads. Poll with stage_task()."""
        tid = uuid.uuid4().hex[:8]
        self.tasks = getattr(self, "tasks", {})
        self.tasks[tid] = {"id": tid, "state": "running", "message": "Looking for the map in AEM"}

        def work():
            t = self.tasks[tid]
            try:
                acfg = {**aem.merge_settings(engine.load_config().get("aem", {}), self.aem_settings()),
                        "password": self.aem_password}
                mp = aem.resolve_map(map_hint, acfg) if map_hint else aem.find_map_for(Path(baseline).name, acfg)
                preset = aem.preset_for(mp, acfg)
                t.update(map=mp, preset=preset, message=f"Generating “{preset}” for {mp.rsplit('/', 1)[-1]}")
                name = f"{mp.rsplit('/', 1)[-1].rsplit('.', 1)[0]}_{preset.replace(' ', '-')}_AEM.pdf"
                dest = self.dir / "_uploads" / f"{uuid.uuid4().hex[:8]}_{name}"
                aem.generate_pdf(mp, preset, str(dest), acfg, progress=lambda m: t.update(message=m))
                t.update(state="done", path=str(dest), name=name, message=f"Stage PDF generated in AEM ({preset})")
            except Exception as e:
                t.update(state="error", message=f"{e}")
        threading.Thread(target=work, daemon=True).start()
        return self.tasks[tid]

    def stage_task(self, tid: str) -> dict:
        return getattr(self, "tasks", {}).get(tid) or {"state": "error", "message": "unknown task"}

    def _learn_product(self, result: dict) -> None:
        """Remember the product folder AEM reported for a map (e.g. w2720i -> .../Consumer/Projector/w2720i),
        so GUID links open the product's map even when a later run has no AEM login."""
        a = result.get("aem") or {}
        key, folder = a.get("product"), a.get("folder")
        saved = self.aem_settings()
        if key and folder and (saved.get("products") or {}).get(key) != folder:
            self.save_aem_settings({**saved, "products": {**(saved.get("products") or {}), key: folder}})

    def _saved_user(self) -> str:
        return str(self.aem_settings().get("user") or "")

    def aem_settings(self) -> dict:
        """AEM link settings saved from the UI (author URL, link template, DAM folder per ditamap)."""
        try:
            return json.loads((self.dir / "aem-settings.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    def aem_config(self) -> dict:
        """[aem] config + saved settings + the in-memory password."""
        return {**aem.merge_settings(engine.load_config().get("aem", {}), self.aem_settings()),
                "password": self.aem_password}

    def save_aem_settings(self, req: dict) -> dict:
        if req.get("password"):
            self.aem_password = str(req["password"])
        keep = {k: str(req[k]).strip() for k in ("author", "link", "dam_root", "user", "search_root") if k in req}
        keep["products"] = {str(k).strip(): str(v).strip() for k, v in (req.get("products") or {}).items()
                            if str(k).strip() and str(v).strip()}
        _write_atomic(self.dir / "aem-settings.json", json.dumps(keep, indent=1))  # several workers may learn products
        return keep

    def aem_login(self, req: dict) -> dict:
        """Check an AEM user/password against AEM; keep them (password in memory only) when accepted."""
        cfg = {**self.aem_config(), "user": str(req.get("user", "")).strip(),
               "password": str(req.get("password") or "") or self.aem_password}
        author = str(req.get("author") or "").strip().rstrip("/")
        if author:  # typed on the New comparison page: saved like the one in the AEM topics tab
            cfg["author"] = author
            self.save_aem_settings({**self.aem_settings(), "author": author})
        ok, msg = aem.check_login(cfg)
        if ok:
            self.aem_password = cfg["password"]
            _keychain_set(cfg["user"], cfg["password"])
            self.save_aem_settings({**self.aem_settings(), "user": cfg["user"]})
        return {"ok": ok, "message": msg, "user": cfg["user"], "author": cfg.get("author", "")}

    def relink(self, jid: str) -> dict:
        """Apply the current AEM settings to a finished run: results.json, the CSV and the genuine-issues PDF."""
        from ..report import pdf_report
        run_dir = self.path(jid)
        result = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
        acfg = self.aem_config()
        if not result.get("aem") and Path(result["meta"]["candidate"].get("path", "")).is_file():
            aem.annotate(result, {"aem": acfg})  # a run made before GUIDs were traced
        if aem.relink(result, acfg):
            self._learn_product(result)
            (run_dir / "results.json").write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
            writer.write_genuine_csv(result, run_dir / "genuine-issues.csv")
            writer.write_viewer(result, run_dir)
            writer.write_pdf_report(result, run_dir)
            writer.write_image_report(result, run_dir)
            if (run_dir / "report.pdf").exists():
                from ..report import shots as shotmod
                sev = shotmod.SEVERITIES.get(result["meta"].get("screenshots", "all")) or None
                pdf_report.build(result, run_dir, severities=sev)
        return result.get("aem") or {}

    def source(self, jid: str, side: str) -> Path:
        """Source export (raw data + rebuilt DITA; stage: + the real AEM topic files when logged in)
        of the run's prod / stage PDF, or both in one zip. Built once, kept in the run folder."""
        import zipfile
        from .. import source_export
        run_dir = self.path(jid)
        job = self.get(jid)
        if side == "both":
            out = run_dir / "source-prod-and-stage.zip"
            if not out.exists():
                parts = [("prod", self.source(jid, "baseline"))]
                if job.get("mode", "pdf") != "html":
                    parts.append(("stage", self.source(jid, "candidate")))
                with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                    for prefix, path in parts:
                        with zipfile.ZipFile(path) as src:
                            for n in src.namelist():
                                z.writestr(f"{prefix}/{n}", src.read(n))
            return out
        if side == "candidate" and job.get("mode", "pdf") == "html":
            raise ValueError("The stage of this run is a web page: its source is the page itself")
        tag = "prod" if side == "baseline" else "stage"
        out = run_dir / f"source-{tag}.zip"
        if not out.exists():
            pdf = run_dir / ("baseline.pdf" if side == "baseline" else "candidate.pdf")
            pdf = pdf if pdf.exists() else Path(job["baseline" if side == "baseline" else "candidate"])
            cfg = engine.load_config()
            _apply_options(cfg, job.get("options", {}))
            acfg = self.aem_config() if side == "candidate" and self.aem_config().get("author") else None
            source_export.export(str(pdf), out, cfg, label=tag, aem_cfg=acfg)
        return out

    def delete(self, jid: str) -> None:
        self.stop(jid)
        shutil.rmtree(self.path(jid), ignore_errors=True)

    def stop(self, jid: str) -> bool:
        """Stop a queued or running run: a queued one never starts, a running worker is ended with every
        process it started. The run stays in the list as "stopped"."""
        import signal
        try:
            job = self.get(jid)
        except (KeyError, FileNotFoundError):
            return False
        if job["status"] not in ("queued", "running"):
            return False
        self.stopping.add(jid)
        self.update(jid, status="stopped", message="Stopped by user")
        proc = self.procs.get(jid)
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            self.update(jid, status="stopped", message="Stopped by user")  # the worker may have written since
        return True

    def stop_all(self) -> int:
        return sum(self.stop(j["id"]) for j in self.list() if j["status"] in ("queued", "running"))

    def clear(self) -> int:
        """Stop everything, then remove every run - finished ones (and their reports) included."""
        self.stop_all()
        gone = [j["id"] for j in self.list()]
        for jid in gone:
            shutil.rmtree(self.path(jid), ignore_errors=True)
        return len(gone)

    def _run(self, jid: str) -> None:
        """Wait for a free slot, then run the comparison in its own process (CPU-bound: threads would share one
        core). The passwords go to the worker in its environment, never on disk. A PDF <-> PDF run waits on
        the shared CPU-sized pool; a PDF <-> web page run waits on the larger, I/O-bound pool instead - its
        own batch's pool, when "Validate many URLs" asked for a particular "N at a time"."""
        import subprocess
        import sys
        try:
            job = self.get(jid)
        except (KeyError, FileNotFoundError):
            return  # deleted while queued
        is_html = job.get("options", {}).get("mode") == "html"
        sem = (self.batch_sem.get(job.get("batch", "")) if is_html else None) or (self.html_sem if is_html else self.run_sem)
        try:
            self._run_one(jid, job, sem)
        finally:
            # whichever way this run ended (done, error, stopped, deleted): it may have been the batch's last
            if job.get("batch"):
                self._finish_batch(job["batch"])

    def _run_one(self, jid: str, job: dict, sem) -> None:
        import subprocess
        import sys
        with sem:
            try:
                job = self.get(jid)
            except (KeyError, FileNotFoundError):
                return  # deleted while queued
            if job["status"] == "stopped":
                return  # stopped while queued
            env = {**os.environ, "PDFVAL_AEM_PASSWORD": self.aem_password or ""}
            # one worker per CPU core already gives process-level parallelism; without this, numpy's own
            # BLAS backend (Accelerate / OpenBLAS) ALSO spawns several threads per worker for the image
            # correlation math in assets.py, so running several workers at once oversubscribes the CPU
            # many times over and can crash a worker outright (seen as "Worker stopped: <no Python frame>",
            # a native fatal error with no Python traceback) under memory/CPU pressure, not a code bug
            for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "MKL_NUM_THREADS",
                       "NUMEXPR_NUM_THREADS"):
                env.setdefault(var, "1")
            # belt-and-suspenders beside the explicit encoding="utf-8" on every report write_text/open():
            # forces Python's own default text encoding to UTF-8 in the worker regardless of the OS locale,
            # so a legacy-codepage Windows machine (cp1252, cp950, ...) can't hit UnicodeEncodeError on a
            # report that contains non-ASCII characters (arrows, CJK, accents) even from code that forgets
            # to pass encoding= explicitly
            env["PYTHONUTF8"] = "1"
            o = job.get("options", {})
            if o.get("mode") == "html":
                env["PDFVAL_HTML_PASSWORD"] = self.passwords.get((urlparse(job["candidate"]).netloc, o.get("html_user", "")), "")
            self.update(jid, status="running", message="Starting")
            # its own process group: Stop ends the worker and everything it started (browsers, OCR). stdin is
            # explicitly closed, not inherited: a server that has outlived the terminal/session that started it
            # (see _launch_hint in html_source.py) can have its own stdin already invalid, and a new Python
            # interpreter fails at startup trying to wrap that fd as sys.stdin ("Fatal Python error:
            # init_sys_streams ... Bad file descriptor", reported here as "Worker stopped: <no Python frame>")
            # - every worker run hit this the same way regardless of what changed, since it happens before any
            # of the worker's own code (or any of pdfval's) ever runs
            proc = subprocess.Popen([sys.executable, "-m", "pdfval.app.worker", str(self.dir), jid], env=env,
                                    cwd=str(PROJECT), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, start_new_session=True)
            self.procs[jid] = proc
            out, err = proc.communicate()
            self.procs.pop(jid, None)
            r = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
            try:
                job = self.get(jid)
            except (KeyError, FileNotFoundError):
                return
            if job["status"] == "stopped" or jid in self.stopping:
                return
            if job["status"] in ("queued", "running"):  # the worker died without reporting
                # the crash is usually a native fatal error with little in the traceback itself - keep the
                # full combined output on disk so it can be inspected after the fact, not just the 1-line
                # summary below (the previous behaviour discarded everything but that last line)
                try:
                    (self.path(jid) / "worker-crash.log").write_text(
                        f"exit code {r.returncode}\n\n--- stderr ---\n{r.stderr or ''}\n\n--- stdout ---\n{r.stdout or ''}",
                        encoding="utf-8")
                except OSError:
                    pass
                combined = (r.stderr or "") + (r.stdout or "")
                if "init_sys_streams" in combined or "Bad file descriptor" in combined:
                    msg = ("Worker could not start: this UI server has lost its own session (it outlived the "
                          "terminal that started it, or runs in a sandbox) and a new worker process could not "
                          "set up its standard streams. Restart the UI server from a Terminal window (./start.sh) "
                          "and run again.")
                else:
                    lines = combined.strip().splitlines()
                    tail = lines[-1:] or [f"exit code {r.returncode}"]
                    msg = f"Worker stopped: {tail[0][:300]}"
                self.update(jid, status="error", message=msg,
                            finished=datetime.now().isoformat(timespec="seconds"))
            elif job["status"] == "error":
                # the worker caught the failure itself and reported a one-line message, then exited 0: its
                # traceback (traceback.print_exc() in execute()) was going nowhere, so the call site of an
                # error such as "IncompleteRead: IncompleteRead(73720 bytes read)" was lost. Keep it.
                try:
                    (self.path(jid) / "worker-error.log").write_text(
                        f"{job.get('message', '')}\n\n--- stderr ---\n{r.stderr or ''}\n\n--- stdout ---\n{r.stdout or ''}",
                        encoding="utf-8")
                except OSError:
                    pass

    def _finish_batch(self, bid: str) -> None:
        """The batch's consolidated report, written once every product of the batch has executed.

        Called after each run ends; it does nothing until the last one is in, so the file on disk always
        covers the whole batch and never a partial one. Building it on demand (the download links) stays:
        that is how a batch still running is looked at. Several runs can finish at the same moment, so the
        build is done under the jobs lock and only by the run that sees the batch complete."""
        from ..report import batch_report
        if not bid:  # a run started on its own is not a batch
            return
        with self.lock:
            if bid in self.built_batches:
                return
            runs = [j for j in self.list() if j.get("batch") == bid]
            if not runs or any(j["status"] not in ("done", "error", "stopped") for j in runs):
                return  # still queued / running: not the last run
            self.built_batches.add(bid)
        try:
            batch_report.build(bid, runs, self.dir, self.dir / "_batches")
        except Exception:  # a broken consolidated report must never mark the batch's runs as failed
            traceback.print_exc()
            with self.lock:
                self.built_batches.discard(bid)
            return
        if any((j.get("options") or {}).get("report_style") == "sitediff" for j in runs):
            # the /pdfdiff page's own batch report, over every pair - built once beside the generic one
            try:
                from ..report import pdfdiff_report
                pdfdiff_report.build_batch(runs, self.dir, self.dir / "_batches", stem=f"{bid}-pdf-a-vs-b")
            except Exception:
                traceback.print_exc()  # the generic consolidated report above still stands

    def execute(self, jid: str) -> None:
        """The comparison itself (in the worker process)."""
        if True:
            job = self.update(jid, status="running", message="Starting")
            try:
                if job["options"].get("aem_map"):  # generate the stage PDF in AEM first (Native PDF, map's preset)
                    acfg = {**aem.merge_settings(engine.load_config().get("aem", {}), self.aem_settings()),
                            "password": self.aem_password}
                    map_path = aem.resolve_map(job["options"]["aem_map"], acfg)
                    preset = aem.preset_for(map_path, acfg)
                    dest = str(self.path(jid) / "stage_from_aem.pdf")
                    self.update(jid, message=f"Generating the stage PDF in AEM ({preset})", aem_map_path=map_path,
                                aem_preset=preset)
                    aem.generate_pdf(map_path, preset, dest, acfg, progress=lambda m: self.update(jid, message=m))
                    job = self.update(jid, candidate=dest)
                if job["options"].get("mode") != "html" and _sha256(job["baseline"]) == _sha256(job["candidate"]):
                    job = self.update(jid, warning="Prod and stage are the same file (identical SHA-256): there is nothing "
                                                   "to compare, so the result is 100 % by definition. Pick the other version "
                                                   "of the document as the candidate.")
                cfg = engine.load_config()
                _apply_options(cfg, job["options"])
                cfg["aem"] = {**aem.merge_settings(cfg.get("aem", {}), self.aem_settings()), "password": self.aem_password}
                o = job["options"]
                step = lambda f, m: self.update(jid, progress=round(0.45 * f, 3), message=m)
                if o.get("mode") == "html":
                    result = engine.compare_url(job["baseline"], job["candidate"], str(self.path(jid)), cfg, progress=step,
                                                html={"root": o.get("html_root", ""), "exclude": o.get("html_exclude", ""),
                                                      "user": o.get("html_user", ""),
                                                      "crawl": o.get("html_crawl", True),
                                                      "max_pages": o.get("html_max_pages") or 0,
                                                      "password": self.passwords.get(
                                                          (urlparse(job["candidate"]).netloc, o.get("html_user", "")), ""),
                                                      "width": o.get("html_width") or 1440, "wait_ms": o.get("html_wait") or 500})
                else:
                    result = engine.compare(job["baseline"], job["candidate"], cfg, progress=step)
                # a batch run builds only what the batch delivers (genuine-issues + image report, with their
                # screenshots); the full report and the CSS report are built when first opened
                # (a web page run the same: its report holds a short list of issue kinds - screenshots are made for
                # those issues only, not for every finding of the full report nobody may open)
                batch = bool(job.get("batch")) or job.get("mode") == "html"
                result["meta"]["name"] = job["name"]  # the product / publication: named in every report
                writer.write_all(result, str(self.path(jid)), "reports" if batch else job["options"].get("screenshots", "all"),
                                 progress=lambda f, m: self.update(jid, progress=round(0.45 + 0.55 * f, 3), message=m),
                                 full=not batch)
                if o.get("report_style") == "sitediff":
                    # the /pdfdiff page's own request: the same report as the Site A ⇄ Site B comparison
                    # (formatting-only types, one screenshot per real difference) in place of the full,
                    # every-category report - overwrites the run's "PDF report" / "CSV / Excel" downloads
                    from ..report import pdfdiff_report
                    run_dir = self.path(jid)
                    built = pdfdiff_report.build(result, run_dir)
                    shutil.copy(built["pdf"], run_dir / "genuine-issues.pdf")
                    shutil.copy(built["csv"], run_dir / "genuine-issues.csv")
                self._learn_product(result)
                tm = result["meta"].get("timing") or {}
                took = (f" - web capture {tm.get('total_s', 0):.0f} s for {tm.get('web_pages', 0)} page(s) (open "
                        f"{tm.get('open_s', 0):.0f}, load {tm.get('load_s', 0):.0f}, read {tm.get('read_s', 0):.0f}, site "
                        f"checks {tm.get('site_s', 0):.0f}), comparison {tm.get('compare_s', 0):.0f} s") if tm else ""
                warn = result["meta"].get("crawl_warning")
                self.update(jid, status="done", progress=1.0,
                            message=("Done" + took + (f" - WARNING: {warn}" if warn else "")), summary=result["summary"],
                            finished=datetime.now().isoformat(timespec="seconds"))
            except Exception as e:  # surface the failure in the UI
                traceback.print_exc()
                # ... with the time it failed: without it a failed run has no finished timestamp, so the
                # consolidated report cannot show its run time and there is no way to tell afterwards
                # whether a batch's failures came in one burst (a machine-wide problem) or were spread out
                self.update(jid, status="error", message=f"{type(e).__name__}: {e}",
                            finished=datetime.now().isoformat(timespec="seconds"))


def _batches(jobs: Jobs) -> list[dict]:
    """Runs started together from the pairs list: progress and how many reports are ready."""
    out: dict[str, dict] = {}
    for j in jobs.list():
        if not j.get("batch"):
            continue
        b = out.setdefault(j["batch"], {"id": j["batch"], "created": j["created"], "runs": 0, "done": 0, "error": 0,
                                         "running": 0, "queued": 0, "pdfdiff": False})
        b["runs"] += 1
        b[j["status"] if j["status"] in ("done", "error", "running", "queued") else "error"] += 1
        b["created"] = min(b["created"], j["created"])
        if (j.get("options") or {}).get("report_style") == "sitediff":
            b["pdfdiff"] = True  # the /pdfdiff page's own batch: its report is the PDF A ⇄ B one, not the generic table
    for b in out.values():  # every product executed: the consolidated report on disk covers the whole batch
        b["complete"] = b["runs"] > 0 and b["queued"] == 0 and b["running"] == 0
    return sorted(out.values(), key=lambda b: b["created"], reverse=True)


def _batch_zip(jobs: Jobs, bid: str) -> Path:
    """One zip with the batch's consolidated report over all publications ("Consolidated report - all
    publications.pdf" / ".csv": one row per product with its content match %, including the ones that
    passed cleanly), then the PDF report (genuine issues), its Word version and the image report of every
    finished product of the batch, named after the product: "<product> - PDF report.pdf",
    "<product> - PDF report.docx", "<product> - Image report.pdf". A product with no
    genuine issues has no PDF report, one with no image issues has no image report - never an empty "0 issues" file."""
    import tempfile
    import zipfile
    runs = [j for j in jobs.list() if j.get("batch") == bid]
    if not runs:
        raise KeyError(bid)
    fd, tmp = tempfile.mkstemp(suffix=".zip", dir=jobs.dir)
    os.close(fd)
    used: set[str] = set()
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        # the whole batch on one page first: every publication with its content match %, the runs that
        # passed cleanly included - they have no report of their own further down
        try:
            cpdf, ccsv = _batch_consolidated(jobs, bid)
            for f, name in ((cpdf, "Consolidated report - all publications.pdf"),
                            (ccsv, "Consolidated report - all publications.csv")):
                if Path(f).exists():
                    z.write(f, name)
        except Exception:
            traceback.print_exc()  # a zip without the overview is still worth having
        for j in sorted(runs, key=lambda j: j["name"].lower()):
            if j["status"] != "done":
                continue
            run_dir = jobs.path(j["id"])
            src = run_dir / "genuine-issues.pdf"
            img = run_dir / "image-issues.pdf"
            # the image report only for a publication whose images FAIL (a PASS has none); built here for a run
            # made before the image report / its verdict existed
            if (run_dir / "results.json").exists() and (not img.exists() or "images" not in (j.get("summary") or {})):
                try:
                    writer.write_image_report(json.loads((run_dir / "results.json").read_text(encoding="utf-8")), run_dir)
                except Exception:
                    traceback.print_exc()
            # "<publication> new.pdf" - its own fixed set of checks (report/new_report.py); built here
            # for a run finished before it existed, so an old batch's zip carries it too
            new_pdf = run_dir / "new.pdf"
            if not new_pdf.exists():   # a run from before the fixed name: its publication-named copy
                new_pdf = next(iter(sorted(run_dir.glob("* new.pdf"))), None)
            if new_pdf is None and (run_dir / "results.json").exists():
                try:
                    res = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
                    writer.assign_bug_ids(res)
                    new_pdf = writer.write_new_report(res, run_dir)
                except Exception:
                    traceback.print_exc()
            if not src.exists() and not img.exists() and new_pdf is None:
                continue  # nothing to report for this product: a clean pass on content, images and the new report
            name = re.sub(r"[^\w .()&+-]+", "_", j["name"]).strip() or j["id"]
            while name in used:
                name += "_"
            used.add(name)
            if src.exists():
                z.write(src, f"{name} - PDF report.pdf")
                # the Word report of the same issues, for every publication that has a PDF report: built here
                # when the run has none, or one made by an older version of the Word report
                word = run_dir / "genuine-issues.docx"
                try:
                    from ..report import docx_report
                    code = max(Path(docx_report.__file__).stat().st_mtime, Path(writer.__file__).stat().st_mtime)
                    if (run_dir / "results.json").exists() and (not word.exists() or word.stat().st_mtime < code):
                        res = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
                        writer.assign_bug_ids(res)
                        writer.write_docx_report(res, run_dir)
                        writer.write_content_report(res, run_dir)
                except Exception:
                    traceback.print_exc()
                if word.exists():
                    z.write(word, f"{name} - PDF report.docx")
                content = run_dir / "content.docx"
                if content.exists():
                    z.write(content, f"{name} - Content report.docx")
            if img.exists():
                z.write(img, f"{name} - Image report.pdf")
            if new_pdf is not None and Path(new_pdf).exists():
                z.write(new_pdf, f"{name} new.pdf")
    return Path(tmp)


def _batch_consolidated(jobs: Jobs, bid: str) -> tuple[Path, Path]:
    """The batch's consolidated report (every product with its content match %), rebuilt on each request
    so it shows the runs finished so far."""
    from ..report import batch_report
    runs = [j for j in jobs.list() if j.get("batch") == bid]
    if not runs:
        raise KeyError(bid)
    return batch_report.build(bid, runs, jobs.dir, jobs.dir / "_batches")


def _batch_pdfdiff(jobs: Jobs, bid: str) -> tuple[Path, Path]:
    """The /pdfdiff page's own batch report (formatting-only types, one screenshot per finding, same
    look as a single PDF A ⇄ B run) - only for a batch made of such runs; rebuilt on each request."""
    from ..report import pdfdiff_report
    runs = [j for j in jobs.list() if j.get("batch") == bid]
    if not runs:
        raise KeyError(bid)
    if not any((j.get("options") or {}).get("report_style") == "sitediff" for j in runs):
        raise ValueError("not a PDF A ⇄ B batch")
    built = pdfdiff_report.build_batch(runs, jobs.dir, jobs.dir / "_batches", stem=f"{bid}-pdf-a-vs-b")
    return Path(built["pdf"]), Path(built["csv"])


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _sha256(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_KEYCHAIN_SERVICE = "pdfval-aem"


def _keychain_get(user: str) -> str:
    """The AEM password saved in the macOS Keychain for this user ("" when none / not macOS)."""
    import shutil
    import subprocess
    if not user or not shutil.which("security"):
        return ""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", _KEYCHAIN_SERVICE, "-a", user, "-w"],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        return r.stdout.rstrip("\n") if r.returncode == 0 else ""
    except Exception:
        return ""


def _keychain_set(user: str, password: str) -> None:
    """Save (or update) the AEM password in the macOS Keychain; silently nothing elsewhere."""
    import shutil
    import subprocess
    if not user or not password or not shutil.which("security"):
        return
    try:
        subprocess.run(["security", "add-generic-password", "-U", "-s", _KEYCHAIN_SERVICE, "-a", user, "-w", password],
                       capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except Exception:
        pass


def _apply_options(cfg: dict, o: dict) -> None:
    """Map the UI's option form onto the engine config."""
    num = lambda k: o.get(k) not in (None, "")
    if num("color_tolerance"):
        cfg["style"]["color_tolerance"] = float(o["color_tolerance"])
    if num("size_tolerance"):
        cfg["style"]["size_tolerance"] = float(o["size_tolerance"])
    if num("indent_tolerance"):
        cfg["layout"]["indent_tolerance"] = float(o["indent_tolerance"])
    for k in ("pass_pct", "warn_pct"):
        if num(k):
            cfg["content"][k] = float(o[k])
    if num("critical_missing_words"):
        cfg["content"]["critical_missing_words"] = int(o["critical_missing_words"])
    for k in ("check_spacing", "normalize_typography", "ignore_quote_style"):
        if k in o:
            cfg["content"][k] = bool(o[k])
    if "css_vs_prod" in o:  # off (default): typography / CSS / layout on stage only, against the design spec
        cfg["style"]["compare_with_prod"] = cfg["layout"]["compare_with_prod"] = bool(o["css_vs_prod"])
    if o.get("only_formatting_issues"):  # numbering, image alignment, icon wraps to next line - nothing else
        cfg["report"]["only_types"] = ["numbering style", "numbering format", "numbering sequence",
                                        "image alignment", "icon wraps to next line"]
    if "case_sensitive" in o:
        cfg["content"]["case_sensitive"] = bool(o["case_sensitive"])
    if "check_body_links" in o:  # the body hyperlink check, and with it the body-link report
        cfg.setdefault("site", {})["check_body_links"] = bool(o["check_body_links"])
    # the cover (front matter) is never validated from the UI: [sections] front_matter in the config
    if o.get("skip"):
        cfg["sections"]["skip"] = [s.strip() for s in o["skip"].splitlines() if s.strip()]
    if o.get("ignore"):
        cfg["extract"]["ignore_patterns"] += [s.strip() for s in o["ignore"].splitlines() if s.strip()]
    for prop in ("color", "font-family", "font-size", "font-weight"):
        if o.get(f"sev_{prop}"):
            cfg["style"]["severity"][prop] = o[f"sev_{prop}"]


class ImageUrlAudit:
    """The Image URLs page: image_url_audit.py run as a child process (one at a time). Its progress lines
    and its CSV are read back for the page; the Excel is offered for download. Output: runs/_imageurls/<time>/."""
    SCRIPT = Path(__file__).resolve().parents[2] / "image_url_audit.py"

    def __init__(self, jobs: "Jobs"):
        self.jobs = jobs
        self.lock = threading.Lock()
        self.proc = None
        self.state = {"running": False, "log": [], "dir": "", "error": "", "started": "", "finished": "", "urls": []}

    def start(self, req: dict) -> dict:
        import subprocess, sys
        urls = [u.strip() for u in str(req.get("urls") or "").splitlines() if u.strip() and not u.strip().startswith("#")]
        if not urls:
            raise ValueError("Paste at least one guide URL")
        with self.lock:
            if self.proc and self.proc.poll() is None:
                raise ValueError("An image URL check is already running")
            out = self.jobs.dir / "_imageurls" / datetime.now().strftime("%Y%m%d-%H%M%S")
            out.mkdir(parents=True, exist_ok=True)
            # each guide is cross-validated against its source (prod) PDF: the one typed in the box, a
            # "URL | /path.pdf" line, or - by default - the prod PDF found from the guide's own URL
            fixed, lines, sources = str(req.get("source_pdf") or "").strip(), [], {}
            for u in urls:
                u, _, own = (x.strip() for x in u.partition("|"))
                pdf = own or fixed
                if not pdf and req.get("auto_source", True):
                    try:
                        pdf = PAIRS.prod_for_url(u).get("prod") or ""
                    except Exception:
                        pdf = ""
                lines.append(f"{u} | {pdf}" if pdf else u)
                sources[u] = pdf
            (out / "urls.txt").write_text("\n".join(lines), encoding="utf-8")
            cfg = self.jobs.aem_config()
            user = str(req.get("user") or cfg.get("user") or "")
            pw = str(req.get("password") or cfg.get("password") or "")
            cmd = [sys.executable, str(self.SCRIPT), "--urls-file", str(out / "urls.txt"), "--out", str(out / "image-urls.xlsx")]
            if not req.get("follow_nav", True):
                cmd.append("--no-nav")
            if req.get("content_only"):
                cmd.append("--content-only")
            if req.get("keep_wcmmode"):
                cmd.append("--keep-wcmmode")
            if req.get("no_check"):
                cmd.append("--no-check")
            if int(req.get("max_pages") or 0) > 0:
                cmd += ["--max-pages", str(int(req["max_pages"]))]
            for k, flag in (("dynamic_pattern", "--dynamic-pattern"), ("static_pattern", "--static-pattern")):
                for pat in str(req.get(k) or "").splitlines():
                    if pat.strip():
                        cmd += [flag, pat.strip()]
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            if user and pw:
                cmd += ["--user", user, "--password-env", "IMGAUDIT_PW"]
                env["IMGAUDIT_PW"] = pw
            for k, flag in (("oversize_factor", "--oversize-factor"), ("display_factor", "--display-factor")):
                if float(req.get(k) or 0) > 0:
                    cmd += [flag, str(float(req[k]))]
            self.state = {"running": True, "log": [], "dir": str(out), "error": "", "urls": urls, "sources": sources,
                          "started": datetime.now().isoformat(timespec="seconds"), "finished": ""}
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
                                         cwd=str(self.SCRIPT.parent))
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        return self.status(rows=False)

    def _pump(self, proc) -> None:
        for line in proc.stdout:
            with self.lock:
                self.state["log"].append(line.rstrip())
                del self.state["log"][:-400]
        code = proc.wait()
        with self.lock:
            self.state["running"] = False
            self.state["finished"] = datetime.now().isoformat(timespec="seconds")
            if code not in (0, None) and not self.state["error"]:
                self.state["error"] = f"The check stopped (exit {code}). The rows found so far are kept."

    def stop(self) -> dict:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.send_signal(2)   # Ctrl-C: the script writes the Excel with what it has
        return self.status(rows=False)

    def status(self, rows: bool = True) -> dict:
        with self.lock:
            st = dict(self.state)
            st["log"] = st["log"][-60:]
        d = Path(st["dir"]) if st["dir"] else None
        st["files"] = {k: f"image-urls.{k}" for k in ("xlsx", "csv") if d and (d / f"image-urls.{k}").exists()}
        if rows and d and (d / "image-urls.csv").exists():
            import csv
            try:
                with (d / "image-urls.csv").open(newline="", encoding="utf-8-sig") as fh:
                    st["rows"] = list(csv.DictReader(fh))[:30000]
            except (OSError, csv.Error):
                st["rows"] = []
        return st

    def file(self, name: str) -> Path | None:
        d = self.state.get("dir")
        f = Path(d) / name if d else None
        return f if f and name in ("image-urls.xlsx", "image-urls.csv") and f.is_file() else None


def make_handler(jobs: Jobs, root: Path):
    meta = MetadataCheck(jobs)
    links = LinkChecker(jobs)
    sitediff_job = SiteDiffer(jobs)
    imgurls = ImageUrlAudit(jobs)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        # -- helpers
        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: Path, download: str | None = None, no_cache: bool = False):
            if not path.is_file():
                return self._json({"error": "not found"}, 404)
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            size = path.stat().st_size
            rng = self.headers.get("Range")
            start, end = 0, size - 1
            if rng and (m := re.match(r"bytes=(\d*)-(\d*)", rng)):  # PDF.js range requests
                start = int(m[1]) if m[1] else max(0, size - int(m[2]))
                end = int(m[2]) if m[1] and m[2] else size - 1
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            if no_cache:  # the app's own HTML/JS pages: a browser must not keep serving a stale copy
                # (no explicit cache headers before this meant some browsers' heuristic caching could
                # serve a page edited/fixed on disk minutes ago - e.g. the old webkitdirectory folder
                # picker long after it was replaced)
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length", 0)))

        # -- routes
        def do_GET(self):
            u = urlparse(self.path)
            p = unquote(u.path)
            try:
                if p in ("/", "/index.html"):
                    return self._file(STATIC / "index.html", no_cache=True)
                if p in ("/links", "/links.html"):   # the link check: its own page, no PDF comparison
                    return self._file(STATIC / "links.html", no_cache=True)
                if p in ("/imageurls", "/imageurls.html"):   # image URLs: static vs dynamic, broken, sizes
                    return self._file(STATIC / "imageurls.html", no_cache=True)
                if p == "/api/imageurls":
                    return self._json(imgurls.status())
                if m := re.fullmatch(r"/api/imageurls/(xlsx|csv)", p):
                    f = imgurls.file(f"image-urls.{m[1]}")
                    return self._file(f, download=f"image-urls.{m[1]}") if f else self._json({"error": "no report yet"}, 404)
                if p in ("/pdfdiff", "/pdfdiff.html"):   # upload two PDFs, find every difference visually - no AEM options
                    return self._file(STATIC / "pdfdiff.html", no_cache=True)
                if p == "/api/linkcheck":
                    return self._json(links.status())
                if p == "/api/sitediff":
                    return self._json(sitediff_job.status())
                if m := re.fullmatch(r"/api/sitediff/(pdf|csv|json)", p):
                    f = (sitediff_job.state.get("files") or {}).get(m[1])
                    if not f:
                        return self._json({"error": "no report yet"}, 404)
                    return self._file(Path(f), download=Path(f).name)
                if p == "/api/aem/publications":
                    # every publication under a folder of AEM Sites (…/sites.html/content/guide/<x>/en):
                    # its map-level parent page, and the page a crawl of it should start at
                    sites_root = parse_qs(u.query).get("root", [""])[0]
                    if not sites_root:
                        return self._json({"error": "Give the Sites folder as ?root=…"}, 400)
                    try:
                        return self._json(aem.publications(sites_root, jobs.aem_config(),
                                                           lang=parse_qs(u.query).get("lang", [""])[0]))
                    except Exception as e:
                        return self._json({"error": f"{type(e).__name__}: {e}"}, 400)
                if p == "/api/pdfdiff/match":
                    # PDF A ⇄ B page: every PDF under folder A paired by file name with the one under
                    # folder B - both folders are read straight off disk (this server runs locally)
                    qs = parse_qs(u.query)
                    a_root, b_root = qs.get("a", [""])[0], qs.get("b", [""])[0]
                    if not a_root or not b_root:
                        return self._json({"error": "Give both folders as ?a=…&b=…"}, 400)
                    ap, bp = Path(a_root).expanduser(), Path(b_root).expanduser()
                    if not ap.is_dir():
                        return self._json({"error": f"{a_root} is not a folder"}, 400)
                    if not bp.is_dir():
                        return self._json({"error": f"{b_root} is not a folder"}, 400)
                    return self._json(_match_folders(ap, bp))
                if m := re.fullmatch(r"/api/linkcheck/saved/([a-z]+)/(.+)", p):
                    # a report kept in runs/_linkcheck/<label>/ - "before" is the baseline
                    try:
                        f = (links.dir_of(m[1]) / Path(m[2]).name)
                    except ValueError as e:
                        return self._json({"error": str(e)}, 404)
                    if not f.is_file():
                        return self._json({"error": "no such saved report"}, 404)
                    return self._file(f, download=f"{m[1]}-{f.name}")
                if m := re.fullmatch(r"/api/linkcheck/(pdf|failures_pdf|csv|json)", p):
                    f = (links.state.get("files") or {}).get(m[1])
                    if not f:
                        return self._json({"error": "no report yet"}, 404)
                    return self._file(Path(f), download=Path(f).name)
                if p == "/api/runs":
                    return self._json(jobs.list())
                if m := re.fullmatch(r"/api/runs/([\w-]+)", p):
                    return self._json(jobs.get(m[1]))
                if m := re.fullmatch(r"/api/aem/stage/(\w+)", p):
                    return self._json(jobs.stage_task(m[1]))
                if p == "/api/aem":
                    c = jobs.aem_config()
                    return self._json({**{k: v for k, v in c.items() if k != "password"}, "has_password": bool(c["password"])})
                if p == "/api/themes":  # brand accent colours (config/typography.toml), for the dashboard's own UI
                    from .. import engine as _engine
                    themes = _engine.load_config().get("typography", {}).get("themes", {})
                    return self._json({k: {"label": v.get("label", k), "accent": v.get("accent", "")}
                                       for k, v in themes.items()})
                if p == "/api/metadata":
                    return self._json(meta.status())
                if m := re.fullmatch(r"/api/metadata/(metadata-report\.(?:pdf|csv))", p):
                    return self._file(meta.dir / m[1], download=m[1])
                if p == "/api/batches":
                    return self._json(_batches(jobs))
                if m := re.fullmatch(r"/api/combined\.(pdf|csv)", p):
                    # every product with its PDF validation and its AEM site validation side by side,
                    # built from the newest run of each kind - not tied to one batch
                    from ..report import combined_report
                    pdf, csv_ = combined_report.build(jobs.dir, jobs.dir / "_combined")
                    return self._file(pdf if m[1] == "pdf" else csv_,
                                      download=f"combined-validation-report.{m[1]}")
                if m := re.fullmatch(r"/api/batches/(batch-[\w-]+)/consolidated\.(pdf|csv)", p):
                    try:
                        pdf, csv_ = _batch_consolidated(jobs, m[1])
                    except KeyError:
                        return self._json({"error": "unknown batch"}, 404)
                    return self._file(pdf if m[2] == "pdf" else csv_, download=f"{m[1]}-consolidated.{m[2]}")
                if m := re.fullmatch(r"/api/batches/(batch-[\w-]+)/pdf-a-vs-b\.(pdf|csv)", p):
                    try:
                        pdf, csv_ = _batch_pdfdiff(jobs, m[1])
                    except KeyError:
                        return self._json({"error": "unknown batch"}, 404)
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                    return self._file(pdf if m[2] == "pdf" else csv_, download=f"{m[1]}-pdf-a-vs-b.{m[2]}")
                if m := re.fullmatch(r"/api/batches/(batch-[\w-]+)/image-consolidated\.(pdf|csv)", p):
                    # publication | image issues PASS / FAIL (a PASS has no image report)
                    from ..report import batch_report
                    runs = [j for j in jobs.list() if j.get("batch") == m[1]]
                    if not runs:
                        return self._json({"error": "unknown batch"}, 404)
                    pdf, csv_ = batch_report.build_images(m[1], runs, jobs.dir, jobs.dir / "_batches")
                    return self._file(pdf if m[2] == "pdf" else csv_, download=f"{m[1]}-image-consolidated.{m[2]}")
                if m := re.fullmatch(r"/api/batches/(batch-[\w-]+)/reports\.zip", p):
                    path = _batch_zip(jobs, m[1])
                    try:
                        return self._file(path, download=f"{m[1]}-reports.zip")
                    finally:
                        path.unlink(missing_ok=True)
                if p == "/api/pairs":
                    return self._json(PAIRS.suggest())
                if p == "/api/site-for":  # the English guide in AEM Sites of a prod PDF, searched under a Sites folder
                    qs = parse_qs(u.query)
                    return self._json(jobs.site_for(qs.get("pdf", [""])[0], qs.get("root", [""])[0]))
                if p == "/api/prod-for":  # the prod PDF of a stage web guide, from its URL
                    return self._json(PAIRS.prod_for_url(parse_qs(u.query).get("url", [""])[0]))
                if p == "/api/library":
                    return self._json(LIBRARY.status())
                if p == "/api/files":
                    return self._json(_list_pdfs(root, jobs.dir))
                if m := re.fullmatch(r"/api/runs/([\w-]+)/source", p):
                    side = parse_qs(u.query).get("side", ["both"])[0]
                    if side not in ("baseline", "candidate", "both"):
                        return self._json({"error": "side must be baseline, candidate or both"}, 400)
                    job = jobs.get(m[1])
                    stem = {"baseline": Path(job["baseline"]).stem, "candidate": Path(job["candidate"]).stem,
                            "both": re.sub(r"[^\w.-]+", "-", job["name"]).strip("-")}[side]
                    tag = {"baseline": "prod", "candidate": "stage", "both": "prod-and-stage"}[side]
                    try:
                        path = jobs.source(m[1], side)
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                    return self._file(path, download=f"{stem[:60]}-{tag}-source.zip")
                if m := re.fullmatch(r"/runs/([\w-]+)/(.+)", p):
                    base = jobs.path(m[1]).resolve()
                    target = (base / m[2]).resolve()
                    if not target.is_relative_to(base):
                        return self._json({"error": "forbidden"}, 403)
                    dl = parse_qs(u.query).get("download", [None])[0]
                    if target.name == "new.pdf" and not target.exists():
                        # the report is written as new.pdf; a run made before that carries it under the
                        # publication's name, and one made before the report existed gets it built here
                        found = next(iter(sorted(base.glob("* new.pdf"))), None)
                        if found is None and (base / "results.json").exists():
                            res = json.loads((base / "results.json").read_text(encoding="utf-8"))
                            writer.assign_bug_ids(res)
                            found = writer.write_new_report(res, base)
                        if found is not None:
                            target = found
                    if target.name.endswith("new.pdf") and target.exists():
                        # the file on disk is "<publication> new.pdf"; hand it over under that name
                        # rather than whatever the page asked for (which falls back to the run id)
                        dl = target.name
                    if target.name in writer.DEFERRED and not target.exists() and (base / "results.json").exists():
                        writer.build_deferred(base, target.name)  # a batch run: built on first open
                    if target.name == "side-by-side.pdf" and not target.exists() and (base / "results.json").exists():
                        # the side-by-side page report: built on first download
                        from ..report import page_report as _sp
                        _sp.build(json.loads((base / "results.json").read_text(encoding="utf-8")), base)
                    if target.name.startswith("body-link-issues.") and not target.exists() and (base / "results.json").exists():
                        # the body hyperlink report: rebuilt on first download when the file is gone
                        # (a run with no body hyperlink at all builds nothing - the file stays missing -> 404)
                        from ..report import body_link_report as _bl
                        _bl.build(json.loads((base / "results.json").read_text(encoding="utf-8")), base)
                    if target.name == "image-issues.pdf" and not target.exists() and (base / "results.json").exists():
                        # a run finished before the image report existed: build it on first download
                        # (nothing is built when its images PASS: the file stays missing -> 404)
                        writer.write_image_report(json.loads((base / "results.json").read_text(encoding="utf-8")), base)
                    return self._file(target, download=dl)
                return self._json({"error": "not found"}, 404)
            except (KeyError, FileNotFoundError):
                return self._json({"error": "not found"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            p = urlparse(self.path)
            try:
                if p.path == "/api/upload":
                    name = Path(parse_qs(p.query).get("name", ["upload.pdf"])[0]).name
                    data = self._body()
                    if not data.startswith(b"%PDF"):
                        return self._json({"error": f"{name} is not a PDF"}, 400)
                    dest = jobs.dir / "_uploads" / f"{uuid.uuid4().hex[:8]}_{name}"
                    dest.write_bytes(data)
                    return self._json({"path": str(dest), "name": name, "size": len(data)})
                if p.path == "/api/metadata/sheet":
                    name = Path(parse_qs(p.query).get("name", ["sheet.xlsx"])[0]).name
                    if not name.lower().endswith(".xlsx"):
                        return self._json({"error": f"{name} is not an .xlsx file"}, 400)
                    (PROJECT / "metadata").mkdir(exist_ok=True)
                    (PROJECT / "metadata" / name).write_bytes(self._body())
                    return self._json(meta.status())
                if p.path == "/api/metadata":
                    return self._json(meta.start(json.loads(self._body() or b"{}")))
                if p.path == "/api/prod-for-bulk":  # many stage web-guide URLs at once, each matched to its prod PDF
                    req = json.loads(self._body() or b"{}")
                    return self._json({"matches": PAIRS.prod_for_urls(req.get("urls") or [])})
                if p.path == "/api/pairs/run":
                    req = json.loads(self._body() or b"{}")
                    bid = "batch-" + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
                    concurrent = int(req.get("concurrent") or 0)
                    if concurrent > 0:  # "N at a time" for this batch - web-page pairs only; set before the first job starts
                        jobs.batch_sem[bid] = threading.BoundedSemaphore(min(max(1, concurrent), max(jobs.html_sem_max, 50)))
                    made = [jobs.create(x["baseline"], x["candidate"], x.get("name", ""), req.get("options") or {"mode": "pdf"},
                                        batch=bid)
                            for x in req.get("pairs", []) if x.get("baseline") and x.get("candidate")]
                    return self._json({"batch": bid, "runs": [j["id"] for j in made]}, 201)
                if p.path == "/api/imageurls":
                    try:
                        return self._json(imgurls.start(json.loads(self._body() or b"{}")))
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                if p.path == "/api/imageurls/stop":
                    return self._json(imgurls.stop())
                if p.path == "/api/linkcheck":
                    try:
                        return self._json(links.start(json.loads(self._body() or b"{}")))
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                if p.path == "/api/sitediff":
                    try:
                        return self._json(sitediff_job.start(json.loads(self._body() or b"{}")))
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                if p.path == "/api/linkcheck/save":  # keep this run as the "before" (or "after") report
                    req = json.loads(self._body() or b"{}")
                    try:
                        return self._json(links.save(str(req.get("label") or "before"), str(req.get("run") or "")))
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                if p.path == "/api/library/extract":
                    return self._json(LIBRARY.start())
                if p.path == "/api/aem":
                    return self._json(jobs.save_aem_settings(json.loads(self._body() or b"{}")))
                if p.path == "/api/aem/stage":  # find the map of the prod PDF, generate + download the stage PDF
                    req = json.loads(self._body() or b"{}")
                    return self._json(jobs.stage_from_aem(req.get("baseline", ""), req.get("map", "")))
                if p.path == "/api/aem/preset":  # which preset a map gets, and its link in the map console
                    req = json.loads(self._body() or b"{}")
                    acfg = jobs.aem_config()
                    try:
                        mp = aem.resolve_map(req.get("map", ""), acfg)
                    except RuntimeError as e:
                        return self._json({"error": str(e)}, 400)
                    return self._json({"map_path": mp, "preset": aem.preset_for(mp, acfg),
                                       "open": aem.url_for({"guid": "", "map": mp.rsplit("/", 1)[-1], "map_path": mp}, acfg, "map")})
                if p.path == "/api/aem/login":
                    return self._json(jobs.aem_login(json.loads(self._body() or b"{}")))
                if m := re.fullmatch(r"/api/runs/([\w-]+)/relink", p.path):
                    return self._json(jobs.relink(m[1]))
                if m := re.fullmatch(r"/api/runs/([\w-]+)/rerun", p.path):
                    return self._rerun(m[1])
                if m := re.fullmatch(r"/api/runs/([\w-]+)/report", p.path):
                    return self._custom_report(m[1], json.loads(self._body() or b"{}"))
                if p.path == "/api/runs/stop-all":
                    return self._json({"stopped": jobs.stop_all()})
                if p.path == "/api/runs/clear":
                    return self._json({"removed": jobs.clear()})
                if m := re.fullmatch(r"/api/runs/([\w-]+)/stop", p.path):
                    return self._json({"stopped": jobs.stop(m[1])})
                if p.path == "/api/runs":
                    req = json.loads(self._body() or b"{}")
                    job = jobs.create(req.get("baseline", ""), req.get("candidate", ""), req.get("name", ""),
                                      req.get("options", {}))
                    return self._json(job, 201)
                return self._json({"error": "not found"}, 404)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except (KeyError, FileNotFoundError):
                return self._json({"error": "run not found"}, 404)

        def _custom_report(self, jid: str, opts: dict):
            """Build a PDF report with the chosen parts and issue filter, send it, delete it."""
            from ..report import pdf_report
            run_dir = jobs.path(jid)
            result = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
            label = re.sub(r"[^\w.-]+", "-", opts.get("label") or "custom").strip("-")[:40] or "custom"
            if opts.get("format") == "csv":  # the same selection as a spreadsheet
                from ..report import writer
                path = run_dir / f"_custom_{uuid.uuid4().hex[:8]}.csv"
                writer.write_issues_csv(result, pdf_report.select_issues(result, opts.get("filter") or {}), path)
                try:
                    return self._file(path, download=f"parity-issues-{jid}-{label}.csv")
                finally:
                    path.unlink(missing_ok=True)
            name = f"_custom_{uuid.uuid4().hex[:8]}.pdf"
            path = pdf_report.build(result, run_dir, options={"include": opts.get("include") or {},
                                                              "filter": opts.get("filter") or {}}, filename=name)
            try:
                return self._file(path, download=f"parity-report-{jid}-{label}.pdf")
            finally:
                path.unlink(missing_ok=True)

        def _rerun(self, jid: str):
            old = jobs.get(jid)
            return self._json(jobs.create(old["baseline"], old["candidate"], old["name"], old.get("options", {})), 201)

        def do_DELETE(self):
            if m := re.fullmatch(r"/api/runs/([\w-]+)", urlparse(self.path).path):
                jobs.delete(m[1])
                return self._json({"ok": True})
            return self._json({"error": "not found"}, 404)

    return Handler


def _list_pdfs(root: Path, runs_dir: Path, limit: int = 200) -> list[dict]:
    """PDFs under the root folder, to pick prod/stage without uploading."""
    out = []
    skip = {runs_dir.resolve(), (PROJECT / "reports").resolve(), (PROJECT / ".venv").resolve(),
            (PROJECT / "pdf-prod-pdfs").resolve(), (PROJECT / "pdf-prod").resolve()}
    for p in sorted(root.rglob("*.pdf")):
        rp = p.resolve()
        if any(rp.is_relative_to(s) for s in skip) or any(part.startswith(".") for part in p.parts):
            continue
        out.append({"path": str(rp), "name": p.name, "folder": str(p.parent.relative_to(root)) if p.parent != root else ".",
                    "size": p.stat().st_size})
        if len(out) >= limit:
            break
    return out


_TIMING = re.compile(r"tim+ing", re.I)   # "timing", and the "timming" that turns up in file names


def _is_timing(name: str) -> bool:
    """A timing-table publication: "RD270Q_Timing_Table_V1.00", "pd30-timing", "MA timing user manual".
    It is a separate deliverable from the product's manual and is only ever paired with another one."""
    return bool(_TIMING.search(name or ""))


def _norm_stem(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _match_folders(a_root: Path, b_root: Path, limit: int = 500) -> dict:
    """Every PDF under each folder (recursively), paired by its normalised file name (case/punctuation/
    spacing-insensitive) with the PDF of the same name under the other folder - the same simple "by
    name" matching the Prod/Stage pairs page falls back to when there is no migration sheet to go by."""
    def scan(root: Path) -> dict[str, Path]:
        out = {}
        for p in sorted(root.rglob("*.pdf")):
            if any(part.startswith(".") for part in p.parts):
                continue
            out.setdefault(_norm_stem(p.stem), p)
            if len(out) >= limit:
                break
        return out
    a_files, b_files = scan(a_root), scan(b_root)
    # a timing table pairs only with a timing table: two files whose names normalise alike but where
    # one is the product's manual and the other its timing deliverable are not the same publication
    both = sorted((k for k in set(a_files) & set(b_files)
                   if _is_timing(a_files[k].name) == _is_timing(b_files[k].name)),
                  key=lambda k: a_files[k].name.lower())
    crossed = {k for k in set(a_files) & set(b_files) if k not in set(both)}
    matched = [{"name": a_files[k].name, "a": str(a_files[k].resolve()), "b": str(b_files[k].resolve())} for k in both]
    only_a = sorted(p.name for k, p in a_files.items() if k not in b_files or k in crossed)
    only_b = sorted(p.name for k, p in b_files.items() if k not in a_files or k in crossed)
    return {"matched": matched, "only_a": only_a, "only_b": only_b}


def _main_per_product(prod: list[dict]) -> dict[str, dict]:
    """One file per product, out of the library's PDFs: the manual, not a "…_marked" review copy, and not
    the original a "…_updates" file was issued to replace (a name that contains "updates" is the newer,
    corrected manual, so it is picked over the one it supersedes regardless of which sorts first)."""
    main: dict[str, dict] = {}
    for f in prod:
        cur = main.get(f["product"])
        if cur is None or ("marked" in cur["name"].lower() and "marked" not in f["name"].lower()
                           and not f["sub"].lower().count("images")) \
                or ("updates" in f["name"].lower() and "updates" not in cur["name"].lower()):
            main[f["product"]] = f
    return main


class Library:
    """Prod archives (.7z / .zip under pdf-prod/<FM|INDD>/) with only their PDFs extracted to
    pdf-prod-pdfs/<FM|INDD>/<archive name>/..., keeping the folder layout, so a prod PDF can be picked by
    folder or searched by name. Folders already unpacked in pdf-prod are listed too."""

    ARCHIVES = (".7z", ".zip")

    def __init__(self, src: Path, dest: Path):
        self.src, self.dest = src, dest
        self.lock = threading.Lock()
        self.state = {"running": False, "done": 0, "total": 0, "current": "", "errors": []}

    def _archives(self) -> list[Path]:
        return sorted(p for p in self.src.rglob("*") if p.suffix.lower() in self.ARCHIVES and p.is_file()
                      and not any(part.startswith(".") for part in p.relative_to(self.src).parts))

    def _target(self, archive: Path) -> Path:
        rel = archive.relative_to(self.src)
        return self.dest / rel.parent / archive.stem

    def start(self) -> dict:
        with self.lock:
            if not self.state["running"]:
                if not shutil.which("7z"):
                    raise ValueError("7z is not installed (brew install p7zip)")
                todo = [a for a in self._archives() if not (self._target(a) / ".done").exists()]
                self.state = {"running": bool(todo), "done": 0, "total": len(todo), "current": "", "errors": []}
                if todo:
                    threading.Thread(target=self._extract, args=(todo,), daemon=True).start()
        return self.status()

    def _extract(self, todo: list[Path]) -> None:
        import subprocess
        for a in todo:
            self.state["current"] = str(a.relative_to(self.src))
            out = self._target(a)
            out.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["7z", "x", str(a), f"-o{out}", "-r", "-y", "-aoa", "*.pdf", "*.PDF"],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if r.returncode in (0, 1):  # 1 = warnings only
                (out / ".done").write_text(a.name, encoding="utf-8")
            else:
                self.state["errors"].append(f"{a.name}: {(r.stderr or r.stdout).strip().splitlines()[-1:] or ['failed']}")
            self.state["done"] += 1
        self.state.update(running=False, current="")

    def status(self) -> dict:
        files = []
        for base, origin in ((self.dest, "archive"), (self.src, "folder")):
            if not base.is_dir():
                continue
            for p in base.rglob("*"):
                if p.suffix.lower() != ".pdf" or not p.is_file():
                    continue
                rel = p.relative_to(base)
                if any(part.startswith(".") for part in rel.parts) or len(rel.parts) < 3:
                    continue  # expected: <FM|INDD>/<product>/.../file.pdf
                files.append({"path": str(p.resolve()), "name": p.name, "group": rel.parts[0], "product": rel.parts[1],
                              "sub": "/".join(rel.parts[2:-1]), "size": p.stat().st_size, "origin": origin})
        # the manual first, figures (images/ subfolders) and small files after
        files.sort(key=lambda f: (f["group"], f["product"].lower(), "images" in f["sub"].lower(), -f["size"]))
        pending = sum(1 for a in self._archives() if not (self._target(a) / ".done").exists()) if self.src.is_dir() else 0
        return {**self.state, "files": files, "pending": pending, "src": str(self.src), "dest": str(self.dest)}


LIBRARY = Library(PROJECT / "pdf-prod", PROJECT / "pdf-prod-pdfs")


class Pairs:
    """Prod vs stage pairs for a batch of comparisons: every stage PDF downloaded from AEM (aem-map-pdfs/<lang>/
    <Brand>/<Category>/<product>/) with its prod PDF from the prod library. A stage map is paired through the
    migration Excel (the map's model row -> its file, e.g. GW2291_EN_V0 = the prod archive), else by name."""

    def __init__(self, stage_dir: Path, flat_dir: Path | None = None):
        self.aem_dir, self.flat_dir = stage_dir, flat_dir

    @property
    def dir(self) -> Path:
        """Where the stage PDFs are read from: [ui] stage_dir, else stage-pdf/ when it holds PDFs (stage PDFs
        saved by hand, named by their Document Title), else the AEM downloads in aem-map-pdfs/."""
        want = (engine.load_config().get("ui") or {}).get("stage_dir") or ""
        if want:
            p = Path(want)
            return p if p.is_absolute() else PROJECT / p
        if self.flat_dir is not None and self.flat_dir.is_dir() and any(self.flat_dir.glob("*.pdf")):
            return self.flat_dir
        return self.aem_dir

    def stage_files(self) -> list[dict]:
        out = []
        if self.dir.is_dir() and not any(p.is_dir() and p.name not in ("other-outputs",) for p in self.dir.iterdir()):
            # a flat folder of stage PDFs named by title (“Monitor GW90P Series user manual.pdf”)
            for p in sorted(self.dir.glob("*.pdf")):
                product = re.sub(r"\s*\(\d+\)$", "", p.stem)
                out.append({"path": str(p.resolve()), "name": p.name, "lang": "en", "title": product,
                            "product": re.sub(r"\s+user\s+manual$", "", product, flags=re.I),
                            "folder": self.dir.name, "size": p.stat().st_size})
            return out
        for p in sorted(self.dir.rglob("*.pdf")) if self.dir.is_dir() else []:
            rel = p.relative_to(self.dir)
            if "other-outputs" in rel.parts or len(rel.parts) < 3:
                continue
            out.append({"path": str(p.resolve()), "name": p.name, "lang": rel.parts[0], "product": rel.parts[-2],
                        "folder": "/".join(rel.parts[1:-1]), "size": p.stat().st_size})
        return out

    def suggest(self) -> dict:
        from .. import metadata
        prod = [f for f in LIBRARY.status()["files"]]
        main = _main_per_product(prod)
        norm = {k: metadata._norm(k) for k in main}
        try:
            rows = metadata.load_sheet(metadata.default_sheet())
        except Exception:
            rows = []
        stage = self.stage_files()
        by_title = {metadata._norm(r.get("exp_doc", "")): r for r in rows if r.get("exp_doc")}
        for s in stage:
            # a file named by its Document Title is that sheet row; else the map / folder name
            row = (by_title.get(metadata._norm(s.get("title", ""))) if s.get("title") else None) or \
                (metadata.match(s["product"], s["product"], rows) if rows else None)
            keys = [k for k in ((row or {}).get("file"), (row or {}).get("model"), s["product"]) if k]
            hit, via = None, ""
            for n_k, k in enumerate(keys):
                nk = metadata._norm(k)
                hit = next((p for p, n in norm.items() if n and n == nk), None) or \
                    next((p for p, n in norm.items() if nk and len(nk) >= 3 and (n.startswith(nk) or nk.startswith(n) and len(n) >= 4)), None)
                if hit:
                    via = "Excel" if row and n_k < 2 else "name"
                    break
            s["prod"], s["via"] = (main[hit]["path"] if hit else ""), via
            s["model"] = (row or {}).get("model", "")
        return {"stage": stage, "prod": prod, "stage_dir": str(self.dir)}


    def prod_for_url(self, url: str) -> dict:
        """The prod PDF of a stage web guide, from its URL - the same pairing as a stage PDF's: the guide's
        product (…/projector/w2720i/en/page.html -> w2720i, en) looked up in the migration Excel (the map's model
        row -> its prod archive), else by name in the prod library. {} fields empty when nothing matches."""
        from urllib.parse import urlsplit, unquote
        from .. import metadata
        segs = [unquote(x) for x in urlsplit(url).path.split("/") if x]
        if segs and "." in segs[-1]:
            segs[-1] = segs[-1].rsplit(".", 1)[0]
        is_lang = lambda x: bool(re.fullmatch(r"[a-z]{2}([-_][a-zA-Z]{2,4})?", x))
        k = next((n for n, x in enumerate(segs) if n > 0 and is_lang(x)), None)
        lang = segs[k] if k is not None else ""
        # the product is the folder the language sits in; else every folder of the path, deepest first
        skip = {"content", "guide", "guides", "dam", "en", "html"}
        names = ([segs[k - 1]] if k else []) + [x for x in reversed(segs[:-1] if k is None else segs[:k - 1])
                                                if x.lower() not in skip and not is_lang(x)]
        prod = LIBRARY.status()["files"]
        main = _main_per_product(prod)
        norm = {key: metadata._norm(key) for key in main}
        try:
            rows = metadata.load_sheet(metadata.default_sheet())
        except Exception:
            rows = []
        want = re.compile(rf"(^|[_\-\s]){re.escape(lang[:2])}([_\-\s]|$)", re.I) if lang else None
        for name in names:
            row = metadata.match(name, name, rows) if rows else None
            keys = [x for x in ((row or {}).get("file"), (row or {}).get("model"), name) if x]
            # A timing table is its own publication, not a near-miss of the manual it belongs to:
            # "pd30-timing" and "pd30" normalise to names that start the same, so without this the
            # manual can pair with PD30-timing (when the library has no plain PD30 of its own) and a
            # timing guide whose library name happens to carry the language token can outrank the
            # exact match. A timing guide is matched only against timing files, and a manual only
            # against the rest; neither falls back to the other, so a missing counterpart is reported
            # as "no prod PDF" instead of quietly validating against the wrong publication.
            want_timing = _is_timing(name)
            pool = {p: n for p, n in norm.items() if _is_timing(p) or _is_timing(n)} if want_timing \
                else {p: n for p, n in norm.items() if not (_is_timing(p) or _is_timing(n))}
            for n_k, key in enumerate(keys):
                nk = metadata._norm(key)
                exact = [p for p, n in pool.items() if n and n == nk]
                loose = [p for p, n in pool.items() if p not in exact and nk and len(nk) >= 3
                         and (n.startswith(nk) or nk.startswith(n) and len(n) >= 4)]
                hits = exact + loose
                if hits:
                    # the guide's language first (W2720i_FR_… for …/w2720i/fr/…), among every folder of the product;
                    # else the exact name, else the nearest
                    # (an exact name always before a near one: "pd2732u-timing" is PD2732U_timing_V0, not the
                    # manual PD2732U_EN_V0 that merely starts the same and happens to carry the language)
                    # A library name that only starts the guide's name (pd2732u for pd2732utiming) is a more general
                    # product: taken only when nothing else matches. One that goes on after it (w2720ifr for
                    # w2720i) is a variant of the same product - a language - and competes with the exact name.
                    variants = exact + [p for p in loose if norm[p].startswith(nk)]
                    tier = variants or loose
                    hit = next((p for p in tier if want and want.search(p)), tier[0])
                    f = main[hit]
                    return {"prod": f["path"], "name": f["name"], "size": f["size"], "library_product": hit,
                            "via": "Excel" if row and n_k < 2 else "name", "product": name, "lang": lang,
                            "model": (row or {}).get("model", "")}
        return {"prod": "", "product": names[0] if names else "", "lang": lang}

    def prod_for_urls(self, urls: list[str]) -> list[dict]:
        """prod_for_url, for many stage web-guide URLs at once: pasted or uploaded in bulk, each matched to its
        prod PDF the same way, so the reviewer can tick which pairs to validate."""
        seen, out = set(), []
        for u in urls:
            u = u.strip()
            if not u or u in seen:
                continue
            seen.add(u)
            try:
                r = self.prod_for_url(u)
            except Exception as e:
                r = {"prod": "", "product": "", "lang": "", "error": str(e)}
            out.append({"url": u, **r})
        return out


PAIRS = Pairs(PROJECT / "aem-map-pdfs", PROJECT / "stage-pdf")


class SiteDiffer:
    """A ⇄ B: two AEM Sites trees compared publication by publication, for the Link check page.

    The pairs come from the page already matched by product, each carrying the topic to start from on
    each side, so nothing is guessed here. One run at a time; reports go to runs/_sitediff/<timestamp>.
    """

    def __init__(self, jobs: "Jobs"):
        self.jobs = jobs
        self.lock = threading.Lock()
        self.state = self._idle()
        self.worker: threading.Thread | None = None

    @staticmethod
    def _idle() -> dict:
        return {"running": False, "message": "", "error": "", "pairs": 0, "result": None,
                "files": {}, "started": "", "finished": ""}

    def _unstick(self) -> None:
        """A run is over when its worker is gone, whatever the flag says. Without this a thread that
        never reached its `finally` - killed, or never started - leaves `running` true for the life of
        the server, and every later run is refused with "a comparison is already running" while
        nothing is. Called under the lock."""
        if self.state["running"] and not (self.worker and self.worker.is_alive()):
            self.state["running"] = False
            self.state["finished"] = self.state["finished"] or datetime.now().isoformat(timespec="seconds")
            if not self.state["error"]:
                self.state["error"] = "The comparison stopped before it finished (the server was interrupted). Start it again."

    def status(self) -> dict:
        with self.lock:
            self._unstick()
        st = dict(self.state)
        st["files"] = {k: Path(v).name for k, v in (st.get("files") or {}).items()}
        res = st.pop("result", None)
        if res:   # the page draws its own table: counts only, not every finding
            st["summary"] = [{"product": p["product"], "topics": len(p["topics"]),
                              "differences": sum(len(t["findings"]) for t in p["topics"]),
                              "only_a": len(p.get("only_a") or []), "only_b": len(p.get("only_b") or []),
                              "error": p["error"]} for p in res["publications"]]
        return st

    def start(self, req: dict) -> dict:
        pairs = [p for p in (req.get("pairs") or []) if p.get("product") and p.get("a") and p.get("b")]
        if not pairs:
            raise ValueError("No matched product to compare - list both trees first")
        with self.lock:
            self._unstick()
            if self.state["running"]:
                raise ValueError("A comparison is already running")
            self.state = {**self._idle(), "running": True, "pairs": len(pairs),
                          "message": f"Starting - {len(pairs)} product(s)",
                          "started": datetime.now().isoformat(timespec="seconds")}
            self.worker = threading.Thread(target=self._run, args=(pairs, dict(req)), daemon=True)
            try:
                self.worker.start()
            except RuntimeError as e:   # no thread to be had: do not leave the flag set
                self.state.update(running=False, error=f"Could not start the comparison: {e}")
                raise ValueError(self.state["error"]) from e
        return self.status()

    def _run(self, pairs: list[dict], req: dict) -> None:
        from .. import sitediff
        from ..report import sitediff_report
        try:
            acfg = self.jobs.aem_config()
            out = self.jobs.dir / "_sitediff" / datetime.now().strftime("%Y%m%d-%H%M%S")
            # "content only": the words alone decide, so the scoped overrides are merged in
            ccfg = engine.load_config(
                str(Path(engine.DEFAULT_CONFIG).with_name("site-content-only.toml"))
                if req.get("content_only") else None)
            res = sitediff.run_pairs(pairs, ccfg,
                                     user=req.get("user") or acfg.get("user", ""),
                                     password=req.get("password") or acfg.get("password", ""),
                                     max_topics=int(req.get("max_topics") or 0),
                                     concurrency=max(1, min(int(req.get("concurrency") or 6), 12)),
                                     out_dir=out,
                                     progress=lambda m: self.state.update(message=m))
            self.state["message"] = "Writing the report"
            self.state.update(result=res,
                              files=sitediff_report.build(res, out,
                                                          content_only=bool(req.get("content_only"))),
                              message="Done")
        except Exception as e:
            traceback.print_exc()
            self.state["error"] = f"{type(e).__name__}: {e}"
        finally:
            self.state["running"] = False
            self.state["finished"] = datetime.now().isoformat(timespec="seconds")


class LinkChecker:
    """The link check (pdfval/linkcheck.py), run in the background for the Links page: a list of guide
    URLs is crawled through each guide's left navigation and every link in the topic bodies is opened.
    One run at a time; its reports are written under runs/_linkcheck/<timestamp>/."""

    def __init__(self, jobs: "Jobs"):
        self.jobs = jobs
        self.lock = threading.Lock()
        self.state = self._idle()
        self.worker: threading.Thread | None = None

    @staticmethod
    def _idle() -> dict:
        return {"running": False, "message": "", "error": "", "urls": [], "totals": None,
                "guides": [], "files": {}, "dir": "", "started": "", "finished": ""}

    def _unstick(self) -> None:
        """As SiteDiffer._unstick: a worker that is gone ends the run, so a flag left set cannot
        refuse every later check with "a link check is already running". Called under the lock."""
        if self.state["running"] and not (self.worker and self.worker.is_alive()):
            self.state["running"] = False
            self.state["finished"] = self.state["finished"] or datetime.now().isoformat(timespec="seconds")
            if not self.state["error"]:
                self.state["error"] = "The link check stopped before it finished (the server was interrupted). Start it again."

    # a snapshot is kept under runs/_linkcheck/<label>/ - "before" is the baseline a later run is read
    # against, so the reports of the state the guides were in before the fixes are not lost to the next run
    SNAPSHOTS = ("before", "after")

    def dir_of(self, label: str) -> Path:
        if label not in self.SNAPSHOTS:
            raise ValueError(f"Unknown report folder \u201c{label}\u201d - it is one of: {', '.join(self.SNAPSHOTS)}")
        return self.jobs.dir / "_linkcheck" / label

    def status(self) -> dict:
        with self.lock:
            self._unstick()
        st = dict(self.state)
        st["files"] = {k: Path(v).name for k, v in (st.get("files") or {}).items()}
        st["saved"] = {label: self.snapshot(label) for label in self.SNAPSHOTS
                       if (self.dir_of(label) / "meta.json").exists()}
        return st

    def snapshot(self, label: str) -> dict:
        """What is in a saved folder: when it was saved, from which run, and its totals."""
        try:
            meta = json.loads((self.dir_of(label) / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {**meta, "files": sorted(f.name for f in self.dir_of(label).glob("link-check*"))}

    def save(self, label: str, source: str = "") -> dict:
        """Copy a finished link check into runs/_linkcheck/<label>/ - its PDF, failures PDF, CSV and
        JSON, with a meta.json saying where it came from. `source` is a run folder's name; the last
        run of this server, or the newest folder on disk, when it is left out."""
        dest = self.dir_of(label)
        base = self.jobs.dir / "_linkcheck"
        if source:
            src = (base / source).resolve()
            if not src.is_relative_to(base.resolve()) or not src.is_dir():
                raise ValueError(f"No link check called \u201c{source}\u201d")
        else:
            last = self.state.get("dir") or ""   # Path("") is the working directory, not "no run"
            src = Path(last) if last else None
            if src is None or not src.is_dir():
                runs = sorted((d for d in base.glob("2*") if d.is_dir() and any(d.glob("link-check*"))),
                              key=lambda d: d.stat().st_mtime)
                if not runs:
                    raise ValueError("There is no link check to save yet - run one first")
                src = runs[-1]
        files = sorted(src.glob("link-check*"))
        if not files:
            raise ValueError(f"The link check in {src.name} wrote no report")
        if dest.exists():  # a label holds one report: the previous one is replaced, not mixed into
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for f in files:
            shutil.copy2(f, dest / f.name)
        totals = {}
        data = dest / "link-check.json"
        if data.exists():
            try:
                totals = json.loads(data.read_text(encoding="utf-8")).get("totals") or {}
            except ValueError:
                totals = {}
        meta = {"label": label, "saved": datetime.now().isoformat(timespec="seconds"), "run": src.name,
                "urls": self.state.get("urls") or [], "totals": totals}
        (dest / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        return self.snapshot(label)

    def start(self, req: dict) -> dict:
        urls = [u.strip() for u in re.split(r"[\r\n,;\s]+", req.get("urls") or "") if u.strip()]
        urls = [u for u in urls if u.lower().startswith(("http://", "https://"))]
        if not urls:
            raise ValueError("No http(s) URL in the list")
        with self.lock:
            self._unstick()
            if self.state["running"]:
                raise ValueError("A link check is already running")
            self.state = {**self._idle(), "running": True, "urls": urls,
                          "message": f"Starting - {len(urls)} guide(s)",
                          "started": datetime.now().isoformat(timespec="seconds")}
            self.worker = threading.Thread(target=self._run, args=(urls, dict(req)), daemon=True)
            try:
                self.worker.start()
            except RuntimeError as e:
                self.state.update(running=False, error=f"Could not start the link check: {e}")
                raise ValueError(self.state["error"]) from e
        return self.status()

    def _run(self, urls: list[str], req: dict) -> None:
        from .. import linkcheck
        from ..report import link_report
        try:
            acfg = self.jobs.aem_config()
            user = req.get("user") or acfg.get("user", "")
            password = req.get("password") or acfg.get("password", "")
            if req.get("password"):  # keep it for the next check, as the AEM card does (memory only)
                self.jobs.aem_password = str(req["password"])
            # AEM answers a request it has no session for with its own sign-in page, so a wrong login
            # would otherwise be found only after crawling every guide - as a run full of "AEM Sign In"
            # pages. Ask AEM about the login first, while the crawl has not started
            hosts = {urlparse(u).netloc for u in urls}
            author = (acfg.get("author") or "").rstrip("/")
            if author and urlparse(author).netloc in hosts:
                ok, why = aem.check_login({**acfg, "user": user, "password": password})
                if not ok:
                    raise ValueError(f"{why}. The guides are on the AEM author server ({author}), so the "
                                     f"link check needs an AEM login that may open them.")
            self.state["message"] = f"Signing in as {user}" if user else "Starting"
            out = self.jobs.dir / "_linkcheck" / datetime.now().strftime("%Y%m%d-%H%M%S")
            out.mkdir(parents=True, exist_ok=True)
            result = linkcheck.run(urls, engine.load_config(), user=user, password=password,
                                   max_pages=int(req.get("max_pages") or 0),
                                   concurrency=max(1, min(int(req.get("concurrency") or 4), 12)),
                                   progress=lambda m: self.state.update(message=m))
            self.state["message"] = "Writing the report"
            files = link_report.build(result, out)
            self.state.update(totals=result["totals"], guides=result["guides"], files=files,
                              dir=str(out), message="Done")
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.state["error"] = f"{type(e).__name__}: {e}"
            hint = getattr(e, "launch_hint", "")
            if hint:
                self.state["error"] = hint
        finally:
            self.state["running"] = False
            self.state["finished"] = datetime.now().isoformat(timespec="seconds")


class MetadataCheck:
    """Document Title / Page Title of every product map in AEM against the migration sheet
    (pdfval.metadata); one check at a time, the last result kept in <runs>/_metadata/."""

    def __init__(self, jobs: Jobs):
        self.jobs = jobs
        self.dir = jobs.dir / "_metadata"
        self.state = {"running": False, "progress": 0.0, "message": "", "error": ""}
        self.worker: threading.Thread | None = None

    def _unstick(self) -> None:
        """`running` left set by a worker that is gone (see SiteDiffer._unstick): the check would
        otherwise answer every later start with the old status and never run again."""
        if self.state["running"] and not (self.worker and self.worker.is_alive()):
            self.state.update(running=False,
                              error=self.state.get("error")
                              or "The check stopped before it finished (the server was interrupted). Start it again.")

    def sheets(self) -> list[dict]:
        folder = PROJECT / "metadata"
        return [{"name": p.name, "size": p.stat().st_size} for p in
                sorted(folder.glob("*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True) if not p.name.startswith("~$")]

    def status(self) -> dict:
        self._unstick()
        try:
            last = json.loads((self.dir / "metadata.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            last = None
        return {**self.state, "sheets": self.sheets(), "result": last}

    def start(self, req: dict) -> dict:
        from .. import metadata
        self._unstick()
        if self.state["running"]:
            return self.status()
        name = Path(str(req.get("sheet") or "")).name
        sheet = PROJECT / "metadata" / name if name else metadata.default_sheet()
        if not sheet or not sheet.is_file():
            raise ValueError("Pick the metadata sheet (.xlsx) first")
        cfg = self.jobs.aem_config()
        if not cfg.get("password"):
            raise ValueError("Log in to AEM first (New comparison page, AEM login)")
        self.state = {"running": True, "progress": 0.0, "message": "Starting", "error": ""}

        def work():
            try:
                metadata.run(cfg, self.dir, sheet, str(req.get("lang") or "en"),
                             progress=lambda f, m: self.state.update(progress=round(f, 3), message=m))
                self.state.update(running=False, progress=1.0, message="Done")
            except Exception as e:
                traceback.print_exc()
                self.state.update(running=False, error=f"{type(e).__name__}: {e}")
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()
        return self.status()


def run(port: int = 8700, root: str | None = None, runs: str | None = None, open_browser: bool = True) -> None:
    root_p = Path(root or PROJECT.parent).resolve()
    jobs = Jobs(Path(runs or PROJECT / "runs").resolve())
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(jobs, root_p))
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"PDF Parity UI at {url}\n  PDFs listed from: {root_p}\n  runs stored in:   {jobs.dir}\nCtrl+C to stop")
    try:  # the prod archives (pdf-prod/FM, pdf-prod/INDD): their PDFs extracted in the background, so every
        LIBRARY.start()  # prod PDF is in the Production PDF list without a click
    except ValueError as e:
        print(f"  prod library: {e}")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
