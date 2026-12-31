# Switching one chat gateway to the saved queue

**Do not switch now.** The Stop restart drill now retains five inputs, but a new human message can release them before its own turn completes. The classic path requires successful completion first (D5). The default profile schedule on 2026-12-30 also differed: 508 events, 392 classic vs 386 saved turns, 66 differing IDs including downstream position shifts within a chat. None is waived. Aegis on 2026-12-24 had 14 events, 11 turns each and no differences. Neither a quiet day nor the restart drill overrides a failed control.

## Before changing the queue

1. One gateway at a time: Aegis first, default last. Confirm the process owns just the intended profile (the switch is loaded by the runner). Set `H` to that profile's absolute Hermes home. Leave `gateway.chat_queue_in_process: true`. Enable `records.turn_facts: "on"` (normally off; not `shadow` or a YAML boolean). Keep the delivery ledger enabled. Use the operator's safe restart procedure. Send one fresh API or terminal turn through this gateway; classic chats do not create the row. Note the session ID and start time. Run this in `sqlite3 -readonly "$H/state.db"`, substituting the exact session ID:

   ```sql
   SELECT session_id,turn_id,started_at,attempt,resume_of,stop_cause,user_row,reply_row
   FROM turn_facts WHERE session_id='SESSION_ID' ORDER BY started_at DESC LIMIT 5;
   ```

   Require a new matching row, not another session's row or an old attempt. Check effective config too: shadow can write rows. Missing table, missing row or wrong mode means stop: a cut turn can close instead of continuing.
2. In a checkout with test dependencies, run `python -m evals.gateway_queue_switch.replay --day YYYY-MM-DD /path/to/gateway.log*` on a complete local log day (plain files, include rotations once). Keep logs outside git. Missing chat traffic is not a pass. Check every differing ID locally. No order change is accepted. Resolve other differences before switching or document why each is intentional here.

   The log contains dispositions, not prompts, command arguments, turn ends or media. This is a schedule replay, not recovery of original messages. It groups by session, subtracts `entered_ago_s`, treats repeated starts as drain ticks and uses an idle boundary after 30 minutes. It uses fake text on a Telegram test adapter, steer opportunities and explicit queue additions with list probes. Anonymous events get local IDs. It cannot prove original verb arguments, transport-specific merging or the fate of an unread steer. Run the separate controls below. Never publish chat text.
3. On the candidate build (including #2156 and #2159), run `python -m evals.gateway_queue_switch.replay --drill`. Require a SIGKILL during work, one attempt 2 linked to the original, then five separate answers in FIFO order, empty queue, and an answer after restarting with the switch true. In a separate home Stop must leave five held after reboot and no reply or rerun. Run `scripts/run_tests.sh tests/gateway/test_queue_switch_replay.py tests/gateway/test_chat_reply_order.py tests/gateway/test_chat_resend_order.py tests/gateway/test_shared_busy_receive_loop.py tests/gateway/test_queue_verbs_durable.py`.
4. Repeat on both settings with the runner bound to the test transport. While X's first send is blocked, queue another message in X and answer Y before releasing X. Repeat with the final stream edit delayed. X must not overtake. Cancel the sender, fail the send and kill during send in separate trials; verify no duplicate turn and only one ledger owner for an owed reply after boot. On reconnect fail X and Y with `send_path_degraded`, block X's resend, require Y's resend and a new Y answer while X waits, and no overtaking X reply. Hold for over 60 seconds: require `failed` with `resend timed out`, no traceback, then a marked “Recovered reply” after backoff. Any failed control blocks rollout.

## Cutover and rollback

Pause intake with the operator, finish active turns and resolve held work with its sender. Check `/queue list` and the following query. Require **zero**, including unknown, started and held rows (held inputs remain queued). A read error is not zero.

```sql
SELECT count(*) FROM session_admissions WHERE status <> 'terminal';
```

Back up the config and use `umask 077; sqlite3 -readonly "$H/state.db" ".backup '$H/state-before-queue.db'"` with a fresh destination. Require `sqlite3 -readonly "$H/state-before-queue.db" 'PRAGMA integrity_check'` to print `ok`. Set only `gateway.chat_queue_in_process: false`, restart safely and send a single test chat turn. Repeat the first query with that chat session. If absent, start rollback immediately. Otherwise cut one harmless in-progress test turn by a controlled restart. Verify one linked continuation, one answer, and progress of its follower. Observe for 24 hours before moving to the next profile: compare disposition IDs, reply order, held depth, recovery attempts and delivery failures against the chat. Record the build, profile, settings and continuation evidence without bodies.

On missing facts, loss, duplication, reorder, silent queue, unexpected resume or failed delivery: stop new intake, keep facts on and the durable owner running, resolve unknowns and holds explicitly with the sender, and drain. Never clear or delete rows to get zero. If stuck, escalate without flipping. Recheck zero with intake still paused, set `gateway.chat_queue_in_process: true`, restart safely and confirm a fresh answer. Do not restore the snapshot over newer messages. Keep the old path available until G1-27.
