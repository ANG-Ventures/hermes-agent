"""kanban create appends the no-outside-publish line to research and measure/review cards (t_20466ca9)."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_publish_line import NO_PUBLISH_LINE, add_no_publish_line


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_SESSION_ID", "HERMES_PROFILE", "HERMES_PROFILE_NAME"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


def _body(conn, **kw):
    tid = kb.create_task(conn, title=kw.pop("title", "probe card"), **kw)
    return kb.get_task(conn, tid).body or ""


@pytest.mark.parametrize("assignee,body", [
    ("athena", "Research X. Attach the report."),
    ("athena-opus", "Research X."),
    ("athena", None),
    ("daedalus", "Measure it.\nkind: measure\n"),
    ("daedalus", "kind: host, review\nRead the PR."),
])
def test_create_adds_the_line(conn, assignee, body):
    got = _body(conn, assignee=assignee, body=body)
    assert got.rstrip().endswith(NO_PUBLISH_LINE)
    assert got.count(NO_PUBLISH_LINE) == 1


@pytest.mark.parametrize("assignee,body", [
    ("daedalus", "Fix the bug."),
    ("daedalus", "This is not a kind: review line, it is prose."),
    ("athenaeum", "not a research profile"),
    ("athena", "Publish the report.\npublish-ok: here.now (operator asked)"),
    ("athena", "Report.\n\n" + NO_PUBLISH_LINE),
])
def test_create_leaves_the_body(conn, assignee, body):
    got = _body(conn, assignee=assignee, body=body)
    assert got.count(NO_PUBLISH_LINE) == (1 if NO_PUBLISH_LINE in body else 0)


def test_helper_is_idempotent():
    once = add_no_publish_line("Research X.", "athena")
    assert once == "Research X.\n\n" + NO_PUBLISH_LINE
    assert add_no_publish_line(once, "athena") == once


def test_worker_default_assignee_remapped_to_research_gets_the_line(conn, monkeypatch):
    """Judged on the FINAL assignee: a worker's ``default`` remapped to athena still gets the line (Prism a7ab844551c2)."""
    from hermes_cli import kanban_worker_policy as kwp

    monkeypatch.setattr(kwp, "configured_default_assignee", lambda: "athena")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_0000beef")
    tid = kb.create_task(conn, title="Compare vendors", assignee="default", body="Attach the report.")
    task = kb.get_task(conn, tid)
    assert task.assignee == "athena"
    assert (task.body or "").rstrip().endswith(NO_PUBLISH_LINE)
