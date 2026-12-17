"""Pinned relay faces take the relay-contract behaviour of the relay they dial (t_4e567af3).

#1098 (t_b1dc9d01) moved the v2 header and the long-quota handoff from the provider NAME to
the relay ORIGIN, so claude-alx-N / claude-dtlx-N get them. Five more sites gated by name.
Three are about the relay the call dials and now follow the origin: the wall-budget
``/inflight`` read, the buffering-relay notice wording, and the budget-cut banner wording.
Two read the POOL's seat capacity and stay pooled-only: a pin serves one seat, possibly one
the pool has disabled (the same rule as the pinned branch of _note_pool_exhausted_model).
"""

from __future__ import annotations

import ast
import pathlib
import warnings
from types import SimpleNamespace

import pytest

from agent import fallback_policy as fp
from agent import fallback_wall_budget as wb
from agent import fallback_wiring as fw
from agent.fork_ext import relay_capacity as rc
from agent.fork_ext import relay_headers as rh

ALR = "http://127.0.0.1:18810/anthropic"       # the alr relay, pooled and pinned faces
APX = "http://100.96.183.86:18801/anthropic"   # a direct seat proxy, its own box


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    urls = {"claude-alr": ALR, "claude-alx-26": ALR, "claude-apx-26": APX}
    monkeypatch.setattr(rh, "_provider_base_url", lambda name: urls.get(name))
    rh.reset_affinity_relay_origins()
    rh.reset_relay_streaming()
    yield
    rh.reset_affinity_relay_origins()
    rh.reset_relay_streaming()


def _agent(provider, base_url=ALR):
    return SimpleNamespace(provider=provider, base_url=base_url, api_mode="anthropic_messages",
                           _anthropic_base_url=base_url, model="claude-opus-5-5", session_id="s1")


def test_pinned_face_reads_the_relays_inflight_stage(monkeypatch):
    stage = {"stage": "relay_send", "seat": "sub-vps-26", "since_ms": 9000}
    seen = []
    monkeypatch.setattr(rh, "fetch_relay_stage", lambda base, key, **kw: seen.append(base) or stage)
    assert wb._inflight(_agent("claude-alx-26")) == stage
    assert wb._inflight(_agent("claude-apx-26", APX)) is None
    assert seen == [ALR]


def test_pinned_face_is_worded_as_a_buffering_relay():
    assert wb._buffering_lane(_agent("claude-alx-26")) is True
    assert wb._buffering_lane(_agent("claude-apx-26", APX)) is False


def test_budget_cut_on_a_pinned_face_says_no_reply():
    row = {"budget_cut": {"lane": "claude-alx-26", "elapsed_s": 600}}
    assert fp._budget_cut_body(row, True).startswith("no reply in 600 s on claude-alx-26")
    row = {"budget_cut": {"lane": "claude-apx-26", "elapsed_s": 600}}
    assert fp._budget_cut_body(row, True).startswith("no first byte in 600 s on claude-apx-26")


def test_pool_capacity_never_speaks_for_a_pinned_face(monkeypatch):
    """Kept by name on purpose: no capacity probe, no early cut, no recovery hold for a pin."""
    calls = []
    monkeypatch.setattr(rc, "fetch_json", lambda url, timeout: calls.append(url))
    assert wb._capacity(_agent("claude-alx-26")) is None
    monkeypatch.setattr(fw, "primary_route", lambda agent: ("claude-alx-26", "claude-opus-5-5"))
    assert fw._primary_capacity_hold(SimpleNamespace(_primary_runtime={"base_url": ALR})) is None
    assert calls == []


def test_no_site_reads_the_capability_name_set_directly():
    """A new name-gated site must pick a helper: on_pool_capability_relay (the relay the call
    dials), pool_capability_lane (a lane name), or pooled_capability_face (the pool's seats)."""
    root = pathlib.Path(__file__).resolve().parents[2]
    owner = root / "agent" / "fork_ext" / "relay_headers.py"
    hits = []
    for top in ("agent", "gateway", "hermes_cli", "tools", "cron", "plugins", "tui_gateway"):
        for path in (root / top).rglob("*.py") if (root / top).is_dir() else ():
            if path == owner:
                continue
            try:
                text = path.read_text(encoding="utf-8")
                if "_POOL_CAPABILITY_PROVIDERS" not in text:
                    continue
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    tree = ast.parse(text)
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                name = (node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute)
                        else node.name if isinstance(node, ast.alias) else None)
                if name == "_POOL_CAPABILITY_PROVIDERS":
                    hits.append(f"{path.relative_to(root)}:{node.lineno if hasattr(node, 'lineno') else '?'}")
    assert hits == []
