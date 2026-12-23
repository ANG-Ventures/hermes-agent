import sys
def hunks(p):
    L=open(p,encoding='utf-8').read().split('\n'); out=[];cur=None
    for i,l in enumerate(L,1):
        if l.startswith('<<<<<<< '): cur={'s':i,'o':[],'b':[],'t':[]};side='o'
        elif cur and l.startswith('||||||| '): side='b'
        elif cur and l=='=======': side='t'
        elif cur and l.startswith('>>>>>>> '): cur['e']=i;out.append(cur);cur=None
        elif cur: cur[side].append(l)
    return L,out
if __name__=='__main__':
    p=sys.argv[1]; L,hs=hunks(p); ctx=int(sys.argv[3]) if len(sys.argv)>3 else 4
    sel=range(len(hs)) if len(sys.argv)<3 or sys.argv[2]=='all' else [int(x)-1 for x in sys.argv[2].split(',')]
    for n in sel:
        h=hs[n]; print(f"\n######## {p} hunk {n+1}/{len(hs)} lines {h['s']}-{h['e']}")
        print('\n'.join(L[max(0,h['s']-1-ctx):h['s']-1]))
        for k,nm in (('b','BASE'),('o','OURS(fork)'),('t','THEIRS(up)')):
            print(f"---- {nm}"); print('\n'.join(h[k]))
        print('---- after'); print('\n'.join(L[h['e']:h['e']+ctx]))
