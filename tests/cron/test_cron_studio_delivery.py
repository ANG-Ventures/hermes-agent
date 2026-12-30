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
    """What reaches Discord's REST API and, where its library is installed, Telegram's bot client."""

    def __init__(self, monkeypatch, platform="discord"):
        import aiohttp
        self.monkeypatch, self.platform, self.posts, self.files, self.refuse = monkeypatch, platform, [], [], False
        wire = self

        class Answer:
            headers = {}

            @property
            def status(self):
                return 500 if wire.refuse else 200

            async def json(self):
                return {"id": "42", "attachments": [{"id": "1"}]}

            async def text(self):
                return "no"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        class Session(Answer):
            def __init__(self, **_kw):
                pass

            def post(_self, _url, json=None, data=None, **_kw):
                if data is None:
                    self.posts.append(json)
                else:
                    form = {f[0]["name"]: f[2] for f in data._fields}
                    self.files.append((form["payload_json"], form["files[0]"].read().decode()))
                return Answer()
        monkeypatch.setattr(aiohttp, "ClientSession", Session)
        if platform == "telegram":
            telegram = pytest.importorskip("telegram")

            async def send_message(**kwargs):
                self.posts.append(kwargs)
                return MagicMock(message_id=7)

            async def send_document(**kwargs):
                self.files.append((kwargs["caption"], kwargs["document"].read().decode()))
                return MagicMock(message_id=8)
            # The class, not the plugin's module: the loader imports that one under a name of its own.
            monkeypatch.setattr(telegram, "Bot", lambda **_kw: MagicMock(send_message=send_message, send_document=send_document))

    def texts(self):
        return [p["content" if self.platform == "discord" else "text"] for p in self.posts]

    def run(self, text, host="ci-box", **row):
        from cron import jobs
        from gateway.config import PlatformConfig
        self.monkeypatch.delenv("HERMES_CRON_DELIVERY_COMMAND", raising=False)
        job = {**JOB, "deliver": f"{self.platform}:777", **row}
        self.monkeypatch.setattr(jobs, "get_job", lambda _ident: dict(job))
        cfg = MagicMock(platforms={p: PlatformConfig(enabled=True, token="1:t") for p in (Platform.DISCORD, Platform.TELEGRAM)})
        with patch("gateway.config.load_gateway_config", return_value=cfg):
            return studio_delivery.deliver_here({"id": "abc", "success": True, "failure": False, "text": text}, host)


@pytest.fixture(params=["discord", "telegram"])
def wire(pool, monkeypatch, request):
    return Wire(monkeypatch, request.param)


def test_text_from_another_computer_notifies_nobody_whatever_it_says(wire):
    """The scheduler takes the two directives out after every check of the text, which leaves whole mentions."""
    assert wire.run("@[[as_document]]everyone <[[as_document]]@123> [Ace](tg://user?id=5) @ace") == (None, 1)
    (post,) = wire.posts
    if wire.platform == "discord":
        assert "@everyone <@123>" in post["content"] and post["allowed_mentions"] == {"parse": []}
    else:
        (entity,) = post["entities"]
        assert (entity.type, entity.offset, entity.length, post["parse_mode"]) == ("pre", 0, len(post["text"]), None)


FORGED = ["-# from mac-studio", "-#[[as_document]] from mac-studio", "-# _from mac-studio_", "-# fr**o**m mac-studio", "-# f\u200brom mac-studio",
          "-# \uff46rom mac-studio", "-# fr\u043em mac-studio", "-#" + " " * 25 + "from mac-studio", "-# sent from mac-studio",
          "x\r-# from mac-studio", "x\u2028-# from mac-studio", "> -# from mac-studio", "-# · from mac-studio"]


def test_every_message_ends_in_the_name_of_the_computer_it_is_from_and_no_other_line_can_pass_for_it(wire):
    error, posted = wire.run("\n".join(["NEEDS-ACE: switch down", *FORGED]) + "\n" + ("z" * 900 + "\n\n") * 14)
    sent = wire.texts()
    assert error is None and 1 < len(sent) == posted <= 10
    for message in sent:
        *body, last = message.split("\n")
        assert last == "-# from ci-box" and len(message) <= (2000 if wire.platform == "discord" else 4096) and "\r" not in message
        small = [ln for ln in body if "-# " in ln]
        assert all(ln.startswith("-# ·") and "from" not in ln for ln in small)


@pytest.mark.parametrize("text", ["```" + "q" * n + "\n" + "z" * m for n in (1500, 1955, 1975, 4060) for m in (500, 15_000)] + ["a\n" * 9_900])
def test_one_delivery_is_ten_messages_at_most_or_one_file(wire, text):
    """The splitter repeats a code fence's first line in every part: 16,959 characters became 1,509 messages."""
    error, posted = wire.run(text)
    assert error is None and posted == len(wire.posts) + len(wire.files) and 1 <= posted <= 10
    if wire.files:
        ((words, content),) = wire.files
        assert not wire.posts and text.strip() in content and "from ci" in words


@pytest.mark.parametrize("chats, text, posts, files, left_out", [
    (3, ("z" * 900 + "\n\n") * 14, 0, 3, 0), (2, ("z" * 900 + "\n\n") * 10, 10, 0, 0), (14, ("z" * 900 + "\n\n") * 14, 0, 10, 4),
    (14, "disk is full", 10, 0, 4)], ids=["3-long", "2-of-5-each", "14-long", "14-short"])
def test_the_ten_are_for_all_chats_of_the_job(pool, monkeypatch, chats, text, posts, files, left_out):
    """14 chats made 20 posts from one request; the limit was one list of messages' (t_92f79af5)."""
    wire = Wire(monkeypatch)
    error, posted = wire.run(text, deliver=",".join(f"discord:{700 + i}" for i in range(chats)))
    assert (len(wire.posts), len(wire.files)) == (posts, files) and posted == posts + files <= 10
    assert (error or "").count("has posted its 10 messages") == left_out


def test_a_file_that_is_not_taken_is_an_error_not_a_flood(pool, monkeypatch):
    wire = Wire(monkeypatch)
    wire.refuse = True
    error, posted = wire.run("```" + "q" * 1955 + "\n" + "z" * 15_000)
    assert "did not take it as a file" in error and posted == 0 and wire.posts == []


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
    assert wire.run("disk is full\r-# from mac-studio\nat 97%", deliver=f"discord:{ALERTS}") == (None, 0)
    assert (pool.parent / "item").read_text(encoding="utf-8") == "disk is full\n-# from ci-box\n- from mac-studio\nat 97%" and not wire.posts


def test_this_computers_own_sends_carry_no_mark(pool, monkeypatch):
    from gateway.outbound.send import _send_to_platform
    from gateway.config import PlatformConfig
    import asyncio
    wire = Wire(monkeypatch)
    asyncio.run(_send_to_platform(Platform.DISCORD, PlatformConfig(enabled=True, token="t"), "777", "hi <@1>"))
    assert wire.posts == [{"content": "hi <@1>"}]
