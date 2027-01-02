# hermes_parity operator guide

`hermes_parity` is an internal stdlib-only CLI for upstream/fork parity merges.
Run it from a Hermes checkout with remotes named `fork` and `origin`.

## Fork-delta acknowledgements

When stage 4 hard-fails on a fork-only file that upstream intentionally
deleted/renamed (reviewed, not an accident), clear it first-class instead of
reaching for `finish --force`:

```
python -m hermes_parity ack --reason "upstream removed X; fork copy superseded" path/to/file.py
```

Acks persist in `.parity-state.json` (`forkdelta_acks`: path + reason +
timestamp) and show in the gate detail as "acknowledged".

## Lifecycle

1. `python -m hermes_parity status --fail-behind 25`
2. `python -m hermes_parity start`
3. Resolve conflicts in the created worktree, preserving fork features listed in
   `docs/sync/fork-features.json`.
4. `python -m hermes_parity gates --worktree <worktree> --resume`
5. Classify reds with `python -m hermes_parity bisect --from-file failures.txt`
6. `python -m hermes_parity finish --worktree <worktree>`
7. A human lands the PR with a merge commit.

## canary-lane and parity-pr-check (the parity-merge gate)

`python -m scripts.hermes_parity canary-lane --ptb-python <python with python-telegram-bot> [--json <file>]`
runs every test id of `docs/sync/fork-features.json` and of the lane manifests
(`docs/sync/review/canary-lanes-*/lane-*.json`) and reads each item's outcome.
Passed or strict-xfailed = covered. Failed, or a non-strict xfail = RED. Not
collected = RED ("repoint or record coverage_gap"). Skipped = RED unless
`docs/sync/fork-canary-skip-allow.txt` names that exact test with a known platform
and a reason. An input that names no test is RED too: an empty or unreadable
registry or lane manifest, a row without ids, or a lane manifest that is missing
from the tree or from `docs/sync/fork-canary-manifests.txt`. Every new lane manifest
needs its own line there, in the same change: the `canary scope` job fails the pull
request that forgets it.
An item that failed or errored runs once more, alone with the other red items of its
process, in a fresh one. Red again = RED. A pass = `canary-lane: FLAKE <id>`, not a
RED: the job stays green, so the main-red watchers report nothing. The flakes, with
both outcomes, are in the `flakes` list of the JSON record, which CI prints in the
run summary of each `fork canaries` job. An id that is a FLAKE in every run is a test
to fix. Skipped, uncollected and crashed ids are never rerun, and neither is the
Studio step below.
Two shapes: the files of `tests/fork_canaries` share a pytest process
(`--group dir`: a canary that only passes or fails beside its neighbours shows up
there), every other id one process per file (`--group files`). CI splits both with
`--part K/N`, so there a canary meets the neighbours of its own part only; without
`--part` the whole directory is one process. Both splits are balanced by
`docs/sync/fork-canary-slow-files.txt`; each `dir` job prints its 25 slowest tests.
Files that need a real python-telegram-bot run under `--ptb-python` (`--group ptb`
when the current interpreter has it). The last lines are a JSON record and
GREEN/RED; exit 1 on RED.

Where each registered id runs, by the platform word of its line in the skip list:

| Platform | Runs | When |
|---|---|---|
| none (no line) | Linux CI, `fork-canary-lane.yml` | every pull request and push to `main`, `sync/**`, `parity/**` |
| `sqlite-wal` | Linux CI (its Python has a safe SQLite) | the same |
| `macos` | the Mac Studio's deploy gate, hermes-home `fleet/continuity-regression.sh` | every deploy and every night |
| `fleet-host` | the same Studio step, with files of hermes-home and the fleet skills | every deploy and every night |
| `windows` | nowhere: no fleet gateway runs on Windows | never |
| `load-dependent` | Linux CI when the runner is quiet; not a canary, on its way out of the registry | sometimes |

The Studio step is `canary-lane --only-platform macos --only-platform fleet-host
--home-checkout <hermes-home repository>`. It runs exactly those entries under a
throwaway `HOME`, reads hermes-home from its commits (the vendored files at the commit
`VENDORED.json` pins), and a skip there is RED. A package or tool the Linux runner can
have is installed in the workflow, never listed.

With `--changed-from`/`--changed-file-list` it prints `not affected` and exits 0
when the change touches no registry input, canary, registered test file or
registered `paths` glob.

`python -m scripts.hermes_parity parity-pr-check --base <fork main sha> --upstream <upstream ref>`
is for a sync PR (`parity-classify` decides: `sync/upstream-*` / `parity-merge-*`
heads, titles that open with the merge such as "merge: parity sync", > 1,000
commits). Every commit the branch itself authored whose subject says fix/restore/regress and that changes
code outside `tests/` must touch a test file a registry entry names at the head,
or carry `Canary-Exempt: <reason>` (printed, never silent). Both run in
`.github/workflows/fork-canary-lane.yml`, on every pull request and on pushes to
`main`, `sync/**` and `parity/**` (on `main` one run at a time: a newer push replaces the
waiting run, and the next run tests the replaced commits with its own). A red fails the check on a sync PR and on a
push to a sync branch (told by its name), on a push to `main` (so the main-red
watchers see it), or when the classifier itself fails, and is advisory (a warning
on a green check) anywhere else. The repository variable `FORK_CANARY_GATE`
overrides that: `required` blocks everywhere, `advisory-all` is the kill switch
that makes sync PRs and `main` advisory too.

## status

Fetches `origin` and `fork`, then prints branch, fork/upstream ahead-behind
counts, merge-base, unmerged entry counts, marker counts, and conflict buckets.
`--fail-behind N` exits 2 when `fork/main` is behind `origin/main` by at least
`N` commits.

## start

Creates a new worktree under `~/.hermes/worktrees` by default from `fork/main`,
freezes the upstream target SHA, runs `git merge --no-commit --no-ff`, writes the
spec-shaped `.parity-state.json`, and emits
`docs/sync/review/conflict-buckets.md`. Rollback SHAs live only in the state
file.

## gates

Runs the stage ladder and appends JSONL records to `<worktree>/gates.jsonl`:
markers, imports, traps, manifest+forkdelta, tests, linuxonly. Each stage also
persists `{ok, at, tree_sha}` into `.parity-state.json`.

Use `--stage NAME` to run one stage, `--fast` for stages 1-4, `--resume` to skip
stages already green at the current tree SHA, and `--strict` to make trap
findings a hard failure. Every stage table includes its repro command. CI-owned
reminders list gitleaks, contributor-check, config-migration dry-run, and
desktop `tsc`; gitleaks shows the pinned workflow version when it can be parsed.

## bisect

Runs each pytest node against the merge worktree and an auto-managed cached
baseline worktree at `~/.hermes/worktrees/parity-baseline`, pinned to
`fork_main_at_start` from `.parity-state.json`. `--baseline` and `--merge`
override the defaults.

Accepts node ids as arguments or from `--from-file PATH`; `--from-file -` reads
stdin. `--jobs N` is capped at half the local CPU count. Classifications are:
`MERGE REGRESSION`, `INHERITED/FLAKY`, `UPSTREAM TEST`, `ORDER-POLLUTION`, and
`FLAKY` for regressions that pass on the required re-run.

## finish

Refuses if `fork/main` moved since `start`, unless the operator first merges
`fork/main` into the sync branch. Re-verifies gates, requires an in-progress
merge or staged merge changes, creates the merge commit, pushes
`git push <remote> <branch>`, writes a PR body file into
`docs/sync/review/parity-pr-body.md`, and prints a `gh pr create --body-file`
command. `--force` requires `--force-reason`, still runs gates, and still prints
reds.

## clean

Removes a parity worktree under the configured worktree root. The command prints
the rollback shape before removal.

## Landing Rules

Use `git merge --merge`; never squash parity merges. If the branch is behind,
merge `fork/main`; never rebase. Preserve contributor authorship and merge
history.

## Manifest Rule

Every postmortem that identifies a fork-only production behavior gets a
`docs/sync/fork-features.json` entry with feature, collecting pytest node IDs,
repo-relative path globs, and why the behavior matters.
