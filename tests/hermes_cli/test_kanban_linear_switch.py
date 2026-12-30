"""t_b4a40ad9: ``linear-off``, ``linear-on``, ``linear-status`` and the kill file. Synthetic boards, real SQLite, the fake
provider only; the load tests run a second process that was up before the switch was thrown."""
from __future__ import annotations

import contextlib
import json
import os
import time
from types import SimpleNamespace

import pytest
import yaml

from hermes_cli import kanban as kc, kanban_backend_setting as kbs, kanban_db as kb, kanban_db_capture as cap
from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo, kanban_linear_rebuild as klr
from hermes_cli import kanban_linear_switch as lsw, kanban_linear_transport as lt, kanban_linear_watch as watch
from hermes_cli import kanban_transfer as kt, linear_client as lc
from hermes_cli.kanban_archive_read import exact_rows
from scripts import linear_rebuild_check
from tests.hermes_cli.linear_busiest_card import _seed
from tests.hermes_cli.linear_fake import ORG, TEAM, MeteredLinear, RecoveryLinear
from tests.hermes_cli.linear_lock_load import Provider
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_large_enrollment import APPROVAL, DEFERRED
from tests.hermes_cli.test_kanban_linear_real_board import FAKE_SECRET, _board
from tests.hermes_cli.test_kanban_linear_split_index import CHECKPOINT, SPLIT
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")   # fcntl board sync lock
DEFAULT = DEFERRED + SPLIT + ATTR + CHECKPOINT + "        checkpoint_as_of: true\n        withheld_texts: true\n"
ACTIVE = 1_100   # the live default board had 1,016 active cards on 2026-12-30


def _do(verb, *args, **kwargs):
    with contextlib.closing(kb.connect()) as conn:
        return verb(conn, *args, **kwargs)


def _rows(sql, board=None):
    with contextlib.closing(kb.connect(board=board)) as conn:
        return [tuple(r) for r in conn.execute(sql)]


def _operator(monkeypatch):
    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("operator-token-synthetic", encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "operator-token-synthetic")


def _start(tmp_path, monkeypatch, fake, extra):
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, real_text=APPROVAL).close()
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + extra)
    _operator(monkeypatch)
    return fake


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    """The ``default`` board as the eight small live ones are configured, without ``reenrol_continues``."""
    return _start(tmp_path, monkeypatch, RecoveryLinear(), CHECKPOINT)


def _issue_of(card):
    return lt.linear_id(dict(_rows("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'card'"))[card])


def _state():
    """Everything of the switch and of the board file's schema, to compare before and after a no-op."""
    return (lsw.killed(), lsw.record_path().read_bytes() if lsw.record_path().exists() else None,
            sorted(_rows("SELECT name, sql FROM sqlite_master")))


def _held_and_pending(fake):
    """One card a person and the board both changed, one with a refused secret text, one never sent; the sync saw them."""
    held, secret = (_do(kb.create_task, title=f"{name} card", body="alpha", assignee="lane") for name in ("held", "secret"))
    assert cli("linear-sync")["exit"] == 0
    fake.person_edit(_issue_of(held), description="what a person wrote")
    _do(kb.edit_task, held, body="what an agent wrote")
    _do(kb.edit_task, secret, body=f"key: {FAKE_SECRET}")
    assert cli("linear-sync")["exit"] == 3
    late = _do(kb.create_task, title="late card", body="", assignee="lane")
    assert [_do(lo.card_state, card) for card in (held, secret, late)] == [lo.CONFLICT, lo.PENDING, lo.PENDING]
    return held, secret, late


# --- off ------------------------------------------------------------------------------------------------------------

@pytest.mark.slow_test(480, reason="a board as large as the live default one's active set, enrolled, then switched off under load")
def test_off_under_load_is_one_bounded_call_that_loses_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = MeteredLinear()
    fake.hourly = 10**9   # not what is measured here
    _start(tmp_path, monkeypatch, fake, DEFAULT)
    with contextlib.closing(kb.connect()) as conn:
        _seed(conn, [2] * ACTIVE, body_first="alpha")
    assert cli("linear-sync")["exit"] == 0
    with Provider(fake, latency=0.03) as provider:
        syncs, lanes = provider.child("sync", 0.5), provider.child("workers", 12, 0.02)
        assert lanes.stdout.readline() == "ready\n", lanes.stderr.read()
        before = len(provider.arrived)
        wait_until(lambda: len(provider.arrived) > before + 40, timeout=60)
        start = time.time()
        step = _on(None, "linear-off")
        done = time.time()
        wait_until(lambda: time.time() > done + 3, timeout=10)   # and both go on for a while on SQLite
        (out, err), (synced, sync_err) = lanes.communicate(timeout=60), syncs.communicate(timeout=60)
    assert lanes.returncode == 0 and syncs.returncode == 0, (err[-2000:], sync_err[-2000:])
    load, runs = json.loads(out), json.loads(synced)["syncs"]
    after = [how for begin, _, how in load["claims"] if begin > start + 0.5]
    late = [at - start for at in provider.arrived if at > start]
    said = (f"linear-off {done - start:.2f}s; claims before={sum(b <= start for b, _, _ in load['claims'])} after={len(after)}; "
            f"writes={len(load['comments'])}; requests after={len(late)} last={max(late, default=0):.2f}s; {step}")
    print(said)
    assert step["exit"] == 0 and "let go pending=" in step["stdout"] and done - start < 30, said
    assert all(at < 1.0 for at in late), said   # sent before the file was there, or in the same instant
    assert not load["broken"], load["broken"][:3]
    assert len(after) > 20 and set(after) == {"claimed"}, said
    assert not {r["exit"] for r in runs if r["seconds"]} - {0, 3} and runs[-1]["exit"] == 0, runs[-1]
    assert "switched off" in runs[-1]["stdout"], runs[-1]
    comments = {i for i, in _rows("SELECT id FROM task_comments")}
    titles = dict(_rows("SELECT id, title FROM tasks"))
    assert set(load["comments"]) <= comments and len(comments) == 2 * ACTIVE + len(load["comments"])
    assert set(load["cards"]) <= set(titles) and len(titles) == ACTIVE + len(load["cards"])
    assert all(titles[card] == title for card, title in load["titles"].items())
    assert _do(cap.enrollment) is None and _do(lo.linear_settings) is None


def test_the_kill_file_stops_a_process_that_runs_already(tmp_path, monkeypatch, all_assignees_spawnable):
    """Only the file, put there by hand: nothing is unenrolled and nobody restarts."""
    fake = _start(tmp_path, monkeypatch, MeteredLinear(), DEFAULT)
    with contextlib.closing(kb.connect()) as conn:
        _seed(conn, [0] * 150)
    assert cli("linear-sync")["exit"] == 0
    with Provider(fake, latency=0.01) as provider:
        lanes = provider.child("workers", 4, 0.05)
        assert lanes.stdout.readline() == "ready\n", lanes.stderr.read()
        before = len(provider.arrived)
        wait_until(lambda: len(provider.arrived) > before + 10, timeout=60)
        start = time.time()
        lsw.kill_path().touch()
        wait_until(lambda: time.time() > start + 3, timeout=10)
        out, err = lanes.communicate(timeout=60)
    assert lanes.returncode == 0, err[-2000:]
    load = json.loads(out)
    after = [how for begin, _, how in load["claims"] if begin > start + 0.5]
    assert after and set(after) == {"claimed"} and not load["broken"], (after, load["broken"][:3])
    assert not [at for at in provider.arrived if at > start + 1.0]
    assert _do(cap.enrollment) is not None


def test_a_sync_under_way_sends_nothing_more(board):
    for n in range(3):
        _do(kb.create_task, title=f"card {n}", body="")
    post, seen = board.post, []

    def thrown_at_the_third(url, body, *rest):
        seen.append(json.loads(body)["operationName"])
        if len(seen) == 3:
            lsw.kill_path().touch()
        return post(url, body, *rest)
    board.post = thrown_at_the_third
    build = lt.build
    with pytest.MonkeyPatch.context() as m:
        m.setattr(lt, "build", lambda e, **kw: _with_post(build(e, **kw), thrown_at_the_third))
        step = cli("linear-sync")
    assert len(seen) == 3 and step["exit"] == 0 and "switched off" in step["stdout"], (seen, step)


def test_a_sync_that_was_starting_is_no_failure(board, monkeypatch):
    """The tick counts and pages a failed sync: one that the switch overtook is none."""
    _do(kb.create_task, title="alpha card", body="")
    settings = lo.linear_settings
    monkeypatch.setattr(lo, "linear_settings", lambda conn: (lsw.kill_path().touch(), settings(conn))[1])
    step = cli("linear-sync")
    assert step["exit"] == 0 and "switched off" in step["stdout"] and not board.requests, step


def test_a_sync_whose_board_went_off_while_it_enrolled_ends(board, monkeypatch):
    _do(kb.create_task, title="alpha card", body="")
    enroll = lo.enroll
    monkeypatch.setattr(lo, "enroll", lambda *a, **kw: (enroll(*a, **kw), lsw.kill_path().touch())[0])
    step = cli("linear-sync")
    assert step["exit"] == 0 and "switched off" in step["stdout"] and "IssueCreate" not in board.ops(), step


def _with_post(unbound, post):
    unbound.post = post
    return unbound


def test_pending_and_held_cards_are_claimable_and_no_text_is_named(board):
    held, secret, late = _held_and_pending(board)
    requests = len(board.requests)
    step = cli("linear-off")
    assert step["exit"] == 0 and "default: off; let go pending=2 held=1; " in step["stdout"], step
    assert not [card for card in (held, secret, late, FAKE_SECRET) if card in step["stdout"] + step["stderr"]]
    for card in (held, secret, late):
        assert _do(kb.gated_claim, card, kb.claim_task).status == "running"
        assert "linear_hold" not in cli("show", card, "--json")["stdout"]
    assert _do(kb.get_task, held).body == "what an agent wrote"                # the board's own state stands
    assert board.issues[_issue_of(held)]["description"].strip() == "what a person wrote"   # and Linear's was left alone
    assert _do(kb.delete_task, _do(kb.create_task, title="to delete", body=""))
    assert len(board.requests) == requests


def test_the_kill_file_alone_lets_held_cards_be_claimed(board):
    cards = _held_and_pending(board)
    lsw.kill_path().touch()
    requests = len(board.requests)
    assert [_do(kb.gated_claim, card, kb.claim_task).status for card in cards] == ["running"] * 3
    assert cli("comment", cards[0], "a note")["stderr"] == "" and len(board.requests) == requests
    lsw.kill_path().unlink()                                                    # and gone, all is as it was
    assert _do(lo.card_state, cards[0]) == lo.CONFLICT and _do(lo.linear_settings) is not None


def test_a_claim_that_was_being_judged_when_the_board_went_off(board, monkeypatch):
    card = _do(kb.create_task, title="alpha card", body="", assignee="lane")
    assert cli("linear-sync")["exit"] == 0

    def meanwhile(*_args):
        assert cli("linear-off")["exit"] == 0
        return lo.sqlite3.connect(":memory:").execute("SELECT 1 FROM kanban_linear_out_meta")
    monkeypatch.setattr(lo, "_observe_claim", meanwhile)
    assert _do(kb.gated_claim, card, kb.claim_task).status == "running"
    assert _rows("SELECT kind FROM task_events WHERE kind = 'claim_rejected'") == []


def test_off_waits_for_the_sync_that_runs_and_needs_no_second_try(board, monkeypatch):
    """The unenrol never meets a sync in the middle of its run: it would leave half of its tables behind."""
    import threading
    _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0
    order, unenrol = [], klr.unenrol
    monkeypatch.setattr(klr, "unenrol", lambda *a, **kw: (order.append("unenrol"), unenrol(*a, **kw))[1])
    with contextlib.closing(kb.connect()) as conn, klr.run_lock(conn, shared=True):
        off = threading.Thread(target=lambda: order.append(cli("linear-off")["exit"]))
        off.start()
        wait_until(lambda: lsw.off("default") and lsw.record_path().exists(), timeout=10)
        assert not order and lsw.sync_refused("default", None) == 0             # off already, before the unenrol
    off.join(timeout=30)
    assert order == ["unenrol", 0]


def test_off_during_a_sync_that_holds_the_sync_lock_ends_both(board, monkeypatch):
    """The sync takes the run lock before any sync lock, as ``linear-off`` does: neither waits for the other for ever."""
    import threading
    _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0
    _do(kb.create_task, title="beta card", body="")
    held, order, offs, flock, build = [], [], [], klr._flock, lt.build
    syncing = threading.get_ident()

    @contextlib.contextmanager
    def traced(lock, *args):
        with flock(lock, *args):
            mine = threading.get_ident() == syncing
            order.extend([(lock, tuple(held))] if mine else [])
            held.extend([lock] if mine else [])
            try:
                yield
            finally:
                held.remove(lock) if mine else None
    path = str(kb.kanban_db_path()) + klr.LOCK_SUFFIX

    def off_under_the_lock(url, body, *rest):
        if path in held and not offs:
            offs.append(threading.Thread(target=lambda: offs.append(lsw.verb_off(SimpleNamespace(switch_boards=[]))), daemon=True))
            offs[0].start()
            wait_until(lambda: lsw.off("default") and lsw.record_path().exists(), timeout=10)
        return board.post(url, body, *rest)
    monkeypatch.setattr(klr, "_flock", traced)
    monkeypatch.setattr(lt, "build", lambda e, **kw: _with_post(build(e, **kw), off_under_the_lock))
    step = cli("linear-sync")
    assert offs and step["exit"] == 0 and "linear-sync: Linear is switched off" in step["stdout"], step
    offs[0].join(timeout=30)
    assert offs[1:] == [0] and _do(cap.enrollment) is None
    assert [under for lock, under in order if lock == path + klr.RUN_SUFFIX] == [()], order


def test_a_sync_that_failed_as_the_board_went_off_names_its_exit(board, monkeypatch):
    _do(kb.create_task, title="alpha card", body="")

    def failing(*_args, **_kwargs):
        lsw.kill_path().touch()
        return kc._err("kanban: something else broke", 1), None
    monkeypatch.setattr(kc, "_linear_sync_run", failing)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "something else broke" in step["stderr"], step
    assert "ended with exit 1" in step["stdout"] and "nothing sent" not in step["stdout"], step


def test_a_board_with_a_lost_checkpoint_and_a_lost_trigger_goes_off(board):
    card = _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0
    cp._path(cp.operational_path(kb.kanban_db_path())).unlink()
    with pytest.raises(lo.sqlite3.OperationalError):
        _do(kb.add_comment, card, "lane", "refused: no witness")
    _do(lambda conn: conn.execute(f'DROP TRIGGER "{next(iter(cap.CAPTURE_TRIGGERS))}"'))
    assert cli("linear-unenrol")["exit"] == 2
    assert cli("linear-off")["exit"] == 0
    assert _do(kb.add_comment, card, "lane", "written again") and _do(cap.enrollment) is None


@pytest.mark.parametrize("tried_before", [False, True])
def test_a_board_that_lost_a_checkpoint_guard_trigger_goes_off(board, tried_before):
    """``tried_before``: as a run that failed at that trigger left it, the witness retired and the other guards in place."""
    card = _do(kb.create_task, title="alpha card", body="", assignee="lane")
    assert cli("linear-sync")["exit"] == 0
    _do(lambda conn: conn.execute(f"DROP TRIGGER {next(iter(cp.TRIGGERS))}"))
    if tried_before:
        path = cp._path(cp.operational_path(kb.kanban_db_path()))
        cp._changed(path, cp.read(path), "retired")
        with pytest.raises(lo.sqlite3.OperationalError, match="retired"):
            _do(kb.add_comment, card, "lane", "refused: the witness is retired")
    step = cli("linear-off")
    assert step["exit"] == 0 and "default: off; let go " in step["stdout"], step
    assert _do(kb.add_comment, card, "lane", "written again") and _do(cap.enrollment) is None
    assert _do(kb.gated_claim, card, kb.claim_task).status == "running"
    assert cli("linear-on")["exit"] == 0
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and len(board.issues) == 1, step


def test_a_board_whose_unenrol_failed_is_off_and_the_next_call_finishes(board, monkeypatch):
    card = _do(kb.create_task, title="alpha card", body="", assignee="lane")
    assert cli("linear-sync")["exit"] == 0
    with monkeypatch.context() as m:
        m.setattr(klr, "unenrol", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk")))
        step = cli("linear-off")
    assert step["exit"] == 3 and "still in place: OSError: disk; run linear-off again" in step["stdout"], step
    assert "its Linear tables are still in place" in cli("linear-status")["stdout"]
    assert _do(kb.gated_claim, card, kb.claim_task).status == "running"
    assert cli("linear-off")["exit"] == 0 and _do(cap.enrollment) is None


# --- and on again ---------------------------------------------------------------------------------------------------

def test_on_goes_on_with_every_issue_and_the_checkpoint_is_confirmed(board):
    keep, close, edit = (_do(kb.create_task, title=f"{name} card", body="alpha", assignee="lane") for name in ("keep", "close", "edit"))
    _do(kb.add_comment, keep, "lane", "first")
    _do(kb.link_tasks, keep, edit, kind="derived-from")
    assert cli("linear-sync")["exit"] == 0
    config, issues, comments = (kb.kanban_home() / "config.yaml").read_bytes(), set(board.issues), set(board.comments)
    was = {card: _issue_of(card) for card in (keep, close, edit)}
    assert cli("linear-off")["exit"] == 0
    entry = json.loads(lsw.record_path().read_text())["boards"]["default"]["entry"]
    assert entry["namespace"] and entry["recovery_checkpoint"] is True and entry["real_text"]   # the whole entry
    _do(kb.complete_task, close, summary="done while off")
    _do(kb.edit_task, edit, title="edited while off")
    _do(kb.unlink_tasks, keep, edit)
    _do(kb.add_comment, keep, "lane", "second")
    new = _do(kb.create_task, title="new card", body="")
    requests = len(board.requests)
    assert cli("linear-on")["exit"] == 0 and not lsw.killed() and len(board.requests) == requests
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "issues: " not in step["stdout"], step
    assert {card: _issue_of(card) for card in was} == was
    assert len(board.issues) == len(issues) + 1 and issues <= set(board.issues) and _issue_of(new) not in issues
    assert len(board.comments) == len(comments) + 1 and comments <= set(board.comments)
    assert board.ops().count("IssueCreate") == 4
    assert board.issues[was[close]]["state"] == "state-done" and board.issues[was[edit]]["title"] == "edited while off"
    assert (kb.kanban_home() / "config.yaml").read_bytes() == config             # never written, in either direction
    assert cli("linear-status")["stdout"].startswith("default: on; pending=0 held=0; last confirmed checkpoint 2")


def _confirmed():
    return json.loads(_on(None, "linear-status", "--json")["stdout"])["boards"][0]["confirmed"]


def test_an_idle_sync_does_not_make_the_confirmed_checkpoint_newer(board):
    """No ``checkpoint_as_of``: a sync with nothing to send publishes nothing and reuses the clean witness."""
    card = _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0
    path = cp._path(cp.operational_path(kb.kanban_db_path()))
    long_ago = int(time.time()) - 86_400
    os.utime(path, (long_ago, long_ago))                                        # as if that sync had run yesterday
    lsw._confirmed_path("default").unlink()                                     # and before linear-status existed
    serial = cp.read(path)["serial"]
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and cp.read(path)["serial"] == serial, step
        assert _confirmed()["at"] == long_ago
    witness = cp.read(path)
    cp._store(path, {**witness, "file": [witness["file"][0] - 5, witness["file"][1]]})   # the volume got another number
    os.utime(path, (long_ago, long_ago))
    assert cli("linear-sync")["exit"] == 0 and cp.read(path)["file"] == witness["file"]
    assert _confirmed()["at"] == long_ago
    _do(kb.add_comment, card, "lane", "a change")
    assert cli("linear-sync")["exit"] == 0 and _confirmed()["at"] > long_ago + 86_000


def test_a_checkpoint_that_ended_before_it_was_noted_leaves_the_last_one(board):
    _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0
    lsw._write(lsw._confirmed_path("default"), {"generation": 1, "at": 5})
    noted, path = _confirmed(), cp._path(cp.operational_path(kb.kanban_db_path()))
    witness = cp.read(path)
    cp._changed(path, witness, "pending")
    assert lsw.confirmed("default", witness) is witness and _confirmed() == noted


def test_twice_is_once(board):
    _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-on")["exit"] == 0 and cli("linear-sync")["exit"] == 0
    on = _state()
    assert cli("linear-on")["stdout"] == "default: on already\n" and _state() == on
    assert cli("linear-off")["exit"] == 0
    off = _state()
    step = cli("linear-off")
    assert step["exit"] == 0 and "default: off; on SQLite only already" in step["stdout"] and _state() == off, step
    assert cli("linear-on")["exit"] == 0 and cli("linear-on")["stdout"] == "default: on already\n"
    assert cli("linear-sync")["exit"] == 0 and len(board.issues) == 1


def test_on_leaves_a_board_off_whose_entry_names_another_place(board):
    _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0 and cli("linear-off")["exit"] == 0
    cfg, requests = kb.kanban_home() / "config.yaml", len(board.requests)
    written = cfg.read_text()
    for text, why in ((written.replace(f"team_id: {TEAM}\n", "team_id: another\n"), "its team_id in config.yaml changed"),
                      ("kanban: {}\n", "config.yaml has no")):
        cfg.write_text(text)
        step = cli("linear-on")
        assert step["exit"] == 2 and f"default: stays off: {why}" in step["stdout"], step
        assert lsw.off("default") and not lsw.killed()
        assert cli("linear-sync")["exit"] == 0 and len(board.requests) == requests
    cfg.write_text(written)
    assert cli("linear-on")["exit"] == 0 and cli("linear-sync")["exit"] == 0 and len(board.issues) == 1


@pytest.mark.parametrize("raw", [False, True])
def test_on_leaves_a_board_off_that_could_not_enrol_again(board, raw):
    """A card with a comment in Linear was deleted while the board was off (``raw``: its row only, the comment stayed): every
    later sync would refuse the board, so ``linear-on`` says so and leaves it off, until card and comment are back."""
    keep, gone = (_do(kb.create_task, title=f"{name} card", body="", assignee="lane") for name in ("keep", "gone"))
    _do(kb.add_comment, gone, "lane", "in Linear")
    assert cli("linear-sync")["exit"] == 0 and cli("linear-off")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        task, comments = (exact_rows(conn, sql, (gone,)) for sql in (
            "SELECT * FROM tasks WHERE id = ?", "SELECT * FROM task_comments WHERE task_id = ? ORDER BY id"))
        if raw:
            conn.execute("DELETE FROM tasks WHERE id = ?", (gone,))
    if not raw:
        assert cli("archive", gone)["exit"] == cli("archive", "--rm", gone)["exit"] == 0
    record, requests = lsw.record_path().read_bytes(), len(board.requests)
    for _ in range(2):
        step = cli("linear-on")
        assert step["exit"] == 2 and "default: stays off: refused (linear_enrol_comment_missing): 1 comment(s) " in step["stdout"], step
        assert f"cards deleted from the board since: {gone}\n" in step["stdout"] and "default: on" not in step["stdout"], step
        assert lsw.record_path().read_bytes() == record and lsw.off("default") and not lsw.continues("default")
    assert cli("linear-sync")["exit"] == 0 and len(board.requests) == requests      # off, so no failing sync either
    assert _do(kb.gated_claim, keep, kb.claim_task).status == "running"

    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        for table, rows in (("tasks", task), ("task_comments", [] if raw else comments)):
            for row in rows:
                conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    assert cli("linear-on")["exit"] == 0
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and len(board.issues) == 2, step


# --- one board of several -------------------------------------------------------------------------------------------

@pytest.fixture
def two(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _start(tmp_path, monkeypatch, RecoveryLinear(), "")
    entry = "namespace: ns-{0}, team_id: {1}, workspace_id: {2}, send: deferred, real_text: {3}"
    (kb.kanban_home() / "config.yaml").write_text(
        "kanban:\n  backend: {boards: {default: linear, side: linear}}\n  linear:\n    boards:\n"
        + "".join(f"      {b}: {{{entry.format(b, TEAM, ORG, APPROVAL)}}}\n" for b in ("default", "side")), encoding="utf-8")
    kb.create_board("side")
    for name in ("default", "side"):
        with contextlib.closing(kb.connect(board=name)) as conn:
            kb.create_task(conn, title=f"{name} card", body="", assignee="lane")
        assert _on(name, "linear-sync")["exit"] == 0
    return fake


def _on(name, *argv):
    """The verb on board ``name``: the helper's own ``--board default`` in front would name a second one."""
    import argparse
    import io
    parser = kc.build_parser(argparse.ArgumentParser(prog="hermes").add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = kc.kanban_command(parser.parse_args([*(("--board", name) if name else ()), *argv]))
    return {"exit": rc, "stdout": out.getvalue(), "stderr": err.getvalue()}


def test_one_board_goes_off_and_the_other_stays_on(two):
    assert _on(None, "linear-off", "--board", "side")["exit"] == 0
    assert not lsw.killed() and kb.linear_backend_boards() == ["default"]
    assert kbs.resolve_backend("side").backend == "hermes" and kbs.linear_enrollment("side") is None
    requests = len(two.requests)
    step = _on("side", "linear-sync")
    assert step["exit"] == 0 and "Linear is switched off for board side" in step["stdout"], step
    for flag in ("--dry-run", "--rebuild", "--checkpoint-bootstrap"):
        assert _on("side", "linear-sync", flag)["exit"] == 2
    assert len(two.requests) == requests
    assert _on("default", "linear-sync")["exit"] == 0 and len(two.requests) > requests
    assert _on(None, "linear-on", "--board", "side")["exit"] == 0 and kb.linear_backend_boards() == ["default", "side"]


def test_one_board_goes_off_under_its_running_sync(two, monkeypatch):
    """No kill file, so only the board's own transport can stop: what it sends after the switch is nothing."""
    for name in ("default", "side"):
        with contextlib.closing(kb.connect(board=name)) as conn:
            kb.create_task(conn, title="new card", body="")
    seen, build = [], lt.build
    entry = {"entry": kbs.linear_enrollment("side"), "off_at": 1, "by": "test"}

    def thrown_at_the_second(url, body, *rest):
        seen.append(json.loads(body)["operationName"])
        if len(seen) == 2:
            lsw._write(lsw.record_path(), {"boards": {"side": entry}, "continue": []})
        return two.post(url, body, *rest)
    monkeypatch.setattr(lt, "build", lambda e, **kw: _with_post(build(e, **kw), thrown_at_the_second))
    lsw.record_path().parent.mkdir(parents=True, exist_ok=True)
    step = _on("side", "linear-sync")
    assert len(seen) == 2 and step["exit"] == 0 and "switched off for board side" in step["stdout"], (seen, step)
    assert _on("default", "linear-sync")["exit"] == 0 and len(seen) > 2


def test_an_imported_copy_with_the_same_entry_goes_off_alone(board, tmp_path):
    """The record names boards: another board that writes to the same place in Linear goes on, by every way to send."""
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(CHECKPOINT, ""))                     # an archive of a board with one is refused
    card = _do(kb.create_task, title="alpha card", body="", assignee="lane")
    assert cli("linear-sync")["exit"] == 0
    assert kt.import_board(kt.export_board("default", str(tmp_path / "default"))["archive"], "copy")["board"] == "copy"
    raw = yaml.safe_load(cfg.read_text())
    raw["kanban"]["backend"]["boards"]["copy"] = "linear"
    raw["kanban"]["linear"]["boards"]["copy"] = dict(raw["kanban"]["linear"]["boards"]["default"])
    cfg.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert _on(None, "linear-off", "--board", "copy")["exit"] == 0
    assert kb.linear_backend_boards() == ["default"]
    _do(kb.add_comment, card, "lane", "written after the copy went off")
    step = _on("default", "linear-sync")
    assert step["exit"] == 0 and len(board.comments) == 1, step
    assert _on("default", "linear-sync", "--dry-run")["exit"] == 0
    step = _on("default", "linear-sync", "--rebuild")
    assert step["exit"] == 0 and "staged=1 comments=1" in step["stdout"], step
    requests = len(board.requests)
    assert _do(kb.gated_claim, card, kb.claim_task).status == "running" and len(board.requests) > requests

    requests = len(board.requests)                                              # and the copy sends nothing
    entry = kbs.linear_enrollment("default")
    assert lt.build(entry, board="default").bind_recovery().me
    for off in ("copy", None):   # None: a caller that does not say its board is refused by the destination
        with pytest.raises(lt.LinearError, match="switched off"):
            lt.build(entry, board=off).bind_recovery()
    assert len(board.requests) == requests


def test_a_board_off_with_its_tables_in_place_is_no_linear_board_beside_one_that_is(two, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(klr, "unenrol", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk")))
        assert _on(None, "linear-off", "--board", "side")["exit"] == 3
    (card,), = _rows("SELECT id FROM tasks", "side")
    step = _on("side", "comment", card, "a note")
    assert step["exit"] == 0 and "linear" not in step["stdout"] + step["stderr"], step
    with contextlib.closing(kb.connect(board="side")) as conn:
        assert lo.linear_settings(conn) is None and kb.gated_claim(conn, card, kb.claim_task).status == "running"
    (other,), = _rows("SELECT id FROM tasks", "default")
    assert "linear: pending" in _on("default", "comment", other, "a note")["stdout"]


def test_a_board_that_stays_off_does_not_keep_the_others_off(two):
    """One cannot enrol again, one has a file that cannot be read: each stays off by itself, and the kill file goes."""
    kb.create_board("third")
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("side: linear}", "side: linear, third: linear}")
                   + f"      third: {{namespace: ns-third, team_id: {TEAM}, workspace_id: {ORG}, send: deferred, real_text: {APPROVAL}}}\n")
    (card,), = _rows("SELECT id FROM tasks", "side")
    with contextlib.closing(kb.connect(board="side")) as conn:
        kb.add_comment(conn, card, "lane", "in Linear")
    assert _on("side", "linear-sync")["exit"] == 0 and _on(None, "linear-off")["exit"] == 0
    with contextlib.closing(kb.connect(board="side")) as conn:
        conn.execute("DELETE FROM tasks")
    kb.kanban_db_path("third").write_bytes(b"no database " * 1000)
    step = _on(None, "linear-on")
    assert step["exit"] == 2 and "side: stays off: refused (linear_enrol_comment_missing)" in step["stdout"], step
    assert "third: stays off: its board file cannot be read: " in step["stdout"], step
    assert "default: on; " in step["stdout"] and "kill file: removed; still off: side, third" in step["stdout"], step
    assert kb.linear_backend_boards() == ["default"] and _on("default", "linear-sync")["exit"] == 0


def test_naming_one_board_to_put_back_keeps_the_others_off(two):
    lsw.kill_path().touch()                                                     # by hand: no board is in the record
    step = _on(None, "linear-on", "--board", "side")
    assert step["exit"] == 0 and "kill file: removed; still off: default" in step["stdout"], step
    assert kb.linear_backend_boards() == ["side"] and not lsw.killed()
    assert _on("side", "linear-sync")["exit"] == 0


def test_every_board_goes_off_even_if_one_cannot_be_unenrolled(two, monkeypatch):
    unenrol = klr.unenrol
    monkeypatch.setattr(klr, "unenrol", lambda conn, **kw: unenrol(conn, **kw) if "side" in klr.board_path(conn)
                        else (_ for _ in ()).throw(OSError("disk")))
    step = _on(None, "linear-off")
    assert step["exit"] == 3 and "default: off, nothing is sent" in step["stdout"] and "side: off; let go" in step["stdout"], step
    rows = json.loads(_on(None, "linear-status", "--json")["stdout"])
    assert rows["kill_file"] == str(lsw.kill_path())
    assert [(r["board"], r["on"], r["enrolled"]) for r in rows["boards"]] == [("default", False, True), ("side", False, False)]


def test_status_reads_only_and_says_the_kill_file(two):
    requests, before = len(two.requests), _state()
    assert _on(None, "linear-status")["stdout"].splitlines() == [
        f"{b}: on; pending=0 held=0; no confirmed checkpoint known" for b in ("default", "side")]
    assert len(two.requests) == requests and _state() == before
    lsw.kill_path().touch()
    first, *rest = _on(None, "linear-status")["stdout"].splitlines()
    assert first == f"Linear is switched off for every board ({lsw.kill_path()} exists)"
    assert [line.split(";")[0] for line in rest] == ["default: off", "side: off"]


# --- who may, and what the rest of the code sees -----------------------------------------------------------------------

@pytest.mark.parametrize("verb", ["linear-off", "linear-on"])
def test_only_the_operator_throws_it(board, monkeypatch, verb):
    before = _state()
    monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")
    assert f"/kanban {verb} refused" in cli(verb)["stderr"]
    monkeypatch.delenv(kc.WEB_CHAT_ENV)
    assert "refused" in kc.run_slash(verb, chat_admin=False)
    for token in ("wrong", None):
        monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, token) if token else monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV)
        step = cli(verb)
        assert step["exit"] == 2 and "only the operator switches Linear" in step["stderr"], step
    _operator(monkeypatch)
    for name in ("nowhere", " "):
        assert _on(None, verb, "--board", name)["exit"] == 2
    assert _state() == before


def test_a_record_that_cannot_be_read_is_off_and_the_sync_fails(board):
    _do(kb.create_task, title="alpha card", body="")
    lsw.record_path().parent.mkdir(parents=True, exist_ok=True)
    lsw.record_path().write_text("{", encoding="utf-8")
    step = cli("linear-sync")
    assert step["exit"] == 2 and "cannot be read" in step["stdout"] and not board.requests, step
    assert cli("linear-on")["exit"] == 2 and "cannot be read" in cli("linear-status")["stdout"]
    assert cli("linear-off")["exit"] == 2 and not lsw.killed()
    assert _on(None, "linear-off")["exit"] == 2 and lsw.killed()                 # the kill file does not need it


def test_nothing_reaches_the_network_past_the_kill_file(board, monkeypatch):
    def post(*_args):
        raise AssertionError("sent")
    monkeypatch.setattr(lc, "http_post", post)
    lsw.kill_path().touch()
    with pytest.raises(lc.LinearOff):
        lc.graphql(post, "https://example.invalid", "token", "Viewer", "query", {}, 1.0)
    with pytest.raises(lc.LinearOff):
        lc.mint_token("https://example.invalid", "id", "secret")


def test_the_watch_drops_a_board_and_ends_with_the_kill_file(two):
    seen = watch.Watch(spawn=lambda slug: None)
    seen.load()
    assert {b.slug: b.team for b in seen.boards.values()} == {"default": TEAM, "side": TEAM}
    assert _on(None, "linear-off", "--board", "side")["exit"] == 0
    seen.load()                                                                 # config.yaml has not changed
    assert {b.slug: b.team for b in seen.boards.values()} == {"default": TEAM, "side": None}
    assert not watch.switched_off()
    lsw.kill_path().touch()
    assert watch.switched_off()


def test_the_rebuild_check_asks_the_owners_switch(board, tmp_path):
    _do(kb.create_task, title="alpha card", body="")
    assert cli("linear-sync")["exit"] == 0 and linear_rebuild_check.rebuild("default", tmp_path / "one")[0]
    promised, requests = linear_rebuild_check.promised, len(board.requests)
    with pytest.MonkeyPatch.context() as m:   # thrown between the check's own look and the rebuild
        m.setattr(linear_rebuild_check, "promised", lambda name: (promised(name), lsw.kill_path().touch())[0])
        assert not linear_rebuild_check.rebuild("default", tmp_path / "two")[0]
    assert len(board.requests) == requests
