# Ontology A1: message ids in the context engine, message origin, lanes and providers, and cron records

Card t_b884cf65. Design only; nothing here is built. Owner order: Discord message 1585315143540015144.

Measured on 2026-12-23 at hermes-agent `613af9745c5` (the audit read `fd3430acb0a`; three commits lie between and none touches
a file named here). "Candidate" is the parity merge branch `parity/s3/candidate` at `1e021e90d80`. "Live" figures were read
from the operator host, read-only, the same day. `lcm/` means `plugins/context_engine/lcm/`. Test files are left out of
every site count.

## 1. Result in short

| # | Fault | State | Verdict |
|---|---|---|---|
| 5 | The context engine ignores the host's message id | Open. Reproduced: 4 of 6 replay cases store rows twice | **Build first.** It can start today; the parity merge barely touches these files |
| 1 | A lane's properties live in its name | Open. 14 name checks give 12 different answers over 29 lane names | Build a lane record; can start today |
| 8 | A cron run's outcome is a sentence | Open. 10 copies of the exit-code pattern in two repos | Build; small |
| 2 | Harness rows are stored as user messages | Half built: `display_kind` exists but covers 55% of user rows | Build after the parity merge |
| 4 | A scheduled occurrence has no record | Open, and the parity merge adds more markers | Build after 8; the riskiest part |
| 3 | One cron job, two stores and a mirror | Mostly fixed. The live `jobs.json` no longer holds run state | Finish: D5 owns the definitions, A1 deletes the mirror and the merge code |
| 6 | A provider has several ids | Smaller than reported: 8 of 119 aliases disagree, all from one table | One slice |
| 7 | A model reference is a bare string | Parser owned by D10 | Two readers and one tier field here |
| 9 | A profile is a path | Deliberate layout; upstream is changing the same code | No registry; one small slice |
| 10 | "Restart the gateway" is read from shell text | The guard is a real boundary | Keep it; give agents a typed request |
| N1 | Toolset choice inferred from tool names | The missing record already exists | One small slice |
| N2 | Session kind read from call-stack frames | Open | One slice, on D3's `Execution` |

Carve: 37 slices (section 17). Three owner decisions (section 15).

**The parity merge decides the order.** It moves the message store to `persistence/`, the message rules to `session_rules/`, and changes
most cron files. A slice written against today's paths would be lost. Eleven slices do not depend on it: U1 to U6, L1, L2, E1, M1 and K1.
Slice paths below are candidate paths unless marked "main".

## 2. Premise check

Searched: open and closed cards on every kanban board by title, open cards by body, the 10 open PRs of this repo, the
sibling design notes that exist (D2, D3, D5, D7, D10), and the upstream context engine's issues and PRs.

| Existing work | State | What it means here |
|---|---|---|
| `messages.message_uid`, `absorbed_message_uids` and `tool_call_uids` in the state database | **Finished.** Every row in the newest 200,000 ids and all 11,721 rows with an id below 200,000 has a uid; the backfill is marked done | Fault 5 needs no host work |
| `tests/agent/test_context_engine_message_uid.py` (main) | Finished. Proves the uid reaches `compress()`, `post_llm_call` and `on_turn_complete`, across a restart and a merge | The contract U2 relies on is already tested |
| hermes-lcm PR #659, "reconcile official Core message UIDs" | **Abandoned.** Closed unmerged 2026-11-18, by an outside author | A worked example, including 583 lines of tests. Stored ids in a metadata table, not a column |
| hermes-lcm issue #631 | Open. Same fault, with a reproduction. The maintainer asked whether uids reach the engine | U5 answers it |
| LCM re-store fixes: t_0877ab8b, t_17732be2, t_eebb04bf | Finished. Each added another content rule | These are the workarounds U4 and U6 delete |
| Cron run-state split: t_94e91559, t_3c8fa4d6, t_9bb92ff0, t_82c613d9 | **Finished and armed** on the live root | The run-state half of fault 3 is dropped |
| Cron definitions, overrides and retirements | Owned by D5 (slices C1 to C5) | A1 starts after them |
| `cron/script_outcome_records.py` (t_854cd586) | Finished for one case: a script that outlives the gateway | It already stores an exit code; E2 extends the idea to every run |
| Provider generation seam, `hermes_cli/provider_seam.py` (t_85c7d76e) | Finished. Solves torn reads, not identity | Kept |
| Slots, retired ids and `model-meta.json` (t_54d6dd2c, t_efde9d1a) | Finished | Fault 7 needs no new store |
| t_50251747, two pin patterns that disagree | Running now | Owns that fix. L1 and L3 start after it |
| t_60de80eb, three cron run fields in hermes-home | Running now | E1 follows its pattern |
| PR #1266, slot names in fallback chains | Open | No overlap with the files here |
| Parity merge: t_e6213bba, landing card t_180ce439 | Repair wave running, landing blocked on it | Gate for 26 slices, called `P0` in the carve |

**What the candidate already changes.** It does not fix any of the twelve faults.

- Fault 2: the wording lists move to `session_rules/turns.py`, and there are now four of them. A merged user row records which text belongs
  to which uid (`MERGED_TURN_SPANS`), in memory only.
- Fault 4: it adds `extra_fire.py`, `missed_runs.py`, `dispatch_hold.py` and `CronExecution`. These are useful behaviour, and also two more markers on the job.
- Fault 8: a fifth exit-sentence pattern in this repo (`scheduler_failure_copy.py`).
- Fault 6: 7 of 112 aliases still disagree.

## 3. Audit check

100 cited places were checked at `613af9745c5`. 96 are where the report says. The other four: `MESSAGE_UID` is at line 29, not 25
(its comment starts at 25), and the three `aux_session.py` lines are loop bodies, not function starts. The code is as described.

| Audit statement | Measured |
|---|---|
| Fault 1: 49 lines in 18 files | Reproduces. 4 of the lines are in a probe script, and the grep misses 3 more patterns |
| Fault 1: lanes "priced at $0" | History, not today. In the last 14 days every Claude lane has an estimated cost except `claude-duet` (23 small sessions) |
| Fault 1: 500 to 800 lines | 12 patterns, 9 name sets and 123 lines of functions. Much smaller |
| Fault 2: readers in 16 files | 15 files, 68 lines on main; 23 files in the candidate |
| Fault 2: 700 to 1,000 lines | The named functions are 145 lines. The 69-line list of old summary texts must stay while old rows are replayed |
| Fault 3: run state is "copied back into jobs.json" | Not live. The live file holds definitions only; the mirror is `jobs.runtime.json` |
| Fault 3: ten outside scripts read the file directly | Out of date, and so is the docstring it quotes. Of the nine under `scripts/`, seven use the shared reader. D5 removes the cron part of the other two |
| Fault 4: 1,500 to 2,000 lines | 541 lines of named functions in `cron/jobs.py`, plus 832 lines in four side modules that are only partly deletable |
| Fault 5: 1,700 lines | 1,551 lines of named functions; 561 can go early, 990 later |
| Fault 5: "cheapest large win" | Right to do first, but not cheap: about 5 worker runs. Duplicates today are rare (154 extra rows in the newest 200,000) |
| Fault 6: four tables that point opposite ways | One table (`providers.py`) opposes the other three, which agree with each other |
| Fault 6: a user's own endpoint collapses to `custom` | True, but 11 of 34,985 sessions carry it |
| Fault 8: 300 to 400 lines | 158 lines of named functions, about half of which only render text |
| Fault 9: about 60 comparisons with "default" | 105 lines, kanban files included; some are not about profiles |
| Fault 10: 4,277 lines | Correct. 4,759 in the candidate, plus 11,268 lines in the test files that name it |

## 4. Rules for every slice

**Switch.** D3 defines `hermes_cli/record_switch.py` with `mode(name) -> "off" | "shadow" | "on"`. A1 uses it with the names
`lane_facts`, `message_origin`, `cron_outcome` and `cron_occurrences` (gone since t_35416e2d: the rows always decide). D3 describes it as reading the board owner's config. A1's names must be
read from the active profile's config; D3-00 has to allow that. The context engine keeps its own setting, because it is also a separate plugin.

- `off`: today's code. New columns may be filled but nothing reads them.
- `shadow`: both paths run, the old answer is used, and each difference is logged once per key as `record_mismatch`.
- `on`: the new answer is used.

**Order.** Additive write, then readers, then deletion. A deletion slice needs a replay over a copy of real rows with zero unexplained
differences. It does not wait for a calendar period.

**Mixed versions.** A gateway and its workers can run different code for hours. Add columns, never rename. An older process must be able to
ignore a new column or table.

**A failed read is never an empty answer.** `None` and `[]` mean "read, and nothing there". An unreadable store raises.

## 5. Fault 5: message ids in the context engine

### What is true today

The engine keeps its own copy of the transcript. After a restart it must work out which incoming rows it already holds, and it
compares text to do so. The host sends a durable id on every row, and nothing under `lcm/` reads it.

I ran the real engine offline with 16 stored rows, a restart, then a replay. Every row carried its `message_uid`:

| Replay | Rows after | Should be |
|---|---|---|
| Unchanged | 16 | 16 |
| One stored middle row is missing | **31** | 16 |
| The last stored row is missing | **31** | 16 |
| The host changed one row's text, same uid | **32** | 16 |
| Host trimmed the middle, one new row | **27** | 17 |
| A person repeats the same two short messages, new uids (starts at 14) | 16 | 16 |

These are synthetic lists, so they show what the code does, not how often it happens. Live, the newest 200,000 row ids span 7 h 50 min and hold 154
surplus copies in 148 groups. In September, 84% of new rows were duplicates (t_0877ab8b); three rounds of text rules brought that down.

### Here or upstream

**Here first, then offer it upstream.**

- Our copy is based on v0.21.0-rc2 and differs from upstream's v1.0.0-rc.1 by 795 lines in `reconcile.py`, 849 in `store.py` and 3,373 in
  `engine.py`. A fix made upstream could not be taken without a full re-vendor.
- Upstream has the same fault. Its only use of the id is in a check on saved views.
- `lcm/VENDORED_FROM.txt` must list the change, or the next re-vendor drops it silently. A canary test must fail if it does.

### Record

Two columns on the engine's `messages` table, and one small table. Writer: `MessageStore`, in the same insert as the row.

```sql
ALTER TABLE messages ADD COLUMN host_uid TEXT;             -- the host's message_uid; NULL on old rows
ALTER TABLE messages ADD COLUMN host_absorbed_uids TEXT;   -- JSON list, or NULL
CREATE INDEX idx_msg_host_uid ON messages(session_id, host_uid) WHERE host_uid IS NOT NULL;
CREATE TABLE emitted_rows (       -- rows the engine wrote into the live context itself
  host_uid TEXT PRIMARY KEY, session_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('summary','objective','note')),
  node_ids TEXT, created_at REAL NOT NULL);
```

The live file is 43 GB with row ids up to 22.4 million. Adding a NULL column does not rewrite rows, and the partial index starts empty. U1 must measure both on
a copy before it lands. The live table already has four columns this code does not create, so U1 must keep naming columns in every insert.

Pinned interface, `lcm/host_uid.py`:

```python
MODES = ("content", "shadow", "uid")          # LCMConfig.replay_identity; unknown value -> "content"

@dataclass(frozen=True)
class Known:
    store_id: int
    via: str                                  # "uid" | "absorbed"

def uids_of(msg) -> tuple[str, ...]           # own uid first, then absorbed; () when the row has none
def known(store, session_id, uids) -> dict[str, Known]   # missing key = not stored; sqlite3.Error passes
def new_rows(messages, known) -> list[int]    # indexes to store
def bind(store, session_id, pairs) -> int     # (store_id, uid) for old rows; fills NULL only
```

**Rules.**

1. A row is already stored when its own uid is known in this session.
2. A merged row is split by `host_absorbed_uids`. If only some of its parts are known, the row is stored once and its other uids are recorded on it.
   A duplicate of old text is better than losing a person's words.
3. Same uid, different text: keep the first stored text and count it (`uid_text_changed`). The host shortens old tool results in place, and the
   engine exists to keep the original. One exception: a stored orphan-recovery note gives way to the tool result it stood in for.
4. The lookup is per session, because a branch copies rows with their uids into another session. U2 must follow the session chain the engine already
   keeps when compression starts a child session.
5. A row with no uid takes today's path.
6. An unreadable lookup uses today's path for that call and logs it. It never treats rows as known.

**Old rows.** On the first resume of a session with unbound rows, today's text matcher runs once and `bind` writes the uids it proves. After that the
session never compares text again.

### Readers, deletions, order

- **Convert:** `lcm/engine.py` (`_ingest_messages_unlogged`, 511 lines) and `lcm/reconcile.py` (`_reconcile_ingest_cursor_from_store`,
  `_compute_store_id_map_for_messages`). Nothing outside the plugin calls these.
- **First deletion, U4, 561 lines:** in `engine.py`, the tail-overlap and re-bind guards and the two wording checks for summaries (263). In
  `reconcile.py`, the store-id map with its caches (272) and the stale-snapshot guess (26).
- **Second deletion, U6, 990 lines:** the rest of the text matcher, once a replay over copied live sessions binds every row.
- **Switch:** `replay_identity`. Ship `shadow`, then `uid`. `content` is today's code until U6.
- **Must stay:** the masking of secrets before storage, the externalised-payload checks (they prove a file on disk is the one the row
  names), and the ignore patterns. `_classify_fragmentation` also stays: it is a health report, not a workaround.

## 6. Fault 2: message origin

### What is true today

`role = "user"` means both "a person said this" and "the harness needed a row here". In the newest 200,000 state rows (4 to 23
December) there are 11,551 user rows:

| Rows | Count |
|---|---|
| Typed by `display_kind` | 6,406 |
| Not typed | 5,145 |
| Of the untyped, recognisable as harness text by their opening words | at least 2,661 (52%) |

The largest untyped group is the branch-run instruction (2,143 rows). The stored `_compressed_summary` flag is 0 on all 11,551, although 40 begin with a
context-engine summary header: the flag is only set for the built-in compressor.

`display_kind` is not the missing field. It says how to show a row, and `hidden` covers several authors. A typed `/steer` row has a kind and is human.

### Record

A column `origin TEXT` on the state store's `messages`, and the key `origin` on the live dict. NULL means "stored before this field". Pinned
interface, `session_rules/origin.py` (every layer may import that package; standard library only):

```python
ORIGINS = (
  "human",          # a person typed or said it
  "steer",          # a person, during a running turn
  "client",         # sent by an API client as history; authorship unproven
  "wake",           # internal event that started a turn
  "continuation",   # nudge, goal loop, verification or length continuation
  "branch_task",    # instruction given to a branch or child run
  "summary",        # compaction output, any engine
  "context_note",   # todo snapshot, kept objective, route note, branch notice
  "review",         # background review prompt
)
HUMAN = frozenset({"human", "steer"})

def stamp(msg, origin) -> None                # unknown value raises ValueError; never overwrites a set value
def origin_of(msg) -> str | None              # stored value, else legacy_origin(msg), else None
def legacy_origin(msg) -> str | None          # the ONE wording check, for rows with no origin
def is_human(msg) -> bool                     # None counts as human: never drop a person's words
def spans_of(msg) -> list[tuple[str, str | None, int]] | None   # (origin, uid, length)
```

**Composite rows.** The host sometimes joins a summary and a live question into one row, because providers want alternating roles. Splitting storage would
change the bytes sent and lose the prompt cache. So the joined row stays, and `display_metadata.origin_spans` records which characters have which
origin. It extends the candidate's `MERGED_TURN_SPANS` and makes it durable. A row whose spans do not add up to its length returns `None`,
and the reader uses the wording check.

**Trust.** Origin is set by the code that creates the row. It is never read from message text, from a client's request body or from a plugin
hook's return value. An unstamped row from a client is `client`, not `human`.

### Readers, deletions, order

- **O1** adds the column, the module and the write. **O2** and **O3** stamp the producers in the agent and in the gateway. **O4** converts the readers.
- **Readers:** 23 candidate files; the central one is `session_rules/turns.py`.
- **Deleted by O5:** three of the four prefix lists, the five `_..._synthetic` flags as a reader test, and the separate predicates in
  `title_generator.py`, `conversation_compression_scaffolding.py` and `context_compressor.py`. On main those functions are 145 lines. O5 measures again.
- **Kept:** one `legacy_origin`, with the old summary texts, as long as old rows can be replayed. An outside engine may also emit unstamped rows.
- **Switch:** `message_origin`. In `shadow`, `origin_of` and the old predicate are compared per row.
- **Must stay:** the escaping of the out-of-band marker in tool output, `sanitize_context`, and provider role alternation.

**For the bridge (B1) and the gateway (G1).** O6 sends origins beside the messages, never inside them, and only to a provider profile that declares
`accepts_row_origins`: request field `metadata.hermes_rows`, a list of `{"i": index, "uid": str, "origin": str}`. B1 had not published its needs when this was
written, so the operator should match the two before O6 starts. G1 owns the type of outbound notices; `origin` covers stored rows only.

## 7. Fault 1: lanes

### What is true today

I evaluated the 14 name checks on 29 lane names: the 10 pooled names in the lane table and 19 one-seat forms. Only two pairs of the 14 agree
on every name: the fallback list with the attribution list, and the pin rule with the picker's hide rule. Examples:

| Lane | Grammar says | But |
|---|---|---|
| `claude-dtlr`, `claude-btpr` | pooled | absent from the fallback relay list and the usage-attribution list |
| `claude-elr` (metered credit) | nothing: family `e` is missing from the pattern | matched by none of the 14; it works through its own special cases |
| `claude-alx-N` | one seat | not a "direct pin" for fallback, and the pin-reason rule does not match it |
| `claude-alx-s` (letter seat name) | nothing | matched by none of the 14 |

`claude-alx-N` carried 1,242 sessions in the last 14 days. Three names appear in five of the lists and are in no current pool row
(`claude-alrs`, `claude-dalrs`, `claude-dalrf`).

Some differences are deliberate, for example `claude-bpr` has its own affinity header. So a single "is it pooled" field is not enough: the record needs
stated capabilities.

### Record

A frozen value, held in memory, published by the code that mints the lane. Source: `lane-names.json` in hermes-home, which stays the only
table. Pinned interface, `agent/lane_facts.py` (new):

```python
CAPABILITIES = ("session_affinity", "lane_header", "error_class_v2", "seat_attribution",
                "seat_receipt", "eligibility", "anthropic_body_cap", "conversation_envelope")

@dataclass(frozen=True)
class LaneFacts:
    name: str                 # canonical lane name
    family: str               # "a" | "b" | "c" | "d" | "e"
    face: str                 # "pool" | "pin"
    host: str                 # "box" | "local"
    mode: str | None
    harness: str              # "slim" | "full"
    seat: str | None          # usage-registry key; None for a pool
    pool: str | None          # the pool a pin belongs to; None for a pool
    billing: str              # "subscription" | "api"
    capabilities: frozenset[str]

def register(facts: LaneFacts, aliases: tuple[str, ...] = ()) -> None   # same name again replaces
def lane_of(provider: str | None) -> LaneFacts | None                   # None = not a lane
def generation() -> int                                                 # for caches
```

- **Writer:** `_pin_factory.py` in hermes-home, for every pool and pin it mints. It imports the module if present, so either repo can deploy first.
- **Not published yet:** `lane_of` parses the name with the table's grammar and takes `capabilities` from the pool row the name belongs to. This is the one parser left in the
  runtime. A name whose pool the grammar cannot tell (`claude-dslx-N`, which dials the `claude-dtlr` relay) gets `pool` None and no capabilities: that means unknown, not
  "cannot".
- **A pin carries its pool's list.** A reader that means the pool itself also checks `face` (`fallback_policy.pool_can`).
- **An edited capability** reaches a reader of `lane_of(...).capabilities` for a lane that is already minted at the next gateway restart: its published facts win over the
  table. Fallback, headers, receipts and the body cap ask `pool_words` / `pools` / `lane_capabilities`, which read the row on disk, so there it
  counts from the next question. `billing`, `seat`, `family`, `face` and `host` of a minted lane still wait for the restart.
- **Headers:** a pool gets what its own row lists, whoever shares its relay. Every other name goes by the relay its request dials
  (`relay_headers`), because a pin's record says nothing about where the pin dials.
- **Retired spellings are pins:** the table's aliases read `claude-api-proxy` and `claude-api-proxy-fN` as `claude-apx-0` and `claude-apx-N`, `claude-bridge` and `claude-bridge-fN` as `claude-bpx-0` and `claude-bpx-N`, so they get that pin's headers, body cap and fork rule; a seat receipt only from a pool relay they dial.
- **`seat_attribution` and `seat_receipt` are two behaviours.** The first: a seat's limit is the relay's to route around, and a reply that
  lost its relay headers is a recording fault. The second: the reply names its seat in `x-pool-served-by` and the runtime records it. All eight
  pools on subscription seats have the second, four have the first. The credit relay (`claude-elr`, `claude-epr`) names a key, never a seat.
- **A refused table:** a pool listed twice, a row without a list of words in `capabilities`, a malformed field, or a pool whose family and host have no `url_fields` entry
  (no usage-registry field) refuses the whole file. A capability word the runtime does not know is dropped.
- **An unreadable or refused table:** `lane_of` returns the last good facts, or `None` with one warning. Those never grant: `pool_capabilities` and `pin_seat` then answer
  what the code answered before it read the table.
- `billing` decides price class. A lane with unknown billing is priced per token, as `is_subscription_lane` does today.

### Readers, deletions, order

- **L1** adds the module and a test that freezes today's 29 by 14 answers. **L2** publishes facts and adds a `capabilities` list to each pool row.
- **L3** (fallback), **L4** (headers, attribution, price) and **L5** (policy, picker, cron default chain) convert readers. Each must list every answer it changes against the
  frozen table and say why. An unlisted change fails the test.
- **Deleted:** 12 patterns, 9 name sets, three inline patterns and 123 lines of functions, including `_pin_seat_map` (it reads seats out of service
  unit names).
- **Switch:** `lane_facts`. In `off`, the old lists answer.
- **Must stay:** the refusal of pre-rename names that hide a pin, `sub_pin_admission_error` (checks the live registry and fails closed), the rule that the credit
  lane's relay is asked for one exact key, and old names in pricing while old rows are re-priced.

## 8. Fault 8: the outcome of a cron run

### What is true today

The runner knows the exit code, both output streams and why the process died, and returns `(bool, str)`. Of 852 live jobs, 50 have a stored error, and 47 of those
start with `Script exited with code N`. That sentence is parsed by 4 patterns here (5 in the candidate) and 6 more in three hermes-home files.

### Record

Pinned interface, `cron/run_outcome.py` (standard library):

```python
KINDS = ("ok", "findings", "deferred", "failed", "timed_out", "cut_off", "not_started", "cancelled")
CUT_BY = ("shutdown", "code_skew", "owner_lost")

@dataclass(frozen=True)
class RunOutcome:
    kind: str
    exit_code: int | None     # negative = signal
    cut_by: str | None        # only with kind "cut_off"
    refire: bool              # the runner promised one more run
    stdout: str; stderr: str  # already redacted, in memory only
    detail: str               # for not_started and timed_out

def from_exit(code, stdout, stderr, *, findings_rc) -> RunOutcome
def sentence(outcome) -> str                      # the exact text written today
def to_row(outcome) -> dict                       # {"v":1,"kind","rc","cut_by","refire"}; no output text
def from_row(row, error_text) -> RunOutcome | None    # row wins; else the one legacy parse; None = not a script outcome
```

- **Stored** on the execution row (`outcome_kind`, `exit_code`, `cut_by`) and on the job as the run field `last_outcome`. That row also has `at`, the `last_run_at` of its run: a gateway on older code records a run and leaves the row, so a row whose `at` differs from `last_run_at` is about an earlier run (`run_outcome.job_row`).
- **Order matters across repos.** A run field unknown to hermes-home makes the scheduler rewrite `jobs.json` on each run (the reason for t_60de80eb). So E1 lands first.
- The error text stays exactly as it is, because pages and incident signatures depend on it.
- `findings` follows today's rule: a declared code, never 0, 1, 2 or 76, never with a traceback.

**Deleted by E3 and E4:** all 10 patterns, and up to about 80 of the 158 lines in the functions that use them. The rest of those functions build pages. **Switch:** `cron_outcome`.
**Must stay:** redaction before any return, and `_classify_failure_type` for agent runs, whose errors come from outside providers. `stale_code_yield_labels`
also stays: it reads a marker written by another process. Its one-line pattern is cheap.

## 9. Fault 4: a scheduled occurrence

### What is true today

`next_run_at` on the job stands for due, advanced, held, retrying, manual and replayed. Twelve run fields tell them apart. The executions table records attempts
and says it is "not a retry queue". Live, few markers are set at any moment (one pending slot, one manual run, two requeue counts), so the harm is in restarts and
restores, not in steady running. The incidents were 402 false catch-ups on 5 October and 422 rewound jobs on 23 October.

### Record

A table in `cron/runtime_state.db`, so that an occurrence and the job's run row change in one transaction under the jobs lock.

```sql
CREATE TABLE occurrences (
  id TEXT PRIMARY KEY,               -- 'occ_' + 16 hex
  job_id TEXT NOT NULL,
  due_at TEXT NOT NULL,              -- UTC, from occurrences.scheduled_instant
  cause TEXT NOT NULL CHECK (cause IN ('schedule','manual','catch_up','retry','requeue','replay')),
  state TEXT NOT NULL CHECK (state IN
    ('due','claimed','running','held','interrupted','done','missed','cancelled')),
  not_before TEXT, hold_reason TEXT CHECK (hold_reason IN ('quota','unreachable','spread','dispatch')),
  owner TEXT, lease_until TEXT,
  attempt INTEGER NOT NULL DEFAULT 1,
  retry_of TEXT,                     -- the occurrence this one repeats
  execution_id TEXT,
  prompt TEXT,                       -- a manual run's extra text; cleared when done
  schedule_key TEXT NOT NULL,        -- the expression due_at was computed from
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX idx_occ_slot ON occurrences(job_id, due_at) WHERE cause = 'schedule';
CREATE INDEX idx_occ_open ON occurrences(job_id, due_at)
  WHERE state IN ('due','claimed','running','held','interrupted');
```

```python
# cron/occurrence_store.py; every function takes the open transaction
def open_for(conn, job_id) -> list[Occurrence]
def plan(conn, job_id, due_at, cause, *, schedule_key, not_before=None, hold_reason=None, retry_of=None) -> Occurrence
def claim(conn, occ_id, *, owner, lease_until) -> bool       # False: another owner has it
def move(conn, occ_id, *, expect, to, execution_id=None) -> bool   # compare-and-set; False: state changed
def next_run_at(conn, job_id) -> str | None                  # earliest open due_at or not_before
def prune(conn, *, keep_per_job=50) -> int                   # never prunes the newest 'done' slot
```

| Transition | Replaces |
|---|---|
| `due` to `claimed` | `pending_slot`, `_restore_unclaimed_slot` |
| `running` to `interrupted`, then a new row with cause `requeue` or `replay` | `restart_requeue`, `restart_requeue_count`, `replay_pending` |
| `held` with `not_before` | `quota_hold_until`, `quota_hold_cron_expr`, `unreachable_retry` |
| a row with cause `manual` | `manual_run_at`, `manual_run_prompt`, and the candidate's `manual_run_restore_at` and `extra_slot` |
| `schedule_key` differs from the job's expression | `next_run_expr`, `_reanchor_changed_cron_expr` |
| newest `done` slot is later than the stored time | `rewound_watermark` |

`next_run_at` stays as a written copy, because 19 files read it here and more do in hermes-home.

**Failed read.** Keep today's rule: `LedgerUnavailable` is raised. A recurring job may still fire, since a duplicate beats a silent skip. A one-shot must neither fire
nor be retired.

**Order:** C1 table. C2 shadow writes. C3 hold and replay modules. C4 the due scan reads it. C5 deletes the markers. **Switch:** none since t_35416e2d: the rows
always decide. Only the json kill switch and `runtime-export --retire` still fold open rows into the old fields.

**Deletable:** most of 541 lines of named functions in `cron/jobs.py`, and part of the 832 lines in `shutdown_replay.py`, `quota_hold.py`,
`unreachable_retry.py` and `scheduler_shutdown_skip.py`. C5 measures; I did not trace each branch.

**Must stay:** the machine-wide fire lock, the owner liveness check, the ban on replaying a one-shot whose outcome is unknown, and the burst marker that pages when the store
is rewound.

## 10. Fault 3: one cron store

The run-state split is finished. The live `jobs.json` has one top-level key and no run fields; run state is in the database (1,013 rows) and mirrored to
`jobs.runtime.json`. 164 of those rows belong to no job in the file. I did not find out whether they are kept on purpose.

What is left:

1. **Definitions with live edits.** D5 slices C1 to C5 own this. After D5-C5 the file comes from a release and the scheduler never writes it. Then it is an input, not a
   second store, so the audit's "move definitions into a database" is not needed.
2. **The mirror.** Outside readers go through one reader in hermes-home (32 scripts name it). C6 adds a read command, C7 points that reader at it.
3. **The merge code**, which exists because several writers rewrote one file. C8 deletes it.

Pinned interface for C6: `hermes cron view --json [--job ID]` prints
`{"v":1,"complete":true,"jobs":[{definition..., "runtime":{...}, "open":[occurrences]}]}`. Exit 3 means the store could not be read, and prints nothing on stdout.
The library form is `cron/job_view.py: view(home) -> JobView`, which raises `StoreUnavailable`.

**Deletable by C8:** 1,248 lines of named functions in `cron/jobs.py` (load baselines, the three-way merge, two-phase publish, the mirror and its marks, the
json-mode switch), and parts of `runtime_state.py` (883) and `store_pair.py` (505).

**Switch:** `HERMES_CRON_DEFINITIONS_ONLY` and the mirror interval stay until C8. C8 is irreversible except by revert, so it runs last.

**Must stay:** the jobs lock, the shrink guard, the guard against a test writing to the live store, and `lifecycle_journal.py`, which D5-C1 turns into retirement records.

## 11. Fault 6: provider ids

**Measured.** Four tables hold 90, 87, 97 and 6 aliases, 119 different names. Eight disagree: `aigateway`, `github`, `kilo-code`, `kilo-gateway`, `kimi`, `moonshot`,
`vercel-ai-gateway`, `zen`. In all eight, `providers.py` gives the models.dev catalogue id and the others give Hermes's own id. So there are two vocabularies, not
four opinions.

**Record.** `hermes_cli/provider_ids.py`, one row per provider: `id` (Hermes's own id, the one saved in sessions and config), `catalog_id` (models.dev's id, used only for a
catalogue lookup), `aliases`, and `shorthand` (vendor words such as `openai`, accepted only as typed input).

```python
def provider_id(text: str) -> str            # unknown text returns itself, lower case
def catalog_id(provider_id: str) -> str      # defaults to the id
def is_shorthand(text: str) -> bool
```

The four old names become views built from this table, so the plugin seam and its readers keep working.

**Deletable:** three tables, `_lossy_alias_registry_pdef` (17 lines) and part of `_inline_provider_matches_exact_id`.

**Left alone:** recovering the name behind `custom`. It affects 11 of 34,985 sessions, and upstream adds 642 lines to that file in this merge. Also left: `get_compatible_custom_providers`, which reads an old config layout.

**Switch:** none; a table test proves each alias. **Must stay:** user config named `providers.<name>` wins over any alias.

## 12. Fault 7: model references

D10 owns the parser (`hermes_cli/model_ref.py`, slice D10-M2) and measured that stored cron and card values are already slot plus lane. Three things remain here:

- **Tier (M1, M2).** Cost tier is a word test: `fable`, `astra`, `mythos`. The registry has no tier. Its `class` field is not one: Opus is also `large`. Add `tier: "flagship"` to the
  rows, copy it into `model-meta.json`, and read it in `model_policy.py`. A model with no row keeps the word test, so an unknown new flagship id is still caught.
- **Two copies of retired-id following (M3).** `retired_rewrite` and `retired_resolve` (79 lines) read the same two files and differ only when the chain is broken. One
  function returns `(model, note, refusal)`.
- **Typed input (M3).** `_parse_inline_provider_model` uses `parse_ref` for the split and keeps its rule about aggregators.

**Must stay:** `_convert_vendor_colon_slug` and `_route_from_model_input` (they interpret what a person typed), `normalize_model_for_provider` (outside
providers' spelling), and `resolve()`, which checks a lane's real list.

## 13. Faults 9 and 10

### Fault 9: profiles

**Do not add a profile registry.** The directory is the record: people copy, back up and restore profiles as folders. A registry file would be a second source that a copied folder
does not update, which is the fault this wave removes elsewhere. Upstream is also changing this code: the candidate adds 537 lines to `hermes_constants.py`, partly for interrupted deletions.

What is worth fixing is that callers pass a path and derive the name again: 59 lines in 20 files call `profile_name_for_home`. F1 adds a value and converts the cron
readers:

```python
@dataclass(frozen=True)
class ProfileRef:
    id: str; home: Path; is_default: bool
    state: str          # "live" | "shell" (folder without identity) | "deleted" | "missing"
def profile_ref(home=None) -> ProfileRef      # raises ValueError for a path that is no profile home
```

D3 owns which process serves a profile, D5 owns the double meaning of `HERMES_HOME`. **Must stay:** the tombstone, the servable-identity test (it stops a crashed create from
changing how the host reads credentials), and the home pin. No switch: F1 only adds a value and converts two files.

### Fault 10: restarting the gateway

The guard reads shell because an agent's commands run as the same user as the gateway, so nothing else stops them. That makes it a boundary, not only a workaround. Its cost is
real: 4,277 lines, 19 commits since 1 September, and false refusals (22 in 24 hours on one November day, t_bb509376).

A typed path already exists: `gateway/deferred_restart.py` records a request with states, and the next boot consumes it. The refusal text does not mention it. It tells
the agent to use "a separate shell".

- **X1 (decision 3, option A):** a tool call `gateway_restart(reason)` that files that request, recording who asked. The guard's refusal names the call. G1 owns the restart record.
- **Must stay** in every option: the refusal of direct self-restart, the interpreter-kill check, and `restart_loop_guard.py`.

No deletion is promised here. Lines can go only under option B or C.

## 14. The two near misses

**N1, toolset choice.** The audit calls the enabled set inferred. It is inferred only when no list was saved. `known_builtin_toolsets` and `known_plugin_toolsets` already record what was
offered at the last save. T1 merges the two into `toolset_selection.<platform>: {enabled, offered}`, written at save, and keeps the inference for platforms with
no selection. That is a tidy-up, with about 30 lines saved (estimate).

**N2, session kind.** Three functions in `lcm/aux_session.py` walk up to 32 call-stack frames to learn whether a child agent is calling. With their two helpers they are 161 lines. D3 adds
`agent/execution.py`, whose `current()` answers this directly. K1 uses `kind == "delegate_child"` and `parent_id`, and keeps the walk only when `kind` is `unknown`. It is deleted when the
upstream host offers the same value or when we stop following upstream for this file.

## 15. Decisions only the owner can make

### Decision 1: should every one-seat Claude lane need a stated reason, or only the older two kinds?

**Problem.** The rule "a deliberate pin to one subscription needs a reason" matches two lane kinds. By reading the pattern, it does not match the newer local kind (`claude-alx-N`), which
carried 1,242 sessions in 14 days, 551 of them on your own subscription. L5 has to choose, because the new record makes all of them "one seat".

| Option | Catch |
|---|---|
| A. The rule covers every one-seat lane for cards and cron jobs; a person's `/model` choice is never asked | A card or job that pins a local seat today without a reason is refused until someone adds one |
| B. Keep the rule on the two older kinds, written down as an exception | A worker can spend one chosen subscription without saying why |
| C. Cover every one-seat lane everywhere, chat included | You would be asked for a reason in your own chats |

**Recommendation: A.** L5 first lists the cards and jobs that would be refused, so none is stopped by surprise.

### Decision 2: how far should we rewrite code that belongs to upstream?

**Problem.** Your order is to fix every fault. Four of them (provider ids, profiles, toolsets and the cron occurrence) sit in files upstream also changes. The merge now running differs from our main in
29,641 files and needs 12 repair cards. Each rewrite of an upstream file is merged again every time.

| Option | Catch |
|---|---|
| A. Put new records in our own new files, touch upstream files only at the call sites, and offer each finished piece upstream | The old code stays in place longer in upstream files |
| B. Rewrite freely in our copy | Each later merge costs more, and a merge can silently undo a fix |
| C. Do only the faults in our own files; leave these four | Four faults stay open |

**Recommendation: A.** It fixes the faults and keeps merges affordable. It adds nothing for you to do.

### Decision 3: how should agents be kept from restarting their own gateway?

**Problem.** The protection reads command text: 4,277 lines, changed 19 times since 1 September, and it sometimes refuses harmless commands (22 in one day in November).

| Option | Catch |
|---|---|
| A. Keep it, and add a proper "request a restart" call that the refusal points to | The large file stays |
| B. Run agent commands under a separate user account that cannot signal the gateway | Every tool, key and file permission on the host must be reworked; the largest job here |
| C. Cut the check down to plain, direct commands and rely on the restart-loop guard | A restart hidden in a script would work, and would cut off running chats |

**Recommendation: A.** It is small and safe, and it removes the reason agents look for a way around. B can be judged again later on its own.

## 16. Risks and what I did not reach

**Largest risks.**

1. **Lost messages in the context engine.** A wrong "already stored" answer drops a person's words, which is worse than a duplicate. Hence shadow mode, rule 2, rule 6 and the lookup per session.
2. **Cron occurrences (C1 to C5).** A mistake skips or repeats jobs across 852 definitions. It comes after the parity merge and D5, runs in shadow first, and needs a restart drill at each
   transition.
3. **Order across designs.** 26 slices wait on the parity landing, and `cron/jobs.py` is edited by D5-C1, E3, C2, C4, C5, C8 and L5. They must run one after another.

**Not reached.**

- Only the parts of `lcm/engine.py`, `cron/scheduler.py` and `chat_completion_helpers.py` around the cited places were read.
- The candidate was read by search and by selected files; none of its tests were run. Its paths can still change in the repair wave.
- How the engine follows a session across a compression boundary (rule 4) was not traced.
- The archive database (26 GB) and the job that fills it live outside this repo. U1 must check that it copies named columns.
- Whether the 164 run rows without a job are kept on purpose.
- G1 and B1 had not published a note. `origin`, the turn record and the bridge's request fields must be compared once they do.
- Whether a card can pin a `claude-alx-N` lane without a reason was read from the pattern, not tried.

No secret was found in the files read.

## 17. Carve

Rules: `P0` is the parity landing (card t_180ce439). `D3-00`, `D5-C1` and so on are slices of the sibling designs. Test files named in the test column belong to
the slice. New files are marked `new`. Two slices that share a file are always ordered by the "depends on" column.

`lcm/VENDORED_FROM.txt` is edited by U1 to U4, U6 and K1, which run in that order.

```tsv
slice	title	repo	owned files	depends on	test red on main, green after	size	owner decision
U1	Context engine stores the host uid; index, emitted_rows table, replay_identity setting	hermes-agent	lcm/store.py, lcm/config.py, lcm/VENDORED_FROM.txt	-	tests/context_engine/test_lcm_host_uid_store.py: an ingested row keeps its message_uid and absorbed uids; an old database opens and gains the columns	M	no
U2	Skeleton lookup; ingest decides by uid, with shadow compare	hermes-agent	new lcm/host_uid.py, lcm/engine.py, lcm/reconcile.py, lcm/VENDORED_FROM.txt	U1	tests/context_engine/test_lcm_host_uid_replay.py: a replay that lacks one stored row stores 0 rows (today 15); a repeated "yes" with a new uid is stored	L	no
U3	Bind old rows once; store-id map by uid; engine rows recognised by uid	hermes-agent	lcm/host_uid.py, lcm/engine.py, lcm/reconcile.py, lcm/compaction.py, lcm/VENDORED_FROM.txt	U2	tests/context_engine/test_lcm_host_uid_bind.py: a session stored before the column is bound on first resume and not text-matched on the second	L	no
U4	First deletion: overlap guards, store-id map, stale-snapshot guess, summary wording	hermes-agent	lcm/engine.py, lcm/reconcile.py, lcm/VENDORED_FROM.txt, tests/context_engine/test_dup_on_replay_fix.py	U3	tests/context_engine/test_lcm_no_text_overlap_guards.py: the named functions are gone and the replay corpus stores no duplicate	M	no
U5	Offer the uid reconcile upstream, answering issue 631	stephenschoettler/hermes-lcm	store.py, engine.py, reconcile.py, new host_uid.py, new tests/test_host_uid_replay.py	U3	the five cases in issue 631: 4 fail on upstream main, 5 pass after	M	no
U6	Second deletion: the rest of the text matcher	hermes-agent	lcm/reconcile.py, lcm/engine.py, lcm/VENDORED_FROM.txt	U4, U5	tests/context_engine/test_lcm_text_matcher_gone.py: copied live sessions replay with 0 unbound rows and 0 duplicates, without the matcher	M	no
L1	Skeleton: LaneFacts, and a frozen table of today's answers	hermes-agent	new agent/lane_facts.py, agent/relay_lanes.py	t_50251747	tests/agent/test_lane_facts.py: lane_of names family, face and seat for all 29 lanes, including claude-elr and a letter seat	M	no
L2	The pin factory publishes LaneFacts; pool rows list capabilities	hermes-home	plugins/model-providers/_pin_factory.py, plugins/model-providers/_lane_grammar.py, plugins/model-providers/lane-names.json	L1	plugins/model-providers/test_lane_facts_publish.py: every minted pool and pin registers facts; an older runtime without the module still loads	M	no
L3	Fallback policy reads LaneFacts	hermes-agent	agent/fallback_policy.py, agent/fallback_events.py, agent/fallback_wiring.py	L2, D3-00, P0	tests/agent/test_fallback_lane_facts.py: claude-alx-N names its seat; claude-dtlr has a seat signal only if its row lists eligibility	M	no
L4	Headers, attribution, price and body cap read LaneFacts	hermes-agent	agent/fork_ext/relay_headers.py, agent/chat_completion_helpers.py, agent/usage_pricing.py, agent/request_body_budget.py, tools/delegate_tool_fork.py	L2, D3-00, D3-17, P0	tests/agent/test_lane_header_facts.py: a pool added only to the table gets its listed headers and price class with no code change	L	no
L5	Pin rule, picker and cron default chain read LaneFacts	hermes-agent	hermes_cli/model_policy.py, hermes_cli/model_switch.py, hermes_cli/model_switch_providers.py, hermes_cli/inventory.py, tools/cronjob_tools.py, cron/jobs.py	L2, E3, D10-P2a, P0	tests/hermes_cli/test_pin_rule_lane_facts.py: a card pin on claude-alx-N follows decision 1; the picker hides every pin	M	yes (1)
E1	hermes-home knows the run field last_outcome	hermes-home	scripts/lib/cron_runtime_fields.py	t_60de80eb	scripts/tests/test_cron_runtime_fields_outcome.py: last_outcome is a run field, and its absence is accepted	S	no
E2	Skeleton RunOutcome; the runner returns and stores it	hermes-agent	new cron/run_outcome.py, cron/scheduler_script.py, cron/executions.py, cron/script_outcome_records.py, cron/runtime_state.py	E1, D3-00, D5-C1, P0	tests/cron/test_run_outcome.py: a script that prints "Script exited with code 76" and exits 1 is failed, not deferred; sentence() equals today's text	M	no
E3	Scheduler, streaks, findings and incidents read the outcome	hermes-agent	cron/scheduler.py, cron/jobs.py, cron/script_findings.py, cron/incidents.py, cron/scheduler_failure_copy.py	E2	tests/cron/test_outcome_readers.py: no file in cron/ but run_outcome.py matches the exit sentence; pages and signatures unchanged on recorded errors	M	no
E4	Health readers use last_outcome	hermes-home	scripts/cron-health.py, scripts/cron-local-broken-watch.py, scripts/lib/cron_exit_contract.py	E2	scripts/tests/test_cron_outcome_readers.py: a job with last_outcome and an unrelated error text is graded by the outcome	M	no
O1	Skeleton: origin module, column, write and read	hermes-agent	new session_rules/origin.py, persistence/sqlite/_schema_ddl.py, persistence/sqlite/admin/_schema_history.py, persistence/conversation/messages.py, persistence/sqlite/conversation/_store/messages.py, persistence/sqlite/conversation/_store/messages_sql.py, persistence/sqlite/conversation/_store/identity.py, persistence/workers/vocabulary.py, agent/message_metadata.py	P0, D3-00	tests/persistence_sqlite/test_message_origin.py: origin survives store, restart and in-place compaction, and never reaches a provider	L	no
O2	Agent-side producers stamp origin, spans on joined rows	hermes-agent	agent/conversation_loop.py, agent/conversation_compression.py, agent/context_compressor.py, agent/agent_runtime_helpers.py, agent/turn_empty_response.py, agent/turn_final_response.py, agent/turn_finalizer.py, agent/turn_stop_gates.py, agent/turn_truncation.py, agent/route_identity.py, agent/prompt_builder.py, agent/session_persistence.py, lcm/compaction.py	O1, U3	tests/agent/test_origin_producers.py: every user-role row the agent creates has an origin; a joined row's spans add up	L	no
O3	Gateway, TUI and branch-run producers stamp origin	hermes-agent	gateway/response_filters.py, gateway/run_turn_persistence.py, gateway/run_goals.py, gateway/run_notifications_ownership.py, gateway/wake.py, gateway/slash_commands_branch_thread.py, gateway/platforms/api_server.py, tui_gateway/prompt_turn.py, tui_gateway/synthetic_turn.py, tools/delegate_tool_fork.py	O1, L4	tests/gateway/test_origin_producers.py: a wake, a goal turn, a branch instruction and API history each store their own origin; client text cannot claim human	L	no
O4	Readers use is_human and origin_of	hermes-agent	session_rules/turns.py, agent/conversation_compression_scaffolding.py, agent/conversation_compression_reply_anchor.py, agent/title_generator.py, agent/micro_compaction.py, agent/native_compaction.py, agent/compaction_display.py, hermes_cli/cli_agent_setup_mixin.py, hermes_cli/cli_commands_mixin.py, hermes_cli/web_routers/sessions.py, hermes_undo.py, persistence/sqlite/conversation/_store/core.py	O2, O3	tests/session_rules/test_origin_readers.py: a nudge with new wording is not human; a person who pastes a summary header is	L	no
O5	Delete the spare wording lists and flag tests	hermes-agent	session_rules/turns.py, agent/context_compressor.py, agent/conversation_compression_scaffolding.py, agent/title_generator.py, hermes_cli/goals/manager.py	O4	tests/session_rules/test_one_wording_list.py: only session_rules/origin.py holds a harness prefix list	M	no
O6	Send row origins beside the messages to a provider that accepts them	hermes-agent	providers/base.py, agent/transports/chat_completions.py	O4, B1	tests/agent/test_row_origins_field.py: the field is sent only to a declaring profile and message bytes are unchanged	S	no
C1	Skeleton: occurrences table and store	hermes-agent	new cron/occurrence_store.py, cron/runtime_state.py	E2	tests/cron/test_occurrence_store.py: two claims on one slot, one wins; an unreadable store raises	M	no
C2	Scheduler writes occurrences in shadow	hermes-agent	cron/jobs.py, cron/scheduler_tick.py, cron/extra_fire.py, cron/missed_runs.py	C1, E3, L5	tests/cron/test_occurrence_shadow.py: tick, manual run, restart and expression change each leave rows that agree with the old fields	L	no
C3	Hold, retry and replay modules use occurrences	hermes-agent	cron/quota_hold.py, cron/unreachable_retry.py, cron/shutdown_replay.py, cron/scheduler_shutdown_skip.py, cron/script_runner_rearm.py, cron/dispatch_hold.py	C2	tests/cron/test_occurrence_holds.py: a quota hold survives a restart and an edit of the expression	L	no
C4	The due scan and claim read occurrences; fold back when switched off	hermes-agent	cron/jobs.py, cron/scheduler.py, cron/occurrences.py	C3	tests/cron/test_due_scan_occurrences.py: a store rewound by a day fires 0 completed slots; off after on loses no open slot	L	no
C5	Delete the marker fields and their repair code	hermes-agent	cron/jobs.py, cron/runtime_state.py, cron/occurrences.py, cron/extra_fire.py	C4	tests/cron/test_marker_fields_gone.py: none of the 12 marker fields is written	M	no
C6	Read command and library for outside readers	hermes-agent	new cron/job_view.py, hermes_cli/cron.py, hermes_cli/subcommands/cron.py	C1, D5-C1	tests/cron/test_job_view.py: a locked or damaged store exits 3 with empty stdout	S	no
C7	The shared hermes-home reader uses the view, not the mirror	hermes-home	scripts/lib/cron_jobs_view.py	C6, D5-C2	scripts/tests/test_cron_jobs_view_store.py: with the mirror file removed, every field still reads	M	no
C8	Delete the mirror, the merge and the json mode	hermes-agent	cron/jobs.py, cron/runtime_state.py, cron/store_pair.py	C5, C7, D5-C5	tests/cron/test_one_store.py: a tick writes no JSON file; a restore from a release file changes no run state	L	no
P1	One provider id table; the four alias tables become views	hermes-agent	new hermes_cli/provider_ids.py, hermes_cli/providers.py, hermes_cli/auth.py, hermes_cli/models_catalog_static.py, hermes_cli/auth_commands.py	P0	tests/hermes_cli/test_provider_ids.py: all four views give the same id for every alias (7 differ in the candidate)	M	yes (2)
M1	Registry rows carry tier; the runtime view includes it	hermes-home	config/model-registry.json, scripts/model-registry.py	-	scripts/tests/test_model_registry_tier.py: model-meta.json gives tier flagship for each such id	S	no
M2	Flagship checks read the tier	hermes-agent	hermes_cli/model_policy.py, cron/fork_ext/fable_refusal.py	M1, L5	tests/hermes_cli/test_flagship_tier.py: a flagship id without the three words is refused; an id with no row keeps the word test	S	no
M3	One retired-id resolver; inline input uses parse_ref	hermes-agent	hermes_cli/model_registry.py, hermes_cli/model_switch.py	D10-M2, L5	tests/hermes_cli/test_retired_one_resolver.py: a broken successor chain gives the same answer to every caller	M	no
F1	ProfileRef value; cron readers use it	hermes-agent	new hermes_cli/profile_ref.py, cron/env_settings.py, cron/scheduler_ownership.py	P0	tests/hermes_cli/test_profile_ref.py: default, named, shell and deleted folders each give their state	S	yes (2)
T1	One stored toolset selection per platform	hermes-agent	tools/toolsets.py, hermes_cli/tools_config.py	P0	tests/hermes_cli/test_toolset_selection.py: a toolset unchecked at save stays off after an upgrade adds another; old keys are read	S	yes (2)
K1	Auxiliary sessions read Execution instead of the call stack	hermes-agent	lcm/aux_session.py, lcm/VENDORED_FROM.txt	U6, D3-15	tests/context_engine/test_lcm_aux_execution.py: a child agent behind 40 extra frames is still recognised	M	no
X1	A typed restart request that the guard's refusal names	hermes-agent	cron/lifecycle_guard.py, tools/terminal_tool_guards.py, new tools/gateway_restart_tool.py, gateway/deferred_restart.py	P0, G1	tests/tools/test_gateway_restart_tool.py: the call files one request with its requester; the refusal text names the call	M	yes (3)
```

Suggested first wave, no decision and no parity merge needed: **U1**, **M1**, and **L1** when t_50251747 lands. U2 follows U1 at once.

Cross-design order for the operator: D3-17 before L4 (`chat_completion_helpers.py`); D5-C1 before E2 (`cron/runtime_state.py`, `cron/jobs.py`); D10-P2a before L5
(`model_switch.py`). `B1` and `G1` stand for the slice in those designs that defines the request fields and the restart record; both were unpublished.
