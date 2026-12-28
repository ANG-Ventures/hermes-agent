<!-- title: fix(reconcile): decide by the host's message_uid what a re-bind already stored -->
<!-- base: main @ 6d5b9462d9181e92ad521b30844580f57f58f89a -->

## Summary
- Store the host's `message_uid`, and the ids of messages it folded into that one, next to each row in `messages`.
- On a re-bind of an existing session, ask by id which messages are stored, and append from the first one that is not.
  The text matcher still runs first and still decides for a message without an id, and for the whole batch when the ids
  cannot be read.
- Rows stored before this change get their id where text and place prove which message they are.
- A compaction finds the stored row of a message by id first, so a message whose text the host changed is still a source
  of its summary.
- What gets stored changes only on a re-bind. A live session keeps using its cursor.

## Why
A re-bind (host restart, session switch) replays the live context, and the store has to find out which of those messages
it already holds. Today it compares text. One row the replay lacks breaks that proof, and the replayed messages are
stored again on every re-bind (#631). Text also cannot tell a replayed "ok" from a new one, so any fix on text alone has
to choose between duplicates and lost messages.

### Your question on #631: does the host supply an identity?
Yes. It is `message_uid`, documented in Hermes Agent's context engine guide under "Stable message identity". The contract,
as I read it there and in the host's own tests (`tests/agent/test_context_engine_message_uid.py`, 20 passed at Hermes Agent
`5fee6fe5`):

- **What it is.** 32 hex characters, minted once when the host first saves the message, and stored with it.
- **When it is stable.** It is kept over a restart, on every copy the host makes (compaction, a session opened by a
  compaction, a branch, export and import) and when the host rewrites the text of the message. So the same id with
  other text is the same message.
- **When it is missing.** Until the host has saved the message: the newest user message has none during a `compress()`
  that runs before the turn is saved. Also for a short time on old messages after a host upgrade, and on hosts from
  before the field.
- **Absorbed ids.** When the host folds one message into another, the result keeps the id of the message whose text comes
  first and lists the others in `_absorbed_message_uids`. `A\n\nB` with one absorbed id is two known messages, not a new
  one.
- **It is not unique per row.** Copies share it, and a branch has the ids of its parent. A lookup has to be per session.

**Do the ids reach LCM on the real replay path?** Yes. I ran the real CLI at `5fee6fe5` with this plugin installed, against
a loopback model, 12 turns in one session, and stopped the gateway after every turn so that each turn re-binds in a new
process. One compaction happens on the way. Each turn has one user and one assistant message, so 24 rows are right:

| Turn | rows on `main` | rows with this PR |
|---|---|---|
| 1 | 2 | 2 |
| 2 | 6 | 4 |
| 4 | 20 | 8 |
| 8 | 72 | 16 |
| 9 (compaction) | 90 | 18 |
| 12 | **117** | **24** |

With this PR all 24 rows have an id and no id is stored twice. The last two user messages have the same text, and both are
stored. On `main` the growth starts before any compaction in this run: my prompts end in a space, the host strips it when
it loads the session, and the text no longer matches.

The summary of that run lists rows 1 to 13 as its sources. That needs the lookup by id in the compaction: with ids in the
re-bind only, it listed the six assistant rows and none of the user rows, again because of the space.

The same run with the plugin replaced by this PR before turn 9: 72 rows, then 90 (one last copy, see Notes), then 92, 94, 96.

### What changes
- `host_uid.py` (new): the two columns, the lookups by id, and the write that gives an old row its id.
- `store.py`: both inserts write `host_uid` and `host_absorbed_uids`. Nothing else reads or returns them.
- `reconcile.py`: `_reconcile_ingest_cursor_by_host_uid` corrects the text matcher's cursor.
  - Every id of a message is stored: skip it. The first stored text is kept, also when the host has shortened it since.
  - One id of a folded message is not stored: store the message whole. A second copy of old text is better than a lost
    message.
  - A summary or objective this engine wrote is skipped as today, unless the host folded an unknown message into it.
  - The text matcher says "stored" but the id is unknown: store it, unless a stored row without an id has the same text
    and lies between the rows of the messages around it. Such a row answers for one message only, and a row that a
    summary already replaced (at or before the compaction frontier) answers for none, except the system prompt.
  - What follows the first unknown message is stored with it, also when its ids are known. The store only appends, and a
    compaction maps messages to rows in ascending order: one missing message put alone at the end would leave every
    message after it without a row. So a gap costs one ordered copy of the messages behind it, and the next re-bind
    knows them all.
- `reconcile.py`, `_get_store_id_map_for_messages`: a message whose id is stored maps to that row, whatever its text says
  now. Text decides for the others, as before. `_get_store_ids_for_messages` adds the rows of the messages folded into it.
- `engine.py`: the re-bind calls it, and the store loop steps over this engine's own rows in that copy. A verified closed compaction
  view (#722) still comes first and is not touched. When a compaction opens a new session, its parent is noted in
  `metadata`, because the raw rows stay with the parent.
- `db_bootstrap.py`: the shape check knows the two columns. `SCHEMA_VERSION` stays 5.

### A host that sends no id
Nothing changes. The two columns stay NULL and text decides, so the case in #631 still duplicates there. A test pins this.

### Relation to the open PRs
None of these had merged when I wrote this. I ran the five cases of #631 on each head, as filed and with ids:

| PR | five cases as filed | five cases with ids | Relation |
|---|---|---|---|
| #686 (`d3bf286`) | 4 failed, 1 passed | 4 failed, 1 passed | Moves the text cursor for a clean stored prefix. Merges with this PR without a conflict. With ids it has little left to do; without ids it still helps. |
| #692 (`b7c4e0f`) | 4 failed, 1 passed | 5 failed | A unique index on tool rows as a last guard in the store. It treats `(session_id, tool_call_id)` as one event, so a new tool message that repeats an old call id is not stored, which is the fifth failure. Overlaps in `store.py`. |
| #695 (`00f8eba`) | 5 passed | 5 passed | Counts text and host time when the text cursor fails, so it also helps a host without ids. It gives 24 rows in the CLI run above too. The two can live together: ids first, #695 for messages without one. Overlaps in `engine.py` and `reconcile.py`. |
| #734 (`900201c`) | 4 failed, 1 passed | 4 failed, 1 passed | Records evidence for the plain-text tail of a compacted chat, a narrower case. Overlaps in `engine.py`. |

What ids decide and #695 does not, on the tests here (their messages carry no host time, which #695 would use if present):
a repeated pair that is new is stored, a message folded into another or into a summary is not lost, and a
session opened by a compaction knows its parent's rows.

#633 is my earlier fix on text alone. It reverses six tests that ask for a duplicate over a loss. This PR leaves those
six as they are and is meant to replace it.

## Validation
- [x] Focused validation: `pytest tests/test_rebind_host_uid.py tests/test_first_cold_followup.py -q` -> `50 passed`
- [x] Default validation:
  - [x] `pytest tests/test_lcm_core.py tests/test_lcm_engine.py tests/test_packaging_install.py -q` (part of the full run below)
  - [x] `pytest -q` -> `3154 passed, 12 xfailed`; `main` on the same machine: `3124 passed, 12 xfailed`
  - [x] `scripts/validate_release.sh --full --keep-going` -> `PASS: release validation full`
  - [x] `git diff --check origin/main...HEAD && git diff --check && git diff --cached --check` -> clean
  - [x] `ruff check .` (0.15.13) -> `All checks passed!`
- [ ] Workflow validation: not run, no workflow changes.

**The five cases of #631.** The fixture in the issue sends no ids. Here its messages carry the ids a host would give them, and
a message sent again gets a new one (`TestRebindReplayWindowDedup` in `tests/test_rebind_host_uid.py`). Same file on both:

`main` at `6d5b946`:

```
E   AssertionError: assert 129 == 122
E   AssertionError: assert 136 == 129
E   AssertionError: assert 131 == (122 + 2)
E   AssertionError: assert 130 == (122 + 1)
FAILED test_replaying_real_compacted_context_twice_appends_nothing
FAILED test_replay_over_already_duplicated_store_appends_nothing
FAILED test_new_turn_repeating_stored_tail_is_still_appended
FAILED test_new_turn_after_clean_replay_is_appended
4 failed, 1 passed, 25 deselected
```

With this PR:

```
5 passed, 25 deselected
```

The file exactly as filed in the issue, without ids: `4 failed, 1 passed` on `main` and with this PR, with the same four counts.
That is the "no id" behaviour above.

The other 25 tests cover a gap in the store and the order after it, repeated messages, changed text, folded messages,
the sources of a summary, ignored messages, old messages and rows without an id, a session opened by a compaction, a branch, and a failed lookup. On
`main` 23 of them fail.

## Notes
- **Ten expectations in `tests/test_first_cold_followup.py` change.** They asserted that without a valid close receipt the
  replayed tail is stored again. The ids now prove those messages without the receipt, so the append starts at the first
  message with an unknown id. What those tests say about the receipt and the close result is unchanged and still passes:
  - `test_first_ingest_after_compacted_session_reopen[fresh-saved-looking-uid]`
  - `test_first_close_flush_refuses_unproven_save[stale-receipt]` and `[changed-uid]`
  - `test_close_only_reopen_refuses_changed_saved_uid`
  - `test_invalid_close_receipt_cannot_suppress_or_refresh`, all six cases
- **Existing stores.** Duplicates already stored stay. A session that text cannot match (for example a compacted one) gets
  one more copy of its replayed messages, now with ids, and none after that. I did not loosen the text rules to avoid it.
  Where the same words were stored several times without an id, that copy can come on the second re-bind instead.
- **How an old row gets its id.** Its text must occur once on each side between two messages known by id, in the same order.
  If a host deleted such a message and put a new one with the same words in the same place, the old row would get the new
  id. The words are stored, but not twice. Without this rule a message stored before the host saved it (the newest user
  message during a `compress()`) would cost a copy of the messages after it.
- **First open of an existing database** adds two columns, which rewrites no rows, and builds two partial indexes, which reads
  the `messages` table once each. On a very large store that open takes longer.
- **Not covered:** a message kept live over more than eight compactions that each open a new session is stored once more.

Refs #631
