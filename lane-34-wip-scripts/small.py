import sys; sys.path.insert(0,'../w')
from res import *
resolve('gateway/session_context.py',[
'''    # Mark the session-context machinery engaged for this process. The
    # subprocess-env bridge uses this to switch from "os.environ fallback" to
    # "ContextVar-authoritative, strip on _UNSET" — see session_context_engaged.
    engage_session_context()
''',
'''    tokens.append(_SESSION_TURN_EVENT.set(turn_event))
    try:
        # Keep the cwd token: restore_session_vars() unwinds nested scopes by token.
        from agent.runtime_cwd import set_session_cwd

        tokens.append(set_session_cwd(cwd))
    except Exception:
        pass
''',
lambda o,b,t:o.replace('''    tokens.append(_SESSION_HISTORY_DELIVERY.set(_UNSET))
''','''    tokens.append(_SESSION_HISTORY_DELIVERY.set(_UNSET))
    tokens.append(_SESSION_TURN_EVENT.set(None))
''')])
resolve('gateway/hosted_room_links.py',['t'])
resolve('gateway/memory_status.py',[lambda o,b,t:t+o.split(')\n',1)[1]])
resolve('gateway/session_automation.py',['ot'])
resolve('gateway/session_cron.py',[lambda o,b,t:t.replace("'_quota_hold_seconds')","'_quota_hold_seconds', '_capped')")])
resolve('gateway/session_mutations.py',[lambda o,b,t:t.replace('''        if operation in {'rewind', 'reset'} and not callable(getattr(authority.runner, '_evict_cached_agent', None)):
''','''        if (operation in {'rewind', 'restore', 'reset'}
                and not callable(getattr(authority.runner, '_evict_cached_agent', None))):
''')])
resolve('tests/gateway/test_compression_failure_session_sync.py',['t',lambda o,b,t:o[o.index('class _SafeguardRefusalAgent')-2:]])
P=list(PAT.finditer(open('tests/gateway/test_session_info.py').read()))
o1,b1,t1=P[0].groups(); o2,b2,t2=P[1].groups()
resolve('tests/gateway/test_session_info.py',[o1+'\n'+o2+'\n\n'+t1,'t'])
resolve('tests/gateway/test_canonical_resume_display_projection.py',[lambda o,b,t:t.replace("steer_user_row('focus on the numbers')","steer_user_row('focus on the numbers', agent=None)")])
resolve('tests/gateway/test_session_split_brain.py',['t'])
resolve('tests/gateway/test_session_model_override_persistence.py',['o'])
resolve('tests/gateway/test_session_context_inheritance.py',['from terminal_backends.local import _make_run_env\nfrom tools.thread_context import propagate_context_to_thread\n'])
