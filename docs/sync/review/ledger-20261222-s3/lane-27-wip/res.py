import re
R='repo/'
T=open('ref/merged_process_registry.py').read()
pat=re.compile(r'<<<<<<< [^\n]*\n(.*?)\|\|\|\|\|\|\| [^\n]*\n(.*?)=======\n(.*?)>>>>>>> [^\n]*\n',re.S)
hs=list(pat.finditer(T)); assert len(hs)==10
F=[h.group(1) for h in hs];U=[h.group(3) for h in hs]
o=[None]*10
o[0]=U[0].replace("from terminal_backends.local import _append_dropped_path_entries, _find_shell, _resolve_safe_cwd, _sanitize_subprocess_env, _terminal_env, routed_terminal_base\n",
"""from terminal_backends.local import (
    _append_dropped_path_entries, _find_shell, _prepend_shell_init, _resolve_safe_cwd, _resolve_shell_init_files,
    _sanitize_subprocess_env, _terminal_env, routed_terminal_base,
)
"""); assert o[0]!=U[0]
o[1]="from typing import Any, Callable, Dict, List, Optional\n"
o[2]=U[2].replace("""    format_process_notification, heartbeat_output_tail, is_child_process_notification, should_surface_notification)
""","""    COMPLETION_SILENCE_HINT, _format_async_delegation, format_process_notification, heartbeat_output_tail,
    is_child_process_notification, should_surface_notification)
""").replace("import ProcessLingerMixin, max_wait_timeout\n","import (\n    NOTIFY_MAY_BE_OFF_NOTE, ProcessLingerMixin, _executor_deadline, _terminal_wait_limit, max_wait_timeout)\n")
o[3]=U[3]
o[4]='''    completion_reason: str = "exited"           # exited|killed|lost|handle-lost
    termination_source: str = ""                # process.kill|kill_all|backend_lost|env_closed
'''
assert F[5].endswith("    _log_delta_command = staticmethod(log_delta_command)\n")
o[5]=F[5][:-len("\n    _log_delta_command = staticmethod(log_delta_command)\n")]
o[6]='''            reader = session._reader_thread if _IS_WINDOWS else None
            owned = reader is not None and reader.is_alive() and reader is not threading.current_thread()
            # getattr: fork test doubles / adapter handles are Popen-SHAPED, not Popen.
            stdin = getattr(proc, "stdin", None)
            for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None), stdin):
                if stream is not None and not (owned and stream is not stdin):
'''
o[7]=U[7]
o[8]='''        # Fork: a direct caller gets the advice that holds with exit notifications off (the fork's
        # default); the caller-facing policy replaces it when it knows an exit message reaches this turn.
        base_note += (
            NOTIFY_MAY_BE_OFF_NOTE if session.notify_on_complete else
            " Poll again later, or call process_manage(action='wait', timeout=...) again to collect "
            "the result.")
'''
o[9]=U[9]
out='';p=0
for h,x in zip(hs,o): out+=T[p:h.start()]+x; p=h.end()
out+=T[p:]
def sub(a,b,n=1):
    global out
    assert out.count(a)==n,(out.count(a),a[:80]); out=out.replace(a,b)
sub("from tools.environments.delegated_child_qos import","from terminal_backends.delegated_child_qos import")
# wait bounds live in process_registry_wait; policy gate lives in process_registry_wait_policy
a=out.index("# Seconds a wait leaves between its own end"); b=out.index("_WSL_CHAIN_NOTE = (")
waitblk=out[a:b]
out=out[:a]+out[b:]
a=out.index("# Appended to every agent-facing background-completion turn."); b=out.index("AGENT_NOTIFY_MODES = (")
out=out[:a]+out[b:]
open('ref/waitblk.py','w').write(waitblk)
open(R+'terminal_backends/process_registry.py','w').write(out.rstrip('\n')+'\n')
