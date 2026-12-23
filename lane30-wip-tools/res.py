import sys; sys.path.insert(0,'..')
from cs import hunks
def resolve(p, picks):
    """picks: list per hunk: 'o','t','ot'(union), or a string body (callable gets h)"""
    L,hs=hunks(p); assert len(hs)==len(picks),(len(hs),len(picks))
    for h,k in reversed(list(zip(hs,picks))):
        if k=='o': b=h['o']
        elif k=='t': b=h['t']
        elif k=='ot': b=h['o']+h['t']
        elif k=='to': b=h['t']+h['o']
        elif k is None: continue
        elif callable(k): b=k(h)
        else: b=k.split('\n')
        L[h['s']-1:h['e']]=b
    open(p,'w',encoding='utf-8').write('\n'.join(L))
