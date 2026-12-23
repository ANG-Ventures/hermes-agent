from res import *
F='agent/agent_runtime_helpers.py'
S=sub
def h_restore_gate(o,b,t):
    return S(o,"_matches_primary, _load_primary_pool):\n            agent._rate","_matches_primary, _load_primary_pool, primary_runtime_base_url or None):\n            agent._rate")
def h_announce(o,b,t):
    a="""        _fw.note_primary_return(agent)
"""
    return S(o,a,a+"""        # Upstream holds back a switch made on a hidden wake turn; the primary is back, so drop it.
        agent._hidden_fallback_notice = None
""")
def h_reasoning(o,b,t):
    head=t.split("    # Re-read the per-model")[0]
    return head+o
def h_finish(o,b,t):
    s=S(o,"persist_fallback=persist_fallback)\n","persist_fallback=persist_fallback)\n    agent._reconcile_credits_after_switch()  # Nous credits lines leave with the Nous route\n")
    return S(s,"""    logger.info(
        "Model switched in-place: %s (%s) -> %s (%s)",
        old_model, old_provider, new_model, new_provider,
    )
""","""    logger.info("Model switched in-place: %s (%s) -> %s (%s)", old_model, old_provider, new_model, new_provider)
""")
def h_disp(o,b,t):
    return "            from tools.code_execution_tool import dispatch_enabled_tools\n"+S(t,"                enabled_tools=list(agent.valid_tool_names) if agent.valid_tool_names else None,\n","                enabled_tools=dispatch_enabled_tools(agent),   # t_91e37407: fork grant stays explicit\n")
def h_repair(o,b,t):
    return S(t,"    if not tool_name:\n        return None\n","    denied = getattr(agent, \"_fork_denied_tool_names\", None) or frozenset()\n    if not tool_name or tool_name in denied:\n        return None   # t_91e37407: a fork's leaf-denied schema tool is refused by name, never repaired\n")
def h_sanit(o,b,t):
    s=S(o,"    messages = _drop_results_without_ids(messages)\n","    messages = alias_duplicate_occurrence_wire_ids(_drop_results_without_ids(messages))\n")
    return S(s,"    messages = _dedupe_tool_call_ids(messages)\n    return _realign_tool_result_names(messages)\n","    return _realign_tool_result_names(_dedupe_tool_call_ids(messages))\n")
def h_quota(o,b,t):
    i=o.index("# Claude Code CLI's subscription-cap sentence."); return o[i:]
resolve('d3/'+F,'repo/'+F,[
 "import hermes_time\nfrom datetime import datetime, UTC\n",
 "    relay_lane_quota_is_relays,\n",
 lambda o,b,t: o.replace('"function_calls")','"function_calls", "toolcall")'),
 'T',
 """    if not has_retried_429 and not first_429_rotates(error_context, pool, current_entry, model, base_url):
        # A reset the 429 states beyond the turn (t_b7884174: 4.3 days) is not worth the
        # same-credential retry: rotate now, so the loop never sleeps on this entry.
        from agent.fallback_wall_budget import budget_seconds
        from agent.retry_utils import quota_reset_outlasts_turn

        if quota_reset_outlasts_turn(error_context, budget_seconds()) is None:
            return False, True
""",
 'OT',
 lambda o,b,t: o.split("def _revert_credential_rotation")[0]+"\n"+t,
 h_restore_gate,
 h_announce,
 'T',
 h_reasoning,
 h_finish,
 h_disp,
 h_repair,
 'T',
 h_sanit,
 h_quota,
 'OT',
 'O',
 lambda o,b,t: "    messages.append(spoken_steer_row(agent, steer_text))\n    note_steer_injected(agent, steer_text)\n",
 '    "recovery_should_announce",\n',
])
p='repo/'+F; s=open(p).read()
s=S(s,"quota_reset_outlasts_turn(error_context, budget_seconds()) is None:\n            return False, True\n        return False, True\n","quota_reset_outlasts_turn(error_context, budget_seconds()) is None:\n            return False, True\n")
open(p,'w').write(s)
