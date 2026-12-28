"""A write the store did not take says so, and whether to re-issue it.

Real local HTTP stores (see test_mem0_hindsight_backend).
"""

import json
import time

import pytest

from plugins.memory.mem0 import _BREAKER_THRESHOLD
from tests.plugins.memory.test_mem0_hindsight_backend import _call, make, stores  # noqa: F401

READS = {"memory_profile", "memory_search"}
# case -> (tool, what the agent asks for)
WRITES = {
    "conclude": ("memory_conclude", {"conclusion": "the UPS is a PR3000"}),
    "remember": ("memory_remember", {"fact": "the UPS is a PR3000"}),
    "supersede": ("memory_remember", {"fact": "the NAS is at .20", "supersedes": "the NAS is at .10"}),
    "forget": ("memory_forget", {"memory_id": "live", "reason": "moved"}),
    "restore": ("memory_forget", {"memory_id": "gone", "restore": True}),
    "delete": ("memory_delete", {"memory_id": "live"}),
}


def _use(p, tool, args):
    # memory_remember is dispatched by tools/mem0_remember_tool.py, straight to the provider.
    return p.remember(**args) if tool == "memory_remember" else _call(p, tool, **args)


def _seed(mem0):
    mem0.seed("live", "the NAS is at .10")
    mem0.seed("gone", "[FORGOTTEN] old", forgotten=True, original_text="the DNS is AdGuard")


def _trip(p):
    p._consecutive_failures, p._breaker_open_until = _BREAKER_THRESHOLD, time.monotonic() + 60


def test_every_tool_that_writes_is_covered_here(make):  # noqa: F811
    from tools import mem0_remember_tool  # noqa: F401
    from tools.registry import registry
    names = {s["name"] for s in make().get_tool_schemas()}
    names |= {n for n in registry.get_all_tool_names() if n.startswith("memory_")}
    assert names - READS == {tool for tool, _ in WRITES.values()}


@pytest.mark.parametrize("backend", [None, "hindsight"])
@pytest.mark.parametrize("outage", ["503", "refused", "breaker"])
@pytest.mark.parametrize("case", [c for c in WRITES if c != "conclude"])
def test_a_write_the_store_did_not_take_says_so(stores, make, backend, outage, case):  # noqa: F811
    mem0, hs, _ = stores
    store = hs if backend else mem0
    _seed(mem0)
    p = make(backend)
    if outage == "503":
        store.fail_status = 503
    elif outage == "refused":
        store.stop()
    else:
        _trip(p)
    out = _use(p, *WRITES[case])
    assert "NOT applied" in out["error"] and "Re-issue it" in out["error"]
    assert "not_found" not in json.dumps(out)


def test_a_write_that_cannot_be_queued_says_so(stores, make, monkeypatch):  # noqa: F811
    mem0, _, _ = stores
    p = make()
    mem0.fail_status = 503
    assert _call(p, "memory_conclude", conclusion="x")["queued"] is True  # kept and sent later: as before
    monkeypatch.setattr(p, "_get_capture_pipeline", lambda: None)
    assert "was NOT applied" in _call(p, "memory_conclude", conclusion="x")["error"]


def test_an_answer_that_leaves_it_open_is_not_called_unapplied(stores, make):  # noqa: F811
    mem0, _, _ = stores
    _seed(mem0)
    p = make()
    mem0.fail_status = 504
    assert "may NOT have been applied" in _call(p, "memory_forget", memory_id="live")["error"]
    mem0.fail_status = 403
    assert "rejected" in _call(p, "memory_forget", memory_id="live")["error"]
