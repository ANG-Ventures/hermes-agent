"""Every from-import (lazy ones too) in the given files: module importable and name present."""
import ast, sys, importlib, os

sys.path.insert(0, os.getcwd())
bad = 0
for f in sys.argv[1:]:
    t = ast.parse(open(f).read())
    for n in ast.walk(t):
        if isinstance(n, ast.ImportFrom) and n.level == 0:
            try:
                m = importlib.import_module(n.module)
            except BaseException as e:
                print(f, n.lineno, 'MODULE', n.module, repr(e)[:120]); bad += 1
                continue
            for a in n.names:
                if a.name != '*' and not hasattr(m, a.name):
                    try:
                        importlib.import_module(n.module + '.' + a.name)
                    except BaseException:
                        print(f, n.lineno, 'NAME', n.module, a.name); bad += 1
        elif isinstance(n, ast.Import):
            for a in n.names:
                try:
                    importlib.import_module(a.name)
                except BaseException as e:
                    print(f, n.lineno, 'MODULE', a.name, repr(e)[:120]); bad += 1
print('bad', bad)
