"""Fork canary K08: a ready worker card left operator-only is reported, not silently stranded.

``kanban_no_worker.record_stranded`` has unit tests; nothing went red when the dispatcher tick stopped calling it.
RED-proven 2026-12-22 (card t_18be4f4b, lane 05).
"""
from __future__ import annotations

from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd


# Red if: _dispatch_once_locked stops calling record_stranded.
def test_dispatch_tick_journals_a_stranded_operator_only_card(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr(kbd, "_orphan_sweep_due", lambda board: False)  # would scan this host's processes
    started = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="stranded", assignee="builder")
        assert kb.set_no_worker(conn, tid, True)
        with kb.write_txn(conn):  # an hour ago
            conn.execute("UPDATE tasks SET created_at = created_at - 3600 WHERE id = ?", (tid,))
            conn.execute("UPDATE task_status_audit SET changed_at = changed_at - 3600 WHERE task_id = ?", (tid,))
            conn.execute("UPDATE task_events SET created_at = created_at - 3600 WHERE task_id = ?", (tid,))
        for _ in range(2):  # once per episode, not once per tick
            kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: started.append(a) or 4242, max_spawn=4,
                              reconcile_orphans=False)
        events = [e.payload for e in kb.list_events(conn, tid) if e.kind == "stranded_no_worker"]
        assert kb.get_task(conn, tid).no_worker, "the operator's flag is reported, never cleared"
    assert started == []
    assert len(events) == 1 and events[0]["assignee"] == "builder"
    assert "clear no_worker to dispatch" in events[0]["reason"]
