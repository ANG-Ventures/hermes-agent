"""Fork canary G22, /context half: no estimate after a compaction never shows the old figure (round 2, item A6).

After a compaction the compressor reads -1 until the next answer. ``gateway/slash_commands.py::_resolve_context_figures``
then must not fall back to the stored count, which is the size BEFORE the compaction. The cases with an estimate and
the ``/status`` cases are in ``tests/gateway/test_stale_prompt_tokens_readers.py``.

RED: in ``_resolve_context_figures`` drop ``and not used_post_compaction``: /context shows 900,000.
"""

from types import SimpleNamespace

import pytest

from gateway.session import build_session_key
from tests.gateway.test_stale_prompt_tokens_readers import PEAK, _entry, _running
from tests.gateway.test_status_command import (
    _isolate_gateway_config_from_live,  # noqa: F401  (autouse fixture)
    _make_event,
    _make_runner,
    _make_source,
)


@pytest.mark.asyncio
async def test_context_after_a_compaction_without_estimate_never_shows_the_stored_figure():
    runner = _make_runner(_entry(stored=PEAK))
    runner._running_agents[build_session_key(_make_source())] = _running(
        SimpleNamespace(last_prompt_tokens=-1, context_length=1_000_000, threshold_tokens=750_000,
                        threshold_percent=0.75, compression_count=1))
    reply = await runner._handle_message(_make_event("/context"))
    assert "900,000" not in reply and "-1" not in reply, reply
    assert "No context data available yet" in reply or "Estimated context: ~" in reply, reply
