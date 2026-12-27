"""Cron ``deliver: room:<id>`` posts into a real hosted room store under a temp HERMES_HOME."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from cron import scheduler_delivery as delivery
from gateway import hosted_rooms
from hermes_constants import get_hermes_home
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import hosted_owner_key

ROOM_ID = "room-cron"
MEMBERS = [{"member_id": f"m-{p}", "profile": p, "handle": p} for p in ("alpha", "beta")]


def _create(db):
    with _handle(db) as store:
        hosted_rooms.create_room(
            store, placement=_placement(db), room_id=ROOM_ID, name="Feed", members=MEMBERS,
            authority_gateway_id=hosted_rooms.local_authority_gateway_id())
    return db


def _posts(db) -> list[dict]:
    with _handle(db) as store:
        events = hosted_rooms.read_events(store, placement=_placement(db), room_id=ROOM_ID)["events"]
    return [e for e in events if e["kind"] == "message.user"]


def _handle(db):
    """A storage handle on the home holding the room store ``db``."""
    return open_persistence(profile_scope(home=db.parent))


def _placement(db) -> str:
    return "shared" if db.name == "shared-state.db" else "profile"


@pytest.fixture
def room_store():
    return _create(hosted_rooms.default_db_path())


def _job(**extra) -> dict:
    return {"id": "j1", "name": "Digest", "deliver": f"room:{ROOM_ID}", "execution_id": "exec-1", **extra}


def test_room_target_resolves_and_posts_job_output(room_store, monkeypatch):
    monkeypatch.setattr(delivery._sched, "load_config", lambda: {"cron": {"wrap_response": True}})

    assert delivery._resolve_delivery_targets(_job()) == [
        {"platform": "room", "chat_id": ROOM_ID, "thread_id": None}]
    assert delivery._deliver_result(_job(), "Three new issues today") is None
    assert delivery._deliver_result(_job(), "Three new issues today") is None  # same run: one post

    posts = _posts(room_store)
    assert len(posts) == 1
    assert posts[0]["payload"]["text"] == "Three new issues today"
    assert posts[0]["actor"] == {"kind": "user", "id": "cron:j1", "display_name": "Digest"}


def _member_prompt(db, *, reply: str | None = None) -> str:
    """The prompt of the turn the room's planner starts next; with *reply*, that turn is then settled with it."""
    from gateway import hosted_room_discussion as discussion
    profiles = ("alpha", "beta")
    with _handle(db) as store:
        room = dict(hosted_rooms.room_state(store, placement=_placement(db), room_id=ROOM_ID), members=MEMBERS)
        events = hosted_rooms.read_events(store, placement=_placement(db), room_id=ROOM_ID)["events"]
        task = discussion.plan_next_task(room, events, local_profiles=profiles).task
        if reply is not None:
            for event in discussion.plan_publication(room, events, task, status="settled", execution_generation=1,
                                                     result={"text": reply}, local_profiles=profiles).events:
                hosted_rooms.append_event(store, placement=_placement(db), **event.append_kwargs(ROOM_ID))
    return task.payload["prompt"]


def test_a_mentioned_members_turn_carries_the_jobs_own_limits(room_store):
    """An @mention starts a turn that acts on the output, so that member needs the limits the job ran under;
    the message people read in the room stays the output alone (t_a9a93455)."""
    job = _job(prompt="Draft replies to new mail. Never send an email. Key: ghp_" + "a" * 36
                      + " Fetch https://example.test/inbox?token=opaque-demo-credential")

    assert delivery._deliver_result(job, "@alpha 3 drafts ready") is None

    [post] = _posts(room_store)
    assert post["payload"]["text"] == "@alpha 3 drafts ready"
    assert "a" * 36 not in str(post) and "opaque-demo-credential" not in str(post)
    prompt = _member_prompt(room_store)
    assert prompt.index("Never send an email.") < prompt.index("3 drafts ready")


def test_a_long_reply_never_pushes_the_job_out_of_the_next_members_turn(room_store):
    """Each member the job addressed acts on its output, so the output and its limits outlast a peer's long
    reply in the prompt budget; the reply is what gets cut (t_a9a93455)."""
    job = _job(prompt="Never send an email. " + "i" * 30_000)
    assert delivery._deliver_result(job, "@all 3 drafts ready " + "o" * 50_000 + " END-OF-OUTPUT") is None

    _member_prompt(room_store, reply="First take. " + "r" * 55_000)
    prompt = _member_prompt(room_store)

    assert prompt.index("Never send an email.") < prompt.index("END-OF-OUTPUT") < prompt.index("First take.")


def test_an_older_job_post_never_cuts_the_users_own_reply(room_store):
    """Once the user answers in the thread, their message is what the member acts on: it arrives whole, and the
    job's post gets the room that is left, its limits first (t_a9a93455)."""
    job = _job(prompt="Never send an email. " + "i" * 30_000)
    assert delivery._deliver_result(job, "@alpha 3 drafts ready " + "o" * 50_000 + " END-OF-OUTPUT") is None
    [post] = _posts(room_store)
    with _handle(room_store) as store:
        hosted_rooms.append_event(
            store, placement=_placement(room_store), room_id=ROOM_ID, event_id="user-reply", kind="message.user",
            authority_gateway_id=hosted_rooms.local_authority_gateway_id(), authority_epoch=1,
            actor={"kind": "user", "id": "owner"},
            payload={"text": "@beta " + "u" * 55_000 + " Do not send the drafts.",
                     "thread_id": post["payload"]["thread_id"]})

    prompt = _member_prompt(room_store)

    assert prompt.startswith('[Discussion: ') and "You are @beta" in prompt
    assert prompt.index("Never send an email.") < prompt.index("Do not send the drafts.")
    assert "END-OF-OUTPUT" not in prompt


def test_a_post_that_mentions_nobody_records_no_instructions(room_store):
    """It starts no turn, and every post counts against the gateway's room log budget."""
    assert delivery._deliver_result(_job(prompt="Never send an email."), "3 drafts ready") is None
    assert "Never send an email." not in str(_posts(room_store))


def test_unknown_room_reports_a_delivery_error(room_store):
    error = delivery._deliver_result(_job(deliver="room:nope"), "x")

    assert error and "no live Group Chat" in error


def test_malformed_room_token_resolves_to_nothing():
    assert delivery._resolve_delivery_targets({"id": "j", "deliver": "room:"}) == []


def test_post_skips_the_unserved_session_store_copy_left_by_the_shared_store_import(room_store):
    leftover = _create(get_hermes_home() / "state.db")  # pre-isolation copy: no gateway owner entry

    assert delivery._deliver_result(_job(), "Digest ready") is None

    assert [p["payload"]["text"] for p in _posts(room_store)] == ["Digest ready"]
    assert _posts(leftover) == []


def test_post_goes_to_the_session_store_when_its_gateway_owns_the_room(room_store):
    owned = _create(get_hermes_home() / "state.db")
    with closing(sqlite3.connect(owned)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO state_meta(key, value) VALUES (?, 'owner')", (hosted_owner_key(ROOM_ID),))

    assert delivery._deliver_result(_job(), "Digest ready") is None

    assert [p["payload"]["text"] for p in _posts(owned)] == ["Digest ready"]
    assert _posts(room_store) == []


def test_named_profile_target_reaches_a_room_the_root_gateway_imported(room_store):
    """The root gateway imported the standalone room (shared copy fenced, its own state.db owns it);
    Room settings in the research view advertises room:<id>@research, which must post to that store."""
    from gateway.hosted_rooms_gateway_import import import_standalone_rooms
    root_store = hosted_rooms.default_db_path().with_name("state.db")
    with closing(sqlite3.connect(root_store)) as conn, conn:  # the root gateway's SessionDB owner table
        conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT)")
    assert import_standalone_rooms(root_store) == 1
    research = get_hermes_home() / "profiles" / "research"
    research.mkdir(parents=True)
    (research / "config.yaml").write_text("{}\n", encoding="utf-8")

    assert delivery._deliver_result(_job(deliver=f"room:{ROOM_ID}@research"), "Digest ready") is None

    assert [p["payload"]["text"] for p in _posts(root_store)] == ["Digest ready"]
    assert _posts(room_store) == []


def test_room_a_profile_gateway_took_over_names_the_profile_remedy(room_store):
    from gateway.hosted_room_replicas import demote_room
    with _handle(room_store) as store:
        state = hosted_rooms.room_state(store, placement="shared", room_id=ROOM_ID)
        demote_room(store, placement="shared", room_id=ROOM_ID,
                    observed_gateway_id=state["authority_gateway_id"] + ":gateway-store",
                    observed_epoch=int(state["authority_epoch"]) + 1)

    error = delivery._deliver_result(_job(), "x")

    assert error and "managed by another gateway" in error and f"room:{ROOM_ID}@<that profile>" in error
    assert _posts(room_store) == []


def test_unknown_profile_target_says_so(room_store):
    error = delivery._deliver_result(_job(deliver=f"room:{ROOM_ID}@nosuch"), "x")

    assert error and "no profile named 'nosuch'" in error
    assert _posts(room_store) == []
