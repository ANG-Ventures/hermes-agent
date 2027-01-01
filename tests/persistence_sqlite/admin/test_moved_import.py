"""``import_moved_session`` of a long chat: many short writes, and the chat here is the old one or the new one, never a mixture."""
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from persistence import Conflict, StoreContention
from persistence.sqlite.admin import moved_import
from persistence.sqlite.conversation._store import deleted_rows
from persistence_assembly import open_persistence, open_profile_repair, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session, seed_usage

ROWS = 9


def _say(store, word, count, session_id="chat"):
    seed_messages(store, session_id, *({"role": ("user", "assistant")[n % 2], "content": f"the {word} number {n}"} for n in range(count)))


@pytest.fixture
def home(tmp_path):
    """A store, its repair door, and the chat as another store has it. One message a write."""
    for name in ("there", "here"):
        (tmp_path / name).mkdir()
    with open_persistence(profile_scope(home=tmp_path / "there")) as other:
        seed_session(other, "chat", "cli", system_prompt="the new prompt")
        _say(other, "heron", ROWS)
        seed_usage(other, "chat", model="m", input_tokens=7)
    payload = open_profile_repair(profile_scope(home=tmp_path / "there"), read_only=True).export_session_for_move("chat")
    with open_persistence(profile_scope(home=tmp_path / "here")) as store, pytest.MonkeyPatch.context() as patched:
        seed_session(store, "kept", "cli")
        _say(store, "crane", 2, "kept")
        patched.setattr(moved_import, "STEP_S", 0)
        admin = open_profile_repair(store.scope, read_only=False)
        yield SimpleNamespace(store=store, admin=admin, db=tmp_path / "here" / "state.db", between=lambda do: patched.setattr(
            moved_import, "time", SimpleNamespace(monotonic=moved_import.time.monotonic, time=moved_import.time.time, sleep=do)),
            bring=lambda replace=True: admin.import_moved_session(payload, profile_name="default", replace=replace))


def _stay(home):
    """What an earlier stay of the chat left here, with a branch of it."""
    seed_session(home.store, "chat", "cli", system_prompt="the old prompt")
    _say(home.store, "bittern", 5)
    seed_session(home.store, "branch", "cli", parent_session_id="chat")


def _texts(home):
    return [row.content for row in home.store.messages.read_transcript("chat")]


def _found(home):
    """By word and by part of a word: the two indexes."""
    return {word: (len(home.store.search.search_messages(word, limit=50)), len(home.store.search.search_messages(word[1:-1], limit=50)))
            for word in ("heron", "bittern")}


def _assert_whole(home):
    while home.store.maintenance.drop_deleted_rows(budget_s=60) is False:
        pass
    with closing(sqlite3.connect(home.db)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT key FROM state_meta WHERE key GLOB 'delete.rows.*' OR key GLOB 'create.rows.*'").fetchall() == []
        assert conn.execute("SELECT DISTINCT session_id FROM messages WHERE session_id NOT IN (SELECT id FROM sessions)").fetchall() == []
        for index in ("messages_fts", "messages_fts_trigram"):
            conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('integrity-check', 1)")


HERON = [f"the heron number {n}" for n in range(ROWS)]
BITTERN = [f"the bittern number {n}" for n in range(5)]


@pytest.mark.parametrize("stayed", [True, False])
def test_nobody_sees_the_new_messages_before_the_last_write_or_the_old_ones_after_it(home, stayed):
    if stayed:
        _stay(home)
    before = (_texts(home), _found(home), home.store.messages.count_all())
    seen, in_the_index = [], []

    def look(_s):
        seen.append((_texts(home), _found(home), home.store.messages.count_all()))
        in_the_index.append(raw_holder(home.store)._read_one("SELECT COUNT(*) FROM messages_fts_trigram_docsize")[0])
    home.between(look)
    assert home.bring() == ("replaced" if stayed else "imported")
    assert seen == [before] * (ROWS - 1)  # one message a write
    assert in_the_index == [before[2] + n for n in range(1, ROWS)]  # so the last write has none of that to do
    assert _texts(home) == HERON and _found(home) == {"heron": (ROWS, ROWS), "bittern": (0, 0)}
    assert home.store.messages.count_all() == ROWS + 2
    row = home.admin.export_session_for_move("chat")
    assert (row["system_prompt"], [use["input_tokens"] for use in row["usage"]]) == ("the new prompt", [7])
    if stayed:
        assert home.store.sessions.get("branch").parent_session_id == "chat"
    _assert_whole(home)
    assert _texts(home) == HERON


def test_a_chat_written_to_meanwhile_keeps_what_was_written_and_the_import_is_refused(home):
    """The writer would have waited for one long write and come after it. Here its message is not among those replaced."""
    _stay(home)
    late = iter(["a late line"])
    home.between(lambda _s: [seed_messages(home.store, "chat", {"role": "user", "content": text}) for text in late])
    with pytest.raises(Conflict):
        home.bring()
    assert _texts(home) == [*BITTERN, "a late line"]
    _assert_whole(home)
    assert home.bring() == "replaced" and _texts(home) == HERON


@pytest.mark.parametrize("write, read", [
    (lambda store: store.sessions.set_title("chat", "my name for it"), lambda row: row["session"]["title"] == "my name for it"),
    (lambda store: seed_usage(store, "chat", model="mine", input_tokens=3), lambda row: [use["model"] for use in row["usage"]] == ["mine"]),
], ids=["title", "usage"])
def test_a_name_or_usage_written_meanwhile_is_not_overwritten(home, write, read):
    _stay(home)
    once = iter([True])
    home.between(lambda _s: [write(home.store) for _ in once])
    with pytest.raises(Conflict):
        home.bring()
    assert read(home.admin.export_session_for_move("chat")) and _texts(home) == BITTERN
    _assert_whole(home)


def test_a_chat_deleted_meanwhile_does_not_come_back(home, tmp_path):
    _stay(home)
    home.between(lambda _s: home.store.sessions.delete("chat", media_root=str(tmp_path / "media")))
    with pytest.raises(Conflict):
        home.bring()
    assert home.store.sessions.get("chat") is None
    _assert_whole(home)


def test_a_chat_created_meanwhile_is_present(home):
    made = iter([True])
    home.between(lambda _s: [_stay(home) for _ in made])
    assert home.bring(replace=False) == "present" and _texts(home) == BITTERN
    _assert_whole(home)


def test_after_a_killed_import_the_next_one_starts_over_at_once(home, monkeypatch):
    _stay(home)
    with monkeypatch.context() as killed:
        killed.setattr(moved_import._Import, "give_up", lambda _self: None)
        killed.setattr(moved_import, "drop_rows_set_aside", lambda _holder: None)
        steps = iter(range(3))

        def dies(_s):
            if next(steps) == 2:
                raise KeyboardInterrupt
        home.between(dies)
        with pytest.raises(KeyboardInterrupt):
            home.bring()
    assert _texts(home) == BITTERN
    assert home.store.maintenance.drop_deleted_rows(budget_s=60) is None  # its claim still holds
    home.between(lambda _s: None)
    assert home.bring() == "replaced" and _texts(home) == HERON
    now = deleted_rows.time.time()
    monkeypatch.setattr(deleted_rows.time, "time", lambda: now + moved_import.CLAIM_S + 1)
    _assert_whole(home)
    assert _texts(home) == HERON


def test_messages_a_cleanup_took_out_meanwhile_are_not_missed_in_silence(home, monkeypatch):
    """The computer slept longer than the claim holds."""
    _stay(home)
    monkeypatch.setattr(moved_import, "CLAIM_S", -1)
    home.between(lambda _s: home.store.maintenance.drop_deleted_rows(budget_s=60))
    with pytest.raises(StoreContention, match="taken out"):
        home.bring()
    assert _texts(home) == BITTERN
    _assert_whole(home)
