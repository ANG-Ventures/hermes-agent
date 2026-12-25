"""The dashboard's "Needs you" list: off by default, reads saved questions and the owner's cards."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import ask_store
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_needs_you import spoken
from tests.plugins.test_kanban_dashboard_plugin import _load_plugin_router

URL = "/api/plugins/kanban/needs-you"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / ".hermes"
    path.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return path


@pytest.fixture
def client(home):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


OWNER = "discord:\n  ask_owner_id: '42'\n"


def _on(home, owners=OWNER, lane="human:alex"):
    (home / "config.yaml").write_text(f"dashboard:\n  kanban:\n    needs_you: {lane}\n{owners}")


def _save(home, asked_at, *questions, user_id="42", key="agent:main:discord:thread:5:5"):
    record = ask_store.new_record(
        [{"choices": ["Yes, ship it", "Wait"], "irreversible": False, "prefix": "", **q} for q in questions],
        user_id=user_id, session_key=key)
    record["asked_at"] = asked_at
    ask_store.write(ask_store.asks_dir(home) / f"{record['id']}.json", record)


def test_off_by_default(client, home):
    _save(home, 1, {"question": "Ship?"})
    assert client.get(URL).status_code == 404
    assert client.get("/api/plugins/kanban/config").json()["needs_you"] is False


@pytest.mark.parametrize("lane, status", [
    ("human", 200), ("Human:Alex", 200), ("'human:'", 404), ("coder", 404), ("humanoid", 404), ("true", 404)])
def test_only_a_human_lane_switches_the_list_on(client, home, lane, status):
    _on(home, lane=lane)
    assert client.get(URL).status_code == status
    assert client.get("/api/plugins/kanban/config").json()["needs_you"] is (status == 200)


def test_open_questions_of_every_agent_newest_first(client, home):
    _on(home)
    _save(home, 100, {"question": "Old?"}, {"question": "Settled?", "closed_at": 5.0})
    _save(home / "profiles" / "work", 200, {
        "question": "New?", "blocks": "The release", "link": "https://x.test/a.png", "irreversible": True})
    data = client.get(URL).json()
    assert [r["question"] for r in data["rows"]] == ["New?", "Old?"]
    new, old = data["rows"]
    assert new["blocks"] == "The release" and new["irreversible"] is True
    assert new["link"] == {"url": "https://x.test/a.png", "image": True}
    assert [o["recommended"] for o in old["options"]] == [True, False]
    assert data["unread"] == [] and data["left_out"] == []


def test_records_saved_before_the_list_existed_are_shown(client, home):
    _on(home)
    directory = ask_store.asks_dir(home)
    directory.mkdir(parents=True)
    (directory / "a.json").write_text(json.dumps({
        "id": "a", "user_id": "42", "session_key": "agent:main:discord:dm:5",
        "questions": [{"question": "Q?", "choices": ["A", "B"], "irreversible": False, "prefix": "", "answer": None}]}))
    (directory / "b.json").write_text("{broken")
    data = client.get(URL).json()
    assert [r["question"] for r in data["rows"]] == ["Q?"]
    assert data["rows"][0]["asked_at"] > 0
    assert data["unread"] == ["saved question b"]


def test_only_questions_put_to_the_owner_on_that_platform_are_listed(client, home):
    _on(home, OWNER + "slack:\n  ask_owner_id: U42\n")
    _save(home, 1, {"question": "Mine?"})
    _save(home, 2, {"question": "Theirs?"}, {"question": "Theirs too?"}, {"question": "Settled?", "closed_at": 5.0}, user_id="77")
    _save(home, 3, {"question": "Bot turn?"}, user_id="")
    _save(home, 4, {"question": "Slack, mine?"}, user_id="U42", key="agent:main:slack:dm:T1AA:D1AA")
    _save(home, 5, {"question": "Slack, theirs?"}, user_id="U77", key="agent:main:slack:dm:T1AA:D2AA")
    _save(home, 6, {"question": "Telegram?"}, user_id="77", key="agent:main:telegram:dm:77")
    _save(home, 7, {"question": "Same number elsewhere?"}, user_id="42", key="agent:main:telegram:dm:42")
    _save(home, 8, {"question": "No chat?"}, key="k")
    data = client.get(URL).json()
    assert [r["question"] for r in data["rows"]] == ["Slack, mine?", "Mine?"]
    assert data["left_out"] == [
        "4 not put to you (to somebody else, or in a turn no person started)",
        "2 from telegram, where your user id is not set (telegram.ask_owner_id)",
        "1 whose chat could not be told from its record"]


def test_without_an_owner_id_no_question_is_listed(client, home):
    _on(home, owners="")
    _save(home, 1, {"question": "Whose?"})
    data = client.get(URL).json()
    assert data["rows"] == []
    assert data["left_out"] == ["1 from discord, where your user id is not set (discord.ask_owner_id)"]


GOOD = {"question": "Q?", "choices": ["A", "B"], "irreversible": False, "prefix": "", "answer": None}


@pytest.mark.parametrize("change", [
    [], {}, None, 7, {"questions": []}, {"questions": {}}, {"questions": ["Q?"]}, {"id": None}, {"session_key": None},
    {"asked_at": "today"}, {"asked_at": float("nan")},
    *({"questions": [{k: v for k, v in GOOD.items() if k != gone}]} for gone in ("question", "choices", "irreversible", "answer")),
    {"questions": [{**GOOD, "choices": []}]}, {"questions": [{**GOOD, "choices": [1, 2]}]},
    {"questions": [{**GOOD, "blocks": {"a": 1}}]},
    {"id": "\ud83d"}, {"questions": [{**GOOD, "choices": ["A", "\ud83d"]}]},  # half an emoji: not UTF-8
    *({"questions": [{**GOOD, key: "hi \ud83d"}]} for key in ("question", "blocks", "link"))])
def test_a_saved_file_of_the_wrong_shape_is_named_not_fatal(client, home, change):
    _on(home)
    _save(home, 1, {"question": "Fine?"})
    record = {"id": "bad", "user_id": "42", "session_key": "agent:main:discord:dm:5", "asked_at": 2.0, "questions": [GOOD]}
    bad = {**record, **change} if change and isinstance(change, dict) else change
    (ask_store.asks_dir(home) / "bad.json").write_text(json.dumps(bad))
    data = client.get(URL).json()
    assert [r["question"] for r in data["rows"]] == ["Fine?"]
    assert data["unread"] == ["saved question bad"]


def test_a_saved_file_nested_too_deep_is_named_not_fatal(client, home):
    _on(home)
    _save(home, 1, {"question": "Fine?"})
    (ask_store.asks_dir(home) / "deep.json").write_text("[" * 100_000 + "]" * 100_000)
    data = client.get(URL).json()
    assert [r["question"] for r in data["rows"]] == ["Fine?"]
    assert data["unread"] == ["saved question deep"]


def test_only_owner_cards_that_wait_on_the_owner(client, home):
    _on(home)
    with kbc.connect(board="default") as conn:
        mine = kb.create_task(conn, title="Plug the board in", assignee="human:alex",
                              body="See https://discord.com/channels/1/2 and https://x.test/page.")
        kb.create_task(conn, title="Flash the board", assignee="coder", parents=[mine])
        found_by = kb.create_task(conn, title="Survey", assignee="coder")
        kb.link_tasks(conn, found_by, mine, kind="derived-from")  # provenance: neither holds it back nor waits
        kb.link_tasks(conn, mine, kb.create_task(conn, title="Side note", assignee="coder"), kind="derived-from")
        other = kb.create_task(conn, title="Order parts", assignee="coder")
        kb.create_task(conn, title="Not yet", assignee="human:alex", parents=[other])
        kb.create_task(conn, title="Somebody else", assignee="human:sam")
    rows = client.get(URL).json()["rows"]
    assert [r["question"] for r in rows] == ["Plug the board in"]
    assert rows[0]["blocks"] == "Flash the board"
    assert rows[0]["link"] == {"url": "https://x.test/page", "image": False}
    assert not any(o["recommended"] for o in rows[0]["options"])


def test_triage_shows_only_the_card_that_kept_blocking_on_the_owner(client, home):
    _on(home)
    with kbc.connect(board="default") as conn:
        kb.create_task(conn, title="Loose idea", assignee="human:alex", triage=True)
        stuck = kb.create_task(conn, title="Pick a vendor", assignee="human:alex", triage=True)
        conn.execute("UPDATE tasks SET block_kind = 'needs_input' WHERE id = ?", (stuck,))
        conn.commit()
    assert [r["question"] for r in client.get(URL).json()["rows"]] == ["Pick a vendor"]


KEY = "agent:main:discord:thread:5:5"


def _session(home, name, scope):
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    home.mkdir(parents=True, exist_ok=True)
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id=f"s-{scope}", source="discord", session_key=KEY, origin={
            "platform": "discord", "chat_id": "5", "chat_name": name, "scope_id": scope}))


def test_chat_link_comes_from_the_profile_that_saved_the_question(client, home):
    _on(home)
    work = home / "profiles" / "work"
    _session(home, "Root / #bench", "9")
    _session(work, "Work / #bench", "8")
    _save(home, 1, {"question": "Root?"})
    _save(work, 2, {"question": "Work?"})
    assert [r["chat"] for r in client.get(URL).json()["rows"]] == [
        {"name": "Work / #bench", "url": "https://discord.com/channels/8/5"},
        {"name": "Root / #bench", "url": "https://discord.com/channels/9/5"}]


@pytest.mark.parametrize("asked_in, known_in", [(".", "profiles/work"), ("profiles/work", ".")])
def test_another_profiles_chat_is_never_shown(client, home, asked_in, known_in):
    _on(home)
    _session(home / known_in, "Other / #bench", "8")
    _save(home / asked_in, 1, {"question": "Q?"})
    assert [r["chat"] for r in client.get(URL).json()["rows"]] == [None]


def test_a_cards_chat_is_found_in_whichever_profile_has_the_session(client, home):
    _on(home)
    _session(home / "profiles" / "work", "Work / #bench", "8")
    with kbc.connect(board="default") as conn:
        kb.create_task(conn, title="Plug it in", assignee="human:alex", session_id="s-8")
    assert [r["chat"]["name"] for r in client.get(URL).json()["rows"]] == ["Work / #bench"]


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///etc/passwd", "https://", "https://[::1", None])
def test_only_web_addresses_reach_the_page(client, home, url):
    _on(home)
    _save(home, 1, {"question": "Q?", "link": url})
    assert client.get(URL).json()["rows"][0]["link"] is None


@pytest.mark.parametrize("choices, says", [
    (["A: only if idle", "Middle: 15 minutes", "Don't build it; keep the list"], ["A", "Middle", "Don't build it"]),
    (["Yes, now", "Yes, later"], ["option 1", "option 2"]),
    (["Stuffy", "Keep Stale Air"], ["Stuffy", "Keep Stale Air"]),
])
def test_every_option_has_a_short_distinct_spoken_answer(choices, says):
    assert spoken(choices) == says


def test_page_example_and_read_only_rows():
    """Real functions from the bundle: no button in a row, and the example reply never goes against a
    recommendation or answers an irreversible question."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    root = Path(__file__).resolve().parents[2]
    probe = Path(__file__).parent / "fixtures" / "kanban_needs_you_probe.js"
    result = subprocess.run([node, str(probe), str(root / "plugins/kanban/dashboard/dist/index.js")],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0 and "PASS" in result.stdout, result.stdout + result.stderr
