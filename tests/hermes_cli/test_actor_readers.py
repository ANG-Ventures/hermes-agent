"""D2 C3: exercise the readers against the same board, including every C1 label."""
import json
import sqlite3
from contextlib import closing

import pytest

from gateway import kanban_boomerang_wake as wake, kanban_notify_suppress as notify
from hermes_cli import kanban_close_on_guard as guard, kanban_db as kb, kanban_identity as ident, kanban_worker_policy as policy
from hermes_cli import kanban_actors, kanban_sign_grants
from tests.hermes_cli import kanban_records_board as rec
from tools import kanban_tools as tools

# hermes-home config/actors.json: canonical name first, then its aliases.
MACHINES = """
    agent-inbox-triage always-review-derive ang-fleet-lander auto-decomposer
    auto-enqueue,fr-auto-enqueue,auto-enqueue-fr boomerang-wake,auto-handle changes-hold ci-dead-run
    ci-fail-owner-route ci-job-overrun,cron/ci-job-overrun ci-red-owner fuzz-weekly history-evals-card
    ci-reduction-weekly-mint ci-shard-est-drift ci-wall-weekly dead-code-weekly close-on-convert
    conflict-ping cron detached-run error-repair factory/pr-cards fleet-host-lifecycle fleet-merge
    fleet-model-drift-watch fleetreview-error-digest fleetreview-family-outage-watch
    fleetreview-route,fr-route gh-accounting ghagent hacr-voice-inventory-repin
    harness-doctor-skills-owner home-autocommit home-reconcile-origin home-reconcile-tick
    host-caps-resync kanban kanban-cross-session-watch kanban-dispatcher,dispatcher
    kanban-handoff/freshness kanban-orphan-menu kanban-overlap-gate kanban-placement-watch
    kanban-pr-gate land-autopilot landing-queue live-edit-card main-ci-red-pager main-green-streak
    main-only-lints main-red-fastlane main-red-watch main-tip-red main-tip-red-rollup main-train
    milestone-qa-gate no_agent noise-census obligations openai-ultrafast-watch outside-exec
    pager-owner-card pr-only-ci-reds pr-red-triage prism prism-holds prism-not-to-flag-sweep
    prism-page-card prism-sendback-stopgap provision-floor respawn-baseline-accum
    review-deadman,deadman,kanban-review-deadman review-failsafe review-hold,_review-hold
    review-merge-pass,merge-pass,kanban-review-merge-pass root-install-on-land sendback-pr-state
    skills-variant-freshness suite-flake-detect weekly-live-sweep x2d-filament-low-card
""".split()
PEOPLE = ["ace,human:ace", "dan,human:dan", "human"]
OPERATORS = ["apollo,default,human:apollo,user,apollo/operator", "aegis,human:aegis,aegis/operator", "agora,agora/operator"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = rec.isolate(tmp_path, monkeypatch)
    rec.switch(root, actors="on")
    rows = []
    for kind, group in [("person", PEOPLE), ("operator_agent", OPERATORS), ("automation", MACHINES)]:
        for entry in group:
            name, *aliases = entry.split(",")
            rows.append(dict(id=name, aliases=aliases, operator=kind == "operator_agent" or name == "ace",
                             kind=kind, spawnable=False, assignee_label=None))
    (root / "config").mkdir()
    (root / "config/actors.json").write_text(json.dumps(dict(schema=1, actors=rows, external_prefixes=[])))
    return root


def noise(label):
    return wake._moved_noise((None, "commented", json.dumps({"author": label})), None)


def test_off_reads_once_per_evaluation(home):
    from unittest.mock import patch
    from gateway import kanban_wake_defer as defer
    from hermes_cli import record_switch

    rec.switch(home, actors="off")
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE tasks(id, status, assignee)")
        db.execute("CREATE TABLE task_events(id, task_id, kind, payload, actor_profile, actor_session_id, created_at)")
        db.executemany("INSERT INTO task_events VALUES (?, 'p', 'started', '{}', 'coder', NULL, 0)",
                       [(i,) for i in range(1, 51)])
        with patch.object(record_switch, "mode", wraps=record_switch.mode) as read:
            assert defer.owner_acted(db, {"task_id": "p", "owner": "human:apollo"}) is None
            assert read.call_count == 1
            read.reset_mock()
            with ident.actor_evaluation():
                for _ in range(50):
                    assert not noise("pr-only-ci-reds")
                    assert notify.same_operator("apollo", "default")
                    assert policy.find_ruled_parent(db, ["missing"]) is None
                    assert not policy.is_placeholder_assignee("coder")
            assert read.call_count == 1
        rec.switch(home, actors="on")
        assert noise("pr-only-ci-reds")


def test_readers(home, monkeypatch):
    monkeypatch.setattr(guard, "_load", lambda name: None)
    for entry in MACHINES + PEOPLE + OPERATORS:
        for label in entry.split(","):
            machine = entry in MACHINES
            assert noise(label) == machine, label
            assert ident.is_machine_author(label) == machine, label
            if machine:
                guard.check_hold_author("task", label, "deadman: hold example")
            assert tools._skip_midrun_author(label) == (entry.split(",")[0] in {
                "boomerang-wake", "kanban", "detached-run", "obligations", "review-failsafe", "ci-dead-run"}), label
            assert notify.same_operator(label, "default") == (label in {"default", "apollo", "human:apollo"})
            assert ident.is_operator_label(label) == (label.startswith("human:") or label in {
                "default", "apollo", "aegis", "ace", "user"}), label
            assert policy.is_placeholder_assignee(label) == (not machine), label
    assert not tools._skip_midrun_author("unverified:kanban")
    assert not wake._moved_noise(("session", "commented", '{"author":"pr-only-ci-reds"}'), None)
    assert policy.is_placeholder_assignee("tbd")
    assert not policy.is_placeholder_assignee("coder")
    assert noise("unverified:coder")
    with pytest.raises(guard.HoldAuthorRefused):
        guard.check_hold_author("task", "unverified:kanban", "deadman: hold example")


def test_quoted_hold_on_scratch_board(home, monkeypatch):
    monkeypatch.setattr(guard, "_load", lambda name: None)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="actor reader probe")
        for mode in ("off", "shadow", "on"):
            rec.switch(home, actors=mode)
            for name in ("pr-only-ci-reds", "sendback-pr-state"):
                if mode != "on":
                    with pytest.raises(guard.HoldAuthorRefused):
                        kb.add_comment(conn, tid, name, "deadman: hold example")
                else:
                    cid = kb.add_comment(conn, tid, name, "deadman: hold example")
                    row = conn.execute("SELECT actor_id, actor_kind FROM task_comments WHERE id=?", (cid,)).fetchone()
                    assert tuple(row) == (name, "automation")


def test_switch_and_failed_read(home, caplog):
    rec.switch(home, actors="off")
    assert not noise("pr-only-ci-reds")
    rec.switch(home, actors="shadow")
    assert not noise("pr-only-ci-reds")
    assert "pr-only-ci-reds" in caplog.text
    rec.switch(home, actors="on")
    assert noise("pr-only-ci-reds") and noise("sendback-pr-state")
    path = home / "config/actors.json"
    path.unlink()
    for broken in (None, "{"):
        if broken:
            path.write_text(broken)
        for author in guard.MACHINE_AUTHORS | ident._MIDRUN_SKIP_AUTHORS:
            assert noise(author), author
        assert not noise("coder")


def test_incomplete_registry_cannot_remove_proof_requirement(home, monkeypatch):
    path = home / "config/actors.json"
    doc = json.loads(path.read_text())
    doc["actors"] = [row for row in doc["actors"] if row["kind"] == "automation"]
    path.write_text(json.dumps(doc))
    assert not kanban_actors.resolve("default").operator
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: None)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: False)
    for label in policy.RULING_AUTHORS | kb.OPERATOR_PROFILES:
        assert ident.verified_profile_author(label) == f"unverified:{label}"


def test_ruling_needs_both_old_label_and_proof(home, caplog, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE tasks(id, status, assignee);
            INSERT INTO tasks VALUES ('p','triage','coder');
            CREATE TABLE task_events(id,task_id,kind,payload);
            CREATE TABLE task_comments(id INTEGER PRIMARY KEY,task_id,author,actor_proof);
            INSERT INTO task_comments VALUES (1,'p','default','none');
        """)
        def ruling():
            return policy.find_ruled_parent(db, ["p"])

        rec.switch(home, actors="shadow")
        assert ruling()["comment_id"] == 1
        assert "ruling" in caplog.text
        rec.switch(home, actors="on")
        marked = kanban_sign_grants.granted_author("default", "g-0123456789abcdef")
        db.execute("UPDATE task_comments SET author=?,actor_proof='grant'", (marked,))
        assert ruling() is None  # A delegated review cannot authorize worker dispatch.
        db.execute("UPDATE task_comments SET author='default'")
        with monkeypatch.context() as patch:
            patch.setattr(kanban_actors, "resolve", lambda author: pytest.fail(author))
            for proof in (None, "none", "run", "cron", "grant"):
                db.execute("UPDATE task_comments SET actor_proof=?", (proof,))
                assert ruling() is None
        for entry in MACHINES + PEOPLE + OPERATORS:
            for label in entry.split(","):
                db.execute("UPDATE task_comments SET author=?,actor_proof='gateway'", (label,))
                assert bool(ruling()) == (label in {"apollo", "default", "ace", "user"}), label
        db.execute("INSERT INTO task_comments VALUES (2,'p','apollo','none')")
        db.execute("INSERT INTO task_comments VALUES (3,'p','ace','token')")
        assert ruling()["comment_id"] == 3
