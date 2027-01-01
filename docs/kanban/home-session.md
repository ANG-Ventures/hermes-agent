# Kanban home session

A card's `session_id` is its **home session**. A card can move to a different
chat without changing who created it. `kanban show` and `kanban list` display
the home chat as `platform:chat_id` (with `/thread_id` for a topic) and the
creator session when it differs from the home session. Without a recorded
conversation ID, `list` omits the chat (`home_chat: null` in JSON). Only
`show` searches profiles for the home session’s origin, for up to two seconds.
A recorded conversation takes precedence, even if the session has moved.
If the chat has no address or cannot be resolved, the CLI omits the label.

With `--json`, the `task` object in `show` and each row in `list` include
`home_kind`, `home_conversation_id`, `home_chat`, `creator_session_id` and
`creator_class`. Unknown values are `null`. The `show` field `home` still
reports ownership relative to the caller.

Status/ownership mutations from any other chat session are refused by the
home-session guard (`kanban_db.check_home_session`); comment instead, or
override with `--foreign-ok "<reason>"` (audit comment posted).

## Home = session lineage

Gateway chats rotate their session id without changing chat
(`resume_pending_expired`, `session_switch`, most `/new`). The successor row
carries `parent_session_id` and the same `session_key`. So "home" is not the
exact id; it is `kanban_db.home_ids(session_id)`:

- the id itself, plus
- `parent_session_id` ancestors and descendants sharing its non-NULL
  `session_key`, at most 10 hops each way.

A chain under a different `session_key` never matches; a `/new` with no parent
link stands alone. The lookup is read-only against the gateway `state.db`
(2 s busy timeout) and fails open to `{session_id}` (exact-id behaviour) on
any error, including a missing `state.db`.

Consumers — keep them on this one helper: `kanban list --home`, `kanban show`'s
`home:` label, the guard's same-home test, and the kanban-home-cards plugin.

## Birth stamp, unhomed, session-first list, takeover

- **Every card is born homed.** `kanban_db.create_task` (the one choke point
  for CLI, tool, swarm, dashboard) stamps `session_id`: explicit > first homed
  parent's home > `"unhomed"`. Never NULL. It also prepends
  `origin: <platform> <chat_name> (<chat_id>) · session <id> · <date>` unless
  the body already has an `origin:` line.
- **`unhomed`** (cron/script/shell births) is foreign to every chat session;
  it loads as `Task.session_id=None, unhomed=True`, so notification/wake
  routing is unchanged. Raw-SQL readers of `tasks.session_id` must treat it
  like NULL: a card with no creator provenance never adopts the lone human in
  its chat.
- **`--home operator`** stamps the pseudo-session `operator:apollo`, which has no
  chat and wakes nobody. Exception: with `--created-by <agent>`, where the agent is an
  `operator_agent` with a null `assignee_label` in `config/actors.json` (it runs on
  another host and types `create` over ssh), the card is homed on the session the
  gateway now routes the `config/pipeline-owner.json` session's chat to (so it follows
  `/resume`). Nothing live there, or an explicit `operator:apollo`: the pseudo-session.
- **`kanban list`** with a caller session prints `THIS SESSION (n)` then
  `OTHER SESSIONS (m)`, one line each. `--this-session` (= `--home`) filters,
  `--all` gives the flat view. The `kanban_list` tool does the same: this
  session's cards in full under `tasks`, others collapsed to
  `{id, status, title[, unhomed]}` under `other_sessions`; `all=true` is flat.
- **Re-scope.** There is no `edit` verb. The title/body writers are
  `specify` (guarded like every other mutator) and the dashboard's
  `PATCH /tasks/:id`, which — like every dashboard mutation — runs with no
  session identity (the human operator's surface) and is therefore unguarded.
- **`--takeover REASON`** (alias of `--foreign-ok`) acts on a foreign or
  unhomed card; it writes a `takeover` event and a `takeover:` comment.
  `comment` is never guarded. Sessionless callers (cron sweeps) stay unguarded.
- **A board from before the home columns.** `python -m hermes_cli.kanban_db_notify
  backfill-homes [--board <slug>]` counts the open cards without a recorded home
  and the waking subscriptions without a conversation; `--apply` fills them. Done,
  archived and cancelled cards are not read.
- **`kanban home-lint --open-prs`** lists the cards done in the last 7 days whose
  result names a PR that is still open, and exits 1 when there is one. An operator
  runs it by hand; no scheduled job does. Without `--open-prs` the command is
  removed: it prints what replaced it and exits 2.
- **`kanban notify-repair --dedupe`** leaves one subscriber chat per card and
  platform (a dry run without `--apply`). The weekly job `notify-sub-dedupe-weekly`
  runs it with `--apply --all-boards --json`. Without `--dedupe` the command, which
  filled in missing subscriber identity, is removed in the same way.

## Foreign status/timing changes (t_4b826d5c)

`schedule`, `unblock`, `block`, `triage-resolve`, `assign`/`reassign` and
`priority` on a foreign card via `--operator` or `--takeover`:

- **Announce.** Posts `FOREIGN CHANGE by <session> (<reason>) [<verb>]` and
  writes a `foreign_change` event (`via`, `reason`, `cited_msg`, `home`).
  `session-overview.py` lists these under "Foreign changes since <ts>".
- **Ruling precedence.** Cite the human ruling as `msg <discord id>` in the
  reason. If the home session's newest ruling on the card (its `APOLLO … ACE …`
  or `--operator` comments, or its own `operator_override` events) cites a
  higher id than yours, or you cite none, the change is refused: `home
  session holds a newer human ruling (msg <id>); re-home with --takeover or
  ask in <origin channel>`. No id on the home side: allowed, still announced.

## Config

```yaml
kanban:
  home_guard: refuse   # refuse (default) | warn — warn allows with one stderr line
```

## Changelog

- 2026-09-24: guard armed — `kanban.home_guard` added with default `refuse`
  (`warn` = escape hatch); home is the session lineage (`home_ids`), not the
  exact session id.
- 2026-09-24: birth stamping (never NULL, `unhomed` sentinel, origin line),
  session-first `list`, `--takeover` + `takeover` event, `home-lint`.
- 2027-01-01: removed `home-lint` without `--open-prs` (with `--backfill`) and
  `notify-repair` without `--dedupe`; both counts are 0 on every live board.
