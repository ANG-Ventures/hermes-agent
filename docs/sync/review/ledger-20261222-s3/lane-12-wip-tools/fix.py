import re,subprocess
def ins(p,line):
    s=open(p).read()
    if line in s: return
    m=re.search(r'^(import|from) (?!__future__)',s,re.M); open(p,'w').write(s[:m.start()]+line+'\n'+s[m.start():])
ins('gateway/run_startup.py','from gateway.run_restored_delivery import resume_interruption_token')
ins('gateway/run.py','from agent.runtime_scope import bind_state')
s=open('hermes_state_common.py').read(); ins('hermes_state_common.py','_SQL_IN_CHUNK = 900') if False else open('hermes_state_common.py','w').write(s.replace('\nimport ','\n_SQL_IN_CHUNK = 900\nimport ',1))
p='gateway/session_persistence.py'; s=open(p).read(); s=s.replace('        self._seed_chat_model_pins(entries)\n','        getattr(self, "_seed_chat_model_pins", lambda e: None)(entries)\n'); open(p,'w').write(s)
p='gateway/kanban_boomerang_wake.py'; s=open(p).read(); s=s.replace('tools.delegate_tool_registry','agent.subagents.registry'); open(p,'w').write(s)
