"""One real delegation unit whose dispatcher held a stale endpoint (run by test_delegation_stale_endpoint.py).

argv: <HERMES_HOME> <the endpoint the provider names once the unit starts> <"named" | "parent"> [<a fallback's endpoint>].
The dispatcher resolves provider ``custom:lane`` to a dead address, builds the child and writes the record. The unit then
starts, and reads the live address for the same name. ``named``: ``delegation.provider`` picks the lane. ``parent``: the child
inherits it from the parent, whose endpoint may be hand-picked.
Uses nothing the fix added, so it also runs on a tree without it.
"""
import json
import os
import sys
import time
from pathlib import Path

home, live, source = sys.argv[1:4]
backup = sys.argv[4] if len(sys.argv) > 4 else ""
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ["HERMES_HOME"] = home

from agent.subagents import spawn
from agent.subagents.config import _load_config, _resolve_delegation_credentials
from gateway.session_context import restore_session_vars, set_session_vars
from hermes_cli import kanban_db as kb
from hermes_cli.runtime_provider import resolve_runtime_provider
from run_agent import AIAgent
from tools import async_delegation_kanban as akb, async_delegation_store as store, delegation_unit_worker as duw

STALE = "http://127.0.0.1:1/unrouted-lane"


def configure(url):
    delegation = "  provider: custom:lane\n  model: child-m\n" if source == "named" else ""
    fallback = "[{provider: custom:backup, model: child-m}]" if backup else "[]"
    lanes = f"- name: backup\n  base_url: {backup}\n  api_key: k\n  api_mode: chat_completions\n" if backup else ""
    Path(home, "config.yaml").write_text(
        "model:\n  provider: custom:lane\n  default: m\ncustom_providers:\n- name: lane\n"
        f"  base_url: {url}\n  api_key: k\n  api_mode: chat_completions\n"
        "  models:\n    m:\n      context_length: 256000\n    child-m:\n      context_length: 256000\n"
        f"{lanes}delegation:\n{delegation}  fallback_providers: {fallback}\n")


def dispatch():
    runtime = resolve_runtime_provider(requested="custom:lane", target_model="m")
    parent = AIAgent(model="m", provider=runtime["provider"], requested_provider="custom:lane", api_key=runtime["api_key"],
                     base_url=runtime["base_url"], api_mode=runtime["api_mode"], quiet_mode=True, skip_memory=True,
                     skip_context_files=True, enabled_toolsets=["file"], session_id="20261228_000000_a")
    cfg = _load_config()
    creds = _resolve_delegation_credentials(cfg, parent)
    child = spawn._build_child_agent(
        task_index=0, goal="Return the response verbatim", context=None, toolsets=None, model=creds["model"],
        max_iterations=3, task_count=1, parent_agent=parent, override_provider=creds["provider"],
        override_base_url=creds["base_url"], override_api_key=creds["api_key"], override_api_mode=creds["api_mode"],
        inherit_parent_route=source == "parent")
    assert child.base_url == STALE
    tokens = set_session_vars(platform="discord", source="gateway", chat_id="c", session_key="agent:main:discord:group:c",
                              session_id=parent.session_id, profile="default")
    try:
        spec, _ = spawn._build_durable_background_spec(
            task_list=[{"goal": "Return the response verbatim", "role": "leaf"}], shared_context=None, top_role="leaf",
            inherit_context=False, cfg=cfg, creds=creds, parent_agent=parent, children=[child],
            session_key="agent:main:discord:group:c", parent_session_id=parent.session_id, origin_ui_session_id="",
            max_iterations=3)
    finally:
        restore_session_vars(tokens)
    spec["execution"].update(runtime="kanban", route=akb.parent_route(parent, cfg), workspace_hint=home)
    record, _ = store.persist_dispatch(delegation_id="deleg_u1", boot_id="100:1.0", dispatched_at=time.time(), durable_spec=spec)
    return record


configure(STALE)
record = dispatch()
configure(live)

kb.create_board("delegations")
with kb.connect_closing(board="delegations") as conn:
    task_id = kb.create_task(conn, title="u", assignee="default", workspace_kind="dir", workspace_path=home,
                             board="delegations",
                             body=akb.card_body("deleg_u1", record["attempt"]["attempt_id"], Path(home)))
    claimed = kb.claim_task(conn, task_id)
os.environ.update(HERMES_KANBAN_TASK=task_id, HERMES_KANBAN_RUN_ID=str(claimed.current_run_id),
                  HERMES_KANBAN_CLAIM_LOCK=claimed.claim_lock or "")
duw.main()

with store.locked_registry(write=False) as registry:
    outbox = registry["records"]["deleg_u1"]["outbox"]
(payload,) = [e["payload"] for e in outbox if e["type"] == "async_delegation"]
Path(home, "out.json").write_text(json.dumps(payload))
