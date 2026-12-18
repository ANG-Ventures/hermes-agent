"""t_dc360cbd: the credit relay (claude-elr) names its seat ``credit:<persona>`` in
x-pool-served-by. The turn ledger records it verbatim on that lane and nowhere else."""
from __future__ import annotations

import pytest

from agent.chat_completion_helpers import _route_identity


def test_credit_seat_on_claude_elr_is_recorded():
    assert _route_identity("claude-elr", {"x-pool-served-by": "credit:sub-vps-5"}) == (
        "credit:sub-vps-5", "wire",
    )
    assert _route_identity("claude-elr", {"x-pool-served-by": "credit:local"}) == ("credit:local", "wire")


@pytest.mark.parametrize("value", ["credit:evil;x", "credit:sub-vps-05", "credit:", "credit:sub-vps-5 "])
def test_malformed_credit_seat_records_null(value):
    assert _route_identity("claude-elr", {"x-pool-served-by": value}) == (None, "wire")


@pytest.mark.parametrize("provider", ["claude-apr", "claude-alr", "anthropic"])
def test_credit_seat_on_other_provider_records_null(provider):
    assert _route_identity(provider, {"x-pool-served-by": "credit:sub-vps-5"}) == (None, "wire")
