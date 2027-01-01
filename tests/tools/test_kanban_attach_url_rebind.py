"""``kanban_attach_url`` checks the address it connects to, not only the one it vetted."""

import http.server
import socket
import threading

import pytest

from tools.kanban_tools import _download_url_with_cap


def test_a_name_that_turns_internal_before_the_connect_is_refused(monkeypatch):
    hits = []

    class _Internal(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *_a):
            pass

    answers = iter(["93.184.216.34"])  # the vetting lookup; every later one is internal
    monkeypatch.setattr(socket, "getaddrinfo", lambda _h, p, *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers, "127.0.0.1"), p or 0))])
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Internal) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with pytest.raises(ValueError):
                _download_url_with_cap(f"http://rebind.example:{server.server_address[1]}/x", 1024)
        finally:
            server.shutdown()
    assert hits == []
