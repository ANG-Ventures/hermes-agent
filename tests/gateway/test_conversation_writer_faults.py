"""The conversation record after a kill, a damaged record, a second gateway and a switch set back to off.

Each test is a sequence that gave a chat a second id, or moved nothing and said it had, before ``records.conversations``
may be switched on (the review of hermes-agent PR 1831).
"""
from __future__ import annotations

import itertools
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig
from gateway.run_profile_reconcile import migrate_profile_identity_verb
from gateway.session import SessionStore
from persistence.core.errors import StoreContention
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tests.gateway.test_conversation_writer import (
    _discord, _entry, _id, _loaded, _open, _paused, _profile, _rows, _seed_routes, _settled,
)
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import conversations, profile_identity


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = rec.isolate(tmp_path, monkeypatch)
    rec.switch(path, conversations="shadow")
    return path


REPO = Path(__file__).resolve().parents[2]
ALL = GatewayConfig(multiplex_profiles=True, write_sessions_json=False)

# --- a profile rename, in processes of its own ------------------------------------------------------------

_CHILD = """
import sys, time
from hermes_cli import conversations, profiles
for name in ("_cleanup_gateway_service", "_maybe_unregister_gateway_service", "_maybe_register_gateway_service",
             "_stop_bot_desktop", "seed_profile_skills"):
    setattr(profiles, name, lambda *a, **k: None)
def block(*a, **k):
    print("REACHED", flush=True)
    time.sleep(600)
"""


@pytest.fixture
def child(home, tmp_path):
    """Run Python in a process of its own on *home*; with *killed*, SIGKILL it where the code calls ``block``."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "HERMES_HOME": str(home), "PYTHONPATH": str(REPO),
           "HERMES_DISABLE_LAZY_INSTALLS": "1", "LANG": "C.UTF-8", "TZ": "UTC"}

    def run(code, *, killed=False):
        process = subprocess.Popen([sys.executable, "-c", _CHILD + code], env=env, cwd=tmp_path, text=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if killed:
            assert any(line == "REACHED\n" for line in process.stdout), process.communicate()
            process.kill()
        out, err = process.communicate(timeout=300)
        assert killed or process.returncode == 0, err
        return process.returncode, out + err
    return run


def _retry(child):
    code, output = child("""
from argparse import Namespace
from hermes_cli.profile_cmd import _profile_migrate_identity
try:
    _profile_migrate_identity(Namespace(old_name="red", new_name="blue"))
except SystemExit as exc:
    print("EXIT", exc.code)
""")
    return "EXIT" not in output, output


def _create(child, name):
    child(f"profiles.create_profile({name!r}, no_alias=True, no_skills=True, seed_model=False)")


def _chat(home, chat, profile):
    """One gateway's life: a new session in *chat*. Returns the route's key and session, and the conversation."""
    store = _open(home, ALL)
    key = store.get_or_create_session(_discord(chat, profile=profile)).session_key
    session = store.reset_session(key).session_id
    seed_session(store._persistence_for_key(key), session, "discord")
    cid = _id(store, key, profile)
    store.close_all_db_handles()
    return key, session, cid


def _restart(home):
    store = _settled(_loaded(_open(home, ALL)))
    routes = {key: entry.session_id for key, entry in store._entries.items()}
    store.close_all_db_handles()
    return routes


def _blue(key):
    return key.replace(":red:", ":blue:")


def _session_names(home, profile):
    with sqlite3.connect(home / "profiles" / profile / "state.db") as db:
        names = {name for row in db.execute("SELECT session_key, profile_name FROM sessions") for name in row if name}
    db.close()
    return names


def test_a_retry_never_takes_an_older_rename_of_the_same_names_for_its_own(home, child):
    _create(child, "red")
    first, _, _ = _chat(home, "C1", "red")
    child("profiles.rename_profile('red', 'blue')")
    assert list(_restart(home)) == [_blue(first)]
    child("""
try:
    profiles.delete_profile("blue", yes=True)
except profiles.ProfileIdentitySettlementPending:
    pass  # its own state.db went with it
""")
    _create(child, "red")
    key, session, cid = _chat(home, "C2", "red")
    code, _ = child("conversations.record_rename = block\nprofiles.rename_profile('red', 'blue')", killed=True)
    assert code == -9 and (home / "profiles" / "blue").is_dir()

    assert _retry(child)[0]

    assert _restart(home) == {_blue(key): session}
    assert not [name for name in _session_names(home, "blue") if "red" in name]
    row = conversations.get(cid)
    assert (row.profile, row.session_key, row.current_session_id) == ("blue", _blue(key), session)

    # That rename is on record now: a third red keeps its routes at the next retry.
    _create(child, "red")
    later, theirs, other = _chat(home, "C3", "red")
    assert _retry(child)[0]
    assert _restart(home) == {_blue(key): session, later: theirs}
    assert conversations.get(other).profile == "red"


def test_a_retry_refuses_when_a_record_of_these_names_is_damaged(home, child):
    _create(child, "red")
    key, session, cid = _chat(home, "C1", "red")
    child("profiles.rename_profile('red', 'blue')")
    _restart(home)
    _create(child, "red")
    later, theirs, other = _chat(home, "C2", "red")
    path = conversations.renames_path()
    made, moved = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(made + moved[:20] + b"\xff" + moved[21:])

    done, output = _retry(child)

    assert not done and f"{path}: line 2 is damaged" in output
    assert _restart(home) == {_blue(key): session, later: theirs}
    assert (conversations.get(cid).profile, conversations.get(other).profile) == ("blue", "red")
    assert _rows("SELECT count(*) FROM conversations WHERE state = 'live'") == [(2,)]


def _finished_rename(home, old="red", new="blue"):
    _profile(home, old).rename(home / "profiles" / new)
    conversations.upsert(_discord("C0"), profile="default", session_key="k", session_id="s0")
    assert profile_identity._migrate_profile_identity(old, new, live_mux=False)
    return conversations.renames_path()


@pytest.mark.parametrize("damage", [b"\xff", b"0"], ids=["not text", "still text"])
def test_a_damaged_byte_anywhere_in_a_record_refuses_the_retry(home, damage):
    path = _finished_rename(home)
    whole = path.read_bytes()
    for at in range(len(whole)):
        if whole[at:at + 1] != damage:
            path.write_bytes(whole[:at] + damage + whole[at + 1:])
            assert not profile_identity.migrate_profile_identity("red", "blue"), at
    path.write_bytes(whole)
    assert profile_identity.migrate_profile_identity("red", "blue")


def test_a_damaged_record_of_other_names_refuses_nothing(home):
    path = _finished_rename(home)
    whole = path.read_bytes()
    _finished_rename(home, "grey", "white")
    path.write_bytes(path.read_bytes()[:-9] + b"\xff" + path.read_bytes()[-8:])
    assert path.read_bytes().startswith(whole)
    assert profile_identity.migrate_profile_identity("red", "blue")
    assert not profile_identity.migrate_profile_identity("grey", "white")


@pytest.mark.parametrize("line", [b"0", b"null", b"[]", b'"red"'])
def test_a_line_that_is_no_record_refuses_the_retry_and_stops_no_other_chat(home, line):
    path = _finished_rename(home)
    path.write_bytes(path.read_bytes() + line + b"\n")
    assert not profile_identity.migrate_profile_identity("red", "blue")
    store = _open(home, ALL)
    route = store.get_or_create_session(_discord("C5"))
    assert _id(store, route.session_key)


@pytest.mark.parametrize("mark", ["of the release before", "damaged", "gone"])
def test_a_retry_that_no_mark_ties_to_a_record_leaves_a_later_profile_alone(home, capsys, mark):
    path = _finished_rename(home)
    kept = home / "profiles" / "blue" / ".conversation-renames.json"
    if mark == "damaged":
        kept.write_bytes(b"")
    else:
        kept.unlink()
    if mark == "of the release before":
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        path.write_text("".join(json.dumps({k: v for k, v in row.items() if k != "crc"}) + "\n" for row in rows))
    _profile(home, "red")
    key, session, cid = _chat(home, "C2", "red")

    assert not profile_identity.migrate_profile_identity("red", "blue")

    assert "Nothing was moved" in capsys.readouterr().err
    assert _restart(home) == {key: session}
    assert conversations.get(cid).profile == "red"
    # Without that profile nothing else has the old name, and the retry repairs what is left.
    shutil.rmtree(home / "profiles" / "red")
    if mark == "of the release before":  # its lines have no checksum: the operator says that they are of this rename
        path.unlink()
    assert profile_identity.migrate_profile_identity("red", "blue")


@pytest.mark.parametrize("stopped", ["before the record", "before the routes moved"])
def test_a_retry_of_an_unfinished_rename_leaves_a_later_profile_alone(home, capsys, stopped):
    _profile(home, "red").rename(home / "profiles" / "blue")
    if stopped == "before the routes moved":
        conversations.record_rename(conversations.new_rename("red", "blue"), home / "profiles" / "blue")
    _profile(home, "red")
    key, session, cid = _chat(home, "C2", "red")

    assert not profile_identity.migrate_profile_identity("red", "blue")

    assert "Nothing was moved" in capsys.readouterr().err
    assert _restart(home) == {key: session}
    assert conversations.get(cid).profile == "red"


def test_a_copy_of_the_renamed_profile_does_not_inherit_its_rename(home):
    """red is cloned from blue, blue is deleted, and red takes the name again: that rename was not migrated yet."""
    _finished_rename(home)
    blue, red = (home / "profiles" / name for name in ("blue", "red"))
    shutil.copytree(blue, red)
    shutil.rmtree(blue)
    red.rename(blue)
    assert conversations.rename_to_repeat("red", "blue", blue) is None


def test_a_name_that_went_and_came_back_is_a_rename_of_its_own(home):
    _finished_rename(home)
    (home / "profiles" / "blue").rename(home / "profiles" / "red")
    assert profile_identity._migrate_profile_identity("blue", "red", live_mux=False)
    (home / "profiles" / "red").rename(home / "profiles" / "blue")  # and the process ends here
    assert conversations.rename_to_repeat("red", "blue", home / "profiles" / "blue") is None


# --- the process ends before the writer's pass ------------------------------------------------------------

def test_a_restart_releases_the_row_of_a_session_deleted_before_the_writer_looked(home):
    store = _open(home, ALL)
    routes = [store.get_or_create_session(_discord(chat, profile=owner)) for chat, owner in (("A", None), ("B", "red"))]
    ids = [_id(store, routes[0].session_key), _id(store, routes[1].session_key, "red")]
    # Another gateway's chat, in the same file: only that one can say that its route is gone.
    theirs = conversations.upsert(_discord("Z"), profile="work", session_key="agent:main:discord:group:Z:U1", session_id="z")
    _paused(store)  # and never released: the process ends
    for route in routes:
        store.fence_retired_routes([route.session_id], namespace="red" if route is routes[1] else "main")
        store.retire_runtime_sessions([route.session_id])

    store = _settled(_loaded(_open(home, ALL)))
    assert not store._entries
    store.get_or_create_session(_discord("C"))
    _settled(store)

    assert [conversations.get(cid).current_session_id for cid in ids] == ["", ""]
    assert conversations.get(theirs).current_session_id == "z"


def test_a_row_is_not_released_while_its_route_is_only_held_or_saved_by_another(home):
    store = _open(home)
    ours = store.get_or_create_session(_discord("A"))
    cid = _id(store, ours.session_key)
    stale = _open(home)
    _loaded(stale)
    added = store.get_or_create_session(_discord("B"))
    other = _id(store, added.session_key)
    stale._save_entry(ours.session_key)
    _settled(stale)
    assert conversations.get(other).current_session_id == added.session_id
    assert conversations.get(cid).current_session_id == ours.session_id


def test_a_row_whose_route_is_in_another_routing_scope_is_not_released(home):
    a = SessionStore(home / "sessions-a", GatewayConfig())
    ours = a.get_or_create_session(_discord("A"))
    cid = _id(a, ours.session_key)
    b = SessionStore(home / "sessions-b", GatewayConfig())
    b.get_or_create_session(_discord("B"))
    _settled(b)
    assert conversations.get(cid).current_session_id == ours.session_id


def test_after_an_address_change_and_a_crash_one_live_row_runs_the_session(home):
    dm = _entry("agent:main:discord:dm:C1", "s-dm", _discord(chat_type="dm", user="U2"), age_h=5)
    thread = _entry("agent:main:discord:thread:C1:C1", "s-thread", _discord(chat_type="thread", thread_id="C1"))
    _seed_routes(home, dm, thread)
    store = _loaded(_open(home))
    ids = [_id(store, entry.session_key) for entry in (dm, thread)]
    _paused(store)  # and never released
    assert store.release_route(thread.session_key, "s-thread")
    assert store.switch_session(dm.session_key, "s-thread")

    store = _loaded(_open(home))
    _settled(store)

    assert store.peek_session_id(dm.session_key) == "s-thread"
    assert _rows("SELECT conversation_id FROM conversations WHERE state = 'live' AND current_session_id = 's-thread'") == [
        (ids[0],)]
    assert conversations.of_session("s-thread") == ids[0]


# --- two gateways on one home ---------------------------------------------------------------------------------

# The two gateways are alike, so the orders in which the first one begins are all there are.
_STEPS = [steps for steps in itertools.permutations(("one resets", "one renames", "two resets", "two renames"))
          if steps[0].startswith("one")]


@pytest.mark.parametrize("known", [True, False], ids=["rows written before", "no row yet"])
@pytest.mark.parametrize("steps", _STEPS, ids=[", ".join(steps) for steps in _STEPS])
def test_two_gateways_with_pending_resets_keep_two_chats_two_ids(home, steps, known):
    """Each renames one profile; the other gateway's index still has that chat under the old name, and resets it."""
    if not known:
        rec.switch(home, conversations="off")
    seed = _open(home, ALL)
    keys = [seed.get_or_create_session(_discord(chat, profile=name)).session_key for chat, name in (("X", "red"), ("Y", "grey"))]
    before = [_id(seed, key, name) for key, name in zip(keys, ("red", "grey"))] if known else []
    seed.close_all_db_handles()
    rec.switch(home, conversations="shadow")
    one, two = (_open(home, ALL) for _ in range(2))
    release = {}
    for store in (one, two):
        if known:
            _settled(_loaded(store))
            release[store] = _paused(store)
        else:
            release[store] = _paused(store)
            _loaded(store)
    names = {(one, 0): "red", (one, 1): "grey", (two, 0): "red", (two, 1): "grey"}
    for step in steps:
        store = one if step.startswith("one") else two
        if step.endswith("renames"):
            old, new, at = ("red", "blue", 0) if store is one else ("grey", "white", 1)
            assert store.rekey_profile_routing(old, new) == 1
            names[store, at] = new
        else:
            for at, key in enumerate(keys):
                assert store.reset_session(key.replace(("red", "grey")[at], names[store, at]))
    for store in (one, two):
        release[store].set()
        _settled(store)
    one._save_index()  # and once more, now that both renames are followed
    _settled(one)

    live = _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live' ORDER BY profile")
    assert [profile for _, profile in live] == ["blue", "white"]
    if known:
        assert [cid for cid, _ in live] == before

    for store in (one, two):
        store.close_all_db_handles()
    _settled(_loaded(_open(home, ALL)))
    assert _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live' ORDER BY profile") == live


def test_an_index_with_a_chat_under_both_names_gives_it_one_id(home):
    """A gateway that has not heard of the rename still has the old key, and gets the new one from a message."""
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    cid = _id(one, key, "red")
    two = _settled(_loaded(_open(home, ALL)))
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    late = two.reset_session(key).session_id
    two.get_or_create_session(_discord(profile="blue"))
    _settled(two)
    assert _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live'") == [(cid, "blue")]
    for store in (one, two):
        store.close_all_db_handles()

    store = _settled(_loaded(_open(home, ALL)))

    assert sorted(store._entries) == [_blue(key), key]
    assert _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live'") == [(cid, "blue")]
    assert conversations.of_session(late) == cid
    assert conversations.get(cid).current_session_id == store.peek_session_id(_blue(key))


def test_a_reset_under_the_old_name_that_was_never_recorded_is_the_renamed_chats(home):
    """The second gateway saves the route and ends before its writer's pass: only the restart sees that session."""
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    cid = _id(one, key, "red")
    two = _settled(_loaded(_open(home, ALL)))
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    _paused(two)  # and never released
    late = two.reset_session(key).session_id
    one.close_all_db_handles()

    store = _settled(_loaded(_open(home, ALL)))

    assert list(store._entries) == [key]  # its save was of its whole index, without the new key
    assert _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live'") == [(cid, "blue")]
    assert conversations.get(cid).current_session_id == late


def test_a_gateway_that_missed_the_rename_does_not_replace_the_current_session(home):
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    cid = _id(one, key, "red")
    two = _open(home, ALL)
    release = _paused(two)
    _loaded(two)
    assert one.rekey_profile_routing("red", "blue") == 1
    current = one.reset_session(_blue(key)).session_id
    _settled(one)
    theirs = two.peek_session_id(key)
    release.set()
    two._conversations.went()
    _settled(two)

    assert conversations.get(cid).current_session_id == current
    assert conversations.of_session(theirs) == cid


def test_a_gateway_that_missed_the_rename_records_the_session_the_other_one_saved_and_never_wrote(home):
    rec.switch(home, conversations="off")
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    rec.switch(home, conversations="shadow")
    two = _open(home, ALL)
    release = _paused(two)
    _loaded(two)
    _paused(one)  # and never released: its process ends
    assert one.rekey_profile_routing("red", "blue") == 1
    current = one.reset_session(_blue(key)).session_id
    theirs = two.peek_session_id(key)
    release.set()
    two._conversations.went()
    _settled(two)

    cid = conversations.of_key(_blue(key), profile="blue")
    assert conversations.get(cid).current_session_id == current
    assert conversations.of_session(theirs) == cid
    assert _rows("SELECT count(*) FROM conversations WHERE state = 'live'") == [(1,)]


@pytest.mark.parametrize("known", [True, False], ids=["loaded before", "after a restart"])
def test_a_missed_rename_is_the_last_one_of_that_name_and_not_an_older_one(home, known):
    """red became blue, and a second red became green: a reset still saved under red is green's."""
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    first = _id(one, key, "red")
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    again = _profile(home, "red")
    assert one.get_or_create_session(_discord(profile="red")).session_key == key
    second = _id(one, key, "red")
    two = _settled(_loaded(_open(home, ALL)))
    again.rename(home / "profiles" / "green")
    assert one.rekey_profile_routing("red", "green") == 1
    _settled(one)
    release = _paused(two)
    late = two.reset_session(key).session_id
    if known:
        release.set()
        _settled(two)
    else:
        one.close_all_db_handles()
        _settled(_loaded(_open(home, ALL)))

    assert first != second
    assert conversations.of_session(late) == second
    assert _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live' ORDER BY profile") == [
        (first, "blue"), (second, "green")]


def test_a_new_profile_with_the_old_name_is_not_taken_for_the_renamed_one(home):
    store = _open(home, ALL)
    route = store.get_or_create_session(_discord(profile="red"))
    cid = _id(store, route.session_key, "red")
    store.rekey_profile_routing("red", "blue")
    _settled(store)
    _profile(home, "red")
    again = store.get_or_create_session(_discord(profile="red"))
    assert again.session_key == route.session_key
    theirs = _id(store, again.session_key, "red")
    store.close_all_db_handles()
    store = _loaded(_open(home, ALL))
    assert _id(store, again.session_key, "red") == theirs not in (None, cid)
    assert (conversations.get(cid).profile, conversations.get(theirs).profile) == ("blue", "red")


# --- a gateway that missed a rename has no say in what the chat runs ------------------------------------------------

def _missed(home, chat="C1"):
    """Two gateways with red's chat; the second one's writer stands still from here on."""
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(chat, profile="red")).session_key
    cid = _id(one, key, "red")
    two = _settled(_loaded(_open(home, ALL)))
    return one, two, key, cid, _paused(two)


def _resumed(two, release):
    release.set()
    two._conversations.went()
    _settled(two)


def test_a_session_saved_before_a_crash_is_the_current_one_whoever_writes_next(home):
    """79f1322ef8d7: the renaming gateway saves a new session and ends before it writes the row."""
    one, two, key, cid, release = _missed(home)
    two._conversations._written.clear()  # its next pass writes the route, as the first one after a load does
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    _paused(one)  # and never released
    current = one.reset_session(_blue(key)).session_id
    _resumed(two, release)

    assert conversations.get(cid).current_session_id == current
    assert conversations.of_session(two.peek_session_id(key)) == cid


@pytest.mark.parametrize("crashed", [False, True], ids=["released", "ended before the release"])
def test_a_missed_rename_does_not_bring_back_a_route_that_is_gone(home, crashed):
    """fd9270123736: the stale gateway saved nothing, so no gateway has a route for this chat."""
    one, two, key, cid, release = _missed(home)
    two._conversations._written.clear()
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    if crashed:
        _paused(one)
    assert one.release_route(_blue(key), one.peek_session_id(_blue(key)))
    if not crashed:
        _settled(one)
        assert conversations.get(cid).current_session_id == ""
    _resumed(two, release)

    assert conversations.get(cid).current_session_id == ""
    assert conversations.of_session(two.peek_session_id(key)) == cid


def test_a_missed_rename_releases_no_route_that_the_other_gateway_still_has(home):
    one, two, key, cid, release = _missed(home)
    session = one.peek_session_id(key)
    two._conversations._written.clear()
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    _resumed(two, release)
    with two._lock:
        two._state.drop_routes_locked([key])
    two._conversations.went()
    _settled(two)
    assert conversations.get(cid).current_session_id == session


def test_a_state_db_that_cannot_be_read_keeps_a_missed_rename_waiting(home, monkeypatch):
    one, two, key, cid, release = _missed(home)
    two._conversations._written.clear()
    assert one.rekey_profile_routing("red", "blue") == 1
    current = one.reset_session(_blue(key)).session_id
    _settled(one)
    routing = type(two._routing_persistence.routing)
    whole = routing.routes_of_key

    def locked(self, session_key):
        raise StoreContention("database is locked")
    monkeypatch.setattr(routing, "routes_of_key", locked)
    _resumed(two, release)
    assert conversations.get(cid).current_session_id == current
    monkeypatch.setattr(routing, "routes_of_key", whole)
    two._conversations.went()
    _settled(two)
    assert conversations.get(cid).current_session_id == current
    assert two._conversations._written


def test_a_session_written_while_a_stale_gateway_asks_state_db_stays_current(home, monkeypatch):
    one, two, key, cid, release = _missed(home)
    two._conversations._written.clear()
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    asked, later = conversations.saved_session, []

    def then_the_other_resets(*args):
        answer = asked(*args)
        later.append(one.reset_session(_blue(key)).session_id)
        one._conversations.drain(1)  # it gets no further than the store's lock
        return answer
    monkeypatch.setattr(conversations, "saved_session", then_the_other_resets)
    _resumed(two, release)
    _settled(one)
    assert conversations.get(cid).current_session_id == later[-1]


def test_a_rename_that_came_back_is_not_taken_for_another_profiles(home):
    """d74e50dfe73a: red is blue and red again; meanwhile a second red became green."""
    one, two, key, first, release = _missed(home)
    two._conversations._written.clear()
    theirs = two.peek_session_id(key)
    red, blue, green = (home / "profiles" / name for name in ("red", "blue", "green"))
    _profile(home, "red").rename(blue)
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    _profile(home, "red")
    assert one.get_or_create_session(_discord(profile="red")).session_key == key
    second = _id(one, key, "red")
    red.rename(green)
    assert one.rekey_profile_routing("red", "green") == 1
    blue.rename(red)
    assert one.rekey_profile_routing("blue", "red") == 1
    current = one.reset_session(key).session_id
    _settled(one)
    _resumed(two, release)

    assert first != second
    assert conversations.of_session(theirs) == first
    assert conversations.get(first).current_session_id == current
    assert _rows("SELECT conversation_id, profile FROM conversations WHERE state = 'live' ORDER BY profile") == [
        (second, "green"), (first, "red")]

    # Also when it only starts now: the route is younger than every rename then.
    two.close_all_db_handles()
    _settled(_loaded(_open(home, ALL)))
    assert conversations.of_session(theirs) == first


def test_a_row_whose_chat_was_reset_in_another_routing_scope_is_not_released(home):
    """ea09fb68f0c8: that gateway ends before it writes the new session, so its row still has the old one."""
    a = SessionStore(home / "sessions-a", GatewayConfig())
    ours = a.get_or_create_session(_discord("A"))
    cid = _id(a, ours.session_key)
    _paused(a)  # and never released
    a.reset_session(ours.session_key)
    b = SessionStore(home / "sessions-b", GatewayConfig())
    b.get_or_create_session(_discord("B"))
    _settled(b)
    assert conversations.get(cid).current_session_id == ours.session_id


# --- the retry and the record ----------------------------------------------------------------------------------------

def test_a_retry_repairs_a_rename_that_was_undone_with_the_switch_off(home):
    """9866516eb5b0: red -> blue on record, back with the switch off, and again until the process ends."""
    _finished_rename(home)
    red, blue = (home / "profiles" / name for name in ("red", "blue"))
    rec.switch(home, conversations="off")
    blue.rename(red)
    assert profile_identity._migrate_profile_identity("blue", "red", live_mux=False)
    rec.switch(home, conversations="shadow")
    key, session, cid = _chat(home, "C1", "red")
    red.rename(blue)

    assert profile_identity.migrate_profile_identity("red", "blue")

    assert _restart(home) == {_blue(key): session}
    assert conversations.get(cid).profile == "blue"


def _renamed(child, old, new, *, killed=False):
    before = "conversations.record_rename = block\n" if killed else ""
    child(f"{before}profiles.rename_profile({old!r}, {new!r})", killed=killed)


@pytest.mark.parametrize("told_by", ["its former names", "its sessions"])
def test_a_retry_never_takes_the_rename_before_a_return_for_the_one_that_was_killed(home, child, told_by):
    """red -> blue on record, back with the switch off, and again until the process ends before the record. A new red
    has the routes' old name by then, so the retry can neither move them nor say that they have moved."""
    _create(child, "red")
    key, session, _ = _chat(home, "C1", "red")
    _renamed(child, "red", "blue")
    if told_by == "its sessions":  # it left the name blue on record before, so its former names say nothing new
        _renamed(child, "blue", "red")
        _renamed(child, "red", "blue")
    _restart(home)
    rec.switch(home, conversations="off")
    _renamed(child, "blue", "red")
    rec.switch(home, conversations="shadow")
    _renamed(child, "red", "blue", killed=True)
    if told_by == "its former names":
        with sqlite3.connect(home / "profiles" / "blue" / "state.db") as db:
            db.execute("UPDATE sessions SET session_key = NULL")
        db.close()
    _create(child, "red")
    later, theirs, other = _chat(home, "C2", "red")

    done, output = _retry(child)

    assert not done and "Nothing was moved" in output and "EXIT 1" in output, output
    assert _restart(home) == {key: session, later: theirs}
    assert conversations.get(other).profile == "red"


def test_a_rename_that_finished_after_an_unrecorded_return_is_still_finished(home, child):
    _create(child, "red")
    key, session, _ = _chat(home, "C1", "red")
    _renamed(child, "red", "blue")
    rec.switch(home, conversations="off")
    _renamed(child, "blue", "red")
    rec.switch(home, conversations="shadow")
    _renamed(child, "red", "blue")
    _create(child, "red")
    later, theirs, _ = _chat(home, "C2", "red")

    done, output = _retry(child)

    assert done, output
    assert _restart(home) == {_blue(key): session, later: theirs}


def test_a_retry_says_so_when_a_chat_has_a_route_under_both_names(home, child):
    _create(child, "red")
    key, session, _ = _chat(home, "C1", "red")
    _renamed(child, "red", "blue")
    routes = _restart(home)
    assert routes == {_blue(key): session}
    # A gateway that missed the rename gets a message in that chat.
    store = _open(home, ALL)
    late = store.get_or_create_session(_discord("C1", profile="red"))
    assert late.session_key == key
    store.close_all_db_handles()

    done, output = _retry(child)

    assert not done and "EXIT 1" in output, output
    assert "profile routing collision" in output and _blue(key) in output
    assert _restart(home) == {**routes, key: late.session_id}


def test_a_retry_repairs_a_route_that_a_stale_gateway_saved_after_the_rename(home):
    """cfb52a881eaa: the rename was finished, and its old key is in state.db again."""
    red = _profile(home, "red")
    one, two, key, cid, release = _missed(home)
    release.set()
    red.rename(home / "profiles" / "blue")
    conversations.record_rename(conversations.new_rename("red", "blue"), home / "profiles" / "blue")
    assert one.rekey_profile_routing("red", "blue") == 1
    _settled(one)
    late = two.reset_session(key).session_id
    _settled(two)
    for store in (one, two):
        store.close_all_db_handles()

    assert profile_identity.migrate_profile_identity("red", "blue")

    assert _restart(home) == {_blue(key): late}
    assert conversations.of_session(late) == cid


def test_a_damaged_record_without_a_checksum_moves_no_later_profile(home):
    """c34235276871: one digit of the id makes it a rename that nobody has followed."""
    path = _finished_rename(home)
    _profile(home, "red")
    key, session, cid = _chat(home, "C2", "red")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        row.pop("crc", None)
    rows[-1]["rename_id"] = rows[-1]["rename_id"][:-1] + ("0" if rows[-1]["rename_id"][-1] != "0" else "1")
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    assert _restart(home) == {key: session}
    assert conversations.get(cid).profile == "red"


# --- a retry after the old name was used again, and a gateway with a sessions directory of its own ------------------

def _row(cid):
    row = conversations.get(cid)
    return row.conversation_id, row.profile, row.session_key, row.current_session_id


def _chat_without_a_turn(home, chat):
    store = _open(home, ALL)
    route = store.get_or_create_session(_discord(chat, profile="red"))
    cid = _id(store, route.session_key, "red")
    store.close_all_db_handles()
    return route.session_key, route.session_id, cid


@pytest.mark.parametrize("live", [False, True], ids=["no gateway", "live gateway"])
@pytest.mark.parametrize("tied", [True, False], ids=["on record", "no record of it"])
def test_a_retry_leaves_the_chats_of_a_deleted_replacement_alone(home, child, monkeypatch, live, tied):
    """811098f2bc27: a deleted red had the same chat. Its routes went with it, its conversation is still red's."""
    _create(child, "red")
    key, session, cid = _chat(home, "C1", "red")
    _renamed(child, "red", "blue")
    assert _restart(home) == {_blue(key): session}
    _create(child, "red")
    _, theirs, other = _chat(home, "C1", "red")
    child("""
try:
    profiles.delete_profile("red", yes=True)
except profiles.ProfileIdentitySettlementPending:
    pass  # its own state.db went with it
""")
    assert _restart(home) == {_blue(key): session}
    if not tied:
        conversations.renames_path().unlink()
        (home / "profiles" / "blue" / ".conversation-renames.json").unlink()

    if live:
        store = _settled(_loaded(_open(home, ALL)))
        monkeypatch.setattr("hermes_cli.profiles._live_default_multiplexer", lambda: True)
        monkeypatch.setattr("gateway.control_socket.query_gateway_control", lambda _home, _verb, *, params, timeout:
                            migrate_profile_identity_verb(SimpleNamespace(session_store=store))(params))
        assert profile_identity.migrate_profile_identity("red", "blue")
        _settled(store).close_all_db_handles()
    else:
        done, output = _retry(child)
        assert done, output

    assert _restart(home) == {_blue(key): session}
    assert cid != other
    assert _row(cid) == (cid, "blue", _blue(key), session)
    assert _row(other)[:3] == (other, "red", key)
    assert conversations.of_session(theirs) == other


@pytest.mark.parametrize("chat", ["C1", "C2"], ids=["the same chat", "another chat"])
@pytest.mark.parametrize("fresh", [False, True], ids=["rows written before", "rows to write"])
def test_a_retry_leaves_a_deleted_replacement_alone_in_a_gateway_that_still_has_its_route(home, fresh, chat):
    """That gateway had the route before the retry, and that is no sign that the route is the renamed profile's."""
    _finished_rename(home)
    mine, session, cid = _chat(home, "C1", "blue")
    red = _profile(home, "red")
    key, theirs, other = _chat(home, chat, "red")
    stale = _settled(_loaded(_open(home, ALL)))
    shutil.rmtree(red)
    with open_persistence(profile_scope(home=home)) as store:
        store.profile_identity.purge_profile("red")
    if fresh:
        stale._conversations._written.clear()

    assert profile_identity.migrate_profile_identity("red", "blue")
    stale._conversations.went()
    _settled(stale)

    assert [row.conversation_id for row in conversations.live("blue")] == [cid]
    assert _row(cid) == (cid, "blue", mine, session)
    assert _row(other) == (other, "red", key, theirs)
    assert conversations.of_session(theirs) == other


def test_a_retry_takes_the_conversation_of_a_route_it_moves_along(home):
    """The profile was red again when the chat began, and no turn has put the session in its store yet."""
    _finished_rename(home)
    red, blue = (home / "profiles" / name for name in ("red", "blue"))
    blue.rename(red)
    key, session, cid = _chat_without_a_turn(home, "C1")
    red.rename(blue)
    assert conversations.get(cid).profile == "red"

    assert profile_identity.migrate_profile_identity("red", "blue")

    assert _restart(home) == {_blue(key): session}
    assert _row(cid) == (cid, "blue", _blue(key), session)


def test_a_retry_that_cannot_record_what_it_moves_moves_nothing(home, monkeypatch):
    _finished_rename(home)
    key, session, _ = _chat_without_a_turn(home, "C1")

    def full(*_):
        raise OSError("disk full")
    monkeypatch.setattr(conversations, "record_rename", full)
    assert not profile_identity.migrate_profile_identity("red", "blue")
    assert _restart(home) == {key: session}


def _two_directories(home):
    """Two gateways on one state.db, each with a sessions directory of its own; the second one misses the rename."""
    one, two = (SessionStore(home / name, ALL) for name in ("sessions-a", "sessions-b"))
    key = one.get_or_create_session(_discord(profile="red")).session_key
    cid = _id(one, key, "red")
    assert two.get_or_create_session(_discord(profile="red")).session_key == key
    _settled(two)
    release = _paused(two)
    two._conversations._written.clear()
    assert one.rekey_profile_routing("red", "blue") == 1
    return one, two, key, cid, release


def test_a_stale_route_of_another_sessions_directory_does_not_replace_the_current_session(home):
    """3b38f4cf35d8"""
    one, two, key, cid, release = _two_directories(home)
    current = one.reset_session(_blue(key)).session_id
    _settled(one)
    theirs = two.reset_session(key).session_id
    _resumed(two, release)

    assert _row(cid) == (cid, "blue", _blue(key), current)
    assert conversations.of_session(theirs) == cid


def test_sessions_directories_that_disagree_leave_the_current_session(home):
    one, two, key, cid, release = _two_directories(home)
    third = SessionStore(home / "sessions-c", ALL)
    third.get_or_create_session(_discord(profile="blue"))
    _settled(third)
    current = one.reset_session(_blue(key)).session_id
    _settled(one)
    theirs = two.reset_session(key).session_id
    _resumed(two, release)

    assert _row(cid) == (cid, "blue", _blue(key), current)
    assert conversations.of_session(theirs) == cid


@pytest.mark.parametrize("has_row", [False, True], ids=["no row with the key", "a row with the key"])
def test_a_keyless_conversation_that_runs_the_saved_session_is_that_chat(home, has_row):
    """be720ff43a8c: the gateway that renamed saved s-new and ended before it wrote that."""
    rec.switch(home, conversations="shadow" if has_row else "off")
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    _settled(one)
    rec.switch(home, conversations="shadow")
    two = _open(home, ALL)
    release = _paused(two)
    _loaded(two)
    assert one.rekey_profile_routing("red", "blue") == 1
    if has_row:
        _settled(one)
    _paused(one)  # and never released
    current = one.reset_session(_blue(key)).session_id
    keyless = conversations.upsert(_discord(), profile="blue", session_key=None, session_id=current)
    _resumed(two, release)

    cid = conversations.of_key(_blue(key), profile="blue")
    assert conversations.of_session(current, profile="blue") == cid
    assert conversations.get(keyless).conversation_id == cid
    assert conversations.get(cid).current_session_id == current
    assert conversations.of_session(two.peek_session_id(key)) == cid


def test_a_saved_route_that_cannot_be_read_founds_no_conversation(home, monkeypatch):
    """be720ff43a8c: else a stale session stays the current one when this gateway ends here."""
    rec.switch(home, conversations="off")
    one = _open(home, ALL)
    key = one.get_or_create_session(_discord(profile="red")).session_key
    rec.switch(home, conversations="shadow")
    two = _open(home, ALL)
    release = _paused(two)
    _loaded(two)
    _paused(one)  # and never released
    assert one.rekey_profile_routing("red", "blue") == 1

    def locked(self, session_key):
        raise StoreContention("database is locked")
    monkeypatch.setattr(type(two._routing_persistence.routing), "routes_of_key", locked)
    _resumed(two, release)
    assert conversations.of_key(_blue(key), profile="blue") is None


@pytest.mark.parametrize("later_chat", [False, True], ids=["no chat", "a chat since"])
def test_a_retry_refuses_when_nothing_is_left_to_tell_a_second_return(home, child, later_chat):
    """A round trip on record explains the former name, and no session of then is left: a rename that was killed after
    another return looks the same as the finished one."""
    _create(child, "red")
    key, session, _ = _chat(home, "C1", "red")
    for old, new in (("red", "blue"), ("blue", "red"), ("red", "blue")):
        _renamed(child, old, new)
    _restart(home)
    rec.switch(home, conversations="off")
    _renamed(child, "blue", "red")
    rec.switch(home, conversations="shadow")
    _renamed(child, "red", "blue", killed=True)
    with sqlite3.connect(home / "profiles" / "blue" / "state.db") as db:
        db.execute("UPDATE sessions SET session_key = NULL")
    db.close()
    _create(child, "red")
    later, theirs, other = _chat(home, "C2", "red")
    routes = {key: session, later: theirs}
    if later_chat:
        mine, ours, _ = _chat(home, "C3", "blue")
        routes[mine] = ours

    done, output = _retry(child)

    assert not done and "Nothing was moved" in output, output
    assert _restart(home) == routes
    assert conversations.get(other).profile == "red"


# --- back to off ------------------------------------------------------------------------------------------------

def _files(home):
    return {path.name: path.read_bytes() for path in (home / "gateway").glob("conversations*")}


@pytest.mark.parametrize("left", ["finished", "damaged", "unreadable"])
def test_off_again_a_rename_and_its_retry_ignore_what_the_switch_left_behind(home, monkeypatch, left):
    path = _finished_rename(home)
    if left == "damaged":
        path.write_bytes(path.read_bytes()[:-9] + b"\xff\n")
    elif left == "unreadable":
        path.unlink()
        path.mkdir()
    rec.switch(home, conversations="off")
    files = _files(home) if left != "unreadable" else None
    marks = {p: p.read_bytes() for p in (home / "profiles").rglob(".conversation-renames.json")}
    store = _open(home, ALL)
    route = store.get_or_create_session(_discord("C1", profile="red"))
    store.close_all_db_handles()

    assert profile_identity.migrate_profile_identity("red", "blue")
    assert list(_restart_off(home)) == [_blue(route.session_key)]
    _profile(home, "grey").rename(home / "profiles" / "white")
    assert profile_identity._migrate_profile_identity("grey", "white", live_mux=False)
    store = _loaded(_open(home, ALL))
    assert store.rekey_profile_routing("blue", "green") == 1
    store.close_all_db_handles()

    assert files is None or _files(home) == files
    assert {p: p.read_bytes() for p in (home / "profiles").rglob(".conversation-renames.json")} == marks


def _restart_off(home):
    store = _loaded(_open(home, ALL))
    routes = {key: json.dumps(entry.to_dict()) for key, entry in store._entries.items()}
    store.close_all_db_handles()
    return routes
