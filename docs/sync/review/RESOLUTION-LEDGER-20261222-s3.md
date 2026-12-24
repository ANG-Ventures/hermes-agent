# Resolution ledger: parity slice 3, lane 00 (pre-pass)

Card t_7cfd78d6. Ours 3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb, theirs 8868ca718caa2783317e0ea144fcdfdc73bb93f5. Lane workers write to `docs/sync/review/ledger-20261222-s3/lane-NN.md`, not here.

Choice: UP = upstream copy, U = union of both sides, F = fork copy, DEL = deleted.

| File | Choice | Why | Residual risk |
|---|---|---|---|
| apps/desktop/src/lib/desktop-slash-registry.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/dump_desktop_slash_registry.py` |
| apps/shared/src/gateway-contract.generated.ts | UP | Generated | Lacks fork entries until regenerated: `python scripts/gen_gateway_contracts.py` |
| apps/shared/src/gateway-contract.openrpc.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/gen_gateway_contracts.py` |
| contributors/emails/kvnloo@users.noreply.github.com | U | Same login on both sides; upstream adds a comment line | None |
| locales/af.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/ar.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/de.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/en.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/es.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/fr.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/ga.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/hu.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/it.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/ja.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/ko.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/pt.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/ru.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/tr.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/uk.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/zh-hant.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| locales/zh.yaml | U | 3-way by key: 3762 keys, 0 missing, 0 extra, 0 with an unexpected value, 0 changed on both sides; all 152 fork-only keys keep fork values | Tips t180 to t183 keep the fork text (built-in browser tools, R1); t184 to t186 are upstream's. `processes_stopped` exists but R3-5 means it should never be shown |
| pm/lock.json | U | Upstream's copy plus the one fork-only package, `agent-browser` (R1 needs it; upstream's copy alone would drop it) | cua-driver goes from the fork's 0.69.2 to upstream's 0.76.3 |
| tests/agent/test_codex_happy_eyeballs.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/agent/test_per_model_compression_threshold.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/agent/test_retry_utils.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/computer_use/test_cua_telemetry.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/fixtures/prompt_surface/surfaces.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/browser_exec.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/delegate_task.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/execute_code.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/manage_connections.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/skill_manage.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/terminal.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/text_to_speech.json | DEL | Generated fixture; upstream removed it when text_to_speech became a deferred tool (5d749145382) | Comes back at regeneration if the fork offers the tool directly |
| tests/fixtures/prompt_surface/tools/tool_search.desktop.claude.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/fixtures/prompt_surface/tools/tool_search.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/ci/prompt_surface.py` (read its --help for the write mode) |
| tests/gateway/restart_test_helpers.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/gateway/test_discord_channel_prompts.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/gateway/test_webhook_deliver_only.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/hermes_cli/test_gateway_wsl.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/hermes_cli/test_kanban_decompose_db.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| tests/hermes_cli/test_service_manager.py | F | Every upstream line is in the fork copy, in order. Upstream only removed lines here (its low-value test cleanup) | The kept tests may meet code that changed. The lane that owns the subject finds out, not this pre-pass |
| uv.lock | UP | Lockfile | Does not match the fork pins until pyproject.toml (lane 02) is done and `uv lock` runs with uv 0.13.5 |
| website/package-lock.json | DEL | fc535da47d5 replaced this site; the workspaces use pnpm-lock.yaml | None |
| website/static/api/model-catalog.json | UP | Generated | Lacks fork entries until regenerated: `python scripts/build_model_catalog.py` |

## Checks

- No conflict marker is left in the 43 files. JSON, YAML and TOML parse, the 10 Python files compile.
- `apps/desktop` equals the target. It had one conflicted file and no extra files.
- The `*.tui.yaml` locale files merged without a conflict; the same key check passes on all 16.
- 94 locale keys of the fork tip are gone after the merge. No Python file outside tests names one as a literal string. Keys built at run time are not covered.

## Considered and left for a lane

- `website/package.json` and the Chinese slash-commands page: deleted upstream with a fork edit in them. Lane 25.
- `tests/fixtures/resolution_allowlist.json`: kept by hand, not generated. Lane 45.
- The 18 fork files git moved into renamed folders: the folder is right, but the tests import the deleted store, so they need edits.
- `cli-config.yaml.example`: the values follow rulings. Lane 25.
