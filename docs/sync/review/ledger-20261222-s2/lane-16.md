# Lane 16 (build-docs-e2e), parity slice 2, card t_cad51c33

Ours 387f58d33da3, theirs 2bd378ed1b8d. Conflict fingerprint matched (24cfa78d683c...). 40 of 40 files resolved, none deleted, no extra edits.

## Files

- `hermes_cli/_launchers.py`: **union**. Fork `_in_kanban_workspace` (no PATH launcher into a reaped workspace) and upstream console-environment / `owns_user_path` helpers are separate functions; the call at `expose_cli` still withholds PATH exposure. Risk: none seen; Windows path not run.
- `hermes_cli/plugins_cmd_update.py`: **upstream + fork delta**. Upstream structure (`update_one`, scan gate, lock). Fork `_shell_quoted_source` put back in both pinned-plugin messages (2 calls, 1 def). Risk: low.
- `hermes_cli/update_cmd.py`: **both**. Fork import `hint_value` (3 uses) kept beside upstream's `get_hermes_home` import without its noqa. Risk: low.
- `hermes_constants_scratch.py`: **both, one added line of behaviour**. Upstream keeps entries a live or lineage process works in; fork reads cwds in a child process (`probe_cwds`) so a dead NFS mount cannot freeze the caller. Upstream now deletes nothing when the process check fails, but `probe_cwds` answers a dead child with `{}`, which read as "nobody inside". Added: `if mine and not cwds: raise`, which the existing caller turns into "nothing deleted this pass". Risk: a single pid that does not answer is still skipped, as before on the fork.
- `hermes_platform/host/facts.py`: **union**. Fork physical-core / load-denominator helpers and upstream ARM vendor parsing. `_windows_gpu_vendor_ids` is gone: upstream removed it, no user in the merged tree. Risk: low.
- `hermes_yaml.py`: **both**. Upstream YAMLError import, fork node-type import and `compose()`. Risk: low.
- `pm/environments.py`: **both (docstring)**. Only the `committed_venv` docstring conflicted. Fork `_checkout_venv` stays first in `selected_venv` and `committed_venv`; upstream payload-root change intact. Risk: low.
- `pm/network.py`: **both**. Fork HTTP 618 stays retryable; upstream `_MAX_RECOVERY_DELAY`, `_R2_HOSTS`. Risk: low.
- `scripts/run_tests.sh`: **union**. Fork variable list plus HERMES_TEST_FORKSERVER, HERMES_TEST_SSH_*, HERMES_TEST_DOCKER_IMAGE. Risk: low.
- `scripts/verify-bootstrap-version-stamp.py`: **both**. Fork utf-8/replace decoding, upstream `check=False`. Risk: none.
- `scripts/write_install_stamp.py`: **both**. Same as above. Risk: none.
- `tests/e2e/core/delivery/_cron_clock.py`: **fork body, upstream typing**. `store_jobs` reads merged runtime state (fork keeps it in a db). Risk: not run.
- `tests/e2e/core/providers/_native_helpers.py`: **union**. Two imports. Risk: not run.
- `tests/e2e/core/upgrade/_install_helpers.py`: **both**. `environ_snapshot()` + `check=False`. Risk: not run.
- `tests/e2e/core/upgrade/test_config_roundtrip_properties.py`: **upstream, fork duplicate dropped**. Both sides fixed "seed drew no null leaf". Upstream guarantees one whenever `null_leaves` is on, so the fork's `require_null` parameter and its one caller argument are gone; the asserting test stays. Fork env restore kept. Risk: the read-fault class now patches `utils.fast_safe_load`; needs lane 12's config.py to read through it.
- `tests/e2e/core/upgrade/test_upgrade_path.py`: **both**. `environ_snapshot()` + `check=False`. Risk: not run.
- `tests/e2e/core/windows/test_cron_scripts.py`: **both**. Upstream accepts exit 0 or 1 ("Ran now: failed."); fork timing and `merged_jobs` read kept. Risk: Windows only.
- `tests/e2e/core/windows_update/_machine.py`: **both**. Upstream `as_user`; fork `environ_snapshot()`, also applied to the one new upstream git call that iterated `os.environ`. Risk: Windows only.
- `tests/gateway/test_update_command.py`: **union**. Two imports. Risk: not run.
- `tests/hermes_cli/test_desktop_build_lock.py`: **upstream, one fork assertion kept**. Both sides stubbed the node toolchain for the same test and git kept both stubs, the later one silently winning. Upstream's stubs and `prepared == [root]` stay; the fork's "tsc missing" output assertion proves the build step failed. Risk: not run.
- `tests/hermes_cli/test_real_home_tripwire.py`: **union**. Two independent tests. Risk: not run.
- `tests/hermes_cli/test_update_zip_completion.py`: **both**. `.env`: upstream contract (placeholder, no copied secrets), matching the cleanly merged `backfill_profile_envs`. jobs.json: fork contract (compare `jobs`, the fork adds `updated_at`). Risk: not run.
- `tests/scripts/desktop_update/test_desktop_update_windows_timestamp.py`: **both**. Fork 300 s timeout, upstream `check=False`. Risk: Windows only.
- `tests/scripts/install/test_install_sh_shell_path.py`: **upstream**. Upstream fixed the same HOME reset with `_LOGIN_FILES`, same file order as the fork version. Risk: low.
- `tests/scripts/test_fresh_source_install.py`: **union**. Copies `hermes_dir_acl.py` (upstream) and `hermes_test_context.py` (fork). Risk: not run (network).
- `tests/test_hermes_logging.py`: **union**. One fork test, three upstream tests. Risk: not run.
- `utils.py`: **fork split, upstream typing**. Fork split `_roundtrip_merge_state` out so `roundtrip_yaml_render` shares it; upstream changed only annotations here. The four nested merge helpers now sit in `_roundtrip_merge_state`. Risk: low.
- `website/docs/user-guide/features/hooks.md`: **one row each**. Blocked row upstream, spawned row fork (dispatch lock handed back). Risk: the blocked-row wording needs lane 19 to keep the commit-first order.
- `website/docs/user-guide/features/skills.md`: **union**. Two sections. Risk: none.
- `website/package.json`: **upstream versions + fork qs**. nanoid 3.3.20, dompurify 3.4.17, katex, mermaid from upstream; fork `qs` 6.16.0 override kept. Risk: website lockfile regenerated at assembly.
- `cli-config.yaml.example`: **union**. Fork announce/fallback block, upstream worktree sweep block, upstream `prefetch_spill_enabled: false`. Risk: documents `archive_dirty: true`; see OPERATOR-DECISION 1.
- `pyproject.toml`: **both**. Fork pydantic 2.14.3 (newer than upstream's 2.14.1), browser-harness git pin and test-only pyyaml kept; upstream dev-tool versions taken. Risk: see lock check below.
- `tests/e2e/core/delivery/test_cron_virtual_clock_soak.py`: **upstream model + fork slack**. Upstream: a run-now before the slot is an extra fire. Fork: a tick fire re-arms half a tick early. `manual()` takes `scheduled`, and a trigger consumed by the tick passes True. Risk: needs lane 22 to keep both behaviours in cron/jobs.py; not run.
- `tests/pm/test_download_mirrors.py`: **union**. Cases 503, 618, 521, dns, tls, disk, pause. Risk: run, passed.
- `website/docs/reference/cli-commands.md`: **both**. Fork `service_tier_served` and `--board` wording, upstream `--project`; `web_extract` leaves the auxiliary list as upstream did. Risk: none.
- `website/docs/user-guide/features/built-in-plugins.md`: **both**. Fork kanban-home-cards kept, bundled Langfuse removed (R3). Risk: none.
- `website/docs/reference/slash-commands.md`: **both**. Fork /queue run, /branch --fresh, --reasoning note; upstream /discard, /pause, /model reset, shared-queue text. Risk: see FOLLOWUP on /queue move.
- `website/docs/user-guide/features/delegation.md`: **fork rule, upstream wording**. On the fork a gateway `/stop` ends the turn, not background children; upstream says it ends them. Fork rule kept. Upstream viewer paragraphs, Desktop section and the removal of `start_chat` taken. Risk: depends on the lanes that own /stop keeping the fork rule.
- `tests/conftest.py`: **both**. Fork Claude-credential guard (file and keychain, both modules), placement-root fixture and open-file-limit docstring; upstream scratch-prune fixture and import form. 65 fork-only and 14 upstream-only names all present. Risk: cannot be imported until other lanes land.
- `scripts/run_tests_parallel.py`: **upstream structure + fork features**. See the section below. Risk: see below.

## scripts/run_tests_parallel.py

- Upstream `start_pytest` (fresh process or fork server) replaces the inline launch. Fork junit and basetemp arguments are passed through it, and a failed launch still removes the temp root.
- New function `_wait_forked_with_progress`: a fork-server child has no stdout pipe and no `wait()`, so the fork's idle-hang detector would have crashed on it, and upstream's CI turns the fork server on. It watches the output file grow instead.
- Upstream failure buckets replace the inline report. The fork's two verdicts are now buckets: `timed_out` (first) and `unknown` (non-zero exit with no evidence of an empty collection).
- The exit code still goes through the fork no-op guard and result file; `--fail-on-skip` is one more reason to fail.
- The isolated retry also corrects upstream's new error, skip and crash counters.
- Wall-timeout text is now "Ns exceeded; process tree SIGKILL'd at the absolute ceiling, while still progressing" (upstream asserts the first half). PYTEST_DEBUG_TEMPROOT equals TMPDIR, as upstream's test requires.

## Registry features

- Row 74 (/model effort word): matched this lane only through the glob `hermes_constants_*.py`. `hermes_constants_scratch.py` holds no code of that feature, so nothing here could drop it.

## Lint normalising (R4)

No file was merged through the normalising recipe. After resolving, `ruff 0.15.22 check --fix` (safe fixes, upstream ruff.toml) ran on this lane's Python files: unused noqa comments, one `return None`, one constant `getattr`, one quoted annotation. In `scripts/run_tests_parallel.py` the fork's `List/Tuple/Dict` annotations became builtins. The name comparison below was run on the final files, and they compile.

## What pyproject.toml loses to ruff.toml

ruff ignores `[tool.ruff]` when ruff.toml exists. The section is left in place as the record. The fork loses:
- rule `PLW1514` (open() without an encoding) and `preview = true`, which that rule needs. The other fork rules (ASYNC210, 220, 221, 251, TID251) are in upstream's list, with the same banned `pm` imports.
- `extend-exclude = ["docs/"]`.
- ignores for `tests/**`: ASYNC210, ASYNC220, ASYNC221, ASYNC251, TID251 (upstream exempts only `tests/pm/**`, TID251 only).
- ignores for old blocking calls: gateway/run.py, gateway/run_shutdown.py, gateway/slash_commands.py (ASYNC220); hermes_cli/web_routers/profiles.py and plugins/platforms/whatsapp/adapter.py (ASYNC220, ASYNC221); plugins/platforms/photon/adapter.py (ASYNC220).
- PLW1514 ignores for tests, skills, optional-skills, plugins, the four vendored `hermes_cli/fleet_placement` files and `.github/router-core/lib/lint_scope.py`. Those five vendored files are pinned by hash and must not be auto-fixed: they need a full exclude under upstream's wider list.

## Follow-ups

FOLLOWUP: tests/test_run_tests_parallel_timeout_verdict.py needs line 280 changed from `assert "where no tests ran" in proc.stdout` to `assert "FAILED AT IMPORT/COLLECTION" in proc.stdout`: upstream gives import errors their own verdict and upstream's own test asserts the old text is absent. Red until then. The file merged cleanly and no lane owns it.
FOLLOWUP: .github/workflows/tests.yml must keep the fork matrix wiring (arm, blacksmith, last-n, per-slice runs-on, ptb selector): 8 workflow-contract tests in tests/test_run_tests_parallel_*.py read it and are red while it holds markers. Upstream sets HERMES_TEST_FORKSERVER=1 there; the merged runner supports it.
FOLLOWUP: scripts/run_tests_launch.py: the runner reads the private `_ForkedPytest._out` path to detect a silent hang under the fork server. If upstream renames it, `_wait_forked_with_progress` breaks. A public attribute would be cleaner.
FOLLOWUP: cron/jobs.py (lane 22) must keep BOTH the fork half-tick re-arm (`_next_interval_slot`) and upstream extra fires (`cron/extra_fire.py`); the merged soak test models both.
FOLLOWUP: hermes_cli/config.py (lane 12): test_config_roundtrip_properties.py injects read faults at `utils.fast_safe_load`; config reads must go through it.
FOLLOWUP: website/docs/reference/slash-commands.md says `/queue move` is refused for prompts the gateway holds (upstream) and works on every platform (fork). Whoever resolves the queue handler should trim the sentence that ends up false.
FOLLOWUP: ruff.toml: the assembler must restore what pyproject.toml loses (list below).
FOLLOWUP: uv.lock: regenerate with the pinned uv 0.13.5. uv 0.13.0 fails on upstream's own pyproject too (sherpa-onnx-core has no android wheel).

## Operator decisions

OPERATOR-DECISION: 1. worktrees.archive_dirty (key owned by another lane; this lane only carries the example text). Fork today: the stale-worktree sweep never removes a dirty or unpushed tree. Upstream: true, idle dirty or unpushed trees are archived to refs/hermes/archive and removed, archives deleted after 30 days. It touches kanban worker trees. If the fork keeps the old behaviour, the example comment should say so.
OPERATOR-DECISION: 2. [tool.uv] exclude-newer in pyproject.toml. Fork and base: 14 days with per-package exemptions. Upstream: 3 days, only certifi exempt, applied when the lock is made and not on installs. Taken as upstream has it, because the old exemption list no longer matches the pins. It shortens the wait before a new release can enter the lock.

## Checks

- Conflict markers (all four tokens) in the 40 files: 0.
- Python compiles; `bash -n scripts/run_tests.sh` ok; pyproject.toml, website/package.json and cli-config.yaml.example parse.
- ruff F821 (undefined name) and F823: 0.
- Function, class and module-name comparison against both sides, 30 Python files: no duplicate definition introduced. Missing names, all explained: `_windows_gpu_vendor_ids` (upstream removed), module constant `UTC` in the soak test (upstream imports it), four nested helpers in utils.py (moved with the fork split).
- Docs and example config, line comparison: every line only one side added is present, except the rows merged into one.
- Lock check in a scratch directory with uv 0.13.5, starting from upstream's uv.lock: 356 packages resolved. Differences from upstream: browser-harness (git pin), pydantic 2.14.3, pydantic-core 2.50.4.
- No clean-merged file is owed a read: `extra_edits` and `moved_functions` are empty.

### Tests run

Python 3.14.8, in the staged tree, with `--noconftest` because conftest imports files that still hold markers.
- Runner tests (tests/test_run_tests_parallel_*.py, tests/scripts/test_run_tests_parallel*.py): first run 299 passed, 11 failed. Two were mine and are fixed; the re-run of the affected files gave 67 passed, 1 failed. Remaining: 8 that read the unresolved tests.yml and 1 that pins the replaced import-error text (both in follow-ups).
- A silent hang with a 4 s idle limit, fork server off and on: both cut and reported "HUNG: no test progress for 4s", exit 1.
- tests/pm/test_download_mirrors.py and tests/test_proc_cwd.py: 15 passed.
- tests/test_scratch_*.py: 37 passed, 3 failed, 1 error. The failures import tools/process_registry.py or hermes_cli/config.py, which hold markers; the error is the missing conftest fixture `scratch_prune_spawns`. Re-run them at assembly.
- Scratch prune with a dead cwd probe: 0 removed, entry kept. With a working probe: 1 removed.
- Every other test file in this lane: not run.
