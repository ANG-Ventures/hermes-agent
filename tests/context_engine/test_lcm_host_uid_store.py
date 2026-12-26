"""The context engine stores the host's message id on every row (t_f9f14fcc; ontology A1, slice U1).

Write only: nothing in the engine reads the columns yet. Also the canary for the fork surface listed in
``VENDORED_FROM.txt``: a re-vendor that drops the change fails here.
"""
import json
import sqlite3
from pathlib import Path

import pytest

from plugins.context_engine.lcm import config as lcm_config
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.session_move import export_session_tree, import_session_tree
from plugins.context_engine.lcm.store import MessageStore
from session_rules.turns import ABSORBED_MESSAGE_UIDS, MESSAGE_UID, record_absorbed_message

SID = "s"


def ids(db, session_id=SID):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT host_uid, host_absorbed_uids FROM messages WHERE session_id = ? ORDER BY store_id",
                            (session_id,)).fetchall()


def merged_row():
    """A row the host merged from three, built by the host's own code."""
    row = {"role": "user", "content": "one", MESSAGE_UID: "u1"}
    for uid in ("u2", "u3"):
        record_absorbed_message(row, {"role": "user", "content": uid, MESSAGE_UID: uid})
    return row


@pytest.fixture
def store(tmp_path):
    st = MessageStore(tmp_path / "lcm.db")
    yield st
    st.close()


def test_both_inserts_keep_the_ids(store):
    plain = {"role": "assistant", "content": "two", MESSAGE_UID: "u4"}
    store.append(SID, merged_row())
    store.append_batch(SID, [merged_row(), plain])
    absorbed = json.dumps(["u2", "u3"])
    assert ids(store.db_path) == [("u1", absorbed), ("u1", absorbed), ("u4", None)]


def test_a_row_without_a_usable_id_stores_null(store):
    rows = [{"role": "user", "content": "no id"},
            {"role": "user", "content": "blank", MESSAGE_UID: "", ABSORBED_MESSAGE_UIDS: []},
            {"role": "user", "content": "wrong types", MESSAGE_UID: 7, ABSORBED_MESSAGE_UIDS: "u2"}]
    store.append(SID, rows[0])
    store.append_batch(SID, rows)
    assert ids(store.db_path) == [(None, None)] * 4


def test_the_id_survives_a_payload_moved_to_a_file(tmp_path):
    config = LCMConfig(database_path=str(tmp_path / "lcm.db"), large_output_externalization_enabled=True,
                       large_output_externalization_threshold_chars=100)
    st = MessageStore(tmp_path / "lcm.db", ingest_protection_config=config, hermes_home=str(tmp_path))
    try:
        st.append_batch(SID, [{"role": "tool", "tool_call_id": "c", "content": "long output " * 50, MESSAGE_UID: "t1"}])
        assert "long output " * 50 not in st.get_session_messages(SID)[0]["content"]
        assert ids(st.db_path) == [("t1", None)]
    finally:
        st.close()


def test_the_engine_hands_the_ids_to_the_store(tmp_path):
    db = tmp_path / "lcm.db"
    engine = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(tmp_path))
    engine.update_model(model="m", context_length=200_000)
    engine.on_session_start(SID, platform="cli", context_length=200_000)
    engine._ingest_messages([merged_row(), {"role": "assistant", "content": "answer", MESSAGE_UID: "u4"}])
    assert ids(db) == [("u1", json.dumps(["u2", "u3"])), ("u4", None)]
    engine.shutdown()


def test_reads_do_not_change(store):
    """The new columns stay out of every row the engine reads back."""
    store.append(SID, merged_row())
    row = store.get_session_messages(SID)[0]
    assert row["content"] == "one"
    assert not {"host_uid", "host_absorbed_uids"} & set(row)
    assert store.search("one", session_id=SID)[0]["store_id"] == row["store_id"]


def old_database(path: Path) -> None:
    """A store from before the change: this schema without the columns, index and table; one row in it."""
    st = MessageStore(path)
    st.append(SID, {"role": "user", "content": "stored before"})
    for sql in ("DROP INDEX IF EXISTS idx_msg_host_uid", "DROP TABLE IF EXISTS emitted_rows"):
        st._conn.execute(sql)
    for column in ("host_uid", "host_absorbed_uids"):
        if column in {r[1] for r in st._conn.execute("PRAGMA table_info(messages)")}:
            st._conn.execute(f"ALTER TABLE messages DROP COLUMN {column}")
    st._conn.commit()
    st.close()


def test_an_old_database_gains_the_columns_the_index_and_the_table(tmp_path):
    db = tmp_path / "lcm.db"
    old_database(db)
    for _ in range(2):  # the second open changes nothing
        st = MessageStore(db)
        assert {"host_uid", "host_absorbed_uids"} <= {r[1] for r in st._conn.execute("PRAGMA table_info(messages)")}
        index = st._conn.execute("SELECT sql FROM sqlite_master WHERE name = 'idx_msg_host_uid'").fetchone()[0]
        assert index.endswith("ON messages(session_id, host_uid) WHERE host_uid IS NOT NULL")
        assert [r[1] for r in st._conn.execute("PRAGMA table_info(emitted_rows)")] == [
            "host_uid", "session_id", "kind", "node_ids", "created_at"]
        with pytest.raises(sqlite3.IntegrityError):
            st._conn.execute("INSERT INTO emitted_rows VALUES ('u', 's', 'other', NULL, 1.0)")
        st._conn.rollback()
        st.close()
    assert ids(db) == [(None, None)]
    st = MessageStore(db)
    st.append(SID, merged_row())
    assert [m["content"] for m in st.get_session_messages(SID)] == ["stored before", "one"]
    st.close()
    assert ids(db)[1][0] == "u1"


def test_a_moved_session_keeps_its_ids(tmp_path):
    homes = [tmp_path / "a", tmp_path / "b"]
    engines = []
    for home in homes:
        home.mkdir()
        engines.append(LCMEngine(config=LCMConfig(database_path=str(home / "lcm.db")), hermes_home=str(home)))
    source, target = engines
    stored = source._store.append_batch(SID, [merged_row(), {"role": "assistant", "content": "answer"}])
    source._dag.add_node(SummaryNode(session_id=SID, depth=0, summary="sum", source_ids=stored,
                                     source_type="messages", created_at=1.0))
    payload = json.loads(json.dumps(export_session_tree(homes[0] / "lcm.db", homes[0] / "files", SID)))
    import_session_tree(homes[1] / "lcm.db", homes[1] / "files", payload)
    assert ids(homes[1] / "lcm.db") == ids(homes[0] / "lcm.db") == [("u1", json.dumps(["u2", "u3"])), (None, None)]
    for engine in engines:
        engine.shutdown()


@pytest.mark.parametrize("env, yaml, want", [
    (None, None, "content"), (None, "shadow", "shadow"), ("uid", "shadow", "uid"), (" Shadow ", None, "shadow"),
    ("bogus", "uid", "content"), (None, True, "content"), ("", "uid", "content"),
])
def test_replay_identity_setting(monkeypatch, env, yaml, want):
    monkeypatch.delenv("LCM_REPLAY_IDENTITY", raising=False)
    if env is not None:
        monkeypatch.setenv("LCM_REPLAY_IDENTITY", env)
    section = {} if yaml is None else {"replay_identity": yaml}
    monkeypatch.setattr(lcm_config, "_hermes_config_yaml", lambda: {"lcm": section})
    config = LCMConfig.from_env()
    assert config.replay_identity == want
    assert "replay_identity" not in config.ignored_config_yaml_lcm_keys


def test_the_change_is_listed_as_fork_surface():
    listed = (Path(lcm_config.__file__).parent / "VENDORED_FROM.txt").read_text(encoding="utf-8")
    for name in ("host_uid", "host_absorbed_uids", "emitted_rows", "replay_identity", Path(__file__).name):
        assert name in listed
