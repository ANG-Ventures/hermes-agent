# Ontology G1: conversations, turns, the inbox and typed notices

Design and slice carve for card t_758b973c. No product code here.

Read at hermes-agent main `613af9745c57` (2026-12-23), at the upstream parity candidate `parity/s3/candidate` `1e021e90d80c` (same day), at hermes-home `d0799d236a06` and at hermes-skills main. Live numbers come from read-only queries on the Studio on 2026-12-23 between 07:50 and 08:10 PST.

## 1. The finding that changes the plan

The upstream merge that is being tested now already contains the inbox table and most of the turn record.

`persistence/sqlite/_schema_ddl.py:371` on the candidate creates `session_admissions`: one row per accepted input, with an id, a sender, an intent (`queue`, `steer`, `redirect`), a status (`queued`, `started`, `unknown`, `terminal`), an outcome, and the transcript position where the turn began. It has a durable hold for Stop, evidence for each steer, and a boot step that marks turns cut by a crash.

Our fork keeps chats off it. The setting `gateway.chat_queue_in_process` (`gateway/run_busy.py:536`) defaults to true, because our queue verbs, Stop hold, wake digest, person-first order and restart spool only work on the old in-memory queue. Discord, Telegram and Matrix therefore still have all the faults the audit found, next to a table that fixes them.

So this design does not add an inbox table. It moves our chat features onto the table upstream built, turns the setting off, and deletes the old queue.

The same merge replaces the files the audit cites. Outside `kanban*`, 503 files under `gateway/` differ between main and the candidate (109,212 lines added, 35,580 removed). `hermes_state_messages.py`, `hermes_state_gateway.py`, `hermes_state_schema.py` and `tools/mcp_tool_handlers.py` no longer exist there. **All paths in the carve table are paths on the candidate.** A slice built on main today would have to be written again.

## 2. Premise check

| Fault | On main | On the parity candidate | This design |
|---|---|---|---|
| 1 conversation address | Open. Type-only duplicates are gone from live data | Open. One parser instead of two; it still splits on colons | Use D3's `conversations` record, add lookup by address |
| 2 turn record | Open | Half built. Exists for local and API sessions, not for our chats | Add the facts it lacks |
| 3 queued message | Open | Half built, switched off for our chats | Move our features onto it, then switch |
| 4 session id as conversation | Dormant. The rotation behind it is off by default | Dormant | D3's conversation id; stop the rotation mode |
| 5 notices | Half fixed. Wakes are typed; status lines and send errors are not | Same | A kind on the status text, and on the ledger row |
| 6 routing index twice | Nearly done. The database is primary and the off switch exists | Same | Convert the outside readers, then switch off |
| 7 model choice | Nearly done. The pin store wins and the copies agree | Same | Delete the copies |
| 8 restart record | Nearly done. The ledger already has an id on every row | Same | Carry that id into the shutdown record |
| 9 attachments | Open | Open | Parse once into a typed list |
| 10 delivery endpoint | Contained. One bot per platform on the live gateway | Better: ledger rows carry `routing_metadata` | Read it from the conversation |
| Turn id on tool calls | Half built. The id reaches our hooks but is dropped at the MCP call | Same | Pass it through |

No fault is fully fixed, so none is dropped.

**Other work that touches this:**

- **Parity campaign**, tracker t_e6213bba. Twelve repair cards are running; the landing card t_180ce439 is blocked until they finish. Cards 04 (t_5e11545a), 05 (t_7e1b7b4c) and 06 (t_6abbcec8) own `gateway/run_*`, restart, routing and `gateway/session*`.
- **D3** (t_e9f4432d, PR 1275) already designs the `conversations` store: D3-01 adds it, D3-08 makes the gateway write it. G1 uses that store and does not define a second one.
- **Small fixes** (t_50251747) owns the session-key parser bug that cuts a Matrix room id at its colon, on main. The candidate's `parse_session_key` (`gateway/session.py:1045`) also splits on every colon, so that fix must be carried over.
- **A1** (t_b884cf65) owns message origin in the transcript. **V1** (t_fae9b21e) and **B1** (t_23ee82a3) consume the turn id pinned in section 14.
- I searched open cards on all boards, recent finished cards by title, and the open PRs. Nothing else owns one of these faults. No open PR touches them.

## 3. Rules for the wave

**Order.** Additive write, then readers, then deletion.

**Switch.** Use D3's helper `hermes_cli/record_switch.py` with its values `off`, `shadow` and `on`. New names: `turn_facts`, `notices`, `send_errors`, `restart_id`, `conversation_address`, `reply_attachments`. The queue itself is switched by the existing `gateway.chat_queue_in_process`, per profile. The JSON mirror is switched by the existing `gateway.write_sessions_json`.

**Tables.** On the candidate only `persistence/` may create tables, and each new method needs a contract test and an in-memory twin under `tests/contracts/_reference/`. Our two tables get their own module, so an upstream merge does not touch them.

**Upstream code.** Deleting an upstream function costs a conflict at each later merge. The design deletes fork code freely, and upstream code only where it is wrong for us. Checked at the campaign's upstream target `8868ca718caa`: the turn markers, `_crash_left_reply`, the JSON mirror writer, `_rehydrate_session_model_override`, `_build_process_event_source`, `flush_overflow_to_file` and `_TELEGRAM_NOISY_STATUS_RE` are upstream's. The other functions I checked from the deletion lists of faults 1, 2, 3, 5, 7 and 8 are ours.

**Deletion.** A deletion slice needs a replay with zero mismatches and a restart drill. It does not wait for a calendar period.

**Line counts** are physical lines of the named functions on the candidate, measured with Python's `ast`. They do not include call sites, so real deletions will be somewhat larger.

## 4. Fault 1: the conversation address

**Measured.** 975 live routes. None differ only in chat type, so the duplicates the audit describes have been cleaned up. 9 of 966 chats have two keys, all on Discord, and each pair differs in whether a participant is named. That is the wake fault D3 owns. No key conflict was logged in the 4.1 days of gateway log I read.

**Record.** D3's `conversations` row. G1 needs two changes to it, which I have posted on D3's card:

- The address columns `scope_id`, `chat_id`, `thread_id` and `participant_id` must be `NOT NULL DEFAULT ''`. SQLite treats two NULLs as different, so a unique index over nullable columns would not stop a duplicate.
- Add a unique index on `(profile, platform, scope_id, chat_id, thread_id, participant_id)` for rows that have a session key. `chat_type` stays outside it, as an ordinary attribute that may change.

**Address rules**, taken from what `build_session_key` and `routing_owner_identity` do today: a Discord thread is stored as `chat_id` = thread id with an empty `thread_id`; `scope_id` is filled only for Slack; `participant_id` is empty when the chat is shared.

**Writer.** The gateway's `SessionStore`, through D3-08.

**Readers to convert.** `gateway/session.py`, `gateway/session_room_shape.py`, `gateway/routing_identity.py`, `gateway/run_notifications.py`, `gateway/run_shutdown.py`, `gateway/run_auto_resume.py`, `gateway/run_voice.py`, `gateway/outbound/send.py`.

**Deletable, 193 lines.** `migrate_discord_session_keys` 42, `_adopt_room_shape_aliases` 39, `routing_owner_identity` 24, `assert_unique_routing_entries` 22, `_same_chat_key_slots` 20, `SessionKeyConflict` 18, `_enrich_async_delegation_routing` 16, `_find_session_key_conflict` 12. D3 says the two guards in `routing_identity.py` must stay. That holds until G1-21; after it the unique index does their job.

**Must stay.** `canonical_chat_type` at the inbound edge, the WhatsApp id aliasing, the profile check on every route, and `parse_session_key` for keys stored in old cards.

**Order:** D3-01, D3-08, G1-21, G1-22. **Switch:** `conversation_address`.

## 5. Fault 2: the turn record

**Measured.** At one moment, 5 of 975 routes carried a running-turn marker and 4 carried a stop marker. The recovery rules read the transcript because nothing else says how a turn ended.

**What `session_admissions` lacks:** who or what caused the turn, who stopped it, which restart cut it, which turn it resumes, and which rows hold the question and the answer.

**Record: `turn_facts`**, one row per execution (section 14). It is written in the same transaction as the claim, and removed if the claim is returned unstarted. The state is not copied into it; it is read from the admission, so the two cannot disagree.

**Writers.** `gateway/session_authority.py` at claim and settle; the Stop handler and the shutdown path for the cause.

**Readers to convert.** `gateway/run_startup.py`, `gateway/auto_resume.py`, `gateway/run_auto_resume.py`, `gateway/run_resume_evidence.py`, `gateway/fork_ext/drain_resume.py`, `gateway/session_settlement_recovery.py`.

**Boot recovery becomes:** for each turn of an older epoch that is not terminal, a `user_stop` is closed and never resumed; a turn with a stored reply goes to the delivery ledger; anything else is resumed as a new turn with `resume_of` set, up to the attempt limit.

**One behaviour to change.** On the candidate a cut turn becomes `unknown` and blocks its queue until someone resolves it. The owner's standing rule is that an interrupted turn always continues after a restart and a stopped one never does. G1-13 must settle `unknown` chat turns itself (`resolve_unknown(owner_settle=True)`) and then resume them.

**Deletable, 343 lines.** `_crash_left_reply` 51, `_boot_resume_skip_cause` 47, `has_resumable_work` 46, `user_stop_blocks_resume` 39, `_stable_turn_rowid` 37, `suspend_recently_active` 33, `classify_boot_resume_at_shutdown` 27, and the four marker methods in `session_lifecycle.py` 63.

**Must stay.** `assess_interrupted_turn` and its two tool lists (145 lines). A record can say that a turn was cut. It cannot say whether a half-finished tool call took effect. This is a safety check before repeating work.

**Order:** G1-01, G1-11, G1-14, G1-13, G1-28. **Switch:** `turn_facts`.

## 6. Fault 3: the queued message

**Measured.** 2,653 inbound messages in 4.1 days: 1,788 started a turn at once, 644 were steered into a running turn, 155 were queued, 49 were steers the turn never read and that were queued again, 11 were held, 5 were merged and 1 was refused.

On main, a restart writes queued items in two formats. One is replayed as a new turn. The other (`shutdown_flush.py`) is only added to the transcript as a row, so that message gets no answer of its own.

**Record.** The `session_admissions` row, plus one `admission_facts` row for what our features need (section 14).

| Feature today | On the durable queue |
|---|---|
| Queue survives a restart (spool files) | Already true |
| Stop holds the queue | Exists (`hold_queue`) |
| Steer and leftover steer | Exists; an unread steer returns to its own place |
| `/queue rm`, `clear`, `edit`, `run` | Exist as cancel, replace and release |
| `/queue move` | New: `rank` |
| A person's message runs before wakes | New: `author_kind` in the claim order |
| One queued wake per card, and the digest | New: `coalesce_key` |
| Separate limits for people and wakes | New: count by `author_kind`; the present limit is 32 per session for all |

**Claim order:** redirects, then people, then `rank`, then `seq`. This changes one `ORDER BY` in `persistence/sqlite/authority/_admission_store.py:225` and its mirror in `gateway/session_queue_hold.py`.

**If the store refuses a write,** the sender gets the existing "not saved, send again" reply. The message is not kept in memory, because that would bring back a second queue.

**Deletable, 582 lines.** Queue placement and in-flight marks in `queue_mgmt.py` 207, the spool in `restart_followups.py` 178, `_provenance_lock` 86, `_rescue_orphaned_overflow` 37, `leftover_steer_is_internal` 29, `mark_platform_message_held` 15, `flush_overflow_to_file` 21, and the switch itself 9. The three functions `flush_pending_to_file`, its async form and `_flush_value` (106 lines) stay: they save messages when the database cannot be written.

**Must stay.** The admission flags are trust data: the sender is a bot, was allowed by role, or came through the authenticated relay. The spool signs them with a key. On the durable path `gateway/session_envelope.py` leaves delegated trust out and checks it again on replay, which is the stricter rule. Also stays: photo-burst merging and the card-number mask before a message is stored.

**Order:** G1-01, G1-10, G1-11, G1-12, G1-26, G1-27. **Switch:** `gateway.chat_queue_in_process`, per profile. Going back is safe only when the durable queue is empty, so the drill must include a drain.

## 7. Fault 4: the session id used as the conversation

**Measured.** Of 94,469 sessions in the five profile databases that have routes, one ended by compression rotation, in the Aegis profile in June 2026. `compression.in_place` defaults to true. The chasing code runs, but it finds nothing to chase.

**Record.** D3's conversation id. Holders that outlive a `/new` store it instead of a session id.

**Readers to convert.** None as separate work. Cards and wakes move in D3; process and delegation events move in G1-22.

**Deletable.** 142 lines in the gateway, all of them upstream's: `_resolve_compression_lineage_target` 32, `_migrate_transcript_queue_to_child` 22, `advance_compression_session` 21, `_compression_tip_for_session_id` 17, `_restore_telegram_thread_id_after_split` 16, `_heal_compression_tip_locked` 13, `_rebind_turn_lease` 13, `_follow_reroutes` 8. I recommend leaving them and closing the mode instead (decision 3).

**Must stay.** Reading old transcripts that were split before in-place compaction, and `/branch`, which makes a new session on purpose.

**Order:** G1-25. **Switch:** `compression.in_place` itself.

## 8. Fault 5: notices without a kind

**Measured.** Wakes are finished: no unlabelled wake was logged in 4.1 days. In the same period 486 route-change lines were dropped or sent elsewhere by a filter that recognises them by their opening words. `SendResult.error_kind` exists with seven values, but the ledger does not store it and reads the error text again.

**Record.** `NoticeText`, a string subclass with a `kind` (section 14). `DiagnosticText` and `WaitNoticeText` in `gateway/warning_notifications.py` already work this way, and plugins that expect a plain string keep working. The delivery ledger gets the columns `error_kind` and `retry_after`.

**A lost kind.** Joining or formatting a `NoticeText` gives a plain string. The reader then returns `other`, which is posted. A mistake shows one line too many and never hides one.

**Writers.** The status emitters in `agent/` (about 30 files call one). Only the producers of the kinds that are filtered today need to change: route changes, compaction, retries and helper-model failures.

**Readers to convert.** `gateway/run.py`, `gateway/run_turn_progress.py`, `gateway/response_filters.py`, `gateway/delivery_ledger.py`, `persistence/authority/coordination.py`, `gateway/run_busy.py`, `gateway/run_goals.py`.

**Deletable, 142 lines.** The two status regexes and their builder 48, route-change and compaction matching 19, goal text matching 12, wake fallback 10, flood and dead-channel text matching 29, Discord history patterns 24.

The Discord patterns exist for messages that old gateway versions already posted. They can go once the history window the adapter reads back no longer reaches those messages.

**Must stay.** Reading Telegram's own flood wording at the adapter edge, secret redaction, and the silence marker the model writes.

**Order:** G1-05, G1-06; G1-07; G1-09, G1-08. **Switches:** `notices`, `send_errors`.

## 9. Fault 6: the routing index in two places

**Measured.** The database and `sessions.json` hold the same 975 keys with the same session ids. The file is 2.7 MB and is rewritten on each structural change. A blocked write of it caused the seven-minute outage of 2026-09-20.

**Why it still exists.** Scripts outside the gateway open it: 11 maintained files in hermes-home and 7 in hermes-skills. Inside the repo only `mirror.py`, `channel_directory.py`, `hermes_cli/status.py` and the profile repair tool do.

**Record.** `gateway_routing` in `state.db`, which is already primary.

**Reader for scripts.** One helper in hermes-home, `scripts/lib/session_routes.py`, that opens the database read-only and returns the same shape as the file. It raises when the database cannot be read. It never returns an empty index in that case, because callers use "no row" to decide that a chat is dead.

**Two writers outside the gateway.** `phantom-strip.py` and `sessions-archive.py` change the file while the gateway holds the index in memory. They must go through the gateway or run only while it is stopped.

**Deletable, 197 lines.** The background writer thread and its queue in `session.py` 148, save and reconcile in `session_persistence.py` 35, `_build_from_sessions_json` 14, plus the JSON branch inside `mirror.py`.

**Must stay.** The one-time import of the file for an old install, and the check that a route's session has not ended.

**Order:** G1-16 at any time, G1-17 after it, G1-18 after the merge, then G1-19. **Switch:** `gateway.write_sessions_json`.

## 10. Fault 7: the model choice

**Measured.** 289 chat pins. 236 routes also carry an identity copy and 225 of them a second, older copy. 235 agree with the pin, none disagree, and one has no pin.

**Record.** The pin store (`gateway/chat_model_pins.py`), unchanged. It is keyed by chat on purpose, so that a new session or another participant keeps the choice. NULL still means "cleared".

**Writer.** `/model` and the session model tool, through `ChatModelPins.set`.

**Readers to convert.** `gateway/session.py`, `gateway/run.py`, `gateway/run_agent_cache.py`, `gateway/run_turn_prepare.py`, `gateway/slash_commands_model.py`. The turn resolves credentials when it starts and keeps nothing afterwards.

**Deletable, 146 lines.** `_rehydrate_session_model_override` 90, `_rehydrate_session_overrides` 47, `sanitize_model_override` 9.

**Must stay.** The rule that a malformed pin stops the turn instead of using the default, `sanitize_model_override_identity` (it keeps secrets out of the store), and the one-turn override.

**Order:** G1-20, whose first step seeds the one missing pin. **Way back:** revert; the old fields stay readable for one release.

## 11. Fault 8: the restart record

**Measured.** 1,248 of the 1,249 ledger rows already carry a token that names the restart. The last 30 days hold 239 rows for 78 restarts. The function that records a restart the gateway asks for itself has left no row in this ledger at all.

**Record.** No new store. The token becomes `restart_id`:

1. A restart requested from outside already writes an `intent` row with the token and the target process id. The gateway reads it for its own process id today.
2. At shutdown the gateway writes `restart_id` into `state/gateway.lifecycle.json`. If it starts the restart itself, it makes the id.
3. The watchdog writes the blocked code location into the same file before it exits.
4. The next boot looks up the ledger by id.

**After a hard kill** no id was written. The boot then uses the newest row aimed at that process id. The 180-second time window goes away.

**Readers to convert.** `gateway/fork_ext/unclean_restart_notice.py`, `gateway/lifecycle_ledger.py`, `gateway/shutdown_watchdog.py`. Turns get the same id through `turn_facts.restart_id`.

**Deletable, 166 lines.** `read_planned_restart` 94 (about ten lines remain), `read_last_event_loop_blocked_site` 29, `planned_restart_detail` 21, `read_planned_restart_for_sentinel` 20, `_pid_rank` 2.

**Must stay.** Reading the operating system's log for a kill nobody announced, and the strict match before a request may shorten a live wait.

**Order:** G1-15. **Switch:** `restart_id`.

## 12. Fault 9: attachments in the reply text

**Measured.** In seven days 310 assistant rows named 406 files with `MEDIA:`. 384 of those files still exist. The tag works; the cost is that several places parse the text again and must guess whether a tag was meant.

**Record.** `ParsedReply`: the text without its directives, and a list of `Attachment`. It is made once, when the turn's final text is known, and the list is stored in `turn_facts.attachments_json`.

**Readers to convert.** `gateway/platforms/base.py`, `gateway/stream_consumer.py`, `gateway/run_turn_runner.py`, `gateway/run_media_append.py`, `gateway/outbound/send.py`, `gateway/run_background.py`, `cron/scheduler_delivery.py`, `cron/delivery_queue.py`. `gateway/kanban_watchers.py` belongs to D3 and keeps the old function name, which stays as a thin wrapper.

**Deletable, 57 lines.** `_history_media_paths_for_session` 37, which scans the transcript to avoid sending a file twice, and `_mask_json_string_media` 20, which guards against old tool output. Neither is needed when only the final reply is parsed.

**Must stay.** The parser, its masks for code and quotes, and above all the check that a path may be sent. That check is a trust boundary: the model must not be able to send any file it can name.

**Order:** G1-23, G1-24. **Switch:** `reply_attachments`.

## 13. Fault 10: the delivery endpoint, and the turn id on tool calls

### Endpoint

**Measured.** The live gateway runs one bot per platform. None of the 975 routes has a `transport_profile`, and all 500 ledger rows name the default bot. The fault can only show on a gateway that serves several profiles or uses the relay.

**Record.** No separate table. D3's `conversations` row has the endpoint fields (`transport_profile`, `scope_id`, `chat_id`, `thread_id`). Events and ledger rows store the `conversation_id`.

**Readers to convert.** `gateway/run_notifications.py`, `gateway/run_shutdown.py`, `gateway/run_voice.py`, `gateway/outbound/send.py`.

**Deletable, 100 lines.** `_build_process_event_source` 79 and `_shutdown_notification_target` 21 become one lookup.

**Must stay.** The relay's learning of tenant and user (`_capture_scope`), because the connector accepts only what it has seen; the profile check in `authz_mixin.py`; and the Telegram topic recovery, because Telegram leaves the topic out.

**Order:** G1-22. **Switch:** `conversation_address`.

### Turn id

**What exists.** Every turn has an id (`agent/turn_facade.py:99`). It reaches our tool hooks, the cost ledger and the approval context. It stops at `tools/mcp/handlers.py:536`, where the MCP call is made without it. That is why the voice hub matches tool calls by arguments and time.

**Change.**

1. `run_conversation` accepts a `turn_id`. The gateway passes the `turn_facts` id. Other callers keep the id made today.
2. The MCP call carries the id in `_meta`, only for servers whose config says `send_turn_id: true`. Today's id contains the session id, so it must not go to an outside vendor's server by default.
3. The API accepts `X-Hermes-Turn-Id` from a caller with an API key. It is stored and returned as `client_turn_id`, beside our own id, so a caller cannot overwrite ours.
4. The bridge gets `x-hermes-turn-id` on the same lanes that already get `x-hermes-call-id`.

**Order:** G1-02, then G1-03 and G1-04. **Way back:** remove the server flag. An unknown header or `_meta` key is ignored by the receiver.

## 14. Pinned interface

Two tables in the profile's `state.db`, in the same file as `session_admissions`, so that a claim and its facts commit together. They have no foreign key, because the admission row is later reduced to a tombstone. Both are pruned by age with the admissions.

```sql
CREATE TABLE admission_facts (
  admission_id TEXT PRIMARY KEY,
  author_kind TEXT NOT NULL CHECK (author_kind IN
    ('person','wake','goal','cron','api','plugin','resume')),
  wake_kind TEXT,                    -- gateway/wake_kind.py vocabulary; NULL for a person
  coalesce_key TEXT,                 -- 'card:<id>' or 'digest'; one queued row per key
  rank REAL,                         -- NULL = use seq; set only by /queue move
  conversation_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL);
CREATE INDEX idx_admission_facts_coalesce ON admission_facts(coalesce_key)
  WHERE coalesce_key IS NOT NULL;

CREATE TABLE turn_facts (
  turn_id TEXT PRIMARY KEY,          -- 'trn_' + 16 hex; contains nothing else
  session_id TEXT NOT NULL,
  head_admission_id TEXT NOT NULL,
  owner_epoch INTEGER NOT NULL, generation INTEGER NOT NULL,
  conversation_id TEXT NOT NULL DEFAULT '',
  cause TEXT NOT NULL,               -- author_kind of the head
  resume_of TEXT, attempt INTEGER NOT NULL DEFAULT 1,
  stop_cause TEXT CHECK (stop_cause IN
    ('user_stop','user_reset','superseded','restart','timeout','crash')),
  restart_id TEXT, client_turn_id TEXT,
  user_row INTEGER, reply_row INTEGER,   -- messages.id
  attachments_json TEXT,
  started_at REAL NOT NULL, ended_at REAL,
  UNIQUE (session_id, owner_epoch, generation));

-- delivery_obligations, added columns, NULL on old rows
--   error_kind TEXT, retry_after REAL, conversation_id TEXT, turn_id TEXT
```

A message that absorbed a person's message counts as `person`. `stop_cause` is NULL for a turn that ended by itself.

```python
# persistence/gateway/turn_facts.py  (Protocol; SQLite in persistence/sqlite/gateway/turn_facts.py)
class TurnFactsRepository(Protocol):
    def note_admission(self, *, admission_id, author_kind, wake_kind=None,
                       coalesce_key=None, conversation_id="") -> None      # idempotent
    def move(self, *, admission_id, before: str | None) -> bool            # None = to the end;
                                                                           # False: not queued
    def queued_with_key(self, *, session_id, coalesce_key) -> str | None
    def begin(self, *, session_id, head_admission_id, owner_epoch, generation,
              cause, conversation_id="", resume_of=None, client_turn_id=None) -> str
    def discard(self, *, turn_id) -> bool                  # only from return_claim
    def stop(self, *, turn_id, cause, restart_id=None) -> bool   # first cause wins; False: already set
    def finish(self, *, turn_id, user_row, reply_row, attachments=()) -> bool
    def get(self, turn_id) -> TurnFacts | None
    def cut(self, *, before_epoch) -> list[TurnFacts]      # ended_at IS NULL, older epoch

# agent/notice_text.py
class NoticeKind(StrEnum):
    ROUTE_CHANGE; COMPACTION_PROGRESS; COMPACTION_DONE; RETRY; AUX_FAILURE; WAIT; OVERFLOW; OTHER
class NoticeText(str):                  # .kind: NoticeKind, .subject_id: str | None
def notice_kind(message) -> NoticeKind  # a plain string -> OTHER; never raises

# gateway/reply_attachments.py
@dataclass(frozen=True)
class Attachment: path: str; as_voice: bool; as_document: bool; source: Literal["tag", "bare_path"]
@dataclass(frozen=True)
class ParsedReply: text: str; attachments: tuple[Attachment, ...]
def parse_reply(text: str) -> ParsedReply    # does not check permission; the sender still must

# hermes_cli/conversations.py  (added to D3-01's module by G1-21)
@dataclass(frozen=True)
class Address: platform: str; scope_id: str; chat_id: str; thread_id: str; participant_id: str
def address_of(source, *, shared: bool) -> Address
def by_address(profile: str, address: Address) -> Conversation | None

# agent/turn_facade.py
def run_conversation(..., *, turn_id: str | None = None)   # None -> today's id

# hermes-home scripts/lib/session_routes.py
def routes(home) -> dict[str, dict]     # raises RoutesUnavailable; {} only for a read, empty index
```

Wire names: `_meta` keys `hermes/turn_id` and `hermes/client_turn_id`; request and response header `X-Hermes-Turn-Id`, 1 to 64 characters from `[A-Za-z0-9_.:-]`, otherwise HTTP 400; bridge header `x-hermes-turn-id`.

**A failed read is never an empty answer.** `None`, `[]` and `False` mean the store was read. A store that cannot be read raises an error from `persistence/core/errors.py`. The drain then claims nothing and retries, as it does today for a locked store.

## 15. Owner decisions

**Decision 1: which queue our chats use.**
Problem: two queues now exist side by side. Of 2,653 messages in 4.1 days, 215 were queued, held or put back, in memory. About 580 lines exist to place, rescue and spool them.
- A. Move chats to upstream's durable queue, one profile at a time, Aegis first. Catch: the order of queued messages depends on new code, and a mistake shows up in your own chats.
- B. Keep our in-memory queue for good. Catch: every upstream merge must keep both queues working, and the restart spool stays.
- C. Move only wakes, and keep people's messages in memory. Catch: one chat would then have two queues, and their order can only be guessed.

Recommendation: **A**, after a replay of recorded queue traffic gives the same order.

**Decision 2: build before or after the upstream merge lands.**
Problem: the merge changes 503 files under `gateway/`, including nearly every file this design edits. Its landing card waits for twelve repair cards that are running today.
- A. Wait for it, and start only the two slices outside this repo (G1-16, G1-17). Catch: most of this wave stands still until the merge is on main.
- B. Build on the merge candidate now. Catch: slices and repair cards edit the same files at the same time.
- C. Build on main now. Catch: most slices must be written twice, and the durable queue is not there at all.

Recommendation: **A**.

**Decision 3: the old compaction mode that starts a new session.**
Problem: it was used once in 94,469 sessions, but 142 lines in the gateway follow its session changes.
- A. Delete the mode and its code. Catch: it is upstream's code, so each merge would conflict there.
- B. Refuse the setting on our gateways and leave the code. Catch: the lines stay, unused.
- C. Leave it as it is. Catch: one config line brings the fault back.

Recommendation: **B**.

**Decision 4: how an agent attaches a file.**
Problem: 310 replies in seven days attached files by writing `MEDIA:` and a path. 384 of 406 paths still exist, so it mostly works.
- A. Give agents an attach tool. Catch: every agent's prompt gets longer, all prompt caches are rebuilt once, and the text form must stay for models without tools.
- B. Keep the text form and parse it once into a list. Catch: a badly written path is still possible.
- C. Leave it. Catch: each new sender parses the text again.

Recommendation: **B**.

## 16. Risks

1. **Message order and loss at the queue switch.** People's messages, steers, holds and wakes all change path at once for a profile. G1-26 must replay recorded traffic and include a restart, a Stop and a way back before the first live profile is switched.
2. **A cut turn that blocks its chat.** Upstream leaves such a turn `unknown` and stops the queue. If G1-13 misses a case, a chat goes silent after a restart. The drill must kill the gateway in the middle of a turn and see the chat answer again.
3. **Moving ground.** The upstream merge, D3 and this wave all edit `gateway/session.py`, and D3 was carved against main. D3-08 names `hermes_state_gateway.py`, which the merge deletes. The other designs written today against main need the same check.

Smaller: 174 test files name the in-memory queue fields and 226 name the running-agent table, so G1-27 is mostly test work.

## 17. Where the audit was wrong or is out of date

- **Weights.** It estimated about 8,750 lines across the ten issues. The named functions measure about 2,070 deletable lines on the candidate, counting the 142 of fault 4 that I recommend leaving.
- **Issue 1.** It describes one chat with several keys that differ in type. Live data has none. Some of its grep matches are not session keys, for example `plugins/platforms/telegram/adapter.py:7305`.
- **Issues 2 and 3.** Correct for main. It did not look at the upstream merge, which already has the table it asks for.
- **Issue 4.** It treats rotation as active. In-place compaction is the default, and rotation has happened once.
- **Issue 5.** It asks for typed send errors; `SendResult.error_kind` already exists. The wake fallback it lists did not fire in 4.1 days.
- **Issue 6.** It says the copies diverge. They are identical today, and an off switch exists.
- **Issue 7.** It suggests copies that may disagree. None do.
- **Issue 8.** It says there is no single id. The ledger has one on all but one row. What is missing is the id in the shutdown record.
- **Issue 10.** Real in the code, but it cannot show on the present single-bot gateway.
- **Lane 1, issue 3.** It says tool calls have no turn id because the gateway has none. The id exists and is dropped at the MCP call.
- **Counts.** Four of its greps give slightly different numbers at current main: 33 instead of 32 (issue 1), 87 instead of 84 (issue 2, second grep), 73 instead of 70 (issue 9), 88 instead of 86 (issue 10). The others match: 278, 145, 34, 127 and 130.

## 18. Not reached

- `session_authority.py`, `session_ingress.py` and `run_turn_runner.py` on the candidate were read in part only. G1-11 should start by reading them in full.
- The bodies of the Telegram, Matrix and Slack adapters, and the hosted-room files.
- A1, V1 and B1 had not published their notes when I looked, so the turn id names here have not been agreed with them.
- hermes-home and hermes-skills readers were found by grep and confirmed on the matching lines, not read in full.
- No slice test was run. The "red on main" column says what should fail, from reading the code. For slices on candidate files, "main" means main after the merge.

## 19. Carve table

Tab separated. Owned files are the files a slice may edit, plus its own new test file. Two slices share a file only when one depends on the other; a script checked this over the whole table, and that every existing file is present on the candidate or in its own repo. `PARITY` means the upstream merge is on main (t_180ce439). `D3-xx` are slices of PR 1275. Numbers in the last column are the decisions in section 15.

28 slices: 4 S, 11 M, 13 L. The longest chain inside G1 is 9 slices. G1-16 can start today, then G1-17. After the merge, G1-02, G1-05, G1-07, G1-15, G1-18 and G1-25 can start at once.

```tsv
slice id	title	repo	owned files	depends on	test red on main, green after	size	owner decision
G1-01	Skeleton: admission_facts and turn_facts, repository, switch names	hermes-agent	new persistence/gateway/turn_facts.py, new persistence/sqlite/gateway/turn_facts.py, new tests/contracts/_reference/gateway/turn_facts.py, persistence/sqlite/services.py, persistence_assembly.py, hermes_cli/config_defaults.py	PARITY D3-00	tests/contracts/gateway/test_turn_facts_contract.py: begin then discard leaves no row; the first stop cause wins; an unreadable store raises	M	yes (2)
G1-02	The agent accepts a turn id and MCP calls carry it	hermes-agent	agent/turn_facade.py, tools/mcp/handlers.py	PARITY	tests/tools/test_mcp_turn_id_meta.py: a flagged server receives hermes/turn_id equal to the id given to run_conversation; an unflagged server receives none	M	no
G1-03	The API accepts and returns the caller's turn id	hermes-agent	gateway/platforms/api_server.py, gateway/platforms/api_server_runs.py, gateway/platforms/api_server_openai_routes.py, gateway/session_api_turn.py	G1-02	tests/gateway/test_api_client_turn_id.py: a header value comes back on the response and in the MCP _meta; a bad value gives 400	M	no
G1-04	The bridge gets the turn id beside the call id	hermes-agent	agent/fork_ext/relay_headers.py	G1-02	tests/agent/test_relay_turn_id_header.py: a bridge request carries x-hermes-turn-id; a direct vendor request does not	S	no
G1-05	Notice kinds at the producers	hermes-agent	new agent/notice_text.py, gateway/warning_notifications.py, agent/status_output.py, agent/chat_completion_helpers.py, agent/fallback_notice.py, agent/codex_tier_notice.py, agent/conversation_compression.py, agent/conversation_compression_codex.py, agent/turn_context_compaction.py, agent/turn_recovery.py, agent/turn_retry_receipt.py	PARITY	tests/agent/test_notice_kinds.py: each producer's text has its kind; a reworded route line keeps ROUTE_CHANGE	M	no
G1-06	Status filters read the kind	hermes-agent	gateway/run.py, gateway/run_turn_progress.py, gateway/run_status_filter.py, gateway/response_filters.py	G1-05	tests/gateway/test_notice_filter_by_kind.py: a route line with new wording is muted in a page channel; a person's text that starts with the old wording is not	M	no
G1-07	The delivery ledger stores the error kind	hermes-agent	gateway/delivery_ledger.py, persistence/authority/coordination.py, persistence/authority/undelivered.py, persistence/sqlite/authority/coordination.py, persistence/sqlite/gateway/_delivery_ledger.py	PARITY	tests/gateway/test_delivery_error_kind.py: a rate-limited row waits for retry_after whatever its text says	M	no
G1-08	Goal and wake items are known by their kind	hermes-agent	gateway/wake_kind.py, gateway/run_goals.py, gateway/run_busy.py, hermes_cli/goals/manager.py	PARITY G1-09	tests/gateway/test_goal_kind_not_text.py: a person's message that quotes the goal prompt is not treated as a goal item; the deadman tier comes from metadata	M	no
G1-09	The review deadman sends card id and tier as fields	hermes-home	scripts/lib/review_deadman_core.py	D3-14	tests/test_review_deadman_fields.py: the wake request has card_id and wake_sub without reading its text	S	no
G1-10	Durable queue order: people first, move, one wake per key	hermes-agent	persistence/authority/admissions.py, persistence/sqlite/authority/_admission_store.py, persistence/sqlite/authority/admissions.py, tests/contracts/_reference/_authority.py, gateway/session_queue_hold.py	G1-01	tests/contracts/authority/test_admission_order_contract.py: a person admitted after two wakes is claimed first; a moved row keeps its place after reopening the store	L	yes (1)
G1-11	Admit, claim and settle write the facts	hermes-agent	gateway/session_ingress.py, gateway/session_authority.py, gateway/session_envelope.py, gateway/run_turn_runner.py	G1-02 G1-10	tests/gateway/test_turn_facts_live.py: a chat turn has cause, question row and reply row, and the agent ran under the same turn id	L	no
G1-12	Queue verbs, digest, limits and Stop on the durable queue	hermes-agent	gateway/queue_mgmt.py, gateway/run_busy.py, gateway/slash_commands.py, gateway/inbox_log.py	G1-08 G1-11	tests/gateway/test_queue_verbs_durable.py: with the in-process switch off, list, edit, rm, move, clear, add and run give the same replies and order as with it on	L	yes (1)
G1-13	Boot recovery reads turn facts and frees a cut chat	hermes-agent	gateway/run_startup.py, gateway/auto_resume.py, gateway/run_auto_resume.py, gateway/run_resume_evidence.py, gateway/session_settlement_recovery.py, gateway/fork_ext/drain_resume.py	G1-12 G1-14	tests/gateway/test_boot_recovery_turn_facts.py: a cut turn resumes once and the queue moves; a stopped turn with the same transcript does not resume	L	no
G1-14	Shutdown and timeout record why a turn ended	hermes-agent	gateway/run_shutdown.py, gateway/run_agent_cache.py	G1-11 G1-15	tests/gateway/test_turn_stop_cause.py: a drain timeout stores restart and the restart id; an inactivity cut stores timeout	M	no
G1-15	The restart id in the shutdown record	hermes-agent	gateway/lifecycle_ledger.py, gateway/fork_ext/unclean_restart_notice.py, gateway/shutdown_watchdog.py	PARITY	tests/gateway/test_restart_id_join.py: a drain longer than 180 s still reads as planned; a self-requested restart has an id and a ledger row	M	no
G1-16	Scripts read routes from the database	hermes-home	new scripts/lib/session_routes.py, scripts/lib/gateway_wake.py, scripts/lib/operator_home.py, scripts/deploy-window.py, scripts/orch-session-restart.py, scripts/organic-429-watcher.py, scripts/phantom-strip.py, scripts/sessions-archive.py, scripts/model-slot-sweep.py, scripts/migrate-session-model-pins.py, profiles/aegis/scripts/ace-inbound-watch.py, profiles/aegis/scripts/lcm-prune-dead-sessions.py	none	tests/test_session_routes.py: with sessions.json absent, gateway_wake finds the live session; an unreadable database raises	L	no
G1-17	Skill scripts read routes through the helper	hermes-skills	ang-lifecycle/self-directed-goal/scripts/selfgoal.py, general/scheduler/scripts/notify.py, hermes-harness/gateway-inbound-processing-stall/scripts/stuck-turn-probe.py, hermes-harness/model-rollout/scripts/audit-session-pins.py, hermes-harness/puppet-lane/scripts/bv2-smoke-lane.sh, hermes-harness/puppet-lane/scripts/puppet-lane.sh, hermes-harness/safe-gateway-restart/scripts/safe-restart.py	G1-16	test_notify_announce_guards.py: a session that exists only in the database passes rule 3	M	no
G1-18	In-repo readers stop opening sessions.json	hermes-agent	gateway/mirror.py, gateway/channel_directory.py, hermes_cli/status.py, hermes_cli/sessions_repair_profiles.py	PARITY	tests/gateway/test_no_sessions_json_reader.py: a misleading sessions.json changes no answer	S	no
G1-19	The JSON mirror off by default; delete its writer	hermes-agent	gateway/session.py, gateway/session_persistence.py, gateway/session_mutations.py, gateway/config.py, gateway/config_loader.py, hermes_cli/config_defaults.py	G1-01 G1-17 G1-18 D3-08	tests/gateway/test_routing_single_store.py: a route change writes no JSON file; an old install's file is still imported once	L	no
G1-20	The chat pin is the only stored model choice	hermes-agent	gateway/session.py, gateway/run.py, gateway/run_agent_cache.py, gateway/run_turn_prepare.py, gateway/chat_model_pins.py, gateway/slash_commands_model.py, gateway/session_state.py	G1-06 G1-14 G1-19	tests/gateway/test_model_pin_single_store.py: a stale copy on the route changes nothing; clearing the pin in another process takes effect on the next turn	L	no
G1-21	Inbound messages find their conversation by address	hermes-agent	hermes_cli/conversations.py, gateway/session.py, gateway/routing_identity.py, gateway/session_room_shape.py	G1-20 D3-08 D3-26	tests/gateway/test_conversation_by_address.py: a room that changes from dm to group keeps its conversation; a Matrix id with a colon round-trips	L	no
G1-22	Events, notices and ledger rows name the conversation	hermes-agent	gateway/run_notifications.py, gateway/run_shutdown.py, gateway/run_auto_resume.py, gateway/run_voice.py, gateway/outbound/send.py, gateway/delivery_ledger.py, persistence/sqlite/gateway/_delivery_ledger.py	G1-07 G1-13 G1-21	tests/gateway/test_event_endpoint_from_conversation.py: after a restart a process result reaches the right thread and bot with no key parsing	L	no
G1-23	The reply is parsed once into text and attachments	hermes-agent	new gateway/reply_attachments.py, gateway/platforms/base.py, gateway/stream_consumer.py, gateway/run_turn_runner.py, gateway/run_media_append.py, gateway/media_repair.py	G1-11	tests/gateway/test_reply_parsed_once.py: a MEDIA line inside an old tool result is never sent; a file is sent once when the reply was streamed	L	yes (4)
G1-24	Other senders use the parsed reply	hermes-agent	gateway/outbound/send.py, gateway/run_background.py, cron/scheduler_delivery.py, cron/delivery_queue.py	G1-22 G1-23	tests/cron/test_delivery_parsed_reply.py: cron and chat give the same attachments for the same text	M	no
G1-25	Refuse the rotating compaction mode	hermes-agent	agent/agent_init.py	PARITY	tests/agent/test_compaction_rotation_refused.py: in_place false logs one error and compacts in place	S	yes (3)
G1-26	Queue switch drill: replay, restart, Stop, way back	hermes-agent	new evals/gateway_queue_switch/replay.py, new docs/ontology/g1-queue-switch-drill.md	G1-12 G1-13	tests/gateway/test_queue_switch_replay.py: a recorded day gives the same order on both queues; a kill in mid-turn is answered after boot	L	yes (1)
G1-27	Delete the in-process queue and the restart spool	hermes-agent	gateway/platforms/base.py, gateway/queue_mgmt.py, gateway/run_busy.py, gateway/run_inbound.py, gateway/run_goals.py, gateway/run_turn.py, gateway/run_turn_persistence.py, gateway/run_shutdown.py, gateway/run_watchers.py, gateway/run_adapters.py, gateway/run_agent_cache.py, gateway/run_notifications.py, gateway/run_plugin_injection.py, gateway/run_runtime.py, gateway/run_runtime_init.py, gateway/run_config_loaders.py, gateway/run.py, gateway/session_state.py, gateway/shutdown_flush.py, gateway/wake.py, gateway/fork_ext/restart_followups.py	G1-20 G1-22 G1-23 G1-26	tests/gateway/test_no_in_process_queue.py: no gateway module names the pending slot, the overflow list or the held list	L	yes (1)
G1-28	Delete the turn markers and the transcript-tail rules	hermes-agent	gateway/session.py, gateway/session_lifecycle.py, gateway/auto_resume.py, gateway/run_startup.py, gateway/run.py, gateway/run_inbound.py, gateway/resume_requests.py, gateway/fork_ext/drain_resume.py	G1-21 G1-27	tests/gateway/test_no_turn_state_on_route.py: a route entry has no turn or stop fields, and the restart drill still passes	L	no
```
