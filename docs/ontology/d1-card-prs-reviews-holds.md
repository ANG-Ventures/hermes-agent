# Ontology D1: records for a card's PRs, reviews, holds and rulings

Card t_74abf93e, 2026-12-23. Design only, no product code.

- Read at: hermes-agent `fe3fafbf4cc8`, hermes-home `6faed6dee38a`. The audit read `fd3430acb0a7` and `a551e787a57f`.
- `VA` = ANG-Ventures/hermes-agent, `VH` = ANG-Ventures/hermes-home. VH paths are under `scripts/`.
- "14 d" = the 14 days up to 2026-12-23 07:40 PT, read-only from the Studio's default board and `state/` ledgers.
- Line counts are measured function spans (Python `ast`), not estimates. They are the most a deletion slice can remove
  from the named functions. Callers and tests are not counted.

## 1. Result in short

| # | Fault | Holds on main? | Decision |
|---|---|---|---|
| 1 | A card's PR has no record | Yes | Table `card_prs` on the card's board |
| 2 | A review has no record | Yes | Two tables: `review_cycles` (the card's turn-taking) and `pr_verdicts` (a verdict on a PR head) |
| 3 | A PR hold lives in many places | Yes, fewer than reported | Table `pr_holds`, one store on the default board; labels are kept as an input |
| 4 | A ruling is a comment prefix | Yes | Table `decisions` |
| 5 | Approval is bound to a sha | Yes, but its cost is mostly gone | Table `pr_changes`; the carry proof stays and runs once per head |
| 6 | No field for what closes a card | Yes | Table `close_conditions` with three kinds; needs owner decision OD1 |
| 7 | PR dependencies are prose | Yes, low volume | Table `pr_links` for "lands after"; stacking needs owner decision OD2 |

One mechanism serves faults 1 to 6. The comment and the event stay as they are. The kernel parses each once, in the
transaction that inserts it, and writes a typed row. Readers then read rows. No writer has to change its habits on day one.

## 2. Premise check: what already exists

Searched: all 47 board databases by title, open PRs of both repos (7 in VA, 36 in VH), and main.

No card or open PR owns any of the seven faults. These are related:

| What | State | Effect on this design |
|---|---|---|
| `own_prs` in run metadata (`kanban_db.complete_task`, since VA#1352) | Half built, in use. 7,710 of 21,699 runs ended in 14 d carry it | It is the seed of `card_prs`. It is written only at handback, on the run, as strings |
| `state/pr-origin.jsonl` (`gh-shim.py` `pr_origin_record`) | Abandoned half way for cards. 1,202 rows in 14 d, `card` is null on all of them; pool-host workers' rows never reach it. Of 4,191 own PRs handed back in 14 d (all boards), 75 have a row | Not a base for `card_prs`. Keep it for its one real fact, the opening session |
| `state/pr-hold.jsonl` (`lib/pr_hold.py`) | Finished and dominant: about 7,700 `set` rows on 4,266 PRs in 14 d | It is already the hold record. Fault 3 is the other stores, plus JSONL storage |
| VH#19589 and VH#19590 (card t_57c54dbb, running) | Open. They harden that ledger (bad row, fsync) | Land first. H2 replaces the storage after them |
| `obligations` table and module (VA) | Finished. 8,228 rows | Pattern to copy: additive `SCHEMA_SQL`, own module, authority inside the mutator. Not a store for these facts: it records owed decisions, not decisions made |
| `sign_grants` table | Finished, 129 rows | Input to `proof` below |
| `kanban_review_schema.py` v2 record (Themis) | Finished as a validator, still text in a comment | Its enums are reused for `pr_verdicts` |
| `lib/pr_patch_id.py` | Finished, one helper | Reused for `pr_changes.patch_id` |
| `lib/split_lineage.py` | Unarmed, no caller | Unrelated; leave |
| Landing queue ledger (`state/merge-queue-ledger.jsonl`) | Dead: last row 2026-11-13 | One of the "seven hold stores" is a frozen file that `ace_gate.review_hold` still reads |
| Linear backend (cards t_eb9d3edf, t_7cf15b0c and others) | In progress; only `house-voice` uses it | It mirrors cards, comments and links. New tables are not mirrored. See section 3.5 |
| Factory plan (t_acf09a01 done, t_8fa9989f archived) | The plan note says the kanban "stays as the factory's back end for now" | See OD3 |

Sibling designs D2, D3, D4 and D9 run at the same time. Section 12 lists the shared files.

## 3. Shared rules

### 3.1 Where rows live

- A row about a card lives on that card's board: `card_prs`, `review_cycles`, `pr_verdicts`, `decisions`, `close_conditions`.
  It commits with the comment or status change that caused it.
- A row about a PR alone lives on the **default board** database: `pr_holds`, `pr_changes`, `pr_links`. A PR can have
  no card, or cards on two boards.
- No new database file. `kanban-boards-backup.sh` copies `kanban.db` and `kanban/boards/*/kanban.db` only, so a new
  file would have no backup.
- "Which cards own this PR" reads every board by index. Opening all 47 boards with one indexed read each took 0.026 s
  in total. Today's `cards_for_pr` runs `LIKE '%n%'` over five text columns per board.

### 3.2 Who writes

The kernel (VA) is the only writer. Four entry points:

1. `add_comment`: parses verdict, decision, card-hold and close lines from the stored body.
2. `complete_task`, `request_review`, `request_changes`, `assign_task`, `reopen_task`: write `card_prs` and `review_cycles`.
3. CLI verbs under `hermes kanban records ...`, for writers that are not a comment (VH hold tool, webhook consumer).
4. `records rebuild`: recreates rows from comments and runs (section 3.5).

### 3.3 Authority

Each row stores who wrote it and how that was proven. Readers check `proof`, never an author prefix.

`proof` values:

| Value | Meaning | Counts as operator |
|---|---|---|
| `operator` | author passed `kanban_identity.operator_label_proven`, no worker run | yes |
| `grant` | written under a live `sign_grants` row | yes, while the grant is live at read time |
| `worker_run` | written inside a dispatched run (`run_id` set) | no |
| `machine` | the kernel, or an automation author | no |
| `unverified` | an operator label that could not be proven | no |
| `rebuilt` | recreated from text; on a `pr_links` row, from an operator's line | may hold, never permits |
| `rebuilt_worker` | `pr_links` only: recreated from a worker's line | no |
| `imported` | came in through `kanban import` | may hold, never permits |

D2 owns actors. When D2 adds an actor id, `by_actor` becomes a reference to it; `proof` stays.

### 3.4 Switch

`kanban.records.<domain>` in the root `config.yaml`. Domains: `prs`, `reviews`, `holds`, `decisions`, `changes`, `close`, `links`.

| Value | Kernel writes rows | Readers use |
|---|---|---|
| `off` | no | old text path |
| `write` (shipped default) | yes | old text path; readers log a mismatch line |
| `read` | yes | rows |

Setting a domain back from `read` to `write` undoes a reader slice at once. After that domain's deletion slice lands, the
old path is gone and undo means reverting that PR. Deletion slices therefore come last and separately.

Moving a domain to `read` needs a replay, not a waiting period: run old and new readers over the last 14 days of rows
and list every difference. Each reader slice ships that replay as its acceptance.

### 3.5 What happens to the text

- Comments stay. They are what people read, and Linear mirrors them.
- A board rebuilt cold from Linear loses these tables, as it loses runs and events today. `records rebuild` recreates
  rows from comments with `proof='rebuilt'`. A rebuilt approval never lands a PR; it needs a new stamp. A rebuilt hold holds.
- Retention rule R8 moves comments and runs of cards closed more than 14 days ago to `kanban-archive.db`. Record rows
  are not moved: they are what is left once the text goes. This fault has already bitten. `derived-approve-tick.pr_since`
  records a send-back that lost its head when retention moved its comment, and then held every pin PR.
- Expected growth: about 8,600 verdict rows and 17,700 finding decisions per 14 d. H11 prunes `finding` decisions 90 days after
  the PR closes.

## 4. Pinned interface

Slices A0 and H0 add this. Later slices may not rename a field or an enum value.

### 4.1 Tables

```sql
-- On the card's board.
CREATE TABLE IF NOT EXISTS card_prs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    repo        TEXT NOT NULL,      -- canonical 'owner/name', lower case (repo ids are D9's)
    number      INTEGER NOT NULL,
    role        TEXT NOT NULL,      -- 'implements' | 'works_on'
    source      TEXT NOT NULL,      -- 'opened' | 'handback' | 'branch' | 'verb' | 'stamp' | 'rebuilt' | 'imported'
    base_ref    TEXT,               -- base branch the CARD declares; NULL = the repo's landing branch
    run_id      INTEGER,
    created_at  INTEGER NOT NULL,
    ended_at    INTEGER,            -- NULL = the card still has this PR
    end_reason  TEXT                -- 'merged' | 'superseded' | 'abandoned' | 'reassigned' | 'mistake'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_card_prs_open ON card_prs(task_id, repo, number) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_card_prs_impl ON card_prs(repo, number) WHERE role = 'implements' AND ended_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_card_prs_pr ON card_prs(repo, number);

CREATE TABLE IF NOT EXISTS review_cycles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    implementer  TEXT,              -- who gets the card back; NULL = unknown, a send-back must name one
    reviewer     TEXT,              -- current reviewer; a hand-over updates it and writes an event
    opened_at    INTEGER NOT NULL,
    open_event   INTEGER,           -- task_events.id
    closed_at    INTEGER,
    close_event  INTEGER,
    outcome      TEXT               -- NULL while open | 'approved' | 'changes_requested' | 'withdrawn'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_review_cycles_open ON review_cycles(task_id) WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS pr_verdicts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    cycle_id     INTEGER,
    repo         TEXT,              -- NULL with number NULL = applies to every PR of the card
    number       INTEGER,
    head_sha     TEXT,              -- 40 hex; NULL = no head named (holds, never permits)
    base_sha     TEXT,
    verdict      TEXT NOT NULL,     -- 'approve' | 'changes_requested' | 'no_verdict'
    kind         TEXT NOT NULL,     -- 'operator' | 'derived' | 'owner' | 'auto_revert' | 'verifier' | 'review'
    by_actor     TEXT NOT NULL,
    proof        TEXT NOT NULL,     -- section 3.3
    read_event   INTEGER,           -- newest task_events.id the writer had read (sendback_read.horizon_event_id)
    override_why TEXT,              -- over_sendback reason
    record       TEXT NOT NULL,     -- the review_coverage JSON as posted
    comment_id   INTEGER,
    event_id     INTEGER,
    grant_id     TEXT,
    run_id       INTEGER,
    created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pr_verdicts_pr ON pr_verdicts(repo, number, id);
CREATE INDEX IF NOT EXISTS idx_pr_verdicts_task ON pr_verdicts(task_id, id);

CREATE TABLE IF NOT EXISTS decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,      -- section 4.2
    subject     TEXT NOT NULL,      -- section 4.2
    value       TEXT NOT NULL,      -- section 4.2
    target      TEXT,               -- the sha for 'fixed', the card id for 'deferred'
    reason      TEXT,
    repo        TEXT,
    number      INTEGER,
    head_sha    TEXT,
    by_actor    TEXT NOT NULL,
    proof       TEXT NOT NULL,
    source_msg  TEXT,               -- Discord message id the ruling cites
    comment_id  INTEGER,
    grant_id    TEXT,
    run_id      INTEGER,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_task ON decisions(task_id, kind, subject, id);
CREATE INDEX IF NOT EXISTS idx_decisions_pr ON decisions(repo, number, kind, subject, id);

CREATE TABLE IF NOT EXISTS close_conditions (
    task_id     TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,      -- 'merge' | 'manual' | 'evidence'
    detail      TEXT,               -- for 'evidence': the one observation that proves it
    state       TEXT NOT NULL,      -- 'open' | 'met' | 'waived'
    evidence    TEXT,               -- required when state is 'met' and kind is 'evidence'
    set_by      TEXT NOT NULL,
    proof       TEXT NOT NULL,
    set_at      INTEGER NOT NULL,
    settled_by  TEXT,
    settled_at  INTEGER,
    comment_id  INTEGER
);

-- On the default board only.
CREATE TABLE IF NOT EXISTS pr_holds (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo         TEXT,              -- a PR hold sets repo and number
    number       INTEGER,
    task_id      TEXT,              -- a card hold sets task_id: every PR of that card
    blocks       TEXT NOT NULL,     -- 'all' | 'derived' (only pipeline and derived approvals)
    cause        TEXT NOT NULL,     -- 'operator' | 'operator_read' | 'worker_draft' | 'label'
    reason       TEXT NOT NULL,
    set_by       TEXT NOT NULL,
    set_proof    TEXT NOT NULL,
    set_at       INTEGER NOT NULL,
    reads        TEXT,              -- JSON list of read files whose LAND verdict lifts it (pr_hold --read)
    lifted_at    INTEGER,
    lifted_by    TEXT,
    lifted_head  TEXT,              -- a lift is for this head only; NULL = every head
    lift_reason  TEXT,
    CHECK ((repo IS NOT NULL AND number IS NOT NULL) OR task_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_pr_holds_pr ON pr_holds(repo, number, id);
CREATE INDEX IF NOT EXISTS idx_pr_holds_task ON pr_holds(task_id, id);

CREATE TABLE IF NOT EXISTS pr_changes (
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    head_sha    TEXT NOT NULL,
    base_ref    TEXT NOT NULL,
    merge_base  TEXT NOT NULL,
    change_id   TEXT NOT NULL,      -- '<repo>#<number>:<head first seen with this change>'
    patch_id    TEXT,               -- lib/pr_patch_id
    proof       TEXT NOT NULL,      -- 'first' | 'merge_only' | 'retarget' | 'same_change' | 'generated' | 'new'
    from_head   TEXT,               -- the head it was proven equal to
    computed_at INTEGER NOT NULL,
    PRIMARY KEY (repo, number, head_sha)
);

CREATE TABLE IF NOT EXISTS pr_links (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL,      -- 'lands_after' | 'superseded_by' ('stacked_on' only if OD2 = B)
    to_repo     TEXT NOT NULL,
    to_number   INTEGER NOT NULL,
    to_head     TEXT,
    set_by      TEXT NOT NULL,
    proof       TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    ended_at    INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pr_links_open
    ON pr_links(repo, number, kind, to_repo, to_number) WHERE ended_at IS NULL;
```

The unique index on `implements` works per board. A second card on the same board that claims the PR gets `works_on` and an
event `card_pr_conflict`. Across boards the reader reports the conflict (section 4.3).

### 4.2 Decision kinds

| `kind` | `subject` | `value` | Today's text |
|---|---|---|---|
| `finding` | finding key (D9's finding id later) | `fixed`, `not_a_bug`, `false`, `by_design`, `deferred`, `accepted`, `real`, `reopened` | `prism-verdict: <key> ...` |
| `finding_scope` | `pr` or `<path>::<function>` | `out_of_scope` | `prism-scope:`, `prism-ruling:` |
| `round_cap` | `card` | `lifted` | `OPERATOR OVERRIDE: round cap` |
| `model_route` | `flagship` or a model id | `allowed` | `flagship override:`, `model force:` |
| `ruling` | the block's event id, or `card` | `answered` | `RULED`, `ANSWERED`, `RULING` |
| `waiver` | gate or step id | `waived` | `fixes-main-red:`, `ungraded-run:`, `never-run-list-add:` |

The newest row for `(kind, subject)` wins; `reopened` withdraws everything before it. D1 adds the `waiver` kind; D4 converts its readers,
because CI reads the PR body and cannot read a board.

### 4.3 Read functions

VA: `hermes_cli/kanban_records.py`. VH: `scripts/lib/card_records.py`, same names and results, opened through
`sqlite_ro.connect_ro(..., allow_stale=False)` and `kanban_board_resolve.board_dbs(strict=True)`.

```python
class RecordsUnreadable(Exception): ...          # locked, corrupt, a board that cannot be opened
class RecordsAbsent(RecordsUnreadable): ...      # the table does not exist on this board yet

def mode(domain: str) -> str: ...                             # 'off' | 'write' | 'read'; bad config -> 'write'
def prs_for_card(task_id, *, open_only=True) -> list[CardPr]: ...
def cards_for_pr(repo, number, *, open_only=True) -> list[CardPr]: ...
def implementer_card(repo, number) -> CardPr | None: ...      # raises AmbiguousOwner(cards) for two boards
def open_cycle(task_id) -> ReviewCycle | None: ...
def last_cycle(task_id) -> ReviewCycle | None: ...
def verdicts(repo, number, *, task_ids=()) -> list[Verdict]: ...   # newest first, card-wide rows included
def active_holds(repo, number, head, *, approval_kind) -> list[Hold]: ...
def decision(task_id, kind, subject, *, proofs) -> Decision | None: ...   # a row with another proof neither answers nor withdraws;
                                                                          # round_cap: also check that `reason` is the bare line
def decisions(*, repo=None, number=None, task_id=None, kind=None) -> list[Decision]: ...
def change_of(repo, number, head) -> Change | None: ...
def close_condition(task_id) -> CloseCondition | None: ...
def links(repo, number, *, kind=None) -> list[PrLink]: ...
```

Row types are frozen dataclasses with exactly the column names above, plus `board` (slug).

What a failed read returns:

- It raises. It never returns an empty list. An empty list means every board was read and nothing matched.
- Merge gates treat `RecordsUnreadable` as held. This is today's rule for an unreadable hold ledger or board.
- Reports (session overview, digests) print `unreadable` and go on.
- `RecordsAbsent` in mode `write`: use the old path. In mode `read`: same as unreadable.
- `change_of` returning `None` means the head has not been judged. Callers treat it as a new change: approval does not carry.

## 5. Fault 1: a card's PR

**Recount.** `own_prs|auto_routed_open_prs|...` in `kanban_db.py` and `kanban_db_dispatch.py`: 37 lines, as reported.
VH non-test files that use `pr_refs` or `CARD_ID_RE`: 41 (audit 39). Every named site exists.

**Size of the problem.** 4,113 PRs have an own-PR entry from runs ended in 14 d; 83 of them are claimed by more than one card. 460 of 3,487 cards have
more than one PR. 28 of 6,587 approval records sit on a card that is not a recorded owner of the PR. For 1,685 (26%) the PR has no
recorded owner in that window. So a handback-only writer is not enough.

**Record.** `card_prs`.

**Writers.** The kernel, at four moments:
- PR opened: `gh-webhook-consumer.py` calls `hermes kanban records pr-opened <repo> <n> --head-ref <ref>`. The verb reads the
  card id at the start of the branch's last segment, once. Pool-host workers are covered because GitHub sends the event.
- Handback: `complete_task` writes the PRs that today go into `own_prs`.
- Approval comment that names a PR with no row: `works_on`, source `stamp`.
- Verb `records pr-link <card> <pr> --role ... [--base ...]`, for corrections and a declared base.

**Mentions are not stored.** A PR named in prose is not a relation. No row means "not this card's PR".

**Readers to convert.**
- VA: `kanban_db.py`, `kanban_db_dispatch.py`, `kanban_open_pr.py`, `kanban_pr_owner.py`, `kanban_sign_grants.py`,
  `kanban_after_merge.py`, `kanban_superseded_open.py`, `kanban_session_closeout.py`, `kanban_pr_freshness.py`,
  `gateway/kanban_close_gate.py`.
- VH: `lib/pr_refs.py`, `lib/line_owner.py`, `session-overview.py`, `changes_hold.py`, `hold-prs-by-card.py`,
  `kanban_stranded_done.py`, `lib/merge_policy.py`, `lib/land_on_approve.py`, `kanban-review-merge-pass.py`,
  `prism-findings-route.py`, `prism_soft_gate.py`. Converting inside `pr_refs.card_prs` and `pr_refs.pr_card` converts most
  callers without touching them.

**Deletable.** VA 336 lines: `kanban_db.py` 68, `kanban_open_pr.py` 96, `kanban_pr_owner.py` 67, `kanban_db_dispatch.py` 65, `kanban_sign_grants.py` 40.
VH 764 lines: `prism-findings-route.py` 255, `lib/pr_refs.py` 154, `changes_hold.py` 119, `session-overview.py` 60, `lib/line_owner.py` 59,
`prism_soft_gate.py` 57, `lib/merge_policy.py` 33, `lib/land_on_approve.py` 19, `kanban-review-merge-pass.py` 8.

**Order.** A0, A1, H1 (writers). A6 (backfill open cards from `own_prs`). H0, then A7, A8, H3, H5 (readers). A11, H12 (deletion).

**Switch.** `kanban.records.prs`.

**Must stay.**
- `kanban_survivor._verified_explicit`: proves that a named PR really holds the workspace's work before the workspace is deleted.
- The live GitHub state check (`open_pr_refs`, `query_pr_state`): the row says whose PR it is, never whether it is merged.
- `land_on_approve.independence_refusal`: the author may not approve his own PR.
- The branch-name read itself, but only inside `records pr-opened`.

## 6. Fault 2: a review

The audit merged two things. The card's turn-taking (who built it, who reviews now) and a verdict on a PR head have different keys,
lifetimes and readers, so they get two tables.

**Recount.** `source_status|resume_status|retry_status`: 110 lines, as reported. VH files with `review_coverage:`: 33, as reported.

**Size of the problem, 14 d.**
- 10,609 `review_requested` events. 3,634 (34%) are hand-overs inside one review and 561 were made up by the repair trigger.
- 2,493 `changes_requested` events: 2,413 carry a head, none carries a PR.
- 8,573 comments contain a verdict record; 5 of them do not parse.

**Records.** `review_cycles`, `pr_verdicts`.

**Writers.**
- `review_cycles`: `request_review` opens; `assign_task` during review updates `reviewer`; `request_changes`, `complete_task`, `block_task` and
  `reopen_task` close or reopen. The review-entry trigger opens a cycle with `implementer` NULL instead of guessing.
- `pr_verdicts`: `add_comment` for a `review_coverage:` line; `request_changes` for the send-back, with the PR filled in when the card has
  exactly one open `implements` row.

`tasks.assignee` keeps meaning "who acts now". D3 owns `task_runs`; this design needs `task_runs.role` (`implement` or `review`) from D3 to delete
`_retry_status_for_run`. Until D3 ships it, that function stays.

**Readers to convert.**
- VA: `kanban_db.py` (36 lines use the provenance helpers), `kanban_db_dispatch.py`, `kanban_lifecycle_guards.py`,
  `kanban_lifecycle_repair.py`, `kanban_continuation.py`, `kanban_priority_door.py`, `kanban_placement_failfast.py`, `kanban_handback_new_head.py`,
  `gateway/kanban_boomerang_wake.py`, `plugins/kanban/dashboard/plugin_api.py`.
- VH: `review_of_record.py`, `lib/review_records.py`, `lib/operator_verdict.py`, `changes_hold.py`, `lib/land_on_approve.py`,
  `derived-approve-tick.py`, `lib/merge_policy.py`, `ci_review_label.py`, `kanban-review-merge-pass.py`, `sdlc_phases.py`, `sdlc-revert-rate.py`, `review_honesty.py`.

**Deletable.** VA 183 lines: `kanban_db.py` 157, `kanban_lifecycle_repair.py` 26. VH 437 lines: `derived-approve-tick.py` 123,
`lib/land_on_approve.py` 81, `lib/operator_verdict.py` 64, `review_of_record.py` 54, `lib/operator_identity.py` 42, `changes_hold.py` 32,
`lib/review_records.py` 23, `lib/merge_policy.py` 18.

**Order.** A0, A2 (write). A6 (cycles for cards now in review). A9, H4, H6 (readers). A11, H12 (deletion).
Approvals are not backfilled: keep the domain in `write` until every open approved PR has a real row.

**Switch.** `kanban.records.reviews`.

**Must stay.**
- `merge_policy.operator_approve`'s authority rules: approver list, kill switches, "derived needs the exact head", re-check of a derived stamp's evidence.
  They move from parsed comments to rows, but none is dropped.
- The one-writer rule for operator approvals (`OPERATOR_APPROVE_WRITER`, `check_approve_stamp`).
- `operator_approve.sendback_recheck`: closes a real race. With rows it is one query on `read_event`.
- A prose "CHANGES REQUESTED" by an operator still holds. The kernel writes it as a verdict with no head. The parse moves to the write edge, and the rule stays.

## 7. Fault 3: a hold

**Recount.** The audit counted seven stores. On main:

| Store | Verdict |
|---|---|
| `state/pr-hold.jsonl` | The real record. Becomes `pr_holds` |
| `hold` / `do-not-merge` label | Live: 34 open PRs carry `hold` in the two repos, none carries `do-not-merge` |
| `merge-hold:` comment on a card | Live: 567 in 14 d. Holds only derived approvals. Becomes a card hold with `blocks='derived'` |
| `hold` field on an approval record | Live: 61 in 14 d. Becomes a PR hold |
| `operator-read: required` in the card text | Live: 3,707 of 6,711 new cards. An instruction to set a hold, not a hold |
| `ace-gated` label | Live but on no open PR in the two repos. Stays (below) |
| `review-hold` row in the landing queue ledger | **Dead.** The file has not been written since 2026-11-13. Delete the reader |
| `deadman: hold <ISO>` comment | **Not a PR hold.** It delays a send-back for a red; it never stops a merge. Moves to D2's "waiting on" |

About 60% of ledger holds (4,810 of 8,041 `set` rows since 9 Dec) have a reason that says the operator reads the PR first.

**Record.** `pr_holds`, default board only: one place, one read.

**Writers.** `hermes kanban records hold set|lift`. `lib/pr_hold.py` keeps its command line and calls the verb. The kernel writes the row
for a `merge-hold:` line and for an approval that carries `hold`. Workers may set a hold; only `operator` or a live `grant` may lift one.
A card hold is lifted by `merge-hold: release` alone on its line; the reason goes on the next line. The comment write refuses an
operator's line with more text after `release`, because it would be stored as a new hold.

**Rule for "is it held at this head".** Held if any row matches the PR (or a card that has the PR), has `blocks='all'` or
matches the approval kind, and is not lifted, or was lifted for a different head.

**Readers to convert.** `lib/pr_hold.py` (`held`, `active`, `open_sets`), `lib/land_on_approve.py`, `derived-approve-tick.py`, `lib/operator_read.py`,
`hold-prs-by-card.py`, `hold-ready-page.py`, `lib/operator_hold_gate.py`, `ace_gate.py`, `operator-land.py`. Callers of `pr_hold.held()` need no change:
the function keeps its signature.

**Deletable.** 280 lines in VH: `lib/pr_hold.py` 124 (file scanning, torn-line repair), `lib/land_on_approve.py` 80, `ace_gate.py` 48,
`lib/operator_read.py` 28. The audit's 1,400 counted whole modules.

**Order.** VH#19589 and VH#19590 land. A0, A4 (table, verb). H2 (dual write, import of the current holds, `held()` reads both and holds if either holds).
H4 (lander readers). H12 (deletion, ledger frozen).

**Switch.** `kanban.records.holds`. In `write`, the ledger decides. In `read`, the table decides.

**Must stay.**
- The label read just before the merge (`pre_put_hold`). A person with only a phone can add a label. See OD4.
- `ace_gate.owner_hold`: checks in GitHub's event log that the owner himself set `ace-gated`.
- Reading the hold last, right before the merge call. PR 15571 merged 38 s after a hold was set because the read came early.
- A lift is bound to one head.

## 8. Fault 4: a ruling

**Recount.** `verdict_comment_by_operator|comment_can_hold` in VH: 27 files, as reported. `prism-scope:` has 0 uses in 14 d and `prism-ruling:` 2.

**Size of the problem, 14 d.**
- 7,507 comments contain `prism-verdict:`.
- 403 comments contain `OPERATOR OVERRIDE: round cap`. 20 state it at the start of a line. 352 are the bot's own "round cap reached"
  notice, which quotes the phrase to explain it. This is the cost of the shape: a text search finds mostly quotations.
- 14 cards carry `flagship override:` and 1 carries `model force:`.

**Record.** `decisions`.

**Writers.** `add_comment`, with one grammar in `kanban_records_decisions.py`: the line must start with the token, and a line in a code
block does not count. A send-back's reason goes through the same grammar in `request_changes`. `authorize_flagship` and the model-force path write rows directly.

A worker's `fixed` or `by_design` is stored with `proof='worker_run'`. The rule "a P0 needs an operator" stays in the reader.

**Readers to convert.**
- VA: `kanban_db.py`, `kanban_db_dispatch.py`, `kanban_worker_policy.py`, `kanban_worker_route.py`, `model_policy.py`.
- VH: `prism_soft_gate.py`, `prism_ruling.py`, `prism-findings-route.py`, `lib/round_cap_override.py`, `lib/review_rounds.py`, `prism-addressal.py`,
  `lib/card_probe.py`, `kanban-review-merge-pass.py`.

**Deletable.** VA 221 lines: `kanban_db.py` 169, `kanban_worker_policy.py` 52. VH 262 lines: `prism_soft_gate.py` 182,
`prism-findings-route.py` 45, `lib/round_cap_override.py` 35.

**Order.** A0, A3 (write). A10, H7 (readers). A11, H13 (deletion).

**Switch.** `kanban.records.decisions`.

**Must stay.**
- Verdict lines written on the GitHub PR (`pr_texts` in `_answer_stream`). They do not pass through the board. H7 keeps that input.
- Author proof (`operator_label_proven`), and the refusal to let a worker write an operator's decision.
- `kanban_ruling_citation` and the "older message id" check: a ruling must cite a real message, and an older one may not overrule a newer one.
  `_check_ruling_precedence` loses its comment parsing and becomes a comparison on `source_msg`; the rule itself stays.
- PR-body waivers that CI reads: CI has no board access. D4 owns them.

## 9. Fault 5: approval and the change

**Recount.** `merge_only|patchCarry|same_change` in `prism_soft_gate.py`: 40 lines (audit "about 15"). In `main_train.py`, 26 `carried_from` lines mean something else, as reported.

**Size of the problem, 14 d.** 6,566 approvals on 5,427 PRs. 104 PRs (1.9%) were approved at a second head, 112 extra approvals in
all. The incident the audit cites (six re-stamps in 17 h on VH#4509) is what `approve_carry` fixed. What remains is that several places prove the
same thing separately: approval (`carry_to`), fold (`fold_carry`), send-back rounds (`sendback._carried`), Prism (three proofs in `prism_soft_gate.py`).

**Record.** `pr_changes`: one row per head, naming the change it contains.

**Writer.** A new `lib/pr_change.py` in VH, run on the webhook's `synchronize` event, and by the lander when a head has no row. It runs the existing
proofs in order (`approve_carry.carry`, `retarget_carry`, `same_change_carry`, `generated_identity_on`) against earlier heads. Equal: the same `change_id`.
Not proven: a new one. It stores the result through `hermes kanban records change-set`, which takes a row only with the operator's proof
(the first row of a head is final).

**What readers then ask.** "Is there an approval whose head has the same `change_id` as this head?" Exact-head rules (derived, verifier and owner stamps) still compare the sha.

**Readers to convert.** `lib/merge_policy.py`, `lib/land_on_approve.py`, `lib/merge_gate.py`, `lib/land_evaluator.py`, `lib/sendback.py`,
`kanban-review-merge-pass.py`, `review_of_record.py`, `prism_soft_gate.py`, `lib/round_cap_override.py`, `fr-auto-enqueue.py`.

**Deletable.** 436 lines: `prism_soft_gate.py` 215, `lib/merge_policy.py` 74, `lib/land_on_approve.py` 42, `kanban-review-merge-pass.py` 33,
`lib/merge_gate.py` 31, `lib/sendback.py` 22, `lib/land_evaluator.py` 13, `review_of_record.py` 6.

**Order.** Last of the seven, because it saves the least. A4 (table), H8 (writer), H9 (landing readers), H10 (Prism readers), H12 and H13 (deletion).

**Switch.** `kanban.records.changes`.

**Must stay.**
- `lib/approve_carry.py` whole (1,181 lines). It proves that nobody slipped a change in under an old approval. The audit counted it as workaround weight; it is the boundary.
- The base-aware part of that proof. An identical patch on a changed base can behave differently.
- Prism's own signed `patchCarry` records. The router writes them; D9 owns them.

## 10. Fault 6: what closes a card

**Recount.** The audit's figure "108 of 109 stamps carried no release" is out of date. 4,983 of 6,566 approval records in 14 d carry `release`.

**Size of the problem.** Close lines in comments:

| Gate | 14 d | Archive, last 90 d |
|---|---|---|
| `merged` | 5,969 | 13,866 |
| `manual` | 61 | 603 |
| `pr-merged <PR>` | 0 | 1,367, none in December |
| `deployed` | 0 | 7, none after October |
| `cron-ok`, `alerts-quiet`, `file-exists`, `portal` | 0 | 0 |
| anything else (cron id, date, malformed) | 1 | 102 |

So 99% of the lines say the default, and most of the predicate language has no users. 1,596 of 6,711 new cards (24%) also have a "Done when" line in the body that no
code can check. 52 comments in 14 d claim `GATE-PROVEN`.

**Record.** `close_conditions`. No row means the default, which OD1 decides.

**Writers.** Card create (`--close-when merge|manual|"evidence: <observation>"`), the approval comment's close line, and `records close set|met|waive`. For an `evidence`
condition a worker may offer evidence; only an operator or the closer's own check may set `met`.

"Landed" as a state of the card belongs to D2. This design needs only that D2 exposes whether the card's `implements` PRs are all merged.

**Readers to convert.** `lib/close_on.py`, `close_contract.py`, `lib/closer_holds.py`, `lib/operator_approve.py`, `lib/merge_policy.py` (`stamp_decision`),
`kanban-review-merge-pass.py`, `lib/review_deadman_core.py`, `review-dwell-digest.py`, `review-backlog-reconcile.py`, `mq-review-card-closer.sh`, `factory-pr-cards.py`;
VA `kanban_close_on_guard.py`, `kanban_session_closeout.py`, `gateway/kanban_close_gate.py`.

**Deletable.** 935 lines in VH: `lib/close_on.py` 609, `kanban-review-merge-pass.py` 141, `close_contract.py` 129, `lib/operator_approve.py` 38, `lib/merge_policy.py` 18.
This assumes OD1 option A or B.

**Order.** A0, A5 (write). OD1. H14 (readers). H15 (deletion).

**Switch.** `kanban.records.close`.

**Must stay.** Only an operator may release a condition. An unreadable board never closes a card. The merge is read from GitHub, not from the record.

## 11. Fault 7: dependencies and base

**Size of the problem.** Of 3,188 PRs opened in 14 d in the two main repos, 3 have a base other than `main` (3 of 2,742 in VH, 0 of 446 in VA).
A stacked child may also be opened against `main` with the parent named only on the card; 19 comments in 14 d do that. In the same 14 d the merge pass wrote 29 "depends on unmerged" holds, 1 stacked hold and no restack or retarget comment. The 90-day archive has 46 restacks,
54 refused restacks and 737 dependency holds. "Land after" is in use; stacking has almost stopped.

**Record.** `pr_links` with `lands_after` and `superseded_by`. The intended base is `card_prs.base_ref`.

**Writers.** `records pr-link` (base) and `records lands-after <pr> <pr>`; the kernel for a `stacked-on:` or `lands-after:` line that starts a comment line by the
implementer or an operator. The line workers write, `stacked-on: <repo>#<parent>@<sha> <note>`, is about the card's PRs in the parent's repo. A number
without a repo is about the one repo the card had PRs in when the line was written, or first got one in. With more than one it makes no link and ends none.
The line is often posted before the PR exists, so a card's earlier lines are read again when it is given a PR. That gives no live link to a parent GitHub
reports closed unmerged. A parent can still close later: a reader asks GitHub for the parent of each live link. Merged: met. Open, unanswered or
closed unmerged: the PR waits, and for a closed parent the reader reports it, since the branch may hold the parent's commits. `records link-end <pr> <pr>` ends one
link by hand: an operator any, the PR's implementing run one that only a worker declared. A line without its child is about the one PR the card had then, or,
when that one left the card without a merge, the one the card had then or got next; once that PR has merged, no later one takes up its wait. A `stacked-on:` line also counts for PRs the card gets later, until each PR it
was about has merged; for a PR that left the card without a merge, the next one it got counts. Prose such as "depends on #12" in a handoff stops being a dependency. The handback refuses such prose
in a PR body and names the verb, so a dependency is not lost silently.

**Readers to convert.** `kanban-review-merge-pass.py`, `lib/landable.py`, `restack-onto-main.py`.

**Deletable.** 228 lines: `kanban-review-merge-pass.py` 156, `lib/landable.py` 72. If OD2 picks A, also `restack-onto-main.py` (522) and the restack block at
`kanban-review-merge-pass.py:3239-3763` (about 520, which includes some of the 156).

**Order.** A4 (table), OD2, H16.

**Switch.** `kanban.records.links`.

**Must stay.** The hold on a PR whose parent is not merged, read from GitHub. The check that a card's declared base came from the card or an operator, not from the
worker's own PR body (t_ed802c19).

## 12. Shared files with the sibling designs

These files are in more than one design. The operator should run one slice at a time per file across D1, D2, D3, D4 and D9.

| File | D1 slices | Also wanted by |
|---|---|---|
| VA `hermes_cli/kanban_db.py` | A0, A8, A9, A10, A11 | D2, D3 |
| VA `hermes_cli/kanban_db_dispatch.py` | A8, A9, A10, A11 | D2, D3 |
| VH `kanban-review-merge-pass.py` | H9, H12, H14, H15, H16 | D4 |
| VH `lib/land_on_approve.py`, `lib/merge_policy.py` | H4, H6, H9, H12, H14, H15 | D4 |
| VH `derived-approve-tick.py` | H4, H6, H12 | D4 |
| VH `prism_soft_gate.py`, `prism-findings-route.py` | H5, H7, H10, H13 | D9 |

Fields needed from siblings: `task_runs.role` (D3), the actor id (D2), "landed" and "waiting on" on the card (D2), the finding id (D9), the repo id (D9).
None blocks the first wave.

A0 puts every kernel hook call into `kanban_db.py` at once, with stub bodies in new modules. A1 to A5 then fill in one new file each and can run in parallel.

## 13. Decisions for the owner

**OD1. What closes a card that says nothing?**
Problem: 5,969 of 6,030 close lines in 14 d (99%) say `merged`, so the line is typed about 6,000 times to state the default. A card without it stays open until someone writes it.
- A. A card closes when its PRs merge, unless it carries a `manual` or `evidence` condition. Catch: a card whose author forgot to state a later check closes too early. That happened on 43 cards in 48 h in October.
- B. As A, but card creation is refused when the body has a "Done when" line and no `--close-when`. Catch: about 1,600 creates per 14 d need one more flag, and minting scripts must be updated first.
- C. Keep today's rule and store it in the record. Catch: the 6,000 lines stay, and about 600 lines of predicate code stay with no users.

Recommendation: B. It removes the lines and keeps the October fault from coming back.

**OD2. Do we keep automatic stacking of PRs?**
Problem: in 14 d, 3 of 3,188 PRs used a base other than main, 19 comments recorded a stacked parent, and the restack step ran 0 times. It costs about 1,040 lines, some of which force-push worker branches.
- A. Remove restacking. Keep "land after". Catch: a stacked child has to be rebuilt by hand after its parent lands (about 15 minutes each in October).
- B. Keep it and give it a record (`stacked_on`). Catch: a typed record for something used about 20 times in 14 d.
- C. Leave it as it is. Catch: the prose parsing for bases and stacks stays.

Recommendation: A. If the build wave from these ten designs is meant to use stacks, choose C until it ends and then A.

**OD3. Do we build these tables in the kanban while it is being moved?**
Problem: 47 boards, one of them on Linear now, and a plan to replace the kanban. The board still took 6,710 new cards in 14 d.
- A. Build in the kanban database, behind the read functions in section 4.3. Catch: a board rebuilt from Linear loses the rows, and they are rebuilt from comments with less authority.
- B. Build a separate store that both kanban and factory use. Catch: a row no longer commits together with the comment or status change that caused it, and the store needs its own backup and fail-over.
- C. Wait for the move. Catch: the seven faults stay for as long as that takes. No end date is recorded.

Recommendation: A. Readers call functions, not tables, so a later store changes two files. The order to fix the faults already points here, so the slices assume A.

**OD4. What may a `hold` label do when nobody recorded a hold?**
Problem: 34 open PRs in the two repos carry the label. Anyone with write access can add or remove one, and GitHub does not ask for a reason.
- A. A label always holds. Removing it releases nothing that is recorded. Catch: a hold with no reason can still appear, as today.
- B. A label is only a display of the record. Catch: you can no longer stop a merge from your phone with the plain `hold` label; only `ace-gated` would work.
- C. As A, and the webhook turns a hand-set label into a record that names who set it. Catch: one more writer, and the record arrives a few seconds after the label.

Recommendation: C. The hold works at once through the label, and the record then says whose it is.

## 14. Risks

1. **A row and its comment disagree.** A parser fault at the write edge would give every reader the same wrong answer, where today each reader errs on its own.
   Guard: `write` mode with a mismatch log, and a 14-day replay in every reader slice before the switch.
2. **Five kernel slices in one 25,503-line file** that D2 and D3 also change. Guard: A0 carries all hooks, and the later slices are a strict chain. This chain, not the amount of code, sets the length of the wave.
3. **An approval gate reads a table that a board does not have yet.** Tables appear when a board is next opened by new code. Guard: `RecordsAbsent` holds in `read` mode, and H0 ships a check that lists boards without the tables.

## 15. Where the audit was wrong or out of date

| Report | Claim | Now |
|---|---|---|
| Lane 3, issue 3 | Seven stores for a PR hold | One is dead since 2026-11-13 (`review-hold` rows). `deadman: hold` is not a PR hold |
| Lane 3, issue 3 | "about 10 more call sites" | The same grep gives 38 lines over the 24 lander files I read |
| Lane 3, issue 4 | Re-stamps after merges from main | Fixed by `approve_carry`: 1.9% of approved PRs needed a second approval in 14 d |
| Lane 3, issue 4; lane 4, issue 5 | `approve_carry.py` counted as workaround weight (1,181 lines) | It is the trust check and stays |
| Lane 3, issue 6 | 108 of 109 stamps carried no release | 4,983 of 6,566 carry one |
| Lane 3, issue 7 | About 700 lines for stacks and dependencies, no usage given | 3 of 3,188 PRs have another base, 19 comments name a stacked parent; no restack in 14 d |
| Lane 1, issue 3 and lane 3, issue 2 | A review is one missing table | Two concepts with different keys |
| Lane 4, issue 5 | "about 15 references" | 40 |
| Lane 7, issue 6 | About 25 more copies of the subject regex | 30 in `scripts` and `hooks` (D4 owns this one) |
| Lane 7, issue 6 | `pr_origin_record` is a "partial fix" | Its `card` field is null on all 1,202 rows of 14 d |
| All | Weights | Measured deletable lines are lower: fault 1 1,100, fault 2 620, fault 3 280, fault 4 483, fault 5 436, fault 6 935, fault 7 228 |

Site line numbers in `lib/operator_approve.py` and `lib/close_on.py` moved by 5 to 30 lines. No named function that I checked is gone.

## 16. Not reached

- Lane 9 was not attached to this card. I read only its issue 9, from card t_72b137d0.
- The bodies of `complete_task`, `request_changes`, `kanban_survivor.py` and `prism-findings-route.py` were read only around the named sites.
- PR bases were counted in hermes-home and hermes-agent only; the organisation opened about 6,100 PRs in the same window.
- I did not run any reader against rows; the replay belongs to the reader slices.
- Whether every board owner's tooling outside these two repos reads `review_coverage:` text was not checked.

## 17. Carve table

Tab separated. Sizes: S under 300 changed lines, M under 800, L more. Paths in VH are under `scripts/`. New files are marked `+`.
"Owner decision" = yes means the slice waits for the named decision in section 13. Checked by script: two slices share a file only when one depends on the other.

Not listed as owned: the existing test of an owned module (it moves with the module), and generated lists such as the selection-edge and
always-review files (rerun the generator after a rebase).

```tsv
slice	title	repo	owned files	depends on	red on main, green after	size	owner decision
A0	Skeleton: all tables, read API, modes, kernel hook calls with stub writers, CLI group	hermes-agent	+hermes_cli/kanban_records.py, +hermes_cli/kanban_records_prs.py, +hermes_cli/kanban_records_reviews.py, +hermes_cli/kanban_records_decisions.py, +hermes_cli/kanban_records_pr_state.py, +hermes_cli/kanban_records_close.py, hermes_cli/kanban_db.py, hermes_cli/kanban_parser.py, hermes_cli/kanban.py, hermes_cli/config_defaults.py, scripts/kanban_board_access_exceptions.json, +tests/hermes_cli/test_kanban_records_schema.py	-	test_kanban_records_schema: a new and an upgraded board have the 8 tables with the pinned columns; a missing table raises RecordsAbsent, never []	M	no
A1	Write card_prs at PR opened, handback and stamp; pr-opened and pr-link verbs	hermes-agent	hermes_cli/kanban_records_prs.py, +tests/hermes_cli/test_kanban_records_prs.py	A0	test_kanban_records_prs: a handback with an own PR and a prose mention writes one implements row and none for the mention; a second claimant gets works_on	M	no
A2	Write review_cycles and pr_verdicts	hermes-agent	hermes_cli/kanban_records_reviews.py, +tests/hermes_cli/test_kanban_records_reviews.py	A0	test_kanban_records_reviews: review, hand-over, send-back leaves one closed cycle with the original implementer; a quoted APPROVE writes no verdict	M	no
A3	Write decisions from one line grammar; flagship and model-force rows	hermes-agent	hermes_cli/kanban_records_decisions.py, +tests/hermes_cli/test_kanban_records_decisions.py	A0	test_kanban_records_decisions: a round-cap line at line start writes a row, the same words quoted mid-sentence or in a code block write none	M	no
A4	Write pr_holds, pr_changes, pr_links; hold, change-set and lands-after verbs	hermes-agent	hermes_cli/kanban_records_pr_state.py, +tests/hermes_cli/test_kanban_records_pr_state.py	A0	test_kanban_records_pr_state: a lift at head X leaves head Y held; a worker's lift is refused; a merge-hold line holds derived approvals only	M	no
A5	Write close_conditions; --close-when and close verbs	hermes-agent	hermes_cli/kanban_records_close.py, +tests/hermes_cli/test_kanban_records_close.py	A0	test_kanban_records_close: a worker cannot set met on an evidence condition; an operator close line writes the row	S	no
A6	Backfill open cards, rebuild from text, board import and journal replay	hermes-agent	+hermes_cli/kanban_records_rebuild.py, hermes_cli/kanban_transfer.py, hermes_cli/kanban_journal_replay.py, +tests/hermes_cli/test_kanban_records_rebuild.py	A1, A2, A3, A4, A5	test_kanban_records_rebuild: a rebuilt approval reads as not permitting, a rebuilt hold as holding; an imported operator row becomes imported	M	no
A7	card_prs readers outside kanban_db	hermes-agent	hermes_cli/kanban_open_pr.py, hermes_cli/kanban_pr_owner.py, hermes_cli/kanban_sign_grants.py, hermes_cli/kanban_after_merge.py, hermes_cli/kanban_superseded_open.py, hermes_cli/kanban_session_closeout.py, hermes_cli/kanban_pr_freshness.py, gateway/kanban_close_gate.py, +tests/hermes_cli/test_kanban_records_pr_readers.py	A1, A6	test_kanban_records_pr_readers: with prs=read, a card whose title cites another card's PR does not own it in any of the seven readers	L	no
A8	card_prs readers in kanban_db and the dispatcher	hermes-agent	hermes_cli/kanban_db.py, hermes_cli/kanban_db_dispatch.py, +tests/hermes_cli/test_kanban_records_db_pr_readers.py	A7	test_kanban_records_db_pr_readers: with prs=read the respawn guard and the archive gate follow the row when branch and comments say otherwise	M	no
A9	Review provenance from review_cycles	hermes-agent	hermes_cli/kanban_db.py, hermes_cli/kanban_db_dispatch.py, hermes_cli/kanban_lifecycle_guards.py, hermes_cli/kanban_lifecycle_repair.py, hermes_cli/kanban_continuation.py, hermes_cli/kanban_priority_door.py, hermes_cli/kanban_placement_failfast.py, hermes_cli/kanban_handback_new_head.py, gateway/kanban_boomerang_wake.py, plugins/kanban/dashboard/plugin_api.py, +tests/hermes_cli/test_kanban_records_review_readers.py	A2, A6, A8	test_kanban_records_review_readers: a send-back after two hand-overs and an unblock returns the card to its implementer with no event replay	L	no
A10	Rulings, flagship and model-force readers from decisions	hermes-agent	hermes_cli/kanban_db.py, hermes_cli/kanban_db_dispatch.py, hermes_cli/kanban_worker_policy.py, hermes_cli/kanban_worker_route.py, hermes_cli/model_policy.py, +tests/hermes_cli/test_kanban_records_ruling_readers.py	A3, A6, A9	test_kanban_records_ruling_readers: with decisions=read a comment that only looks like a flagship override authorizes nothing	M	no
A11	Delete the replaced text paths in hermes-agent	hermes-agent	hermes_cli/kanban_db.py, hermes_cli/kanban_db_dispatch.py, hermes_cli/kanban_open_pr.py, hermes_cli/kanban_pr_owner.py, hermes_cli/kanban_sign_grants.py, hermes_cli/kanban_lifecycle_repair.py, hermes_cli/kanban_worker_policy.py, +tests/hermes_cli/test_kanban_records_no_text_paths.py	A10	test_kanban_records_no_text_paths: none of the functions listed in section 18 exists	M	no
H0	Read library and list of boards without the tables	hermes-home	+lib/card_records.py, +tests/test_card_records.py	A0	test_card_records: results equal the kernel's for the same fixture board; a locked or missing board raises Unreadable	M	no
H1	Record a PR when it opens (webhook)	hermes-home	gh-webhook-consumer.py, +lib/pr_opened_record.py, +tests/test_pr_opened_record.py	A1, H0	test_pr_opened_record: an opened delivery with a card branch calls pr-opened once; a second delivery changes nothing	S	no
H2	Holds: dual write, import, held() reads both; operator-read and label holds become rows	hermes-home	lib/pr_hold.py, lib/operator_read.py, hold-prs-by-card.py, hold-ready-page.py, operator-land.py, lib/operator_hold_gate.py, +tests/test_pr_hold_records.py	A4, H0	test_pr_hold_records: held() is true when either store holds, and true when the table is unreadable; import keeps every active hold	M	yes (OD4)
H3	card_prs in the shared lookups and reports	hermes-home	lib/pr_refs.py, lib/line_owner.py, session-overview.py, kanban_stranded_done.py, +tests/test_pr_refs_records.py	A6, H0	test_pr_refs_records: with prs=read card_prs() and pr_card() return the row for a PR whose body names another card	M	no
H4	Hold readers in the lander and the derived approver; drop the dead queue-ledger hold	hermes-home	lib/land_on_approve.py, derived-approve-tick.py, ace_gate.py, +tests/test_land_hold_records.py	H2	test_land_hold_records: a card hold stops a derived approval and passes an operator approval; a hold set after the lock still stops the merge	M	no
H5	card_prs in changes_hold and the Prism owner resolver	hermes-home	changes_hold.py, prism-findings-route.py, +tests/test_owner_records.py	H3	test_owner_records: a finding goes to the implements card when a census card names the same PR in prose	M	no
H6	Verdict readers	hermes-home	review_of_record.py, lib/review_records.py, lib/operator_verdict.py, changes_hold.py, ci_review_label.py, lib/land_on_approve.py, lib/merge_policy.py, derived-approve-tick.py, sdlc_phases.py, sdlc-revert-rate.py, review_honesty.py, +tests/test_verdict_records.py	A2, H4, H5	test_verdict_records: a 14-day replay of approvals and send-backs gives the same land or refuse answer from rows as from text; every difference is listed	L	no
H7	Finding, scope and round-cap decisions	hermes-home	prism_soft_gate.py, prism_ruling.py, prism-findings-route.py, lib/round_cap_override.py, lib/review_rounds.py, prism-addressal.py, lib/card_probe.py, +tests/test_decision_records.py	A3, H5	test_decision_records: reopened withdraws a fixed row across two boards; a worker's by_design does not answer a P0	L	no
H8	Compute the change id once per head	hermes-home	+lib/pr_change.py, gh-webhook-consumer.py, +tests/test_pr_change.py	A4, H0, H1	test_pr_change: a clean merge of main keeps the change id, a conflict resolved by hand gets a new one, an unreadable compare writes no row	M	no
H9	Landing readers use the change id	hermes-home	lib/merge_policy.py, lib/land_on_approve.py, lib/merge_gate.py, lib/land_evaluator.py, lib/sendback.py, kanban-review-merge-pass.py, fr-auto-enqueue.py, +tests/test_change_carry_records.py	H6, H8	test_change_carry_records: an approval lands at a new head with the same change id without a second proof; no row means it does not carry	L	no
H10	Prism readers use the change id	hermes-home	prism_soft_gate.py, +tests/test_prism_change_records.py	H7, H8	test_prism_change_records: merge-only, generated and patch carry give one answer from pr_changes	M	no
H11	Retention for the new tables	hermes-home	kanban-events-retention.py, +tests/test_records_retention.py	A0	test_records_retention: archiving a card's comments keeps its verdict and hold rows; finding decisions go 90 days after the PR closes	S	no
H12	Delete text paths: ownership, reviews, holds, landing carry	hermes-home	lib/pr_refs.py, lib/line_owner.py, session-overview.py, changes_hold.py, review_of_record.py, lib/review_records.py, lib/operator_verdict.py, lib/operator_identity.py, lib/pr_hold.py, lib/operator_read.py, ace_gate.py, lib/land_on_approve.py, lib/merge_policy.py, derived-approve-tick.py, lib/merge_gate.py, lib/land_evaluator.py, lib/sendback.py, kanban-review-merge-pass.py, +tests/test_no_text_paths_landing.py	H9	test_no_text_paths_landing: none of the functions listed in section 18 for these files exists	L	no
H13	Delete text paths: Prism verdicts, owners and carry	hermes-home	prism_soft_gate.py, prism-findings-route.py, lib/round_cap_override.py, +tests/test_no_text_paths_prism.py	H10	test_no_text_paths_prism: none of the functions listed in section 18 for these files exists; answers on GitHub PRs still count	M	no
H14	Close conditions decide the close	hermes-home	lib/close_on.py, close_contract.py, lib/closer_holds.py, lib/operator_approve.py, lib/merge_policy.py, kanban-review-merge-pass.py, lib/review_deadman_core.py, review-dwell-digest.py, review-backlog-reconcile.py, mq-review-card-closer.sh, factory-pr-cards.py, +tests/test_close_condition_records.py	A5, A6, H12	test_close_condition_records: a merged card with an open evidence condition stays open; one with no condition follows OD1	L	yes (OD1)
H15	Delete the close-on predicate language and close prose parsing	hermes-home	lib/close_on.py, close_contract.py, lib/operator_approve.py, lib/merge_policy.py, kanban-review-merge-pass.py, +tests/test_no_text_paths_close.py	H14	test_no_text_paths_close: the fault 6 functions listed in section 18 are gone; an old close-on: merged line still writes a row	M	yes (OD1)
H16	Dependencies and base from pr_links and card_prs; restacking per OD2	hermes-home	kanban-review-merge-pass.py, lib/landable.py, restack-onto-main.py, +tests/test_pr_link_records.py	A4, H3, H15	test_pr_link_records: a lands_after row holds until the parent merges; "do not base on X" in prose changes nothing	M	yes (OD2)
```

29 slices: 12 in hermes-agent, 17 in hermes-home.

**First wave after A0, all in parallel:** A1, A2, A3, A4, A5, H0, H11.

**Longest chain:** A0, A1, A6, H3, H5, H6, H9, H12, H14, H15, H16 (11 slices).

## 18. Functions the deletion slices remove

Measured spans. A slice that finds another live caller keeps that function and says so.

| Fault | File | Lines | Names |
|---|---|---|---|
| 1 | VA hermes_cli/kanban_db.py | 68 | `_card_recorded_pr_refs`, `_routed_own_prs`, `_CARD_ID_OWNER_RE`, `_pr_belongs_to_other_card`, `_pr_owned_by_card` |
| 1 | VA hermes_cli/kanban_db_dispatch.py | 65 | `timed_out_handback_pr`, `_card_repo` |
| 1 | VA hermes_cli/kanban_open_pr.py | 96 | `recorded_pr_refs`, `authored_pr_refs`, `branch_names_other_card`, `branch_names_card`, `branch_is_operators`, `find_done_with_open_pr` |
| 1 | VA hermes_cli/kanban_pr_owner.py | 67 | `targets_from`, `card_pr_targets`, `pr_cards` |
| 1 | VA hermes_cli/kanban_sign_grants.py | 40 | `_run_meta_pr_keys`, `card_pr_keys`, `authored_pr_keys` |
| 1 | VH lib/pr_refs.py | 154 | `REPO_HINTS`, `pr_card`, `handoff_text`, `own_pr_text`, `own_pr_text_of`, `handoff_prs`, `warn_unresolved`, `_retarget_rows`, `retarget_posted`, `apply_retargets`, `card_text`, `card_prs`, `closer_claims`, `release_prs`, `owned_prs` |
| 1 | VH kanban-review-merge-pass.py | 8 | `merge_reason` |
| 1 | VH lib/merge_policy.py | 33 | `implementing_card`, `owner_pr_card`, `operator_read_cards` |
| 1 | VH lib/land_on_approve.py | 19 | `pr_named_cards`, `names_pr`, `pr_side_holds` |
| 1 | VH changes_hold.py | 119 | `cards_for_pr`, `foreign` |
| 1 | VH prism-findings-route.py | 255 | `_runs_naming_pr`, `_cards_naming_pr_text`, `card_records_pr`, `OwnerResolver` |
| 1 | VH prism_soft_gate.py | 57 | `pr_cards`, `header_cards`, `rebind_own_keys` |
| 1 | VH lib/line_owner.py | 59 | `_binding`, `_candidates`, `_rank` |
| 1 | VH session-overview.py | 60 | `card_own_claims`, `card_pr_refs`, `pr_cards` |
| 2 | VA hermes_cli/kanban_db.py | 157 | `_review_cycle_scan`, `_reviews_the_cycle`, `_REVIEW_EXIT_KINDS`, `_REVIEW_RESUME_KINDS`, `_latest_review_provenance`, `_review_handoff_implementer`, `_retry_status_for_run`, `_resume_status_from_events`, `_review_coverage_payload`, `_latest_review_coverage` |
| 2 | VA hermes_cli/kanban_lifecycle_repair.py | 26 | `plan` |
| 2 | VH review_of_record.py | 54 | `prose_index`, `parse` |
| 2 | VH lib/operator_verdict.py | 64 | `coverage_verdict`, `close_verdict` |
| 2 | VH lib/operator_identity.py | 42 | `prose_overrides_records`, `is_machine_comment`, `_records` |
| 2 | VH lib/land_on_approve.py | 81 | `recent_approvals`, `sendback_refusal` |
| 2 | VH derived-approve-tick.py | 123 | `sendback_reads`, `sendback_applies`, `_delegated_review_sendback` |
| 2 | VH lib/review_records.py | 23 | `review_records` |
| 2 | VH lib/merge_policy.py | 18 | `stamp_decision` |
| 2 | VH changes_hold.py | 32 | `_coverage`, `_request_head` |
| 3 | VH lib/land_on_approve.py | 80 | `MERGE_HOLD_RX`, `merge_hold_reason`, `card_holds`, `merge_holds`, `derived_merge_hold`, `operator_hold` |
| 3 | VH ace_gate.py | 48 | `is_review_hold`, `_walk_holds`, `review_hold` |
| 3 | VH lib/operator_read.py | 28 | `verified`, `comments`, `labeled_by`, `mark` |
| 3 | VH lib/pr_hold.py | 124 | `_scan`, `rows`, `pr_rows`, `_la`, `repair`, `_walk`, `open_sets`, `_lifted_for`, `_moved`, `moved_hold` |
| 4 | VA hermes_cli/kanban_db.py | 169 | `_HOME_RULING_COMMENT_RE`, `_RULING_MSG_RE`, `home_ruling_msg_id`, `_check_ruling_precedence`, `_is_ruling_answer`, `_ruled_since_block`, `_card_flagship_authorized`, `_check_flagship_override_body`, `model_force_comment_present` |
| 4 | VA hermes_cli/kanban_worker_policy.py | 52 | `find_ruled_parent`, `_NEEDS_RULING_RE`, `RULING_AUTHORS` |
| 4 | VH prism_soft_gate.py | 182 | `_answer_matches`, `_in_code`, `_answer_rows`, `_answer_stream`, `_answer_map`, `prose_answers` |
| 4 | VH prism-findings-route.py | 45 | `_OVERRIDE_RE`, `OPERATOR_RULING_LINE`, `round_cap_override` |
| 4 | VH lib/round_cap_override.py | 35 | `has_override`, `active_override` |
| 5 | VH prism_soft_gate.py | 215 | `merge_only_source`, `merge_only_carried`, `generated_fold_match`, `carried_heads`, `collapse`, `_carried_refute`, `pending_carry` |
| 5 | VH lib/merge_policy.py | 74 | `carry_record`, `carry_candidate`, `bound_base`, `retarget_base`, `retarget_source` |
| 5 | VH lib/land_on_approve.py | 42 | `carry_to`, `_carry_or_moved` |
| 5 | VH lib/merge_gate.py | 31 | `fold_carry` |
| 5 | VH lib/land_evaluator.py | 13 | `_carried_from` |
| 5 | VH lib/sendback.py | 22 | `_carried`, `stamp_head_carry` |
| 5 | VH kanban-review-merge-pass.py | 33 | `carry_skipped_head` |
| 5 | VH review_of_record.py | 6 | `sha_match` |
| 6 | VH lib/close_on.py | 609 | `_pred`, `parse`, `statements`, `_cron_ok`, `_snapshot`, `_alerts_rows`, `_alerts_quiet`, `_relay_mark`, `_deployed`, `_pr_merged`, `_file_exists`, `_portal`, `evaluate`, `_hold_verdict`, `latest`, `parse_release`, `land_pr_hold`, `parse_land_pr_hold`, `_wall_epoch`, `cron_next`, `job_next`, `_record_gate`, `_approve_release`, `release` |
| 6 | VH lib/operator_approve.py | 38 | `prior_release_decision`, `release_line` |
| 6 | VH lib/merge_policy.py | 18 | `stamp_decision` |
| 6 | VH close_contract.py | 129 | `_proven`, `_gate_in`, `readback_block`, `readback_gate`, `gate` |
| 6 | VH kanban-review-merge-pass.py | 141 | `NEG_ACCEPT_RE`, `ACCEPTANCE_RE`, `land_pr_label_exempt`, `land_pr_release`, `close_gate_sendback` |
| 7 | VH kanban-review-merge-pass.py | 156 | `DEP_RE`, `short_repo`, `unmerged_deps`, `STACKED_ON_RE`, `operator_label`, `stacked_on`, `RETARGET_RE`, `replay_pending`, `_stamped` |
| 7 | VH lib/landable.py | 72 | `STACK_MARK`, `_negated`, `_declares`, `base_declared` |

Sum: 4082 lines. `stamp_decision` (18 lines) is counted under faults 2 and 6.
