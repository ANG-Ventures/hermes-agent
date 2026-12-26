"""What a Linear board refuses, and why a card is held, on the CLI and the worker tools (t_88264f0a).

Before: ``boards rm`` archived an enrolled board and left its issues in Linear with no board; ``show``, ``list``,
``kanban_show`` and ``kanban_list`` said nothing about a hold, so a card nobody could claim looked ready.

Offline: Linear is W1's recorded GraphQL fake; synthetic boards and text in ``tmp_path``.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_holds as klh
from hermes_cli import kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_backend_switch import _home
from tests.hermes_cli.test_kanban_linear_backend_switch import cli as board_cli
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _conflicted_card, _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SECRET_WORDS = "synthetic refused text"


@pytest.fixture
def fake(monkeypatch):
    transport = FakeLinear()
    _inject(monkeypatch, transport)
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    return transport


@pytest.fixture
def synced(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    """An enrolled board with one confirmed, ready card."""
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        card = kb.create_task(conn, title="alpha card", body="synthetic fixture note", assignee="lane-a")
    assert cli("linear-sync")["exit"] == 0
    return card


@contextlib.contextmanager
def _db():
    with contextlib.closing(kb.connect()) as conn:
        yield conn


def _surfaces(card: str, monkeypatch) -> dict:
    """The hold of ``card`` as each surface tells it (None: nothing said)."""
    from tools import kanban_tools as kt
    monkeypatch.setattr(kt, "_require_orchestrator_tool", lambda name: None)
    show, listed = cli("show", card, "--json"), cli("list", "--json", "--archived")
    assert show["exit"] == listed["exit"] == 0, (show, listed)
    rows = {t["id"]: t for t in json.loads(listed["stdout"])}
    tool_rows = {t["id"]: t for t in json.loads(kt._handle_list({"board": "default", "all": True,
                                                                 "include_archived": True}))["tasks"]}
    return {"show": json.loads(show["stdout"]).get("linear_hold"), "list": rows[card].get("linear_hold"),
            "kanban_show": json.loads(kt._handle_show({"task_id": card, "board": "default"}))["task"].get("linear_hold"),
            "kanban_list": tool_rows[card].get("linear_hold")}


def _said(card: str, monkeypatch, code: str, detail: str = "") -> str:
    """Every surface tells the same hold, once, with its code and one sentence. Returns the sentence."""
    told = _surfaces(card, monkeypatch)
    first = told["show"]
    assert first is not None and all(t == first for t in told.values()), told
    assert first["code"] == code and detail in first["detail"], first
    assert first["text"].endswith(".") and first["text"].count(". ") == 0, first
    line = f"{code}{' (' + first['detail'] + ')' if first['detail'] else ''}: {first['text']}"
    text = cli("show", card)["stdout"]
    assert f"  held:      {line}\n" in text, text
    rows = [row for row in cli("list", "--all")["stdout"].splitlines() if f" {card} " in row]
    assert len(rows) == 1 and rows[0].endswith(f"[HELD {line}]"), rows
    return first["text"]


def _silent(card: str, monkeypatch) -> None:
    assert set(_surfaces(card, monkeypatch).values()) == {None}
    assert "held:" not in cli("show", card)["stdout"] and "[HELD" not in cli("list", "--all")["stdout"]


def _conflict(card: str, reason: str) -> None:
    with _db() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO kanban_linear_out_conflict (kind, key, generation, reason) VALUES ('card', ?, 0, ?)",
                     (card, reason))


def _refused_claim(card: str, reason: str) -> None:
    with _db() as conn, kb.write_txn(conn):
        kb._append_event(conn, card, "claim_rejected", {"reason": reason})


# --- 1. show / list -----------------------------------------------------------------------------------------------------

def test_a_confirmed_card_and_a_sqlite_board_say_nothing(synced, monkeypatch):
    _silent(synced, monkeypatch)


def test_on_a_sqlite_board_the_output_is_unchanged_and_linear_is_never_loaded(tmp_path, monkeypatch, fake):
    with contextlib.closing(_cli_board(tmp_path, monkeypatch, backend="hermes")) as conn:
        card = kb.create_task(conn, title="alpha card", body="")
        monkeypatch.setattr(lo, "linear_settings", lambda c: pytest.fail("read Linear settings of a SQLite board"))
        assert klh.holds(conn, [kb.get_task(conn, card)]) == {}
    _silent(card, monkeypatch)


def test_a_pending_send_is_said_until_linear_confirms_it(synced, fake, monkeypatch):
    with _db() as conn:
        kb.edit_task(conn, synced, body="synthetic record green")
    assert "not confirmed in Linear yet" in _said(synced, monkeypatch, lo.REFUSE_PENDING)
    assert cli("linear-sync")["exit"] == 0
    _silent(synced, monkeypatch)


def test_a_person_edit_hold_names_the_field_and_the_child_names_its_parent(tmp_path, monkeypatch, fake):
    card, _iid = _conflicted_card(tmp_path, monkeypatch, fake)
    with _db() as conn:
        child = kb.create_task(conn, title="child card", body="", parents=[card])
    n = len(fake.requests)
    text = _said(card, monkeypatch, lo.REFUSE_CONFLICT, "person_edit")
    assert "A person changed this card in Linear" in text and "linear-release" in text
    assert "synthetic person text" not in json.dumps(_surfaces(card, monkeypatch))
    _said(child, monkeypatch, lo.REFUSE_PARENT_CONFLICT, card)
    assert fake.requests[n:] == []                       # show and list ask Linear nothing


def test_a_status_request_shows_both_statuses(synced, monkeypatch):
    with _db() as conn:
        lo.status_request(conn, synced, "ready", "Done")
    assert "status was moved in Linear" in _said(synced, monkeypatch, lo.REFUSE_CONFLICT,
                                                 "status_request local=ready linear=Done")


@pytest.mark.parametrize("reason", ["readback_mismatch", lo.ORIGIN_LINE, "native_text_rejected", "a_later_reason x"])
def test_every_other_conflict_has_a_sentence(synced, monkeypatch, reason):
    _conflict(synced, reason)
    _said(synced, monkeypatch, lo.REFUSE_CONFLICT, reason)


@pytest.mark.parametrize("code", ["linear_native_unknown", "linear_native_blocked", "linear_status_request"])
def test_what_only_linear_knows_is_said_from_the_last_refused_claim(synced, monkeypatch, code):
    _refused_claim(synced, code)
    _said(synced, monkeypatch, code, "last claim ")
    with _db() as conn, kb.write_txn(conn):
        kb._append_event(conn, synced, "claimed", {})    # a claim that went through ends it
    _silent(synced, monkeypatch)


def test_a_claim_refused_for_unfinished_parents_is_no_linear_hold(synced, monkeypatch):
    _refused_claim(synced, "parents_not_done")
    _silent(synced, monkeypatch)


@pytest.mark.parametrize("field", ["body", "comment"])
def test_a_withheld_text_is_named_and_never_printed(synced, monkeypatch, field):
    with _db() as conn:
        if field == "body":
            kb.edit_task(conn, synced, body=SECRET_WORDS)
            kind, key, label = "card", synced, "body"
        else:
            key = str(kb.add_comment(conn, synced, "lane-a", SECRET_WORDS))
            kind, label = "comment", f"comment:{key}"
        with kb.write_txn(conn):                         # what the sync that refused it writes down
            conn.execute(lo.SECRET_SCHEMA)
            conn.execute("INSERT INTO kanban_linear_out_secret VALUES (?, ?, ?, ?)",
                         (kind, key, field, lo.text_hash(SECRET_WORDS)))
    _said(synced, monkeypatch, f"egress:secret_pattern:{label}")
    assert SECRET_WORDS not in json.dumps(_surfaces(synced, monkeypatch)["show"])
    assert SECRET_WORDS not in cli("list")["stdout"]
    if field == "body":                                  # the refusal was of that exact text only
        with _db() as conn:
            kb.edit_task(conn, synced, body="synthetic record green")
        _said(synced, monkeypatch, lo.REFUSE_PENDING)


def test_a_board_that_needs_repair_says_so_on_open_cards(synced, monkeypatch):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("default: linear", "default: hermes"), encoding="utf-8")
    _said(synced, monkeypatch, lo.REFUSE_REPAIR)


def test_unreadable_linear_records_are_said_not_hidden(synced, monkeypatch):
    with _db() as conn:
        conn.execute("DROP TABLE kanban_linear_out_conflict")
        held = klh.holds(conn, [kb.get_task(conn, synced)])[synced]
    assert (held.code, held.detail) == ("linear_unreadable", "OperationalError")


# --- 2. hard delete and boards rm ---------------------------------------------------------------------------------------

def test_archive_rm_is_refused_on_linear_with_the_store_sentence(synced):
    assert cli("archive", synced)["exit"] == 0
    step = cli("archive", "--rm", synced)
    assert step["exit"] == 1 and step["stderr"].endswith(
        f"kanban: refused: {synced} is on a board enrolled in Linear, where cards are never hard-deleted; "
        "archive it instead\n"), step
    with _db() as conn:
        assert kb.get_task(conn, synced).status == "archived"


BOARD = "synthetic-house"


@pytest.mark.parametrize("argv", [("rm", BOARD), ("rm", BOARD, "--delete"), ("delete", BOARD)])
def test_boards_rm_refuses_an_enrolled_board_until_it_is_unenrolled(tmp_path, monkeypatch, argv):
    from hermes_cli import kanban_linear_rebuild as klr
    _home(tmp_path, monkeypatch, "h", linear=True, board=BOARD)
    path = kb._board_db_path_ignoring_pin(BOARD)
    step = board_cli("boards", *argv, board=BOARD)
    assert step["exit"] == 1 and "enrolled in Linear" in step["stderr"], step
    assert f"hermes kanban --board {BOARD} linear-unenrol" in step["stderr"] and path.is_file()
    with contextlib.closing(kb.connect(board=BOARD)) as conn:
        klr.unenrol(conn)
    step = board_cli("boards", *argv, board=BOARD)
    assert step["exit"] == 0 and not path.exists(), step


def test_boards_rm_on_a_sqlite_board_and_on_a_copy_of_another_boards_file_still_works(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, "h", linear=True, board=BOARD)
    for slug in ("synthetic-plain", "synthetic-copy"):
        kb.create_board(slug)
    copy = kb._board_db_path_ignoring_pin("synthetic-copy")
    with contextlib.closing(kb.connect(board=BOARD)) as src, contextlib.closing(kb.connect(board="synthetic-copy")) as dst:
        src.backup(dst)                                  # an import: enrolled as BOARD, whose issues these are
    for slug in ("synthetic-plain", "synthetic-copy"):
        step = board_cli("boards", "rm", slug, board=slug)
        assert step["exit"] == 0 and "archived" in step["stdout"], step
    assert not copy.exists() and kb._board_db_path_ignoring_pin(BOARD).is_file()
