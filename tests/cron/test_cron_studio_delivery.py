"""A pool host's cron deliveries go through the Studio's notifier (cron/fork_ext/studio_delivery.py, t_087e291a).

Drives the real ``_deliver_result``; the fleet's ``scripts/pool-notify.py`` is a stand-in with the same contract:
``--cron-delivery``, the request as JSON on stdin, exit 0 = the Studio took the line.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cron import scheduler
from cron.scheduler import _deliver_result
from gateway.config import Platform

ALERTS = "1480528231286181948"
SENDER = r"""import json, pathlib, sys
here = pathlib.Path(__file__).parent
assert sys.argv[1:] == ["--cron-delivery"]
with open(here / "asked.jsonl", "a") as f:
    f.write(json.dumps(json.load(sys.stdin)) + "\n")
if (here / "studio-dark").exists():
    sys.exit("ssh: connect to host studio port 22: No route to host")
print("posted")
"""


@pytest.fixture
def pool(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    (scripts / "lib").mkdir(parents=True)
    # the audience gates would file here, on this computer, where nobody reads
    (scripts / "lib" / "agent_inbox.py").write_text("raise RuntimeError('the local gate was asked')", encoding="utf-8")
    (scripts / "pool-notify.py").write_text(SENDER, encoding="utf-8")
    monkeypatch.setattr(scheduler, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_CRON_DELIVERY_COMMAND", str(scripts / "pool-notify.py"))
    return scripts


def deliver(content, *, success=True, configured=False, **row):
    cfg = MagicMock(platforms={Platform.DISCORD: MagicMock(enabled=True)} if configured else {})
    job = {"id": "abc", "name": "disk-watch", "no_agent": True, "script": "x.py", "deliver": f"discord:{ALERTS}", **row}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("gateway.outbound.send._send_to_platform", new=AsyncMock(return_value={"success": True})) as send:
        return _deliver_result(job, content, success=success), send, job


def asked(scripts):
    path = scripts / "asked.jsonl"
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_the_studio_gets_the_line_with_what_it_needs_to_route_it(pool):
    error, send, _job = deliver("disk is full", success=False, audience="human")
    assert error is None
    send.assert_not_called()
    (ask,) = asked(pool)
    assert {k: ask[k] for k in ("id", "name", "audience", "success", "platform", "chat_id", "thread_id", "text")} == {
        "id": "abc", "name": "disk-watch", "audience": "human", "success": False, "platform": "discord",
        "chat_id": ALERTS, "thread_id": None, "text": "disk is full"}
    assert "disk is full" in ask["posted"] and "job abc" in ask["posted"]


def test_a_line_the_studio_did_not_take_is_this_runs_delivery_error(pool):
    (pool / "studio-dark").touch()
    error, _send, _job = deliver("disk is full")
    assert "did not take the line" in error and "No route to host" in error


def test_an_attachment_is_an_error_not_a_dropped_file(pool, tmp_path):
    picture = tmp_path / "a.png"
    picture.write_bytes(b"x")
    error, _send, _job = deliver(f"look\nMEDIA:{picture}")
    assert "attachments" in error and asked(pool) == []


def test_an_enabled_platform_block_without_a_token_does_not_keep_the_line_here(pool):
    error, send, _job = deliver("disk is full", configured=True)
    assert error is None and len(asked(pool)) == 1
    send.assert_not_called()


def test_a_scheduler_not_told_so_never_looks_for_the_sender(pool, monkeypatch):
    """The Studio's own fleet root holds the same script."""
    monkeypatch.delenv("HERMES_CRON_DELIVERY_COMMAND")
    (pool / "lib" / "agent_inbox.py").unlink()
    error, send, _job = deliver("disk is full", configured=True)
    assert error is None and send.call_count == 1
    error, _send, _job = deliver("disk is full")
    assert "not configured" in error and asked(pool) == []


@pytest.mark.parametrize("sender, says", [("pool-notify.py", "not an absolute path"), ("/nonexistent/x.py", "did not take the line")])
def test_a_wrong_setting_is_an_error(pool, monkeypatch, sender, says):
    monkeypatch.setenv("HERMES_CRON_DELIVERY_COMMAND", sender)
    assert says in deliver("disk is full")[0]
