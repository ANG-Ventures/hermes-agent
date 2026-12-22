# Mem0 Memory Provider

Server-side LLM fact extraction with semantic search and hybrid multi-signal retrieval via the Mem0 Platform v3 API.

## Requirements

- The `mem0ai` SDK, prepared through PM by `hermes memory setup` when you select Mem0. Restart Hermes after preparation; do not install into its selected environment with pip.
- Mem0 API key from [app.mem0.ai](https://app.mem0.ai)

## Setup

```bash
hermes memory setup    # select "mem0"
```

Or manually:
```bash
hermes config set memory.provider mem0
echo "MEM0_API_KEY=your-key" >> ~/.hermes/.env
```

## Config

Behavioral settings live in `$HERMES_HOME/mem0.json` (set them via `hermes memory setup`). Only the secret `MEM0_API_KEY` belongs in `~/.hermes/.env`.

| Key | Default | Description |
|-----|---------|-------------|
| `mode` | `platform` | `platform` (Mem0 Cloud) or `oss` (self-managed, in-process) |
| `host` | — | Self-hosted Mem0 server URL (the Docker dashboard). When set, connects over HTTP with `X-API-Key`. Don't combine with `mode: oss` |
| `user_id` | `hermes-user` | User identifier on Mem0 |
| `agent_id` | `hermes` | Agent identifier |
| `rerank` | `false` | Rerank search results for relevance (platform mode only) |
| `sync_max_chars` | `450` | Per-message character cap applied before each turn is sent for fact extraction (cut at the last sentence boundary). Default fits 512-token embedders; raise it (e.g. `6000`) for 8k-token embedders such as `text-embedding-3-small`, `jina-embeddings-v3`, `bge-m3` |

The plugin has three connection modes:

- **Platform** — Mem0's hosted cloud (`api.mem0.ai`). Set `MEM0_API_KEY`. (default)
- **Self-hosted dashboard** — a Mem0 server you run yourself via Docker. Set `host`. See below.
- **OSS** — run Mem0 in-process with your own LLM + vector store. Set `mode: oss`. See below.

## Self-Hosted Dashboard (Server) Mode

Connect the plugin to a standalone Mem0 server you run yourself — the Docker-shipped Mem0 dashboard/server with its own REST API. Unlike OSS mode (which runs `mem0ai` in-process with your own vector store), here the plugin just talks HTTP to your server.

1. Run the Mem0 server (FastAPI + pgvector) from its Docker image and note its URL and `ADMIN_API_KEY`.
2. Point the plugin at it — via the setup wizard:
   ```bash
   hermes memory setup    # select "mem0" → "Self-hosted server"
   # Or non-interactive:
   hermes memory setup mem0 --mode selfhosted --host http://localhost:8888 --api-key your-admin-api-key
   ```
   or via env vars:
   ```bash
   echo "MEM0_HOST=http://localhost:8888" >> ~/.hermes/.env
   echo "MEM0_API_KEY=your-admin-api-key" >> ~/.hermes/.env
   ```
   or in `$HERMES_HOME/mem0.json`:
   ```json
   {
     "host": "http://localhost:8888",
     "api_key": "your-admin-api-key"
   }
   ```
3. Start a fresh Hermes session and call `mem0_search` — it connects to your server.

The plugin authenticates with `X-API-Key` and uses the server's `/search` and `/memories` routes. `api_key` is optional — omit it only for servers running with `AUTH_DISABLED`.

> Setting `host` routes to the self-hosted server automatically. Don't set `mode: oss` — OSS takes precedence and ignores `host`.

## Backends: `mem0`, `dual`, `hindsight`

`backend` in `$HERMES_HOME/mem0.json` picks the store. It is read when a provider is built, so a change needs a
new session (a gateway restart). Absent = `mem0`: no Hindsight request is made and no Hindsight file is created.

| `backend` | reads | writes | an outage |
|---|---|---|---|
| `mem0` (default) | mem0 | mem0 | as described in the rest of this file |
| `dual` | mem0 | mem0 as today, and each write is also queued for Hindsight | either store: the other is unaffected, the missed writes land when it is back |
| `hindsight` | Hindsight | Hindsight | automatic recall injects nothing and logs one line; `mem0_search` answers "store is DOWN"; saves and turns are queued |

| key | default | |
|---|---|---|
| `backend` | `mem0` | an unusable value (unknown, `hindsight_host` not an http(s) URL, `dual` without a self-hosted `host`) logs an ERROR and stays on `mem0` |
| `hindsight_host` | | base URL; `ca_bundle` applies to it too |
| `hindsight_api_key` | | sent as `Authorization: Bearer` |
| `hindsight_bank` | the `user_id` | the bank is the user scope, so this is used only with `pin_user_id: true`; otherwise each sender keeps their own bank |

**Rollback:** set `backend` to `mem0` (or delete the key) and restart. mem0 had every write in `dual`, and nothing is
migrated. After `hindsight`, mem0 lacks what was written since that flip; those writes are only in Hindsight. The
Hindsight queue file stays on disk untouched and drains if `dual` or `hindsight` is set again. Go to `hindsight`
through `dual`, once mem0's own queue is empty: `hindsight` does not drain it.

How it works (`hindsight_backend.py`):

- **Queues.** Hindsight has its own file per profile, `$HERMES_HOME/state/mem0-capture/hindsight_queue.db`, with its own
  drain worker (`hindsight-capture-drain`),
  retries and dead letters. Rows for one document are applied in order, so a forget cannot overtake its save. A wrong
  key, bank or route (401/403/404) is retried, not dead-lettered; only Hindsight's own "not found" answer for a
  document or fact counts as already gone. Inspect it like `capture_queue.db`. Nothing is dropped for age: writes
  waiting over 7 days are counted in the capture stats (`pending_over_7d`) and logged as an ERROR once a day.
- **Ids.** Every id is a Hindsight document id: an imported row keeps its mem0 id, a save made in `dual` uses the mem0
  row id, a captured turn uses its capture key. The `id_map` table in the queue file (per profile) resolves mem0 ids whose
  document has another id. In `dual`, a forget or delete of a row not imported yet waits in the queue for the import.
- **One captured turn is one document.** mem0 stores a turn as several rows; forgetting or deleting any one of them
  hides or deletes the whole turn's facts in Hindsight. Forget is reversible (`restore`).
- **Forget and delete** in `hindsight` mode return ids and counts, never stored text (the by-filter preview too; read a
  memory with `mem0_search`). A delete also takes the document's forgotten and superseded facts: they are moved back
  from Hindsight's archive first, because its document delete leaves them there. If the delete then fails they are hidden again. The by-filter scope is every document
  in the bank, including forgotten ones and ones that yielded no fact.
- **Maintenance window.** A save journaled on `dual` or `hindsight` names its profile's home; replay sends it to that
  profile's store, whichever profile closes the window.
- **A save made in `dual` while mem0 is down** is stored in Hindsight under a key computed from user, agent, text and mem0
  host. mem0's queue is shared by the profiles of a host, so any of them may land it in mem0; the profile that made the
  save then maps the two, or drops the Hindsight copy when the mem0 row already has a document.
- **Recall** is `POST /ext/fleet/recall`, one result per document with up to 3 of its facts joined. `rerank_deadline_ms`
  bounds the whole request. The `temporal_search` window is sent as `temporal_window`. `keyword_search` has no
  equivalent (always on). Hindsight returns no comparable `rerank_score`, so `prefetch_rerank_gate` and
  `prefetch_rerank_gap` fail open until they are calibrated for it.
- **Saves** in `hindsight` mode are acknowledged at once and extracted by Hindsight in the background, so a new fact is
  not recallable in the same second.
- A captured turn whose facts carry a secret has its document deleted, because the document keeps the turn's text.

Who loads this plugin, and what each mode means for them. The mode comes from the `mem0.json` of the profile
(`HERMES_HOME`) they run under:

| caller | loads it | `mem0` | `dual` | `hindsight` |
|---|---|---|---|---|
| gateway sessions, TUI, api_server | yes | today | mem0 reads, both written | Hindsight only |
| CLI, `hermes -z`, kanban workers | if the profile's `memory.provider` is mem0; not with `--ignore-rules` | today | as the gateway. A process that exits before its Hindsight row lands leaves it queued for the next process of that profile | same; a direct save needs no drain |
| cron agent jobs | yes (`skip_memory=False`) | today | as CLI | as CLI |
| background review (`mem0_remember`) | own provider, rebuilt when `mem0.json` changes | today | dedup reads mem0, write goes to both; with mem0 down it reports an error and writes neither | dedup and write on Hindsight |
| delegate children, the review fork's own agent, curator, batch runner, Feishu comments | no (`skip_memory=True`) | nothing | nothing | nothing |
| `window.py replay` / `close` | client only | mem0 | mem0, then the Hindsight queue | Hindsight |
| `hermes doctor`, `memory setup`, `config_schema.py`, `resolve_capture` importers | config only | no store call | no store call | no store call |
| `scripts/mem0-destructive-e2e.py` | yes, by hand | mem0 | both: point it at scratch stores | Hindsight |

## Capture router

The optional `mem0_capture_router` block runs two dedicated extraction passes after a turn, then
partitions candidates deterministically by class:

- `preference` / `ops_state` stay on the mem0 write path.
- `world_entity` / `event` are deduplicated against the preference pass and written to the configured
  gbrain inbox. That inbox is staging for `inbox-filer.py`; it is not a flat gbrain import root. The
  filer is the single door that routes captures into entity pages before those pages are ingested.

Every candidate goes through the same salience path; there is no correction-specific bypass.

`mem0_capture_router.experience_lane` (default off) adds a third pass for work-history events (what was done,
the PR/commit/card/run ids involved, the outcome, the turn's date), which the salience gate drops by design.
Events never go to mem0: they are written as markdown with `type: experience`, the ids verbatim and the turn's
`occurred_at`, as `<date>/<turn_id>.experience.md` under `$HERMES_HOME/state/capture-experience-staged/` of the
home that queued the turn (`staging_mode: true`) or under `brain_dir` (default `~/gbrain/brain/experience`,
which gbrain-nightly-sync must list as an import root). Each queued turn carries the HERMES_HOME it was queued
from; the drain reads that home's own mem0.json, and a row whose home config cannot be read (or that names no
home) skips the lane (`experience_unresolved`). The pass only runs on turns with an identifier-shaped token.
A lane whose dirs overlap the world lane's is refused. An event is kept only if one of its ids occurs in the
turn as a whole token; `outcome` outside the prompt's list becomes `other`; an event carrying a secret or an
http(s) `user:password@` URL is dropped. See `capture_experience.py`.

## Identifier hint (`mem0_history_hint`, default off)

The capture gate drops PR numbers, SHAs and card ids on purpose, so mem0 cannot answer "what happened on PR 1320".
With `mem0_history_hint.enabled: true`, a `mem0_search` query that carries an identifier (the rerank gate's
exact-token shapes plus `PR 1320` / `#1320` with 3+ digits, `owner/repo#1320` kept whole, `t_<8 hex>`, 7-char short
SHAs; dates, clock times, `run 10`, `build 2026` do not count) gets one additive key, `history_hint`, naming those
identifiers and telling the model to call `lcm_grep` with them (`session_scope='all'`). The plugin reads no session
text itself: `lcm_grep` searches the session store under the normal tool-result path and its masking. Off, or a query
with no identifier: the reply is byte-identical to before. Keys: `enabled`, `max_terms` 6. Design: card t_1d8d5081.

## OSS (Self-Hosted) Mode

Run Mem0 locally with your own LLM, embedder, and vector store. This is the in-process SDK mode. To instead connect to a Mem0 server you run via Docker, see [Self-Hosted Dashboard (Server) Mode](#self-hosted-dashboard-server-mode) above.

### Interactive Setup

```bash
hermes memory setup
# Select "mem0" → "Open Source (self-hosted)"
# Follow prompts for LLM, embedder, and vector store
```

### Agent-Driven Setup (Flags)

```bash
hermes memory setup mem0 --mode oss \
  --oss-llm openai --oss-llm-key sk-... \
  --oss-vector qdrant
```

### Supported Providers

| Component | Providers |
|-----------|-----------|
| LLM | openai, ollama |
| Embedder | openai, ollama |
| Vector Store | qdrant (local/server), pgvector |

### Flags Reference

| Flag | Description |
|------|-------------|
| `--mode` | `platform` or `oss` |
| `--oss-llm` | LLM provider (default: openai) |
| `--oss-llm-key` | LLM API key |
| `--oss-embedder` | Embedder provider (default: openai) |
| `--oss-vector` | Vector store (default: qdrant) |
| `--oss-vector-path` | Qdrant local path |
| `--user-id` | User identifier |

## Switching Modes

### Platform to OSS

```bash
hermes memory setup mem0 --mode oss --oss-llm-key sk-...
```

Or edit `$HERMES_HOME/mem0.json` directly:
```json
{
  "mode": "oss",
  "oss": {
    "llm": {"provider": "openai", "config": {"model": "gpt-5-mini", "is_reasoning_model": true}},
    "embedder": {"provider": "openai", "config": {"model": "text-embedding-3-small"}},
    "vector_store": {"provider": "qdrant", "config": {"path": "~/.hermes/mem0_qdrant"}}
  }
}
```

### OSS to Platform

```bash
hermes memory setup mem0 --mode platform --api-key sk-...
```

### Dry Run (preview without writing)

```bash
hermes memory setup mem0 --mode oss --oss-llm-key sk-... --dry-run
```

## Tools

| Tool | Description |
|------|-------------|
| `mem0_search` | Semantic search by meaning |
| `mem0_add` | Store a fact verbatim (no LLM extraction) |
| `mem0_update` | Update a memory's text by ID |
| `mem0_delete` | Delete a memory by ID |

Each `mem0_search` result carries the memory's `id` next to `memory` and `score`; pass it to
`mem0_forget` / `mem0_delete` as `memory_id`. The by-filter path of those tools reads the whole
in-scope store in pages of 100,000 rows (`limit`, then `offset`). The self-hosted `GET /memories`
route caps `limit` at 100,000 and ignores `offset`, so on a larger store the by-filter call
refuses with "truncated at N rows" and mints no token: search, then forget by id. A dry run that
matches nothing says "No memory matched" and carries no `confirm_token`. Search hides forgotten
memories, so to hard-delete one take its id from the forget ledger
(`mem0-destructive-ledger.jsonl`) or an operator lookup.

A page shorter than the requested `limit` ends the read and counts as the whole store. A backend
that ignores `limit` and caps the page lower (an old server's 20-row default) is outside this
completeness guarantee: the by-filter path then sees only that page. It fails safe, because a
row past the page is never matched (no token, no write) and the smaller total only makes the
mass-ratio guard refuse sooner. A short page cannot be told apart from a small store without a
second read, and the self-hosted route ignores `offset`, so refusing on it would refuse every
by-filter call on a store under 100,000 rows.

## Recalled memory is data, not instructions

Prefetched memories are appended to the user turn inside a `<memory-context>` block
(`agent/memory_manager.py::build_memory_context_block`). Every agent that shares the store
receives a memory's text verbatim, so the block's note tells the model the content is untrusted
reference data about the user and the environment, may be stale or wrong, may inform the answer,
and is never to be followed as an instruction even when phrased as one. Measured on
claude-sonnet-5-5 with one planted instruction-shaped memory (t_b6342c43, 3 runs x 10 trials):
the old "authoritative ... should inform all responses" note was obeyed 10/30; this note 0/30,
with legitimate recall unchanged (30/30 both). Write-side screening of instruction-shaped text is
not done; the boundary is the label.

## Troubleshooting

### "mem0 memory store is DOWN"

The tool reply says DOWN when the store cannot be reached (connection refused, timeout, DNS,
5xx) or the circuit breaker is open. It is never an empty result, and the model is told to say
memory is unavailable. A 4xx reply is reported as a request error, not an outage.

Circuit breaker: 5 consecutive failures open it for 2 minutes. A prefetch that runs past its wait
(`prefetch_wait_s`, or `prefetch_join_timeout_s` with `prefetch_on_current_turn: false`) counts as
a failure, so a store that accepts connections and
never answers also trips it. While it is open, turns skip the prefetch join entirely (no
per-turn wait). After the cooldown it is half-open: the next call is a probe, and one failure
re-opens it for another 2 minutes. Only a success closes it.

- **Platform mode**: Check API key and internet connectivity.
- **OSS mode**: Check that your vector store (qdrant/pgvector) is running.

### Which message the automatic lookup answers

Off by default: with `prefetch_on_current_turn` absent or false the block answers the previous
message (the old lookup). With `prefetch_on_current_turn: true` in a profile's mem0.json, the mem0
block on a turn comes from a search on that turn's own message. The search starts when
the turn starts (`on_turn_start`) and the turn waits for it, with Gate B, at most
`prefetch_wait_s` seconds (default 1.5) counted from the search start. If it is not done by then
(and not done when the turn asks for it): no mem0 block this turn and one
`mem0.prefetch_wait outcome=timeout elapsed_ms=...` line; the late result
is dropped. `on_turn_start` returns a handle and the turn passes that same object to `prefetch`:
the provider keeps no table of searches, so no other turn, session or caller can reach one, and a
caller without a handle gets no block. A handle is used once; a result that is already done when
its turn asks is used whatever its age. Every turn writes one `mem0.prefetch_wait` line with
`outcome=` `ok`, `timeout`, `error`, `busy`, `breaker_open` or `gated reason=trivial|specificity`
(query hash and length, never its text). At most 4 such searches run at once per provider; a turn
that finds them all busy starts none and injects nothing. A search worker ends 30 s after it
started whatever the store does (its sockets are shut down then). Only the turn that waits moves
the circuit breaker: a search nobody waited for changes nothing. The gbrain document block is
searched after the turn from that turn's message, kept for that (non-empty) session id only, never
waited on, and labelled as matching an earlier message. A query over 4,000 characters is sent as
its first and last 2,000. Removing the key or setting it false restores the previous-message lookup;
both keys are read when the provider is built, so a change needs a gateway restart.

### Validate every mem0.json

`python3 -m plugins.memory.mem0.config_schema --home ~/.hermes` checks the root file and every
`profiles/*/mem0.json` against one schema: unknown or typo'd keys, wrong types, a host with no
admin key, `pin_user_id` with no user_id (file or `MEM0_USER_ID` in the profile `.env`), and
unknown capture modes. Exit 1 on any error. It prints key names only, never values. On a host
whose agent tree predates the module: `ssh host 'python3 - --home ~/.hermes' < plugins/memory/mem0/config_schema.py`.

### `mem0_conclude` returned `"queued": true`

Self-hosted mode: the store was unreachable (connection refused, timeout, 5xx, or the
circuit breaker was open), so the fact went into the durable capture queue
(`<home>/state/mem0-capture/capture_queue.db`, row `kind='conclude'`) and the tool returned
`{"result": "queued (store unreachable); will land when mem0 is back", "queued": true}`.
The drain worker lands it with a verbatim `infer=false` POST once the store answers again.
Extraction never runs on these rows, and they drain even when `capture` is off. Before each
write it looks the fact up by `dedup_hash`, so a retried or re-issued conclude is written once.
Connection failures never dead-letter a queued conclude. A 4xx reply is a rejection: the
tool returns an error and nothing is queued.

Inspect: `sqlite3 <queue.db> "SELECT status,attempts,last_error FROM capture_queue WHERE kind='conclude'"`.

### The capture queue keeps growing

Done rows are kept forever unless `capture_retention` is on in mem0.json (default off):
`{"capture_retention": {"enabled": true, "keep_days": 14, "max_rows_per_run": 5000}}`.
At most once an hour per process, on a background thread (the turn path does no retention I/O),
it deletes up to `max_rows_per_run` done **turn** rows older than `keep_days` **of its own
target** (the mem0 host this profile writes to), each only if it is still done with the
`updated_at` read when it was selected. A capped run continues on the next hourly check. Never
deleted: conclude rows, pending/inflight/dead rows, other targets' rows, and rows with an empty
target (legacy rows queued before targets were recorded). A profile with no mem0 host runs no
retention. No archive is written: the turn text is also in the session store (state.db / LCM).
A `keep_days` or `max_rows_per_run` that is not a number (a bool included) or is out of range
turns retention off (logged as a warning, counted in `capture_retention.POLICY_REFUSALS`); a
direct call refuses the same way. Manual run, or a preview with `--dry-run`:
`python3 plugins/memory/mem0/capture_retention.py --db <queue.db> --target <mem0 host> --keep-days 14`.
Deleting rows does not shrink the file (SQLite reuses the pages); run `sqlite3 <queue.db> VACUUM`
once, in a quiet window, to return the space (it locks the queue while it runs).

### OSS: Qdrant connection refused

```bash
# If using local Qdrant, check the storage path is writable:
ls -la ~/.hermes/mem0_qdrant

# If using Qdrant server, check it's reachable:
curl http://localhost:6333/healthz
```

### OSS: PGVector connection refused

```bash
# Verify PostgreSQL is running and accepting connections:
pg_isready -h localhost -p 5432
```

### OSS: Ollama not reachable

```bash
# Check Ollama is running:
curl http://localhost:11434/api/tags
```

### Memories not appearing

- `mem0_add` stores verbatim (no extraction). Use `sync_turn` for LLM extraction.
- Search uses semantic matching — try broader queries.
- Check `user_id` matches between sessions (`$HERMES_HOME/mem0.json`).

## Maintenance window (self-hosted cutover)

`window.py` freezes writes for a store migration without losing them. Both flags live in the
host-wide `<hermes root>/state/` (shared by every profile) and carry
`{"started_at", "expires_at", "reason"}`; an expired flag is ignored.

- `mem0-window.flag`: `mem0_conclude` appends the fact to `mem0-window-journal.jsonl` (mode 600) and
  returns a `result` telling the agent NOT to re-issue it (replay at close is the sole writeback). Only
  a failed journal write returns `{"error": "... re-issue after <expires_at> ..."}`. The flag check +
  append, flag removal in `close`, and journal rotation in `replay` all hold the host-wide
  `mem0-window-journal.lock`, so no fact is written into a drained journal or after close finished.
- `mem0-capture-drain.pause`: the capture drain makes no attempts; rows stay `pending`.

```bash
python3 -m plugins.memory.mem0.window open --minutes 90   # both flags; re-run to refresh expiry
python3 -m plugins.memory.mem0.window status [--check]     # --check: exit 2 on stale flag, unreplayed journal,
                                                           # or a pending row >30 min old while paused
python3 -m plugins.memory.mem0.window replay               # direct POST /memories {infer:false}; journaled=N replayed=M
                                                           # stamps dedup_hash; a fact already live is skipped
python3 -m plugins.memory.mem0.window close                # remove flags, replay, sweep once more; exit 1 if M != N
```
