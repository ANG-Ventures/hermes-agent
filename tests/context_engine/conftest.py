"""``chats``: a home whose context engine is LCM, with helpers to fill it, delete from it and look at what is left."""
import sqlite3
import zlib
from contextlib import closing

import pytest

import session_retention
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from hermes_cli import sessions_cmd
from hermes_constants import get_hermes_home

PACKED = ("content", "search_content", "tool_calls")


class Chats:
    def __init__(self, store, engine):
        self.store, self.engine, self.home = store, engine, get_hermes_home()

    def say(self, session_id, *texts):
        if self.store.sessions.get(session_id) is None:
            self.store.sessions.create(NewSession(session_id=session_id, source="cli"))
        return [self.engine._store.append(session_id, {"role": "user", "content": text}, source="cli") for text in texts]

    def summarize(self, session_id, text, source_ids, source_type="messages", depth=None):
        return self.engine._dag.add_node(SummaryNode(
            session_id=session_id, depth=int(source_type == "nodes") if depth is None else depth, summary=text, source_ids=source_ids,
            source_type=source_type, created_at=1.0))

    def move(self, session_id, then=lambda: None):
        """What ``lcm-archive-retention.py`` does with an idle chat. *then* happens after it read the chat."""
        with closing(sqlite3.connect(self.home / "lcm.db")) as lcm, \
                closing(sqlite3.connect(self.home / "lcm-archive.db")) as archive:
            columns = [row[1] for row in lcm.execute("PRAGMA table_info(messages)")]
            archive.execute("CREATE TABLE IF NOT EXISTS archived_messages(" + ", ".join(
                name + (" INTEGER PRIMARY KEY" if name == "store_id" else "") for name in columns) + ", zcols TEXT)")
            archive.execute("CREATE INDEX IF NOT EXISTS idx_arc_session ON archived_messages(session_id, store_id)")
            archive.commit()
            rows = lcm.execute("SELECT * FROM messages WHERE session_id = ?", (session_id,)).fetchall()
            then()
            for row in rows:
                packed = [zlib.compress(value.encode()) if name in PACKED and isinstance(value, str) else value
                          for name, value in zip(columns, row)]
                archive.execute(f"INSERT INTO archived_messages VALUES ({','.join('?' * len(packed))}, ?)",
                                (*packed, ",".join(PACKED)))
            archive.commit()
            lcm.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            lcm.commit()

    def moved(self):
        """``{session id: what its rows in lcm-archive.db say, unpacked}``"""
        said = {}
        with closing(sqlite3.connect(self.home / "lcm-archive.db")) as archive:
            for session_id, content in archive.execute("SELECT session_id, content FROM archived_messages"):
                said.setdefault(session_id, []).append(zlib.decompress(content).decode())
        return said

    def delete(self, *session_ids):
        for session_id in session_ids:
            assert sessions_cmd._delete(self.store, session_id)

    def text_left(self):
        return session_retention.context_text_left(self.store)

    def rows(self, session_id):
        return self.engine._store.connection.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0]

    def summaries(self):
        return {row[0] for row in self.engine._store.connection.execute("SELECT summary FROM summary_nodes")}


@pytest.fixture
def chats():
    (get_hermes_home() / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(get_hermes_home()))
    with open_persistence(profile_scope()) as store:
        yield Chats(store, engine)
    engine.shutdown()
