"""Local drag-and-drop image converter: python server.py  (opens http://127.0.0.1:8765)."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import converter

HOST, PORT = "127.0.0.1", int(os.environ.get("PORT", 8765))
OUT = Path(os.environ.get("CONVERTED_DIR", Path.home() / "Desktop" / "Converted JPG"))
PAGE = (Path(__file__).resolve().parent / "index.html").read_bytes()
LOCK = threading.Lock()


def safe(name: str) -> str:
    name = re.sub(r"[^\w.\- ()]", "_", Path(unquote(name)).name)
    return name or "image"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/status":
            return self._json(200, {"ghostscript": bool(converter.ghostscript()), "out": str(OUT),
                                    "types": sorted(converter.SUPPORTED)})
        if u.path.startswith("/files/"):
            f = OUT / safe(u.path[7:])
            if f.is_file():
                return self._send(200, f.read_bytes(), "image/jpeg",
                                  {"Content-Disposition": f'attachment; filename="{f.name}"'})
        if u.path == "/zip":
            names = [safe(n) for n in parse_qs(u.query).get("n", [""])[0].split("|") if n]
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                for n in names:
                    if (OUT / n).is_file():
                        z.write(OUT / n, n)
            return self._send(200, buf.getvalue(), "application/zip",
                              {"Content-Disposition": 'attachment; filename="converted-jpg.zip"'})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/open":
            OUT.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["open", str(OUT)] if sys.platform == "darwin" else ["xdg-open", str(OUT)])
            return self._json(200, {"ok": True})
        if u.path != "/convert":
            return self._json(404, {"error": "not found"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        name = safe(q.get("name", "image"))
        n, tmp = int(self.headers.get("Content-Length", 0)), None
        try:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td) / name
                with open(tmp, "wb") as f:  # streamed: a large TIFF never sits in memory twice
                    left = n
                    while left:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                with LOCK:  # names are claimed one file at a time
                    res = converter.convert(tmp, OUT, dpi=int(q.get("dpi", 300)), quality=int(q.get("quality", 95)),
                                            resample=q.get("mode", "resample") == "resample",
                                            all_pages=q.get("pages", "first") == "all",
                                            assume_dpi=int(q.get("assume", 0)))
            self._json(200, {"files": res})
        except converter.ConvertError as e:
            self._json(422, {"error": str(e)})
        except Exception as e:
            self._json(500, {"error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((HOST, PORT), H)
    url = f"http://{HOST}:{PORT}"
    print(f"Image converter running at {url}\nConverted JPGs are saved in: {OUT}\nPress Ctrl+C to stop.")
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
