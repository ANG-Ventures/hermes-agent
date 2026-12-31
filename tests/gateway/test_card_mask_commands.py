"""What a slash command stores or sends of its arguments, what an adapter writes to its log, and what a received file is
called in the platform cache (t_ab3daecb): no card number with ``security.mask_card_numbers_user_messages`` on, and
every byte as before with it off."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway import inbound_record
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import cache_document_from_bytes, get_document_cache_dir
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from persistence_assembly import close_stores_under
from tests.agent.test_redact_cards import VISA
from tests.gateway.test_card_mask_doors import CARD, HIDDEN
from tests.gateway.test_card_mask_stores import LAST, ON_OFF, _setting, _whatsapp

BOTH = pytest.mark.parametrize("masking", [True, False])


def _on_disk(folder) -> bool:
    """Whether any file under *folder* holds the number, or is named with it."""
    files = [path for path in Path(folder).rglob("*") if path.is_file()]
    assert files
    return any(VISA in path.name or VISA.encode() in path.read_bytes() for path in files)


@pytest.fixture
def home():
    path = Path(os.environ["HERMES_HOME"])
    yield path
    close_stores_under(path)


# -- the arguments of a command from a chat -------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/goal pay {}", "/loop 30m check {}", '/kanban --board default create "pay {}" --assignee none'])
@ON_OFF
async def test_a_command_stores_no_number(tmp_path, monkeypatch, home, masking, command):
    with _whatsapp(tmp_path, monkeypatch) as (runner, message), _setting(masking):
        await runner.async_session_store.get_or_create_session(message("hi").source)
        reply = await runner._handle_message(message(command.format(VISA)))
    assert reply and _on_disk(home) is not bool(masking), reply


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["btw", "refine", "review", "bg", "plan", "learn"])
@BOTH
async def test_a_command_sends_no_number(tmp_path, monkeypatch, home, masking, command):
    """What the model that serves the command is given."""
    sent = []
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    agent = SimpleNamespace(_session_messages=history, valid_tool_names=set(),
                            _spawn_background_review=lambda **kw: sent.append(kw["focus"]))
    with _whatsapp(tmp_path, monkeypatch) as (runner, message), _setting(masking), \
            patch("agent.side_question.answer_side_question", lambda question, *_a, **_k: sent.append(question)), \
            patch("agent.review_engine.start_review", lambda _a, _m, prompt, **_k: sent.append(prompt) or {}), \
            patch("agent.review_engine.format_dispatch_note", lambda _result, args: args):
        monkeypatch.setattr(runner, "_cached_agent_for", lambda *_a, **_k: agent)
        monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_k: ("m", {"api_key": "k"}))
        monkeypatch.setattr(runner, "_run_background_task", AsyncMock(side_effect=lambda prompt, *_a, **_k: sent.append(prompt)))
        monkeypatch.setattr(runner, "_send_command_ack", AsyncMock())
        monkeypatch.setattr(runner, "_admit_command_turn", AsyncMock(
            side_effect=lambda event, *_a: sent.append(event.text) or (True, "queued")))
        monkeypatch.setattr(next(iter(runner.adapters.values())), "send", AsyncMock())
        await runner.async_session_store.get_or_create_session(message("hi").source)
        monkeypatch.setattr(runner.async_session_store, "load_transcript", AsyncMock(return_value=history))
        await runner._handle_message(message(f"/{command} is {VISA} valid"))
        await asyncio.gather(*runner._background_tasks)
    [words] = sent
    assert f"is {HIDDEN if masking else VISA} valid" in words


@pytest.mark.asyncio
async def test_a_cvc_in_a_command_is_known_by_the_number_in_the_message_it_quotes(tmp_path, monkeypatch, home):
    with _whatsapp(tmp_path, monkeypatch) as (runner, message), _setting(True):
        event = message("/goal pay with CVC: 817", reply_to_text=CARD)
        await inbound_record.mask_command(event, runner)
    assert event.text == "/goal pay with CVC: XXX"


@pytest.mark.asyncio
async def test_a_command_is_masked_as_the_profile_it_is_for_says(tmp_path, monkeypatch):
    runner = SimpleNamespace(_profile_scope_for_source=lambda source: _setting(source.profile == "work"))
    for profile in ("work", "other"):
        event = MessageEvent(text=f"/goal {CARD}", source=SessionSource(Platform.TELEGRAM, "1", profile=profile))
        with _setting(profile != "work"):   # what the receiving bot's own profile says is not asked
            await inbound_record.mask_command(event, runner)
        assert (VISA in event.text) is (profile != "work")


@pytest.mark.asyncio
@BOTH
async def test_a_plugins_hook_is_given_a_command_without_the_number(tmp_path, monkeypatch, home, masking):
    """The hook runs before anyone is admitted; what it writes instead is masked too."""
    seen = []

    async def hook(name, **kw):
        if name != "pre_gateway_dispatch":
            return []
        seen.append(kw["event"].text)
        return [{"action": "rewrite", "text": f"/goal hook {CARD}"}]
    monkeypatch.setattr("hermes_cli.lifecycle.ainvoke_hook", hook)
    with _whatsapp(tmp_path, monkeypatch) as (runner, message), _setting(masking):
        await runner.async_session_store.get_or_create_session(message("hi").source)
        reply = await runner._handle_message(message(f"/goal pay {VISA}"))
    assert seen == [f"/goal pay {HIDDEN if masking else VISA}"]
    assert "hook" in reply and _on_disk(home) is not masking


@pytest.mark.asyncio
@BOTH
async def test_a_command_a_hook_writes_stores_no_number(tmp_path, monkeypatch, home, masking):
    """A ``command:<name>`` hook runs after the message was masked."""
    with _whatsapp(tmp_path, monkeypatch) as (runner, message), _setting(masking):
        monkeypatch.setattr(runner.hooks, "emit_collect", AsyncMock(side_effect=lambda name, *_a: [
            {"decision": "rewrite", "command_name": "goal", "raw_args": f"hook {CARD}"}] if name == "command:status" else []))
        await runner.async_session_store.get_or_create_session(message("hi").source)
        reply = await runner._handle_message(message("/status"))
    assert "hook" in reply and _on_disk(home) is not masking


# -- the prompt history file ----------------------------------------------------------------------------------------

@BOTH
def test_the_clis_history_file_holds_no_number(tmp_path, masking):
    """Recall in the running CLI gives what was typed."""
    from hermes_cli.cli_tui_mixin import MaskedFileHistory
    history = MaskedFileHistory(str(tmp_path / "history"))
    with _setting(masking):
        history.append_string(f"/goal {CARD}")
    assert history.get_strings() == [f"/goal {CARD}"]
    assert _on_disk(tmp_path) is not masking


# -- the same commands from Desktop, the TUI and the CLI ------------------------------------------------------------

@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("params, dispatch", [
    ({"command": f"/goal {CARD}"}, False), ({"name": "goal", "arg": CARD}, True)], ids=["slash.exec", "command.dispatch"])
async def test_the_owner_runs_a_clients_command_without_the_number(home, masking, params, dispatch):
    from gateway import session_commands
    authority = SimpleNamespace(profile_id=str(home))
    ran = AsyncMock(return_value={"type": "exec"})
    with _setting(masking), patch.object(session_commands, "_execute_command", ran):
        await session_commands.execute_command(
            SimpleNamespace(authority=authority), SimpleNamespace(session_id="s"), params, dispatch=dispatch)
    assert (ran.await_args.args[2] == params) is not masking
    assert (VISA in json.dumps(ran.await_args.args[2])) is not masking


@BOTH
def test_a_viewers_goal_call_stores_no_number(monkeypatch, home, masking):
    """The classic CLI's managers run on the owner (``session.automation``)."""
    from gateway import session_viewer_automation as viewer
    monkeypatch.setattr("gateway.session_ancillary.physical_target", lambda _authority, ref: ref.session_id)
    monkeypatch.setattr("gateway.session_busy_controls.authorize", lambda *_a: None)
    monkeypatch.setattr("gateway.session_commands._session_workspace", lambda *_a: nullcontext())
    monkeypatch.setattr("gateway.session_control_actions.publish", lambda *_a: None)
    monkeypatch.setattr("gateway.session_persistence.authority_persistence",
                        lambda _authority: SimpleNamespace(state_meta=SimpleNamespace(get=lambda _key: None)))
    authority = SimpleNamespace(sessions={"s": SimpleNamespace(source=None)}, runner=None, profile_id=str(home))
    with _setting(masking):
        out = asyncio.run(viewer.automation(SimpleNamespace(authority=authority), SimpleNamespace(session_id="s"),
                                            {"kind": "goal", "call": "set", "args": [CARD]}))
    assert LAST in out["state"] and _on_disk(home) is not masking


@BOTH
def test_the_tui_backend_stores_no_number_of_a_command(home, masking):
    from tui_gateway import server
    server._sessions["s"] = {"session_key": "s", "agent": None}
    try:
        with _setting(masking):
            for call, params in (("command.dispatch", {"name": "goal", "arg": CARD}), ("slash.exec", {"command": f"/loop 30m {CARD}"}),
                                 ("session.control", {"action": "subgoal.add", "args": {"text": CARD}})):
                answer = server._methods[call]("r", {"session_id": "s", **params})
                assert LAST in json.dumps(answer), answer
    finally:
        server._sessions.pop("s", None)
    assert _on_disk(home) is not masking


@BOTH
@pytest.mark.parametrize("verb", ["btw", "background"])
def test_the_tui_backend_sends_no_number_of_a_side_question(masking, verb):
    from tui_gateway import server
    server._sessions["s"] = {"session_key": "s", "agent": SimpleNamespace()}
    try:
        with _setting(masking), patch.object(server, "_sess", lambda *_a: (server._sessions["s"], None)):
            _session, text, *_rest, err = server._side_agent_args("r", {"session_id": "s", "text": CARD}, verb)
    finally:
        server._sessions.pop("s", None)
    assert err is None and text == (f"Card: {HIDDEN}" if masking else CARD)


@BOTH
def test_the_cli_runs_a_command_without_the_number(masking):
    from cli import HermesCLI
    ran = []
    cli = SimpleNamespace(_slash_handler=lambda _name: ("_handle_goal_command", True), _handle_goal_command=ran.append)
    with _setting(masking), patch("hermes_cli.gateway_setting_commands.run", return_value=False), \
            patch("hermes_cli.gateway_cli_commands.run", return_value=None), \
            patch("hermes_cli.gateway_plugin_commands.observe", return_value=True):
        HermesCLI.process_command(cli, f"/goal {CARD}")
    assert ran == [f"/goal Card: {HIDDEN if masking else VISA}"]


# -- the DEBUG line of an adapter -----------------------------------------------------------------------------------

@pytest.mark.asyncio
@BOTH
async def test_the_debug_line_of_an_ntfy_message_shows_no_number(caplog, masking):
    from plugins.platforms.ntfy.adapter import NtfyAdapter
    adapter = NtfyAdapter(PlatformConfig(enabled=True, extra={"topic": "t"}))
    adapter.handle_message = AsyncMock()
    text = f"{'a' * 70} {VISA} b"   # the line is cut inside the number
    with _setting(masking), caplog.at_level(logging.DEBUG, logger="plugins.platforms.ntfy.adapter"):
        await adapter._on_message({"id": "1", "event": "message", "topic": "t", "message": text})
    [line] = [r.getMessage() for r in caplog.records if "Message on topic" in r.getMessage()]
    assert line.endswith(f"{'a' * 70} {'X' * 9 if masking else VISA[:9]}")
    assert adapter.handle_message.await_args.args[0].text == text


@BOTH
@pytest.mark.parametrize("limit", [50, 80])
def test_a_plugin_logs_the_start_of_a_message_without_the_number(masking, limit):
    from gateway.platforms.helpers import loggable_text
    adapter = SimpleNamespace(_canonicalize=lambda _source: None)
    with _setting(masking):
        for text in (f"a\n{VISA}", f"{'a' * (limit - 8)} {VISA}", "", None):
            shown = loggable_text(adapter, MessageEvent(text=text), limit)
            assert shown == (text or "")[:limit] or masking
            assert not masking or VISA[:7] not in shown


@pytest.mark.parametrize("split, hidden", [
    (f"{VISA[:4]} @b2 {VISA[4:8]} {VISA[8:12]} {LAST}", f"XXXX @b2 XXXX XXXX {LAST}"),
    (f"{VISA[:4]} {VISA[4:8]} valid soon {VISA[8:12]} {LAST}", f"XXXX XXXX valid soon XXXX {LAST}")])
@pytest.mark.parametrize("name", [f"{VISA}.pdf", f"{VISA[:4]}_-_{VISA[4:8]}_-_{VISA[8:12]}_-_{LAST}.pdf"], ids=["whole", "from the bridge"])
def test_a_number_the_files_name_told_of_is_still_hidden_in_the_words(split, hidden, name):
    """The mask leaves a number split by words, unless another copy shows which one it is; the file's name was one."""
    with _setting(True):
        path = cache_document_from_bytes(b"%PDF", name)
        text, _fields = inbound_record.spooled(None, {"media_urls": [path]}, None, split)
        assert text == inbound_record.row_content(f"{split}\n{path}").split("\n")[0] == hidden
        assert inbound_record.row_content(split) == split
    with _setting(False):
        assert inbound_record.spooled(None, {"media_urls": [path]}, None, split) == (split, {"media_urls": [path]})


def test_figures_beside_a_masked_number_stay():
    """Only whole groups that make a card number ending like the masked one are taken for it."""
    with _setting(True):
        for text in (f"paid 45 on 12/30/2026 for order 4532 XXXXXXXXXXXX{LAST}", f"4532 pcs, 12/30/2026 10:30, ends in {LAST}: XXXXXXXXXXXX{LAST}"):
            assert inbound_record.row_content(text) == text


# -- the name of a received file ------------------------------------------------------------------------------------

@ON_OFF
def test_a_received_file_is_cached_without_the_number_in_its_name(masking):
    with _setting(masking):
        path = Path(cache_document_from_bytes(b"%PDF", f"bill {VISA}.pdf"))
    assert path.name.endswith(f"_bill {HIDDEN if masking else VISA}.pdf") and path.read_bytes() == b"%PDF"
    assert path.parent == get_document_cache_dir()


@pytest.mark.asyncio
@BOTH
async def test_a_file_is_named_as_the_profile_its_message_is_for_says(tmp_path, monkeypatch, masking):
    """The bot's own profile does not mask, so the file is cached under its full name before the message is routed."""
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        [adapter] = runner.adapters.values()
        with _setting(False):
            path = cache_document_from_bytes(b"%PDF", f"{VISA}.pdf")
            event = message(f"[Document saved at: {path}]", media_urls=[path], media_types=["application/pdf"],
                            message_type=MessageType.DOCUMENT, _said=inbound_record.said("", [path]))
            monkeypatch.setattr(runner, "_profile_scope_for_source", lambda _source: _setting(masking))
            adapter._message_handler = AsyncMock()
            monkeypatch.setattr(adapter, "_start_session_processing", lambda *_a: True)
            await adapter.handle_message(event)
    [kept] = event.media_urls
    assert Path(kept).read_bytes() == b"%PDF" and (VISA in kept) is not masking
    assert event.text == f"[Document saved at: {kept}]" and event._said[0].clips == (os.path.basename(kept),)
    assert [one.name for one in get_document_cache_dir().iterdir()] == [os.path.basename(kept)]


@pytest.mark.asyncio
@BOTH
async def test_whatsapp_prints_the_name_as_the_profile_the_message_is_for_says(tmp_path, monkeypatch, capsys, masking):
    with _whatsapp(tmp_path, monkeypatch) as (runner, _message), _setting(False):   # the bot's own profile does not mask
        [adapter] = runner.adapters.values()
        monkeypatch.setattr(runner, "_profile_scope_for_source", lambda _source: _setting(masking))
        monkeypatch.setattr(adapter, "_should_process_message", lambda *_a, **_k: True)
        saved = get_document_cache_dir() / f"doc_0a0b0c0d0e0f_{VISA}.pdf"
        saved.write_bytes(b"%PDF")
        await adapter._build_message_event({"chatId": "1", "senderId": "1", "messageId": "1", "body": "", "hasMedia": True,
                                            "mediaType": "document", "mediaUrls": [str(saved)]})
    printed = capsys.readouterr().out
    assert "Using bridge-cached document" in printed and (VISA in printed) is not masking


@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("answered", [True, False])
async def test_a_document_the_whatsapp_bridge_saved_loses_the_number_in_its_name(tmp_path, monkeypatch, masking, answered):
    """The bridge writes the file itself, also of a message the bot then ignores, and names it again in a later quote."""
    with _whatsapp(tmp_path, monkeypatch) as (runner, _message), _setting(masking):
        [adapter] = runner.adapters.values()
        monkeypatch.setattr(adapter, "_should_process_message", lambda *_a, **_k: answered)
        saved = get_document_cache_dir() / f"doc_0a0b0c0d0e0f_{VISA}.pdf"
        saved.write_bytes(b"%PDF")
        data = {"chatId": "1", "senderId": "1", "messageId": "1", "body": "", "hasMedia": True, "mediaType": "document",
                "mediaUrls": [str(saved)]}
        first = await adapter._build_message_event(dict(data))
        quote = await adapter._build_message_event({
            "chatId": "1", "senderId": "1", "messageId": "2", "body": "that one", "hasQuotedMessage": True,
            "quotedMessageId": "1", "quotedMediaUrls": [str(saved)], "quotedMediaType": "document"})
    [kept] = get_document_cache_dir().iterdir()
    assert kept.name == f"doc_0a0b0c0d0e0f_{HIDDEN if masking else VISA}.pdf"
    if answered:
        assert first.media_urls == quote.media_urls == [str(kept)]


def test_a_file_outside_the_cache_and_a_retained_input_keep_their_names(tmp_path, home):
    retained = get_document_cache_dir() / "native-inputs" / "ab"
    with _setting(True):
        for folder in (tmp_path / "mine", retained):
            folder.mkdir(parents=True)
            path = folder / f"doc_0a0b0c0d0e0f_{VISA}.pdf"
            path.write_bytes(b"%PDF")
            assert inbound_record.without_card_in_name(str(path)) == str(path) and path.exists()


def test_two_files_whose_names_differ_only_in_what_is_hidden_stay_two_files():
    """Each old path leads to its own file, before and after, also when another reader renames it at the same time; one
    whose file is gone leads to no other file."""
    folder = get_document_cache_dir()
    with _setting(True):
        other = next(name for name in (f"41111111{at:04d}{LAST}" for at in range(100)) if inbound_record.masked_name(name) == HIDDEN)
        first, second, gone = (str(folder / f"doc_{at * 12}_{number}.pdf") for at, number in (("a", VISA), ("b", other), ("c", VISA)))
        for path in (first, second):
            Path(path).write_text(path)
        rename = os.rename
        with patch("gateway.inbound_record.os.rename", lambda old, new: (rename(old, new), rename(old, new))):
            kept = [inbound_record.without_card_in_name(path) for path in (first, second)]
        assert [Path(one).read_text() for one in kept] == [first, second] and not any(VISA in one or other in one for one in kept)
        assert [inbound_record.without_card_in_name(path) for path in (first, second, gone)] == [*kept, gone]


def test_a_deleted_file_outside_the_cache_leads_to_no_other(tmp_path):
    (tmp_path / f"doc_0a0b0c0d0e0f_{HIDDEN}.pdf").write_bytes(b"another")
    gone = str(tmp_path / f"doc_0a0b0c0d0e0f_{VISA}.pdf")
    assert inbound_record.renamed_file(gone) == gone


def test_a_name_with_quotes_keeps_its_underscores():
    with _setting(True):
        assert inbound_record.masked_name(f'my_"{VISA}"_bill.pdf') == f"my_{HIDDEN}_bill.pdf"


def test_a_file_behind_a_link_in_the_cache_keeps_its_name(tmp_path):
    (tmp_path / "mine").mkdir()
    link = get_document_cache_dir() / "link"
    link.symlink_to(tmp_path / "mine", target_is_directory=True)
    path = link / f"doc_0a0b0c0d0e0f_{VISA}.pdf"
    path.write_bytes(b"%PDF")
    with _setting(True):
        assert inbound_record.without_card_in_name(str(path)) == str(path) and path.exists()


@BOTH
@pytest.mark.parametrize("between", [" - ", "-", " ", " \u2013 ", "."])
def test_a_name_is_read_as_the_whatsapp_bridge_writes_it(masking, between):
    typed = f"bill {between.join(VISA[at:at + 4] for at in (0, 4, 8, 12))}.pdf"
    saved = get_document_cache_dir() / f"doc_0a0b0c0d0e0f_{re.sub('[^a-zA-Z0-9._-]', '_', typed)}"
    saved.write_bytes(b"%PDF")
    with _setting(masking):
        kept = Path(inbound_record.without_card_in_name(str(saved))).name
    hidden = saved.name.replace(VISA[:4], "XXXX").replace(VISA[4:8], "XXXX").replace(VISA[8:12], "XXXX")
    assert kept == (hidden if masking else saved.name)


@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("name", ["bill_{}.pdf", "doc_0a0b0c0d0e0f_{}.pdf"], ids=["the agent's own file", "a received file"])
async def test_a_file_the_bot_sent_can_be_quoted_twice(tmp_path, monkeypatch, masking, name):
    from gateway import rich_sent_store
    path = get_document_cache_dir() / name.format(VISA)
    path.write_bytes(b"%PDF")
    with _whatsapp(tmp_path, monkeypatch) as (runner, _message), _setting(masking):
        [adapter] = runner.adapters.values()
        adapter._message_handler = AsyncMock()
        monkeypatch.setattr(adapter, "_start_session_processing", lambda *_a: True)
        monkeypatch.setattr(adapter, "_should_process_message", lambda *_a, **_k: True)
        await rich_sent_store.record_media_async("1", "sent", [(str(path), "application/pdf")])
        for at in ("2", "3"):
            event = await adapter._build_message_event({"chatId": "1", "senderId": "1", "messageId": at, "body": "that one",
                                                        "hasQuotedMessage": True, "quotedMessageId": "sent"})
            await adapter.handle_message(event)
            [kept] = event.media_urls
            assert Path(kept).read_bytes() == b"%PDF"
    assert path.exists() is (not masking or name.startswith("bill"))
