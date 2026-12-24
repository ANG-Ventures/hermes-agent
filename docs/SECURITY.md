# Security notes for this fork

The root [`SECURITY.md`](../SECURITY.md) is the policy: the trust model, what counts as a vulnerability, and how to
report one. This page adds only what differs in the ANG-Ventures fork and what an agent working here may do. If the
two disagree on scope, the root file wins.

This repo is public. Keep host names, addresses, account names and credential locations out of code, docs, tests and
PR text.

## What we protect, and from whom

- The operator's credentials and sessions, from any caller outside the configured allowlist (root 2.6 and 3.1).
- One profile's state from being read by another profile's code by mistake (`AGENTS.md`, "One process serves many
  profiles"). Profiles are not a security boundary between users (root 2.6, rule 4).
- The host, from a hostile model: only the operating system does that. The approval gate, redaction and scanners catch
  mistakes (root 2.2 and 2.4).
- This public tree, from leaked secrets (`.github/workflows/fleet-secret-scan.yml`).

## In scope and fine

- **Approvals off.** The fork's owner runs with `approvals.mode: off` and wants no approval prompts (Discord
  1585510405864689817). With it off, a gated action runs when a person is present and is refused when nobody is
  (`unasked_answer` in `approval/gate.py`). The shipped default is still `smart` (`hermes_cli/config_defaults.py`).
- **Refusals that stay.** `approvals.deny` and the hardline floor block even with approvals off
  (`approval/floors.py`). Keep them.
- Work on the gate, the sandbox, redaction or credential handling. Bypassing a heuristic is a normal bug, handled in
  public (root 3.2).
- Adding or fixing model providers and the routes the operator configures.

## Needs a human

1. A real root 3.1 finding. Report it privately, never in a public issue, PR or commit (`AGENTS.md`, "Security").
2. A new approval prompt, or an upstream merge that brings one. The canary
   `tests/fork_canaries/test_fork_canary_approvals_off_never_prompts.py` goes red. Fix the prompt, not the canary.
3. Merging anything upstream. We open PRs there and never merge them ourselves (`docs/sync/fork-parity-doctrine.md`,
   D4).
4. Restarting a gateway that is in use. The owner approves each one; idle automatic restarts have a standing yes
   (Discord 1572091594356695080).
5. Still asked with approvals off: a change to an MCP connection (`always_ask` in `tools/connectors/mcp_ops.py`), and
   a payment-card fill unless `vault.payment_fill_confirm` is `false` (`tools/browser_vault_tool.py`).
