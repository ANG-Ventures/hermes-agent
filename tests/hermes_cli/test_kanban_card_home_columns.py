"""``records.card_homes`` (ontology D3, slice D3-09): a card names its chat and its creator, not only a session."""
from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from gateway.config import Platform
from gateway.kanban_home_route import HomeTarget
from gateway.session import SessionSource
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_linear_transport as wire
from tools import kanban_tools as kt
from hermes_cli import conversations
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_graph
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo

NEW_COLUMNS = "home_kind home_conversation_id home_actor_id creator_session_id creator_class".split()
SESSION_ENV = ("HERMES_SESSION_ID", "HERMES_SESSION_KEY", "HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID",
               "HERMES_KANBAN_TASK", "HERMES_CRON_JOB_ID", "HERMES_CRON_SCRIPT", "HERMES_PROFILE", "HERMES_PROFILE_NAME")


def key(chat: str) -> str:
    return f"agent:main:discord:group:{chat}"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    for var in SESSION_ENV:
        monkeypatch.delenv(var, raising=False)
    kbn._CHAT_LIVENESS_CACHE.clear()
    rec.switch(home, conversations="shadow", card_homes="shadow")
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def chat(name: str, session: str, *, participant: str = "") -> str:
    """The gateway's row for a Discord chat that runs *session*."""
    source = SessionSource(platform=Platform.DISCORD, chat_id=name, chat_type="group", user_id=participant or "U1")
    return conversations.upsert(source, profile="default", session_id=session,
                                session_key=key(name) + (f":{participant}" if participant else ""))


def stored(session: str, *, source: str = "discord", session_key: str | None = None, chat_id: str | None = None) -> None:
    """The session's own row in state.db."""
    with open_persistence(profile_scope()) as store:
        store.sessions.create(NewSession(session_id=session, source=source, session_key=session_key, chat_id=chat_id))


def card(conn, session, **kw) -> str:
    return kb.create_task(conn, title=kw.pop("title", "a card"), assignee="worker", session_id=session,
                          session_explicit=True, **kw)


def facts(conn, tid: str) -> dict:
    row = conn.execute(f"SELECT {', '.join(NEW_COLUMNS)} FROM tasks WHERE id = ?", (tid,)).fetchone()
    return dict(zip(NEW_COLUMNS, row))


def home_of(conn, tid: str) -> tuple:
    return tuple(facts(conn, tid)[c] for c in NEW_COLUMNS[:3])


def subs(conn, tid: str) -> dict:
    return {s["chat_id"]: s["conversation_id"] for s in kbn.list_notify_subs(conn, tid)}


def subscribe(conn, tid: str, chat_id: str, mode: str = "notify+wake", **kw) -> None:
    kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat_id, chat_type="group",
                       notifier_profile="default", delivery_mode=mode, **kw)


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "card_homes" in r.getMessage()]


# --- create, subscribe, re-home -------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_new_card_and_its_subscription_name_the_chat_and_the_creator(home, conn, mode):
    rec.switch(home, conversations="shadow", card_homes=mode)
    a = chat("A", "s1")
    with kb.mutation_actor(session_ids=["s-creator"], profile="default"):
        tid = card(conn, "s1")
    subscribe(conn, tid, "A")
    assert facts(conn, tid) == {"home_kind": "conversation", "home_conversation_id": a, "home_actor_id": None,
                                "creator_session_id": "s-creator", "creator_class": kb.classify_create_origin()}
    assert subs(conn, tid) == {"A": a}
    assert kb.get_task(conn, tid).session_id == "s1"


def test_a_rehome_changes_the_home_and_keeps_the_creator(conn):
    a, b = chat("A", "s1"), chat("B", "s2")
    stored("s2", session_key=key("B"), chat_id="B")
    with kb.mutation_actor(session_ids=["s1"], profile="default"):
        tid = card(conn, "s1")
    subscribe(conn, tid, "A")
    assert kbn.rehome_card(conn, tid, "s2", {"origin_json": '{"chat_type": "group"}'}, HomeTarget("discord", "B"),
                           notifier_profile=lambda: "default", send=lambda sub, line: (True, ""))
    assert home_of(conn, tid) == ("conversation", b, None) and a != b
    assert subs(conn, tid) == {"B": b}
    assert facts(conn, tid)["creator_session_id"] == "s1"


def test_a_takeover_moves_the_home(conn):
    chat("A", "s1")
    b = chat("B", "s2")
    tid = card(conn, "s1")
    with kb.mutation_actor(session_ids=["s2"], profile="default", foreign_ok="mine now", home="transfer"):
        assert kb.assign_task(conn, tid, "other")
    assert kb.get_task(conn, tid).session_id == "s2"
    assert home_of(conn, tid) == ("conversation", b, None)


@pytest.mark.parametrize("session, want", [
    ("operator:apollo", ("operator", None, "apollo")), ("unhomed", ("none", None, None)), (None, ("none", None, None))])
def test_a_home_that_is_no_chat(conn, session, want):
    tid = card(conn, session)
    assert home_of(conn, tid) == want
    chat("A", "s1")
    other = card(conn, "s1", title="another")
    assert kb.set_task_session(conn, other, session)
    assert home_of(conn, other) == want


def test_a_stamp_of_cards_without_a_home_reads_none(conn):
    tid = card(conn, "unhomed")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET session_id = NULL, home_kind = NULL WHERE id = ?", (tid,))
    assert kb.backfill_unhomed(conn) == [tid]
    assert home_of(conn, tid) == ("none", None, None)


def test_children_name_their_parents_chat(conn):
    a = chat("A", "s1")
    root = card(conn, "s1", triage=True)
    subscribe(conn, root, "A")
    linked = kb.create_task(conn, title="linked", assignee="worker", parents=[root])
    (child,) = kanban_db_graph.decompose_triage_task(conn, root, root_assignee="lead", children=[{"title": "part"}])
    for tid in (linked, child):
        assert home_of(conn, tid) == ("conversation", a, None)
        assert subs(conn, tid) == {"A": a}


def test_children_keep_their_parents_chat_when_its_session_runs_elsewhere_by_now(home, conn, monkeypatch):
    a = chat("A", "s1")
    root = card(conn, "s1", triage=True)
    subscribe(conn, root, "A")
    chat("A", "s-new")
    b = chat("B", "s1")   # /resume of s1 in another chat
    linked = kb.create_task(conn, title="linked", assignee="worker", parents=[root])
    made = kb.create_task(conn, title="made", assignee="worker", creator_task_id=root)
    monkeypatch.setenv("HERMES_KANBAN_TASK", root)
    fanned = kb.create_task(conn, title="fanned", assignee="coder")
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    named = card(conn, "s1", title="named", parents=[root])   # the caller names the session: where it runs now
    (part,) = kanban_db_graph.decompose_triage_task(conn, root, root_assignee="lead", children=[{"title": "part"}])
    for tid in (linked, made, fanned, part):
        assert home_of(conn, tid) == ("conversation", a, None), kb.get_task(conn, tid).title
    assert subs(conn, linked) == subs(conn, made) == subs(conn, part) == {"A": a}
    assert home_of(conn, named) == ("conversation", b, None)
    rec.switch(home, conversations="shadow", card_homes="off")
    assert home_of(conn, kb.create_task(conn, title="off", assignee="worker", parents=[root])) == (None, None, None)


def test_a_child_of_a_card_without_a_recorded_chat_goes_by_the_session(home, conn):
    rec.switch(home, conversations="shadow", card_homes="off")
    root = card(conn, "s1")
    rec.switch(home, conversations="shadow", card_homes="shadow")
    a = chat("A", "s1")
    assert home_of(conn, kb.create_task(conn, title="b", assignee="worker", parents=[root])) == ("conversation", a, None)


def test_a_card_in_a_rolled_back_transaction_leaves_nothing(conn, caplog):
    chat("A", "s1")
    with pytest.raises(RuntimeError, match="undo"), kb.write_txn(conn):
        card(conn, "s1")
        raise RuntimeError("undo")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0 and not warnings(caplog)


def test_the_conversation_store_is_never_read_under_the_board_lock(conn, monkeypatch):
    chat("A", "s1")
    held = []
    real = conversations.of_session
    monkeypatch.setattr(conversations, "of_session", lambda *a, **k: held.append(conn.in_transaction) or real(*a, **k))
    tid = card(conn, "s1")
    chat("B", "s2")
    with kb.mutation_actor(session_ids=["s2"], profile="default", foreign_ok="mine", home="transfer"):
        kb.assign_task(conn, tid, "other")
    assert held and not any(held)


# --- which conversation ---------------------------------------------------------------------------

def test_a_session_the_gateway_has_not_listed_is_found_by_its_chat(conn):
    a = chat("A", "s-now")
    stored("s-old", session_key=key("A"))   # it ended before the conversation store existed
    assert home_of(conn, card(conn, "s-old")) == ("conversation", a, None)


def test_a_session_of_no_known_chat_is_a_home_without_a_conversation(conn, caplog):
    chat("A", "s1")
    stored("s-lost", session_key=key("GONE"))
    assert home_of(conn, card(conn, "s-lost")) == ("conversation", None, None)
    assert home_of(conn, card(conn, "s-unheard-of", title="b")) == ("conversation", None, None)
    assert not warnings(caplog)


def test_a_fill_loads_neither_the_agent_nor_a_persistence_reader(home):
    """A ``hermes kanban create`` is a new process: those imports were 0.4 s of it, for a chat the store knows too."""
    a = chat("A", "s1")
    stored("s-old", session_key=key("A"))
    code = ("import sys; from hermes_cli import kanban_db_notify as kbn\n"
            "print(*[kbn.home_of(s).conversation_id for s in ('s1', 's-old', 's-unheard-of')])\n"
            "print([m for m in ('gateway.session', 'persistence_assembly') if m in sys.modules])")
    env = {**os.environ, "HERMES_HOME": str(home), "PYTHONPATH": str(Path(kbn.__file__).parents[1])}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.splitlines() == [f"{a} {a} None", "[]"], out.stderr


def test_a_terminal_session_gets_one_conversation_when_it_first_homes_a_card(conn):
    stored("cli-1", source="cli")
    assert not conversations.conversations_db_path().exists()
    first, second = card(conn, "cli-1"), card(conn, "cli-1", title="b")
    cid = conversations.of_session("cli-1", profile="default")
    assert cid and home_of(conn, first) == home_of(conn, second) == ("conversation", cid, None)
    assert conversations.get(cid).session_key is None


def test_a_terminal_session_writes_no_store_while_conversations_is_off(home, conn):
    rec.switch(home, card_homes="shadow")
    stored("cli-1", source="cli")
    assert home_of(conn, card(conn, "cli-1")) == (None, None, None)
    assert not conversations.conversations_db_path().exists()


def test_a_log_channel_is_an_address_and_no_conversation(conn):
    a = chat("A", "s1")
    tid = card(conn, "s1")
    subscribe(conn, tid, "A")
    subscribe(conn, tid, "LOGS", "notify", also=True)
    assert subs(conn, tid) == {"A": a, "LOGS": None}


def test_in_a_chat_with_a_conversation_per_member_the_subscriber_decides(conn):
    one, two = chat("A", "s1", participant="U1"), chat("A", "s2", participant="U2")
    stranger = card(conn, "operator:apollo")
    subscribe(conn, stranger, "A")
    assert subs(conn, stranger) == {"A": None}   # either would be a guess
    subscribe(conn, stranger, "A", user_id="U2")
    assert subs(conn, stranger) == {"A": two}
    own = card(conn, "s1", title="b")
    subscribe(conn, own, "A")
    assert subs(conn, own) == {"A": one}         # the card's home settles it


def test_a_named_subscriber_gets_their_own_conversation_not_the_shared_one(conn):
    chat("A", "s-shared")
    own = chat("A", "s1", participant="U1")
    tid = card(conn, "operator:apollo")
    subscribe(conn, tid, "A", user_id="U1")
    assert subs(conn, tid) == {"A": own}


def signal(session: str, member: str = "", phone: str = "") -> str:
    source = SessionSource(platform=Platform.SIGNAL, chat_id="g1", chat_type="group", user_id=phone or None,
                           user_id_alt=member or None)
    return conversations.upsert(source, profile="default", session_id=session,
                                session_key="agent:main:signal:group:g1" + (f":{member}" if member else ""))


def test_a_subscriber_named_by_their_other_id_gets_their_own_conversation(conn):
    signal("s-shared")
    own = signal("s1", "uuid-1", "+12025550101")
    tid = card(conn, "operator:apollo")
    kbn.add_notify_sub(conn, task_id=tid, platform="signal", chat_id="g1", chat_type="group", user_id="+12025550101",
                       notifier_profile="default", delivery_mode="notify+wake")
    assert subs(conn, tid) == {"g1": own}


@pytest.mark.parametrize("move", ["restamp", "takeover"])
def test_a_new_home_in_the_same_channel_moves_the_subscription_too(conn, move):
    shared, own = chat("A", "s-shared"), chat("A", "s1", participant="U1")
    tid = card(conn, "s-shared")
    subscribe(conn, tid, "A", user_id="U1")
    assert subs(conn, tid) == {"A": shared}
    if move == "restamp":
        assert kb.set_task_session(conn, tid, "s1")
    else:
        with kb.mutation_actor(session_ids=["s1"], profile="default", foreign_ok="mine now", home="transfer"):
            assert kb.assign_task(conn, tid, "other")
    assert home_of(conn, tid) == ("conversation", own, None) and subs(conn, tid) == {"A": own}


def test_an_inherited_subscription_goes_by_the_childs_home(conn):
    shared, own = chat("A", "s-shared"), chat("A", "s1", participant="U1")
    parent, child = card(conn, "s-shared"), card(conn, "s1", title="b")
    subscribe(conn, parent, "A", user_id="U1")
    kb.link_tasks(conn, parent, child)
    assert subs(conn, parent) == {"A": shared} and subs(conn, child) == {"A": own}


def test_a_subscription_that_learns_its_user_moves_to_their_conversation(conn):
    shared, own = chat("A", "s-shared"), chat("A", "s1", participant="U1")
    tid = card(conn, "operator:apollo")
    kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id="A", scope_id="G", notifier_profile="default")
    with kb.write_txn(conn):   # recorded while the shared conversation was the only one
        conn.execute("UPDATE kanban_notify_subs SET conversation_id = ?", (shared,))
    subscribe(conn, tid, "A", user_id="U1")
    assert subs(conn, tid) == {"A": own}


def test_a_subscription_that_learns_its_user_drops_another_members_conversation(conn):
    one = chat("A", "s1", participant="U1")
    tid = card(conn, "operator:apollo")
    subscribe(conn, tid, "A")
    assert subs(conn, tid) == {"A": one}
    subscribe(conn, tid, "A", user_id="U2")   # U2 has no conversation there yet
    assert subs(conn, tid) == {"A": None}
    assert kbn.backfill_homes(conn, apply=True)[0]["wakes_without"] == 1
    subscribe(conn, tid, "A", user_id="U1")   # the row keeps the user it names
    assert subs(conn, tid) == {"A": None}


def test_a_repaired_subscription_goes_by_the_user_it_now_names(conn):
    """``hermes kanban notify-repair`` fills the same holes as a second subscribe."""
    one = chat("A", "s1", participant="U1")
    tid = card(conn, "operator:apollo")
    subscribe(conn, tid, "A")
    assert subs(conn, tid) == {"A": one}
    (done,) = kb.backfill_notify_sub_user_ids(conn, lambda row: {"user_id": "U2"})
    assert done["action"] == "backfilled" and subs(conn, tid) == {"A": None}
    two = chat("A", "s3", participant="U2")
    kbn.backfill_homes(conn, apply=True)
    assert subs(conn, tid) == {"A": two}


def test_a_retargeted_subscription_drops_the_old_chats_conversation(home, conn):
    chat("A", "s1")
    b = chat("B", "s2")
    tid, late = card(conn, "s1"), card(conn, "s1", title="b")
    subscribe(conn, tid, "A")
    subscribe(conn, late, "A")
    assert kbn.retarget_notify_subs(conn, platform="discord", from_chat_ids=["A"], to_chat_id="B") == 2
    assert subs(conn, tid) == subs(conn, late) == {"B": b}
    rec.switch(home, card_homes="off")
    kbn.retarget_notify_subs(conn, platform="discord", from_chat_ids=["B"], to_chat_id="A")
    assert subs(conn, tid) == {"A": None}


# --- a store that cannot be read ------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_an_unreadable_store_never_fails_the_create(home, conn, caplog, mode):
    rec.switch(home, conversations="shadow", card_homes=mode)
    chat("A", "s1")
    path = conversations.conversations_db_path()
    path.write_bytes(b"this is not a database, it only has its name" * 200)
    tid = card(conn, "s1")
    subscribe(conn, tid, "A")
    assert home_of(conn, tid) == (None, None, None) and subs(conn, tid) == {"A": None}
    assert facts(conn, tid)["creator_class"]
    assert tid in warnings(caplog)[0]
    assert kb.set_task_session(conn, tid, "operator:apollo")   # its own answer needs no store
    assert home_of(conn, tid) == ("operator", None, "apollo")


def test_a_rehome_with_an_unreadable_store_does_not_keep_the_old_home(conn):
    a = chat("A", "s1")
    tid = card(conn, "s1")
    assert home_of(conn, tid) == ("conversation", a, None)
    conversations.conversations_db_path().write_bytes(b"not a database" * 500)
    assert kb.set_task_session(conn, tid, "s2")
    assert home_of(conn, tid) == (None, None, None)


# --- off ------------------------------------------------------------------------------------------

def test_off_writes_none_of_it_and_the_old_columns_are_the_same(home, conn, monkeypatch):
    chat("A", "s1")
    monkeypatch.setattr(kb.time, "time", lambda: 1_800_000_000)
    ids = iter(["t_00000001", "t_00000002"])
    monkeypatch.setattr(kb, "_new_task_id", lambda: next(ids))
    rows = []
    for mode in ("off", "shadow"):
        rec.switch(home, conversations="shadow", card_homes=mode)
        tid = card(conn, "s1", triage=True, force_reason="the same card twice")
        subscribe(conn, tid, "A")
        rows.append((dict(kb.connect().execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()), subs(conn, tid)))
    (off, off_subs), (shadow, _) = rows
    assert [off[c] for c in NEW_COLUMNS] == [None] * 5 and off_subs == {"A": None}
    old = [c for c in off if c not in (*NEW_COLUMNS, "id")]
    assert [off[c] for c in old] == [shadow[c] for c in old]


def test_a_rehome_in_off_leaves_no_stale_home(home, conn):
    chat("A", "s1")
    tid = card(conn, "s1")
    rec.switch(home, card_homes="off")
    assert kb.set_task_session(conn, tid, "s2")
    assert home_of(conn, tid) == (None, None, None)


# --- the notifier profile -------------------------------------------------------------------------

def test_the_notifier_profile_comes_from_the_conversation(home, monkeypatch, caplog):
    source = {"platform": "discord", "chat_id": "A", "chat_type": "group"}
    conversations.upsert(SessionSource(platform=Platform.DISCORD, chat_id="A", chat_type="group"), profile="aegis",
                         session_key="agent:aegis:discord:group:A", session_id="s1")
    scans = []
    monkeypatch.setattr(kb, "session_owner_profile", lambda sid: scans.append(sid) or "default")

    def resolve(sid="s1"):
        return kt.resolve_notify_target_for_source(source, session_id=sid)["notifier_profile"]
    rec.switch(home, card_homes="off")
    assert resolve() == "default" and not caplog.records
    rec.switch(home, card_homes="shadow")
    assert resolve() == "default" and "record_mismatch name=card_homes key=s1" in caplog.text
    scans.clear()
    rec.switch(home, card_homes="on")
    assert resolve() == "aegis" and not scans
    assert resolve("s-in-no-conversation") == "default" and scans


# --- backfill -------------------------------------------------------------------------------------

def _backfill(monkeypatch, capsys, *flags) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["kanban_db_notify", "backfill-homes", *flags])
    with pytest.raises(SystemExit) as end:
        runpy.run_module("hermes_cli.kanban_db_notify", run_name="__main__")
    out = capsys.readouterr()
    return end.value.code, out.out + out.err


def test_backfill_fills_the_open_cards_and_a_dry_run_writes_nothing(home, conn, monkeypatch, capsys):
    rec.switch(home, conversations="shadow", card_homes="off")
    with kb.mutation_actor(session_ids=["s-maker"], profile="default"):
        homed = card(conn, "s1")
    subscribe(conn, homed, "A")
    lost, operator, none = card(conn, "s-gone", title="b"), card(conn, "operator:apollo", title="c"), card(conn, None, title="d")
    terminal = card(conn, "cli-1", title="e")
    closed = card(conn, "s1", title="f")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (closed,))
        conn.execute("UPDATE tasks SET session_id = NULL WHERE id = ?", (none,))
    stored("cli-1", source="cli")
    a = chat("A", "s1")
    before = list(conn.iterdump())

    code, said = _backfill(monkeypatch, capsys)
    assert code == 0 and f"no conversation: {lost} session=s-gone" in said
    assert ("dry run: cards=5 homes=5 conversation=3 operator=1 none=1 no_conversation=1 unreadable=0 creators=5 "
            "subs=1 subs_without=0 wakes_without=0") in said
    assert list(conn.iterdump()) == before and conversations.of_session("cli-1") is None
    assert _backfill(monkeypatch, capsys, "--apply")[0] == 2   # off: a later re-home would not be recorded

    rec.switch(home, conversations="shadow", card_homes="shadow")
    assert _backfill(monkeypatch, capsys, "--apply")[0] == 0
    assert home_of(conn, homed) == ("conversation", a, None) and subs(conn, homed) == {"A": a}
    assert facts(conn, homed)["creator_session_id"] == "s-maker" and facts(conn, homed)["creator_class"]
    assert home_of(conn, lost) == ("conversation", None, None)
    assert home_of(conn, operator) == ("operator", None, "apollo") and home_of(conn, none) == ("none", None, None)
    assert home_of(conn, terminal) == ("conversation", conversations.of_session("cli-1"), None)
    assert home_of(conn, closed) == (None, None, None)
    again = _backfill(monkeypatch, capsys, "--apply")[1]
    assert "homes=0" in again and "no_conversation=1" in again and lost in again   # still not resolved


def test_backfill_leaves_a_recorded_home_alone(conn):
    """/resume of its session in another chat, or a merge of its chat, re-homes no card."""
    a = chat("A", "s1")
    tid = card(conn, "s1")
    subscribe(conn, tid, "A")
    chat("A", "s-new")
    b = chat("B", "s1")
    assert conversations.of_session("s1") == b
    assert kbn.backfill_homes(conn, apply=True)[0]["homes"] == 0
    assert home_of(conn, tid) == ("conversation", a, None) and subs(conn, tid) == {"A": a}
    assert conversations.merge(a, b)
    kbn.backfill_homes(conn, apply=True)
    assert home_of(conn, tid) == ("conversation", a, None) and conversations.get(a).conversation_id == b


def test_backfill_uses_the_profile_that_has_the_session(home, conn):
    """A profile with a gateway of its own writes ``agent:main:`` keys too."""
    work = home / "profiles" / "worker"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}\n", encoding="utf-8")
    with open_persistence(profile_scope(work)) as store:
        store.sessions.create(NewSession(session_id="work-old", source="discord", session_key=key("A")))
    default = chat("A", "s-default")
    tid = card(conn, "work-old")
    assert home_of(conn, tid) == ("conversation", None, None)   # not the default profile's chat
    own = conversations.upsert(SessionSource(platform=Platform.DISCORD, chat_id="A", chat_type="group"),
                               profile="worker", session_key=key("A"), session_id="s-work")
    kbn.backfill_homes(conn, apply=True)
    assert home_of(conn, tid) == ("conversation", own, None) and own != default


def test_an_unreadable_profile_store_is_not_a_session_without_a_chat(home, conn, monkeypatch, capsys, caplog):
    chat("A", "s1")
    stored("s-known", session_key=key("A"))
    work = home / "profiles" / "worker"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}\n", encoding="utf-8")
    (work / "state.db").write_bytes(b"not a database" * 500)
    tid, known = card(conn, "s-lost"), card(conn, "s-known", title="b")
    assert home_of(conn, tid) == (None, None, None) and any(tid in w for w in warnings(caplog))
    assert home_of(conn, known)[0] == "conversation"
    code, said = _backfill(monkeypatch, capsys, "--apply")
    assert code == 1 and f"not recorded: {tid}" in said and "cards=2" in said and "unreadable=1" in said


def test_backfill_without_a_conversation_store_says_so(home, conn, monkeypatch, capsys):
    card(conn, "s1")
    code, said = _backfill(monkeypatch, capsys)
    assert code == 1 and "records.conversations" in said


@pytest.mark.parametrize("store", [False, True])
def test_backfill_writes_nothing_while_conversations_is_off(home, conn, monkeypatch, capsys, store):
    """Nobody keeps the store then: a session it does not know would be recorded as one without a chat."""
    if store:
        chat("A", "s-old")
    rec.switch(home, card_homes="off")
    card(conn, "s1")
    rec.switch(home, card_homes="shadow")
    before = list(conn.iterdump())
    code, said = _backfill(monkeypatch, capsys, "--apply")
    assert code == 2 and "records.conversations is off" in said and len(said.splitlines()) == 1
    assert list(conn.iterdump()) == before


def test_a_card_rebuilt_from_linear_has_no_home(home, tmp_path, monkeypatch):
    chat("A", "s1")
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()

    def enrolled(name):
        kb.init_db(home / name)
        board = kb.connect(home / name)
        transport = wire._transport(board, fake)
        e = cap.enrollment(board)
        return board, transport, lin.InEnrollment(e.namespace, e.enrollment_id,
                                                  intake.Enrollment(wire.NS, wire.ORG, wire.TEAM))
    a, transport, _ = enrolled("a.db")
    tid = card(a, "s1")
    lo.flush(a, tid, transport)
    fake.person_edit(wire._rid(a, "card", tid))
    b, transport, enr = enrolled("b.db")
    lin.rebuild(b, enr, transport)
    (rebuilt,) = kb.list_tasks(b, include_archived=True)
    assert kbn.home_of(rebuilt.session_id) == kbn.CardHome("none")
    kbn.backfill_homes(b, apply=True)
    assert home_of(b, rebuilt.id) == ("none", None, None)
    a.close()
    b.close()


def test_a_board_that_refuses_the_columns_still_saves_the_card(conn, caplog):
    chat("A", "s1")
    conn.execute("CREATE TRIGGER full BEFORE UPDATE OF home_kind ON tasks WHEN NEW.home_kind IS NOT NULL "
                 "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    tid = card(conn, "s1")
    assert kb.get_task(conn, tid).session_id == "s1" and "disk full" in warnings(caplog)[0]
    assert not conn.in_transaction
    with kbc.write_txn(conn):   # the connection is usable
        conn.execute("DROP TRIGGER full")
