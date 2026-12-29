"""Offline CLI checks for the explicitly approved deferred enrollment envelope."""
from __future__ import annotations

import contextlib
import json
import sys
import uuid

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import Clock
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _candidate, _native
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, MUTATING, _board
from tests.hermes_cli.test_kanban_linear_transport import NS, ORG, PERSON, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import _CHILD, _child, _inject, _store, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
PROFILE = "        enrollment_profile: large\n"
DEFERRED = "        send: deferred\n"
APPROVAL = f'{{approved_ref: "{APPROVED}"}}'


class RecordingLinear(RecoveryLinear):
    def __init__(self):
        super().__init__()
        self.wire = []
        self.fail_readback = False

    def post(self, url, body, headers, timeout):
        request = json.loads(body)
        self.wire.append((request["operationName"], len(body)))
        if self.fail_readback and request["operationName"] == "ReadBatch" and self.issues:
            raise TimeoutError("synthetic unavailable readback")
        return super().post(url, body, headers, timeout)


def _configured(tmp_path, monkeypatch, *, extra=DEFERRED + PROFILE, approval=APPROVAL):
    fake = RecordingLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=approval)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + extra)
    return conn, fake


@pytest.mark.parametrize("large,cards,comments,rc", [
    (False, 200, 200, 0), (False, 201, 200, 2), (False, 200, 201, 2),
    pytest.param(True, 336, 1492, 0, marks=pytest.mark.slow_test(
        420, reason="336-card dry run and enrollment over 15 paced runs with 1492 exact comment readbacks and a 62616-character body")), (True, 337, 1492, 2), (True, 336, 1493, 2),
])
def test_cli_count_boundary(tmp_path, monkeypatch, all_assignees_spawnable, large, cards, comments, rc):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + (PROFILE if large else ""))
    with contextlib.closing(conn), kb.write_txn(conn):
        conn.executemany("INSERT INTO tasks (id, title, body, status, created_at) VALUES (?, 'alpha card', ?, 'ready', 0)",
                         ((f"t_{i:08x}", "x" * 62616 if i == 0 and large else "") for i in range(cards)))
        conn.executemany("INSERT INTO task_comments (id, task_id, author, body, created_at) "
                         "VALUES (?, 't_00000000', 'synthetic', 'alpha comment', 0)",
                         ((10**18 + i,) for i in range(comments)))
    result = cli("linear-sync", "--dry-run")
    assert result["exit"] == rc, result
    assert not fake.issues and not fake.comments
    if rc:
        assert "linear_enrol_too_large" in result["stderr"], result
    else:
        assert f"would send cards={cards} comments={comments} links=0" in result["stdout"], result
    with contextlib.closing(kb.connect()) as original:
        assert lo.cap.enrollment(original) is None
    if not rc and large:
        result, _ = Clock.install(monkeypatch).sync(cli)
        assert result["exit"] == 0, result
        assert len(fake.issues) == cards and len(fake.comments) == comments
        assert max(size for _, size in fake.wire) <= 261457
        (record,) = next(i for i in fake.issues.values() if i["description"])["attachments"].values()
        assert record["metadata"]["card"]["src"] == "x" * 62616
        assert len(record["metadata"]["comments"]) == comments


@pytest.mark.parametrize("extra,approval", [
    (PROFILE, APPROVAL), (DEFERRED + PROFILE, None), (DEFERRED + PROFILE, "{}"),
    (DEFERRED + PROFILE.replace("large", "true"), APPROVAL),
    (DEFERRED + PROFILE.replace("large", "null"), APPROVAL),
    (DEFERRED + PROFILE.replace("large", "{limit: 336}"), APPROVAL),
])
def test_invalid_profile_fails_before_transport_or_enrollment(tmp_path, monkeypatch, extra, approval):
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra, approval=approval)
    conn.close()
    db = kb.kanban_db_path()
    before = db.read_bytes()
    result = cli("linear-sync")
    assert result["exit"] == 2 and "enrollment_profile" in result["stderr"], result
    assert not fake.wire and db.read_bytes() == before
    with contextlib.closing(kb.connect()) as original:
        assert lo.cap.enrollment(original) is None


@pytest.mark.parametrize("extra,body,reason", [
    (DEFERRED, "x" * 50001, "egress:field_unapproved:body"),
    (DEFERRED + PROFILE, "x" * 62617, "egress:field_unapproved:body"),
    (DEFERRED + PROFILE, "😀" * 62616, "request_bytes_exceeded"),
    (DEFERRED + PROFILE, "\x01" * 62616, "request_bytes_exceeded"),
])
def test_body_refusal_is_visible_and_pending_in_both_paths(tmp_path, monkeypatch, all_assignees_spawnable,
                                                          extra, body, reason):
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card", body=body)
    for flags in [("--dry-run",), ()]:
        result = cli("linear-sync", *flags)
        assert result["exit"] == 3 and reason in result["stdout"], result
        assert not set(fake.ops()) & set(MUTATING)
    with contextlib.closing(kb.connect()) as original:
        assert lo.card_state(original, card) == lo.PENDING


def test_split_write_failed_readback_and_fresh_recovery(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch)
    body = "x" * 62616
    # Each escaped comment fits, but the combined aliases do not. The ASCII source at the exact
    # character limit and the comments' whole original text must survive the round trip.
    comment = '\\"é' * 6500
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card", body=body, assignee="lane-a")
        ids = [kb.add_comment(conn, card, "lane-a", comment) for _ in range(6)]
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "would send cards=1 comments=6" in dry["stdout"], dry
    assert not set(fake.ops()) & set(MUTATING)
    fake.fail_readback = True
    fake.lose.add("CommentCreate")  # applied first chunk loses its reply; later chunks must not be sent
    result = cli("linear-sync")
    assert result["exit"] == 3 and "read_failed" in result["stdout"], result
    creates = {v["input"]["id"] for op, v in fake.requests if op == "CommentCreate"}
    assert 0 < len(creates) < len(ids)
    assert set(fake.comments) == creates
    with contextlib.closing(kb.connect()) as original:
        assert lo.linear_gate(original).claim_refusal(original, card) == lo.REFUSE_PENDING
        assert lo.unconfirmed(original, card)
    assert cli("claim", card)["exit"] != 0  # the real claim door holds even if it tries to flush first
    fake.fail_readback = False
    n = len(fake.requests)
    result = cli("linear-sync")
    assert result["exit"] == 0, result
    assert len(fake.comments) == len(ids)
    assert creates.isdisjoint(v["input"]["id"] for op, v in fake.requests[n:] if op == "CommentCreate")
    assert sum(op == "WriteBatch" for op, _ in fake.wire) > 1
    assert max(size for _, size in fake.wire) <= 261457
    (issue,) = fake.issues.values()
    (record,) = issue["attachments"].values()
    assert issue["description"] == record["metadata"]["card"]["src"] == body
    assert set(record["metadata"]["comments"]) == {str(i) for i in ids}
    with contextlib.closing(kb.connect()) as original:
        assert lo.linear_gate(original).claim_refusal(original, card) is None
    config = (kb.kanban_home() / "config.yaml").read_bytes()
    fresh = tmp_path / "fresh-cache"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(config)
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    result = cli("linear-sync", "--rebuild")
    assert result["exit"] == 0, result
    show = json.loads(cli("show", card, "--json")["stdout"])
    assert show["task"]["body"] == body
    assert [(c["id"], c["body"]) for c in show["comments"]] == [(i, comment) for i in ids]
    assert not kb.kanban_db_path().exists()


@pytest.mark.parametrize("fault", ["team", "parent", "actor"])
def test_comment_cli_refusal_omits_foreign_text(tmp_path, monkeypatch, caplog, fault):
    conn, fake = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card")
        kb.create_task(conn, title="other card")
    assert cli("linear-sync")["exit"] == 0
    create = fake._CommentCreate
    sentinel = "foreign sentinel 301"

    def foreign_readback(variables):
        result = create(variables)
        node = fake.comments[variables["input"]["id"]]
        node["body"] = sentinel
        if fault == "team":
            fake.issues[node["issue"]]["team"] = "other team"
        elif fault == "parent":
            node["issue"] = next(i for i, issue in fake.issues.items() if issue["title"] == "other card")
        else:
            node["user"] = PERSON
        return result

    monkeypatch.setattr(fake, "_CommentCreate", foreign_readback)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", "alpha comment")
    step = cli("linear-sync")
    assert step["exit"] == 3 and "pending" in step["stdout"], step
    assert sentinel not in step["stdout"] + step["stderr"] + caplog.text
    assert "Comment" not in fake.http  # scoped rejection uses the batch, not a read per comment


@pytest.mark.parametrize("broken", ["missing", "malformed"])
def test_exact_comment_index_with_bad_card_record_cannot_clear_pending(
        tmp_path, monkeypatch, all_assignees_spawnable, broken):
    conn, fake = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card", assignee="lane-a")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        key = str(kb.add_comment(conn, card, "lane-a", "alpha comment"))
    attach = fake._AttachmentCreate

    def break_record_after_index(variables):
        result = attach(variables)
        meta = _record(fake.issues[variables["input"]["issueId"]])
        if key in meta["comments"]:
            if broken == "missing":
                del meta["card"]
            else:
                meta["card"]["priority"] = "not an integer"
        return result

    monkeypatch.setattr(fake, "_AttachmentCreate", break_record_after_index)
    result = cli("linear-sync")
    assert result["exit"] == 3 and "card_record_unverified" in result["stdout"], result
    assert cli("claim", card)["exit"] != 0
    with contextlib.closing(kb.connect()) as conn:
        tr = lt.LinearTransport(conn, TEAM, NS, lambda: "synthetic", ORG, post=fake.post,
                                sleep=lambda _: None, real_text=True, large=True)
        assert "card_record_unverified" in lo.flush(conn, card, tr).reason
        assert lo.card_state(conn, card) == lo.PENDING
    assert fake.ops().count("CommentCreate") == 1


@pytest.mark.parametrize("over", [0, 1])
def test_real_metadata_wire_boundary(tmp_path, monkeypatch, all_assignees_spawnable, over):
    conn, fake = _configured(tmp_path, monkeypatch)
    body = "x" * 62616
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card", body=body)
    assert cli("linear-sync")["exit"] == 0
    (issue,) = fake.issues.values()
    (record,) = issue["attachments"].values()
    metadata = record["metadata"]
    with contextlib.closing(kb.connect()) as original:
        cid = kb.add_comment(original, card, "lane-a", "alpha comment")
    # Model an existing full-size record at the transport seam, including escape overhead.
    # The pending comment is the final index entry; the unpadded format is exercised separately.
    metadata["comments"] = {str(10**18 + i): {"h": "s" * 43, "id": str(uuid.UUID(int=i))}
                            for i in range(1491)}
    expected = {**metadata, "comments": {**metadata["comments"], str(cid): {"h": "s" * 43, "id": "i" * 36}},
                "extended": ""}
    padding = 261077 - len(json.dumps(expected).encode())
    assert padding > 2
    metadata["extended"] = '\\' + "x" * (padding - 2 + over)
    n = len(fake.requests)
    for flags in [("--dry-run",), ()]:
        result = cli("linear-sync", *flags)
        assert result["exit"] == (3 if over else 0), result
        if over:
            assert "attachment_metadata_bytes_exceeded" in result["stdout"], result
            assert not set(op for op, _ in fake.requests[n:]) & set(MUTATING)
    with contextlib.closing(kb.connect()) as original:
        assert lo.card_state(original, card) == (lo.PENDING if over else lo.CONFIRMED)
    if not over:
        (after,) = issue["attachments"].values()
        assert len(json.dumps(after["metadata"]).encode()) == 261077
        assert len(after["metadata"]["comments"]) == 1492
        assert max(size for _, size in fake.wire) <= 261457


def test_actual_serialized_request_at_limit_and_one_byte_over():
    fake = RecordingLinear()
    tr = lt.LinearTransport(None, TEAM, NS, lambda: "synthetic", ORG, post=fake.post, real_text=True, large=True)
    op, doc = "Viewer", lt.DOCS["Viewer"]
    def payload(text):
        return {"padding": text}
    def size(text):
        return len(json.dumps({"query": doc, "variables": payload(text), "operationName": op}).encode())
    text = '"é' + "x" * (261457 - size('"é'))
    tr._request(op, doc, payload(text))
    assert fake.wire[-1] == (op, 261457)
    before = list(fake.wire)
    with pytest.raises(lt.TransportRefused, match="request_bytes_exceeded"):
        tr._request(op, doc, payload(text + "x"))
    assert fake.wire == before


LARGE_SOURCE = '\\"é' * 18000  # 162000 serialized source bytes; two copies do not fit a request


class SplitLinear(RecordingLinear):
    def _stored(self, iid):
        issue = self._node(self.issues[iid])
        return {k: issue[k] for k in ("id", "title", "description", "priority", "state", "team")}

    def _IssueUpdate(self, variables):
        inp = variables["input"]
        if self.rewrite and "description" in inp:
            variables = {**variables, "input": {**inp, "description": inp["description"].replace("+ ", "- ", 1)}}
        return super()._IssueUpdate(variables)

    def _AttachmentCreate(self, variables):
        if self.issues[variables["input"]["issueId"]]["title"] == self.reject:
            return {"attachmentCreate": None}, "synthetic rejected attachment"
        return super()._AttachmentCreate(variables)


def _split_process(tmp_path, *, reject=None, rewrite=False):
    # Reuse the file-backed CLI harness: each attempt gets a new interpreter, SQLite connection and transport.
    script = tmp_path / "w5_child.py"
    script.write_text(_CHILD.replace(
        "from tests.hermes_cli.test_kanban_linear_transport import FakeLinear",
        "from tests.hermes_cli.test_kanban_linear_large_enrollment import SplitLinear as FakeLinear"))
    store = tmp_path / "linear.json"
    state = _store(store) if store.exists() else {}
    state.update(reject=reject, rewrite=rewrite, atomic=True, wire=[], requests=[])
    store.write_text(json.dumps(state))
    return store


def _split_sync(tmp_path, store, rc, *args):
    result = _child(tmp_path, store, "verb", "linear-sync", *args)
    assert result.returncode == rc, result.stdout + result.stderr
    state = _store(store)
    assert all(size <= 261457 for _, size in state["wire"])
    return state


def _record(issue):
    return next(iter(issue["attachments"].values()))["metadata"]


@pytest.mark.parametrize("dependent", ["comment", "link"])
def test_split_unbound_issue_cannot_gain_a_dependent_record(tmp_path, monkeypatch, all_assignees_spawnable, dependent):
    conn, _ = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="first card", body=LARGE_SOURCE, assignee="lane-a")
        other = kb.create_task(conn, title="second card", body=LARGE_SOURCE)
    # Reject the first record after the issue-create chunk landed.
    store = _split_process(tmp_path, reject="first card")
    first = _split_sync(tmp_path, store, 3)
    iid = next(i for i, issue in first["issues"].items() if issue["title"] == "first card")
    assert sum(op == "WriteBatch" for op, _ in first["wire"]) > 1
    assert first["issues"][iid]["title"] == "first card" and not first["issues"][iid]["attachments"]
    first["issues"][iid]["title"] = "person title"
    store.write_text(json.dumps(first))
    with contextlib.closing(kb.connect()) as conn:
        if dependent == "comment":
            kb.add_comment(conn, card, "lane-a", "comment before edit")
        else:
            kb.link_tasks(conn, other, card, kind="derived-from")
        kb.edit_task(conn, card, title="later local title")
        assert lo.unconfirmed(conn, card)[0][0] == dependent
    state = _split_sync(tmp_path, _split_process(tmp_path), 3)
    issue = state["issues"][iid]
    assert issue["title"] == "person title" and not issue["attachments"]
    assert not state["comments"]
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).title == "later local title"
        assert lo.linear_gate(conn).claim_refusal(conn, card) is not None
    assert _child(tmp_path, store, "verb", "claim", card).returncode != 0
    released = _child(tmp_path, store, "verb", "linear-release", card, "--stands", "agent")
    assert released.returncode == 0, released.stderr
    repaired = _split_sync(tmp_path, _split_process(tmp_path), 0)
    assert repaired["issues"][iid]["title"] == "later local title"


def test_split_comment_waits_for_the_simulated_card_binding(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, _ = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        # Each write fits alone; the first attachment and comment cannot share a request.
        card = kb.create_task(conn, title="first card", body='é' * 33000)
        kb.create_task(conn, title="second card", body=LARGE_SOURCE)
        kb.add_comment(conn, card, "lane-a", 'é' * 15000)
    store = _split_process(tmp_path, reject="first card")
    first = _split_sync(tmp_path, store, 3)
    assert sum(op == "WriteBatch" for op, _ in first["wire"]) > 1
    assert any(issue["title"] == "first card" and not issue["attachments"] for issue in first["issues"].values())
    assert not first["comments"] and "CommentCreate" not in [op for op, _ in first["requests"]]
    # With the outage gone, the card binds before its dependent comment can deliver under the same ids.
    state = _split_sync(tmp_path, _split_process(tmp_path), 0)
    assert len(state["issues"]) == 2 and len(state["comments"]) == 1
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED


@pytest.mark.parametrize("change", ["status", "priority", "same-bucket", "markdown", "person-after-markdown", "fold"])
def test_split_revision_repairs_only_the_matching_record(tmp_path, monkeypatch, all_assignees_spawnable, change):
    conn, _ = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="first card", body=("- item\n" if change == "fold" else "") + LARGE_SOURCE, priority=42)
        other = kb.create_task(conn, title="second card", body=LARGE_SOURCE)
    store = _split_process(tmp_path)
    initial = _split_sync(tmp_path, store, 0)
    iid = next(i for i, issue in initial["issues"].items() if issue["title"] == "first card")
    body = "+ item\n" + LARGE_SOURCE
    markdown = change in {"markdown", "person-after-markdown", "fold"}
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, other, title="second revision")
        if change == "status":
            assert kb.block_task(conn, card, reason="fixture block", kind="needs_input")
        elif markdown:
            assert kb.edit_task(conn, card, body=body)
        else:
            assert kb.edit_task(conn, card, priority=73 if change == "priority" else 43)
    first = _split_sync(tmp_path, _split_process(tmp_path, reject="first card", rewrite=markdown), 3)
    assert sum(op == "WriteBatch" for op, _ in first["wire"]) > 1
    issue = first["issues"][iid]
    assert _record(issue)["card"] == _record(initial["issues"][iid])["card"]
    if change == "status":
        assert issue["state"] == "state-blocked"
    elif markdown:
        assert issue["description"] == body.replace("+ ", "- ", 1)
    else:
        assert issue["priority"] == (2 if change == "priority" else 3)
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING
    if change == "person-after-markdown":
        issue["description"] = body.replace("+ ", "* ", 1)
        store.write_text(json.dumps(first))
    person = change == "person-after-markdown"
    result = _split_sync(tmp_path, _split_process(tmp_path, rewrite=markdown), 3 if person else 0)
    assert not [v for op, v in result["requests"] if op == "IssueUpdate" and v["id"] == iid]
    repaired = result["issues"][iid]
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == (lo.CONFLICT if person else lo.CONFIRMED)
        local = kb.get_task(conn, card)
        if person:
            assert local.body == body and repaired["description"] == issue["description"]
        else:
            assert _record(repaired)["card"] == {"id": card, "title": local.title, "src": lo.split_body(local.body)[1],
                                                  "status": local.status, "priority": local.priority}


@pytest.mark.parametrize("change", ["status", "markdown", "person", "create"])
def test_split_acknowledged_revision_survives_newer_draft(tmp_path, monkeypatch, all_assignees_spawnable, change):
    conn, _ = _configured(tmp_path, monkeypatch)
    first_body = "+ first\n" + LARGE_SOURCE
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="first card", body=first_body if change == "create" else LARGE_SOURCE)
        other = kb.create_task(conn, title="second card", body=LARGE_SOURCE)
    store = _split_process(tmp_path)
    if change != "create":
        _split_sync(tmp_path, store, 0)
        with contextlib.closing(kb.connect()) as conn:
            assert kb.edit_task(conn, card, body=first_body)
            assert kb.block_task(conn, card, reason="older status", kind="needs_input")
            assert kb.edit_task(conn, other, title="second revision")
    first = _split_sync(tmp_path, _split_process(tmp_path, reject="first card", rewrite=True), 3)
    assert sum(op == "WriteBatch" for op, _ in first["wire"]) > 1
    iid = next(i for i, issue in first["issues"].items() if issue["title"] == "first card")
    issue = first["issues"][iid]
    if change == "create":
        assert not issue["attachments"] and issue["description"] == first_body
    else:
        assert _record(issue)["card"]["src"] == LARGE_SOURCE
        assert issue["description"] == first_body.replace("+ ", "- ", 1)
        assert issue["state"] == "state-blocked"
    latest = "+ newer\n" + LARGE_SOURCE if change in {"markdown", "person", "create"} else first_body
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING
        kb.add_comment(conn, card, "lane-a", "dependent before newest draft")
        if change != "create":
            assert kb.unblock_task(conn, card)
        assert kb.edit_task(conn, card, body=latest, title="latest title")
    if change == "person":
        # Reverting to the old confirmed text is still an intervening human edit, not our acknowledged split.
        issue["description"] = LARGE_SOURCE
        store.write_text(json.dumps(first))
    result = _split_sync(tmp_path, _split_process(tmp_path, rewrite=True), 3 if change == "person" else 0)
    updated = result["issues"][iid]
    with contextlib.closing(kb.connect()) as conn:
        local = kb.get_task(conn, card)
        assert local.body == latest and local.title == "latest title"
        assert lo.card_state(conn, card) == (lo.CONFLICT if change == "person" else lo.CONFIRMED)
    if change == "person":
        assert updated == issue and not result["comments"]
        assert not [op for op, _ in result["requests"] if op in {"IssueUpdate", "AttachmentCreate", "CommentCreate"}]
        assert _child(tmp_path, store, "verb", "claim", card).returncode != 0
    else:
        assert len(result["issues"]) == 2 and len(result["comments"]) == 1
        assert updated["description"] == latest.replace("+ ", "- ", 1)
        assert _record(updated)["card"] == {"id": card, "title": local.title, "src": latest,
                                             "status": local.status, "priority": local.priority}
        assert updated["state"] == f"state-{local.status}"
        if change == "status":
            assert all("description" not in v["input"] for op, v in result["requests"] if op == "IssueUpdate")


@pytest.mark.parametrize("mode", ["large", "stock", "secret"])
def test_native_large_body_binds_and_accepts_shorter_edit(tmp_path, monkeypatch, all_assignees_spawnable, mode):
    extra = DEFERRED + ("" if mode == "stock" else PROFILE)
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra +
                             f'        intake_creators: ["{PERSON}"]\n        intake_scope: dedicated-team\n')
    conn.close()
    body = "x" * 50001
    if mode == "secret":
        body = ("ghp_" + "x" * 36 + " " + body)[:50001]  # synthetic shape, not a credential
    _native(fake, title="native card", description=body)
    store = _split_process(tmp_path)
    state = _store(store)
    state.update(issues=fake.issues, _tick=fake._tick)
    store.write_text(json.dumps(state))
    initial = _split_sync(tmp_path, store, 0 if mode == "large" else 3)
    issue = initial["issues"][NATIVE]
    assert issue["description"] == body
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        if mode != "large":
            assert kb.get_task(conn, card) is None and not issue["attachments"]
            assert not [op for op, _ in initial["requests"] if op in MUTATING]
            return
        assert _record(issue)["card"]["src"] == body
        kb.add_comment(conn, card, "lane-a", "after native binding")
        assert kb.edit_task(conn, card, body="shorter native body")
    result = _split_sync(tmp_path, _split_process(tmp_path), 0)
    issue = result["issues"][NATIVE]
    assert issue["description"] == _record(issue)["card"]["src"] == "shorter native body"
    assert len(result["issues"]) == 1 and len(result["comments"]) == 1
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED


@pytest.mark.parametrize("priority,bucket", [(73, 2), (43, 3), (42, 1), (42, 2)])
def test_split_native_priority_preserves_kept_workflow(tmp_path, monkeypatch, all_assignees_spawnable,
                                                      priority, bucket):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE +
                             f'        intake_creators: ["{PERSON}"]\n        intake_scope: dedicated-team\n')
    with contextlib.closing(conn):
        cards = [kb.create_task(conn, title=f"sized card {i}", body=LARGE_SOURCE) for i in range(2)]
    _native(fake, title="native card")
    store = _split_process(tmp_path)
    state = _store(store)
    state.update(issues=fake.issues, _tick=fake._tick)
    store.write_text(json.dumps(state))
    _split_sync(tmp_path, store, 0)
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        # First establish a nonzero baseline for the same-bucket update case.
        if priority == 43:
            assert kb.edit_task(conn, card, priority=42)
    if priority == 43:
        _split_sync(tmp_path, _split_process(tmp_path), 0)
    with contextlib.closing(kb.connect()) as conn:
        assert kb.edit_task(conn, card, priority=priority)
        for i, other in enumerate(cards):
            kb.edit_task(conn, other, title=f"changed sized card {i}")
    first = _split_sync(tmp_path, _split_process(tmp_path, reject="native card"), 3)
    assert sum(op == "WriteBatch" for op, _ in first["wire"]) > 1
    assert _record(first["issues"][NATIVE])["card"]["priority"] != priority
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING
    if priority == 42:
        priority = 90 if bucket == 1 else 0
        with contextlib.closing(kb.connect()) as conn:
            assert kb.edit_task(conn, card, priority=priority)
    result = _split_sync(tmp_path, _split_process(tmp_path), 0)
    issue = result["issues"][NATIVE]
    assert (issue["state"], issue["priority"]) == ("state-todo", bucket)
    assert _record(issue)["native_kept"] == ({"status": "Todo", "priority": 2} if priority == 0 else {"status": "Todo"})
    assert _record(issue)["card"]["priority"] == priority
    if priority in (73, 43):
        assert not [v for op, v in result["requests"] if op == "IssueUpdate" and v["id"] == NATIVE]
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED


@pytest.mark.parametrize("moved", [False, True])
def test_split_priority_before_a_refused_new_record_is_no_status_request(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                         moved):
    """Prism 558e2ac5ca1f: our record was lost and the write of a new one failed after the board's priority had landed. The
    receipt of that write has the person's workflow state, so only a later one is a move of theirs."""
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE +
                             f'        intake_creators: ["{PERSON}"]\n        intake_scope: dedicated-team\n')
    with contextlib.closing(conn):
        cards = [kb.create_task(conn, title=f"sized card {i}", body=LARGE_SOURCE) for i in range(2)]
    _native(fake, title="native card")
    store = _split_process(tmp_path)
    state = _store(store)
    state.update(issues=fake.issues, _tick=fake._tick)
    store.write_text(json.dumps(state))
    _split_sync(tmp_path, store, 0)
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        assert kb.edit_task(conn, card, priority=90)
    state = _split_sync(tmp_path, _split_process(tmp_path), 0)
    state["issues"][NATIVE]["attachments"].clear()
    store.write_text(json.dumps(state))
    with contextlib.closing(kb.connect()) as conn:
        assert kb.edit_task(conn, card, priority=10)
        for i, other in enumerate(cards):
            kb.edit_task(conn, other, title=f"changed sized card {i}")
    first = _split_sync(tmp_path, _split_process(tmp_path, reject="native card"), 3)
    assert sum(op == "WriteBatch" for op, _ in first["wire"]) > 1
    assert first["issues"][NATIVE]["priority"] == 4 and not first["issues"][NATIVE]["attachments"]
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING
    if moved:
        first["issues"][NATIVE]["state"] = "state-blocked"
        store.write_text(json.dumps(first))
    result = _split_sync(tmp_path, _split_process(tmp_path), 3 if moved else 0)
    issue = result["issues"][NATIVE]
    if moved:
        assert issue["state"] == "state-blocked" and not issue["attachments"]
        return
    assert (issue["state"], issue["priority"], _record(issue)["card"]["priority"]) == ("state-todo", 4, 10)
    assert not [v for op, v in result["requests"] if op == "IssueUpdate" and v["id"] == NATIVE]
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED


def test_omitted_fields_are_not_acknowledged(tmp_path, monkeypatch):
    conn, fake = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="first card", body="initial")
    assert cli("linear-sync")["exit"] == 0
    issue = next(iter(fake.issues.values()))
    original = fake._IssueUpdate

    def race(variables):
        assert "title" not in variables["input"] and "priority" not in variables["input"]
        issue.update(title="person title", priority=1)
        return original(variables)

    monkeypatch.setattr(fake, "_IssueUpdate", race)
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, card, body=LARGE_SOURCE)
    fake.fail_alias["AttachmentCreate"] = "synthetic rejected attachment"
    assert cli("linear-sync")["exit"] == 3
    assert cli("linear-sync")["exit"] == 3
    assert (issue["title"], issue["priority"]) == ("person title", 1)
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFLICT


def test_shrinking_edit_survives_full_batch_of_refusals(tmp_path, monkeypatch):
    conn, fake = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card", body="x" * 60000)
    assert cli("linear-sync")["exit"] == 0
    issue = next(iter(fake.issues.values()))
    meta = _record(issue)
    meta["extended"] = ""
    meta["extended"] = "x" * (261077 - len(json.dumps(meta).encode()))
    with contextlib.closing(kb.connect()) as conn:
        for _ in range(25):
            kb.add_comment(conn, card, "lane-a", "alpha comment")
        kb.edit_task(conn, card, body="short")
    for _ in range(3):
        if cli("linear-sync")["exit"] == 0:
            break
    assert issue["description"] == "short"
    assert len(_record(issue)["comments"]) == 25


def test_split_issue_edit_waits_for_its_metadata(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch)
    body = "x" * 62616
    with contextlib.closing(conn):
        card = kb.create_task(conn, title="alpha card", body=body)
    assert cli("linear-sync")["exit"] == 0
    (issue,) = fake.issues.values()
    (record,) = issue["attachments"].values()
    body = '"é' * 25000  # each copy fits, the issue and metadata together do not
    with contextlib.closing(kb.connect()) as original:
        assert kb.edit_task(original, card, body=body)
    fake.fail_alias["AttachmentCreate"] = "synthetic rejected attachment"
    first = cli("linear-sync")
    assert first["exit"] == 3 and "AttachmentCreate not applied" in first["stdout"], first
    assert issue["description"] == body and record["metadata"]["card"]["src"] != body
    with contextlib.closing(kb.connect()) as original:
        assert lo.card_state(original, card) == lo.PENDING
    assert cli("linear-sync")["exit"] == 0
    (record,) = issue["attachments"].values()
    assert record["metadata"]["card"]["src"] == body
    with contextlib.closing(kb.connect()) as original:
        assert lo.card_state(original, card) == lo.CONFIRMED
