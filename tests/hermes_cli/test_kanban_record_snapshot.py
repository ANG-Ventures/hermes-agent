"""Offline lossless record comparison for blank-cache recovery (t_afcb0449).

Two disposable boards on the real ``kanban_db`` schema are built independently
from one synthetic scenario through the kanban_db API. Their record snapshots
(``kanban_record_snapshot``) must be byte-identical; then one mutation per record
class and verdict (missing / changed / extra) must be reported as exactly that
record and nothing else. Synthetic data only.

This proves the comparison, not a restore: nothing here encodes, stores or
rebuilds a board from another format.
"""

from __future__ import annotations

import itertools
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import kanban_record_snapshot as rs
from tests.hermes_cli.kanban_record_snapshot import Discrepancy

T0 = 1_900_000_000
PREFIX = "Ünïcödé 漢字 ✓ " * 20          # 260 chars, multi-byte
COLLIDE_STEM = PREFIX[:254]              # titles identical through char 254
TITLE_A = COLLIDE_STEM + " — alpha tail ⚑" * 4
TITLE_B = COLLIDE_STEM + " — beta tail ⚐" * 4
BIG_BODY = "".join(f"line {i:06d} ✱ synthetic body ½\n" for i in range(9_000))
N_COMMENTS = 205
REMOVED_COMMENT_INDEX = 17


class _Clock:
    def __init__(self) -> None:
        self.now = float(T0)

    def __call__(self) -> float:
        return self.now


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Both boards, built once per module; tests mutate private copies."""
    tmp_path = tmp_path_factory.mktemp("boards")
    home = tmp_path / ".hermes"
    home.mkdir()
    with pytest.MonkeyPatch.context() as monkeypatch:
        for var in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                    "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACES_ROOT",
                    "HERMES_KANBAN_ATTACHMENTS_ROOT", "HERMES_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        clock = _Clock()
        monkeypatch.setattr(time, "time", clock)
        kb.init_db()
        env = (home, clock, monkeypatch)
        paths, all_ids = [], []
        for name in ("origin", "rebuilt"):
            conn, ids = _build(env, name)
            conn.close()
            paths.append(home / f"{name}.db")
            all_ids.append(ids)
    assert all_ids[0] == all_ids[1]  # same ids, independently minted
    return paths, all_ids[0]


def _build(env, name: str) -> tuple[object, dict]:
    """Build the synthetic scenario on a fresh board file; return (conn, ids)."""
    home, clock, monkeypatch = env
    seq = itertools.count(1)
    monkeypatch.setattr(kb, "_new_task_id", lambda: f"t_{next(seq):08x}")
    clock.now = float(T0)
    conn = kb.connect(db_path=home / f"{name}.db")

    def tick() -> None:
        clock.now += 7

    ids: dict = {}
    # priorities inside one narrow band: every value must survive exactly
    for label, title, prio, assignee in (
        ("a", TITLE_A, 1, "daedalus"),
        ("b", TITLE_B, 2, "daedalus"),
        ("big", "Big body card", 3, None),
        ("chatty", "Card with many comments", 4, "argus"),
        ("p", "Link parent", 5, "daedalus"),
        ("q", "Link child", 6, None),
    ):
        ids[label] = kb.create_task(conn, title=title, body=None if label != "big" else BIG_BODY,
                                    assignee=assignee, priority=prio, created_by="operator")
        tick()
    ids["t"] = kb.create_task(conn, title="Triage card", body="short body", assignee=None,
                              priority=2, created_by="operator", triage=True)
    tick()
    kb.block_task(conn, ids["b"], reason="synthetic block", kind="needs_input")
    tick()

    # typed, directed links; one removed later
    kb.link_tasks(conn, ids["p"], ids["q"], kind="after-merge")
    kb.link_tasks(conn, ids["a"], ids["q"], kind="derived-from")
    kb.link_tasks(conn, ids["p"], ids["big"], kind="blocks")
    kb.link_tasks(conn, ids["t"], ids["big"], kind="derived-from")
    tick()
    assert kb.unlink_tasks(conn, ids["t"], ids["big"])
    ids["removed_link"] = f"{ids['t']}->{ids['big']}"

    comment_ids = []
    for i in range(N_COMMENTS):
        tick()
        comment_ids.append(kb.add_comment(conn, ids["chatty"], ("operator", "daedalus", "argus")[i % 3],
                                          f"comment {i} ✎ {'ø' * (i % 11)}"))
    ids["comments"] = comment_ids
    # No kanban_db verb removes a comment; a removal is a row delete.
    removed = comment_ids[REMOVED_COMMENT_INDEX]
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id = ?", (removed,))
    ids["removed_comment"] = removed

    tick()
    ids["att"] = [
        kb.add_attachment(conn, ids["a"], filename="notes ✓.txt",
                          stored_path=str(home / name / "blobs" / "1"), content_type="text/plain",
                          size=42, uploaded_by="operator"),
        kb.add_attachment(conn, ids["big"], filename="diagram.png",
                          stored_path=str(home / name / "blobs" / "2"), content_type="image/png",
                          size=123_456, uploaded_by="daedalus"),
    ]
    return conn, ids


@pytest.fixture
def boards(built, tmp_path):
    (path_a, path_b), ids = built
    conns = []
    for src in (path_a, path_b):
        dst = tmp_path / src.name
        shutil.copyfile(src, dst)
        conns.append(sqlite3.connect(dst))
    yield conns[0], conns[1], ids
    for conn in conns:
        conn.close()


def _exactly(conn_a, conn_b) -> list[Discrepancy]:
    return rs.compare(rs.snapshot(conn_a), rs.snapshot(conn_b))


def test_schema_columns_all_classified(boards):
    conn_a, _, _ = boards
    assert rs.unclassified_columns(conn_a) == {}


def test_scenario_covers_the_hard_cases(boards):
    conn_a, _, ids = boards
    snap = rs.snapshot(conn_a)
    cards = snap["cards"]
    ta, tb = cards[ids["a"]]["title"], cards[ids["b"]]["title"]
    assert ta[:254] == tb[:254] and ta != tb and len(ta) > 254
    assert len(cards[ids["big"]]["body"]) > 250_000
    assert len(snap["comments"]) == N_COMMENTS - 1 > 200
    assert str(ids["removed_comment"]) not in snap["comments"]
    assert ids["removed_link"] not in snap["links"]
    kinds = {k: v["kind"] for k, v in snap["links"].items()}
    assert sorted(kinds.values()) == ["after-merge", "blocks", "derived-from"]
    assert sorted(c["priority"] for c in cards.values()) == [1, 2, 2, 3, 4, 5, 6]
    assert {c["status"] for c in cards.values()} >= {"ready", "blocked", "triage", "todo"}
    for att in snap["attachments"].values():
        assert set(att) == {"task_id", "filename", "content_type", "size", "uploaded_by", "created_at"}


def test_independent_boards_snapshot_identical(boards):
    conn_a, conn_b, _ = boards
    a, b = rs.snapshot(conn_a), rs.snapshot(conn_b)
    assert rs.compare(a, b) == []
    assert rs.canonical_bytes(a) == rs.canonical_bytes(b)
    # stable across re-reads
    assert rs.canonical_bytes(rs.snapshot(conn_a)) == rs.canonical_bytes(a)


def test_execution_and_machine_fields_are_not_records(boards):
    conn_a, conn_b, ids = boards
    with conn_b:
        conn_b.execute("UPDATE tasks SET worker_pid = 4242, claim_lock = 'h:1', claim_expires = 9,"
                       " last_heartbeat_at = 9, current_run_id = 77, consecutive_failures = 3,"
                       " origin_host = 'elsewhere', workspace_path = '/other/host/ws'"
                       " WHERE id = ?", (ids["a"],))
        conn_b.execute("UPDATE task_comments SET run_id = 77, session_ref = 's-x'")
        conn_b.execute("UPDATE task_attachments SET stored_path = '/a/different/machine/blob'")
        conn_b.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'noise', 1)",
                       (ids["a"],))
    assert _exactly(conn_a, conn_b) == []


def _sql(conn, stmt: str, *args) -> None:
    with conn:
        conn.execute(stmt, args)


# (record class, verdict) -> (mutation on the rebuilt board, the one expected discrepancy)
def _mutations(ids):
    c_mid = ids["comments"][150]
    c_removed = ids["removed_comment"]
    p, q, a, t, big = ids["p"], ids["q"], ids["a"], ids["t"], ids["big"]
    return {
        "cards/missing": (
            lambda c: _sql(c, "DELETE FROM tasks WHERE id = ?", ids["chatty"]),
            [Discrepancy("missing", "cards", ids["chatty"], None, "")]),
        "cards/extra": (
            lambda c: _sql(c, "INSERT INTO tasks (id, title, status, created_at) "
                              "VALUES ('t_ffffffff', 'ghost', 'ready', 1)"),
            [Discrepancy("extra", "cards", "t_ffffffff", None, "")]),
        "cards/changed-title-truncated-254": (
            lambda c: _sql(c, "UPDATE tasks SET title = substr(title, 1, 254) WHERE id = ?", a),
            [("changed", "cards", a, "title")]),
        "cards/changed-title-collapsed-onto-sibling": (
            lambda c: _sql(c, "UPDATE tasks SET title = ? WHERE id = ?", TITLE_A, ids["b"]),
            [("changed", "cards", ids["b"], "title")]),
        "cards/changed-body-truncated-250000": (
            lambda c: _sql(c, "UPDATE tasks SET body = substr(body, 1, 250000) WHERE id = ?", big),
            [("changed", "cards", big, "body")]),
        "cards/changed-priority-in-band": (
            lambda c: _sql(c, "UPDATE tasks SET priority = 3 WHERE id = ?", ids["b"]),
            [Discrepancy("changed", "cards", ids["b"], "priority", "int 2 -> int 3")]),
        "cards/changed-status": (
            lambda c: _sql(c, "UPDATE tasks SET status = 'ready' WHERE id = ?", ids["b"]),
            [Discrepancy("changed", "cards", ids["b"], "status", "blocked -> ready")]),
        "cards/changed-assignee": (
            lambda c: _sql(c, "UPDATE tasks SET assignee = NULL WHERE id = ?", ids["chatty"]),
            [("changed", "cards", ids["chatty"], "assignee")]),
        "comments/missing": (
            lambda c: _sql(c, "DELETE FROM task_comments WHERE id = ?", c_mid),
            [Discrepancy("missing", "comments", str(c_mid), None, "")]),
        "comments/extra-removed-resurrected": (
            lambda c: _sql(c, "INSERT INTO task_comments (id, task_id, author, body, created_at) "
                              "VALUES (?, ?, 'operator', 'back from the dead', 1)",
                           c_removed, ids["chatty"]),
            [Discrepancy("extra", "comments", str(c_removed), None, "")]),
        "comments/changed-author": (
            lambda c: _sql(c, "UPDATE task_comments SET author = 'someone' WHERE id = ?", c_mid),
            [("changed", "comments", str(c_mid), "author")]),
        "comments/changed-time": (
            lambda c: _sql(c, "UPDATE task_comments SET created_at = created_at + 1 WHERE id = ?", c_mid),
            [("changed", "comments", str(c_mid), "created_at")]),
        "links/missing": (
            lambda c: _sql(c, "DELETE FROM task_links WHERE parent_id = ? AND child_id = ?", p, big),
            [Discrepancy("missing", "links", f"{p}->{big}", None, "")]),
        "links/extra-removed-resurrected": (
            lambda c: _sql(c, "INSERT INTO task_links (parent_id, child_id, kind) "
                              "VALUES (?, ?, 'derived-from')", t, big),
            [Discrepancy("extra", "links", ids["removed_link"], None, "")]),
        "links/changed-after-merge-to-derived-from": (
            lambda c: _sql(c, "UPDATE task_links SET kind = 'derived-from' "
                              "WHERE parent_id = ? AND child_id = ?", p, q),
            [Discrepancy("changed", "links", f"{p}->{q}", "kind", "after-merge -> derived-from")]),
        "links/changed-after-merge-to-blocks": (
            lambda c: _sql(c, "UPDATE task_links SET kind = 'blocks' "
                              "WHERE parent_id = ? AND child_id = ?", p, q),
            [Discrepancy("changed", "links", f"{p}->{q}", "kind", "after-merge -> blocks")]),
        "links/direction-reversed": (
            lambda c: _sql(c, "UPDATE task_links SET parent_id = child_id, child_id = parent_id "
                              "WHERE parent_id = ? AND child_id = ?", a, q),
            [Discrepancy("missing", "links", f"{a}->{q}", None, ""),
             Discrepancy("extra", "links", f"{q}->{a}", None, "")]),
        "attachments/missing": (
            lambda c: _sql(c, "DELETE FROM task_attachments WHERE id = ?", ids["att"][1]),
            [Discrepancy("missing", "attachments", str(ids["att"][1]), None, "")]),
        "attachments/extra": (
            lambda c: _sql(c, "INSERT INTO task_attachments (id, task_id, filename, stored_path, size, "
                              "created_at) VALUES (99, ?, 'x.bin', '/x', 1, 1)", a),
            [Discrepancy("extra", "attachments", "99", None, "")]),
        "attachments/changed-size": (
            lambda c: _sql(c, "UPDATE task_attachments SET size = size + 1 WHERE id = ?", ids["att"][0]),
            [Discrepancy("changed", "attachments", str(ids["att"][0]), "size", "int 42 -> int 43")]),
    }


MUTATION_NAMES = sorted(_mutations({"comments": [0] * 200, "att": [0, 0], "removed_comment": 0,
                                    "removed_link": "", **{k: "" for k in
                                                           ("p", "q", "a", "b", "t", "big", "chatty")}}))


@pytest.mark.parametrize("name", MUTATION_NAMES)
def test_one_mutation_is_reported_exactly(boards, name):
    conn_a, conn_b, ids = boards
    mutate, expected = _mutations(ids)[name]
    mutate(conn_b)
    got = _exactly(conn_a, conn_b)
    if all(isinstance(e, Discrepancy) for e in expected):
        assert got == expected, rs.format_report(got)
    else:  # text field: check identity, the detail is a digest
        assert [(d.verdict, d.record_class, d.key, d.field) for d in got] == expected, rs.format_report(got)
        if got[0].field in ("title", "body", "author", "assignee"):
            assert "sha256=" in got[0].detail or "null" in got[0].detail


def test_every_class_has_missing_changed_and_extra_arms():
    seen = {(n.split("/")[0], n.split("/")[1].split("-")[0]) for n in MUTATION_NAMES}
    for cls in ("cards", "comments", "links", "attachments"):
        for verdict in ("missing", "changed", "extra"):
            assert (cls, verdict) in seen, (cls, verdict)


def test_report_carries_no_payload(boards):
    conn_a, conn_b, ids = boards
    for name in ("cards/changed-title-truncated-254", "cards/changed-body-truncated-250000",
                 "comments/changed-author", "comments/extra-removed-resurrected"):
        _mutations(ids)[name][0](conn_b)
    report = rs.format_report(_exactly(conn_a, conn_b))
    assert report.startswith("4 record discrepancies"), report
    for payload in (PREFIX[:20], "synthetic body", "someone", "back from the dead", "comment 150"):
        assert payload not in report, payload
    assert rs.format_report([]) == "records identical"


# --- round 1 send-back (operator, 960a11ed) ---------------------------------

def _kanban_conn(path: Path, monkeypatch, tmp_path):
    """A normal kanban_db connection (it installs the lossy text_factory) on a board copy."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes-rt"))
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    return kb.connect(db_path=path)


def test_invalid_utf8_is_rejected_not_collapsed_on_kanban_connections(boards, tmp_path, monkeypatch):
    """CAST(X'FF' AS TEXT) and char(65533) must never compare equal."""
    conn_a, conn_b, ids = boards
    _sql(conn_a, "UPDATE tasks SET title = CAST(X'FF' AS TEXT) WHERE id = ?", ids["q"])
    _sql(conn_b, "UPDATE tasks SET title = char(65533) WHERE id = ?", ids["q"])
    paths = [Path(c.execute("PRAGMA database_list").fetchone()[2]) for c in (conn_a, conn_b)]
    ka, kbb = (_kanban_conn(p, monkeypatch, tmp_path) for p in paths)
    try:
        lossy = ka.text_factory
        assert lossy is kb._lossy_text and kbb.text_factory is kb._lossy_text
        # the hazard: the kanban connection's own decoding makes the two titles equal
        raw = [c.execute("SELECT title FROM tasks WHERE id = ?", (ids["q"],)).fetchone()[0]
               for c in (ka, kbb)]
        assert raw[0] == raw[1] == "\ufffd"
        with pytest.raises(ValueError) as exc:
            rs.snapshot(ka)
        assert "\ufffd" not in str(exc.value) and "title" in str(exc.value)
        assert ka.text_factory is lossy  # connection unchanged on failure
        good = rs.snapshot(kbb)
        assert kbb.text_factory is lossy
        assert good["cards"][ids["q"]]["title"] == "\ufffd"
        # the clean board still snapshots identically through a kanban connection
        assert rs.canonical_bytes(rs.snapshot(kbb)) == rs.canonical_bytes(good)
    finally:
        ka.close()
        kbb.close()


def test_kanban_connection_snapshot_matches_plain_connection(boards, tmp_path, monkeypatch):
    conn_a, _, _ = boards
    path = Path(conn_a.execute("PRAGMA database_list").fetchone()[2])
    kc = _kanban_conn(path, monkeypatch, tmp_path)
    try:
        assert rs.canonical_bytes(rs.snapshot(kc)) == rs.canonical_bytes(rs.snapshot(conn_a))
    finally:
        kc.close()


SENTINEL = "SENTINEL-payload-7f3a"


@pytest.mark.parametrize("stmt", [
    "UPDATE tasks SET status = '" + SENTINEL + "' WHERE id = ?",
    "UPDATE task_links SET kind = '" + SENTINEL + "' WHERE parent_id = ?",
])
def test_unknown_enum_value_is_not_echoed(boards, stmt):
    conn_a, conn_b, ids = boards
    _sql(conn_b, stmt, ids["p"])
    got = _exactly(conn_a, conn_b)
    assert got and all(d.verdict == "changed" for d in got)
    report = rs.format_report(got)
    assert SENTINEL not in report, report
    assert "sha256=" in report


def test_unexpected_value_type_is_not_echoed():
    snap = {"schema": rs.SNAPSHOT_SCHEMA, "cards": {"t_1": {"priority": 1}},
            "comments": {}, "links": {}, "attachments": {}}
    other = {**snap, "cards": {"t_1": {"priority": [SENTINEL]}}}
    with pytest.raises(ValueError) as exc:
        rs.compare(snap, other)
    assert SENTINEL not in str(exc.value)


def test_untrusted_key_is_not_echoed():
    snap = {"schema": rs.SNAPSHOT_SCHEMA, "cards": {}, "comments": {}, "links": {}, "attachments": {}}
    other = {**snap, "cards": {SENTINEL + " body text": {"title": "x"}}}
    report = rs.format_report(rs.compare(snap, other))
    assert report.startswith("1 record discrepancies") and SENTINEL not in report, report


TOKEN = "ghp_SENTINEL7f3aTokenShaped0123456789"  # id-like charset, not a minted id


@pytest.mark.parametrize("cls,key", [
    ("cards", TOKEN), ("cards", "t_SENTINEL"), ("comments", TOKEN), ("comments", "0123"),
    ("links", TOKEN + "->" + TOKEN), ("links", "t_00000001->" + TOKEN), ("attachments", TOKEN),
])
def test_token_shaped_key_is_not_echoed(cls, key):
    empty = {"schema": rs.SNAPSHOT_SCHEMA, "cards": {}, "comments": {}, "links": {}, "attachments": {}}
    other = {**empty, cls: {key: {}}}
    report = rs.format_report(rs.compare(empty, other))
    assert report.startswith("1 record discrepancies"), report
    assert key not in report and "SENTINEL" not in report and "key sha256=" in report, report


def test_token_shaped_field_is_not_echoed():
    snap = {"schema": rs.SNAPSHOT_SCHEMA, "cards": {"t_00000001": {"title": "x"}},
            "comments": {}, "links": {}, "attachments": {}}
    other = {**snap, "cards": {"t_00000001": {"title": "x", TOKEN: 1}}}
    report = rs.format_report(rs.compare(snap, other))
    assert TOKEN not in report and "field sha256=" in report, report
    other = {**snap, "cards": {"t_00000001": {"title": "x", TOKEN: [1]}}}
    with pytest.raises(ValueError) as exc:
        rs.compare(snap, other)
    assert TOKEN not in str(exc.value)


def test_minted_ids_and_record_fields_stay_readable(boards):
    conn_a, conn_b, ids = boards
    for name in ("cards/changed-title-truncated-254", "comments/changed-author"):
        _mutations(ids)[name][0](conn_b)
    _sql(conn_b, "DELETE FROM task_links WHERE parent_id = ?", ids["p"])
    got = _exactly(conn_a, conn_b)
    report = rs.format_report(got)
    assert "key sha256=" not in report and "field sha256=" not in report, report
    assert ".title:" in report and ".author:" in report and "missing links[t_" in report, report


@pytest.mark.parametrize("direction", ["absent-in-actual", "absent-in-expected"])
def test_missing_field_is_not_equal_to_null(boards, direction):
    conn_a, conn_b, ids = boards
    _sql(conn_a, "UPDATE tasks SET assignee = NULL WHERE id = ?", ids["q"])
    _sql(conn_b, "UPDATE tasks SET assignee = NULL WHERE id = ?", ids["q"])
    exp, act = rs.snapshot(conn_a), rs.snapshot(conn_b)
    assert exp["cards"][ids["q"]]["assignee"] is None
    victim = act if direction == "absent-in-actual" else exp
    del victim["cards"][ids["q"]]["assignee"]
    got = rs.compare(exp, act)
    side = "absent"
    want = "null -> absent" if direction == "absent-in-actual" else "absent -> null"
    assert got == [Discrepancy("changed", "cards", ids["q"], "assignee", want)], rs.format_report(got)
    assert side in rs.format_report(got)
