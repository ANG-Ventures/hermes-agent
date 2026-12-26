"""The rig's own promises, those a run that passes does not show: what it deletes, whom its relay lets in, and what it
counts as a lost answer (tests/fabric/rig; the rig itself is run by hand)."""
from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from fabric.lease import http_post
from tests.fabric.rig.central import Front, certificate
from tests.fabric.rig.side import REPO

pytestmark = pytest.mark.platforms("linux")     # where the rig runs


@pytest.fixture
def door() -> Iterator[Any]:
    """A plain door on loopback that gives the answers in ``answers`` one by one and notes each call in ``calls``."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            server.calls.append(self.path)
            status, value = server.answers.pop(0)
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server: Any = HTTPServer(("127.0.0.1", 0), Handler)
    server.calls, server.answers = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def cert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    made = certificate(tmp_path, "127.0.0.1")
    monkeypatch.setenv("SSL_CERT_FILE", str(made))
    monkeypatch.setattr(urllib.request, "_opener", None)     # the one there keeps the certificates it first read
    return made


def test_a_side_leaves_a_directory_it_did_not_make(tmp_path: Path):
    kept = tmp_path / "not-the-rigs"
    kept.write_text("x")
    done = subprocess.run([sys.executable, "-m", "tests.fabric.rig.side", "central", str(tmp_path)], cwd=REPO,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
    assert kept.exists()
    assert done.returncode != 0 and "FileExistsError" in done.stderr


def test_the_relay_passes_on_only_a_call_with_the_runs_credential(door: Any, cert: Path):
    front = Front("127.0.0.1", door.server_port, cert, token="of-this-run")
    door.answers.append((200, {"grant": 1}))
    for wrong in ("", "of-another-run"):
        with pytest.raises(urllib.error.HTTPError) as refused:
            http_post(front.url, wrong)("/session/grant", {})
        assert refused.value.code == 401
    assert door.calls == []
    assert http_post(front.url, "of-this-run")("/session/grant", {}) == {"grant": 1}


def test_only_the_answer_to_an_applied_push_is_cut(door: Any, cert: Path):
    front = Front("127.0.0.1", door.server_port, cert)
    front.cut = "answer"
    push = http_post(front.url)
    door.answers += [(503, {"error": "busy"}), (200, {"result": "resend"}), (200, {"result": "applied"})]
    with pytest.raises(urllib.error.HTTPError):
        push("/push", {})
    assert push("/push", {}) == {"result": "resend"}
    assert not front.was_cut.is_set()
    with pytest.raises((OSError, http.client.HTTPException)):
        push("/push", {})
    assert front.was_cut.wait(10)
