"""What the test_search_refused*.py files share: the lanes, a search, and the refused places written out.

Not a test file: it holds no tests. CI's test selection (scripts/ci/test_impact.py) follows the imports at the top of
helpers and of test files alike.
Every file that imports this one carries ``pytestmark = pytest.mark.platforms("linux", "macos")``. That text is
also why a pull request that changes only this file runs the macOS lane (scripts/ci/classify_changes.py).
"""

import json
from pathlib import Path

import pytest

from terminal_backends.local import LocalEnvironment
from tools.builtin.files import tool as file_tool
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.tool import search_tool
from tools.terminal_tool import record_session_cwd

LANES = ["native", "shell", "grep"]


@pytest.fixture(params=LANES)
def lane(request):
    return request.param


@pytest.fixture
def ops(tmp_path, monkeypatch, lane):
    """The file operations a search in ``lane`` uses, with ``tmp_path/home`` as the Hermes home."""
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)))
    if not ops.shell.has_command("grep" if lane == "grep" else "rg"):
        pytest.skip("search engine not installed")
    if lane == "grep":
        real = ops.shell.has_command
        monkeypatch.setattr(ops.shell, "has_command", lambda cmd, cwd=None: cmd != "rg" and real(cmd, cwd))
    monkeypatch.setattr(file_tool, "_get_file_ops", lambda task_id="default": ops)
    return ops


@pytest.fixture
def refused_rows(monkeypatch):
    """The refused paths an engine printed, which it should never have read."""
    rows = []
    real = file_tool._search_call

    def spy(task_id, ran_in):
        call = real(task_id, ran_in)
        checked = call.refused
        call.refused = lambda path: checked(path) and (rows.append(path) or True)
        return call

    monkeypatch.setattr(file_tool, "_search_call", spy)
    return rows


def _write(path: Path, text: str = "needle\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


_calls = iter(range(10**9))


def _search(path, cwd=None, **options) -> dict:
    """One reply, without the order a parallel engine happens to print in."""
    task = f"t-refused-{next(_calls)}"
    if cwd is not None:
        record_session_cwd(task, str(cwd))
    reply = json.loads(search_tool(pattern=options.pop("pattern", "needle"), path=str(path), task_id=task, **options))
    for key in ("matches", "files"):
        if key in reply:
            reply[key] = sorted(map(str, reply[key]))
    if "matches_text" in reply:
        reply["matches_text"] = sorted(reply["matches_text"].splitlines())
    return reply


_FILES = [
    "auth.json", "auth.json.corrupt", "auth.lock", ".anthropic_oauth.json", ".env", ".op.env", "webhook_subscriptions.json",
    "auth/google_oauth.json", "bws_cache.json", "bws_cache.enc.json", "op_cache.json", "photon-sidecar.json", "cache/bws_cache.json",
    "cache/bws_cache.enc.json", "cache/op_cache.json", "runtime/photon-sidecar.json", "proxy_token", "google_token.json",
    "google_client_secret.json", "google_oauth_pending.json"]
_TREES = [
    "skills/.hub", "mcp-tokens", "browser-profile", "vault", "webapp", "pairing", "platforms/pairing", "whatsapp/session",
    "platforms/whatsapp/session", "matrix/store", "platforms/matrix/store", "backend_migration"]
