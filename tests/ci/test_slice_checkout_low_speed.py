"""The env of the test jobs' checkouts drops a stuck fetch, and leaves a healthy one alone."""

import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _checkout_env(job):
    jobs = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())["jobs"]
    step = next(s for s in jobs[job]["steps"] if s.get("name") == "Checkout code")
    return step.get("env", {})


def _git_env(**overlay):
    """The caller's env without its Git settings, Git config files or proxies."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and not k.lower().endswith("_proxy")}
    return {**clean, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **overlay}


def _git(cwd, *args, **kwargs):
    return subprocess.run(
        ["git", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, check=True, env=_git_env(), **kwargs
    ).stdout


@pytest.fixture
def remote(tmp_path):
    """Smart-HTTP remote; the first `stalls` pack replies stop after half their bytes."""
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q")
    (src / "file").write_bytes(os.urandom(200_000))
    _git(src, "add", "file")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _upload_pack(self, *args, body=b""):
            return subprocess.run(
                ["git", "upload-pack", "--stateless-rpc", *args, str(src)],
                input=body,
                capture_output=True,
                check=True,
                env=_git_env(GIT_PROTOCOL="version=2"),
            ).stdout

        def _start(self, kind, length):
            self.send_response(200)
            self.send_header("Content-Type", f"application/x-git-upload-pack-{kind}")
            self.send_header("Content-Length", str(length))
            self.end_headers()

        def do_GET(self):
            out = b"001e# service=git-upload-pack\n0000" + self._upload_pack("--advertise-refs")
            self._start("advertisement", len(out))
            self.wfile.write(out)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            out = self._upload_pack(body=body)
            self._start("result", len(out))
            if b"command=fetch" not in body:
                self.wfile.write(out)
                return
            server.fetches += 1
            if server.fetches > server.stalls:
                self.wfile.write(out)
                return
            self.wfile.write(out[: len(out) // 2])
            self.wfile.flush()
            done.wait(30)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.fetches = server.stalls = 0
    server.sha = _git(src, "rev-parse", "HEAD", text=True).strip()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    done.set()
    server.shutdown()
    server.server_close()


def _fetch(tmp_path, remote):
    env = _checkout_env("test")
    assert (env.get("GIT_HTTP_LOW_SPEED_LIMIT"), env.get("GIT_HTTP_LOW_SPEED_TIME")) == ("1000000", "60")
    env = {**env, "GIT_HTTP_LOW_SPEED_TIME": "2"}  # the window, shortened for the test
    dest = tmp_path / "dest"
    if not dest.exists():
        dest.mkdir()
        _git(dest, "init", "-q")
    url = f"http://127.0.0.1:{remote.server_port}/repo"
    refspec = f"+{remote.sha}:refs/remotes/pull/1/merge"
    return dest, subprocess.run(
        ["git", "-c", "protocol.version=2", "fetch", "--no-tags", "--depth=1", url, refspec],
        cwd=dest,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        env=_git_env(**env),
    )


def test_stuck_fetch_fails_and_the_next_try_gets_the_exact_commit(tmp_path, remote):
    remote.stalls = 1
    _, stuck = _fetch(tmp_path, remote)
    assert stuck.returncode != 0
    assert "too slow" in stuck.stderr
    dest, retry = _fetch(tmp_path, remote)
    assert retry.returncode == 0, retry.stderr
    assert _git(dest, "rev-parse", "refs/remotes/pull/1/merge", text=True).strip() == remote.sha


def test_healthy_fetch_is_not_dropped(tmp_path, remote):
    dest, result = _fetch(tmp_path, remote)
    assert result.returncode == 0, result.stderr
    assert remote.fetches == 1
    assert _git(dest, "rev-parse", "refs/remotes/pull/1/merge", text=True).strip() == remote.sha


@pytest.mark.parametrize("job", ["ptb-tests", "messaging-tests"])
def test_other_shallow_checkouts_use_the_env_proven_here(job):
    assert _checkout_env(job) == _checkout_env("test")
