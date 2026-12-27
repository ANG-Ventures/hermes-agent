"""A card records what started it and what the owner will notice; a create without them asks once and still succeeds."""
import json
import re
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_graph as kbg
from hermes_cli import kanban_records_schema as krs
from hermes_cli import kanban_started_by as ksb

MESSAGE = "1586290210092748841"
CHAT = "1571658620075253912"
ASK = "please say what started this card"


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()


def _create(*args):
    out = kc.run_slash("--board default create " + " ".join(args))
    assert "Created t_" in out, out
    return re.search(r"Created (t_\w+)", out).group(1), out


def _card(task_id):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, task_id)


def _facts(task_id):
    with kbc.connect_closing() as conn:
        return krs.card_origin(conn, task_id)


def test_both_facts_given_are_stored_and_nothing_is_asked(board):
    tid, out = _create("'x'", f"--started-by owner-ask:{MESSAGE}", "--owner-notices 'the page loads faster'")
    assert ASK not in out
    assert _facts(tid) == {"started_by": "owner-ask", "message_id": MESSAGE, "started_by_source": "flag",
                           "owner_notices": "the page loads faster"}
    assert f"owner-ask (message {MESSAGE}, from flag); owner will notice: the page loads faster" in kc.run_slash(
        f"--board default show {tid}")


def test_list_json_says_what_started_each_card_that_has_it_recorded(board):
    asked, _ = _create("'x'", f"--started-by owner-ask:{MESSAGE}")
    noticed, _ = _create("'y'", "--owner-notices 'the page loads faster'")
    plain, _ = _create("'z'")
    rows = {row["id"]: row for row in json.loads(kc.run_slash("--board default list --json"))}
    assert rows[asked]["card_origin"] == _facts(asked)
    assert rows[asked]["card_origin"]["message_id"] == MESSAGE
    assert rows[noticed]["card_origin"] == _facts(noticed)
    assert "card_origin" not in rows[plain]


@pytest.mark.parametrize("extra", ["", "--started-by because", "--started-by ''", "--owner-notices ''"])
def test_a_create_without_them_succeeds_and_prints_one_line(board, extra):
    tid, out = _create("'fix the parser'", extra)
    assert len([line for line in out.splitlines() if ASK in line]) == 1
    assert f"hermes kanban edit {tid} --started-by" in out
    assert _facts(tid)["started_by"] is None


@pytest.mark.parametrize("card, want", [
    ({"title": "Main red: app_repos_tests fails"}, ("pipeline-repair", None, "producer")),
    ({"title": "main CI red on x/y", "created_by": "ci-fail-owner-route"}, ("pipeline-repair", None, "producer")),
    ({"title": "x", "idempotency_key": "main-red:abc"}, ("pipeline-repair", None, "producer")),
    ({"title": "x", "signature": "main-tip-red:repo/unit"}, ("pipeline-repair", None, "producer")),
    # The producer decides even when its card quotes the owner.
    ({"title": "main red: y", "body": f"Discord {MESSAGE}"}, ("pipeline-repair", None, "producer")),
    ({"title": "x", "body": f"Owner's order (Discord {MESSAGE}): do it"}, ("owner-ask", MESSAGE, "body")),
    ({"title": "x", "body": f"Ace msg{MESSAGE}"}, ("owner-ask", MESSAGE, "body")),
    ({"title": "x", "body": f"origin: discord #apollo ({CHAT}) message {CHAT}"}, None),
    ({"title": "x", "body": f"see Discord thread {CHAT}"}, None),
    ({"title": "x", "body": f"Mint authority: Ace, \"card it\", Discord {MESSAGE}."}, None),
    ({"title": "Red light stays on in the main hall"}, None),
])
def test_known_sources_are_derived(card, want):
    assert ksb.derive(card) == want


def test_the_minter_wins_over_the_derived_class_and_the_cited_message_is_kept(board):
    tid, _ = _create("'x'", f"--body 'Ace reported it, Discord {MESSAGE}'", "--started-by 'owner fault'")
    assert _facts(tid)["started_by"] == "owner-fault"
    assert _facts(tid)["message_id"] == MESSAGE
    tid, _ = _create("'main red: another'", "--started-by found-fault")
    assert _facts(tid)["started_by"] == "found-fault"


def test_a_stated_short_telegram_message_id_is_kept(board):
    tid, out = _create("'x'", "--started-by owner-fault:48884", "--owner-notices nothing")
    assert ASK not in out
    assert (_facts(tid)["started_by"], _facts(tid)["message_id"]) == ("owner-fault", "48884")


def test_edit_replaces_a_fact_and_refuses_an_unknown_class(board):
    tid, _ = _create("'main red: z'")
    assert "expected one of" in kc.run_slash(f"--board default edit {tid} --started-by because")
    kc.run_slash(f"--board default edit {tid} --started-by upkeep --owner-notices Nothing.")
    assert _facts(tid) == {"started_by": "upkeep", "message_id": None, "started_by_source": "flag",
                           "owner_notices": "nothing"}


def test_json_create_carries_the_facts_and_the_ask(board):
    out = json.loads(kc.run_slash("--board default create 'main red: q' --json"))
    assert out["card_origin"]["started_by"] == "pipeline-repair"
    assert "--owner-notices" in out["card_origin"]["ask"] and "--started-by" not in out["card_origin"]["ask"]


def test_the_tool_stores_them_and_never_refuses_a_bad_value(board, monkeypatch):
    from tools.kanban_tools import _handle_create

    good = json.loads(_handle_create({"title": "a", "assignee": "w", "board": "default", "unhomed": True,
                                      "started_by": "upkeep", "owner_notices": "nothing"}))
    assert "card_origin_ask" not in good
    assert _facts(good["task_id"])["started_by"] == "upkeep"
    bad = json.loads(_handle_create({"title": "b", "assignee": "w", "board": "default", "unhomed": True,
                                     "started_by": 7}))
    assert ASK in bad["card_origin_ask"]


def test_decomposition_children_take_the_roots_start(board):
    with kbc.connect_closing() as conn:
        root = kb.create_task(conn, title="big", body=f"Discord {MESSAGE}", triage=True)
        children = kbg.decompose_triage_task(conn, root, root_assignee="w", children=[
            {"title": "part", "assignee": "w"}, {"title": "main red: part two", "assignee": "w"}])
        first, second = (krs.card_origin(conn, c) for c in children)
    assert (first["started_by"], first["message_id"], first["started_by_source"]) == (
        "owner-ask", MESSAGE, "inherited")
    assert second["started_by"] == "pipeline-repair"


def test_a_refused_fact_leaves_the_other_edits_undone(board):
    tid, _ = _create("'x'")
    before = _card(tid).priority
    assert "expected one of" in kc.run_slash(f"--board default edit {tid} --asap --started-by typo")
    assert _card(tid).priority == before


def test_restating_the_class_keeps_the_message_and_a_new_class_drops_it(board):
    tid, _ = _create("'x'", f"--started-by owner-ask:{MESSAGE}")
    kc.run_slash(f"--board default edit {tid} --started-by owner-ask")
    assert _facts(tid)["message_id"] == MESSAGE
    kc.run_slash(f"--board default edit {tid} --started-by upkeep")
    assert _facts(tid)["message_id"] is None


def test_what_the_minter_said_about_the_root_beats_a_childs_title(board):
    with kbc.connect_closing() as conn:
        root = kb.create_task(conn, title="big", triage=True, started_by=f"owner-ask:{MESSAGE}")
        child, = kbg.decompose_triage_task(conn, root, root_assignee="w", children=[
            {"title": "Investigate main-red alert", "assignee": "w"}])
        have = krs.card_origin(conn, child)
    assert (have["started_by"], have["message_id"]) == ("owner-ask", MESSAGE)


def test_a_long_notice_is_kept_whole(board):
    line = "word " * 80 + "end"
    tid, _ = _create("'x'", f"--owner-notices '{line}'")
    assert _facts(tid)["owner_notices"] == line


@pytest.mark.parametrize("scan", [
    lambda: ksb.owner_message_id("discord" + " " * 16_000 + "x"),
    lambda: ksb.owner_message_id("mint authority " * 2_000 + f"msg {MESSAGE} " * 2_000),
    lambda: ksb.parse("a" + " " * 1_000 + "!"),
    lambda: ksb.parse("a " * 8_000 + "!"),
])
def test_a_hostile_text_is_read_in_linear_time(scan):
    started = time.thread_time()  # CPU time: a busy runner does not fail it
    assert scan() is None
    assert time.thread_time() - started < 0.5


def test_a_create_reads_the_text_before_it_takes_the_write_lock(board, monkeypatch):
    locked = []
    with kbc.connect_closing() as conn:
        real = ksb.facts
        monkeypatch.setattr(ksb, "facts", lambda *a: locked.append(conn.in_transaction) or real(*a))
        tid = kb.create_task(conn, title="x", body=f"Discord {MESSAGE}")
    assert locked == [False]
    assert _facts(tid)["message_id"] == MESSAGE


def test_a_create_that_returns_an_existing_card_says_the_facts_were_not_stored(board):
    same = "--idempotency-key k --started-by upkeep --owner-notices"
    tid, out = _create("'x'", same, "nothing")
    assert ASK not in out
    again, out = _create("'x'", same, "'faster pages'")
    assert again == tid and _facts(tid)["owner_notices"] == "nothing"
    assert "already existed and what you gave was not stored" in out
    assert "--owner-notices" in out and "--started-by" not in out
