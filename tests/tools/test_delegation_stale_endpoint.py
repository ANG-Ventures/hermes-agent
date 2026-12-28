"""A unit asks its provider's name for the endpoint; the dispatcher's own answer may be stale (t_7a9d56bf).

2026-12-28: for 50 minutes the gateway resolved ``claude-alr`` to a dead placeholder address, while each fresh unit process
resolved it correctly. Every default-route unit compared the two, died with 0 API calls and was reported completed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent.completion_notices.rendering import format_process_notification
from tests.integration.test_boomerang_parent_routing_http import endpoints
from tools.delegate_tool_routing import recover_route_parent

DRIVER = Path(__file__).parent / "fixtures" / "delegation_unit_stale_endpoint.py"
STALE = "http://127.0.0.1:1/unrouted-lane"


def _run_unit(tmp_path, source):
    home = tmp_path / "home" / ".hermes"
    home.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_TEST_ISOLATION="1", HOME=str(home.parent))
    with endpoints("ANSWER") as (base, trace):
        live = f"{base}/cross-vendor/v1"
        proc = subprocess.run([sys.executable, str(DRIVER), str(home), live, source],
                              env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return json.loads((home / "out.json").read_text()), trace, live


def test_a_unit_on_a_named_provider_starts_on_the_endpoint_the_name_has_now(tmp_path):
    payload, trace, _ = _run_unit(tmp_path, "named")
    assert not payload.get("error"), payload
    assert [(r["status"], r["summary"]) for r in payload["results"]] == [("completed", "ANSWER")]
    assert [row["model"] for row in trace] == ["child-m"]


def test_a_refused_unit_is_an_error_that_names_both_endpoints(tmp_path):
    """The parent's endpoint can be hand-picked, so an inherited one that moved is still refused."""
    payload, trace, live = _run_unit(tmp_path, "parent")
    assert trace == []
    assert payload["status"] == "error"
    assert STALE in payload["error"] and live in payload["error"] and "custom:lane" in payload["error"]
    notice = format_process_notification(payload)
    assert "completed" not in notice.lower().split("status:", 1)[-1].splitlines()[0], notice


@pytest.mark.parametrize("now,shown", [("http://user:hunter2@moved/v1?api_key=hunter2", "http://moved/v1"), ("", "(unset)")])
def test_a_moved_delegation_base_url_is_named_without_its_credentials(now, shown):
    route = {"provider": "custom", "model": "m", "base_url": "http://selected/v1", "fallback_chain": []}
    with pytest.raises(ValueError) as error:
        recover_route_parent(None, route, credential_ref={"source": "delegation_config"}, delegation_cfg={"base_url": now})
    assert "http://selected/v1" in str(error.value) and f"delegation.base_url is now {shown}" in str(error.value)
    assert "hunter2" not in str(error.value)
