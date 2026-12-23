"""Late-binding of the gateway status/side-channel adapter (2026-08-05 incident).

The adapter object snapshotted at turn start can be REPLACED mid-turn by the
platform reconnect watcher (Discord ws ``ack_stale`` → ``self.adapters[platform]``
now holds a NEW adapter object). Closures that captured the turn-start snapshot
then send through the dead adapter and the message is silently dropped — a
``🔄 Model fallback (safety refusal)`` announce generated 80s after a Discord
reconnect never reached the channel.

Two gates:

1. BEHAVIORAL — ``_adapter_for_source`` must resolve the CURRENT registry
   adapter when the source's retained transport ref points at a replaced
   (stale) adapter object. This is the substrate the per-send late-bind
   (``_current_status_adapter``) relies on.
2. STRUCTURAL (AST) — no status/side-channel closure inside
   ``GatewayRunner._run_agent`` may reference the stale ``_status_adapter``
   snapshot directly; they must route through ``_current_status_adapter``.
   Asserted on the real AST so a merge that reverts the late-binding in ANY
   one closure fails the gate (fix the class, not the site).
"""

import ast
import inspect
import textwrap
import types
import weakref

import pytest


# ── 1. Behavioral: stale transport ref falls through to the live registry ──


class _FakeAdapter:
    platform = None


def _make_runner_with(adapters):
    from gateway.authz_mixin import GatewayAuthorizationMixin

    class _Runner(GatewayAuthorizationMixin):
        def __init__(self):
            self.adapters = adapters
            self._profile_adapters = {}

    return _Runner()


def _make_source(platform, adapter_ref):
    src = types.SimpleNamespace()
    src.platform = platform
    src.chat_id = "123"
    src.thread_id = None
    src.profile = None
    src.delivered_via_upstream_relay = False
    src._transport_adapter_ref = adapter_ref
    return src


def test_adapter_for_source_resolves_replacement_after_reconnect():
    """A source retaining a ref to the PRE-reconnect adapter must resolve to
    the NEW adapter now in the registry — not the stale object, not None."""
    from gateway.config import Platform

    stale = _FakeAdapter()
    fresh = _FakeAdapter()
    runner = _make_runner_with({Platform.DISCORD: fresh})

    source = _make_source(Platform.DISCORD, weakref.ref(stale))

    resolved = runner._adapter_for_source(source)
    assert resolved is fresh, (
        "expected the live registry adapter after a mid-turn reconnect "
        f"replacement; got {resolved!r}"
    )


def test_adapter_for_source_still_prefers_registered_transport():
    """Control: when the retained transport adapter IS still the registered
    one, it is preferred (no behavior change for the healthy path)."""
    from gateway.config import Platform

    live = _FakeAdapter()
    runner = _make_runner_with({Platform.DISCORD: live})
    source = _make_source(Platform.DISCORD, weakref.ref(live))

    assert runner._adapter_for_source(source) is live


# ── 2. Structural: side-channel closures must not capture the snapshot ──


# ── 2. Structural: every side-channel send site resolves the adapter per send ──
#
# Parity 2026-10-01: upstream extracted the turn body into ``TurnRunner``
# (gateway/run_turn_runner.py); the fork's side-channel closures became methods
# there. The resolver is bound onto the TurnContext (``bind_status_adapter``) in
# ``GatewayRunner._run_agent_bind_turn_callbacks`` (gateway/run_turn.py) and
# every send site reads it through ``TurnRunner._status_adapter_now``.
_SIDE_CHANNEL_METHODS = {
    "_status_callback_sync",
    "_notice_callback_sync",
    "_make_bg_review_callbacks",
    "_clarify_callback_sync",
    "_ask_clarify_question",
    "_approval_notify_sync",
    "_send_status_text",
    "_status_live",
}
_RESOLVERS = {"_current_status_adapter", "_status_adapter_now"}


def _find_defs(tree, names):
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            found[node.name] = node
    return found


def _attr_refs(node, attr):
    return [n.lineno for n in ast.walk(node)
            if isinstance(n, ast.Attribute) and n.attr == attr
            and not isinstance(n.ctx, ast.Store)]


def test_turn_binding_publishes_the_late_bind_resolver():  # noqa: source-proxy structural AST census of the late-bind resolver
    """The turn binds a resolver (upstream's ``bind_status_adapter``), so ``ctx._status_adapter`` is live."""
    import gateway.run_turn as bind_mod
    from gateway.turn_context import TurnContext

    calls = [n for n in ast.walk(ast.parse(inspect.getsource(bind_mod)))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "bind_status_adapter"]
    assert calls and all(isinstance(c.args[0], ast.Lambda) for c in calls), (
        "gateway/run_turn.py no longer binds a per-send adapter resolver — the stale-adapter fix was reverted")

    registry = {"live": "turn-start"}
    ctx = object.__new__(TurnContext)
    ctx.bind_status_adapter(lambda: registry["live"])
    registry["live"] = "reconnected"
    assert ctx._status_adapter == "reconnected"
    registry["live"] = None  # the reconnect gap
    assert ctx._status_adapter == "turn-start"
    del registry["live"]  # a lookup that raises never drops the send
    assert ctx._status_adapter == "turn-start"


def test_side_channel_closures_late_bind_the_adapter():
    import gateway.run_turn_progress as progress_mod
    import gateway.run_turn_runner as runner_mod

    # v0.23.0 split the status half of TurnRunner into run_turn_progress; scan both halves.
    defs, sources = {}, {}
    for mod in (progress_mod, runner_mod):
        source = inspect.getsource(mod)
        found = _find_defs(ast.parse(source), _SIDE_CHANNEL_METHODS | {"_status_adapter_now"})
        defs.update(found)
        sources.update(dict.fromkeys(found, source))

    assert "_status_adapter_now" in defs, (
        "TurnRunner._status_adapter_now (the per-send resolver) is missing — "
        "the stale-adapter fix was reverted"
    )
    missing = _SIDE_CHANNEL_METHODS - set(defs)
    assert not missing, f"expected side-channel methods not found (renamed?): {missing}"

    # The resolver itself is the ONE place allowed to read the turn-start snapshot (fallback).
    # It reads the late-bind closure via getattr (bare test contexts lack it) — accept either form.
    resolver = defs["_status_adapter_now"]
    reads = _attr_refs(resolver, "_current_status_adapter") + [
        n.lineno for n in ast.walk(resolver)
        if isinstance(n, ast.Constant) and n.value == "_current_status_adapter"
    ]
    assert reads, "resolver must consult _current_status_adapter"

    offenders = {}
    for name in sorted(_SIDE_CHANNEL_METHODS):
        node = defs[name]
        stale_refs = _attr_refs(node, "_status_adapter")
        if name == "_make_bg_review_callbacks":
            # The post-delivery release hook registers on the adapter that RECEIVED the event
            # (hook registry is per adapter object); its sends go through _send_status_text.
            stale_refs = [ln for ln in stale_refs
                          if "register_post_delivery_callback" not in ast.get_source_segment(
                              sources[name], node) .splitlines()[ln - node.lineno]]
        if stale_refs:
            offenders[name] = stale_refs

    assert not offenders, (
        "side-channel methods reference the turn-start _status_adapter snapshot "
        "directly — a mid-turn platform reconnect replaces that object and sends "
        "through it are silently dropped. Route through _status_adapter_now() "
        f"instead. Offenders: {offenders}"
    )


def test_extracted_status_callback_late_binds_the_adapter():
    """The TurnRunner extraction must not reopen the stale snapshot path."""
    from gateway.run import TurnRunner

    tree = ast.parse(textwrap.dedent(inspect.getsource(TurnRunner._status_callback_sync)))
    attrs = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
    }

    assert "_current_status_adapter" in attrs
    assert "_status_adapter" not in attrs, (
        "TurnRunner._status_callback_sync bypasses the per-send adapter resolver "
        "and can send failover announcements through a replaced adapter"
    )


@pytest.mark.asyncio
async def test_the_approval_timeout_notice_goes_through_the_reconnected_adapter(monkeypatch):
    """Upstream's settle hook (v0.23.0) read the turn-start snapshot after the whole approval wait."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gateway.run_turn_runner_approval_settle import _post_timeout_notice

    monkeypatch.setattr("gateway.bot_peer_notices.automatic_notices_allowed", lambda source: True)
    stale, live = SimpleNamespace(send=AsyncMock()), SimpleNamespace(send=AsyncMock())
    ctx = SimpleNamespace(source=None, _status_adapter=stale, _current_status_adapter=lambda: live,
                          _status_chat_id="42", _status_thread_metadata=None)
    await _post_timeout_notice(ctx, "rm x", None, 60)
    live.send.assert_awaited_once()
    stale.send.assert_not_awaited()
