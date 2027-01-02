"""``hermes sessions message-id``: the platform id of one message the owner sent in this session, by quoted words."""

import argparse
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent.prompt_builder import steer_user_row
from agent.session_persistence import record_origin_parts
from gateway import written
from gateway.config import Platform
from gateway.inbound_record import display_metadata, steer_display_metadata, telegram_record
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, _hash_id, _hash_sender_id
from persistence_assembly import open_persistence, profile_scope
from plugins.platforms.discord.adapter_authorization import sent_as
from plugins.platforms.telegram.telegram_entities import typed_text
from session_rules.fork_markers import STEER_ORIGIN_HEADER, steer_origins
from session_rules.origin import fit_parts
from tests.fixtures.storage_seed import seed_messages, seed_session

SID, OTHER = "20270101_090000_aaaaaaaa", "20270101_090000_bbbbbbbb"
OWNER, BOB = "1174", "2285"
NOW = 1_798_800_000.0
ORIGIN = {"platform": "discord", "chat_id": "9", "chat_type": "thread", "user_id": OWNER, "user_name": "Ace"}
DM = {"user_id": OWNER, "chat_type": "dm", "origin": {"platform": "telegram", "chat_id": OWNER, "chat_type": "dm", "user_id": OWNER}}


def _said(text, message_id, at=NOW, *, sender=OWNER, record=(), **fields):
    """A turn's row. *sender* is the id the gateway recorded for the message; None: it recorded nothing."""
    if sender is not None:
        fields["display_metadata"] = {"inbound_record": {"from_id": sender, "message_id": message_id, **dict(record)}}
    return {"role": "user", "content": text, "platform_message_id": message_id, "timestamp": at, **fields}


def _telegram(text, message_id, *quoted, **fields):
    """The adapter's view of a Telegram message of the owner's, with *quoted* formatted as native blockquotes."""
    entities = [SimpleNamespace(type="blockquote", offset=text.index(q), length=len(q)) for q in quoted]
    return SimpleNamespace(text=text, entities=entities, caption=None, caption_entities=(), message_id=int(message_id),
                           from_user=SimpleNamespace(id=int(OWNER)), chat=SimpleNamespace(id=int(OWNER)), via_bot=None, quote=None,
                           forward_origin=None, date=datetime.fromtimestamp(NOW, timezone.utc), **fields)


def _envelope(text, message_id, user_id=OWNER, **origin):
    data = json.dumps({"platform": "discord", "user_id": user_id, "message_id": message_id, **origin})
    return f"{STEER_ORIGIN_HEADER}\n{data}\nDo not guess a reply destination when these fields are insufficient.\n\n{text}"


def _joined(*envelopes, at=NOW):
    return {**steer_user_row("\n".join(envelopes), agent=None), "timestamp": at}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    return home


@pytest.fixture
def seed(home):
    def seed(*messages, session=SID, **fields):
        with open_persistence(profile_scope(home=home)) as store:
            seed_session(store, session, "discord", **{"user_id": OWNER, "origin": ORIGIN, **fields})
            seed_messages(store, session, *messages)
    return seed


@pytest.fixture
def find(capsys):
    def find(*argv):
        from hermes_cli.sessions_cmd import cmd_sessions
        from hermes_cli.subcommands.sessions import build_sessions_parser
        parser = argparse.ArgumentParser()
        build_sessions_parser(parser.add_subparsers(dest="command"), cmd_sessions=cmd_sessions)
        args = parser.parse_args(["sessions", "message-id", *argv])
        status = args.func(args)
        captured = capsys.readouterr()
        return status, captured.out, captured.err
    return find


def test_one_match_prints_the_id_alone(seed, find):
    seed(_said("Please land the router fix", "5001"), _said("and then the docs", "5002"))
    assert find("land the router") == (0, "5001\n", "")
    assert find("LAND", "the  Router", "fix!") == (0, "5001\n", ""), "case, spacing and punctuation do not count"
    status, out, err = find("rout")
    assert (status, out) == (1, "") and err, "a part of a word is not that word"


def test_several_matches_list_time_and_words_and_no_id(seed, find):
    seed(_said("Ang loop", "5001", NOW), _said("Ang loop " + "x" * 80, "5002", NOW + 3600))
    status, out, err = find("ang loop")
    assert (status, out) == (1, "")
    assert "5001" not in err and "5002" not in err
    assert "Ang loop " + "x" * 51 in err and "x" * 52 not in err
    status, out, _err = find("ang loop", "--json")
    answer = json.loads(out)
    assert status == 1 and "id" not in answer and "5001" not in out and "5002" not in out
    first, second = (match["time"] for match in answer["matches"])
    assert find("ang loop", "--since", second) == (0, "5002\n", ""), "a listed time breaks the tie"
    assert find("ang loop", "--before", second) == (0, "5001\n", "")
    assert first < second


def test_words_of_the_assistant_a_tool_or_the_harness_find_nothing(seed, find):
    seed(
        _said("do it", "5001"),
        {"role": "assistant", "content": "the purple plan", "platform_message_id": "6001"},
        {"role": "tool", "content": "the purple plan", "tool_call_id": "c", "platform_message_id": "6002"},
        _said("the purple plan", "6003", display_kind="internal_notification"),
        _said("the purple plan", "6004", origin="summary"),
        _said("the purple plan", "6005", _compressed_summary=True),
        _said("the purple plan", None))
    status, out, err = find("the purple plan")
    assert (status, out) == (1, "") and "No message" in err


def test_quoted_text_around_the_owners_words_is_not_his(seed, find):
    pointer = '[Replying to your previous message: "the purple plan, \n- as \"said\"]\n\nmore purple"]\n\n'
    seed(_said(f"{pointer}[Ace] yes, go", "5001"),
         _said("[Recent channel messages]\n[Bob] purple\n\n[New message]\n[Ace] merge now", "5002"),
         _said('"spoken words"\n[User sent audio: /a.ogg]\n\n[Context around the replied-to message]\n[Bob] purple\n\n[New message]\n', "5005"),
         _said("[System note: The previous turn ran purple.]\n\n[Tue 2026-12-29 04:51:04 PST] [Triggering message id: `5006`]\n\nafter the restart", "5006"),
         _said("[The user sent an image~ Here's what I can see:\n[purple] sky]\n[If you need a closer look, use x ~]\n\n[Ace] this picture", "5007"),
         _said("[Bob] [The user sent a text document: 'a'. Its content has been included below.]\npurple", "5008"),
         _said("> a purple question\n\nthe second one", "5003"),
         _joined(_envelope(f"{pointer}wait for me", "5004")),
         _joined(_envelope("[Ace] [The user sent an image~ I see:\npurple]\n[If you need a closer look, use x ~]\n\nlook here", "5009")))
    assert find("purple")[:2] == (1, "")
    for words, message_id in (("yes go", "5001"), ("merge now", "5002"), ("second one", "5003"), ("wait for me", "5004"),
                              ("spoken words", "5005"), ("after the restart", "5006"), ("this picture", "5007"), ("look here", "5009")):
        assert find(words) == (0, f"{message_id}\n", "")


def test_a_message_that_joined_a_running_turn_is_found(seed, find):
    first, second = _envelope("stop the rollout", "5001"), _envelope("[Ace] and tell me why", "5002")
    seed(_joined(first, second),
         {"role": "user", "content": f"[Fri 2027-01-01 10:34:41 PST] {_envelope('left over words', '5003')}", "timestamp": NOW},
         {"role": "user", "content": "the prompt", "display_kind": "steer", "timestamp": NOW,
          "api_content": _joined(_envelope("only in the sidecar", "5004"))["content"]})
    for words, message_id in (("stop the rollout", "5001"), ("tell me why", "5002"), ("left over words", "5003"),
                              ("in the sidecar", "5004")):
        assert find(words) == (0, f"{message_id}\n", "")


def test_another_sessions_message_is_not_found(seed, find, monkeypatch):
    seed(_said("here", "5001"))
    seed(_said("the purple plan", "5002"), session=OTHER)
    assert find("purple plan")[:2] == (1, "")
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    assert find("purple plan") == (0, "5002\n", "")


def test_another_persons_message_is_not_the_owners(seed, find, monkeypatch):
    seed(_said("[Bob] approve it", "6001", sender=BOB), _said("[Ace and Bob] approve it", "6002", sender=None),
         _said('"approve it"\n[User sent audio: /a.ogg]\n\n[Bob] (The user sent a message with no text content)', "6003", sender=None),
         _joined(_envelope("approve it", "6004", BOB)), _joined(_envelope("approve it", "6005", from_bot=True)))
    status, out, err = find("approve it")
    assert (status, out) == (1, "") and "2 messages hold these words but the store has no sender" in err
    with_his = '"approve it"\n[User sent audio: /a.ogg]\n\n[Ace] (The user sent a message with no text content)'
    seed(_said("[Bob] approve it", "6001", sender=BOB), _said(with_his, "5001"), session=OTHER)
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    assert find("approve it") == (0, "5001\n", "")


def test_the_configured_owner_decides_in_a_chat_someone_else_opened(home, seed, find):
    (home / "config.yaml").write_text(f"gateway:\n  owner_reach:\n    owner_ids:\n      discord: '{OWNER}'\n")
    seed(_said("open the door", "6001", sender=BOB), _joined(_envelope("[Ace] close the door", "5001")), _said("[Ace] lock the door", "5002"),
         user_id=BOB, origin={**ORIGIN, "user_id": BOB, "user_name": "Bob"})
    assert find("open the door")[:2] == (1, "")
    assert find("close the door") == (0, "5001\n", "")
    assert find("lock the door") == (0, "5002\n", "")


def test_a_merged_row_gives_no_id_whose_own_sender_is_not_recorded(seed, find):
    """Prism dc2dca4fd8a1: the label's id was dropped and the row fell back to "the owner opened the session"."""
    slack = {"origin": {**ORIGIN, "platform": "slack"}}
    seed(_said("[Pat | Slack user <@UOTHER>] budget approved", "6001", sender=None,
               display_metadata={"inbound_record": {"merged": True}}),
         # A batch: the row's id is the last message's, the record is the first one's.
         _said("[Ace and Bob] ship the docs\nand delete the rest", "6003", record={"message_id": "5002", "text": "ship the docs", "merged": True}),
         **slack)
    status, out, err = find("budget approved")
    assert (status, out) == (1, "") and "no sender recorded" in err
    assert find("delete the rest")[:2] == (1, ""), "no record says who sent 6003"
    assert find("ship the docs") == (0, "5002\n", ""), "the recorded message is known whole: id, sender and words"


def test_a_label_in_the_text_does_not_override_the_recorded_sender(seed, find):
    """Prism f8b212848fdf."""
    seed(_said(f"[Ace | Slack user <@{OWNER}>] wire the money", "6001", sender=BOB),
         _said("[Bob | Slack user <@UOTHER>] keep the money", "5001"), origin={**ORIGIN, "platform": "slack"})
    status, out, err = find("wire the money")
    assert (status, out) == (1, "") and "1 from someone else" in err
    assert find("keep the money") == (0, "5001\n", "")


@pytest.mark.parametrize("origin", [ORIGIN, {**ORIGIN, "chat_type": "dm", "shared_session": True}, {**ORIGIN, "platform": "slack"},
                                    {k: v for k, v in ORIGIN.items() if k != "chat_type"}], ids=["thread", "group dm", "slack", "no type"])
def test_a_name_in_front_proves_nothing(seed, find, origin):
    """Prism 997806eb850b: another Ace writes in the owner's chat, and nothing recorded who sent his message."""
    seed(_said("[Ace] deploy postponed", "6001", sender=None, display_metadata={"inbound_record": {"from_id": None}}),
         _said("[Ace] land it", "6002", sender=None), _said(f"[Ace | Slack user <@{OWNER}>] pay it", "6003", sender=None),
         _said("no name at all", "6004", sender=None), _joined(_envelope("[Ace] wait", "5001")), origin=origin)
    for words in ("deploy postponed", "land it", "pay it", "no name at all"):
        status, out, err = find(words)
        assert (status, out) == (1, "") and "1 messages hold these words but the store has no sender recorded for them." in err
    assert find("wait") == (0, "5001\n", "")


def test_a_joined_message_whose_record_names_nobody_is_nobodys(seed, find):
    """Prism 43a284a8693a, also in a direct chat and where only the adapter's record lacks the id."""
    unnamed = {"inbound_record": {"from_id": None, "message_id": "5002"}}
    seed(_joined(_envelope("deploy now", "5001", None)), {**_joined(_envelope("open the door", "5002")), "display_metadata": unnamed}, **DM)
    for words in ("deploy now", "open the door"):
        status, out, err = find(words)
        assert (status, out) == (1, "") and "no sender recorded" in err


def test_a_channel_post_without_a_sender_is_not_the_owners(seed, find):
    """Prism 39fed8d23bb6: the adapter names the channel as the user of such a post, and so as the session's opener."""
    channel = "-1001234567890"
    post = SimpleNamespace(**{**vars(_telegram("check the logs", "5001")), "from_user": None})
    def row(*texts):
        return {**_joined(*texts), "display_metadata": dict(steer_display_metadata("\n".join(texts), [
            (texts[0], False, telegram_record(post)), *((text, False, None) for text in texts[1:])]))}
    seed(row(_envelope("check the logs", "5001", channel)),
         row(_envelope("once more", "5001", channel), _envelope("and the disk", "5002", channel)),
         user_id=channel, chat_type="channel",
         origin={"platform": "telegram", "chat_id": channel, "chat_type": "channel", "user_id": channel, "user_name": "News"})
    for words in ("check the logs", "and the disk"):
        status, out, err = find(words)
        assert (status, out) == (1, "")


def test_a_bracket_the_owner_typed_is_not_another_name_of_his(seed, find):
    """Prism 796b1e3bcdd1."""
    seed(_said("[Bob] wait", "5001"), _joined(_envelope("[Bob] hold", "5002")), _said("[Bob] ship it", "6001", sender=None))
    assert find("ship it")[:2] == (1, "")
    assert find("wait") == (0, "5001\n", "")


def test_a_direct_chat_without_a_recorded_sender_is_nobodys(seed, find):
    seed(_said("open the door", "5001", sender=None), _said("close the door", "5002"), **DM)
    status, out, err = find("open the door")
    assert (status, out) == (1, "") and "no sender recorded" in err
    assert find("close the door") == (0, "5002\n", "")


def _redacted(text, message_id, user_id=OWNER):
    return _envelope(text, _hash_id(message_id), _hash_sender_id(user_id), platform="telegram")


def test_a_redacted_steer_gives_the_platforms_id_or_none(seed, find):
    """Prism c4e859688691: ``privacy.redact_pii`` hashes the ids in a steer's envelope, and only there."""
    def row(*steers, at=NOW):
        texts = [_redacted(words, message_id) for words, message_id in steers]
        entries = [(text, False, telegram_record(_telegram(words, message_id)))
                   for text, (words, message_id) in zip(texts, steers)]
        return {**_joined(*texts, at=at), "display_metadata": dict(steer_display_metadata("\n".join(texts), entries))}

    seed(row(("hold the rollout", "5001")), row(("first of two", "5002"), ("second of two", "5003")),
         _joined(_redacted("nobody recorded", "5004")), _joined(_redacted("someone elses", "6001", BOB)),
         **DM)
    assert find("hold the rollout") == (0, "5001\n", ""), "the row's record has the platform's ids"
    assert find("first of two") == (0, "5002\n", "")
    for words in ("second of two", "nobody recorded", "someone elses"):
        for flags in ((), ("--json",)):
            status, out, err = find(words, *flags)
            assert status == 1 and "no sender recorded" in out + err and '"id"' not in out
            assert not any(_hash_id(i) in out + err for i in ("5003", "5004", "6001"))


def test_a_steer_takes_no_record_of_another_message(seed, find):
    """Prism a0c0ae180657: Bob's only steer in a row whose record is of a message of the owner's."""
    record = {"display_metadata": {"inbound_record": {"from_id": OWNER, "message_id": "5001"}}}
    seed({**_joined(_envelope("approve it", "6001", BOB)), **record}, {**_joined(_redacted("pay it", "6002", BOB)), **record})
    for words in ("approve it", "pay it"):
        status, out, err = find(words)
        assert (status, out) == (1, "") and err


def test_a_label_that_ends_a_voice_note_is_not_the_owners_words(seed, find):
    """Prism f59fc1a3ec12."""
    seed(_said('"spoken words"\n[User sent audio: /a.ogg]\n\n[Ace] ', "5001"))
    assert find("words Ace")[:2] == (1, "")
    assert find("spoken words") == (0, "5001\n", "")


def test_a_native_telegram_quote_is_not_the_owners_words(seed, find):
    """Prism 01135404518a: the quote is an entity of the message, with no ``>`` in the text."""
    def row(message, *, kept=True):
        out = _said(message.text, str(message.message_id), record=telegram_record(message))
        event = SimpleNamespace(text=message.text, _written=written.recorded(message.text, typed_text(message), SimpleNamespace(is_bot=False)))
        origin, parts = written.fitted(event)
        if kept and parts:
            record_origin_parts(out, parts)
        return {**out, **({"origin": origin} if kept and origin else {})}

    reply = _telegram("never mind the gap", "5004")
    reply.quote = SimpleNamespace(text="part of another message")
    seed(row(_telegram("hold the rollout\nPlease double-check", "5001", "hold the rollout")),
         row(_telegram("drop the table\nAre you sure", "5002", "drop the table"), kept=False),
         row(_telegram("a plain one", "5003")), row(reply),
         _said('"spoken words"\n[User sent audio: /a.ogg]', "5005", record={"platform": "telegram", "kind": "voice", "quoted": None}), **DM)
    assert find("hold the rollout")[:2] == (1, "")
    assert find("drop the table")[:2] == (1, "")
    assert find("are you sure")[:2] == (1, ""), "the row does not say which words he typed"
    for words, message_id in (("please double-check", "5001"), ("a plain one", "5003"), ("never mind", "5004"), ("spoken words", "5005")):
        assert find(words) == (0, f"{message_id}\n", "")


def test_a_bracket_that_opens_the_typed_part_of_a_quoting_message_is_kept(seed, find):
    """Prism 48872c11613c: in a shared chat the label is a part of its own, so the typed part never starts with it."""
    message = _telegram("[urgent] please restart\nhold the rollout", "5001", "hold the rollout")
    out = _said(f"[Ace] {message.text}", "5001", record=telegram_record(message))
    record_origin_parts(out, fit_parts(out["content"], written.recorded(message.text, typed_text(message), SimpleNamespace(is_bot=False))))
    seed(out, origin={**ORIGIN, "platform": "telegram"})
    assert find("urgent please") == (0, "5001\n", "")
    assert find("hold the rollout")[:2] == (1, "")


@pytest.mark.parametrize("chat", [DM, {"session_key": f"agent:main:telegram:group:9:{OWNER}", "origin": {**ORIGIN, "chat_type": "group"}}],
                         ids=["direct", "group session of one person"])
def test_a_bracketed_word_is_a_label_only_where_the_gateway_adds_one(seed, find, chat):
    """Prism e2c2ffef9be7."""
    seed(_said("[urgent] please restart", "5001"), **chat)
    assert find("urgent please") == (0, "5001\n", "")


def test_a_row_compaction_copied_is_one_message_and_an_undone_one_is_none(home, seed, find):
    seed(_said("ship it", "5001"), _said("[Fri 2027-01-01 05:50:36 PST] ship it\n\nthe purple summary", "5001"),
         _said("never mind", "5002"))
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.deactivate_message(SID, store.messages.active_message_ids(SID)[-1])
    assert find("ship it") == (0, "5001\n", "")
    assert find("purple summary")[:2] == (1, "")
    assert find("never mind")[:2] == (1, "")


def test_it_writes_nothing_and_says_what_is_missing_on_stderr(home, seed, find, monkeypatch):
    status, out, err = find("anything")
    assert (status, out) == (1, "") and err and not (home / "state.db").exists()
    seed(_said("here", "5001"))
    before = (home / "state.db").read_bytes()
    assert find("here")[0] == 0
    assert (home / "state.db").read_bytes() == before
    for argv in (("?!",), ("here", "--since", "soon")):
        status, out, err = find(*argv)
        assert (status, out) == (2, "") and err
    for session in ("", "no-such-session"):
        monkeypatch.setenv("HERMES_SESSION_ID", session)
        status, out, err = find("here")
        assert (status, out) == (1, "") and err


def test_a_discord_message_that_opened_a_turn_is_found_by_its_recorded_sender(seed, find):
    """The record is the one the Discord adapter makes of the message; someone else there has the owner's name."""
    def row(text, message_id, user_id, **fields):
        message = SimpleNamespace(author=SimpleNamespace(id=int(user_id)), channel=SimpleNamespace(id=9), attachments=[], **fields)
        event = MessageEvent(text=text, message_id=message_id, source=SessionSource(platform=Platform.DISCORD, chat_id="9"))
        event.record_sender(**sent_as(message, text, None))
        return _said(f"[Ace] {text}", message_id, sender=None, display_metadata=display_metadata(event))

    forward = row("the purple launch plan", "5002", OWNER, message_snapshots=[SimpleNamespace(content="the purple launch plan")])
    seed(row("land the router fix", "5001", OWNER), row("drop the router", "6001", BOB), forward)
    assert find("purple launch plan")[:2] == (1, ""), "he forwarded someone else's words (Prism 21fc1c0e9573)"
    assert find("land the router") == (0, "5001\n", "")
    status, out, err = find("drop the router")
    assert (status, out) == (1, "") and "someone else" in err


def test_a_voice_note_a_discord_message_replied_to_is_not_its_senders_words(seed, find):
    """t_ae5e5e2d: the row has the transcript of the other person's clip, and only the record says whose it is."""
    def row(content, message_id, **record):
        return _said(content, message_id, record={"platform": "discord", "forwarded": False, **record})

    bobs = '"purple launch plan"\n[User sent audio: /b.ogg]'
    seed(row(f"{bobs}\n\n[Ace] say that again", "5001", kind="text", text="say that again"),
         row(f'"ship it"\n[User sent audio: /a.ogg]\n\n{bobs}\n\n[Ace] today', "5002", kind="voice", text="today", transcript="ship it"),
         row("[Ace] > drop the table\nno", "5003", kind="text", text="/queue > drop the table\nno", quoted=True))
    for words in ("purple launch", "plan say", "drop the table"):
        assert find(words)[:2] == (1, "") and "No message" in find(words)[2]
    for words, message_id in (("say that again", "5001"), ("ship it", "5002"), ("today", "5002"), ("no", "5003")):
        assert find(words) == (0, f"{message_id}\n", "")


def test_json_adds_the_time_and_the_words(seed, find):
    seed(_said("[Ace] land  it", "5001"))
    status, out, _err = find("land it", "--json")
    answer = json.loads(out)
    assert status == 0 and (answer["id"], answer["text"]) == ("5001", "land it") and answer["time"]


def test_steer_origins_pairs_each_origin_with_its_own_words():
    text = f"before {_envelope('one', '1')}\n{_envelope('two', '2')}"
    assert [(origin["message_id"], words.rsplit("\n", 1)[-1]) for origin, words in steer_origins(text)] == [("1", "one"), ("2", "two")]
    assert steer_origins(f"{STEER_ORIGIN_HEADER}\nnot json\nx") == [] == steer_origins(None)
