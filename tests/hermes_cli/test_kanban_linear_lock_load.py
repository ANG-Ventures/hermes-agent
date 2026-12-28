"""t_a7f3c5ae: a claim's flush costs what its card costs, and never keeps ``linear-sync`` or ``linear-unenrol`` waiting.
On 2026-12-28 each one certified the whole ``checkpoint_as_of`` checkpoint again under the board sync lock, inside the
gateway: ``linear-sync`` waited minutes for that lock and most ready cards could not be claimed. Synthetic, offline, the
fake provider only."""
from __future__ import annotations

import contextlib
import json
import sys
import threading
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli.kanban_linear_rebuild import board_sync_lock
from tests.hermes_cli.linear_busiest_card import _seed
from tests.hermes_cli.linear_fake import MeteredLinear
from tests.hermes_cli.linear_lock_load import Provider, seed_confirmed_comments
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_large_enrollment import APPROVAL, DEFERRED
from tests.hermes_cli.test_kanban_linear_real_board import _board
from tests.hermes_cli.test_kanban_linear_split_index import CHECKPOINT, SPLIT, _cold
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SWITCH = "        checkpoint_as_of: true\n"


def _state():
    return cp.read(cp._path(kb.kanban_db_path().resolve()))["state"]


def _busy_board(tmp_path, monkeypatch, cards, per_card, closed=0):
    fake = MeteredLinear()
    fake.hourly = 10**9   # not what is measured here
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=APPROVAL)
    with contextlib.closing(conn):
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + DEFERRED + SPLIT + ATTR + CHECKPOINT + SWITCH)
        _seed(conn, [0] * cards, body_first="alpha")
        with kb.write_txn(conn):
            for i in range(closed):
                kb._insert_task_row(conn, {"id": f"t_c{i:07x}", "title": "closed", "status": "done", "created_at": 0})
    assert cli("linear-sync")["exit"] == 0
    seed_confirmed_comments(fake, per_card)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "not confirmed in Linear yet: 0 card(s)" in step["stdout"], step
    return fake


def _claim_steps(monkeypatch, card) -> int:
    """SQLite's own work, in hundreds of VM instructions, for one flush at the claim door of ``card`` with a new comment."""
    steps, real = [], kbc.connect

    def counted(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_progress_handler(lambda: steps.append(1), 100)
        return conn
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", "one more")
        gate = lo.linear_gate(conn)
        with monkeypatch.context() as m:
            m.setattr(kbc, "connect", counted)
            assert lo._flush_bounded(lo.board_path(conn), gate, [card]) == []
        assert lo.card_state(conn, card) == lo.CONFIRMED
    return len(steps)


def test_a_claims_flush_costs_the_same_on_a_board_ten_times_as_large(tmp_path, monkeypatch, all_assignees_spawnable):
    steps = []
    for cards, closed in ((20, 100), (200, 1_000)):
        home = tmp_path / str(cards)
        home.mkdir()
        with monkeypatch.context() as m:
            _busy_board(home, m, cards, 10, closed=closed)
            steps.append(_claim_steps(m, "t_00000000"))
            assert _state() == "pending"   # only linear-sync certifies the board
            assert cli("linear-sync")["exit"] == 0 and _state() == "clean"
    assert steps[1] < steps[0] * 1.25, steps


def test_the_sync_waits_for_one_claim_not_for_all_of_them(tmp_path):
    """``flock`` serves whoever waits, in no order of its own; twelve claims that never stop asking are twelve to one."""
    board, held, stop = str(tmp_path / "kanban.db"), [], threading.Event()

    def claims():
        while not stop.is_set():
            with board_sync_lock(board, yields=True):
                held.append(1)
                stop.wait(0.01)
    lanes = [threading.Thread(target=claims) for _ in range(12)]
    for t in lanes:
        t.start()
    waited = []
    try:
        for _ in range(20):
            before = len(held)
            with board_sync_lock(board):
                waited.append(len(held) - before)
            stop.wait(0.03)   # the claims go on in between
    finally:
        stop.set()
        for t in lanes:
            t.join()
    assert len(held) > 20 and sum(waited) <= 3 * len(waited), waited


@pytest.mark.slow_test(480, reason="a minute of load on a board of 2,000 cards and 40,000 comments, its enrolment and rebuild")
def test_claims_under_load_starve_neither_the_sync_nor_the_unenrol(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _busy_board(tmp_path, monkeypatch, 2_000, 20)
    with Provider(fake, latency=0.03) as provider:
        syncs, lanes = provider.child("sync", 5), provider.child("gateway", 12, 60, 8)
        out, err = lanes.communicate(timeout=240)
        assert lanes.returncode == 0, err[-2000:]
        load = json.loads(out)
        out, err = syncs.communicate(timeout=240)
        assert syncs.returncode == 0, err[-2000:]
        ran = json.loads(out)["syncs"]
    quiet = 1
    while cli("linear-sync")["exit"] or _state() != "clean":
        quiet += 1
        assert quiet <= 2
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    start, tries = time.monotonic(), 1
    while cli("linear-unenrol")["exit"]:
        tries += 1
        assert tries <= 2
    claims = sorted(load["claims"])
    p95 = claims[int(len(claims) * 0.95)]
    exits = sorted({r["exit"] for r in ran})
    said = (f"claims={len(claims)} p50={claims[len(claims) // 2]:.2f}s p95={p95:.2f}s max={claims[-1]:.2f}s refused="
            f"{len(load['refused'])}; syncs={len(ran)} slowest={max(r['seconds'] for r in ran):.1f}s exits={exits}; clean after {quiet} "
            f"quiet sync(s); unenrol in {tries} tries, {time.monotonic() - start:.1f}s; {rebuilt['stdout'].splitlines()[:1]}")
    print(said)
    assert rebuilt["exit"] == 0 and f"staged=2000 comments={len(fake.comments)} " in rebuilt["stdout"], rebuilt
    assert set(exits) <= {0, 3}, said   # 3: it ran to its end and left what was written meanwhile to the next one
    # Wall-clock bounds are loose on purpose: a pool host at load 250 measured p95 4.18 s and a 6.1 s sync on this code
    # (main: 17.9 s and 53 s). The two tests above fail first on main without a clock.
    assert max(r["seconds"] for r in ran) < 30 and p95 < 10 and not load["refused"], said
