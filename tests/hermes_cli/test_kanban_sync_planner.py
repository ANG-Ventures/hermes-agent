"""Pure bounded change planner over a capture batch (``hermes_cli.kanban_sync_planner``).

Every board here is synthetic and local. Changes are produced by the public kanban functions (and
raw SQL where a case needs a shape the verbs cannot make), read with the public
``kanban_db_capture.read_batch``, planned, and, where a test plays the sender, acknowledged with the
public ``ack``. The planner itself never touches a connection.

The scale test applies one identical change script to a small board and a 40,000-card board and
counts SQLite VM steps and statements (data reads), not wall time.
"""
from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_sync_planner as planner
from hermes_cli.kanban_sync_planner import PlanError, plan_batch

NS = "synthetic-sync"
REPO = Path(__file__).resolve().parents[2]


# ── helpers ──────────────────────────────────────────────────────────────────


def _board(path: Path) -> sqlite3.Connection:
    return kb.connect(path)


def _read(conn, enr: cap.Enrollment, limit: int):
    rev, items = cap.read_batch(conn, namespace=enr.namespace, enrollment_id=enr.enrollment_id, limit=limit)
    fresh = cap.enrollment(conn)  # the paused flag is the sender's; read it with the batch
    return plan_batch(rev, items, enrollment=fresh, limit=limit), items


def _ack(conn, enr: cap.Enrollment, triples) -> int:
    return cap.ack(conn, triples, namespace=enr.namespace, enrollment_id=enr.enrollment_id)


def _drain(conn, enr: cap.Enrollment, limit: int = 5000) -> int:
    rounds = 0
    while True:
        rev, items = cap.read_batch(conn, namespace=enr.namespace, enrollment_id=enr.enrollment_id, limit=limit)
        if not items:
            return rounds
        _ack(conn, enr, items)
        rounds += 1


def _dirty(conn) -> list[tuple]:
    return sorted(tuple(r) for r in conn.execute("SELECT kind, key, generation FROM kanban_capture_dirty"))


def _accounted(plan: planner.Plan) -> list[tuple]:
    keys = [(s.kind, s.key, s.generation) for s in plan.resolved_sources()]
    keys += [(u.source.kind, u.source.key, u.source.generation) for u in plan.unresolved]
    return sorted(keys)


def _assert_lossless(plan, items) -> None:
    assert _accounted(plan) == sorted((i.kind, i.key, i.generation) for i in items)


def _clone_cards(conn, template_id: str, ids: list[str]) -> None:
    """Bulk-insert cards copying a template row (fast synthetic filler, no events)."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    rest = [c for c in cols if c != "id"]
    sql = (f"INSERT INTO tasks (id, {', '.join(rest)}) "
           f"SELECT ?, {', '.join(rest)} FROM tasks WHERE id = ?")
    conn.execute("BEGIN IMMEDIATE")
    conn.executemany(sql, [(i, template_id) for i in ids])
    conn.execute("COMMIT")


class Meter:
    """Counts SQLite VM steps and statements on one connection: data reads, not wall time."""

    def __init__(self, conn):
        self.conn, self.steps, self.statements = conn, 0, 0

    def _tick(self):
        self.steps += 1
        return 0

    def _stmt(self, _sql):
        self.statements += 1

    def __enter__(self):
        self.conn.set_progress_handler(self._tick, 1)
        self.conn.set_trace_callback(self._stmt)
        return self

    def __exit__(self, *exc):
        self.conn.set_progress_handler(None, 1)
        self.conn.set_trace_callback(None)


def _execute_reads(conn, plan) -> int:
    """A stand-in sender's targeted reads: one point read per affected card and per changed row."""
    rows = 0
    for group in plan.groups if not plan.paused else ():
        rows += len(conn.execute(
            f"SELECT id, {', '.join(cap.CARD_COLUMNS)} FROM tasks WHERE id = ?", (group.card_id,)).fetchall())
        for c in group.comments:
            rows += len(conn.execute("SELECT id, task_id, body FROM task_comments WHERE id = ?",
                                     (c.comment_id,)).fetchall())
        for link in group.links:
            rows += len(conn.execute("SELECT kind FROM task_links WHERE parent_id = ? AND child_id = ?",
                                     (link.parent_id, link.child_id)).fetchall())
    return rows


# ── purity ───────────────────────────────────────────────────────────────────


def test_planner_module_is_pure():
    tree = ast.parse((REPO / "hermes_cli" / "kanban_sync_planner.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {"__future__", "dataclasses", "itertools", "typing", "hermes_cli.kanban_db_capture"}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"open", "ack", "read_batch", "set_paused", "enroll"}


# ── cases ────────────────────────────────────────────────────────────────────


def test_empty_board_and_drained_board_plan_nothing(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    enr = cap.enroll(conn, NS)
    plan, items = _read(conn, enr, limit=10)
    assert items == [] and plan.groups == () and plan.unresolved == () and plan.reads == ()
    assert not plan.batch_full and not plan.starved and plan.ackable() == ()
    assert (plan.namespace, plan.enrollment_id, plan.revision) == (NS, enr.enrollment_id, 1)

    kb.create_task(conn, title="one", assignee="lane-a")
    _drain(conn, enr)
    for _ in range(3):  # repeated polling of an unchanged board reads no card
        plan, items = _read(conn, enr, limit=10)
        assert items == [] and plan.reads == ()


def test_groups_by_card_with_typed_links_and_source_keys(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    a = kb.create_task(conn, title="a", assignee="lane-a")
    b = kb.create_task(conn, title="b", assignee="lane-a")
    c = kb.create_task(conn, title="c", assignee="lane-a")
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)

    kb.edit_task(conn, a, title="a2")
    kb.add_comment(conn, b, "tester", "hello")
    kb.link_tasks(conn, a, c, kind="derived-from")
    plan, items = _read(conn, enr, limit=50)
    _assert_lossless(plan, items)
    assert plan.unresolved == ()
    assert plan.reads == tuple(sorted({a, b, c}))
    groups = {g.card_id: g for g in plan.groups}
    assert groups[a].card is not None and not groups[a].card.removed
    assert [x.source.kind for x in groups[b].comments] == ["comment"] and groups[b].card is None
    (link_a,), (link_c,) = groups[a].links, groups[c].links
    assert link_a is link_c and link_a.link_kind == "derived-from" and not link_a.removed
    assert (link_a.parent_id, link_a.child_id) == (a, c)
    # each source key carries its own generation, all within the batch revision
    for s in plan.resolved_sources():
        assert 1 < s.generation <= plan.revision
    assert sorted(plan.ackable()) == sorted((i.kind, i.key, i.generation) for i in items)


def test_repeated_changes_in_flight(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    a = kb.create_task(conn, title="a", assignee="lane-a")
    b = kb.create_task(conn, title="b", assignee="lane-a")
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)

    for n in range(5):  # five writes before a read coalesce into one key and one read
        kb.edit_task(conn, a, title=f"a{n}")
    plan1, items = _read(conn, enr, limit=10)
    assert plan1.reads == (a,) and len(items) == 1
    gen1 = plan1.groups[0].card.source.generation

    # Changes land while the plan is in flight; the sender then acks what it delivered.
    kb.edit_task(conn, a, title="a-late")
    kb.edit_task(conn, b, title="b-late")
    assert _ack(conn, enr, plan1.ackable()) == 0  # CAS: the newer generation stays dirty

    plan2, items = _read(conn, enr, limit=10)
    assert plan2.reads == tuple(sorted((a, b)))
    by = {g.card_id: g for g in plan2.groups}
    assert by[a].card.source.generation > gen1
    assert _ack(conn, enr, plan2.ackable()) == 2
    assert _read(conn, enr, limit=10)[0].reads == ()


def test_deleted_link_keeps_endpoints_and_deleted_comment_is_unresolved(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    p = kb.create_task(conn, title="p", assignee="lane-a")
    q = kb.create_task(conn, title="q", assignee="lane-a")
    gone = kb.create_task(conn, title="gone", assignee="lane-a")
    kb.link_tasks(conn, p, q, kind="derived-from")
    kb.add_comment(conn, gone, "tester", "c1")
    kb.add_comment(conn, gone, "tester", "c2")
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)

    assert kb.unlink_tasks(conn, p, q)
    plan, items = _read(conn, enr, limit=50)
    _assert_lossless(plan, items)
    by = {g.card_id: g for g in plan.groups}
    (gp,), (gq,) = by[p].links, by[q].links
    assert gp is gq and gp.removed and gp.link_kind is None and (gp.parent_id, gp.child_id) == (p, q)
    _ack(conn, enr, plan.ackable())

    kb.archive_task(conn, gone)
    kb.delete_archived_task(conn, gone)
    plan, items = _read(conn, enr, limit=50)
    _assert_lossless(plan, items)
    assert [g.card_id for g in plan.groups] == [gone] and plan.groups[0].card.removed
    assert len(plan.unresolved) == 2
    assert all(u.source.kind == "comment" and "owning card" in u.reason for u in plan.unresolved)
    unresolved_keys = {(u.source.kind, u.source.key) for u in plan.unresolved}
    assert not unresolved_keys & {(k, key) for k, key, _ in plan.ackable()}

    before = _dirty(conn)
    plan_batch(plan.revision, items, enrollment=cap.enrollment(conn), limit=50)  # planning writes nothing
    assert _dirty(conn) == before
    _ack(conn, enr, plan.ackable())
    # The unresolved comments are still dirty: surfaced again, never silently dropped.
    assert {(k, key) for k, key, _ in _dirty(conn)} == unresolved_keys


def test_bounded_batches(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    enr = cap.enroll(conn, NS)
    ids = [kb.create_task(conn, title=f"n{i}", assignee="lane-a") for i in range(250)]
    for i in range(0, 40, 2):
        kb.link_tasks(conn, ids[i], ids[i + 1], kind="derived-from")
    limit, delivered, rounds = 100, [], 0
    while True:
        plan, items = _read(conn, enr, limit=limit)
        if not items:
            break
        rounds += 1
        assert plan.batch_size <= limit and len(plan.reads) <= 2 * limit
        assert not plan.starved
        _assert_lossless(plan, items)
        delivered += plan.ackable()
        assert _ack(conn, enr, plan.ackable()) == len(items)
    assert rounds == 3  # 250 cards + 20 links = 270 keys at 100 per batch
    assert len(delivered) == len({(k, key) for k, key, _ in delivered}) == 270


def test_active_dependency_parent_does_not_fan_out(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    parent = kb.create_task(conn, title="parent", assignee="lane-a")
    children = [kb.create_task(conn, title=f"child{i}", assignee="lane-a", parents=[parent]) for i in range(3)]
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)
    statuses = dict(conn.execute("SELECT id, status FROM tasks"))
    assert {statuses[c] for c in children} == {"todo"}  # gated on the active parent

    kb.edit_task(conn, parent, title="parent v2")
    plan, _ = _read(conn, enr, limit=50)
    assert plan.reads == (parent,)  # an active parent's edit is not a read of its children
    _ack(conn, enr, plan.ackable())

    assert kb.claim_task(conn, parent)
    assert kb.complete_task(conn, parent, result="done")
    plan, items = _read(conn, enr, limit=50)
    # the promotion of each child is its own captured status change: read exactly those cards
    assert set(plan.reads) == {parent, *children}
    assert all(g.card is not None and not g.links for g in plan.groups)

    # a new blocks link to a still-active parent: typed, in both endpoint groups
    _ack(conn, enr, plan.ackable())
    blocker = kb.create_task(conn, title="blocker", assignee="lane-a")
    late = kb.create_task(conn, title="late", assignee="lane-a")
    _drain(conn, enr)
    kb.link_tasks(conn, blocker, late)
    plan, items = _read(conn, enr, limit=50)
    by = {g.card_id: g for g in plan.groups}
    assert by[blocker].links[0].link_kind == "blocks" and by[late].links == by[blocker].links


def test_pause_and_resume(tmp_path, all_assignees_spawnable):
    conn = _board(tmp_path / "b.db")
    a = kb.create_task(conn, title="a", assignee="lane-a")
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)

    cap.set_paused(conn, True, namespace=NS, enrollment_id=enr.enrollment_id)
    kb.edit_task(conn, a, title="while paused")
    b = kb.create_task(conn, title="b while paused", assignee="lane-a")
    plan, items = _read(conn, enr, limit=50)
    assert plan.paused and plan.reads == () and plan.ackable() == ()
    _assert_lossless(plan, items)  # still classified, nothing dropped
    before = _dirty(conn)

    cap.set_paused(conn, False, namespace=NS, enrollment_id=enr.enrollment_id)
    plan, items = _read(conn, enr, limit=50)
    assert not plan.paused and plan.reads == tuple(sorted((a, b)))
    assert sorted(plan.ackable()) == before


def test_cursor_starvation_is_explicit(tmp_path, all_assignees_spawnable):
    """read_batch has no cursor: unresolved keys at the head fill every later batch.

    Documented limitation of the existing API: a comment tombstone's owner is not representable,
    so the planner cannot resolve it and never acks it. With ``limit`` such keys at the head, a
    newer card change is unreachable at that limit; the plan reports ``starved`` and offers
    nothing, instead of acking or guessing.
    """
    conn = _board(tmp_path / "b.db")
    doomed = kb.create_task(conn, title="doomed", assignee="lane-a")
    for n in range(3):
        kb.add_comment(conn, doomed, "tester", f"c{n}")
    other = kb.create_task(conn, title="other", assignee="lane-a")
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)

    kb.archive_task(conn, doomed)
    _ack(conn, enr, _read(conn, enr, limit=50)[0].ackable())
    kb.delete_archived_task(conn, doomed)
    plan, _ = _read(conn, enr, limit=50)
    assert [g.card_id for g in plan.groups] == [doomed] and len(plan.unresolved) == 3
    _ack(conn, enr, plan.ackable())  # the card tombstone is delivered; the comments are not

    kb.edit_task(conn, other, title="other v2")
    for _ in range(3):  # same head every poll
        plan, items = _read(conn, enr, limit=3)
        assert plan.batch_full and plan.starved and plan.reads == () and plan.ackable() == ()
        assert {i.kind for i in items} == {"comment"}
    wider, _ = _read(conn, enr, limit=4)
    assert not wider.starved and wider.reads == (other,) and len(wider.unresolved) == 3


def test_link_key_the_capture_api_cannot_split(tmp_path, all_assignees_spawnable):
    """A card id containing '>' (raw SQL can write one) makes the link key ambiguous.

    Failing example of the existing API: ``read_batch`` partitions ``"x>y>z"`` at the FIRST '>',
    looks up ``("x", "y>z")``, finds nothing and reports the LIVE link ``("x>y", "z")`` as removed.
    The planner does not trust that tombstone: the key is surfaced as unresolved.
    """
    conn = _board(tmp_path / "b.db")
    tmpl = kb.create_task(conn, title="tmpl", assignee="lane-a")
    _clone_cards(conn, tmpl, ["x>y", "z"])
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)
    conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES ('x>y', 'z', 'derived-from')")
    plan, items = _read(conn, enr, limit=10)
    (item,) = items
    assert item.key == "x>y>z" and item.state is None  # the API's wrong tombstone
    assert plan.groups == () and [u.reason for u in plan.unresolved] == [
        "link key does not split into two endpoints"]
    assert plan.ackable() == ()


def test_rejects_input_that_is_not_one_bounded_batch():
    enr = cap.Enrollment(NS, "e" * 32, 5, False)
    one = cap.Item("card", "t_1", 2, {"id": "t_1"})
    with pytest.raises(PlanError):
        plan_batch(5, [one, one], enrollment=enr, limit=10)  # duplicate key
    with pytest.raises(PlanError):
        plan_batch(5, [one, cap.Item("card", "t_2", 3, None)], enrollment=enr, limit=1)  # over limit
    with pytest.raises(PlanError):
        plan_batch(5, [cap.Item("card", "t_1", 9, None)], enrollment=enr, limit=10)  # future generation
    with pytest.raises(PlanError):
        plan_batch(5, [one], enrollment=enr, limit=0)
    with pytest.raises(PlanError):
        plan_batch(5, [cap.Item("event", "1", 2, None)], enrollment=enr, limit=10)


def test_oversized_input_is_read_at_most_limit_plus_one():
    """An Iterable input is consumed only up to limit + 1, then rejected."""
    enr = cap.Enrollment(NS, "e" * 32, 5, False)
    limit = 3
    pulled = []

    def endless():
        n = 0
        while True:
            n += 1
            if n > limit + 1:
                raise AssertionError(f"planner read item {n}, past limit + 1")
            pulled.append(n)
            yield cap.Item("card", f"t_{n}", 2, {"id": f"t_{n}"})

    with pytest.raises(PlanError):
        plan_batch(5, endless(), enrollment=enr, limit=limit)
    assert pulled == [1, 2, 3, 4]
    # an exact-limit generator still plans
    plan = plan_batch(5, (cap.Item("card", f"t_{n}", 2, {"id": f"t_{n}"}) for n in range(limit)),
                      enrollment=enr, limit=limit)
    assert plan.batch_size == limit and len(plan.groups) == limit


@pytest.mark.parametrize("key", [
    "\u00b9",                 # superscript one: isdigit() true, int() raises
    "1\u00b2",                # trailing superscript
    "\u0661",                 # Arabic-Indic one: int() would alias comment 1
    "\uff11",                 # fullwidth one
    "",
    "0", "01", "007",         # not canonical str(rowid)
    "-1", "+1", " 1", "1 ", "1_0", "1.0", "0x1",
    str(2**63),               # past the SQLite rowid range
    "9" * 20,
    "1" * 400,                # oversized
])
def test_malformed_comment_key_stays_unresolved_with_source(key):
    enr = cap.Enrollment(NS, "e" * 32, 5, False)
    real = cap.Item("comment", "1", 2, {"task_id": "t_1", "retained": False})
    bad = cap.Item("comment", key, 3, {"task_id": "t_1", "retained": False})
    plan = plan_batch(5, [real, bad], enrollment=enr, limit=10)
    (group,) = plan.groups
    assert [c.comment_id for c in group.comments] == [1]  # the real id, not aliased
    assert [(u.source, u.reason) for u in plan.unresolved] == [
        (planner.SourceKey("comment", key, 3), "comment key is not a comment id")]
    assert ("comment", key, 3) not in plan.ackable()


@pytest.mark.parametrize("key,value", [("1", 1), ("42", 42), (str(2**63 - 1), 2**63 - 1)])
def test_canonical_comment_key_resolves(key, value):
    enr = cap.Enrollment(NS, "e" * 32, 5, False)
    plan = plan_batch(5, [cap.Item("comment", key, 2, {"task_id": "t_1"})], enrollment=enr, limit=10)
    assert plan.groups[0].comments[0].comment_id == value and plan.unresolved == ()


# ── scale ────────────────────────────────────────────────────────────────────


def _scale_board(path: Path, filler: int):
    conn = _board(path)
    labels = {name: kb.create_task(conn, title=name, assignee="lane-a")
              for name in ("A", "B", "C", "D")}
    _clone_cards(conn, labels["A"], [f"t_fill{n:06d}" for n in range(filler)])
    enr = cap.enroll(conn, NS)
    _drain(conn, enr)
    return conn, enr, labels


def _change_script(conn, ids) -> None:
    kb.edit_task(conn, ids["A"], title="A v2")
    kb.edit_task(conn, ids["A"], title="A v3")
    kb.add_comment(conn, ids["B"], "tester", "note")
    kb.link_tasks(conn, ids["C"], ids["D"], kind="derived-from")
    kb.link_tasks(conn, ids["A"], ids["B"], kind="derived-from")
    kb.unlink_tasks(conn, ids["A"], ids["B"])


def _measured_cycle(conn, enr, limit=100):
    with Meter(conn) as m:
        plan, items = _read(conn, enr, limit=limit)
        rows = _execute_reads(conn, plan)
    return plan, items, rows, m


def test_request_plan_is_independent_of_board_size(tmp_path, all_assignees_spawnable):
    results = {}
    for name, filler in (("small", 16), ("large", 40_000)):
        conn, enr, ids = _scale_board(tmp_path / f"{name}.db", filler)
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == filler + 4

        # Steady state: unchanged board, repeated polls.
        steady = []
        for _ in range(5):
            plan, items, rows, m = _measured_cycle(conn, enr)
            assert items == [] and plan.reads == () and rows == 0
            steady.append((m.steps, m.statements))

        _change_script(conn, ids)
        plan, items, rows, m = _measured_cycle(conn, enr)
        _assert_lossless(plan, items)
        back = {v: k for k, v in ids.items()}
        shape = (tuple(sorted(back[c] for c in plan.reads)), len(items), len(plan.unresolved), rows)
        _ack(conn, enr, plan.ackable())

        with Meter(conn) as full:
            conn.execute(f"SELECT id, {', '.join(cap.CARD_COLUMNS)} FROM tasks").fetchall()
        results[name] = {"steady": steady, "change": (m.steps, m.statements), "shape": shape,
                         "full_scan_steps": full.steps}
        conn.close()

    small, large = results["small"], results["large"]
    print("scale-proof", results)
    # identical request plan: same cards, same item count, same rows read
    assert small["shape"] == large["shape"] and small["shape"][0] == ("A", "B", "C", "D")
    # identical statement count, steady and on change
    assert [s for _, s in small["steady"]] == [s for _, s in large["steady"]]
    assert small["change"][1] == large["change"][1]
    # VM steps (data reads) do not grow with the board: steady polls are equal, the change
    # cycle is within a small constant of the small board
    assert [s for s, _ in small["steady"]] == [s for s, _ in large["steady"]]
    assert large["change"][0] <= small["change"][0] + 200
    # and a steady poll on the large board is nowhere near a scan of it
    assert max(s for s, _ in large["steady"]) * 100 < large["full_scan_steps"]
