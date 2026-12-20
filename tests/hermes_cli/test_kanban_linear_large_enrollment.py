"""Offline CLI checks for the explicitly approved deferred enrollment envelope."""
from __future__ import annotations

import contextlib
import json
import sys
import uuid

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, MUTATING, _board
from tests.hermes_cli.test_kanban_linear_transport import NS, ORG, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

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
    (True, 336, 1492, 0), (True, 337, 1492, 2), (True, 336, 1493, 2),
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
        result = cli("linear-sync")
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
