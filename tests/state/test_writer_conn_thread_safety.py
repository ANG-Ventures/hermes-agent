"""Cross-thread races on the shared writer connection (2026-08-20 incident).

The store holder shares ONE writer connection (``check_same_thread=False``)
guarded by ``self._lock``.  A handful of read-only methods executed
statements on that same connection object WITHOUT taking the lock
(``get_compression_lock_holder``, ``list_pending_handoffs``,
``get_handoff_state``, and the no-op fast path of
``clear_session_activity_labels``).  When one of those SELECTs raced a
turn-boundary ``append_messages_batch`` on the same connection, CPython's
sqlite3 layer raised a bare ``SystemError`` ("<Connection> returned NULL
without setting an exception") — which is NOT a ``sqlite3.Error``, so it
escaped ``_execute_write``'s entire retry net and destroyed the user's
turn as ``session_persistence_failed``.

Two independent layers are asserted here:

1. The unlocked readers now route through ``_read_ctx()`` (per-thread
   read-only connections under WAL), so hammering them concurrently with
   turn-shaped batch writes must produce ZERO errors on either side.
2. Defense in depth: even if some future code path reintroduces the race,
   a message-scoped ``SystemError`` inside ``_execute_write`` retries
   like locked/busy instead of killing the turn; any other SystemError
   still propagates untouched.
"""

import pytest

from persistence.sqlite import _holder
from persistence.sqlite._holder import StoreHolder


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(StoreHolder, "_WRITE_PATIENCE_S", 2.0)
    monkeypatch.setattr(StoreHolder, "_WRITE_RETRY_MIN_S", 0.001)
    monkeypatch.setattr(StoreHolder, "_WRITE_RETRY_MAX_S", 0.005)
    d = StoreHolder(db_path=tmp_path / "state.db")
    yield d
    d.close()


class TestWriterConnectionIsUsedUnderItsLock:
    """The hammering half of layer 1 is upstream's
    ``tests/persistence_sqlite/core/test_writer_conn_thread_safety.py``; this is the sweep."""

    def test_unlocked_writer_conn_use_is_enumerated(self):
        """Sibling-sweep tripwire: no method may touch ``self._conn``
        outside ``with self._lock`` (or the __init__/close lifecycle, which
        runs before/after any concurrent access is possible).

        This is the AST sweep that found the four incident sites, frozen as
        a test so a future convenience read can't quietly reintroduce the
        class.
        """
        import ast
        import inspect

        src = inspect.getsource(_holder)
        tree = ast.parse(src)

        ALLOWED_FUNCS = {
            # Lifecycle: run before the instance is shared / after readers
            # are drained. Not reachable concurrently with writers.
            "__init__", "_connect_and_init",
            "_connect_and_init_with_lock_patience", "close",
            # parity 2026-10-01: upstream split the __init__ connect path into
            # helpers reachable ONLY from __init__ (verified: one call site each).
            "_open_writer", "_open_read_only",
            "_ensure_db_file_generation", "_record_db_file_identity",
            # upstream's repair open, reachable only from __init__.
            "_open_fts_repair_writer",
        }
        # Helpers whose lock is held by the CALLER (upstream's ``*_locked`` contract,
        # and the close-time-checkpoint pair reached from locked write/close paths).
        # A lexical sweep cannot see that, so they are exempted here — and the
        # caller check below proves every call to them is itself lock-held.
        LOCK_HELD_BY_CALLER = {
            "_reopen_after_close_locked", "_settle_lost_generation_locked",
            "_disable_close_time_checkpoint", "_halt_if_db_generation_changed",
            "_raise_if_db_replaced",
        }

        def is_lock_with(node):
            if isinstance(node, ast.With):
                for item in node.items:
                    ctx = item.context_expr
                    if (isinstance(ctx, ast.Call) and isinstance(ctx.func, ast.Name)
                            and ctx.func.id == "writer_mutex_until"):
                        ctx = ctx.args[0]
                    if (isinstance(ctx, ast.Attribute)
                            and ctx.attr == "_lock"
                            and isinstance(ctx.value, ast.Name)
                            and ctx.value.id == "self"):
                        return True
            # ``acquire(timeout=)`` then ``try: ... finally: self._lock.release()``: the bounded form.
            if isinstance(node, ast.Try):
                return any(ast.unparse(stmt) == "self._lock.release()" for stmt in node.finalbody)
            return False

        violations = []
        unlocked_calls = []

        class Sweep(ast.NodeVisitor):
            def __init__(self):
                self.lock_depth = 0
                self.func_stack = []

            def generic_visit(self, node):
                locked = is_lock_with(node)
                is_func = isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                )
                if locked:
                    self.lock_depth += 1
                if is_func:
                    self.func_stack.append(node.name)
                fn = self.func_stack[-1] if self.func_stack else "<module>"
                if (isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name)
                        and node.value.id == "self"
                        and node.attr == "_conn"
                        and self.lock_depth == 0):
                    if fn not in ALLOWED_FUNCS and fn not in LOCK_HELD_BY_CALLER:
                        violations.append((node.lineno, fn))
                # Caller check for the lock-held-by-caller helpers: every
                # ``self.<helper>(...)`` must sit inside ``with self._lock`` or
                # inside another such helper (transitively lock-held).
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "self"
                        and node.func.attr in LOCK_HELD_BY_CALLER
                        and self.lock_depth == 0
                        and fn not in LOCK_HELD_BY_CALLER):
                    unlocked_calls.append((node.lineno, fn, node.func.attr))
                super().generic_visit(node)
                if locked:
                    self.lock_depth -= 1
                if is_func:
                    self.func_stack.pop()

        Sweep().visit(tree)
        assert unlocked_calls == [], (
            "lock-held-by-caller helper called outside 'with self._lock' in: %r — "
            "the helper touches self._conn and relies on its caller holding the "
            "lock" % (unlocked_calls,)
        )
        assert violations == [], (
            "self._conn used outside 'with self._lock' in: %r — route reads "
            "through _read_ctx() (or take the lock); an unlocked statement "
            "on the shared writer connection races concurrent writers and "
            "raises SystemError, destroying the turn as "
            "session_persistence_failed" % (violations,)
        )


class TestSystemErrorRetryNet:
    """Layer 2: ``_execute_write`` treats the cross-thread-race SystemError
    as transient instead of letting it escape the retry net."""

    def test_transient_system_error_is_retried_to_success(self, db):
        calls = {"n": 0}

        def flaky(conn):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise SystemError(
                    "<TrackedConnection object at 0x0> returned NULL "
                    "without setting an exception"
                )
            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES ('se', 'ok') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
            return "done"

        assert db._execute_write(flaky) == "done"
        assert calls["n"] == 4
        assert db.get_meta("se") == "ok"

    def test_unrelated_system_error_propagates_immediately(self, db):
        calls = {"n": 0}

        def broken(conn):
            calls["n"] += 1
            raise SystemError("something else entirely")

        with pytest.raises(SystemError, match="something else"):
            db._execute_write(broken)
        assert calls["n"] == 1

    def test_exhausted_patience_propagates_the_system_error(
        self, db, monkeypatch
    ):
        monkeypatch.setattr(StoreHolder, "_WRITE_PATIENCE_S", 0.05)

        def always(conn):
            raise SystemError(
                "<Connection> returned NULL without setting an exception"
            )

        with pytest.raises(SystemError, match="returned NULL"):
            db._execute_write(always)
