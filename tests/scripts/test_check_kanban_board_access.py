"""scripts/check_kanban_board_access.py: raw kanban board access in the runtime only shrinks.

The matrix builds a small fixture repo (a store core plus one runtime module with legacy raw
access), seeds its exceptions from the unmodified tree, then applies one change per case and
checks the lint's verdict and its reason. The real tree is graded against the committed file.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_kanban_board_access.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_kanban_board_access", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lint = _load()

CORE = {
    "hermes_cli/__init__.py": "",
    "hermes_cli/kanban_db.py": '''
        def create_task(conn, title):
            return conn.execute("INSERT INTO tasks(title) VALUES (?)", (title,))

        def get_task(conn, tid):
            return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()

        def _append_event(conn, tid, kind):
            conn.execute("INSERT INTO task_events(task_id, kind) VALUES (?, ?)", (tid, kind))

        def connect_readonly(board=None):
            import sqlite3
            return sqlite3.connect("file:kanban.db?mode=ro", uri=True)

        class SqliteRecordStore:
            def __init__(self, conn):
                self.conn = conn

            def create_task(self, *args, **kwargs):
                return create_task(self.conn, *args, **kwargs)

        class BoardCursor:
            def __init__(self, conn):
                self.conn = conn
        ''',
    "hermes_cli/kanban_db_connect.py": '''
        import sqlite3

        def connect(board=None):
            return sqlite3.connect("kanban.db")

        def connect_closing(board=None):
            return connect(board)
        ''',
}

# Legacy runtime module: the raw access that exists when the lint lands.
LEGACY = '''
    """Legacy board helpers. Docs may say SELECT * FROM tasks; that is not code."""
    import contextlib
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    _STATUS_SQL = "SELECT status FROM tasks WHERE id = ?"


    @contextlib.contextmanager
    def _board():
        conn = kbc.connect()
        try:
            yield kb, conn
        finally:
            conn.close()


    def run_sql(sql, args=()):
        with _board() as (_kb, conn):
            return conn.execute(sql, args).fetchall()


    def card_status(tid):
        with _board() as (kb, conn):
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
            return row[0] if row else None


    def show(tid):
        with _board() as (kb, conn):
            return kb.get_task(conn, tid)
    '''

EXCEPTIONS = {
    "roots": ["tools", "hermes_cli"],
    "core": {"hermes_cli/kanban_db.py": {"reason": "store", "approved": "legacy-baseline"},
             "hermes_cli/kanban_db_connect.py": {"reason": "store", "approved": "legacy-baseline"}},
    "sites": {},
}


def _tree(tmp_path: Path, legacy: str = LEGACY, extra: dict | None = None) -> Path:
    files = dict(CORE)
    files["tools/__init__.py"] = ""
    files["tools/board_helpers.py"] = legacy
    files.update(extra or {})
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text), encoding="utf-8")
    return tmp_path


def _run(root: Path, *argv) -> tuple:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = lint.main(["--root", str(root), *argv])
    return rc, out.getvalue()


def _seeded(tmp_path: Path) -> tuple:
    """A fixture repo whose exceptions file was seeded from the unmodified legacy module."""
    root = _tree(tmp_path)
    exc = root / lint.EXCEPTIONS_REL
    exc.parent.mkdir(parents=True, exist_ok=True)
    exc.write_text(json.dumps(EXCEPTIONS), encoding="utf-8")
    rc, out = _run(root, "--bootstrap")
    assert rc == 0, out
    return root, json.loads(exc.read_text(encoding="utf-8"))


def _edit(legacy: str, old: str, new: str) -> str:
    text = textwrap.dedent(legacy)
    assert old in text, old
    return text.replace(old, new)


SITE = "tools/board_helpers.py::"

# (case id, legacy-module change or extra files, expected reason substring | None for pass)
CASES = [
    ("direct-select-new-site",
     {"append": '''
        def open_count():
            with _board() as (kb, conn):
                return conn.execute("SELECT count(*) FROM tasks WHERE status = 'ready'").fetchone()
        '''},
     SITE + "open_count: read:tasks x1 > allowed 0 (new call site)"),
    ("direct-write-existing-site",
     {"replace": ('return row[0] if row else None',
                  'conn.execute("UPDATE tasks SET status = \'done\' WHERE id = ?", (tid,))\n'
                  '        return row[0] if row else None')},
     SITE + "card_status: write:tasks x1 > allowed 0 (new access kind)"),
    ("direct-select-count-grew",
     {"replace": ('return row[0] if row else None',
                  'again = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()\n'
                  '        return row[0] if row else again')},
     SITE + "card_status: read:tasks x2 > allowed 1 (count grew)"),
    ("direct-connect",
     {"append": '''
        def fresh():
            conn = kbc.connect()
            return conn.total_changes
        '''},
     SITE + "fresh: connect:connect x1 > allowed 0 (new call site)"),
    ("wrapper-on-allowlisted-origin",
     {"append": '''
        def peek(tid):
            with _board() as (kb, conn):
                return conn.in_transaction
        '''},
     SITE + "peek: connect:_board x1 > allowed 0 (new call site)"),
    ("sql-through-allowlisted-wrapper",
     {"append": '''
        def ready_ids():
            return run_sql("SELECT id FROM tasks WHERE status = 'ready'")
        '''},
     SITE + "ready_ids: read:tasks x1 > allowed 0 (new call site)"),
    ("wrapper-of-wrapper",
     {"append": '''
        @contextlib.contextmanager
        def board_again():
            with _board() as (kb, conn):
                yield conn


        def via_wrapper():
            with board_again() as c:
                return c.total_changes
        '''},
     SITE + "via_wrapper: connect:board_again x1 > allowed 0 (new call site)"),
    ("module-alias-connect",
     {"extra": {"tools/aliased.py": '''
        import hermes_cli.kanban_db_connect as K


        def sneak():
            c = K.connect()
            return c.total_changes
        '''}},
     "tools/aliased.py::sneak: connect:connect x1 > allowed 0 (new call site)"),
    ("from-import-alias-and-handle-alias",
     {"extra": {"tools/aliased.py": '''
        from hermes_cli.kanban_db_connect import connect_closing as cc


        def sneak():
            with cc() as c:
                c2 = c
                cur = c2.cursor()
                return cur.execute("PRAGMA user_version").fetchone()
        '''}},
     "tools/aliased.py::sneak: exec x1 > allowed 0 (new call site)"),
    ("handle-escape-to-helper",
     {"replace": ('return kb.get_task(conn, tid)', 'return describe(conn, tid)'),
      "append": '''
        def describe(handle, tid):
            return handle.total_changes, tid
        '''},
     SITE + "show: escape:describe x1 > allowed 0 (new access kind)"),
    ("handle-escape-by-return",
     {"append": '''
        def leak():
            conn = kbc.connect()
            return conn
        '''},
     SITE + "leak: escape:return x1 > allowed 0 (new call site)"),
    ("dynamic-sql-on-handle",
     {"replace": ('return row[0] if row else None',
                  'table = "tasks"\n'
                  '        conn.execute(f"SELECT * FROM {table}")\n'
                  '        return row[0] if row else None')},
     SITE + "card_status: dynamic x1 > allowed 0 (new access kind)"),
    ("unparseable-file-is-not-skipped",
     {"extra": {"tools/broken.py": "from hermes_cli import kanban_db as kb\ndef f(:\n    pass\n"}},
     "tools/broken.py::<module>: unparseable x1 > allowed 0 (new call site)"),
    ("quoted-table-identifier",
     {"extra": {"tools/quoted.py": '''
        def peek(conn):
            return conn.execute('SELECT * FROM "tasks"').fetchall()
        '''}},
     "tools/quoted.py::peek: read:tasks x1 > allowed 0 (new call site)"),
    ("relative-import-of-store-opener",
     {"extra": {"hermes_cli/probe.py": '''
        from .kanban_db_connect import connect as open_board


        def probe():
            c = open_board()
            return c.total_changes
        '''}},
     "hermes_cli/probe.py::probe: connect:open_board x1 > allowed 0 (new call site)"),
    ("wrapper-imported-under-alias",
     {"extra": {"tools/aliased.py": '''
        from tools.board_helpers import _board as grab


        def sneak():
            with grab() as (kb, conn):
                return conn.total_changes
        '''}},
     "tools/aliased.py::sneak: connect:_board x1 > allowed 0 (new call site)"),
    ("store-verb-name-on-non-store-receiver",
     {"replace": ('return conn.execute(sql, args).fetchall()',
                  'helper.create_task(conn, "audit")\n'
                  '        return conn.execute(sql, args).fetchall()')},
     SITE + "run_sql: escape:create_task x1 > allowed 0 (new access kind)"),
    ("opener-passed-inline",
     {"replace": ('conn = kbc.connect()', 'conn = wrap(kbc.connect())')},
     SITE + "_board: escape:wrap x1 > allowed 0 (new access kind)"),
    ("parameter-shadows-a-string-constant",
     {"replace": ('def show(tid):\n    with _board() as (kb, conn):\n',
                  'def show(tid, sql="SELECT 1"):\n    with _board() as (kb, conn):\n        conn.execute(sql)\n'),
      "append": '''
        def other():
            sql = "SELECT 1"
            return sql
        '''},
     SITE + "show: dynamic x1 > allowed 0 (new access kind)"),
    ("existing-sql-constant-run-in-a-new-place",
     {"append": '''
        def probe(conn):
            return conn.execute(_STATUS_SQL, ("t",)).fetchone()
        '''},
     SITE + "probe: read:tasks x1 > allowed 0 (new call site)"),
    ("sql-split-across-adjacent-literals",
     {"extra": {"tools/split.py": '''
        def peek(conn):
            return conn.execute("SELECT id FROM " "tasks").fetchall()
        '''}},
     "tools/split.py::peek: read:tasks x1 > allowed 0 (new call site)"),
    ("dynamic-sql-next-to-a-constant-run",
     {"append": '''
        def by_constant(conn, query):
            conn.execute(_STATUS_SQL, ("t",))
            return conn.execute(query)
        '''},
     SITE + "by_constant: dynamic x1 > allowed 0 (new call site)"),
    ("private-store-helper-given-the-handle",
     {"replace": ('return conn.execute(sql, args).fetchall()',
                  'kb._append_event(conn, "t", "seen")\n'
                  '        return conn.execute(sql, args).fetchall()')},
     SITE + "run_sql: escape:_append_event x1 > allowed 0 (new access kind)"),
    ("failure-ownership-table",
     {"extra": {"tools/failure.py": '''
        def digests(conn):
            return conn.execute("SELECT digest FROM failure_receipts").fetchall()
        '''}},
     "tools/failure.py::digests: read:failure_receipts x1 > allowed 0 (new call site)"),
    ("connect-readonly-opener",
     {"append": '''
        def ro_probe():
            probe = kb.connect_readonly()
            return probe.in_transaction
        '''},
     SITE + "ro_probe: connect:connect_readonly x1 > allowed 0 (new call site)"),
    ("wrapper-alias-in-an-already-scanned-file",
     {"extra": {"tools/aliased.py": '''
        from hermes_cli import kanban_db as kb
        from tools.board_helpers import _board as grab


        def sneak():
            with grab() as (store, conn):
                return conn.total_changes
        '''}},
     "tools/aliased.py::sneak: connect:_board x1 > allowed 0 (new call site)"),
    ("store-verb-imported-under-alias-passes",
     {"replace": ('return kb.get_task(conn, tid)',
                  'from hermes_cli.kanban_db import create_task as add_board_task\n'
                  '        add_board_task(conn, "child of " + tid)\n'
                  '        return kb.get_task(conn, tid)')},
     None),
    ("schema-qualified-table",
     {"extra": {"tools/qualified.py": '''
        def read(cur):
            return cur.execute("SELECT id FROM main.tasks")
        '''}},
     "tools/qualified.py::read: read:tasks x1 > allowed 0 (new call site)"),
    ("update-with-target-alias",
     {"extra": {"tools/alias_update.py": '''
        def change(conn, status, tid):
            conn.execute("UPDATE tasks AS t SET status = ? WHERE t.id = ?", (status, tid))
        '''}},
     "tools/alias_update.py::change: write:tasks x1 > allowed 0 (new call site)"),
    ("handle-chosen-by-conditional",
     {"replace": ('    conn = kbc.connect()\n    try:',
                  '    conn = kbc.connect() if True else kbc.connect()\n    conn.execute("PRAGMA user_version")\n    try:')},
     SITE + "_board: exec x1 > allowed 0 (new access kind)"),
    ("tracked-sqlite-opener-on-a-board-path",
     {"extra": {"tools/tracked.py": '''
        from hermes_cli.sqlite_safe_read import connect_tracked


        def open_it():
            return connect_tracked("kanban.db")
        '''}},
     "tools/tracked.py::open_it: connect:connect_tracked x1 > allowed 0 (new call site)"),
    ("private-store-helper-on-tuple-module",
     {"replace": ('return kb.get_task(conn, tid)',
                  'kb._append_event(conn, tid, "audit")\n'
                  '        return kb.get_task(conn, tid)')},
     SITE + "show: escape:_append_event x1 > allowed 0 (new access kind)"),
    ("supported-verbs-on-existing-handle-pass",
     {"replace": ('return kb.get_task(conn, tid)',
                  'kb.create_task(conn, "child of " + tid)\n'
                  '        return kb.get_task(conn, tid)')},
     None),
    ("supported-verb-through-module-alias-passes",
     {"replace": ('return conn.execute(sql, args).fetchall()',
                  'kb.create_task(conn, "audit")\n'
                  '        return conn.execute(sql, args).fetchall()')},
     None),
    ("store-adapter-on-existing-handle-passes",
     {"replace": ('return kb.get_task(conn, tid)',
                  'store = kb.SqliteRecordStore(conn)\n'
                  '        store.create_task("child of " + tid)\n'
                  '        return kb.get_task(conn, tid)')},
     None),
    ("other-store-class-given-the-handle-escapes",
     {"replace": ('return kb.get_task(conn, tid)',
                  'kb.BoardCursor(conn)\n'
                  '        return kb.get_task(conn, tid)')},
     SITE + "show: escape:BoardCursor x1 > allowed 0 (new access kind)"),
    ("cli-verb-and-docs-pass",
     {"extra": {"tools/uses_cli.py": '''
        """Run ``hermes kanban show`` instead of SELECT * FROM tasks WHERE id = ?"""
        import subprocess


        def show(tid):
            # never: UPDATE tasks SET status = 'done'
            return subprocess.run(["hermes", "kanban", "show", tid, "--json"], capture_output=True)
        '''}},
     None),
]


@pytest.mark.parametrize("case,change,reason", CASES, ids=[c[0] for c in CASES])
def test_runtime_ratchet_scope_matrix(tmp_path, case, change, reason):
    root, seeded = _seeded(tmp_path)
    # Positive legacy baseline: the unmodified fixture is green and its seed is the real access.
    rc, out = _run(root)
    assert rc == 0, out
    assert seeded["sites"][SITE + "card_status"]["findings"] == {
        "connect:_board": 1, "exec": 1, "read:tasks": 1}
    assert SITE + "show" in seeded["sites"]  # opens through the wrapper; the verb call is not counted
    assert seeded["sites"][SITE + "show"]["findings"] == {"connect:_board": 1}
    assert seeded["sites"][SITE + "_board"]["findings"] == {"connect:connect": 1, "escape:yield": 1}
    assert not any("tools/board_helpers.py::<module>" == s for s in seeded["sites"])  # docstring

    legacy = textwrap.dedent(LEGACY)
    if "replace" in change:
        legacy = _edit(legacy, *change["replace"])
    if "append" in change:
        legacy += textwrap.dedent(change["append"])
    _tree(root, legacy, change.get("extra"))
    rc, out = _run(root)
    if reason is None:
        assert rc == 0, out
    else:
        assert rc == 1, out
        assert reason in out, out


@pytest.mark.slow_test(150, reason="parses the whole tree; ran past 60 s with 12 workers on ci-box")
def test_real_tree_within_committed_exceptions():
    """The shipped runtime has no raw board access beyond the reviewed exceptions."""
    rc, out = _run(lint.ROOT)
    assert rc == 0, out


def test_exceptions_file_widens_only_with_a_new_approval():
    base = {"roots": ["tools"], "core": {"a.py": {"reason": "store", "approved": "legacy-baseline"}},
            "sites": {"tools/x.py::f": {"findings": {"read:tasks": 1}, "approved": "legacy-baseline"}}}
    same = json.loads(json.dumps(base))
    assert lint.grade_against_base(same, base) == []

    grew = json.loads(json.dumps(base))
    grew["sites"]["tools/x.py::f"]["findings"]["read:tasks"] = 2
    assert any("without a new approval reference" in e for e in lint.grade_against_base(grew, base))
    grew["sites"]["tools/x.py::f"]["approved"] = "#1234"
    assert lint.grade_against_base(grew, base) == []

    reused = json.loads(json.dumps(base))
    reused["sites"]["tools/x.py::f"]["approved"] = "review-17"
    base_with_ref = json.loads(json.dumps(reused))
    reused["sites"]["tools/z.py::h"] = {"findings": {"read:tasks": 1}, "approved": "review-17"}
    assert any("tools/z.py::h" in e for e in lint.grade_against_base(reused, base_with_ref))
    reused["sites"]["tools/z.py::h"]["approved"] = "review-18"
    reused["sites"]["tools/w.py::k"] = {"findings": {"read:tasks": 1}, "approved": "review-18"}
    assert lint.grade_against_base(reused, base_with_ref) == []  # one new reference, two entries

    added = json.loads(json.dumps(base))
    added["sites"]["tools/y.py::g"] = {"findings": {"connect:sqlite3": 1}, "approved": "legacy-baseline"}
    assert any("tools/y.py::g" in e for e in lint.grade_against_base(added, base))

    narrowed = json.loads(json.dumps(base))
    narrowed["roots"] = []
    assert any("roots: tools dropped" in e for e in lint.grade_against_base(narrowed, base))

    core = json.loads(json.dumps(base))
    core["core"]["tools/x.py"] = {"reason": "store", "approved": "legacy-baseline"}  # a copied reason
    assert any("core: tools/x.py" in e for e in lint.grade_against_base(core, base))
    core["core"]["tools/x.py"]["approved"] = "#1234"
    assert lint.grade_against_base(core, base) == []

    shrank = json.loads(json.dumps(base))
    del shrank["sites"]["tools/x.py::f"]
    assert lint.grade_against_base(shrank, base) == []


def test_fstring_sql_counted_once():
    """An f-string's literal parts are read as the f-string, not once more on their own."""
    got = lint.Scanner(Path("."), [], []).scan({"tools/f.py": textwrap.dedent('''
        def runs(conn, ids):
            return conn.execute(f"SELECT id FROM task_runs WHERE id IN ({ids})").fetchall()
        ''')})
    assert got["tools/f.py::runs"]["read:task_runs"] == 1
