# Product principles for this fork

Hermes Agent is one agent core behind the CLI, TUI, desktop, web, editors and messaging. This fork follows
NousResearch upstream and carries what its owner's fleet needs. The design rules live in [`AGENTS.md`](../AGENTS.md).
This page says what they are for.

1. **Do not break what people rely on.** That includes undocumented behaviour and unattended jobs, and it applies to
   security fixes too (`AGENTS.md`, "Design and review rules").
2. **Keep the prompt cache intact.** Nothing changes earlier context, tools or the system prompt in the middle of a
   conversation. Compression is the one exception (`AGENTS.md`).
3. **Small core, capability at the edges.** Extend existing code first, then a CLI command with a skill, then a gated
   tool, a plugin or an MCP server. A new core tool is the last choice (`AGENTS.md`, "Footprint ladder").
4. **Run without interrupting.** The owner wants no approval prompts (Discord 1585510405864689817). Guards refuse, or
   they stay quiet. They do not ask.
5. **Stay close to upstream.** Build against upstream, send the change there, and carry it only while it is pending.
   Where both sides built the same thing, take theirs unless a test pins our difference
   (`docs/sync/fork-parity-doctrine.md`, D3 and D4).
6. **Every fork feature has a test that fails without it.** The list is `docs/sync/fork-features.json` and the canaries
   are in `tests/fork_canaries/`. A sync must not drop a feature silently.
7. **Fix the bug you can point at.** Reproduce it on `main`, find the line, fix the whole class. Do not add options
   nobody sets (`AGENTS.md`, "Contribution rubric").

**Not goals:** separate capabilities per caller inside one adapter ([`SECURITY.md`](../SECURITY.md) 2.6, rule 4),
telemetry without opt-in, and third-party products in the core tree (`AGENTS.md`, "Rejected even when well-built").

**Design:** the desktop and web UI follow [`apps/desktop/DESIGN.md`](../apps/desktop/DESIGN.md).
