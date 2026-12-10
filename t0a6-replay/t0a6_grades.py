"""t_0a6c1817: grading stats + proof tables (ids, lengths, labels; no query or fact text)."""
import json, collections, math
D = "/srv/ci/scratch/t_0a6c1817"
R = {r["event"]: r for r in json.load(open(D + "/replay.json"))}
pk = json.load(open(D + "/packet2.json"))
g = {}
for name in ("grader1_r3.txt", "grader2_r3.txt"):
    for line in open(D + "/" + name):
        p = line.split()
        if len(p) == 2 and p[0].startswith("I"):
            g.setdefault(p[0], []).append(p[1])
item_of = {p["event"]: p["item"] for p in pk}
L = ["NEEDED", "RELATED", "NO"]


def kappa(pairs, cats):
    n = len(pairs)
    po = sum(a == b for a, b in pairs) / n
    pe = sum((sum(a == c for a, _ in pairs) / n) * (sum(b == c for _, b in pairs) / n) for c in cats)
    return po, (po - pe) / (1 - pe) if pe < 1 else 1.0


pairs = [tuple(g[i]) for i in sorted(g)]
po3, k3 = kappa(pairs, L)
pn, kn = kappa([(a == "NEEDED", b == "NEEDED") for a, b in pairs], [True, False])
po2, k2 = kappa([(a == "NO", b == "NO") for a, b in pairs], [True, False])


def wilson(k, n, z=1.96):
    if n == 0:
        return (0, 0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return round(100 * (c - h) / d), round(100 * (c + h) / d)


print("graded items (searches with a fact shown):", len(pairs))
for i, lab in enumerate(L):
    k1 = sum(a == lab for a, _ in pairs)
    k2_ = sum(b == lab for _, b in pairs)
    print("  %-8s G1 %2d  G2 %2d" % (lab, k1, k2_))
print("agreement 3-class %.0f%% kappa %.2f | NEEDED vs rest %.0f%% kappa %.2f | NO vs on-topic %.0f%% kappa %.2f" % (
    100 * po3, k3, 100 * pn, kn, 100 * po2, k2))
n_all = len(R)
for who, idx in (("G1", 0), ("G2", 1)):
    need = sum(p[idx] == "NEEDED" for p in pairs)
    print("%s: NEEDED fact delivered in %d of %d replayed searches %s" % (who, need, n_all, wilson(need, n_all)))

# per-set view
for s in ("t_bee69836", "more"):
    rs = [r for r in R.values() if r["set"] == s]
    shown = [r for r in rs if r["facts"]]
    c1 = collections.Counter(g[item_of[r["event"]]][0] for r in shown)
    c2 = collections.Counter(g[item_of[r["event"]]][1] for r in shown)
    print("set %-10s searches %2d, fact shown %2d | G1 %s | G2 %s" % (s, len(rs), len(shown), dict(c1), dict(c2)))
# t_bee69836's own grades (page-level, best of 3 router facts on the page) vs what is now delivered
cmp = collections.Counter()
for r in R.values():
    if r["set"] != "t_bee69836":
        continue
    now = g[item_of[r["event"]]] if r["facts"] else ["none", "none"]  # graded against the receiving turn
    cmp[(r["g1_prev"], now[0])] += 1
print("t_bee69836 G1 (best of 3 facts, page level) -> G1 now (delivered line):", dict(cmp))

# per-search table (ids and numbers only)
rows = []
for r in sorted(R.values(), key=lambda r: r["ts"]):
    it = item_of.get(r["event"], "")
    ab = {"NEEDED": "NEEDED", "RELATED": "R", "NO": "N", "R": "R", "N": "N"}
    lab = "/".join(ab[x] for x in g[it]) if it else "-"
    rows.append("| %s | %s | %s | %d | %s | %s | %d | %d | %d | %s | %s |" % (
        r["event"][-8:], ("Q%02d" % r["Q"]) if r["Q"] else "", ",".join(s for s, _rk, rt in r["pages"] if rt),
        r["picked"], r["recv_state"], len(r["facts"]), r["before_chars"], r["after_chars"], r["added_chars"],
        ("%s/%s" % (ab[r["g1_prev"]], ab[r["g2_prev"]])) if r["g1_prev"] else "", lab))
open(D + "/table.md", "w").write(
    "| event | t_bee69836 | router page(s) in results | picked | receiving turn | facts delivered | before chars | after chars | added | prev G1/G2 | now G1/G2 |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n")
print("table rows", len(rows))
