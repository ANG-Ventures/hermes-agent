"""Linear enrollment, active first (t_e5c02eab): the nonterminal cards and, recursively, their REQUIRED parents.

A fresh enrollment seeds every nonterminal card, then walks child -> parent over ``blocks`` and ``after-merge`` only
(cycle-safe). A closed descendant does not admit history, nor does a ``derived-from`` link alone. A link with one end
out of scope is withheld: never sent, never acknowledged, counted on the ``links: withheld=`` line, and sent once both
ends are in (a reopen, a new prerequisite). Inclusion only ever grows; an enrolled cohort is never trimmed.

Offline: the real ``linear-sync`` verb against W1's recorded GraphQL fake (``FakeLinear``); boards in ``tmp_path``;
synthetic text only. Every check reads the requests the fake recorded, not local counts alone.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from time import perf_counter

import pytest
from hypothesis import given, strategies as st

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, MUTATING, _board, _counts, _ops
from tests.hermes_cli.test_kanban_linear_transport import NS, ORG, TEAM, FakeLinear
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


def _done(conn, *cards: str) -> None:
    with kb.write_txn(conn):
        conn.executemany("UPDATE tasks SET status = 'done' WHERE id = ?", [(c,) for c in cards])


def _raw_link(conn, parent: str, child: str, kind: str) -> None:
    """A link written as a row (the verb refuses cycles); the capture triggers record it like any other."""
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, ?)", (parent, child, kind))


def _sent_cards(fake) -> set:
    """The task ids of every issue record the fake holds (one per card ever sent)."""
    return {a["metadata"]["task_id"] for i in fake.issues.values() for a in i["attachments"].values()}


def _sent_links(fake) -> dict:
    """``{link key: payload}`` over every issue record the fake holds."""
    out: dict = {}
    for i in fake.issues.values():
        for a in i["attachments"].values():
            out.update(a["metadata"].get("links") or {})
    return out


def _named(fake, n: int, *ids: str) -> list:
    """The ids of ``ids`` that appear anywhere in the requests from ``n`` on (ids, text, link keys)."""
    text = json.dumps(fake.requests[n:])
    return [c for c in ids if c in text]


def _sync(*argv: str) -> dict:
    return cli("linear-sync", *argv)


# --- seeding and the required-parent walk ------------------------------------------------------------------------------

def test_a_closed_required_parent_is_included_and_its_link_is_sent(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    child = kb.create_task(conn, title="alpha card", body="")
    parent = kb.create_task(conn, title="bravo card", body="")
    kb.link_tasks(conn, parent, child)
    _done(conn, parent)
    conn.close()
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=2 excluded=0" in step["stdout"].splitlines(), step
    assert _sent_cards(fake) == {child, parent}
    assert set(_sent_links(fake)) == {f"{parent}>{child}"}
    assert _sent_links(fake)[f"{parent}>{child}"]["state"]["kind"] == "blocks"


def test_a_closed_descendant_is_not_admitted_and_its_link_is_withheld(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    parent = kb.create_task(conn, title="alpha card", body="")
    child = kb.create_task(conn, title="oscar record", body="")
    kb.link_tasks(conn, parent, child)
    _done(conn, child)
    conn.close()
    step = _sync()
    assert step["exit"] == 0, step
    lines = step["stdout"].splitlines()
    assert "cards: included=1 excluded=1 (done=1)" in lines, step
    assert "links: withheld=1 (blocks=1)" in lines, step
    assert _sent_cards(fake) == {parent} and _sent_links(fake) == {}
    assert _named(fake, 0, child) == [] and "oscar" not in fake.sent_text()
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, parent) == lo.CONFIRMED        # the withheld link does not hold the card pending
        assert lo.Gate(lo._Unavailable("offline")).claim_refusal(conn, parent) is None   # the gate: same policy
        # never acknowledged: it goes the moment both ends are in
        assert conn.execute("SELECT 1 FROM kanban_linear_out_confirmed WHERE kind = 'link'").fetchone() is None


def test_derived_from_alone_admits_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    child = kb.create_task(conn, title="alpha card", body="")
    origin = kb.create_task(conn, title="oscar record", body="")
    kb.link_tasks(conn, origin, child, kind="derived-from")
    _done(conn, origin)
    conn.close()
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=1 excluded=1 (done=1)" in step["stdout"].splitlines(), step
    assert "links: withheld=1 (derived-from=1)" in step["stdout"].splitlines(), step
    assert _sent_cards(fake) == {child} and _sent_links(fake) == {}
    assert _named(fake, 0, origin) == []                          # not even as a link key in the child's record


def test_a_multi_hop_chain_of_required_parents_is_followed(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    a = kb.create_task(conn, title="alpha card", body="")
    b, c, d = (kb.create_task(conn, title=f"{w} card", body="") for w in ("bravo", "charlie", "delta"))
    e = kb.create_task(conn, title="oscar record", body="")
    kb.link_tasks(conn, b, a)                                     # a <- b (blocks)
    kb.link_tasks(conn, c, b, kind="after-merge")                 # b <- c (after-merge)
    kb.link_tasks(conn, d, c)                                     # c <- d (blocks)
    kb.link_tasks(conn, e, d, kind="derived-from")                # d <- e (provenance only)
    _done(conn, b, c, d, e)
    conn.close()
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=4 excluded=1 (done=1)" in step["stdout"].splitlines(), step
    assert _sent_cards(fake) == {a, b, c, d}
    assert set(_sent_links(fake)) == {f"{b}>{a}", f"{c}>{b}", f"{d}>{c}"}
    assert _named(fake, 0, e) == []


def test_a_cycle_of_required_parents_terminates_and_an_unreached_cycle_stays_out(tmp_path, monkeypatch,
                                                                                 all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    a = kb.create_task(conn, title="alpha card", body="")
    x, y = (kb.create_task(conn, title=f"{w} card", body="") for w in ("bravo", "charlie"))
    p, q = (kb.create_task(conn, title=f"oscar record {w}", body="") for w in ("papa", "quebec"))
    kb.link_tasks(conn, x, a)
    _raw_link(conn, x, y, "blocks")
    _raw_link(conn, y, x, "blocks")                               # x <-> y
    _raw_link(conn, p, q, "blocks")
    _raw_link(conn, q, p, "after-merge")                          # p <-> q, joined to nothing active
    _done(conn, x, y, p, q)
    conn.close()
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=3 excluded=2 (done=2)" in step["stdout"].splitlines(), step
    assert _sent_cards(fake) == {a, x, y}
    assert set(_sent_links(fake)) == {f"{x}>{a}", f"{x}>{y}", f"{y}>{x}"}
    assert _named(fake, 0, p, q) == []


# --- growth after enrollment: monotonic, nothing already sent touched ---------------------------------------------------

def _rids(conn) -> dict:
    return {(k, key): rid for k, key, rid in conn.execute("SELECT kind, key, remote_id FROM kanban_linear_out_sent")}


def test_a_revised_prerequisite_admits_the_new_parent_and_leaves_sent_records_alone(tmp_path, monkeypatch,
                                                                                    all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    a = kb.create_task(conn, title="alpha card", body="")
    old = kb.create_task(conn, title="bravo card", body="")
    later = kb.create_task(conn, title="charlie card", body="")
    kb.link_tasks(conn, old, a)
    kb.link_tasks(conn, later, a, kind="derived-from")
    _done(conn, old, later)
    conn.close()
    assert _sync()["exit"] == 0
    assert _sent_cards(fake) == {a, old}
    with contextlib.closing(kb.connect()) as conn:
        before = _rids(conn)
        kb.unlink_tasks(conn, old, a)
        kb.link_tasks(conn, later, a, kind="after-merge")           # provenance becomes a required prerequisite
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=3 excluded=0" in step["stdout"].splitlines(), step
    creates = [v["input"]["title"] for op, v in fake.requests[n:] if op == "IssueCreate"]
    assert creates == ["charlie card"]                             # only the new parent; nothing re-created
    assert _sent_links(fake) == {
        f"{old}>{a}": {"kind": "link", "key": f"{old}>{a}", "deleted": True, "removed_kind": "blocks"},
        f"{later}>{a}": {"kind": "link", "key": f"{later}>{a}",
                        "state": {"parent_id": later, "child_id": a, "kind": "after-merge"}},
    }
    with contextlib.closing(kb.connect()) as conn:
        assert lo.included(conn, old)
        after = _rids(conn)
    assert {k: v for k, v in after.items() if k in before} == before   # the identity map is untouched


def test_a_reopened_descendant_is_admitted_and_its_withheld_link_goes(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    parent = kb.create_task(conn, title="alpha card", body="")
    child = kb.create_task(conn, title="bravo card", body="")
    kb.link_tasks(conn, parent, child)
    _done(conn, child)
    conn.close()
    assert _sync()["exit"] == 0
    assert _sent_cards(fake) == {parent} and _sent_links(fake) == {}
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (child,))
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=2 excluded=0" in step["stdout"].splitlines(), step
    assert "links: withheld" not in step["stdout"], step
    assert _sent_cards(fake) == {parent, child}
    assert set(_sent_links(fake)) == {f"{parent}>{child}"}         # no silent loss of the link withheld before
    with contextlib.closing(kb.connect()) as conn:
        _done(conn, child)                                         # closed again: it stays in (never trimmed)
    step = _sync()
    assert step["exit"] == 0 and "cards: included=2 excluded=0" in step["stdout"].splitlines(), step


def test_an_already_sent_endpoint_left_out_by_a_re_enrolment_is_never_named(tmp_path, monkeypatch,
                                                                            all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    old = kb.create_task(conn, title="bravo card", body="")
    conn.close()
    assert _sync()["exit"] == 0
    (iid,) = fake.issues
    with contextlib.closing(kb.connect()) as conn:
        _done(conn, old)
    assert _sync()["exit"] == 0
    assert cli("linear-unenrol")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        a = kb.create_task(conn, title="alpha card", body="")
        kb.link_tasks(conn, old, a, kind="derived-from")           # sent once, out now: provenance only
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 0, step
    assert "links: withheld=1 (derived-from=1)" in step["stdout"].splitlines(), step
    assert _named(fake, n, old) == [] and _sent_links(fake) == {}
    assert not [v for op, v in fake.requests[n:] if op in MUTATING and iid in json.dumps(v)]
    with contextlib.closing(kb.connect()) as conn:
        assert not lo.included(conn, old) and lo.card_state(conn, a) == lo.CONFIRMED


def test_an_enrolled_cohort_is_never_trimmed(tmp_path, monkeypatch, all_assignees_spawnable):
    """A board enrolled under the old all-edge closure holds a closed descendant as included (not in the excluded
    table). The new rule only ever removes rows from that table: the card and its link keep going."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    parent = kb.create_task(conn, title="alpha card", body="")
    child = kb.create_task(conn, title="bravo card", body="")
    kb.link_tasks(conn, parent, child)
    _done(conn, child)
    conn.close()
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # the old closure's disposition
        conn.execute("DELETE FROM kanban_linear_out_excluded WHERE card = ?", (child,))
    step = _sync()
    assert step["exit"] == 0, step
    assert "cards: included=2 excluded=0" in step["stdout"].splitlines(), step
    assert _sent_cards(fake) == {parent, child} and set(_sent_links(fake)) == {f"{parent}>{child}"}


# --- refusals and the one policy ----------------------------------------------------------------------------------------

def test_a_missing_required_parent_refuses_visibly_and_names_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    a = kb.create_task(conn, title="alpha card", body="")
    ghost = "t_0ddba11e"
    _raw_link(conn, ghost, a, "blocks")
    conn.close()
    step = _sync()
    assert step["exit"] == 3, step
    assert f"pending {a}: link {ghost}>{a}: {lo.LINK_PARENT_MISSING}" in step["stdout"].splitlines(), step
    assert _named(fake, 0, ghost) == [] and _sent_links(fake) == {}
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, a) == lo.PENDING
        assert lo.Gate(lo._Unavailable("offline")).claim_refusal(conn, a) == lo.REFUSE_PENDING   # the gate holds it


def test_removed_child_and_stale_parent_exclusion_are_reported(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_board(tmp_path, monkeypatch)) as conn:
        a = kb.create_task(conn, title="alpha card", body="")
        b = kb.create_task(conn, title="bravo card", body="")
        kb.link_tasks(conn, a, b, kind="derived-from")
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.unlink_tasks(conn, a, b)
        with kb.write_txn(conn):
            conn.execute("DELETE FROM tasks WHERE id = ?", (b,))
            conn.execute("INSERT INTO kanban_linear_out_excluded(card) VALUES (?)", (b,))
        _raw_link(conn, b, a, "blocks")
        for excluded in (None, {b}):
            assert lo.link_scope(conn, f"{b}>{a}", excluded=excluded) == lo.LINK_PARENT_MISSING
            assert lo.link_scope(conn, f"{a}>{b}", excluded=excluded, allow_removed=True) == lo.LINK_CHILD_MISSING
    before = _sent_links(fake)
    assert _sync()["exit"] == 3
    assert _sent_links(fake) == before


def test_the_transport_never_sends_a_link_with_an_excluded_parent(tmp_path, monkeypatch, all_assignees_spawnable):
    """A retry or any caller that reaches the transport directly: the link is refused before a request."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    child = kb.create_task(conn, title="alpha card", body="")
    origin = kb.create_task(conn, title="oscar record", body="")
    kb.link_tasks(conn, origin, child, kind="derived-from")
    _done(conn, origin)
    conn.close()
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        tr = lt.LinearTransport(conn, TEAM, NS, lambda: "token-synthetic", ORG, post=fake.post, sleep=lambda s: None)
        key = f"{origin}>{child}"
        rev = lo.Revision("link", key, 1, lo._remote_id(conn, lo.cap.enrollment(conn).enrollment_id, "link", key),
                          lo._payload("link", key, lo.cap._state(conn, "link", key)))
        n = len(fake.requests)
        with pytest.raises(lt.TransportRefused) as exc:
            tr.send(rev)
        assert exc.value.code == lo.LINK_WITHHELD
        assert fake.requests[n:] == []


def _history_board(tmp_path, monkeypatch):
    """1 active card and 113 closed ones joined to it every way that must NOT admit history: derived-from parents,
    closed descendants (blocks and after-merge) and their descendants, plus a closed cluster linked among itself."""
    conn = _board(tmp_path, monkeypatch, real_text=f'{{approved_ref: "{APPROVED}"}}')
    a = kb.create_task(conn, title="alpha card", body="")
    hist = [kb.create_task(conn, title="oscar record", body="incidental body") for _ in range(113)]
    kb.add_comment(conn, hist[0], "lane-a", "incidental comment")
    for h in hist[:30]:
        kb.link_tasks(conn, h, a, kind="derived-from")             # 30 provenance parents
    for h in hist[30:60]:
        kb.link_tasks(conn, a, h)                                  # 30 closed blocks children
    for h in hist[60:70]:
        kb.link_tasks(conn, a, h, kind="after-merge")              # 10 closed after-merge children
    for i, h in enumerate(hist[70:90]):
        kb.link_tasks(conn, hist[30 + i], h)                       # 20 grandchildren
    for i, h in enumerate(hist[90:113]):
        _raw_link(conn, hist[90 + (i + 1) % 23], h, "blocks")      # 23 closed cards in a ring
    _done(conn, *hist)
    conn.close()
    return a, hist


def test_one_active_card_and_113_incidental_history_cards_send_exactly_one_card(tmp_path, monkeypatch,
                                                                                all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    a, hist = _history_board(tmp_path, monkeypatch)
    dry = _sync("--dry-run")
    assert dry["exit"] == 0, dry
    assert _counts(dry["stdout"]) == {"cards": 1, "comments": 0, "links": 0}, dry
    assert not set(_ops(fake)) & set(MUTATING)
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 0, step
    lines = step["stdout"].splitlines()
    assert "cards: included=1 excluded=113 (done=113)" in lines, step
    assert "links: withheld=70 (after-merge=10, blocks=30, derived-from=30)" in lines, step
    assert "links: excluded-only=43 (blocks=43)" in lines, step
    with contextlib.closing(kb.connect()) as conn:
        rid = lt.linear_id(conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?",
                                        (a,)).fetchone()[0])
        state = kb.get_task(conn, a).status
    mutations = [(op, v) for op, v in fake.requests[n:] if op in MUTATING]
    assert mutations == [
        ("IssueCreate", {"input": {"id": rid, "teamId": TEAM, "title": "alpha card", "description": "",
                                   "priority": 0, "stateId": f"state-{state}"}}),
        ("AttachmentCreate", {"input": {"issueId": rid, "url": f"{lt.URL_ROOT}{NS}/{a}", "title": "kanban card",
                                        "metadata": {"schema": lt.SCHEMA, "task_id": a, "links": {}, "comments": {},
                                                     "card": {"id": a, "title": "alpha card", "src": "",
                                                              "status": state, "priority": 0}}}}),
    ], mutations
    assert _named(fake, 0, *hist, "oscar", "incidental body", "incidental comment") == []
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, a) == lo.CONFIRMED


def test_default_sized_disposition_uses_one_closure(tmp_path, monkeypatch):
    from hermes_cli import kanban_linear_rebuild as rebuild
    from hermes_cli import kanban_mirror_egress as eg

    monkeypatch.setattr(eg, "MAX_CARDS", 334)  # measure the graph, not the separate enrollment cap
    with contextlib.closing(_board(tmp_path, monkeypatch)) as conn, kb.write_txn(conn):
        conn.executemany("INSERT INTO tasks (id, title, status, created_at) VALUES (?, 'synthetic', ?, 0)",
                         ((f"t_{i:08x}", "ready" if i < 267 else "done") for i in range(41_263)))
        def card(i):
            return f"t_{i:08x}"

        conn.executemany("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, ?)", [
            *((card(i), card(0), "after-merge") for i in range(267, 334)),
            *((card(i), card(1), "derived-from") for i in range(334, 447)),
            (card(1), card(447), "blocks"),
            (card(334), card(335), "blocks"),
            (card(335), card(336), "derived-from"),
        ])
    with contextlib.closing(kb.connect()) as conn:
        lo.enroll(conn, NS)
        queries = []

        def trace(sql):
            if "WITH RECURSIVE" in sql.upper():
                queries.append(sql)
                if len(queries) > 1:
                    conn.interrupt()  # fail promptly on the old per-card traversal

        conn.set_trace_callback(trace)
        started = perf_counter()
        try:
            result = lo.disposition(conn)
        finally:
            conn.set_trace_callback(None)
        print(f"41,263-card disposition: {perf_counter() - started:.4f}s, {len(queries)} recursive query")
        assert len(queries) == 1
        assert result == (334, {"done": 40_929}, {"blocks": 1, "derived-from": 113},
                          {"blocks": 1, "derived-from": 1})

        queries.clear()
        conn.set_trace_callback(trace)
        started = perf_counter()
        try:
            pending = rebuild.unconfirmed(conn)
        finally:
            conn.set_trace_callback(None)
        print(f"41,263-card pending selection: {perf_counter() - started:.4f}s, {len(queries)} recursive query")
        assert len(queries) == 1
        assert set(pending) == ({f"card:{card(i)}" for i in range(334)}
                                | {f"link:{card(i)}>{card(0)}" for i in range(267, 334)})

        # Neither the aggregate nor point decisions may retain a snapshot across local edits or rollback.
        conn.execute("BEGIN")
        try:
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (card(334),))
            assert lo.included(conn, card(334)) and lo.sendable(conn, card(334))
            assert lo.disposition(conn)[0] == 335
        finally:
            conn.rollback()
        assert not lo.included(conn, card(334)) and not lo.sendable(conn, card(334))
        assert lo.disposition(conn) == result


def test_the_enrol_size_cap_counts_only_the_active_first_closure(tmp_path, monkeypatch, all_assignees_spawnable):
    _a, _hist = _history_board(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        from hermes_cli import kanban_mirror_egress as eg
        monkeypatch.setattr(eg, "MAX_CARDS", 1)
        assert lo._size_refusal(conn) is None                      # 1 card, not 114
        monkeypatch.setattr(eg, "MAX_CARDS", 0)
        assert "1 active card(s)" in lo._size_refusal(conn)


def test_unenrol_requires_acknowledgement_of_withheld_sent_removal(tmp_path, monkeypatch,
                                                                  all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_board(tmp_path, monkeypatch)) as conn:
        child = kb.create_task(conn, title="alpha card", body="")
        parent = kb.create_task(conn, title="bravo card", body="")
        kb.link_tasks(conn, parent, child, kind="derived-from")
    key = f"{parent}>{child}"
    assert _sync()["exit"] == 0 and key in _sent_links(fake)
    with contextlib.closing(kb.connect()) as conn:
        _done(conn, parent)
    assert _sync()["exit"] == 0
    assert cli("linear-unenrol")["exit"] == 0
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.unlink_tasks(conn, parent, child)
    n = len(fake.requests)
    assert _sync()["exit"] == 0 and not set(_ops(fake, n)) & set(MUTATING)
    step = cli("linear-unenrol")
    assert step["exit"] != 0 and f"link:{key}" in step["stderr"], step
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (parent,))
    assert _sync()["exit"] == 0 and _sent_links(fake)[key]["deleted"] is True
    assert cli("linear-unenrol")["exit"] == 0


@pytest.mark.parametrize("purged_while_enrolled", [False, True])
def test_purged_parent_live_link_is_retired_without_holding_survivor(tmp_path, monkeypatch,
                                                                    all_assignees_spawnable, purged_while_enrolled):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_board(tmp_path, monkeypatch)) as conn:
        child = kb.create_task(conn, title="alpha card", body="")
        parent = kb.create_task(conn, title="bravo card", body="")
        kb.link_tasks(conn, parent, child, kind="derived-from")
    key = f"{parent}>{child}"
    assert _sync()["exit"] == 0 and "state" in _sent_links(fake)[key]
    if purged_while_enrolled:
        # The public purge forbids hard deletion while enrolled; capture also covers direct SQLite writers.
        with contextlib.closing(kb.connect()) as conn:
            kb.unlink_tasks(conn, parent, child)
            with kb.write_txn(conn):
                conn.execute("DELETE FROM tasks WHERE id = ?", (parent,))
            assert ("link", key) in {(kind, k) for kind, k, _ in lo.unconfirmed(conn, child)}
    else:
        assert cli("archive", parent)["exit"] == 0
        assert _sync()["exit"] == 0
        assert cli("linear-unenrol")["exit"] == 0
        assert cli("archive", "--rm", parent)["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, child, title="charlie card")
    n = len(fake.requests)
    step = _sync()
    if purged_while_enrolled:
        # The direct delete of the card is still refused. Its separate link removal must reach the survivor.
        assert step["exit"] == 3 and "card_deleted" in step["stdout"], step
    else:
        assert step["exit"] == 0, step
    tombstone = {"kind": "link", "key": key, "deleted": True}
    if purged_while_enrolled:
        tombstone["removed_kind"] = "derived-from"
    assert _sent_links(fake)[key] == tombstone
    if purged_while_enrolled:
        # A retained orphan row is not a removed edge, even when the ID has a saved mapping.
        with contextlib.closing(kb.connect()) as conn:
            _raw_link(conn, parent, child, "derived-from")
            assert lo.link_scope(conn, key, allow_removed=True) == lo.LINK_WITHHELD
    assert any(v["input"].get("title") == "charlie card" for op, v in fake.requests[n:] if op == "IssueUpdate")
    for op, variables in fake.requests[n:]:
        if parent in json.dumps(variables):
            assert op == "AttachmentCreate"
            assert variables["input"]["metadata"]["links"] == {key: tombstone}
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, child) == lo.CONFIRMED


def test_purged_parent_tombstone_preserved_without_holding_survivor(tmp_path, monkeypatch,
                                                                 all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_board(tmp_path, monkeypatch)) as conn:
        child = kb.create_task(conn, title="alpha card", body="")
        parent = kb.create_task(conn, title="bravo card", body="")
        kb.link_tasks(conn, parent, child, kind="derived-from")
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.unlink_tasks(conn, parent, child)
    assert cli("archive", parent)["exit"] == 0
    assert _sync()["exit"] == 0
    before = _sent_links(fake)
    assert before[f"{parent}>{child}"]["deleted"] is True
    assert cli("linear-unenrol")["exit"] == 0
    assert cli("archive", "--rm", parent)["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, child, title="charlie card")
        kb.add_comment(conn, child, "lane-a", "charlie delta")
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 0, step
    assert _sent_links(fake) == before
    assert any(v["input"].get("title") == "charlie card" for op, v in fake.requests[n:] if op == "IssueUpdate")
    assert [c["body"] for c in fake.comments.values()] == ["charlie delta"]
    assert all(parent not in json.dumps(v) for op, v in fake.requests[n:] if op != "AttachmentCreate")


@pytest.mark.parametrize("removed, purge_excluded", [(False, False), (True, False), (False, True)])
def test_old_remote_link_to_excluded_parent_is_neither_echoed_nor_erased(tmp_path, monkeypatch,
                                                                         all_assignees_spawnable, removed, purge_excluded):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_board(tmp_path, monkeypatch)) as conn:
        child = kb.create_task(conn, title="alpha card", body="")
        parent = kb.create_task(conn, title="bravo card", body="")
        kb.link_tasks(conn, parent, child, kind="derived-from")
    assert _sync()["exit"] == 0
    key = f"{parent}>{child}"
    with contextlib.closing(kb.connect()) as conn:
        _done(conn, parent)
        if removed:
            kb.unlink_tasks(conn, parent, child)
    assert _sync()["exit"] == 0
    before = _sent_links(fake)
    assert before[key].get("deleted", False) is removed
    assert cli("linear-unenrol")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, child, title="charlie card")
        kb.add_comment(conn, child, "lane-a", "charlie delta")
    n = len(fake.requests)
    for _ in range(2):  # a metadata write would echo the link even when sending an unrelated card or comment edit
        step = _sync()
        assert step["exit"] == 3 and "attachment_has_out_of_scope_links" in step["stdout"], step
    assert not set(_ops(fake, n)) & set(MUTATING)
    assert _named(fake, n, parent) == [] and _sent_links(fake) == before
    if purge_excluded:
        with contextlib.closing(kb.connect()) as conn:
            kb.unlink_tasks(conn, parent, child)
            with kb.write_txn(conn):
                conn.execute("DELETE FROM tasks WHERE id = ?", (parent,))
            assert lo.link_scope(conn, key, allow_removed=True) == lo.LINK_WITHHELD
            kb.edit_task(conn, child, title="delta card")
        n = len(fake.requests)
        assert _sync()["exit"] == 3
        assert _sent_links(fake) == before and not _named(fake, n, parent)
        return
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (parent,))
    step = _sync()
    assert step["exit"] == 0, step
    assert _sent_links(fake) == before
    assert any(v["input"].get("title") == "charlie card" for op, v in fake.requests[n:] if op == "IssueUpdate")
    assert [c["body"] for c in fake.comments.values()] == ["charlie delta"]


_CARD = st.integers(0, 7)


@given(status=st.lists(st.sampled_from(["ready", "done"]), min_size=8, max_size=8), out=st.sets(_CARD),
       links=st.dictionaries(st.tuples(_CARD, _CARD), st.sampled_from([None, "blocks", "after-merge", "derived-from"])),
       flushed=st.lists(_CARD, min_size=1, max_size=3))
def test_a_claims_flush_takes_in_what_the_whole_refresh_would_of_its_cards(status, out, links, flushed):
    """t_a7f3c5ae: without reading the board. The other cards wait for linear-sync, and nothing more comes in."""
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT, kind TEXT)")
        conn.execute("CREATE TABLE kanban_linear_out_excluded (card TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO tasks VALUES (?, ?)", [(str(i), value) for i, value in enumerate(status)])
        conn.executemany("INSERT INTO task_links VALUES (?, ?, ?)", [(str(p), str(c), kind) for (p, c), kind in links.items()])
        conn.executemany("INSERT INTO kanban_linear_out_excluded VALUES (?)", [(str(i),) for i in out])
        whole = cap.linear_excluded_cards(conn)
        cap.refresh_linear_exclusions(conn, [str(i) for i in flushed])
        left = {card for card, in conn.execute("SELECT card FROM kanban_linear_out_excluded")}
    near = {str(i) for i in flushed} | {str(c) for (p, c) in links if p in flushed}
    parents = {(str(c), str(p)) for (p, c), kind in links.items() if kind != "derived-from"}
    while more := {p for c, p in parents if c in near - whole} - near:   # the required parents of what is in
        near |= more
    assert whole <= left and left & near == whole & near
