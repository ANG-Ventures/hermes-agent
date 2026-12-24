---
title: "1Password — Fleet service-token op CLI secret reads, writes, injection"
sidebar_label: "1Password"
description: "Fleet service-token op CLI secret reads, writes, injection"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# 1Password

Fleet service-token op CLI secret reads, writes, injection.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/security/1password` |
| Path | `optional-skills/security/1password` |
| Version | `1.2.0` |
| Author | arceus77-7, enhanced by Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `security`, `secrets`, `1password`, `op`, `cli` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# 1Password CLI

Use this skill when the user wants secrets managed through 1Password instead of plaintext env vars or files.

Fleet default: use the service-account token. Do not use desktop auth, `op signin`, `op account add`, or tmux auth flows on Hermes/Forge/Bastion/Skynet unless the user explicitly says this is a non-fleet/manual 1Password setup.

## Requirements

- 1Password account
- 1Password CLI (`op`) installed
- Service account token (`OP_SERVICE_ACCOUNT_TOKEN`) for fleet/headless use
- Desktop app integration only for explicit non-fleet/manual setup
- `tmux` only for explicit desktop app flow, never for normal fleet service-account use

Commands the model runs (terminal, `execute_code`, MCP servers) do not inherit 1Password credentials:
not `OP_SERVICE_ACCOUNT_TOKEN`, not the Connect settings (`OP_CONNECT_HOST`, `OP_CONNECT_TOKEN`) and not
the `op signin` session variables (`OP_SESSION`, `OP_SESSION_<account>`), even when they are in `.env`,
the environment Hermes was started from, or `terminal.env_passthrough`. Pass the service-account token inline on
each `op` command, read from the token file, as in the examples below. Hermes' own 1Password lookups (`op://`
references for its provider keys, `hermes secrets onepassword setup`) keep them.

## When to Use

- Install or configure 1Password CLI
- Verify service-account auth with `op whoami`
- Read secret references like `op://Vault/Item/field`
- Inject secrets into config/templates using `op inject`
- Run commands with secret env vars via `op run`

## Authentication Methods

### Service Account (fleet default)

Use the fleet service-account token via `OP_SERVICE_ACCOUNT_TOKEN`. The fleet keeps it at `/Users/alexgierczyk/.openclaw/.op-service-token` on Mac Studio with sandboxed agent homes; read it from that file inline, as below, because a token in the environment or in `.env` does not reach the Hermes terminal.
A copy in `${HERMES_HOME:-~/.hermes}/.env` (the skill will prompt for this on first load) lets Hermes resolve `op://` references for its own provider keys at startup (`hermes secrets onepassword setup`).
No desktop app needed. Supports `op read`, `op item get|create|edit`, `op inject`, and `op run`.

```bash
TOKEN_FILE="${OP_SERVICE_ACCOUNT_TOKEN_FILE:-$HOME/.openclaw/.op-service-token}"
[[ -f "$TOKEN_FILE" ]] || TOKEN_FILE="/Users/alexgierczyk/.openclaw/.op-service-token"
OP_SERVICE_ACCOUNT_TOKEN="$(cat "$TOKEN_FILE")" gtimeout 15 op whoami
```

### Desktop App Integration (non-fleet/manual only)

1. Enable in 1Password desktop app: Settings → Developer → Integrate with 1Password CLI
2. Ensure app is unlocked
3. Run `op signin` and approve the prompt in the app; it asks again once that approval expires

### Connect Server (self-hosted; your own shell)

Like the service-account token, the Connect settings are not inherited by the Hermes terminal. Set them
in your own shell, outside Hermes:

```bash
export OP_CONNECT_HOST="http://localhost:8080"
export OP_CONNECT_TOKEN="your-connect-token"
```

## Setup

1. Install CLI:

```bash
# macOS
brew install 1password-cli

# Linux (official package/install docs)
# See references/get-started.md for distro-specific links.

# Windows (winget)
winget install AgileBits.1Password.CLI
```

2. Verify:

```bash
op --version
```

3. Choose an auth method above and configure it.

## Hermes Execution Pattern

Hermes terminal commands are non-interactive by default. For fleet use, export `OP_SERVICE_ACCOUNT_TOKEN` inline and wrap networked `op` calls with `gtimeout 15` on macOS or `timeout 15` on Linux.

The tmux desktop-auth flow below is only for explicit non-fleet/manual setups. It is not needed when using `OP_SERVICE_ACCOUNT_TOKEN`.
Session variables from an `op signin` run before Hermes started, a service-account token and
the Connect settings are never inherited here (see Requirements). Sign in inside the tmux session.

```bash
SOCKET_DIR="${TMPDIR:-${HERMES_HOME:-$HOME/.hermes}/cache/scratch}/hermes-tmux-sockets"
mkdir -p "$SOCKET_DIR"
SOCKET="$SOCKET_DIR/hermes-op.sock"
SESSION="op-auth-$(date +%Y%m%d-%H%M%S)"

tmux -S "$SOCKET" new -d -s "$SESSION" -n shell

# Sign in (approve in desktop app when prompted)
tmux -S "$SOCKET" send-keys -t "$SESSION":0.0 -- "eval \"\$(op signin --account my.1password.com)\"" Enter

# Verify auth
tmux -S "$SOCKET" send-keys -t "$SESSION":0.0 -- "op whoami" Enter

# Example read
tmux -S "$SOCKET" send-keys -t "$SESSION":0.0 -- "op read 'op://Private/Npmjs/one-time password?attribute=otp'" Enter

# Capture output when needed
tmux -S "$SOCKET" capture-pane -p -J -t "$SESSION":0.0 -S -200

# Cleanup
tmux -S "$SOCKET" kill-session -t "$SESSION"
```

## Common Operations

### Read a secret

```bash
TOKEN_FILE="${OP_SERVICE_ACCOUNT_TOKEN_FILE:-$HOME/.openclaw/.op-service-token}"
[[ -f "$TOKEN_FILE" ]] || TOKEN_FILE="/Users/alexgierczyk/.openclaw/.op-service-token"
OP_SERVICE_ACCOUNT_TOKEN="$(cat "$TOKEN_FILE")" gtimeout 15 op read "op://app-prod/db/password"
```

### Get OTP

```bash
op read "op://app-prod/npm/one-time password?attribute=otp"
```

### Inject into template

```bash
TOKEN_FILE="${OP_SERVICE_ACCOUNT_TOKEN_FILE:-$HOME/.openclaw/.op-service-token}"
[[ -f "$TOKEN_FILE" ]] || TOKEN_FILE="/Users/alexgierczyk/.openclaw/.op-service-token"
OP_SERVICE_ACCOUNT_TOKEN="$(cat "$TOKEN_FILE")" \
  gtimeout 15 sh -c 'echo "db_password: {{ op://app-prod/db/password }}" | op inject'
```

### Run a command with secret env var

```bash
export DB_PASSWORD="op://app-prod/db/password"  # example op:// reference, resolved by `op run`
op run -- sh -c '[ -n "$DB_PASSWORD" ] && echo "DB_PASSWORD is set" || echo "DB_PASSWORD missing"'
```

## Guardrails

- Never print raw secrets back to user unless they explicitly request the value.
- Never print `OP_SERVICE_ACCOUNT_TOKEN`; redact command output if it may contain it.
- Prefer `op run` / `op inject` instead of writing secrets into files.
- If `op` hangs, inspect and clean stale CLI state before declaring the token bad: `ps -ef | grep '[ /]op '`, kill stale `op`/`op daemon` processes if needed, and remove `~/.config/op/op-daemon.sock`.
- Validate with `op whoami` using `OP_SERVICE_ACCOUNT_TOKEN`. Do not infer token validity from random 1Password HTTP endpoints; many return 401/403/HTML for valid service-account tokens.
- Interactive `op signin`, desktop app integration, `op account add`, and tmux auth flows are for non-fleet/manual setups only.
- In the desktop app flow, if a command fails with "account is not signed in", run `op signin` again in the same tmux session.

## CI / Headless note

For non-interactive use outside Hermes, authenticate with `OP_SERVICE_ACCOUNT_TOKEN` or a Connect server and
avoid interactive `op signin`. Service accounts require CLI v2.18.0+. The Hermes terminal inherits neither: pass the token inline as above.

## References

- `references/get-started.md`
- `references/cli-examples.md`
- https://developer.1password.com/docs/cli/
- https://developer.1password.com/docs/service-accounts/
