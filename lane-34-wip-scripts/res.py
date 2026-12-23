import re,sys
PAT=re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]*\n',re.S|re.M)
def resolve(path,choices):
    s=open(path,encoding='utf-8').read()
    ms=list(PAT.finditer(s))
    assert len(ms)==len(choices),(path,len(ms),len(choices))
    out=[];pos=0
    for m,c in zip(ms,choices):
        out.append(s[pos:m.start()])
        o,b,t=m.groups()
        out.append({'o':o,'t':t,'b':b,'ot':o+t,'to':t+o}.get(c,c) if isinstance(c,str) else c(o,b,t))
        pos=m.end()
    out.append(s[pos:])
    s=''.join(out)
    assert not re.search(r'^(<{7} |\|{7} |={7}$|>{7} )',s,re.M),path
    open(path,'w',encoding='utf-8').write(s)
def sub(path,old,new,n=1):
    s=open(path,encoding='utf-8').read()
    assert s.count(old)==n,(path,s.count(old),old[:80])
    open(path,'w',encoding='utf-8').write(s.replace(old,new))
