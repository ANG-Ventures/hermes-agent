import re,subprocess
own=__import__('json').load(open('../own.json'))
tests=subprocess.run(['git','ls-files','tests'],capture_output=True,text=True).stdout.split()
names=None
import ast
T=ast.parse(open('hermes_cli/goals/manager.py').read())
mgr={n.name for n in T.body if hasattr(n,'name')}|{t.id for n in T.body if isinstance(n,(ast.Assign,)) for t in n.targets if isinstance(t,ast.Name)}|{n.target.id for n in T.body if isinstance(n,ast.AnnAssign)}
exported=set(re.findall(r'"(\w+)",',open('hermes_cli/goals/__init__.py').read()))
done=[]
for p in dict.fromkeys(tests):
    if not p.endswith('.py') or p in own: continue
    if subprocess.run(['git','cat-file','-e','8868ca718:'+p],capture_output=True).returncode==0: continue  # upstream's file already fits
    s=open(p).read(); n=s
    n=re.sub(r'from hermes_cli import goals\b(?! as)','from hermes_cli.goals import manager as goals',n)
    n=re.sub(r'import hermes_cli\.goals as goals\b','import hermes_cli.goals.manager as goals',n)
    n=re.sub(r'(["\'])hermes_cli\.goals\.(\w+)',lambda m: m[1]+'hermes_cli.goals.manager.'+m[2] if m[2] in mgr or m[2]=='time' else m[0],n)
    n=re.sub(r'from hermes_cli\.goals import ([^\n(]*)',lambda m: m[0] if all(x.split(' as ')[0].strip() in exported or x.split(' as ')[0].strip() in('manager',) for x in m[1].split('#')[0].split(',')) else m[0].replace('hermes_cli.goals import','hermes_cli.goals.manager import'),n)
    if n!=s: open(p,'w').write(n); done.append(p)
print(len(done),*done,sep='\n')
