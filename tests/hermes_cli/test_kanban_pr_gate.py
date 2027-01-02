"""PR-gate re-evaluator: a card blocked on "merge PR #N" resumes when #N merges.

Context (2026-09-21 board sweep): six ``needs_input`` cards sat blocked for up
to 12 hours on gates whose stated blocker was "merge PR #N then unblock me" —
every referenced PR had already merged. Nothing in the dispatcher tick
re-evaluated a block whose premise is an EXTERNAL object, so the class was only
ever caught by a human board sweep.

These tests pin:

* the reference parser truth table (bare ``#N`` with/without repo context,
  ``owner/repo#N``, full URL, multiple refs, zero refs, ambiguous context),
* the state machine (all-merged -> unblock; any-open -> hold; closed-unmerged ->
  comment only; lookup error -> no-op),
* the per-tick lookup cap and the cross-tick result cache,
* scope fencing (only ``needs_input``/``capability``/``dependency`` blocks; never
  a block whose reason names no PR),
* and one end-to-end pass against a real sqlite board with a stubbed ``gh``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_waits as waits
from hermes_cli import kanban_pr_gate as prg


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB.

    ``HERMES_KANBAN_SANDBOX=1`` is the POSITIVE opt-in :func:`prg._db_is_sandboxed`
    requires: containment alone is not proof of isolation (the fleet's own
    ``HERMES_HOME=~/.hermes`` contains the live board), so a harness running a
    stubbed oracle has to declare itself.
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture(autouse=True)
def _clear_pr_cache() -> None:
    prg.clear_cache()
    yield
    prg.clear_cache()


# Default merge time is AFTER any block a test can create: a PR that merged
# before the block is history, not a gate (t_20b94ef5), so the "the gate PR
# merged" fixture must merge later than the block it releases. Tests about
# history refs pass an explicit past ``at``.
_AFTER_ANY_BLOCK = "2099-01-01T00:00:00Z"
_BEFORE_ANY_BLOCK = "2020-01-01T00:00:00Z"


def _merged(sha: str = "abcdef1234567890", at: str | None = _AFTER_ANY_BLOCK) -> dict:
    return {"state": "MERGED", "mergedAt": at, "mergeCommitSha": sha}


def _open_pr() -> dict:
    return {"state": "OPEN", "mergedAt": None, "mergeCommitSha": None}


def _closed() -> dict:
    return {"state": "CLOSED", "mergedAt": None, "mergeCommitSha": None}


def _stub(mapping, *, calls=None):
    """Build a ``query_fn`` over ``{(repo, number): payload-or-None}``."""

    def query_fn(repo: str, number: int):
        if calls is not None:
            calls.append((repo, number))
        return mapping.get((repo, number))

    return query_fn


# ---------------------------------------------------------------------------
# Parser truth table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,default_repo,expected",
    [
        # Bare #N with repo context resolves against it.
        ("merge PR #787 then unblock me", "ANG-Ventures/hermes-agent",
         [("ANG-Ventures/hermes-agent", 787)]),
        # Bare #N with NO repo context is unresolvable -> dropped.
        ("merge PR #787 then unblock me", None, []),
        # owner/repo#N carries its own context and wins over the default.
        ("blocked on NousResearch/hermes-agent#4211", "ANG-Ventures/hermes-agent",
         [("NousResearch/hermes-agent", 4211)]),
        # Full URL.
        ("waiting on https://github.com/ANG-Ventures/hermes-agent/pull/790", None,
         [("ANG-Ventures/hermes-agent", 790)]),
        # URL with trailing path/punctuation (JSON handbacks abut a quote+comma).
        ('{"pr": "https://github.com/o/r/pull/12/files",}', None, [("o/r", 12)]),
        # bare pull/N against context.
        ("gate: pull/55 must land", "o/r", [("o/r", 55)]),
        # Multiple refs, de-duplicated and ordered.
        ("needs #5 and o/r#9 and #5 again", "o/r",
         [("o/r", 5), ("o/r", 9)]),
        # Zero PR references.
        ("blocked: need Ace to decide the retention window", "o/r", []),
        # A task id is not a PR reference.
        ("blocked on t_3c0420ad finishing", "o/r", []),
        # Case-insensitive repo, normalized.
        ("ANG-Ventures/Hermes-Agent#1", None, [("ANG-Ventures/Hermes-Agent", 1)]),
        # #0 is not a valid PR number.
        ("merge PR #0", "o/r", []),
    ],
)
def test_parse_pr_refs_truth_table(text, default_repo, expected) -> None:
    refs = prg.parse_pr_refs(text, default_repo=default_repo)
    assert [(r.repo, r.number) for r in refs] == expected


def test_parse_pr_refs_ignores_non_string() -> None:
    assert prg.parse_pr_refs(None, default_repo="o/r") == []
    assert prg.parse_pr_refs("", default_repo="o/r") == []


# ---------------------------------------------------------------------------
# The BODY leg (t_e36cd2b3): ranking a lone prose token as the default repo
# ---------------------------------------------------------------------------


def test_bare_refs_resolve_against_the_reasons_own_qualified_repo() -> None:
    """The reason outranks the body when both name a repository.

    Live shape of card ``t_9a74e029``: the block reason says
    ``ANG-Ventures/hermes-home#225`` in plain text, and the sibling bare
    ``#225``/``#228`` in that SAME reason resolved against
    ``ANG-Ventures/hermes-agent`` because the BODY carried a qualified
    hermes-agent ref. Both of those are real PRs, so the gate was making live
    lookups against the wrong repository — it was inert only because that
    card's ``block_kind='transient'`` sits outside ``GATE_BLOCK_KINDS``, which
    is timing and not a guard.

    The reason is closer evidence than the body it was derived from.
    """
    reason = (
        "APPROVED for PR ANG-Ventures/hermes-home#225 @ a575c8b11 "
        "(OPEN/MERGEABLE; land #225 then #228)."
    )
    refs = prg.parse_pr_refs(reason, default_repo="ANG-Ventures/hermes-agent")
    assert refs == [
        prg.PrRef(repo="ANG-Ventures/hermes-home", number=225),
        prg.PrRef(repo="ANG-Ventures/hermes-home", number=228),
    ]
    assert all(ref.repo == "ANG-Ventures/hermes-home" for ref in refs)


def test_bare_refs_are_dropped_when_the_reason_names_two_repos() -> None:
    """Two repos in one reason is ambiguity: drop the bare numbers.

    Same fail-safe as disagreeing remotes — attaching them to either repo
    would be a coin flip. The qualified refs themselves still resolve.
    """
    reason = (
        "blocked on ANG-Ventures/hermes-home#225 and "
        "ANG-Ventures/hermes-agent#870; also land #999 after those."
    )
    refs = prg.parse_pr_refs(reason, default_repo="ANG-Ventures/hermes-agent")
    assert refs == [
        prg.PrRef(repo="ANG-Ventures/hermes-home", number=225),
        prg.PrRef(repo="ANG-Ventures/hermes-agent", number=870),
    ]
    assert all(ref.number != 999 for ref in refs)


def test_reason_override_does_not_disturb_a_reason_with_no_qualified_ref() -> None:
    """The override only fires when the reason itself names a repo.

    A reason carrying only bare numbers still uses the caller's context, which
    is the path every one of the 19 live bare-number reasons takes.
    """
    assert prg.parse_pr_refs(
        "merge #808 then unblock me", default_repo="ANG-Ventures/hermes-agent"
    ) == [prg.PrRef(repo="ANG-Ventures/hermes-agent", number=808)]


def test_gate_takes_no_action_on_a_prose_slug_card(kanban_home: Path) -> None:
    """End to end: the live ``t_edb301c0`` shape must not produce a lookup.

    Proves the guard at the level that matters — a card whose only slash token
    is prose reaches the re-evaluator, resolves no refs, and leaves the board
    untouched — rather than only at the helper.
    """
    queried: list[tuple[str, int]] = []

    def oracle(repo: str, number: int):
        queried.append((repo, number))
        return _merged()

    with kb.connect() as conn:
        tid = _blocked_card(
            conn,
            reason="land it then merge #683",
            body=(
                "Also worth checking upstream (NousResearch) for the same gap "
                "before/after."
            ),
        )
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=oracle)
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (tid,)
        ).fetchone()

    assert queried == []
    assert row["status"] == "blocked"
    assert all(o.action != "unblocked" for o in outcomes)


def test_gate_does_not_fire_twice_for_the_same_card_and_pr_set(
    kanban_home: Path,
) -> None:
    """``gate_auto_resolved`` is written once, not once per tick.

    Argus flagged the absence of a dedup like ``_already_flagged_closed``.
    The structural guard is that ``_gate_candidates`` only selects
    ``status='blocked'`` cards, so an unblocked card leaves scope and cannot
    re-fire however many ticks run.

    Phase 2 pins the RE-blocked case too, and names the mechanism honestly:
    nothing in the gate dedups it: the unblock-loop detector routes a card
    re-blocked on an identical reason to ``triage``, which also leaves
    ``_gate_candidates``' ``status='blocked'`` filter. Asserted here so a
    change to that routing shows up as a gate regression rather than silently
    re-arming the auto-resolve.
    """
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        for _ in range(3):
            prg.clear_cache()
            prg.reevaluate_pr_gates(
                conn, query_fn=_stub({("o/r", 7): _merged()}),
            )
        assert kb.get_task(conn, tid).status == "ready"
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'",
            (tid,),
        ).fetchone()["c"] == 1

        # Phase 2: re-block on the IDENTICAL reason and tick again.
        kb.claim_task(conn, tid)
        kb.block_task(
            conn, tid, reason="merge o/r#7 then unblock me", kind="needs_input",
            expected_run_id=kb.get_task(conn, tid).current_run_id,
        )
        for _ in range(3):
            prg.clear_cache()
            prg.reevaluate_pr_gates(
                conn, query_fn=_stub({("o/r", 7): _merged()}),
            )
        assert kb.get_task(conn, tid).status != "blocked"
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'",
            (tid,),
        ).fetchone()["c"] == 1


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def _blocked_card(conn, *, reason: str, kind: str = "needs_input", body=None, declare: bool = True):
    """A card parked on every ``owner/repo#n`` of ``reason``, each declared the way a worker declares it."""
    if declare and "unblock_when" not in reason:
        refs = dict.fromkeys(re.findall(r"[\w.-]+/[\w.-]+#\d+", reason))
        reason += "".join(f"\nunblock_when: pr_merged:{ref}" for ref in refs)
    tid = kb.create_task(conn, title="gated card", body=body)
    kb.claim_task(conn, tid)
    assert kb.block_task(
        conn, tid, reason=reason, kind=kind,
        expected_run_id=kb.get_task(conn, tid).current_run_id,
    )
    return tid


def test_all_merged_unblocks_and_records_one_event(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(
            conn,
            reason="merge o/r#7 and o/r#8 then unblock me",
        )
        assert kb.get_task(conn, tid).status == "blocked"

        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("o/r", 7): _merged("1111111122222222"),
                            ("o/r", 8): _merged("3333333344444444")}),
        )

    assert [o.action for o in outcomes] == ["unblocked"]
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        events = [
            r["kind"] for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (tid,)
            )
        ]
        assert events.count("gate_auto_resolved") == 1
        payload = json.loads(conn.execute(
            "SELECT payload FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'",
            (tid,),
        ).fetchone()["payload"])
        assert payload["prs"] == ["o/r#7", "o/r#8"]
        comments = [
            r["body"] for r in conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ?", (tid,)
            )
        ]
        assert len(comments) == 1
        assert "gate satisfied" in comments[0]
        assert "o/r#7 merged 11111111" in comments[0]
        # The unblock reason and the comment are the same sentence.
        assert comments[0] == outcomes[0].detail


def _gate_events(conn, tid: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM task_events "
        "WHERE task_id = ? AND kind = 'gate_auto_resolved'",
        (tid,),
    ).fetchone()["c"]


def test_pr_merged_before_the_block_is_history_not_a_gate(
    kanban_home: Path,
) -> None:
    """t_20b94ef5: a dependency block on a sibling CARD that cites an
    already-merged PR as background must stay blocked.

    Pre-fix, the gate read the cited PR as the gate condition, found it
    merged, and unblocked the card within one tick — twice in ten minutes,
    each time respawning a worker for nothing.
    """
    with kb.connect() as conn:
        tid = _blocked_card(
            conn,
            kind="needs_input", declare=False,
            reason=(
                "Waiting on t_082e7650 (per-tick pool spawn budget fix). The "
                "deployed o/r#953 lets whole bursts through, so resume once "
                "the t_082e7650 PR is merged and deployed."
            ),
        )
        assert kb.get_task(conn, tid).status == "blocked"
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("o/r", 953): _merged(at=_BEFORE_ANY_BLOCK)}),
        )
        assert outcomes == []
        assert kb.get_task(conn, tid).status == "blocked"
        assert _gate_events(conn, tid) == 0
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_comments WHERE task_id = ?", (tid,)
        ).fetchone()["c"] == 0


def test_history_ref_does_not_mask_or_satisfy_a_live_gate(
    kanban_home: Path,
) -> None:
    """A reason citing one old merged PR AND one live PR gates on the live one."""
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="o/r#953 landed already; now merge o/r#7 then unblock me",
        )
        old = _merged(at=_BEFORE_ANY_BLOCK)
        held = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 953): old, ("o/r", 7): _open_pr()}),
        )
        assert [o.action for o in held] == ["held"]
        assert kb.get_task(conn, tid).status == "blocked"

        prg.clear_cache()
        done = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 953): old, ("o/r", 7): _merged()}),
        )
        assert [o.action for o in done] == ["unblocked"]
        payload = json.loads(conn.execute(
            "SELECT payload FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'",
            (tid,),
        ).fetchone()["payload"])
        # Only the live gate is cited as the evidence.
        assert payload["prs"] == ["o/r#7"]


def test_pr_already_resolved_for_this_card_is_not_resolved_again(
    kanban_home: Path,
) -> None:
    """Fallback for an unknown ``mergedAt``: a PR this gate already resolved
    for the card is spent, so a later block that re-cites it stays blocked."""
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        unknown_time = _stub({("o/r", 7): _merged(at=None)})
        first = prg.reevaluate_pr_gates(conn, query_fn=unknown_time)
        assert [o.action for o in first] == ["unblocked"]

        kb.claim_task(conn, tid)
        # A ``dependency`` block with no open parent is re-kinded to
        # ``needs_input`` (42a778ab4b) and would count as a same-cause re-block
        # after the first needs_input hold -> triage. Use a different sticky
        # kind: the subject here is the spent PR, not the loop breaker.
        assert kb.block_task(
            conn, tid, kind="capability",
            reason="o/r#7 is in; now waiting on sibling card t_deadbeef",
            expected_run_id=kb.get_task(conn, tid).current_run_id,
        )
        assert kb.get_task(conn, tid).status == "blocked"
        prg.clear_cache()
        second = prg.reevaluate_pr_gates(conn, query_fn=unknown_time)
        assert second == []   # the second block declares no wait on it
        assert kb.get_task(conn, tid).status == "blocked"
        assert _gate_events(conn, tid) == 1


def test_one_open_pr_holds_the_card(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 and o/r#8 then unblock me")
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("o/r", 7): _merged(), ("o/r", 8): _open_pr()}),
        )
        assert [o.action for o in outcomes] == ["held"]
        assert kb.get_task(conn, tid).status == "blocked"
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_comments WHERE task_id = ?", (tid,)
        ).fetchone()["c"] == 0


def test_closed_unmerged_comments_but_never_unblocks(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#9 then unblock me")
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 9): _closed()}),
        )
        assert [o.action for o in outcomes] == ["closed_unmerged"]
        assert kb.get_task(conn, tid).status == "blocked"
        body = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ?", (tid,)
        ).fetchone()["body"]
        assert "closed without merge" in body
        assert "needs a human" in body
        kinds = [
            r["kind"] for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (tid,)
            )
        ]
        assert "gate_auto_resolved" not in kinds


def test_closed_unmerged_comments_only_once_across_ticks(kanban_home: Path) -> None:
    """The advisory comment must not be re-posted every 60-second tick."""
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#9 then unblock me")
        for _ in range(3):
            prg.reevaluate_pr_gates(
                conn, query_fn=_stub({("o/r", 9): _closed()}),
            )
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_comments WHERE task_id = ?", (tid,)
        ).fetchone()["c"] == 1


def test_closed_unmerged_advisory_is_keyed_to_the_current_pr_set(
    kanban_home: Path,
) -> None:
    """Re-blocking on a different dead PR gets its own human advisory."""
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#9 then unblock me")
        prg.reevaluate_pr_gates(conn, query_fn=_stub({("o/r", 9): _closed()}))

        # Simulate the operator re-pointing the existing blocked gate. The
        # re-evaluator keys off the latest blocked event, not stale task prose.
        with kb.write_txn(conn, allow_nested=True):
            kb._append_event(
                conn,
                tid,
                "blocked",
                {"reason": "unblock_when: pr_merged:o/r#10", "kind": "needs_input"},
            )
            waits.reconcile(conn, [tid])
        prg.reevaluate_pr_gates(conn, query_fn=_stub({("o/r", 10): _closed()}))

        comments = [
            row["body"]
            for row in conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id", (tid,)
            )
        ]
    assert len(comments) == 2
    assert "o/r#9" in comments[0]
    assert "o/r#10" in comments[1]


def test_lookup_failure_is_a_noop(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=_stub({}))
        assert [o.action for o in outcomes] == ["lookup_failed"]
        assert kb.get_task(conn, tid).status == "blocked"
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_comments WHERE task_id = ?", (tid,)
        ).fetchone()["c"] == 0


def test_lookup_failure_is_deduplicated_within_one_tick(
    kanban_home: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A shared failed lookup costs one call and one warning opportunity per tick."""
    calls: list = []
    with kb.connect() as conn:
        for _ in range(3):
            _blocked_card(conn, reason="merge o/r#7 then unblock me")
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({}, calls=calls),
        )
    assert calls == [("o/r", 7)]
    assert [o.action for o in outcomes] == ["lookup_failed"] * 3
    warnings = [
        record for record in caplog.records
        if "could not resolve PR state" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_lookup_failure_is_not_cached(kanban_home: Path) -> None:
    """A transient ``gh`` failure must not poison the card for 5 minutes."""
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        prg.reevaluate_pr_gates(conn, query_fn=_stub({}))
        prg.reevaluate_pr_gates(conn, query_fn=_stub({("o/r", 7): _merged()}))
        assert kb.get_task(conn, tid).status == "ready"


# ---------------------------------------------------------------------------
# Scope fencing
# ---------------------------------------------------------------------------


def test_block_with_no_pr_reference_is_never_touched(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="need Ace to pick the retention window")
        calls: list = []
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({}, calls=calls),
        )
        assert outcomes == []
        assert calls == []          # zero GitHub lookups burned
        assert kb.get_task(conn, tid).status == "blocked"


def test_capability_block_kind_is_in_scope(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="merge o/r#7 then unblock me", kind="capability",
        )
        prg.reevaluate_pr_gates(conn, query_fn=_stub({("o/r", 7): _merged()}))
        assert kb.get_task(conn, tid).status == "ready"


def test_already_unblocked_card_is_not_reconsidered(kanban_home: Path) -> None:
    """The gate reads the LAST blocked event, and only while still blocked."""
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        assert kb.unblock_task(conn, tid)
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged()}),
        )
        assert outcomes == []
        events = [
            r["kind"] for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (tid,)
            )
        ]
        assert "gate_auto_resolved" not in events


def test_bare_number_without_repo_context_is_left_alone(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge PR #787 then unblock me")
        calls: list = []
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({}, calls=calls),
        )
        assert outcomes == []
        assert calls == []
        assert kb.get_task(conn, tid).status == "blocked"


# ---------------------------------------------------------------------------
# Cap + cache
# ---------------------------------------------------------------------------


def test_lookup_cap_is_enforced_per_tick(kanban_home: Path) -> None:
    calls: list = []
    with kb.connect() as conn:
        for n in range(5):
            _blocked_card(conn, reason=f"merge o/r#{100 + n} then unblock me")
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({}, calls=calls),
            max_lookups=2,
        )
    assert len(calls) == 2
    # Cards beyond the budget are silently deferred to the next tick, not
    # reported as a failure.
    assert sum(1 for o in outcomes if o.action == "budget_exhausted") == 3


def test_unique_pr_is_queried_once_per_tick(kanban_home: Path) -> None:
    calls: list = []
    with kb.connect() as conn:
        for _ in range(3):
            _blocked_card(conn, reason="merge o/r#7 then unblock me")
        prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("o/r", 7): _merged()}, calls=calls),
        )
        assert calls == [("o/r", 7)]
        assert all(
            r["status"] == "ready"
            for r in conn.execute("SELECT status FROM tasks")
        )


def test_open_state_is_cached_for_the_ttl_then_requeried(kanban_home: Path) -> None:
    calls: list = []
    clock = {"now": 1_000_000.0}
    with kb.connect() as conn:
        _blocked_card(conn, reason="merge o/r#7 then unblock me")
        qf = _stub({("o/r", 7): _open_pr()}, calls=calls)
        prg.reevaluate_pr_gates(conn, query_fn=qf, now=clock["now"])
        prg.reevaluate_pr_gates(conn, query_fn=qf, now=clock["now"] + 60)
        assert len(calls) == 1, "second tick inside the TTL must reuse the cache"
        prg.reevaluate_pr_gates(
            conn, query_fn=qf, now=clock["now"] + prg.CACHE_TTL_SECONDS + 1,
        )
        assert len(calls) == 2, "TTL expiry must re-query"


def test_closed_state_is_cached_for_ttl_then_requeried_after_reopen(
    kanban_home: Path,
) -> None:
    """CLOSED is reversible on GitHub; only MERGED may be cached forever."""
    calls: list = []
    responses = iter([_closed(), _merged()])

    def query(repo: str, number: int):
        calls.append((repo, number))
        return next(responses)

    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        prg.reevaluate_pr_gates(conn, query_fn=query, now=1_000_000.0)
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "blocked"
        prg.reevaluate_pr_gates(conn, query_fn=query, now=1_000_060.0)
        assert len(calls) == 1
        prg.reevaluate_pr_gates(
            conn,
            query_fn=query,
            now=1_000_000.0 + prg.CACHE_TTL_SECONDS + 1,
        )
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "ready"
    assert calls == [("o/r", 7), ("o/r", 7)]


def test_merged_state_is_cached_permanently(kanban_home: Path) -> None:
    calls: list = []
    with kb.connect() as conn:
        _blocked_card(conn, reason="merge o/r#7 then unblock me")
        qf = _stub({("o/r", 7): _merged()}, calls=calls)
        prg.reevaluate_pr_gates(conn, query_fn=qf, now=1_000_000.0)
        _blocked_card(conn, reason="also merge o/r#7 then unblock me")
        prg.reevaluate_pr_gates(conn, query_fn=qf, now=1_000_000.0 + 86_400)
    assert len(calls) == 1, "MERGED is irreversible — never re-query it"


# ---------------------------------------------------------------------------
# Integration: the real dispatcher tick, with gh stubbed at the subprocess seam
# ---------------------------------------------------------------------------


def _gql_completed(argv, repo: str, nodes: dict) -> subprocess.CompletedProcess:
    """Answer a batched ``gh api graphql`` PR lookup from ``{number: node}``.

    Asserts the call targets ``repo``; numbers absent from ``nodes`` come back
    null with a NOT_FOUND error and rc=1, exactly as ``gh`` reports them.
    """
    import re as _re

    fields = dict(x.split("=", 1) for x in argv[3:] if not x.startswith("-"))
    assert f"{fields['owner']}/{fields['name']}".lower() == repo.lower()
    repository, errors = {}, []
    for alias in _re.findall(r"(p\d+): pullRequest\(number: \d+\)", fields["query"]):
        node = nodes.get(int(alias[1:]))
        repository[alias] = node
        if node is None:
            errors.append({"type": "NOT_FOUND", "path": ["repository", alias]})
    body: dict = {"data": {"repository": repository}}
    if errors:
        body["errors"] = errors
    return subprocess.CompletedProcess(
        argv, 1 if errors else 0, stdout=json.dumps(body), stderr="",
    )


def test_dispatch_tick_resolves_a_satisfied_gate(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: one ``dispatch_once`` tick unblocks the card and reports it."""
    calls: list = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        assert argv[:2] == ["gh", "api"]
        if argv[2] == "graphql":  # the dispatcher prefetch batches lookups
            return _gql_completed(argv, "o/r", {7: {
                "state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z",
                "mergeCommit": {"oid": "deadbeefcafebabe"},
            }})
        assert argv[2] == "repos/o/r/pulls/7"
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "state": "closed",
                "merged_at": "2099-01-01T00:00:00Z",
                "merge_commit_sha": "deadbeefcafebabe",
            }),
            stderr="",
        )

    monkeypatch.setattr(prg.subprocess, "run", fake_run)

    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="merge o/r#7 then unblock me",
        )

    with kb.connect() as conn:
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)

    assert tid in result.gate_auto_resolved
    assert len(calls) == 1
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
        # Unblocked, and now spawnable again (it was ready-phase when blocked).
        assert task.status in {"ready", "running"}
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'",
            (tid,),
        ).fetchone()["c"] == 1


def test_dispatch_tick_queries_github_before_taking_dispatch_lock(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow GitHub I/O must never extend the board's single-writer lock hold."""
    lock_held = False
    calls: list = []

    @contextlib.contextmanager
    def tracked_lock(_db_path):
        nonlocal lock_held
        assert not lock_held
        lock_held = True
        try:
            yield True
        finally:
            lock_held = False

    def query(repo: str, number: int):
        assert not lock_held, "GitHub lookup ran under _dispatch_tick_lock"
        calls.append((repo, number))
        return _merged()

    monkeypatch.setattr(kbc, "_dispatch_tick_lock", tracked_lock)
    monkeypatch.setattr(prg, "query_pr", query)

    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status in {"ready", "running"}

    assert calls == [("o/r", 7)]
    assert result.gate_auto_resolved == [tid]


def test_dispatch_tick_leaves_a_non_pr_block_alone(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*a, **k):  # pragma: no cover - must never be called
        raise AssertionError("no gh lookup should happen for a non-PR block")

    monkeypatch.setattr(prg.subprocess, "run", explode)

    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="need Ace to choose the cap")

    with kb.connect() as conn:
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)

    assert result.gate_auto_resolved == []
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "blocked"


def test_raising_lookup_warns_once_through_prefetch_and_reevaluate(
    kanban_home: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising ``gh`` seam is one failed lookup, so it is exactly one WARN.

    The prefetch pass and the locked re-evaluation pass are two halves of one
    tick. Before this test each half logged its own warning for the same failed
    unique PR, so a single unreachable PR paged the log twice per tick — the
    card's contract is "lookup failure = no action + one WARN".
    """
    calls: list = []

    def boom(repo: str, number: int):
        calls.append((repo, number))
        raise RuntimeError("gh exploded")

    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        caplog.clear()
        with caplog.at_level("WARNING"):
            prefetched = prg.prefetch_pr_gate_states(conn, query_fn=boom)
            outcomes = prg.reevaluate_pr_gates(
                conn, query_fn=boom, prefetched=prefetched,
            )

    assert calls == [("o/r", 7)]
    assert [o.action for o in outcomes] == ["lookup_failed"]
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "blocked"
    warnings = [
        record for record in caplog.records
        if record.levelname == "WARNING"
        and "kanban PR-gate" in record.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "o/r#7" in warnings[0].getMessage()


def test_raising_lookup_without_prefetch_is_a_noop_with_one_warning(
    kanban_home: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Direct (no-prefetch) callers get the same single-warning no-op."""

    def boom(repo: str, number: int):
        raise RuntimeError("gh exploded")

    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        caplog.clear()
        with caplog.at_level("WARNING"):
            outcomes = prg.reevaluate_pr_gates(conn, query_fn=boom)
        assert [o.action for o in outcomes] == ["lookup_failed"]
        assert kb.get_task(conn, tid).status == "blocked"

    warnings = [
        record for record in caplog.records
        if record.levelname == "WARNING"
        and "kanban PR-gate" in record.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "RuntimeError" in warnings[0].getMessage()


def test_dispatch_tick_runs_no_subprocess_under_dispatch_lock(
    kanban_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ZERO subprocesses under the writer lock — the whole class, not just gh.

    Round-1 finding 4 was "network latency must not extend the board's
    single-writer lock". Moving ``query_pr`` into the unlocked prefetch closed
    the ``gh`` seam but left its sibling: ``repo_context()`` ->
    ``_remotes_for()`` shells out to ``git remote -v`` with the same 5 s
    timeout, and the locked revalidation pass re-parses every blocked card. A
    degraded workspace (stale NFS mount, reclaimed scratch dir, held
    ``index.lock``) therefore still held the lock for seconds per card.

    The guard is deliberately on the SUBPROCESS seam rather than on either
    function, so any future shell-out added to the locked pass fails here.
    """
    repo = tmp_path / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:o/r.git"],
        cwd=repo, check=True,
    )

    lock_held = False
    under_lock: list[list[str]] = []
    real_run = subprocess.run

    @contextlib.contextmanager
    def tracked_lock(_db_path):
        nonlocal lock_held
        lock_held = True
        try:
            yield True
        finally:
            lock_held = False

    def watched_run(argv, *a, **k):
        if lock_held:
            under_lock.append(list(argv)[:3])
        return real_run(argv, *a, **k)

    monkeypatch.setattr(kbc, "_dispatch_tick_lock", tracked_lock)
    monkeypatch.setattr(prg.subprocess, "run", watched_run)
    monkeypatch.setattr(prg, "query_pr", lambda repo_, number: _merged())

    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="gated card", workspace_path=str(repo),
        )
        kb.claim_task(conn, tid)
        assert kb.block_task(
            conn, tid, reason="unblock_when: pr_merged:o/r#7", kind="needs_input",
            expected_run_id=kb.get_task(conn, tid).current_run_id,
        )

    with kb.connect() as conn:
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)

    assert under_lock == [], f"subprocess ran under the dispatch lock: {under_lock}"
    # The gate actually fired — this is not a vacuous green from a skipped card.
    assert result.gate_auto_resolved == [tid]


def test_prefetch_repo_context_is_not_reused_when_the_card_changes(
    kanban_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card re-pointed between prefetch and the locked pass fails safe.

    The prefetch's repo-context snapshot is only valid for the workspace/body
    it was taken from. If either moved, the locked pass must take NO action
    rather than resolve a bare ``#N`` against a stale repository.
    """
    repo = tmp_path / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:o/r.git"],
        cwd=repo, check=True,
    )

    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="gated card", workspace_path=str(repo),
        )
        kb.claim_task(conn, tid)
        assert kb.block_task(
            conn, tid, reason="merge PR #7 then unblock me", kind="needs_input",
            expected_run_id=kb.get_task(conn, tid).current_run_id,
        )
        prefetched = prg.prefetch_pr_gate_states(
            conn, query_fn=_stub({("o/r", 7): _merged()}),
        )
        # The card moves to a different repository after the snapshot.
        conn.execute(
            "UPDATE tasks SET workspace_path = ? WHERE id = ?",
            (str(tmp_path / "elsewhere"), tid),
        )
        conn.commit()
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged()}), prefetched=prefetched,
        )

    assert [o.action for o in outcomes] == []
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "blocked"


# ---------------------------------------------------------------------------
# Harness safety: a stubbed oracle may never write to a live board
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)
def test_explicit_hermes_home_with_ambient_pin_is_not_treated_as_sandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HERMES_HOME`` alone does NOT sandbox kanban — prove it, don't assume.

    ``HERMES_KANBAN_DB`` outranks ``HERMES_HOME`` in
    :func:`kanban_db.kanban_db_path`, which is precisely why redirecting only
    ``HERMES_HOME`` let a 2026-09-21 probe write to the production board.

    Three arms, because BOTH conditions are load-bearing and neither is
    sufficient alone:

    * pin set, no opt-in  -> False (the original incident shape)
    * pin cleared, still no opt-in -> False (containment alone is not proof —
      the fleet's own env satisfies containment against the live board)
    * opt-in declared, pin neutralised by it -> True
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    live = tmp_path / "live" / "kanban.db"
    live.parent.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # The pin wins, so the DB is NOT inside the sandbox home.
    assert prg._db_is_sandboxed() is False

    # Dropping the pin makes the DB land inside HERMES_HOME — containment now
    # holds, and it is STILL not sandboxed, because nothing declared isolation.
    monkeypatch.delenv("HERMES_KANBAN_DB")
    assert prg._db_is_sandboxed() is False

    # The positive opt-in is what actually sandboxes it (and it neutralises the
    # path pins by itself, which is why the pin can be restored here).
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    assert prg._db_is_sandboxed() is True


@pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)
def test_stubbed_oracle_against_a_non_sandbox_db_raises_instead_of_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact 2026-09-21 shape: stubbed ``query_pr`` + live board pin.

    The probe redirected ``HERMES_HOME``, stubbed the oracle to return MERGED
    unconditionally, and wrote 20 ``gate_auto_resolved`` events to production.
    That combination must now fail closed and loudly, before any card is read.
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    live = tmp_path / "live" / "kanban.db"
    live.parent.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))

    with pytest.raises(prg.SandboxEscape) as excinfo:
        prg.reevaluate_pr_gates(None, query_fn=_stub({("o/r", 7): _merged()}))

    message = str(excinfo.value)
    assert "STUBBED PR oracle" in message
    assert "HERMES_KANBAN_SANDBOX=1" in message
    # Nothing was created: the refusal precedes every read and every write.
    assert not live.exists()


@pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)
def test_monkeypatching_the_module_attribute_does_not_vouch_for_the_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebinding ``prg.query_pr`` must not let a stub pass as the real oracle.

    The guard compares against the oracle captured at import, so a harness that
    monkeypatches the module attribute — which is what a probe calling
    ``dispatch_once`` with no explicit ``query_fn`` does — is still caught.
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    live = tmp_path / "live" / "kanban.db"
    live.parent.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.setattr(prg, "query_pr", lambda repo, number: _merged())

    with pytest.raises(prg.SandboxEscape):
        prg.reevaluate_pr_gates(None)

    assert not live.exists()


def test_the_real_oracle_is_allowed_even_in_a_test_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard gates FABRICATION, not test execution.

    A genuine ``gh``-backed run carries real evidence, so it must pass even
    under pytest against a non-sandbox board — otherwise the guard would break
    the production dispatcher the moment anything set ``PYTEST_CURRENT_TEST``.
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    live = tmp_path / "live" / "kanban.db"
    live.parent.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))

    prg.assert_write_allowed(None)
    prg.assert_write_allowed(prg._REAL_QUERY_PR)


def test_a_sandboxed_board_allows_a_stubbed_oracle(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A correctly-sandboxed harness is unaffected — the guard is not a tax.

    This is the negative control for the three tests above: the whole existing
    suite runs stubbed oracles, and must keep running them.
    """
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    prg.assert_write_allowed(_stub({}))

    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged()}),
        )
    assert [o.action for o in outcomes] == ["unblocked"]
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status in {"ready", "running"}


_BARE_PROBE = '''
import json, os, sys
sys.path.insert(0, {repo!r})
# The incident shape: a bare script. NOTHING marks this as a test context.
for marker in ("PYTEST_CURRENT_TEST", "HERMES_IN_PYTEST"):
    os.environ.pop(marker, None)
os.environ["HERMES_HOME"] = {home!r}
os.environ["HERMES_KANBAN_DB"] = {live!r}

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_gate as prg

# Fabricated oracle: every PR is MERGED, and gh is never consulted.
prg.query_pr = lambda repo, number: {{
    "state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z",
    "mergeCommitSha": "deadbeefcafe1234",
}}

kb.init_db()
refused = False
with kb.connect() as conn:
    tid = kb.create_task(conn, title="gated", assignee="daedalus-opus")
    kb.claim_task(conn, tid)
    kb.block_task(
        conn, tid, reason="merge o/r#7 then unblock me", kind="needs_input",
        expected_run_id=kb.get_task(conn, tid).current_run_id,
    )
    try:
        kb.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
    except prg.SandboxEscape:
        refused = True
    status = kb.get_task(conn, tid).status
    events = conn.execute(
        "SELECT COUNT(*) c FROM task_events WHERE kind = 'gate_auto_resolved'"
    ).fetchone()["c"]
print(json.dumps({{
    "in_test_context": prg._in_test_context(),
    "refused": refused, "status": status, "gate_auto_resolved": events,
}}))
'''


def test_a_bare_probe_script_with_a_stubbed_oracle_is_refused(
    tmp_path: Path,
) -> None:
    """The 2026-09-21 incident EXACTLY: a bare ``python probe.py``, no markers.

    Every other sandbox test in this file runs under pytest, so all of them
    satisfy ``_in_test_context()`` for free — none of them can observe the arm
    that matters. The probe that actually wrote 20 ``gate_auto_resolved`` events
    to production was a plain script: it set neither ``PYTEST_CURRENT_TEST`` nor
    ``HERMES_IN_PYTEST``, so a guard preconditioned on a test marker returns
    before it ever looks at the oracle.

    Fabrication must therefore be provable from the ORACLE IDENTITY alone, which
    needs no opt-in. This test runs in a child interpreter with both markers
    scrubbed so the precondition cannot be satisfied accidentally.
    """
    repo_root = Path(__file__).resolve().parents[2]
    home = tmp_path / ".hermes"
    home.mkdir()
    live = tmp_path / "pretend_production" / "kanban.db"
    live.parent.mkdir()
    script = tmp_path / "probe.py"
    script.write_text(
        _BARE_PROBE.format(repo=str(repo_root), home=str(home), live=str(live))
    )

    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "HERMES_"))}
    env["PATH"] = os.environ.get("PATH", "")
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout.strip().splitlines()[-1])

    # The precondition the old guard depended on is genuinely absent...
    assert observed["in_test_context"] is False
    # ...and the write is refused anyway, on oracle identity alone.
    assert observed["refused"] is True
    assert observed["gate_auto_resolved"] == 0
    assert observed["status"] == "blocked"


_UNSANDBOXED_PROBE = '''
import json, os, sys
sys.path.insert(0, {repo!r})
# The careless shape: a bare script that sandboxes NOTHING. It simply inherits
# the dispatcher's worker env, which pins HERMES_KANBAN_DB at the live board.
for marker in ("PYTEST_CURRENT_TEST", "HERMES_IN_PYTEST"):
    os.environ.pop(marker, None)
os.environ["HERMES_HOME"] = {home!r}
os.environ["HERMES_KANBAN_DB"] = {live!r}
os.environ["HERMES_KANBAN_HOME"] = {live_root!r}

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_gate as prg

refused = False
try:
    prg.assert_write_allowed(lambda repo, number: {{"state": "MERGED"}})
except prg.SandboxEscape:
    refused = True
print(json.dumps({{
    "db": str(kb.kanban_db_path()),
    "shared_root": str(kb.kanban_home()),
    "declared_home": os.environ["HERMES_HOME"],
    "sandboxed": prg._db_is_sandboxed(),
    "refused": refused,
}}))
'''


def test_a_board_outside_the_declared_hermes_home_is_not_sandboxed(
    tmp_path: Path,
) -> None:
    """A live board must never be able to prove ITSELF sandboxed.

    ``_db_is_sandboxed`` is the only remaining escape valve once the guard keys
    on oracle identity, so its notion of "inside the sandbox" has to mean
    "inside the home this process DECLARED" — not "internally consistent".

    The hole: ``kanban_home()`` deliberately resolves the SHARED kanban root
    (the board is shared across profiles by design) and the pins outrank
    ``HERMES_HOME``. So for a probe that sandboxes nothing, the production DB
    sits under the production kanban root, ``target.is_relative_to(root)`` is
    True, and a fabricated oracle is waved through onto the live board — the
    strictly-more-careless sibling of the 2026-09-21 incident.

    Runs in a child interpreter: the pins must be real process env, and no
    pytest marker may be present.
    """
    repo_root = Path(__file__).resolve().parents[2]
    home = tmp_path / ".hermes"
    home.mkdir()
    live_root = tmp_path / "pretend_production"
    live = live_root / "kanban.db"
    live_root.mkdir()
    script = tmp_path / "unsandboxed_probe.py"
    script.write_text(
        _UNSANDBOXED_PROBE.format(
            repo=str(repo_root), home=str(home),
            live=str(live), live_root=str(live_root),
        )
    )

    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "HERMES_"))}
    env["PATH"] = os.environ.get("PATH", "")
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout.strip().splitlines()[-1])

    # Precondition: the DB is internally consistent with the SHARED root, which
    # is exactly what made the old predicate answer True.
    assert observed["db"].startswith(observed["shared_root"])
    # ...but it is NOT under the home this process declared.
    assert not observed["db"].startswith(observed["declared_home"])
    # So isolation is not proven, and the fabricated oracle is refused.
    assert observed["sandboxed"] is False
    assert observed["refused"] is True


_FLEET_ROOT_PROBE = '''
import json, os, sys
sys.path.insert(0, {repo!r})
# The FLEET shape: the declared HERMES_HOME IS the board's own root, which is
# exactly what ~20 installed launchd jobs export. No pins, no pytest marker.
for marker in ("PYTEST_CURRENT_TEST", "HERMES_IN_PYTEST"):
    os.environ.pop(marker, None)
for pin in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME",
            "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT",
            "HERMES_KANBAN_SANDBOX"):
    os.environ.pop(pin, None)
os.environ["HERMES_HOME"] = {home!r}

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_gate as prg

prg.query_pr = lambda repo, number: {{
    "state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z",
    "mergeCommitSha": "deadbeefcafe1234",
}}

kb.init_db()
refused = False
with kb.connect() as conn:
    tid = kb.create_task(conn, title="gated", assignee="daedalus-opus")
    kb.claim_task(conn, tid)
    kb.block_task(
        conn, tid, reason="merge o/r#7 then unblock me", kind="needs_input",
        expected_run_id=kb.get_task(conn, tid).current_run_id,
    )
    try:
        kb.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
    except prg.SandboxEscape:
        refused = True
    status = kb.get_task(conn, tid).status
    events = conn.execute(
        "SELECT COUNT(*) c FROM task_events WHERE kind = 'gate_auto_resolved'"
    ).fetchone()["c"]

# The production control: the in-gateway dispatcher runs under exactly this
# env, so the real oracle and the no-argument call must still be allowed.
real_allowed = stub_allowed = None
try:
    prg.assert_write_allowed(None)
    prg.assert_write_allowed(prg._REAL_QUERY_PR)
    real_allowed = True
except prg.SandboxEscape:
    real_allowed = False
try:
    prg.assert_write_allowed(lambda repo, number: {{"state": "MERGED"}})
    stub_allowed = True
except prg.SandboxEscape:
    stub_allowed = False

print(json.dumps({{
    "db": str(kb.kanban_db_path()),
    "declared_home": os.environ["HERMES_HOME"],
    "sandboxed": prg._db_is_sandboxed(),
    "in_test_context": prg._in_test_context(),
    "refused": refused, "status": status, "gate_auto_resolved": events,
    "real_allowed": real_allowed, "stub_allowed": stub_allowed,
}}))
'''


def test_a_board_inside_the_declared_hermes_home_is_still_not_sandboxed(
    tmp_path: Path,
) -> None:
    """The FLEET-DEFAULT env must not prove itself sandboxed.

    Round-6 anchored :func:`_db_is_sandboxed` on containment under the DECLARED
    ``HERMES_HOME``. That closes the OUTSIDE case (the sibling test above) but
    the fleet's own environment satisfies the INSIDE case: ~20 installed launchd
    jobs export ``HERMES_HOME=~/.hermes`` and the live ``kanban.db`` sits
    directly inside it. Measured at head ``108e50da6c`` with no pins and no
    pytest marker: ``sandboxed=True``, stub ``ALLOWED`` — i.e. the 2026-09-21
    incident still writes, from the most ordinary env on the box.

    Containment is therefore not evidence. Isolation must require a POSITIVE
    opt-in that no production process sets (``HERMES_KANBAN_SANDBOX=1``, the
    very flag the refusal message already prescribes).

    Runs in a child interpreter because the env has to be real process state
    and no pytest marker may be present.
    """
    repo_root = Path(__file__).resolve().parents[2]
    home = tmp_path / "hermes-live"
    home.mkdir()
    script = tmp_path / "fleet_root_probe.py"
    script.write_text(_FLEET_ROOT_PROBE.format(repo=str(repo_root), home=str(home)))

    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "HERMES_"))}
    env["PATH"] = os.environ.get("PATH", "")
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout.strip().splitlines()[-1])

    # Precondition: this IS the fleet shape — the board resolves inside the
    # home this process declared, which is what the old predicate rewarded.
    assert observed["db"].startswith(observed["declared_home"])
    assert observed["in_test_context"] is False

    # Containment alone must no longer grant isolation.
    assert observed["sandboxed"] is False
    assert observed["stub_allowed"] is False
    assert observed["refused"] is True
    assert observed["gate_auto_resolved"] == 0
    assert observed["status"] == "blocked"

    # Production control: the real oracle is untouched in this same env.
    assert observed["real_allowed"] is True


@pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)
def test_dispatch_once_propagates_a_sandbox_escape_instead_of_absorbing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end replay of the 2026-09-21 incident, through ``dispatch_once``.

    The dispatcher's PR-gate hooks are deliberately fail-open so a diagnostic
    can never brick a tick. A sandbox escape is the one exception: absorbing it
    would turn a loud, actionable refusal into a WARN the harness author never
    reads — which is precisely how the original probe got to write 20 events.
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    live = tmp_path / "pretend_production" / "kanban.db"
    live.parent.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    # The incident shape exactly: the module attribute is rebound, so the
    # dispatcher's own no-argument call picks up the fabricated oracle.
    monkeypatch.setattr(prg, "query_pr", lambda repo, number: _merged())

    kb.init_db()
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 then unblock me")
        with pytest.raises(prg.SandboxEscape):
            kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        # The card is untouched: no fabricated unblock, no event.
        assert kb.get_task(conn, tid).status == "blocked"
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_events WHERE kind = 'gate_auto_resolved'"
        ).fetchone()["c"] == 0



# ---------------------------------------------------------------------------
# MERGED is not DEPLOYED (t_289e8020)
# ---------------------------------------------------------------------------
#
# t_2789cbae blocked on "ANG-Ventures/hermes-home#605 must be LIVE in
# ~/.hermes". The gate unblocked it on the merge alone while the live tree sat
# 195 commits behind origin/main, so the worker re-blocked into the same wall
# twice and the card was escalated to triage. A card whose premise names a
# deploy tree may only resume once the merge commit is an ancestor of that
# tree's HEAD.

_HOME_SHA = "a01d7ff2" + "0" * 32
class _DeployOracle:
    """Stub ``deploy_fn``: ``(tree, sha) -> bool`` from a mutable set."""

    def __init__(self, live=()):
        self.live = set(live)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, tree: str, sha: str) -> bool:
        self.calls.append((tree, sha))
        return (tree, sha) in self.live


def _comments(conn, tid):
    return [
        r["body"] for r in conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id", (tid,)
        )
    ]


def test_names_deploy_tree_truth_table() -> None:
    assert prg.names_deploy_tree("must be live in ~/.hermes")
    assert prg.names_deploy_tree("deployed into ~/.hermes/runtime/hermes-agent")
    assert prg.names_deploy_tree(None, "body: /Users/ace/.hermes is 195 behind")
    assert prg.names_deploy_tree("$HOME/.hermes/scripts/x.py")
    assert not prg.names_deploy_tree("merge o/r#7 then unblock me")
    assert not prg.names_deploy_tree("the ~/.hermes-home clone")
    assert not prg.names_deploy_tree(None, None)


def test_deploy_tree_map_is_the_documented_one() -> None:
    assert prg.deploy_tree_for("ANG-Ventures/hermes-home") == "~/.hermes"
    assert (
        prg.deploy_tree_for("ang-ventures/hermes-agent")
        == "~/.hermes/runtime/hermes-agent"
    )
    assert prg.deploy_tree_for("o/r") is None
    assert prg.deploy_tree_for("NousResearch/hermes-agent") is None


def test_merged_but_not_deployed_holds_and_comments_once(kanban_home: Path) -> None:
    """hermes-home -> ~/.hermes branch: merge alone must NOT unblock."""
    oracle = _DeployOracle()
    query = _stub({("ANG-Ventures/hermes-home", 605): _merged(_HOME_SHA)})
    with kb.connect() as conn:
        tid = _blocked_card(
            conn,
            reason="needs ANG-Ventures/hermes-home#605 LIVE in ~/.hermes",
        )
        for _ in range(3):  # three ticks: still exactly one comment
            outcomes = prg.reevaluate_pr_gates(
                conn, query_fn=query, deploy_fn=oracle,
            )
            assert [o.action for o in outcomes] == ["awaiting_deploy"]
        assert kb.get_task(conn, tid).status == "blocked"
        comments = _comments(conn, tid)
        assert len(comments) == 1
        assert "MERGED, awaiting deploy of a01d7ff2 into ~/.hermes" in comments[0]
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'", (tid,),
        ).fetchone()["c"] == 0
    assert oracle.calls[0] == ("~/.hermes", _HOME_SHA)

    # The tree catches up: the next tick unblocks.
    oracle.live.add(("~/.hermes", _HOME_SHA))
    with kb.connect() as conn:
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=query, deploy_fn=oracle)
        assert [o.action for o in outcomes] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"


def test_runtime_tree_is_checked_against_a_real_git_checkout(
    kanban_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hermes-agent -> runtime tree, through the REAL ``git merge-base`` seam."""
    tree = tmp_path / "runtime-tree"
    tree.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tree, env=env, check=True,
            stdout=subprocess.PIPE, text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")  # never init.defaultBranch=upstream
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "upstream")
    git("commit", "-q", "--allow-empty", "-m", "the merge")
    merged = git("rev-parse", "HEAD")
    git("checkout", "-q", "-")  # live HEAD stays behind the merge
    assert git("rev-parse", "HEAD") == base

    monkeypatch.setitem(
        prg.DEPLOY_TREES, "ang-ventures/hermes-agent", str(tree),
    )
    query = _stub({("ANG-Ventures/hermes-agent", 1001): _merged(merged)})
    reason = (
        "blocked until ANG-Ventures/hermes-agent#1001 is deployed to "
        "~/.hermes/runtime/hermes-agent"
    )
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason=reason)
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=query)
        assert [o.action for o in outcomes] == ["awaiting_deploy"]
        assert kb.get_task(conn, tid).status == "blocked"
        assert f"awaiting deploy of {merged[:8]} into {tree}" in _comments(conn, tid)[0]

    git("merge", "-q", "--ff-only", "upstream")  # the deploy lands
    with kb.connect() as conn:
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=query)
        assert [o.action for o in outcomes] == ["unblocked"]


def test_unknown_merge_object_in_tree_is_not_deployed(tmp_path: Path) -> None:
    tree = tmp_path / "t"
    tree.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
    assert prg.is_deployed(str(tree), "f" * 40) is False
    assert prg.is_deployed(str(tmp_path / "missing"), "f" * 40) is False
    assert prg.is_deployed(str(tree), "") is False


def test_other_repo_stays_merge_only_even_when_a_tree_is_named(
    kanban_home: Path,
) -> None:
    """Unmapped repo -> today's behaviour; the deploy oracle is never asked."""
    oracle = _DeployOracle()
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="merge o/r#7, then it is live in ~/.hermes",
        )
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged()}), deploy_fn=oracle,
        )
        assert [o.action for o in outcomes] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"
    assert oracle.calls == []


def test_mapped_repo_without_a_deploy_premise_stays_merge_only(
    kanban_home: Path,
) -> None:
    """No tree named in reason or body -> merge is still sufficient."""
    oracle = _DeployOracle()
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="merge ANG-Ventures/hermes-home#605 then unblock me",
        )
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("ANG-Ventures/hermes-home", 605): _merged(_HOME_SHA)}),
            deploy_fn=oracle,
        )
        assert [o.action for o in outcomes] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"
    assert oracle.calls == []


def test_deploy_premise_in_the_body_counts(kanban_home: Path) -> None:
    oracle = _DeployOracle()
    with kb.connect() as conn:
        tid = _blocked_card(
            conn,
            reason="merge ANG-Ventures/hermes-home#605 then unblock me",
            body="precondition: the fix is live in ~/.hermes",
        )
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("ANG-Ventures/hermes-home", 605): _merged(_HOME_SHA)}),
            deploy_fn=oracle,
        )
        assert [o.action for o in outcomes] == ["awaiting_deploy"]
        assert kb.get_task(conn, tid).status == "blocked"


def test_merged_without_a_sha_holds_on_a_deploy_premise(kanban_home: Path) -> None:
    """No merge SHA means no provable deploy: stay blocked, never guess."""
    oracle = _DeployOracle()
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="ANG-Ventures/hermes-home#605 live in ~/.hermes",
        )
        payload = {"state": "MERGED", "mergedAt": "2026-09-24T00:00:00Z",
                   "mergeCommitSha": None}
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("ANG-Ventures/hermes-home", 605): payload}),
            deploy_fn=oracle,
        )
        assert [o.action for o in outcomes] == ["awaiting_deploy"]
        assert kb.get_task(conn, tid).status == "blocked"
    assert oracle.calls == []


def test_deploy_check_runs_in_prefetch_never_under_the_lock(
    kanban_home: Path,
) -> None:
    """The ancestry probe is a subprocess, so it belongs to the unlocked half."""
    oracle = _DeployOracle({("~/.hermes", _HOME_SHA)})
    query = _stub({("ANG-Ventures/hermes-home", 605): _merged(_HOME_SHA)})

    def explode(tree, sha):  # pragma: no cover - must never be called
        raise AssertionError("deploy_fn ran in the locked pass")

    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="ANG-Ventures/hermes-home#605 live in ~/.hermes",
        )
        prefetched = prg.prefetch_pr_gate_states(
            conn, query_fn=query, deploy_fn=oracle,
        )
        assert prefetched.deployed == {("~/.hermes", _HOME_SHA): True}
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=query, deploy_fn=explode, prefetched=prefetched,
        )
        assert [o.action for o in outcomes] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"


def test_prefetch_uses_the_permanent_merged_cache_for_deploy_checks(
    kanban_home: Path,
) -> None:
    """A MERGED ref served from cache (no lookup this tick) is still checked."""
    query = _stub({("ANG-Ventures/hermes-home", 605): _merged(_HOME_SHA)})
    oracle = _DeployOracle()
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="ANG-Ventures/hermes-home#605 live in ~/.hermes",
        )
        first = prg.prefetch_pr_gate_states(conn, query_fn=query, deploy_fn=oracle)
        assert [o.action for o in prg.reevaluate_pr_gates(
            conn, query_fn=query, deploy_fn=oracle, prefetched=first,
        )] == ["awaiting_deploy"]

        oracle.live.add(("~/.hermes", _HOME_SHA))
        second = prg.prefetch_pr_gate_states(conn, query_fn=query, deploy_fn=oracle)
        assert second.payloads == {}  # served from the MERGED cache
        assert second.deployed == {("~/.hermes", _HOME_SHA): True}
        assert [o.action for o in prg.reevaluate_pr_gates(
            conn, query_fn=query, deploy_fn=oracle, prefetched=second,
        )] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"


def test_stubbed_deploy_oracle_against_a_live_board_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fabricated "it is live" is fabricated unblock evidence too."""
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    with pytest.raises(prg.SandboxEscape):
        prg.assert_write_allowed(None, deploy_fn=lambda tree, sha: True)
    prg.assert_write_allowed(None, deploy_fn=prg._REAL_IS_DEPLOYED)


# ---------------------------------------------------------------------------
# A stated DEPLOY gate and an owner-held unblock are not merge gates (t_a7287385)
# ---------------------------------------------------------------------------
#
# t_213f5d63 (09-25 04:38-05:58 PT) was spawned five times. Every worker
# correctly re-blocked "gate = #401 DEPLOYED, not merged"; kanban-pr-gate
# unblocked it three times on the MERGE of Kyzcreig/pipecat-house-voice#401 —
# a repo with no local deploy tree, whose reasons never named ``~/.hermes`` —
# including 63 s after Apollo's own "Apollo owns the unblock" block.

_T213_BODY = (
    "Derived from t_83146aea / Kyzcreig/pipecat-house-voice PR #401.\n\n"
    "Gate: #401 must be merged and deployed to the calls server, with enough "
    "real calls afterwards (target 30 or more answered turns)."
)
# The four block-family reasons recorded on t_213f5d63, verbatim, in order.
_T213_BLOCKS = (
    ("Gate unmet. #401 (822d1dc) is merged but NOT deployed: live pcv-calls is "
     "at bfd74f9 and calls-server started 09-24 21:40. There are 0 calls since "
     "the merge, and 0/247 existing rows have turn_stop. Needs an Apollo deploy "
     "plus 30 or more real answered turns (no PSTN tests allowed), then "
     "unblock.", "needs_input"),
    ("Apollo 04:58 PT: correctly blocked; the gate is DEPLOY not merge. "
     "kanban-pr-gate auto-unblocked on the #401 merge and respawned run 10107, "
     "which will only re-block. Apollo owns the unblock: #401 deploys in the "
     "batch right after Ace's live Phase 3 call, then this waits for 30+ real "
     "answered turns (no synthetic PSTN). Do not re-dispatch before Apollo "
     "unblocks.", "capability"),
    ("Still gated at 05:05 PDT: #401 is not deployed (pcv-calls at bfd74f9, "
     "calls-server up since 09-24 21:40), and there are 0 turns with "
     "turn_stop. kanban-pr-gate keeps unblocking this card on the merge; only "
     "Apollo should unblock, after the deploy plus 30 real answered turns.",
     "capability"),
    ("Still gated at 05:58 PDT (5th spawn). pcv-calls is at bfd74f9 and does "
     "not contain 822d1dc (#401 not deployed); calls-server has been up since "
     "09-24 21:40; 0 outcome files carry turn_stop. The 05:53 "
     "TRIAGE-RESOLVE→todo sweep re-dispatched this card before the deploy "
     "gate was met. Unblock only after #401 is deployed and there are 30+ "
     "real answered turns.", "needs_input"),   # filed as dependency (no parent); the kernel then stored needs_input
)
_PCV = "Kyzcreig/pipecat-house-voice"


def test_names_deploy_gate_truth_table() -> None:
    assert prg.names_deploy_gate("#401 is merged but NOT deployed")
    assert prg.names_deploy_gate("gate = #401 DEPLOYED, not merged")
    assert prg.names_deploy_gate("needs an Apollo deploy of o/r#7")
    assert prg.names_deploy_gate("waiting on the redeploy of o/r#7")
    assert not prg.names_deploy_gate("merge o/r#7 then unblock me")
    assert not prg.names_deploy_gate("merge o/r#7; no deploy needed")
    assert not prg.names_deploy_gate("merge o/r#7 (deploy not required)")
    assert not prg.names_deploy_gate("the deployer.py module needs o/r#7")
    assert not prg.names_deploy_gate(None)


def test_owner_holds_unblock_truth_table() -> None:
    assert prg.owner_holds_unblock("Apollo owns the unblock: #401 deploys later")
    assert prg.owner_holds_unblock("only Apollo should unblock, after #401")
    assert prg.owner_holds_unblock("o/r#7 merged; do not auto-unblock")
    assert prg.owner_holds_unblock("a human owns the unblock once o/r#7 lands")
    assert not prg.owner_holds_unblock("merge o/r#7 then unblock me")
    assert not prg.owner_holds_unblock("Apollo: please unblock after o/r#7")
    assert not prg.owner_holds_unblock(None)


def test_stated_deploy_gate_on_an_unmapped_repo_holds_with_one_comment(
    kanban_home: Path,
) -> None:
    oracle = _DeployOracle()
    query = _stub({("o/r", 7): _merged("c0ffee00" + "0" * 32)})
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="o/r#7 is merged but NOT deployed yet")
        for _ in range(3):
            outcomes = prg.reevaluate_pr_gates(conn, query_fn=query, deploy_fn=oracle)
            assert [o.action for o in outcomes] == ["awaiting_deploy"]
        assert kb.get_task(conn, tid).status == "blocked"
        comments = _comments(conn, tid)
        assert len(comments) == 1
        assert "o/r#7 MERGED, awaiting deploy of c0ffee00 (unverifiable" in comments[0]
        assert "will NOT auto-resolve" in comments[0]
    assert oracle.calls == []  # no tree to probe; never asked


def test_stated_deploy_gate_on_a_mapped_repo_uses_the_tree_check(
    kanban_home: Path,
) -> None:
    """The word alone is a premise: no ``~/.hermes`` mention is needed."""
    oracle = _DeployOracle()
    query = _stub({("ANG-Ventures/hermes-home", 605): _merged(_HOME_SHA)})
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, reason="ANG-Ventures/hermes-home#605 merged, not deployed",
        )
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=query, deploy_fn=oracle)
        assert [o.action for o in outcomes] == ["awaiting_deploy"]
        oracle.live.add(("~/.hermes", _HOME_SHA))
        outcomes = prg.reevaluate_pr_gates(conn, query_fn=query, deploy_fn=oracle)
        assert [o.action for o in outcomes] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"


def test_no_deploy_needed_stays_merge_only(kanban_home: Path) -> None:
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason="merge o/r#7 (no deploy needed)")
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged()}),
        )
        assert [o.action for o in outcomes] == ["unblocked"]
        assert kb.get_task(conn, tid).status == "ready"


def test_owner_held_reason_is_never_a_candidate(kanban_home: Path) -> None:
    calls: list = []
    with kb.connect() as conn:
        tid = _blocked_card(
            conn, kind="capability",
            reason="o/r#7 merged. Apollo owns the unblock.",
        )
        outcomes = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged()}, calls=calls),
        )
        assert outcomes == []
        assert calls == []  # no lookup budget spent
        assert kb.get_task(conn, tid).status == "blocked"


def test_t213f5d63_replay_through_dispatch_spawns_nothing(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay t_213f5d63's four blocks through real ``dispatch_once`` ticks.

    #401 is MERGED throughout (as it was from 04:17 PT). Before t_a7287385 the
    first, third-of-kind and fourth blocks were each auto-unblocked by the gate
    and respawned. Now: 0 spawns, 0 gate_auto_resolved, card stays blocked.
    """
    gh_calls: list = []

    def fake_run(argv, **kwargs):
        if argv[:3] == ["gh", "api", "graphql"]:  # batched dispatcher prefetch
            gh_calls.append(argv)
            return _gql_completed(argv, _PCV, {401: {
                "state": "MERGED", "mergedAt": "2026-09-25T11:17:05Z",
                "mergeCommit": {"oid": "822d1dc9" + "0" * 32},
            }})
        if argv[:2] == ["gh", "api"] and argv[2] == f"repos/{_PCV}/pulls/401":
            gh_calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
                "state": "closed", "merged_at": "2026-09-25T11:17:05Z",
                "merge_commit_sha": "822d1dc9" + "0" * 32,
            }), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    monkeypatch.setattr(prg.subprocess, "run", fake_run)
    spawns: list = []
    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="t_213f5d63 replay", body=_T213_BODY,
            assignee="daedalus-opus",
        )
    for reason, kind in _T213_BLOCKS:
        with kb.connect() as conn:
            # Scaffolding: each recorded block was written by a live run. With
            # the fix the card never leaves ``blocked``, so re-create that run
            # by hand (a manual unblock + claim; never a dispatcher spawn).
            # Block 3 repeats block 2's kind, so BLOCK_RECURRENCE_LIMIT escalates
            # it to triage (block_loop_detected), exactly as on the live card.
            status = kb.get_task(conn, tid).status
            if status == "blocked":
                assert kb.unblock_task(conn, tid)
            elif status == "triage":
                ok, _ = kb.triage_resolve_task(
                    conn, tid, to="todo", reason="replay scaffolding",
                )
                assert ok
                kb.recompute_ready(conn)
            assert kb.claim_task(conn, tid)
            assert kb.block_task(
                conn, tid, reason=reason, kind=kind,
                expected_run_id=kb.get_task(conn, tid).current_run_id,
            )
        for _ in range(3):
            with kb.connect() as conn:
                result = kbd.dispatch_once(
                    conn, spawn_fn=lambda *a, **k: spawns.append(a),
                )
                assert tid not in result.gate_auto_resolved
                assert kb.get_task(conn, tid).status in ("blocked", "triage")
    assert spawns == []
    with kb.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM task_events "
            "WHERE task_id = ? AND kind = 'gate_auto_resolved'", (tid,),
        ).fetchone()["c"] == 0
        assert not any(
            c.startswith("gate satisfied") for c in _comments(conn, tid)
        )
        held = [c for c in _comments(conn, tid) if "awaiting deploy" in c]
        # blocks 1 and 4 are deploy-stated. #401 merged before every block and
        # pcv-calls has no mapped deploy tree, so main's history rule (#1016,
        # t_20b94ef5) may classify it as context: held silently OR with one
        # "awaiting deploy" comment. Never more than one; never unblocked.
        assert len(held) <= 1, _comments(conn, tid)
    assert not gh_calls   # no block declares the pull request, so nobody asks about it


def test_prefetch_deploys_stops_at_its_wall_budget(monkeypatch):
    """FleetReview #32: _prefetch_deploys ran deploy_fn sequentially for every
    (tree, sha) with no wall budget. Past the budget the rest are skipped
    (missing = unverified: the locked pass holds the card)."""
    import time as _time

    from hermes_cli import kanban_pr_gate as g

    monkeypatch.setattr(g, "_PREFETCH_DEPLOY_BUDGET_S", 0.05, raising=False)
    calls = []

    def slow_deploy(tree, sha):
        calls.append(sha)
        _time.sleep(0.1)
        return True

    checks = [(g.PrRef("o/r", n), "/tree") for n in range(5)]
    payloads = {("o/r", n): {"state": "MERGED", "mergeCommit": {"oid": f"sha{n}"}}
                for n in range(5)}
    out = g._prefetch_deploys(checks, payloads, slow_deploy)
    assert calls == ["sha0"]
    assert out == {("/tree", "sha0"): True}


def test_prefetch_deploys_starved_refs_go_first_next_tick(monkeypatch):
    """FleetReview on #1416: with the budget spent by the first probe on every
    tick, later refs were never probed. Pairs a tick could not reach are
    probed first on the next tick, so every ref is eventually answered."""
    import time as _time

    from hermes_cli import kanban_pr_gate as g

    monkeypatch.setattr(g, "_PREFETCH_DEPLOY_BUDGET_S", 0.05, raising=False)
    calls = []

    def slow_deploy(tree, sha):
        calls.append(sha)
        _time.sleep(0.1)
        return True

    checks = [(g.PrRef("o/r", n), "/tree") for n in range(3)]
    payloads = {("o/r", n): {"state": "MERGED", "mergeCommit": {"oid": f"sha{n}"}}
                for n in range(3)}
    answered = {}
    for _tick in range(3):
        answered.update(g._prefetch_deploys(checks, payloads, slow_deploy))
    assert calls == ["sha0", "sha1", "sha2"]
    assert set(answered) == {("/tree", f"sha{n}") for n in range(3)}


# ---------------------------------------------------------------------------
# Explicit unblock_when outranks PR refs in the free text (t_47ee55d3)
# ---------------------------------------------------------------------------

# Shape of the t_4111f879 block (2026-12-10 15:25): a ruling wait whose reason
# cites a merged PR as background and names ~/.hermes (which made that PR a
# deploy check, so the history filter let it through).
_RULING_REASON = (
    "Need: choose A or B. The class began on 12-07 with ANG-Ventures/hermes-home#16313.\n"
    "Why: the route fails every tick.\n"
    "How to reply: 'A' or 'B'.\n"
    "  A) The route presents ~/.hermes/kanban/operator-token for one call.\n"
    "unblock_when: ruling:t_4111f879-sendback-A-or-B"
)


def test_ruling_wait_ignores_a_merged_pr_in_the_reason(kanban_home: Path) -> None:
    oracle = _DeployOracle(live={("~/.hermes", _HOME_SHA)})
    calls: list = []
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason=_RULING_REASON)
        outcomes = prg.reevaluate_pr_gates(
            conn,
            query_fn=_stub({("ANG-Ventures/hermes-home", 16313):
                            _merged(_HOME_SHA, at=_BEFORE_ANY_BLOCK)},
                           calls=calls),
            deploy_fn=oracle,
        )
        assert outcomes == []
        assert kb.get_task(conn, tid).status == "blocked"
        assert not any(prg._SATISFIED_PREFIX in c for c in _comments(conn, tid))
    assert calls == []


def test_pr_merged_predicate_unblocks_on_its_merge_only(kanban_home: Path) -> None:
    reason = (
        "merge o/r#8 (o/r#7 is background)\n"
        "unblock_when: pr_merged:o/r#8"
    )
    with kb.connect() as conn:
        tid = _blocked_card(conn, reason=reason)
        held = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _merged(), ("o/r", 8): _open_pr()}),
        )
        assert [(o.action, o.prs) for o in held] == [("held", ("o/r#8",))]
        assert kb.get_task(conn, tid).status == "blocked"
        prg.clear_cache()
        done = prg.reevaluate_pr_gates(
            conn, query_fn=_stub({("o/r", 7): _open_pr(), ("o/r", 8): _merged()}),
        )
        assert [(o.action, o.prs) for o in done] == [("unblocked", ("o/r#8",))]
        assert kb.get_task(conn, tid).status == "ready"
