# Resolution ledger: parity slice 2, lane 00 (pre-pass)

Ours 387f58d33da35a7f2f7b0b29b0caa3e5e5d5efce, theirs 2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19. Lane workers write to `docs/sync/review/ledger-20261222-s2/lane-NN.md`, not here.

Choice: UP = upstream copy, U = union of both sides, G = generated file merged by key.

| File | Choice | Why | Residual risk |
|---|---|---|---|
| apps/desktop/src/lib/desktop-slash-registry.json | UP | Desktop is upstream-owned (D9). Not conflicted: it held the fork commands slice 1 rendered into it | Lacks fork commands until regenerated: `python scripts/dump_desktop_slash_registry.py` |
| contributors/emails/al3060388206@gmail.com | U | Same login on both sides; upstream adds a comment line | None |
| contributors/emails/pickett.austin@gmail.com | U | Same login on both sides; upstream adds a comment line | None |
| contributors/emails/pnascimento9596@gmail.com | U | Same login on both sides; upstream adds a comment line | None |
| locales/af.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/ar.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/de.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/en.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/es.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/fr.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/ga.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/hu.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/it.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/ja.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/ko.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/pt.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/ru.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/tr.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/uk.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/zh-hant.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| locales/zh.yaml | U | 3-way by key: 3,675 keys, 0 differ from the expected set, 0 keys changed on both sides, all 140 fork-only keys kept with their fork values | `gateway.fast` wording for ultrafast is now upstream's: both sides kept the key, only upstream changed it |
| tests/fixtures/provider_wire_snapshot.json | G | Recorded by a test. Merged provider by provider: 62 providers, none changed on both sides. The one hunk was upstream's `solstice`, which stays out by ruling | Shared request code changes in the lanes can change it; record it again and read the diff |
| uv.lock | UP | Lockfile, 7 hunks | Does not match the fork pins in pyproject.toml (browser-harness git pin, pydantic 2.14.3) until `uv lock` runs |
| website/package-lock.json | UP | Lockfile, 10 hunks | website/package.json is still open in lane 16; regenerate after it |
| website/static/api/model-catalog.json | UP | Generated file; the hunk is only its timestamp | Lacks fork entries until regenerated: `python scripts/build_model_catalog.py` |

## Considered and left for a lane

- Test files: I looked for conflicted test files where one side holds everything the other has. There is none; `tests/conftest.py` and `tests/tools/test_ssh_environment.py` have one such hunk each, next to hunks that need reading.
- `agent/reasoning_effort.py`: one hunk where the fork text contains upstream's. Not a test, so it stays with lane 17.
- `hermes_cli/observability/schemas/hermes.shared_metrics.v4.schema.json`: a list of toolset names. It must match `toolsets.py`, so both are in lane 01.
- `tests/fixtures/resolution_allowlist.json`: kept by hand. Lane 01.
- `.github/workflows/ci-review-comment.yml` and `plugins/model-providers/solstice/`: already ruled deleted, but they are not a pre-pass class. Lanes 18 and 01 record them.
- 79 Python files whose conflicts are only linter noise (see the brief). Not applied: that needs the operator's word.

No path is listed as deleted: git already deletes the desktop files upstream removed, and the merged desktop subtree had no extras.
