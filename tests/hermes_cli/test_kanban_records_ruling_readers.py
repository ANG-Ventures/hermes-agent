"""D1 A10: a route or ruling needs a decision, not a convincing label."""
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_identity as ident, kanban_records, kanban_sign_grants as grants
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, decisions="on")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name == "apollo")
    kb.init_db()
    with kb.connect_closing() as conn:
        yield home, conn, kb.create_task(conn, title="route")


def test_flagship_requires_record(board, caplog):
    home, c, tid = board
    c.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES(?,?,?,?)",
              (tid, "apollo", "flagship override: historical", int(time.time())))
    assert not kb._card_flagship_authorized(c, tid)
    rec.switch(home, decisions="shadow")
    kb.record_switch.mode("decisions", fresh=True)
    assert kb._card_flagship_authorized(c, tid)
    assert f"record_mismatch name=decisions key={tid}" in caplog.text
    rec.switch(home, decisions="on")
    kb.record_switch.mode("decisions", fresh=True)
    kb.authorize_flagship(c, tid, "apollo", "approved")
    assert kb._card_flagship_authorized(c, tid)


@pytest.mark.parametrize("proof", ["rebuilt", "imported", "worker_run", "machine", "unverified"])
def test_force_exact_pair_and_proof(board, proof):
    _, c, tid = board
    kb.add_comment(c, tid, "apollo", "model force: Lane/Family/ID reason")
    assert kb.model_force_comment_present(c, tid, "Lane", "Family/ID")
    assert not kb.model_force_comment_present(c, tid, "lane", "Family/ID")
    assert not kb.model_force_comment_present(c, tid, "Lane", "Family/id")
    c.execute("UPDATE decisions SET proof=?", (proof,))
    assert not kb.model_force_comment_present(c, tid, "Lane", "Family/ID")


def test_review_grant_cannot_authorize_route(board, monkeypatch):
    _, c, tid = board
    monkeypatch.setattr(grants, "enabled", lambda: True)
    gid = "g-0123456789abcdef"
    cid = kb.add_comment(c, tid, "apollo", "model force: Lane/ID reason")
    c.execute("UPDATE task_comments SET grant_id=?, author=? WHERE id=?", (gid, grants.granted_author("apollo", gid), cid))
    c.execute("UPDATE decisions SET proof='grant', grant_id=?", (gid,))
    c.execute("INSERT INTO sign_grants(grant_id,task_id,verbs,by_author,child_session_ref,parent_model,child_model,"
              "created_at,expires_at) VALUES(?,?,'[\"verdict\"]' ,'apollo','child','same','same',0,?)", (gid, tid, int(time.time()) + 300))
    assert not kb.model_force_comment_present(c, tid, "Lane", "ID")
    c.execute("UPDATE sign_grants SET revoked_at=1")
    assert not kb.model_force_comment_present(c, tid, "Lane", "ID")
    c.execute("UPDATE sign_grants SET revoked_at=NULL, expires_at=1")
    assert not kb.model_force_comment_present(c, tid, "Lane", "ID")


def test_block_subject_and_home_precedence(board):
    _, c, tid = board
    kb._append_event(c, tid, "blocked")
    kb.add_comment(c, tid, "apollo", "OPERATOR OVERRIDE: Discord 3000000000000000000", session_ref=kb.derive_session_ref("home"))
    assert kb.home_ruling_msg_id(c, tid, "home") is None
    for sid, msg in [("home", 999999999999999999), ("home", 1000000000000000000), ("other", 2000000000000000000)]:
        kb.add_comment(c, tid, "apollo", f"APOLLO ACE RULED: msg {msg}", session_ref=kb.derive_session_ref(sid))
    assert kb._ruled_since_block(c, tid)
    kb._append_event(c, tid, "blocked")
    assert not kb._ruled_since_block(c, tid)
    assert kb.home_ruling_msg_id(c, tid, "home") == 1000000000000000000
    with pytest.raises(kb.ForeignSessionMutationError, match="newer human ruling"):
        kb._check_ruling_precedence(c, tid, "block", "home", "msg 999999999999999999")
    kb._check_ruling_precedence(c, tid, "block", "home", "msg 1000000000000000000")
    c.execute("UPDATE decisions SET proof='rebuilt'")
    assert kb.home_ruling_msg_id(c, tid, "home") is None
    kb._append_event(c, tid, "operator_override", {"by_sessions": ["home"], "reason": "msg 999999999999999999"})
    assert kb.home_ruling_msg_id(c, tid, "home") == 999999999999999999


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_missing_table(board, monkeypatch, caplog, mode):
    """Shadow never changes an answer, whatever is wrong with the rows; ``on`` never invents one."""
    from hermes_cli import model_policy
    home, c, tid = board
    kb.add_comment(c, tid, "apollo", "flagship override: approved")
    kb.add_comment(c, tid, "apollo", "model force: Lane/ID reason")
    rec.switch(home, decisions=mode)
    kb.record_switch.mode("decisions", fresh=True)
    c.execute("DROP TABLE decisions")
    monkeypatch.setattr(model_policy, "validate_assignee_route", lambda *a, **kw: kw["allow_flagship_reason"])
    readers = [(kb._card_flagship_authorized, (), True), (kb.model_force_comment_present, ("Lane", "ID"), True),
               (kb.home_ruling_msg_id, ("home",), None), (kb._ruled_since_block, (), False),
               (lambda c, tid: kb._route_flagship_reason(c, tid, "worker", "again", "apollo", verb="assign"), (), None)]
    kb._append_event(c, tid, "blocked")
    for reader, args, legacy in readers:
        if mode == "on":
            with pytest.raises(kanban_records.RecordsUnreadable):
                reader(c, tid, *args)
        else:
            assert reader(c, tid, *args) == legacy
    assert ("new=unreadable (RecordsAbsent" in caplog.text) == (mode == "shadow")


def test_unreadable_review_rows_in_shadow(board, caplog):
    home, c, tid = board
    rec.switch(home, reviews="shadow")
    kb.record_switch.mode("reviews", fresh=True)
    c.execute("DROP TABLE review_cycles")
    assert kb._assignment_in_review(c, tid) is kb._review_cycle_scan(c, tid)[1]
    assert "record_mismatch name=reviews" in caplog.text


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("marker, reader", [
    ("flagship override: approved there", kb._card_flagship_authorized),
    ("model force: Lane/ID reason", lambda c, tid: kb.model_force_comment_present(c, tid, "Lane", "ID")),
    ("APOLLO RULED: yes", kb._ruled_since_block),
])
def test_marker_must_open_the_comment(board, mode, marker, reader):
    home, c, tid = board
    assert kb.block_task(c, tid, kind="needs_input", reason="which one?")
    kb.add_comment(c, tid, "apollo", "Example from another card:\n" + marker)
    kb.add_comment(c, tid, "apollo", "changes requested (operator send-back, apollo: redo): " + marker)
    rec.switch(home, decisions=mode)
    kb.record_switch.mode("decisions", fresh=True)
    assert not reader(c, tid)
    rec.switch(home, decisions="on")
    kb.record_switch.mode("decisions", fresh=True)
    kb.add_comment(c, tid, "apollo", "  " + marker + "\nwhy")
    rec.switch(home, decisions=mode)
    kb.record_switch.mode("decisions", fresh=True)
    assert reader(c, tid)


def test_forced_model_with_a_space(board, monkeypatch):
    from hermes_cli import model_registry, profiles
    _, c, tid = board
    monkeypatch.setattr(profiles, "current_profile_name", lambda *a: "apollo")
    monkeypatch.setattr(model_registry, "catalog_for", lambda provider: ("claude-alr/claude-sonnet-5-5",))
    assert kb.set_model_override(c, tid, "edge beta", "claude-alr",
                                 force_model_reason="lag, not on the lane list; reason=catalog")
    assert c.execute("SELECT subject FROM decisions").fetchone()[0] == "claude-alr/edge beta"
    assert kb.model_force_comment_present(c, tid, "claude-alr", "edge beta")
    assert not kb.model_force_comment_present(c, tid, "claude-alr", "edge")


def test_hand_written_force_names_its_first_word(board):
    """Only the kernel vouches for an id with a space; prose after a hand-written pair is not part of it."""
    _, c, tid = board
    kb.add_comment(c, tid, "apollo", "model force: Lane/ID is not on the lane list; reason=catalog lag")
    assert kb.model_force_comment_present(c, tid, "Lane", "ID")
    assert not kb.model_force_comment_present(c, tid, "Lane", "ID is")


@pytest.mark.parametrize("marker, subject, reader", [
    ("flagship override: approved there", "flagship", kb._card_flagship_authorized),
    ("model force: Lane/ID reason", "Lane/ID", lambda c, tid: kb.model_force_comment_present(c, tid, "Lane", "ID")),
    ("APOLLO RULED: yes", None, kb._ruled_since_block),
])
def test_row_an_older_build_wrote_from_a_quote(board, marker, subject, reader):
    """That build recorded a marker on any line. Such a row proves nothing, and hides no real one below it."""
    _, c, tid = board
    kb._append_event(c, tid, "blocked")
    block = str(c.execute("SELECT MAX(id) FROM task_events WHERE kind='blocked'").fetchone()[0])

    def quote():
        cid = kb.add_comment(c, tid, "apollo", "Example from another card:\n" + marker)
        kind, value = ("model_route", "allowed") if subject else ("ruling", "answered")
        c.execute("INSERT INTO decisions(task_id,kind,subject,value,reason,by_actor,proof,comment_id,created_at) "
                  "VALUES(?,?,?,?,?,'apollo','operator',?,?)",
                  (tid, kind, subject or block, value, marker, cid, int(time.time())))

    quote()
    assert not reader(c, tid)
    kb.add_comment(c, tid, "apollo", marker)
    quote()
    assert reader(c, tid)


def test_dashboard_name_is_not_operator_proof(board):
    _, c, tid = board
    kb.add_comment(c, tid, "apollo", "model force: Lane/ID reason", unproven_author=True)
    assert not kb.model_force_comment_present(c, tid, "Lane", "ID")


def test_force_batch_without_audit_author(board, monkeypatch):
    from hermes_cli import model_registry, profiles
    _, c, tid = board
    monkeypatch.setattr(profiles, "current_profile_name", lambda *a: "apollo")
    monkeypatch.setattr(model_registry, "catalog_for", lambda provider: ("claude-alr/claude-sonnet-5-5",))
    write = kb.BatchRouteWrite(tid, touch_model=True, model="claude-sonnet-4-8", provider="claude-alr",
                               force_model_reason="catalog lag")
    kb.apply_batch_route_writes(c, [write])
    assert kb.model_force_comment_present(c, tid, write.provider, write.model)


def test_override_line_does_not_answer_the_question(board):
    """The pager stops at the operator's answer, not at any order he gives: the same card pages in both modes."""
    home, c, tid = board
    rec.switch(home, decisions="on", waits="on")
    kb.record_switch.mode("waits", fresh=True)
    c.execute("UPDATE tasks SET status='ready',priority=100 WHERE id=?", (tid,))
    assert kb.block_task(c, tid, kind="needs_input", reason="Choose\nunblock_when: ruling:choice")

    def paged():
        out = []
        for decisions in ("off", "shadow", "on"):
            for waits in ("off", "on"):
                rec.switch(home, decisions=decisions, waits=waits)
                for name in ("decisions", "waits"):
                    kb.record_switch.mode(name, fresh=True)
                out.append(bool(kb.needs_input_page_candidates(c)))
        return out

    kb.add_comment(c, tid, "apollo", "OPERATOR OVERRIDE: proceed\nOPERATOR CUT RULING: no send-back")
    assert paged() == [True] * 6
    rec.switch(home, decisions="on", waits="on")
    kb.record_switch.mode("decisions", fresh=True)
    kb.add_comment(c, tid, "apollo", "APOLLO RULED: A")
    assert paged() == [False] * 6


def test_typed_pager_checks_decision(board):
    home, c, tid = board
    rec.switch(home, decisions="on", waits="on")
    kb.record_switch.mode("waits", fresh=True)
    c.execute("UPDATE tasks SET status='ready',priority=100 WHERE id=?", (tid,))
    assert kb.block_task(c, tid, kind="needs_input", reason="Choose\nunblock_when: ruling:choice")
    assert kb.needs_input_page_candidates(c)
    kb.add_comment(c, tid, "apollo", "APOLLO RULED: proceed")
    assert not kb.needs_input_page_candidates(c)
    c.execute("DROP TABLE decisions")
    with pytest.raises(RuntimeError, match="cannot read ruling"):
        kb.needs_input_page_candidates(c)


def test_renew_in_shadow(board, monkeypatch):
    from hermes_cli import model_policy
    home, c, tid = board
    c.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES(?,?,?,?)",
              (tid, "apollo", "flagship override: historical", int(time.time())))
    rec.switch(home, decisions="shadow")
    kb.record_switch.mode("decisions", fresh=True)
    monkeypatch.setattr(model_policy, "validate_assignee_route", lambda *a, **kw: kw["allow_flagship_reason"])
    assert kb._route_flagship_reason(c, tid, "worker", "renew", "apollo", verb="assign") == "renew"


@pytest.mark.parametrize("body", [
    "APOLLO ACE RULED: msg 999999999999999999 superseded by msg 1000000000000000000",
    "APOLLO ACE RULED: msg 1000000000000000000 replaces msg 999999999999999999",
    "APOLLO ACE RULED: msg 999999999999999999\nsee msg 1000000000000000000",
])
def test_newest_on_one_line(board, body):
    _, c, tid = board
    kb.add_comment(c, tid, "apollo", body, session_ref=kb.derive_session_ref("home"))
    assert c.execute("SELECT source_msg FROM decisions WHERE subject='home'").fetchone()[0] == str(kb.ruling_msg_id(body))
    assert kb.home_ruling_msg_id(c, tid, "home") == 1000000000000000000


def test_home_citation_without_block_answer(board):
    _, c, tid = board
    kb._append_event(c, tid, "blocked")
    body = "APOLLO: ACE ruled run phase 4 now (msg 1555251991385743474)"
    kb.add_comment(c, tid, "apollo", body, session_ref=kb.derive_session_ref("home"))
    assert not kb._ruled_since_block(c, tid)
    with pytest.raises(kb.ForeignSessionMutationError, match="newer human ruling"):
        kb._check_ruling_precedence(c, tid, "unblock", "home", "msg 1555000000000000000")


def test_discord_citation_preserved(board):
    _, c, tid = board
    body = "APOLLO ACE RULED: Discord 1555251991385743474"
    kb.add_comment(c, tid, "apollo", body, session_ref=kb.derive_session_ref("home"))
    assert c.execute("SELECT source_msg FROM decisions").fetchone()[0] == "1555251991385743474"
    assert kb.home_ruling_msg_id(c, tid, "home") is None


def test_each_ruling_line_keeps_its_own_citation(board):
    _, c, tid = board
    kb.add_comment(c, tid, "apollo", "APOLLO: ACE said go (msg 1555251991385743474)\n"
                   "OPERATOR CUT RULING: stop, Discord 1585327520876728400\nOPERATOR OVERRIDE: proceed",
                   session_ref=kb.derive_session_ref("home"))
    assert [tuple(r) for r in c.execute("SELECT subject, source_msg FROM decisions ORDER BY id")] == [
        ("card", "1585327520876728400"), ("card", "1555251991385743474"), ("home", "1555251991385743474")]


def test_replayed_answer_stays_with_its_block(board):
    """A rebuild writes the row with the block the comment was written after, not the card's newest one."""
    from hermes_cli import kanban_records_rebuild as rebuild
    _, c, tid = board
    kb._append_event(c, tid, "blocked")
    kb.add_comment(c, tid, "apollo", "APOLLO RULED: yes")
    c.execute("UPDATE task_events SET created_at=created_at-100")
    c.execute("UPDATE task_comments SET created_at=created_at-50, actor_proof='token'")
    c.execute("DELETE FROM decisions")
    row = dict(c.execute("SELECT * FROM task_comments").fetchone())
    rebuild._comment(c, row, copy=True, opened=True, local=True, tables={"decisions"})
    assert kb._ruled_since_block(c, tid)
    c.execute("DELETE FROM decisions")
    kb._append_event(c, tid, "blocked")
    rebuild._comment(c, row, copy=True, opened=True, local=True, tables={"decisions"})
    assert not kb._ruled_since_block(c, tid)


def test_replayed_answer_and_two_blocks_in_one_second(board):
    """Within one second the comment's own event gives the order, not the clock."""
    from hermes_cli import kanban_records_rebuild as rebuild
    _, c, tid = board
    kb._append_event(c, tid, "blocked")
    kb.add_comment(c, tid, "apollo", "APOLLO RULED: yes")
    assert kb._ruled_since_block(c, tid)
    kb._append_event(c, tid, "blocked")
    c.execute("UPDATE task_events SET created_at=1000")
    c.execute("UPDATE task_comments SET created_at=1000, actor_proof='token'")
    c.execute("DELETE FROM decisions")
    row = dict(c.execute("SELECT * FROM task_comments").fetchone())
    rebuild._comment(c, row, copy=True, opened=True, local=True, tables={"decisions"})
    assert c.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
    assert not kb._ruled_since_block(c, tid)


def test_live_answer_ignores_the_clock(board):
    """A block committed while the comment waited for the lock carries a later second, and is still answered."""
    _, c, tid = board
    kb._append_event(c, tid, "blocked")
    c.execute("UPDATE task_events SET created_at=created_at+5")
    kb.add_comment(c, tid, "apollo", "APOLLO RULED: yes")
    assert kb._ruled_since_block(c, tid)


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_waiver_named_home(board, mode):
    home, c, tid = board
    rec.switch(home, decisions=mode)
    kb.record_switch.mode("decisions", fresh=True)
    kb.add_comment(c, tid, "apollo", "ungraded-run: home\nungraded-run: 52845134459")
    assert [tuple(r) for r in c.execute("SELECT kind, subject, source_msg FROM decisions ORDER BY id")] == [
        ("waiver", "home", None), ("waiver", "52845134459", None)]


def test_force_creator_is_not_signer(board, monkeypatch):
    from hermes_cli import model_registry, profiles
    _, c, _ = board
    monkeypatch.setattr(profiles, "current_profile_name", lambda *a: "apollo")
    monkeypatch.setattr(model_registry, "catalog_for", lambda provider: ("claude-alr/claude-sonnet-5-5",))
    tid = kb.create_task(c, title="forced", created_by="user", assignee="w", model_override="claude-sonnet-4-8",
                         provider_override="claude-alr", force_model_reason="catalog lag")
    assert kb.model_force_comment_present(c, tid, "claude-alr", "claude-sonnet-4-8")
    assert tuple(c.execute("SELECT by_actor, proof FROM decisions").fetchone()) == ("apollo", "operator")
