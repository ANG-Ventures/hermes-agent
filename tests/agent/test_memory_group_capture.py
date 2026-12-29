"""``group_sessions.memory_capture: false`` keeps what is said in a group chat from the memory provider."""
import pytest

from agent.memory_manager import MemoryManager
from agent.memory_provider import MemoryProvider
from agent.secret_scope import reset_secret_scope, set_secret_scope
from hermes_constants import get_hermes_home

OFF = "group_sessions:\n  memory_capture: false\n"
KEEPS = ["sync_turn", "delegation", "pre_compress", "session_end"]


class _KeepsAll(MemoryProvider):
    def __init__(self):
        self.seen = []

    @property
    def name(self):
        return "keeps-all"

    def initialize(self, session_id="", **kw): pass
    def is_available(self): return True
    def get_tool_schemas(self): return []
    def prefetch(self, query, *, session_id=""): return "a saved fact"
    def sync_turn(self, user_content, assistant_content, *, session_id="", **kw): self.seen.append("sync_turn")
    def on_session_end(self, messages): self.seen.append("session_end")
    def on_delegation(self, task, result, **kw): self.seen.append("delegation")
    def on_pre_compress(self, messages): self.seen.append("pre_compress"); return ""


def _chat(chat_type):
    manager, provider = MemoryManager(), _KeepsAll()
    manager.add_provider(provider)
    manager.initialize_all("s1", platform="slack", chat_type=chat_type)
    return manager, provider


def _handed_over(manager, provider):
    provider.seen.clear()
    turn = [{"role": "user", "content": "the parrot is green"}, {"role": "assistant", "content": "noted"}]
    manager.sync_all("the parrot is green", "noted", session_id="s1", messages=turn)
    manager.flush_pending(timeout=5.0)
    manager.on_delegation("count parrots", "two")
    manager.on_pre_compress(turn)
    manager.on_session_end(turn)
    return provider.seen


def _config(text):
    (get_hermes_home() / "config.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("config, chat_type, kept", [
    ("", "group", KEEPS),  # default: today's behaviour
    (OFF, "group", []),
    (OFF, "channel", []),
    (OFF, "thread", []),
    (OFF, "dm", KEEPS),
    (OFF, None, KEEPS),  # CLI, Desktop, cron
    (OFF + "  recall_operators: [unterminated\n", "group", []),  # an unreadable config does not reopen capture
])
def test_which_chats_reach_the_provider(config, chat_type, kept):
    _config(config)
    assert _handed_over(*_chat(chat_type)) == kept


def test_the_switch_reaches_a_running_chat_and_leaves_recall_on():
    manager, provider = _chat("group")
    assert _handed_over(manager, provider) == KEEPS
    _config(OFF)
    assert _handed_over(manager, provider) == []
    assert "a saved fact" in manager.prefetch_all("parrot", session_id="s1")


def test_the_switch_is_read_from_the_profile_the_provider_belongs_to(tmp_path):
    """A caller may name its profile by secret scope alone; the process's own config, capture on, does not decide."""
    (tmp_path / "config.yaml").write_text(OFF, encoding="utf-8")
    _config("")
    manager, provider = MemoryManager(), _KeepsAll()
    manager.add_provider(provider)
    manager.initialize_all("s1", platform="slack", chat_type="group", hermes_home=str(tmp_path))
    token = set_secret_scope({}, profile_home=str(tmp_path))
    try:
        assert _handed_over(manager, provider) == []
    finally:
        reset_secret_scope(token)


def test_a_required_compaction_checkpoint_is_still_written():
    _config(OFF)
    manager, provider = _chat("group")
    provider.pre_compress_checkpoint_api_version = 2
    manager.on_pre_compress([{"role": "user", "content": "x"}], require_checkpoint=True)
    assert provider.seen == ["pre_compress"]
