"""``kanban create`` / ``edit --body`` refuse a ``Repo:`` line naming a retired repo (t_40cfe0c3).

Two cards carried ``Repo: Kyzcreig/hermes-agent`` (t_cbd32f4c 12-12, t_58a4be06 12-14); their workers opened
PRs #2 and #3 on the retired fork and the lander merged #3. fleet/repo-registry.json lists that slug under the
hermes-agent row's ``retired_aliases``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_retired_repo as krr

REGISTRY = {"repos": {"hermes-agent": {
    "canonical": "ANG-Ventures/hermes-agent",
    "retired_aliases": ["ANG-Ventures/hermes-agent-fork-archived", "Kyzcreig/hermes-agent"],
    "redirect_aliases": ["ANG-Repositories/hermes-agent"],
}}}
# The two real card bodies (head lines) that sent workers to the retired fork.
CBD32F4C = ("origin: discord Daemonarchy / #dgx-spark\n\n"
            "# hermes-agent: after a 413 on an oversize newest message the harness repeats the same 413 every turn\n\n"
            "Repo: Kyzcreig/hermes-agent\n"
            "operator-read: required\nscope: any\n"
            "When a provider answers 413 prompt_too_large and the request's NEWEST message alone is too large ...\n")
B58A4BE06 = ("# Custom provider effort clamp: unsupported effort 400 silently falls back to Claude (Refuseless Kimi)\n\n"
             "Repo: Kyzcreig/hermes-agent\n"
             "Do:\n1. Port `providers.<name>.reasoning_efforts` (endpoint and per-model).\n")
LIVE = "Fix the thing.\nRepo: ANG-Ventures/hermes-agent\n"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "fleet").mkdir(parents=True)
    (home / "fleet" / "repo-registry.json").write_text(json.dumps(REGISTRY), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    monkeypatch.delenv("FLEET_REPO_REGISTRY", raising=False)
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _parse(*argv):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    return root.parse_args(["kanban", *argv])


def _ids():
    with kbc.connect_closing() as conn:
        return [t.id for t in kb.list_tasks(conn)]


def _overrides(tid):
    with kbc.connect_closing() as conn:
        return [p for c in kb.list_comments(conn, tid) if (p := krr.parse_override_note(c.body)) is not None]


def _body(tid):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, tid).body


@pytest.mark.parametrize("body", [
    CBD32F4C,
    B58A4BE06,
    "x\nrepo: kyzcreig/hermes-agent\n",
    "x\nRepo: `Kyzcreig/hermes-agent`\n",
    "x\nRepo: https://github.com/Kyzcreig/hermes-agent.git\n",
    "x\nRepo: ANG-Ventures/hermes-agent-fork-archived\n",
])
def test_retired_repo_line_is_refused_naming_the_live_repo(board, body):
    why = krr.refusal(body)
    assert why and why.startswith("retired-repo:"), why
    assert "ANG-Ventures/hermes-agent" in why and "--retired-repo-ok" in why


@pytest.mark.parametrize("body", [
    LIVE,
    "x\nRepo: ANG-Repositories/hermes-agent\n",          # redirect alias: GitHub forwards it, not dead
    "x\nRepo: ANG-Ventures/hermes-home\n",
    # t_58a4be06's send-back names the wrong repo in prose, not on a Repo: line.
    "SEND-BACK: my card body said `Repo: Kyzcreig/hermes-agent`, which was my error.\nRepo: ANG-Ventures/hermes-agent\n",
    None,
])
def test_not_refused(board, body):
    assert krr.refusal(body) is None


def test_missing_or_broken_registry_fails_open(board, monkeypatch, tmp_path):
    monkeypatch.setenv("FLEET_REPO_REGISTRY", str(tmp_path / "nope.json"))
    assert krr.refusal(CBD32F4C) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("FLEET_REPO_REGISTRY", str(bad))
    assert krr.refusal(CBD32F4C) is None


@pytest.mark.parametrize("body", [CBD32F4C, B58A4BE06])
def test_cli_create_refuses_and_writes_nothing(board, capsys, body):
    assert kc._cmd_create(_parse("create", "t", "--body", body, "--unhomed", "--assignee", "peer")) == 2
    err = capsys.readouterr().err
    assert "kanban create: retired-repo:" in err and "ANG-Ventures/hermes-agent" in err
    assert _ids() == []


def test_cli_override_stores_and_records_comment(board):
    args = _parse("create", "t", "--body", CBD32F4C, "--unhomed", "--assignee", "peer",
                  "--retired-repo-ok", "deliberate upstream-fork card")
    assert kc._cmd_create(args) == 0
    [tid] = _ids()
    [ev] = _overrides(tid)
    assert ev["repos"] == ["kyzcreig/hermes-agent"] and ev["reason"] == "deliberate upstream-fork card"


def test_override_on_an_allowed_body_records_nothing(board):
    args = _parse("create", "t", "--body", LIVE, "--unhomed", "--assignee", "peer", "--retired-repo-ok", "x")
    assert kc._cmd_create(args) == 0
    [tid] = _ids()
    assert _overrides(tid) == []


def test_tool_create_refuses(board):
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_create({"board": "default", "title": "t", "assignee": "peer",
                                        "body": B58A4BE06, "unhomed": True}))
    assert out.get("ok") is not True and "retired-repo:" in json.dumps(out), out
    assert _ids() == []
    ok = json.loads(kt._handle_create({"board": "default", "title": "t", "assignee": "peer",
                                       "body": LIVE, "unhomed": True}))
    assert ok.get("ok") is True, ok


def _create(body, *extra):
    assert kc._cmd_create(_parse("create", "t", "--body", body, "--unhomed", "--assignee", "peer", *extra)) == 0
    return _ids()[-1]


def test_cli_edit_that_adds_the_line_is_refused_and_writes_nothing(board, capsys):
    tid = _create(LIVE)
    before = _body(tid)
    assert kc._cmd_edit(_parse("edit", tid, "--body", CBD32F4C)) == 2
    assert "kanban edit: retired-repo:" in capsys.readouterr().err
    assert _body(tid) == before


def test_cli_edit_override_stores_and_records(board):
    tid = _create(LIVE)
    assert kc._cmd_edit(_parse("edit", tid, "--body", CBD32F4C, "--retired-repo-ok", "upstream fork work")) == 0
    assert "Kyzcreig/hermes-agent" in _body(tid)
    [ev] = _overrides(tid)
    assert ev["reason"] == "upstream fork work"


def test_cli_edit_of_an_already_named_body_keeps_editing(board):
    tid = _create(CBD32F4C, "--retired-repo-ok", "first")
    assert kc._cmd_edit(_parse("edit", tid, "--body", CBD32F4C + "more\n")) == 0


def test_cli_edit_that_fixes_the_line_is_allowed(board):
    tid = _create(CBD32F4C, "--retired-repo-ok", "first")
    assert kc._cmd_edit(_parse("edit", tid, "--body", LIVE)) == 0
    assert _body(tid).startswith("Fix the thing.")


def test_cli_edit_adding_a_second_retired_slug_is_refused(board, capsys):
    # Prism 0df8 (t_40cfe0c3): an old retired line must not exempt a NEW retired alias.
    tid = _create(CBD32F4C, "--retired-repo-ok", "first")
    before = _body(tid)
    new = CBD32F4C + "Repo: ANG-Ventures/hermes-agent-fork-archived\n"
    assert kc._cmd_edit(_parse("edit", tid, "--body", new)) == 2
    assert "kanban edit: retired-repo:" in capsys.readouterr().err
    assert _body(tid) == before


def test_web_chat_cannot_use_the_override(board, capsys):
    # Prism 7a03e144f04e: browser /kanban runs in the slash worker, not the gateway process.
    token = kc.WEB_CHAT_SURFACE.set(True)
    try:
        assert kc._cmd_create(_parse("create", "t", "--body", CBD32F4C, "--unhomed", "--assignee", "peer",
                                     "--retired-repo-ok", "fork work")) == 2
        assert "--retired-repo-ok is an operator CLI flag" in capsys.readouterr().err
        assert _ids() == []
    finally:
        kc.WEB_CHAT_SURFACE.reset(token)
    tid = _create(LIVE)
    before = _body(tid)
    token = kc.WEB_CHAT_SURFACE.set(True)
    try:
        assert kc._cmd_edit(_parse("edit", tid, "--body", CBD32F4C, "--retired-repo-ok", "fork work")) == 2
        assert "--retired-repo-ok is an operator CLI flag" in capsys.readouterr().err
    finally:
        kc.WEB_CHAT_SURFACE.reset(token)
    assert _body(tid) == before


@pytest.mark.parametrize("surface", ["browser /kanban", "browser cli.exec", "terminal"])
@pytest.mark.parametrize("flag, body", [("--requires-unknown-ok", LIVE + "requires: bambu\n"),
                                        ("--studio-pin-ok", LIVE + "requires: studio-host\n"),
                                        ("--retired-repo-ok", CBD32F4C)])
def test_no_operator_flag_passes_from_the_web_chat(board, capsys, monkeypatch, flag, body, surface):
    # Prism c8492fcd6a5d: only --retired-repo-ok asked for the browser.
    tid = _create(LIVE)
    before, web = _body(tid), surface != "terminal"
    why = "ssh cannot: the data stays there"       # the form --studio-pin-ok asks for on a worker card
    if surface == "browser cli.exec":
        monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")
    token = kc.WEB_CHAT_SURFACE.set(surface == "browser /kanban")
    try:
        made = kc._cmd_create(_parse("create", "t", "--body", body, "--unhomed", "--assignee", "peer", flag, why))
        assert (f"kanban create: {flag} is an operator CLI flag" in capsys.readouterr().err) == web
        edited = kc._cmd_edit(_parse("edit", tid, "--body", body, flag, why))
        assert (f"kanban edit: {flag} is an operator CLI flag" in capsys.readouterr().err) == web
    finally:
        kc.WEB_CHAT_SURFACE.reset(token)
    assert (made, edited, len(_ids())) == ((2, 2, 1) if web else (0, 0, 2))
    assert (_body(tid) == before) == web


def test_web_chat_cli_child_cannot_use_the_override(board, capsys, monkeypatch):
    # Prism 7a03e144f04e round 2: browser cli.exec runs a CLI child marked by WEB_CHAT_ENV, not the ContextVar.
    monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")
    assert kc._cmd_create(_parse("create", "probe", "--unhomed", "--assignee", "peer", "--body", CBD32F4C,
                                 "--retired-repo-ok", "fork work")) == 2
    assert "--retired-repo-ok is an operator CLI flag" in capsys.readouterr().err
    assert _ids() == []
    monkeypatch.delenv(kc.WEB_CHAT_ENV)
    tid = _create(LIVE)
    before = _body(tid)
    monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")
    assert kc._cmd_edit(_parse("edit", tid, "--body", CBD32F4C, "--retired-repo-ok", "fork work")) == 2
    assert "--retired-repo-ok is an operator CLI flag" in capsys.readouterr().err
    assert _body(tid) == before


@pytest.mark.parametrize("body", [
    "x\nRepo: ANG-Ventures/hermes-home, Kyzcreig/hermes-agent\n",
    "x\nRepo: ANG-Ventures/hermes-home Kyzcreig/hermes-agent\n",
    "x\nRepo: ANG-Ventures/hermes-home,https://github.com/Kyzcreig/hermes-agent.git\n",
])
def test_retired_repo_after_the_first_slug_on_a_line_is_refused(board, body):
    # Prism 17984229df6a: every slug on a Repo: line counts, not only the first token.
    why = krr.refusal(body)
    assert why and "`Repo: kyzcreig/hermes-agent`" in why, why


def test_worktree_minted_as_scratch_onto_a_retired_push_repo_is_refused(board, monkeypatch, tmp_path):
    # create_task may append `Repo: <push repo>` after the callers checked the body (Prism aa03bd7bacac).
    from hermes_cli import kanban_mint_scratch as kms
    monkeypatch.setattr(kms, "foreign_origin_slug", lambda path, runner=None: "Kyzcreig/hermes-agent")
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError, match="retired-repo:.*ANG-Ventures/hermes-agent"):
            kb.create_task(conn, title="wt", assignee="peer", body="fix it",
                           workspace_kind="worktree", workspace_path=str(tmp_path))
    assert _ids() == []
    monkeypatch.setattr(kms, "foreign_origin_slug", lambda path, runner=None: "ANG-Ventures/hermes-agent")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="wt", assignee="peer", body="fix it",
                             workspace_kind="worktree", workspace_path=str(tmp_path))
        assert "Repo: ANG-Ventures/hermes-agent" in kb.get_task(conn, tid).body
