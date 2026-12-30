"""t_f3b12514: a typed create reads like any other card, and a flag passes the checks its body line passes."""
import json

import pytest

from hermes_cli import kanban_db as kb, kanban_db_attrs as attrs, kanban_db_waits as waits
from tests.hermes_cli.test_kanban_typed_input import PR, board, cli, snapshot  # noqa: F401 -- fixtures

CHANNEL = "123456789012345678"
SID = "20261230_000000_typed"


@pytest.fixture
def fleet(board):
    """The pool files of a real home: two hosts, one of them with an alias and a reach word."""
    home, _ = board
    files = {
        "fleet-roles.json": {"schema": 1, "hosts": {
            h: {"roles": {"kanban-worker": {"slots": 2}}, "state": "active"} for h in ("ci-a", "ci-b")}},
        "kanban-pool.json": {"schema": 1, "ssh_user": "w", "ssh_identity": "/k/w", "capacity_pct": 0.8,
                             "priority": ["ci-a", "ci-b"], "profiles": ["coder"], "hosts": {
                                 h: {"enabled": True, "absence": "optional"} for h in ("ci-a", "ci-b")}},
        "ci-hosts.json": {"hosts": {"ci-a": {"ssh_alias": "build-a"}}},
    }
    (home / "fleet").mkdir()
    for name, data in files.items():
        (home / "fleet" / name).write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def homed(board, monkeypatch):
    """A Discord session of this profile, as the gateway binds it for a tool call."""
    home, _ = board
    from hermes_state import SessionDB

    home, _ = board
    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id=SID, source="discord")
    db.close()
    for name, value in (("ID", SID), ("PLATFORM", "discord"), ("CHAT_NAME", "#ops"), ("CHAT_ID", CHANNEL)):
        monkeypatch.setenv("HERMES_SESSION_" + name, value)
    return SID


def last(conn):
    return conn.execute("SELECT id, body FROM tasks ORDER BY rowid DESC LIMIT 1").fetchone()


def test_typed_card_carries_its_origin(board, cli, monkeypatch):
    """In the text itself, so a reader that knows nothing of typed creates finds it."""
    _, c = board
    line = f"origin: discord #ops ({CHANNEL}) · session {SID}"
    with monkeypatch.context() as m:
        m.setattr(kb, "format_origin_line", lambda *a, **k: line)
        tid = kb.create_task(c, title="typed", session_id=SID, typed_attrs=kb.card_flags({"requires": "docker"}))
    assert line in cli("show", tid)
    assert kb.origin_discord_channel(kb.get_task(c, tid).body) == CHANNEL
    child = kb.create_task(c, title="child", parents=[tid], parents_kind="derived-from")
    assert kb._origin_line(kb.get_task(c, child).body) == line
    for card in (tid, child):
        assert kb.block_task(c, card, kind="needs_input", reason="question")
    assert {i["task_id"]: i["channel"] for i in kb.needs_input_page_candidates(c, min_priority=1)} == {
        tid: CHANNEL, child: CHANNEL}
    created = json.loads(c.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='created'",
                                   (tid,)).fetchone()[0])
    assert not {"origin_channel", "origin_session"} & created.keys()


def test_create_refuses_two_hosts(board, cli, fleet):
    _, c = board
    before = snapshot(c)
    cli("create", "two", "--body", "host: ci-a", "--host", "ci-b", error="body says host: ci-a")
    assert snapshot(c) == before
    cli("create", "same", "--body", "host: ci-a", "--host", "build-a")  # one host, two spellings


@pytest.mark.parametrize("verb", ["edit", "attr"])
def test_repin_names_both_hosts(board, cli, fleet, verb):
    _, c = board
    tid = kb.create_task(c, title="pinned", body="host: ci-a")
    args = {"edit": ["edit", tid, "--host", "ci-b"], "attr": ["attr", "set", tid, "host", "ci-b"]}[verb]
    clash, = [line for line in cli(*args).splitlines() if "body says" in line]
    assert "host ci-b (flag)" in clash and "host: ci-a" in clash
    assert attrs.requirements(c, tid).host == "ci-b"
    assert "body says" not in cli("attr", "set", tid, "host", "build-a")


@pytest.mark.parametrize("name,value", [("host", "no-such-host-zz"), ("reach", "moon")])
def test_flag_refuses_a_place_the_body_cannot_name(board, cli, fleet, name, value):
    _, c = board
    tid = kb.create_task(c, title="card")
    before = snapshot(c)
    cli("create", "typed", f"--{name}", value, error=value)
    cli("edit", tid, f"--{name}", value, error=value)
    cli("attr", "set", tid, name, value, error=value)
    assert snapshot(c) == before
    cli("attr", "set", tid, name, "ci-a")


def test_a_bad_row_can_still_be_removed(board, cli, fleet):
    _, c = board
    tid = kb.create_task(c, title="card")
    attrs.set_attr(c, tid, "reach", "moon", source="flag")
    cli("attr", "rm", tid, "reach", "moon")
    assert not attrs.read_attrs(c, tid)


@pytest.mark.parametrize("typed", [False, True])
def test_factory_refusal_is_ledgered(board, cli, monkeypatch, typed):
    _, c = board
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    monkeypatch.setattr(kb, "_factory_first_cfg", lambda: (True, {"o/r"}))
    cli("create", "implement", *(["--repo", "o/r"] if typed else ["--body", "Repo: o/r"]), error="factory first")
    row, = [json.loads(line) for line in kb.mint_cap_ledger_path(c).read_text(encoding="utf-8").splitlines()]
    assert (row["outcome"], row["title"]) == ("factory_first_refused", "implement")
    assert last(c) is None


def test_output_is_readable(board, cli):
    _, c = board
    tid = kb.create_task(c, title="card")
    assert cli("attr", "set", tid, "requires", "docker=build\timage") == f"{tid}: set requires=docker\n"
    assert cli("attr", tid) == "requires=docker  [flag]: build image\n"
    cli("block", tid, "pending", "--wait", PR)
    wait, = waits.open_waits(c, tid)
    want = f"#{wait.id} pr_merged:o/r#1  [park, declared]: pending"
    assert cli("waits", tid) == want + "\n"
    shown = cli("show", tid)
    assert want in shown and "requires=docker  [flag]: build image" in shown
    assert "Attr(" not in shown and "Wait(" not in shown
    assert json.loads(cli("show", tid, "--json"))["attrs"][0]["value"] == "docker"
    assert cli("attr", "rm", tid, "requires", "docker") == f"{tid}: rm requires=docker\n"


@pytest.mark.parametrize("field,value,stored", [
    ("requires", ["docker=token sk-proj-" + "a1B2" * 12], ("requires", "docker")),
    ("host", "ci-a", ("host", "ci-a")), ("reach", ["ci-a"], ("reach", "ci-a")), ("repo", ["O/R"], ("repo", "o/r")),
    ("kind", ["fix-round"], ("work_kind", "fix_round")), ("scope", ["src/a"], ("scope_path", "src/a"))])
def test_tool_create_from_a_homed_session(board, fleet, homed, field, value, stored):
    from tools import kanban_tools

    _, c = board
    data = json.loads(kanban_tools._handle_create(
        {"title": f"typed {field}", "assignee": "coder", "board": "default", field: value}))
    assert not data.get("error"), data
    tid, body = last(c)
    assert (kb.get_task(c, tid).session_id, kb.origin_discord_channel(body)) == (homed, CHANNEL)
    row, = attrs.read_attrs(c, tid)
    assert (row.name, row.value, row.source) == (*stored, "flag")
    if field == "requires":
        assert row.reason.startswith("token ") and "a1B2a1B2" not in row.reason
        assert "a1B2a1B2" not in json.dumps(snapshot(c), default=str)


def test_flag_rows_go_back_to_text(board, cli, fleet):
    """The way back from records.placement: with the pool files present every flag row can be written as a line."""
    from hermes_cli import kanban_attr_backfill as backfill

    _, c = board
    for n, flags in enumerate((["--host", "ci-a"], ["--reach", "ci-b"], ["--host", "ci-b", "--reach", "ci-a"])):
        cli("create", f"alpha{n} beta{n} gamma{n}", "--body", "do it", *flags)
    assert backfill.main(["--to-body", "--apply"]) == 0
    assert backfill.main(["--to-body", "--check"]) == 0
    # A word the pool no longer names has no text form: it is reported, and the rollback waits for `attr rm`.
    tid = kb.create_task(c, title="stale word")
    attrs.set_attr(c, tid, "reach", "gone", source="flag")
    assert backfill.main(["--to-body", "--apply"]) == 1
    cli("attr", "rm", tid, "reach", "gone")
    assert backfill.main(["--to-body", "--check"]) == 0
