"""Reader agreement on authored, mixed and pre-stamp turns."""
import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

import hermes_undo
from agent import context_compressor as cc, title_generator
from agent.compaction_display import project_compaction_message_for_display
from agent.conversation_compression_scaffolding import is_user_role_scaffolding
from agent.native_compaction import prune_pre_checkpoint_items
from hermes_cli.cli_agent_setup_mixin import _collect_resume_entries
from hermes_cli.web_routers.sessions import _project_for_display
from persistence.sqlite.conversation._store.core import _is_background_review_harness_message
from session_rules import turns


@pytest.fixture(autouse=True)
def switch(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def set_mode(mode):
        (tmp_path / "config.yaml").write_text(f"records: {{message_origin: '{mode}'}}\n")

    set_mode("on")
    return set_mode


def row(text, origin, **extra):
    return dict(role="user", content=text, origin=origin, id=91) | extra


@pytest.mark.parametrize("human", [False, True])
def test_author_not_words(human):
    text = turns.LEGACY_SUMMARY_PREFIX + " literal" if human else "a new nudge"
    m = row(text, "human" if human else "continuation")
    assert turns._is_real_user_turn(m) is human
    assert turns._is_actionable_user_turn(m) is human
    assert (turns.user_originated_turn_view(m) is not None) is human
    assert cc.ContextCompressor._transcript_has_real_user_turn([m]) is human
    assert (text in cc._build_verbatim_user_section([m])) is human
    assert is_user_role_scaffolding(m) is not human
    assert title_generator._is_real_user_turn(m) is human
    assert (hermes_undo.plan_undo([m], 1)[0] == 91) is human
    assert (project_compaction_message_for_display(m) is not None) is human
    assert bool(_collect_resume_entries([m], {}, str)[0]) is human
    assert (_project_for_display([m])[0].get("display_kind") != "hidden") is human
    cp = {"type": "compaction", "encrypted_content": "checkpoint"}
    item = {"role": "user", "content": text}
    assert prune_pre_checkpoint_items([item, cp], item_sources=[m, None], retained_summary_token_budget=0) == (
        [cp, item] if human else [cp])


@pytest.mark.parametrize("layout", [None, [], [["summary", None, 999]], "absent"])
def test_broken_carrier_keeps_request(layout):
    head = turns.LEGACY_SUMMARY_PREFIX + " work\n" + turns._SUMMARY_END_MARKER
    m = row(head + "\n\nship it", "summary", display_metadata={"origin_spans": layout})
    if layout == "absent":
        m.pop("display_metadata")
        m.pop("origin")
    handoff, live = turns.split_user_originated_turn(m)
    assert live["content"] == "ship it" and handoff["content"] == head
    assert hermes_undo.plan_undo([m], 1) == (91, m, True)
    assert hermes_undo._prefill_from_tail(m) == "ship it"
    quoted = cc._build_verbatim_user_section([m])
    assert "ship it" in quoted and head.splitlines()[0] not in quoted


def test_parts_beat_stale_column():
    m = row("machine\n\nask", "continuation", display_metadata={
        "origin_spans": [["continuation", None, 7], [None, None, 3]]})
    assert turns.user_originated_turn_view(m)["content"] == "ask"
    assert hermes_undo._prefill_from_tail(m) == "ask"
    assert "machine" not in cc._build_verbatim_user_section([m])
    assert "ask" in cc._build_verbatim_user_section([m])
    assert _project_for_display([m])[0]["display_content"] == "ask"


def test_compact_and_rewind_broken_layout(tmp_path, monkeypatch):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from tests.agent.test_in_place_preflight_rewind import _aux_llm
    from tests.agent.test_split_turn_compaction import _make_compressor, _oversized_active_turn

    monkeypatch.setattr(cc, "call_llm", _aux_llm)
    head = turns.LEGACY_SUMMARY_PREFIX + " old work\n" + turns._SUMMARY_END_MARKER
    request = head + "\n\nplease ship it"
    history = _oversized_active_turn(request)
    history[3].update(origin="summary", display_metadata={"origin_spans": [["summary", None, 1]]})
    result = _make_compressor().compress(history, current_tokens=90_000, force=True)
    assert any("please ship it" in str(m.get("content")).rsplit(turns._SUMMARY_END_MARKER, 1)[-1]
               for m in result if m.get("role") == "user")
    store = open_persistence(profile_scope(home=tmp_path))
    db = hermes_undo.PersistenceUndoStore(store)
    try:
        seed_session(store, "broken", "cli")
        seed_messages(store, "broken", history[3])
        assert hermes_undo.undo("broken", 1, db=db)["prefill_text"] == "please ship it"
        assert [m["content"] for m in db.get_messages("broken")] == [head]
    finally:
        store.close()
        hermes_undo.clear_state("broken")


def test_persisted_title_and_literal_marker(monkeypatch):
    from unittest.mock import Mock

    db = Mock()
    monkeypatch.setattr(title_generator, "_kanban_task_title", lambda: None)
    monkeypatch.setattr(title_generator, "_auto_title_enabled", lambda: True)
    for m in [row("new prompt", "wake"), row(turns.LEGACY_SUMMARY_PREFIX + " literal", "human")]:
        title_generator.maybe_auto_title(db, "title", m["content"], [m], model_upgrade=False)
    db.set_auto_title.assert_called_once_with("title", m["content"], source="derived")
    pasted = row(turns.COMPRESSION_CONTINUATION_USER_CONTENT, "human")
    assert _project_for_display([pasted])[0].get("display_kind") != "hidden"


def test_old_reviews_keep_the_word_check():
    text = "Review the conversation above and update the skill library"
    assert _is_background_review_harness_message(row(text, None))
    assert not _is_background_review_harness_message(row(text, "human"))
    assert _is_background_review_harness_message(row("new prompt", "review"))


def test_shadow_once_without_text(switch, caplog):
    m = row("private wording", "wake", id=983455)
    switch("off")
    assert turns._is_real_user_turn(m) and not caplog.records
    switch("shadow")
    for _ in range(2):
        assert turns._is_real_user_turn(m)
    events = [r.message for r in caplog.records if "record_mismatch" in r.message]
    assert len(events) == 1 and "983455" in events[0] and "private" not in events[0]
    switch("on")
    assert not turns._is_real_user_turn(m)


READER_PATHS = (
    "session_rules/turns.py",
    "agent/conversation_compression_scaffolding.py",
    "agent/conversation_compression_reply_anchor.py",
    "agent/title_generator.py",
    "agent/micro_compaction.py",
    "agent/native_compaction.py",
    "agent/compaction_display.py",
    "hermes_cli/cli_agent_setup_mixin.py",
    "hermes_cli/cli_commands_mixin.py",
    "hermes_cli/web_routers/sessions.py",
    "hermes_undo.py",
    "persistence/sqlite/conversation/_store/core.py",
    "agent/context_compressor.py",
)


def test_unset_reader_imports_and_api_projection(tmp_path):
    # The API adapter imports the display fields lazily, only when projecting a row.
    home = tmp_path / "unset"
    home.mkdir()
    paths = (*READER_PATHS, "session_rules/origin.py", "hermes_cli/config_defaults.py",
             "hermes_cli/record_switch.py")
    modules = [path.removesuffix(".py").replace("/", ".") for path in paths]
    subprocess.run(
        [sys.executable, "-c", """
import importlib, sys
for name in sys.argv[1:]:
    importlib.import_module(name)
from gateway.platforms.api_server import _project_client_message
from hermes_cli.record_switch import active_mode
assert active_mode("message_origin") == "off"
row = {"role": "user", "content": "ship it"}
assert _project_client_message(row) == row
""", *modules],
        cwd=Path(__file__).resolve().parents[2], env={**os.environ, "HERMES_HOME": str(home)},
        stdin=subprocess.DEVNULL, check=True, timeout=60,
    )


def test_no_reader_uses_the_column_instead_of_the_parts():
    root = Path(__file__).resolve().parents[2]
    for path in READER_PATHS:
        tree = ast.parse((root / path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "record_absorbed_message":
                node.body = []  # producer: clears a stamp on a fold
        for node in ast.walk(tree):
            key = None
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                key = node.slice
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                key = node.args[0]
            assert getattr(key, "value", None) != "origin" and getattr(key, "id", None) != "ORIGIN", (path, node)
            assert not (isinstance(node, ast.Attribute) and node.attr == "origin" and isinstance(node.ctx, ast.Load)), path