---
name: verify
description: "Use when proving a hermes-agent change end to end: one real turn through every entrypoint against a fake model."
---

# Verify a hermes-agent change

The real path is one agent turn through a real process: client, gateway daemon, agent loop, tool call, reply. The
parity suite does that for each entrypoint (`-z`, `chat -q`, ACP, cron, gateway, RPC) in a throwaway home against a
local fake model. It costs nothing and needs no keys.

## Run

The checkout must be outside `/Volumes/fleet-scratch` and `~/.hermes/kanban/workspaces`: the gateway refuses to start
from either, and four of the eight entrypoints then fail with `Refusing to start the gateway`.
On a fleet pool host put the checkout in `/srv/ci/scratch/<card id>/`. Never put it in `~/.hermes-worker` or `~/.hermes`:
those hold live state, and a watch pages on every file a run writes there.

```bash
D=$(mktemp -d "$(dirname "$PWD")/hermes-verify.XXXXXX"); mkdir "$D/home" "$D/tmp"
env -i HOME="$D/home" USER="$USER" LANG=C.UTF-8 TMPDIR="$D/tmp" PATH=/usr/local/bin:/usr/bin:/bin \
  HERMES_HOME="$D/home/.hermes" \
  scripts/run_tests.sh tests/e2e/core/parity/test_entrypoint_parity.py; echo "rc=$?"
```

The run uses the account's tool store when that holds this checkout's pins, and otherwise downloads the tools into
`$D`; do not name a `HERMES_RUNTIME_DIR` of its own, that forces the 1.6 GB download. `env -i` matters: variables
left by `source ./activate` or a wrapped `hermes` select another environment.

If the suite does not reach your change, run the directory under `tests/e2e/core/` that does with the same command
(`providers/`, `compaction/`, `cli_tmux/`, `mcp_plugins/`, `kanban/`), or add a case there.
The Discord and Telegram tests in `platforms/` skip or fail without the `messaging` extra: after the same `env -i ...` variables, run
`bash -c 'source ./activate --test-extras all,messaging && scripts/run_tests.sh tests/e2e/core/platforms/<file>'`.

Driving the agent by hand against your own fake model instead: set `HERMES_ONLY_MODEL_ENDPOINT=127.0.0.1:<port>` and
`HERMES_MODEL_TEST_RIG=1` in the rig's environment first, before any gateway for that home is running. Without them one
wrong path in the fake's URL sends the run down the profile's `fallback_providers` to a paid model.

## Pass

`8 tests passed, 0 failed` and `rc=0`. For a fix, the case that covers it fails at the base commit.

## Restore

`rm -rf -- "$D"`. If you interrupted the run, first check that no process still names it: `pgrep -af "$D"`.

## Deeper procedures (maintainer skills, not shipped here)

- A real model in a scratch home: `scratch-home-live-model-e2e`
- Behaviour visible in Discord or Telegram: `puppet-lane`
