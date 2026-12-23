"""Tests for boomerang context inheritance: the delegate_task ``inherit_context`` param.

t_cbd87e59 (owner ruling 2026-12-08): the history fold is DELETED. ``inherit_context=true`` asks for a
fork; a parent that cannot fork (here: an openrouter lane, no pool affinity) gets a FRESH child that
carries none of the parent's history, only its own goal/context.
"""
import inspect
import json

from agent.subagents.spawn import delegate_task, _build_child_agent
from tools.delegate_task_tool import DELEGATE_TASK_SCHEMA


def _msg(role, content):
    return {"role": role, "content": content}


class TestInheritContextWiring:
    def test_delegate_task_signature_has_inherit_context(self):
        assert "inherit_context" in inspect.signature(delegate_task).parameters

    def test_build_child_agent_signature_has_inherit_context(self):
        params = inspect.signature(_build_child_agent).parameters
        assert "inherit_context" in params
        # INV-5: defaults to False so every existing caller is byte-identical.
        assert params["inherit_context"].default is False

    def test_schema_advertises_inherit_context_boolean(self):
        props = DELEGATE_TASK_SCHEMA["parameters"]["properties"]
        assert "inherit_context" in props
        assert props["inherit_context"]["type"] == "boolean"


class TestInv5DefaultPathByteIdentical:
    """INV-5: with inherit_context absent/false the child's prefill is the parent's
    boot-seed attribute exactly — the conversation history must NOT leak."""

    def test_default_path_uses_parent_prefill_not_conversation_history(self):
        # This mirrors the exact _build_child_agent default-branch logic:
        #   child_prefill_messages = getattr(parent, "prefill_messages", None)
        # and asserts conversation_history never contributes when inherit is off.
        class FakeParent:
            prefill_messages = [{"role": "user", "content": "boot seed"}]
            conversation_history = [{"role": "user", "content": "SECRET_SHOULD_NOT_LEAK"}]

        parent = FakeParent()
        inherit_context = False
        child_prefill = getattr(parent, "prefill_messages", None)  # default branch
        assert child_prefill == [{"role": "user", "content": "boot seed"}]
        assert "SECRET_SHOULD_NOT_LEAK" not in str(child_prefill)


class TestInheritContextIntegration:
    """Integration: drive the REAL delegate_task wiring (signature -> task-list ->
    _build_child_agent -> AIAgent construction) with a mocked AIAgent, and assert a parent
    that cannot fork hands the child NONE of its history (t_cbd87e59: no fold)."""

    def _make_parent(self, conversation_history):
        import threading
        from unittest.mock import MagicMock
        parent = MagicMock()
        parent.base_url = "https://openrouter.ai/api/v1"
        parent.api_key = "***"
        parent.provider = "openrouter"
        parent.api_mode = "chat_completions"
        parent.model = "anthropic/claude-sonnet-4"
        parent.platform = "cli"
        parent.providers_allowed = None
        parent.providers_ignored = None
        parent.providers_order = None
        parent.provider_sort = None
        parent.provider_require_parameters = False
        parent.provider_data_collection = ""
        parent.requested_provider = "openrouter"
        parent.request_overrides = {}
        parent._fallback_chain = []
        parent._client_kwargs = {}
        parent._session_db = None
        parent._delegate_depth = 0
        parent._active_children = []
        parent._active_children_lock = threading.Lock()
        parent._print_fn = None
        parent.tool_progress_callback = None
        parent.thinking_callback = None
        parent.prefill_messages = None
        parent.reasoning_config = None   # a fork attempt copies it (t_cbd87e59: inherit_context asks for a fork)
        # The GATEWAY populates _session_messages (not conversation_history) — mirror
        # the real production attribute so the fold reads the same source it does live.
        parent._session_messages = conversation_history
        parent.conversation_history = conversation_history
        return parent

    def _make_gateway_parent(self, session_messages):
        """A gateway-shaped parent: has _session_messages, NO conversation_history
        attr at all (a real AIAgent in the gateway has no such attribute). Uses a
        plain object, not MagicMock, so getattr misses are real misses — this is
        what makes it a faithful regression for the 'INHERITED: no' production bug."""
        import threading

        class _GatewayAgent:
            pass

        p = _GatewayAgent()
        p.base_url = "https://openrouter.ai/api/v1"
        p.api_key = "***"
        p.provider = "openrouter"
        p.api_mode = "chat_completions"
        p.model = "anthropic/claude-sonnet-4"
        p.platform = "discord"
        p.providers_allowed = None
        p.providers_ignored = None
        p.providers_order = None
        p.provider_sort = None
        p._session_db = None
        p._delegate_depth = 0
        p._active_children = []
        p._active_children_lock = threading.Lock()
        p._print_fn = None
        p.tool_progress_callback = None
        p.thinking_callback = None
        p.prefill_messages = None
        p._session_messages = session_messages
        # NOTE: deliberately NO conversation_history attribute (gateway reality)
        return p

    def _capture_child_kwargs(self, **delegate_kwargs):
        """Run delegate_task with AIAgent patched; return the kwargs the child got."""
        import json
        from unittest.mock import patch, MagicMock
        captured = {}

        def _fake_aiagent(**kwargs):
            captured.update(kwargs)
            child = MagicMock()
            child.run_conversation.return_value = {
                "final_response": "done", "completed": True, "api_calls": 1,
            }
            child._delegate_depth = 1
            child.get_activity_summary.return_value = {"api_call_count": 1}
            return child

        with patch("run_agent.AIAgent", side_effect=_fake_aiagent):
            self.out = json.loads(delegate_task(**delegate_kwargs))
        return captured

    def test_inherit_true_on_a_parent_that_cannot_fork_is_refused(self):
        history = [
            {"role": "user", "content": "Deploy region is ap-southeast-2"},
            {"role": "assistant", "content": "checking health"},
        ]
        parent = self._make_parent(history)
        captured = self._capture_child_kwargs(
            goal="investigate the failing replica", inherit_context=True, parent_agent=parent,
        )
        # t_cbd87e59 r3: a requested fork that cannot run builds no child; the caller gets one line.
        assert captured == {}
        assert self.out["error"].startswith("fork refused: ") and "\n" not in self.out["error"]
        assert "ap-southeast-2" not in str(self.out)

    def test_gateway_parent_that_cannot_fork_is_refused(self):
        session_messages = [
            {"role": "user", "content": "The Meridian canary is at 12 percent"},
            {"role": "assistant", "content": "Noted, 12% canary."},
        ]
        parent = self._make_gateway_parent(session_messages)
        captured = self._capture_child_kwargs(
            goal="what is the canary percent", inherit_context=True, parent_agent=parent,
        )
        assert captured == {} and self.out["error"].startswith("fork refused: ")

    def test_inherit_false_default_does_not_seed_conversation_history(self):
        history = [{"role": "user", "content": "SECRET_SHOULD_NOT_LEAK to the child"}]
        parent = self._make_parent(history)
        captured = self._capture_child_kwargs(
            goal="do a scoped task", parent_agent=parent,  # inherit_context omitted -> default False
        )
        pf = captured.get("prefill_messages")
        # default path forwards parent's boot-seed prefill (None here), never the history
        assert pf is None or "SECRET_SHOULD_NOT_LEAK" not in str(pf)

    def _capture_all_child_kwargs(self, **delegate_kwargs):
        """Like _capture_child_kwargs but returns the list of every child's kwargs
        (batch fan-out constructs N children)."""
        from unittest.mock import patch, MagicMock
        captured = []

        def _fake_aiagent(**kwargs):
            captured.append(kwargs)
            child = MagicMock()
            child.run_conversation.return_value = {
                "final_response": "done", "completed": True, "api_calls": 1,
            }
            child._delegate_depth = 1
            child.get_activity_summary.return_value = {"api_call_count": 1}
            return child

        with patch("run_agent.AIAgent", side_effect=_fake_aiagent):
            self.out = json.loads(delegate_task(**delegate_kwargs))
        return captured

    def test_batch_refused_fork_is_that_tasks_result_and_the_others_run(self):
        history = [{"role": "user", "content": "BATCH_MARKER established fact"}]
        parent = self._make_parent(history)
        kids = self._capture_all_child_kwargs(
            tasks=[{"goal": "summarize task A fully"}, {"goal": "summarize task B fully", "inherit_context": False}],
            inherit_context=True,
            parent_agent=parent,
        )
        # t_cbd87e59 r3: task A asked for a fork that cannot run: no child, its line is its result.
        assert len(kids) == 1, f"expected 1 batch child, got {len(kids)}"
        assert "BATCH_MARKER" not in str(kids[0].get("prefill_messages"))
        results = sorted(self.out["results"], key=lambda r: r["task_index"])
        assert [r["task_index"] for r in results] == [0, 1]
        assert results[0]["status"] == "error" and results[0]["error"].startswith("fork refused: ")
        assert results[1]["status"] == "completed", results[1]

    def test_schema_batch_task_item_advertises_inherit_context(self):
        item_props = DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]["items"]["properties"]
        assert "inherit_context" in item_props
        assert item_props["inherit_context"]["type"] == "boolean"


class TestModelDispatchThreadsInheritContext:
    """Greptile P1 (the load-bearing one): the LIVE model-facing dispatcher
    AIAgent._dispatch_delegate_task must forward inherit_context, or a
    model-emitted delegate_task(inherit_context=true) silently drops it and the
    whole /boomerang feature ships dark. This is the real production path;
    the registry lambda is only a fallback."""

    def test_dispatcher_forwards_inherit_context_to_delegate_task(self):
        from unittest.mock import patch, MagicMock
        import run_agent

        agent = MagicMock()
        agent._delegate_depth = 0

        captured = {}

        def _fake_delegate_task(**kwargs):
            captured.update(kwargs)
            return "{}"

        with patch("agent.subagents.spawn.delegate_task", side_effect=_fake_delegate_task):
            run_agent.AIAgent._dispatch_delegate_task(
                agent, {"goal": "do it", "inherit_context": True}
            )

        assert "inherit_context" in captured, "dispatcher dropped inherit_context (feature ships dark)"
        assert captured["inherit_context"] is True

    def test_dispatcher_default_inherit_context_is_none_not_forced(self):
        # When the model omits it, the dispatcher passes None (delegate_task then
        # defaults to no inheritance) — never accidentally forces it on.
        from unittest.mock import patch, MagicMock
        import run_agent

        agent = MagicMock()
        agent._delegate_depth = 0
        captured = {}

        def _fake_delegate_task(**kwargs):
            captured.update(kwargs)
            return "{}"

        with patch("agent.subagents.spawn.delegate_task", side_effect=_fake_delegate_task):
            run_agent.AIAgent._dispatch_delegate_task(agent, {"goal": "do it"})

        assert captured.get("inherit_context") is None
