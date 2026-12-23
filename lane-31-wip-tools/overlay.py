import subprocess,json,os,sys
g=lambda *a: subprocess.run(['/usr/bin/git',*a],capture_output=True)
d=json.load(open('../lanes.json')); lanes={l['lane']:l for l in d['lanes']}
mine=set(open('../files.txt').read().split())|set(open('../extra.txt').read().split())
refs=g('ls-remote','origin','refs/heads/parity/s3/*').stdout.decode().split('\n')
best={}
for r in refs:
    if not r: continue
    sha,ref=r.split('\t'); n=ref.split('lane-')[1]
    k=n[:2]
    if k in('00','31'): continue
    if k not in best or not n.endswith('-wip'): best[k]=(sha,n)
g('fetch','-q','origin',*[f'refs/heads/parity/s3/lane-{n}' for _,n in best.values()])
tot=0
for k,(sha,n) in sorted(best.items()):
    ch=g('diff','--name-status','--no-renames','3307790714c3',sha).stdout.decode().split('\n'); c=0;bad=0
    for row in ch:
        if not row: continue
        st,f=row.split('\t')
        if f in mine or f.startswith('docs/'): continue
        if st=='D':
            if os.path.exists(f): os.remove(f)
            continue
        b=g('show',f'{sha}:{f}').stdout
        if b'\n<<<<<<<' in b or b.startswith(b'<<<<<<<'): bad+=1; continue
        if f.endswith('.py'):
            try: compile(b,f,'exec')
            except Exception: bad+=1; continue
        os.makedirs(os.path.dirname(f) or '.',exist_ok=True); open(f,'wb').write(b); c+=1
    print(k,n,c,'files',bad,'skipped')
