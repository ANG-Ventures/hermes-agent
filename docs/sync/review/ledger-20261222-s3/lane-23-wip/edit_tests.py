"""Conflicted and moved test files of lane 23."""
import re, subprocess
R = '/Volumes/fleet-scratch/workspaces/default/t_6ec47c3a/repo/'
OPEN, SEP, END = '<' * 7 + ' ', '=' * 7, '>' * 7 + ' '


def resolve(path, answers):
    s = open(R + path).read()
    pat = re.compile(r'^<{7} .*?^>{7} [^\n]*\n', re.S | re.M)
    assert len(pat.findall(s)) == len(answers), (path, len(pat.findall(s)))
    it = iter(answers)
    s = pat.sub(lambda m: next(it), s)
    return s


p = 'tests/gateway/test_undo_rewind_session.py'
s = resolve(p, [
    '''The gateway /undo backs up N half-turns by soft-deleting rows in state.db
(active=0, kept for audit, hidden from re-prompts/search) via the shared
undo core. load_transcript returns only the active view. See issue #21910.
''',
    '''    sibling = open_persistence(profile_scope(home=store.persistence.scope.profile_dir))
    # The fork undo core snapshots the stored rows (upstream's rewind reads the replay projection): inject
    # the race at the read the live code path performs, one-shot so the post-commit prefill read doesn't
    # re-fire it.
    original_load = transcript_paging.get_messages_page
''',
    '''    monkeypatch.setattr("persistence.sqlite.conversation.messages.get_messages_page", _load_then_append)
''',
])
s = s.replace('"persistence.sqlite.conversation._store.rewind.rewind_to_message", _append_then_rewind',
              '"persistence.sqlite.conversation._store.messages.rewind_to_message", _append_then_rewind')
s = s.replace("from persistence_assembly import", "from persistence.sqlite.conversation._store import transcript_paging\nfrom persistence_assembly import", 1)
s = s.replace("    raw_before = store._db._conn.execute(\n", "    raw_before = _rows(\n        store,\n").replace(
    "    rows = store._db._conn.execute(\n", "    rows = _rows(\n        store,\n")
s = re.sub(r'(_rows\(\n        store,\n(?:        .*\n)+?    \))\.fetchall\(\)', r'\1', s)
s = s.replace("def _seed(", '''def _rows(store, sql, params):
    with raw_holder(store.persistence)._read_ctx() as conn:
        return conn.execute(sql, params).fetchall()


def _seed(''', 1)
open(R + p, 'w').write(s)

p = 'tests/persistence_sqlite/conversation_store/test_append_messages_batch.py'
s = resolve(p, ['        def failing_insert(holder, conn, session_id, messages):\n',
                '                return real_insert(holder, conn, session_id, messages)\n'])
open(R + p, 'w').write(s)

# ── archive_and_compact lock scope ──
p = 'tests/persistence_sqlite/core/test_archive_compact_lock_scope.py'
s = open(R + p).read()


def sub(a, b, n=None):
    global s
    assert a in s and (n is None or s.count(a) == n), (p, s.count(a), a)
    s = s.replace(a, b)


sub("import hermes_state\nimport hermes_state_messages\nfrom hermes_state import SessionDB\n",
    "from persistence.sqlite import _holder\n"
    "from persistence.sqlite._holder import StoreHolder\n"
    "from persistence.sqlite.conversation._store import messages as store\n"
    "from persistence.sqlite.conversation._store.sessions import create_session\n")
sub('    d = SessionDB(tmp_path / "state.db")\n    d.create_session("s", source="test")\n',
    '    d = StoreHolder(tmp_path / "state.db")\n    create_session(d, "s", source="test")\n')
sub("db: SessionDB", "db: StoreHolder")
for name in ("append_messages_batch", "archive_and_compact", "_prescan_display_identities"):
    sub(f"db.{name}(", f"store.{name}(db, ")
sub("db.get_active_message_watermark(", "store.get_active_message_watermark(db, ")
sub("db._reconcile_display_orders(conn, ", "store._reconcile_display_orders(db, conn, ")
sub("db._display_identity(", "store._display_identity(")
sub("db._display_dedupe_key(", "store._display_dedupe_key(db, ")
sub("SessionDB._display_identity", "store._display_identity")
sub('setattr(SessionDB, "_display_identity", staticmethod(counting_identity))', 'setattr(store, "_display_identity", counting_identity)')
sub('setattr(SessionDB, "_display_identity", staticmethod(slow_identity))', 'setattr(store, "_display_identity", slow_identity)')
sub("SessionDB._execute_write", "StoreHolder._execute_write")
sub('setattr(SessionDB, "_execute_write"', 'setattr(StoreHolder, "_execute_write"')
sub("SessionDB._prescan_display_identities", "store._prescan_display_identities")
sub('setattr(SessionDB, "_prescan_display_identities"', 'setattr(store, "_prescan_display_identities"')
sub("def prescan_then_concurrent_edit(self, session_id)", "def prescan_then_concurrent_edit(holder, session_id)")
sub("real_prescan(self, session_id)", "real_prescan(holder, session_id)")
sub("        self._write_rowcount(", "        holder._write_rowcount(")
sub("hermes_state.hold_started, hermes_state.hold_ended", "_holder.hold_started, _holder.hold_ended")
sub("setattr(hermes_state, ", "setattr(_holder, ")
sub("hermes_state_messages._RECONCILE_KEY_COLUMNS", "store._RECONCILE_KEY_COLUMNS")
assert "SessionDB" not in s and "hermes_state" not in s, [l for l in s.splitlines() if 'SessionDB' in l or 'hermes_state' in l]
open(R + p, 'w').write(s)
print('ok')
