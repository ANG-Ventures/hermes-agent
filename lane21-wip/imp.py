import ast,sys,importlib,subprocess
for f in sys.argv[1:]:
    for n in ast.walk(ast.parse(open(f).read())):
        if isinstance(n,ast.ImportFrom) and n.level==0:
            for a in n.names:
                try: m=importlib.import_module(n.module)
                except Exception as e: print(f,n.lineno,n.module,'->',repr(e)[:120]); break
                if a.name!='*' and not hasattr(m,a.name):
                    try: importlib.import_module(n.module+'.'+a.name)
                    except Exception: print(f,n.lineno,n.module,a.name,'MISSING')
        elif isinstance(n,ast.Import):
            for a in n.names:
                try: importlib.import_module(a.name)
                except Exception as e: print(f,n.lineno,a.name,'->',repr(e)[:120])
