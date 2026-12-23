import subprocess,sys,tempfile
g=lambda r: subprocess.run(['/usr/bin/git','show',r],capture_output=True).stdout
side=sys.argv[1]
for f in sys.argv[2:]:
    d=tempfile.mkdtemp()
    for n in '123': open(f'{d}/{n}','wb').write(g(f':{n}:{f}'))
    out=subprocess.run(['/usr/bin/git','merge-file','-p',f'--{side}','--diff-algorithm=histogram',f'{d}/2',f'{d}/1',f'{d}/3'],capture_output=True).stdout
    try: compile(out,f,'exec'); open(f,'wb').write(out); print('ok',f)
    except Exception as e: print('BAD',f,e)
