# scaffold only: overlay other lanes' WIP files that are marker-free
import subprocess,os,re,json
def g(*a): return subprocess.run(['git',*a],capture_output=True)
mine=set(open('../ref/mine.txt').read().split()); own={}
ln={l['lane']:l for l in json.load(open('../lanes.json'))['lanes']}
done=[]
for l in g('for-each-ref','--format=%(refname)','refs/w').stdout.decode().split():
    k=l.split('/')[-1]
    for row in g('diff','--name-status','--no-renames','3307790714c3',l).stdout.decode().splitlines():
        st,p=row.split('\t',1)
        if p in mine or re.search(r'lane-?\d+|ledger|NOTES',p): continue
        if st=='D':
            if os.path.exists(p): os.remove(p); print(k,'del',p)
            continue
        b=g('show',l+':'+p).stdout
        if re.search(rb'^(<{7} |>{7} |\|{7} )',b,re.M): print(k,'MARKERS',p); continue
        os.makedirs(os.path.dirname(p) or '.',exist_ok=True)
        if p in own: print('DUP',p,own[p],k)
        own[p]=k; open(p,'wb').write(b)
print(len(own)); json.dump(own,open('../ref/overlay.json','w'))
