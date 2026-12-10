import json
D = "/srv/ci/scratch/t_0a6c1817"
old = {p["event"]: p for p in json.load(open(D + "/packet2_r2.json"))}
new = {p["event"]: p for p in json.load(open(D + "/packet2.json"))}
g = {}
for name in ("grader1_r2.txt", "grader2_r2.txt"):
    for line in open(D + "/" + name):
        a = line.split()
        if len(a) == 2:
            g.setdefault(a[0], []).append(a[1])
out1, out2 = [], []
for e, p in sorted(new.items(), key=lambda kv: kv[1]["item"]):
    o = old.get(e)
    same = o is not None and o["shown"] == p["shown"] and o["query"] == p["query"]
    print(p["item"], "old", o["item"] if o else None, "same" if same else "CHANGED", g[o["item"]] if o else None)
    if same:
        out1.append("%s %s" % (p["item"], g[o["item"]][0]))
        out2.append("%s %s" % (p["item"], g[o["item"]][1]))
print("dropped:", [o["item"] for e, o in old.items() if e not in new])
if len(out1) == len(new):
    open(D + "/grader1_r3.txt", "w").write("\n".join(out1) + "\n")
    open(D + "/grader2_r3.txt", "w").write("\n".join(out2) + "\n")
    print("carried grades for all", len(new))
