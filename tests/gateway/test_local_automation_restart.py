"""Local automation completion survives owner kill without duplicate execution."""
import pytest

from tests.gateway.test_local_automation import _probe


@pytest.mark.slow_test(180, reason="boots real gateways; the fork's boot preload adds seconds to each")
def test_local_completion_survives_owner_kill_without_duplicate(tmp_path):
    _probe(tmp_path, 'restart')
