"""D2 C3: exercise the readers against the same board, including every C1 label."""
import asyncio
import contextvars
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from gateway import kanban_boomerang_wake as wake, kanban_notify_suppress as notify, kanban_owner_wake as owner_wake
from hermes_cli import kanban_close_on_guard as guard, kanban_db as kb, kanban_identity as ident, kanban_worker_policy as policy
from hermes_cli import kanban_actors, kanban_sign_grants, record_switch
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
    monkeypatch.setattr(ident, "_DIFFERED", set(), raising=False)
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
    from gateway import kanban_wake_defer as defer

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
            # The registry adds no filler: ace, dan, user, agora and the three */operator names stay as written.
            assert policy.is_placeholder_assignee(label) == (label.startswith("human:") or label in {
                "apollo", "default", "aegis", "human"}), label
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
    assert noise("pr-only-ci-reds")     # the registry is in use
    assert kanban_actors.resolve("default").operator and kanban_actors.resolve("ace").operator
    assert notify.same_operator("apollo", "default") and ident.is_root_profile("apollo")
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
            for proof in ("none", "run", "cron", "grant"):
                db.execute("UPDATE task_comments SET actor_proof=?", (proof,))
                assert ruling() is None
        for entry in MACHINES + PEOPLE + OPERATORS:
            for label in entry.split(","):
                db.execute("UPDATE task_comments SET author=?,actor_proof='gateway'", (label,))
                assert bool(ruling()) == (label in {"apollo", "default", "ace", "user"}), label
        db.execute("INSERT INTO task_comments VALUES (2,'p','apollo','none')")
        db.execute("INSERT INTO task_comments VALUES (3,'p','ace','token')")
        assert ruling()["comment_id"] == 3


def ruled_board(*comments, slug="default"):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("CREATE TABLE tasks(id, status, assignee); CREATE TABLE task_events(id,task_id,kind,payload);"
                     "CREATE TABLE task_comments(id INTEGER PRIMARY KEY,task_id,author,actor_proof);"
                     "CREATE TABLE board_identity(slug, stamps_from);")
    db.execute("INSERT INTO board_identity VALUES (?, NULL)", (slug,))
    for parent, author, proof in comments:
        db.execute("INSERT INTO tasks SELECT ?,'triage','coder' WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE id=?)",
                   (parent, parent))
        db.execute("INSERT INTO task_comments(task_id,author,actor_proof) VALUES (?,?,?)", (parent, author, proof))
    return closing(db)


def test_a_ruling_from_before_the_switch_still_counts(home, monkeypatch):
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: None)
    monkeypatch.setattr(kb, "_operator_token_state", lambda: "absent")
    monkeypatch.setattr(ident, "_runs_under_operator_gateway", lambda name: False)
    kb.init_db()
    with kb.connect_closing() as conn:
        def ruled(tid):
            return policy.find_ruled_parent(conn, [tid]) is not None

        before, after, proven = (kb.create_task(conn, title=t, triage=True) for t in ("before", "after", "proven"))
        rec.switch(home, actors="off")
        kb.add_comment(conn, before, "default", "go")
        rec.switch(home, actors="on")
        kanban_actors.backfill(conn, apply=True)
        kb.add_comment(conn, after, "default", "go")
        assert ruled(before) and not ruled(after)
        monkeypatch.setattr(kb, "_operator_token_state", lambda: "ok")
        kb.add_comment(conn, proven, "default", "go")
        assert ruled(proven)


def test_an_answer_from_before_the_switch_still_counts(home, monkeypatch, caplog):
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: None)
    monkeypatch.setattr(kb, "_operator_token_state", lambda: "absent")
    monkeypatch.setattr(ident, "_runs_under_operator_gateway", lambda name: False)
    kb.init_db()
    with kb.connect_closing() as conn:
        def asked(title):
            tid = kb.create_task(conn, title=title, assignee="coder")
            assert kb.block_task(conn, tid, reason="A or B?", kind="needs_input")
            return tid

        before, after = asked("before"), asked("after")
        rec.switch(home, actors="off")
        kb.add_comment(conn, before, "default", "APOLLO RULED: A")
        assert kb._ruled_since_block(conn, before)
        rec.switch(home, actors="on")
        kanban_actors.backfill(conn, apply=True)
        kb.add_comment(conn, after, "default", "APOLLO RULED: A")
        assert kb._ruled_since_block(conn, before) and not kb._ruled_since_block(conn, after)
        kb.add_comment(conn, before, "default", "APOLLO RULED: B")  # stamped: without the registry it counts for nothing
        registry = home / "config/actors.json"
        rows = registry.read_text()
        registry.unlink()
        assert kb._ruled_since_block(conn, before) and not kb._ruled_since_block(conn, after)
        registry.write_text(rows)
        rec.switch(home, actors="shadow")
        assert kb._ruled_since_block(conn, before) and "ruling differs" not in caplog.text
        rec.switch(home, actors="on")
        conn.execute("UPDATE board_identity SET slug = 'copy'")  # an imported board: only a stamp proves an answer there
        assert not kb._ruled_since_block(conn, before)


@pytest.mark.parametrize("first", ["comment under shadow", "comment under on", "backfill"])
def test_a_ruling_written_while_the_switch_is_back_off_needs_proof(home, monkeypatch, first):
    """Prism a38f59802166: on, off, an unstamped comment, on again."""
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: None)
    monkeypatch.setattr(kb, "_operator_token_state", lambda: "absent")
    monkeypatch.setattr(ident, "_runs_under_operator_gateway", lambda name: False)
    rec.switch(home, actors="off")
    kb.init_db()
    with kb.connect_closing() as conn:
        def answered(author):
            tid = kb.create_task(conn, title="ask", assignee="coder")
            assert kb.block_task(conn, tid, reason="A or B?", kind="needs_input")
            kb.add_comment(conn, tid, author, "APOLLO RULED: A")
            return tid

        before = answered("ace")
        for _ in range(2):      # a second rollback does not move the boundary
            rec.switch(home, actors="shadow" if "shadow" in first else "on")
            if first == "backfill":
                kanban_actors.backfill(conn, apply=True)
            else:
                kb.add_comment(conn, before, "coder", "note")
            rec.switch(home, actors="off")
            during = answered("ace")
            assert policy.find_ruled_parent(conn, [during]) and kb._ruled_since_block(conn, during)
            rec.switch(home, actors="on")
            assert policy.find_ruled_parent(conn, [before]) and kb._ruled_since_block(conn, before)
            assert not policy.find_ruled_parent(conn, [during]) and not kb._ruled_since_block(conn, during)


@pytest.mark.parametrize("stamped", [True, False])
def test_a_board_that_was_already_stamped_keeps_its_boundary_on_upgrade(home, stamped):
    """Prism fab873db33fe: shadow, then off, both on a build without ``stamps_from``."""
    rec.switch(home, actors="off")
    kb.init_db()
    with kb.connect_closing() as conn:
        before, during = (kb.create_task(conn, title=t, triage=True) for t in ("before", "during"))
        kb.add_comment(conn, before, "ace", "go")
        if stamped:
            rec.switch(home, actors="shadow")
            kb.add_comment(conn, before, "coder", "note")
            rec.switch(home, actors="off")
        kb.add_comment(conn, during, "ace", "go")
        conn.execute("ALTER TABLE board_identity DROP COLUMN stamps_from")
    kb._INITIALIZED_PATHS.clear()
    rec.switch(home, actors="on")
    with kb.connect_closing() as conn:
        kb.add_comment(conn, before, "coder", "the first note on the new build")
        assert policy.find_ruled_parent(conn, [before])
        assert bool(policy.find_ruled_parent(conn, [during])) is not stamped


@pytest.mark.parametrize("outage", ["gone", "records: [", "records: []", "- records", "[]", "records", "0", "null", "", "one failed read"])
def test_an_unproven_answer_written_while_the_config_is_out_never_counts(home, monkeypatch, outage):
    """Prism 4ec11789ed44, c24022210441, 3944fed65729: the switch reads off then, and with no stamp the comment read as
    one from before it."""
    kb.init_db()
    with kb.connect_closing() as conn:
        def answered(**how):
            tid = kb.create_task(conn, title="ask", assignee="coder")
            assert kb.block_task(conn, tid, reason="A or B?", kind="needs_input")
            kb.add_comment(conn, tid, "default", "APOLLO RULED: A", **how)
            return tid

        config = home / "config.yaml"
        written = config.read_text()
        if outage == "gone":
            config.unlink()
        elif outage == "one failed read":
            read, stamp = record_switch._board_owner_config, kanban_actors.stamp_comment

            def torn(path):
                monkeypatch.setattr(record_switch, "_board_owner_config", read)
                raise OSError("torn read")

            def stamp_during_it(*args, **how):
                monkeypatch.setattr(kanban_actors, "stamp_comment", stamp)
                monkeypatch.setattr(record_switch, "_board_owner_config", torn)
                record_switch._CACHE.clear()
                stamp(*args, **how)

            monkeypatch.setattr(kanban_actors, "stamp_comment", stamp_during_it)
        else:
            config.write_text(outage)
        during = answered(unproven_author=True)
        rec.switch(home, actors="off")
        before = answered(unproven_author=True)  # switched off on purpose: the label is still the rule
        config.write_text(written)
        assert not kb._ruled_since_block(conn, during) and policy.find_ruled_parent(conn, [during]) is None
        assert kb._ruled_since_block(conn, before)


@pytest.mark.parametrize("surface", ["gateway slash", "browser"])
def test_a_ruling_typed_in_a_chat_while_the_config_is_out_never_counts(home, monkeypatch, surface):
    """Prism b7f93d688455: a chat names its process's profile as the author and does not say that it is unproven."""
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: None)
    kb.init_db()
    config = home / "config.yaml"
    written = config.read_text()
    with kb.connect_closing() as conn:
        def typed(chat):
            tid = kb.create_task(conn, title="ask", triage=True)
            with monkeypatch.context() as patch:
                if chat and surface == "browser":
                    patch.setenv(kanban_actors.WEB_CHAT_ENV, "1")
                elif chat:
                    patch.setattr(kb, "_process_is_gateway", lambda: True)
                hand_typed = kb.HAND_TYPED_SLASH.set(chat and surface != "browser")
                try:
                    kb.add_comment(conn, tid, "default", "go")
                finally:
                    kb.HAND_TYPED_SLASH.reset(hand_typed)
            return tid

        config.write_text("[]")
        during, terminal = typed(chat=True), typed(chat=False)
        rec.switch(home, actors="off")
        switched_off = typed(chat=True)
        config.write_text(written)
        assert not policy.find_ruled_parent(conn, [during])
        assert policy.find_ruled_parent(conn, [terminal]) and policy.find_ruled_parent(conn, [switched_off])


def test_an_imported_board_brings_no_ruling(home):
    from hermes_cli import kanban_transfer as transfer

    rec.switch(home, actors="off")
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="ruled at home", triage=True)
        kb.add_comment(conn, tid, "default", "go")
    target = transfer.import_board(transfer.export_board("default", str(home / "export"))["archive"])["board"]
    rec.switch(home, actors="on")
    with kb.connect_closing() as own, kb.connect_closing(board=target) as copy:
        assert policy.find_ruled_parent(own, [tid]) and not policy.find_ruled_parent(copy, [tid])
        # As an import from before 2514 left it, once gc_events has pruned its events: nothing says "imported" any more.
        copy.execute("UPDATE task_comments SET actor_proof = NULL")
        copy.execute("UPDATE board_identity SET source_board_id = NULL")
        copy.execute("DELETE FROM task_events")
        assert policy.find_ruled_parent(own, [tid]) and not policy.find_ruled_parent(copy, [tid])


def test_only_the_default_board_keeps_a_ruling_without_a_stamp(home):
    for slug, keeps in (("default", True), ("default-2", False)):
        with ruled_board(("old", "Apollo", None), ("proven", "apollo", "gateway"), slug=slug) as db:
            assert bool(policy.find_ruled_parent(db, ["old"])) == keeps
            assert policy.find_ruled_parent(db, ["proven"])
            db.execute("DELETE FROM board_identity")     # a snapshot or a copy
            assert not policy.find_ruled_parent(db, ["old"])


@pytest.mark.parametrize("listed", [True, False])
def test_an_operator_row_decides_for_the_labels_it_leaves_out(home, listed):
    path = home / "config/actors.json"
    doc = json.loads(path.read_text())
    doc["actors"] = [row for row in doc["actors"] if row["id"] != "apollo"]
    if listed:
        doc["actors"].append(dict(id="apollo", aliases=[], operator=False, kind="operator_agent", spawnable=False,
                                  assignee_label=None))
    path.write_text(json.dumps(doc))
    assert kanban_actors.resolve("user").operator is kanban_actors.resolve("apollo").operator is not listed
    with ruled_board(("p", "user", "token")) as db:
        assert bool(policy.find_ruled_parent(db, ["p"])) is not listed


def test_no_reader_takes_a_decorated_label_as_a_machine_but_one(home, monkeypatch):
    monkeypatch.setattr(guard, "_load", lambda name: None)
    for name in ("kanban", "boomerang-wake", "pr-only-ci-reds", "detached-run"):
        for label in (f"{name} (subagent)", f"[grant:g-0123456789abcdef] {name} (subagent)"):
            assert noise(label) == (label == "pr-only-ci-reds (subagent)"), label     # the moved check
            assert not ident.is_machine_author(label), label                         # the close-on guard
            assert not tools._skip_midrun_author(label), label
            with pytest.raises(guard.HoldAuthorRefused):
                guard.check_hold_author("task", label, "deadman: hold example")


def test_shadow_logs_each_difference_once(home, caplog):
    rec.switch(home, actors="shadow")
    with ruled_board(*((f"p{i}", "default", "none") for i in range(20))) as db:
        for i in range(20):
            assert not noise("pr-only-ci-reds")
            assert policy.find_ruled_parent(db, [f"p{i}"])
        noise("sendback-pr-state")
    lines = [r.getMessage() for r in caplog.records if "records.actors" in r.getMessage()]
    assert [line.split(" legacy")[0] for line in lines] == [
        "records.actors machine label='pr-only-ci-reds'", "records.actors ruling label='default'",
        "records.actors machine label='sendback-pr-state'"]


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_scan_looks_a_label_up_once(home, mode):
    from gateway import kanban_wake_defer as defer

    rec.switch(home, actors=mode)
    with ruled_board(*((f"p{i}", "default", "gateway") for i in range(50))) as db, \
            patch.object(kanban_actors, "resolve", wraps=kanban_actors.resolve) as look:
        db.executescript("DROP TABLE task_events; CREATE TABLE task_events(id, task_id, kind, payload, actor_profile, "
                         "actor_session_id, created_at);")
        db.executemany("INSERT INTO task_events VALUES (?, 'p', 'started', '{}', ?, NULL, 0)",
                       [(i, ("default", "apollo", "coder")[i % 3]) for i in range(1, 385)])
        assert defer.owner_acted(db, {"task_id": "p", "owner": "apollo"}) is None
        assert sorted(c.args[0] for c in look.call_args_list) == ["apollo", "default"]
        look.reset_mock()
        db.execute("UPDATE tasks SET status='done'")
        assert policy.find_ruled_parent(db, ["missing"] + [f"p{i}" for i in range(50)])["parent"] == "p0"
        assert look.call_count == 1


def test_off_bare_readers_do_not_stat_per_call(home, monkeypatch):
    monkeypatch.setattr(record_switch, "RECHECK_S", 60)
    rec.switch(home, actors="off")
    with ruled_board(("p", "default", None)) as db, \
            patch.object(record_switch.os, "stat", wraps=record_switch.os.stat) as stat:
        for _ in range(1000):
            noise("pr-only-ci-reds")
            ident.skip_midrun_note("coder")
            guard.check_hold_author("task", "kanban", "deadman: hold example")
            policy.is_placeholder_assignee("coder")
            notify.same_operator("apollo", "default")
            policy.find_ruled_parent(db, ["p"])
        assert sum(str(c.args[0]).endswith("config.yaml") for c in stat.call_args_list) <= 5


def test_a_bad_registry_is_parsed_once_and_a_repaired_one_is_read(home):
    path = home / "config/actors.json"
    good = path.read_text()
    path.write_text("{")
    with patch.object(kanban_actors, "load", wraps=kanban_actors.load) as load:
        for _ in range(5):
            assert kanban_actors.resolve("pr-only-ci-reds").kind == "unknown"
        assert load.call_count == 1
        path.write_text(good)
        assert kanban_actors.resolve("pr-only-ci-reds").kind == "automation"
        path.write_text(good + " ")
        busy = kanban_actors.RegistryError("busy")
        busy.__cause__ = PermissionError()
        load.side_effect = busy                 # not the file's fault: asked again, the file unchanged
        assert kanban_actors.resolve("pr-only-ci-reds").kind == "unknown"
        load.side_effect = None
        assert kanban_actors.resolve("pr-only-ci-reds").kind == "automation"


def test_a_registry_cannot_move_the_root_names(home, caplog):
    path = home / "config/actors.json"
    doc = json.loads(path.read_text())
    next(row for row in doc["actors"] if row["id"] == "apollo")["operator"] = False
    path.write_text(json.dumps(doc))
    assert ident.is_root_profile("apollo") and ident.is_root_profile("default") and not ident.is_root_profile("user")
    assert "records.actors root label='apollo'" in caplog.text


def test_a_name_longer_than_a_path_component(home):
    assert not noise("a" * 256)
    assert not tools._skip_midrun_author("a" * 256)
    assert kanban_actors.resolve("a" * 256).kind == "unknown"


def test_a_failed_lookup_keeps_todays_answer(home, caplog):
    with patch.object(kanban_actors, "resolve", side_effect=OSError("no answer")):
        assert noise("kanban") and not noise("pr-only-ci-reds")
        assert tools._skip_midrun_author("kanban") and not tools._skip_midrun_author("coder")
        assert notify.same_operator("apollo", "default")
    assert "lookup failed: OSError" in caplog.text


def test_an_ended_evaluation_answers_nobody(home):
    """A task or a copied context started inside one outlives it."""
    async def scan():
        ended = asyncio.Event()

        async def child():
            await ended.wait()
            return ident.actor_mode()

        rec.switch(home, actors="off")
        with ident.actor_evaluation():
            assert ident.actor_mode() == "off"
            task, copied = asyncio.create_task(child()), contextvars.copy_context()
            rec.switch(home, actors="on")
            assert ident.actor_mode() == copied.run(ident.actor_mode) == "off"
        ended.set()
        return await task, copied.run(ident.actor_mode), copied.run(noise, "pr-only-ci-reds")

    assert asyncio.run(scan()) == ("on", "on", True)


def test_an_evaluation_wraps_plain_functions_only():
    async def coroutine():
        pass

    def generator():
        yield

    async def both():
        yield

    for fn in (coroutine, generator, both):
        with pytest.raises(TypeError, match="cannot wrap"):
            ident.actor_evaluation()(fn)


def test_a_childs_note_on_another_card_wakes_its_owner(home, monkeypatch):
    """Stamped by the kernel: a delegated child's profile is a worker's, and no run is linked to the note."""
    (home / "profiles/coder").mkdir(parents=True)
    (home / "profiles/coder/config.yaml").write_text("{}")
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="parked")
        cid = kb.add_comment(conn, tid, "coder (subagent)", "note")
        assert tuple(conn.execute("SELECT actor_kind,actor_proof,run_id FROM task_comments WHERE id=?", (cid,)).fetchone()
                     ) == ("worker", "none", None)
        for mode in ("off", "shadow", "on"):
            assert not owner_wake.machine_comment(
                "coder (subagent)", "another-session", conn=conn, task_id=tid, comment_id=cid, mode=mode)


def test_a_note_by_a_child_of_a_machine_wakes_the_owner(home):
    """Prism 764a11af9dca: ``kanban (subagent)`` is not the kernel's own note."""
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="parked")
        for author, quiet in (("kanban (subagent)", False), ("[grant:g-0123456789abcdef] kanban (subagent)", False),
                              ("unverified:kanban (subagent)", True), ("kanban", True)):
            cid = kb.add_comment(conn, tid, author, "note")
            assert conn.execute("SELECT actor_kind FROM task_comments WHERE id=?", (cid,)).fetchone()[0] == "automation"
            assert [owner_wake.machine_comment(author, "another-session", conn=conn, task_id=tid, comment_id=cid, mode=mode)
                    for mode in ("off", "shadow", "on")] == [quiet] * 3, author


def stamped_comment(conn, author, kind, proof, run_id=None):
    tid = kb.create_task(conn, title="parked")
    cid = kb.add_comment(conn, tid, author, "note")
    conn.execute("UPDATE task_comments SET actor_id=?, actor_kind=?, actor_proof=?, via_child=0, run_id=? WHERE id=?",
                 (author, kind, proof, run_id, cid))
    return lambda name=author, mode="on": owner_wake.machine_comment(
        name, "another-session", conn=conn, task_id=tid, comment_id=cid, mode=mode)


@pytest.mark.parametrize(("run_id", "kind", "quiet"), [
    (7, "worker", True), (None, "worker", False), (None, "unknown", False), (None, "automation", True),
])
def test_a_worker_comment_wakes_the_owner_unless_it_is_the_cards_own(home, run_id, kind, quiet):
    kb.init_db()
    with kb.connect_closing() as conn:
        machine = stamped_comment(conn, "coder", kind, "run", run_id)
        assert [machine(mode=mode) for mode in ("off", "shadow", "on")] == [False, False, quiet]


def test_an_archived_comment_is_judged_by_its_name(home):
    """Only comments of cards closed 14 days ago move, and no scan waits for one: the archive file is not read."""
    kb.init_db()
    with kb.connect_closing() as conn:
        machine = stamped_comment(conn, "new-producer", "automation", "none")
        assert machine()
        conn.execute("DELETE FROM task_comments")
        assert not machine() and machine("kanban")
