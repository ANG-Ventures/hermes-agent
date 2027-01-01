# Secrets

Hermes can pull API keys from external secret managers at process startup instead of storing them in `~/.hermes/.env`. The bootstrap token for the secret manager lives in `.env`; every other provider key (OpenAI, Anthropic, OpenRouter, etc.) can stay in the manager and rotate centrally.

Supported:

- [Bitwarden Secrets Manager](./bitwarden) — `bws` CLI, lazy-installed, free tier works.
- [1Password](./onepassword) — `op://` references via the official `op` CLI; service-account or desktop session auth.
- [Command helper](./command) — any CLI vault (`keepassxc-cli`, `secret-tool`, `pass`, custom scripts) via a user-configured helper that prints `KEY=VALUE` lines.

## Multiple sources at once

You can enable more than one secret source at the same time — for example a team Bitwarden project alongside a personal vault plugin. Sources compose per env var with a deterministic precedence ladder:

1. **Your `.env` / shell wins by default.** A source only replaces a pre-existing value when its own `override_existing: true` is set (Bitwarden defaults to true so central rotation works).
2. **Mapped sources beat bulk sources.** A source where you explicitly bind env vars to references (an `env:` map) outranks a source that injects a whole project of secrets implicitly, regardless of ordering.
3. **First source wins.** Within the same shape, the order of the optional `secrets.sources` list (or registration order) decides. Later claims on an already-claimed var are skipped — with a startup warning, never silently.

`override_existing` never lets one source overwrite a var another source already claimed, and no source can ever overwrite another source's bootstrap token (e.g. `BWS_ACCESS_TOKEN`).

```yaml
secrets:
  sources: [bitwarden]     # optional explicit ordering
  bitwarden:
    enabled: true
    project_id: "..."
```

Every credential injected by a source is labelled with its origin — setup flows and `hermes model` show `(from Bitwarden)` next to detected keys so you always know where a value came from.

## Agents and shared vaults [#profiles-and-shared-vaults]

Two orchestrator-level knobs make one shared vault safe across [agents](../profiles):

- **`secrets.preserve_existing`** — a list of env var names whose existing `.env` / shell value always wins, even against a source with `override_existing: true`. Use it for per-agent platform secrets (e.g. `FEISHU_APP_SECRET`) that intentionally differ across agents while everything else rotates centrally:

  ```yaml
  secrets:
    preserve_existing: [FEISHU_APP_SECRET, TELEGRAM_BOT_TOKEN]
  ```

- **Agent aliasing** (on by default, `secrets.profile_alias: false` to disable) — when Hermes runs under a named agent, a vault secret named `FOO_<PROFILE>` (credential-shaped suffixes only: `*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*_KEY`, `*_PASSWORD`) also hydrates the canonical `FOO`. Store `TELEGRAM_BOT_TOKEN_MILLA` in the shared project and the `milla` agent's adapters — which read the fixed name `TELEGRAM_BOT_TOKEN` — get the right value automatically. A var the vault supplies directly under its canonical name always beats an alias.

Both apply to every source — bundled and plugin — because they live in the orchestrator, not the backends.

## Reading keys from the root agent's `.env` [#inherit-env]

An agent reads only its own `.env`. To share provider keys without copying them into every agent, list their names in the agent's own `config.yaml`:

```yaml
secrets:
  inherit_env: [OPENROUTER_API_KEY, "CLAUDE_POOL_*"]
```

Each listed name that the agent does not set itself is read from the root agent's `.env` (`~/.hermes/.env`), so changing a key there reaches every agent that lists it. Nothing is written to the agent's files.

- The default is an empty list: nothing is inherited. The root agent ignores the setting.
- The patterns are case-sensitive; `*`, `?` and `[...]` are wildcards. A pattern that is only wildcards, such as `*`, is refused.
- The agent's own `.env` always wins, and an empty line there (`OPENROUTER_API_KEY=`) opts the agent out of that key. A secret source and the administrator-managed `.env` also beat an inherited value. A source cannot use one as its own bootstrap token.
- An inherited key replaces a value of the same name from the shell, as the agent's own `.env` does. The shell value comes back when the key is no longer inherited, unless it equals the root agent's.
- For an agent that lists any name, `/reload` reads every file of the last load again (the root, own, `.op.env`, project and managed files) and gives each key the value a fresh start would. It does not ask a secret source again, so a key a source did not have to supply at the last refresh stays unset if you delete it from the files. If the administrator-managed `.env` is there but cannot be read, the values it last set stay.
- Messaging-platform settings (bot tokens, allowlists), process-wide settings such as `PATH` or `TERMINAL_*`, and launch-only names are never inherited, even when a pattern matches. The secrets an installed platform plugin declares count as messaging-platform settings; a plugin directory you add or remove counts at once, and a manifest you write or edit in a directory that is already there can take 30 seconds and one more message to count.
- If the root `.env` cannot be read, nothing is inherited and the log says so once.
- `hermes -p <agent> doctor` shows how many names the agent inherits, and how many its patterns matched but were kept back as platform or process names.

One more shared-vault caveat: when several agents share a single Bitwarden **machine account**, their gateways can start together and Bitwarden rate-limits the burst with `429 Too Many Requests`. Hermes treats that as transient: it retries after the delay the server suggests (up to two retries) and, if they are exhausted, falls back to the last successful fetch when one is cached — the plaintext disk cache by default (when `cache_ttl_seconds` is above 0), or, with `encrypted_cache.enabled: true`, the encrypted cache when it is younger than a positive `encrypted_cache.max_stale_seconds` (see the [Bitwarden page](bitwarden.md)). With no usable cached copy the fetch still fails and the agent starts without those secrets. If bursts are frequent, stagger the gateway restarts (`hermes -p <profile> gateway restart`) or give each agent its own machine account.

## Secrets in child processes

Terminal commands, `execute_code` sandboxes and [`no_agent` cron scripts](../features/cron.md#giving-a-script-a-credential) run with a sanitized environment. Hermes strips its own credentials by default. To pass a supported variable that would otherwise be filtered out, declare it in `terminal.env_passthrough` or a loaded skill's `required_environment_variables`.

The local terminal filters variables by name, not by source. A value from `.env` or a secret source under an unfiltered name can reach local commands without a declaration. This filtering is not containment (see [SECURITY.md](https://github.com/NousResearch/hermes-agent/blob/main/SECURITY.md) §2.3). Docker and SSH don't inherit arbitrary host variables by default. Docker also has a separate `terminal.docker_forward_env` list. See [Environment Variable Passthrough](../security.md#environment-variable-passthrough) for the rules by backend.

A declared variable is forwarded with the **owning agent's** value — from that agent's `.env` or its secret sources — even when the agent is served by a multi-agent gateway or the Desktop/dashboard backend and its secrets never entered the process environment. An agent's declared value never reaches another agent's children, and the launch agent's `.env` credentials are dropped from children that run for a served agent. Standard passthrough refuses provider credentials.

## Adding your own backend

Third-party secret managers ship as standalone plugins, not core PRs. A backend subclasses `agent.secret_sources.base.SecretSource` (one required method: `fetch(cfg, home_path) -> FetchResult`) and registers via `ctx.register_secret_source(MySource())` in the plugin's `register(ctx)`. The orchestrator owns precedence, conflict handling, timeouts, and provenance — your source only fetches. Full guide with the contract rules, subprocess-safety helper, and conformance kit: [Building a Secret Source Plugin](../../developer-guide/secret-source-plugin.md).

The bundled set is deliberately closed (same policy as memory providers): Bitwarden and 1Password ship in-tree. Everything else — Infisical, Proton Pass, HashiCorp Vault, AWS Secrets Manager, OS keystores — belongs in plugin repos; share them in the Nous Research Discord (`#plugins-skills-and-skins`).
