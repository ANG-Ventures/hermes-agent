# Blackbox

Per-turn telemetry for Hermes: cost, tokens, tools and API calls per turn,
written to a per-profile SQLite store, with alert cards and the `/cost`
command. Hooks and config are in `plugin.yaml` and `__init__.py`.

## Blackbox is the attribution layer, not the meter

Blackbox records every call the harness makes, and it is the only record of
*who and why*: session, turn, agent, aux task, delegate depth, `sub_harness`
(MoA) and `meta_harness` (FleetReview). Keep `turn_api_calls` on for every
profile for that reason.

Blackbox does not decide *how many* tokens were spent. The boundary recorders
count: the per-box apx/bpx wirelog, the CLI transcript for cpx, the
CLIProxyAPI usage queue, and the gemini-bridge call log.
`subs_data.ledger.LANE_PRIMARY` names the one primary recorder per lane, and
only primary rows add to a total. A Blackbox row that matches a wire row by
correlation id (`route_id`, `x-hermes-call-id`, request-id) is that row's
attribution. It is never a second count.

A Blackbox total on its own is a **lower bound**. The harness does not see:

- Claude Code traffic sent through `claude-apr-cli`;
- side calls made by a bpx child process.

Do not sum Blackbox and wire numbers, and do not pick the bigger one.
Reconcile them. Unmatched harness rows (`unjoined_harness`) and unmatched wire
rows are named classes in the S7 §7 reconciliation
(`plans/subs-ace/S7-token-ledger-spec.md`, I2/D1). When a subs.ace or
tokens.ace figure disagrees with a Blackbox sum, check which recorder is
primary for that lane before treating it as a Blackbox bug.

## Duet amounts that arrive late

Claude Duet bills dollars per Duet turn, and only the last step's receipt has the
amount (`duet_late.py`). When a turn ends without it, the turn's row stays
`unknown` or `partial` and the shim is asked again. Each relay host runs its own
shim and keeps only its own amounts, so list the others' loopback links:

```yaml
blackbox:
  duet_late_urls: [http://127.0.0.1:49024/v1]
```

A kanban worker's process ends with its turn. So the process that runs the kanban
dispatcher (the default profile's gateway) also asks for the workers' Duet turns of the
last two days, in its own store and in those of all live profiles. It does so every ten
minutes, for at most five, with or without Duet turns of its own, and it is that
profile's `duet_late_urls` that count for them.

Twenty minutes after a turn ended, a step that still has no amount says why in
`turns.cost_receipts_json`:

- `in_later_turn`: the Duet turn went on into a later turn of the same room,
  whose amount includes this step. No money is missing; the split is not known.
- `never_reported`: no shim asked had an amount and no later turn has one. Duet
  states a cost only when its turn ends, so a room that was lost first has none.
- `no_receipt`: the process ended before it stored the turn, so the row was
  rebuilt from its calls, which hold no receipt.

## Named custom endpoints

A `providers:` entry dispatches as provider `custom`. Its turn and call rows
carry the entry's key instead (`spark-ds41f`), read from the name the route was
requested under and checked against its address when the call is sent. A route no
entry name proves stays `custom`: a bare `custom` block, an alias, an entry
dialled at another address, an entry named like a built-in provider, an entry
named like a vendor (`openai`, `refuseless`) on a host that is not that vendor's,
and an entry named like a subscription lane (`claude-bridge`, `cpa`) on a host that
is neither its vendor's nor this machine. A child delegated to such an entry is
recorded as `custom` too.

`state.db` has the same name in `billing_provider`, in `sessions` and in
`session_model_usage`. Rows from before 2027-01-02 say `custom` there, with the
name in `session_model_usage.billing_name`. A resume uses the name only while the
entry still serves the row's `billing_base_url`; otherwise it reads the row as
`custom` at that address.

## Which route a turn row names

`provider`, `model` and `model_slot` of a turn are those its last accepted call
was sent on. A route that was only live when the turn ended (a primary the
session was put back on, and which then failed) does not name the turn. A turn
with no accepted call names the live route. When a turn's billed calls ran on
more than one route, `lane_family`, `vendor` and `served_provider` read `mixed`
where the calls disagree. `reasoning_effort` is the effort that same accepted
call carried (after any clamp to a level its route takes); when the request names
none, the effort the session was set to at that call. The one-shot "answer
without thinking" continuation does not count: the row keeps the effort of the
call before it, also when that reply was cut at the length limit. With no accepted
call it is the effort last sent on the live route, else the live one.

A turn cut short by an exit (quit, session close, a signal) is stored under its
own id as interrupted, until the turn's own row replaces it. A session closed
between turns stores nothing.

## Seat history of a conversation

`/cost seats [N]` lists the newest N calls (default 40, at most 200) of the
current channel and its delegated children, turn by turn: provider, lane,
serving seat, failed attempt or response, and a line at each seat switch, which
compares the last two proven seats among the calls shown. The header counts the
calls with a proven seat and gives the reason for each blank one. A seat comes
from the serving relay's receipt or, for CLIProxyAPI, from the usage row that
hermes-home's `subs-cpa-links.py` matched by request id. It is never inferred.
Turns with a multi-model (MoA) call are counted, not listed. See `seats.py`.

References:

- Obsidian: `AI/Infrastructure/Token Tracking — System Overview`, §4a.
- Skill: `blackbox-turn-telemetry`, section "Blackbox is the ATTRIBUTION layer
  of token tracking, not the METER".
