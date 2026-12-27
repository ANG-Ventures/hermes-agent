"""An earlier turn's recovered reply must not cancel the boot resume of a later turn the drain cut (t_7029bb05).

2026-12-27 07:47, Studio: a chat still owed the answer of a finished turn when the drain cut its next one.
The boot redelivered the answer, took the session for answered and cleared ``resume_pending``; the cut
turn never ran again.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import delivery_ledger as ledger
from gateway.config import Platform
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.test_auto_continue_interrupted_turns import _entry, _runner, _seed_session

_EARLIER = [{"role": "user", "content": "first"},
            {"role": "assistant", "content": "earlier answer", "finish_reason": "stop"}]
_CUT = [*_EARLIER, {"role": "user", "content": "second"},
        {"role": "assistant", "content": "Operation interrupted.", "finish_reason": "interrupt_close"}]


def _ledger_sql(sql, *args):
    raw_holder(storage_handle(ledger._scope().profile_dir))._execute_write(lambda conn: conn.execute(sql, args))


def _owe(entry, content, *, age, error="HTTP 503"):
    """A final reply saved *age* seconds ago whose send failed."""
    ledger.record_obligation(obligation_id=content, session_key=entry.session_key, platform="telegram",
                             chat_id="123", thread_id=None, content=content)
    ledger.mark_failed(content, error)
    _ledger_sql("UPDATE delivery_obligations SET created_at=? WHERE obligation_id=?", time.time() - age, content)


def _running(runner, entry, *, age):
    """The session's turn has been running for *age* seconds."""
    turn = runner._session_state(entry.session_key).turn
    turn.agent, turn.started_ts = SimpleNamespace(), time.time() - age


async def _boot(home, monkeypatch, *, claims=True):
    """The next process: claim, then the resume pass, then the sends, over what the dead one stored."""
    _ledger_sql("UPDATE delivery_obligations SET owner_pid=NULL, owner_started_at=NULL")
    runner, adapter, db = _runner(home, monkeypatch)
    adapter.send = AsyncMock(return_value=SimpleNamespace(success=True, error=None))
    if not claims:
        monkeypatch.setattr(runner, "adapters", {})
    claimed = await runner._claim_pending_obligations()
    runner.adapters = {Platform.TELEGRAM: adapter}
    await runner._prepare_auto_resume_decisions()
    # Only the ledger decides here: the transcript check is a second net that fails open.
    runner._boot_resume_has_work = {}
    resumed = runner._schedule_resume_pending_sessions()
    await asyncio.gather(*runner._background_tasks)
    await runner._redeliver_claimed_obligations([row for row in claimed if not row.get("adopted")])
    for task in list(runner._background_tasks):  # flood timers
        task.cancel()
    db.close()
    return resumed, [call.kwargs["content"].split("\n\n")[-1] for call in adapter.send.await_args_list]


@pytest.fixture
def cut(tmp_path, monkeypatch):
    runner, _adapter, db = _runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    _seed_session(db, entry, _CUT)
    yield runner, entry
    db.close()


@pytest.mark.asyncio
async def test_earlier_reply_is_redelivered_and_the_cut_turn_resumes(cut, tmp_path, monkeypatch):
    runner, entry = cut
    _owe(entry, "earlier answer", age=600)
    _running(runner, entry, age=27)
    assert runner._mark_resume_pending_for_shutdown(entry.session_key, interrupted=True)[0]
    assert await _boot(tmp_path, monkeypatch) == (1, ["earlier answer"])


@pytest.mark.asyncio
async def test_the_cut_turns_own_answer_is_redelivered_and_not_resumed(cut, tmp_path, monkeypatch):
    runner, entry = cut
    _running(runner, entry, age=27)
    _owe(entry, "own answer", age=5)
    assert runner._mark_resume_pending_for_shutdown(entry.session_key, interrupted=True)[0]
    assert await _boot(tmp_path, monkeypatch) == (0, ["own answer"])


@pytest.mark.asyncio
async def test_stopped_session_gets_its_old_reply_and_no_resume(cut, tmp_path, monkeypatch):
    runner, entry = cut
    _owe(entry, "earlier answer", age=600)
    _running(runner, entry, age=27)
    assert runner.session_store.mark_user_stopped(entry.session_key)
    assert not runner._mark_resume_pending_for_shutdown(entry.session_key, interrupted=True)[0]
    assert await _boot(tmp_path, monkeypatch) == (0, ["earlier answer"])


@pytest.mark.asyncio
@pytest.mark.parametrize("error,claims", [("flood_control:600", True), ("HTTP 503", False)])
async def test_earlier_reply_still_waiting_does_not_hold_the_resume(cut, tmp_path, monkeypatch, error, claims):
    """Adopted inside its flood wait, or unclaimed because its adapter came up late."""
    runner, entry = cut
    _owe(entry, "earlier answer", age=600, error=error)
    _running(runner, entry, age=27)
    assert runner._mark_resume_pending_for_shutdown(entry.session_key, interrupted=True)[0]
    assert await _boot(tmp_path, monkeypatch, claims=claims) == (1, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("unclean", [False, True])
async def test_in_band_follow_up_is_judged_by_its_own_start(cut, tmp_path, monkeypatch, unclean):
    """A queued follow-up runs on its opener's turn marker, so the marker's start predates the opener's reply.
    *unclean*: the process died after the drain mark with that marker still set."""
    runner, entry = cut
    runner.session_store.mark_turn_active(entry.session_key)
    entry.active_turn_started_at = entry.active_turn_started_at.fromtimestamp(
        time.time() - 900, entry.active_turn_started_at.tzinfo)
    _owe(entry, "earlier answer", age=600)
    _running(runner, entry, age=27)
    assert runner._mark_resume_pending_for_shutdown(entry.session_key, interrupted=True)[0]
    if unclean:
        assert entry.active_turn_token
        assert await runner._recover_unclean_sessions() == (0, 0)
    assert await _boot(tmp_path, monkeypatch) == (1, ["earlier answer"])


@pytest.mark.asyncio
async def test_crashed_turn_resumes_past_an_earlier_reply(cut, tmp_path, monkeypatch):
    """No drain mark: the crash-left turn marker carries the start."""
    runner, entry = cut
    _owe(entry, "earlier answer", age=600)
    runner.session_store.mark_turn_active(entry.session_key)
    assert await runner._recover_unclean_sessions() == (1, 0)
    assert await _boot(tmp_path, monkeypatch) == (1, ["earlier answer"])


@pytest.mark.asyncio
async def test_a_mark_without_a_turn_start_fails_toward_resuming(cut, tmp_path, monkeypatch):
    runner, entry = cut
    _owe(entry, "some answer", age=5)
    assert runner.session_store.mark_resume_pending(entry.session_key, "shutdown_timeout")
    assert await _boot(tmp_path, monkeypatch) == (1, ["some answer"])
