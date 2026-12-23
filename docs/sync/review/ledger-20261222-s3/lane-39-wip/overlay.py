"""Test tree only: replace stand-ins with other lanes' pushed work (lane-NN, else lane-NN-wip) when it parses and has no markers."""
import re, subprocess, os, ast, json, pathlib
BASE="3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb"
def g(*a): return subprocess.run(["git",*a],capture_output=True,check=True).stdout
subprocess.run(["git","fetch","-q","origin","+refs/heads/parity/s3/*:refs/remotes/s3/*"],check=True)
refs=[l.split("/",1)[1] for l in g("for-each-ref","--format=%(refname:lstrip=1)","refs/remotes/s3").decode().split()]
lanes={}
for r in refs:
    m=re.fullmatch(r"s3/lane-(\d\d)(-wip)?",r)
    if m and m[1] not in("00","39") and (m[1] not in lanes or not m[2]): lanes[m[1]]="refs/remotes/"+r
out=pathlib.Path("../out"); mine={str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()}
n=0; skip=[]
for ln,ref in sorted(lanes.items()):
    for row in g("diff","--name-status","--no-renames",BASE,ref).decode().splitlines():
        st,path=row.split("\t",1)
        if path in mine or path.startswith(("docs/sync/","persistence/")): continue
        if st=="D":
            if os.path.exists(path): os.remove(path)
            continue
        b=g("show",f"{ref}:{path}")
        if re.search(rb"^(<<<<<<< |>>>>>>> )",b,re.M): skip.append((ln,path,"markers")); continue
        if path.endswith(".py"):
            try: ast.parse(b)
            except SyntaxError: skip.append((ln,path,"syntax")); continue
        pathlib.Path(path).parent.mkdir(parents=True,exist_ok=True); pathlib.Path(path).write_bytes(b); n+=1
print("overlaid",n,"from",len(lanes),"lanes; skipped",len(skip)); print(*skip[:30],sep="\n")
