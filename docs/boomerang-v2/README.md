# Boomerang v2 — operator guide

> **Superseded in part (t_cbd87e59, owner ruling 2026-12-08):** the `summary` mode is DELETED.
> `inherit_context=true` is a fork; a requested fork that cannot run is refused with one line and no child
> (owner, Discord 1580367785169526917); a brief-only child exists only when asked for by name.
> `inherit_mode="summary"`,
> `/boomerang --summary` and `delegation.boomerang.fork_enabled` are gone.

Read this when you dispatch a boomerang or read a `boomerang.fork_ineligible` log line.
You do not need the spec to act on anything here.

Source of truth: `~/.hermes/plans/2026-10-18_boomerang-fork-autowake-spec.md` (v1.0, APPROVED).
Phase 0 measurements: `docs/boomerang-v2/phase0-probes.md`. Where this file and the spec disagree,
the spec wins; fix this file.

## Fork, or a refusal

- **`fork`** (alias **`branch`**, D-16): the child's first request is byte-identical to the
  parent's (same system prompt, same message array, same tools, same model, same cache TTL) with
  one framing user turn appended, and it is pinned to the seat that served the parent's last turn.
  It reads the parent's warm prompt cache instead of writing a new one.

A forked child never ships a near-fork that silently writes cold.

### Routing is independent of context mode

The [parent-routing contract](parent-routing-inheritance-spec.md) applies to fork and
branch. Without an explicit
call-level child model/provider/credential override, a boomerang takes its parent's
active route and effective fallback chain, not `delegation.model/provider` defaults.
An explicit empty parent chain remains disabled. Ordinary delegations retain their
existing configuration precedence.

Existing durable delegation records carry per-task non-secret routing provenance,
identity, selected safe endpoint, protocol and fallback policy. An explicit selected
endpoint wins over a provider's current default during recovery. Userinfo/credential
query URLs are refused, never persisted. Malformed persisted chains (including null,
strings and non-route rungs) fail before credential lookup; `[]` remains disabled.
Execution resolves credentials again within the owning
profile. Credential-bearing request headers or non-symbolic fallback secrets cannot
be serialized: durable launch refuses that policy rather than silently widening or
erasing it. Legacy records without a resolved fallback policy report routing-unavailable.
`boomerang.route` logs requested/effective mode, owner/child sessions, route source,
provider/model and fallback count; it excludes endpoints, headers and credentials.

The synthetic-provider HTTP acceptance suites are
`tests/integration/test_boomerang_parent_routing_http.py`,
`tests/integration/test_boomerang_auto_routing.py` and
`tests/integration/test_boomerang_detached_profiles.py`. They drive real
notifier/owner-wake dispatch, scratch claim/board executor receipts, busy/cold
session reconstruction, child retry/fallback and two separate profile subprocesses.
The auto-wake primary/same-vendor lanes speak Anthropic Messages and the permitted
cross-vendor lane speaks CPA-shaped OpenAI chat/SSE; each uses synthetic credentials.
Plugin/MCP startup and model probes are suppressed; retry timing alone is shortened.
External platform delivery is an in-memory adapter. Socket tripwires reject non-loopback
connections. This proves routing integration, not real vendor availability or deployed activation.
See [build receipts and remaining limits](build-review-status.md) before landing.

## 1. Which mode each entry point uses (spec §5.6)

| Entry point | `inherit_context` | Mode you get |
|---|---|---|
| raw `delegate_task(...)`, `inherit_context=true`, no `inherit_mode` | `true` | `fork` requested; refused with one line on any failed check. |
| raw `delegate_task(...)`, `inherit_mode="fork"` or `inherit_mode="branch"` | `true` | `fork` requested; refused with one line on any failed check. |
| skill `boomerang` or `/boomerang <task>` | `true` | `fork` requested (D-1); refused with one line on any failed check. |
| `/boomerang --fork <task>` ≡ `/boomerang --branch <task>` | `true` | `fork` requested (explicit; same as the default). |

Rules that follow from the table:

- `inherit_context` stays a boolean. `inherit_mode` is a sibling param (D-2); `None` with
  `inherit_context=true` is a fork request. `inherit_mode="summary"` is rejected.
- `inherit_mode="fork"` and `inherit_mode="branch"` resolve to the same mode. Never argue the
  difference (D-16).
- A delegated child (forked or brief-only) cannot fork: `inherit_mode=fork` from inside any
  delegated child is refused with `reason=fork_depth` (D-17).
- A forked child carries the parent's full tool **schemas** and SOUL (D-11, needed for byte
  identity) but at dispatch it refuses gateway-restart-class `terminal` commands, `clarify`, and
  `inherit_mode=fork`; the child sees a tool error (D-18).

## 2. `boomerang.fork_ineligible reason=<reason>` — what each reason means and what to do

| `reason=` | The check that failed | What to do |
|---|---|---|
| `same_lane` | Parent's provider lane is not a pool-affinity lane (by name, or a pinned face such as `claude-alx-N` that dials a pool relay origin, t_f53b9671), or the child's lane or relay origin (scheme://host:port) differs from it, or either side has no parsable base_url (fails closed). A cross-lane child is a delegation, not a fork; `claude-bpr` cannot fork at all. | Nothing. Expected off the pool lanes. If you wanted a fork, run the parent on a pool lane (e.g. `claude-alr`). |
| `same_model` | After construction the child's wire kwargs (model, tier, provider, request overrides) still differ from the parent's. A fork FORCES the parent's model and ignores `delegation.model/provider`, so this means something mutated the request. | File a bug with the log line: it is defence-in-depth tripping, not a config choice. |
| `same_request_params` | Something in the prefix differs: tool list or schemas, thinking/effort config, system prompt bytes, or cache-control TTL. | If you changed tools/effort/skills mid-session, expect it. Otherwise file a bug: a near-fork was caught. |
| `turn_complete` | The parent's last turn had in-flight tool calls at dispatch (D-8). | Retry after the parent's turn ends. |
| `seat_known` | The parent has no `last_served_by` (no seat recorded for its last turn, e.g. a fresh session or a non-pool response). | Nothing; the next fork after one served parent turn can pin. |
| `warm` | `now − parent.last_served_at ≥ ttl_s − 300 s`. The parent's cache has expired or is about to. | Nothing runs in place of the fork. On a direct call, dispatch a brief-only child yourself if the task must run. |
| `fork_enabled` | No longer logged: the switch was removed (t_cbd87e59). | None. |
| `fork_depth` | The caller is itself a delegated child, forked or not (D-17). | Nothing; recursion is closed on purpose. |
| `pin_refused` | The relay refused the pinned seat (draining or cooling). The relay serves a pinned request or refuses it; it never reroutes (INV-3). | Nothing completed. The child object was built, the relay refused its first request, and it was torn down; never a cold fork on another seat. |

**How `warm` decides the TTL (P0.4 correction).** `ttl_s` comes from the parent's **last
response usage split**, not from the harness's `_cache_ttl`:

- `cache_creation.ephemeral_1h_input_tokens > 0` → `ttl_s = 3600`
- else `ephemeral_5m_input_tokens > 0` → `ttl_s = 300`
- else fall back to `_cache_ttl`.

Reason: on `claude-alr`, apx bills a 1h TTL on every request unless the seat is in overage, so
`_cache_ttl` alone is wrong there (Phase 0, P0.4).

**5m-TTL parents never fork, by design.** For `ttl_s = 300`, `ttl_s − 300 = 0`, so `warm` always
fails. Forks are for human-paced (1h) sessions. Do not
"fix" the 300 s margin.

What a kanban boomerang wake does (a fork or a fresh child) is decided by `resolve_parent` and `_run_entry_scoped` in `gateway/kanban_boomerang_wake.py` and described on the fork hub page.

Log lines (`logs/agent.log`, from `tools.delegate_tool`): `boomerang.fork_ineligible reason=…`,
`boomerang.fork served_by=… read_share=…`.

## Decisions cited

D-1, D-2, D-6, D-7, D-8, D-9 (superseded 2026-10-21: no prefix ceiling), D-11, D-13, D-14, D-15, D-16, D-17, D-18, D-19 — all in spec §4.
