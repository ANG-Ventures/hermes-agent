"""The owner's plain answer in an inbox post is recorded without a model turn; everything else still gets its turn.

A message goes through the real adapter guard and the real runner. ``approve.py`` is a stand-in that prints what the
real one prints; only the model call and the platform wire are fakes.
"""

import asyncio
import json
import logging

import pytest

from gateway import owner_inbox_fast_close
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.discord.restart_backfill_window import already_taken
from tests.fork_canaries._gateway_turn_rig import GatewayBoot
from tests.gateway._owner_inbox_rig import OWNER, Inbox
from tests.waiting import async_wait_until

POST = "1586400000000000001"
FORUM = {"forum": {"post_id": POST}}
DECISION = {"id": "A47", "class": "decision", "state": "open", "problem": "Which plan?", "surfaces": FORUM,
            "options": [{"key": "A", "text": "the big one"}, {"key": "B", "text": "the small one"}]}
RESTART = {"id": "A48", "class": "restart", "state": "open", "problem": "Restart the box?", "surfaces": FORUM,
           "options": [{"key": "yes", "text": "one restart"}, {"key": "no", "text": "do not do it"}]}
RECORDED = """print("approve: " + sys.argv[3] + " answered via forum", flush=True)
print("forum: done (post is answered)", flush=True)
"""
WOKEN = 'print("wake: done (wake delivered)", flush=True)\n'
REFUSED = 'print("approve: refused: not a clear yes or no", file=sys.stderr); sys.exit(2)\n'


class Post:
    """One gateway with the owner's inbox post in it."""

    def __init__(self, tmp_path, monkeypatch):
        self.boot = GatewayBoot(monkeypatch, tmp_path)
        self.inbox = Inbox(tmp_path, monkeypatch)
        monkeypatch.setenv("DISCORD_ALLOWED_USERS", OWNER)
        monkeypatch.setenv("DISCORD_HOME_CHANNEL", POST)
        runner, self.adapter = self.boot.runner, self.boot.adapter
        self.adapter.platform = Platform.DISCORD
        runner.config.platforms = {Platform.DISCORD: self.adapter.config}
        runner.adapters = {Platform.DISCORD: self.adapter}
        self.adapter.set_session_store(runner.session_store)

    def asks(self, *asks, close=RECORDED + WOKEN):
        self.inbox.runs(f"if sys.argv[1] == 'open-for-chat':\n    print({json.dumps(asks)!r}); sys.exit()\n" + close)

    def event(self, text, message_id="9001", **fields):
        source = SessionSource(platform=Platform.DISCORD, chat_id=POST, chat_type="thread", thread_id=POST, user_id=OWNER)
        return MessageEvent(text=text, source=source, message_id=message_id, **fields)

    async def send(self, text, **fields):
        await self.adapter.handle_message(self.event(text, **fields))

    async def settled(self):
        while pending := [t for t in self.adapter._session_tasks.values() if not t.done()]:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 60)

    async def says(self, text, **fields):
        await self.send(text, **fields)
        await self.settled()

    @property
    def closes(self):
        return [call for call in self.inbox.calls if call[0] == "close"]


@pytest.fixture
def post(tmp_path, monkeypatch):
    return Post(tmp_path, monkeypatch)


def _close_of(ask_id, *reading):
    return ["close", "--id", ask_id, "--via", "forum", "--source-msg", f"discord:{POST}:9001", *reading]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, key", [("rec A", "A"), ("A", "A"), ("a.", "A"), ("option b", "B"), ("Pick B", "B")])
async def test_an_option_key_closes_a_decision_without_a_turn(post, text, key):
    post.asks(DECISION)
    await post.says(text)
    assert post.closes == [_close_of("A47", "--reading", key)]
    assert post.boot.turns == []
    assert post.boot.replies == [f"Recorded: {key}. The asking session has it."]


@pytest.mark.asyncio
async def test_a_plain_yes_closes_an_approval_without_a_turn(post):
    post.asks(RESTART)
    await post.says("yes, go ahead")
    assert post.closes == [_close_of("A48")]  # no reading: approve.py's own grammar decides
    assert post.boot.turns == []
    assert post.boot.replies == ["Recorded: yes, go ahead. The asking session has it."]


@pytest.mark.asyncio
async def test_a_failed_wake_is_not_reported_as_delivered(post):
    post.asks(DECISION, close=RECORDED + 'print("wake: failed (exit 4)")\n')
    await post.says("A")
    assert post.boot.replies == ["Recorded: A. It has not reached the asking session yet."]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, fields", [
    pytest.param("A but only on Tuesdays", {}, id="extra words"),
    pytest.param("A?", {}, id="a question"),
    pytest.param("C", {}, id="no such option"),
    pytest.param("A", {"message_type": MessageType.VOICE, "media_urls": ["/nowhere/clip.ogg"]}, id="a voice clip"),
    pytest.param("A", {"message_type": MessageType.VOICE}, id="a voice clip that was not downloaded"),
    pytest.param("A", {"media_urls": ["/nowhere/a.bin"], "media_types": ["application/x"]}, id="an attachment"),
    pytest.param("A", {"inbound_merged": True}, id="two messages in one"),
])
async def test_anything_else_on_a_decision_gets_its_turn(post, text, fields):
    post.asks(DECISION)
    await post.says(text, **fields)
    assert post.closes == []
    assert len(post.boot.turns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("asks", [
    pytest.param([DECISION, {**DECISION, "id": "A50"}], id="two asks"),
    pytest.param([{**DECISION, "surfaces": {"chat": {"chat_id": POST}}}], id="not the ask's own post"),
    pytest.param([{**DECISION, "state": "needs-info"}], id="waiting for more information"),
    pytest.param([], id="no open ask"),
])
async def test_a_post_without_one_open_ask_of_its_own_gets_its_turn(post, asks):
    post.asks(*asks)
    await post.says("A")
    assert post.closes == [] and post.boot.turns == ["A"]


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [REFUSED, "sys.exit(1)\n", "print('approve: A48 already answered via chat')\n"],
                         ids=["refused", "error", "already answered"])
async def test_a_close_that_records_nothing_falls_through(post, close):
    post.asks(RESTART, close=close)
    await post.says("yes once the backup is done")
    assert post.closes == [_close_of("A48")]
    assert post.boot.turns == ["yes once the backup is done"]


@pytest.mark.asyncio
async def test_the_switch_is_read_per_message(post):
    post.asks(DECISION)
    post.inbox.config.write_text("gateway:\n  owner_inbox:\n    fast_close: false\n", encoding="utf-8")
    await post.says("A")
    assert post.closes == [] and post.boot.turns == ["A"]


@pytest.mark.asyncio
async def test_an_answer_to_the_post_s_own_session_is_not_taken_for_the_ask(post):
    """After a turn in the post, "A" may pick from what that session offered."""
    post.asks(DECISION)
    await post.says("what does each one cost?", message_id="9000")
    await post.says("A")
    assert post.closes == [] and post.boot.turns == ["what does each one cost?", "A"]


@pytest.mark.asyncio
async def test_a_slow_close_falls_through_and_is_left_to_finish(post, monkeypatch, tmp_path):
    monkeypatch.setattr(owner_inbox_fast_close, "CLOSE_CAP_S", 1)
    go = tmp_path / "go"
    post.asks(DECISION, close=f"""import time
while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.02)
{RECORDED}pathlib.Path({str(tmp_path / 'finished')!r}).touch()
""")
    await post.says("A")
    assert post.boot.turns == ["A"]
    [task] = owner_inbox_fast_close._running
    go.touch()
    await asyncio.wait_for(asyncio.shield(task), 60)
    assert (tmp_path / "finished").exists()


@pytest.mark.asyncio
async def test_an_answer_recorded_before_the_cap_needs_no_turn(post, monkeypatch):
    """Only the steps after the record are slow: a model turn would find the ask closed."""
    async def recorded_then_slow(_proc, said):
        said.append("approve: A47 answered via forum")
        await asyncio.Event().wait()

    monkeypatch.setattr(owner_inbox_fast_close, "CLOSE_CAP_S", 0.2)
    monkeypatch.setattr(owner_inbox_fast_close, "_listen", recorded_then_slow)
    post.asks(DECISION)
    await post.says("A")
    assert post.boot.turns == [] and post.boot.replies == ["Recorded: A. It has not reached the asking session yet."]


@pytest.mark.asyncio
async def test_what_he_writes_during_the_close_gets_the_next_turn(post, tmp_path):
    go = tmp_path / "go"
    post.asks(DECISION, close=f"""import time
while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.02)
{RECORDED}{WOKEN}""")
    await post.send("A")
    await async_wait_until(lambda: post.closes, timeout=60)
    await post.send("but tell me the price first", message_id="9002")
    go.touch()
    await post.settled()
    assert len(post.closes) == 1
    assert "Recorded: A. The asking session has it." in post.boot.replies
    assert post.boot.turns == ["but tell me the price first"]


@pytest.mark.asyncio
async def test_the_recorded_answer_is_in_the_post_s_transcript(post):
    """A later message there has its context, and the backfill after a restart does not run the answer again."""
    post.asks(DECISION)
    await post.says("rec A")
    store = post.boot.runner.session_store
    session_id = store.peek_session_id(post.boot.runner._session_key_for_source(post.event("x").source))
    assert [(row["role"], row["content"]) for row in store.load_transcript(session_id)] == [
        ("user", "rec A"), ("assistant", "Recorded: A. The asking session has it.")]
    assert already_taken(post.adapter, session_id, "9001") == (True, True)


@pytest.mark.asyncio
async def test_a_missing_script_costs_him_nothing(post, caplog):
    with caplog.at_level(logging.INFO, logger=owner_inbox_fast_close.logger.name):
        await post.says("A")
    assert post.boot.turns == ["A"]
    assert not [r for r in caplog.records if r.name == owner_inbox_fast_close.logger.name]
