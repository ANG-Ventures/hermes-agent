# Session Storage

Hermes Agent uses a SQLite database (`~/.hermes/state.db`) to persist session
metadata, full message history, and model configuration across CLI and gateway
sessions. This replaces the earlier per-session JSONL file approach.

The agent's gateway is the **only writer of canonical sessions**: `hermes chat`,
the TUI, Desktop (local), the API server, ACP, cron, Bot Chat and Kanban workers are
clients that admit input to its session authority over `/api/ws` (see
[Gateway local sessions](./gateway-local-sessions.md)). Out-of-process managed
workers write through that owner (`RuntimeSessionStore` RPC), never by opening
`state.db` for transcript writes themselves.

Source files: the storage contracts in `persistence/`, the entry point `persistence_assembly.py` (`open_persistence`, `open_persistence_reader`), and the SQLite backend in `persistence/sqlite/` (schema, FTS, search, compression, portability, gateway, ...)

## Hermes home and agent isolation [#hermes-home-and-profile-isolation]

`get_hermes_home()` is the authoritative filesystem resolver for state and
configuration. It uses a context-local override first, then the `HERMES_HOME`
environment variable, and finally the platform default (`~/.hermes` on macOS
and Linux; `%LOCALAPPDATA%/hermes` on Windows). Consequently, the default
database is always `get_hermes_home() / "state.db"`, not a path that callers
should hard-code as `~/.hermes/state.db`.

Named agents are isolated directories: an agent named `coder`, for example,
uses `<default Hermes root>/profiles/coder/` and therefore has its own
`state.db`, configuration, logs, and other agent-scoped state. A process that
creates a database, reads configuration, or starts a child process for a
agent must retain or pass that agent's `HERMES_HOME`; falling back to the
default root mixes the wrong agent's state into the operation.

The CLI bootstrap calls `_apply_profile_override()` before importing the rest
of Hermes. An explicit `--profile`/`-p` resolves that agent and writes the
resolved directory to `HERMES_HOME`. Without an explicit selector, a
agent-specific `HERMES_HOME` is preserved; otherwise the bootstrap can use
the default root's active-agent selection. `HOME` only determines the
platform default used when no context override or `HERMES_HOME` is available.
Changing `HOME` is not a safe way to select a named agent. In particular, a
subprocess that drops `HERMES_HOME` can fall back to the default agent even
when another agent is active, so subprocess spawners should pass
`HERMES_HOME` explicitly.

Use `display_hermes_home()` only for user-facing text. It formats the resolved
home relative to the user's home directory when possible (for example,
`~/.hermes/profiles/coder`); it does not provide a separate resolution rule.

### Test isolation guard

Tests must use a temporary `HERMES_HOME` or an explicit temporary database
path. The live-system guard raises before a test-context process opens a
production `state.db` under the real default Hermes root or a real named
agent, preventing fixture data or SQLite side effects from reaching a live
installation.

`HERMES_STATE_DB_GUARD_BYPASS=1` is a test-only escape hatch for a spawned
child process that genuinely must access the live database. The equivalent
in-process escape hatch is `@pytest.mark.live_system_guard_bypass`. Do not set
either bypass in normal Hermes commands, development shells, or application
configuration: it disables the guard (a hard `RuntimeError`) that protects live
session history, and a shell that exports it hands the bypass to every later
pytest run.

### Desktop agent isolation and compaction generations [#desktop-profile-isolation-and-compaction-generations]

Each named agent stores its transcript in its own `$HERMES_HOME/state.db`,
including when one process (the multiplex gateway, or a `hermes serve`) serves several agents. In-session
agent rebuilds (Bot Chat capability refresh and `tools.configure`) must retain
that session's database handle and bind its agent home during construction.
Releasing the outgoing agent must not close the handle inherited by its replacement.
`tools.configure` resolves configuration from the live session's `profile_home`,
even when the client supplies only `session_id`. Rebuilds prepare model configuration
before allocating a replacement, then install the agent and transfer ownership
together; preparation failure leaves the existing agent responsible for teardown.
Explicit agents that cannot be resolved or whose directory has disappeared fail
before accessing launch configuration or history. A stale `tools.configure`
session ID likewise returns `session not found` without changing configuration;
omitting the session ID still supports the global settings operation.

In-place compaction archives old rows with `active=0` and inserts the retained
context as `active=1` rows. A protected message can therefore legitimately appear
in both generations with identical content and timestamp. Do not delete these
archive rows as duplicates. Diagnose duplicate *live* writes using `active=1`,
and check the database's agent as well as the session ID when investigating
history that appears to revert.



## Codex app-server input ownership

The agent persists an accepted user input before starting its Codex turn. Codex
then projects that input as a leading `userMessage` notification. At the runtime
splice boundary, Hermes excludes only that leading item when it exactly matches
the text serialized into `turn/start`, including rich-input coercion. Later or
nonmatching user events remain intact, as do separately accepted identical turns.
This also applies to synthetic/keyless input; it does not depend on a platform
message ID. Existing historical duplicates are not rewritten. The gateway skips
its transcript write when the agent reports that it owns persistence.

## Gateway exception-path input ownership

A gateway exception can occur before agent construction or after its input reaches
SQLite. The gateway gives the accepted input an owner marker in the existing
`display_metadata` sidecar and passes it through the agent's normal persistence
path. Provider messages never contain this metadata. Platform markers namespace
the inbound message ID by platform, agent, scope, chat, and thread; the original
`platform_message_id` remains unchanged for quote/reply resolution. Keyless turns
receive a fresh marker, even for identical text and timestamps.

The exception writer probes only for that marker, following the published reroute
and canonical live compression successor, then compression ancestors. Active rows
and compaction archives count; undone rows, observed input, and unrelated writers
do not. An unrelated process writing the same session cannot suppress this turn.
No whole-history baseline or archived message-body allocation is needed. Failed
ownership reads do not authorize a speculative append; ordinary history-read
failures retain the existing history-unavailable response.

Normal agent-owned persistence is unchanged. This is failure-writer arbitration,
not universal exactly-once delivery, content deduplication, or a schema migration.
Historical rows are not rewritten; unmarked historical inputs cannot establish
ownership for a redelivered event.

## Architecture Overview

```
~/.hermes/state.db (SQLite, WAL mode)
├── sessions              — Session metadata, token counts, billing
├── messages              — Full message history per session
├── session_model_usage   — Per-model/per-task usage attribution rows
├── session_file_positions — What this file holds of a session's own file (only in a store prepared for `sqlite-sessions`)
├── session_id_blocks     — Blocks of 16,777,216 message ids handed to session files (only in a store prepared for `sqlite-sessions`)
├── messages_fts          — FTS5 virtual table (content + tool_name + tool_calls)
├── messages_fts_trigram  — FTS5 virtual table with trigram tokenizer (CJK / substring search)
├── state_meta            — Key/value metadata table
├── gateway_routing       — Gateway routing metadata
├── compression_locks     — Cross-process compression locking
├── async_delegations     — Async delegation bookkeeping
├── delivery_obligations  — Gateway outbox (owed replies); created lazily by gateway/delivery_ledger.py
├── runtime_epoch         — Session authority's owner epoch + instance id (one row)
├── session_admissions    — Durable per-session input FIFO (queued → started → terminal; unknown on owner loss)
├── worker_executions     — Managed worker/child/cron/kanban executions bound to a session and epoch
├── worker_receipts       — Ordered, digest-checked results a managed worker reported
└── schema_version        — Single-row table tracking migration state
```

`session_admissions`, `worker_executions` and `worker_receipts` reference `sessions`
with `ON DELETE RESTRICT`: deleting or pruning a session retires its terminal ledger
rows in the same transaction and refuses while work is live or `unknown`. An input that
was `started` when its owner died becomes `unknown` at the next owner start and is never
replayed; its later inputs wait until it is resolved (`prompt.resolve_unknown`).

The `runtime_epoch` row is the store's owner fence: the gateway captures it once at boot
and every write is checked against it, so bumping it is a takeover. Only the agent's lock
holder may take it over — `begin_runtime_epoch()` refuses a bump while another process
holds the agent's `gateway.lock` flock, because a stray bump leaves the running gateway
permanently behind the fence: every write on that store then fails with `stale_epoch` until
it restarts, and `/reset` does not recover it (#142330).

The takeover is also where a build adopts the store's saved state, so the same write first
checks that this build can read it (`persistence/sqlite/authority/state_compat.py`, rules in
`session_rules/state_compat.py`). A build cannot probe for saved state it does not know, so
a feature whose saved state an older build cannot interpret must declare it: it writes the
`state_meta` marker `state_compat.feature.v1.<name>` in the transaction that stores that
state, deletes it once the state drains, and adds `<name>` to `STATE_FEATURES`. The takeover
refuses with `IncompatibleSavedState` (`incompatible_saved_state`) when a marker names a
feature outside this build's `STATE_FEATURES`, or when the `state_compat.writer.v1` stamp (the
release that last took the store over) does not parse. The takeover's write rolls back with
the epoch and the store as they were, before any recovery or dispatch, and the refusal names
the blocking features or the unreadable stamp. A refused launch profile fails the boot; a
refused served secondary is parked and the gateway serves the others. (The schema setup every
writable open runs comes before the takeover and is not gated by the check.) A store this
build can read is taken over and stamped with this build in `state_compat.writer.v1`. Only a
build that has this check reads the markers, so they guard no move to a release older than this check.

`hermes sessions recover` copies the row-bearing tables above into the
recovered database (FTS indexes and `schema_version` are regenerated), including
the lazily-created `delivery_obligations` ledger when the source has one — its
row count is verified like `sessions`/`messages`. The four runtime-ledger tables
(`runtime_epoch`, `session_admissions`, `worker_executions`, `worker_receipts`) are
inventoried and reported as excluded, not copied: a partial ledger could replay
started effects or adopt another owner's workers. A full `hermes backup` restore keeps
the complete ledger for startup reconciliation instead.

Key design decisions:
- **WAL mode** for concurrent readers + one writer (gateway multi-platform)
- **FTS5 virtual table** for fast text search across all session messages
- **Session lineage** via `parent_session_id` chains (compression-triggered splits)
- **Source tagging** (`cli`, `telegram`, `discord`, etc.) for platform filtering
- Batch runner and RL trajectories are NOT stored here (separate systems)


## SQLite Schema

### Sessions Table

Abridged — see `SCHEMA_SQL` in `persistence/sqlite/_schema_ddl.py` (applied by `persistence/sqlite/_schema.py`) for the full current column list
(which also includes gateway routing metadata such as `session_key`, `chat_id`,
`chat_type`, `thread_id`, `display_name`, `origin_json`, `expiry_finalized`,
workspace fields `cwd` / `git_branch` / `git_repo_root`, handoff and
compression-failure fields, `profile_name`, `transport_profile` (the multiplex
bot that received the lane, nullable), `rewind_count`, `archived`,
`auto_archived` (set only by the idle sweep; a resume or compression
continuation clears a sweep-only archive, never a deliberate one), and
`pinned`):

```sql
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    user_id TEXT,
    model TEXT,
    model_config TEXT,
    system_prompt TEXT,
    parent_session_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT,
    message_count INTEGER DEFAULT 0,
    tool_call_count INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0,
    billing_provider TEXT,
    billing_base_url TEXT,
    billing_mode TEXT,
    estimated_cost_usd REAL,
    actual_cost_usd REAL,
    cost_status TEXT,
    cost_source TEXT,
    pricing_version TEXT,
    title TEXT,
    api_call_count INTEGER DEFAULT 0,
    -- ... additional gateway/workspace/handoff/compression columns ...
    prompt_cache_clock TEXT,  -- JSON of the latest prompt-cache event (agent/prompt_cache_clock.py)
    FOREIGN KEY (parent_session_id) REFERENCES sessions(id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_title_unique
    ON sessions(title) WHERE title IS NOT NULL;
```

`prompt_cache_clock` is nullable JSON: the route (provider, normalized base URL, model), requested
and granted cache tiers, one coverage deadline per tier, the guaranteed and estimated ends,
confidence, send time, and the session's context generation when the last request read or wrote
the provider's prompt cache. It rides the same queued token-count batch as the usage counters (no
extra write on the turn loop). The context generation is the number of rows a compaction or prune
archived (`active = 0, compacted = 1`): it only grows, so a saved clock recorded before an in-place
compaction no longer validates after a restart; for a managed worker the owner stamps that count
onto the clock inside the usage receipt that carries it. A resumed agent restores the clock before its first
response is recorded, and the agentless `session.context_breakdown` reads it too, checked against
the row's persisted model and `model_config` provider/base URL so a `/model` switch reports
`unknown`. Every clock read is advisory: a failed store read reports `unknown` and never fails the
turn. Sessions stored
before the column fall back to the newest assistant row's timestamp (`assumed`, never guaranteed).

`user_id` is the principal on the other end of the session: messaging adapters
store the platform sender id, and `desktop` / dashboard sessions opened through
an authenticated `hermes serve` (OAuth or the basic username/password provider)
store the login as `<provider>:<user id>` (for example `basic:alice`). Sessions
with nobody behind them — anonymous loopback use, `subagent`, `cron`, `kanban`
— keep it empty. The value is set when the row is created and never inferred
later.

### Messages Table

Abridged — the full schema also includes `effect_disposition`,
`platform_message_id`, `observed`, `active`, `compacted`, `api_content`,
`display_kind`, `display_metadata`, `message_uid`, `absorbed_message_uids`,
`tool_call_uids`, `tool_call_uid`, and `origin`:

```sql
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    timestamp REAL NOT NULL,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_content TEXT,
    reasoning_details TEXT,
    codex_reasoning_items TEXT,
    codex_message_items TEXT
    -- ... additional display/compaction columns ...
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages(session_id, id);
```

Notes:
- Rows whose `session_id` has no `sessions` row belong to a deleted chat and are on their way out (`conversation/_store/deleted_rows.py`). The deleting write also notes in `state_meta` (`delete.hooks.v1:<uuid>`) what is owed outside the store: `session_retention` runs the hooks before the rows go and takes the note back, and `finish_deletes` does it for a process that died in between. A new read of `messages` must join `sessions` or ask for the session's row, or it can return them.
- `sessions.create_with_transcript` (the API's fork, `/branch` in the CLI, the TUI and messengers) writes a long transcript the other way round (`conversation/_store/stepped_create.py`): messages first, in short writes, under the same mark as a deleted chat's, and the `sessions` row in the last write. `state_meta` `create.rows.v1:<id>` says until when they are being written; when that time is past, the writer died and any process's next cleanup removes them. A parent deleted in the meantime does not stop it: the new session is left without one, like a child that was there before the delete. The deleted parent's rows, and those a parent that lives on lost meanwhile (`/retry`, a cleared or replaced transcript), stay until the copy has ended, because they keep the files (archived tool output, images) that messages not yet copied name. The runtime's `branch` (`session.mutate`) clones the stored rows in the same steps, and its last write also holds the receipt; the revision and generation are checked in the first, and a parent deleted in the meantime refuses it. A desktop chat that got its row before its copied messages is given them by `append_batch` with `chunk_rows`, which sets such a note for the parent too and renews it. A parent deleted before the note was set may have lost its files already: the copy then holds `[file deleted with the original chat]` in place of the path of each file that is gone (`session_rules/media.py::without_gone_files`). A copy that fails frees its id at once; its rows go like those of a deleted chat.
- `message_archives` says which message names which archived file of tool output (`conversation/_store/archive_names.py`), so that a delete finds out without reading `messages` whether another chat still needs a file. Triggers on `messages` note every row whose text may name one, whoever writes it; the names are read from the text afterwards. A store from before the table is read once, in reads of half a second on the gateway's ticks (`SessionMaintenance.index_archives`). Until that is done, `messages.archives_named` answers None, a deleted chat's rows go as usual and its files wait.
- `message_inputs` does the same for retained images and documents (`native-inputs/<sha256>/<name>`), by digest (`conversation/_store/input_names.py`; the answer is `admissions.history_mentions`, None while it is not known). SQL cannot look for a digest at a price an insert can pay, so a new message is not noted: the table says up to which id the messages are read, and the lookup reads the ones above it itself. Triggers note only a message whose text changes or that gets an id below the newest. It is a table of its own because a release that knows only `message_archives` drops what it does not know there.
- `import_moved_session` (a session that comes from another profile or computer) writes its messages in short writes too (`persistence/sqlite/admin/moved_import.py`), under an id no session has and the same two notes. The last write gives them to the session and sets aside those it had. When the session here was written to or deleted in between, it raises `Conflict` and replaces nothing.
- `tool_calls` is stored as a JSON string (serialized list of tool call objects)
- `reasoning_details`, `codex_reasoning_items`, and `codex_message_items` are stored as JSON strings
- `reasoning`, `reasoning_content` and `reasoning_details` are always kept in history. On the chat-completions wire every assistant turn replays its stored reasoning on the carriers the route reads (`agent/message_sanitization.py::route_reasoning_carriers`): `reasoning_content` everywhere by default; plus `reasoning` and `reasoning_details` on OpenRouter-format gateways (OpenRouter, Kilo, Vercel AI Gateway, Nous Portal); `reasoning_details` on Novita, MiniMax `/v1` and TokenHub; `reasoning` on local servers, Ollama and Upstage. Strict schemas (Mistral, Groq, Cerebras, SambaNova) get no reasoning key, and Fireworks gets `reasoning_content` only. Only DeepSeek, Kimi and MiMo pad a reasoning-less tool-call turn with `" "`. When a route rejects a field by name ("Extra inputs are not permitted, field: messages[N].reasoning_details"), Hermes records it for that provider/host/model, strips it and retries once. The record lasts for the session and never touches history.
- Desktop history hydration retains assistant sidecars in both REST and JSON-RPC (`session.resume`, `session.activate`, `session.history`) projections, including rows with reasoning and tool calls. REST may return the SQLite JSON string while RPC returns decoded items; Desktop accepts both. A final Responses reply may live only in `codex_message_items` while `content` is empty. Canonical content still takes precedence, and analysis/commentary items are not promoted to reply text.
- `reasoning` stores the raw reasoning text for providers that expose it
- A reasoning-only clean stop (empty `content`, `finish_reason=stop`, reasoning present) is answered with the reasoning text, but the assistant row is never written with that text as `content`: `content` stays empty, the text lives in `reasoning`/`reasoning_content`, and `api_content` carries it so the next request replays the answer byte-identically. History surfaces therefore show it as reasoning, not as a reply.
- `api_content` is a byte-fidelity sidecar: the exact content string sent to the API for this message when it differs from `content` (ephemeral memory/plugin injections, persist overrides). It preserves the wire bytes for prompt-cache-stable replay — stored as sent, except lone surrogates, which sqlite3 cannot bind and which the conversation loop scrubs from every outgoing payload anyway. `NULL` means `content` was sent verbatim.
- Timestamps are Unix epoch floats (`time.time()`)
- `message_uid` is the durable per-message id (32 hex, `uuid4().hex`): minted once at a row's first insert and copied by every clone (in-place compaction generations, rotation children, concurrent-tail clones, `replace_messages` re-issues, export/import), so one logical message keeps one uid while its physical `id` changes. Row-addressed rewrites leave it alone. It is restored on every projection (`get_messages_as_conversation` sets it unconditionally; `_row_id` stays opt-in) and stripped from provider requests. Context engines key their own per-message state on it — see [Context Engine Plugins](./context-engine-plugin.md#stable-message-identity-message_uid).
- `absorbed_message_uids` is the merge witness: a JSON list of the `message_uid`s the host folded into this row (alternation repair's user and assistant merges, the compressor's in-flight restatement and anchor folds, micro-compaction's adjacent-user merge; the composite keeps the first constituent's uid). Written when the survivor is flushed, rewritten with it, restored as the live `_absorbed_message_uids`, `NULL` on rows that absorbed nothing.
- `tool_call_uids` (assistant rows) is a JSON `{tool_call_id: uid}` map giving each entry of `tool_calls` a per-occurrence id, because provider tool-call ids repeat (calls repeating an id inside one response share its uid; after two assistant turns are folded, an id both name maps to a list of uids, one per occurrence in call order); `tool_call_uid` (tool rows) is the matching value for the result. The `tool_calls` JSON itself is never modified. Minted at the assistant row's first insert, paired onto the result at flush or, when the column is `NULL`, derived on restore from the preceding assistant row; restored as the live `_tool_call_uids` / `_tool_call_uid`.
- `origin` is who wrote a user row (`session_rules/origin.py`: `human`, `steer`, `client`, `wake`, `cron`, `continuation`, `branch_task`, `summary`, `context_note`, `review`), stamped by the code that creates the row and kept by every copy. `NULL` is unknown (a row stored before the field, or folded from rows of different origins) and counts as a person's. It never reaches a provider, an identity or a token estimate.

### Other tables

The listings above cover the tables most consumers query. `SCHEMA_SQL` also
declares `schema_version`, `system_prompts`, `session_model_usage`,
`runtime_epoch`, `session_admissions`, `worker_executions`, `worker_receipts`,
`state_meta`, `sessions_change_journal`, `gateway_routing`,
`gateway_hygiene_state`, `conversation_generations`, `gateway_heartbeats`,
`compression_locks`, `session_turn_leases`, `async_delegations` and
`resumable_subagents`, plus the `messages_fts` and `messages_fts_trigram`
virtual tables described below.

### FTS5 Full-Text Search

```sql
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    tool_name,
    tool_calls,
    content='messages',
    content_rowid='id'
);
```

The FTS5 table is kept in sync via three triggers that fire on INSERT, UPDATE,
and DELETE of the `messages` table. The current triggers are gated on the
`fts_rebuild_high_water` / `fts_rebuild_progress` markers in `state_meta` (so a
background FTS rebuild can proceed without double-indexing) and cover all three
indexed columns — see `SCHEMA_SQL` in `persistence/sqlite/_schema_ddl.py` for the exact SQL.


## Dashboard browsing and owner maintenance

Session browsing opens `state.db` read-only. GET listing, search, details,
messages, statistics and export never create an absent database, quarantine a
zero-byte file, reconcile a stale schema, or trigger auto-archive. Uninitialized
or incompatible stores return HTTP 503 with owner-start/recovery guidance;
agent aggregation reports schema failures in its per-agent `errors` list.

The agent's gateway initializes and reconciles its store at startup. The
standalone `serve` backend retains its existing startup reconciliation worker.
Configured `sessions.auto_archive` remains active through gateway startup and
housekeeping, or the standalone backend's maintenance ticker, independently of
browsing. Explicit mutation endpoints retain their existing write behavior.

SQLite WAL readers still participate in shared-memory coordination: `mode=ro`
may create empty WAL/SHM sidecars or update SHM read marks. The read-only contract
forbids canonical schema/data writes, repair and checkpointing; it does not make
live SQLite coordination files immutable.

## Making storage changes [#making-storage-changes]

Code outside `persistence/` and `persistence_assembly.py` reaches `state.db` only through the storage interface. Three rules keep it that way:

1. Need data the interface does not expose: add a verb to the interface with a contract test, and implement it in the backend. Never open the file directly.
2. Tables and triggers belong to the backend. Every store gets them through the upgrade step, not whenever something opens the file.
3. Before merging a schema change, open a previous-release store with the new code, read-only as well as read-write.

`scripts/ci/check_backend_imports.py` enforces the first rule in CI and in `scripts/check`. A function outside the storage layer fails it when it opens a SQLite connection and names `state.db` (`state-db-connect`); when it runs SQL on a `state.db` table on a connection not known to target another database (`state-db-sql`: a passed-in connection counts, one opened on `kanban.db` does not); or when it reads `sqlite_master` in a file that names `state.db` (`state-db-schema-read`). Each failure names the file, the line and the rule. Tests, eval harnesses under `evals/` and rig harnesses under `scripts/desktop_rig/` are not checked, because they inspect a store from outside on purpose.

The guard reads table names from the backend's `CREATE TABLE` statements, plus `_RUNTIME_TABLES` in the guard for tables whose name is built at run time. When `tests/scripts/test_check_backend_imports.py` reports a table a fresh store creates that the scan misses, add that name to `_RUNTIME_TABLES`.

Files that keep such access until they move onto the storage interface are listed in `scripts/ci/state_db_access_allowlist.tsv`, one `path<TAB>reason` line each. A listed file that no longer reaches `state.db` fails the check until its line is removed.

When the guard flags code that does not touch `state.db`, name the other database where the connection opens: a literal path such as `kanban.db`, or a path helper named for that database, such as `kanban_db_path()`. `gateway.hosted_rooms.default_db_path()` does not count: it returns `shared-state.db`, which the storage layer owns. When the code does read `state.db` and the interface has no verb for it, add the verb. An allowlist line is the exception, and adding one needs a review from a persistence owner.

## Schema Version and Migrations

Current schema version: **35**

The `schema_version` table stores a single integer. Simple column additions are handled declaratively by `_reconcile_columns()` (which diffs live columns against `SCHEMA_SQL` and ADDs any missing ones). The version-gated chain is reserved for data migrations and index/FTS changes that can't be expressed declaratively:

| Version | Change |
|---------|--------|
| 1 | Initial schema (sessions, messages, FTS5) |
| 2 | Add `finish_reason` column to messages |
| 3 | Add `title` column to sessions |
| 4 | Add unique index on `title` (NULLs allowed, non-NULL must be unique) |
| 5 | Add billing columns: `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`, `billing_provider`, `billing_base_url`, `billing_mode`, `estimated_cost_usd`, `actual_cost_usd`, `cost_status`, `cost_source`, `pricing_version` |
| 6 | Add reasoning columns to messages: `reasoning`, `reasoning_details`, `codex_reasoning_items` |
| 7 | Add `reasoning_content` column to messages |
| 8 | Add `api_call_count` column to sessions |
| 9 | Add `codex_message_items` column to messages for Codex Responses message id/phase replay |
| 10 | Add `messages_fts_trigram` virtual table (trigram tokenizer for CJK / substring search) and backfill existing rows |
| 11 | Re-index `messages_fts` and `messages_fts_trigram` to cover `tool_name` + `tool_calls` and switch from external-content to inline mode; drop old triggers and backfill every message row |
| 16 | Tag delegate subagent rows in `model_config` (`$._delegate_from`) so session pickers stay clean after parent deletes orphan them |
| 18 | Gateway metadata consolidation — backfill `display_name` / `origin_json` / `expiry_finalized` from `sessions.json` |
| 20 | Per-model usage attribution — seed `session_model_usage` rows from historical per-session aggregate totals |
| 22 | Task-dimension usage attribution — rebuild `session_model_usage` so the `task` column participates in the PRIMARY KEY |
| 23 | FTS storage redesign — external-content FTS tables replacing the v11 inline-mode copies (opt-in transition for existing DBs) |
| 25 | De-duplicate system prompt snapshots into the `system_prompts` table (the old inline `sessions.system_prompt` column stays a read fallback) |
| 29 | Cron sessions leave the trigram (substring/CJK) index; `messages_fts_trigram_src` view + triggers filter on `sessions.source`, one-time rebuild purges historical rows |
| 30 | Delegate-child (subagent) sessions leave the trigram index too — `source='subagent'` or the `$._delegate_from` marker (`FTS_TRIGRAM_SESSION_SQL`). Rows stay in `messages` and the standard `messages_fts` word index, so `session_search` still finds them; only the ~2.6× trigram shadow tables shrink. Same one-time rebuild as v29 |
| 31 | `messages.message_uid`, `absorbed_message_uids`, `tool_call_uids`, `tool_call_uid` (declarative column adds), a backfill of a fresh `message_uid` onto every row that predates the column (2,000-id chunks, each its own short write; one open spends about a second past its first chunk and resumes from the `message_uid_backfill_id` meta cursor on the next open, until the `message_uid_backfill` marker ends it, so a large store never holds the write lock for the whole table), and the `messages_message_uid_insert` trigger that mints one for any row inserted without it (an older build writing into the store), so a v31 store hands every row to consumers with an id (tool-call uids are minted when a row is next written; results are paired on restore) |
| 32 | No data migration: records that the store has the tables and columns declared under v31 (already created by `SCHEMA_SQL` + `_reconcile_columns()`) |
| 33 | Re-tag delegate subagent rows (`source='subagent'` with a parent) whose `model_config` lost the `$._delegate_from` marker, so a parent's resume no longer follows the child as a continuation |
| 34 | Mark sessions created as subagents and later handed off with `/handoff` as adopted by the chat (`$._chat_adopted`), so the route guard keeps them instead of evicting them as captures |
| 35 | Restore the `$._delegate_from` marker on child sessions where a continue stamped another owner's session over it, so the child no longer reads as its parent's own continuation |
| 36 | `messages.origin` (declarative column add, no data migration) |

Versions not listed above were declarative column additions handled by `_reconcile_columns()` (version bump only, no data migration).

The data-migration chain stamps `schema_version` once, at its end, and not at all while FTS5 is unavailable; once stamped, the version-gated backfills (v16/v18/v20/v25/v33) never run again. v16, v20 and v33 skip on a non-lock `OperationalError` and v18 on any non-lock exception, as before. A SQLite lock error from a sibling process holding the write lock propagates instead, so the open's lock-patience loop retries the whole open, up to its deadline, before the stamp. While FTS5 is unavailable the version is never stamped, so a lock error there only skips the backfill for this open (the next open reruns it) and never fails the open. The v25 prompt dedupe still stops on any `OperationalError`, a lock included; rows it did not reach keep the inline `system_prompt` as a read fallback.

Declarative column adds use `ALTER TABLE ADD COLUMN` wrapped in try/except to handle the column-already-exists case (idempotent).


## Write Contention Handling

Several processes still open one `state.db`: the gateway (the canonical session
writer), read-only browsers (dashboard, `hermes sessions list`), maintenance commands,
and writers of non-session tables. The SQLite backend's store holder (`StoreHolder` in
`persistence/sqlite/_holder.py`) handles write contention with:

- **Short SQLite timeout** (1 second) instead of the default 30s
- **Time-budgeted application-level retry** with random jitter (20-150ms for the
  first 2s, then 250ms-1s): 20s for routine writes, 180s for transcript writes
  (their failure aborts the turn; a WARNING naming the holder fires once the wait
  passes 60s), 0.5s for observation-only activity writes
- **BEGIN IMMEDIATE** transactions to surface lock contention at transaction start
- **Periodic WAL checkpoints** every 50 successful writes (PASSIVE mode)

This avoids the "convoy effect" where SQLite's deterministic internal backoff
causes all competing writers to retry at the same intervals.

```
_WRITE_PATIENCE_S, _TRANSCRIPT_WRITE_PATIENCE_S, _ACTIVITY_WRITE_PATIENCE_S = 20.0, 180.0, 0.5
_WRITE_RETRY_MIN_S, _WRITE_RETRY_MAX_S = 0.020, 0.150
_WRITE_RETRY_SLOW_MIN_S, _WRITE_RETRY_SLOW_MAX_S = 0.250, 1.000
_CHECKPOINT_EVERY_N_WRITES = 50
```

When a writer exhausts its budget the turn ends with
`session_persistence_failed:locked` and, on Linux, `persistence/sqlite/_state/lockowners.py`
logs a WARNING naming the process that held the lock at that moment
(`PID 594094 (python3.11) holds WAL write lock on state.db-shm`: the executable, never the arguments or the
process title, which can hold a password),
read from `/proc/locks` — SQLite's byte-range `fcntl` locks encode the lock kind
in their offset (`state.db-shm` byte 120 = WAL write, 121 = checkpoint,
123-127 = read slots; the 1 GiB pending-byte page on `state.db` = rollback-journal
PENDING/RESERVED/SHARED). The open-descriptor scan cannot make this distinction
because every Hermes process has the DB open. Look for that line in
`~/.hermes/logs/errors.log` next to the `database is locked` failure.

`/proc/locks` only shows a holder that still holds at the deadline, and macOS has
no `/proc/locks`. So every `SessionDB` writer also keeps a holder-side ledger:
a write transaction (or VACUUM) still open after 2s is recorded as `holding`,
and its end is recorded with its duration, in `state.db.lockholders/<pid>.json`
(latest hold per process, files older than a day are removed). The deadline
WARNING lists both sources, e.g. `PID 4242 (python3.11) held the write
lock for 74s (prune_sessions), released 3s ago`. A turn stopped as `locked` names
the refused write, how long it waited and that holder at the end of its stop
message. Each such turn also adds one line (surface, session, write, seconds
waited, holder) to `state/session-db-busy/YYYY-MM-DD.jsonl` in the Hermes home,
kept 30 days.

Lock contention is recognised by SQLite result code (`SQLITE_BUSY` /
`SQLITE_LOCKED`, `storage_errors.is_sqlite_lock_error`), not by message
text. In rollback-journal (`delete`) mode a lock lost inside FTS5's table
constructor arrives as `SQLITE_BUSY` with the text `vtable constructor failed:
messages_fts`; it is treated like `database is locked`. Opening a writable
store waits up to `_WRITE_PATIENCE_S`; a read-only open waits its
`_READ_BUSY_TIMEOUT_S` (5 s) read budget once. If the lock outlasts that, the dashboard
answers 503 (busy), not 500.


## Common Operations

Application code reaches the store through one entry point, `persistence_assembly`. `open_persistence(scope)` returns a handle bound to one agent's store. The handle carries one repository per capability (`sessions`, `messages`, `lineage`, `search`, `maintenance`, `state_meta`, ...), and no operation takes an agent argument. The contracts and their typed records live in `persistence/`; the SQLite backend in `persistence/sqlite/` implements them. Code on an asyncio event loop uses the awaitable view `store.aio` (`await store.aio.messages.read_transcript(...)`), which runs each call off the loop.

### Initialize

```python
from pathlib import Path
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope

store = open_persistence(profile_scope())          # Default: get_hermes_home() / "state.db"
store = open_persistence(profile_scope("coder"))   # A named profile's store
store = open_persistence(profile_scope(home=Path("~/.hermes/cache/scratch/test-home").expanduser()))  # <home>/state.db
store.close()                                      # Each handle releases its reference once

# Read-only access never creates, migrates or repairs a store
with open_persistence_reader("coder") as reader:
    count = reader.sessions.count_sessions()
```

`persistence.provider` in a profile's `config.yaml` names the backend: `sqlite` (the default) or `sqlite-sessions`. An unknown name raises `ValueError` on the handle's first use. `sqlite-sessions` is being built: it will keep a session that is in use in a SQLite file of its own, for the session sources listed under `persistence.sessions.sources` (a list of names such as `telegram`, `cron`, `subagent`; anything else is refused by its key). No turn makes or uses a session file yet, so today a store under it behaves as `sqlite` whatever the list says (its open adds three empty pieces to `state.db`, below), and one INFO line says so when the list is not empty. What exists is the file and the two verbs that move a session, on `ProfileRepairAdmin`: `prepare_session_files` makes `<home>/sessions/` and its 256 directories once and adds the pieces in `state.db` (it refuses a network file system, a SQLite that is not given WAL and a process with fewer than 400 free descriptors, each before anything is made; the command `hermes sessions prepare` first raises its own soft limit to `runtime.nofile_soft_limit`, as the gateway does, because a Mac gives a shell 256); `heat_session` is the only code that makes `<home>/sessions/<2 hex>/<session id>.db`, copies the session into it and then sets `file_state = 'file'` in one `state.db` transaction; `fold_session` applies the file's rows to `state.db` by id, compares the two and sets `file_state` back to `NULL`; `sweep_session_files` moves files no row names into `sessions/.trash/` (a file a fold left behind after 10 minutes, any other after 24 hours; only a file at the path of a session id, so another database kept in a shard is left alone). NOTHING deletes a session file that holds a message on its own: not the sweep, not a heat, not the cleanup after a delete, on any record, name or age. Such a file is set aside in `sessions/.trash` and stays there until a person runs `hermes sessions purge [--dry-run]` (`purge_session_files`), which lists each set-aside file with its size and why it is there (the last word of its name: none for a file a fold or a newer heat left, `*.replaced`, `*.released`, `*.unfinished`, `*.damaged`, `*.deleted`), deletes those that hold no message or whose every message `state.db` or the session's live file holds alike, and says why it kept each other one; a file under a name Hermes does not give is not opened. The purge compares messages and tool attempts (a file that holds one `state.db` lacks is kept), not the session row or the usage rows: those are running totals `state.db` goes on changing after a fold, so a copy never matches them for long. Three things it never deletes: a file with a `-wal` or a `-journal` beside it (what those hold was not compared; a file of 0 bytes with a WAL beside it is not empty), a file whose own `-wal` was left at the session's place in its shard, and a file that does not read whole (every page of it is read, not only its messages; a file longer than the pages its first page declares does not read whole either, since the check stops at that count). One rule says a file holds nothing, for the purge and for the sweep's delete of a killed heat's staging file alike (`_holds_nothing`): it has no WAL or journal with bytes beside it, reads whole, and holds no message. A file that cannot be read as a session's file counts as holding nothing only when it also holds no session row and no table a session's file does not have: one whose first page went back to a state with no table is kept, and so is another program's database. A file whose rows cannot be read (a record row that is missing, text that is not text) is kept with that reason, and the purge and the sweep go on to the next file. A deleted session's file and a killed heat's staging file are moved into `sessions/.trash` only after their WAL was brought into them (as a released and a set-aside file already were). The purge runs under the locks of everything that changes what it compares against: the home's reservation, which an import, a snapshot restore, the update guard, a heat and a fold hold (while one of them runs, or a gateway owns the home, the purge is refused and deletes nothing; `--dry-run` takes no reservation), and, from each file's compare to its unlink, the write lock of `state.db`, under which a heat, a fold and an adoption change what `state.db` holds. A dry run reads, takes no lock and leaves no `-wal` or `-shm` beside a file that had none. The cost is disk: `hermes sessions status` prints the count and size of what is set aside, and of the staging files killed heats left in the shards, and the daily maintenance pass logs one WARNING when they pass 1 GiB together (`session_retention.SET_ASIDE_WARN_BYTES`). What a file holds decides each time the sweep MOVES one, not a record that a fold finished: a file is moved only when `state.db` holds every one of its messages. A file that fails the compare is kept in its shard and counted (`kept`). That includes the file a fold left when `state.db` has since deleted or rewritten one of its rows (a rewind). Its one caller is the automatic maintenance pass (`session_retention.run_auto_prune_and_vacuum`). Session files are LAB ONLY. The commands that copy a home out know them: `hermes backup`, the automatic backups, a quick snapshot (`hermes backup --quick`, `/snapshot create`, the update's snapshot), `hermes profile export` and the transfer pack bring their COPY of `state.db` to hold what the session files it names hold (`make_whole`, below) and leave a file out only when that copy is shown to hold it: the file lies at the place the fold fetched from and says itself that it is the folded file (the same block and heat), at the version it was folded at or an earlier one (`StoreAdmin.session_file_held_in`). Every other file in `sessions/<2 hex>/` is carried as before: a session's file `state.db` does not name, another program's database, a file of a folded session's name in another shard, another heat's file that a restore or a heat put at the place during the run, and the folded file itself once it was written again, and a full backup still carries `sessions/.trash` as plain files. A copy that cannot be made whole is not kept, and the session and the reason are printed: `hermes backup` is incomplete without `state.db`, an automatic backup is not published, a snapshot names `state.db` in `failed_dbs`, an export or a pack is refused. A full backup that folded a file into a copy of `state.db` it then could not write into the archive carries the file. The home is only read, under no lock of it. A staging folder of a backup that was killed during the fold holds the fetched files too, and the next backup removes it as it removes any other. The three commands that write a `state.db` into a home know them: `hermes import`, `/snapshot restore` and the update's `state.db` guard. Each makes the `state.db` it is about to put in whole first (`backup_restore.whole_state_db`): one that names no session in a file is read once and used as it is; one that names some is copied into a folder of its own under the home (`.state-whole-*`, with a marker file that names it; a snapshot is never written in) and the files it names, taken from the archive or the snapshot folder, are folded into that copy (`make_whole`, below). No session file is ever written to a session's place in a home. An archive member that is a session's file by the file's own word is folded when the archive's `state.db` of that home names it. One it does not name may hold the only copy of its turns (a restore or a kill left it in its shard, and a backup carries it on purpose), so it is carried, never dropped: the import moves it into the home's `sessions/.trash` as `*.replaced` (`StoreAdmin.keep_aside`, which makes `sessions/.trash` when the home has none) and prints where it is; when the archive has no `state.db` of that home the import is incomplete as well. A file is a named session's by its place: one with the session's name in another shard is a file nobody names, and is carried too. A snapshot restore does the same with a file at a session's place that the snapshot lists and its `state.db` does not name, with one printed line that names it, and fails when one cannot be carried or is listed and not in the snapshot. A session file an archive's `state.db` names is carried the same way, and named, when that `state.db` was not imported (refused for another file it names, or failed): nothing folded it into anything. One it cannot read as a session's file (damaged, or of a newer version) may be somebody's turns: it is carried byte for byte, an ERROR line says where it is, and the restore is not a success. Only a file shown to be another program's database (its schema reads and has no session file's record) is left out of a restore, with one printed line that names it. The staging folders (`.state-whole-*` in a home, `.import-session-*` in a home or the install root) each hold a marker file that names the folder: the next import, restore or guard removes one a killed run left by that marker and only when it is older than a day, never by its name, in one listing of the folder. Another program's database at a session file's place is written as any database, except over a file that is a session's by the file's own word (one that could not be set aside is named by no registry) or that lies at the place of a file the home's own `state.db` says a session is in: that member is refused and the import is incomplete. Nothing but `hermes sessions purge` deletes under `sessions/.trash`; `import --keep-host` prunes nothing there. An import and a snapshot restore never write over a file there either: when the home has a file of that name, the archive's or the snapshot's copy goes beside it under a new name, which is printed (`backup_session_files.beside_live`). Neither writes one when that file, or the copy an earlier run put beside it, already holds the same bytes (`held_in_trash`, `restore_beside`; the counters SQLite keeps in a database's header are not compared, a copy by the backup API changes them), and a session file carried into `sessions/.trash` is not carried a second time (`StoreAdmin.keep_aside`), so an import or a restore that is run again adds nothing. An import lists the folder once, goes on without the look when it cannot be listed, and compares nothing behind a link that leads out of the home. The names of the folders and of a session's file are matched in any case, as a Mac's disk opens them: an archive member `Sessions/76/one.DB` is the file `sessions/76/one.db`, and is never written over it. A `state.db` that cannot be made whole is not put into the home and the reason is printed (one whose registry cannot be read at all, such as an unknown schema format, is said to be unreadable, not to name a session; a snapshot whose manifest has no `session_files` key, from a release before it was written, restores nothing when its `state.db` cannot be read, since that file is then the only word on its session files; a process that loaded the storage code before the update that brought this is told to restart): the import is incomplete without that member, the restore restores nothing, the guard does not restore. Then `state.db` is replaced in one step, as before, and after it the files the REPLACED `state.db` had named are moved to `sessions/.trash` as `*.replaced` (`StoreAdmin.set_session_files_aside`), with one line that says how many; nothing is deleted, and `hermes sessions purge` removes those that are plain copies. A file that cannot be moved (it is in use, it cannot be written, there is no trash) is named with the reason and the rest are still moved: the import is incomplete, the restore fails, the guard prints the line and goes on to its result. A kill between the replace and a move leaves that file at its place, which no sweep deletes and the session's next heat takes up. A replaced `state.db` whose registry cannot be read names none, so its files stay at their places. On a home with no session in a file the three do what they did plus two reads, of the copy and of the `state.db` about to be replaced, and that one listing of the home (an import lists the install root too). So the provider is still refused outside a lab: the assembly of `persistence.provider: sqlite-sessions` (every open of the profile's store, the gateway's included) and every heat raise `SessionFileRefused` (`lab`) unless the process's environment has `HERMES_SESSION_FILES_LAB=1` (`persistence.core.admin.require_session_files_lab`), with that one message, and `hermes sessions status` prints the same message whenever a session is in a file. Setting the variable on a home whose turns matter is the named limit: the message is the only protection. `hermes sessions heat`, `fold` and `purge` also hold the home's maintenance reservation, the one an import and a snapshot restore hold: each runs alone, and none runs while a gateway owns the home. Each heat draws a random number and writes it once into both sides: the file (`session_file_block.heat`) and `state.db` (`session_id_blocks.heat`, the record of every heat `state.db` made or took back, and `session_file_positions.heat` while the file is registered). The message-id block alone does not name a heat: a `state.db` put back from before a heat hands the same block to the next one. Every step that moves, deletes or writes over a file, or brings one home, compares the number. One kind of file is never moved by a sweep or replaced by a heat: a file that holds a message and that `state.db` did not let go AS IT IS. `state.db` lets a heat go in one place, and writes down the version of the file and that version's random mark when it does (`session_id_blocks.settled_version`, `settled_mark`): the last transaction of a fold that FINISHED. On that record a heat that finds the file at the session's path MOVES it to the trash and makes a new one: a message `state.db` dropped since the fold is taken for deleted on purpose, so a rewind is not undone by the next heat. The sweep does not take the record's word: it compares the messages each time, keeps such a file in its shard, and its ERROR line says which of the two cases applies and that no command brings rows home that a salvaged `state.db` lost after a fold. A file no registry row names is a leftover only while it is at exactly that version and mark. A record of the heat alone is not enough: a `state.db` put back from a backup has the record of a heat whose file was written since (a snapshot taken in the heat and restored after its fold, a snapshot taken in the middle of a heat), and a `state.db` from before the heat, or from a history in which the block went to another heat, has none at all. A heat makes its file under a name of its own (`sessions/<2 hex>/.<session id>.db.<heat number>.heating`) and gives it the session's name by ONE hard link, inside the home transaction that registers it (`session_file.publish`): what is at a session's path is a whole file from its first moment there, no heat creates, writes or unlinks at that path, and a second heat of the session in another process finds nothing half-made to move. (SQLite opens a file's WAL by name; a heat whose half-made file was moved from under it wrote into the WAL of the file the other heat then made there.) A heat that did not register (killed, or refused) leaves its own name behind: the heat itself when it was refused, else the sweep after a day, deletes it only when it holds no message, and otherwise sets it aside in `sessions/.trash` as `*.unfinished` for the purge: a `state.db` put back from before what the heat copied, while the heat ran or after, leaves that copy as the only file with those rows, and no record tells that case from a heat a concurrent turn refused. The sweep takes a hidden `*.heating` file for a heat's only by its whole name and its shard (`session_file.heated_session`); any other is left alone. One more file is a leftover: that of a heat that died between that link and its commit. It is of a heat this `state.db` began, nothing a turn writes was written to it (its version is the one it was made at), and `state.db` holds every one of its messages alike. `state.db` cannot say it holds what such a file holds, so the messages are not compared for this: the file may hold the only copy of every turn since that heat. It stays in its shard and one ERROR line, recorded under the `state_meta` key `session_file.kept.v1.<session id>`, says what to run. A message is the same on both sides when its id and every column a fold writes home are (the columns both files have; the fold and the compare take one list, `_fold_columns`): a restored `state.db` numbers from its old counter and gives an id the file holds to another message, and a row is rewritten in place (`content`, `api_content`), where which side holds the later value cannot be told. So a file in which a row from before the heat was changed after it (a compaction, a rewrite) is not named again by a heat; it is kept. The cleanup after a delete of that session (`remove_session_files`, the automatic prune included, to which the session can look old and empty) sets the file aside in the trash as `*.deleted`, where nothing deletes it. `heat_session` on that session names the file as the session's again (status `adopted`) when `state.db` holds no message of the session the file lacks, none the file holds otherwise in any of those columns, and has given none of the file's message ids to another session since, and a fold then brings its rows home. Otherwise the heat is refused (`differs`), and `release_session_file(discard_file=True)` keeps the file in the trash as `*.released` and leaves `state.db` as it is. A session `state.db` does not hold at all is not made again from its file: the file is kept and the ERROR line says so. A file `state.db` let go at the version it is at (a fold that ended) whose every message `state.db` holds is a leftover and is moved to the trash as before. The sweep goes through a file that is neither OUTSIDE the write lock of `state.db`, once for each version of the file (what it found is in the same `state_meta` record), and stays off the lock after each file for as long as it held it. A file at a session's path that holds something and cannot be read as a session's file (a damaged page, not a database) is moved into `sessions/.trash/` as `*.damaged` with one ERROR line; a heat that finds one in its way does the same. Nothing bounds `sessions/.trash` but the purge (`kept_session_files` measures it). A foreign database at exactly `sessions/<2 hex>/<a session id>.db` that has only tables a session's file has and holds no `sessions` or `messages` row is swept: it cannot be told from a leftover. One with a table of its own is kept in the trash as `*.damaged`. A delete of a session takes its file with it: a session in a file gives the file up in the deleting transaction, and `after_sessions_removed` moves the file, the one a fold left behind included, to the trash right after the commit (`remove_session_files`); the canonical `session.mutate` delete does the same (`session_gone`), from the gateway and from a dashboard with no gateway. It stays there as `*.deleted`: no pass deletes it, and the purge keeps it too, since nothing else holds its messages once the session is gone; removing the file by hand is what deletes a deleted session's transcript. A prune or an empty-session sweep leaves a session in a file out and logs how many; the never-active prune leaves it out too, since its rows are not in `state.db` to look empty, and looks again inside its delete's transaction, so a session or delegate child heated after the first look keeps its parent. A cross-profile move (`export_session_for_move`, `land_moved_session`, `delete_moved_session`) refuses a session in a file (`SessionFileRefused`, `state`) and names the fold to run first, and never carries `file_state` to the other store. These run only under `sqlite-sessions`. After a change back to `sqlite` with sessions still in files, a delete of one and a prune that reaches one are refused by the guard (`SessionFileRefused`; `hermes sessions delete` and `prune` print the fold to run and exit 1, the automatic pass logs the refusal and does not finish), so run `hermes sessions fold --all` before the change; `fold` and `release` run under any provider, so the way back stays open after it. A heat is not paced: it holds the write lock of `state.db` while it compares the copy (1.1 to 1.3 s for 50,000 messages). A fold writes `state.db` in transactions of at most 500 message rows (fewer when one took more than 0.1 s) and stays off the write lock between two for as long as it held it (not with `offline`, where no other process waits for it); the registry change is the last one. It holds the write lock of the session's file from its first read to that change, with `offline` too, and answers `busy` when another connection is writing the file. An open of a file that is not there raises `SessionFileMissing` and never makes one; `release_session_file` gives such a session, or one whose file holds 0 bytes, back to `state.db` with what `state.db` holds. With `discard_file` it also releases a session whose file is there: the one way out when a fold refuses (`home_written`, `differs`, `state`). It reports what each side holds (the file's rows, the ids only the file has, the ids only `state.db` has), `state.db` keeps its rows, and the file is kept in `sessions/.trash/` as `*.released`. Before the move it brings the file's WAL into the file and refuses (`in_use`, nothing changed) while another connection keeps the WAL from emptying: the file and its WAL are renamed one after the other, and a kill between the two would otherwise leave a kept file without what was only in its WAL. The commands `hermes sessions prepare`, `heat <id>`, `fold <id>`, `fold --all [--offline]`, `release <id> [--discard-file] [--accept-loss]`, `status` and `purge [--dry-run]` call these verbs; `prepare` and `heat` refuse under any other provider; `fold --all` goes on past a session that fails. To undo on a home, or before a rollback, follow "Switching session files off" below: `hermes sessions fold --all` comes first. A SIGKILL between any two steps of heat or fold leaves the session whole in the one place `file_state` names (`tests/persistence_sqlite/admin/test_session_file_kills.py`); that proves the order of the steps, not what a power cut leaves. A file is taken as gone only when its directory is there and does not hold it: any other failure to look at it, a link to nothing, and a directory that is missing or not mounted are refused (`unknown`) with nothing changed. A file of 0 bytes is refused (`empty`) and the session is not given up on it. Session files are not supported on Windows yet: `prepare_session_files` and `heat_session` refuse there before they make anything. A file records the message-id block it was given; a row numbered outside it, or moved outside it by an `UPDATE` of its id, is refused (`block_full`), and the session gets its next block by a fold and a new heat. The first id of that block is the file's generation: no two files of a home have the same, a copy of the file carries it, and the registry names a session's file by it and by the heat's number (`session_file_positions.generation`, `heat`), not by device and inode. So a profile copied or restored to other files still folds, and a file an earlier heat made is refused (`state`) by a fold and by `SessionFilePool.use`, which reads the registry under the file's write lock before every write. A fold also refuses (`state`) a file of another heat that was handed the registered block; `SessionFilePool.use` compares the block only, so a write can still reach such a file, and the fold then refuses it. An older copy of the file (a restore), or one written again after the restore, is refused by a fold (`stale`): `state.db` records the version and the mark of the file with the first rows a fold brings home (`applied_version`, `applied_mark`), and a file that is behind that version or holds another mark for it is not the one those rows came from. Two losses are known and accepted, and both need a fold that died part-way and then an OLDER copy of the session's file put back: a tool attempt the dead fold had brought home is deleted by the next fold (in a file below version 4 an attempt does not move the file's version; from version 4 it does, by the file's own triggers on `tool_attempts`), and when that older copy was written 4,096 or more times after it was put back, the fold accepts it and deletes message rows the dead fold had brought home (the mark of the old version is no longer kept). A snapshot this release writes holds no file its `state.db` names, and its manifest's `session_files` is an empty list, which a restore no longer reads. Which files a copy-out run leaves out is decided by its copy of `state.db` alone, never by a read of the home's registry (`backup_restore.copy_out_run`): the files it folded into that copy, each known again by its place and its own word (`backup_restore.folded_into_copy`), never by the session's name. It carries every other one: a file a restore or a fold left in its shard, which may hold the only copy of its turns, and every session's file when `state.db` is a link, was replaced between two steps of the run, or its copy was refused. A quick snapshot whose `state.db` was not captured carries none and says so. A profile export stages every database with the backup API, never as raw files, and asks the staged `state.db` once; only when that names a session does it take a fresh copy and fold the files it names into it. The rule for every command that copies a home out (a quick snapshot, a full backup, an automatic backup, a pack, a profile export): it reads the home's `sessions/` folder and never changes or removes anything under it, and makes nothing there but what a SQLite read of a database leaves beside it (an empty `-wal` and a `-shm`, which hold no turn). `make_whole` refuses to fetch through a link in the copy's folder (reason `staging`). `tests/hermes_cli/test_copy_out_never_writes_the_live_sessions_folder.py` runs all five on a `sessions/` folder. Session files and links do not mix, and a linked `sessions/` folder is NOT SUPPORTED for a home that keeps sessions in files: those five commands and `hermes import` refuse, before they write anything, a home that keeps session files when `sessions/`, a shard folder, a database in a shard, `sessions/.trash` or a file in it is a symbolic link, inside the home or out of it (`backup_links.linked_session_files`; names are matched in any case, as a Mac's disk opens them). A home keeps session files when its own `config.yaml` sets `persistence.provider` to another value than `sqlite`, or when its `state.db` names a session in a file; a `config.yaml` that cannot be read counts as a yes, and the configuration of the running process is not asked. They exit non-zero (an automatic backup and the update's snapshot are not made) with one line that names the link and says `session files must live inside the home; links are not supported`. Why refused and not followed: a tree copy stages the link and not the files, so a file behind it is neither folded out of the staged tree, nor seen by the check for a torn copy of `state.db`, nor carried when no `state.db` names it, and an archive that holds the link is refused by the import; three independent reads each found another such loss. Each of the five looks once more after its last file, for a link put there while it ran: a full backup is then incomplete (exit 1, the archive kept as any incomplete one is), an automatic backup is not published, a quick snapshot is not kept, an export and a pack are refused. A home that keeps no session files goes on as before with a linked `sessions/`, and only a home with such a link has its `config.yaml` and `state.db` read for this (`tests/hermes_cli/test_session_files_behind_a_link_are_refused.py`). The verbs that make, move or delete a session's file refuse the same links under any provider, before they change anything (`session_file.refuse_links`, reason `linked`): `heat`, `release`, `purge` and `restore-file` exit 1, the sweep moves nothing and the maintenance pass logs why, and the cleanup after a delete leaves the file where it is with a WARNING. A link that leads nowhere (a volume that is not mounted) is no such link: a verb that meets one answers `unknown` for that session, as before. `fold` does not ask: it is the way back to `state.db`. An export reads `state.db`, which holds the turns of a session in a file only up to its heat, so every export verb (`export_session`, `export_session_lineage`, `export_all`, `assert_export_safe`) refuses a session that is in a file (`SessionFileRefused`, `state`, under any provider). It looks after the read, so that a heat meanwhile is seen. `hermes sessions export` in every format, the console's export and every `/save` say so; the dashboard's export, which streams the rows itself, asks first and answers 409. The delete of `--delete-after-verified` looks again inside its own transaction, and deletes nothing when the session was heated since the export. An import that did not put an archive's `state.db` into the home asks the home before it keeps a file that `state.db` names (`StoreAdmin.why_not_a_copy`, the purge's compare as a read): a file whose every message the home holds is not kept a second time, and when the home's `state.db` cannot be read the file is kept and the line says it could not be told, never that its turns are in no `state.db`. That answer is taken once for a home: the other files of that import are kept on it without waiting for the lock again. A file a run folded into its copy that is gone from its place before the run reaches it (folded and swept in the home meanwhile) is no fault: nothing is left to carry. One that is gone while the home's `state.db` still names it was moved by hand (no command leaves a home so) and may have been written after the fold: the run reports it as a file it could not copy, as it does any other (`backup_session_files.folded_and_lost`). It looks before it copies what was moved into `sessions/.trash` and again after the last of those copies. What the copy-out commands call (`backup_restore.whole_store_copy`, which takes up to three fresh copies of `state.db` when the home went on between the two copies) and the three write-in commands call (`backup_restore.whole_state_db`): `StoreAdmin.make_whole(fetch)`, on a handle bound to a COPY of `state.db` that lies in a staging folder of its own (`open_store_admin(copy, read_only=False, provider="sqlite")`, which reads no config of that folder). It reads the copy's own registry in one statement, has the caller fetch every file the copy names beside it (`fetch(session_id, dest)`, or a home or snapshot folder to copy them from with the backup API; all of them before the first fold, because a home keeps a folded file at its place for ten minutes only), folds each into the copy with `fold` (offline, one writer of the copy held for all of them), takes the fetched files away again and leaves ONE file that names no session. The home is only read. A copy with no `sessions.file_state` column, no `sessions` table or no readable schema names none and is only read. Any other copy that cannot be made whole raises `CopyNotWhole` and must not be kept: its `reason` and `session_id` say why, and `retry` says the home went on between the two copies (the file is not at its place, or is another heat's or an older one), so a fresh copy of `state.db` may do. Once the registry column is seen, a registry that cannot be read is that error too (`registry`), never "names none". On a copy a damaged session file changes nothing: the session is not given back to `state.db` as a fold of a home gives it back. `recover_session_database` copies `state.db` only: with a heated session it reports `complete: false` and names the sessions under `verification.sessions_in_files`. While `file_state` is set, `state.db` refuses every write to that session's turn data when it is made, by triggers (`session_file_guards` in `_schema_ddl.py`): a row of `messages`, `session_model_usage` or `tool_attempts` of the session, a change of value in a turn-owned column of its `sessions` row (`TURN_OWNED_COLUMNS`), and the delete of that row. The statement fails with `session_file_guard` in its message (`sqlite3.IntegrityError`, raised through the interface as `SessionFileRefused`, reason `state`, a `PermanentStoreError`). Usage is refused earlier: `usage.queue_usage` for a session in its file raises `SessionFileRefused` to its caller under `sqlite-sessions`, because the queue's writer thread can only log what the guard refuses; a delta queued before a heat's last step and applied after it is still logged and dropped. Under `sqlite` no statement is run for the pieces in a turn, so with the provider set back while a session is still in its file that session's usage is refused by the guard, logged as a warning and not counted until the session is folded: one more reason `fold --all` comes first. Columns the file does not own (title, end, parent, model) stay writable. Only a fold writes those rows: it puts the session's id in `session_file_pass` and takes it out again inside each of its transactions. No turn is routed to a session file yet, so a turn on a heated session fails at its first store write; heat only a session no process is writing. Not covered by a trigger: `INSERT OR REPLACE` (it deletes without firing one; a test fails on any against `messages`), and a copy or recovery of the store file. A bulk statement that reaches a heated session's rows fails whole, so a schema migration that rewrites `messages` or a turn-owned column, or drops a column a guard names, runs after `hermes sessions fold --all`. The fold-time checks (`home_written`, `differs`) stay for a store that lost its triggers; there the compare is made inside the registry's transaction. Two keys are read through `persistence_assembly.session_file_settings`: `persistence.sessions.full_flush_each_tick` (boolean, default `false`: one `F_FULLFSYNC` on macOS after the last commit of each tick of the filler, which is not built yet; the owner chose to turn it on for the Studio when session files are switched on, and nothing turns it on by itself) and `persistence.sessions.open_files_cap` (default `64`: the session files one process holds open for writing, 3 descriptors each). The pieces in `state.db` are NOT in `SCHEMA_SQL` and not in a store under the default provider, whose open runs no statement for them: the column `sessions.file_state` (`NULL`: `state.db` holds the session; `file`: the session's own file is the truth for the data a turn writes; `folding`: that file is being checked back in), the tables `session_file_positions`, `session_id_blocks` and `session_file_pass` (the two `heat` columns among them: a store prepared by a build without them is `unprepared` for a heat until `hermes sessions prepare` runs again), and the eleven guard triggers. Two things add them, in one transaction that changes no row: `prepare_session_files`, and the writable open of a store whose profile sets `persistence.provider: sqlite-sessions` (that open needs the store's write lock once). A third adds them only to a store that says the session is in a file and lacks a piece a later release added: `fold` and `release` of that session, so the way back runs after an update with the provider already set back (`session_move._brought_up`); a release that only prints what would be lost (`dry_run`) and a `purge --dry-run` add none, nor an index the store lacks: they read on a connection that cannot write. Every verb above refuses a store without them (`unprepared`), and every read and write of the default provider does without them. `ProfileRepairAdmin.take_session_id_block` hands a session the next block of message ids (and moves the `messages` id counter of `state.db` past it, so `state.db` numbers its own next message above the block) and `session_for_message_id` names the session of the block an id lies in. They carry no schema version bump, so the release before them opens a store that has them and ignores them. `sessions recover --allow-partial` on a store too damaged to read its schema maps `sessions` rows by column count (`_schema_history.py`), and `file_state` is not in that history: use this release for that job on a prepared store.

Handles on one agent share one backend per process. Opening a handle touches no file: the store opens on the handle's first use, or at once with `open_persistence(scope, eager=True)`, so an unopenable store raises its typed error there.

#### Switching session files off [#switching-session-files-off]

Before the provider is set back to `sqlite`, and before a rollback to a release without session files (the code before hermes-agent#1933 cannot fold a file this release made, cannot delete a session that is in its file, and its prune fails while one is):

1. `hermes sessions fold --all`, on every profile that ever ran `hermes sessions heat`. It exits 1 while a session is left in its file; fix what its line says (`busy`: stop the writer and run it again; `refused`: the line names the `release`) and run it again.
2. Check that none is left: `hermes sessions fold --all` prints nothing and exits 0.
3. Check for a file `state.db` does not name that holds turns (a `state.db` put back from before a heat): `fold --all` does not see it, and the release before this one sweeps it. Search the log for `is kept where it is`, and look for `state_meta` keys `session_file.kept.v1.*`; a sweep writes them, so let one maintenance pass run first. For each, `hermes sessions heat <id>` then `hermes sessions fold <id>`; when the heat refuses (`differs`), or before a rollback, copy the file out of `sessions/<2 hex>/`. A rollback to a build from before heats were numbered (hermes-agent#1963) also reads a file by its block alone.
4. Only then set `persistence.provider: sqlite`, or roll the code back. The files a fold left in `sessions/<2 hex>/` are moved to `sessions/.trash` by the next maintenance passes; `hermes sessions purge` deletes those `state.db` holds whole, and `*.released`, `*.replaced`, `*.damaged`, `*.unfinished`, `*.deleted` and `*.kept` are kept until you delete them.

A session file whose session has no row in `state.db` (an import or a snapshot restore carried it into `sessions/.trash`) comes back with `hermes sessions restore-file <id or path>`; with no argument it lists them.

If the provider was already set back with a session in its file, nothing is lost: `hermes sessions fold --all` and `hermes sessions release` still run. If the code was already rolled back, roll forward, run step 1, then roll back.

### Create and Manage Sessions

```python
from persistence.conversation.sessions import NewSession

# Create a new session
store.sessions.create(NewSession(
    session_id="sess_abc123",
    source="cli",
    model="anthropic/claude-sonnet-4.6",
    user_id="user_1",
    parent_session_id=None,  # or previous session ID for lineage
))

# End a session
store.sessions.end("sess_abc123", "user_exit")

# Reopen a session (clear ended_at/end_reason)
store.sessions.reopen("sess_abc123")
```

### Store Messages

```python
from persistence.conversation.messages import NewMessage

msg_id = store.messages.append("sess_abc123", NewMessage(
    role="assistant",
    content="Here's the answer...",
    tool_calls=({"id": "call_1", "function": {"name": "terminal", "arguments": "{}"}},),
    token_count=150,
    finish_reason="stop",
    reasoning="Let me think about this...",
))
```

### Retrieve Messages

```python
# Stored rows with all metadata (TranscriptRow records; as_wire_row() gives the dict)
rows = store.messages.read_transcript("sess_abc123")

# OpenAI conversation format (for API replay)
conversation = [m.as_openai_message() for m in store.messages.read_conversation("sess_abc123")]
# Returns: [{"role": "user", "content": "..."}, {"role": "assistant", ...}]
```

`TranscriptRead` and `ConversationRequest` (same module) choose the view (active, display or all rows), the page, and whether to read the compression lineage root to tip.

### Session Titles

```python
# Set a title (must be unique among non-NULL titles; TitleConflict otherwise)
store.sessions.set_title("sess_abc123", "Fix Docker Build")

# Resolve by title (returns most recent in lineage)
session_id = store.sessions.resolve_by_title("Fix Docker Build")

# Auto-generate next title in lineage
next_title = store.sessions.next_title_in_lineage("Fix Docker Build")
# Returns: "Fix Docker Build #2"
```


## Full-Text Search

The `search` repository's `search_messages()` supports FTS5 query syntax with automatic sanitization of user input.

### Basic Search

```python
hits = store.search.search_messages("docker deployment")
```

### FTS5 Query Syntax

| Syntax | Example | Meaning |
|--------|---------|---------|
| Keywords | `docker deployment` | Both terms (implicit AND) |
| Quoted phrase | `"exact phrase"` | Exact phrase match |
| Boolean OR | `docker OR kubernetes` | Either term |
| Boolean NOT | `python NOT java` | Exclude term |
| Prefix | `deploy*` | Prefix match |

### Filtered Search

```python
# Search only CLI sessions
hits = store.search.search_messages("error", source_filter=["cli"])

# Exclude gateway sessions
hits = store.search.search_messages("bug", exclude_sources=["telegram", "discord"])

# Search only user messages
hits = store.search.search_messages("help", role_filter=["user"])
```

### Search Results Format

Each hit is a `SearchHit` record (`persistence/conversation/search.py`) with:
- `message_id`, `session_id`, `role`, `timestamp`, `tool_name`
- `snippet`: FTS5-generated snippet with `>>>match<<<` markers
- `context`: the message before the match, the match itself and the message after, as `SearchContext` records (content truncated to 200 chars)
- `source`, `model`, `session_started`: from the parent session

The SQLite backend's `_sanitize_fts5_query()` (`persistence/sqlite/conversation/_store/search.py`) handles edge cases:
- Strips unmatched quotes and special characters
- Wraps hyphenated terms in quotes (`chat-send` → `"chat-send"`)
- Removes dangling boolean operators (`hello AND` → `hello`)


## Session Lineage

Sessions can form chains via `parent_session_id`. This happens when context
compression triggers a session split in the gateway.

### Query: Find Session Lineage

```sql
-- Find all ancestors of a session
WITH RECURSIVE lineage AS (
    SELECT * FROM sessions WHERE id = ?
    UNION ALL
    SELECT s.* FROM sessions s
    JOIN lineage l ON s.id = l.parent_session_id
)
SELECT id, title, started_at, parent_session_id FROM lineage;

-- Find all descendants of a session
WITH RECURSIVE descendants AS (
    SELECT * FROM sessions WHERE id = ?
    UNION ALL
    SELECT s.* FROM sessions s
    JOIN descendants d ON s.parent_session_id = d.id
)
SELECT id, title, started_at FROM descendants;
```

### Query: Recent Sessions with Preview

```sql
SELECT s.*,
    COALESCE(
        (SELECT SUBSTR(m.content, 1, 63)
         FROM messages m
         WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
         ORDER BY m.timestamp, m.id LIMIT 1),
        ''
    ) AS preview,
    COALESCE(
        (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
        s.started_at
    ) AS last_active
FROM sessions s
ORDER BY s.started_at DESC
LIMIT 20;
```

### Query: Token Usage Statistics

```sql
-- Total tokens by model
SELECT model,
       COUNT(*) as session_count,
       SUM(input_tokens) as total_input,
       SUM(output_tokens) as total_output,
       SUM(estimated_cost_usd) as total_cost
FROM sessions
WHERE model IS NOT NULL
GROUP BY model
ORDER BY total_cost DESC;

-- Sessions with highest token usage
SELECT id, title, model, input_tokens + output_tokens AS total_tokens,
       estimated_cost_usd
FROM sessions
ORDER BY total_tokens DESC
LIMIT 10;
```


## Export and Cleanup

```python
from hermes_constants import get_hermes_dir
from persistence.conversation.messages import ReplaceMode

# The profile's retained native inputs, removed with the sessions that hold them.
media_root = str((get_hermes_dir("cache/documents", "document_cache") / "native-inputs").resolve())

# Export a single session with messages (SessionExport: .session row, .messages)
export = store.maintenance.export_session("sess_abc123")

# Export all sessions (with messages)
all_exports = store.maintenance.export_all(source="cli")

# Delete old sessions (only ended sessions); returns PruneResult(count, deleted_ids)
result = store.maintenance.prune_sessions(older_than_days=90, media_root=media_root)
result = store.maintenance.prune_sessions(older_than_days=30, source="telegram", media_root=media_root)

# Clear messages but keep the session record
store.messages.replace_transcript("sess_abc123", [], ReplaceMode.DESTRUCTIVE)

# Delete session and all messages; returns the removed ids
store.sessions.delete("sess_abc123", media_root=media_root)
```


## Database Location

Default path: `get_hermes_home() / "state.db"` — `~/.hermes/state.db` for the
default agent, `~/.hermes/profiles/<name>/state.db` for a named agent, or
wherever `HERMES_HOME` points (see [Hermes home and agent isolation](#hermes-home-and-profile-isolation)).

The database file, WAL file (`state.db-wal`), and shared-memory file
(`state.db-shm`) are all created in the same directory.
