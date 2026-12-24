"""``abort_turn_on_interrupt`` logs one countable WARNING when a hard abort drops an unread steer.

Card t_6da2baba: an interrupt during an API-error retry or backoff wipes ``_pending_steer`` and left
no trace in any log. The line carries counts only, and its logger routes to gateway.log.
"""

import logging
import threading

import pytest

from agent.turn_interrupt_exit import abort_turn_on_interrupt
from hermes_logging import COMPONENT_PREFIXES, _ComponentFilter

MARKER = "steer_wiped_on_abort"
SECRET_A = "please also check the invoice folder"
SECRET_B = "and the second note"


@pytest.fixture(autouse=True)
def _no_outage_budget(monkeypatch):
    monkeypatch.setattr("agent.provider_outage_budget.close_on_user_stop", lambda agent: None)


class _Agent:
    log_prefix = ""

    def __init__(self, steer=None, entries=None):
        self.session_id = "sess-123"
        self._tool_interrupt_reason = "explicit stop requested"
        # The user's own Stop: any other interrupt hands the steer back instead of dropping it.
        self._hard_interrupt_requested = threading.Event()
        self._hard_interrupt_requested.set()
        self._pending_steer = steer
        if entries is not None:
            self._gateway_steer_entries = entries
        self.cleared = []

    def _vprint(self, *a, **k):
        pass

    def _drop_trailing_empty_response_scaffolding(self, messages):
        pass

    def _persist_session(self, messages, history):
        pass

    def clear_interrupt(self, **kwargs):
        self.cleared.append(kwargs)
        if kwargs.get("hard_cancel"):
            self._pending_steer = None
        return True


class _NoSteerAttr(_Agent):
    def __init__(self):
        super().__init__()
        del self._pending_steer

    @property
    def session_id(self):
        raise RuntimeError("id lookup failed")

    @session_id.setter
    def session_id(self, value):
        pass


def _abort(agent):
    return abort_turn_on_interrupt(
        agent, [], None, 3,
        abort_message="Interrupt detected during retry wait, aborting.",
        interrupt_text="[interrupted]",
    )


EXPECTED = {"final_response": "[interrupted]", "messages": [], "api_calls": 3,
            "completed": False, "interrupted": True}


def _marker_records(caplog):
    return [r for r in caplog.records if MARKER in r.getMessage()]


def test_non_empty_steer_logs_one_warning_with_counts_only(caplog):
    caplog.set_level(logging.DEBUG)
    steer = SECRET_A + "\n" + SECRET_B
    agent = _Agent(steer=steer, entries=[object(), object()])
    assert _abort(agent) == EXPECTED
    recs = _marker_records(caplog)
    assert len(recs) == 1
    rec = recs[0]
    msg = rec.getMessage()
    assert rec.levelno == logging.WARNING
    assert "session=sess-123" in msg
    assert "reason=explicit stop requested" in msg
    assert "steers=2" in msg
    assert "chars=%d" % len(steer) in msg
    assert SECRET_A not in msg and SECRET_B not in msg
    assert "invoice" not in msg
    # The record passes the gateway.log component filter.
    assert _ComponentFilter(COMPONENT_PREFIXES["gateway"]).filter(rec)
    # Behaviour unchanged: the hard cancel still ran once and wiped the buffer.
    assert agent.cleared == [{"hard_cancel": True}]
    assert agent._pending_steer is None


def test_steer_count_without_ledger_uses_line_count(caplog):
    caplog.set_level(logging.DEBUG)
    _abort(_Agent(steer="one\ntwo\nthree"))
    recs = _marker_records(caplog)
    assert len(recs) == 1
    assert "steers=3" in recs[0].getMessage()
    assert "chars=13" in recs[0].getMessage()


@pytest.mark.parametrize("steer", [None, ""])
def test_empty_steer_logs_nothing(caplog, steer):
    caplog.set_level(logging.DEBUG)
    agent = _Agent(steer=steer)
    assert _abort(agent) == EXPECTED
    assert _marker_records(caplog) == []
    assert agent.cleared == [{"hard_cancel": True}]


def test_missing_buffer_attribute_is_silent_and_unchanged(caplog):
    caplog.set_level(logging.DEBUG)
    agent = _NoSteerAttr()
    assert _abort(agent) == EXPECTED
    assert _marker_records(caplog) == []
    assert agent.cleared == [{"hard_cancel": True}]


def test_id_lookup_raising_is_swallowed_and_unchanged(caplog):
    caplog.set_level(logging.DEBUG)
    agent = _NoSteerAttr()
    agent._pending_steer = "a note"
    assert _abort(agent) == EXPECTED
    assert _marker_records(caplog) == []
    assert agent.cleared == [{"hard_cancel": True}]
