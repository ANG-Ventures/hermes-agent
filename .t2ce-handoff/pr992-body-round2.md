Problem: Prism rounds 1-2 on this PR kept finding the same seam, what the sender does when it does not know whether a write applied (horizon timers, deadlines, throttled replays, rejected payloads replayed after restart, a stale team check across a pacing wait, pause returning 0 early).
Proof: `python ../t2ce_mutants.py` (reverts one rule at a time and runs its named case of test_isolated_sender_fault_and_toggle_matrix) -> 8 of 8 rules CAUGHT (each case fails with its rule reverted, passes with it in place); `pytest tests/hermes_cli/test_kanban_mirror_sender.py` -> 16 passed.
revert-fails: yes -- every case b1..b7 and c of test_isolated_sender_fault_and_toggle_matrix failed with its rule reverted

## What this adds

`hermes_cli/kanban_mirror_sender.py`: a standalone one-way sender for mirrored kanban boards (store slice 2, S2-D). No live run was made by the worker: it never called Linear and never saw credentials. Everything is proved against the loopback fake from #988.

Not in this PR: tests/live/* and the tests-tree layout line belong to #988, which merged first; this branch is rebased onto main and uses #988's fake from there. The sender keeps its own small runtime client (`LinearClient`, team pin, no redirects): runtime code cannot import tests/live.

## The rule (module docstring has the full text)

1. A write is confirmed, rejected (definitive refusal: validation error, not found) or uncertain (timeout, dropped connection, 5xx, 429, duplicate-id answer, anything else).
2. Uncertain is resolved only by read-back by our supplied id: carries the revision -> ack; does not -> the same revision again. No timers. One write in flight per issue.
3. Rejected is held durably for that exact revision and never replayed, across restarts. A newer revision is a new attempt; comments and links wait for their card's issue, so they go out once a later card revision is confirmed.
4. 429 / Retry-After / rate-limit headers are pacing, never a halt.
5. Every pacing wait happens first; then the team read of the target issue, the gate (kill switch, enrollment, fingerprint, capture enrollment, pause), the in-flight mark and the send, with no wait in between.
6. A record found outside the destination team quarantines its card (no further writes, one alarm line); the rest of the board continues.
7. `pause` exits 0 only when every board in scope (named, or every board the sender knows when none is named) is paused with nothing in flight or uncertain; otherwise it prints the counts and exits 1.

Consistency guarantee: SQLite is authoritative and the mirror is one-way. After each acknowledged issue write the sender re-reads it after `settle_delay_s` (default 60) and re-sends the current revision on a mismatch, so a stale overwrite (a timed-out old update that applies late) is repaired within the settle delay plus one send.

Halts (one alarm line, all work kept, cleared by the next `start`): auth failure, redirect, refused team pin, untrusted capture state, provider not keeping our id, board bound to another team.

## Interface the end-to-end rig (t_1af3d92d) drives

    KANBAN_MIRROR_CLIENT_ID=... KANBAN_MIRROR_CLIENT_SECRET=... KANBAN_MIRROR_TEAM_ID=... \
        python -m hermes_cli.kanban_mirror_sender start [--board SLUG ...] [--budget-share F]
    python -m hermes_cli.kanban_mirror_sender status [--json]
    python -m hermes_cli.kanban_mirror_sender pause [--board SLUG ...] [--resume] [--wait SECONDS]

- `start`: foreground; one per kanban home (`<kanban home>/kanban-mirror/sender.lock`, a second copy exits 3); rc 2 missing env / bad share, rc 4 token or team unusable. In process: `main(argv, api_url=, token_url=, clock=, rounds=)`.
- Kill switch: create `<kanban home>/kanban-mirror/KILL`.
- State: `<kanban home>/kanban-mirror/sender.db` (boards, remotes, inflight, holds). The board file is only read, plus compare-and-swap acks of capture rows.
- `status --json`: per board `capture_enrolled, paused, halted, outstanding, uncertain[], held{}, quiescent`. Quarantined cards show in `held` as `card:<id>@-1 foreign_record`, rejected revisions as `provider_rejected`.

## Board-access ratchet

`scripts/kanban_board_access_exceptions.json` gains a `core` entry for the sender (approved ref t_2ce8a001); it reads the capture table and card rows and acks capture rows. Operator: this is the widening to read.

live-evidence: no
