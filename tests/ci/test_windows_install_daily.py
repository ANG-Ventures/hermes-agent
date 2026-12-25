"""windows-install-daily.yml: when it runs, and which reds page (operator ruling, t_aca4466c).

A daily red pages when a test failed, or when the previous daily run was red too. One red on
GitHub's side (a download, a 5xx, a setup that never reached a test) must not page.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.ci import _gha_expr as gha

yaml = pytest.importorskip("hermes_yaml")

_REPO = Path(__file__).resolve().parents[2]
_WORKFLOW = yaml.safe_load((_REPO / ".github/workflows/windows-install-daily.yml").read_text(encoding="utf-8"))
_JOBS = _WORKFLOW["jobs"]
_RUN = "900"
_JOURNEYS = "Run Windows install + update E2E"
_NODE = "tests/e2e/core/windows_update/test_fresh_install_update.py::test_turn_after_update"
_STAMP = "2026-12-25T11:43:46.6545285Z "


def test_the_schedule_is_daily_and_in_the_quiet_hours():
    on = _WORKFLOW.get("on") or _WORKFLOW.get(True)
    assert set(on) == {"schedule", "workflow_dispatch"}
    (entry,) = on["schedule"]
    minute, hour, *days = entry["cron"].split()
    assert days == ["*", "*", "*"] and minute.isdigit()
    # 03:00-05:00 Pacific in both PST (UTC-8) and PDT (UTC-7).
    assert all(3 <= int(hour) - offset < 5 for offset in (8, 7))


def test_the_scheduled_legs_are_the_ones_main_runs_no_longer_start():
    assert _JOBS["install-update"]["uses"] == "./.github/workflows/windows-install-update-e2e.yml"
    assert _JOBS["install-ps1"]["uses"] == "./.github/workflows/bootstrap-installer.yml"
    assert _JOBS["install-ps1"]["with"] == {"posix": False}
    called = yaml.safe_load((_REPO / ".github/workflows/bootstrap-installer.yml").read_text(encoding="utf-8"))
    assert called["jobs"]["posix"]["if"] == "inputs.posix"


@pytest.mark.parametrize("event,repo_vars,runs", [
    ("schedule", {}, True),
    ("schedule", {"CI_WINDOWS_INSTALL_E2E": "every-run"}, False),  # rollback: main runs carry the legs
    ("workflow_dispatch", {"CI_WINDOWS_INSTALL_E2E": "every-run"}, True),
    ("schedule", {"CI_HOSTED_OS_JOBS": "off"}, False),  # the private mirror has no hosted Windows
])
def test_when_the_legs_run(event, repo_vars, runs):
    ctx = {"github": {"event_name": event}, "vars": repo_vars}
    for job in ("install-update", "install-ps1"):
        assert gha.condition(_JOBS[job]["if"], ctx) is runs


def _job(ident: int, step: str, name: str = "leg") -> dict:
    return {"id": ident, "name": name, "conclusion": "failure",
            "steps": [{"name": "Set up job", "conclusion": "success"}, {"name": step, "conclusion": "failure"}]}


def _page(tmp_path, *, jobs, logs=None, previous=(), secret="s3cret"):
    """Run the step against a fake API; returns (process, the pages it sent)."""
    logs = logs or {}
    pages: list[tuple[dict, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code, body=b""):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("/actions/", 1)[1]
            if path.startswith(f"runs/{_RUN}/jobs") and jobs is not None:
                self._reply(200, json.dumps({"jobs": jobs}).encode())
            elif path.startswith("jobs/") and int(path.split("/")[1]) in logs:
                self._reply(200, logs[int(path.split("/")[1])].encode())
            elif path.startswith("workflows/windows-install-daily.yml/runs?") and previous is not None:
                rows = [{"id": 800 - i, "conclusion": c} for i, c in enumerate(previous)]
                self._reply(200, json.dumps({"workflow_runs": rows}).encode())
            else:
                self._reply(404)

        def do_POST(self):
            pages.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
            self._reply(202)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    (step,) = _JOBS["alert"]["steps"]
    body = step["run"]
    code = textwrap.dedent(body[body.index("<<'PY'\n") + len("<<'PY'\n"):body.rindex("PY")])
    # The retries' backoff is not what is under test.
    code = code.replace("time.sleep(5 * attempt)", "time.sleep(0)")
    script = tmp_path / "decide.py"
    script.write_text(code, encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""), "GH_TOKEN": "t", "CI_FAIL_WEBHOOK_SECRET": secret,
        "WEBHOOK_URL": f"{base}/hook", "GITHUB_API_URL": base, "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": _RUN, "GITHUB_WORKFLOW": _WORKFLOW["name"],
        "GITHUB_REF_NAME": "main", "GITHUB_SHA": "abc", "PYTHONIOENCODING": "utf-8",
    }
    try:
        done = subprocess.run([sys.executable, str(script)], env=env, cwd=tmp_path, capture_output=True,
                              text=True, encoding="utf-8", timeout=60, check=False)
    finally:
        server.shutdown()
        server.server_close()
    return done, pages


def _summary(pages) -> str:
    ((_, body),) = pages
    return json.loads(body)["workflow"]


# Lines of the reds of 2026-11-30 .. 2026-12-25.
_DOWNLOAD = (f"{_STAMP}  x ripgrep: install failed: download failed from https://github.com/x.zip: "
             f"HTTP Error 618: jwt:expired\n{_STAMP}FAILED {_NODE} - RuntimeError: journey step 'update' failed: x\n")
_NEVER_RAN = f"{_STAMP}FAILED {_NODE} - RuntimeError: journey step 'turn_after_update' never ran\n"
_KILLED = f"{_STAMP}tests/e2e/core/windows_update/test_crash_cells.py killed at 3600s\n"
_TEST_RED = f"{_STAMP}FAILED {_NODE} - AssertionError: premise: the update did not complete (rc=1)\n"

_GITHUB_SIDE = {
    "checkout 503": ([_job(1, "Checkout code")], {}),
    "setup": ([_job(1, "Set up locked Python and test dependencies")], {}),
    "expired download": ([_job(1, _JOURNEYS)], {1: _DOWNLOAD}),
    "install stopped before the tests": ([_job(1, _JOURNEYS)], {1: _NEVER_RAN}),
    "file killed at its limit": ([_job(1, _JOURNEYS)], {1: _KILLED}),
    "job timeout": ([{"id": 1, "name": "leg", "conclusion": "cancelled", "steps": []}], {}),
}


@pytest.mark.parametrize("case", _GITHUB_SIDE)
@pytest.mark.parametrize("previous", [(), ("success",), ("skipped", "success", "failure")])
def test_one_red_on_githubs_side_does_not_page(tmp_path, case, previous):
    jobs, logs = _GITHUB_SIDE[case]
    done, pages = _page(tmp_path, jobs=jobs, logs=logs, previous=previous)
    assert done.returncode == 0, done.stderr
    assert pages == []


@pytest.mark.parametrize("case", _GITHUB_SIDE)
@pytest.mark.parametrize("previous", [("failure",), ("skipped", "failure"), ("cancelled",)])
def test_the_second_red_in_a_row_pages(tmp_path, case, previous):
    jobs, logs = _GITHUB_SIDE[case]
    done, pages = _page(tmp_path, jobs=jobs, logs=logs, previous=previous)
    assert done.returncode == 0, done.stderr
    assert "red two days in a row" in _summary(pages)


@pytest.mark.parametrize("jobs,logs,named", [
    ([_job(1, _JOURNEYS)], {1: _TEST_RED}, _NODE),
    ([_job(1, _JOURNEYS)], {1: _NEVER_RAN + _TEST_RED}, _NODE),
    # A download red in one leg does not hide a failed test in another.
    ([_job(1, _JOURNEYS), _job(2, _JOURNEYS)], {1: _DOWNLOAD, 2: _TEST_RED}, _NODE),
    ([_job(1, "Protocol version + stage manifest (pwsh 7)", "install.ps1")], {}, "Protocol version"),
    ([_job(1, "Every crash cell ran")], {}, "Every crash cell ran"),
])
def test_a_failed_test_pages_on_the_first_red(tmp_path, jobs, logs, named):
    done, pages = _page(tmp_path, jobs=jobs, logs=logs, previous=("success",))
    assert done.returncode == 0, done.stderr
    assert named in _summary(pages)


@pytest.mark.parametrize("jobs,previous", [
    (None, ("success",)),
    ([_job(1, _JOURNEYS)], ("success",)),  # no log served
    ([_job(1, "Checkout code")], None),
])
def test_what_it_cannot_read_pages(tmp_path, jobs, previous):
    done, pages = _page(tmp_path, jobs=jobs, previous=previous)
    assert done.returncode == 0, done.stderr
    assert len(pages) == 1


def test_the_page_is_signed_as_the_receiver_checks_it(tmp_path):
    _, pages = _page(tmp_path, jobs=[_job(1, _JOURNEYS)], logs={1: _TEST_RED})
    ((headers, body),) = pages
    signed = f"{headers['X-Webhook-Timestamp']}.".encode() + body
    assert headers["X-Webhook-Signature-V2"] == hmac.new(b"s3cret", signed, hashlib.sha256).hexdigest()
    assert headers["X-Github-Event"] == json.loads(body)["event_type"] == "ci_failure"
    assert json.loads(body)["run_url"] == f"https://github.com/o/r/actions/runs/{_RUN}"


def test_a_missing_secret_turns_the_job_red(tmp_path):
    done, pages = _page(tmp_path, jobs=[_job(1, _JOURNEYS)], logs={1: _TEST_RED}, secret="")
    assert done.returncode != 0 and pages == []
    assert "CI_FAIL_WEBHOOK_SECRET is not set" in done.stderr
