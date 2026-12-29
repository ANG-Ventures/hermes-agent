"""Placement readers outside the main ready-route loop, on a scratch board."""
from types import SimpleNamespace

import pytest

from gateway import kanban_gate_tick as gate
from hermes_cli import kanban_continuation as cont, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_host_affinity as affinity, kanban_host_capabilities as hc
from hermes_cli import kanban_pause_hold as pause, kanban_studio_allowlist as allow
from hermes_cli import kanban_studio_browser_pin as browser, kanban_studio_capability as studio
from hermes_cli import kanban_studio_gap as gap, kanban_worker_pool as pool, kanban_worktree_port as port
from tests.hermes_cli.test_dispatch_from_rows import board, card, home


@pytest.fixture
def subject(board, monkeypatch):
    conn, modes = board
    tid = card(conn, "")
    attrs.set_attr(conn, tid, "host", "ci-a", source="operator")
    attrs.set_attr(conn, tid, "requires", "studio-host", source="operator")
    conn.execute("UPDATE tasks SET body='' WHERE id=?", (tid,))
    row = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
    assert not row["body"]
    cmap = hc.CapabilityMap(capabilities=("studio-host",), hosts={"studio": {"studio-host"}})
    caps = hc.CapabilityTick(cmap, hc.ENFORCE, cmap.capabilities, ("ci-a",))
    monkeypatch.setattr(pause, "_pin_words", lambda cache: (("ci-a",), {}))
    monkeypatch.setattr(allow, "config", lambda cfg: (True, ("fallback",)))
    return conn, row, caps


def test_pause(subject, board):
    conn, row, _ = subject
    cache, sql = {}, []
    conn.set_trace_callback(sql.append)
    for _ in range(2):
        assert pause.hard_need("", "ci-a", cache, conn, row["id"]) == "the host: pin ci-a"
    assert len([q for q in sql if "FROM task_attrs" in q]) == 1
    for mode in ("off", "shadow"):
        board[1]["placement"] = mode
        assert pause.hard_need("", "ci-a", {}, conn, row["id"]) is None


def test_remote_pin(subject):
    conn, row, _ = subject
    def remote():
        return gate.any_remote_pin([{}], kb.connect, ("ci-a",))
    assert remote()
    attrs.set_attr(conn, row["id"], "host", "studio", source="reroute")
    assert not remote()
    assert pause._pin_conflict(row, None, "ci-a", conn) == "host_studio"


def test_affinity(subject, monkeypatch):
    conn, row, _ = subject
    row["skills"] = '["desktop"]'
    monkeypatch.setattr(pool, "read_pool", lambda *_: SimpleNamespace(
        hosts=("ci-a",), pin_aliases={}, studio_bound_skills=("desktop",)))
    result = SimpleNamespace(placement_affinity={})
    affinity.studio_affinity_unplanned([row], None, result, conn=conn)
    assert not result.placement_affinity
    attrs.remove_attr(conn, row["id"], "host")
    affinity.studio_affinity_unplanned([row], None, result, conn=conn)
    assert result.placement_affinity[row["id"]]["rule"] == "studio_bound_skill"


def origin(conn, row, caps):
    cfg = SimpleNamespace(pool_hosts=[SimpleNamespace(name="ci-a", profiles=("alpha",))])
    return cont.origin_hard_refusal(conn, row, cfg, "ci-a", caps)


def test_origin(subject):
    conn, row, caps = subject
    assert origin(*subject) == "needs studio-host; state is on ci-a"
    assert "cannot verify" in origin(conn, row, None)


def test_port(subject):
    conn, row, caps = subject
    assert port.hard_missing(row, caps, "ci-a", conn=conn) == ["studio-host"]


def hold(conn, row, caps):
    return allow.unrouted_hold(conn, row, caps, studio_on=True, kcfg={}, stand_in="fallback")


def test_allowlist(subject):
    assert "studio-host" in hold(*subject)


def test_justification(subject):
    conn, row, caps = subject
    assert studio.justify(rule="host_studio", affinity=None, body="", skills=(), assignee="alpha",
                          cmap=caps.cmap, conn=conn, task_id=row["id"])["capability"] == "studio-host"


def test_browser(subject):
    conn, row, _ = subject
    event = browser.record_override(conn, row["id"], "", "needs local tools")
    assert event["rule"] == "studio-host"
    assert event["pins"] == ["requires: studio-host"]


def test_browser_keeps_prose_evidence_and_step(subject):
    conn, row, _ = subject
    tid = row["id"]
    attrs.remove_attr(conn, tid, "requires")
    attrs.set_attr(conn, tid, "requires", "browser-session", source="operator")
    body = "Must run on the Studio"
    event = browser.record_override(conn, tid, body, "local tools")
    assert event["pins"] == ['"must run on the Studio"']
    assert event["rule"] == "browser"
    assert browser.record_override(conn, tid, body + ": first sign-in", "local tools") is None


def test_gap(subject):
    conn, row, _ = subject
    assert gap._body_needs(conn, row["id"]) == "requires: studio-host"


def test_unreadable(subject):
    conn, row, caps = subject
    tid = row["id"]
    conn.execute("DROP TABLE task_attrs")
    assert "unreadable" in pause.hard_need("", "ci-a", {}, conn, tid)
    assert pause._pin_conflict(row, None, "ci-a", conn) == "attrs_unreadable"
    assert origin(*subject) == hold(*subject) == "attrs_unreadable"
    row["origin_host"] = "ci-a"
    assert cont.origin_route(conn, row, SimpleNamespace(pool_hosts=()),
                             config={"placement": {"continuation": "enforce"}},
                             states={}, caps=caps, dry_run=True) == ("wait", "attrs_unreadable")
    result = SimpleNamespace(placement_affinity={})
    affinity.studio_affinity_unplanned([row], None, result, conn=conn)
    assert not result.placement_affinity
    assert port.hard_missing(row, caps, "ci-a", conn=conn) == []
    # A regular kb.connect would repair the dropped table on opening the board.
    import sqlite3
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    assert not gate.any_remote_pin([{}], lambda **kw: sqlite3.connect(path), ("ci-a",))
    assert gap._body_needs(conn, tid) == "attrs_unreadable"
    assert browser.record_override(conn, tid, "requires: studio-host", "no fallback") is None
    assert studio.justify(rule="host_studio", affinity=None, body="requires: studio-host", skills=(),
                          assignee="alpha", cmap=caps.cmap, conn=conn, task_id=tid) is None
