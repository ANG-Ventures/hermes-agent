# Fleet memory provider (plugin `mem0`)

**The fleet's memory store is Hindsight** (`https://hindsight.ace`, bank `ace`) for reads and writes since 2026-12-24:
`"backend": "hindsight"` in `mem0.json` ("Backends" below). Our mem0 server is stopped since 2026-12-25 and kept for a
rollback only. The plugin folder, `mem0.json` and the `MEM0_*` variables keep their historical names. The store itself is
documented in `ANG-Ventures/mem0-selfhost-deploy`: `docs/HINDSIGHT-OPS.md` and `hindsight/README.md`.

The tools are named `memory_*`. The old `mem0_*` names still work as hidden aliases for one release.

Without a `backend` key the plugin talks to Mem0: the Platform v3 API, a self-hosted server, or the in-process SDK. The next
sections, up to "Backends", and "OSS (Self-Hosted) Mode" are about that.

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
3. Start a fresh Hermes session and call `memory_search` — it connects to your server.

The plugin authenticates with `X-API-Key` and uses the server's `/search` and `/memories` routes. `api_key` is optional — omit it only for servers running with `AUTH_DISABLED`.

> Setting `host` routes to the self-hosted server automatically. Don't set `mode: oss` — OSS takes precedence and ignores `host`.

## Backends: `mem0`, `hindsight`

Two keys in `$HERMES_HOME/mem0.json` pick the store. They are read when a provider is built, so a change needs a
new session (a gateway restart). Both absent = mem0: no Hindsight request is made and its code is not imported.
The fleet's profiles are on the last row, `backend: hindsight`, since 2026-12-24.

| step | `backend` | `recall_backend` | recall reads | writes go to |
|---|---|---|---|---|
| before (default) | `mem0` | absent | mem0 | mem0 |
| read flip | `mem0` | `hindsight` | Hindsight | mem0 |
| write flip | `hindsight` | absent | Hindsight | Hindsight |

| key | default | |
|---|---|---|
| `backend`, `recall_backend` | `mem0`; the same as `backend` | an unusable value (unknown, `hindsight_host` not an http(s) URL, `recall_backend: mem0` with `backend: hindsight`) logs an ERROR and stays on mem0 for both |
| `hindsight_host` | | base URL; `ca_bundle` applies to it too |
| `hindsight_api_key` | | sent as a bearer token; without it, the secret `MEM0_HINDSIGHT_API_KEY` is used (how a kanban loop on a pool host gets it) |
| `hindsight_key_refresh` | off | on a 401 the client reads `hindsight_api_key` from this file again and, if it differs, retries the call once: a rotated (or rolled back) key reaches a running gateway without a restart. Not when the file now names another host or bank |
| `capture_drain_workers` | `1` | how many queued rows one process sends at once, a whole number from 1 to 8 (anything else logs a warning and runs 1); ignored on `backend: mem0` |
| `supersedes_retires` | `false` | a correction forgets the one fact it names, never a whole statement of several, and a memory that is one fact only when it is named whole ("Corrections" below); ignored on `backend: mem0` |
| `hindsight_direct_delete_cap` | off | With keyed tools, direct deletes cannot use `force` to exceed `max_bulk` (default 25). Confirmed linked and filter deletes retain their review override. |
| `hindsight_update` | off | with `hindsight_atomic_delete` and `destructive_tools_enabled`: `memory_update`, one memory's text edited in place ("Edit" below) |
| `hindsight_curate` | off | forget and delete through the routes of our Hindsight fork: a single fact, `delete_linked`, by filter at any size, a wait for a running write (the four bullets from "One fact of a turn" below) |
| `hindsight_atomic_delete` | off | on `backend: hindsight`, run destructive tools as single-ID calls or batches over keyed changes and typed restore (below); does not enable the tools by itself |
| `hindsight_bank` | the `user_id` | the bank is the user scope, so this is used only with `pin_user_id: true`; otherwise each sender keeps their own bank |

### Read-only profiles, and recall by tool only

Two more `mem0.json` keys, read when a provider is built (a new session):

| key | default | |
|---|---|---|
| `read_only` | `false` | `true`: `memory_search`, `memory_profile` and the automatic recall work, nothing is saved. The save, forget and delete tools and the background reviewer's `memory_remember` are not offered, turns are not captured, the shared capture queue is neither filled nor drained, and the client sends no request that writes. It wins over `capture`, `MEM0_CAPTURE` and `destructive_tools_enabled`. Any value that is not a plain "no" counts as `true` |
| `auto_recall` | `true` | `false`: no lookup at turn start and nothing injected; the model searches with the tools. For a session whose first message says nothing to search for (a kanban worker's is `work kanban task <id>`) |

The prompt block and `memory_conclude`'s description say whether turns are captured now (`capture`, `MEM0_CAPTURE`,
`read_only`). A session keeps the text it started with until it is compacted, so a changed `capture` shows in the next
session; the capture itself follows at once.

`read_only` is a lock in this client. The Hindsight API key is one key with full rights, so whoever can read `mem0.json`
can still write with another client. The store logs every search under the profile's `agent_id`, read-only or not.

### When a fact was learned

| key | default | |
|---|---|---|
| `show_learned_date` | `false` | `true`: each recalled fact carries the day it was learned, in `temporal_tz`. The automatic recall shows `- (learned 2026-12-22) <fact>`, `memory_search` adds `"learned": "2026-12-22"` to each result. The day is the store's `created_at` (Hindsight: the fact's `mentioned_at`, for a captured turn the day of the turn, for an imported memory the day mem0 stored it). A fact without a date shows none. `supersedes` takes a line with or without the date |

Some facts already end in `| When: <date>`. That is the day of the event they tell of, written by the extraction, and not every
fact has one. Ranking does not change.

### Which message a fact came from

With `capture_provenance`, a fact captured from a turn that a Discord, Telegram or Matrix message opened keeps that message in
its metadata: `source_platform`, `source_chat_id`, `source_message_id`. A turn can hold several messages: an album, a burst of
photos, messages sent close together, a correction or a steer the model read while it ran. Then `source_message_id` is the one
that opened the turn, and `source_message_ids` lists them all with a space between, the opener first. The store writes several
facts from one turn and does not say which message each is from.

A turn names none when one of its messages stands in another chat (also the channel message a Discord thread was opened for, once
a message from the thread joins it), when a text typed in a Desktop client or sent by an API joins it, when `/queue edit` replaced
its text, or when a connector joined the messages without saying which. An automatic notice, a cron job, an API request and a text
typed in a Desktop client have none to name; a notice that arrives in the turn of a message leaves that turn's as they are.

| key | default | |
|---|---|---|
| `show_source_message` | `false` | `true`: `memory_search` adds `"captured_from": {"platform": "discord", "chat_id": "<id>", "message_id": "<id>"}` to a result that has it; of a turn with several messages that is the opener, and `"more_messages": 2, "more_message_ids": ["<id>", "<id>"]` names the others. It is where the fact was heard, not proof that the owner ruled it: an uncited owner rule keeps its label. The automatic recall does not show it |

### Whose words a captured turn holds

| key | default | |
|---|---|---|
| `attribute_turns` | `false` | `true`: the text of each captured turn starts with a line that names the surface and the sender of that turn, then the `user:` and `assistant:` lines follow as before |

The surface is the platform's label. The sender is the display name the platform gives, else the id; a turn
merged from several people's messages names them all. Examples:
`Telegram, sender Dana`, `Slack, sender U0123`, `Slack, bot Relay`, `Local session at the machine, the owner`,
`Telegram, sender not known`. A turn the gateway started itself (a finished process, a scheduled wake) reads
`Telegram, automatic notice, not a person's words`. In a merged turn a bot is `bot Relay` behind the people:
`Telegram, sender Dana and bot Relay`. A name is shown as its owner chose it: somebody called `Lee and Dana` reads as two
people.

In a shared chat (anything but a DM of one person) the text of each message is a block: every line of it starts with
`> `, so nothing a person writes can read as a name, as the first line or as somebody else's message. One person's turn is
`user: > I ordered gloves`. When several wrote, each message stands behind its writer's name: `user: Dana: > I ordered
gloves`, then `Lee: > please order masks`. Messages the queue merged into one turn (`queue_release_mode: merged`, a photo
burst) are the exception: they are one block behind all the names, and who wrote which part is not recorded. In front of a
block a name keeps only its letters, digits, emoji and usual name marks. In a DM of one person the text is stored as he
wrote it, without names or `> `. Neither the names nor the `> ` count toward the
16,000-character limit of a captured turn.

A group DM is a shared chat: Slack's, and a Matrix room without a name that has more than two members or whose member count
is not known, and a Buzz DM that `buzz dms list` names more than one other participant of. Some Buzz relays return an empty
list there; such a DM is stored as one person's. A chat behind the relay connector counts as a group DM when the connector
sends `shared_session`. A turn the gateway starts itself in a group DM knows it once somebody has written there. A Matrix
member count that fails counts as shared for that one message only.

In a shared chat somebody else may write while a turn runs. What happens then depends on `display.busy_input_mode`:

- `queue`: that message becomes its own turn, under its sender's name.
- `steer`: a message the running turn did not read becomes the next turn, under its own sender's name. **One the turn
  did read is in no document**, with the setting on or off.
- `interrupt` (the default): it depends on what the turn is doing when the message comes.
  - The model is answering: the message corrects the running turn, and one document holds both. The first line names
    everyone, and the correction says when it came: `Lee, during the turn: > please order masks`. A correction by the
    turn's own sender adds no names. Two accounts whose display names look alike (`Sam` and `Sam!`) get their ids
    behind it (`Sam (U1)`).
  - A tool is running: the message is handed over as in `steer`. **Once the turn has read it, it is in no document.**
  - The turn runs in the Codex app-server: the message goes to Codex directly and is in no document.

A message the running turn did not read keeps its sender when the gateway restarts before its turn runs. An automatic
notice that was handed back unread is stored as a notice.

Text that a Desktop or API client writes, into a running turn or into an idle chat, carries no sender. In a shared chat it
is `an unknown sender`'s (a turn of nothing else: `sender not known`); in a DM of one person it counts as the one person's.

Before hermes-agent had this (t_cca42d0c, 2026-12-29) `steer` and `interrupt` always stored the second person's words
under the first one's name in a shared chat. A gateway still on an older build needs `queue`.

The setting is read when a provider is built (a new session). Turns stored before keep their text, and `memory_conclude`
saves get no such line.

**What a background review may save.** Three `mem0.json` keys, read when a provider is built. All leave today's behaviour
when absent, and none touches a foreground save or a replayed fact.

| Key | Default | Meaning |
|---|---|---|
| `dedup_cosine_threshold` | `0.95` | `memory_remember` stores nothing when the closest stored fact scores this or more and the call names no `supersedes`. The reviewer gets the stored text back and can send only what is missing. Lower skips more repeats and more new facts: in a replay of one week (2026-12, 1,072 facts, two blind graders) the share of skipped facts whose main point the store did not hold was 3% at 0.92, 5-8% at 0.90, 17-22% at 0.85 and 38-44% at 0.80. Use 0.95. A reviewer whose fact was refused does not send the missing part: of the last 500 decisions to 2026-12-28 (Apollo, at 0.92) 12 were refused between 0.92 and 0.95, 7 of them with an identifier or number the stored fact lacks, and none came back |
| `review_keep_new_specifics` | `false` | `true`: a fact with a number or identifier that the closest stored fact lacks is stored, whatever it scores. That includes a changed value sent without `supersedes`: both facts stay, the newer one with its date. Of all 368 facts refused at 0.95 or more since 2026-10-05, 102 had one |
| `review_refuse_dated_status` | `false` | `true`: a fact that names itself a dated snapshot in its first 160 characters ("... state 2026-12-22 23:00 PT: ...", "... status as of Dec 22 ...") is refused, and the reviewer is asked for the part that lasts. "state since <date>" is stored |

**Read flip.** mem0 stays the one system of record. The plugin writes nothing to Hindsight: the migration tool's catch-up
copies new, forgotten, deleted and superseded rows from mem0, on a short interval. Until its next run Hindsight does
not have a new memory, and **still returns one that was just forgotten or deleted**. "Recall" is `memory_search` and the
automatic recall; `memory_profile`, forget, delete and the duplicate checks before a save read mem0. When Hindsight
fails or takes over 4 s (60% of `prefetch_wait_s` while a turn waits), that call reads mem0 instead and logs one line;
after 5 failures in a row Hindsight is skipped for 2 minutes. Results carry the mem0 row id (`mem_id`, set by the
import), so forget and delete work on them. A result without one has an id starting `hindsight:`, and forget and
delete refuse it.

**Rollback.** Delete both keys and restart; nothing is migrated. At the read flip nothing is lost. After the write flip
nothing copies back: mem0 lacks what was written since, and those memories are only in Hindsight. Writes still queued
for Hindsight stay in the queue file.

**Order of the write flip.** Let `capture_queue.db` drain its mem0 rows, run a last catch-up, then set `backend`. Saves
still held for mem0 (queue rows, the maintenance window's journal) are kept, but only a profile on `backend: mem0` would
send them. A provider that starts on `backend: hindsight` and finds some logs one ERROR with the counts. Hand them over
once per machine, after its last profile is flipped and before `window.py close`:

    HERMES_HOME=~/.hermes venv/bin/python -m plugins.memory.mem0.readdress --dry-run   # counts per profile and target
    HERMES_HOME=~/.hermes venv/bin/python -m plugins.memory.mem0.readdress             # exit 0 = nothing left for mem0

It refuses (exit 2) while that profile is on `backend: mem0`, contacts no store, and a second run changes nothing. A turn
goes to the bank of the profile that queued it. It stays held (exit 1, reason printed) while that profile is on mem0,
when the profile pins no `user_id` (the row does not say whose turn it was), or while it is being sent. The profiles of
one machine must share one `hindsight_host`, and must have pinned the same `user_id` when the turn was queued.

The moved rows are sent once the drain pause is over, by the next session (with capture on, also the next turn) of a
profile with that bank: on an idle machine, send one message. A row whose earlier send to mem0 timed out may have landed
there and been imported; Hindsight then holds that text twice.

On `backend: hindsight` (`hindsight_backend.py`):

- **Queue.** The same `capture_queue.db`, drain worker, retries and `capture_retention` as mem0. A row's `target` is
  `<hindsight_host>#<bank>`, so no other store's or bank's worker takes it. A wrong key or route (401/403/404) is
  retried, not dead-lettered. A bank that does not exist yet is created by its first write. Queued writes keep the date they were said on.
- **Several rows at once** (`capture_drain_workers`): a turn waits for its extraction, so one worker sends about 3 turns
  a minute. Turns of one session are still sent one after the other, oldest first, because Hindsight compares a new
  turn with what it already holds (near-duplicate skip, supersession). A turn waiting out a retry does not hold back
  the later ones of its session.
- **Ids** are Hindsight document ids. An imported row's document id is its mem0 id, so ids from before the switch work.
- **One captured turn is one document**: forgetting or deleting it by that id takes all of the turn's facts. Forget is
  reversible.
- **Keyed tools** (`hindsight_atomic_delete: true`). These rules replace the legacy forget, restore, delete and
  maintenance behavior below. `memory_forget(memory_id, reason)` hides live facts; the reason is optional, non-sensitive
  and limited to 120 characters. `memory_delete(memory_id)` irreversibly erases the target, including archived facts.
  Both take a document ID or one `fact:<uuid>`; `hindsight_curate` controls whether search shows fact IDs.
  A scrubbed memory or one with no live facts cannot be hidden. Nothing is removed from the capture queue.
  A pending or in-flight local save for the document or an open maintenance window means **not applied**. A save that the
  store is still writing is waited for (inspected again for up to 18 of the call's 30 seconds), then **not applied**: ask
  again when it has ended. The store counts open saves and does not name their state, so a failed save, which does not end
  by itself, gets the same words. No hold, replay or fallback. A new save after the last local check is a separate write, not fenced here.
- **Several IDs.** Supply `memory_ids` (a list; a `memory_id` alongside it comes first). Duplicates run once.
  Fact UUIDs are compared case-insensitively before counting or sending. Document IDs remain case-sensitive.
  A single `memory_id` with default flags still gets a single reply; with `force=true` it runs as a list of one.
  Restore takes the same IDs. No confirmation for explicit IDs without `delete_linked`. Each ID gets a fresh inspection, attempt and
  result. This is **not** a transaction over the whole list: the first failure or unknown result stops the call.
  Earlier changes stand; see `results` for each receipt, unconfirmed key or skipped ID. Each change has at most
  30 seconds within a 300-second batch deadline. Never repeat the whole list to resolve an unknown result.
- **By filter.** Instead of IDs, pass `filter` (literal substring, 3–500 characters). One `/ext/fleet/select`
  per call searches facts in this bank, including archived facts. `all` and `everything` are literal, not aliases.
  A filter is its trimmed text: the client trims it before it sends it, and a reply names it (`filter`) when that changed it.
  Only the store decides the length. The dry-run shows up to 25 fact IDs, not text; a forget's also the `document_id` of each,
  which takes one more inspection per fact. The selector does not return liveness. In a forget batch, the store's `nothing`
  refusal counts as `not_live`, not a new change: the fact was hidden before, forgotten or superseded, and the store does not
  say which. The attempt counts toward the hourly cap and the batch continues. A single forget still reports this as not applied.
  It refuses a mass match (at least 90% of the bank or 200 facts); no token for zero matches. No filter restore.
- **Linked delete.** `memory_delete(memory_id=..., delete_linked=true)` previews every ID, even when only the root
  was found. In the order you named the roots, each chain finishes before the next starts. Each runs oldest
  first, including explicitly named predecessors. Shared IDs run once. A live inferred link stops the batch
  without an error: the result and ledger say `kept_live`. After any non-erasure the rest are `skipped`
  (not attempted). Don't combine this with a filter. Neither selection needs `hindsight_curate`. Proof on Aegis, with
  made-up text that it erases again: `MEM0_AGENT_ID=aegis python -m plugins.memory.mem0.aegis_probe --apply-aegis --chain`.
- **Confirm** either preview by repeating with its single-use `confirm_token` within 300 seconds. A new selection
  must match the operation, target, agent, roles and ordered ID/version pairs. You may repeat the same roots in
  any order: the token retains their original order, and only the preview order can run. A changed selection
  requires a new preview. Each write also sends the confirmed version. Select and linked reads get up to 120 s each,
  within the batch deadline. One that fails or gets a server error counts toward the circuit breaker; a refusal does not.
  Review/absolute limits are 25/100 deletes and 100/500 forgets or restores, counting links. `force=true` lifts only
  the review limit. Hourly limits apply at confirmation, not preview. A refusal may consume its token; preview again.
- **Receipts.** Inspection, hide, erase and receipt reads use only `/ext/fleet/memory-change`. With an older store a
  missing route refuses the call; even inspection must never reach the legacy delete handler. If an invalid Hindsight
  configuration falls back to mem0 for reads, these tools are disabled, not redirected to mem0. On either backend,
  an unreadable or malformed `mem0.json` disables forget, restore and delete even with the environment override.
  This includes non-JSON constants and an invalid explicit backend. `hindsight_atomic_delete`, `hindsight_curate`, `hindsight_update` and
  `hindsight_direct_delete_cap` accept only JSON booleans. Omission means off; strings (even `"false"`), numbers and null disable destructive calls.
  Search and save still use what they can read. Repair the file and start a new session.
  Only an explicit Busy can repeat the same key and generation, and only while 12 seconds of the call are left: the store
  takes up to 10 to say that another transaction holds the memory. Then the call ends with **not applied** and the store's
  reason; that is no outage for the circuit breaker, and neither is a read-only store. After a lost
  answer only receipt reads are sent, within the same 30 seconds. If unconfirmed, do not repeat the mutation: check
  `bin/mem0ctl hindsight-stack receipt --host HOST --key KEY`. A reply to a forget of
  one fact has its `document_id`; when the reason sent is not the one given (cut, line breaks, none), it has `reason`.
  `memory_forget(memory_id, restore=true)` takes either ID: a `fact:` ID restores that fact, a **document** ID all eligible
  forgotten facts; never scrubbed or superseded ones. It uses `/ext/fleet/retire`, which commits fact by fact without a key or
  receipt. On an unconfirmed restore check for partial changes; `restored_facts` and `unknown_facts` are what the store
  named. A store without that route (`FLEET_RECORDS` not `read`) means restore is switched off: the reply says so, for each
  ID of a list, and the attempt is given back to the hourly cap.
- **Edit** (`hindsight_update: true`, needs the two switches of the keyed tools). `memory_update(memory_id, text, reason)`: one ID per
  call, a `fact:` ID for one fact, a document ID for a whole save (refused for a turn with several live facts; search shows `fact:` IDs only with `hindsight_curate`). In one transaction of
  the store the old text is hidden as superseded by the new one, the new one can be found, and the receipt names the agent. The new
  text has an ID of its own, `new_id`. At most 3,000 characters; a text or reason that looks like a secret or that the memory manager would mask (a signed link, a card number), and an owner rule without its
  message ID, are refused before anything is sent. It counts as one forget. Undo: `memory_forget` with the **old** ID and `restore=true`;
  that hides the new text. Edits of edits are undone last one first. The store must have `HINDSIGHT_API_FLEET_CURATE` and
  `HINDSIGHT_API_FLEET_INSTANT_DELIBERATE` on. Both texts, and who changed them when: `HindsightClient.history(memory_id)`; no tool
  shows it, as with mem0. Proof on Aegis: `MEM0_AGENT_ID=aegis python -m plugins.memory.mem0.aegis_probe --apply-aegis --edit`.
- **Hourly caps count attempts sent**, not successes: 50 deletes and 200 forgets (including restores) by default per
  agent. Before sending a change, the client must append and sync one `sent` row to `mem0-destructive-ledger.jsonl`.
  Failure stops the call. Only ledger locks are taken. Waits end with the call's 30 seconds or its cancellation, and
  a call that ended while waiting spends no slot. Malformed old rows (including a row count that is not a non-negative
  integer) are skipped with a warning; valid attempts still count.
  Busy retries and the second, outcome row do not count again. A crash or stop after that
  append can consume a slot even if no request arrived. No stored text or reason goes in either row.
- **Enable in order.** First deploy the store with keyed receipts **and** the metadata scrub exclusion in typed restore.
  Enable `HINDSIGHT_API_FLEET_CURATE=on` and, after record backfill and zero missing records,
  `HINDSIGHT_API_OPERATION_VALIDATOR_FLEET_RECORDS=read`. Close and drain any legacy window first. Before upgrading
  or rolling back the plugin, stop all agents and capture reapers that write the same ledger. Never overlap versions:
  older writers do not take the `.lock` sidecar. Restart on one version with destructive tools off. In Aegis's `mem0.json`
  set `backend: hindsight`, `hindsight_atomic_delete: true` and `destructive_tools_enabled: true` together. Reload the
  profile. On a disposable document, verify forget gives a receipt and no live facts, restore brings back only eligible
  facts, delete gives a receipt and no document or archived facts. Then repeat per authorized agent. Undo in reverse:
  disable destructive tools and reload **before** removing the atomic flag (otherwise legacy deletion returns), then
  restore the previous server settings. Switching off does not undo an erase.

The following destructive-tool behavior applies with `hindsight_atomic_delete` **off**:

- **One fact of a turn** (`hindsight_curate: true`, default off; needs an app with `HINDSIGHT_API_FLEET_CURATE: "on"`,
  so switch that on in mem0-selfhost-deploy first). A `memory_search` result is then named by its best fact, `id: "fact:<uuid>"`, with the
  `document_id` beside it and the document's other matching facts under `same_document`; count, order and the automatic
  recall do not change. Forget, restore and delete take either id. A save that the store shows as its whole saved text
  (`fleet_saved_text`; the result says `saved_text`) has its document's id as `id`, so forget, restore and delete by the shown
  id take every fact of it. An app that does not say `saved_text` yet gives the id of one fact there. The ledger row of a fact has the `fact:` id and the
  `document_id`. Deleting a fact replaces the turn's raw text in the store by the remaining facts. **Limits:** a forgotten
  (not deleted) fact's words stay in that raw text, which the store still ranks the turn by and sends to its reranker; a
  fact's id changes when its document is written anew (an old one is then "not_found": search again); a remaining fact that
  repeats the deleted words keeps them. **A memory that lost a fact takes no later text** under its document id, also after
  its last fact: a saved statement's id is made of its words, so saving the same words again is refused with "nothing was
  stored" and the way out, which is to delete that id (by the operator, for a profile without `memory_delete`). It does not
  expire; the same turn sent again adds nothing. The reply says
  so when the delete also dropped a waiting write of that turn (`queued_dropped`), when the turn has no vector now
  (`reembedded: false`), and when the typed graph could not be cleaned.
- **`delete_linked`** (needs `hindsight_curate`; otherwise the reply says that it was ignored) also deletes the memories that
  this one replaced, and those that they replaced: every fact marked `superseded_by:<this id>`, and the one older fact whose
  text this memory's `supersedes` quotes, the calling agent's own memories only. mem0 documented this and its self-hosted
  server never did it, so the rule is the tool text's. When there are such memories the first call deletes nothing: it lists
  the ids, each with when it was last `saved` (or restored) and whether it is `live`, and gives a `confirm_token`, as by filter.
  No text is shown: a reply would keep a copy of what is being deleted. **In doubt a memory is not in the list**: one that was
  saved again, restored or only retagged after the correction, or whose correction was itself rewritten, is left alone and
  counted in the note. **A linked memory that is live, or that a write waits for, is never deleted**: the store looks in the
  delete's own transaction, the result says `kept_live` (counted in `linked_kept`, not against the cap), and the rest of the
  chain goes on. This does not hold for the ids that the caller named. A token is good for one operation, on the memories as they were shown: one that is written, hidden or
  restored in between is refused, also when the delete was held by a maintenance window (then none of it is deleted, and the
  held row is set aside for the operator); the store checks the version again in the delete itself. A confirmed delete is also refused while a save of the memory is open, here or in the store, and the reply
  names its state (`pending`, `processing`, or `failed` or `cancelled`, which can be run again); it never takes that save out of
  a queue. A delete by id that a window
  holds is bound the same way to the memory as it was then, if the store answered and no change held before it names the same id. The chain counts against the soft and hourly caps; the reply has `linked`
  (found), `linked_deleted`, and a note about the links that were left alone. With the switch, `force=true` lifts the soft cap (25) of a
  delete by id up to the hard ceiling (100); the ledger row says `force`.
- **By filter** (needs `hindsight_curate`): the store applies the filter, so the preview and the confirmed run work at any
  size. A match is one fact that holds the text, live, forgotten or superseded, not the turn around it, and `count`,
  `total_in_scope`, the floors and the caps count facts. The text must have 3 to 500 characters without the spaces around it,
  which are not sent; the store decides that. A blank one, `*` and `all` are refused without a request. The token is good for the facts as they were when
  previewed, also for a delete or forget that a maintenance window held (one that changed since: the held row is set aside, and
  nothing of it is done). A delete sends each version along and the store checks it as it deletes; a forget, which can be undone,
  is checked just before. The ledger row says `force` when that lifted the soft cap. Without
  the switch the plugin reads the whole store first and refuses above 100,000 rows.
- **A delete during a write** (needs `hindsight_curate`) waits for that write, by this machine's queue or by the store's worker,
  and then deletes. The plugin waits, by asking again: the store refuses at once while a worker writes. One call waits 30 s in
  all, for all its ids, starts no delete after 300 s, and stops when the turn is interrupted. If the write takes longer the
  reply is "not applied, retry", and nothing was changed: a queued write that the delete had taken out is back in the queue, as
  after every answer that refuses the delete. Only when it is not known whether the store applied it does the write stay out,
  and the reply and the ledger say so (`queued_save_dropped`). With or without the switch,
  only the delete itself puts the write back, on an answer that nothing was deleted. When the process dies before the answer,
  the queue drops the write after 5 minutes, because the store may have deleted the memory, and the ledger gets a row with
  `queued_save_dropped` and outcome `unknown`. **Limit:** the same text saved again to the queue in those 5 minutes is that
  same row, and goes with it. Without the switch it fails at once, and the store's own refusal is an HTTP
  500. **Limit:** a turn that another machine is sending is not seen; when one fact of it was deleted, the store refuses what
  that machine sends.
- **Forget and delete** drop a write of that memory, for this bank on this host, that is still queued, so it cannot come
  back, and answer "still being written" while one is being sent. A forget says so (`queued_save_dropped`, with `facts`,
  the count of live facts it hid), also when nothing was live or stored yet; `nothing_changed` means no live fact and no
  waiting save. By document id it drops the save before it asks the store: in an outage the reply is a failure that says the
  save is dropped and the stored copy is not forgotten, and it counts against the hourly cap. When only some facts of a
  document could be hidden, the outcome is `partial`, and `facts_hidden`, `facts_not_hidden` and `facts_unknown` name them;
  the same call again finishes it, `restore: true` undoes it, and it counts once. With `hindsight_curate` the restore of a
  whole document names every fact it brought back (`facts_restored`), because one that was forgotten on its own before comes
  back too: forget that one again by its id. A restore that stops halfway names them as well, with `facts_not_restored` and
  `facts_unknown` (no proof either way, a reset connection too; one that the next restore does not name was back already).
  A captured turn that waits and is
  not stored yet is "not_found" without `hindsight_curate`, "still being written" with it. They return ids and counts, never
  stored text (the by-filter preview too).
  A delete by document id also takes a save that is not stored yet: from this machine's queue (`queued_save_dropped`), with
  `hindsight_curate` also from the store's own (`queued_dropped`), where a save waits some seconds after it is acknowledged. In
  an outage it drops a waiting save as a forget does, says that a stored copy was not deleted, and counts it; not for a
  memory that `delete_linked` added or that was confirmed in one version. "not_found" means that it is in none of these places.
  A delete also takes the document's forgotten and superseded facts, which Hindsight's own document delete leaves
  in its archive.
- **Credentials.** A turn whose extracted facts carry a secret has its document deleted. Hindsight also keeps the turn's
  text, which this plugin does not scan: the store's own credential scan (mem0-selfhost-deploy) must cover it first.
- **An outage**: automatic recall injects nothing and logs one line, `memory_search` answers "store is DOWN", saves and
  turns are queued.
- **Recall** is `POST /ext/fleet/recall`, one result per document with up to 3 of its facts joined. `rerank_deadline_ms`
  bounds the whole request. The `temporal_search` window is sent as `temporal_window`; it ranks,
  it does not filter. Each search also sends the time in `temporal_tz` as `query_timestamp`, so where no window is sent (the
  automatic recall) Hindsight reads "yesterday" and "last week" from the user's day, not the UTC one. `top_k` above 10 is sent, and up to 50 documents come back; a search with an `agent_id` or
  `write_kind` filter scores at most 60 facts, so there documents with several facts can leave fewer than 50. Other
  filters raise an error. Reranking and keyword matching are always on, whatever `rerank` and `keyword_search` say;
  `"hindsight_kill": {"rerank": true}` (or `"keyword"`) turns one off, from the next search on, without a restart.
  Every other leg still answers. The store must know `skip_legs` (mem0-selfhost-deploy, t_55ae0ffc); an older one ignores it.
  `retrieval_kill` does not act here: the canary sets it from mem0's results. Hindsight returns no comparable `rerank_score`, so `prefetch_rerank_gate` and
  `prefetch_rerank_gap` fail open until they are calibrated for it. This bullet holds for the read flip too.
- **Corrections** (`memory_remember` with `supersedes`, the background reviewer's tool). By default the new fact is stored
  with the old text quoted in it and the old one stays live. With `supersedes_retires: true` the old one is forgotten,
  after the new one can be found, when `supersedes` names exactly one fact of the same bank and agent, out of a memory of
  several: by its `fact:` ID or its text (with or without the ` | When: ...` details). **A memory that is one fact stays**
  when it is named so: a save that the store keeps word for word (`VERBATIM_KINDS`) is one fact, whatever it says, and its text
  or ID only points at it. The new fact is stored as `<fact> (Corrects: "<old text>")`, both are live, a search that
  finds both shows the new one first (of a chain of corrections the newest), and the reply has `not_retired` and `old_save` (`id`, `whole:<document id>`, and
  `memory`). The same call with that id as `supersedes` says that nothing else in the old text is still true: it hides the
  old one and stores nothing twice, also when it is sent again. A fact that was hidden before the memory was last stored may be a copy and does not make it a
  memory of several; a fact that is the whole saved text is always treated as one. Old text that looks like a secret is not copied:
  the quote and the reply say `[withheld: secret-shaped]`. **A statement or
  captured turn of several facts is never hidden whole**, named by what was saved or by its facts joined as a search returns
  them: the correction may be about one of them only. That holds too when one fact is live and its others were hidden before.
  The new fact is stored without the quote, the old ones stay live, and the reply has `not_retired` (why) and `live_facts`
  (`id` and `memory` of each). The same call with the ID of the wrong one as `supersedes` hides that one and stores nothing
  twice; for a second wrong one, call once more. Several matches or none change nothing either (`not_retired`). One of several facts
  that holds two claims still goes whole. The hidden fact's reason is `[FORGOTTEN] superseded_by:<id of
  the new document>` (through the store's retire route also ` retired_by:<agent>`); `memory_forget` with `restore` and the id in `retired` brings it back. Each one counts as a forget
  against `max_forget_per_hour`. When a hide fails or gets no answer, every fact that it may have hidden is set back; if that
  fails too, `not_retired` and the ledger (`partial`) say that the old memory may be partly hidden, with its id.
- **Saves** are acknowledged at once and extracted in the background: a new fact is not recallable in the same second.
  **Recall returns a save word for word**: the extraction still writes facts from it (`infer=false` is mem0's and does nothing
  here), but `fleet_saved_text`, on in production since 2026-12-26, shows the saved text in their place (748 of 749 saves in
  the measurement). A save that was corrected, partly forgotten or too long for the answer is shown as its facts.
- **mem0's maintenance window** does not refuse saves here. It still pauses the drain, so queued rows wait for it to close.
  `window open --store hindsight` holds every write (see "Maintenance window on Hindsight").

Who loads this plugin, and what each step means for them. The keys come from the `mem0.json` of the profile
(`HERMES_HOME`) they run under:

| caller | loads it | before | read flip | write flip |
|---|---|---|---|---|
| gateway sessions, TUI, api_server | yes | mem0 | recall Hindsight, writes mem0 | Hindsight only |
| CLI, `hermes -z`, kanban workers | if the profile's `memory.provider` is mem0; not with `--ignore-rules` | mem0 | as the gateway | as the gateway; a queued row waits for the next process with that target |
| cron agent jobs | yes (`skip_memory=False`) | mem0 | as CLI | as CLI |
| background review (`memory_remember`) | own provider, rebuilt when `mem0.json` changes | mem0 | mem0 (duplicate check and write) | Hindsight |
| delegate children, the review fork's own agent, curator, batch runner, Feishu comments | no (`skip_memory=True`) | nothing | nothing | nothing |
| `window.py replay` / `close` | client only | mem0 | mem0 | mem0: replay before the last catch-up, or run `readdress` first |
| `hermes doctor`, `memory setup`, `config_schema.py`, `resolve_capture` importers | config only | no store call | no store call | no store call |
| `scripts/mem0-destructive-e2e.py` | yes, by hand | mem0 | writes mem0, search Hindsight: expect stale reads | Hindsight: point it at a scratch bank |

## Owner rules

A memory that says something is the owner's rule or decision ("Ace ruled ...", "per the owner", "Ace wants ...") must name
the message that proves it. The matcher, `ruling_citation.py`, is the text part of hermes-home's
`scripts/lints/ruling-citation-lint.py`, which checks kanban cards: change a pattern there first, then here.

- **Save.** `memory_conclude` and `memory_remember` refuse an uncited claim before anything is searched, queued or sent. The
  source goes in the same sentence: a Discord message id, `Telegram msg <n>`, a message link, or an `sr_` id that
  `<fleet home>/state/config/owner-rules.jsonl` (new rules on this host) or `<fleet home>/config/owner-rules.jsonl` holds. Another memory's id is not a source. It is also kept in the metadata (`owner_rule_source`), because the facts
  Hindsight extracts from the text can lack the id. Writes held or queued before the check are not checked again.
  `RULING_CITATION_LINT=0` turns the refusal off, as it does for cards. Automatic capture is not refused: it cannot be
  asked for an id.
- **Recall.** A row that states such a rule and names no message anywhere in its text is labelled `no source message, not proof of a rule`: as
  `owner_rule` in a `memory_search` result (with `hindsight_curate`: on each fact it shows, judged alone), in brackets after the line in `memory_profile` and the automatic recall. A row
  whose text lacks an id kept in its metadata shows `source: <ids>` there. `supersedes` takes a line with or without that bracket. Nothing is changed or deleted in the store.
  `"owner_rule_label": false` in `mem0.json` (default `true`, read when a provider is built) turns the label off.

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
With `mem0_history_hint.enabled: true`, a `memory_search` query that carries an identifier (the rerank gate's
exact-token shapes plus `PR 1320` / `#1320` with 3+ digits, `owner/repo#1320` kept whole, `t_<8 hex>`, 7-char short
SHAs; dates, clock times, `run 10`, `build 2026` do not count) gets one additive key, `history_hint`, naming those
identifiers and telling the model to call `lcm_grep` with them (`session_scope='all'`). The plugin reads no session
text itself: `lcm_grep` searches the session store under the normal tool-result path and its masking. Off, or a query
with no identifier: the reply is byte-identical to before. Keys: `enabled`, `max_terms` 6. Design: card t_1d8d5081.

## Private gbrain pages (`mem0_gbrain.private_slug_prefixes`, default absent)

The gbrain document block and the `docs` key of `memory_search` list page slugs and titles from the whole brain, in
every chat. `private_slug_prefixes` keeps the pages under a slug prefix out of both, except in the chats that own them:

```json
"mem0_gbrain": {"private_slug_prefixes": {"clients/acme/": ["1234567890"]}}
```

Each prefix maps to a list of chat or thread ids; an empty list hides the pages everywhere. A session with no chat id
(CLI, cron, subagent) is on no list. The match ignores case. A value of any
other shape (`null` too) turns the whole document leg off and logs one error per session. Absent or `{}`: no filter.
Read when the provider is built, so a change needs a gateway restart.

The direct tools `gbrain_search` and `gbrain_think` (from the gbrain MCP server or the fleet-knowledge plugin) follow the
same setting, whether or not the document leg is enabled; they read it on every call (`gbrain_tools.py`):

- `gbrain_search`: hidden rows are dropped and `private_pages_hidden` says how many. The limit counts before the drop.
- `gbrain_think`: the answer is refused when it names a hidden page, in its sources or its text. gbrain 0.60 cannot leave
  a slug prefix out of one `think` call, so an answer that used a hidden page without citing it is not caught.
- A malformed setting, an unreadable `mem0.json` or a result in an unknown format is an error, never unfiltered rows.

Only processes that load this provider are covered. `rail.sh` run from a terminal is not filtered.

## Note text in recall (`mem0_gbrain.text_chars`, default 0 = names only)

By default recall hands over a page's slug and title, never its text, and with `prefetch_on_current_turn` the names belong
to the message before. An agent that does not open the page misses the answer. With `text_chars` above 0:

- the turn's document block (current-turn mode only) and the `docs` key of `memory_search` carry the passage gbrain
  matched (`text`), best hit first, until `text_chars` characters are spent over all hits together. A passage that does
  not fit ends in `[cut]`;
  later hits stay names only. With under 200 characters left a passage goes in whole or not at all;
- with `prefetch_on_current_turn: true` the documents are searched for this turn's own message, beside the memory
  search and inside the same `prefetch_wait_s`. Not done by then: no document block, and one
  `gbrain.turn_docs outcome=timeout` line. With a wait under 0.2 s no documents are searched. If the session id changes
  before the turn reads them, the documents are dropped. Nothing is searched after the turn. A message that starts like an order
  ("fix ...", "send ...") still searches no documents;
- with `prefetch_on_current_turn: false` the turn's block stays names only, because it belongs to the message before and to
  no session. Only `memory_search` gives text.

`private_slug_prefixes` applies first, so a hidden page gives no text either. The text goes to the model provider and stays
in the chat's context like any recalled memory, so 3000 costs about 750 tokens per question. Measured with 16 questions
on 12 made-up notes of about 2,300 characters per passage, answer present in the first message's block: 0 of 16 at 0,
6 at 600, 11 at 1500, 15 at 3000 and at 4000. Read when the provider is built, so a change needs a gateway restart.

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
| `memory_profile` | List one page of stored memories |
| `memory_search` | Semantic search by meaning |
| `memory_conclude` | Store one fact. Verbatim on `backend: mem0`; on `hindsight` extracted into facts and returned word for word ("Saves" above) |
| `memory_forget` | Hide a memory from recall, reversible; only with `destructive_tools_enabled` |
| `memory_delete` | Delete a memory by ID; only with `destructive_tools_enabled` |

Each `memory_search` result carries the memory's `id` next to `memory` and `score`; pass it to
`memory_forget` / `memory_delete` as `memory_id`. The by-filter path of those tools reads the whole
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

### "memory store is DOWN"

The tool reply says DOWN when the store cannot be reached (connection refused, timeout, DNS,
5xx) or the circuit breaker is open. It is never an empty result, and the model is told to say
memory is unavailable. A 4xx reply is reported as a request error, not an outage.

Circuit breaker: 5 consecutive failures open it for 2 minutes. A prefetch that runs past its wait
(`prefetch_wait_s`, or `prefetch_join_timeout_s` with `prefetch_on_current_turn: false`) counts as
a failure, so a store that accepts connections and
never answers also trips it. While it is open, turns skip the prefetch join entirely (no
per-turn wait; `prefetch_late_join` still asks beside the turn). After the cooldown it is half-open: the next call is a probe, and one failure
re-opens it for another 2 minutes. Only a success closes it.

- **Platform mode**: Check API key and internet connectivity.
- **OSS mode**: Check that your vector store (qdrant/pgvector) is running.

### Which message the automatic lookup answers

Off by default: with `prefetch_on_current_turn` absent or false the block answers the previous
message (the old lookup). With `prefetch_on_current_turn: true` in a profile's mem0.json, the mem0
block on a turn comes from a search on that turn's own message. The search starts when
the turn starts (`on_turn_start`) and the turn waits for it at most
`prefetch_wait_s` seconds (default 1.5) counted from the search start. If it is not done by then
(and not done when the turn asks for it): no mem0 block this turn and one
`mem0.prefetch_wait outcome=timeout elapsed_ms=...` line; the late result
is dropped. `prefetch_grace_ms` (default 0 = off, at most 1000) lets such a turn wait that much longer, counted from the moment it
stops waiting; an answer that comes in that time is used and its line says `outcome=ok ... grace=1 ...`. The store is still told
`prefetch_wait_s`. `prefetch_late_join` (default false) looks for the full answer beside a turn that went on without it, after a
timeout, an error, an answer from keywords (`late=keywords`) or a search that was never sent (`busy`, `breaker_open`): the turn's next tool result carries it, without the memories the turn
already has; an answer from keywords is handed over too, and the search goes on; when the turn ends, the search for it stops, also one the store has not answered (within about 1 s). It costs no wait and at most four more searches per such turn, and writes
one `mem0.prefetch_late outcome=handed_over|none|busy` line (handed over = given to the turn, not read by the model; busy = four
others were already looking). `on_turn_start` returns a handle and the turn passes that same object to `prefetch`:
the provider keeps no table of searches, so no other turn, session or caller can reach one, and a
caller without a handle gets no block. A handle is used once; a result that is already done when
its turn asks is used whatever its age. Every turn writes one `mem0.prefetch_wait` line with
`outcome=` `ok`, `timeout`, `error`, `busy`, `breaker_open` or `gated reason=trivial|specificity`
(query hash and length, never its text). A turn that waited (`ok`, `timeout`, `error`) ends its line with `sent_ms=`
and `recv_ms=` (from the search start until the request was sent and until the answer was read whole; `-` = not by then)
and `woke_late_ms=` (how long after the time it asked for, grace included, the waiting turn ran again); a `timeout` also has
`loadavg_1m=` and `threads=` (live threads of the process). At most 4 such searches run at once per provider; a turn
that finds them all busy starts none and injects nothing. A search worker ends 30 s after it
started whatever the store does (its sockets are shut down then). Only the turn that waits moves
the circuit breaker: a search nobody waited for changes nothing. Unless `mem0_gbrain.text_chars` is set, the gbrain document block is
searched after the turn from that turn's message, kept for that (non-empty) session id only, never
waited on, and labelled as matching an earlier message. A query over 4,000 characters is sent as
its first and last 2,000. `prefetch_query_chars` (default 0 = off) makes the automatic lookup send only that many leading
characters; `memory_search` is not affected. Hindsight cuts a query at 500 tokens and answers a query it had to cut
through its slower stock pipeline, so 1400 (under 500 tokens for 81 of the 83 long messages measured) keeps
long messages on the fast path. Removing the key or setting it false restores the previous-message lookup;
all these keys are read when the provider is built, so a change needs a gateway restart.

### Validate every mem0.json

`python3 -m plugins.memory.mem0.config_schema --home ~/.hermes` checks the root file and every
`profiles/*/mem0.json` against one schema: unknown or typo'd keys, wrong types, a host with no
admin key, `pin_user_id` with no user_id (file or `MEM0_USER_ID` in the profile `.env`), and
unknown capture modes. Exit 1 on any error. It prints key names only, never values. On a host
whose agent tree predates the module: `ssh host 'python3 - --home ~/.hermes' < plugins/memory/mem0/config_schema.py`.

### `memory_conclude` returned `"queued": true`

Self-hosted mode: the store was unreachable (connection refused, timeout, 5xx, or the
circuit breaker was open), so the fact went into the durable capture queue
(`<home>/state/mem0-capture/capture_queue.db`, row `kind='conclude'`) and the tool returned
`{"result": "queued (store unreachable); will land when the store is back", "queued": true}`.
The drain worker lands it with an `infer=false` POST once the store answers again. On `backend: mem0`
extraction never runs on these rows; on `hindsight` it does ("Saves" above). They drain even when `capture` is off. Before each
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

- `memory_conclude` stores the text without extraction on `backend: mem0`; on `hindsight` search returns the saved text ("Saves" above).
- Search uses semantic matching — try broader queries.
- Check `user_id` matches between sessions (`$HERMES_HOME/mem0.json`).

## Maintenance window (self-hosted cutover)

`window.py` freezes writes for a store migration without losing them. Both flags live in the
host-wide `<hermes root>/state/` (shared by every profile) and carry
`{"started_at", "expires_at", "reason"}`; an expired flag is ignored.

- `mem0-window.flag`: `memory_conclude` appends the fact to `mem0-window-journal.jsonl` (mode 600) and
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

### Maintenance window on Hindsight

```bash
python3 -m plugins.memory.mem0.window open --store hindsight --minutes 30   # hold the writes, pause the drain; re-run to extend
python3 -m plugins.memory.mem0.window close --store hindsight --dry-run     # what would be sent: verbs, agents, counts; no store call
python3 -m plugins.memory.mem0.window close --store hindsight               # replay, then end the window
```

With `hindsight_atomic_delete` on, forget, restore and delete refuse during maintenance; they never enter the journal.
Without `--store hindsight` nothing here happens. Otherwise, while the window is open, `memory_conclude`, `memory_remember`,
`memory_forget` (restore too) and `memory_delete` on `backend: hindsight` write the call to
`<hermes root>/state/hindsight-window-journal.jsonl` (mode 600, fsynced) and answer `held: ...`. Reads go to the store as
always. A by-filter change needs the store for its preview; its confirmed call is held as the ids that were confirmed.
So does `delete_linked` (with `hindsight_curate`): the look for the replaced memories fails while the store is down.
Hourly caps, bulk caps and the secret check apply when a call is held, with the ids already held counted.

`close` replays in the order the calls were made, each under the profile that made it, and keeps holding new writes until
nothing is left, so none overtakes a held one. It stops at the first row the store does not take (exit 1, window still
open, nothing passes that row): fix the store and run it again. A row the store refuses for good (HTTP 4xx) or that
cannot be read goes to `hindsight-window-rejected.jsonl`, exit 1. A save keeps the date it was said. A fact from
`memory_remember` is skipped at the replay only when the same text is already stored; the near-duplicate skip is off,
because no reviewer is there to answer it. With `supersedes_retires`, a held correction hides the old fact at the
replay whatever the hourly cap says by then; if hiding fails the row stays held, and the next `close` only hides, without
storing the correction again. When the old fact cannot be named (none, several, a statement of several facts, a memory of one fact that is not named whole, too common), the correction is stored and
`close` prints how many, by reason.

A window that runs out holds nothing more, and its rows wait for `close`; `status --check` (exit 2) and an ERROR at every
session start say so. A process holds writes only if it runs this code: restart the gateways before the first window.
