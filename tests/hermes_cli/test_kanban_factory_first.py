"""Factory first (t_c341e866): a card whose only repo is a factory repo is refused at mint.

Ace 2026-12-03 (Discord 1577588095984083007): a new code task whose whole write scope is
ANG-Ventures/fleet-ops-scripts is a Linear FAC issue (skill factory-spec), not a kanban card.
Pinned here: refusal before insert (ledgered), the ``factory-fallback:`` escape, other repos and
two-repo bodies untouched, the config switch, and the worker follow-up / main-red exemptions.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

FOS = "Repo: ANG-Ventures/fleet-ops-scripts\n\nAsk: fix the flaky relay gate test."


@pytest.fixture
def intake_home(tmp_path, monkeypatch):
    """A disposable board home whose ``kanban.factory_intake`` is read for real (t_a6deca17)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def kanban_home(intake_home, monkeypatch):
    """The factory-first rules below run with the intake open (kanban.factory_intake defaults to paused)."""
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    return intake_home


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _rows(conn):
    p = kb.mint_cap_ledger_path(conn)
    if p is None or not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


@pytest.mark.parametrize("by", ["apollo", "user", "noise-census"])
def test_refuses_factory_only_body_before_insert(kanban_home, by):
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError) as ei:
            kb.create_task(conn, title="relay gate flake", body=FOS, created_by=by)
        assert _count(conn) == 0
        assert [r["outcome"] for r in _rows(conn)] == ["factory_first_refused"]
    msg = str(ei.value)
    assert "Linear" in msg and "FAC" in msg and "factory-spec" in msg and "factory-fallback:" in msg
    assert "\n" not in msg


def test_fallback_line_accepted(kanban_home):
    body = FOS + "\nfactory-fallback: factory poller is down until the NAS is back"
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=body, created_by="apollo")


def test_short_fallback_reason_still_refused(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=FOS + "\nfactory-fallback: urgent", created_by="apollo")


def test_other_repo_untouched(kanban_home):
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body="Repo: ANG-Ventures/hermes-agent\n", created_by="apollo")
        assert kb.create_task(conn, title="no repo line", body="mentions fleet-ops-scripts in prose",
                              created_by="apollo")


@pytest.mark.parametrize("body", [
    "Repo: ANG-Ventures/fleet-ops-scripts, ANG-Ventures/hermes-home\n",
    "Repo: ANG-Ventures/fleet-ops-scripts\nRepo: ANG-Ventures/hermes-agent\n",
])
def test_two_repo_body_untouched(kanban_home, body):
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=body, created_by="apollo")


def test_switch_off(kanban_home):
    (kanban_home / "config.yaml").write_text("kanban:\n  factory_first:\n    enabled: false\n")
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=FOS, created_by="apollo")


def test_repo_list_is_config(kanban_home):
    (kanban_home / "config.yaml").write_text(
        "kanban:\n  factory_first:\n    enabled: true\n    repos: [ANG-Ventures/other-factory]\n")
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=FOS, created_by="apollo")
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="y", body="Repo: ang-ventures/other-factory\n", created_by="apollo")


def test_worker_follow_up_and_main_red_exempt(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="p", body="Repo: ANG-Ventures/hermes-agent\n", created_by="apollo")
        assert kb.create_task(conn, title="follow-up", body=FOS, created_by="daedalus",
                              creator_task_id=parent)
        assert kb.create_task(conn, title="main-red: fleet-ops-scripts pytest", body=FOS, created_by="apollo")
        assert kb.create_task(conn, title="main-tip red: fos-ci", body=FOS, created_by="apollo")


@pytest.mark.parametrize("body", [
    "Repo: ANG-Ventures/fleet-ops-scripts (~/Projects/fleet-ops-scripts)\n",
    "Repo: ANG-Ventures/fleet-ops-scripts at /home/ace/src/fleet-ops-scripts\n",
    "Repo: https://github.com/ANG-Ventures/fleet-ops-scripts/tree/main\n",
])
def test_checkout_path_on_repo_line_is_not_a_second_repo(kanban_home, body):
    """Prism 5e91bc1f002f: a local path after the repo is not counted as another repo."""
    assert kb.body_repos(body) == {"ang-ventures/fleet-ops-scripts"}
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("body", [
    # 1. a bare second repo name on the Repo line
    "Repo: ANG-Ventures/fleet-ops-scripts and hermes-home\n",
    # 2. a second repo given as a home path
    "Repo: ANG-Ventures/fleet-ops-scripts, ~/.hermes (hermes-home)\n",
    # 3. the real heading is ``Repository:``; the quoted ``> Repo:`` line is not the card's Repo line
    "Repository: ANG-Ventures/hermes-home\n\n> Repo: ANG-Ventures/fleet-ops-scripts\n",
], ids=["bare-second-name", "second-repo-home-path", "repository-heading-quoted-repo"])
def test_repo_line_not_provably_factory_only_is_admitted(kanban_home, body):
    """t_bc3a9caf: when in doubt, admit. Anything on the Repo line that does not resolve to the factory repo."""
    assert not kb.body_repos(body) <= {"ang-ventures/fleet-ops-scripts"}
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("body", [
    "Repo: ssh://git@github.com/ANG-Ventures/fleet-ops-scripts.git\n",
    "Repo: git@github.com:ANG-Ventures/fleet-ops-scripts.git\n",
], ids=["ssh-url", "scp-url"])
def test_ssh_github_url_resolves_to_owner_name(kanban_home, body):
    """t_bc3a9caf / Prism P2 5e91bc1f002f: an ssh:// GitHub URL is the repo, not ``github.com/<owner>``."""
    assert kb.body_repos(body) == {"ang-ventures/fleet-ops-scripts"}
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("cfg", [
    "kanban:\n  factory_first:\n    enabled: true\n",
    "kanban:\n  factory_first: true\n",
])
def test_switch_back_on_without_repos_uses_default_repos(kanban_home, cfg):
    """Prism 9e3827c2bb3b: re-enabling with no repos key keeps the default list, not an empty one."""
    (kanban_home / "config.yaml").write_text(cfg)
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=FOS, created_by="apollo")


def test_crlf_does_not_pad_short_fallback(kanban_home):
    """Prism 3e929f4b20fa: a trailing CR is not counted toward the 10-char minimum."""
    body = (FOS + "\nfactory-fallback: urgent   \r\n").replace("\n", "\r\n")
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="x", body=body, created_by="apollo")


@pytest.mark.parametrize("body", [
    FOS + "\nkind: review\n",
    FOS + "\nkind: measure\n",
    "kind: operator\n" + FOS,
    (FOS + "\nkind: review\n").replace("\n", "\r\n"),
], ids=["kind-review", "kind-measure", "kind-operator-first-line", "kind-review-crlf"])
def test_kind_line_admits_non_code_card(kanban_home, body):
    """t_99429437: a column-0 ``kind: review|measure|operator`` line marks a card that changes no code."""
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=body, created_by="apollo")


@pytest.mark.parametrize("title", [
    "Review fleet-ops-scripts#42 before landing",
    "review: relay gate PR",
    "Read only: relay gate flake rate over 7 days",
    "Measure relay gate p95 on ci-box",
    "Outside read: fleet-ops-scripts#42",
    "OUTSIDE READ of the relay gate change",
], ids=["Review", "review-lower", "Read", "Measure", "Outside-read", "outside-read-upper"])
def test_non_code_title_prefix_admits(kanban_home, title):
    """t_99429437: titles that start with Review / Read / Measure / Outside read are not code work."""
    with kb.connect() as conn:
        assert kb.create_task(conn, title=title, body=FOS, created_by="apollo")


TWO_FACTORY_CFG = ("kanban:\n  factory_first:\n    enabled: true\n"
                   "    repos: [ANG-Ventures/fleet-ops-scripts, ANG-Ventures/claude-pool]\n")
FOS_CP = {"ang-ventures/fleet-ops-scripts", "ang-ventures/claude-pool"}


@pytest.mark.parametrize("body", [
    "Repos: ANG-Ventures/fleet-ops-scripts, ANG-Ventures/claude-pool\n",
    "Repo: ANG-Ventures/fleet-ops-scripts\nRepo: ANG-Ventures/claude-pool\n",
    "Repos:\n- ANG-Ventures/fleet-ops-scripts\n- ANG-Ventures/claude-pool\n\nAsk: fix both.\n",
    "Repos:\n  * ANG-Ventures/fleet-ops-scripts\n  1. ANG-Ventures/claude-pool\n",
    "Repos: `ANG-Ventures/fleet-ops-scripts` / `ANG-Ventures/claude-pool`\n",
    "Repos: ANG-Ventures/fleet-ops-scripts, ANG-Ventures/claude-pool (both on main)\n",
    "Repos: ANG-Ventures/fleet-ops-scripts#12, ANG-Ventures/claude-pool#3\n",
    "**Repos:**\n- ANG-Ventures/fleet-ops-scripts\n- ANG-Ventures/claude-pool\n",
    "__Repos:__  \n* ANG-Ventures/fleet-ops-scripts\n* ANG-Ventures/claude-pool\n",
], ids=["comma", "two-lines", "dash-list", "star-and-numbered-list", "slash", "both", "pr-refs", "bold-list",
        "underscore-bold-list"])
def test_two_factory_repos_refused(kanban_home, body):
    """t_31ed38d1: a card whose Repo lines name two factory repos and nothing else is refused, no row."""
    (kanban_home / "config.yaml").write_text(TWO_FACTORY_CFG)
    assert kb.body_repos(body) == FOS_CP
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError) as ei:
            kb.create_task(conn, title="x", body=body, created_by="apollo")
        assert _count(conn) == 0
    assert str(ei.value).startswith("factory first: ang-ventures/claude-pool, ang-ventures/fleet-ops-scripts ")


@pytest.mark.parametrize("body", [
    "Repos: ANG-Ventures/fleet-ops-scripts, ANG-Ventures/hermes-agent\n",
    "Repos:\n- ANG-Ventures/fleet-ops-scripts\n- ANG-Ventures/hermes-agent\n",
    "Repos:\n- ANG-Ventures/fleet-ops-scripts\n- ~/.hermes (hermes-home)\n",
    "Repos:\n- ANG-Ventures/fleet-ops-scripts\n- ANG-Ventures/claude-pool\n"
    "factory-fallback: the factory poller is down until the NAS is back\n",
    "Repos: ANG-Ventures/fleet-ops-scripts, ./artifacts/fleet-ops-scripts#12\n",
], ids=["comma-other", "list-other", "list-home-path", "list-fallback", "path-with-pr-suffix"])
def test_one_factory_one_other_or_fallback_admitted(kanban_home, body):
    """t_31ed38d1: one factory repo plus another repo is admitted; a fallback line admits two factory repos."""
    (kanban_home / "config.yaml").write_text(TWO_FACTORY_CFG)
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", body=body, created_by="apollo")


def test_list_after_repo_heading_stops_at_first_non_item(kanban_home):
    """A bullet list later in the body is not read as the Repo list; only items directly under the heading."""
    body = "Repos:\n- ANG-Ventures/fleet-ops-scripts\n\nSteps:\n- ANG-Ventures/hermes-agent is untouched\n"
    assert kb.body_repos(body) == {"ang-ventures/fleet-ops-scripts"}


@pytest.mark.parametrize("title", [
    "Independent read: mem0 PR 365",
    "Independent re-read: mem0 PR 365 at the new head",
    "Narrow re-read: mem0 PR 366",
    "Narrow independent read of mem0 PR 366",
    "Reread the relay gate change",
    "Operator: mem0 g21 release",
    "operator: land fleet-ops-scripts#42",
    "FAC-69: factory PR ANG-Ventures/fleet-ops-scripts#713",
    "FAC-73 on kanban",
    "fac-78 fix round 2",
], ids=["Independent-read", "Independent-re-read", "Narrow-re-read", "Narrow-independent-read", "Reread",
        "Operator", "operator-lower", "FAC-n-colon", "FAC-n-on-kanban", "fac-n-lower"])
def test_independent_narrow_operator_and_fac_titles_admit(kanban_home, title):
    """t_f199b25b: Independent / Narrow reads, Operator: and FAC-<n> titles need no fallback line."""
    with kb.connect() as conn:
        assert kb.create_task(conn, title=title, body=FOS, created_by="apollo")


@pytest.mark.parametrize("title", [
    "Fix the relay gate",
    "Readme typo fix",
    "Independent fix for the relay gate",
    "Narrow the relay gate retry window",
    "Operator review tooling: add a column",
    "FAC review lane: add a retry",
    "FAC-: relay gate",
    "FAC-12a relay gate",
    "Fix FAC-69 relay gate",
], ids=["Fix", "Readme", "Independent-fix", "Narrow-verb", "Operator-no-colon", "FAC-no-number", "FAC-dash-only",
        "FAC-n-glued", "FAC-not-first"])
def test_new_title_rules_do_not_admit_code_cards(kanban_home, title):
    """t_f199b25b: the widened title rule still refuses code titles."""
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title=title, body=FOS, created_by="apollo")


@pytest.mark.parametrize("body,title", [
    (FOS + "\nThis code change adds a kind: review line to the parser.\n", "relay gate flake"),
    (FOS + "\n  kind: review\n", "relay gate flake"),
    (FOS + "\nkind: review the gate and then fix it\n", "relay gate flake"),
    (FOS + "\nkind: code\n", "relay gate flake"),
    (FOS, "Reviewer routing: fix the relay gate"),
    (FOS, "Readiness probe for the relay gate"),
    (FOS, "Measurement harness: add a p95 column"),
    (FOS, "Fix: review relay gate output"),
], ids=["kind-mid-line-prose", "kind-indented", "kind-with-trailing-words", "kind-code",
        "title-Reviewer", "title-Readiness", "title-Measurement", "title-review-not-first"])
def test_code_card_still_refused(kanban_home, body, title):
    """t_99429437: only an exact column-0 kind line or a whole-word title prefix admits; prose does not."""
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError) as ei:
            kb.create_task(conn, title=title, body=body, created_by="apollo")
    assert "values: review, measure, operator, host, multi-repo, fix-round." in str(ei.value)


# t_c3885243: the creator declares the shapes the factory cannot take on the ``kind:`` line; no wording is guessed.
@pytest.mark.parametrize("line", [
    "kind: host", "kind: multi-repo", "kind: operator", "kind: fix-round",
    "kind: host, multi-repo", "KIND: Fix-Round", "kind: review,measure",
], ids=lambda s: s)
def test_kind_line_declares_shape_the_factory_cannot_take(kanban_home, line):
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=FOS + "\n" + line + "\n", created_by="apollo")


@pytest.mark.parametrize("line", [
    "kind: code", "kind: hosted", "kind: host and more", "kind: host,", "kind: multi repo", " kind: host",
    "kind: host + multi-repo", "kind: read", "kind: decide",
], ids=lambda s: s)
def test_kind_line_other_values_refused(kanban_home, line):
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="relay gate flake", body=FOS + "\n" + line + "\n", created_by="apollo")


def test_kind_line_inside_fenced_block_is_read_as_written(kanban_home):
    """By design: the check reads any column-0 ``kind:`` line; the creator wrote it there, fence or not."""
    body = FOS + "\n```\nkind: host\n```\n"
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=body, created_by="apollo")


# ---- t_0cc370de: ``kanban create --why`` predicts the factory-first refusal the write gives.
@pytest.fixture
def cli_board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID",
                 kb.CRON_JOB_ID_ENV, "HERMES_CRON_SCRIPT", kb.OPERATOR_TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")   # t_a6deca17: the check runs only while open
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _why(body, *extra):
    import argparse

    from hermes_cli import kanban as kc

    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    args = root.parse_args(["kanban", "create", "relay gate flake", "--body", body, "--unhomed",
                            "--assignee", "daedalus", "--why", *extra])
    return kc._cmd_create(args)


def test_why_reports_factory_first_refusal(cli_board, capsys):
    assert _why(FOS) == 0
    out = capsys.readouterr().out
    assert "input: body: factory first: ang-ventures/fleet-ops-scripts is a factory repo" in out
    assert "no refusal predicted" not in out
    with kb.connect() as conn:
        assert _count(conn) == 0


def test_why_reports_factory_first_check_error(cli_board, capsys, monkeypatch):
    """A check that errors is a problem line, never "no refusal predicted" (P2 7397ef4911c4)."""
    def boom(*_a, **_k):
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(kb, "check_factory_first", boom)
    with pytest.raises(RuntimeError):
        kb.factory_first_refusal("t", FOS)
    assert _why(FOS) == 0
    out = capsys.readouterr().out
    assert "factory-first check could not run: RuntimeError: config unreadable" in out
    assert "no refusal predicted" not in out


@pytest.mark.parametrize("extra", ["\nfactory-fallback: factory poller is down until the NAS is back",
                                   "\nkind: review"])
def test_why_no_factory_problem_with_fallback_or_exempt_kind(cli_board, capsys, extra):
    assert _why(FOS + extra) == 0
    out = capsys.readouterr().out
    assert "factory first" not in out
    assert "no refusal predicted" in out


def test_why_sees_repo_line_the_scratch_rewrite_adds(cli_board, tmp_path, capsys):
    """Prism 72276d12c496: a worktree on a foreign-fetch, own-push checkout mints scratch with ``Repo:`` added;
    --why checks that body, as the write does."""
    import subprocess

    co = tmp_path / "fos"
    subprocess.run(["git", "init", "-q", str(co)], check=True)
    subprocess.run(["git", "-C", str(co), "remote", "add", "origin",
                    "https://github.com/OtherOrg/fleet-ops-scripts.git"], check=True)
    subprocess.run(["git", "-C", str(co), "remote", "set-url", "--push", "origin",
                    "https://github.com/ANG-Ventures/fleet-ops-scripts.git"], check=True)
    body = "Ask: fix the flaky relay gate test."
    assert _why(body, "--workspace", f"worktree:{co}") == 0
    out = capsys.readouterr().out
    assert "factory first: ang-ventures/fleet-ops-scripts is a factory repo" in out
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="relay gate flake", body=body, created_by="apollo",
                           workspace_kind="worktree", workspace_path=str(co))
        assert _count(conn) == 0


def test_why_skips_factory_check_on_idempotent_replay(cli_board, capsys):
    """Prism 72276d12c496: an idempotency hit returns the existing card before the factory-first check,
    so --why predicts no factory refusal for it."""
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="relay gate flake", body="Ask: fix it.\nkind: review",
                             created_by="apollo", idempotency_key="relay-flake")
        assert kb.create_task(conn, title="relay gate flake", body=FOS, created_by="apollo",
                              idempotency_key="relay-flake") == tid
    assert _why(FOS, "--idempotency-key", "relay-flake") == 0
    out = capsys.readouterr().out
    assert "factory first" not in out
    assert _why(FOS, "--idempotency-key", "other-key") == 0
    assert "factory first" in capsys.readouterr().out


def test_why_skips_factory_check_on_signature_replay(cli_board, capsys):
    """Prism 72276d12c496: a signature hit also returns the existing card before the factory-first check;
    --why predicts no refusal for it, writes no signature_remint event, and honors --no-signature-reuse."""
    flags = ("--created-by", "noise-census", "--signature", "relay-flake")
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="relay gate flake", body="Ask: fix it.\nkind: review",
                             created_by="noise-census", signature="relay-flake")
        assert kb.create_task(conn, title="relay gate flake", body=FOS, created_by="noise-census",
                              signature="relay-flake") == tid
        before = conn.execute("SELECT count(*) FROM task_events WHERE kind='signature_remint'").fetchone()[0]
    assert _why(FOS, *flags) == 0
    assert "factory first" not in capsys.readouterr().out
    with kb.connect() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE kind='signature_remint'").fetchone()[0] == before
    assert _why(FOS, *flags, "--no-signature-reuse") == 0
    assert "factory first" in capsys.readouterr().out


# kanban.factory_intake (t_a6deca17): the one intake switch. Only ``open`` runs the factory-first check; a missing key,
# any other value and an unreadable config admit (kanban is the safe home) and write no refusal ledger row.
@pytest.mark.parametrize("cfg", [
    None,                                                     # no config.yaml: the key is missing
    "kanban:\n  factory_intake: paused\n",
    "kanban:\n  factory_intake: 'off'\n",                     # not a value: paused
    "kanban:\n  factory_intake: false\n",                     # a YAML bool is not "open"
    "kanban:\n  factory_intake: paused\n  factory_first:\n    enabled: true\n",
    "kanban: [unclosed\n",                                    # unreadable: paused, never a refusal
])
def test_intake_paused_admits_factory_card_without_ledger_row(intake_home, cfg):
    if cfg is not None:
        (intake_home / "config.yaml").write_text(cfg)
    assert kb.factory_intake() == "paused"
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=FOS, created_by="apollo")
        assert _count(conn) == 1
        assert [r["outcome"] for r in _rows(conn) if r["outcome"] == "factory_first_refused"] == []
    assert kb.factory_first_refusal("relay gate flake", FOS) is None


@pytest.mark.parametrize("cfg", ["kanban:\n  factory_intake: open\n", "kanban:\n  factory_intake: ' Open '\n"])
def test_intake_open_runs_factory_first(intake_home, cfg):
    (intake_home / "config.yaml").write_text(cfg)
    assert kb.factory_intake() == "open"
    with kb.connect() as conn:
        with pytest.raises(kb.FactoryFirstError):
            kb.create_task(conn, title="relay gate flake", body=FOS, created_by="apollo")
        assert _count(conn) == 0
        assert [r["outcome"] for r in _rows(conn)] == ["factory_first_refused"]


def test_intake_open_keeps_factory_first_switch(intake_home):
    (intake_home / "config.yaml").write_text(
        "kanban:\n  factory_intake: open\n  factory_first:\n    enabled: false\n")
    with kb.connect() as conn:
        assert kb.create_task(conn, title="relay gate flake", body=FOS, created_by="apollo")


def test_intake_flip_is_read_per_call(intake_home):
    cfg = intake_home / "config.yaml"
    cfg.write_text("kanban:\n  factory_intake: open\n")
    assert kb.factory_first_refusal("x", FOS)
    cfg.write_text("kanban:\n  factory_intake: paused\n")
    assert kb.factory_first_refusal("x", FOS) is None
    cfg.unlink()                                              # deleting the line resolves to paused, not open
    assert kb.factory_first_refusal("x", FOS) is None
