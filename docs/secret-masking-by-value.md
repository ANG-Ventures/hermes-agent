# Design note: mask home-tree secrets by value (t_0058e65e)

Status: approved 2026-12-26 with option A (digests). Built: steps 1 and 2 of the build plan
(`agent/redact_home_files.py`), steps 3 and 4 (`agent/redact_digests.py`, both halves of the kanban loop and
of a chat's session process, `fabric/session/`).
Read at `7ce1a1c594a`.

On 12-26 a pool-host worker read the Studio's `mem0.json` over ssh and two keys were printed into its transcript
(t_8e0008fd). Recognising such reads from the shell command (PR 1747) broke in every review round.

**Recommendation:** mask by value.

1. Every Hermes process learns the values in the credential files of its own home and its fleet root, on the first
   masking call, by reading them locally.
2. A pool-host worker also receives salted digests of the profile's and the root's values. The Studio computes them and sends
   them over the ssh connection that already starts the run. The values never leave the Studio.

## What exists today

Exact-value masking is already in place. It is missing the values.

| Registry | Filled by | Covers |
|---|---|---|
| `register_credential_redaction_value` (`agent/redact_vault_values.py`) | mem0 plugin (admin key; Hindsight key only when `recall_backend` is `hindsight`), MCP live endpoint | One slot per named credential, only in a process that loaded the plugin with that setting |
| `register_vault_redaction_value` (same file) | `browser_vault` fills | 64 per profile, oldest dropped |
| `publish_secret_source_values` (`agent/redact_secret_sources.py`) | `hermes_cli/env_loader.py` (1Password, Bitwarden), the sudo password | Values from external sources, **not** plain `.env` lines |
| `redact_vault_values`, `redact_served_values` (`agent/secret_served.py`) | the op cache | Values cached or served through `op-cached-read`. A pool host has no op cache |

`redact_sensitive_text` applies them all through `_redact_exact_values`, even with `security.redact_secrets: false`.
The tool-result builder (`agent/tool_dispatch_helpers.py`) applies them to every tool, not only the terminal.
`agent/redaction/exact_stream.py` applies the first three before long output is cut.

So nothing registers `.env`, `auth.json` or `config.yaml`, and `mem0.json` depends on a plugin setting. A pool-host run
home is sent no `auth.json`, and gets `mem0.json` without its keys (`kanban_loop_stub.home_tar`, `_add_memory`).

## Files and fields

Counted on the Studio on 12-26 (root plus all profiles; counts only, registered trap paths skipped):

| File | Fields to take | Files | Distinct values |
|---|---|---|---|
| `.env` | every name that passes `_worth_registering` | 33 | 59 |
| `auth.json` | string leaves whose key passes `_is_secret_config_key` | 27 | 35 |
| `mem0.json` | the same | 24 | 2 |
| `config.yaml` | the same, skipping `${VAR}` and `op://` | 30 | 0 today, but `hermes mcp add --env` can write one |

That is 96 distinct values in total, and at most 74 for one profile plus the root.

- **`auth.json` needs the key rule.** With `_worth_registering` alone it yields 219 values, mostly
  `secret_fingerprint` (not secret), plus `auth_type`, `auth_mode` and a token endpoint URL.
- **Fixed names only.** The loader opens these four names in two directories. It never lists or walks a directory, so it
  cannot open a trap file elsewhere. Each path is checked against the trap registry before it is touched.

## How a pool worker learns the values

A loop on a pool host already receives its profile's `.env` as environment variables (owner ruling 12-24). For
`daedalus-opus` that is 28 of its values, which it can register directly. Another 45 root or profile values are not on
the host.

| Option | For | Against |
|---|---|---|
| **Salted digests, sent at start (recommended)** | No new secret on the host. Uses the existing start message. All 45 values are random-looking and 32+ characters, so guessing them from a digest is not practical | Matches whole values at token boundaries only. More code than plain matching |
| Fetch the values at start | Simplest matching, and catches glued values | Puts root logins on every pool host, in the memory of a process whose user the worker's shell shares. Today `auth.json` never leaves the Studio |
| Refuse such reads remotely | Nothing to match | `ssh studio` is a full operator shell, so a refusal has to parse the command: the approach that just failed |
| Mask inside the Studio's ssh door (`studio-op-session.py`) | Values stay put, and it covers every client | The door passes output through untouched. Filtering it could corrupt binary streams and scripts that copy a credential on purpose. Different repo |

Digest rules: keyed BLAKE2b with a random salt per run, held in memory and never written to disk. A value is sent only
if it has 24+ characters, 10+ distinct characters, and both a letter and a digit.

## Cost per terminal result

Made-up values, on msa2-4 under normal load. "Today" is the whole of `redact_terminal_output`. Local matching used 75
values, digests used 45 values of 32 different lengths.

| Output | Today | Added: local values | Added: digests |
|---|---|---|---|
| 200 B | 0.14 ms | 0.007 ms | 0.013 ms |
| 1 KB (median tool result) | 1.2 ms | 0.009 ms | 0.08 ms |
| 25 KB (95th percentile) | 43 ms | 0.45 ms | 1.5 ms |
| 50 KB, one base64 run | not measured | 0.5 ms | 12 ms |
| 50 KB of `a-a-a-` (worst case tried) | not measured | 1.1 ms | 350 ms |

- Digesting a window at **every** offset takes 3.3 s on the base64 case. That is why digests match at token boundaries.
- Reading the files for two homes took 0.4 ms. Parsing took 0.8 ms for `auth.json` and 12 ms for `config.yaml`. That
  happens on first use and after a file changes; otherwise it is a few `stat` calls, at most once a second.
- A memory hand-off (one walk over a whole transcript) looks at the served lists and the off switch once, not per string,
  and at the lists once more at its end. A list that changed meanwhile has the hand-off scrubbed again; after a second
  change every string asks the lists.
  The home files keep their once a second and the whole-vault mask its five minutes, also while a hand-off runs.

## False positives

I searched the newest 40,000 tool results in the Studio's root `state.db` (203 MB, about 19 hours) for the 96 values. Two
rows matched, both an 11-character local proxy key right after an `=`. None matched in ordinary text. Those rows were
stored after today's masking, so this measures over-masking, not how often secrets are printed.

Six of the 96 values are weak: five are only lower-case letters with `-` or `_`, and one has 11 characters. Rules:

- Under 8 characters, a single plain word or a host name: never registered (the existing floor in `_worth_registering`).
- Weak values: masked only as a whole token, only for the home that holds them, and never sent as a digest.
- Strong values: masked anywhere.

An agent that prints a key and pastes it into its next command will get the mask instead. The config writers already
refuse a `«redacted` marker as a credential.

## What stays uncovered

- Encoded values (base64, URL-encoded, reversed) and parts of a value (`cut -c1-20`).
- On a pool host: a value glued to a letter or digit, a weak value the host does not hold, and a value split where long
  output is cut (a digest cannot recognise half a value).
- On a pool host: a value rotated on the Studio after the run, or the chat's session process, started.
- Credentials in any other file: `mcp-tokens/`, `secrets/`, `.bak` copies with older values, other hosts' files, and
  other profiles' own values.
- Workers that do not run our agent loop (native Claude Code or Codex lanes).
- Text already stored. This masks new output only.

PR 1747's reduced version stays useful as a second layer for `.bak` copies and rotated values. I would add no further
command shapes after it.

## Build plan: one PR, about 200 lines plus tests

1. **`agent/redact_home_files.py` (new, about 100 lines).** Reads the four files for a home and its fleet root, applies the
   field rules, and reloads when a file's mtime or size changes. A replaced value stays masked for the life of the
   process. An unreadable file keeps the last good set and logs a count, never a value. `state/secret-guard-off` turns it
   off, as it does for the op-cache mask.
2. **`agent/redact_secret_sources.py` (about 15 lines).** `secret_source_values` also returns these values, which reaches
   every caller above, including the pass before output is cut. Loading on first use means no start hook to forget in the
   gateway, workers, delegation children or cron.
3. **Digest matcher (about 50 lines).** Called from `redact_secret_source_values`.
4. **`kanban_loop_stub.py` and `kanban_loop_remote.py` (about 25 lines).** The stub adds the salt and digests to the start
   message. The loop registers them, plus the values named in `secret_names`. Both sides already run the same commit.
5. **Tests, made-up values only.** The three leak commands from t_8e0008fd with no command hint; a pool-host loop that
   holds digests only; rotation; `secret_fingerprint` left alone; weak values inside longer words left alone; two profiles
   that do not mask each other's own values; a time limit on the `a-a-a-` case.

Steps 1 and 2 cover every process on the Studio that runs our agent code. Steps 3 and 4 cover the case that leaked. If the PR needs to be smaller,
split it there.

## Decision needed

May the Studio send pool hosts salted digests of the root's credentials? If not, build steps 1 and 2 only, and pool
workers keep relying on PR 1747's file-name matching.
