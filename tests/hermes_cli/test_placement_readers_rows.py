"""Placement readers outside the main ready-route loop, on a scratch board."""
from types import SimpleNamespace

import pytest

from gateway import kanban_gate_tick as gate
from hermes_cli import kanban_continuation as cont, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_host_affinity as affinity, kanban_host_capabilities as hc
from hermes_cli import kanban_pause_hold as pause, kanban_studio_allowlist as allow
from hermes_cli import kanban_studio_browser_pin as browser, kanban_studio_capability as studio
from hermes_cli.kanban_records import RecordsUnreadable
from hermes_cli import kanban_studio_gap as gap, kanban_worker_pool as pool, kanban_worktree_port as port
from tests.hermes_cli import test_dispatch_from_rows as dispatch_rows

board = dispatch_rows.board
home = dispatch_rows.home


@pytest.fixture
def subject(board, monkeypatch):
    conn, modes = board
    tid = dispatch_rows.card(conn, "")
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


def test_remote_pin_loads_no_card(subject):
    """It runs on every gate tick: a claimed card is not asked for, and no card's text is read."""
    conn, row, _ = subject
    sql = []

    def opened(**kw):
        other = kb.connect(**kw)
        other.set_trace_callback(sql.append)
        return other
    assert gate.any_remote_pin([{}], opened, ("ci-a",))
    cards, = [q for q in sql if "FROM tasks" in q]
    assert cards.startswith("SELECT id FROM tasks")
    conn.execute("UPDATE tasks SET claim_lock='x' WHERE id=?", (row["id"],))
    conn.commit()
    assert not gate.any_remote_pin([{}], kb.connect, ("ci-a",))


def test_resume_rejects_registry_studio_alias(subject, monkeypatch):
    conn, row, _ = subject
    monkeypatch.setattr(pause, "_pin_words", lambda cache: (("ci-a",), {"desk-alias": pool.PIN_STUDIO}))
    attrs.set_attr(conn, row["id"], "host", "desk-alias", source="operator")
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


@pytest.mark.parametrize("mapped", [False, True])
def test_continued_review_preserves_ssh_access_check(subject, mapped):
    from dataclasses import replace
    from hermes_cli import kanban_db_dispatch as dispatch
    conn, row, caps = subject
    attrs.remove_attr(conn, row["id"], "requires")
    row.update(origin_host="ci-a", body="requires: control-plane-read\nssh ci-b sudo status")
    cfg = SimpleNamespace(pool_hosts=[SimpleNamespace(name="ci-a", profiles=("alpha",))],
                          hosts=("ci-a", "ci-b"))
    if mapped:
        caps = replace(caps, cmap=replace(caps.cmap, ssh_root={"ci-b": "studio-host"}))
    for candidate in (row, dispatch._PlacementRow(row, attrs.requirements(conn, row["id"]))):
        route, why = cont.origin_route(conn, candidate, cfg, config={"placement": {"continuation": "enforce"}},
                                       states={("ci-a", row["workspace_path"]): "nonempty"}, caps=caps, dry_run=True)
        assert route == "wait"
        assert ("needs studio-host" if mapped else "access ssh-root:ci-b") in why
    row["body"] = "requires: control-plane-read"
    assert cont.origin_hard_refusal(conn, row, cfg, "ci-a", caps) is None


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
    event = browser.record_override(conn, tid, "requires: studio-host", "no fallback")
    assert event["rule"] == "attrs_unreadable" and event["pins"] == ["requires: studio-host"]
    assert conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind=?", (tid, browser.OVERRIDE_EVENT)).fetchone()
    with pytest.raises(RecordsUnreadable):   # the dispatcher waits attrs_unreadable, never "nothing justified it"
        studio.justify(rule="host_studio", affinity=None, body="requires: studio-host", skills=(),
                       assignee="alpha", cmap=caps.cmap, conn=conn, task_id=tid)


def test_review_replay_without_connection_never_guesses(subject):
    from hermes_cli import kanban_db_dispatch as dispatch
    conn, row, caps = subject
    row["body"] = "requires: studio-host"
    attrs.remove_attr(conn, row["id"], "requires")
    why = allow.review_capability(None, row, caps)
    assert why == {"capability": None, "source": "dispatch", "evidence": "attrs_unreadable"}
    view = dispatch._PlacementRow(row, attrs.requirements(conn, row["id"]))
    assert allow.review_capability(None, view, caps)["capability"] == allow.REVIEW_CAP


def test_placement_board_access():
    import json
    from scripts import check_kanban_board_access as lint

    _, core, sites = lint.load_exceptions(json.loads((lint.ROOT / lint.EXCEPTIONS_REL).read_text()))
    paths = ["hermes_cli/kanban.py", "hermes_cli/kanban_studio_browser_pin.py", "gateway/kanban_gate_tick.py"]
    findings = lint.Scanner(lint.ROOT, paths, core).scan()
    assert not lint.grade(findings, sites)


def test_edit_rows_keep_source(subject):
    from hermes_cli.kanban_records import placement_attrs_for_edit

    conn, row, _ = subject
    tid = row["id"]
    attrs.remove_attr(conn, tid, "requires")
    attrs.set_attr(conn, tid, "requires", "browser-session", source="body")
    before = conn.total_changes
    rows = placement_attrs_for_edit(conn, tid)
    assert conn.total_changes == before
    assert {(r.name, r.value, r.source) for r in rows} == {
        ("host", "ci-a", "operator"), ("requires", "browser-session", "body")}


def test_edit_checks_operator_pin_before_body_write(subject, monkeypatch, capsys):
    from hermes_cli import kanban as cli
    from tests.hermes_cli.test_kanban_studio_browser_pin import _parse
    conn, row, _ = subject
    tid = row["id"]
    monkeypatch.setattr(browser, "enabled", lambda: True)
    attrs.remove_attr(conn, tid, "requires")
    attrs.set_attr(conn, tid, "host", "studio", source="operator")
    body = "requires: browser-session"
    assert cli._cmd_edit(_parse("edit", tid, "--body", body)) == 2
    assert "studio-pin:" in capsys.readouterr().err
    assert not kb.get_task(conn, tid).body
    assert cli._cmd_edit(_parse("edit", tid, "--body", body, "--studio-pin-ok", "ssh cannot: local tools only")) == 0
    assert conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind=?",
                        (tid, browser.OVERRIDE_EVENT)).fetchone()


def test_off_uses_body_in_all_readers(subject, board, monkeypatch):
    conn, row, caps = subject
    board[1].update(attrs="off", placement="off")
    tid = row["id"]
    conn.execute("DROP TABLE task_attrs")
    row["skills"] = '["desktop"]'
    monkeypatch.setattr(pool, "read_pool", lambda *_: SimpleNamespace(
        hosts=("ci-a",), pin_aliases={}, studio_bound_skills=("desktop",)))
    for body in ("", "host: ci-a\nrequires: studio-host"):
        row["body"] = body
        conn.execute("UPDATE tasks SET body=? WHERE id=?", (body, tid))
        assert bool(pause.hard_need(body, "ci-a", {}, conn, tid)) == bool(body)
        assert gate.any_remote_pin([{}], kb.connect, ("ci-a",)) == bool(body)
        result = SimpleNamespace(placement_affinity={})
        affinity.studio_affinity_unplanned([row], None, result)
        assert bool(result.placement_affinity) != bool(body)
        assert bool(origin(*subject)) == bool(body)
        assert bool(port.hard_missing(row, caps, "ci-a")) == bool(body)
        assert bool(hold(*subject)) == bool(body)
        assert bool(studio.justify(rule="host_studio", affinity=None, body=body, skills=(),
                                   assignee="alpha", cmap=caps.cmap)) == bool(body)
        assert bool(browser.record_override(conn, tid, body, "local tools")) == bool(body)
        assert gap._body_needs(conn, tid) == ("requires: studio-host" if body else "no requires: line")
