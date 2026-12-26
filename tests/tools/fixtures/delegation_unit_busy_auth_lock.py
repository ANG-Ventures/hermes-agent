"""One real delegation unit whose auth store another process holds (run by test_delegation_auth_lock_retry.py).

argv: <HERMES_HOME> <model endpoint> <children> <lock wait, s> <hold, s>.
A second process takes auth.lock when the unit recovers its first child's route, and keeps it for <hold>.
Uses nothing the fix added, so it also runs on a tree without it.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

home, base = sys.argv[1:3]
children, wait, hold = int(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5])
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ["HERMES_HOME"] = home

import gateway.run as gateway_run
from tools import async_delegation_kanban as akb, async_delegation_store as store, delegation_unit_worker as duw
from tools.delegate_tool_routing import persist_route
from hermes_cli import auth, kanban_db as kb
from hermes_cli.env_loader import load_hermes_dotenv

load_hermes_dotenv()  # as the CLI bootstrap does before the unit runs

HOLDER = """
import fcntl, os, sys, time
lock = open(sys.argv[1], "a+")
fcntl.flock(lock, fcntl.LOCK_EX)
lock.truncate(0); lock.write(str(os.getpid())); lock.flush()
print("held", flush=True)
time.sleep(float(sys.argv[2]))
lock.truncate(0)
"""

kb.create_board("delegations")
route = persist_route(SimpleNamespace(
    model="m", provider="deepseek", requested_provider="deepseek", api_mode="chat_completions",
    base_url=base + "/cross-vendor/v1", api_key="k", request_overrides={}, _fallback_chain=[]))
tasks = [{"goal": f"Return the response verbatim {i}", "role": "leaf", "route_source": "live-parent",
          "parent_route": route, "materialized_prefill_messages": []} for i in range(children)]
record, _ = store.persist_dispatch(delegation_id="deleg_u1", boot_id="100:1.0", dispatched_at=time.time(), durable_spec={
    "profile": "default", "source": {"kind": "batch", "tasks": tasks, "shared_context": None},
    "execution": {"model": "m", "provider": "deepseek", "api_mode": "chat_completions", "toolsets": [],
                  "parent_toolsets": [], "fallback_chain": [], "max_iterations": 3, "workspace_hint": home,
                  "runtime": "kanban",
                  "credential_ref": {"source": "provider", "provider": "deepseek", "inherited_route": True},
                  "route": {"requested_provider": "deepseek", "model": "m", "explicit_base_url": None}},
    "route": {"session_key": "k", "parent_session_id": "20261108_000000_a", "platform": "discord",
              "profile": "default"}})
with kb.connect_closing(board="delegations") as conn:
    task_id = kb.create_task(conn, title="u", assignee="default", workspace_kind="dir", workspace_path=home,
                             board="delegations",
                             body=akb.card_body("deleg_u1", record["attempt"]["attempt_id"], Path(home)))
    claimed = kb.claim_task(conn, task_id)
os.environ.update(HERMES_KANBAN_TASK=task_id, HERMES_KANBAN_RUN_ID=str(claimed.current_run_id),
                  HERMES_KANBAN_CLAIM_LOCK=claimed.claim_lock or "")

real_lock, real_resolve = auth._auth_store_lock, gateway_run._resolve_runtime_agent_kwargs_for_provider
timeouts, holders = [], []


def short_lock(timeout_seconds=wait, **kw):
    return real_lock(min(timeout_seconds, wait), **kw)


def resolve(*args, **kw):
    if not holders:
        lock_path = Path(home, "auth.lock")
        holders.append(subprocess.Popen([sys.executable, "-c", HOLDER, str(lock_path), str(hold)],
                                        stdout=subprocess.PIPE, text=True))
        assert holders[0].stdout.readline() == "held\n"
    try:
        return real_resolve(*args, **kw)
    except Exception as exc:
        timeouts.append(str(exc))
        raise


auth._auth_store_lock = short_lock
gateway_run._resolve_runtime_agent_kwargs_for_provider = resolve
duw.main()
holders[0].wait()

with store.locked_registry(write=False) as registry:
    outbox = registry["records"]["deleg_u1"]["outbox"]
(payload,) = [e["payload"] for e in outbox if e["type"] == "async_delegation"]
Path(home, "out.json").write_text(json.dumps(
    {"error": payload.get("error"), "timeouts": timeouts,
     "results": [{k: r.get(k) for k in ("status", "summary", "error")} for r in payload.get("results") or []]}))
