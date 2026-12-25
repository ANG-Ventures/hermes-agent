"""One real delegation unit whose checkout moves under it (run by test_delegation_code_pin.py in its own process).

argv: <checkout> <HERMES_HOME> <model endpoint> <"before" | "running"> <branch to move to>.
``before``: the checkout moves once the unit has its first modules and before its entry runs. ``running``: it moves
when the unit is about to build its parent.
Uses nothing the fix added, so it also runs on a tree without it.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

tree, home, base, when, target = sys.argv[1:6]
sys.path.insert(0, tree)
os.environ["HERMES_HOME"] = home

from tools import async_delegation_kanban as akb, async_delegation_store as store, delegation_unit_worker as duw
from tools.delegate_tool_routing import persist_route
from hermes_cli import kanban_db as kb
import run_agent  # noqa: F401 -- a unit holds these when it starts; conversation_loop is still lazy
import agent.subagents.spawn  # noqa: F401


def move():
    subprocess.run(["git", "-C", tree, "merge", "-q", "--ff-only", target], check=True)


kb.create_board("delegations")
route = persist_route(SimpleNamespace(
    model="m", provider="custom", requested_provider="custom:selected", api_mode="chat_completions",
    base_url=base + "/cross-vendor/v1", api_key="k", request_overrides={}, _fallback_chain=[]))
tasks = [{"goal": f"Return the response verbatim {i}", "role": "leaf", "route_source": "live-parent",
          "parent_route": route, "materialized_prefill_messages": []} for i in range(3)]
record, _ = store.persist_dispatch(delegation_id="deleg_u1", boot_id="100:1.0", dispatched_at=time.time(), durable_spec={
    "profile": "default", "source": {"kind": "batch", "tasks": tasks, "shared_context": None},
    "execution": {"model": "m", "provider": "custom", "api_mode": "chat_completions", "toolsets": [],
                  "parent_toolsets": [], "fallback_chain": [], "max_iterations": 3, "workspace_hint": home,
                  "runtime": "kanban",
                  "credential_ref": {"source": "provider", "provider": "custom:selected", "inherited_route": True},
                  "route": {"requested_provider": "custom:selected", "model": "m", "explicit_base_url": None}},
    "route": {"session_key": "k", "parent_session_id": "20261108_000000_a", "platform": "discord",
              "profile": "default"}})
with kb.connect_closing(board="delegations") as conn:
    task_id = kb.create_task(conn, title="u", assignee="default", workspace_kind="dir", workspace_path=home,
                             board="delegations",
                             body=akb.card_body("deleg_u1", record["attempt"]["attempt_id"], Path(home)))
    claimed = kb.claim_task(conn, task_id)
os.environ.update(HERMES_KANBAN_TASK=task_id, HERMES_KANBAN_RUN_ID=str(claimed.current_run_id),
                  HERMES_KANBAN_CLAIM_LOCK=claimed.claim_lock or "")

if when == "before":
    move()
else:
    build = duw.build_parent

    def build_after_move(rec):
        move()
        return build(rec)

    duw.build_parent = build_after_move
duw.cmd_delegation_unit(None)

with store.locked_registry(write=False) as registry:
    outbox = registry["records"]["deleg_u1"]["outbox"]
(payload,) = [e["payload"] for e in outbox if e["type"] == "async_delegation"]
Path(home, "out.json").write_text(json.dumps(
    {"error": payload.get("error"),
     "results": [{k: r.get(k) for k in ("status", "summary", "error")} for r in payload.get("results") or []]}))
