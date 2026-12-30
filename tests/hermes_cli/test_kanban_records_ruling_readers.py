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
def test_missing_table(board, mode):
    home, c, tid = board
    rec.switch(home, decisions=mode)
    kb.record_switch.mode("decisions", fresh=True)
    c.execute("DROP TABLE decisions")
    if mode == "off":
        assert not kb._card_flagship_authorized(c, tid)
    else:
        with pytest.raises(kanban_records.RecordsUnreadable):
            kb._card_flagship_authorized(c, tid)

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


def test_typed_pager_checks_decision(board):
    home, c, tid = board
    rec.switch(home, decisions="on", waits="on")
    kb.record_switch.mode("waits", fresh=True)
    c.execute("UPDATE tasks SET status='ready',priority=100 WHERE id=?", (tid,))
    assert kb.block_task(c, tid, kind="needs_input", reason="Choose\nunblock_when: ruling:choice")
    assert kb.needs_input_page_candidates(c)
    kb.add_comment(c, tid, "apollo", "OPERATOR OVERRIDE: proceed")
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
    assert c.execute("SELECT source_msg FROM decisions").fetchone()[0] == str(kb.ruling_msg_id(body))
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


def test_force_creator_is_not_signer(board, monkeypatch):
    from hermes_cli import model_registry, profiles
    _, c, _ = board
    monkeypatch.setattr(profiles, "current_profile_name", lambda *a: "apollo")
    monkeypatch.setattr(model_registry, "catalog_for", lambda provider: ("claude-alr/claude-sonnet-5-5",))
    tid = kb.create_task(c, title="forced", created_by="user", assignee="w", model_override="claude-sonnet-4-8",
                         provider_override="claude-alr", force_model_reason="catalog lag")
    assert kb.model_force_comment_present(c, tid, "claude-alr", "claude-sonnet-4-8")
    assert tuple(c.execute("SELECT by_actor, proof FROM decisions").fetchone()) == ("apollo", "operator")
