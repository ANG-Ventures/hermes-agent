import sys
sys.path.insert(0, "..")
from t73_hunks import File

C = lambda p: "../conf/" + p.replace("/", "_")

f = File("tests/gateway/test_update_command.py", C("tests/gateway/test_update_command.py"))
f.put(1, f.theirs(1)); f.put(2, f.theirs(2)); f.finish()

f = File("tests/gateway/test_update_streaming.py", C("tests/gateway/test_update_streaming.py"))
f.put(1, f.theirs(1)); f.finish()

f = File("tests/hermes_cli/test_load_progress.py", C("tests/hermes_cli/test_load_progress.py"))
f.put(1, f.theirs(1)); f.finish()

f = File("tests/hermes_cli/test_goal_dispatch.py", C("tests/hermes_cli/test_goal_dispatch.py"))
f.put(1, '''            # Compare whether a resume happened, not its wall-clock instant across two runs.
            state['resumed_at'] = state['resumed_at'] > 0
            for key in ('created_at', 'updated_at', 'waiting_since', 'evaluation_writes'):''')
f.finish()

f = File("tests/gateway/test_delivery_ledger.py", C("tests/gateway/test_delivery_ledger.py"))
s = f.ours(1)
def r(a, b, n=1):
    global s
    assert s.count(a) == n, (a, s.count(a))
    s = s.replace(a, b)
r('''    with dl._connect() as conn:
        conn.execute(
            """INSERT INTO delivery_obligations
               (obligation_id, session_key, platform, chat_id, thread_id, content, state, attempts,
                created_at, updated_at, owner_pid, owner_started_at, last_error, adapter_profile)
               VALUES (?, 'agent:main:discord:group:C9:U1', ?, 'C9', NULL, 'reply', ?, ?,
                       ?, ?, ?, ?, ?, 'default')""",
            (oid, platform, state, attempts, created_at, updated_at or created_at, owner_pid, owner_started_at, last_error))
''', '''    _ensure_table()
    _execute(
        """INSERT INTO delivery_obligations
           (obligation_id, session_key, platform, chat_id, thread_id, content, state, attempts,
            created_at, updated_at, owner_pid, owner_started_at, last_error, adapter_profile)
           VALUES (?, 'agent:main:discord:group:C9:U1', ?, 'C9', NULL, 'reply', ?, ?,
                   ?, ?, ?, ?, ?, 'default')""",
        (oid, platform, state, attempts, created_at, updated_at or created_at, owner_pid, owner_started_at, last_error))
''')
r('''def _states():
    with dl._connect() as conn:
''', '''def _ensure_table():
    """The ledger's first verb creates its table; a read is enough."""
    with dl._store() as store:
        store.coordination.list_obligation_owners()


def _states():
    with _holder()._read_ctx() as conn:
''')
r('''    with dl._DB_LOCK, dl._transaction() as conn:
        dl._prune_unlocked(conn, now)
''', '''    _holder()._execute_write(lambda conn: _prune_unlocked(conn, now))
''')
r("        with dl._connect() as conn:\n", "        with _holder()._read_ctx() as conn:\n")
s = s.replace("dl._MAX_UNDELIVERED_ROWS", "OBLIGATION_MAX_UNDELIVERED_ROWS").replace("dl._MAX_ROWS", "OBLIGATION_MAX_ROWS")
f.put(1, s)
f.finish([("from persistence.authority.coordination import OBLIGATION_RETENTION_SECONDS\n",
           "from persistence.authority.coordination import (\n    OBLIGATION_MAX_ROWS, OBLIGATION_MAX_UNDELIVERED_ROWS, OBLIGATION_RETENTION_SECONDS,\n)\n"
           "from persistence.sqlite.gateway._delivery_ledger import _prune_unlocked\n")])
