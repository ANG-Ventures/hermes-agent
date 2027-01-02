"""A tool result the host makes up on each load (``_projected_orphan``) never reaches the LCM store (t_fd42e3ac).

``session_rules/recovery.py`` puts one behind a side-effecting call that has no result. The host never saves it, so it
never gets an id. Each test makes the row with the host's own load and drives the real engine, with a restart where a
gateway has one. Engines from before this rule stored such rows; those copies stay.
"""
import logging
import sqlite3
from pathlib import Path

import pytest

from persistence.conversation.messages import ConversationRequest, NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import engine as lcm_engine, host_uid
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from session_rules.recovery import DANGLING_NOTICES, is_projected_orphan
from session_rules.turns import MESSAGE_UID, repair_message_sequence

SID = "s"
MODES = ("content", "shadow", "uid")
NOTE = DANGLING_NOTICES[0]
SUMMARY = "[Recent Summary (d0, node 1)] foo [Expand for details: bar]"
TEXT_MATCHERS = ("_reconcile_ingest_cursor_from_store", "_find_reconciled_cursor_for_store_tail",
                 "_tool_call_anchored_replay_cursor")


def row(uid, content, role="user", **extra):
    return {"role": role, "content": content, MESSAGE_UID: uid, **extra}


def turns(name, n=4):
    return [row(f"{name}{i}", f"{name} text {i}", "assistant" if i % 2 else "user") for i in range(n)]


def call(name, result=None):
    """A question and a call with a side effect, with its result if it has one."""
    made = [{"id": f"c-{name}", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]
    return [row(f"q-{name}", f"do {name}"), row(f"a-{name}", "", "assistant", tool_calls=made),
            *([row(f"t-{name}", result, "tool", tool_call_id=f"c-{name}")] if result else [])]


def loaded(rows):
    """What the host's load makes of its saved rows: a made-up result behind each call without one."""
    live = [{**r, "_db_persisted": True} for r in rows]
    repair_message_sequence(None, live, store_read=True)
    return live


def unmarked(rows):
    """The same rows as an engine from before the rule saw them: it stored each like any other."""
    return [{k: v for k, v in r.items() if k != "_projected_orphan"} for r in rows]


class Rig:
    """One lcm.db and the engine bound to it."""

    def __init__(self, home: Path, mode: str):
        self.home, self.mode, self.engine = home, mode, None

    def start(self, session_id=SID, **kwargs):
        """A new process: a fresh engine on the same file."""
        self.stop()
        self.engine = LCMEngine(config=LCMConfig(database_path=str(self.home / "lcm.db"), replay_identity=self.mode,
                                                 **kwargs), hermes_home=str(self.home))
        self.engine.update_model(model="m", context_length=200_000)
        self.engine.on_session_start(session_id, platform="cli", context_length=200_000)
        return self

    def send(self, messages):
        self.engine.ingest([dict(m) for m in messages])
        return self

    def stop(self):
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None

    def rows(self, session_id=SID):
        with sqlite3.connect(self.home / "lcm.db") as conn:
            return conn.execute("SELECT host_uid, content FROM messages WHERE session_id = ? ORDER BY store_id",
                                (session_id,)).fetchall()

    def ids(self, session_id=SID):
        return [uid for uid, _ in self.rows(session_id)]


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(mode):
        made.append(Rig(tmp_path, mode))
        return made[-1]

    yield make
    for one in made:
        one.stop()


def no_text(monkeypatch):
    def compared(*_, **__):
        raise AssertionError("text was compared")

    for name in TEXT_MATCHERS:
        monkeypatch.setattr(LCMEngine, name, compared)


def uids(rows):
    return [r[MESSAGE_UID] for r in rows]


@pytest.mark.parametrize("mode", MODES)
def test_a_made_up_result_of_a_real_load_is_not_stored(rig, tmp_path, mode):
    saved = [*turns("x"), *call("push"), *turns("y")]
    with open_persistence(profile_scope(home=tmp_path), eager=True) as state:
        state.sessions.create(NewSession(session_id=SID, source="cli"))
        for message in saved:
            state.messages.append(SID, NewMessage.from_live(message))
        live = [m.as_openai_message() for m in state.messages.read_conversation(
            SID, ConversationRequest(repair_alternation=True))]
    made_up, = filter(is_projected_orphan, live)
    assert made_up["content"] == NOTE and MESSAGE_UID not in made_up
    r = rig(mode).start()
    returned = r.engine._ingest_messages([dict(m) for m in live])
    assert r.ids() == uids(saved)
    assert [m["content"] for m in returned] == [m["content"] for m in live], "the model still reads the notice"


@pytest.mark.parametrize("mode", MODES)
def test_the_marker_decides_and_not_the_text(rig, mode):
    """A tool can print the notice's own words, for one when it shows a log."""
    live = [*turns("x"), *call("cat", NOTE), *turns("y")]
    assert rig(mode).start().send(loaded(live)).ids() == uids(live)


@pytest.mark.parametrize("mode", MODES)
def test_a_summary_a_user_quotes_is_still_stored(rig, mode):
    """Only the made-up row is kept out of an ingest: the other rows the store leaves out are known by their wording,
    which a person can type too."""
    live = [*turns("x"), row("quote", f"what does this mean? {SUMMARY}")]
    r = rig(mode).start().send(live[:-1]).send(live)
    assert r.ids() == uids(live)


def test_a_session_whose_only_rows_without_an_id_are_made_up_is_decided_by_ids(rig, monkeypatch, caplog):
    no_text(monkeypatch)
    saved = [*turns("x"), *call("push"), *turns("y")]
    r = rig("uid").start().send(loaded(saved))
    for n in range(3):
        saved = [*saved, *turns(f"n{n}", 2)]
        r.start().send(loaded(saved))
        assert r.ids() == uids(saved)
        assert r.engine._last_ingest_reconciliation["reason"] == "matched by host id"
        r.engine._get_store_id_map_for_messages(loaded(saved))  # a compaction asks which stored row each one is
    assert "is refused" not in caplog.text


def test_a_stored_copy_from_before_does_not_send_the_session_to_text(rig, monkeypatch, caplog):
    saved = [*turns("x"), *call("push"), *turns("y")]
    r = rig("uid").start().send(unmarked(loaded(saved)))
    assert r.ids().count(None) == 1
    no_text(monkeypatch)
    for n in range(3):
        saved = [*saved, *turns(f"n{n}", 2)]
        r.start().send(loaded(saved))
    assert [uid for uid in r.ids() if uid] == uids(saved) and r.ids().count(None) == 1
    assert "is refused" not in caplog.text


ANSWERED = [*call("ls", "a.txt"), *call("cp", "copied"), *turns("m", 2)]
SHAPES = {
    "no other call": [*turns("x"), *call("push"), *turns("y")],
    "other calls around it": [*ANSWERED, *call("push"), *turns("y"), *call("mv", "moved"), *call("rm", "removed")],
    "two of them": [*turns("x"), *call("push"), *turns("y"), *call("deploy"), *turns("z")],
    "right behind the first rows": [*call("push"), *turns("y")],
    "at the end": [*turns("x"), *call("push")],
}


# Behind a summary, text alone finds the stored rows again only by two tool calls that it can place. ``uid`` needs none.
CASES = [(mode, head, shape) for shape in SHAPES for head in (False, True) for mode in MODES
         if not head or mode == "uid" or shape == "other calls around it"]


@pytest.mark.parametrize("mode, head, shape", CASES, ids=[
    f"{shape}-{'behind a summary' if head else 'whole session'}-{mode}" for mode, head, shape in CASES])
@pytest.mark.parametrize("before", ["no copy", "a copy of each", "a copy of the first"])
def test_three_restarts_store_no_row_twice_and_lose_none(rig, mode, head, before, shape):
    saved = SHAPES[shape]
    old, seed = turns("old", 6) if head else [], loaded(saved)
    if before != "no copy":
        copied = [at for at, m in enumerate(seed) if is_projected_orphan(m)][:None if "each" in before else 1]
        seed = [unmarked([m])[0] if at in copied else m for at, m in enumerate(seed)]
    copies = sum(MESSAGE_UID not in m and not is_projected_orphan(m) for m in seed)
    r = rig(mode).start().send([*old, *seed])
    top = [{"role": "assistant", "content": SUMMARY, MESSAGE_UID: "sum"}] if head else []
    for n in range(3):
        saved = [*saved, *turns(f"n{n}", 2)]
        r.start().send([*top, *loaded(saved)])
        assert [uid for uid in r.ids() if uid] == uids([*old, *saved]), f"restart {n + 1}"
        assert [c for uid, c in r.rows() if uid is None] == [NOTE] * copies
        saved = [*saved, *turns(f"later{n}", 2)]
        r.send([*top, *loaded(saved)])  # the next turn of the same process
        assert [uid for uid in r.ids() if uid] == uids([*old, *saved]), f"turn after restart {n + 1}"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("copy", [False, True], ids=["no copy", "a copy from before"])
def test_a_compaction_and_its_child_keep_every_row_once(rig, monkeypatch, mode, copy):
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))
    config = {"leaf_chunk_tokens": 800, "fresh_tail_count": 6, "fresh_tail_token_budget_enabled": False}
    long = [{**m, "content": m["content"] + " blah" * 160} for m in turns("x", 20)]
    saved = [*long[:4], *call("push"), *long[4:], *call("deploy"), *turns("y", 2)]
    live = loaded(saved)
    r = rig(mode).start(**config).send(unmarked(live) if copy else live).start(**config).send(live)
    compacted = r.engine.compress([dict(m) for m in live], current_tokens=180_000, force=True)
    assert len(compacted) < len(live) and sum(map(is_projected_orphan, compacted)) == 1
    assert r.engine._store.connection.execute("SELECT COUNT(*) FROM summary_nodes").fetchone()[0]
    r.engine.on_session_start("child", boundary_reason="compression", old_session_id=SID, platform="cli")
    after = turns("c", 2)
    r.send([*compacted, *after])
    assert [uid for uid in r.ids() if uid] == uids(saved) and r.ids().count(None) == 2 * copy
    assert r.ids("child") == uids(after)


def test_the_live_list_without_a_made_up_row_is_compared_as_it_is(rig, monkeypatch):
    """The lookup for a stored copy costs a read of the session, so a session without such a row must not pay it."""
    asked = []
    real = host_uid.HostUidMixin._orphans_without_a_copy
    monkeypatch.setattr(host_uid.HostUidMixin, "_orphans_without_a_copy",
                        lambda self, *args: asked.append(args) or real(self, *args))
    saved = [*turns("x"), *call("ls", "a.txt")]
    rig("shadow").start().send(saved).start().send(saved)
    assert asked == []
    assert not any(map(is_projected_orphan, loaded(saved)))


def test_shadow_logs_no_difference_for_a_made_up_row(rig, caplog):
    saved = [*turns("x"), *call("push"), *turns("y")]
    with caplog.at_level(logging.INFO):
        rig("shadow").start().send(loaded(saved)).start().send(loaded([*saved, *turns("n", 2)]))
    assert "record_mismatch" not in caplog.text
