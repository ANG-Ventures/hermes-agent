"""t_e4eb0c02 resolver: resolve(path, [spec per hunk]); spec 'o','t','ot','to' or literal text via ('x', text)."""
import re
H = re.compile(r'<<<<<<< ours\n(.*?)\|\|\|\|\|\|\| base\n(.*?)=======\n(.*?)>>>>>>> theirs\n', re.S)
def resolve(path, specs):
    s = open(path, encoding='utf-8').read()
    n = len(H.findall(s)); assert n == len(specs), (path, n, len(specs))
    it = iter(specs)
    def r(m):
        o, b, t = m.groups(); k = next(it)
        if callable(k): return k(o, b, t)
        if isinstance(k, tuple): return k[1]
        return {'o': o, 't': t, 'ot': o + t, 'to': t + o}[k]
    s = H.sub(r, s)
    assert not re.search(r'^(<<<<<<<|=======|>>>>>>>|\|\|\|\|\|\|\|)', s, re.M), path
    open(path, 'w', encoding='utf-8').write(s)
def sub(path, old, new, n=1):
    s = open(path, encoding='utf-8').read(); assert s.count(old) == n, (path, s.count(old), old[:80])
    open(path, 'w', encoding='utf-8').write(s.replace(old, new))
