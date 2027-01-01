"""Reader agreement on authored, mixed and pre-stamp turns."""
import ast
import os
import subprocess
import sys
from contextlib import contextmanager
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
    text = "ship the parser" if human else "a new nudge"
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
    for m in [row("new prompt", "wake"), row("ship the parser", "human")]:
        title_generator.maybe_auto_title(db, "title", m["content"], [m], model_upgrade=False)
    db.set_auto_title.assert_called_once_with("title", m["content"], source="derived")



def test_a_human_stamp_on_a_harness_opening_is_read_by_its_words():
    """Until t_724da288 ``human`` was the default for an event nobody flagged, a re-sent wake among them."""
    for text in ("[IMPORTANT: Background process done]", turns.COMPRESSION_CONTINUATION_USER_CONTENT):
        plain = row(text, None)
        for reads in (turns._is_real_user_turn, title_generator._is_real_user_turn, is_user_role_scaffolding):
            assert reads(row(text, "human")) == reads(plain), (text, reads)


@pytest.mark.parametrize("origin", ["client", "branch_task", "cron", None])
def test_a_sessions_own_request_stays_its_request(origin):
    """An API session, a child run, a cron job and a bot's chat (no origin): the readers that anchor a task find it."""
    m = row("compile the parser", origin)
    assert turns._is_real_user_turn(m) and turns._is_actionable_user_turn(m)
    assert cc.ContextCompressor._transcript_has_real_user_turn([m])
    assert "compile the parser" in cc._build_verbatim_user_section([m])
    assert title_generator._is_real_user_turn(m)
    assert cc.ContextCompressor._find_inflight_user_task([m]) is m
    assert project_compaction_message_for_display(m) is not None
    assert _project_for_display([m])[0].get("display_kind") != "hidden"


@pytest.mark.parametrize("origin", ["client", "branch_task", "cron"])
def test_a_sessions_own_request_survives_compaction(origin, monkeypatch):
    from tests.agent.test_in_place_preflight_rewind import _aux_llm
    from tests.agent.test_split_turn_compaction import _make_compressor, _oversized_active_turn

    monkeypatch.setattr(cc, "call_llm", _aux_llm)
    history = _oversized_active_turn("compile the parser")
    history[3].update(origin=origin)
    result = _make_compressor().compress(history, current_tokens=90_000, force=True)
    assert any("compile the parser" in str(m.get("content")).rsplit(turns._SUMMARY_END_MARKER, 1)[-1]
               for m in result if m.get("role") == "user")


def test_a_refused_ask_in_a_stamped_carrier_is_shown():
    from agent.turn_failure_copy import CONTENT_REFUSED_DISPLAY_KIND

    head = turns.LEGACY_SUMMARY_PREFIX + " work\n" + turns._SUMMARY_END_MARKER
    m = row(head + "\n\nship it", "summary", display_kind=CONTENT_REFUSED_DISPLAY_KIND)
    plain = {k: v for k, v in m.items() if k != "origin"}
    shown = project_compaction_message_for_display(m)
    assert shown is not None and shown["content"] == project_compaction_message_for_display(plain)["content"]


def test_a_stripped_carrier_says_who_wrote_the_rest():
    head = turns.LEGACY_SUMMARY_PREFIX + " work\n" + turns._SUMMARY_END_MARKER
    m = row(head + "\n\nship it", "summary", display_metadata={
        "reactions": 1, "origin_spans": [["summary", None, len(head)], ["human", None, 7]]})
    rest = turns._strip_context_summary_handoff_message(m)
    assert rest["content"] == "ship it" and rest["origin"] == "human"
    assert rest["display_metadata"] == {"reactions": 1}
    assert turns._is_real_user_turn(rest) and m["origin"] == "summary"


def test_a_stale_human_stamp_does_not_make_the_handoff_the_ask():
    content = turns.LEGACY_SUMMARY_PREFIX + " old work\n" + turns._SUMMARY_END_MARKER + "\n\nship it"
    handoff, live = turns.split_user_originated_turn(row(content, "human"))
    assert live["content"] == "ship it" and "old work" in handoff["content"]


@pytest.mark.parametrize("backend", [None, "codex_backend"])
@pytest.mark.parametrize("fold", [False, True])
def test_the_wire_path_drops_what_the_direct_path_drops(backend, fold):
    """The request is built from copies without the stored fields; the prune still has to know who wrote each row."""
    import json
    from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users
    from agent.codex_responses_adapter import _chat_messages_to_responses_input
    from agent.turn_context import build_api_messages
    from tests.agent.test_api_content_row_addressed_backfill import TestMidTurnCompactionWireBackfill as Rig

    done = {"role": "assistant", "content": "ok", "codex_reasoning_items": [
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "checkpoint"}]}
    spans = [["summary", None, 4], ["wake", None, 6], ["human", None, 6, 1]]
    rows = [row("memo\n\nreport\nfix it", None, display_metadata={"origin_spans": spans}),
            row("a new nudge", "continuation"), row("old row", None), row("ship it", "human"), done, row("next", "human")]
    agent = Rig._send_agent()
    agent.api_mode = "codex_responses"
    copies, _ = build_api_messages(agent, rows, current_turn_user_idx=5, ext_prefetch_cache="", plugin_user_context="",
                                   active_system_prompt="")
    assert not {"origin", "display_metadata"} & {key for m in copies for key in m}
    if fold:
        copies = drop_thinking_only_and_merge_users(copies)
        assert len(copies) == 3
    items = _chat_messages_to_responses_input(copies, native_compaction_eligible=True, current_issuer_kind=backend)
    sent = [i["content"] for i in items if i.get("role") == "user"]
    if backend:  # it refuses a message whose content is a plain string
        assert all(part["type"] == "input_text" for content in sent for part in content)
        sent = ["".join(part["text"] for part in content) for content in sent]
    assert "\n\n".join(sorted(sent[:-1], key=lambda text: text != "memo")) == "memo\n\nfix it\n\nold row\n\nship it", items
    assert sent[-1] == "next"
    assert "_request_author" not in json.dumps(items)


_SENT = "Source: return 42\n\nfix it\n\n(log attached)"
_HANDOFF = turns.LEGACY_SUMMARY_PREFIX + " work\n" + turns._SUMMARY_END_MARKER
_TAIL = (turns._MERGED_PRIOR_CONTEXT_HEADER + "\nfix it\n\n" + turns._MERGED_SUMMARY_DELIMITER + "\n\n" + _HANDOFF)
_JOINED = {"origin_spans": [["wake", None, 6], ["human", None, 6]]}


@pytest.mark.parametrize("fold", [False, True])
@pytest.mark.parametrize("rows, kept", [
    # The stored text is what the transcript shows; ``api_content`` is what the model was sent.
    ([row("nudge", "continuation"), row("fix it", "human", api_content=_SENT)], [_SENT]),
    ([row("report\n\nfix it", None, api_content="report\n\nfix it\n\n(log attached)", display_metadata=_JOINED)],
     ["fix it\n\n(log attached)"]),
    ([row("nudge", "continuation", api_content="nudge\n\n(recalled)"), row("fix it", "human")], ["fix it"]),
    ([row("a\n\nb", None, api_content="a\n\nb\n\n(recalled)", display_metadata={
        "origin_spans": [["wake", None, 1], ["continuation", None, 1]]}), row("fix it", "human")], ["fix it"]),
    # Parts the sent text no longer shows: the whole of it stays.
    ([row("report\n\nfix it", None, api_content="rewritten", display_metadata=_JOINED)], ["rewritten"]),
    # A session's own request is kept alone, so it is kept beside a person's too.
    ([row("check the backup", "cron"), row("nudge", "wake"), row("verify the restore", "human")],
     ["check the backup", "verify the restore"]),
    ([row("do the task", "branch_task", api_content="do the task\n\n(recalled)"), row("also this", "human")],
     ["do the task\n\n(recalled)", "also this"]),
    # Text of unknown origin around the session's own request does not replace it.
    ([row("meta\n\ncheck backup", None, display_metadata={"origin_spans": [[None, None, 4], ["cron", None, 12]]})],
     ["meta\n\ncheck backup"]),
    ([row("meta\n\ncheck backup", None, api_content="meta\n\ncheck backup\n\n(recalled)", display_metadata={
        "origin_spans": [[None, None, 4], ["cron", None, 12]]}), row("nudge", "wake")],
     ["meta\n\ncheck backup\n\n(recalled)"]),
    # No layout: the handoff's own end marker splits it, in the text that was sent.
    ([row(_HANDOFF + "\n\nship it", "human", api_content=_HANDOFF + "\n\nship it\n\nSource: return 42")],
     ["ship it\n\nSource: return 42", _HANDOFF]),
    # The older form has the request before the summary; the context is still sent behind the summary.
    ([row(_TAIL, "human", api_content=_TAIL + "\n\nSource: return 42")], ["fix it\n\nSource: return 42", _HANDOFF]),
    ([row(_TAIL, None, api_content=_TAIL + "\n\nSource: return 42")], ["fix it\n\nSource: return 42", _HANDOFF]),
    ([row(_TAIL, "human", absorbed_message_uids=["a"], api_content=_TAIL + "\n\nSource: return 42")],
     ["fix it\n\nSource: return 42", _HANDOFF]),
    # The context can also be in the stored text.
    ([row(_TAIL + "\n\nSource: return 42", "human")], ["fix it\n\nSource: return 42", _HANDOFF]),
    ([row(_TAIL + "\n\nSource: return 42", None)], ["fix it\n\nSource: return 42", _HANDOFF]),
    # A folded wake in front does not hide the handoff.
    ([row("notice", "wake"), row(_HANDOFF + "\n\nship it", "human",
                                 api_content=_HANDOFF + "\n\nship it\n\nSource: return 42")],
     ["ship it\n\nSource: return 42", _HANDOFF]),
    ([row("notice", "wake"), row(_TAIL, "human", api_content=_TAIL + "\n\nSource: return 42")],
     ["fix it\n\nSource: return 42", _HANDOFF]),
])
def test_the_prune_keeps_a_request_as_it_was_sent(rows, kept, fold):
    from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users
    from agent.codex_responses_adapter import _chat_messages_to_responses_input
    from agent.turn_context import build_api_messages
    from tests.agent.test_api_content_row_addressed_backfill import TestMidTurnCompactionWireBackfill as Rig

    done = {"role": "assistant", "content": "ok", "codex_reasoning_items": [
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "checkpoint"}]}
    agent = Rig._send_agent()
    agent.api_mode = "codex_responses"
    copies, _ = build_api_messages(agent, [*rows, done, row("next", "human")], current_turn_user_idx=len(rows) + 1,
                                   ext_prefetch_cache="", plugin_user_context="", active_system_prompt="")
    if fold:
        copies = drop_thinking_only_and_merge_users(copies)
    items = _chat_messages_to_responses_input(copies, native_compaction_eligible=True)
    sent = [i["content"] for i in items if i.get("role") == "user"]
    assert "\n\n".join(sent) == "\n\n".join([*kept, "next"])


@pytest.mark.parametrize("sent_text", [
    _HANDOFF + "\n\n\n\n  ship it\n", "\n" + _TAIL + "\n", _TAIL.replace("\nfix it\n\n", "\n\n\nfix it\n\n\n\n") + "\n\n\nmore",
    _HANDOFF + "ship it"])
def test_a_carriers_parts_tile_its_text(sent_text):
    from session_rules import origin

    parts = origin.author_parts(row(sent_text, "human"))
    assert origin.join_parts(parts) == sent_text
    record = {"content": sent_text, "display_metadata": {"origin_spans": origin.span_list(parts)}}
    assert origin.parts_of(record) == parts
    asks = [part.text.strip() for part in parts if part.origin is None]
    assert asks[0] in ("ship it", "fix it") and "summary" in {part.origin for part in parts}


@pytest.mark.parametrize("wake, human", [("wake", "human"), (None, None)])
def test_a_small_user_budget_keeps_the_ask_behind_a_folded_wake(wake, human):
    """The summary has its own budget: its words must not use up the request's."""
    from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users
    from agent.message_metadata import attach_author

    handoff = _HANDOFF.replace(" work", " work" * 500)
    rows = [row("notice", wake), row(handoff + "\n\nship it", human)]
    copies = [{"role": "user", "content": m["content"]} for m in rows]
    for copied, m in zip(copies, rows):
        attach_author(copied, m)
    copies[1]["content"] += "\n\nSource: return 42"
    folded, = drop_thinking_only_and_merge_users(copies)
    cp = {"type": "compaction", "encrypted_content": "checkpoint"}
    out = prune_pre_checkpoint_items([{"role": "user", "content": folded["content"]}, cp], item_sources=[folded, None],
                                     retained_user_token_budget=32)
    asks = ["notice", "ship it\n\nSource: return 42"] if wake is None else ["ship it\n\nSource: return 42"]
    assert [i.get("content") for i in out[1:]] == ["\n\n".join(asks), handoff]


@pytest.mark.parametrize("origin", [None, "summary"])
@pytest.mark.parametrize("fold", [False, True])
def test_context_sent_with_a_bare_handoff_is_not_a_request(origin, fold):
    """Whether a row holds a request is read from what was stored, not from what the host sent with it."""
    from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users
    from agent.message_metadata import attach_author

    rows = [row("fix the parser", None), row(_HANDOFF, origin)]
    copies = [{"role": "user", "content": m["content"]} for m in rows]
    for copied, m in zip(copies, rows):
        attach_author(copied, m)
    copies[1]["content"] += "\n\n" + "recalled context " * 500
    if fold:
        copies = drop_thinking_only_and_merge_users(copies)
    cp = {"type": "compaction", "encrypted_content": "checkpoint"}
    out = prune_pre_checkpoint_items([*({"role": "user", "content": c["content"]} for c in copies), cp],
                                     item_sources=[*copies, None], retained_user_token_budget=32)
    texts = [i["content"] for i in out[1:]]
    assert "fix the parser" in texts, texts
    assert [text[:len(_HANDOFF)] for text in texts if text != "fix the parser"] == [_HANDOFF]


def test_an_ask_behind_a_tool_output_is_kept():
    m = row("memo\n\nship it", None, display_metadata={"origin_spans": [["summary", None, 4], ["human", None, 7]]})
    cp = {"type": "compaction", "encrypted_content": "checkpoint"}
    out = prune_pre_checkpoint_items(
        [{"type": "function_call_output", "call_id": "c", "output": "memo\n\nship it"}, cp], item_sources=[m, None])
    assert {"type": "message", "role": "user", "content": "ship it"} in out
    assert any(i.get("content") == "memo" for i in out)


def test_the_mismatch_log_is_capped(switch, monkeypatch, caplog):
    from session_rules import origin

    switch("shadow")
    monkeypatch.setattr(origin, "_seen", set())
    monkeypatch.setattr(origin, "SEEN_MAX", 3)
    for i in range(9):
        assert turns._is_real_user_turn(row("nudge", "wake", id=i))
    assert len(origin._seen) == 3
    assert sum("reader=" in r.message for r in caplog.records) == 3


def _mismatches(caplog):
    return [r.message for r in caplog.records if "record_mismatch name=message_origin reader=" in r.message]


def test_a_mismatch_line_names_the_session_and_the_row(switch, monkeypatch, caplog):
    from hermes_logging import session_context_handback, set_session_context
    from session_rules import origin

    switch("shadow")
    monkeypatch.setattr(origin, "_seen", set())
    stored, fresh = row("nudge", "wake", id=7, message_uid="u7"), row("memo", "wake", id=None)
    with origin.reading([row("hi", "human"), stored, fresh], "chat"):
        origin.user_indices([stored, fresh])
        turns._is_real_user_turn(fresh)
    with session_context_handback():
        set_session_context("turn")
        turns._is_real_user_turn(stored)
        turns._is_real_user_turn({**fresh})  # a copy: its place is not known
    assert [line.split("reader=")[1].split(" old=")[0] for line in _mismatches(caplog)] == [
        "split session=chat id=u7 origin=wake", "split session=chat id=row:2/2 origin=wake",
        "real session=chat id=row:3/3 origin=wake", "real session=turn id=u7 origin=wake",
        "real session=turn id=- origin=wake"]


def test_a_compactions_new_summary_is_named_in_the_mismatch_log(switch, monkeypatch, caplog, tmp_path):
    """An engine's own summary wording is a person's to the old readers, and the row has no id until the commit."""
    from agent.conversation_compression import compress_context
    from run_agent import AIAgent
    from session_rules import origin

    chat = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(8)]
    store = _store_chat(tmp_path, "chat", *chat)
    try:
        agent = AIAgent(api_key="k", base_url="https://openrouter.ai/api/v1", model="test/model", quiet_mode=True,
                        persistence=store, session_id="chat", skip_context_files=True, skip_memory=True)
        agent.context_compressor.compress = lambda messages, **_kw: [
            {"role": "user", "content": "Earlier: the parser shipped", "origin": "summary"},
            {"role": "assistant", "content": "msg 7"}]
        switch("shadow")
        monkeypatch.setattr(origin, "_seen", set())
        compress_context(agent, chat, approx_tokens=100_000, system_message="sys")
    finally:
        store.close()
    lines = _mismatches(caplog)
    assert any("id=row:1/" in line for line in lines), lines
    assert all("session=chat " in line and "id=- " not in line and "origin=summary" in line for line in lines), lines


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

@pytest.fixture
def lookups(monkeypatch):
    """Every read of the switch from here on."""
    from session_rules import origin
    seen, real = [], origin._mode
    monkeypatch.setattr(origin, "_mode", lambda *args: seen.append(args) or real(*args))
    return seen


def _chat(count):
    return [dict(role="user", content=f"question {i}", origin="human", id=i, _row_id=i, row_id=i)
            if i % 2 else dict(role="assistant", content=f"answer {i}", id=i, _row_id=i) for i in range(1, count + 1)]


def _scan_cli_backtrack(rows):
    from types import SimpleNamespace
    from hermes_cli.cli_backtrack import CLIBacktrackMixin
    return CLIBacktrackMixin._backtrack_prompts(SimpleNamespace(
        conversation_history=rows, _undo_content_to_text=str))


def _scan_title(rows):
    from unittest.mock import Mock
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(title_generator, "_has_upgraded_title", lambda *a, **k: True)
        return title_generator.maybe_auto_title(Mock(), "s", "text", rows)


def _scans():
    from hermes_cli.cli_session_mixin import _user_turn_indices
    from hermes_cli.gateway_chat_commands import _user_turns
    from persistence.sqlite.conversation._store.core import _strip_background_review_harness
    from persistence.sqlite.conversation._store.rewind import _user_indices
    from tui_gateway import server
    return {
        "tui resume": server._history_to_messages,
        "cli resume": lambda rows: _collect_resume_entries(rows, {}, str),
        "undo plan": lambda rows: hermes_undo.plan_undo(rows, 3),
        "tui rewind": server._history_user_indices,
        "tui undo": lambda rows: server._user_turn_indices({"history": rows}),
        "store rewind": _user_indices,
        "cli undo": _user_turn_indices,
        "cli backtrack": _scan_cli_backtrack,
        "gateway chat undo": lambda rows: _user_turns({"messages": rows}),
        "stored review prompts": _strip_background_review_harness,
        "title": _scan_title,
        "web page": _project_for_display,
    }


@pytest.mark.parametrize("mode", ["off", "on"])
def test_whole_history_scan_reads_the_switch_at_most_twice(switch, lookups, mode):
    switch(mode)
    for name, scan in _scans().items():
        lookups.clear()
        scan(_chat(200))
        assert 1 <= len(lookups) <= 2, (name, len(lookups))


def _store_chat(home, sid, *rows):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    store = open_persistence(profile_scope(home=home), eager=True)
    seed_session(store, sid, "desktop")
    seed_messages(store, sid, *rows)
    return store


@contextmanager
def _open_chat(monkeypatch, tmp_path, store, sid, **params):
    """``session.resume`` through the server; the chat stays live inside the block."""
    from tui_gateway import server
    monkeypatch.setattr(server, "_get_db", lambda: store)
    for name in ("_enable_gateway_prompts", "_schedule_session_cap_enforcement", "_maybe_schedule_auto_continue",
                 "_start_agent_build", "_emit"):
        monkeypatch.setattr(server, name, lambda *a, **k: None)
    monkeypatch.setattr(server, "_default_session_cwd", lambda: str(tmp_path))
    reply = server.handle_request({"id": "1", "method": "session.resume",
                                   "params": {"session_id": sid, "source": "desktop", **params}})
    assert "error" not in reply, reply
    try:
        yield reply["result"]
    finally:
        server._sessions.pop(reply["result"]["session_id"], None)


def _resume(*args, **params):
    with _open_chat(*args, **params) as result:
        return result["messages"]


def test_session_resume_lookups_do_not_grow_with_the_chat(switch, lookups, monkeypatch, tmp_path):
    switch("off")
    counts = []
    for size in (20, 200):
        rows = [{k: m[k] for k in ("role", "content", "origin") if k in m} for m in _chat(size)]
        store = _store_chat(tmp_path, f"chat{size}", *rows)
        try:
            lookups.clear()
            assert len(_resume(monkeypatch, tmp_path, store, f"chat{size}")) == size
            counts.append(len(lookups))
        finally:
            store.close()
    assert counts[0] == counts[1] <= 8, counts


def test_api_page_reads_the_switch_once(switch, lookups, tmp_path):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.platforms.api_server_store import read_session_messages_response

    switch("off")
    page = SimpleNamespace(rows=[SimpleNamespace(as_wire_row=lambda m=m: m) for m in _chat(200)],
                           has_more=False, next_cursor=None)
    store = Mock()
    store.aio.lineage.resolve_resume_target = AsyncMock(return_value="s")
    store.aio.messages.read_transcript_page = AsyncMock(return_value=page)
    adapter = SimpleNamespace(
        _get_existing_session_or_404=AsyncMock(return_value=({}, None)), _ensure_store_async=AsyncMock(),
        _store_beside=lambda _db: store, _message_response=APIServerAdapter._message_response)
    lookups.clear()
    body = asyncio.run(read_session_messages_response(
        adapter, SimpleNamespace(match_info={"session_id": "s"}, query={}),
        coerce_bool=lambda value, default: default, error_response=Mock(), json_response=lambda body: body))
    assert len(body["data"]) == 200 and len(lookups) == 1


def test_a_scan_inside_a_named_profiles_read_keeps_its_switch(switch, tmp_path):
    from session_rules.origin import reader_batch, user_indices
    switch("off")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "config.yaml").write_text("records: {message_origin: 'on'}\n")
    rows = [row("a new nudge", "continuation")]
    with reader_batch(tmp_path / "work"):
        assert user_indices(rows) == []
    assert user_indices(rows) == [0]


@pytest.fixture(params=[("on", "off"), ("off", "on")], ids="-".join)
def work(request, switch, monkeypatch, tmp_path):
    """The home of profile ``work``, whose switch is the opposite of the server's, and whether it is on."""
    server_mode, work_mode = request.param
    monkeypatch.setattr(Path, "home", lambda: tmp_path.parent)
    home = tmp_path / "profiles" / "work"
    home.mkdir(parents=True)
    switch(server_mode)
    (home / "config.yaml").write_text(f"records: {{message_origin: '{work_mode}'}}\n")
    return home, work_mode == "on"


def test_named_profile_transcript_follows_its_own_switch(work, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from hermes_cli import web_server

    work, hidden = work
    # A nudge alone, and a joined row whose parts only the stored layout tells apart.
    joined = dict(role="user", content="nudge\n\nmore", origin="continuation",
                  display_metadata={"origin_spans": [["continuation", None, 5], ["wake", None, 4]]})
    store = _store_chat(work, "wk", dict(role="user", content="a new nudge", origin="continuation"),
                        dict(role="assistant", content="ok"), joined)
    try:
        client = TestClient(web_server.app, base_url="http://127.0.0.1:9119", client=("127.0.0.1", 5000))
        client.headers["X-Hermes-Session-Token"] = web_server._SESSION_TOKEN

        def get(path):
            reply = client.get(f"/api/sessions/wk/{path}?profile=work")
            assert reply.status_code == 200, reply.text
            return reply.json()

        rows = get("messages")["messages"]
        assert [m.get("display_kind") == "hidden" for m in rows] == [hidden, False, hidden]
        assert (get(f"messages/{rows[0]['id']}")["message"].get("display_kind") == "hidden") is hidden
        # The timeline offers a jump to the rows the transcript shows, and to no other.
        assert [e["preview"] for e in get("timeline")["entries"]] == ([] if hidden else ["a new nudge", "nudge more"])
        around = client.get(f"/api/sessions/wk/messages/around?profile=work&row_id={rows[0]['id']}")
        assert around.status_code == (404 if hidden else 200)
        shown = _resume(monkeypatch, tmp_path, store, "wk", profile="work")
        assert [m["text"] for m in shown] == (["ok"] if hidden else ["a new nudge", "ok", "nudge\n\nmore"])
    finally:
        store.close()


@pytest.mark.parametrize("origin", ["human", None])
def test_timeline_lists_a_joined_request_that_quotes_a_handoff(tmp_path, origin):
    """The shown text no longer fits the stored layout: the layout says who wrote it, not the words left."""
    quote = turns.LEGACY_SUMMARY_PREFIX + " what is this?"
    joined = dict(role="user", content="nudge\n\n" + quote, origin="continuation",
                  display_metadata={"origin_spans": [["continuation", None, 5], [origin, None, len(quote)]]})
    assert _project_for_display([joined])[0]["display_content"] == quote
    store = _store_chat(tmp_path, "s", joined, dict(role="assistant", content="ok"))
    try:
        (entry,) = store.messages.read_session_timeline("s").entries
        assert quote.startswith(entry.preview.rstrip("…"))
        assert store.messages.read_prompt_page("s", entry.row_id).returned == 2
    finally:
        store.close()


def _call(method, **params):
    from tui_gateway import server
    reply = server.handle_request({"id": "2", "method": method, "params": params})
    assert "error" not in reply, reply
    return reply["result"]


def test_named_profile_warm_chat_follows_its_own_switch(work, monkeypatch, tmp_path):
    """Reopening a chat that is still live, and its history, read the store as the first open did."""
    work, on = work
    store = _store_chat(work, "wk", dict(role="user", content="question", origin="human"),
                        dict(role="assistant", content="answer"),
                        dict(role="user", content="look back", origin="review"), dict(role="assistant", content="noted"))
    expected = ["question", "answer"] + ([] if on else ["look back", "noted"])
    try:
        with _open_chat(monkeypatch, tmp_path, store, "wk", profile="work") as first:
            sid = first["session_id"]
            again = _call("session.resume", session_id="wk", profile="work", source="desktop")
            assert again["session_id"] == sid
            for reply in (first, again, _call("session.history", session_id=sid)):
                assert [m["text"] for m in reply["messages"]] == expected
    finally:
        store.close()


def _nudged(work):
    return _store_chat(work, "wk", dict(role="user", content="question", origin="human"),
                       dict(role="assistant", content="answer"),
                       dict(role="user", content="a new nudge", origin="continuation"),
                       dict(role="assistant", content="more"))


def test_named_profile_edit_targets_a_turn_of_its_own_switch(work, monkeypatch, tmp_path):
    from tui_gateway import server
    work, on = work
    store = _nudged(work)
    try:
        with _open_chat(monkeypatch, tmp_path, store, "wk", profile="work") as chat:
            sid = chat["session_id"]
            session = server._sessions[sid]
            nudge = session["history"][2]["_row_id"]
            refused, _ = server._lock_in_submit_turn(
                "3", sid, session, "edited", {"truncate_before_row_id": nudge, "confirm_truncate": True},
                True, None, None, None)
            assert bool(refused) is on, refused  # with the switch on the nudge is no turn to edit
            assert len(session["history"]) == (4 if on else 2)
    finally:
        store.close()


def test_named_profile_rollback_rewinds_a_turn_of_its_own_switch(work, monkeypatch, tmp_path):
    from unittest.mock import Mock
    from tui_gateway import server
    work, on = work
    store = _nudged(work)
    manager = Mock(**{"restore.return_value": {"success": True}})
    monkeypatch.setattr(server, "_with_checkpoints", lambda session, go: go(manager, str(tmp_path)))
    monkeypatch.setattr(server, "_container_checkpoint_refusal", lambda *a: None)
    monkeypatch.setattr(server, "_resolve_checkpoint_hash", lambda mgr, cwd, target: target)
    monkeypatch.setattr("agent.checkpoints.undo_hint.checkpoint_taken_at", lambda *a: None)
    monkeypatch.setattr("agent.checkpoints.undo_hint.rollback_rewinds_newest_turn", lambda *a: True)
    try:
        with _open_chat(monkeypatch, tmp_path, store, "wk", profile="work") as chat:
            monkeypatch.setattr(server, "_wait_agent", lambda *a, **k: None)
            result = _call("rollback.restore", session_id=chat["session_id"], hash="abc")
            assert result["history_removed"] == (4 if on else 2)
    finally:
        store.close()
