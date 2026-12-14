#!/usr/bin/env python
"""Image URL audit: are the pictures on a web guide served from STATIC or DYNAMIC URLs?

Give it one start URL or a whole list (bulk). For every start URL it opens the page, reads the LEFT
NAVIGATION, and then visits every page of that navigation ONE BY ONE (a single browser tab, strictly
sequential). On each page it collects every picture reference the browser really uses:

    <img src / currentSrc / data-src / srcset>, <picture><source srcset>, <svg><image>, <video poster>,
    <input type=image>, <object>/<embed>, CSS backgrounds (also ::before / ::after), list-style-image,
    border-image, og:image / icons - in the page, in open shadow roots and in same-origin iframes.

Each URL is classified:

    Static                 a file path ending in an image extension, no query string
                           (/content/dam/.../photo.png, /etc.clientlibs/.../logo.svg)
    Static + cache-buster  the same, with only a version query (?v=3, ?ts=..., ?rev=...)
    Dynamic                generated or transformed on request: Dynamic Media (/is/image/..., scene7),
                           AEM image component (.img.png, .coreimg., /_jcr_content/), servlets (/bin/...),
                           image CDNs (/image/upload/, /cdn-cgi/image/), transform parameters
                           (?wid=, ?width=, ?fmt=, ?quality=, ...), any other query string, a script
                           extension (.php, .jsp, ...) or a path with no image extension at all
    Inline                 data: / blob: URIs (no URL to serve at all)

Output: an Excel workbook (Summary, Pages, Images, Dynamic URLs, Unique URLs) plus a CSV of every image
reference, written page by page, so a long run that is stopped still leaves its results.

Usage
    .venv/bin/python image_url_audit.py https://site/guide/index.html
    .venv/bin/python image_url_audit.py --urls-file urls.txt            # .txt / .csv / .xlsx, bulk
    .venv/bin/python image_url_audit.py URL --user me --password-env AUDIT_PASSWORD
    .venv/bin/python image_url_audit.py URL --no-nav                    # only the URLs given
    .venv/bin/python image_url_audit.py URL --no-check                  # skip the HTTP status check
    .venv/bin/python image_url_audit.py URL --dynamic-pattern '/media/render/' --static-pattern '^/cdn/'
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit, urlunsplit

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))
import image_source_check as isc  # noqa: E402  (cross-validation against the source PDF)

STATIC_EXT = {"png", "jpg", "jpeg", "gif", "svg", "webp", "avif", "bmp", "ico", "tif", "tiff", "jfif", "apng", "svgz"}
SCRIPT_EXT = {"php", "aspx", "asp", "jsp", "jspx", "cgi", "do", "ashx", "axd", "cfm", "action", "pl", "py"}
CACHE_BUSTER_KEYS = {"v", "ver", "version", "rev", "revision", "t", "ts", "time", "timestamp", "cb", "cachebust",
                     "cachebuster", "cache", "_", "hash", "h", "build", "modified", "lastmod", "m", "etag", "d", "r"}
TRANSFORM_KEYS = {"w", "h", "wid", "hei", "width", "height", "fmt", "format", "quality", "qlt", "q", "crop", "resize",
                  "fit", "dpr", "scl", "size", "rendition", "auto", "op_sharpen", "bgc", "rotate", "flip", "dim",
                  "resmode", "sharp", "blur", "cell", "ts_", "preset", "transform", "dynamicmedia"}
DYNAMIC_PATHS = [  # (regex on the URL path, reason)
    (r"^/is/(image|content|render)/", "Dynamic Media (/is/image/)"),
    (r"^/adobe/(dynamicmedia|assets)/", "Adobe Assets / Dynamic Media delivery"),
    (r"\.coreimg\.", "AEM core image component (.coreimg.)"),
    (r"\.img\.[^/]*(/|$)", "AEM image component rendition (.img.)"),
    (r"/_jcr_content/(?!renditions/)", "AEM component output (/_jcr_content/)"),
    (r"^/bin/", "Servlet (/bin/...)"),
    (r"/image/(upload|fetch)/", "Image CDN (cloudinary-style /image/upload/)"),
    (r"/cdn-cgi/image/", "Image CDN (Cloudflare /cdn-cgi/image/)"),
    (r"^/_next/image", "Next.js image optimizer"),
    (r"/(imgproxy|thumbor|unsafe|resize|thumbnail|thumb)/", "Image proxy / resize service"),
    (r"\.transform/", "AEM transform rendition (.transform/)"),
]
DYNAMIC_HOSTS = [(r"(^|\.)scene7\.com$", "Dynamic Media (scene7 host)"),
                 (r"(^|\.)(cloudinary|imgix|imagekit|cloudimg|akamaized)\.(com|net|io)$", "Image CDN host")]
STATIC_KIND_BY_PATH = [(r"^/content/dam/", "AEM DAM asset"), (r"^/etc\.clientlibs/", "AEM clientlib"),
                       (r"^/etc/designs/", "AEM design"), (r"^/apps/", "AEM apps")]

# Runs in every frame: every picture reference the page uses.
COLLECT_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const abs = raw => { try { return new URL(raw, document.baseURI).href; } catch (e) { return raw; } };
  const region = el => {
    if (el.closest && el.closest('nav,[role=navigation]')) return 'Navigation';
    if (el.closest && el.closest('header,[role=banner]')) return 'Header';
    if (el.closest && el.closest('footer,[role=contentinfo]')) return 'Footer';
    if (el.closest && el.closest('aside,[role=complementary]')) return 'Sidebar';
    return 'Content';
  };
  const add = (el, tag, attr, raw, extra = {}) => {
    raw = (raw || '').trim();
    if (!raw) return;
    const key = tag + '|' + attr + '|' + raw + '|' + (extra.id || '');
    if (seen.has(key + '|' + out.length) ) return;
    out.push({ tag, attr, raw, url: raw.startsWith('data:') || raw.startsWith('blob:') ? raw.slice(0, 120) : abs(raw),
               region: el ? region(el) : 'Head', alt: el && el.getAttribute ? (el.getAttribute('alt') || '') : '', ...extra });
  };
  const srcset = (el, tag, attr, s) => {
    // parse per the HTML spec: URLs may contain commas (Dynamic Media), so split on whitespace first
    let i = 0; s = s || '';
    while (i < s.length) {
      while (i < s.length && /[\s,]/.test(s[i])) i++;
      let j = i; while (j < s.length && !/\s/.test(s[j])) j++;
      let u = s.slice(i, j), desc = '';
      if (/,+$/.test(u)) { u = u.replace(/,+$/, ''); }
      else { let k = j; while (k < s.length && s[k] !== ',') k++; desc = s.slice(j, k).trim(); j = k; }
      if (u) add(el, tag, attr, u, { descriptor: desc });
      i = j;
    }
  };
  const walk = root => {
    const all = [...root.querySelectorAll('*')];
    for (const el of all) {
      const t = el.tagName.toLowerCase();
      if (t === 'img') {
        const r = el.getBoundingClientRect();
        const par = el.parentElement ? el.parentElement.getBoundingClientRect() : null;
        const vw = document.documentElement.clientWidth;
        const m = { natural: el.naturalWidth + 'x' + el.naturalHeight, shown: Math.round(r.width) + 'x' + Math.round(r.height),
                    loaded: el.complete && el.naturalWidth > 0, broken: el.complete && el.naturalWidth === 0 && !!(el.currentSrc || el.getAttribute('src')),
                    overflow: r.width > 0 && (r.right > vw + 2 || (par && par.width > 0 && r.width > par.width + 2)),
                    attrs: (el.getAttribute('width') || '') + 'x' + (el.getAttribute('height') || '') };
        if (el.currentSrc) add(el, 'img', 'currentSrc', el.currentSrc, m);
        if (el.getAttribute('src') && abs(el.getAttribute('src')) !== el.currentSrc) add(el, 'img', 'src', el.getAttribute('src'), el.currentSrc ? {} : m);
        srcset(el, 'img', 'srcset', el.getAttribute('srcset'));
        for (const a of ['data-src', 'data-lazy-src', 'data-original', 'data-lazy', 'data-srcset', 'data-image', 'data-img'])
          if (el.getAttribute(a)) (a.endsWith('srcset') ? srcset(el, 'img', a, el.getAttribute(a)) : add(el, 'img', a, el.getAttribute(a), {}));
      } else if (t === 'source' && el.parentElement && /^(picture|video|audio)$/i.test(el.parentElement.tagName)) {
        if (el.parentElement.tagName.toLowerCase() === 'picture') { srcset(el, 'picture > source', 'srcset', el.getAttribute('srcset')); srcset(el, 'picture > source', 'data-srcset', el.getAttribute('data-srcset')); }
      } else if (t === 'image' && el.namespaceURI.includes('svg')) {
        add(el, 'svg image', 'href', el.getAttribute('href') || el.getAttribute('xlink:href'));
      } else if (t === 'video') add(el, 'video', 'poster', el.getAttribute('poster'));
      else if (t === 'input' && el.type === 'image') add(el, 'input[type=image]', 'src', el.getAttribute('src'));
      else if (t === 'object' && /image/i.test(el.type || '')) add(el, 'object', 'data', el.getAttribute('data'));
      else if (t === 'embed' && /image/i.test(el.type || '')) add(el, 'embed', 'src', el.getAttribute('src'));
      else if (t === 'link' && /icon|image_src/i.test(el.rel || '')) add(null, 'link', 'rel=' + el.rel, el.getAttribute('href'));
      else if (t === 'meta' && /^(og:image|twitter:image)/i.test(el.getAttribute('property') || el.name || '')) add(null, 'meta', el.getAttribute('property') || el.name, el.content);
      if (el.shadowRoot) walk(el.shadowRoot);
      if (t === 'script' || t === 'style') continue;
      const css = (cs, pseudo) => {
        for (const p of ['backgroundImage', 'listStyleImage', 'borderImageSource', 'maskImage', 'content']) {
          const v = cs[p]; if (!v || v === 'none' || v === 'normal') continue;
          for (const m of v.matchAll(/url\((['"]?)(.*?)\1\)/g)) add(el, 'css', (pseudo ? pseudo + ' ' : '') + p.replace(/[A-Z]/g, c => '-' + c.toLowerCase()), m[2], { natural: '', shown: '', loaded: '' });
        }
      };
      css(getComputedStyle(el), '');
      css(getComputedStyle(el, '::before'), '::before');
      css(getComputedStyle(el, '::after'), '::after');
    }
  };
  walk(document);
  return out;
}
"""

_SCROLL_JS = r"""
async (step) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  document.querySelectorAll('details:not([open])').forEach(d => { d.open = true; });
  const panels = [...document.querySelectorAll('body *')].filter(e =>
    /(auto|scroll)/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight + 20);
  for (const el of [document.scrollingElement || document.documentElement, ...panels]) {
    for (let y = 0, n = 0; y < el.scrollHeight + step && n < 400; y += step, n++) { el.scrollTop = y; await sleep(50); }
    el.scrollTop = 0;
  }
}
"""

FALLBACK_NAV_JS = r"""
() => [...document.querySelectorAll('nav a[href], [role=navigation] a[href], aside a[href]')]
  .filter(a => a.href.startsWith('http'))
  .map(a => ({ text: (a.innerText || a.textContent || '').replace(/\s+/g, ' ').trim(), href: a.href, depth: 0, active: false }))
"""


# ----------------------------------------------------------------------------------------------- classify
class Rules:
    """The classifier; extra regexes from the command line are added to the built-in rules."""

    def __init__(self, dynamic: list[str] | None = None, static: list[str] | None = None):
        self.dynamic = [re.compile(p, re.I) for p in dynamic or []]
        self.static = [re.compile(p, re.I) for p in static or []]

    def classify(self, url: str) -> tuple[str, str, str]:
        """(kind, subtype, reason) for an absolute URL: kind is Static / Dynamic / Inline."""
        if url.startswith(("data:", "blob:")):
            return "Inline", "data/blob URI", "the picture is embedded in the page, there is no URL to serve"
        s = urlsplit(url)
        path, host = unquote(s.path), (s.hostname or "").lower()
        for rx in self.static:
            if rx.search(url):
                return "Static", "custom static pattern", f"matches --static-pattern {rx.pattern}"
        for rx in self.dynamic:
            if rx.search(url):
                return "Dynamic", "custom dynamic pattern", f"matches --dynamic-pattern {rx.pattern}"
        for rx, why in DYNAMIC_HOSTS:
            if re.search(rx, host):
                return "Dynamic", why.split(" (")[0], why
        for rx, why in DYNAMIC_PATHS:
            if re.search(rx, path, re.I):
                return "Dynamic", why.split(" (")[0], why
        ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
        keys = [k.lower() for k, _ in parse_qsl(s.query, keep_blank_values=True)]
        if ext in SCRIPT_EXT:
            return "Dynamic", "Script", f"served by a script (.{ext})"
        if ext not in STATIC_EXT:
            return "Dynamic", "No image extension", "the path has no image file extension" + (f" (.{ext})" if ext else "")
        if keys:
            tr = [k for k in keys if k in TRANSFORM_KEYS]
            if tr:
                return "Dynamic", "Transform parameters", "query asks for a transformation: " + ", ".join(sorted(set(tr)))
            if all(k in CACHE_BUSTER_KEYS for k in keys):
                return "Static + cache-buster", _static_kind(path), "image file with only a version query: " + s.query[:60]
            return "Dynamic", "Query string", "query string on the image: " + s.query[:60]
        return "Static", _static_kind(path), f"image file (.{ext}), no query string"


def _static_kind(path: str) -> str:
    for rx, name in STATIC_KIND_BY_PATH:
        if re.search(rx, path):
            return name
    return "Site file"


def written_as(raw: str) -> str:
    if raw.startswith(("data:", "blob:")):
        return "inline"
    if raw.startswith("//"):
        return "protocol-relative"
    if re.match(r"^[a-z][a-z0-9+.-]*:", raw, re.I):
        return "absolute"
    return "root-relative" if raw.startswith("/") else "relative"


# ----------------------------------------------------------------------------------------------- inputs
SOURCE_OF: dict[str, str] = {}   # start URL -> its source PDF, from a 'URL | /path/to.pdf' line


def read_urls(args) -> list[str]:
    out = list(args.urls)
    if args.urls_file:
        p = Path(args.urls_file)
        if p.suffix.lower() in (".xlsx", ".xlsm"):
            import openpyxl
            ws = openpyxl.load_workbook(p, read_only=True).active
            rows = [[c for c in r] for r in ws.iter_rows(values_only=True)]
            col = next((i for i, h in enumerate(rows[0] if rows else []) if str(h or "").strip().lower() in ("url", "urls", "link", "page")), 0)
            out += [str(r[col]).strip() for r in rows if r and len(r) > col and r[col]]
        elif p.suffix.lower() == ".csv":
            with p.open(newline="", encoding="utf-8-sig") as fh:
                rows = list(csv.reader(fh))
            col = next((i for i, h in enumerate(rows[0] if rows else []) if h.strip().lower() in ("url", "urls", "link", "page")), 0)
            out += [r[col].strip() for r in rows if len(r) > col and r[col].strip()]
        else:
            out += [ln.strip() for ln in p.read_text(encoding="utf-8-sig").splitlines()]
    seen, urls = set(), []
    for u in out:
        pdf = ""
        if re.search(r"\s\|\s|\t", u or ""):
            u, pdf = (x.strip() for x in re.split(r"\s+\|\s+|\t", u, maxsplit=1))
        if not u or u.startswith("#") or u.lower() in ("url", "urls"):
            continue
        if not re.match(r"^https?://", u, re.I):
            u = "https://" + u
        u = clean_url(u, getattr(args, "keep_wcmmode", False))
        if pdf or getattr(args, "source_pdf", ""):
            SOURCE_OF[u] = pdf or args.source_pdf
        if u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


def clean_url(u: str, keep: bool = False) -> str:
    """The URL without ?wcmmode=disabled (an AEM author switch the reader of the page does not need)."""
    if keep or "wcmmode" not in u.lower():
        return u
    s = urlsplit(u)
    q = "&".join(p for p in s.query.split("&") if p and p.split("=")[0].lower() != "wcmmode")
    return urlunsplit((s.scheme, s.netloc, s.path, q, s.fragment))


def issues_for(im: dict, kind: str, st: dict, source: bool = False) -> list[str]:
    """What is wrong with this picture: broken, upscaled / oversized against its original size, stretched, ..."""
    out = []
    code = st.get("status", "")
    if im.get("broken"):
        out.append("BROKEN: the browser could not draw it")
    if isinstance(code, int) and code >= 400:
        out.append(f"BROKEN: HTTP {code}")
    elif isinstance(code, str) and code.startswith("error"):
        out.append("BROKEN: no response (" + code[7:60] + ")")
    ct = (st.get("type") or "").lower()
    if isinstance(code, int) and code < 400 and ct and not ct.startswith("image/") and "octet-stream" not in ct and im["tag"] != "link":
        out.append(f"BROKEN: answers {ct}, not an image")
    if st.get("bytes") == "0":
        out.append("BROKEN: empty file")
    if im["attr"] not in ("currentSrc", "src") or im["tag"] != "img" or not im.get("natural"):
        return out
    try:
        nw, nh = (int(x) for x in im["natural"].split("x"))
        sw, sh = (int(x) for x in im["shown"].split("x"))
    except ValueError:
        return out
    svg = ".svg" in im["url"].lower().split("?")[0] or ct == "image/svg+xml"
    if nw and sw and not svg:
        if sw > nw * 1.05 or (nh and sh > nh * 1.05):
            out.append(f"UPSCALED: shown {sw}x{sh} but the original is {nw}x{nh} ({sw / nw:.1f}x - blurry / pixelated)")
        elif nw >= sw * 2 and nw - sw > 200 and not source:   # with a source PDF, the PDF decides what is oversized
            out.append(f"OVERSIZED: original {nw}x{nh} shown at {sw}x{sh} ({nw / sw:.1f}x larger than needed)")
        if nh and sh and abs((nw / nh) / (sw / sh) - 1) > 0.06:
            out.append(f"STRETCHED: shape changed - original {nw}x{nh} ({nw / nh:.2f}), shown {sw}x{sh} ({sw / sh:.2f})")
    b = st.get("bytes")
    if str(b).isdigit() and int(b) > 1_000_000:
        out.append(f"HEAVY FILE: {int(b) / 1e6:.1f} MB")
    if im.get("overflow"):
        out.append("OVERFLOWS: wider than its container or the window")
    return out


def page_key(u: str) -> str:
    s = urlsplit(u)
    return f"{s.scheme}://{s.netloc}{s.path}"


# ----------------------------------------------------------------------------------------------- browser
def nav_items(page, cfg_nav: str) -> list[dict]:
    """The left navigation's links, in order. Uses the repo's own detector when available."""
    try:
        from pdfval import site_nav
        ch = site_nav.read_chrome(page, {"nav": cfg_nav} if cfg_nav else {}, "") or {}
        items = [it for it in (ch.get("nav") or {}).get("items") or [] if it.get("href", "").startswith("http")]
        if items:
            return items
    except Exception:
        pass
    try:
        return page.evaluate(FALLBACK_NAV_JS)
    except Exception:
        return []


def open_page(page, url: str, timeout: int, wait_ms: int):
    resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    try:  # the page is ready when images/fonts are in and the DOM is quiet, bounded
        page.wait_for_load_state("load", timeout=min(timeout, 15000))
    except Exception:
        pass
    page.wait_for_timeout(wait_ms)
    try:
        page.evaluate(_SCROLL_JS, 500)  # lazy images load while scrolling; <details> opened
    except Exception:
        pass
    return resp


def sign_in(page, url: str, user: str, password: str, timeout: int, wait_ms: int) -> None:
    from pdfval import html_source
    html_source._open(page, url, user, password, timeout, wait_ms, lambda *a, **k: None)


def collect(page) -> list[dict]:
    rows = []
    for fr in page.frames:
        try:
            for r in fr.evaluate(COLLECT_JS):
                r["frame"] = "" if fr == page.main_frame else fr.url
                rows.append(r)
        except Exception:
            continue  # cross-origin / detached frame
    return rows


class StatusCache:
    """HTTP status of each distinct image URL, asked once (a GET, so the picture itself can be looked at:
    pixel size, black / blank, thumbnail for the source-PDF comparison)."""

    def __init__(self, ctx, timeout: int, analyse: bool = True):
        self.ctx, self.timeout, self.cache, self.analyse = ctx.request, timeout, {}, analyse

    def get(self, url: str) -> dict:
        if url.startswith(("data:", "blob:")):
            return {"status": "", "type": "", "bytes": "", "final": "", "a": None}
        if url in self.cache:
            return self.cache[url]
        res = {"status": "error", "type": "", "bytes": "", "final": "", "a": None}
        try:
            r = self.ctx.get(url, timeout=self.timeout, fail_on_status_code=False)
            body = r.body() if r.status < 400 else b""
            h = r.headers
            ctype = h.get("content-type", "").split(";")[0]
            res = {"status": r.status, "type": ctype, "bytes": str(len(body)) if r.status < 400 else h.get("content-length", ""),
                   "final": r.url if r.url != url else "", "a": None}
            if self.analyse and body and (ctype.startswith("image/") or "octet" in ctype):
                res["a"] = isc.analyse_bytes(body, ctype, url)
        except Exception as e:
            res["status"] = "error: " + str(e).splitlines()[0][:80]
        self.cache[url] = res
        return res


# ----------------------------------------------------------------------------------------------- run
HEAD = ["Start URL", "Page #", "Page", "Page URL", "Nav depth", "Region", "Element", "Attribute", "Written as", "Image URL (as written)",
        "Image URL (absolute)", "Kind", "Type", "Why", "Host", "Same host as page", "Descriptor", "Alt text", "Natural px", "Shown px",
        "Rendered OK", "HTTP status", "Content-Type", "Bytes", "Redirects to", "Frame", "Issues",
        "Source check", "Source picture px", "Source printed (css px)", "Source page", "Web file vs source", "Source note"]


_SRC_CACHE: dict = {}


def load_source(start: str, args):
    """The source PDF of a start URL (None when it has none or cannot be read) - read once."""
    path = SOURCE_OF.get(start) or args.source_pdf
    if not path:
        return None
    if path not in _SRC_CACHE:
        try:
            t = time.monotonic()
            _SRC_CACHE[path] = isc.SourcePdf(path)
            print(f"    source PDF: {Path(path).name} - {len(_SRC_CACHE[path].pics)} pictures ({time.monotonic() - t:.0f}s)", flush=True)
        except Exception as e:
            print(f"    cannot read the source PDF {path}: {str(e).splitlines()[0]}", flush=True)
            _SRC_CACHE[path] = None
    return _SRC_CACHE[path]


def audit(args) -> int:
    from playwright.sync_api import sync_playwright

    starts = read_urls(args)
    if not starts:
        print("No URLs given. Pass URLs, or --urls-file.", file=sys.stderr)
        return 2
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out) if args.out else PROJECT / "reports" / f"image-urls-{stamp}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    csv_path = out.with_suffix(".csv")
    rules = Rules(args.dynamic_pattern, args.static_pattern)
    password = os.environ.get(args.password_env, "") if args.password_env else (args.password or "")
    rows, pages = [], []
    csvf = csv_path.open("w", newline="", encoding="utf-8-sig")
    writer = csv.writer(csvf)
    writer.writerow(HEAD)
    t0 = time.monotonic()
    print(f"{len(starts)} start URL(s). Output: {out}", flush=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, ignore_https_errors=True,
                                  http_credentials={"username": args.user, "password": password} if args.user and password else None)
        page = ctx.new_page()
        status = None if args.no_check else StatusCache(ctx, args.timeout)
        try:
            for si, start in enumerate(starts, 1):
                print(f"\n=== [{si}/{len(starts)}] {start}", flush=True)
                try:
                    if args.user and si == 1:
                        sign_in(page, start, args.user, password, args.timeout, args.wait)
                    resp = open_page(page, start, args.timeout, args.wait)
                except Exception as e:
                    print(f"    cannot open: {str(e).splitlines()[0]}", flush=True)
                    pages.append(dict(start=start, n=1, title="", url=start, depth=0, http="", images=0, static=0, dynamic=0, inline=0,
                                      error=str(e).splitlines()[0][:200]))
                    continue
                queue = [{"href": start, "text": "(start page)", "depth": 0}]
                if not args.no_nav:
                    items = nav_items(page, args.nav)
                    queue += [it for it in items]
                    print(f"    left navigation: {len(items)} link(s)", flush=True)
                done, n = set(), 0
                while queue and (not args.max_pages or n < args.max_pages):
                    it = queue.pop(0)
                    href = clean_url(it["href"].split("#")[0], args.keep_wcmmode)
                    if not href or page_key(href) in done or urlsplit(href).netloc != urlsplit(start).netloc:
                        continue
                    done.add(page_key(href))
                    n += 1
                    err, http = "", ""
                    try:
                        if page_key(page.url) != page_key(href) or n == 1:
                            resp = open_page(page, href, args.timeout, args.wait)
                        http = resp.status if resp is not None else ""
                        if resp is not None and resp.status >= 400:
                            err = f"HTTP {resp.status}"
                        imgs = [] if err else collect(page)
                        if not args.no_nav and not err:  # a collapsed navigation shows more pages once a page is open
                            for nit in nav_items(page, args.nav):
                                if page_key(nit["href"]) not in done and all(page_key(nit["href"]) != page_key(q["href"]) for q in queue):
                                    queue.append(nit)
                        title = page.title()
                    except Exception as e:
                        imgs, title, err = [], "", str(e).splitlines()[0][:200]
                    cnt = Counter()
                    src_pdf = load_source(start, args) if status else None
                    for im in imgs:
                        if args.content_only and im["region"] != "Content":
                            continue
                        im["url"] = clean_url(im["url"], args.keep_wcmmode)
                        im["raw"] = clean_url(im["raw"], args.keep_wcmmode)
                        kind, typ, why = rules.classify(im["url"])
                        st = status.get(im["url"]) if status else {"status": "", "type": "", "bytes": "", "final": "", "a": None}
                        chk = {"verdict": "n/a", "note": "", "src_px": "", "src_css": "", "src_page": "", "ratio": ""}
                        if status and (im["attr"] in ("currentSrc", "src", "poster", "href") or im["tag"] == "css") and kind != "Inline":
                            shown = None
                            try:
                                shown = tuple(int(x) for x in im.get("shown", "").split("x")) if im.get("shown") else None
                            except ValueError:
                                pass
                            chk = isc.check(src_pdf, st.get("a"), shown, file_factor=args.oversize_factor, display_factor=args.display_factor)
                        found = issues_for(im, kind, st, source=src_pdf is not None)
                        if chk["verdict"] == "OVERSIZED":
                            found.append("OVERSIZED vs SOURCE: " + chk["note"])
                        elif chk["verdict"] in ("BLACKOUT", "DIFFERENT"):
                            found.append(chk["verdict"] + ": " + chk["note"])
                        host = urlsplit(im["url"]).netloc
                        row = [start, n, it.get("text") or title, clean_url(page.url, args.keep_wcmmode) if not err else href, it.get("depth", 0), im["region"], im["tag"],
                               im["attr"], written_as(im["raw"]), im["raw"][:300], im["url"][:500], kind, typ, why, host,
                               "yes" if host == urlsplit(page.url).netloc else ("n/a" if not host else "no"), im.get("descriptor", ""),
                               im.get("alt", ""), im.get("natural", ""), im.get("shown", ""),
                               "" if im.get("loaded", "") == "" else ("yes" if im["loaded"] else "NO"),
                               st["status"], st["type"], st["bytes"], st["final"], im.get("frame", ""),
                               "; ".join(found), chk["verdict"], chk["src_px"], chk["src_css"], chk["src_page"], chk["ratio"], chk["note"]]
                        rows.append(row)
                        writer.writerow(row)
                        cnt[kind] += 1
                        for iss in row[26].split("; "):
                            if iss:
                                cnt["!" + iss.split(":")[0]] += 1
                    csvf.flush()
                    pages.append(dict(start=start, n=n, title=it.get("text") or title, url=href, depth=it.get("depth", 0), http=http,
                                      images=sum(v for k, v in cnt.items() if not k.startswith('!')), static=cnt["Static"] + cnt["Static + cache-buster"], dynamic=cnt["Dynamic"],
                                      inline=cnt["Inline"], error=err,
                                      broken=cnt["!BROKEN"], src_bad=cnt["!OVERSIZED vs SOURCE"] + cnt["!BLACKOUT"] + cnt["!DIFFERENT"], sized=cnt["!UPSCALED"] + cnt["!OVERSIZED"] + cnt["!STRETCHED"] + cnt["!OVERFLOWS"]))
                    print(f"    [{n}{'/' + str(n + len(queue)) if queue else ''}] {(it.get('text') or title)[:48]:<48} "
                          f"{sum(v for k, v in cnt.items() if not k.startswith('!')):>3} images  static {cnt['Static'] + cnt['Static + cache-buster']:>3}  "
                          f"dynamic {cnt['Dynamic']:>3}  inline {cnt['Inline']:>2}  broken {cnt['!BROKEN']:>2}  size-issues "
                          f"{cnt['!UPSCALED'] + cnt['!OVERSIZED'] + cnt['!STRETCHED'] + cnt['!OVERFLOWS']:>2}"
                          + (f"  vs-source problems {cnt['!OVERSIZED vs SOURCE'] + cnt['!BLACKOUT'] + cnt['!DIFFERENT']:>2}" if src_pdf is not None else "")
                          + (f"  {err}" if err else ""), flush=True)
                    if args.delay:
                        time.sleep(args.delay / 1000)
        except KeyboardInterrupt:
            print("\nStopped - writing what was collected so far.", flush=True)
        finally:
            browser.close()
            csvf.close()
    write_xlsx(out, rows, pages, starts)
    kinds = Counter(r[11] for r in rows)
    print(f"\n{len(pages)} page(s), {len(rows)} image reference(s) in {time.monotonic() - t0:.0f}s: "
          + ", ".join(f"{k} {v}" for k, v in kinds.most_common()), flush=True)
    print(f"Excel: {out}\nCSV:   {csv_path}")
    return 0


# ----------------------------------------------------------------------------------------------- Excel
def write_xlsx(path: Path, rows: list[list], pages: list[dict], starts: list[str]) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    SRC_FAIL = ("OVERSIZED", "BLACKOUT", "DIFFERENT")
    NAVY = PatternFill("solid", fgColor="1F2A44")
    FILL = {"Static": "D7F0DB", "Static + cache-buster": "E4F3D6", "Dynamic": "FCEBC9", "Inline": "E1E6F0"}
    wb = Workbook()
    wb.remove(wb.active)

    def sheet(name, head, data, widths, kind_col=None):
        ws = wb.create_sheet(name)
        ws.append(head)
        for c in ws[1]:
            c.font, c.fill, c.alignment = Font(bold=True, color="FFFFFF"), NAVY, Alignment(wrap_text=True, vertical="center")
        for r in data:
            ws.append(r)
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(head))}{max(ws.max_row, 2)}"
        if len(head) > 27:   # the source check: a failure turns the whole row red, a pass the verdict green
            for r in range(2, ws.max_row + 1):
                v = ws.cell(r, 28).value
                if v in SRC_FAIL:
                    for c in ws[r]:
                        c.fill = PatternFill("solid", fgColor="FDE2E0")
                    ws.cell(r, 28).font = Font(bold=True, color="B42318")
                elif v == "PASS":
                    ws.cell(r, 28).fill = PatternFill("solid", fgColor="D7F0DB")
        if kind_col:
            for r in range(2, ws.max_row + 1):
                c = ws.cell(r, kind_col)
                if c.value in FILL:
                    c.fill = PatternFill("solid", fgColor=FILL[c.value])
                    c.font = Font(bold=True)
        return ws

    # Summary
    ws = wb.create_sheet("Summary")
    kinds = Counter(r[11] for r in rows)
    types = Counter((r[11], r[12]) for r in rows if r[11] == "Dynamic")
    ws.column_dimensions["A"].width = 46
    ws.column_dimensions["B"].width = 14
    ws.column_dimensions["C"].width = 14
    ws.column_dimensions["D"].width = 14
    ws.column_dimensions["E"].width = 14
    ws.column_dimensions["F"].width = 14
    ws["A1"], ws["A1"].font = "Image URL audit - static vs dynamic image URLs", Font(bold=True, size=15)
    lines = [("Generated", datetime.now().strftime("%Y-%m-%d %H:%M")), ("Start URLs", len(starts)), ("Pages visited", len(pages)),
             ("Pages that failed to load", sum(1 for p in pages if p["error"])), ("Image references", len(rows)),
             ("Unique image URLs", len({r[10] for r in rows})), ("", ""),
             ("Static", kinds["Static"]), ("Static + cache-buster", kinds["Static + cache-buster"]), ("Dynamic", kinds["Dynamic"]),
             ("Inline (data/blob)", kinds["Inline"]), ("", ""),
             ("Broken images", sum(1 for r in rows if "BROKEN" in r[26])),
             ("Upscaled (shown larger than the original)", sum(1 for r in rows if "UPSCALED" in r[26])),
             ("Oversized (original much larger than shown)", sum(1 for r in rows if "OVERSIZED" in r[26])),
             ("Stretched (shape changed)", sum(1 for r in rows if "STRETCHED" in r[26])),
             ("Overflowing its container / window", sum(1 for r in rows if "OVERFLOWS" in r[26])),
             ("Heavy files (> 1 MB)", sum(1 for r in rows if "HEAVY" in r[26])), ("", ""),
             ("Against the source PDF", ""), ("   Oversized (fix)", sum(1 for r in rows if r[27] == "OVERSIZED")),
             ("   Blackout (fix)", sum(1 for r in rows if r[27] == "BLACKOUT")),
             ("   Same size, looks different (fix)", sum(1 for r in rows if r[27] == "DIFFERENT")),
             ("   Pass", sum(1 for r in rows if r[27] == "PASS")), ("   Not found in the PDF", sum(1 for r in rows if r[27] == "NO MATCH")),
             ("", ""), ("Dynamic URLs by type", "")]
    r = 3
    for a, b in lines:
        ws.cell(r, 1, a).font = Font(bold=bool(a and b == ""))
        ws.cell(r, 2, b)
        r += 1
    for (k, t), n in types.most_common():
        ws.cell(r, 1, "   " + t)
        ws.cell(r, 2, n)
        r += 1
    r += 1
    for i, h in enumerate(["Start URL", "Pages", "Images", "Static", "Dynamic", "Inline"], 1):
        c = ws.cell(r, i, h)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), NAVY
    r += 1
    per = defaultdict(lambda: [0, 0, 0, 0, 0])
    for p in pages:
        v = per[p["start"]]
        v[0] += 1
        v[1] += p["images"]
        v[2] += p["static"]
        v[3] += p["dynamic"]
        v[4] += p["inline"]
    for s in starts:
        ws.cell(r, 1, s)
        for i, v in enumerate(per[s], 2):
            ws.cell(r, i, v)
        r += 1

    sheet("Pages", ["Start URL", "Page #", "Page (left-nav text)", "Page URL", "Nav depth", "HTTP", "Images", "Static", "Dynamic", "Inline", "Broken", "Size issues", "Source problems", "Error"],
          [[p["start"], p["n"], p["title"], p["url"], p["depth"], p["http"], p["images"], p["static"], p["dynamic"], p["inline"], p.get("broken", 0), p.get("sized", 0), p.get("src_bad", 0), p["error"]] for p in pages],
          [40, 7, 40, 60, 9, 7, 8, 8, 9, 8, 8, 10, 12, 40])
    widths = [30, 7, 32, 50, 8, 11, 12, 16, 15, 40, 60, 20, 22, 44, 26, 10, 9, 24, 11, 11, 10, 9, 18, 9, 30, 20, 70, 14, 16, 16, 9, 12, 60]
    if any(r[27] != "n/a" for r in rows):   # a source PDF was given: its verdicts come first
        for nm, vs in (("Source - oversized", ("OVERSIZED",)), ("Source - blackout & different", ("BLACKOUT", "DIFFERENT")),
                       ("Source - pass", ("PASS",)), ("Source - not in PDF", ("NO MATCH",))):
            sheet(nm, HEAD, [r for r in rows if r[27] in vs], widths, kind_col=12)
    iss = [r for r in rows if r[26]]
    sheet("Issues", HEAD, sorted(iss, key=lambda r: (r[26].split(":")[0], r[3])), widths, kind_col=12)
    sheet("Broken", HEAD, [r for r in iss if "BROKEN" in r[26]], widths, kind_col=12)
    sheet("Size problems", HEAD, [r for r in iss if any(k in r[26] for k in ("UPSCALED", "OVERSIZED", "STRETCHED", "OVERFLOWS", "HEAVY"))], widths, kind_col=12)
    sheet("Images", HEAD, rows, widths, kind_col=12)
    sheet("Dynamic URLs", HEAD, [r for r in rows if r[11] == "Dynamic"], widths, kind_col=12)
    uniq: dict[str, list] = {}
    for r in rows:
        u = uniq.setdefault(r[10], [r[10], r[11], r[12], r[13], r[21], r[22], 0, r[3], set()])
        u[6] += 1
        u[8].add(r[3])
    sheet("Unique URLs", ["Image URL", "Kind", "Type", "Why", "HTTP status", "Content-Type", "Used (times)", "First page", "Pages using it"],
          [u[:8] + [len(u[8])] for u in sorted(uniq.values(), key=lambda u: (u[1], -u[6]))], [80, 20, 22, 44, 9, 18, 10, 50, 10], kind_col=2)
    wb.save(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Find out whether the images of a web guide use static or dynamic URLs.")
    ap.add_argument("urls", nargs="*", help="start URL(s)")
    ap.add_argument("--urls-file", help="bulk list of start URLs: .txt (one per line), .csv or .xlsx (column 'url' or the first)")
    ap.add_argument("--no-nav", action="store_true", help="check only the URLs given, do not follow the left navigation")
    ap.add_argument("--nav", default="", help="CSS selector of the left navigation, when it is not found automatically")
    ap.add_argument("--max-pages", type=int, default=0, help="stop after N pages per start URL (0 = every page)")
    ap.add_argument("--content-only", action="store_true", help="ignore images in the navigation, header, footer and sidebar")
    ap.add_argument("--no-check", action="store_true", help="do not request each image URL (skips status, type and redirect)")
    ap.add_argument("--user", default="", help="site login (AEM author, ...)")
    ap.add_argument("--password", default="", help="site password (prefer --password-env)")
    ap.add_argument("--password-env", default="", help="name of an environment variable that holds the password")
    ap.add_argument("--dynamic-pattern", action="append", default=[], help="extra regex: a URL matching it is Dynamic (repeatable)")
    ap.add_argument("--static-pattern", action="append", default=[], help="extra regex: a URL matching it is Static (repeatable)")
    ap.add_argument("--timeout", type=int, default=45000, help="per page / request timeout in ms")
    ap.add_argument("--wait", type=int, default=800, help="extra wait after a page loads, in ms")
    ap.add_argument("--delay", type=int, default=0, help="pause between pages in ms (be gentle with a server)")
    ap.add_argument("--keep-wcmmode", action="store_true", help="keep ?wcmmode=disabled in URLs (removed by default)")
    ap.add_argument("--source-pdf", default="", help="the source (prod) PDF every start URL is cross-validated against; or 'URL | /path/x.pdf' per line")
    ap.add_argument("--oversize-factor", type=float, default=1.25, help="oversized when the web file has more than this x the source picture's pixels")
    ap.add_argument("--display-factor", type=float, default=1.5, help="oversized when the page shows a picture more than this x the size the source prints it")
    ap.add_argument("--headed", action="store_true", help="show the browser")
    ap.add_argument("--out", default="", help="output .xlsx (default reports/image-urls-<time>.xlsx; a .csv is written beside it)")
    return audit(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
