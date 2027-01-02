# Runbook: `records.reviews` on, off, and back to an older build

`review_steps` holds what each event did to a card's review. Two triggers in the board file write it on every board,
whatever the switch says. With `records.reviews: "on"` the review cycle, its reviewer and the wakes of a review are read
from it and from `review_cycles`. An operator sets the switch.

## Before `on`

1. On every board: `hermes kanban --board <board> records rebuild --apply`, then the same with `--check`. It must exit
   with 0 on each. Do it again after an import: the import fills the steps, not the cycles of a board that never had any.
2. Set `"shadow"`, restart the gateways, the dispatcher and the dashboard, and let real cards move for 30 minutes. Count
   `record_mismatch name=reviews` in the logs: it must be 0.
3. Set `"on"` and restart the same processes.

After `on`, `records_unfilled name=reviews` in the logs must stay at 0. Each line is one read of a card whose steps are
not all there. It was answered from the events, so nothing is wrong yet, but that board was not rebuilt: do step 1.

## Off again

Set `"off"`. The readers use the events again within a second. The rows are still written, so `on` can follow later.

`records rebuild --undo` deletes rows that the switch reads, so it is refused while the switch, `records.prs` or
`records.decisions` is `"on"`.

## Back to an older build

Set `"off"` first. An older build works with the table and the triggers left in the board: it does not read them, and the
triggers go on writing the steps of its events. So there is normally nothing to drop.

To take them out all the same, first stop every process of a build that knows `review_steps`, or a plain move of a card into
review fails for it. Then, on each board, in one transaction and with the triggers first (a trigger without its table
fails every event that is written):

```sql
BEGIN IMMEDIATE;
DROP TRIGGER trg_events_review_step;
DROP TRIGGER trg_events_review_step_edit;
DROP TABLE review_steps;
COMMIT;
```

A build that knows the table makes it again, empty, when it next opens the board. Then start at "Before `on`".

## A card moved with plain SQL

An `UPDATE tasks SET status = 'review'` from a shell writes the hand-off event and its step, but no cycle: only a Hermes
process can write that one. With the switch on, the card shows its earlier reviewer until the next `assign`, hand-over or
`records rebuild --apply`; `--check` names it. This is accepted. In the 14 days to 2027-01-02 there was no such move among
20,147 entries into review on all boards of the fleet (`task_status_audit.source = 'unknown'`; the last was on 2026-11-08).
A trigger in the file would need the rules for when a cycle ends and goes on again in SQL, next to the same rules in
`kanban_records_reviews.py`, and it would also run for every Hermes process.

## Size

About 2,900 rows (0.2 MB) a day on the fleet's default board. A step of a closed card goes when its event has moved to
`kanban-archive.db` (hermes-home `scripts/kanban-events-retention.py`, rule R13). A reopened card gets those events back,
and the triggers write their steps again. A step whose event was deleted in another way stays.
