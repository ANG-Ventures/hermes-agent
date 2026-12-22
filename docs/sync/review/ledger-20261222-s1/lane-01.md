# Lane 01 (unbundled) ledger, parity slice 1

Card t_95c21af3. Conflict set reproduced with git 2.53.0; fingerprint 04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182 matched. 18 files: 8 resolved, 10 deletions accepted, plus plugin.yaml kept.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| agent/memory_manager.py | combined | Upstream's scrub (`_redact_for_provider`, #115104) now covers every provider hand-off; the fork's turn handles, `turn_user_at`, card mask, instance claim and idle executor stay. One deliberate difference from upstream, below. | See "Behaviour changes" |
| plugins/memory/mem0/__init__.py | fork, unchanged | Ruling 2. Same bytes as the integration tip. | none found |
| plugins/memory/mem0/README.md | fork, Requirements edited | It said `hermes memory setup` installs the SDK; that is no longer true. | The rest of the README still describes upstream modes (oss) the fork provider does not have; that was so before this slice. |
| plugins/memory/mem0/plugin.yaml | restored, `extra: mem0` line removed | git deletes it with no conflict. Upstream dropped the pyproject extra, and pm fails an explicit request for an unknown extra, so the verbatim file would break `hermes memory setup mem0` for self-hosted homes too. | Hosted mode, below |
| tests/agent/test_memory_user_id.py | fork minus the honcho class | Dropped 3 honcho tests. Kept all 6 mem0 tests, not the 4 the manifest note proposed: upstream dropped the other 2 because mem0 left its core, and here it did not. | none |
| tests/plugins/test_plugin_paths_follow_profile.py | upstream text | The fork side was the openviking case and a note on a retired mem0 case. | none |
| tests/plugins/memory/test_provider_threads_inherit_profile.py | upstream text | The fork side was a mem0 case that always skipped. | none |
| tests/plugins/memory/test_multiplex_memory_identity_scope.py | upstream text | The fork side was openviking and honcho asserts and a mem0 OSS test that always skipped. | none |
| tests/tools/test_spawn_site_child_env.py | upstream text | The fork side was the openviking helper; its two tests are gone with the provider. | none |
| evals/memory/honcho_current_query.py | deleted | Ruling 1. Imports the removed provider. | none |
| plugins/memory/honcho/__init__.py | deleted | Ruling 1 | Dropped deltas, below |
| plugins/memory/honcho/oauth.py | deleted | Ruling 1 | Dropped delta, below |
| tests/honcho_plugin/test_auth_recovery.py | deleted | Subject gone | none |
| tests/honcho_plugin/test_pin_peer_name.py | deleted | Subject gone | none |
| tests/honcho_plugin/test_session.py | deleted | Subject gone | none |
| tests/plugins/memory/test_memory_lazy_install.py | deleted | Every case needs supermemory (removed); the fork had already taken mem0 out of it. | none |
| tests/plugins/memory/test_openviking_provider.py | deleted | Ruling 1 | none |
| tools/tirith_security.py | deleted | Ruling 4. No production Python file in the staged tree still imports or calls it. | none |
| tests/tools/test_tirith_security.py | deleted | Follows the scanner | none |

Registry features carried by this lane: none.

## Fork deltas dropped with the removed code

- honcho `identity_signature()`: memo keyed on file bytes instead of mtime and size, and stored only if the file did not change during the parse. Offer to the honcho catalog plugin.
- honcho `_prefetch_thread_started_at`: starts at -inf instead of 0.0, because the monotonic clock starts at boot. Offer to the honcho plugin.
- honcho `oauth.reauth_required()`: verdict memo keyed on file bytes (#1241). Offer to the honcho plugin.
- honcho tests: same-mtime regressions for both memos, and the init-thread drain in `_settle_prewarm`. Offer with the fixes above.
- openviking: tests only (gated commit client, finalizer drain). Offer to the openviking plugin.
- supermemory: the fork had no change in the provider.
- tirith: `_circuit_open_at` starts and resets at -inf. Nothing to offer; the scanner is gone.

## Behaviour changes in agent/memory_manager.py

- Scrub order in `prefetch_all`: scrub, then strip. Upstream strips first. `on_turn_start()` hands the scrubbed full message to the provider, which strips it, and the fork's mem0 serves a turn's search only if that text equals the `prefetch_all` query. With upstream's order the two differ when a quoted reply holds a secret, and the turn silently gets no recall. Probe: upstream order unequal on that message, this order equal; both equal on a plain message and on an unquoted secret.
- `sync_all` now scrubs the whole transcript on the calling thread, as upstream does. Measured on msa2-4 with synthetic log text: 0.03 s for 100 KB, 0.35 s for 1 MB, 1.24 s for 4 MB per turn. The fork's mem0 `sync_turn` does not take `messages`, so it gets only the extra key detection from that work.
- UUIDs, numeric ids, viking:// URIs and e-mail addresses pass the scrub unchanged, so mem0 update and delete selectors still match.

OPERATOR-DECISION: phone numbers in memory. The shared scrub also masks phone numbers written as +<country><number>. Measured through `MemoryManager` into a stub mem0 server: before this slice `mem0_conclude` and `mem0_search` sent such a number as typed; now both send it masked, so a contact's number can no longer be saved or searched in that form. Database URL passwords and API keys are masked the same way, which is the point of the upstream change. I kept upstream's behaviour. The alternative is a phone exemption for the memory hand-off only.

## mem0

- Self-hosted: works without `mem0ai`. Probe with the SDK absent and `host` set: the provider loads, builds `_DirectRestMem0Client`, and a search reaches a stub server.
- Hosted (no `host`): `from mem0 import MemoryClient` needs the `mem0ai` package (last pin 2.0.10) in the selected environment. Nothing in the tree declares or installs it now, and an environment that has it from the old extra loses it at the next PM sync. Without it, tool calls return "mem0 package not installed". To support hosted mode again, put the extra back in pyproject.toml, uv.lock and this plugin.yaml.
- The bundled copy is found before the catalog plugin, so `memory_provider_migration` does not install upstream's mem0.

## FOLLOWUP

FOLLOWUP: Home Assistant rollout (rollout card): before the first gateway or agent start on the merged tree, every HERMES_HOME (default and each profile) that uses Home Assistant needs all of: (a) `<home>/plugins/homeassistant/` holding NousResearch/hermes-homeassistant at ba30cb0cf86c52bdb5cde98974bc062e97966529 (2.0.1), the pin in plugin-catalog/homeassistant.yaml; (b) `homeassistant` enabled in that home's plugin config; (c) `aiohttp>=3.9,<4` in the selected Python environment (the `homeassistant` extra is gone; other extras still pin 3.14.3); (d) git tag v0.21.6 (or v0.21.5) in the runtime checkout and reachable from HEAD. `hermes [-p <profile>] plugins install homeassistant`, run from the merged tree before the restart, does (a) to (c) over the network. The directory in (a) is what stops the install at boot: left_core_migration.plugin_present() checks only that. A home counts as using it if HASS_TOKEN is in its .env or process environment, the platform is on, or the homeassistant toolset is listed.

FOLLOWUP: Home Assistant rollout, item (d) in detail: the plugin declares requires_hermes >=0.21.5 and plugins_loader refuses it below that. The version comes from the highest stable tag merged into HEAD (hermes_cli/version_info.py). The fork remote has no v0.21.5 or v0.21.6 tag; without one the fallback is v2026.5.7, whose pyproject says 0.13.0, so the plugin is skipped and the ha_* tools are missing. Push v0.21.6 to the fork, fetch it on each host, and land the slice as a real two-parent merge (a squash makes the tag unreachable).

FOLLOWUP: tests/gateway/test_c7_durable_state_backfill.py (no lane): drop test_k102_honcho_memo_never_stores_values_under_another_contents_digest; it imports plugins.memory.honcho, which is gone.

FOLLOWUP: tests/gateway/test_session_key_producer_contract.py (no lane): drop the plugins/platforms/homeassistant/adapter.py row from ALLOWED_CHANNEL_LITERALS and test_homeassistant_single_producer_matches_chat_info; the adapter left core.

FOLLOWUP: tests/tools/test_approval_config_readonly.py (no lane): merged without a conflict but broken. test_config_readers_never_call_deepcopy_variant still calls _load_security_config(), whose import upstream removed (NameError). Drop the `sec = ...` and tirith_enabled lines and lower the readonly count from 5 to 4.

FOLLOWUP: tests/hermes_cli/test_kanban_worker_chat_identity.py (no lane): `_ensure_tirith_security=noop` at line 80 is a dead stub; harmless, can go.

FOLLOWUP: docs/sync/fork-features.json (no lane): add a fork-permanent row for the fork mem0 provider (paths plugins/memory/mem0/**, including plugin.yaml; canaries from tests/plugins/memory/test_mem0_selfhost.py and test_mem0_prefetch_current_turn.py). git deleted plugin.yaml in this slice without a conflict.

FOLLOWUP: tests (no lane): add a case for the scrub order in MemoryManager.prefetch_all: a message whose quoted reply holds a secret must give on_turn_start() and prefetch_all() the same query. No current test covers it.

## Checks

Output of the check script (markers = lines starting with any of the four marker tokens):

```
agent/memory_manager.py: markers=0 compiles, 77 names, dup=[]; missing vs fork=[]; missing vs upstream=[]
tests/agent/test_memory_user_id.py: markers=0 compiles, 22 names, dup=[]; missing vs fork=['TestHonchoUserIdScoping', 'TestHonchoUserIdScoping.test_gateway_user_id_is_passed_as_runtime_peer', 'TestHonchoUserIdScoping.test_no_user_id_preserves_config_peer_name', 'TestHonchoUserIdScoping.test_session_manager_prefers_runtime_user_id_over_config_peer_name']; missing vs upstream=[]
tests/plugins/test_plugin_paths_follow_profile.py: markers=0 compiles, 3 names, dup=[]; missing vs fork=['_openviking_log']; missing vs upstream=[]
tests/plugins/memory/test_provider_threads_inherit_profile.py: markers=0 compiles, 5 names, dup=[]; missing vs fork=['_honcho', '_mem0', '_openviking', '_supermemory']; missing vs upstream=[]
tests/plugins/memory/test_multiplex_memory_identity_scope.py: markers=0 compiles, 2 names, dup=[]; missing vs fork=['test_mem0_oss_llm_never_borrows_default_profile_openai_key']; missing vs upstream=[]
tests/tools/test_spawn_site_child_env.py: markers=0 compiles, 6 names, dup=[]; missing vs fork=['_openviking_server_seen', '_openviking_server_seen._record', 'test_openviking_server_gets_the_bound_profiles_provider_keys_not_its_bot_tokens', 'test_openviking_server_keeps_provider_keys_but_never_tier1_secrets']; missing vs upstream=[]
plugins/memory/mem0/__init__.py: markers=0 compiles, 165 names, dup=[]; missing vs fork=[]; absent in upstream
plugins/memory/mem0/README.md: markers=0
plugins/memory/mem0/plugin.yaml: markers=0 yaml ok
count 1 from agent.redact import redact_for_egress
count 1 from agent.memory_caller_scope import
count 10 _redact_for_provider(
count 2 _redact_messages_for_egress(
count 1 "turn_user_at": turn_user_at
count 1 optional_kwargs = {
count 1 handles: Dict[Any, Any] = {}
count 1 handles = turn_handles or {}
count 1 def on_turn_start(
count 1 def prefetch_all(
count 1 def sync_all(
count 1 message = _redact_for_provider(message)
```

Every name missing against the fork is a honcho, openviking, supermemory or retired mem0 OSS case listed above. pyflakes on memory_manager.py reports the same two unused imports as the fork's own copy.

Tests: not run, for all five resolved test files. tests/conftest.py imports hermes_cli/version_info.py, which still has conflict markers in the staged tree (another lane), so pytest stops at collection. Instead, probe scripts ran the merged memory_manager.py, redact.py, pyproject.toml and plugin.yaml over an export of the fork tip. They checked: `sync_all` passes `turn_user_at` and `turn_author` and masks a key in both the text and the messages; the caller's messages are not changed; a provider with the old `sync_turn` signature still works; turn handles match; and the mem0 results above. After assembly, run these five files plus tests/agent/test_memory_sync_redaction.py and tests/plugins/memory/test_mem0_*.py.
