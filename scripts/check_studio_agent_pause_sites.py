#!/usr/bin/env python3
"""Fail when code starts an agent without a decision about the Studio agent pause (t_e48a3549).

INVARIANT: while ``<fleet root>/state/studio-agent-pause.json`` is live, no new agent starts on that host. Every place
that starts one is a row of ``SITES`` below, either GATED (it names the functions that ask
``hermes_cli.studio_agent_pause`` first) or EXEMPT with a reason.

A START SITE is, outside tests:
  * ``agent``  a call of ``AIAgent(...)``;
  * ``proc``   a process creation (``Popen``, ``subprocess.run/call/check_*``, ``create_subprocess_*``) inside a function
               that also names an agent command: one of ``AGENT_WORDS`` as a string, or ``_resolve_hermes_argv``.

Red: a site with no row; a row whose site is gone or whose count changed; a gate function that no longer calls
``studio_agent_pause.state()`` / ``.wait_reason()``. What the lint cannot see is an agent command that reaches a spawn
as data (a user's shell command, a cron script). Those are not starts by this code: hermes-home ``detached-run.py``
holds detached jobs that launch an agent CLI.

Exit 0 clean (silent), 1 findings (one line each). ``--selftest`` proves red and green on fixtures.
Usage: python3 scripts/check_studio_agent_pause_sites.py [--root DIR] [--selftest]
"""
from __future__ import annotations

import argparse
import ast
import sys
import tempfile
import warnings
from collections import Counter
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Tuple, Union

ROOT = Path(__file__).resolve().parent.parent
SCAN = ("agent", "gateway", "cron", "tools", "hermes_cli", "acp_adapter", "tui_gateway", "plugins")
SKIP_PARTS = frozenset({"tests", "dev_probes", "node_modules"})
AGENT_WORDS = frozenset({"chat", "delegation-unit", "cron.scheduler", "tools.delegate_detached", "app-server",
                         "claude", "codex", "grok", "gemini", "opencode"})
ARGV_HELPERS = frozenset({"_resolve_hermes_argv"})
SUBPROCESS_FUNCS = frozenset({"run", "call", "check_call", "check_output"})
SPAWN_FUNCS = frozenset({"Popen", "create_subprocess_exec", "create_subprocess_shell", "posix_spawn"})
READERS = frozenset({"state", "wait_reason", "start_wait", "load_hold"})

Key = Tuple[str, str, str]   # (kind, repo-relative file, enclosing function)


class Gated(NamedTuple):
    by: Tuple[Tuple[str, str], ...]   # (file, function) that asks the switch before this site runs
    count: int = 1


class Exempt(NamedTuple):
    why: str
    count: int = 1


_CHILD = (("tools/delegate_pool_placement.py", "_pause_applies"), ("tools/delegate_pool_placement.py", "_wait_for_start"))
_UNIT = (("tools/async_delegation_kanban.py", "ineligible_reason"), ("hermes_cli/kanban_pause_hold.py",
                                                                     "local_destination_wait"),
         ("tools/async_delegation.py", "_wait_for_start"))
_DETACHED = (("tools/delegate_tool.py", "_studio_paused"), ("tools/async_delegation.py", "_wait_for_start"))
_CHAT = "a conversation turn somebody is waiting for"
_TYPED = "a command somebody typed; a detached job that runs it is held by hermes-home detached-run.py"
_NO_AGENT = "starts no agent"

SITES: Dict[Key, Union[Gated, Exempt]] = {
    # delegate_task children, direct and second-level; boomerang forks and boomerang wakes are delegate_task calls
    ("agent", "tools/delegate_tool.py", "_build_child_agent"): Gated(_CHILD),
    ("agent", "tools/delegation_unit_worker.py", "build_parent"): Gated(_UNIT),
    ("agent", "tools/delegate_detached.py", "build_parent_and_runner"): Gated(_DETACHED),
    ("proc", "tools/delegate_detached.py", "spawn_child"): Gated(_DETACHED),
    # kanban worker runs and delegation-unit runners
    ("proc", "hermes_cli/kanban_db_dispatch.py", "_default_spawn"): Gated((
        ("hermes_cli/kanban_pause_hold.py", "local_destination_wait"),
        ("hermes_cli/kanban_db_dispatch.py", "_book_local_start"),
        ("hermes_cli/kanban_db_dispatch.py", "_dispatch_once_locked"),
        ("hermes_cli/kanban_load_gate.py", "_admit_utilization"))),
    # review forks
    ("agent", "agent/background_review.py", "build_cache_parity_fork"): Gated((
        ("run_agent.py", "_spawn_background_review"), ("agent/review_idle_queue.py", "_pop_dispatchable"))),
    ("agent", "agent/curator.py", "_run_llm_review"): Gated((("agent/curator.py", "should_run_now"),)),
    # cron agent jobs (recurring ones; a one-shot still runs, see cron.jobs.get_due_jobs)
    ("agent", "cron/scheduler.py", "_construct_cron_agent"): Gated((("cron/scheduler_tick.py", "_tick_admitted"),)),
    ("proc", "cron/scheduler.py", "_launch_external_cron_worker"): Gated((
        ("cron/scheduler_tick.py", "_tick_admitted"),)),
    # conversations
    ("agent", "acp_adapter/session.py", "_make_agent"): Exempt(_CHAT),
    ("agent", "gateway/platforms/api_server.py", "_create_agent"): Exempt(_CHAT),
    ("agent", "gateway/run_turn.py", "_build_hyg_agent"): Exempt(_CHAT),
    ("agent", "gateway/run_turn.py", "run_sync"): Exempt(_CHAT),
    ("agent", "gateway/run_turn_runner.py", "_build_fresh_agent"): Exempt(_CHAT),
    ("agent", "gateway/slash_commands_session.py", "_build_tmp_agent"): Exempt(_CHAT),
    ("agent", "plugins/platforms/feishu/feishu_comment.py", "_run_comment_agent"): Exempt(_CHAT),
    ("proc", "plugins/platforms/a2a/adapter.py", "_forward_to_profile"): Exempt(_CHAT),
    ("agent", "tui_gateway/methods_prompt.py", "body"): Exempt(_CHAT, 2),
    ("agent", "tui_gateway/server.py", "_make_agent"): Exempt(_CHAT),
    ("proc", "agent/transports/codex_app_server.py", "__init__"): Exempt("the model transport of an agent that runs"),
    # commands
    ("agent", "batch_runner.py", "_process_single_prompt"): Exempt(_TYPED),
    ("agent", "hermes_cli/cli_agent_setup_mixin.py", "_init_agent"): Exempt(_TYPED),
    ("agent", "hermes_cli/cli_commands_mixin.py", "produce"): Exempt(_TYPED),
    ("agent", "hermes_cli/oneshot.py", "_run_agent"): Exempt(_TYPED),
    ("agent", "run_agent.py", "main"): Exempt(_TYPED),
    # no model loop
    ("agent", "gateway/kanban_boomerang_wake.py", "_db_parent"): Exempt(
        "a route-only parent that never runs a turn; its child is a delegate_task child"),
    ("agent", "hermes_cli/prompt_size.py", "_build_inspection_agent"): Exempt(_NO_AGENT),
    ("proc", "agent/anthropic_credentials.py", "run_oauth_setup_token"): Exempt(_NO_AGENT),
    ("proc", "agent/transports/codex_app_server.py", "check_codex_binary"): Exempt(_NO_AGENT),
}


def _parse(path: Path) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


def _functions(tree: ast.AST) -> Iterator[ast.AST]:
    return (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))


def _runs_agent(text: str) -> bool:
    """An argv word (``codex``, ``/usr/bin/claude``) or a shell line whose command is one (``codex exec ...``)."""
    words = text.split("\n", 1)[0].split()
    command = words[0].rsplit("/", 1)[-1] if words else ""
    return command in AGENT_WORDS or (command == "hermes" and not AGENT_WORDS.isdisjoint(words))


def _names_agent_command(func: ast.AST) -> bool:
    for n in ast.walk(func):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and _runs_agent(n.value):
            return True
        if isinstance(n, ast.Name) and n.id in ARGV_HELPERS:
            return True
    return False


def _kind(call: ast.Call, func) -> str:
    f = call.func
    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
    if name == "AIAgent":
        return "agent"
    spawn = name in SPAWN_FUNCS or (name in SUBPROCESS_FUNCS and isinstance(f, ast.Attribute)
                                    and isinstance(f.value, ast.Name) and "subprocess" in f.value.id)
    return "proc" if spawn and _names_agent_command(call if func is None else func) else ""


def find_sites(root: Path) -> Counter:
    found: Counter = Counter()

    def walk(node: ast.AST, func, rel: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.Call):
                kind = _kind(child, func)
                if kind:
                    found[(kind, rel, getattr(func, "name", "<module>"))] += 1
            walk(child, inner, rel)

    paths = [p for top in SCAN for p in (root / top).rglob("*.py")] + list(root.glob("*.py"))
    for path in sorted(paths):
        rel = path.relative_to(root)
        if not SKIP_PARTS.intersection(rel.parts):
            walk(_parse(path), None, rel.as_posix())
    return found


def asks_the_switch(root: Path, file: str, func: str) -> bool:
    """``func`` imports ``studio_agent_pause`` (or its module does) and calls a reader on that name."""
    path = root / file
    if not path.is_file():
        return False
    tree = _parse(path)
    aliases = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
               for a in n.names if a.name == "studio_agent_pause"}
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in READERS
               and isinstance(n.func.value, ast.Name) and n.func.value.id in aliases
               for f in _functions(tree) if f.name == func for n in ast.walk(f))


def check(root: Path, sites: Dict[Key, Union[Gated, Exempt]]) -> List[str]:
    out, found = [], find_sites(root)
    for key, n in sorted(found.items()):
        row, where = sites.get(key), f"{key[1]}:{key[2]}"
        if row is None:
            out.append(f"{where}: starts an agent ({key[0]}) and has no row in SITES. Ask "
                       "hermes_cli.studio_agent_pause before it and add a Gated row, or an Exempt row with the reason.")
        elif row.count != n:
            out.append(f"{where}: {n} {key[0]} start(s), SITES says {row.count}. Check the new one, then fix the count.")
    for key in sorted(set(sites) - set(found)):
        out.append(f"{key[1]}:{key[2]}: SITES row ({key[0]}) matches no start site. Remove it.")
    gates = {g for row in sites.values() if isinstance(row, Gated) for g in row.by}
    for file, func in sorted(gates):
        if not asks_the_switch(root, file, func):
            out.append(f"{file}:{func}: named as a gate in SITES but does not call studio_agent_pause ("
                       "state, wait_reason, start_wait or load_hold).")
    return out


_GATED_SRC = """
import subprocess
def gate():
    from hermes_cli import studio_agent_pause as sap
    return sap.state()
def start():
    if gate() is None:
        subprocess.Popen(["hermes", "chat"])
def harmless():
    subprocess.run(["git", "status"])
"""


def selftest() -> List[str]:
    key: Key = ("proc", "tools/x.py", "start")
    row = {key: Gated((("tools/x.py", "gate"),))}
    cases = [
        ("gated site is green", _GATED_SRC, row, 0),
        ("new process site is red", _GATED_SRC + 'def new():\n    subprocess.Popen(["codex", "exec"])\n', row, 1),
        ("shell line is red", _GATED_SRC + 'def new():\n    subprocess.run("codex exec -", shell=True)\n', row, 1),
        ("hermes shell line is red", _GATED_SRC + 'def new():\n    subprocess.run("hermes -p x chat -q hi", shell=True)\n', row, 1),
        ("full path is red", _GATED_SRC + 'def new():\n    subprocess.run(["/usr/bin/claude", "-p"])\n', row, 1),
        ("module-level start is red", _GATED_SRC + 'subprocess.run(["codex", "exec"])\n', row, 1),
        ("new AIAgent site is red", _GATED_SRC + "def new():\n    return AIAgent(model=1)\n", row, 1),
        ("second start in a known function is red",
         _GATED_SRC.replace('["hermes", "chat"])', '["hermes", "chat"]); subprocess.Popen(["hermes", "chat"])'), row, 1),
        ("gate that stopped asking is red", _GATED_SRC.replace("return sap.state()", "return None"), row, 1),
        ("stale row is red", _GATED_SRC, {**row, ("agent", "tools/x.py", "gone"): Exempt("x")}, 1),
    ]
    bad = []
    for name, src, sites, want in cases:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tools").mkdir()
            (Path(tmp) / "tools" / "x.py").write_text(src, encoding="utf-8")
            got = check(Path(tmp), sites)
        if len(got) != want:
            bad.append(f"selftest: {name}: want {want} finding(s), got {got}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    findings = selftest() if a.selftest else check(a.root, SITES)
    for line in findings:
        print(line)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
