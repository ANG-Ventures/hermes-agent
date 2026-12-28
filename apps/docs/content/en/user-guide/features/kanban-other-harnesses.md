# Kanban from Claude Code, Codex and other harnesses

A session you open yourself in another coding harness can read and write the [kanban board](./kanban.md): list and show cards, create them, comment, and close them. It uses the board Hermes uses; there is no second store.

This is not the same as a [worker lane](./kanban-worker-lanes.md). A worker lane lets the dispatcher hand one card to Claude Code or Codex and have it do the work. This page is about your own session using the board.

## The server

```bash
python -I -m agent.transports.hermes_tools_mcp_server --kanban-only <harness>
```

It is a stdio MCP server with the kanban tools and nothing else: no browser, web or memory tools, and no `kanban_heartbeat`, which is for the worker that runs a card. `<harness>` is one of `claude-code`, `codex`, `agy`, `grok`, `pi`, `opencode`. It signs the cards and comments the session writes.

In the entries below, `PYTHON` stands for the full path of the Python in your Hermes install, for example `/path/to/hermes-agent/venv/bin/python`. Keep `-I`: it stops a folder named `agent` or `tools` in your project, or a `PYTHONPATH` set there, from being imported in its place. Hermes is loaded when the session starts, which takes a few seconds, so give the server a startup limit of 60 seconds where the harness has one.

Run the server on the computer the harness runs on, not over ssh: it recognises a session that is working a card from the processes around it, and ssh hides those.

If your board is not under the default Hermes home, also set `HERMES_HOME` in the entry's environment.

## Config entries

### Claude Code

```bash
claude mcp add --scope user hermes-board -- PYTHON -I -m agent.transports.hermes_tools_mcp_server --kanban-only claude-code
```

### Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.hermes-board]
command = "PYTHON"
args = ["-I", "-m", "agent.transports.hermes_tools_mcp_server", "--kanban-only", "codex"]
startup_timeout_sec = 60
```

Codex asks before a tool call that changes something. `codex exec` cannot ask, so for that add `default_tools_approval_mode = "approve"`.

### Antigravity

```bash
agy mcp add hermes-board -- PYTHON -I -m agent.transports.hermes_tools_mcp_server --kanban-only agy
```

### Grok

```bash
grok mcp add hermes-board -- PYTHON -I -m agent.transports.hermes_tools_mcp_server --kanban-only grok
```

### OpenCode

In `~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "hermes-board": {
      "type": "local",
      "command": ["PYTHON", "-I", "-m", "agent.transports.hermes_tools_mcp_server", "--kanban-only", "opencode"],
      "timeout": 60000
    }
  }
}
```

### Pi

Pi has no MCP client, so it needs a small extension. Save this as `~/.pi/agent/extensions/hermes-board.ts` and set `PYTHON`:

```typescript
import { spawn, type ChildProcess } from "node:child_process";
import { createInterface } from "node:readline";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const PYTHON = "/path/to/hermes-agent/venv/bin/python";
const ARGS = ["-I", "-m", "agent.transports.hermes_tools_mcp_server", "--kanban-only", "pi"];

export default function (pi: ExtensionAPI) {
  let server: ChildProcess | undefined;
  let lastId = 0;
  const waiting = new Map<number, { resolve: (v: any) => void; reject: (e: Error) => void }>();

  const send = (message: object) => server?.stdin?.write(JSON.stringify({ jsonrpc: "2.0", ...message }) + "\n");
  const request = (method: string, params: object) =>
    new Promise<any>((resolve, reject) => {
      if (!server) return reject(new Error("the Hermes board server is not running"));
      waiting.set(++lastId, { resolve, reject });
      send({ id: lastId, method, params });
    });
  const stopped = (child: ChildProcess) => {
    if (server !== child) return;
    server = undefined;
    for (const { reject } of waiting.values()) reject(new Error("the Hermes board server stopped"));
    waiting.clear();
  };

  pi.on("session_start", async () => {
    const child = spawn(PYTHON, ARGS, { stdio: ["pipe", "pipe", "ignore"] });
    server = child;
    for (const source of [child, child.stdin]) source.on("error", () => stopped(child));
    child.on("exit", () => stopped(child));
    createInterface({ input: child.stdout }).on("line", (line) => {
      const { id, result, error } = JSON.parse(line);
      const call = waiting.get(id);
      waiting.delete(id);
      if (error) call?.reject(new Error(error.message));
      else call?.resolve(result);
    });
    const client = { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "pi", version: "1" } };
    const { instructions } = await request("initialize", client);
    send({ method: "notifications/initialized" });
    const { tools } = await request("tools/list", {});
    for (const tool of tools) {
      pi.registerTool({
        name: tool.name,
        label: tool.name,
        description: tool.name === "kanban_create" ? `${tool.description}\n${instructions}` : tool.description,
        parameters: tool.inputSchema,
        async execute(_id, params) {
          const { content, isError } = await request("tools/call", { name: tool.name, arguments: params });
          if (isError) throw new Error(content[0]?.text);
          return { content, details: undefined };
        },
      });
    }
  });
  pi.on("session_shutdown", () => void server?.kill());
}
```

## Using it

Ask in plain words: "put a card on the default board for this", "show t_1234abcd", "close it with a summary".

- A created card goes to its assignee, a Hermes profile, and the dispatcher starts it. To only note something down, ask for it blocked or in triage.
- Cards created this way belong to the operator, so a session in any harness, or an operator profile in Hermes, can close them. A card that belongs to a Hermes chat, or that a scheduled job made, refuses the change unless you give a reason to take it over; a harness started from an operator profile can also change the scheduled job's card.
- A session that is itself working a card (a worker lane) gets `kanban_show` only. It cannot create cards.

## Switching it off

```yaml
kanban:
  external_sessions: false   # default: true
```

Set it in the `config.yaml` of the Hermes home that holds the board; a profile's own file does not change it. It is read on every call: open sessions are refused at their next call, and new ones get no tools. If the board has moved to another computer, set it there: calls from a session on this computer are then refused, though it still lists the tools.

## How much it is used

Every write carries the session's id, `mcp-<harness>-<hex>`. Cards created or closed per week and harness:

```bash
sqlite3 -readonly ~/.hermes/kanban.db "
  SELECT strftime('%Y-%W', created_at, 'unixepoch', 'localtime') AS week,
         substr(actor_session_id, 5, length(actor_session_id) - 17) AS harness,
         kind, count(DISTINCT task_id) AS cards
  FROM task_events
  WHERE actor_session_id LIKE 'mcp-%' AND kind IN ('created', 'completed')
  GROUP BY 1, 2, 3"
```

A named board has its own file, `~/.hermes/kanban/boards/<slug>/kanban.db`.
