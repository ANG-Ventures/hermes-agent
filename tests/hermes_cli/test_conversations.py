"""``hermes_cli/conversations.py``: a chat keeps one id through key changes, merges and races."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import sqlite_support
from gateway.config import Platform
from gateway.session import SessionSource, build_session_key
from hermes_cli import conversations as store
from hermes_cli.sqlite_safe_read import has_live_connection, process_holds_open_fd

REPO = Path(__file__).resolve().parents[2]


def _source(chat_id="C1", platform=Platform.DISCORD, chat_type="group", **fields) -> SessionSource:
    return SessionSource(platform=platform, chat_id=chat_id, chat_type=chat_type, **fields)


def _upsert(source=None, *, key="agent:main:discord:group:C1", session="s1", profile="default") -> str:
    return store.upsert(source or _source(), profile=profile, session_key=key, session_id=session)


def _cli(session: str, profile="default") -> str:
    return _upsert(_source("cli", Platform.LOCAL, "dm"), key=None, session=session, profile=profile)


def _rows(sql: str, *args) -> list[tuple]:
    conn = sqlite3.connect(store.conversations_db_path())
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def test_store_is_shared_by_every_profile(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "work"))
    assert store.conversations_db_path() == root / "gateway" / "conversations.db"


def test_a_scratch_home_below_the_live_one_has_its_own_store(tmp_path, monkeypatch):
    scratch = tmp_path / ".hermes" / "cache" / "scratch" / "mw-test"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(scratch))
    assert store.conversations_db_path() == scratch / "gateway" / "conversations.db"


def test_id_survives_new_sessions_and_a_rekey():
    cid = _upsert(session="s1")
    assert _upsert(session="s2") == cid
    assert store.rekey(cid, "agent:main:discord:thread:C1")
    row = store.get(cid)
    assert (row.session_key, row.current_session_id, row.chat_id) == ("agent:main:discord:thread:C1", "s2", "C1")
    assert _upsert(key="agent:main:discord:thread:C1", session="s3") == cid
    assert {store.of_session(s) for s in ("s1", "s2", "s3")} == {cid}


def test_profile_rename_keeps_the_id_and_moves_the_sessions():
    cid = _upsert(key="agent:old:discord:group:C1", profile="old")
    assert store.rekey(cid, "agent:new:discord:group:C1", profile="new")
    assert _upsert(key="agent:new:discord:group:C1", profile="new", session="s2") == cid
    assert store.of_session("s1", profile="new") == cid
    assert store.of_session("s1", profile="old") is None


def test_profile_move_never_takes_another_conversations_session():
    moving = _upsert(key="k-old", profile="old", session="s1")
    owner = _upsert(_source("C2"), key="k-new", profile="new", session="s1")
    with pytest.raises(store.ConversationConflict) as refused:
        store.rekey(moving, "k-moved", profile="new")
    assert (refused.value.conversation_id, refused.value.holder_id) == (moving, owner)
    assert store.of_session("s1", profile="new") == owner
    assert (store.get(moving).profile, store.get(moving).session_key) == ("old", "k-old"), "half a move was kept"


def test_profile_move_accepts_a_session_the_conversation_already_has_there():
    moving = _upsert(key="k-old", profile="old", session="s1")
    assert store.merge(_upsert(_source("C2"), key="k-new", profile="new", session="s1"), moving)
    assert store.rekey(moving, "k-new", profile="new")
    assert store.of_session("s1") == moving


def test_after_a_resume_elsewhere_both_chats_run_the_session():
    first = _upsert(session="s1")
    second = _upsert(_source("C2"), key="k2", session="s1")
    assert store.get(first).current_session_id == store.get(second).current_session_id == "s1"
    with pytest.raises(store.ConversationConflict):
        store.of_session("s1")  # both run it: neither is picked
    _upsert(session="s2")
    assert store.of_session("s1") == second, "the chat that still runs it"


def test_profile_rename_keeps_the_id_of_a_conversation_without_a_key():
    cid = _cli("s1", "work")
    assert store.rekey(cid, None, profile="renamed")
    assert (store.get(cid).profile, store.get(cid).session_key) == ("renamed", None)
    assert _cli("s1", "renamed") == cid
    assert store.of_session("s1", profile="work") is None


def test_a_keyed_conversation_never_loses_its_key_in_a_rekey():
    cid = _upsert()
    for profile in (None, "new"):
        with pytest.raises(ValueError, match="key"):
            store.rekey(cid, None, profile=profile)
    assert (store.get(cid).profile, store.get(cid).session_key) == ("default", "agent:main:discord:group:C1")


def test_a_keyless_move_never_makes_two_chats_of_one_session():
    moving, there = _cli("s1", "old"), _cli("s1", "new")
    # The session index names another chat in both profiles, so only the rows themselves show the clash.
    for profile in ("old", "new"):
        _upsert(key="k", profile=profile, session="s1")
    with pytest.raises(store.ConversationConflict) as refused:
        store.rekey(moving, None, profile="new")
    assert (refused.value.conversation_id, refused.value.holder_id) == (moving, there)
    assert store.get(moving).profile == "old"


def test_a_local_chat_keeps_its_id_after_a_gateway_chat_resumes_its_session():
    local = _cli("s1")
    gateway = _upsert(session="s1")
    assert gateway != local
    assert _cli("s1") == local
    with pytest.raises(store.ConversationConflict):
        store.of_session("s1")  # both run it: neither is picked
    assert _upsert(session="s1") == gateway


def test_a_merged_local_chat_leads_to_its_survivor_after_a_resume_elsewhere():
    local, survivor = _cli("s1"), _cli("s2")
    store.merge(local, survivor)
    _upsert(session="s1")
    assert _cli("s1") == survivor


def test_a_local_resume_of_a_gateway_session_leads_to_the_gateway_chat():
    gateway = _upsert(session="s1")
    assert _cli("s1") == gateway
    row = store.get(gateway)
    assert (row.platform, row.chat_id, row.session_key) == ("discord", "C1", "agent:main:discord:group:C1")


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_only_the_owner_can_read_the_store():
    path = store.conversations_db_path()

    def modes():
        return {p.name: stat.S_IMODE(p.stat().st_mode) for p in path.parent.glob("conversations.db*")}

    old_umask = os.umask(0o022)
    try:
        with store._write(create=True):  # open, so the sidecars exist too
            assert set(modes().values()) == {0o600} and "conversations.db" in modes()
        cid = _upsert()
        path.chmod(0o644)  # a restored copy
        assert store.rekey(cid, "k2")
        assert set(modes().values()) == {0o600}
    finally:
        os.umask(old_umask)


@pytest.mark.parametrize("per_user", [False, True])
def test_a_discord_thread_has_one_address_with_or_without_its_parent(per_user):
    def write(chat_id):
        source = _source(chat_id, chat_type="thread", thread_id="789", user_id="U1")
        return _upsert(source, key=build_session_key(source, thread_sessions_per_user=per_user))

    cid = write("123")
    with pytest.raises(store.ConversationConflict) as refused:
        write("789")
    row = store.get(cid)
    assert refused.value.holder_id == cid
    assert (row.chat_id, row.thread_id, row.participant_id) == ("789", "", "U1" if per_user else "")


def test_a_topic_outside_discord_keeps_its_chat():
    cid = _upsert(_source("-100", Platform.TELEGRAM, thread_id="7"), key="agent:main:telegram:group:-100:7")
    assert (store.get(cid).chat_id, store.get(cid).thread_id) == ("-100", "7")


def test_rekey_onto_a_held_key_names_both_and_changes_nothing():
    a, b = _upsert(), _upsert(_source("C2"), key="k2", session="s2")
    with pytest.raises(store.ConversationConflict) as refused:
        store.rekey(a, "k2")
    assert a in str(refused.value) and b in str(refused.value)
    assert (refused.value.conversation_id, refused.value.holder_id) == (a, b)
    assert store.get(a).session_key == "agent:main:discord:group:C1"
    assert store.get(b).session_key == "k2"


def test_one_live_row_per_address():
    cid = _upsert()
    with pytest.raises(store.ConversationConflict) as refused:
        _upsert(key="agent:main:discord:channel:C1", session="s2")
    assert refused.value.holder_id == cid
    assert store.of_session("s2") is None, "the refused write left its session behind"
    # The index itself refuses, not only the call.
    with pytest.raises(sqlite3.IntegrityError):
        _rows("INSERT INTO conversations (conversation_id, profile, platform, chat_id, current_session_id, state, "
              "created_at, updated_at) VALUES ('cnv_x', 'default', 'discord', 'C1', 's', 'live', 0, 0)")


def test_a_known_route_cannot_move_onto_a_held_address():
    held, moving = _upsert(), _upsert(_source("C2"), key="k2", session="s2")
    with pytest.raises(store.ConversationConflict) as refused:
        _upsert(_source("C1"), key="k2", session="s3")
    assert (refused.value.conversation_id, refused.value.holder_id) == (moving, held)
    assert store.get(moving).chat_id == "C2"


def test_conversations_without_an_address_coexist():
    first, second = _cli("s1"), _cli("s2")
    assert first != second
    assert _cli("s1") == first
    row = store.get(first)
    assert (row.session_key, row.scope_id, row.chat_id, row.thread_id, row.participant_id) == (None, "", "", "", "")


@pytest.mark.parametrize("per_user, ids", [(True, 2), (False, 1)])
def test_members_split_a_group_only_when_the_key_does(per_user, ids):
    found = set()
    for user in ("U1", "U2"):
        source = _source(user_id=user, scope_id="G")
        key = build_session_key(source, group_sessions_per_user=per_user)
        found.add(_upsert(source, key=key, session=f"s-{user}"))
    assert len(found) == ids
    assert {store.get(cid).participant_id for cid in found} == ({"U1", "U2"} if per_user else {""})


def test_whatsapp_members_are_told_apart_by_the_canonical_id_in_the_key():
    found = {}
    for user in ("15550001@s.whatsapp.net", "15550002@s.whatsapp.net"):
        source = _source("g1@g.us", Platform.WHATSAPP, user_id=user)
        key = build_session_key(source)
        cid = _upsert(source, key=key, session=user)
        found[cid] = store.get(cid).participant_id
        assert key.endswith(f":{found[cid]}") and found[cid]
        assert store.get(cid).participant_alt_id == user
    assert len(set(found.values())) == 2


def test_two_threads_about_to_open_in_one_channel_are_two_conversations():
    ids = set()
    for thread in ("T1", "T2"):
        source = _source(user_id="U1", prospective_thread_id=thread)
        ids.add(_upsert(source, key=build_session_key(source), session=thread))
    assert {store.get(cid).chat_id for cid in ids} == {"T1", "T2"}


def test_merge_leads_the_losing_id_to_the_survivor():
    loser = _upsert(_source(scope_id="G"), key="old-key", session="s1")
    survivor = _upsert(_source("C2"), key="k2", session="s2")
    assert store.merge(loser, survivor)
    assert store.get(loser) == store.get(survivor)
    assert store.get(loser).conversation_id == survivor
    assert store.of_session("s1") == survivor
    assert _rows("SELECT state, merged_into, session_key, scope_id, chat_id FROM conversations "
                 "WHERE conversation_id = ?", loser) == [("dead", survivor, None, "", "")]
    # The survivor takes the loser's key, also when it is named by the losing id, and its address.
    assert store.rekey(loser, "old-key")
    assert _upsert(_source(scope_id="G"), key="old-key", session="s3") == survivor
    assert (store.get(survivor).session_key, store.get(survivor).chat_id) == ("old-key", "C1")
    assert store.merge(loser, survivor), "a repeated merge is a no-op"


def test_second_merge_keeps_every_earlier_id_working():
    a, b, c = (_upsert(_source(f"C{n}"), key=f"k{n}", session=f"s{n}") for n in (1, 2, 3))
    assert store.merge(a, b) and store.merge(b, c)
    assert [store.get(cid).conversation_id for cid in (a, b, c)] == [c, c, c]
    assert [store.of_session(f"s{n}") for n in (1, 2, 3)] == [c, c, c]


def test_merge_never_kills_a_conversation_the_caller_did_not_name():
    a, b, c = (_upsert(_source(f"C{n}"), key=f"k{n}", session=f"s{n}") for n in (1, 2, 3))
    store.merge(a, b)
    with pytest.raises(store.ConversationConflict):
        store.merge(a, c)
    assert store.get(b).state == "live"


def test_unknown_ids_are_none_or_false():
    cid = _upsert()
    assert store.get("cnv_none") is None
    assert store.of_session("none") is None
    assert store.rekey("cnv_none", "k") is False
    assert store.merge("cnv_none", cid) is False
    assert store.merge(cid, "cnv_none") is False
    assert store.get(cid).state == "live"


def test_session_id_copied_to_a_second_profile_is_not_guessed():
    a = _upsert()
    b = _upsert(key="agent:work:discord:group:C1", profile="work")
    with pytest.raises(store.ConversationConflict):
        store.of_session("s1")
    assert (store.of_session("s1", profile="default"), store.of_session("s1", profile="work")) == (a, b)


@pytest.mark.parametrize("content", [None, b"", b"not a database" * 100], ids=["missing", "empty", "corrupt"])
def test_an_unreadable_file_raises_and_never_answers_none(content):
    path = store.conversations_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        path.write_bytes(content)
    calls = (store.get, store.of_session, lambda cid: store.rekey(cid, "k"), lambda cid: store.merge(cid, "y"))
    for call in calls:
        with pytest.raises(store.ConversationStoreUnavailable):
            call("x")
    assert path.exists() is (content is not None), "something other than an upsert created the store"


def test_a_failed_write_raises_unavailable():
    path = store.conversations_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a database" * 100)
    with pytest.raises(store.ConversationStoreUnavailable):
        _upsert()


def test_a_writer_that_arrives_between_lookup_and_insert_waits(monkeypatch):
    late: list[str] = []
    writer = threading.Thread(target=lambda: late.append(_upsert(session="s2")))
    mint = store.secrets.token_hex

    def mint_while_another_writer_tries(size):
        if writer.ident is None:
            writer.start()
            writer.join(timeout=0.5)  # returns early only if the lookup did not hold the write lock
        return mint(size)

    monkeypatch.setattr(store.secrets, "token_hex", mint_while_another_writer_tries)
    cid = _upsert(session="s1")
    writer.join(timeout=30)
    assert late == [cid]
    assert store.get(cid).current_session_id == "s2"


_RACER = """
import sys
from gateway.config import Platform
from gateway.session import SessionSource
from hermes_cli import conversations
print("ready", flush=True)
sys.stdin.readline()
for n in range(20):
    print(conversations.upsert(SessionSource(platform=Platform.DISCORD, chat_id=f"C{n}", chat_type="group"),
                               profile="default", session_key=f"k{n}", session_id=f"s{n}"))
"""


def test_two_processes_that_upsert_one_key_get_one_id():
    racers = [subprocess.Popen([sys.executable, "-c", _RACER], cwd=REPO, text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(2)]
    try:
        for racer in racers:
            assert racer.stdout.readline() == "ready\n"
        for racer in racers:  # both have imported everything: release them onto a store that does not exist yet
            racer.stdin.write("\n")
            racer.stdin.flush()
        first, second = (racer.communicate(timeout=60)[0].split() for racer in racers)
    finally:
        for racer in racers:
            racer.kill()
            racer.wait()
    assert first == second
    assert len(set(first)) == 20


# --- the idle connection: no read is the last close of the file (t_89934a89) ---------------------------------------


@pytest.mark.requires_wal
def test_a_process_that_reads_again_keeps_the_file_open_and_blocks_no_checkpoint():
    cid, path = _upsert(session="s1"), store.conversations_db_path()
    store.get(cid)
    assert not has_live_connection(path), "a process that reads once keeps nothing open"
    readers = [threading.Thread(target=store.get, args=(cid,)) for _ in range(8)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()
    assert has_live_connection(path)
    _upsert(session="s2")
    assert store.get(cid).current_session_id == "s2"
    assert _rows("PRAGMA wal_checkpoint(TRUNCATE)") == [(0, 0, 0)], "the idle connection holds a read transaction"
    assert path.with_name(path.name + "-wal").stat().st_size == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file")
@pytest.mark.requires_wal
@pytest.mark.parametrize("how", ["replaced", "copied over in place", "removed"])
def test_the_idle_connection_lets_go_of_a_file_that_is_not_the_store_any_more(tmp_path, how):
    cid, path = _upsert(session="s1"), store.conversations_db_path()
    _rows("PRAGMA wal_checkpoint(TRUNCATE)")
    backup = shutil.copy(path, tmp_path / "backup.db")
    _upsert(session="s2")
    store.get(cid), store.get(cid)
    shm = path.with_name(path.name + "-shm")
    os.link(shm, tmp_path / "old-shm")
    assert process_holds_open_fd(tmp_path / "old-shm")
    for name in ("-wal", "-shm"):
        path.with_name(path.name + name).unlink()
    if how == "replaced":
        os.replace(backup, path)
    elif how == "removed":
        path.unlink()
    else:
        path.write_bytes(Path(backup).read_bytes())
    if how == "removed":
        with pytest.raises(store.ConversationStoreUnavailable):
            store.get(cid)
        assert not path.exists()
    else:
        assert [store.get(cid).current_session_id for _ in range(3)] == ["s1"] * 3
        assert has_live_connection(path)
    assert not process_holds_open_fd(tmp_path / "old-shm")


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file")
@pytest.mark.requires_wal
def test_a_write_right_after_a_restore_in_place_reaches_the_restored_store(tmp_path):
    cid, path = _upsert(session="s1"), store.conversations_db_path()
    _rows("PRAGMA wal_checkpoint(TRUNCATE)")
    backup = Path(shutil.copy(path, tmp_path / "backup.db"))
    store.get(cid), store.get(cid)
    assert has_live_connection(path)
    _upsert(session="s2")
    for name in ("-wal", "-shm"):
        path.with_name(path.name + name).unlink()
    path.write_bytes(backup.read_bytes())
    assert _upsert(session="s3") == cid
    assert store.get(cid).current_session_id == "s3"
    assert _rows("PRAGMA integrity_check") == [("ok",)]


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file")
@pytest.mark.requires_wal
def test_a_backup_renamed_over_the_store_beside_its_sidecars_is_what_everyone_reads(tmp_path):
    cid, path = _upsert(session="s1"), store.conversations_db_path()
    backup = shutil.copy(path, tmp_path / "backup.db")
    store.get(cid), store.get(cid)
    assert has_live_connection(path)
    for n in range(50):  # with the idle connection open, no close of these writers is the last one
        _upsert(_source(f"N{n}"), key=f"agent:main:discord:group:N{n}", session=f"n{n}")
    _upsert(session="s2")
    os.replace(backup, path)
    assert [store.get(cid).current_session_id for _ in range(3)] == ["s1"] * 3
    assert _rows("SELECT conversation_id, current_session_id FROM conversations") == [(cid, "s1")]
    assert _upsert(session="s3") == cid
    assert _rows("PRAGMA integrity_check") == [("ok",)]


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file")
@pytest.mark.requires_wal
@pytest.mark.parametrize("first", ["a lookup", "a write"])
def test_a_backup_in_delete_mode_copied_over_the_store_takes_writes(tmp_path, first):
    cid, path = _upsert(session="s1"), store.conversations_db_path()
    backup = Path(shutil.copy(path, tmp_path / "backup.db"))
    conn = sqlite3.connect(backup)
    assert conn.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
    conn.close()
    _upsert(session="s2")
    store.get(cid), store.get(cid)
    assert has_live_connection(path)
    assert path.with_name(path.name + "-wal").stat().st_size == 0
    path.write_bytes(backup.read_bytes())  # neither inode changes
    if first == "a lookup":
        assert store.get(cid).current_session_id == "s1"
    assert _upsert(session="s3") == cid
    assert store.get(cid).current_session_id == "s3"
    assert _rows("PRAGMA integrity_check") == [("ok",)]


@pytest.mark.requires_wal
def test_a_write_leaves_the_wal_alone_on_a_sqlite_with_the_wal_reset_bug(monkeypatch):
    cid, path = _upsert(session="s1"), store.conversations_db_path()
    store.get(cid), store.get(cid)
    assert has_live_connection(path)
    monkeypatch.setattr(sqlite_support, "is_sqlite_wal_reset_vulnerable", lambda *_: True)
    _upsert(session="s2")
    assert path.with_name(path.name + "-wal").stat().st_size
    assert store.get(cid).current_session_id == "s2"


_FORK = """
import os, sys, threading
from hermes_cli import conversations as store
cid = sys.argv[1]
store.get(cid), store.get(cid)
kept = store._idle._conn
assert kept is not None
store._idle._lock.acquire()  # as another thread of the parent may at the fork
pid = os.fork()
if pid == 0:
    ok = store.get(cid) and store.get(cid) and store._idle._conn not in (None, kept)
    os._exit(0 if ok else 1)
store._idle._lock.release()
assert os.waitpid(pid, 0)[1] == 0
assert store.get(cid) and store._idle._conn is kept
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")
def test_a_fork_child_reads_through_its_own_connection():
    subprocess.run([sys.executable, "-c", _FORK, _upsert()], cwd=REPO, check=True, timeout=60)
