"""Offline CLI checks for the explicitly approved deferred enrollment envelope."""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, MUTATING, _board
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


@pytest.mark.parametrize("extra,approval", [
    (PROFILE, APPROVAL), (DEFERRED + PROFILE, None), (DEFERRED + PROFILE, "{}"),
    (DEFERRED + PROFILE.replace("large", "true"), APPROVAL),
    (DEFERRED + PROFILE.replace("large", "null"), APPROVAL),
    (DEFERRED + PROFILE.replace("large", "{limit: 336}"), APPROVAL),
])
def test_invalid_profile_fails_before_transport_or_enrollment(tmp_path, monkeypatch, extra, approval):
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra, approval=approval)
    conn.close()
    result = cli("linear-sync")
    assert result["exit"] == 2 and "enrollment_profile" in result["stderr"], result
    assert not fake.wire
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
