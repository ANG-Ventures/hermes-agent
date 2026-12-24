# Resolution ledger: parity slice 1, lane 00 (pre-pass)

Ours 05fb9c9f1457c9f22a85a08d72da352eb427362e, theirs 818c13be1dc4fd28987e1e881a9408224afd4535. Lane workers write to `docs/sync/review/ledger-20261222-s1/lane-NN.md`, not here.

Choice: UP = upstream copy, U = union of both sides.

| File | Choice | Why | Residual risk |
|---|---|---|---|
| apps/desktop/e2e/core/lineage-compaction-prompt.spec.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 2d966948b0 parity: upstream sync 2026-10-01 (NousResearch 612d8e44 into fork) — MERGE COMMIT, never  |
| apps/desktop/e2e/core/lineage-rotation.spec.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 2d966948b0 parity: upstream sync 2026-10-01 (NousResearch 612d8e44 into fork) — MERGE COMMIT, never  |
| apps/desktop/electron/desktop-profile.test.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 35edb3cea3 desktop: remote mode never seeds the active profile from a local gateway; drop a profile  |
| apps/desktop/electron/main.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 35edb3cea3 desktop: remote mode never seeds the active profile from a local gateway; drop a profile  |
| apps/desktop/electron/profile-migration.test.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 35edb3cea3 desktop: remote mode never seeds the active profile from a local gateway; drop a profile  |
| apps/desktop/electron/profile-migration.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 35edb3cea3 desktop: remote mode never seeds the active profile from a local gateway; drop a profile  |
| apps/desktop/electron/window-connection-route.test.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 35edb3cea3 desktop: remote mode never seeds the active profile from a local gateway; drop a profile  |
| apps/desktop/electron/window-connection-route.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 35edb3cea3 desktop: remote mode never seeds the active profile from a local gateway; drop a profile  |
| apps/desktop/src/app/settings/constants.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 40a190c0ba feat(compression): compression.per_model_builtins knob, universal threshold by default (# |
| apps/desktop/src/components/desktop-install-overlay.test.tsx | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 84f1cbb2fc fix(desktop): dismissed failed install cannot be resurrected by the late initial snapshot |
| apps/desktop/src/components/desktop-install-overlay.tsx | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 84f1cbb2fc fix(desktop): dismissed failed install cannot be resurrected by the late initial snapshot |
| apps/desktop/src/lib/desktop-slash-registry.json | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 7190e624ad Remove fork-fan slash command; retain delegation attribution (#96). Regenerate at assembly |
| apps/desktop/src/plugins/hermes-bots/group-round-prompt.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: 5c41a2e103 agent: route-note ingest relabel + per-adapter wire acceptance (RN-2, t_2cf37b36) (#2459) |
| apps/desktop/src/plugins/kanban/api.default-notify.test.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/desktop/src/plugins/kanban/api.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/desktop/src/plugins/kanban/board-switcher-placement.test.tsx | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/desktop/src/plugins/kanban/board-switcher.test.tsx | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/desktop/src/plugins/kanban/board-switcher.tsx | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/desktop/src/plugins/kanban/board.tsx | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/desktop/src/plugins/kanban/types.ts | UP | Desktop is upstream-owned (D9) | Fork delta dropped; last fork commit: e34b8e77b6 S7 C1b: delete the three global board pointers + D4 test (t_a0462737) (#2241) |
| apps/shared/src/gateway-contract.generated.ts | UP | Generated file | Lacks fork entries until regenerated: `python scripts/gen_gateway_contracts.py` |
| apps/shared/src/gateway-contract.openrpc.json | UP | Generated file | Lacks fork entries until regenerated: `python scripts/gen_gateway_contracts.py` |
| contributors/emails/drexux0@gmail.com | U | Same login on both sides; upstream adds a comment line | None |
| contributors/emails/prathamesh290504@gmail.com | U | Same login on both sides; upstream adds a comment line | None |
| contributors/emails/theoldwizard123@pm.me | U | Same login on both sides; upstream adds a comment line | None |
| contributors/emails/yo@soymarketing.org | U | Same login on both sides; upstream adds a comment line | None |
| locales/af.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/ar.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/de.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/en.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/es.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/fr.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/ga.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/hu.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/it.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/ja.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/ko.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/pt.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/ru.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/tr.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/uk.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/zh-hant.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| locales/zh.yaml | U | 3-way by key: 3,577 keys, 0 differ from the expected set. Upstream-deleted tips t378 to t380 dropped, fork-only tip t381 kept as t378 | A later slice may add its own t378 |
| tests/agent/test_context_compressor.py | U | The only hunk was one blank line; all 156 expected tests present, no duplicates, compiles | None known; not run |
| website/static/api/model-catalog.json | UP | Generated file | Lacks fork entries until regenerated: `python scripts/build_model_catalog.py` |

## Considered and left for a lane

- `tests/agent/test_memory_user_id.py`, `tests/tools/test_spawn_site_child_env.py`: the fork text is a superset, but only because upstream deleted tests whose subject is gone. Lane 01.
- `tests/fixtures/resolution_allowlist.json`: hand-kept, not generated. Lane 09.
- `uv.lock`, `pm/lock.json`: not conflicted, so not touched. Checked at assembly.
- `apps/desktop/src/plugins/kanban/*`: taken from upstream per D9, but the fork had removed the global board pointers from it together with server code (#2241). Upstream desktop code may call board endpoints the fork no longer has. Lane 04 and the verification lane should check the server side.

No path is listed as deleted: git already deletes the desktop files upstream removed, and the merged subtree had no other extras.
