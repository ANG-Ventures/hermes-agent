from res import sub as S
def ed(p,*prs):
    p='repo/'+p; s=open(p).read()
    for a,b in prs: s=S(s,a,b)
    open(p,'w').write(s)
ed('session_rules/recovery.py',('PROVISIONAL_FINISH_REASONS = frozenset({"verification_required", "verify_hook_continue"})\n',
'''# ``kanban_terminal_required``: the kanban worker stop-guard candidate, persisted with its nudge stripped.
PROVISIONAL_FINISH_REASONS = frozenset({"verification_required", "verify_hook_continue", "kanban_terminal_required"})
'''))
ed('session_rules/turns.py',
('            had_api_sidecar = "api_content" in prev\n','            had_api_sidecar = "api_content" in prev\n            prev_wire, new_wire = prev.get("api_content"), msg.get("api_content")\n'),
('''            # Merged content invalidates the api_content sidecar; drop it so replay cannot use stale bytes.
            drop_stale_api_content(prev)
''','''            # Merged content invalidates the api_content sidecar; drop it so replay cannot use stale bytes.
            drop_stale_api_content(prev)
            # When EITHER part carries its sent bytes, the merged row's wire form is each part's sent
            # bytes joined the same way (a part with no sidecar sent its content): rebuilding it from
            # clean text drops the absorbed turn's timestamp prefix (class B, t_91b6a4c4), or a route
            # note recorded on the head row when the absorbed row has no sidecar (t_ae6fca17).
            prev_has = isinstance(prev_wire, str) and bool(prev_wire)
            new_has = isinstance(new_wire, str) and bool(new_wire)
            if prev_has or new_has:
                head = prev_wire if prev_has else prev_content
                tail = new_wire if new_has else new_content
                prev["api_content"] = (head + "\\n\\n" + tail) if head and tail else (head or tail)
                # Mark the merge even for an empty prefix (resume row, content=''): replay keys on presence.
                prev.setdefault(MERGED_TURN_PREFIX, prev_content)
'''))
ed('agent/agent_runtime_credentials.py',
('''    if agent._swap_credential(entry) is not False:
''','''    from agent.agent_runtime_helpers import _swap_installed
    if _swap_installed(agent, entry):
'''))
ed('agent/agent_runtime_helpers.py',
('''        if pool_provider and not credential_pool_matches_provider(
            pool,
            (getattr(agent, "provider", "") or "").strip().lower(),
            base_url=getattr(agent, "base_url", None),
        ):
''','''        if pool_provider and not pool_matches_runtime(
            pool,
            (getattr(agent, "provider", "") or "").strip().lower(),
            getattr(agent, "requested_provider", None),
            getattr(agent, "base_url", None),
        ):
'''),
('the same ``credential_pool_matches_provider`` boundary','the same ``pool_matches_runtime`` boundary'))
# clocks: _rate_limited_until is armed on hermes_time.deadline_clock()
ed('agent/fallback_wiring.py',('    if rl_until > time.monotonic():\n','    if rl_until > hermes_time.deadline_clock():  # the clock agent/fallback_cooldown.py arms it on\n'),
('import time\nfrom typing','import time\nimport hermes_time\nfrom typing'))
