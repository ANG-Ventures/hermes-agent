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


def _on(home, extra=""):
    (home / "config.yaml").write_text(f"dashboard:\n  kanban:\n    needs_you: human:alex\n{extra}")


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
    assert data["unread"] == []


def test_records_saved_before_the_list_existed_are_shown(client, home):
    _on(home)
    directory = ask_store.asks_dir(home)
    directory.mkdir(parents=True)
    (directory / "a.json").write_text(json.dumps({
        "id": "a", "user_id": "42", "session_key": "k",
        "questions": [{"question": "Q?", "choices": ["A", "B"], "irreversible": False, "prefix": "", "answer": None}]}))
    (directory / "b.json").write_text("{broken")
    data = client.get(URL).json()
    assert [r["question"] for r in data["rows"]] == ["Q?"]
    assert data["rows"][0]["asked_at"] > 0
    assert data["unread"] == ["saved question b"]


def test_somebody_elses_question_is_left_out(client, home):
    _on(home, "discord:\n  ask_owner_id: '42'\n")
    _save(home, 1, {"question": "Mine?"})
    _save(home, 2, {"question": "Theirs?"}, user_id="77")
    _save(home, 3, {"question": "From cron?"}, user_id="system:cron")
    _save(home, 4, {"question": "Telegram?"}, user_id="77", key="agent:main:telegram:dm:77")  # another id space
    assert [r["question"] for r in client.get(URL).json()["rows"]] == ["Telegram?", "From cron?", "Mine?"]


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


def test_chat_link_comes_from_the_asking_session(client, home):
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    _on(home)
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(
            session_id="s1", source="discord", session_key="agent:main:discord:thread:5:5",
            origin={"platform": "discord", "chat_id": "5", "chat_name": "Lab / #bench", "scope_id": "9"}))
    _save(home, 1, {"question": "Q?"})
    assert client.get(URL).json()["rows"][0]["chat"] == {
        "name": "Lab / #bench", "url": "https://discord.com/channels/9/5"}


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
