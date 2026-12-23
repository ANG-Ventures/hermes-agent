import ast,subprocess,json,re
O='3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb';T='8868ca718caa2783317e0ea144fcdfdc73bb93f5';B='2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19'
def sh(r,p):
    try:return subprocess.check_output(['git','show',f'{r}:{p}'],text=True,stderr=subprocess.DEVNULL)
    except Exception:return ''
def names(s):
    out={}
    def w(n,pre,scope):
        for c in ast.iter_child_nodes(n):
            if isinstance(c,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                out.setdefault(pre+c.name,[]).append(ast.unparse(c))
                if isinstance(c,ast.ClassDef): w(c,pre+c.name+'.',1)
            elif isinstance(c,(ast.Assign,ast.AnnAssign)) :
                for t in (c.targets if isinstance(c,ast.Assign) else [c.target]):
                    if isinstance(t,ast.Name): out.setdefault(pre+t.name if False else pre+t.id,[]).append(ast.unparse(c))
            elif isinstance(c,(ast.If,ast.Try)): w(c,pre,scope)
    w(ast.parse(s),'',0); return out
L=[l for l in json.load(open('../lanes.json'))['lanes'] if l['lane']=='19'][0]
for p in L['files']+['cron/extra_fire.py','cron/script_findings.py','tests/cron/test_lifecycle_guard_interpreter_mentions.py','tests/cron/test_lifecycle_guard_reader_process.py']:
    m=open('../wip/'+p).read(); M=names(m); o,t,b=[names(sh(r,p)) for r in(O,T,B)]
    mk=[k for k in('<<<<<<<','=======','>>>>>>>','|||||||') if re.search('^'+re.escape(k),m,re.M)]
    print('##',p,'markers',mk)
    print('  dup defs:',[k for k,v in M.items() if len(v)>1 and v[0].lstrip('@').startswith(('def','class','async','pytest'))])
    print('  fork-only-or-kept missing:',[k+('' if k in t else ' [upstream lacks]')+('' if k in b else ' [FORK-ADDED]')+(' [fork changed]' if k in b and b[k]!=o[k] else '') for k in o if k not in M])
    print('  upstream missing:',[k+('' if k in b else ' [UP-ADDED]')+(' [fork removed]' if k in b and k not in o else '') for k in t if k not in M and k not in o])
    print('  fork-removed resurrected:',[k for k in M if k in b and k not in o])
    print('  upstream-removed kept:',[k+(' (fork changed)' if k in o and o[k]!=b[k] else ' UNCHANGED') for k in M if k in b and k not in t])
    print('  new in merge only:',[k for k in M if k not in o and k not in t])
    both=[k for k in M if k in o and k in t and k in b and o[k]!=b[k] and t[k]!=b[k]]
    print('  both changed:',[(k,'=ours' if M[k]==o[k] else '=theirs' if M[k]==t[k] else 'merged') for k in both])
    one=[k for k in M if k in o and k in t and k in b]
    print('  one-side change lost:',[(k,'fork') for k in one if o[k]!=b[k] and t[k]==b[k] and M[k]!=o[k]]+[(k,'up') for k in one if t[k]!=b[k] and o[k]==b[k] and M[k]!=t[k]])
    print('  added same name differ:',[k for k in M if k in o and k in t and k not in b and o[k]!=t[k]])
    print('  one-side-added altered:',[k for k in M if (k in o)!=(k in t) and k not in b and M[k]!=(o.get(k) or t.get(k))])
