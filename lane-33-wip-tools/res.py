import re
PAT=re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]*\n', re.S|re.M)
def resolve(src,dst,choices):
    s=open(src).read(); ms=list(PAT.finditer(s)); assert len(ms)==len(choices),(len(ms),len(choices))
    out=[];p=0
    for m,c in zip(ms,choices):
        out.append(s[p:m.start()])
        o,b,t=m.groups()
        out.append(o if c=='O' else t if c=='T' else o+t if c=='OT' else t+o if c=='TO' else c(o,b,t) if callable(c) else c)
        p=m.end()
    out.append(s[p:]); r=''.join(out)
    for tok in('<<<<<<<','|||||||','>>>>>>>'): assert not re.search('^'+re.escape(tok),r,re.M),tok
    open(dst,'w').write(r)
def sub(s,a,b,n=1):
    assert s.count(a)==n,(s.count(a),a[:80]); return s.replace(a,b)
