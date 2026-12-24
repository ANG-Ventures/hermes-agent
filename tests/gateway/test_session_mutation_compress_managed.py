"""Real in-place summary preparation under the managed_workers opt-in: each turn runs out of process."""
import pytest

from tests.gateway.test_session_mutation_compress import run_compress_case


@pytest.mark.slow_test(300, reason="10 turns, each a fresh managed_worker interpreter (5-7 s)")
def test_managed_compress_in_place_preserves_configured_history_and_admission_owner(tmp_path):
    run_compress_case(tmp_path, 'managed', True)
