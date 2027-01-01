"""``hermes sessions message-id``: the platform id of one message the owner sent in this session, by quoted words."""

import argparse
import json

import pytest

from agent.prompt_builder import steer_user_row
from persistence_assembly import open_persistence, profile_scope
from session_rules.fork_markers import STEER_ORIGIN_HEADER, steer_origins
from tests.fixtures.storage_seed import seed_messages, seed_session

SID, OTHER = "20270101_090000_aaaaaaaa", "20270101_090000_bbbbbbbb"
OWNER, BOB = "1174", "2285"
NOW = 1_798_800_000.0
ORIGIN = {"platform": "discord", "chat_id": "9", "chat_type": "thread", "user_id": OWNER, "user_name": "Ace"}


def _said(text, message_id, at=NOW, **fields):
    return {"role": "user", "content": text, "platform_message_id": message_id, "timestamp": at, **fields}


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
    seed(_said("[Bob] approve it", "6001"), _said("[Ace and Bob] approve it", "6002"),
         _said('"approve it"\n[User sent audio: /a.ogg]\n\n[Bob] (The user sent a message with no text content)', "6003"),
         _joined(_envelope("approve it", "6004", BOB)), _joined(_envelope("approve it", "6005", from_bot=True)))
    status, out, err = find("approve it")
    assert (status, out) == (1, "") and "someone else" in err
    with_his = '"approve it"\n[User sent audio: /a.ogg]\n\n[Ace] (The user sent a message with no text content)'
    seed(_said("[Bob] approve it", "6001"), _said(with_his, "5001"), session=OTHER)
    monkeypatch.setenv("HERMES_SESSION_ID", OTHER)
    assert find("approve it") == (0, "5001\n", "")


def test_the_configured_owner_decides_in_a_chat_someone_else_opened(home, seed, find):
    """He is known by his id on a message that joined a turn, and from it by his name on the others."""
    (home / "config.yaml").write_text(f"gateway:\n  owner_reach:\n    owner_ids:\n      discord: '{OWNER}'\n")
    seed(_said("open the door", "6001"), _joined(_envelope("[Ace] close the door", "5001")), _said("[Ace] lock the door", "5002"),
         user_id=BOB, origin={**ORIGIN, "user_id": BOB, "user_name": "Bob"})
    assert find("open the door")[:2] == (1, "")
    assert find("close the door") == (0, "5001\n", "")
    assert find("lock the door") == (0, "5002\n", "")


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


def test_json_adds_the_time_and_the_words(seed, find):
    seed(_said("[Ace] land  it", "5001"))
    status, out, _err = find("land it", "--json")
    answer = json.loads(out)
    assert status == 0 and (answer["id"], answer["text"]) == ("5001", "land it") and answer["time"]


def test_steer_origins_pairs_each_origin_with_its_own_words():
    text = f"before {_envelope('one', '1')}\n{_envelope('two', '2')}"
    assert [(origin["message_id"], words.rsplit("\n", 1)[-1]) for origin, words in steer_origins(text)] == [("1", "one"), ("2", "two")]
    assert steer_origins(f"{STEER_ORIGIN_HEADER}\nnot json\nx") == [] == steer_origins(None)
