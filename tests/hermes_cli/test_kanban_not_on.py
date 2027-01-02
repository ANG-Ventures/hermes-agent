"""``not-on: <host>`` in a card's body keeps the card off that host on every start and retry (t_669cf653)."""

from __future__ import annotations

import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_not_on as kno
from hermes_cli import kanban_placement_reasons as pr
from hermes_cli import kanban_placement_starvation as starvation
from hermes_cli import kanban_placement_view as view
from tests.hermes_cli.test_kanban_capability_block_excludes_host import _blocked_on, _dispatch
from tests.hermes_cli import test_kanban_headroom_placement as rig
from tests.hermes_cli import test_kanban_pause_hold as review_rig

HOSTS, home = rig.HOSTS, rig.home  # its fixture


def _card(conn, body, **kw):
    return kb.create_task(conn, title="c", assignee="alpha", body=body, **kw)


@pytest.mark.parametrize("left", HOSTS)
def test_a_first_start_goes_only_to_the_host_the_line_leaves(home, left):
    with kb.connect_closing() as conn:
        tid = _card(conn, f"private work\nnot-on: {', '.join(h for h in HOSTS if h != left)}\n")
        spawned, _res = _dispatch(home, conn)
    assert spawned == [(tid, left)]


def test_a_retry_does_not_go_back_to_a_host_the_line_names(home):
    """Without the line this retry goes back to ace-media, where the last run was (continuity)."""
    with kb.connect_closing() as conn:
        plain = _blocked_on(conn, "ace-media", kind="needs_input")
        held = _blocked_on(conn, "ace-media", kind="needs_input", body="do the thing\nnot-on: ace-media")
        spawned, _res = _dispatch(home, conn)
    assert dict(spawned)[plain] == "ace-media"
    assert dict(spawned)[held] in ("ci-box", "ace-ai")


@pytest.mark.parametrize("body, code", [
    (f"not-on: {', '.join(HOSTS)}", kno.LEFT_OUT),
    ("host: ace-media\nnot-on: ace-media", kno.REFUSED),
    ("not-on: mbp-typo", kno.REFUSED),
    ("not-on:", kno.REFUSED),
], ids=["every host", "its own pin", "unknown word", "no word"])
def test_a_card_no_host_may_take_waits_with_a_named_reason(home, body, code):
    with kb.connect_closing() as conn:
        tid = _card(conn, body)
        spawned, res = _dispatch(home, conn)
    assert spawned == []
    assert pr.split_reason(res.placement_waits[tid])[0] == code, res.placement_waits


def test_the_last_resort_start_on_the_studio_is_refused_too(home):
    with kb.connect_closing() as conn:
        tid = _card(conn, "host: studio\nrequires: studio-state\nnot-on: studio")
        spawned, res = _dispatch(home, conn)
    assert spawned == [] and res.placement_waits[tid].startswith(kno.REFUSED), res.placement_waits


@pytest.mark.parametrize("resumed, line, goes_to", [
    (False, "", "studio"), (False, "not-on: studio", None), (True, "", "ci-box"), (True, "not-on: ci-box", None)])
def test_a_review_run_keeps_off_the_host_too(home, monkeypatch, resumed, line, goes_to):
    """A review runs on the Studio, or, after a pause, on the host that holds the card's files."""
    monkeypatch.setattr(kb._kwh, "prepare_remote_workspace", lambda host, ws, **k: None)
    with kb.connect_closing() as conn:
        tid = _card(conn, f"x\n{line}")
        review_rig._set(conn, tid, status="review", origin_host="ci-box")
        if resumed:
            review_rig._manifest(home, "resumed", [{"lane": "kanban", "id": tid, "resume": {"new_run_id": None}}])
        res, spawned = review_rig._tick(conn, review_rig._plan())
    assert spawned == ([(tid, goes_to)] if goes_to else []), res.placement_waits
    assert goes_to or res.placement_waits[tid].startswith(kno.REFUSED), res.placement_waits


def test_admit_does_not_start_the_card_on_a_host_the_line_names(home):
    with kb.connect_closing() as conn:
        tid = _card(conn, "not-on: ace-media")
        started = []
        res = kbd.admit_once(conn, tid, "ace-media", spillover=rig._plan(home, rig.Fleet(), now=time.time()),
                             spawn_fn=lambda *a, **k: started.append(a) or 1)
    assert started == [] and tid in res.placement_waits, res.placement_waits


def test_allocation_shows_the_line(home):
    with kb.connect_closing() as conn:
        tid, plain = _card(conn, "x\nnot-on: ace-media, studio"), _card(conn, "x")
        assert "  not-on: ace-media, studio" in view.format_task(view.task_block(conn, tid))
        assert "not-on" not in "\n".join(view.format_task(view.task_block(conn, plain)))


def test_a_wait_only_the_author_can_end_is_reported_with_its_fix():
    assert "not-on:" in starvation.fix_for(kno.REFUSED)
    assert starvation.fix_for(kno.LEFT_OUT) is None, "another host may get room"
