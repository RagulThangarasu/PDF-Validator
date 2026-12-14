import threading, http.server, socketserver, sys, csv
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import image_url_audit as A

R = A.Rules()
@pytest.mark.parametrize("url,kind", [
    ("https://h/content/dam/x/a.png", "Static"),
    ("https://h/etc.clientlibs/x/logo.svg", "Static"),
    ("https://h/a.png?v=3", "Static + cache-buster"),
    ("https://h/a.png?width=300", "Dynamic"),
    ("https://h/a.png?foo=1", "Dynamic"),
    ("https://h/is/image/benq/a?wid=200", "Dynamic"),
    ("https://s7.scene7.com/x/a.png", "Dynamic"),
    ("https://h/content/x/_jcr_content/root/img.coreimg.png/1.png", "Dynamic"),
    ("https://h/bin/img?id=1", "Dynamic"),
    ("https://h/img.php?id=1", "Dynamic"),
    ("https://h/media/12345", "Dynamic"),
    ("data:image/png;base64,AAAA", "Inline"),
])
def test_classify(url, kind):
    assert R.classify(url)[0] == kind

def test_custom_patterns():
    assert A.Rules(dynamic=["/render/"]).classify("https://h/render/a.png")[0] == "Dynamic"
    assert A.Rules(static=["^https://cdn"]).classify("https://cdn/x?y=1")[0] == "Static"

def test_written_as():
    assert A.written_as("//h/a.png") == "protocol-relative"
    assert A.written_as("/a.png") == "root-relative"
    assert A.written_as("a.png") == "relative"
    assert A.written_as("https://h/a.png") == "absolute"

PAGES = {
 "/g/index.html": '<nav><a href="/g/a.html">Page A</a><a href="/g/b.html">Page B</a></nav><h1>Home</h1><img src="/content/dam/home.png">',
 "/g/a.html": '<nav><a href="/g/a.html">Page A</a><a href="/g/b.html">Page B</a></nav><img src="/is/image/x/a?wid=300" srcset="/is/image/x/a?wid=300,fmt=png 1x, /content/dam/a2.png 2x"><img data-src="/content/dam/lazy.jpg" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">',
 "/g/b.html": '<nav><a href="/g/a.html">Page A</a><a href="/g/b.html">Page B</a></nav><div style="background-image:url(/static/bg.png?v=2);height:20px"></div>',
}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        p = self.path.split("?")[0]
        if p in PAGES:
            body, ct = PAGES[p].encode(), "text/html"
        else:
            body, ct = b"\x89PNG\r\n\x1a\n", "image/png"
        self.send_response(200); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(body))); self.end_headers()
        if self.command == "GET": self.wfile.write(body)
    do_HEAD = do_GET
    def log_message(self, *a): pass

def test_end_to_end(tmp_path):
    pytest.importorskip("playwright")
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H); srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    out = tmp_path / "r.xlsx"
    try:
        A.main([f"http://127.0.0.1:{srv.server_address[1]}/g/index.html", "--out", str(out), "--wait", "100"])
    finally:
        srv.shutdown()
    rows = list(csv.DictReader(open(out.with_suffix(".csv"), encoding="utf-8-sig")))
    pages = {r["Page URL"].rsplit("/", 1)[-1] for r in rows}
    assert {"index.html", "a.html", "b.html"} <= pages
    by = {r["Image URL (as written)"]: r["Kind"] for r in rows}
    kind = lambda suf: {k for u, k in by.items() if u.endswith(suf)}
    assert kind("/content/dam/home.png") == {"Static"}
    assert kind("/is/image/x/a?wid=300") == {"Dynamic"}
    assert kind("/content/dam/lazy.jpg") == {"Static"}
    assert [k for u, k in by.items() if u.endswith("/static/bg.png?v=2")] == ["Static + cache-buster"]
    assert any(k == "Inline" for k in by.values())
    assert any("fmt=png" in u for u in by)  # comma inside a srcset URL kept whole
    assert out.exists()

def test_wcmmode_removed():
    assert A.clean_url("https://h/a.html?wcmmode=disabled") == "https://h/a.html"
    assert A.clean_url("https://h/a.html?x=1&WCMMODE=disabled&y=2") == "https://h/a.html?x=1&y=2"
    assert A.clean_url("https://h/a.html?wcmmode=disabled", keep=True).endswith("wcmmode=disabled")

def _im(**k):
    d = dict(tag="img", attr="currentSrc", url="https://h/a.png", natural="400x200", shown="400x200")
    d.update(k); return d
def test_issues():
    ok = {"status": 200, "type": "image/png", "bytes": "1000"}
    assert A.issues_for(_im(), "Static", ok) == []
    assert "UPSCALED" in A.issues_for(_im(shown="800x400"), "Static", ok)[0]
    assert "OVERSIZED" in A.issues_for(_im(natural="2000x1000", shown="400x200"), "Static", ok)[0]
    assert "STRETCHED" in "; ".join(A.issues_for(_im(natural="800x400", shown="300x300"), "Static", ok))
    assert "BROKEN" in A.issues_for(_im(broken=True), "Static", ok)[0]
    assert "BROKEN: HTTP 404" in A.issues_for(_im(), "Static", {**ok, "status": 404})[0]
    assert "not an image" in A.issues_for(_im(), "Static", {**ok, "type": "text/html"})[0]
