import functools, http.server, os, sys, threading
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SITE = os.path.join(os.path.dirname(__file__), "fixtures", "site")

# Local fixture traffic must never go through an HTTP proxy configured in the environment.
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
os.environ.setdefault("USE_PLAYWRIGHT", "0")


class _Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/cart", "/calendar") or path.startswith("/wp-admin"):
            self.server.trap_hits += 1
        if path == "/sitemap.xml":
            with open(os.path.join(SITE, "sitemap.xml"), encoding="utf-8") as f:
                body = f.read().replace("PLACEHOLDER", f"http://127.0.0.1:{self.server.server_port}").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/private/"):
            self.server.private_hits += 1
        if path == "/calendar":
            body = b"<html><head><title>Calendar</title></head><body><p>Calendar view with dates and many other pages listed here.</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        return super().do_GET()

    def guess_type(self, path):
        if str(path).endswith(".docx"):
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        return super().guess_type(path)


@pytest.fixture(scope="session")
def site():
    handler = functools.partial(_Handler, directory=SITE)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.trap_hits = 0
    srv.private_hits = 0
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    srv.base = f"http://127.0.0.1:{srv.server_port}"
    yield srv
    srv.shutdown()


@pytest.fixture()
def rags_dir(tmp_path, monkeypatch):
    from ragbuilder import store
    monkeypatch.setattr(store, "RAGS_DIR", str(tmp_path))
    store._BOT_FILES.clear()
    store._MIGRATED.clear()
    return tmp_path
