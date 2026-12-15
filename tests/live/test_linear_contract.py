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


def _harness(fake: FakeLinear, delays=FAST) -> lc.Harness:
    token = lc.mint_token(fake.token_url, "cid", "csecret")
    return lc.Harness(
        lc.LinearClient(fake.api_url, token, TEAM),
        readback_delays=delays,
        latency_samples=5,
    )


def _by_name(h: lc.Harness) -> dict[str, lc.Check]:
    return {c.name: c for c in h.checks}


def test_live_provider_identity_and_order_contract():
    # Every applied create is missing from its first read, so a read right after a lost reply finds nothing.
    with _fake(hidden_reads=1) as fake:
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
    expected.add("identity.id_version")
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


def test_id_version_check_ties_the_fakes_refusal_to_the_measured_provider_rule(monkeypatch):
    from tests.live import fake_linear

    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        chk = h.record("identity.id_version", h._id_version)
        assert chk.status == lc.PASS, chk
        assert chk.evidence["v5"]["applied"] is False and chk.evidence["v5"]["data"] is None
        assert "Argument Validation Error" in chk.evidence["v5"]["error"]
        assert chk.evidence["v4"]["applied"] is True
        assert sorted(fake.issues) == [chk.evidence["v4"]["supplied_id"]]
        assert h.c.candidate_issue_ids == [chk.evidence["v4"]["supplied_id"]]
    monkeypatch.setattr(fake_linear, "_bad_id", lambda inp: None)  # a fake that accepts any id
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        chk = h.record("identity.id_version", h._id_version)
        assert chk.status == lc.FAIL, chk
        assert "version-5" in chk.evidence["reason"]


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


RATE_LIMITED = ({"issueUpdate": None}, [{"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}])


def _owned_issue(h: lc.Harness) -> str:
    assert h.setup()
    return h.create_issue()


def test_rejected_create_with_a_foreign_id_never_becomes_owned():
    # Prism 6c18bd4a7dbd: a rejected caller-id create must not authorise cleanup on an existing issue.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        foreign = "existing-off-team-issue"
        fake.issues[foreign] = {
            "id": foreign, "teamId": OTHER_TEAM, "title": "amber birch", "description": "",
            "stateId": fake.states["Todo"], "updatedAt": "t0", "archivedAt": None, "_visible_at": 0.0,
        }
        inp = {"id": foreign, "teamId": TEAM, "title": "amber", "stateId": h.states["Todo"]}
        r = h.c.call("IssueCreate", lc.M_ISSUE_CREATE, {"input": inp})
        assert r.errors  # duplicate id rejected
        assert foreign not in h.c.owned_issue_ids
        assert not h.adopt(foreign)  # off-team and no run marker
        h.cleanup()
        assert [op for op, v in fake.mutations if v.get("id") == foreign] == []
        assert fake.issues[foreign]["archivedAt"] is None
        assert fake.issues[foreign]["stateId"] == fake.states["Todo"]
        assert _by_name(h)["cleanup.archived"].status == lc.PASS
        # same team but no marker from this run: still not adopted
        fake.issues[foreign]["teamId"] = TEAM
        assert not h.adopt(foreign)


def test_fence_does_not_advance_on_an_unsuccessful_reply(monkeypatch):
    # Prism 14a8cc7d458f
    with _fake() as fake:
        h = _harness(fake)
        iid = _owned_issue(h)
        monkeypatch.setattr(fake, "_op_IssueUpdate", lambda v: ({"issueUpdate": {"success": False, "issue": None}}, None))
        f = lc.CompletionFence(h.c, lambda i, ok: h.readback(i, ok))
        assert f.write(iid, 2, "amber two") == "provider-error"
        assert iid not in f.fence
        assert f.write(iid, 1, "amber one") != "refused-stale"


def test_ordering_and_bounds_read_block_when_provider_errors_are_unrelated(monkeypatch):
    # Prism 7beca5715833 + 90389069bcb4
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        monkeypatch.setattr(fake, "_op_IssueUpdate", lambda v: RATE_LIMITED)
        monkeypatch.setattr(fake, "_op_CommentCreate", lambda v: ({"commentCreate": None}, RATE_LIMITED[1]))
        h.check_ordering()
        h.check_bounds()
        c = _by_name(h)
        assert c["ordering.late_old_write"].status == lc.BLOCK, c["ordering.late_old_write"]
        assert c["ordering.overlapping"].status == lc.BLOCK
        for name in ("bounds.description", "bounds.comment", "bounds.title"):
            assert c[name].status == lc.BLOCK, c[name]
            assert not any(p["size_rejection"] for p in c[name].evidence["probes"])


def test_bounds_size_rejection_is_still_a_measurement():
    with _fake(max_body=50_000) as fake:
        h = _harness(fake)
        assert h.setup()
        h.check_bounds()
        c = _by_name(h)["bounds.description"]
        assert c.status == lc.PASS and c.evidence["max_exact_roundtrip"] == 10_000
        assert all(p["size_rejection"] for p in c.evidence["probes"] if not p["accepted"])


def test_duplicate_that_creates_a_second_record_fails(monkeypatch):
    # Prism 00cef0ab8165: the replay returns a different id (and that record is hidden from the first count).
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        real, calls = fake._op_IssueCreate, []

        def create(v):
            calls.append(1)
            if len(calls) == 2:
                fake.caller_ids, fake.hidden_reads = False, 1
            return real(v)

        monkeypatch.setattr(fake, "_op_IssueCreate", create)
        chk = h.record("identity.issue", lambda: h._identity("issue", lost=False))
        assert chk.status == lc.FAIL, chk
        assert "NEW record" in chk.evidence["duplicate"]


def test_probe_exception_still_cleans_up_and_reports(monkeypatch):
    # Prism 6c2deacaa554: a quota sample that raises must not skip cleanup or the report.
    with _fake() as fake:
        h = _harness(fake)
        sample = lc.synthetic_text(24, 0)

        def post(url, b, hd, timeout=60.0):
            if json.loads(b)["variables"].get("input", {}).get("title") == sample:
                raise TimeoutError("synthetic sample timeout")
            return _real_post(url, b, hd)

        monkeypatch.setattr(lc, "http_post", post)
        h.check_ordering = lambda: (_ for _ in ()).throw(TimeoutError("probe setup"))
        h.run_all()
        checks = _by_name(h)
        assert checks["ordering.setup"].status == lc.FAIL  # no request involved: a plain failure
        assert checks["quotas.latency"].status == lc.BLOCK
        assert checks["cleanup.archived"].status == lc.PASS
        assert fake.issues and all(r["archivedAt"] for r in fake.issues.values())


def test_cleanup_blocks_when_archive_cannot_be_confirmed(monkeypatch):
    # Prism 0465a3f7ab79
    with _fake() as fake:
        h = _harness(fake)
        iid = _owned_issue(h)
        monkeypatch.setattr(fake, "_op_IssueUpdate", lambda v: RATE_LIMITED)
        monkeypatch.setattr(fake, "_op_IssueArchive", lambda v: ({"issueArchive": None}, RATE_LIMITED[1]))
        monkeypatch.setattr(fake, "_op_Issue", lambda v: ({"issue": None}, RATE_LIMITED[1]))
        h.cleanup()
        chk = _by_name(h)["cleanup.archived"]
        assert chk.status == lc.BLOCK and chk.evidence["not_archived"] == [iid]
        assert fake.issues[iid]["archivedAt"] is None


def test_provider_error_carrying_the_token_is_redacted(monkeypatch, tmp_path):
    # Prism 1cce746a7c26 + fb0570a92f0b
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        leak = [{"message": f"bad Bearer {fake.token} access_token={fake.token}"}]
        monkeypatch.setattr(fake, "_op_IssueUpdate", lambda v: ({"issueUpdate": None}, leak))
        h.check_idempotent()
        text = lc.render(h.checks, *h.verdict())
        assert fake.token not in text and fake.token[:20] not in text
        assert "<redacted>" in text
        with pytest.raises(lc.Blocked) as exc:
            lc.mint_token(fake.token_url, "cid", "wrong-secret")
        assert str(exc.value) == "token mint returned HTTP 401 (body not shown)"


UPDATE_NOT_APPLIED = ({"issueUpdate": {"success": False, "issue": None}}, None)


def test_unconfirmed_write_keeps_older_writes_fenced():
    # Prism 14a8cc7d458f: seq 3 applied but never confirmed; delayed seq 2 must not overwrite it.
    with _fake() as fake:
        h = _harness(fake)
        iid = _owned_issue(h)
        f = lc.CompletionFence(h.c, lambda i, ok: (None, None))  # read-back never sees it
        assert f.write(iid, 1, "amber one") == "applied-reply"
        assert f.write(iid, 3, "amber three", drop_reply=True) == "unconfirmed"
        assert f.write(iid, 2, "amber older") == "refused-stale"
        assert fake.issues[iid]["title"] == "amber three"
        assert f.write(iid, 3, "amber three") == "applied-reply"  # a retry of seq 3 resolves it
        assert f.pending == {} and f.fence[iid] == 3


def test_unsuccessful_updates_are_not_measured_as_applied(monkeypatch):
    # Prism 90389069bcb4 + 0465a3f7ab79 + 7beca5715833: success=false with no errors.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        real, calls = fake._op_IssueUpdate, []

        def first_fails(v):
            calls.append(1)
            return UPDATE_NOT_APPLIED if len(calls) == 1 else real(v)

        monkeypatch.setattr(fake, "_op_IssueUpdate", first_fails)
        h.check_idempotent()
        monkeypatch.setattr(fake, "_op_IssueUpdate", lambda v: UPDATE_NOT_APPLIED)
        h.check_quotas()
        h.check_ordering()
        c = _by_name(h)
        assert c["idempotent.update"].status == lc.BLOCK, c["idempotent.update"]
        assert c["quotas.latency"].status == lc.BLOCK, c["quotas.latency"]
        assert c["ordering.overlapping"].status == lc.BLOCK, c["ordering.overlapping"]


def test_generic_validation_error_is_not_a_size_limit(monkeypatch):
    # Prism 3e475beb8567
    bad = [{"message": "Validation failed: unknown argument input", "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        monkeypatch.setattr(fake, "_op_IssueUpdate", lambda v: ({"issueUpdate": None}, bad))
        h.check_bounds()
        c = _by_name(h)
        for name in ("bounds.description", "bounds.title"):
            assert c[name].status == lc.BLOCK, c[name]
            assert not any(p["size_rejection"] for p in c[name].evidence["probes"])


def test_non_json_error_never_leaks_a_cut_token(monkeypatch):
    # Prism 82aa0eda629d: the token's last byte sits at offset 200, just past the 200-byte slice.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        body = ("p" * (201 - len(fake.token)) + fake.token + "tail").encode()

        def post(url, b, hd, timeout=60.0):
            if json.loads(b).get("operationName") == "IssueUpdate":
                return 500, {}, body
            return _real_post(url, b, hd)

        monkeypatch.setattr(lc, "http_post", post)
        h.check_idempotent()
        text = lc.render(h.checks, *h.verdict())
        assert fake.token[:-1] not in text and fake.token[:20] not in text


_real_post = lc.http_post


def test_errored_replay_that_commits_a_second_record_fails(monkeypatch):
    # Prism e0a1cb9ff6b2: the replay persists a hidden second issue and replies data=null + error.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        real, calls = fake._op_IssueCreate, []

        def create(v):
            calls.append(1)
            if len(calls) == 2:
                fake.caller_ids, fake.hidden_reads = False, 1
                real(v)
                fake.caller_ids, fake.hidden_reads = True, 0
                return {"issueCreate": None}, [{"message": "Entity already exists"}]
            return real(v)

        monkeypatch.setattr(fake, "_op_IssueCreate", create)
        chk = h.record("identity.issue", lambda: h._identity("issue", lost=False))
        assert len(fake.issues) == 2
        assert chk.status == lc.FAIL and chk.evidence["records_with_marker"] == 2, chk


def test_cleanup_archives_a_create_whose_reply_timed_out(monkeypatch):
    # Prism 4d7eb280d9cd: committed create, client timed out before it saw the id.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()

        def post(url, b, hd, timeout=60.0):
            out = _real_post(url, b, hd)  # the provider commits ...
            if json.loads(b).get("operationName") == "IssueCreate":
                raise TimeoutError("synthetic read timeout after commit")  # ... the reply never arrives
            return out

        monkeypatch.setattr(lc, "http_post", post)
        with pytest.raises(TimeoutError):
            h.create_issue()
        monkeypatch.setattr(lc, "http_post", _real_post)
        assert h.c.owned_issue_ids == [] and len(fake.issues) == 1
        h.cleanup()
        assert _by_name(h)["cleanup.archived"].status == lc.PASS
        assert all(r["archivedAt"] for r in fake.issues.values())


def test_cleanup_blocks_and_lists_an_unresolved_candidate(monkeypatch):
    # Prism 6c2deacaa554: lost-reply create, then every read of it is rate-limited.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        h.record("identity.issue", lambda: (lc.PASS, {}))  # let the lost-response probe send
        real_issue = fake._op_Issue
        h.record("lost_response.issue", lambda: h._identity("issue", lost=True))
        sid = h.checks[-1].evidence["supplied_id"]
        h.c.owned_issue_ids.remove(sid)  # adopted during the probe; forget it to reach cleanup as a candidate
        monkeypatch.setattr(fake, "_op_Issue", lambda v: RATE_LIMITED if v["id"] == sid else real_issue(v))
        monkeypatch.setattr(fake, "_op_IssuesByToken", lambda v: ({"issues": {"nodes": []}}, None))
        h.cleanup()
        chk = _by_name(h)["cleanup.archived"]
        assert chk.status == lc.BLOCK and sid in chk.evidence["unresolved"], chk
        assert fake.issues[sid]["archivedAt"] is None


def test_a_held_write_fences_newer_writes_until_it_resolves(monkeypatch):
    # Prism 14a8cc7d458f: seq 3 is held at the provider past the client timeout, then commits.
    with _fake() as fake:
        h = _harness(fake)
        iid = _owned_issue(h)
        held = []

        def post(url, b, hd, timeout=60.0):
            if json.loads(b)["variables"].get("input", {}).get("title") == "amber three" and not held:
                held.append((url, b, hd))
                raise TimeoutError("synthetic client timeout; provider still holds the write")
            return _real_post(url, b, hd)

        monkeypatch.setattr(lc, "http_post", post)
        f = lc.CompletionFence(h.c, lambda i, ok: h.readback(i, ok))
        assert f.write(iid, 1, "amber one") == "applied-reply"
        assert f.write(iid, 3, "amber three") == "unconfirmed"
        assert f.write(iid, 4, "amber four") == "refused-pending"
        assert fake.issues[iid]["title"] == "amber one"
        _real_post(*held[0])  # the held seq 3 commits late
        assert f.write(iid, 4, "amber four") == "applied-reply"
        assert f.fence[iid] == 4 and f.pending == {}
        assert fake.issues[iid]["title"] == "amber four"


def test_cleanup_rereads_a_timed_out_create_after_the_longest_delay(monkeypatch):
    # Prism 6c2deacaa554: the committed issue becomes visible only after a delay.
    with _fake(visibility_lag_s=FAST[-1] / 2) as fake:
        h = _harness(fake)
        assert h.setup()

        def post(url, b, hd, timeout=60.0):
            out = _real_post(url, b, hd)
            if json.loads(b).get("operationName") == "IssueCreate":
                raise TimeoutError("synthetic read timeout after commit")
            return out

        monkeypatch.setattr(lc, "http_post", post)
        with pytest.raises(TimeoutError):
            h.create_issue()
        monkeypatch.setattr(lc, "http_post", _real_post)
        h.cleanup()
        assert _by_name(h)["cleanup.archived"].status == lc.PASS
        assert all(r["archivedAt"] for r in fake.issues.values())
        # never visible at all: cleanup cannot resolve it, so it reads BLOCK and lists it
        h2 = _harness(fake)
        h2.states = h.states
        h2.unresolved_tokens.add("[never-1]")
        h2.cleanup()
        chk = _by_name(h2)["cleanup.archived"]
        assert chk.status == lc.BLOCK and "[never-1]" in chk.evidence["unresolved"], chk


def test_errored_duplicate_counts_are_not_proof_of_uniqueness(monkeypatch):
    # Prism c4ea0c2e9a8f: replay commits a hidden second issue; later counts are rate-limited.
    with _fake() as fake:
        h = _harness(fake)
        assert h.setup()
        real, calls, counts = fake._op_IssueCreate, [], []

        def create(v):
            calls.append(1)
            if len(calls) == 2:
                fake.caller_ids, fake.hidden_reads = False, 1
                real(v)
                fake.caller_ids, fake.hidden_reads = True, 0
                return {"issueCreate": None}, [{"message": "Entity already exists"}]
            return real(v)

        real_count = fake._op_IssuesByToken

        def count(v):
            counts.append(1)
            return real_count(v) if len(counts) == 1 else ({"issues": None}, RATE_LIMITED[1])

        monkeypatch.setattr(fake, "_op_IssueCreate", create)
        monkeypatch.setattr(fake, "_op_IssuesByToken", count)
        chk = h.record("identity.issue", lambda: h._identity("issue", lost=False))
        assert len(fake.issues) == 2
        assert chk.status == lc.BLOCK, chk


def test_a_timeout_inside_any_check_blocks_that_check_and_no_other(monkeypatch):
    # The observation rule, once per check: the first request the check makes commits at the
    # provider and its reply never arrives. That check reads BLOCK; every other check is unchanged.
    current: list = [None]
    real_record = lc.Harness.record

    def record(self, name, fn, since=None):
        def tracked():
            current[0] = name
            try:
                return fn()
            finally:
                current[0] = None

        return real_record(self, name, tracked, since)

    monkeypatch.setattr(lc.Harness, "record", record)
    seen: list = []
    target: list = [None]

    def post(url, b, hd, timeout=60.0):
        name = current[0]
        first = name is not None and name not in seen
        if name is not None:
            seen.append(name)
        out = _real_post(url, b, hd)
        if first and name == target[0]:
            raise TimeoutError("synthetic: committed, reply never arrived")
        return out

    monkeypatch.setattr(lc, "http_post", post)

    def run(name):
        target[0] = name
        seen.clear()
        with _fake() as fake:
            h = _harness(fake, delays=(0.0, 0.01, 0.02))
            h.run_all()
            assert all(r["archivedAt"] for r in fake.issues.values()), name  # nothing left behind
        return {c.name: c for c in h.checks}

    base = run(None)
    probed = [n for n in dict.fromkeys(seen) if n != "setup.states"]  # no states, no run
    assert len(probed) >= 17, probed
    for name in probed:
        got = run(name)
        assert got[name].status == lc.BLOCK and got[name].evidence["not_observed"], (name, got[name])
        # lost_response.<k> needs identity.<k> to PASS before it sends
        allowed = {name, name.replace("identity.", "lost_response.")}
        changed = {n for n in base if n not in allowed and got[n].status != base[n].status}
        assert changed == set(), (name, changed)



def test_a_mutation_behind_a_leading_comment_is_still_pinned():
    """The pin applies to everything that is not plainly a query: a comment line before the
    keyword must not let an off-team mutation through."""
    client = lc.LinearClient("http://127.0.0.1:9/graphql", "tok", "team-pinned")
    hidden = "# note\n" + lc.M_ISSUE_CREATE
    with pytest.raises(lc.TeamPinViolation):
        client.call("IssueCreate", hidden, {"input": {"teamId": "team-other", "title": "x"}})


def test_a_redirect_is_not_followed():
    """http_post returns the 3xx itself; the Authorization header never reaches the new host."""
    import http.server
    import threading

    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, _, _ = lc.http_post(
            f"http://127.0.0.1:{srv.server_port}/graphql", b"{}", {"Authorization": "Bearer tok"}
        )
    finally:
        srv.shutdown()
    assert status == 302 and [p for p, _ in seen] == ["/graphql"]
