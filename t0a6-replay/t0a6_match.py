"""t_0a6c1817 replay: assign each rail-prod router-hit search its prefetch query.

Query = the text MemoryManager.queue_prefetch_all sends (its _strip_skill_scaffolding of the turn's user
message). Candidates: a `mem0.prefetch ... qtext=` log line 0-1.5 s before the gbrain request started, or a
state.db turn whose final assistant message landed 0-WIN s before it (start = mcp_request_log end - latency).
A candidate must fit the request's logged params size bucket. One distinct fitting text -> matched.
The 30 searches graded on t_bee69836 are re-identified by their first words + router page (comment 589199).
Run with the repo venv from the repo root (imports agent.memory_manager). Writes matched.json."""
import json, math, re, sys, collections
sys.path.insert(0, ".")
from agent.memory_manager import MemoryManager

D = "/srv/ci/scratch/t_0a6c1817"
WIN = 6.0
pull = json.load(open(D + "/pull.json"))
rec = json.load(open(D + "/recover.json"))
lines = [l for l in open(D + "/mcplog.txt").read().splitlines() if l.startswith("[")]
mcp = sorted([m for m in json.loads(lines[0]) if m["agent"] == "rail-prod" and m["op"] == "search"], key=lambda m: m["ts"])
sys.path.insert(0, "/Volumes/fleet-scratch/workspaces/default/t_0a6c1817")
from t0a6_sample30 import ITEMS, CUT  # noqa: E402  (the 30 graded items)


def bucket(q):
    # gbrain dispatch.ts bucketBytes(JSON.stringify(params).length): UTF-16 units, rounded up to 1 KB
    n = len(json.dumps({"query": q, "limit": 3}, ensure_ascii=False, separators=(",", ":")).encode("utf-16-le")) // 2
    return int(math.ceil(n / 1024.0) * 1024)


def flat(t):
    return " ".join((t or "").split())


URL = re.compile(r"(<)?https?://\S+?(>)?(?=\s|$)")


def norm(t):
    return " ".join(URL.sub("<link>", t).split()).lower()


events = {}
for e in pull["events"]:
    if e["client"] != "rail-prod" or e["op"] != "search":
        continue
    near = min(mcp, key=lambda m: abs(m["ts"] - e["ts"]))
    if abs(near["ts"] - e["ts"]) > 2:
        continue
    start = near["ts"] - near["lat"] / 1000.0
    cands = {}
    for x in rec[e["id"]]["log"]:
        g = start - (e["ts"] - x["gap"])
        if -1.0 <= g <= 1.5:
            cands.setdefault(flat(x["text"]), {"src": set(), "raw": x["text"], "gap": g})["src"].add("log")
    for x in rec[e["id"]]["db"]:
        g = start - (e["ts"] - x["gap"])
        if -0.5 <= g <= WIN:
            q = MemoryManager._strip_skill_scaffolding(x["text"])
            if q:
                c = cands.setdefault(flat(q), {"src": set(), "raw": q, "gap": g})
                c["src"].add("db")
    fit = {k: v for k, v in cands.items() if bucket(v["raw"]) == near["bytes"]}
    # t_bee69836's pairing: a turn that stopped 0-4.5 s before the event row (the search END), or a log line
    prev = {}
    for x in rec[e["id"]]["log"]:
        prev.setdefault(flat(x["text"]), x["text"])
    for x in sorted(rec[e["id"]]["db"], key=lambda x: x["gap"]):  # any turn that stopped 0-30 s before the row
        q = MemoryManager._strip_skill_scaffolding(x["text"])
        if q:
            prev.setdefault(flat(q), q)
    events[e["id"]] = {"e": e, "start": start, "lat_ms": near["lat"], "bytes": near["bytes"], "cands": cands,
                       "fit": fit, "prev": prev}

matched = {}
# 1) the 30 graded on t_bee69836
for q, words, key, g1, g2 in ITEMS:
    w = norm(words)
    found = []
    for eid, v in events.items():
        if v["e"]["ts"] > CUT or eid in matched:
            continue
        if not any(p["router"] and key in p["slug"] for p in (v["e"]["pages"] or [])):
            continue
        for k in v["prev"]:
            n = norm(k)
            s2 = re.sub(r"^[^a-z0-9<\[>]*", "", re.sub(r"^(\[[^\]]*\]\s*)+", "", n))
            if (n == "<link>") if w == "<link>" else (n.startswith(w) or s2.startswith(w) or w in n[:200]):
                found.append((eid, k))
    ids = sorted({f[0] for f in found})
    if ids:
        eid = ids[0]
        k = sorted(f[1] for f in found if f[0] == eid)[0]
        v = events[eid]
        matched[eid] = {"set": "t_bee69836", "Q": q, "query": k, "g1_prev": g1, "g2_prev": g2,
                        "ambiguous_events": len(ids), "size_fits": bucket(v["prev"][k]) == v["bytes"],
                        "start_anchored_agrees": list(v["fit"]) == [k]}
# 2) every other search with exactly one fitting candidate
for eid, v in events.items():
    if eid in matched:
        continue
    if len(v["fit"]) == 1:
        k = next(iter(v["fit"]))
        matched[eid] = {"set": "more", "query": k, "src": sorted(v["fit"][k]["src"])}
for eid, m in matched.items():
    v = events[eid]
    m.update({"ts": v["e"]["ts"], "start": v["start"], "lat_ms": v["lat_ms"], "pages": v["e"]["pages"]})
json.dump(matched, open(D + "/matched.json", "w"))
c = collections.Counter(m["set"] for m in matched.values())
print("rail-prod router-hit searches", len(events), "| matched", dict(c),
      "| 30-set Qs found", sorted(m["Q"] for m in matched.values() if m["set"] == "t_bee69836"))
amb = collections.Counter(min(len(v["fit"]), 3) for v in events.values())
print("fitting candidates per search (0/1/2/3+):", dict(sorted(amb.items())))
