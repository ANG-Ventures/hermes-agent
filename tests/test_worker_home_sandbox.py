"""The pool worker's live home is sandboxed like ~/.hermes (t_207f9afc).

Pool-host workers export HERMES_HOME=<account home>/.hermes-worker. The
session conftest honored it as a deliberate custom home, so a pytest run on
ci-box wrote the worker's real gateway_state.json (12-10 21:32 PT, run 108106).
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import _hermes_home_is_pool_worker_root, _hermes_home_needs_sandbox
from hermes_state_roots import account_home

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_PROBE_ENV = "HERMES_T207_WORKER_HOME_PROBE"
_PROBE_TEST = "tests/test_worker_home_sandbox.py::test_probe_session_home_is_sandboxed"
_STANDIN_ENV = "HERMES_T207_ACCOUNT_HOME_STANDIN"
_STANDIN_PLUGIN = "t207_account_home_standin"


def _worker_root() -> Path:
    home = account_home()
    if home is None:
        pytest.skip("no account home")
    return home / ".hermes-worker"


def test_predicate_real_and_custom_homes(tmp_path):
    worker = _worker_root()
    assert _hermes_home_needs_sandbox(str(worker))
    assert _hermes_home_needs_sandbox(str(worker.parent / ".hermes"))
    assert _hermes_home_needs_sandbox("")
    assert not _hermes_home_needs_sandbox(str(tmp_path))
    assert not _hermes_home_needs_sandbox(str(tmp_path / ".hermes-worker"))


def test_predicate_uses_runtime_home_expansion(monkeypatch):
    """Spellings the runtime expands to the worker root are the worker root (Prism 5e272850d6b8)."""
    worker = _worker_root()
    monkeypatch.setenv("HOME", str(worker.parent))
    for spelling in (
        "$HOME/.hermes-worker",
        " ~/.hermes-worker ",
        "${HOME}/.hermes-worker\n",
    ):
        assert _hermes_home_is_pool_worker_root(spelling), spelling
        assert _hermes_home_needs_sandbox(spelling), spelling
    assert _hermes_home_needs_sandbox("$HOME/.hermes")


def test_worker_root_falls_back_to_path_home(monkeypatch):
    """No account home: compare against Path.home(), never quietly answer "custom"."""
    import hermes_state_roots

    def _boom():
        raise RuntimeError("no passwd")

    monkeypatch.setattr(hermes_state_roots, "account_home", _boom)
    assert _hermes_home_is_pool_worker_root(str(Path.home() / ".hermes-worker"))
    monkeypatch.setattr(hermes_state_roots, "account_home", lambda: None)
    assert _hermes_home_is_pool_worker_root(str(Path.home() / ".hermes-worker"))


# The SESSION-level home (outside the per-test fixture's tmp home), read at
# collection: what a write that escapes a test's fixture lands in (run 108106).
_SESSION_HOME = os.environ.get("HERMES_HOME", "")


@pytest.mark.skipif(
    not os.environ.get(_PROBE_ENV), reason="run only by the subprocess below"
)
def test_probe_session_home_is_sandboxed(monkeypatch):
    from gateway import status

    worker = Path(os.environ[_PROBE_ENV]).resolve()
    home = Path(_SESSION_HOME).resolve()
    # Refuse before writing: at the old conftest this is the worker's live home.
    assert home != worker and not home.is_relative_to(worker), home
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert status.write_runtime_status(gateway_state="starting", wait_timeout=10)
    path = status._get_runtime_status_path().resolve()
    assert path.is_relative_to(home) and path.exists(), path
    print("PROBE_STATUS_PATH=" + str(path))


def _snapshot(root: Path) -> list:
    return sorted(
        (str(p.relative_to(root)), p.stat().st_mtime_ns) for p in root.rglob("*")
    )


@pytest.mark.skipif(sys.platform == "win32", reason="pool workers are POSIX")
def test_session_with_worker_home_writes_nothing_under_it(tmp_path):
    # A disposable account home holding an empty .hermes-worker: the child's
    # account_home() is pointed at it, so the real worker home (rewritten by a
    # live gateway every 30 s) is never scanned (Prism 844173222654).
    account = tmp_path / "account"
    worker = account / ".hermes-worker"
    worker.mkdir(parents=True)
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / f"{_STANDIN_PLUGIN}.py").write_text(
        "import os\nfrom pathlib import Path\nimport hermes_state_roots\n"
        f"hermes_state_roots.account_home = lambda: Path(os.environ[{_STANDIN_ENV!r}])\n"
    )
    before = _snapshot(worker)
    assert before == []

    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "HERMES_"))
    }
    env["PYTHONPATH"] = os.pathsep.join(
        [str(plugin_dir), str(PROJECT_ROOT)]
        + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    env.update(
        HERMES_HOME=str(worker), **{_PROBE_ENV: str(worker), _STANDIN_ENV: str(account)}
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-s",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-p",
            _STANDIN_PLUGIN,
            _PROBE_TEST,
        ],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert "1 passed" in out, out[-4000:]
    status_line = [l for l in out.splitlines() if "PROBE_STATUS_PATH=" in l]
    assert status_line, out[-4000:]
    probe_path = Path(status_line[0].split("PROBE_STATUS_PATH=", 1)[1].strip())
    assert not probe_path.is_relative_to(worker.resolve()), probe_path
    assert _snapshot(worker) == before
