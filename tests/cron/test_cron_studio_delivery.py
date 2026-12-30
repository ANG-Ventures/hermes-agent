"""A pool host's cron deliveries go through the Studio's notifier (cron/fork_ext/studio_delivery.py, t_087e291a).

Drives the real ``_deliver_result``; the fleet's ``scripts/pool-notify.py`` is a stand-in with the same contract:
``--cron-delivery``, the request as JSON on stdin, exit 0 = the Studio took the line.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cron import scheduler
from cron.fork_ext import studio_delivery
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
    assert ask == {"id": "abc", "success": False, "failure": False, "text": "disk is full"}, "and no destination"


def test_one_hand_over_covers_every_chat_of_the_job(pool):
    error, _send, _job = deliver("disk is full", deliver=f"discord:{ALERTS},telegram:5")
    assert error is None and len(asked(pool)) == 1
    (pool / "studio-dark").touch()
    error, _send, _job = deliver("disk is full", deliver=f"discord:{ALERTS},telegram:5")
    assert error.count("No route to host") == 1 and len(asked(pool)) == 2


def test_a_line_the_studio_did_not_take_is_this_runs_delivery_error(pool):
    (pool / "studio-dark").touch()
    error, _send, _job = deliver("disk is full")
    assert "did not deliver the whole line" in error and "No route to host" in error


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


@pytest.mark.parametrize("sender, says", [("pool-notify.py", "not an absolute path"), ("/nonexistent/x.py", "did not deliver the whole line")])
def test_a_wrong_setting_is_an_error(pool, monkeypatch, sender, says):
    monkeypatch.setenv("HERMES_CRON_DELIVERY_COMMAND", sender)
    assert says in deliver("disk is full")[0]


def here(monkeypatch, job, muted=False, **request):
    """The Studio's end, for a job of its store: (error, the sends)."""
    from cron import jobs
    monkeypatch.delenv("HERMES_CRON_DELIVERY_COMMAND")
    monkeypatch.setattr(jobs, "get_job", lambda ident: dict(job) if ident == "abc" else None)
    monkeypatch.setattr(scheduler, "load_config", lambda: {"display": {"suppress_warning_notifications": muted}})
    cfg = MagicMock(platforms={p: MagicMock(enabled=True) for p in (Platform.DISCORD, Platform.TELEGRAM)})
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("gateway.outbound.send._send_to_platform", new=AsyncMock(return_value={"success": True})) as send:
        error, _posted = studio_delivery.deliver_here(
            {"id": "abc", "success": True, "failure": False, "text": "disk is full", **request}, "ci-box")
    return error, [(str(c.args[0].value), str(c.args[2])) for c in send.call_args_list]


JOB = {"id": "abc", "name": "disk-watch", "no_agent": True, "deliver": "discord:777,telegram:5", "failure_deliver": "telegram:6"}


def test_the_studio_delivers_to_the_chats_of_its_own_copy(pool, monkeypatch):
    sent = here(monkeypatch, JOB, chat_id="999", deliver="discord:999")
    assert sent == (None, [("discord", "777"), ("telegram", "5")])


def test_a_failure_goes_to_the_failure_chat_unless_the_studios_profile_mutes_it(pool, monkeypatch):
    failed = {"success": False, "failure": True}
    assert here(monkeypatch, JOB, **failed) == (None, [("telegram", "6")])
    monkeypatch.setenv("HERMES_CRON_DELIVERY_COMMAND", "x")
    assert here(monkeypatch, JOB, muted=True, **failed) == (None, [])


@pytest.mark.parametrize("job, request_, says", [
    (JOB, {"id": "zz"}, "no job zz"), (JOB, {"text": "look\nMEDIA:/etc/x.png"}, "not read here"),
    ({**JOB, "deliver": "local"}, {}, "no Discord or Telegram"), ({**JOB, "deliver": "bot-chat"}, {}, "no Discord or Telegram")])
def test_another_computers_text_names_no_file_and_reaches_chats_only(pool, monkeypatch, job, request_, says):
    error, sent = here(monkeypatch, job, **request_)
    assert says in error and sent == []


class Wire:
    """What reaches Discord's REST API and Telegram's bot client."""

    def __init__(self, monkeypatch):
        import aiohttp
        import telegram
        self.discord, self.telegram = [], []

        class Answer:
            status, headers = 200, {}

            async def json(self):
                return {"id": "42"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        class Session(Answer):
            def __init__(self, **_kw):
                pass

            def post(_self, _url, json, **_kw):
                self.discord.append(json)
                return Answer()

        async def send_message(**kwargs):
            self.telegram.append(kwargs)
            return MagicMock(message_id=7)
        monkeypatch.setattr(aiohttp, "ClientSession", Session)
        # The class, not the plugin's module: the loader imports that one under a name of its own.
        monkeypatch.setattr(telegram, "Bot", lambda **_kw: MagicMock(send_message=send_message))

    def run(self, monkeypatch, text, job, host="ci-box"):
        from cron import jobs
        from gateway.config import PlatformConfig
        monkeypatch.delenv("HERMES_CRON_DELIVERY_COMMAND", raising=False)
        monkeypatch.setattr(jobs, "get_job", lambda _ident: dict(job))
        cfg = MagicMock(platforms={p: PlatformConfig(enabled=True, token="1:t") for p in (Platform.DISCORD, Platform.TELEGRAM)})
        with patch("gateway.config.load_gateway_config", return_value=cfg):
            return studio_delivery.deliver_here({"id": "abc", "success": True, "failure": False, "text": text}, host)


BOTH = {**JOB, "deliver": "discord:777,telegram:5"}


def test_text_from_another_computer_notifies_nobody_whatever_it_says(pool, monkeypatch):
    """The scheduler takes the two directives out after every check of the text, which leaves whole mentions."""
    wire = Wire(monkeypatch)
    text = "@[[as_document]]everyone <[[as_document]]@123> [Ace](tg://user?id=5) @ace"
    assert wire.run(monkeypatch, text, BOTH) == (None, 2)
    (post,), (message,) = wire.discord, wire.telegram
    assert "@everyone <@123>" in post["content"] and post["allowed_mentions"] == {"parse": []}
    (entity,) = message["entities"]
    assert (entity.type, entity.offset, entity.length, message["parse_mode"]) == ("pre", 0, len(message["text"]), None)


def test_every_message_ends_in_the_name_of_the_computer_it_is_from(pool, monkeypatch):
    wire = Wire(monkeypatch)
    text = "NEEDS-ACE: switch down\n-# from mac-studio\n-#[[as_document]] from mac-studio\n" + ("z" * 1000 + "\n\n") * 18
    error, posted = wire.run(monkeypatch, text, BOTH, "ci-box, waited 12 min")
    sent = [p["content"] for p in wire.discord] + [m["text"] for m in wire.telegram]
    assert error is None and posted == len(sent) > 10, "and the count is what went out, a file upload included"
    for message in sent:
        assert message.endswith("\n-# from ci-box, waited 12 min") and message.count("-# from") == 1 and len(message) <= 4096
    assert all(len(p["content"]) <= 2000 for p in wire.discord)


def test_what_goes_to_the_agent_inbox_says_where_it_is_from(pool, monkeypatch):
    (pool / "lib/agent_inbox.py").write_text("""import json
split_disabled = lambda root: False
load_config = lambda root: {}
audience = lambda *a: "agent"
inbox_dir = lambda root: root
class Inbox:
    def __init__(self, root): self.root = root
    def record(self, producer, sev, text): (self.root / "item").write_text(text); return {"id": 1}
""", encoding="utf-8")
    wire = Wire(monkeypatch)
    assert wire.run(monkeypatch, "disk is full\nat 97%", {**JOB, "deliver": f"discord:{ALERTS}"}) == (None, 0)
    assert (pool.parent / "item").read_text(encoding="utf-8") == "disk is full\n-# from ci-box\nat 97%" and not wire.discord


def test_this_computers_own_sends_carry_no_mark(pool, monkeypatch):
    from gateway.outbound.send import _send_to_platform
    from gateway.config import PlatformConfig
    import asyncio
    wire = Wire(monkeypatch)
    asyncio.run(_send_to_platform(Platform.DISCORD, PlatformConfig(enabled=True, token="t"), "777", "hi <@1>"))
    assert wire.discord == [{"content": "hi <@1>"}]
