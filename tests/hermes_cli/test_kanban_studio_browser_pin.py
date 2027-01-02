"""``kanban create`` refuses a Studio pin a pool host would serve (t_542759ce).

t_8026c5c6 measured it: 5 of 5 browser cards created after 2026-11-20 carried ``host: studio`` and 4 were
read leases a pool host serves; two cards in 14 days really needed the Studio (a sign back in, a keychain
re-login).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_host_capabilities as khc
from hermes_cli import kanban_studio_browser_pin as ksbp

MAP = {
    "schema": 1,
    "capabilities": {"browser-identity": {}, "browser-session": {}, "studio-host": {}, "lan-reach": {}},
    "hosts": {"studio": {"capabilities": ["browser-identity", "browser-session", "studio-host", "lan-reach"]},
              "ace-ai": {"capabilities": ["lan-reach"]}},
}
READ_LEASE = "Read the last 3 Amazon orders.\nrequires: browser-session (amazon container)\nhost: studio\n"
WHY = "ssh cannot: the health data stays on the Studio"
SIGN_BACK_IN = "AliExpress logged us out; sign back in.\nrequires: browser-session\nhost: studio\n"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "fleet").mkdir(parents=True)
    (home / "fleet" / khc.MAP_FILE).write_text(json.dumps(MAP), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _parse(*argv):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    return root.parse_args(["kanban", *argv])


def _ids():
    with kbc.connect_closing() as conn:
        return [t.id for t in kb.list_tasks(conn)]


def _events(tid, kind):
    with kbc.connect_closing() as conn:
        return [e.payload for e in kb.list_events(conn, tid) if e.kind == kind]


@pytest.mark.parametrize("body", [
    READ_LEASE,
    "x\nrequires: browser-identity\nhost: mac-studio\n",
    "x\nrequires: browser-identity, studio-host\n",
    "x\nrequires: browser-session\nThis must run on the Studio: the containers live there.\n",
    # t_491df799: a read lease that stops "at the first sign-in or verification page" names no step.
    "x\nrequires: browser-session\nhost: studio\nAt most one page per 10 s, stop at the first sign-in or "
    "verification page.\n",
    # The same stop condition wrapped across a line still names a page, not the step.
    "x\nrequires: browser-session\nhost: studio\nstop at the first sign-in\npage.\n",
    # Prism e925c3f87d15: bold markup does not turn the stop condition into the step.
    "Read orders. Stop at the **first sign-in** or verification page.\nrequires: browser-session\nhost: studio\n",
    # A negated step is a stop condition, not the step.
    "Read orders. Do not sign back in; stop and report.\nrequires: browser-session\nhost: studio\n",
    "Read orders. Never touch the keychain.\nrequires: browser-session\nhost: studio\n",
])
def test_studio_pin_beside_a_browser_need_is_refused(board, body):
    why = ksbp.refusal(body)
    assert why and why.startswith("studio-pin:") and "browser need" in why
    assert "drop the pin" in why and "--studio-pin-ok" in why
    for step in ("first sign-in", "sign back in", "identity create", "keychain"):
        assert step in why


@pytest.mark.parametrize("body", [
    SIGN_BACK_IN,
    # t_6256b8f5's own wording.
    "x\nhost:studio\nrequires: browser-session\n1. Sign id-aliexpress-kyzcreig back in yourself.\n",
    "x\nhost:studio\nrequires: browser-session\nAliExpress purchase leg: sign the identity back in now.\n",
    "x\nrequires: browser-identity\nhost: studio\nFirst sign-in to the new Etsy container.\n",
    "x\nrequires: browser-identity\nhost: studio\nIdentity create for the new sub.\n",
    "x\nrequires: browser-session, studio-state\nhost: studio\nagy re-login needs the keychain.\n",
])
def test_a_named_studio_only_step_keeps_the_pin(board, body):
    assert ksbp.refusal(body) is None


def test_bare_studio_host_is_refused_with_the_ssh_route(board):
    why = ksbp.refusal("Reload Caddy.\nrequires: studio-host\n")
    assert why and "requires: studio-host" in why and "ssh -n studio" in why and "--studio-pin-ok" in why


@pytest.mark.parametrize("body", [
    "x\nrequires: browser-session\n",              # places correctly: never refused
    "x\nrequires: browser-identity\n",
    "x\nrequires: lan-reach\nhost: studio\n",        # a Studio pin with no browser need is not this rule
    "plain work, no capability line; host: studio mid-sentence and requires: studio-host mid-sentence",
])
def test_not_refused(board, body):
    assert ksbp.refusal(body) is None


def test_cli_create_refuses_and_writes_nothing(board, capsys):
    args = _parse("create", "orders", "--body", READ_LEASE, "--unhomed", "--assignee", "peer")
    assert kc._cmd_create(args) == 2
    assert "studio-pin:" in capsys.readouterr().err
    assert _ids() == []


def test_operator_create_is_refused_too(board, monkeypatch, capsys):
    """Who creates never implies the override: an operator profile is refused the same way."""
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    args = _parse("create", "orders", "--body", READ_LEASE, "--unhomed", "--assignee", "apollo")
    assert kc._cmd_create(args) == 2
    assert "studio-pin:" in capsys.readouterr().err
    assert _ids() == []


def test_cli_override_stores_and_records_event(board):
    args = _parse("create", "caddy", "--body", "Reload Caddy.\nrequires: studio-host\n", "--unhomed",
                  "--assignee", "peer", "--studio-pin-ok", WHY)
    assert kc._cmd_create(args) == 0
    [tid] = _ids()
    [ev] = _events(tid, ksbp.OVERRIDE_EVENT)
    assert ev["rule"] == "studio-host" and ev["reason"] == WHY


def test_override_on_an_allowed_body_records_nothing(board):
    args = _parse("create", "orders", "--body", "x\nrequires: browser-session\n", "--unhomed",
                  "--assignee", "peer", "--studio-pin-ok", "not needed")
    assert kc._cmd_create(args) == 0
    [tid] = _ids()
    assert _events(tid, ksbp.OVERRIDE_EVENT) == []


def test_tool_create_refuses(board):
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_create({"board": "default", "title": "t", "assignee": "peer",
                                        "body": READ_LEASE, "unhomed": True}))
    assert out.get("ok") is not True and "studio-pin:" in json.dumps(out), out
    assert _ids() == []
    ok = json.loads(kt._handle_create({"board": "default", "title": "t", "assignee": "peer",
                                       "body": SIGN_BACK_IN, "unhomed": True}))
    assert ok.get("ok") is True, ok


def test_switch_off_allows(board):
    (board / "config.yaml").write_text(json.dumps({"kanban": {ksbp.SWITCH: False}}), encoding="utf-8")
    assert ksbp.enabled() is False and ksbp.refusal(READ_LEASE) is None
    assert kc._cmd_create(_parse("create", "orders", "--body", READ_LEASE, "--unhomed", "--assignee", "peer")) == 0
    (board / "config.yaml").write_text(json.dumps({"kanban": {ksbp.SWITCH: "nope"}}), encoding="utf-8")
    assert ksbp.enabled() is True                       # non-bool -> default ON


def test_a_registry_alias_of_the_studio_is_a_studio_pin(board, monkeypatch):
    """The guard reads the pin with the dispatcher's registry: `host: mac-studio-m3u` is the Studio."""
    from hermes_cli import kanban_worker_pool as kwp
    monkeypatch.setattr(kwp, "known_host_ids", lambda fleet, **kw: ("ace-ai",))
    monkeypatch.setattr(kwp, "pin_aliases", lambda fleet, **kw: {"mac-studio-m3u": "studio", "studio": "studio"})
    body = "Read orders.\nrequires: browser-session\nhost: mac-studio-m3u\n"
    assert ksbp.studio_pins(body) == ["host: studio"]
    assert ksbp.verdict(body) == "browser"


def test_browser_refusal_does_not_rewrite_the_requires_line(board):
    why = ksbp.refusal(READ_LEASE)
    assert "keep `requires: browser-identity`" not in why and "keep the `requires:` browser line" in why


# t_5ef4be2f: `kanban edit --body` runs the same check, only on an edit that ADDS the pin.
def _create(body, *extra):
    assert kc._cmd_create(_parse("create", "orders", "--body", body, "--unhomed", "--assignee", "peer", *extra)) == 0
    return _ids()[-1]


def _body(tid):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, tid).body


def test_cli_edit_that_adds_the_pin_is_refused_and_writes_nothing(board, capsys):
    tid = _create("x\nrequires: browser-session\n")
    before = _body(tid)
    assert kc._cmd_edit(_parse("edit", tid, "--body", READ_LEASE)) == 2
    assert "kanban edit: studio-pin:" in capsys.readouterr().err
    assert _body(tid) == before


def test_cli_edit_of_an_already_pinned_card_still_works(board):
    tid = _create("Reload Caddy.\nrequires: studio-host\n", "--studio-pin-ok", WHY)
    assert kc._cmd_edit(_parse("edit", tid, "--body", "Reload Caddy now.\nrequires: studio-host\n")) == 0
    assert "Reload Caddy now." in _body(tid)
    assert len(_events(tid, ksbp.OVERRIDE_EVENT)) == 1          # the create's event only


def test_cli_edit_override_stores_and_records_event(board):
    tid = _create("x\nrequires: browser-session\n")
    assert kc._cmd_edit(_parse("edit", tid, "--body", READ_LEASE, "--studio-pin-ok", WHY)) == 0
    assert "host: studio" in _body(tid)
    [ev] = _events(tid, ksbp.OVERRIDE_EVENT)
    assert ev["rule"] == "browser" and ev["reason"] == WHY


def test_cli_edit_to_an_allowed_body_is_not_refused(board):
    tid = _create("x\nrequires: browser-session\n")
    assert kc._cmd_edit(_parse("edit", tid, "--body", SIGN_BACK_IN)) == 0
    assert _events(tid, ksbp.OVERRIDE_EVENT) == []


# t_e448fb9e: eleven worker cards of 2027-01-01 passed this refusal with --studio-pin-ok and waited out the start line.
PINNED = "Fix the tablet page.\nrequires: studio-host\n"
POOL = "Fix the tablet page.\nrequires: none\nreach: studio\n"


@pytest.mark.parametrize("reason", [
    "the wall-tablet builder exists only on the Studio",        # t_22ab895d
    "the PG&E browser identity lives on the Studio",            # t_8eb063ed
    "ssh cannot:", "ssh cannot: why",
])
@pytest.mark.parametrize("lane", [("--assignee", "peer"), ()])      # nine of the eleven got their lane after the create
@pytest.mark.parametrize("from_file", [False, True])
def test_a_worker_card_is_not_pinned_for_what_ssh_serves(board, capsys, tmp_path, reason, lane, from_file):
    path = tmp_path / "body.md"
    path.write_text(PINNED, encoding="utf-8")
    body = ("--body-file", str(path)) if from_file else ("--body", PINNED)
    assert kc._cmd_create(_parse("create", "tablet", *body, "--unhomed", *lane, "--studio-pin-ok", reason)) == 2
    assert _ids() == []
    assert kc._cmd_create(_parse("create", "tablet", "--body", POOL, "--unhomed", *lane)) == 0
    [tid] = _ids()
    before = _body(tid)
    capsys.readouterr()
    assert kc._cmd_edit(_parse("edit", tid, *body, "--studio-pin-ok", reason)) == 2
    err = capsys.readouterr().err
    assert "`requires: none`" in err and "`reach: studio`" in err and "ssh -n studio" in err and "ssh cannot:" in err
    assert _body(tid) == before and _events(tid, ksbp.OVERRIDE_EVENT) == []


def test_only_a_card_no_worker_runs_takes_a_plain_override(board):
    flags = ("--body", PINNED, "--unhomed", "--studio-pin-ok", "the board is on the Studio's USB port")
    assert kc._cmd_create(_parse("create", "flash", *flags, "--assignee", "peer")) == 2
    assert kc._cmd_create(_parse("create", "flash", *flags, "--assignee", "human:apollo")) == 0
    [tid] = _ids()
    assert len(_events(tid, ksbp.OVERRIDE_EVENT)) == 1


# t_f450885e: the reason that was enough for a human's card does not follow it to a worker.
def _assignee(tid):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, tid).assignee


def _human_card(reason="the board is on the Studio's USB port"):
    assert kc._cmd_create(_parse("create", "flash", "--body", PINNED, "--unhomed", "--assignee", "human:apollo",
                                 "--studio-pin-ok", reason)) == 0
    return _ids()[-1]


@pytest.mark.parametrize("verb", ["assign", "reassign"])
@pytest.mark.parametrize("unassign_first", [False, True])
def test_a_human_card_given_to_a_worker_is_checked_again(board, capsys, verb, unassign_first):
    tid = _human_card()
    run = {"assign": kc._cmd_assign, "reassign": kc._cmd_reassign}[verb]
    assert run(_parse(verb, tid, "human:ace")) == 0
    if unassign_first:
        assert run(_parse(verb, tid, "none")) == 0
    held_by = _assignee(tid)
    capsys.readouterr()
    assert run(_parse(verb, tid, "peer")) == 1
    err = capsys.readouterr().err
    assert "`reach: studio`" in err and "ssh cannot:" in err and f"kanban edit {tid}" in err
    assert _assignee(tid) == held_by


@pytest.mark.parametrize("edit", [(POOL,), (PINNED, "--studio-pin-ok", WHY)])
def test_either_edit_the_refusal_names_lets_the_worker_have_it(board, edit):
    tid = _human_card()
    assert kc._cmd_edit(_parse("edit", tid, "--body", *edit)) == 0
    assert kc._cmd_assign(_parse("assign", tid, "peer")) == 0
    assert _assignee(tid) == "peer"


def test_a_reason_that_counts_for_a_worker_follows_the_card(board):
    tid = _human_card(WHY)
    assert kc._cmd_assign(_parse("assign", tid, "peer")) == 0
    assert kc._cmd_assign(_parse("assign", tid, "other")) == 0


def test_a_pinned_card_moves_between_workers(board):
    with kbc.connect_closing() as conn:      # admitted before the rule: no override on record
        tid = kb.create_task(conn, title="t", body=PINNED, assignee="peer")
        assert kb.assign_task(conn, tid, "other")


# t_ccac4ce6: the ways round that check.
@pytest.mark.parametrize("verb", ["assign", "reassign"])
def test_default_is_a_worker_profile_too(board, capsys, verb):
    tid = _human_card()
    run = {"assign": kc._cmd_assign, "reassign": kc._cmd_reassign}[verb]
    capsys.readouterr()
    assert run(_parse(verb, tid, "default")) == 1
    assert "ssh cannot:" in capsys.readouterr().err and _assignee(tid) == "human:apollo"
    flags = ("--body", PINNED, "--unhomed", "--assignee", "default", "--studio-pin-ok")
    assert kc._cmd_create(_parse("create", "reload", *flags, "the tablet is here")) == 2
    assert kc._cmd_create(_parse("create", "reload", *flags, WHY)) == 0


def test_the_review_hold_lane_is_no_worker(board, monkeypatch):
    monkeypatch.setattr(kb, "configured_review_hold_assignee", lambda: "_review-hold")
    tid = _human_card()
    with kbc.connect_closing() as conn:
        assert kb.assign_task(conn, tid, "_review-hold")
        with pytest.raises(ksbp.StudioPinRefused):        # and does not launder the card for a worker
            kb.assign_task(conn, tid, "peer")


def test_a_pin_added_after_the_first_look_is_seen_under_the_lock(board, monkeypatch):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body=POOL, assignee="human:apollo")
        look = kb.review_hold_open_prs

        def edited_meanwhile(*args, **kwargs):
            with kbc.connect_closing() as other:
                assert kb.edit_task(other, tid, body=PINNED)
            return look(*args, **kwargs)

        monkeypatch.setattr(kb, "review_hold_open_prs", edited_meanwhile)
        with pytest.raises(ksbp.StudioPinRefused):
            kb.assign_task(conn, tid, "peer")
        assert kb.get_task(conn, tid).assignee == "human:apollo"


def _tick(**kwargs):
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        return kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 12345, default_assignee="default", **kwargs)


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_default_assignee_does_not_take_a_human_pin(board, dry_run):
    tid = _human_card()
    assert kc._cmd_assign(_parse("assign", tid, "none")) == 0
    res = _tick(dry_run=dry_run)
    assert res.auto_assigned_default == [] and res.spawned == [] and _assignee(tid) is None


def test_the_default_assignee_still_takes_a_reason_that_counts(board):
    tid = _human_card(WHY)
    assert kc._cmd_assign(_parse("assign", tid, "none")) == 0
    with kbc.connect_closing() as conn:
        from hermes_cli import kanban_db_default_assignee as kbda
        assert kbda.apply_default_assignee(conn, tid, "default", dry_run=False)
    assert _assignee(tid) == "default"


def _to_triage(tid, assignee="human:apollo"):
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'triage', assignee = ? WHERE id = ?", (assignee, tid))


def _comments(tid):
    with kbc.connect_closing() as conn:
        return "\n".join(c.body for c in kb.list_comments(conn, tid))


@pytest.mark.parametrize("body, holder", [(None, None), (PINNED + "More detail.\n", None), (POOL, "peer")])
def test_specify_gives_a_worker_only_what_the_new_body_allows(board, body, holder):
    tid = _human_card()
    _to_triage(tid, None)
    with kbc.connect_closing() as conn:
        assert kb.specify_triage_task(conn, tid, title="new title", body=body, assignee="peer", author="specifier")
    assert _assignee(tid) == holder
    assert ("ssh cannot:" in _comments(tid)) is (holder is None)


@pytest.mark.parametrize("reason, holder", [("the board is on the USB port", "human:apollo"), (WHY, "default")])
def test_decompose_leaves_a_human_pin_with_its_human(board, reason, holder):
    from hermes_cli.kanban_db_graph import decompose_triage_task
    tid = _human_card(reason)
    _to_triage(tid)
    with kbc.connect_closing() as conn:
        assert decompose_triage_task(conn, tid, root_assignee="default", author="decomposer",
                                     children=[{"title": "c", "body": POOL, "assignee": "peer"}])
    assert _assignee(tid) == holder
    assert ("ssh cannot:" in _comments(tid)) is (holder != "default")


def test_decompose_does_not_mint_a_pinned_worker_card(board):
    from hermes_cli.kanban_db_graph import decompose_triage_task
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="split me", triage=True)
        with pytest.raises(ksbp.StudioPinRefused, match="reach: studio"):
            decompose_triage_task(conn, tid, root_assignee="default",
                                  children=[{"title": "c", "body": PINNED, "assignee": "peer"}])
    assert _ids() == [tid]


def test_a_refused_decompose_blocks_the_root_and_asks_the_model_once(board, monkeypatch):
    from hermes_cli import kanban_decompose as kd
    calls = []

    def model(*args, **kwargs):
        calls.append(args)
        return json.dumps({"fanout": True, "tasks": [{"title": "split", "body": PINNED, "assignee": None}]}), ""

    monkeypatch.setattr(kd, "_call_aux", model)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="split me", triage=True)
    for _tick in range(3):
        for waiting in kd.list_triage_ids(board="default"):
            assert not kd.decompose_task(waiting, author="auto-decomposer", board="default").ok
    assert len(calls) == 1 and _ids() == [tid]
    with kbc.connect_closing() as conn:
        card = kb.get_task(conn, tid)
        assert (card.status, card.block_kind) == ("blocked", "needs_input")
        [blocked] = _events(tid, "blocked")
        assert "`reach: studio`" in blocked["reason"] and "'split'" in blocked["reason"]
        assert blocked["reason"] in _comments(tid)
        assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "ready"


def test_specify_says_why_when_the_assignee_was_the_only_change(board):
    tid = _human_card()
    _to_triage(tid, None)
    with kbc.connect_closing() as conn:
        assert kb.specify_triage_task(conn, tid, assignee="peer", author="specifier")
    assert _assignee(tid) is None and "Not assigned to peer" in _comments(tid)


def _in_review(tid, reviewer="human:ace"):
    with kbc.connect_closing() as conn:
        kb.recompute_ready(conn)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        assert kb.request_review(conn, tid, summary="s", reviewer=reviewer, force=True)


def _send_back(tid, profile, **kwargs):
    with kbc.connect_closing() as conn:
        return kb.assign_task(conn, tid, profile, request_changes_reason="please redo", operator="apollo", **kwargs)


def test_a_send_back_to_another_worker_is_checked(board):
    """An operator-only card that names a worker: lifting the flag hands it to one."""
    tid = _create(POOL)
    assert kc._cmd_edit(_parse("edit", tid, "--no-worker")) == 0
    assert kc._cmd_edit(_parse("edit", tid, "--body", PINNED, "--studio-pin-ok", "the tablet is here")) == 0
    _in_review(tid)
    with pytest.raises(ksbp.StudioPinRefused):
        _send_back(tid, "other", worker_ok=True)
    with kbc.connect_closing() as conn:
        card = kb.get_task(conn, tid)
    assert (card.status, card.assignee, card.no_worker) == ("review", "human:ace", True)
    assert _send_back(tid, "peer", worker_ok=True) and _assignee(tid) == "peer"      # the worker that had it


def test_a_send_back_of_a_human_card_to_a_worker_is_checked(board):
    tid = _human_card()
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
    with pytest.raises(ksbp.StudioPinRefused):
        _send_back(tid, "peer")
    assert _assignee(tid) == "human:apollo"


@pytest.mark.parametrize("reviewer", ["human:ace", "reviewer"])
def test_a_pin_added_in_review_does_not_reach_another_worker(board, monkeypatch, reviewer):
    monkeypatch.setattr(kb, "resolve_reviewer", lambda reviewer, implementer, **kw: (reviewer, None))
    tid = _create(POOL)
    _in_review(tid)
    assert kc._cmd_edit(_parse("edit", tid, "--body", PINNED, "--studio-pin-ok", "the tablet is here")) == 0
    if reviewer != "human:ace":       # a worker that reviews is not the one that built it
        assert _send_back(tid, "peer")
        _in_review(tid, reviewer)
    with pytest.raises(ksbp.StudioPinRefused):
        _send_back(tid, "other")
    assert _send_back(tid, "peer") and _assignee(tid) == "peer"


@pytest.mark.parametrize("holder", ["default", "aegis"])
def test_a_card_an_operator_profile_holds_is_checked_when_it_moves_on(board, holder):
    """``default`` and ``aegis`` took a plain reason before they counted as workers."""
    tid = _human_card()
    with kbc.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET assignee = ? WHERE id = ?", (holder, tid))
        with pytest.raises(ksbp.StudioPinRefused):
            kb.assign_task(conn, tid, "peer")
        assert kb.assign_task(conn, tid, holder) and kb.assign_task(conn, tid, "human:apollo")


def test_a_review_does_not_hand_a_human_pin_to_a_worker(board, monkeypatch):
    monkeypatch.setattr(kb, "resolve_reviewer", lambda reviewer, implementer, **kw: (reviewer, None))
    tid = _human_card()
    assert kc._cmd_assign(_parse("assign", tid, "none")) == 0
    with kbc.connect_closing() as conn:
        kb.recompute_ready(conn)
        ok, why = kb.request_review(conn, tid, summary="s", reviewer="default", force=True, with_reason=True)
        assert not ok and "ssh cannot:" in why
        assert (kb.get_task(conn, tid).status, _assignee(tid)) == ("ready", None)
        assert kb.request_review(conn, tid, summary="s", reviewer="human:ace", force=True)
        # A run's handback goes to its reviewer: a worker had the card.
        ran = kb.create_task(conn, title="t", body=PINNED, assignee="default")
        claimed = kb.claim_task(conn, ran)
        assert kb.request_review(conn, ran, summary="s", reviewer="peer", expected_run_id=claimed.current_run_id, force=True)


def test_a_person_who_claimed_the_review_does_not_hand_it_to_a_worker(board, monkeypatch):
    monkeypatch.setattr(kb, "resolve_reviewer", lambda reviewer, implementer, **kw: (reviewer, None))
    tid = _human_card()
    assert kc._cmd_assign(_parse("assign", tid, "none")) == 0
    with kbc.connect_closing() as conn:
        kb.recompute_ready(conn)
        assert kb.request_review(conn, tid, summary="s", reviewer="human:ace", force=True)
        assert kb.claim_review_task(conn, tid, claimer="human:ace", operator_claim=True)
        ok, why = kb.request_review(conn, tid, summary="s", reviewer="peer", force=True, with_reason=True)
        assert not ok and "ssh cannot:" in why and _assignee(tid) == "human:ace"


@pytest.mark.parametrize("extra, rc", [
    ((), 2),
    (("--body", "Fix it now.\nrequires: studio-host\n"), 2),
    (("--body", PINNED, "--studio-pin-ok", "the tablet is here"), 2),
    (("--body", PINNED, "--studio-pin-ok", WHY), 0),
    (("--body", POOL), 0),
])
def test_worker_ok_on_an_operator_only_card_asks_again(board, capsys, extra, rc):
    tid = _create(POOL)
    assert kc._cmd_edit(_parse("edit", tid, "--no-worker")) == 0
    assert kc._cmd_edit(_parse("edit", tid, "--body", PINNED, "--studio-pin-ok", "the tablet is here")) == 0
    capsys.readouterr()
    assert kc._cmd_edit(_parse("edit", tid, "--worker-ok", *extra)) == rc
    assert ("ssh cannot:" in capsys.readouterr().err) is (rc == 2)
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).no_worker is (rc == 2)


def test_worker_ok_lifts_the_flag_only_after_the_body_is_written(board, monkeypatch):
    tid = _create(POOL)
    assert kc._cmd_edit(_parse("edit", tid, "--no-worker")) == 0
    assert kc._cmd_edit(_parse("edit", tid, "--body", PINNED, "--studio-pin-ok", "the tablet is here")) == 0
    assert kc._cmd_edit(_parse("edit", tid, "--worker-ok", "--body", POOL, "--result", "premature")) == 1
    with kbc.connect_closing() as conn:
        card = kb.get_task(conn, tid)
    assert card.no_worker and "studio-host" in card.body
    seen, lift = [], kb.set_no_worker
    monkeypatch.setattr(kb, "set_no_worker", lambda conn, *a, **k: seen.append(_body(tid)) or lift(conn, *a, **k))
    assert kc._cmd_edit(_parse("edit", tid, "--worker-ok", "--body", POOL)) == 0
    assert len(seen) == 1 and "studio-host" not in seen[0]


def test_worker_ok_on_a_human_card_waits_for_its_worker(board):
    tid = _human_card()
    assert kc._cmd_edit(_parse("edit", tid, "--no-worker")) == 0
    assert kc._cmd_edit(_parse("edit", tid, "--worker-ok")) == 0
