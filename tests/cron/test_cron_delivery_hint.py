"""The cron hint tells the model where its final response really goes."""

import pytest

from cron.scheduler import _build_job_prompt
from cron.scheduler_delivery import _resolve_delivery_targets

DELIVERED = "Your final response will be automatically delivered to the user — do NOT use send_message"
LOCAL = (
    "Your final response is stored on this host only; no channel receives it. Do NOT use send_message"
)


@pytest.mark.parametrize("deliver", ["local", ["local"], "", None])
def test_a_local_job_is_told_no_channel_receives_its_response(deliver):
    prompt = _build_job_prompt({"prompt": "Check it", "deliver": deliver})
    assert LOCAL in prompt
    assert "automatically delivered" not in prompt


def test_a_job_without_a_deliver_key_goes_nowhere_and_is_told_so():
    """Even with an origin to reply to: delivery reads a missing key as ``local``."""
    job = {"id": "j1", "prompt": "Check it", "origin": {"platform": "discord", "chat_id": "123"}}
    assert _resolve_delivery_targets({**job, "deliver": "origin"})
    assert _resolve_delivery_targets(job) == []
    prompt = _build_job_prompt(job)
    assert LOCAL in prompt
    assert "automatically delivered" not in prompt


@pytest.mark.parametrize("deliver", ["origin", "discord:123", "local,telegram", ["discord", "telegram"]])
def test_a_delivered_job_keeps_the_delivery_sentence(deliver):
    prompt = _build_job_prompt({"prompt": "Check it", "deliver": deliver})
    assert DELIVERED in prompt
    assert "stored on this host only" not in prompt


def test_only_the_delivery_sentence_differs():
    local = _build_job_prompt({"prompt": "Check it", "deliver": "local"})
    delivered = _build_job_prompt({"prompt": "Check it", "deliver": "origin"})
    strip = lambda text: text.partition("[CURRENT RUN TIME:")[0]  # noqa: E731 -- the clock may tick
    assert strip(local).replace(LOCAL, DELIVERED) == strip(delivered)
