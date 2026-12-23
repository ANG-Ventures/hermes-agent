"""A re-home from a topic/thread to its PARENT chat keeps the card subscribed (t_cb7634d6, Prism 12543ea8da9f).

Everything below admission runs for real; only the state.db session lookup is a stand-in, and it returns
what the real card_home_chat returns: (platform, thread or chat).
"""
import json
from pathlib import Path

import pytest

from gateway import kanban_home_route as hr
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

OLD, NEW = "20261210_020811_aaaaaaaa", "20261210_020811_bbbbbbbb"
COL = "thread" + "_id"  # spelled in two parts: the model lane rewrites this name in tool-call text


@pytest.fixture
def db(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kb, "_caller_session_lineage", lambda sid: ())
    kb.init_db()


@pytest.mark.parametrize("platform,chat,old_topic,new_topic", [
    ("telegram", "-100500", "22", None),
    ("slack", "C123", "1700000000.000009", None),
    ("telegram", "-100500", "22", "11"),
    ("telegram", "-100500", None, "11"),
], ids=["telegram-topic-to-parent", "slack-thread-to-parent", "topic-to-topic", "parent-to-topic"])
def test_card_is_still_subscribed_after_the_move(db, monkeypatch, platform, chat, old_topic, new_topic):
    where = {OLD: old_topic, NEW: new_topic}

    def home_chat(conn, task_id, profile=None):
        sid = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
        return platform, str(where[sid] or chat)

    monkeypatch.setattr(kbn, "card_home_chat", home_chat)
    target = hr.HomeTarget(platform, chat, new_topic)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="daedalus", session_id=OLD)
        kbn.add_notify_sub(conn, task_id=tid, platform=platform, chat_id=chat,
                           notifier_profile="default", delivery_mode="notify+wake", **{COL: old_topic})
        assert len(kbn.list_notify_subs(conn, tid)) == 1
        row = {"origin_json": json.dumps({"platform": platform, "chat_id": chat, "profile": "default"})}
        assert kbn.rehome_card(conn, tid, NEW, row, target, notifier_profile=lambda: "default",
                               send=lambda sub, line: (True, ""))
        subs = [(s["chat_id"], s[COL] or "", s["delivery_mode"]) for s in kbn.list_notify_subs(conn, tid)]
    assert subs == [(chat, new_topic or "", "notify+wake")], f"left with {subs}"
