"""Hermetic proof of the Linear provider-contract harness against the loopback fake."""

from __future__ import annotations

import io
import json

import pytest

from tests.live import linear_contract as lc
from tests.live.fake_linear import FakeLinear

TEAM, OTHER_TEAM = "team-pinned-0001", "team-foreign-0002"
FAST = (0.0, 0.05, 0.1, 0.2, 0.4)


def _fake(**kw) -> FakeLinear:
    return FakeLinear(team_id=TEAM, client_id="cid", client_secret="csecret", **kw)


def _harness(fake: FakeLinear) -> lc.Harness:
    token = lc.mint_token(fake.token_url, "cid", "csecret")
    return lc.Harness(
        lc.LinearClient(fake.api_url, token, TEAM),
        readback_delays=FAST,
        latency_samples=5,
    )


def _by_name(h: lc.Harness) -> dict[str, lc.Check]:
    return {c.name: c for c in h.checks}


def test_live_provider_identity_and_order_contract():
    # Applied creates stay invisible for 0.15 s, so a read right after a lost reply finds nothing.
    with _fake(visibility_lag_s=0.15) as fake:
        h = _harness(fake)
        assert h.setup()
        for kind in ("issue", "comment", "relation"):
            h.record(f"identity.{kind}", lambda k=kind: h._identity(k, lost=False))
            h.record(f"lost_response.{kind}", lambda k=kind: h._identity(k, lost=True))
        h.check_ordering()
        checks = _by_name(h)

        for kind in ("issue", "comment", "relation"):
            for name in (f"identity.{kind}", f"lost_response.{kind}"):
                assert checks[name].status == lc.PASS, checks[name]
                ev = checks[name].evidence
                assert ev["records_with_marker"] == 1
                assert ev["duplicate"].startswith("rejected")
                # exactly one verified effect in the provider store under the supplied id
                store = {
                    "issue": fake.issues,
                    "comment": fake.comments,
                    "relation": fake.relations,
                }[kind]
                assert ev["supplied_id"] in store
            assert (
                checks[f"lost_response.{kind}"].evidence["first"]
                == "reply dropped by local proxy"
            )
            assert (
                checks[f"lost_response.{kind}"].evidence["readback_delay_s"] > 0
            )  # had to wait and re-read
        assert len(fake.relations) == 2 and len(fake.comments) == 2

        # Raw provider is last-writer-wins: a late old write overrides newer data ...
        assert (
            checks["ordering.late_old_write"].evidence["winner"]
            == "old (last writer wins)"
        )
        assert checks["ordering.stale_write_rejection"].status == lc.BLOCK
        # ... the documented protocol refuses the delayed old mutation and confirms a lost reply by read-back.
        fence = checks["ordering.completion_fence"]
        assert fence.status == lc.PASS, fence
        assert fence.evidence["delayed_seq1"] == "refused-stale"
        assert fence.evidence["seq3_reply_lost"] == "applied-read-back"
        assert h.verdict()[0] == "ORDERED WRITES SAFE BY completion fencing"


def test_identity_reads_block_when_caller_ids_removed():
    with _fake(caller_ids=False) as fake:
        h = _harness(fake)
        assert h.setup()
        for kind in ("issue", "comment", "relation"):
            h.record(f"identity.{kind}", lambda k=kind: h._identity(k, lost=False))
            h.record(f"lost_response.{kind}", lambda k=kind: h._identity(k, lost=True))
        checks = _by_name(h)
        for kind in ("issue", "comment", "relation"):
            assert checks[f"identity.{kind}"].status == lc.BLOCK, checks[
                f"identity.{kind}"
            ]
            assert (
                "ignored the caller id" in checks[f"identity.{kind}"].evidence["reason"]
            )
            # a dropped reply would leave an untraceable record, so the check refuses to send
            assert checks[f"lost_response.{kind}"].status == lc.BLOCK, checks[
                f"lost_response.{kind}"
            ]
        assert [op for op, _ in fake.mutations].count(
            "IssueCreate"
        ) == 4  # 1 issue probe + 3 parents; no lost-response sends
        assert h.verdict()[0] == "ORDERED WRITES SAFE BY NOT PROVEN"


def test_team_pin_guard_refuses_and_its_mutant_is_caught(monkeypatch):
    foreign_create = {
        "input": {"teamId": OTHER_TEAM, "title": "amber birch", "stateId": "x"}
    }
    with _fake() as fake:
        h = _harness(fake)
        c = h.c
        cases = [
            ("IssueCreate", lc.M_ISSUE_CREATE, foreign_create),
            (
                "IssueUpdate",
                lc.M_ISSUE_UPDATE,
                {"id": "not-ours", "input": {"title": "amber"}},
            ),
            ("IssueArchive", lc.M_ISSUE_ARCHIVE, {"id": "not-ours"}),
            (
                "CommentCreate",
                lc.M_COMMENT_CREATE,
                {"input": {"issueId": "not-ours", "body": "amber"}},
            ),
        ]
        for op, q, var in cases:
            with pytest.raises(lc.TeamPinViolation):
                c.call(op, q, var)
        assert fake.mutations == []  # nothing left the client

        # Mutant: guard removed. The same foreign-team mutation now reaches the provider.
        monkeypatch.setattr(
            lc.LinearClient, "check_team_pin", lambda self, op, variables: None
        )
        c.call("IssueCreate", lc.M_ISSUE_CREATE, foreign_create)
        assert [op for op, _ in fake.mutations] == ["IssueCreate"]


def test_full_run_against_fake_reports_every_check_and_archives_everything(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(lc.ENV_CLIENT_ID, "cid")
    monkeypatch.setenv(lc.ENV_CLIENT_SECRET, "csecret")
    monkeypatch.setenv(lc.ENV_TEAM_ID, TEAM)
    out, report = io.StringIO(), tmp_path / "r.json"
    with _fake(visibility_lag_s=0.05) as fake:
        rc = lc.main(
            ["--json", str(report), "--latency-samples", "5"],
            api_url=fake.api_url,
            token_url=fake.token_url,
            readback_delays=FAST,
            out=out,
        )
        text = out.getvalue()
        assert fake.token not in text and "csecret" not in text
        assert all(r["archivedAt"] for r in fake.issues.values())
        assert all(
            r["stateId"] == fake.states["Archived"] for r in fake.issues.values()
        )
        assert all(r["teamId"] == TEAM for r in fake.issues.values())
    data = json.loads(report.read_text())
    checks = {c["name"]: c for c in data["checks"]}
    expected = {
        "setup.states",
        "ordering.overlapping",
        "ordering.late_old_write",
        "ordering.stale_write_rejection",
        "ordering.completion_fence",
        "idempotent.update",
        "idempotent.archive",
        "bounds.description",
        "bounds.comment",
        "bounds.title",
        "status.mapping",
        "quotas.headers",
        "quotas.cost",
        "quotas.latency",
        "cleanup.archived",
    }
    expected |= {
        f"{p}.{k}"
        for p in ("identity", "lost_response")
        for k in ("issue", "comment", "relation")
    }
    assert set(checks) == expected
    assert [n for n, c in checks.items() if c["status"] == lc.FAIL] == []
    assert [n for n, c in checks.items() if c["status"] == lc.BLOCK] == [
        "ordering.stale_write_rejection"
    ]
    assert rc == 2  # a BLOCK is never exit 0
    assert checks["bounds.description"]["evidence"]["max_exact_roundtrip"] == 100_000
    assert checks["bounds.title"]["evidence"]["max_exact_roundtrip"] == 255
    assert checks["cleanup.archived"]["evidence"]["not_archived"] == []
    listed = [r["id"] for r in checks["cleanup.archived"]["evidence"]["issues"]]
    assert (
        sorted(listed) == sorted(set(listed)) == sorted(fake.issues)
    )  # every created issue, once
    for probe in checks["bounds.description"]["evidence"]["probes"]:
        assert not probe["accepted"] or probe["readback_chars"] == probe["chars"]
    assert data["verdict"] == "ORDERED WRITES SAFE BY completion fencing"
    assert text.splitlines()[-2] == "VERDICT: ORDERED WRITES SAFE BY completion fencing"


def test_synthetic_text_is_exact_length_for_every_probe():
    for n in (*lc.BODY_PROBES, *lc.TITLE_PROBES, 24, 80):
        text = lc.synthetic_text(n, n)
        assert len(text) == n and not text.endswith(" ")
        assert set(text) <= set("".join(lc.VOCAB)) | {
            " ",
            "x",
        }  # synthetic vocabulary only


def test_missing_credentials_reads_block_not_green(monkeypatch):
    for k in (lc.ENV_CLIENT_ID, lc.ENV_CLIENT_SECRET, lc.ENV_TEAM_ID):
        monkeypatch.delenv(k, raising=False)
    out = io.StringIO()
    assert lc.main([], out=out) == 2
    assert out.getvalue().startswith("CHECK credentials BLOCK")


def test_help_names_the_operator_run(capsys):
    with pytest.raises(SystemExit) as exc:
        lc.main(["--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    for needle in (
        lc.ENV_CLIENT_ID,
        lc.ENV_CLIENT_SECRET,
        lc.ENV_TEAM_ID,
        "python -m tests.live.linear_contract",
    ):
        assert needle in text
