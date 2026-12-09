"""Needs-input pager: the FIRST destination is the chat of the card's CURRENT
home session (t_de0c88fe). On main a rehomed card, or one made in chat A with an
explicit home B, paged A: its ``origin:`` line won over ``tasks.session_id``.

Everything after the first send is main's: the fallback after a failed send,
the still-waiting re-page, the priority floor and the candidate rule.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from gateway import kanban_watchers as kw
from hermes_cli import kanban_db as kb

ALERTS = kw._NEEDS_INPUT_ALERTS_CHANNEL
LOGS = kw._NEEDS_INPUT_LOGS_CHANNEL
CHAT = {"A": "1553876718639390760", "B": "1566803268141588561",
        "C": "1567000000000000001", "X": "1568000000000000002"}
SID = {"A": "20261209_000000_aaaa", "B": "20261209_000000_bbbb", "C": "20261209_000000_cccc",
       "N": "20261209_000000_nnnn", "X": "20261209_000000_xxxx", "AL": "20261209_000000_alrt",
       "LG": "20261209_000000_logs", "BAD": "20261209_000000_badd"}
E = ["--sev", "error"]  # main's fleet fallback (#alerts) for a card with no chat


def _state_db(path: Path, sessions: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, origin_json TEXT)")
    con.executemany("INSERT INTO sessions VALUES (?, ?)",
                    [(sid, json.dumps(origin)) for sid, origin in sessions.items()])
    con.commit()
    con.close()


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_SESSION_ID", "DISCORD_ALERTS_CHANNEL", "DISCORD_LOGS_CHANNEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(kb, "kanban_home", lambda: home)
    kb.init_db()
    # A, B, C: Discord sessions in the default store; N: a saved session with no
    # chat; X: a session in another profile's store; AL: homed in #alerts.
    _state_db(home / "state.db", {
        SID["A"]: {"platform": "discord", "chat_id": CHAT["A"]},
        SID["B"]: {"platform": "discord", "chat_id": CHAT["B"]},
        SID["C"]: {"platform": "discord", "chat_id": CHAT["C"]},
        SID["N"]: {"platform": "cli", "chat_id": None},
        SID["AL"]: {"platform": "discord", "chat_id": ALERTS},
        SID["LG"]: {"platform": "discord", "chat_id": LOGS},
    })
    _state_db(home / "profiles" / "other" / "state.db",
              {SID["X"]: {"platform": "discord", "chat_id": CHAT["X"]}})
    sends: list = []

    def notify(script, msg, extra, *, profile="default", producer=None):
        sends.append((list(extra), profile))
        return True

    monkeypatch.setattr(kw, "_alert_notify_script", lambda: tmp_path / "notify.py")
    monkeypatch.setattr(kw, "_notify_send", notify)
    return sends


def _origin(kind: str, home: "str | None") -> str:
    """The ``origin:`` line main's create surfaces stamp (F62 Q1 base column)."""
    if kind == "U":
        return "origin: unhomed (no session identity: cron/script/shell) · by user · 2026-12-09"
    if kind == "L":
        return f"origin: cli · session {SID[home]} · 2026-12-09"
    return f"origin: discord A ({CHAT['A']}) · session {SID[home]} · 2026-12-09"  # D: ambient chat A


def _blocked(origin: str, home: "str | None", priority: int) -> str:
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="p", body=origin + "\n\nwhich?", priority=priority,
                             assignee=None, session_id=SID[home] if home else None)
        assert kb.block_task(conn, tid, reason="which?", kind="needs_input")
    return tid


def _rehome(tid: str, home: str) -> None:
    with kb.connect_closing() as conn:  # what `kanban rehome` stamps (rehome_apply)
        assert kb.set_task_session(conn, tid, SID[home])


def _page(sends) -> "tuple | None":
    """First destination of one fresh page, through the real candidate rule."""
    sends.clear()
    with kb.connect_closing() as conn:
        items = kb.needs_input_page_candidates(conn)
    if not items:
        return None
    (item,) = items
    assert kw._send_needs_input_page("default", dict(item))
    extra, profile = sends[0]
    return (extra[1] if extra[0] == "--target" else "E"), profile


# (1) made in chat A, rehomed to session C: the page goes to C's chat.
def test_rehomed_card_pages_the_new_home(board):
    tid = _blocked(_origin("D", "A"), "A", 120)
    assert _page(board) == (CHAT["A"], "default")
    _rehome(tid, "C")
    assert _page(board) == (CHAT["C"], "default")


# (2) made in chat A with explicit home B: the page goes to B's chat.
def test_explicit_home_pages_its_chat_not_the_caller(board):
    _blocked(_origin("D", "B"), "B", 120)
    assert _page(board) == (CHAT["B"], "default")


# (3) home with no resolvable chat: main's pick, the origin chat.
def test_home_without_chat_keeps_the_origin_chat(board):
    _blocked(_origin("D", "N"), "N", 120)
    assert _page(board) == (CHAT["A"], "default")


# (4) home's chat is #alerts: main's pick, the origin chat; with no origin
# chat main pages the #alerts home, and so does this.
def test_alerts_home_keeps_mains_pick(board):
    tid = _blocked(_origin("D", "AL"), "AL", 120)
    assert _page(board) == (CHAT["A"], "default")
    with kb.connect_closing() as conn:
        conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (_origin("L", "AL"), tid))
        conn.commit()
    assert _page(board) == (ALERTS, "default")


# (5) below the floor with no origin chat: no page, even with a home chat.
def test_below_floor_without_origin_chat_still_silent(board):
    _blocked(_origin("L", "B"), "B", 50)
    assert _page(board) is None


# A failed home send falls back exactly as main does (card comment 584632).
@pytest.mark.parametrize("priority", [120, 50])
def test_failed_home_send_keeps_mains_fallback(board, monkeypatch, priority):
    sends = []

    def notify(script, msg, extra, *, profile="default", producer=None):
        sends.append(list(extra))
        return extra != ["--target", CHAT["B"]]

    monkeypatch.setattr(kw, "_notify_send", notify)
    _blocked(_origin("D", "B"), "B", priority)
    with kb.connect_closing() as conn:
        (item,) = kb.needs_input_page_candidates(conn)
    assert kw._send_needs_input_page("default", dict(item))
    assert sends == [["--target", CHAT["B"]], E]
    sends.clear()
    assert kw._send_needs_input_page("default", dict(item, alerts_first_due=False), True)
    assert sends == [["--target", CHAT["B"]], ["--target", LOGS]]


# (6) F62 Q1 rows (main's create surfaces: what each stamps as origin line and
# home), p120 and p50, before and after `rehome` to C. Head = the home's chat
# where it resolves, else main's pick; None = no page.
_A, _B, _X = (CHAT["A"], "default"), (CHAT["B"], "default"), (CHAT["X"], "other")
_C = (CHAT["C"], "default")
F62_ROWS = [
    # surface, explicit home, origin kind, stored home, p120 before, p50 before
    ("shell", None, "U", None, ("E", "default"), None),
    ("shell", "A", "L", "A", _A, None),
    ("shell", "B", "L", "B", _B, None),
    ("shell", "N", "L", "N", ("E", "default"), None),
    ("shell", "X", "L", "X", _X, None),
    ("cli-ambient-A", None, "D", "A", _A, _A),
    ("cli-ambient-A", "A", "D", "A", _A, _A),
    ("cli-ambient-A", "B", "D", "B", _B, _B),
    ("cli-ambient-A", "N", "D", "N", _A, _A),
    ("cli-ambient-A", "X", "D", "X", _X, _X),
    ("slash-A", None, "L", "A", _A, None),
    ("slash-A", "A", "L", "A", _A, None),
    ("slash-A", "B", "L", "B", _B, None),
    ("slash-A", "N", "L", "N", ("E", "default"), None),
    ("slash-A", "X", "L", "X", _X, None),
    ("tool-A", None, "D", "A", _A, _A),
    ("tool-A", "A", "D", "A", _A, _A),
    ("tool-A", "B", "D", "B", _B, _B),
    ("tool-A", "N", "D", "N", _A, _A),
    ("tool-A", "X", "D", "A", _A, _A),  # the tool drops X and homes the card to A
]


@pytest.mark.parametrize("surface, explicit, kind, stored, p120, p50", F62_ROWS,
                         ids=[f"{r[0]}-home-{r[1]}" for r in F62_ROWS])
@pytest.mark.parametrize("priority", [120, 50])
def test_f62_q1_rows(board, surface, explicit, kind, stored, p120, p50, priority):
    tid = _blocked(_origin(kind, stored), stored, priority)
    want = p120 if priority >= 100 else p50
    assert _page(board) == want
    if stored is None:
        return  # unhomed shell card: no rehome row (F62 "n/a")
    _rehome(tid, "C")
    # After rehome every candidate pages C; a p50 card with no origin chat
    # stays below the floor and silent, as on main.
    assert _page(board) == (_C if want is not None else None)


# r1 (1): the home lookup cannot drop a page. A store whose sessions table has
# no origin_json raises IndexError inside session_home_target; the card pages
# its origin chat (main's route) and the next group of the tick still sends.
def test_failed_home_lookup_keeps_mains_route_and_the_rest_of_the_tick(board, tmp_path):
    bad = tmp_path / ".hermes" / "profiles" / "bad" / "state.db"
    bad.parent.mkdir(parents=True)
    con = sqlite3.connect(bad)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    con.execute("INSERT INTO sessions VALUES (?)", (SID["BAD"],))
    con.commit()
    con.close()
    _blocked(_origin("D", "BAD"), "BAD", 120)  # origin chat A, home in the bad store
    _blocked(_origin("L", "B"), "B", 120)      # healthy: no origin chat, home B
    with kb.connect_closing() as conn:
        cards = [("default", item) for item in kb.needs_input_page_candidates(conn)]
    assert len(cards) == 2
    board.clear()
    pager = kw._NeedsInputPager(tmp_path / "ledger.json")
    assert pager.observe(cards, kw._send_needs_input_page, {"default"}, now=1000.0) == 2
    assert sorted(extra[1] for extra, _ in board) == sorted([CHAT["A"], CHAT["B"]])


def _origin_chat(name: str, chat: str, home: str) -> str:
    return f"origin: discord {name} ({chat}) · session {SID[home]} · 2026-12-09"


# r1 (2): an origin of #alerts keeps main's routing whole, first page and
# still-waiting, above and below the floor (main never sends --target ALERTS
# as a "home" send; it routes by floor and first_due).
@pytest.mark.parametrize("priority, first_due, want", [
    (150, True, ["--target", ALERTS]),
    (150, False, ["--target", LOGS]),
    (50, True, ["--target", LOGS]),
    (50, False, ["--target", LOGS]),
])
def test_alerts_origin_with_home_b_is_routed_as_main(board, priority, first_due, want):
    _blocked(_origin_chat("alerts", ALERTS, "B"), "B", priority)
    with kb.connect_closing() as conn:
        (item,) = kb.needs_input_page_candidates(conn)
    board.clear()
    assert kw._send_needs_input_page("default", dict(item, alerts_first_due=first_due),
                                     not first_due)
    assert board == [(want, "default")]


# r1 (2): an origin of #logs keeps main's routing (a direct #logs send).
def test_logs_origin_with_home_b_is_routed_as_main(board):
    _blocked(_origin_chat("logs", LOGS, "B"), "B", 120)
    assert _page(board) == (LOGS, "default")


# r1 (2): a home that resolves to #logs is never paged directly: origin A, as main.
def test_logs_home_keeps_the_origin_chat(board):
    _blocked(_origin("D", "LG"), "LG", 120)
    assert _page(board) == (CHAT["A"], "default")
