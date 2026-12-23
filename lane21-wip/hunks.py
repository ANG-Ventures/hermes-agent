import sys,difflib
f=sys.argv[1]; want=set(map(int,sys.argv[2].split(','))) if len(sys.argv)>2 else None
L=open(f,encoding='utf-8').read().split('\n')
i=0;n=0
while i<len(L):
    if L[i].startswith('<<<<<<< '):
        s=i; o=[];b=[];t=[];cur=o
        i+=1
        while not L[i].startswith('>>>>>>> '):
            if L[i].startswith('||||||| '): cur=b
            elif L[i]=='=======' and cur is b: cur=t
            else: cur.append(L[i])
            i+=1
        n+=1
        if not want or n in want:
            print(f'##### HUNK {n} lines {s+1}-{i+1} ours={len(o)} base={len(b)} theirs={len(t)}')
            print('  ctx: '+' / '.join(L[max(0,s-3):s]))
            print('--- base->theirs'); print('\n'.join(list(difflib.unified_diff(b,t,lineterm='',n=2))[2:]))
            print('--- base->ours')
            d=list(difflib.unified_diff(b,o,lineterm='',n=2))[2:]
            print('\n'.join(d))
    i+=1
