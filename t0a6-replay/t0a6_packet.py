import json, random
D = "/srv/ci/scratch/t_0a6c1817"
R = json.load(open(D + "/replay.json"))
ident = sum(1 for r in R if not r["facts"] and r["before_block"] == r["after_block"])
print("no-fact searches", sum(1 for r in R if not r["facts"]), "byte-identical", ident)
items = [r for r in R if r["facts"]]
random.Random(20261210).shuffle(items)
pk = []
for i, r in enumerate(items, 1):
    q = " ".join((r.get("recv_query") or r["query"]).split())
    if len(q) > 700:
        q = q[:700] + " …"
    pk.append({"item": "I%02d" % i, "event": r["event"], "query": q,
               "shown": [f["slug"] + " :: " + f["fact"] for f in r["facts"]]})
json.dump(pk, open(D + "/packet2.json", "w"), indent=1)
with open(D + "/packet2.md", "w") as f:
    for p in pk:
        f.write("### %s\nQUERY: %s\nSHOWN FACT(S):\n%s\n\n" % (p["item"], p["query"], "\n".join("- " + s for s in p["shown"])))
print(len(pk))
