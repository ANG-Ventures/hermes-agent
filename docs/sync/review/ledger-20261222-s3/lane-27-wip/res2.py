import re
def ed(path,pairs,src=None):
    p='repo/'+path; s=open(src or p).read()
    for a,b in pairs:
        assert s.count(a)==1,(path,s.count(a),a[:90]); s=s.replace(a,b)
    open(p,'w').write(s)
W=open('ref/waitblk.py').read()
W=W[:W.index("def _wait_auto_notify_opted_in")].replace("from tools.terminal_scope import","from terminal_backends.terminal_scope import")
W=W.replace("def wait_max_timeout()","def max_wait_timeout()")
W=W.replace("under the tool executor's deadline. A larger requested ``timeout`` is clamped to it.\"\"\"",
 "under the tool executor's deadline: the default wait, and the cap on a requested one.\"\"\"")
ed('terminal_backends/process_registry_wait.py',[
('''def max_wait_timeout() -> int:
    """``TERMINAL_TIMEOUT``: the default wait, and the cap on a requested one."""
    try:
        return int(os.getenv("TERMINAL_TIMEOUT", "180"))
    except (ValueError, TypeError):
        return 180


''',W+'''# Fork: exit notifications are off by default (display.background_process_agent_notify), so an armed
# notice is no reason to stop waiting. ``process_registry_wait_policy`` swaps this for its own advice.
NOTIFY_MAY_BE_OFF_NOTE = (
    " notify_on_complete is set, but exit notifications may be "
    "off (display.background_process_agent_notify) — call "
    "process_manage(action='wait') again to collect the result.")


'''),
("clamped by ``TERMINAL_TIMEOUT``, or that default when none was requested.","clamped by :func:`max_wait_timeout`, or that default when none was requested."),
("import logging\nimport os\n","import logging\n"),
])
ed('terminal_backends/process_registry.py',[
('process_registry = ProcessRegistry()\n','''# Set (to the refusal text) in a process whose real parent agent lives in another process: a detached
# delegation worker (tools/delegate_detached.py). Its in-process "parent" is a reconstruction that
# exits with the worker, so a handoff there would promise a completion nobody receives.
HANDOFF_UNAVAILABLE: Optional[str] = None

# Fork name of the wait cap (tools/terminal_tool.py states it in its promotion note).
wait_max_timeout = max_wait_timeout

process_registry = ProcessRegistry()
'''),
])
ed('tools/process_registry_handoff.py',[
('''    from terminal_backends.process_registry import process_registry
''','''    from terminal_backends.process_registry import HANDOFF_UNAVAILABLE, process_registry
'''),
('''    with _active_subagents_lock:
''','''    if HANDOFF_UNAVAILABLE:
        return {"error": HANDOFF_UNAVAILABLE}
    with _active_subagents_lock:
'''),
('''    session = process_registry.transfer_ownership(
''','''    # Resolve routing by the verified live parent, never the child's inherited context.
    runner_ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    runner = runner_ref() if callable(runner_ref) else None
    parent_session_id = str(getattr(parent, "session_id", "") or "")
    routing_entry = runner.session_store.lookup_by_session_id(parent_session_id) if runner is not None else None
    if runner is not None and (routing_entry is None or routing_entry.origin is None):
        return {"error": "parent has no active gateway route; wait on the process and report its result instead."}
    session = process_registry.transfer_ownership(
'''),
('''        to_session_key=str(getattr(parent, "session_id", "") or ""), note=note)
''','''        to_session_key=routing_entry.session_key if routing_entry is not None else parent_session_id, note=note,
        to_parent_session_id=parent_session_id, routing_entry=routing_entry)
'''),
("from typing import Optional\n","import sys\nfrom typing import Optional\n"),
])
ed('tools/process_registry_wait_policy.py',[
('''    result["timeout_note"] = result.get("timeout_note", "") + advice
''','''    result["timeout_note"] = result.get("timeout_note", "").replace(NOTIFY_MAY_BE_OFF_NOTE, "") + advice
'''),
('''    """A notification flag is not proof that the waiting agent receives the exit."""
''','''    """A notification flag is not proof that the waiting agent receives the exit."""
    from terminal_backends.process_registry_wait import NOTIFY_MAY_BE_OFF_NOTE  # health: allow PLC0415 -- lazy: process_manage stays import-light
'''),
])
ed('tools/process_manage_tool.py',[
('''        result = apply_wait_poll_policy(action, session_id, handler(session_id, args), kw.get("task_id"))
''','''        result = apply_wait_poll_policy(action, session_id, handler(session_id, args), kw.get("task_id"))
        if result.get("notify_on_complete"):
            # Fork: the policy just promised a completion turn, so deliver it even where
            # display.background_process_agent_notify suppresses model-requested ones.
            process_registry.require_completion(session_id)
'''),
])
ed('gateway/systemd_scope.py',[('_SYSTEMD_SCOPE_PROBED_AT = 0.0\n','_SYSTEMD_SCOPE_PROBED_AT = float("-inf")\n')])
def res(path,sides):
    p='repo/'+path; s=open(p).read()
    pat=re.compile(r'<<<<<<< [^\n]*\n.*?>>>>>>> [^\n]*\n',re.S)
    hs=list(pat.finditer(s)); assert len(hs)==len(sides),(path,len(hs))
    out='';q=0
    for h,x in zip(hs,sides): out+=s[q:h.start()]+x; q=h.end()
    out+=s[q:]
    assert not re.search(r'^(<<<<<<<|=======$|>>>>>>>|\|\|\|\|\|\|\|)',out,re.M)
    open(p,'w').write(out)
res('terminal_backends/process_registry_checkpoint.py',['''                # Restart-durable handoff (fork, t_1191e078): a child handed to the next boot stays
                # in the checkpoint even after THIS process's reader reaps it (exited, in _finished),
                # or a child finishing in the restart gap vanishes before the next boot adopts it.
                handed_off = [s for s in self._finished.values() if s.id in self._handoff_ids]
                for s in list(self._running.values()) + handed_off:
                    # A hosted agent's process is not this host's to persist: its record (command,
                    # cwd, owner) stays in memory, whoever triggers the write (scoped or not).
                    if s.sandbox_key or (s.exited and s.id not in self._handoff_ids):
'''])
res('tests/tools/test_terminal_watcher_arming.py',['import pytest\n\nfrom terminal_backends.process_registry import ProcessRegistry\n'])
p='repo/tests/tools/test_process_wait_auto_notify.py'; s=open(p).read()
m=re.search(r'<<<<<<< ours\n(.*?)\|\|\|\|\|\|\| base\n=======\n(.*?)>>>>>>> theirs\n',s,re.S)
s=s[:m.start()]+m[1]+m[2]+s[m.end():]; open(p,'w').write(s)
res('tools/terminal_tool_background.py',[
'''    'background task, a cron job, a Kanban worker, a hosted agent, or a stateless HTTP endpoint). The process is running in the '
    "background; block on its result with process_manage(action='wait', session_id=..., timeout=120), "
    "repeating the wait while it runs, instead of polling."
)

# A finite run's turn waits for its own notify_on_complete processes before it ends.
_FINITE_DELIVERY_NOTE = (
    "This is a one-shot run: when you end your turn, Hermes waits for this process and gives you its exit code "
    "and output before the run finishes. Do NOT poll it; do other work or end your turn."
''',
'''           session_key, effective_pty, persist_on_release: bool = False,
           durable_output: bool = False, allow_cwd_fallback: bool = False):
    from tools.user_device.binding import current_process_owner  # health: allow PLC0415 -- breaks circular import with tools.terminal_tool
    # The device environment is shared by a chat and its children, not the owner of their jobs.
    call = current_call.get() if env_type == "device" else None
    if call is not None and call.active:
        task_id = call.owner_task_id
    owner = current_process_owner() or task_id or effective_task_id
''',
'''            # Fork t_1191e078: file-backed output so a notify child survives a gateway
            # restart and still reports; a plain background spawn stays in-memory.
            durable_output=durable_output, restore_login_path=True, **common)
    session = process_registry.spawn_via_env(env=env, allow_cwd_fallback=allow_cwd_fallback, **common)
    if call is not None and call.active:
        call.background_id = session.id
    return session
''',
'''    from agent.delegation_context import is_delegated_child_context

    completion_requested = bool(notify_on_complete)
    child_notifications = is_delegated_child_context() and bool(notify_on_complete or watch_patterns)
    if child_notifications:
        notify_on_complete, watch_patterns = False, None

    effective_cwd = resolved_cwd if resolved_cwd is not None else _resolve_command_cwd(
        workdir=workdir, default_cwd=cwd, session_key=cwd_key or session_key, env_type=env_type,
''',
'''            durable_output=completion_requested,
            allow_cwd_fallback=not workdir,  # a named workdir is refused, never swapped for a parent
''',
'''                # A finite turn's stop gate hands the exit over itself, whatever the wake mode is.
                if "completion_delivery" not in result_data and _delivery_agent_notify_mode(proc_session) == "empty-success":
                    existing = result_data.get("hint", "")
                    result_data["hint"] = (existing + "\\n\\n" + _EMPTY_SUCCESS_NOTIFY_HINT if existing
                                           else _EMPTY_SUCCESS_NOTIFY_HINT)
            if heartbeat_seconds and "completion_delivery" in result_data:
                # A finite turn's stop gate delivers the completion only; nothing routes a heartbeat.
                result_data["heartbeat_ignored"] = "heartbeats are not delivered in a one-shot run"
            elif heartbeat_seconds:
''',
'''    def _handler(proc, output_so_far: str, held_back: str) -> dict:
        from terminal_backends.process_registry import process_registry
        from agent.delegation_context import is_delegated_child_context
''',
'''            output_so_far=output_so_far + held_back,
            notify_on_complete=not is_delegated_child_context())
''',
'''    from agent.delegation_context import is_delegated_child_context
    from tools.process_registry_wait_policy import finite_turn_delivers_completions  # health: allow PLC0415 -- lazy like the gateway import above
    if finite_turn_delivers_completions():  # never true for a delegated child
        from gateway.session_finite import hold_for_finite_turn  # health: allow PLC0415 -- lazy like the gateway import above
        hold_for_finite_turn(session)  # the finite stop gate takes it (see _apply_async_support)
    elif is_delegated_child_context() or not async_delivery_supported():
''',
])
ed('tools/terminal_tool_background.py',[('''    from tools.process_registry import resolve_agent_notify_mode
''','''    from terminal_backends.process_registry import resolve_agent_notify_mode
''')])
open('repo/tools/process_registry.py','wb').write(open('ref/stub.py','rb').read())
