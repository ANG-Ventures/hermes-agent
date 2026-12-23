"""Loopback stand-in for the self-hosted mem0 REST API, shared by the two mem0 canaries.

It also answers ``/v1/chat/completions`` so the capture router's extraction bridges can point at it.
Everything it receives is kept, so a canary asserts on what reached the store.
"""

import http.server
import json
import ntpath
import posixpath
import threading
import time
from pathlib import Path


class FakeMem0:
    def __init__(self):
        self.rows: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []
        self.fail_adds = 0          # answer the next N POST /memories with 503
        self.extract = None         # text -> stored memory text for an extracted (infer) add
        self.completion = None      # request body -> assistant text for /v1/chat/completions
        store = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw or b"{}")
                path = self.path.partition("?")[0]
                # Logged before the row is stored: a test that waits for the row then finds its request in the log.
                store.requests.append((self.command, path, body))
                code, payload = store._answer(self.command, path, body)
                out = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = do_PUT = _serve

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()

    def _answer(self, method, path, body):
        if (method, path) == ("POST", "/memories"):
            if self.fail_adds:
                self.fail_adds -= 1
                return 503, {"detail": "store down"}
            text = body["messages"][0]["content"]
            if self.extract is not None:
                text = self.extract(text)
            row = {"id": f"m{len(self.rows)}", "memory": text, "metadata": body.get("metadata") or {},
                   "user_id": body.get("user_id"), "score": 0.9}
            self.rows.append(row)
            return 200, {"results": [row]}
        if (method, path) == ("POST", "/search"):
            want = body.get("filters") or {}
            hits = [r for r in self.rows if all(r["metadata"].get(k) == v for k, v in want.items())]
            return 200, {"results": hits[: int(body.get("top_k") or 10)]}
        if method == "PUT" and path.startswith("/memories/"):
            for row in self.rows:
                if row["id"] == path.rsplit("/", 1)[1]:
                    row["memory"] = body.get("text", row["memory"])
                    row["metadata"] = {**row["metadata"], **(body.get("metadata") or {})}
            return 200, {}
        if (method, path) == ("POST", "/v1/chat/completions") and self.completion is not None:
            return 200, {"choices": [{"message": {"content": self.completion(body)}}], "usage": {}}
        return 404, {"detail": f"unexpected {method} {path}"}

    def sent(self, method, path):
        return [b for m, p, b in list(self.requests) if (m, p) == (method, path)]


def wait_until(check, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return bool(check())


def write_home(home, monkeypatch, store_url, **mem0_json):
    """A Hermes home configured the way the fleet's are: memory.provider in config.yaml, the rest in mem0.json."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("memory:\n  provider: mem0\n", encoding="utf-8")
    (home / "mem0.json").write_text(json.dumps({
        "host": store_url, "admin_api_key": "canary-admin-key", "user_id": "canary", "agent_id": "canary-agent",
        "rerank": "off", "prefetch_relevance_floor": {"enabled": False}, **mem0_json}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    # The capture queue lives at ~/.hermes/state/mem0-capture, whatever HERMES_HOME says. "~" is HOME on POSIX
    # and USERPROFILE on Windows; redirect both, or a run there drains the operator's real queue.
    monkeypatch.setenv("HOME", str(home.parent))
    monkeypatch.setenv("USERPROFILE", str(home.parent))
    for flavour in (posixpath, ntpath):
        assert flavour.expanduser("~") == str(home.parent), f"{flavour.__name__}: ~ is not the temp home"
    for key in ("MEM0_API_KEY", "MEM0_HOST", "MEM0_ADMIN_API_KEY", "MEM0_USER_ID", "MEM0_AGENT_ID", "MEM0_CAPTURE",
                "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)


def assert_queue_in_temp_home(provider, home):
    """The capture queue file the provider really opened is the one under the temp home."""
    pipeline = getattr(provider, "_capture_pipeline", None)
    assert pipeline is not None, "the provider opened no capture queue"
    opened = Path(pipeline._queue.db_path)
    assert opened == home / "state" / "mem0-capture" / "capture_queue.db", f"capture queue outside the temp home: {opened}"
